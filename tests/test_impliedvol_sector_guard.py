"""The sector ETF IV snapshot must not be written when every symbol failed.

``impliedvol/fetch_sector_etfs_iv.py`` calls ``assert_enough_succeeded`` before
writing, like the other impliedvol snapshot scripts. ``fetch_all_iv.py`` records
a refused fetcher as failed and still runs the others.

``get_option_snapshot`` is mocked; no network.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
IV_DIR = REPO_ROOT / "impliedvol"


def _load(filename: str, name: str):
    # `from utils import ...` is a name several collector directories share.
    saved_utils = sys.modules.pop("utils", None)
    sys.path.insert(0, str(IV_DIR))
    try:
        spec = importlib.util.spec_from_file_location(name, IV_DIR / filename)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(IV_DIR))
        sys.modules.pop("utils", None)
        if saved_utils is not None:
            sys.modules["utils"] = saved_utils


iv = _load("fetch_sector_etfs_iv.py", "_guard_test_fetch_sector_etfs_iv")
SNAPSHOT = iv.OUTPUT_CONFIG["snapshot"]


def _snapshot(symbol: str) -> dict:
    return {"symbol": symbol, "current_price": 100.0, "average_iv": 0.2,
            "iv_basis": "call_put_average", "timestamp": "2026-11-27T10:00:00-05:00"}


def _run(monkeypatch, tmp_path, ok_symbols):
    monkeypatch.delenv("IV_PRIOR_SNAPSHOT_DIR", raising=False)
    monkeypatch.setattr(iv, "__file__", str(tmp_path / "fetch_sector_etfs_iv.py"))
    monkeypatch.setattr(iv, "get_option_snapshot",
                        lambda symbol, **k: _snapshot(symbol) if symbol in ok_symbols else None)
    iv.main()
    return tmp_path / SNAPSHOT


def test_all_symbols_fail_exits_and_writes_nothing(monkeypatch, tmp_path):
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, tmp_path, set())
    assert exc.value.code == 1
    assert not (tmp_path / SNAPSHOT).exists()


def test_some_symbols_succeed_writes(monkeypatch, tmp_path):
    out = _run(monkeypatch, tmp_path, {"XLK"})
    payload = json.loads(out.read_text())
    assert list(payload["data"]) == ["XLK"]
    assert payload["_README"]["num_symbols"] == 1


def test_orchestrator_records_refused_fetcher_and_runs_the_rest(monkeypatch):
    orchestrator = _load("fetch_all_iv.py", "_guard_test_fetch_all_iv")
    ran = []

    def fake_import(name):
        def main():
            ran.append(name)
            if name == "fetch_sector_etfs_iv":
                sys.exit(1)
        return types.SimpleNamespace(main=main)

    monkeypatch.setattr(orchestrator.importlib, "import_module", fake_import)
    monkeypatch.setattr(orchestrator.time, "sleep", lambda s: None)
    monkeypatch.setattr(orchestrator.Path, "glob", lambda self, pattern: iter(()))
    with pytest.raises(SystemExit) as exc:
        orchestrator.main()
    assert exc.value.code == 1
    assert ran == [f["module"] for f in orchestrator.FETCHERS]
