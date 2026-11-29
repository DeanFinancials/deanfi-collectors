#!/usr/bin/env python3
"""
Options Whale Collector

Fetches large OTM options trades ("whale trades") for S&P 500 constituents
using the Alpaca Markets Options API.

Outputs:
- options_whale_summary.json: Aggregate summary data with sector breakdowns
- options_whale_trades.json: Per-ticker whale trades with detailed info

Environment Variables Required:
- ALPACA_API_KEY: Alpaca API Key ID
- ALPACA_API_SECRET: Alpaca API Secret Key

Usage:
    python fetch_options_whales.py                    # Full S&P 500 scan
    python fetch_options_whales.py --test             # Test with 5 tickers
    python fetch_options_whales.py --tickers AAPL,MSFT,NVDA  # Custom tickers
"""

import os
import re
import sys
import json
import argparse
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

import pandas as pd
import requests
import yaml

# Add parent directory to path for shared imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from shared.spx_universe import get_spx_tickers
from shared.sector_mapping import get_sector
from shared.ticker_metadata import get_industry, get_sub_industry
from shared.ticker_utils import dedupe_company_tickers
from shared.market_sessions import last_completed_sessions

from utils import (
    parse_option_symbol,
    calculate_days_to_expiration,
    calculate_moneyness,
    find_optimal_threshold,
    get_ticker_multiplier,
    classify_trade_tier,
    build_trade_flags,
    get_dte_bucket,
    detect_sweeps,
    RateLimiter,
    calculate_sentiment,
    calculate_sector_sentiment,
    BULLISH_CALL_PUT_RATIO,
    BEARISH_CALL_PUT_RATIO,
    aggregate_by_dte_bucket,
    format_currency,
    safe_round,
    convert_ticker_for_alpaca,
    convert_ticker_from_alpaca
)


# =============================================================================
# CONFIGURATION LOADING
# =============================================================================

def load_config() -> Dict:
    """Load configuration from config.yml"""
    config_path = Path(__file__).parent / "config.yml"
    with open(config_path, 'r') as f:
        return yaml.safe_load(f)


# =============================================================================
# ALPACA API CLIENT
# =============================================================================

def _rfc3339(moment: datetime) -> str:
    """Format a datetime as RFC-3339 UTC (naive values are taken as UTC)."""
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return moment.strftime('%Y-%m-%dT%H:%M:%SZ')


class ScanIncomplete(Exception):
    """A ticker's data could not be fetched completely."""


class DeadlineExceeded(ScanIncomplete):
    """The run's internal deadline passed before the scan finished."""


TRANSIENT_STATUS = {429, 500, 502, 503, 504}


class AlpacaOptionsClient:
    """Client for Alpaca Markets Options API.

    Every fetch either returns complete data or raises ScanIncomplete:
    transient failures (429, 5xx, timeouts, connection errors) are retried with
    bounded exponential backoff, and a page that still fails, or a cursor the
    API repeats, makes the whole result incomplete rather than partial.
    """
    
    BASE_URL = "https://data.alpaca.markets"
    # The contracts endpoint lives on the trading API host; paper keys only work on paper-api.
    TRADING_BASE_URL = "https://paper-api.alpaca.markets"
    # Documented maximum page sizes (docs.alpaca.markets): option chain snapshots 1000,
    # option trades 10000, option contracts 10000.
    CHAIN_PAGE_LIMIT = 1000
    TRADES_PAGE_LIMIT = 10000
    CONTRACTS_PAGE_LIMIT = 10000
    
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        rate_limiter: RateLimiter,
        request_timeout_seconds: int = 15,
        retry_attempts: int = 3,
        retry_wait_seconds: int = 5,
        trading_base_url: Optional[str] = None,
        deadline: Optional[float] = None,
    ):
        """
        Initialize Alpaca client.
        
        Args:
            api_key: Alpaca API Key ID
            api_secret: Alpaca API Secret Key
            rate_limiter: RateLimiter instance for rate limiting
            request_timeout_seconds: HTTP request timeout in seconds
            retry_attempts: Retries for transient failures
            retry_wait_seconds: First backoff delay; doubles each retry (max 60s)
            trading_base_url: Host for /v2/options/contracts
            deadline: time.monotonic() value after which requests raise DeadlineExceeded
        """
        self.api_key = api_key
        self.api_secret = api_secret
        self.rate_limiter = rate_limiter
        self.request_timeout_seconds = request_timeout_seconds
        self.retry_attempts = retry_attempts
        self.retry_wait_seconds = retry_wait_seconds
        self.trading_base_url = trading_base_url or self.TRADING_BASE_URL
        self.deadline = deadline
        self.request_count = 0
        self.unqueryable_contracts: Dict[str, int] = {}
        self._count_lock = threading.Lock()
        self.headers = {
            'APCA-API-KEY-ID': api_key,
            'APCA-API-SECRET-KEY': api_secret
        }
    
    def _check_deadline(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise DeadlineExceeded("run deadline reached")

    def _request(self, endpoint: str, params: Dict = None, base_url: Optional[str] = None) -> Dict:
        """
        Make a rate-limited API request, retrying transient failures.
        
        Args:
            endpoint: API endpoint path
            params: Query parameters
            base_url: Host to call; the market data host by default
            
        Returns:
            Response JSON

        Raises:
            ScanIncomplete: the request failed after retries, or was not retryable
            DeadlineExceeded: the run deadline passed
        """
        url = f"{base_url or self.BASE_URL}{endpoint}"
        problem = "no attempt made"
        
        for attempt in range(self.retry_attempts + 1):
            if attempt:
                wait = min(self.retry_wait_seconds * 2 ** (attempt - 1), 60)
                print(f"{problem}; retry {attempt}/{self.retry_attempts} in {wait}s: {endpoint}")
                time.sleep(wait)
            self._check_deadline()
            self.rate_limiter.wait_if_needed()
            with self._count_lock:
                self.request_count += 1

            try:
                response = requests.get(
                    url,
                    headers=self.headers,
                    params=params,
                    timeout=self.request_timeout_seconds,
                )
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                problem = f"request error ({type(e).__name__})"
                continue
            except requests.exceptions.RequestException as e:
                raise ScanIncomplete(f"request error on {endpoint}: {type(e).__name__}") from e

            if response.status_code == 200:
                return response.json()
            problem = f"API error {response.status_code}"
            if response.status_code not in TRANSIENT_STATUS:
                raise ScanIncomplete(f"{problem} on {endpoint}: {response.text[:200]}")

        raise ScanIncomplete(f"{problem} on {endpoint} after {self.retry_attempts} retries")

    def _paged(self, endpoint: str, params: Dict, base_url: Optional[str] = None):
        """
        Yield each page of a paginated endpoint until next_page_token is null.

        Raises ScanIncomplete when a page fails or the API repeats a cursor
        (the result could hold duplicates or miss pages).
        """
        params = dict(params)
        seen_tokens = set()
        while True:
            page = self._request(endpoint, params, base_url=base_url)
            yield page
            token = page.get('next_page_token')
            if not token:
                return
            if token in seen_tokens:
                raise ScanIncomplete(f"repeated page token on {endpoint}")
            seen_tokens.add(token)
            params['page_token'] = token
    
    def get_option_chain(self, underlying: str) -> Dict:
        """
        Fetch every page of the option chain snapshots for an underlying.
        
        Snapshots cover active contracts only; they supply the latest quote
        (used for the open-interest estimate) and latest trade.
        
        Args:
            underlying: Stock ticker symbol
            
        Returns:
            Dictionary of option snapshots keyed by contract symbol
        """
        endpoint = f"/v1beta1/options/snapshots/{underlying}"
        params = {'feed': 'indicative', 'limit': self.CHAIN_PAGE_LIMIT}
        snapshots: Dict = {}
        for page in self._paged(endpoint, params):
            snapshots.update(page.get('snapshots') or {})
        return snapshots

    def get_option_contracts(self, underlying: str, expiration_gte: date,
                             expiration_lte: date) -> List[Dict]:
        """
        Fetch active and inactive (expired) contracts for an underlying.
        
        Args:
            underlying: Stock ticker symbol
            expiration_gte: Earliest expiration date to include
            expiration_lte: Latest expiration date to include (the API
                defaults this to the next weekend, so it is always passed)
            
        Returns:
            Contract objects, one per symbol
        """
        contracts: Dict[str, Dict] = {}
        for status in ('active', 'inactive'):
            params = {
                'underlying_symbols': underlying,
                'status': status,
                'expiration_date_gte': expiration_gte.isoformat(),
                'expiration_date_lte': expiration_lte.isoformat(),
                'limit': self.CONTRACTS_PAGE_LIMIT,
            }
            for page in self._paged("/v2/options/contracts", params, base_url=self.trading_base_url):
                for contract in page.get('option_contracts') or []:
                    if contract.get('symbol'):
                        contracts[contract['symbol']] = contract
        return list(contracts.values())
    
    def count_unqueryable(self, ticker: str, count: int) -> None:
        with self._count_lock:
            self.unqueryable_contracts[ticker] = self.unqueryable_contracts.get(ticker, 0) + count

    def get_option_trades(self, symbols: List[str], start: datetime, end: datetime) -> Dict:
        """
        Fetch every trade for up to 100 option contracts in [start, end].
        
        Args:
            symbols: Option contract symbols (the API takes at most 100)
            start: Start of time range (UTC)
            end: End of time range (UTC, inclusive)
            
        Returns:
            Dictionary mapping symbol to list of trades
        """
        if not symbols:
            return {}
        if len(symbols) > 100:
            raise ValueError("the option trades endpoint takes at most 100 symbols")
        
        params = {
            'symbols': ','.join(symbols),
            'start': _rfc3339(start),
            'end': _rfc3339(end),
            'limit': self.TRADES_PAGE_LIMIT,
        }
        # The limit counts trades across all symbols, so one symbol's trades
        # can span pages; append rather than overwrite. Option trades carry no
        # id, so a trade is identified by all its fields (t has nanoseconds).
        trades: Dict[str, List[Dict]] = defaultdict(list)
        seen = set()
        for page in self._paged("/v1beta1/options/trades", params):
            for symbol, symbol_trades in (page.get('trades') or {}).items():
                for trade in symbol_trades:
                    key = (symbol, trade.get('t'), trade.get('x'), trade.get('p'), trade.get('s'), trade.get('c'))
                    if key not in seen:
                        seen.add(key)
                        trades[symbol].append(trade)
        return dict(trades)
    
    def get_stock_prices(self, symbols: List[str]) -> Dict[str, float]:
        """
        Latest trade price for many stocks, 100 symbols per request.

        One call per 100 tickers instead of one per ticker; symbols without a
        usable price are left out (their scan then fetches its own).
        """
        prices: Dict[str, float] = {}
        for i in range(0, len(symbols), 100):
            response = self._request("/v2/stocks/trades/latest", {'symbols': ','.join(symbols[i:i + 100])})
            for symbol, trade in (response.get('trades') or {}).items():
                price = (trade or {}).get('p') or 0
                if price > 0:
                    prices[symbol] = price
        return prices

    def get_stock_price(self, symbol: str) -> float:
        """
        Get current stock price.
        
        Args:
            symbol: Stock ticker symbol
            
        Returns:
            Latest trade price

        Raises:
            ScanIncomplete: no usable price
        """
        endpoint = f"/v2/stocks/{symbol}/trades/latest"
        
        response = self._request(endpoint)
        price = (response.get('trade') or {}).get('p') or 0
        if price <= 0:
            raise ScanIncomplete(f"no stock price for {symbol}")
        return price


# =============================================================================
# TRADE PROCESSING
# =============================================================================

# Listed equity options expire at most about three years out (LEAPS).
CONTRACT_EXPIRATION_HORIZON_DAYS = 3 * 366


def _may_have_traded(contract: Optional[Dict], snapshot: Optional[Dict], window_start: datetime) -> bool:
    """
    Whether a contract may have trades in the window.

    True when the snapshot's latest trade or the contract's close_price_date
    falls in the window, and when neither signal exists (activity unknown).
    False only when a signal exists and every signal predates the window.
    """
    latest_trade = ((snapshot or {}).get('latestTrade') or {}).get('t')
    if latest_trade:
        try:
            if pd.Timestamp(latest_trade) >= pd.Timestamp(window_start):
                return True
        except (ValueError, TypeError):
            return True  # unparseable: query rather than risk dropping trades
    close_date = (contract or {}).get('close_price_date')
    if close_date and close_date >= window_start.astimezone(timezone.utc).date().isoformat():
        return True
    return snapshot is None and not close_date


# Alpaca's option trades endpoint accepts only symbols whose root is 1-5 letters. Some
# listed contracts (e.g. "1NVDA261218C00699000", where a leading digit marks a FLEX or
# other non-standard series) come back from the contracts endpoint but are rejected by the
# trades endpoint with HTTP 400, which fails the whole 100-symbol batch. They are never
# sent, and the run counts them in metadata.unqueryable_contracts.
TRADES_QUERYABLE_SYMBOL = re.compile(r"[A-Z]{1,5}[0-9]{6}[CP][0-9]{8}")


def contract_terms(contract: Optional[Dict], symbol: str) -> Optional[Dict[str, Any]]:
    """
    Type, strike, expiration and multiplier for a contract.

    Taken from the contracts endpoint's fields, which also cover adjusted
    contracts (roots such as AAPL1) the OCC symbol parser rejects; falls back
    to parsing the symbol for a snapshot-only contract.
    """
    if contract:
        try:
            expiration = datetime.strptime(contract['expiration_date'], '%Y-%m-%d')
            return {
                'type': 'CALL' if contract['type'] == 'call' else 'PUT',
                'strike': float(contract['strike_price']),
                'expiration': expiration,
                'expiration_str': contract['expiration_date'],
                'multiplier': float(contract.get('multiplier') or contract.get('size') or 100),
            }
        except (KeyError, TypeError, ValueError):
            pass
    parsed = parse_option_symbol(symbol)
    if not parsed:
        return None
    return {**parsed, 'multiplier': 100.0}


def select_contracts_to_query(contracts: List[Dict], chain: Dict,
                              window_start: datetime) -> Dict[str, Dict]:
    """
    Choose the contracts whose trades to fetch, mapped to their terms.

    Contracts come from /v2/options/contracts, active and inactive, so
    contracts that expired or were deactivated inside the lookback are
    included; snapshots list active contracts only. A contract is skipped only
    when its activity signals all predate the window.
    """
    by_symbol = {c['symbol']: c for c in contracts if c.get('symbol')}
    selected: Dict[str, Dict] = {}
    for symbol in set(by_symbol) | set(chain):
        contract = by_symbol.get(symbol)
        if not _may_have_traded(contract, chain.get(symbol), window_start):
            continue
        terms = contract_terms(contract, symbol)
        if terms:
            selected[symbol] = terms
    return dict(sorted(selected.items()))


def process_trades_for_ticker(client: AlpacaOptionsClient, ticker: str,
                              window_start: datetime, window_end: datetime,
                              config: Dict, min_premium: float = 0,
                              stock_price: Optional[float] = None) -> List[Dict]:
    """
    Fetch a ticker's OTM option trades in the window at or above min_premium.
    
    Lists the ticker's contracts (including ones that expired or were
    deactivated inside the window), fetches every trade in
    [window_start, window_end], keeps OTM trades whose premium can qualify.
    
    Args:
        client: AlpacaOptionsClient instance
        ticker: Stock ticker symbol (Alpaca form)
        window_start: Open of the first lookback session (UTC)
        window_end: Close of the last lookback session (UTC)
        config: Configuration dictionary
        min_premium: Premium below which a trade can never be a whale
        stock_price: Underlying price if already fetched; else fetched here
        
    Returns:
        OTM trade records

    Raises:
        ScanIncomplete: any request for this ticker failed
    """
    otm_trades = []
    atm_threshold = config['collection']['atm_threshold_pct']
    if not stock_price:
        stock_price = client.get_stock_price(ticker)
    
    first_session = window_start.astimezone(timezone.utc).date()
    contract_list = client.get_option_contracts(
        ticker,
        expiration_gte=first_session,
        expiration_lte=first_session + timedelta(days=CONTRACT_EXPIRATION_HORIZON_DAYS),
    )
    chain = client.get_option_chain(ticker)
    contracts = select_contracts_to_query(contract_list, chain, window_start)
    if not contracts:
        return []
    
    # Extract open interest from chain for vol/OI calculations
    chain_oi = {}
    for symbol, snap in chain.items():
        if 'latestQuote' in snap:
            # Estimate OI from quote size (Alpaca doesn't provide OI directly)
            quote = snap['latestQuote']
            chain_oi[symbol] = quote.get('bs', 0) + quote.get('as', 0)
    
    # Fetch trades in batches; adjusted contracts can't be queried (see TRADES_QUERYABLE_SYMBOL)
    symbols = [s for s in contracts if TRADES_QUERYABLE_SYMBOL.fullmatch(s)]
    unqueryable = len(contracts) - len(symbols)
    if unqueryable:
        client.count_unqueryable(ticker, unqueryable)
        print(f"  {ticker}: {unqueryable} contract(s) with symbols Alpaca's trades endpoint does not support, skipped")
    batch_size = min(config['rate_limiting']['options_batch_size'], 100)
    
    for i in range(0, len(symbols), batch_size):
        batch_trades = client.get_option_trades(symbols[i:i + batch_size], window_start, window_end)
        for contract_symbol, trades in batch_trades.items():
            terms = contracts.get(contract_symbol)
            if not terms:
                continue
            for trade in trades:
                size = trade.get('s', 0)
                price = trade.get('p', 0)
                if size <= 0 or price <= 0:
                    continue
                premium = size * price * terms['multiplier']
                if premium < min_premium:
                    continue  # can never pass the lowest threshold tier
                itm_status, moneyness_pct = calculate_moneyness(
                    stock_price, terms['strike'], terms['type'], atm_threshold
                )
                if itm_status != 'OTM':
                    continue
                timestamp = trade.get('t', '')
                dte = calculate_days_to_expiration(terms['expiration'], timestamp)
                oi = chain_oi.get(contract_symbol, 0)
                vol_oi_ratio = size / oi if oi > 0 else None
                flags = build_trade_flags(
                    vol_oi_ratio, dte,
                    config['interpretation']['vol_oi_flags']['high_threshold'],
                    config['interpretation']['vol_oi_flags']['notable_threshold']
                )
                otm_trades.append({
                    'contract': contract_symbol,
                    'underlying': ticker,
                    'type': terms['type'],
                    'strike': terms['strike'],
                    'expiration': terms['expiration_str'],
                    'dte': dte,
                    'timestamp': timestamp,
                    'exchange': trade.get('x', ''),
                    'contracts': size,
                    'price': price,
                    'premium': premium,
                    'notional': size * terms['strike'] * terms['multiplier'],
                    'stock_price': stock_price,
                    'moneyness': itm_status,
                    'moneyness_pct': safe_round(moneyness_pct, 2),
                    'vol_oi_pct': safe_round(vol_oi_ratio * 100, 1) if vol_oi_ratio else None,
                    'sentiment': 'BULLISH' if terms['type'] == 'CALL' else 'BEARISH',
                    'flags': flags,
                    'is_sweep': False,
                    'sweep_id': None
                })
    
    return otm_trades


def apply_dynamic_threshold(trades: List[Dict], ticker: str, config: Dict) -> Tuple[int, List[Dict]]:
    """
    Apply dynamic threshold to a ticker's trades.
    
    Args:
        trades: List of trade dictionaries
        ticker: Stock ticker symbol
        config: Configuration dictionary
        
    Returns:
        Tuple of (effective_threshold, filtered_trades)
    """
    # Get ticker multiplier
    multiplier = get_ticker_multiplier(
        ticker,
        config['ticker_size'].get('classifications', {}),
        config['ticker_size']['multipliers']
    )
    
    # Apply dynamic threshold
    threshold, filtered = find_optimal_threshold(
        trades,
        config['thresholds']['tiers'],
        config['thresholds']['target_min'],
        config['thresholds']['target_max'],
        config['thresholds']['hard_max'],
        multiplier
    )
    
    # Add tier classification to each trade
    for trade in filtered:
        tier_info = classify_trade_tier(trade['premium'], config['thresholds']['tiers'], multiplier)
        trade['tier'] = tier_info['tier']
        trade['tier_label'] = tier_info['label']
        trade['tier_emoji'] = tier_info['emoji']
    
    return threshold, filtered


# =============================================================================
# JSON OUTPUT GENERATION
# =============================================================================

def generate_readme_section(config: Dict) -> Dict:
    """Generate the _README section for JSON outputs."""
    return {
        "title": "S&P 500 Options Whale Trades",
        "description": f"Large OTM options trades detected over the last {config['collection']['lookback_trading_days']} completed trading sessions for S&P 500 constituents",
        "purpose": "Identify institutional-sized options bets for sentiment analysis and trade ideas",
        "data_source": "Alpaca Markets Options API",
        "methodology": {
            "lookback_days": config['collection']['lookback_trading_days'],
            "lookback_type": "Last completed NYSE sessions (a session counts once it has closed), from the first session's open to the last session's close",
            "contract_universe": "All contracts listed for the ticker, including contracts that expired or were deactivated inside the lookback, except symbols Alpaca's trades endpoint does not support (non-standard roots such as 1NVDA; counted in metadata.unqueryable_contracts)",
            "moneyness_filter": f"OTM only (more than {config['collection']['atm_threshold_pct']:g}% out of the money)",
            "threshold_approach": "Dynamic - starts at $100K minimum, steps up until <= 10 trades per ticker",
            "big_whale_definition": "Premium >= $250K",
            "threshold_tiers": [format_currency(t) for t in config['thresholds']['tiers'][:6]],
            "max_trades_per_ticker": config['thresholds']['hard_max']
        },
        "field_descriptions": {
            "contract": "OCC option symbol (e.g., MS260116C00180000)",
            "premium": "Total premium paid = price × contract multiplier (100 for standard contracts) × contracts",
            "notional": "Notional value controlled = strike × 100 × contracts",
            "dte": "Calendar days from the trade date (New York) to expiration",
            "moneyness_pct": "How far OTM the option is (negative = OTM)",
            "vol_oi_pct": "Trade size as percentage of estimated open interest",
            "is_sweep": "True if trade is part of a detected sweep order",
            "sweep_id": "Identifier linking trades in the same sweep",
            "effective_threshold": "The dynamic threshold applied to this ticker"
        },
        "sentiment_interpretation": {
            "BULLISH": f"call_put_ratio > {BULLISH_CALL_PUT_RATIO:g} (call premium outweighs put premium), or call premium with no put premium",
            "BEARISH": f"call_put_ratio < {BEARISH_CALL_PUT_RATIO:g} (put premium outweighs call premium)",
            "NEUTRAL": f"call_put_ratio from {BEARISH_CALL_PUT_RATIO:g} to {BULLISH_CALL_PUT_RATIO:g} inclusive, or no premium",
            "call_put_ratio": "Call premium / put premium; null when there is no put premium (call-only or no trades)",
            "scope": "Same rule for overall, big whale, sector, per-ticker and sweep sentiment; individual trades are BULLISH (calls) or BEARISH (puts)"
        },
        "tier_descriptions": config['interpretation']['tier_descriptions'],
        "dte_bucket_descriptions": config['interpretation']['dte_buckets'],
        "update_schedule": "Weekdays at 21:15 UTC, after the close (4:15 PM EST / 5:15 PM EDT)"
    }


def _build_top_trades_by_ticker(trades: List[Dict], max_tickers: int = 10) -> List[Dict]:
    """
    Build a top trades list with one entry per ticker.
    
    For each ticker, shows its largest trade and counts how many additional
    trades it has above the next ticker's highest trade threshold.
    
    This prevents one heavily-traded ticker from dominating the top 10 while
    still conveying the depth of activity on that ticker.
    
    Args:
        trades: List of trade dictionaries (all same type - calls or puts)
        max_tickers: Maximum number of tickers to include
        
    Returns:
        List of trade summaries, one per ticker
    """
    if not trades:
        return []
    
    # Group trades by ticker and sort each group by premium descending
    trades_by_ticker = defaultdict(list)
    for t in trades:
        ticker = t.get('underlying')
        if ticker:
            trades_by_ticker[ticker].append(t)
    
    # Sort trades within each ticker by premium (highest first)
    for ticker in trades_by_ticker:
        trades_by_ticker[ticker].sort(key=lambda x: x.get('premium', 0), reverse=True)
    
    # Get the highest trade for each ticker and sort tickers by their max premium
    ticker_max_trades = []
    for ticker, ticker_trades in trades_by_ticker.items():
        if ticker_trades:
            ticker_max_trades.append({
                'ticker': ticker,
                'max_trade': ticker_trades[0],
                'max_premium': ticker_trades[0].get('premium', 0),
                'all_trades': ticker_trades
            })
    
    # Sort by max premium descending
    ticker_max_trades.sort(key=lambda x: x['max_premium'], reverse=True)
    
    # Take top N tickers
    top_tickers = ticker_max_trades[:max_tickers]
    
    # Build result with additional trade counts
    result = []
    for i, entry in enumerate(top_tickers):
        ticker = entry['ticker']
        max_trade = entry['max_trade']
        all_trades = entry['all_trades']
        
        # Determine threshold: next ticker's highest trade, or 0 if last
        if i + 1 < len(top_tickers):
            next_threshold = top_tickers[i + 1]['max_premium']
        else:
            # For the last ticker, use half of its own max as threshold
            # or a minimum sensible value
            next_threshold = min(entry['max_premium'] * 0.5, 100000)
        
        # Count additional trades above the threshold
        additional_above_threshold = sum(
            1 for t in all_trades[1:]  # Skip the first (shown) trade
            if t.get('premium', 0) > next_threshold
        )
        
        # Total premium for this ticker
        total_ticker_premium = sum(t.get('premium', 0) for t in all_trades)
        
        result.append({
            "ticker": ticker,
            "contract": max_trade.get('contract'),
            "strike": max_trade.get('strike'),
            "expiration": max_trade.get('expiration'),
            "dte": max_trade.get('dte'),
            "premium": max_trade.get('premium'),
            "contracts": max_trade.get('contracts'),
            "tier": max_trade.get('tier_label', max_trade.get('tier')),
            "sector": get_sector(ticker),
            "industry": get_industry(ticker),
            "sub_industry": get_sub_industry(ticker),
            "total_trades": len(all_trades),
            "additional_above_threshold": additional_above_threshold,
            "threshold_comparison": round(next_threshold, 2),
            "total_ticker_premium": round(total_ticker_premium, 2)
        })
    
    return result


def build_daily_premium(trades: List[Dict], session_dates: List[date]) -> List[Dict]:
    """
    Split whale call and put premium by session, oldest first.

    Sums the same trades as overall_sentiment (every whale trade after the
    per-ticker dynamic threshold), so the rows add up to call_premium_total and
    put_premium_total. A trade's session is its timestamp's New York date. Every
    lookback session gets a row, zeros when it had no trades. The trade window
    runs from the first session's open to the last session's close, so each
    trade falls on a session; a trade dated otherwise still gets its own row so
    the totals hold. A trade without a parseable timezone-aware timestamp
    (Alpaca always sends one) is left out, the only way the rows can fall short.
    """
    days = {d: {"call_premium": 0.0, "put_premium": 0.0, "trade_count": 0} for d in session_dates}
    for trade in trades:
        kind = trade.get('type')
        if kind not in ('CALL', 'PUT'):
            continue  # calculate_sentiment counts only calls and puts
        try:
            stamp = pd.Timestamp(trade.get('timestamp'))
            if pd.isna(stamp):
                continue  # '' and None parse to NaT without raising
            trade_date = stamp.tz_convert('America/New_York').date()
        except (ValueError, TypeError, pd.errors.OutOfBoundsDatetime):
            continue
        day = days.setdefault(trade_date, {"call_premium": 0.0, "put_premium": 0.0, "trade_count": 0})
        day['call_premium' if kind == 'CALL' else 'put_premium'] += trade.get('premium', 0)
        day['trade_count'] += 1
    return [{"date": d.isoformat(), **days[d]} for d in sorted(days)]


def build_summary_json(all_trades: Dict[str, List[Dict]], sweeps: List[Dict], 
                       metadata: Dict, config: Dict,
                       session_dates: Optional[List[date]] = None) -> Dict:
    """
    Build the summary JSON output.
    
    Args:
        all_trades: Dictionary mapping ticker to list of whale trades
        sweeps: List of detected sweeps
        metadata: Collection metadata
        config: Configuration dictionary
        session_dates: Lookback session dates, oldest first (rows of daily_premium)
        
    Returns:
        Summary JSON dictionary
    """
    # Flatten all trades for aggregate calculations
    flat_trades = []
    for ticker_trades in all_trades.values():
        flat_trades.extend(ticker_trades)
    
    # Calculate overall sentiment
    overall_sentiment = calculate_sentiment(flat_trades)
    
    # Calculate big whale sentiment ($250K+)
    big_whale_trades = [t for t in flat_trades if t.get('premium', 0) >= 250000]
    big_whale_sentiment = calculate_sentiment(big_whale_trades)
    
    # Calculate sector sentiment
    trades_by_ticker = {ticker: trades for ticker, trades in all_trades.items()}
    sector_sentiment = calculate_sector_sentiment(trades_by_ticker)
    
    # Sort sectors by total activity
    sorted_sectors = sorted(
        sector_sentiment.items(),
        key=lambda x: x[1]['call_premium'] + x[1]['put_premium'],
        reverse=True
    )
    
    # Build sector details
    sector_details = {}
    for sector, sentiment in sorted_sectors:
        if sentiment['trade_count'] > 0:
            sector_details[sector] = {
                "sentiment": sentiment['direction'],
                "call_premium": sentiment['call_premium'],
                "put_premium": sentiment['put_premium'],
                "call_put_ratio": sentiment['call_put_ratio'],
                "call_count": sentiment['call_count'],
                "put_count": sentiment['put_count'],
                "trade_count": sentiment['trade_count'],
                "ticker_count": sentiment['ticker_count'],
                "net_premium": sentiment['net_premium']
            }
    
    # Calculate DTE breakdown
    dte_breakdown = aggregate_by_dte_bucket(flat_trades)
    
    # Tier breakdown
    tier_counts = defaultdict(lambda: {'count': 0, 'premium': 0})
    for trade in flat_trades:
        tier = trade.get('tier', 'unknown')
        tier_counts[tier]['count'] += 1
        tier_counts[tier]['premium'] += trade.get('premium', 0)
    
    # Sweeps summary
    bullish_sweeps = [s for s in sweeps if s['sentiment'] == 'BULLISH']
    bearish_sweeps = [s for s in sweeps if s['sentiment'] == 'BEARISH']
    
    # Top 10 bullish trades - one per ticker with additional trade count
    top_bullish = _build_top_trades_by_ticker(
        [t for t in flat_trades if t.get('type') == 'CALL'],
        max_tickers=10
    )
    
    # Top 10 bearish trades - one per ticker with additional trade count
    top_bearish = _build_top_trades_by_ticker(
        [t for t in flat_trades if t.get('type') == 'PUT'],
        max_tickers=10
    )
    
    readme = generate_readme_section(config)
    readme["field_descriptions"]["daily_premium"] = (
        "One row per lookback session, oldest first ({date, call_premium, put_premium, trade_count}); "
        "a trade's session is its New York date, sessions without whale trades show zeros, and the rows "
        "sum to overall_sentiment's call_premium_total and put_premium_total (trades without a usable timestamp are skipped)"
    )

    return {
        "_README": readme,
        "metadata": metadata,
        "overall_sentiment": {
            "direction": overall_sentiment['direction'],
            "call_premium_total": overall_sentiment['call_premium'],
            "put_premium_total": overall_sentiment['put_premium'],
            "call_put_ratio": overall_sentiment['call_put_ratio'],
            "call_count": overall_sentiment['call_count'],
            "put_count": overall_sentiment['put_count'],
            "total_whale_trades": len(flat_trades),
            "net_premium": overall_sentiment['net_premium']
        },
        "daily_premium": build_daily_premium(flat_trades, list(session_dates or [])),
        "big_whale_sentiment": {
            "description": "Trades with premium >= $250K",
            "direction": big_whale_sentiment['direction'],
            "call_premium": big_whale_sentiment['call_premium'],
            "put_premium": big_whale_sentiment['put_premium'],
            "call_put_ratio": big_whale_sentiment['call_put_ratio'],
            "trade_count": len(big_whale_trades)
        },
        "top_bullish_trades": {
            "description": "Top 10 tickers with largest call trades (one per ticker, bullish bets)",
            "trades": top_bullish
        },
        "top_bearish_trades": {
            "description": "Top 10 tickers with largest put trades (one per ticker, bearish bets)",
            "trades": top_bearish
        },
        "tier_breakdown": dict(tier_counts),
        "expiration_breakdown": dte_breakdown,
        "sector_sentiment": sector_details,
        "top_sectors": [s[0] for s in sorted_sectors[:5] if s[1]['trade_count'] > 0],
        "sweeps_summary": {
            "total_count": len(sweeps),
            "total_premium": sum(s['total_premium'] for s in sweeps),
            "bullish_count": len(bullish_sweeps),
            "bullish_premium": sum(s['total_premium'] for s in bullish_sweeps),
            "bearish_count": len(bearish_sweeps),
            "bearish_premium": sum(s['total_premium'] for s in bearish_sweeps)
        }
    }


def build_trades_json(all_trades: Dict[str, List[Dict]], 
                      ticker_thresholds: Dict[str, int],
                      sweeps: List[Dict], 
                      metadata: Dict, 
                      config: Dict) -> Dict:
    """
    Build the trades JSON output.
    
    Only stores whale trades (above threshold) - no raw trade data.
    Sweeps are summarized, not stored in full.
    
    Args:
        all_trades: Dictionary mapping ticker to list of whale trades (already filtered)
        ticker_thresholds: Dictionary mapping ticker to effective threshold
        sweeps: List of detected sweeps (from whale trades only)
        metadata: Collection metadata
        config: Configuration dictionary
        
    Returns:
        Trades JSON dictionary
    """
    # Build by_ticker section with per-ticker summaries
    by_ticker = {}
    
    for ticker, trades in sorted(all_trades.items()):
        if not trades:
            continue
        
        sentiment = calculate_sentiment(trades)
        stock_price = trades[0].get('stock_price', 0) if trades else 0
        
        # Get ticker size category
        size_class = config['ticker_size'].get('classifications', {}).get(ticker, 'mid')
        
        # Sort trades by premium descending
        sorted_trades = sorted(trades, key=lambda x: x['premium'], reverse=True)
        
        # Compact trade format - remove verbose fields
        compact_trades = []
        for t in sorted_trades:
            compact_trade = {
                "contract": t.get('contract'),
                "type": t.get('type'),
                "strike": t.get('strike'),
                "expiration": t.get('expiration'),
                "dte": t.get('dte'),
                "premium": t.get('premium'),
                "contracts": t.get('contracts'),
                "tier": t.get('tier_label', t.get('tier')),
                "timestamp": t.get('timestamp'),
            }
            # Only include sweep info if trade is part of a sweep
            if t.get('is_sweep'):
                compact_trade['is_sweep'] = True
                compact_trade['sweep_id'] = t.get('sweep_id')
            compact_trades.append(compact_trade)
        
        by_ticker[ticker] = {
            "sentiment": sentiment['direction'],
            "call_premium": sentiment['call_premium'],
            "put_premium": sentiment['put_premium'],
            "call_put_ratio": sentiment['call_put_ratio'],
            "trade_count": len(trades),
            "stock_price": stock_price,
            "sector": get_sector(ticker),
            "industry": get_industry(ticker),
            "sub_industry": get_sub_industry(ticker),
            "ticker_size": size_class,
            "effective_threshold": ticker_thresholds.get(ticker, config['thresholds']['minimum_threshold']),
            "trades": compact_trades
        }
    
    # Build sweep summary (don't store full sweep details, just counts and top sweeps)
    bullish_sweeps = [s for s in sweeps if s['sentiment'] == 'BULLISH']
    bearish_sweeps = [s for s in sweeps if s['sentiment'] == 'BEARISH']
    
    # Top 10 sweeps by premium (compact format)
    top_sweeps = []
    for s in sorted(sweeps, key=lambda x: x['total_premium'], reverse=True)[:10]:
        top_sweeps.append({
            "underlying": s['underlying'],
            "legs": s['legs'],
            "total_premium": s['total_premium'],
            "total_contracts": s['total_contracts'],
            "sentiment": s['sentiment'],
            "strikes": s['strikes'][:5] if len(s['strikes']) > 5 else s['strikes'],  # Limit strikes shown
        })
    
    sweeps_summary = {
        "total_count": len(sweeps),
        "total_premium": sum(s['total_premium'] for s in sweeps),
        "bullish_count": len(bullish_sweeps),
        "bullish_premium": sum(s['total_premium'] for s in bullish_sweeps),
        "bearish_count": len(bearish_sweeps),
        "bearish_premium": sum(s['total_premium'] for s in bearish_sweeps),
        "top_sweeps": top_sweeps
    }
    
    return {
        "_README": generate_readme_section(config),
        "metadata": metadata,
        "sweeps_summary": sweeps_summary,
        "by_ticker": by_ticker
    }


# =============================================================================
# MAIN COLLECTION LOGIC
# =============================================================================

def collect_options_whales(tickers: List[str], config: Dict, 
                          api_key: str, api_secret: str,
                          now_utc: Optional[datetime] = None) -> Tuple[Dict, Dict]:
    """
    Main collection function - fetches and processes whale trades.
    
    Args:
        tickers: List of ticker symbols to scan
        config: Configuration dictionary
        api_key: Alpaca API Key
        api_secret: Alpaca API Secret
        now_utc: Current time (for tests); defaults to now
        
    Returns:
        Tuple of (summary_json, trades_json)
    """
    # Initialize rate limiter
    rate_limiter = RateLimiter(
        max_requests_per_minute=config['rate_limiting']['max_requests_per_minute'],
        min_delay_seconds=config['rate_limiting']['delay_between_tickers']
    )
    
    # Initialize API client
    client = AlpacaOptionsClient(
        api_key,
        api_secret,
        rate_limiter,
        request_timeout_seconds=config['rate_limiting'].get('request_timeout_seconds', 15),
        retry_attempts=config['rate_limiting'].get('retry_attempts', 3),
        retry_wait_seconds=config['rate_limiting'].get('retry_wait_seconds', 5),
        trading_base_url=config['collection'].get('contracts_base_url'),
        deadline=time.monotonic() + 60 * float(config['rate_limiting'].get('deadline_minutes', 75)),
    )
    
    # Lookback = the last N completed NYSE sessions, first open to last close
    trading_days = config['collection']['lookback_trading_days']
    sessions = last_completed_sessions(trading_days, now_utc)
    window_start = sessions[0].open_utc
    window_end = sessions[-1].close_utc
    
    print(f"\n{'='*60}")
    print(f"OPTIONS WHALE COLLECTOR")
    print(f"{'='*60}")
    print(f"Tickers to scan: {len(tickers)}")
    print(f"Lookback: {trading_days} trading days")
    print(f"Sessions: {sessions[0].date} to {sessions[-1].date} "
          f"({_rfc3339(window_start)} to {_rfc3339(window_end)})")
    print(f"Rate limit: {config['rate_limiting']['max_requests_per_minute']} req/min")
    print(f"{'='*60}\n")
    
    # Collect trades for each ticker
    all_trades = {}  # Only stores whale trades above threshold
    ticker_thresholds = {}
    
    tickers_with_whales = 0
    total_whale_trades = 0
    skipped_tickers = 0
    
    collection_started_at = time.time()

    def scan(ticker: str, alpaca_ticker: str):
        """Return (threshold, whale trades, error); the threshold is applied in the worker."""
        multiplier = get_ticker_multiplier(
            ticker, config['ticker_size'].get('classifications', {}), config['ticker_size']['multipliers'])
        min_premium = min(config['thresholds']['tiers']) * multiplier
        try:
            otm = process_trades_for_ticker(
                client, alpaca_ticker, window_start, window_end, config, min_premium=min_premium,
                stock_price=stock_prices.get(alpaca_ticker))
        except ScanIncomplete as e:
            return None, [], str(e)
        except Exception as e:  # unexpected: still incomplete, never published as empty
            return None, [], f"{type(e).__name__}: {e}"
        for trade in otm:
            trade['underlying'] = ticker  # the API call used the Alpaca form
        if not otm:
            return None, [], None
        threshold, filtered = apply_dynamic_threshold(otm, ticker, config)
        return threshold, filtered, None

    scannable = []
    for ticker in tickers:
        alpaca_ticker = convert_ticker_for_alpaca(ticker)
        if alpaca_ticker is None:
            print(f"Skipping {ticker} (not supported)")
            skipped_tickers += 1
        else:
            scannable.append((ticker, alpaca_ticker))

    try:
        stock_prices = client.get_stock_prices([alpaca for _t, alpaca in scannable])
    except ScanIncomplete as e:
        print(f"Batch stock prices failed ({e}); each ticker fetches its own")
        stock_prices = {}

    # Tickers run in parallel: paging is latency-bound, and the shared rate
    # limiter keeps the total under the per-minute cap.
    max_workers = max(1, int(config['rate_limiting'].get('max_workers', 1)))
    results = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(scan, ticker, alpaca): ticker for ticker, alpaca in scannable}
        for done, future in enumerate(as_completed(futures), 1):
            ticker = futures[future]
            results[ticker] = future.result()
            _threshold, whales_found, error = results[ticker]
            elapsed = time.time() - collection_started_at
            note = f"INCOMPLETE: {error[:120]}" if error else f"{len(whales_found)} whale trades"
            print(f"[{done}/{len(scannable)}] {ticker}: {note} "
                  f"(elapsed {elapsed / 60:.1f}m, {client.request_count} requests)", flush=True)

    # Fail closed: a partial scan must not replace the last good snapshot.
    incomplete = sorted(t for t, (_th, _tr, error) in results.items() if error)
    tolerance = int(len(scannable) * float(config['rate_limiting'].get('max_incomplete_pct', 1.0)) / 100)
    deadline_hit = client.deadline is not None and time.monotonic() >= client.deadline
    if deadline_hit or len(incomplete) > tolerance:
        reason = "run deadline reached" if deadline_hit else f"{len(incomplete)} incomplete tickers > tolerance {tolerance}"
        raise ScanIncomplete(f"{reason}: {', '.join(incomplete[:20])}")

    # Keep results in ticker order so output does not depend on completion order.
    for ticker, _alpaca in scannable:
        threshold, filtered_trades, error = results[ticker]
        if error or not filtered_trades:
            continue
        all_trades[ticker] = filtered_trades
        ticker_thresholds[ticker] = threshold
        tickers_with_whales += 1
        total_whale_trades += len(filtered_trades)
    
    # Detect sweeps from WHALE trades only (trades above threshold)
    print(f"\nDetecting sweeps among whale trades...")
    whale_trades_flat = []
    for ticker_trades in all_trades.values():
        whale_trades_flat.extend(ticker_trades)
    
    sweeps = detect_sweeps(
        whale_trades_flat,
        config['sweeps']['time_window_seconds'],
        config['sweeps']['min_legs']
    )
    print(f"Found {len(sweeps)} sweeps among {len(whale_trades_flat)} whale trades")
    print(f"Alpaca API requests: {client.request_count}")
    
    # Update trades with sweep info
    sweep_trade_ids = set()
    for sweep in sweeps:
        for trade_id in sweep.get('trade_ids', []):
            sweep_trade_ids.add(trade_id)
    
    for ticker_trades in all_trades.values():
        for trade in ticker_trades:
            if trade['contract'] in sweep_trade_ids:
                trade['is_sweep'] = True
                # Find sweep_id
                for sweep in sweeps:
                    if trade['contract'] in sweep.get('trade_ids', []):
                        trade['sweep_id'] = sweep['sweep_id']
                        break
    
    # Build metadata
    metadata = {
        "generated_at": datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
        "lookback_start": sessions[0].date.isoformat(),
        "lookback_end": sessions[-1].date.isoformat(),
        "trading_days": trading_days,
        "data_source": "Alpaca Markets Options API",
        "tickers_scanned": len(tickers),
        "tickers_with_whales": tickers_with_whales,
        "total_whale_trades": total_whale_trades,
        "sweeps_detected": len(sweeps),
        "incomplete_tickers": incomplete,
        "api_requests": client.request_count,
        "unqueryable_contracts": dict(sorted(client.unqueryable_contracts.items())),
    }
    
    # Build JSON outputs
    summary_json = build_summary_json(all_trades, sweeps, metadata, config,
                                      session_dates=[s.date for s in sessions])
    trades_json = build_trades_json(all_trades, ticker_thresholds, sweeps, metadata, config)
    
    return summary_json, trades_json


def save_json(data: Dict, filepath: Path):
    """Save dictionary to JSON file with pretty formatting."""
    with open(filepath, 'w') as f:
        json.dump(data, f, indent=2, default=str)
    print(f"Saved: {filepath}")


# =============================================================================
# MAIN ENTRY POINT
# =============================================================================

def build_arg_parser() -> argparse.ArgumentParser:
    """Build the command line parser."""
    parser = argparse.ArgumentParser(description='Options Whale Collector')
    parser.add_argument('--test', action='store_true', 
                       help='Test mode with 5 sample tickers')
    parser.add_argument('--tickers', type=str, 
                       help='Comma-separated list of tickers to scan')
    parser.add_argument('--lookback', type=int,
                       help='Number of trading days to look back')
    parser.add_argument('--output-dir', type=str, 
                       help='Output directory for JSON files')
    return parser


def main():
    """Main entry point."""
    parser = build_arg_parser()
    args = parser.parse_args()
    
    # Load configuration
    config = load_config()

    if args.lookback is not None:
        if args.lookback < 1:
            parser.error("--lookback must be at least 1")
        config['collection']['lookback_trading_days'] = args.lookback
    
    # Get API keys from environment
    api_key = os.environ.get(config['api_keys']['api_key_env'])
    api_secret = os.environ.get(config['api_keys']['api_secret_env'])
    
    if not api_key or not api_secret:
        print(f"Error: Missing API keys. Please set environment variables:")
        print(f"  - {config['api_keys']['api_key_env']}")
        print(f"  - {config['api_keys']['api_secret_env']}")
        sys.exit(1)
    
    # Determine tickers to scan
    if args.tickers:
        tickers = dedupe_company_tickers([t.strip().upper() for t in args.tickers.split(',')])
        print(f"Using custom tickers: {tickers}")
    elif args.test:
        tickers = dedupe_company_tickers(['AAPL', 'MSFT', 'NVDA', 'TSLA', 'META'])
        print(f"Test mode - using sample tickers: {tickers}")
    else:
        tickers = dedupe_company_tickers(get_spx_tickers())
        print(f"Scanning full S&P 500 ({len(tickers)} tickers)")
    
    # Determine output directory
    if args.output_dir:
        output_dir = Path(args.output_dir)
    else:
        # Default to local directory (for GitHub Actions workflow compatibility)
        output_dir = Path(__file__).parent
    
    output_dir.mkdir(parents=True, exist_ok=True)
    
    # Run collection
    start_time = time.time()
    try:
        summary_json, trades_json = collect_options_whales(tickers, config, api_key, api_secret)
    except ScanIncomplete as e:
        # Write nothing, so the last good snapshot stays published.
        print(f"\nERROR: options scan incomplete, nothing written: {e}", file=sys.stderr)
        sys.exit(1)
    elapsed = time.time() - start_time
    
    # Save outputs
    summary_path = output_dir / config['output']['summary_file']
    trades_path = output_dir / config['output']['trades_file']
    
    save_json(summary_json, summary_path)
    save_json(trades_json, trades_path)
    
    # Print summary
    print(f"\n{'='*60}")
    print(f"COLLECTION COMPLETE")
    print(f"{'='*60}")
    print(f"Time elapsed: {elapsed:.1f} seconds")
    print(f"Tickers scanned: {summary_json['metadata']['tickers_scanned']}")
    print(f"Tickers with whales: {summary_json['metadata']['tickers_with_whales']}")
    print(f"Total whale trades: {summary_json['metadata']['total_whale_trades']}")
    print(f"Sweeps detected: {summary_json['metadata']['sweeps_detected']}")
    print(f"\nOverall Sentiment: {summary_json['overall_sentiment']['direction']}")
    print(f"  Call Premium: {format_currency(summary_json['overall_sentiment']['call_premium_total'])}")
    print(f"  Put Premium: {format_currency(summary_json['overall_sentiment']['put_premium_total'])}")
    print(f"  Call/Put Ratio: {summary_json['overall_sentiment']['call_put_ratio']}")
    print(f"\nTop Sectors: {', '.join(summary_json['top_sectors'][:3])}")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
