#!/usr/bin/env python3
"""
Stock Whale Collector

Fetches large stock trades ("whale trades") for S&P 500 constituents
using the Alpaca Markets Stock Trades API.

Focuses on identifying institutional activity, particularly dark pool trades.

Outputs:
- stock_whale_summary.json: Aggregate summary data with sector breakdowns
- stock_whale_trades.json: Per-ticker whale trades with detailed info

Environment Variables Required:
- ALPACA_API_KEY: Alpaca API Key ID (or APCA-API-KEY-ID)
- ALPACA_API_SECRET: Alpaca API Secret Key (or APCA-API-SECRET-KEY)

Usage:
    python fetch_stock_whales.py                    # Full S&P 500 scan
    python fetch_stock_whales.py --test             # Test with 5 tickers
    python fetch_stock_whales.py --tickers AAPL,MSFT,NVDA  # Custom tickers
"""

import os
import sys
import json
import argparse
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple
from collections import Counter, defaultdict

import requests
import yaml

# Add parent directory to path for shared imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from shared.spx_universe import get_spx_tickers
from shared.sector_mapping import get_sector
from shared.ticker_metadata import get_industry, get_sub_industry
from shared.ticker_utils import dedupe_company_tickers

from session_store import (
    EXCLUDED_CONDITIONS,
    SessionFile,
    SessionStore,
    TickerSession,
    compact_trade,
    fetch_window,
    format_ts,
    UNCLASSIFIABLE_BASES,
    is_after_close_print,
    is_closing_print,
    is_countable_trade,
    is_invalidated,
    parse_ts,
    recent_sessions,
    shift_ts,
    trade_key,
    unclassifiable_reason,
)
from shared.fetch_guard import assert_enough_succeeded
from utils import (
    get_nyse_regular_closes,
    convert_ticker_for_alpaca,
    convert_ticker_from_alpaca,
    infer_trade_direction,
    find_optimal_threshold,
    get_ticker_multiplier,
    classify_trade_tier,
    calculate_sentiment,
    calculate_dark_pool_sentiment,
    calculate_sector_sentiment,
    format_currency,
    format_shares,
    safe_round,
    RateLimiter,
)


# =============================================================================
# CONFIGURATION LOADING
# =============================================================================

# Written next to the outputs: the session files the store holds after this run.
SESSION_MANIFEST = "stock_whale_sessions_manifest.json"


def load_config() -> Dict:
    """Load configuration from config.yml"""
    config_path = Path(__file__).parent / "config.yml"
    with open(config_path, 'r') as f:
        return yaml.safe_load(f)


# =============================================================================
# ALPACA API CLIENT
# =============================================================================

class AlpacaStockClient:
    """Client for Alpaca Markets Stock Trades API."""
    
    BASE_URL = "https://data.alpaca.markets"
    
    def __init__(self, api_key: str, api_secret: str, rate_limiter: RateLimiter):
        """
        Initialize Alpaca client.
        
        Args:
            api_key: Alpaca API Key ID
            api_secret: Alpaca API Secret Key
            rate_limiter: RateLimiter instance for rate limiting
        """
        self.api_key = api_key
        self.api_secret = api_secret
        self.rate_limiter = rate_limiter
        # HTTP status of this thread's last request (worker threads share the client).
        self._local = threading.local()
        self.headers = {
            'APCA-API-KEY-ID': api_key,
            'APCA-API-SECRET-KEY': api_secret
        }
    
    # 429 handling: wait RETRY_BASE_SECONDS, doubling, at most MAX_RETRIES times.
    MAX_RETRIES = 4
    RETRY_BASE_SECONDS = 5

    def _request(self, endpoint: str, params: Dict = None, deadline: Optional[float] = None) -> Optional[Dict]:
        """
        Make a rate-limited API request, retrying a 429 with backoff.

        Returns the response JSON, or None on error. Nothing is sent once the `deadline`
        (time.monotonic()) has passed, including after a rate-limiter or 429 wait. The
        outcome of the last attempt is kept per thread: self._local.status (HTTP status,
        None for a network error, 'deadline') and self._local.message (error message).
        """
        url = f"{self.BASE_URL}{endpoint}"
        self._local.message = ''
        for attempt in range(self.MAX_RETRIES + 1):
            self.rate_limiter.wait_if_needed()
            if deadline is not None and time.monotonic() >= deadline:
                self._local.status = 'deadline'
                return None
            try:
                response = requests.get(url, headers=self.headers, params=params, timeout=30)
            except requests.exceptions.RequestException as e:
                self._local.status = None
                print(f"Request error: {e}")
                return None
            self._local.status = response.status_code
            if response.status_code == 200:
                return response.json()
            if response.status_code != 429:
                try:
                    self._local.message = str((response.json() or {}).get('message', ''))
                except ValueError:
                    self._local.message = ''
                print(f"API error {response.status_code}: {response.text[:200]}")
                return None
            wait = self.RETRY_BASE_SECONDS * 2 ** attempt
            if attempt == self.MAX_RETRIES or (deadline is not None and time.monotonic() + wait >= deadline):
                break
            print(f"Rate limited, waiting {wait}s...")
            time.sleep(wait)
        print("Rate limited; giving up on this request")
        return None

    def iter_trade_pages(self, symbol: str, start: datetime, end: datetime, page_limit: int = 10000,
                         deadline: Optional[float] = None):
        """
        Yield pages of SIP trades in [start, end), oldest first, following next_page_token.

        Yields (trades, status): 'ok' for a page read, 'last' for the final page (no page
        token left), or, ending the iteration, 'rejected' (Alpaca rejected the symbol itself
        on the first page), 'deadline' (budget spent before sending) or 'error'.
        Pages are requested lazily, so a caller that stops iterating requests no more.
        """
        endpoint = f"/v2/stocks/{symbol}/trades"
        params = {
            'start': format_ts(start),
            'end': format_ts(end),
            'limit': page_limit,
            'sort': 'asc',
            'feed': 'sip',
        }
        first_page = True
        while True:
            response = self._request(endpoint, params, deadline)
            if response is None:
                status = getattr(self._local, 'status', None)
                # Alpaca answers a symbol it cannot parse with 400 {"message": "invalid
                # symbol: ..."} (an unknown but well-formed symbol is a 200 with no trades).
                # Only that, on the first page, means the symbol has nothing to read; a bad
                # shared parameter or a failed continuation page is an error, retried next run.
                if status == 'deadline':
                    yield [], 'deadline'
                elif first_page and status in (400, 404, 422) and \
                        getattr(self._local, 'message', '').lower().startswith('invalid symbol'):
                    yield [], 'rejected'
                else:
                    yield [], 'error'
                return
            first_page = False
            token = response.get('next_page_token')
            yield response.get('trades') or [], 'ok' if token else 'last'
            if not token:
                return
            params = {**params, 'page_token': token}

    def get_quote_at(self, symbol: str, timestamp: str, lookback_seconds: int = 10,
                     deadline: Optional[float] = None) -> Tuple[Optional[Dict], bool]:
        """
        The last SIP quote at or before `timestamp` (Alpaca RFC-3339, nanoseconds kept),
        looking back at most `lookback_seconds`.

        Returns (quote or None, status): status is 'ok', 'deadline' (budget spent before
        sending) or 'error'.
        """
        endpoint = f"/v2/stocks/{symbol}/quotes"
        params = {
            # Both bounds keep the trade's nanoseconds, so a quote in the same microsecond
            # but before the trade is found, and the lookback is exactly lookback_seconds.
            'start': shift_ts(timestamp, -lookback_seconds),
            'end': timestamp,
            'limit': 1,
            'sort': 'desc',
            'feed': 'sip',
        }
        response = self._request(endpoint, params, deadline)
        if response is None:
            return None, 'deadline' if getattr(self._local, 'status', None) == 'deadline' else 'error'
        quotes = response.get('quotes') or []
        return (quotes[0] if quotes else None), 'ok'


# =============================================================================
# TRADE PROCESSING
# =============================================================================

def scan_ticker(client: 'AlpacaStockClient', ticker: str, session: SessionFile,
                available_until: datetime, deadline: float, config: Dict) -> Dict:
    """
    Read one ticker's unread trades for one session and return qualifying candidates.

    Candidates are ordinary trades (see session_store.EXCLUDED_CONDITIONS) worth at least
    thresholds.minimum_value. The returned cursor is where the next run should resume:
    the read end when the last page was read, else the last trade timestamp read.
    `complete` is set only when the last page up to the session window end was read.
    Nothing is sent once `deadline` (time.monotonic()) has passed; that is a budget cut.
    """
    result = {'ticker': ticker, 'candidates': [], 'closing_prints': [], 'invalidated': [], 'cursor': None,
              'raw_trades': 0, 'pages': 0, 'requested': False, 'finished': False, 'complete': False,
              'rejected': False, 'error': False}
    alpaca_ticker = convert_ticker_for_alpaca(ticker)
    if alpaca_ticker is None:
        # Deliberately skipped symbol: mark the session read so it can complete.
        result.update(finished=True, complete=True, cursor=format_ts(session.window[1]))
        return result
    window = fetch_window(session, ticker, available_until)
    if window is None:
        result['finished'] = True
        return result
    start, end = window
    if time.monotonic() >= deadline:
        return result  # queued behind the budget: untouched, counted as cut
    min_value = config['thresholds']['minimum_value']
    page_limit = config['collection'].get('page_limit', 10000)

    result['requested'] = True
    last_ts = None
    for trades, status in client.iter_trade_pages(alpaca_ticker, start, end, page_limit, deadline):
        if status == 'rejected':
            result['rejected'] = True
            break
        if status == 'error':
            result['error'] = True
            break
        if status == 'deadline':
            result['requested'] = result['pages'] > 0  # nothing sent: a budget cut, not an attempt
            break
        result['pages'] += 1
        result['raw_trades'] += len(trades)
        for trade in trades:
            # A canceled or incorrect row, and the key a correction reuses, retire any
            # stored copy before the row itself is considered.
            if is_invalidated(trade) or trade.get('u') == 'corrected':
                result['invalidated'].append(trade_key(trade))
            if is_invalidated(trade):
                continue
            if is_closing_print(trade):
                result['closing_prints'].append(trade)
            value = (trade.get('s') or 0) * (trade.get('p') or 0)
            if value >= min_value and is_countable_trade(trade):
                result['candidates'].append(compact_trade(trade, value))
        if trades:
            last_ts = trades[-1].get('t')
        if status == 'last':
            result['finished'] = True
            break
        if time.monotonic() >= deadline:
            break

    if result['finished']:
        result['cursor'] = format_ts(end)
        result['complete'] = end >= session.window[1]
    elif last_ts:
        # Resume at the last timestamp read (inclusive); trade-id dedupe drops the overlap.
        result['cursor'] = last_ts
    return result


def trade_record(ticker: str, stored: Dict) -> Dict:
    """Expand a stored trade into the record the output builders use."""
    direction = stored.get('dir') or 'UNKNOWN'
    exchange = stored.get('x', '')
    return {
        'ticker': ticker,
        'timestamp': stored.get('t'),
        'price': stored.get('p'),
        'shares': stored.get('s'),
        'value': stored.get('v'),
        'exchange': exchange,
        'is_dark_pool': exchange == 'D',
        'tape': stored.get('z', ''),
        'direction': direction,
        'direction_confidence': stored.get('conf', 0),
        'direction_basis': stored.get('basis'),
        '_stored': stored,
    }


def apply_unclassifiable_reason(stored: Dict, closing_price: Optional[float], regular_close: Optional[datetime]) -> None:
    """
    Label a stored trade UNKNOWN with its session_store.unclassifiable_reason, without a
    request; or, when a reason no longer applies (the closing price changed), clear that
    label so the trade is classified from a quote. Re-run every collection.
    """
    reason = unclassifiable_reason(stored, closing_price, regular_close)
    if reason:
        if stored.get('basis') != reason:
            stored.update({'dir': 'UNKNOWN', 'conf': 0, 'basis': reason})
    elif stored.get('basis') in UNCLASSIFIABLE_BASES:
        for key in ('dir', 'conf', 'basis'):
            stored.pop(key, None)


def resolve_direction(client: 'AlpacaStockClient', ticker: str, stored: Dict, config: Dict,
                      deadline: Optional[float] = None) -> bool:
    """
    Classify a stored trade against the quote in force when it printed. Returns False when
    it is still unclassified (the request failed or the budget was spent).

    Sets stored 'basis': 'quote' (labelled from a quote) or 'no_quote' (no quote within the
    lookback, or the quote request failed in direction.max_quote_errors runs; the failure
    count is stored as 'qerr').
    """
    alpaca_ticker = convert_ticker_for_alpaca(ticker)
    direction_config = config.get('direction', {})
    quote, status = client.get_quote_at(alpaca_ticker, stored['t'], direction_config.get('quote_lookback_seconds', 10), deadline)
    if status == 'deadline':
        return False
    if status != 'ok':
        stored['qerr'] = stored.get('qerr', 0) + 1
        if stored['qerr'] < direction_config.get('max_quote_errors', 3):
            return False
        quote = None
    info = infer_trade_direction(
        stored.get('p'),
        quote.get('bp') if quote else None,
        quote.get('ap') if quote else None,
        direction_config.get('near_ask_threshold', 0.7),
        direction_config.get('near_bid_threshold', 0.3),
    )
    stored['dir'] = info['direction']
    stored['conf'] = info['confidence']
    stored['basis'] = 'quote' if quote else 'no_quote'
    return True


def apply_dynamic_threshold(trades: List[Dict], ticker: str, config: Dict) -> Tuple[Dict, List[Dict]]:
    """
    Apply dynamic threshold to a ticker's trades.
    
    Args:
        trades: List of trade dictionaries
        ticker: Stock ticker symbol
        config: Configuration dictionary
        
    Returns:
        Tuple of (effective_tier, filtered_trades)
    """
    # Get ticker multiplier
    classifications = config.get('ticker_size', {}).get('classifications', {})
    multipliers = config.get('ticker_size', {}).get('multipliers', {'mid': 1.0})
    multiplier = get_ticker_multiplier(ticker, classifications, multipliers)
    
    # Apply dynamic threshold
    tier, filtered = find_optimal_threshold(
        trades,
        config['thresholds']['tiers'],
        config['thresholds']['target_min'],
        config['thresholds']['target_max'],
        config['thresholds']['hard_max'],
        multiplier
    )
    
    # Add tier classification to each trade
    tier_labels = config.get('tier_labels', {})
    for trade in filtered:
        tier_info = classify_trade_tier(trade['value'], tier_labels)
        trade['tier'] = tier_info['tier']
        trade['tier_label'] = tier_info['label']
        trade['tier_emoji'] = tier_info['emoji']
    
    return tier, filtered


# =============================================================================
# JSON OUTPUT GENERATION
# =============================================================================

def generate_readme_section(config: Dict) -> Dict:
    """Generate the _README section for JSON outputs."""
    return {
        "title": "S&P 500 Stock Whale Trades",
        "description": "Large stock trades in the last complete NYSE sessions (see metadata.lookback_start/lookback_end) for S&P 500 constituents",
        "purpose": "Identify institutional-sized stock trades for sentiment analysis, particularly dark pool activity",
        "data_source": "Alpaca Markets Stock Trades API",
        "methodology": {
            "lookback_days": config['collection']['lookback_trading_days'],
            "lookback_type": "Trading days (excludes weekends and NYSE holidays)",
            "threshold_approach": "Dynamic - starts at the $1M minimum value (scaled by ticker size), steps up the value tiers until <= 10 trades per ticker",
            "threshold_logic": "Trade qualifies if its value (price x shares) >= the tier value and it is an ordinary trade (see metadata.excluded_trade_conditions); share counts are not used",
            "direction_inference": "Lee-Ready algorithm - compares trade price to bid/ask spread",
            "dark_pool_indicator": "Exchange code 'D' = FINRA ADF / Off-Exchange (institutional)",
            "max_trades_per_ticker": config['thresholds']['hard_max']
        },
        "field_descriptions": {
            "ticker": "Stock ticker symbol",
            "shares": "Number of shares in the trade",
            "value": "Dollar value of the trade (price × shares)",
            "is_dark_pool": "True if trade executed on dark pool (Exchange D)",
            "exchange": "Exchange code where trade occurred",
            "tape": "Tape indicator (A=NYSE, B=NYSE Arca/regional, C=NASDAQ)",
            "direction": "Inferred trade direction (BUY/SELL/NEUTRAL, or UNKNOWN when no quote can classify it)",
            "direction_confidence": "Confidence percentage (0-95%) of direction inference",
            "direction_basis": "quote = labelled from the last SIP quote at most quote_lookback_seconds before the trade; UNKNOWN trades: closing_price = extended-hours print at the closing auction price, late_report = reported out of sequence or late (Z/U/L), no_quote = no quote in the lookback",
            "tier": "Size classification (notable/large/whale/mega_whale)",
            "effective_threshold": "The dynamic threshold applied to this ticker"
        },
        "direction_interpretation": {
            "BUY": "Trade executed at/above ask - aggressive buyer lifted offer",
            "SELL": "Trade executed at/below bid - aggressive seller hit bid",
            "NEUTRAL": "Trade at midpoint - direction unclear",
            "UNKNOWN": "No valid quote to classify against (see direction_basis); counted as neutral",
            "buy_sell_ratio": "Ratio > 1 = bullish bias, < 1 = bearish bias"
        },
        "dark_pool_context": config['interpretation']['dark_pool_context'],
        "tier_descriptions": config['interpretation']['tier_descriptions'],
        "update_schedule": "Weekdays hourly at 13:20-22:20 UTC (8:20am-5:20pm EST / 9:20am-6:20pm EDT), plus 01:30 UTC after the 8pm ET close of extended hours"
    }


def _build_top_trades_by_ticker(trades: List[Dict], direction_filter: str, max_tickers: int = 10) -> List[Dict]:
    """
    Build a top trades list with one entry per ticker.
    
    Args:
        trades: List of trade dictionaries
        direction_filter: 'BUY' or 'SELL' to filter by direction
        max_tickers: Maximum number of tickers to include
        
    Returns:
        List of trade summaries, one per ticker
    """
    # Filter by direction
    filtered = [t for t in trades if t.get('direction') == direction_filter]
    
    if not filtered:
        return []
    
    # Group by ticker
    trades_by_ticker = defaultdict(list)
    for t in filtered:
        ticker = t.get('ticker')
        if ticker:
            trades_by_ticker[ticker].append(t)
    
    # Sort trades within each ticker by value (highest first)
    for ticker in trades_by_ticker:
        trades_by_ticker[ticker].sort(key=lambda x: x.get('value', 0), reverse=True)
    
    # Get the highest trade for each ticker
    ticker_max_trades = []
    for ticker, ticker_trades in trades_by_ticker.items():
        if ticker_trades:
            ticker_max_trades.append({
                'ticker': ticker,
                'max_trade': ticker_trades[0],
                'max_value': ticker_trades[0].get('value', 0),
                'all_trades': ticker_trades,
                'trade_count': len(ticker_trades)
            })
    
    # Sort by max value descending
    ticker_max_trades.sort(key=lambda x: x['max_value'], reverse=True)
    
    # Take top N tickers
    top_tickers = ticker_max_trades[:max_tickers]
    
    # Build result
    result = []
    for entry in top_tickers:
        ticker = entry['ticker']
        max_trade = entry['max_trade']
        all_trades = entry['all_trades']
        
        # Count dark pool trades
        dark_pool_trades = [t for t in all_trades if t.get('is_dark_pool')]
        dark_pool_value = sum(t.get('value', 0) for t in dark_pool_trades)
        
        result.append({
            "ticker": ticker,
            "value": max_trade.get('value'),
            "shares": max_trade.get('shares'),
            "price": max_trade.get('price'),
            "timestamp": max_trade.get('timestamp'),
            "is_dark_pool": max_trade.get('is_dark_pool'),
            "tier": max_trade.get('tier_label', max_trade.get('tier')),
            "direction_confidence": max_trade.get('direction_confidence'),
            "sector": get_sector(ticker),
            "industry": get_industry(ticker),
            "sub_industry": get_sub_industry(ticker),
            "total_trades": entry['trade_count'],
            "dark_pool_count": len(dark_pool_trades),
            "dark_pool_value": dark_pool_value,
            "total_ticker_value": sum(t.get('value', 0) for t in all_trades)
        })
    
    return result


def build_summary_json(all_trades: Dict[str, List[Dict]], 
                       metadata: Dict, config: Dict) -> Dict:
    """
    Build the summary JSON output.
    
    Args:
        all_trades: Dictionary mapping ticker to list of whale trades
        metadata: Collection metadata
        config: Configuration dictionary
        
    Returns:
        Summary JSON dictionary
    """
    # Flatten all trades
    flat_trades = []
    for ticker_trades in all_trades.values():
        flat_trades.extend(ticker_trades)
    
    # No whale trades is a valid result: it gets the same shape, with zero totals.
    high_conf_threshold = config.get('direction', {}).get('high_confidence_threshold', 80)
    
    # Calculate overall sentiment
    overall_sentiment = calculate_sentiment(flat_trades, high_conf_threshold)
    
    # Separate dark pool trades
    dark_pool_trades = [t for t in flat_trades if t.get('is_dark_pool')]
    lit_trades = [t for t in flat_trades if not t.get('is_dark_pool')]
    
    # Dark pool sentiment
    dark_pool_sentiment = calculate_dark_pool_sentiment(dark_pool_trades, high_conf_threshold)
    
    # Lit exchange sentiment
    lit_sentiment = calculate_sentiment(lit_trades, high_conf_threshold)
    
    # Sector sentiment
    trades_by_ticker = {ticker: trades for ticker, trades in all_trades.items()}
    sector_sentiment = calculate_sector_sentiment(trades_by_ticker, None, high_conf_threshold)
    
    # Sort sectors by total value
    sorted_sectors = sorted(
        sector_sentiment.items(),
        key=lambda x: x[1]['buy_value'] + x[1]['sell_value'],
        reverse=True
    )
    
    # Build sector details
    sector_details = {}
    for sector, sentiment in sorted_sectors:
        if sentiment['trade_count'] > 0:
            sector_details[sector] = {
                "sentiment": sentiment['direction'],
                "high_confidence_sentiment": sentiment['high_confidence_direction'],
                "buy_value": sentiment['buy_value'],
                "sell_value": sentiment['sell_value'],
                "net_value": sentiment['net_value'],
                "buy_sell_ratio": sentiment['buy_sell_ratio'],
                "buy_count": sentiment['buy_count'],
                "sell_count": sentiment['sell_count'],
                "trade_count": sentiment['trade_count'],
                "ticker_count": sentiment['ticker_count']
            }
    
    # Tier breakdown
    # Every tier is present, with zeros when it has no trades (the website reads all four).
    tier_counts = defaultdict(lambda: {'count': 0, 'value': 0, 'dark_pool_count': 0})
    for tier in config.get('tier_labels', {}):
        tier_counts[tier]
    for trade in flat_trades:
        tier = trade.get('tier', 'unknown')
        tier_counts[tier]['count'] += 1
        tier_counts[tier]['value'] += trade.get('value', 0)
        if trade.get('is_dark_pool'):
            tier_counts[tier]['dark_pool_count'] += 1
    
    # Exchange breakdown
    exchange_counts = defaultdict(lambda: {'count': 0, 'value': 0})
    exchange_names = config.get('exchange_names', {})
    for trade in flat_trades:
        exchange = trade.get('exchange', 'Unknown')
        exchange_counts[exchange]['count'] += 1
        exchange_counts[exchange]['value'] += trade.get('value', 0)
    
    # Add exchange names
    exchange_breakdown = {}
    for exchange, data in sorted(exchange_counts.items(), key=lambda x: x[1]['value'], reverse=True):
        exchange_breakdown[exchange] = {
            **data,
            'name': exchange_names.get(exchange, exchange),
            'is_dark_pool': exchange == 'D'
        }
    
    # Top bullish trades (one per ticker)
    top_bullish = _build_top_trades_by_ticker(flat_trades, 'BUY', 10)
    
    # Top bearish trades (one per ticker)
    top_bearish = _build_top_trades_by_ticker(flat_trades, 'SELL', 10)
    
    # Dark pool totals
    dark_pool_value = sum(t.get('value', 0) for t in dark_pool_trades)
    lit_value = sum(t.get('value', 0) for t in lit_trades)
    total_value = dark_pool_value + lit_value
    
    return {
        "_README": generate_readme_section(config),
        "metadata": metadata,
        "overall_sentiment": {
            "direction": overall_sentiment['direction'],
            "high_confidence_direction": overall_sentiment['high_confidence_direction'],
            "buy_value": overall_sentiment['buy_value'],
            "sell_value": overall_sentiment['sell_value'],
            "net_value": overall_sentiment['net_value'],
            "buy_sell_ratio": overall_sentiment['buy_sell_ratio'],
            "buy_count": overall_sentiment['buy_count'],
            "sell_count": overall_sentiment['sell_count'],
            "total_whale_trades": len(flat_trades),
            "hc_buy_count": overall_sentiment['hc_buy_count'],
            "hc_sell_count": overall_sentiment['hc_sell_count'],
            "hc_buy_value": overall_sentiment['hc_buy_value'],
            "hc_sell_value": overall_sentiment['hc_sell_value'],
            "hc_net_value": overall_sentiment['hc_net_value']
        },
        "dark_pool_sentiment": {
            "description": "Dark pool trades (Exchange D) - typically institutional block trades",
            "direction": dark_pool_sentiment['direction'],
            "high_confidence_direction": dark_pool_sentiment['high_confidence_direction'],
            "trade_count": len(dark_pool_trades),
            "total_value": dark_pool_value,
            "pct_of_whale_volume": round(dark_pool_value / total_value * 100, 1) if total_value > 0 else 0,
            "buy_value": dark_pool_sentiment['buy_value'],
            "sell_value": dark_pool_sentiment['sell_value'],
            "net_value": dark_pool_sentiment['net_value'],
            "buy_sell_ratio": dark_pool_sentiment['buy_sell_ratio'],
            "hc_buy_value": dark_pool_sentiment['hc_buy_value'],
            "hc_sell_value": dark_pool_sentiment['hc_sell_value'],
            "hc_net_value": dark_pool_sentiment['hc_net_value']
        },
        "lit_exchange_sentiment": {
            "description": "Lit exchange trades (public exchanges)",
            "direction": lit_sentiment['direction'],
            "high_confidence_direction": lit_sentiment['high_confidence_direction'],
            "trade_count": len(lit_trades),
            "total_value": lit_value,
            "pct_of_whale_volume": round(lit_value / total_value * 100, 1) if total_value > 0 else 0,
            "buy_value": lit_sentiment['buy_value'],
            "sell_value": lit_sentiment['sell_value'],
            "net_value": lit_sentiment['net_value'],
            "buy_sell_ratio": lit_sentiment['buy_sell_ratio']
        },
        "top_bullish_trades": {
            "description": "Top 10 tickers with largest BUY activity (one per ticker)",
            "trades": top_bullish
        },
        "top_bearish_trades": {
            "description": "Top 10 tickers with largest SELL activity (one per ticker)",
            "trades": top_bearish
        },
        "tier_breakdown": dict(tier_counts),
        "exchange_breakdown": exchange_breakdown,
        "sector_sentiment": sector_details,
        "top_sectors": [s[0] for s in sorted_sectors[:5] if s[1]['trade_count'] > 0]
    }


def build_trades_json(all_trades: Dict[str, List[Dict]], 
                      ticker_thresholds: Dict[str, Dict],
                      metadata: Dict, config: Dict) -> Dict:
    """
    Build the trades JSON output.
    
    Args:
        all_trades: Dictionary mapping ticker to list of whale trades
        ticker_thresholds: Dictionary mapping ticker to effective threshold
        metadata: Collection metadata
        config: Configuration dictionary
        
    Returns:
        Trades JSON dictionary
    """
    high_conf_threshold = config.get('direction', {}).get('high_confidence_threshold', 80)
    
    # Build by_ticker section
    by_ticker = {}
    
    for ticker, trades in sorted(all_trades.items()):
        if not trades:
            continue
        
        sentiment = calculate_sentiment(trades, high_conf_threshold)
        
        # Dark pool stats
        dark_pool_trades = [t for t in trades if t.get('is_dark_pool')]
        dark_pool_value = sum(t.get('value', 0) for t in dark_pool_trades)
        total_value = sum(t.get('value', 0) for t in trades)
        
        # Sort trades by value descending
        sorted_trades = sorted(trades, key=lambda x: x['value'], reverse=True)
        
        # Compact trade format
        compact_trades = []
        for t in sorted_trades:
            compact_trade = {
                "timestamp": t.get('timestamp'),
                "price": t.get('price'),
                "shares": t.get('shares'),
                "value": t.get('value'),
                "exchange": t.get('exchange'),
                "is_dark_pool": t.get('is_dark_pool'),
                "direction": t.get('direction'),
                "direction_confidence": t.get('direction_confidence'),
                "direction_basis": t.get('direction_basis'),
                "tier": t.get('tier_label', t.get('tier'))
            }
            compact_trades.append(compact_trade)
        
        threshold = ticker_thresholds.get(ticker, {})
        
        by_ticker[ticker] = {
            "sentiment": sentiment['direction'],
            "high_confidence_sentiment": sentiment['high_confidence_direction'],
            "buy_value": sentiment['buy_value'],
            "sell_value": sentiment['sell_value'],
            "net_value": sentiment['net_value'],
            "buy_sell_ratio": sentiment['buy_sell_ratio'],
            "trade_count": len(trades),
            "dark_pool_count": len(dark_pool_trades),
            "dark_pool_value": dark_pool_value,
            "dark_pool_pct": round(dark_pool_value / total_value * 100, 1) if total_value > 0 else 0,
            "sector": get_sector(ticker),
            "industry": get_industry(ticker),
            "sub_industry": get_sub_industry(ticker),
            "effective_threshold": {
                "shares": threshold.get('shares', config['thresholds']['minimum_shares']),
                "value": threshold.get('value', config['thresholds']['minimum_value'])
            },
            "trades": compact_trades
        }
    
    return {
        "_README": {
            "title": "S&P 500 Stock Whale Trades - Per-Ticker Details",
            "description": "Individual whale trades grouped by ticker with sentiment analysis",
            "dark_pool_note": "is_dark_pool=true indicates institutional off-exchange trade"
        },
        "metadata": metadata,
        "by_ticker": by_ticker
    }


# =============================================================================
# MAIN COLLECTION LOGIC
# =============================================================================

def collect_whale_trades(tickers: List[str], config: Dict, store: SessionStore,
                         now: Optional[datetime] = None, verbose: bool = True) -> Tuple[Dict, Dict, Dict]:
    """
    Advance the session store and build the multi-session whale view.

    1. For each recent session not yet read to its end, read every ticker forward from its
       cursor (until the scan budget runs out) and keep its largest qualifying trades.
    2. Select each ticker's whale trades across the last lookback_trading_days sessions.
    3. Label trades no quote can classify (closing-price prints, late reports), then classify
       the rest that have no direction yet against the quote at print time.

    Returns (all_trades, ticker_thresholds, metadata).
    """
    api_key = os.getenv('ALPACA_API_KEY') or os.getenv('APCA-API-KEY-ID')
    api_secret = os.getenv('ALPACA_API_SECRET') or os.getenv('APCA-API-SECRET-KEY')
    if not api_key or not api_secret:
        raise ValueError("Missing Alpaca API credentials. Set ALPACA_API_KEY and ALPACA_API_SECRET environment variables.")

    collection = config['collection']
    rate_limiter = RateLimiter(config['rate_limiting']['max_requests_per_minute'])
    client = AlpacaStockClient(api_key, api_secret, rate_limiter)

    now = now or datetime.now(timezone.utc)
    started = time.monotonic()
    scan_deadline = started + collection.get('scan_budget_minutes', 20) * 60
    run_deadline = started + collection.get('run_budget_minutes', 28) * 60
    # Basic plan: SIP data only once it is 15 minutes old.
    available_until = now - timedelta(minutes=collection.get('sip_delay_minutes', 16))
    lookback = collection['lookback_trading_days']
    keep_per_ticker = max(collection.get('keep_per_ticker', 25), config['thresholds']['hard_max'])
    workers = config['rate_limiting'].get('workers', 4)

    regular_closes = get_nyse_regular_closes(now - timedelta(days=lookback * 2 + 20), now)
    trading_days = sorted(regular_closes)
    sessions = recent_sessions(trading_days, now, lookback)
    session_files = {d: store.load(d) for d in sessions}

    if verbose:
        print(f"\n{'='*60}\nStock Whale Collector\n{'='*60}")
        print(f"Tickers: {len(tickers)} | Sessions: {', '.join(d.isoformat() for d in sessions)}")
        print(f"SIP data available until {format_ts(available_until)}")

    # 1. Scan.
    raw_trades = 0
    pages = 0
    errors = set()
    unfinished = set()
    attempts = 0
    successes = 0  # ticker-session reads that read at least one page without an error
    rejected = []  # (session, ticker): symbols Alpaca rejected as invalid
    # Newest first: today's session stays current while older ones backfill with what is left.
    for session_date in reversed(sessions):
        session = session_files[session_date]
        if session.is_complete(tickers):
            continue
        # Least-recently-read tickers first, so a budget cut falls on the ones read last time.
        order = sorted(tickers, key=lambda t: session.tickers.get(t, TickerSession()).covered_through or '')
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(scan_ticker, client, t, session, available_until, scan_deadline, config)
                       for t in order]
            for future in as_completed(futures):
                result = future.result()
                ticker_session = session.ticker(result['ticker'])
                ticker_session.remove_trades(result['invalidated'])
                ticker_session.add_trades(result['candidates'], keep_per_ticker)
                for trade in result['closing_prints']:
                    ticker_session.note_closing_print(trade)
                if result['cursor']:
                    ticker_session.covered_through = result['cursor']
                ticker_session.complete = ticker_session.complete or result['complete']
                raw_trades += result['raw_trades']
                pages += result['pages']
                attempts += result['requested']
                successes += result['requested'] and result['pages'] > 0 and not result['error']
                if result['rejected']:
                    rejected.append((session, result['ticker']))
                elif result['error']:
                    errors.add(result['ticker'])
                elif not result['finished']:
                    unfinished.add(result['ticker'])
        store.save(session)
        if verbose:
            print(f"Session {session_date}: read {pages:,} pages so far; "
                  f"{len(unfinished)} tickers cut by the budget, {len(errors)} with request errors")

    # An Alpaca outage: every read failed. Fail before anything is published over the last
    # good view. Partial progress (any successful read) still publishes.
    assert_enough_succeeded(successes, attempts, label="stockwhales scan")

    # A symbol Alpaca rejects as invalid has nothing to read, so its session is marked read.
    # Many rejections at once mean a bad request, not bad symbols: fail and keep the cursors.
    rejected_tickers = {ticker for _, ticker in rejected}
    # One invalid symbol is tolerated; more than 3, or more than 5% of the tickers, is not.
    if len(rejected_tickers) > max(1, min(3, int(0.05 * len(tickers)))):
        print(f"❌ stockwhales scan: Alpaca rejected {len(rejected_tickers)} symbols as invalid "
              f"({', '.join(sorted(rejected_tickers)[:10])}); refusing to mark them read.", file=sys.stderr)
        sys.exit(1)
    for session, ticker in rejected:
        ticker_session = session.ticker(ticker)
        ticker_session.covered_through = format_ts(session.window[1])
        ticker_session.complete = True
        store.save(session)

    # 2. Select across sessions: every complete session, plus the newest one while it is
    # still being read. A partly read older session would understate its activity.
    complete = {d for d in sessions if session_files[d].is_complete(tickers)}
    view = [d for d in sessions if d in complete]
    if sessions and sessions[-1] not in complete and any(
            t.covered_through for t in session_files[sessions[-1]].tickers.values()):
        view.append(sessions[-1])
    all_trades = {}
    ticker_thresholds = {}
    for ticker in tickers:
        records = []
        for d in view:
            ticker_session = session_files[d].tickers.get(ticker, TickerSession())
            session_read = ticker_session.complete
            for stored in ticker_session.trades:
                record = trade_record(ticker, stored)
                record['_closing'] = (ticker_session.closing_price, regular_closes.get(d), session_read)
                records.append(record)
        if not records:
            continue
        threshold, selected = apply_dynamic_threshold(records, ticker, config)
        if selected:
            all_trades[ticker] = selected
            ticker_thresholds[ticker] = threshold

    # 3. Directions. First the free, deterministic labels (closing price, late report),
    # re-checked every run because a session's closing price can first appear or change
    # in a later run. Then quotes for the rest, largest first, within the run budget.
    pending = []
    deferred = 0
    for ticker, records in all_trades.items():
        for record in records:
            stored = record['_stored']
            closing_price, regular_close, session_read = record['_closing']
            apply_unclassifiable_reason(stored, closing_price, regular_close)
            if stored.get('dir'):
                continue
            if closing_price is None and not session_read and is_after_close_print(stored, regular_close):
                # The closing auction print has not been read yet; it decides this trade.
                deferred += 1
                continue
            pending.append((ticker, stored))
    pending.sort(key=lambda item: item[1].get('v', 0), reverse=True)
    resolved = 0
    for ticker, stored in pending:
        if time.monotonic() >= run_deadline:
            break
        if resolve_direction(client, ticker, stored, config, run_deadline):
            resolved += 1
    for session in session_files.values():
        store.save(session)
    for records in all_trades.values():
        for record in records:
            stored = record.pop('_stored')
            record.pop('_closing', None)
            record['direction'] = stored.get('dir') or 'UNKNOWN'
            record['direction_confidence'] = stored.get('conf', 0)
            record['direction_basis'] = stored.get('basis')

    store.prune(trading_days[-collection.get('keep_sessions', 10):])

    covered = view
    session_status = [
        {"date": d.isoformat(), "complete": d in complete, "in_view": d in view,
         "tickers_read": sum(1 for t in session_files[d].tickers.values() if t.covered_through)}
        for d in sessions
    ]
    total_selected = sum(len(v) for v in all_trades.values())
    metadata = {
        "collection_timestamp": now.isoformat(),
        # Session dates actually in the data, not the run time.
        "lookback_start": covered[0].isoformat() if covered else None,
        "lookback_end": covered[-1].isoformat() if covered else None,
        "trading_days": len(covered),
        "sessions": session_status,
        "tickers_scanned": len(tickers),
        "tickers_with_whales": len(all_trades),
        "tickers_skipped": len(errors),
        "tickers_rejected": len(rejected_tickers),
        "tickers_cut_by_budget": len(unfinished),
        "total_raw_trades_scanned": raw_trades,
        "pages_read": pages,
        "total_whale_trades": total_selected,
        "direction_pending": len(pending) - resolved + deferred,
        # Selected trades left UNKNOWN, by direction_basis (closing_price, late_report, no_quote).
        "direction_unknown": dict(sorted(Counter(
            r['direction_basis'] for records in all_trades.values() for r in records
            if r['direction'] == 'UNKNOWN' and r.get('direction_basis')).items())),
        "minimum_value_threshold": config['thresholds']['minimum_value'],
        "excluded_trade_conditions": sorted(EXCLUDED_CONDITIONS),
    }

    if verbose:
        print(f"\nSelected {total_selected:,} whale trades across {len(all_trades)} tickers; "
              f"directions resolved {resolved}, pending {metadata['direction_pending']}")
        print(f"Raw trades read this run: {raw_trades:,} in {pages:,} pages\n{'='*60}\n")

    return all_trades, ticker_thresholds, metadata


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(description='Stock Whale Collector')
    parser.add_argument('--test', action='store_true', help='Test mode with 5 tickers')
    parser.add_argument('--tickers', type=str, help='Comma-separated list of tickers')
    parser.add_argument('--output-dir', type=str, help='Output directory for JSON files')
    parser.add_argument('--quiet', action='store_true', help='Suppress progress output')
    parser.add_argument('--store-dir', type=str,
                        help='Session store directory (deanfi-data stock-whales/sessions). '
                             'Default: stockwhales/sessions next to this script.')
    
    args = parser.parse_args()
    
    # Load configuration
    config = load_config()
    
    # Determine output directory
    if args.output_dir:
        output_dir = Path(args.output_dir)
    else:
        # Default to current script directory (same as optionswhales pattern)
        output_dir = Path(__file__).parent
    
    output_dir.mkdir(parents=True, exist_ok=True)
    
    # Determine tickers to scan
    if args.tickers:
        tickers = dedupe_company_tickers([t.strip().upper() for t in args.tickers.split(',')])
    elif args.test:
        tickers = dedupe_company_tickers(['AAPL', 'MSFT', 'NVDA', 'TSLA', 'GOOGL'])
    else:
        # Get S&P 500 tickers
        tickers = dedupe_company_tickers(get_spx_tickers())
    
    verbose = not args.quiet
    
    store_dir = Path(args.store_dir) if args.store_dir else Path(__file__).parent / "sessions"
    store = SessionStore(store_dir)

    # Collect whale trades
    all_trades, ticker_thresholds, metadata = collect_whale_trades(tickers, config, store, verbose=verbose)
    
    # Build JSON outputs
    summary_json = build_summary_json(all_trades, metadata, config)
    trades_json = build_trades_json(all_trades, ticker_thresholds, metadata, config)
    
    # Save JSON files
    summary_path = output_dir / "stock_whale_summary.json"
    trades_path = output_dir / "stock_whale_trades.json"
    
    with open(summary_path, 'w') as f:
        json.dump(summary_json, f, indent=2, default=str)
    
    with open(trades_path, 'w') as f:
        json.dump(trades_json, f, indent=2, default=str)

    # The publisher replaces the published store with exactly these files, and refuses an
    # artifact whose store does not match this manifest.
    session_files = sorted(p.name for p in store_dir.glob('*.json'))
    with open(output_dir / SESSION_MANIFEST, 'w') as f:
        json.dump({"count": len(session_files), "files": session_files}, f, indent=2)
    
    if verbose:
        print(f"Saved summary to: {summary_path}")
        print(f"Saved trades to: {trades_path}")
        
        # Print summary stats
        print(f"\n{'='*60}")
        print("SUMMARY")
        print(f"{'='*60}")
        
        overall = summary_json.get('overall_sentiment', {})
        print(f"Overall Sentiment: {overall.get('direction', 'N/A')}")
        print(f"  Buy Value: ${overall.get('buy_value', 0):,.0f}")
        print(f"  Sell Value: ${overall.get('sell_value', 0):,.0f}")
        print(f"  Net Value: ${overall.get('net_value', 0):,.0f}")
        
        dark_pool = summary_json.get('dark_pool_sentiment', {})
        print(f"\nDark Pool Sentiment: {dark_pool.get('direction', 'N/A')}")
        print(f"  Trades: {dark_pool.get('trade_count', 0)}")
        print(f"  Value: ${dark_pool.get('total_value', 0):,.0f} ({dark_pool.get('pct_of_whale_volume', 0)}% of whale volume)")
        print(f"  Net Value: ${dark_pool.get('net_value', 0):,.0f}")
        
        print(f"\nTop Sectors: {', '.join(summary_json.get('top_sectors', []))}")
    
    return 0


if __name__ == "__main__":
    sys.exit(main())
