"""The support/resistence collector loads the config file passed with --config."""

import importlib
import json
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent


def _import_collector():
    # The collector does `from utils import ...`, a name several collector
    # directories share, so import it against its own utils and then restore.
    saved_utils = sys.modules.pop("utils", None)
    sys.path.insert(0, str(REPO_ROOT / "supportresistence"))
    try:
        return importlib.import_module("supportresistence.fetch_support_resistence")
    finally:
        sys.path.remove(str(REPO_ROOT / "supportresistence"))
        sys.modules.pop("utils", None)
        if saved_utils is not None:
            sys.modules["utils"] = saved_utils


collector = _import_collector()


def _run_main(monkeypatch, tmp_path, *argv):
    """Run main() with credentials and the Alpaca fetch stubbed; return fetched symbols and output."""
    calls = {}

    def fake_fetch(client, *, symbols, **kwargs):
        calls["symbols"] = list(symbols)
        return {s: [] for s in symbols}

    monkeypatch.setattr(collector, "get_alpaca_credentials", lambda: ("key", "secret"))
    monkeypatch.setattr(collector, "fetch_daily_bars", fake_fetch)
    output = tmp_path / "out.json"
    monkeypatch.setattr(
        sys, "argv", ["fetch_support_resistence.py", "--output", str(output), *argv]
    )
    assert collector.main() == 0
    return calls["symbols"], json.loads(output.read_text())


def test_config_flag_selects_loaded_config(monkeypatch, tmp_path):
    config_path = tmp_path / "custom.yml"
    config_path.write_text(
        "collector:\n"
        "  tickers: [\"ZZCFG\"]\n"
        "api:\n"
        "  feed: \"sip\"\n",
        encoding="utf-8",
    )

    symbols, payload = _run_main(monkeypatch, tmp_path, "--config", str(config_path))

    assert symbols == ["ZZCFG"]
    assert payload["metadata"]["tickers"] == ["ZZCFG"]
    assert payload["metadata"]["feed"] == "sip"


def test_default_config_is_collector_config_yml(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # default must not depend on the working directory

    shipped = yaml.safe_load(
        (REPO_ROOT / "supportresistence" / "config.yml").read_text(encoding="utf-8")
    )
    shipped_lookback = shipped["collector"]["lookback_days"]
    # The code raises lookback_days to a floor (706 days for 252 history sessions);
    # the shipped value must exceed it to prove the shipped file was loaded.
    assert shipped_lookback > 706

    symbols, payload = _run_main(monkeypatch, tmp_path)

    assert symbols == shipped["collector"]["tickers"]
    assert payload["metadata"]["lookback_days"] == shipped_lookback
