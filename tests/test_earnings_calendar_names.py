import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "earningscalendar"))

from fetch_earnings_calendar import add_company_names  # noqa: E402
from shared.ticker_metadata import get_company_name  # noqa: E402


def test_add_company_names_uses_schwab_description():
    events = add_company_names([{"symbol": "WAB"}, {"symbol": "BRK.B"}, {"symbol": "ZZZZQ"}])
    assert [e["companyName"] for e in events] == [
        "Westinghouse Air Brake Technologies Corp",
        "Berkshire Hathaway Inc",
        None,
    ]


def test_get_company_name_reads_description_column(tmp_path):
    csv_path = tmp_path / "tickers.csv"
    csv_path.write_text("Symbol,Description,Sector\nABC,Alpha Beta Co,Industrials\n", encoding="utf-8")
    assert get_company_name("ABC", str(csv_path)) == "Alpha Beta Co"
