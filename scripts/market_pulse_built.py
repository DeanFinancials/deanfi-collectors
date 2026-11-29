#!/usr/bin/env python3
"""Exit 0 when a deanfi-data checkout already holds a valid Market Pulse input for a date.

daily-news.yml's scheduled fallback runs this before dispatching combine, so it
does not rebuild an input the Worker-timed chain already built that night. It
reads the git copy of dailycombined/market_pulse_input.json (combine commits it;
the per-date archive lives only in R2, which this repo never reads). Valid means
metadata.market_date equals the date and validation.is_valid is true.

Usage:
    python3 scripts/market_pulse_built.py --data-repo data-cache --market-date 2026-11-27
Exit codes: 0 built, 1 not built.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional, Sequence

INPUT_PATH = Path("dailycombined") / "market_pulse_input.json"


def is_built(data_repo: Path, market_date: str) -> bool:
    try:
        payload = json.loads((data_repo / INPUT_PATH).read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    metadata = payload.get("metadata") or {}
    validation = payload.get("validation") or {}
    return metadata.get("market_date") == market_date and validation.get("is_valid") is True


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data-repo", required=True, type=Path)
    parser.add_argument("--market-date", required=True)
    args = parser.parse_args(argv)
    return 0 if is_built(args.data_repo, args.market_date) else 1


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
