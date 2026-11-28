import pandas as pd

import shared.spx_universe as spx
from shared.sector_mapping import get_sector
from shared.spx_universe import clean_security_name
from shared.ticker_metadata import get_company_name


def test_clean_security_name():
    assert clean_security_name("Alphabet Inc. (Class A)") == "Alphabet Inc."
    assert clean_security_name("Coca-Cola Company (The)") == "Coca-Cola Company"
    assert clean_security_name("Lilly (Eli)") == "Eli Lilly"
    assert clean_security_name("  BNY  Mellon ") == "BNY Mellon"
    assert clean_security_name("") is None


def test_live_table_wins_and_static_maps_fill_gaps(monkeypatch):
    monkeypatch.delenv(spx.SKIP_LIVE_CONSTITUENTS_ENV, raising=False)
    table = pd.DataFrame(
        {
            "Symbol": ["APP", "BRK.B", "NEWCO"],
            "Security": ["AppLovin", "Berkshire Hathaway", "New Company (The)"],
            "GICS Sector": ["Communication Services", "Financials", "Utilities"],
        }
    )
    monkeypatch.setattr(spx, "_fetch_wikipedia_constituents", lambda: table)
    monkeypatch.setattr(spx, "_live_sectors", None)
    monkeypatch.setattr(spx, "_live_names", None)

    assert get_sector("APP") == "Communication Services"  # CSV still has the old sector
    assert get_sector("NEWCO") == "Utilities"  # in neither static map
    assert get_sector("AAPL") == "Information Technology"  # falls back to the CSV
    assert get_company_name("BRK-B") == "Berkshire Hathaway"
    assert get_company_name("NEWCO") == "New Company"
    assert get_company_name("WAB") == "Westinghouse Air Brake Technologies Corp"  # CSV fallback


def test_failed_fetch_falls_back_to_static_maps(monkeypatch):
    monkeypatch.delenv(spx.SKIP_LIVE_CONSTITUENTS_ENV, raising=False)

    def boom():
        raise RuntimeError("offline")

    monkeypatch.setattr(spx, "_fetch_wikipedia_constituents", boom)
    monkeypatch.setattr(spx, "_live_sectors", None)
    monkeypatch.setattr(spx, "_live_names", None)

    assert get_sector("BNY") == "Financials"
    assert get_company_name("BNY") == "Bank of New York Mellon Corp"
