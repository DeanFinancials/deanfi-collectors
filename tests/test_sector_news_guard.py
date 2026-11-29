"""Sector news must not publish an empty payload when every Finnhub call failed.

``dailynews/fetch_sector_news.py`` calls ``assert_enough_succeeded`` on the
symbols ``FinnhubClient.get_company_news_batch`` records in
``last_batch_failures``. A 200 response with no articles counts as a successful
call; an HTTP error, exception or non-list body counts as failed.

The Finnhub session is mocked and ``main()`` runs against a temporary script
directory; no network.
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
DAILYNEWS = REPO_ROOT / "dailynews"
OUT = "sector_news.json"


def _load():
    if str(DAILYNEWS) not in sys.path:
        sys.path.insert(0, str(DAILYNEWS))
    spec = importlib.util.spec_from_file_location("_guard_test_fetch_sector_news",
                                                  DAILYNEWS / "fetch_sector_news.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sn = _load()
client_module = sys.modules[sn.FinnhubClient.__module__]


def _response(status: int, payload):
    resp = MagicMock()
    resp.status_code = status
    resp.text = ""
    resp.json.return_value = payload
    if status >= 400:
        resp.raise_for_status.side_effect = requests.exceptions.HTTPError(f"HTTP {status}")
    else:
        resp.raise_for_status.return_value = None
    return resp


def _article(symbol: str) -> dict:
    return {"headline": f"{symbol} news", "summary": "s", "source": "CNBC", "url": "https://x",
            "category": "company", "datetime": 1764000000, "id": 1, "related": symbol}


def _run(monkeypatch, tmp_path, responder):
    shutil.copy(DAILYNEWS / "config.yml", tmp_path / "config.yml")
    monkeypatch.setattr(sn, "__file__", str(tmp_path / "fetch_sector_news.py"))
    monkeypatch.setenv("FINNHUB_API_KEY", "test-key")
    monkeypatch.setenv("MARKET_DATE", "2026-11-27")
    monkeypatch.setattr(client_module.time, "sleep", lambda s: None)
    session = MagicMock()
    session.get.side_effect = lambda url, params=None, **k: responder(params["symbol"])
    monkeypatch.setattr(client_module.requests, "Session", lambda: session)
    sn.main()
    return tmp_path / OUT


def test_all_calls_fail_exits_and_writes_nothing(monkeypatch, tmp_path):
    def responder(symbol):
        if symbol == "MSFT":
            raise requests.exceptions.ConnectionError("boom")
        if symbol == "AAPL":
            return _response(200, {"error": "not a list"})
        return _response(500, {})

    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, responder)
    assert exc.value.code == 1
    assert not (tmp_path / OUT).exists()


def test_some_succeed_writes(monkeypatch, tmp_path):
    def responder(symbol):
        return _response(200, [_article(symbol)]) if symbol == "MSFT" else _response(500, {})

    out = _run(monkeypatch, tmp_path, responder)
    payload = json.loads(out.read_text())
    assert payload["sectors"]["XLK"]["articles"][0]["ticker"] == "MSFT"
    assert payload["metadata"]["stats"]["total_articles"] == 1


def test_all_empty_responses_are_not_a_failure(monkeypatch, tmp_path):
    out = _run(monkeypatch, tmp_path, lambda s: _response(200, []))
    payload = json.loads(out.read_text())
    assert payload["metadata"]["stats"]["total_articles"] == 0
    assert set(payload["sectors"]) == set(sn.SECTOR_TO_ETF.values())


def test_client_single_call_still_returns_empty_list_on_failure():
    # Other callers rely on get_company_news returning [] on error by default.
    client = client_module.FinnhubClient(api_key="test-key")
    client.session = MagicMock()
    client.session.get.return_value = _response(500, {})
    assert client.get_company_news("AAA", "2026-11-25", "2026-11-27") == []
    with pytest.raises(requests.exceptions.HTTPError):
        client.get_company_news("AAA", "2026-11-25", "2026-11-27", raise_errors=True)


def test_batch_records_failures_separately_from_empty():
    client = client_module.FinnhubClient(api_key="test-key")
    client.session = MagicMock()
    responses = {"AAA": _response(200, [_article("AAA")]), "BBB": _response(200, []),
                 "CCC": _response(500, {}), "DDD": _response(200, {"bad": 1})}
    client.session.get.side_effect = lambda url, params=None, **k: responses[params["symbol"]]
    result = client.get_company_news_batch(list(responses), "2026-11-25", "2026-11-27", verbose=False)
    assert list(result) == ["AAA"]
    assert client.last_batch_failures == ["CCC", "DDD"]


def test_persistent_429_fails_after_bounded_retries(monkeypatch):
    sleeps = []
    monkeypatch.setattr(client_module.time, "sleep", sleeps.append)
    client = client_module.FinnhubClient(api_key="test-key")
    client.session = MagicMock()
    client.session.get.return_value = _response(429, {})
    with pytest.raises(requests.exceptions.HTTPError):
        client.get_company_news("AAA", "2026-11-25", "2026-11-27", raise_errors=True)
    assert client.session.get.call_count == client_module.FinnhubClient.MAX_429_RETRIES + 1
    assert sleeps.count(1) == client_module.FinnhubClient.MAX_429_RETRIES
