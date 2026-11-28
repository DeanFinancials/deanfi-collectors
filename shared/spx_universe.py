"""
S&P 500 Universe Fetcher with Deduplication

Fetches the list of S&P 500 tickers with multiple fallback sources:
1. Wikipedia (primary)
2. Local Schwab tickers CSV (fallback)
3. GitHub dataset (fallback)
4. Hardcoded list (last resort)

Includes logic to remove duplicate share classes and keep the most liquid ticker.
Also provides SEC EDGAR compatible ticker conversion.
"""
from pathlib import Path
from typing import Optional, List
import pandas as pd
import requests
from io import StringIO
import json
import sys
import csv
import os
import re

from shared.ticker_utils import normalize_ticker

WIKI_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
GITHUB_SPX_URL = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"

SCHWAB_TICKERS_CSV = "Schwab-Tickers-Combined-Final.csv"

# SEC EDGAR ticker mapping (some tickers need conversion)
# BRK.B on Wikipedia -> BRK-B for SEC EDGAR lookups
SEC_TICKER_MAP = {
    "BRK.B": "BRK-B",
    "BF.B": "BF-B",
}

# Fallback: Static list (last updated: 2025-11-16)
FALLBACK_TICKERS = [
    "A", "AAPL", "ABBV", "ABNB", "ABT", "ACGL", "ACN", "ADBE", "ADI", "ADM",
    "ADP", "ADSK", "AEE", "AEP", "AES", "AFL", "AIG", "AIZ", "AJG", "AKAM",
    "ALB", "ALGN", "ALL", "ALLE", "AMAT", "AMCR", "AMD", "AME", "AMGN", "AMP",
    "AMT", "AMZN", "ANET", "AON", "AOS", "APA", "APD", "APH", "APO", "APP",
    "APTV", "ARE", "ATO", "AVB", "AVGO", "AVY", "AWK", "AXON", "AXP", "AZO",
    "BA", "BAC", "BALL", "BAX", "BBY", "BDX", "BEN", "BF-B", "BG", "BIIB",
    "BK", "BKNG", "BKR", "BLDR", "BLK", "BMY", "BR", "BRK-B", "BRO", "BSX",
    "BX", "BXP", "C", "CAG", "CAH", "CARR", "CAT", "CB", "CBOE", "CBRE",
    "CCI", "CCL", "CDNS", "CDW", "CEG", "CF", "CFG", "CHD", "CHRW", "CHTR",
    "CI", "CINF", "CL", "CLX", "CMCSA", "CME", "CMG", "CMI", "CMS", "CNC",
    "CNP", "COF", "COIN", "COO", "COP", "COR", "COST", "CPAY", "CPB", "CPRT",
    "CPT", "CRL", "CRM", "CRWD", "CSCO", "CSGP", "CSX", "CTAS", "CTRA", "CTSH",
    "CTVA", "CVS", "CVX", "D", "DAL", "DASH", "DAY", "DD", "DDOG", "DE",
    "DECK", "DELL", "DG", "DGX", "DHI", "DHR", "DIS", "DLR", "DLTR", "DOC",
    "DOV", "DOW", "DPZ", "DRI", "DTE", "DUK", "DVA", "DVN", "DXCM", "EA",
    "EBAY", "ECL", "ED", "EFX", "EG", "EIX", "EL", "ELV", "EME", "EMR",
    "EOG", "EPAM", "EQIX", "EQR", "EQT", "ERIE", "ES", "ESS", "ETN", "ETR",
    "EVRG", "EW", "EXC", "EXE", "EXPD", "EXPE", "EXR", "F", "FANG", "FAST",
    "FCX", "FDS", "FDX", "FE", "FFIV", "FI", "FICO", "FIS", "FITB", "FOXA",
    "FRT", "FSLR", "FTNT", "FTV", "GD", "GDDY", "GE", "GEHC", "GEN",
    "GEV", "GILD", "GIS", "GL", "GLW", "GM", "GNRC", "GOOGL", "GPC",
    "GPN", "GRMN", "GS", "GWW", "HAL", "HAS", "HBAN", "HCA", "HD", "HIG",
    "HII", "HLT", "HOLX", "HON", "HOOD", "HPE", "HPQ", "HRL", "HSIC", "HST",
    "HSY", "HUBB", "HUM", "HWM", "IBKR", "IBM", "ICE", "IDXX", "IEX", "IFF",
    "INCY", "INTC", "INTU", "INVH", "IP", "IPG", "IQV", "IR", "IRM", "ISRG",
    "IT", "ITW", "IVZ", "J", "JBHT", "JBL", "JCI", "JKHY", "JNJ", "JPM",
    "K", "KDP", "KEY", "KEYS", "KHC", "KIM", "KKR", "KLAC", "KMB", "KMI",
    "KO", "KR", "KVUE", "L", "LDOS", "LEN", "LH", "LHX", "LII", "LIN",
    "LKQ", "LLY", "LMT", "LNT", "LOW", "LRCX", "LULU", "LUV", "LVS", "LW",
    "LYB", "LYV", "MA", "MAA", "MAR", "MAS", "MCD", "MCHP", "MCK", "MCO",
    "MDLZ", "MDT", "MET", "META", "MGM", "MHK", "MKC", "MLM", "MMC", "MMM",
    "MNST", "MO", "MOH", "MOS", "MPC", "MPWR", "MRK", "MRNA", "MS", "MSCI",
    "MSFT", "MSI", "MTB", "MTCH", "MTD", "MU", "NCLH", "NDAQ", "NDSN", "NEE",
    "NEM", "NFLX", "NI", "NKE", "NOC", "NOW", "NRG", "NSC", "NTAP", "NTRS",
    "NUE", "NVDA", "NVR", "NWSA", "NXPI", "O", "ODFL", "OKE", "OMC",
    "ON", "ORCL", "ORLY", "OTIS", "OXY", "PANW", "PAYC", "PAYX", "PCAR", "PCG",
    "PEG", "PEP", "PFE", "PFG", "PG", "PGR", "PH", "PHM", "PKG", "PLD",
    "PLTR", "PM", "PNC", "PNR", "PNW", "PODD", "POOL", "PPG", "PPL", "PRU",
    "PSA", "PSKY", "PSX", "PTC", "PWR", "PYPL", "Q", "QCOM", "RCL", "REG",
    "REGN", "RF", "RJF", "RL", "RMD", "ROK", "ROL", "ROP", "ROST", "RSG",
    "RTX", "RVTY", "SBAC", "SBUX", "SCHW", "SHW", "SJM", "SLB", "SMCI", "SNA",
    "SNPS", "SO", "SOLS", "SOLV", "SPG", "SPGI", "SRE", "STE", "STLD", "STT",
    "STX", "STZ", "SW", "SWK", "SWKS", "SYF", "SYK", "SYY", "T", "TAP",
    "TDG", "TDY", "TECH", "TEL", "TER", "TFC", "TGT", "TJX", "TKO", "TMO",
    "TMUS", "TPL", "TPR", "TRGP", "TRMB", "TROW", "TRV", "TSCO", "TSLA", "TSN",
    "TT", "TTD", "TTWO", "TXN", "TXT", "TYL", "UAL", "UBER", "UDR", "UHS",
    "ULTA", "UNH", "UNP", "UPS", "URI", "USB", "V", "VICI", "VLO", "VLTO",
    "VMC", "VRSK", "VRSN", "VRTX", "VST", "VTR", "VTRS", "VZ", "WAB", "WAT",
    "WBD", "WDAY", "WDC", "WEC", "WELL", "WFC", "WM", "WMB", "WMT", "WRB",
    "WSM", "WST", "WTW", "WY", "WYNN", "XEL", "XOM", "XYL", "XYZ", "YUM",
    "ZBH", "ZBRA", "ZTS"
]


def deduplicate_tickers(tickers: list) -> list:
    """
    Remove duplicate share classes, keeping the most common/liquid ticker.
    
    For companies with multiple share classes (e.g., BRK.A and BRK.B),
    keep only the one that appears in the index.
    
    Args:
        tickers: List of ticker symbols
        
    Returns:
        Deduplicated list of tickers
    """
    # Dictionary of preferred tickers when duplicates exist
    preferred = {
        'BRK': 'BRK-B',  # Berkshire Hathaway B shares (more liquid)
        'BF': 'BF-B',    # Brown-Forman B shares
        'GOOGL': 'GOOGL',  # Alphabet A shares (with voting rights)
        'GOOG': 'GOOGL',   # Prefer GOOGL over GOOG
        'NWS': 'NWSA',     # News Corp A shares
    }
    
    deduplicated = []
    seen_bases = set()
    
    for ticker in tickers:
        # Extract base ticker (before -, .)
        base = ticker.split('-')[0].split('.')[0]
        
        # Check if we've seen this base before
        if base in seen_bases:
            # If there's a preferred ticker, use it
            if base in preferred and ticker == preferred[base]:
                # Replace the previous occurrence
                deduplicated = [t for t in deduplicated if not t.startswith(base)]
                deduplicated.append(ticker)
        else:
            deduplicated.append(ticker)
            seen_bases.add(base)
    
    return sorted(deduplicated)


def convert_ticker_for_sec(ticker: str) -> str:
    """
    Convert Wikipedia ticker format to SEC EDGAR format.
    
    Args:
        ticker: Ticker symbol from Wikipedia
        
    Returns:
        SEC EDGAR compatible ticker
    """
    # Apply known conversions
    if ticker in SEC_TICKER_MAP:
        return SEC_TICKER_MAP[ticker]
    
    # Replace . with - for general compatibility
    return ticker.replace('.', '-')


def _default_schwab_csv_path() -> Path:
    # shared/ -> project root
    return Path(__file__).resolve().parents[1] / SCHWAB_TICKERS_CSV


def _normalize_header_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").strip().lower())


def _resolve_header(fieldnames: Optional[list[str]], candidates: list[str]) -> Optional[str]:
    if not fieldnames:
        return None

    wanted = set(candidates)
    for name in fieldnames:
        if _normalize_header_name(name) in wanted:
            return name
    return None


def _fetch_spx_tickers_from_schwab_csv(
    sec_compatible: bool = False,
    csv_path: Optional[str] = None,
) -> list[str]:
    """Fallback S&P 500 universe source.

    Reads `Schwab-Tickers-Combined-Final.csv` from the repo root and selects
    rows whose Index column contains "S&P 500".

    This is intended as an offline fallback when Wikipedia (and other web
    sources) are unavailable.
    """

    path = Path(csv_path) if csv_path else _default_schwab_csv_path()
    if not path.exists():
        return []

    tickers: list[str] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        symbol_header = _resolve_header(reader.fieldnames, ["symbol", "ticker", "sym"])
        index_header = _resolve_header(reader.fieldnames, ["index", "indices", "benchmark", "benchmarks"])

        if not symbol_header or not index_header:
            return []

        for row in reader:
            raw_symbol = (row.get(symbol_header) or "").strip()
            if not raw_symbol:
                continue

            index_value = (row.get(index_header) or "").strip().lower()
            if "s&p 500" not in index_value:
                continue

            # Normalize share-class separators: '.' and '/' -> '-'
            t = normalize_ticker(raw_symbol)

            # Schwab exports can include BRK/A; for S&P 500 membership we prefer BRK-B.
            if t == "BRK-A":
                t = "BRK-B"

            if sec_compatible:
                t = convert_ticker_for_sec(t)

            if t:
                tickers.append(t)

    return deduplicate_tickers(sorted(set(tickers)))


WIKI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
    )
}

# Set to skip the live Wikipedia sector and name lookup (tests and offline runs).
SKIP_LIVE_CONSTITUENTS_ENV = "DEANFI_SKIP_LIVE_CONSTITUENTS"

# GICS sector and company name per normalized ticker from the live constituents table.
# None until the table has been fetched (or the fetch failed) in this process.
_live_sectors: Optional[dict] = None
_live_names: Optional[dict] = None

_TRAILING_PAREN = re.compile(r"^(?P<name>.*?)\s*\((?P<inner>[^()]*)\)\s*$")


def clean_security_name(raw: str) -> Optional[str]:
    """Tidy a Wikipedia 'Security' cell for display.

    Drops share-class and '(The)' notes ("Alphabet Inc. (Class A)" -> "Alphabet Inc.",
    "Coca-Cola Company (The)" -> "Coca-Cola Company") and moves any other trailing
    parenthetical to the front ("Lilly (Eli)" -> "Eli Lilly").
    """
    name = re.sub(r"\s+", " ", str(raw or "")).strip()
    match = _TRAILING_PAREN.match(name)
    if match:
        base, inner = match.group("name").strip(), match.group("inner").strip()
        if inner.lower() == "the" or inner.lower().startswith("class "):
            name = base
        elif base and inner:
            name = f"{inner} {base}"
    return name or None


def _fetch_wikipedia_constituents() -> pd.DataFrame:
    response = requests.get(WIKI_URL, headers=WIKI_HEADERS, timeout=20)
    response.raise_for_status()
    for table in pd.read_html(StringIO(response.text)):
        if 'Symbol' in table.columns and len(table) > 400:
            return table
    raise ValueError("Could not find S&P 500 constituents table")


def _remember_live_constituents(df: pd.DataFrame) -> None:
    global _live_sectors, _live_names
    sectors, names = {}, {}
    for _, row in df.iterrows():
        key = normalize_ticker(str(row.get('Symbol', '')))
        if not key:
            continue
        sector = row.get('GICS Sector')
        if isinstance(sector, str) and sector.strip():
            sectors[key] = sector.strip()
        name = clean_security_name(row.get('Security')) if isinstance(row.get('Security'), str) else None
        if name:
            names[key] = name
    _live_sectors, _live_names = sectors, names


def _ensure_live_constituents() -> None:
    global _live_sectors, _live_names
    if _live_sectors is not None:
        return
    _live_sectors, _live_names = {}, {}
    try:
        _remember_live_constituents(_fetch_wikipedia_constituents())
        print(f"✓ Loaded live constituent data for {len(_live_sectors)} tickers", file=sys.stderr)
    except Exception as e:
        print(f"✗ Live constituent fetch failed, using static maps: {e}", file=sys.stderr)


def get_live_spx_sectors() -> dict:
    """GICS sector by ticker from the current S&P 500 constituents table.

    The static CSV and hardcoded maps miss new constituents and later reclassifications,
    so this live table is the first source for sectors. Fetched at most once per process,
    reusing the table fetch_spx_tickers() already downloaded. Returns {} when the fetch
    fails or DEANFI_SKIP_LIVE_CONSTITUENTS is set, so callers fall back to the static maps.
    """
    if os.getenv(SKIP_LIVE_CONSTITUENTS_ENV):
        return {}
    _ensure_live_constituents()
    return _live_sectors or {}


def get_live_spx_names() -> dict:
    """Company name by ticker from the current S&P 500 constituents table.

    Same fetch, caching and opt-out as get_live_spx_sectors().
    """
    if os.getenv(SKIP_LIVE_CONSTITUENTS_ENV):
        return {}
    _ensure_live_constituents()
    return _live_names or {}


def fetch_spx_tickers(sec_compatible: bool = False) -> list:
    """
    Fetch S&P 500 ticker symbols with multiple fallback sources.
    
    Args:
        sec_compatible: If True, convert tickers to SEC EDGAR compatible format
    
    Returns:
        List of S&P 500 ticker symbols (deduplicated, with . replaced by -)
    """
    tickers = []
    
    # Try Wikipedia first
    try:
        print("Fetching S&P 500 tickers from Wikipedia...", file=sys.stderr)
        df = _fetch_wikipedia_constituents()
        _remember_live_constituents(df)

        # Convert tickers
        if sec_compatible:
            tickers = [convert_ticker_for_sec(t) for t in df['Symbol'].tolist()]
        else:
            # Replace . with - for Yahoo Finance compatibility (e.g., BRK.B -> BRK-B)
            tickers = df['Symbol'].str.replace('.', '-', regex=False).tolist()
        
        tickers = deduplicate_tickers(tickers)
        print(f"✓ Fetched {len(tickers)} tickers from Wikipedia", file=sys.stderr)
        return tickers
    except Exception as e:
        print(f"✗ Wikipedia fetch failed: {e}", file=sys.stderr)

    # Try Schwab CSV fallback (offline)
    try:
        print(f"Fetching S&P 500 tickers from {SCHWAB_TICKERS_CSV}...", file=sys.stderr)
        tickers = _fetch_spx_tickers_from_schwab_csv(sec_compatible=sec_compatible)
        if tickers:
            print(f"✓ Fetched {len(tickers)} tickers from Schwab CSV", file=sys.stderr)
            return tickers
        raise ValueError("Schwab CSV present but yielded 0 S&P 500 tickers")
    except Exception as e:
        print(f"✗ Schwab CSV fallback failed: {e}", file=sys.stderr)
    
    # Try GitHub dataset as fallback
    try:
        print("Fetching S&P 500 tickers from GitHub dataset...", file=sys.stderr)
        response = requests.get(GITHUB_SPX_URL, timeout=10)
        response.raise_for_status()
        df = pd.read_csv(StringIO(response.text))
        
        # Convert tickers
        if sec_compatible:
            tickers = [convert_ticker_for_sec(t) for t in df['Symbol'].tolist()]
        else:
            # Replace . with - for Yahoo Finance compatibility
            tickers = df['Symbol'].str.replace('.', '-', regex=False).tolist()
        
        tickers = deduplicate_tickers(tickers)
        print(f"✓ Fetched {len(tickers)} tickers from GitHub", file=sys.stderr)
        return tickers
    except Exception as e:
        print(f"✗ GitHub fetch failed: {e}", file=sys.stderr)
    
    # Use hardcoded fallback
    print("Using hardcoded S&P 500 ticker list (fallback)", file=sys.stderr)
    print(f"✓ Loaded {len(FALLBACK_TICKERS)} tickers from fallback", file=sys.stderr)
    return FALLBACK_TICKERS


def get_spx_tickers(exclusions: Optional[list] = None) -> list:
    """
    Get S&P 500 tickers with optional exclusions.
    
    Alias for fetch_spx_tickers() with exclusion support.
    Used by analysttrends, earningscalendar, earningssurprises.
    
    Args:
        exclusions: List of tickers to exclude (optional)
        
    Returns:
        List of S&P 500 ticker symbols
    """
    tickers = fetch_spx_tickers()
    
    if exclusions:
        original_count = len(tickers)
        tickers = [t for t in tickers if t not in exclusions]
        removed = original_count - len(tickers)
        if removed > 0:
            print(f"Excluded {removed} ticker(s)", file=sys.stderr)
    
    return sorted(tickers)


if __name__ == "__main__":
    tickers = fetch_spx_tickers()
    print(json.dumps(tickers, indent=2))
