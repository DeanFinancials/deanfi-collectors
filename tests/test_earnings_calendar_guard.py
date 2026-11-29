"""The Finnhub earnings collectors must not publish an empty payload over good data.

``earningscalendar/fetch_earnings_calendar.py`` and
``earningssurprises/fetch_earnings_surprises.py`` call ``assert_enough_succeeded``
before writing. A 200 response with an empty event list counts as a successful call; failed
calls (HTTP error, exception, malformed or incomplete body) count against the
guard.

Every test mocks the ticker universe, the company-name lookup and
``requests.get``, and runs ``main()`` in ``tmp_path``; no network.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parents[1]
TICKERS = ["AAA", "BBB", "CCC"]


def _load(rel_path: str, name: str):
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cal = _load("earningscalendar/fetch_earnings_calendar.py", "_guard_test_fetch_earnings_calendar")
sur = _load("earningssurprises/fetch_earnings_surprises.py", "_guard_test_fetch_earnings_surprises")


def _response(status: int, payload):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = payload
    if status >= 400:
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(f"HTTP {status}")
    else:
        resp.raise_for_status.return_value = None
    return resp


def _setup(monkeypatch, tmp_path, module, config_dir: str, responder):
    shutil.copy(REPO_ROOT / config_dir / "config.yml", tmp_path / "config.yml")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FINNHUB_API_KEY", "test-key")
    monkeypatch.setattr(module.time, "sleep", lambda s: None)
    monkeypatch.setattr(module, "get_spx_tickers", lambda *a, **k: list(TICKERS))
    monkeypatch.setattr(module.requests, "get", lambda url, params=None, **k: responder(params["symbol"]))
    if hasattr(module, "get_company_name"):
        monkeypatch.setattr(module, "get_company_name", lambda symbol: f"{symbol} Inc")


# --- earnings calendar -------------------------------------------------------

CAL_OUT = "earnings_calendar.json"


def _cal_event(symbol: str) -> dict:
    return {"symbol": symbol, "date": "2026-11-20", "epsActual": 1.0, "epsEstimate": 0.9,
            "hour": "amc", "quarter": 3, "year": 2026}


def test_calendar_all_calls_fail_exits_and_writes_nothing(monkeypatch, tmp_path):
    def responder(symbol):
        if symbol == "AAA":
            raise requests.exceptions.ConnectionError("boom")
        return _response(500, {})

    _setup(monkeypatch, tmp_path, cal, "earningscalendar", responder)
    with pytest.raises(SystemExit) as exc:
        cal.main()
    assert exc.value.code not in (0, None)
    assert not (tmp_path / CAL_OUT).exists()


def test_calendar_some_succeed_writes_output(monkeypatch, tmp_path):
    def responder(symbol):
        if symbol == "AAA":
            return _response(200, {"earningsCalendar": [_cal_event("AAA")]})
        if symbol == "BBB":
            return _response(200, {"earningsCalendar": []})
        return _response(429, {})

    _setup(monkeypatch, tmp_path, cal, "earningscalendar", responder)
    cal.main()
    data = json.loads((tmp_path / CAL_OUT).read_text())
    assert [e["symbol"] for e in data["earnings_calendar"]] == ["AAA"]
    assert data["earnings_calendar"][0]["companyName"] == "AAA Inc"
    assert data["metadata"]["total_tickers_queried"] == 3
    assert data["metadata"]["tickers_with_data"] == 1


def test_calendar_all_empty_200_is_not_failure(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, cal, "earningscalendar",
           lambda symbol: _response(200, {"earningsCalendar": []}))
    cal.main()
    data = json.loads((tmp_path / CAL_OUT).read_text())
    assert data["earnings_calendar"] == []
    assert data["metadata"]["tickers_with_data"] == 0


@pytest.mark.parametrize("body", [{}, {"earningsCalendar": None}, {"error": "API limit reached"}])
def test_calendar_all_malformed_bodies_exit_and_write_nothing(monkeypatch, tmp_path, body):
    _setup(monkeypatch, tmp_path, cal, "earningscalendar", lambda symbol: _response(200, body))
    with pytest.raises(SystemExit) as exc:
        cal.main()
    assert exc.value.code not in (0, None)
    assert not (tmp_path / CAL_OUT).exists()


# --- earnings surprises ------------------------------------------------------

SUR_OUT = "earnings_surprises.json"


def _quarter(symbol: str) -> dict:
    return {"symbol": symbol, "actual": 1.0, "estimate": 0.9, "period": "2026-09-30",
            "quarter": 3, "year": 2026, "surprise": 0.1, "surprisePercent": 11.1}


def test_surprises_all_calls_fail_exits_and_writes_nothing(monkeypatch, tmp_path):
    def responder(symbol):
        if symbol == "AAA":
            raise requests.exceptions.ConnectionError("boom")
        return _response(500, [])

    _setup(monkeypatch, tmp_path, sur, "earningssurprises", responder)
    with pytest.raises(SystemExit) as exc:
        sur.main()
    assert exc.value.code not in (0, None)
    assert not (tmp_path / SUR_OUT).exists()


def test_surprises_some_succeed_writes_output(monkeypatch, tmp_path):
    def responder(symbol):
        if symbol == "AAA":
            return _response(200, [_quarter("AAA")])
        if symbol == "BBB":
            return _response(200, [])
        return _response(503, [])

    _setup(monkeypatch, tmp_path, sur, "earningssurprises", responder)
    sur.main()
    data = json.loads((tmp_path / SUR_OUT).read_text())
    assert list(data["data"]) == ["AAA"]
    assert data["metadata"]["total_tickers"] == 1


def test_surprises_all_empty_200_is_not_failure(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path, sur, "earningssurprises", lambda symbol: _response(200, []))
    sur.main()
    data = json.loads((tmp_path / SUR_OUT).read_text())
    assert data["data"] == {}


def test_surprises_all_incomplete_exits_and_writes_nothing(monkeypatch, tmp_path):
    incomplete = [{"symbol": "X", "actual": 1.0, "period": "2026-09-30"}]  # no estimate/quarter/year
    _setup(monkeypatch, tmp_path, sur, "earningssurprises", lambda symbol: _response(200, incomplete))
    with pytest.raises(SystemExit) as exc:
        sur.main()
    assert exc.value.code not in (0, None)
    assert not (tmp_path / SUR_OUT).exists()
