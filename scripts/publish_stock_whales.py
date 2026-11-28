"""Publish stock whale outputs and their session store to deanfi-data.

The session store (stock-whales/sessions/) is read back by the next collection, so a
publish must never replace a newer store with an older one. The collect job records the
store's git tree id when it checks the store out (`base`); `publish` re-checks it against
origin/main before every push attempt and keeps the remote store when it has moved.

Usage:
  python scripts/publish_stock_whales.py base <data-repo>
      Print the session store tree id at the checkout's HEAD ("none" when absent).
  python scripts/publish_stock_whales.py publish <data-repo> <outputs-dir> <base> <message>
      <outputs-dir> holds stock_whale_summary.json, stock_whale_trades.json and sessions/.
"""
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SECTION = 'stock-whales'
STORE = f'{SECTION}/sessions'
FRESHNESS = 'data_freshness.json'
OUTPUTS = ('stock_whale_summary.json', 'stock_whale_trades.json')
# Keys the website reads from the summary; an empty view still carries all of them.
SUMMARY_KEYS = ('metadata', 'overall_sentiment', 'dark_pool_sentiment', 'lit_exchange_sentiment',
                'top_bullish_trades', 'top_bearish_trades', 'sector_sentiment', 'exchange_breakdown')
RETRYABLE_PUSH = ('(fetch first)', '(non-fast-forward)')


def git(repo, *args, check=True):
    return subprocess.run(['git', *args], cwd=repo, capture_output=True, text=True, check=check)


def store_tree(repo, ref='HEAD'):
    """Git tree id of the session store at `ref`, or 'none' when the store is absent."""
    found = git(repo, 'rev-parse', '--verify', '--quiet', f'{ref}:{STORE}', check=False)
    return found.stdout.strip() or 'none'


def freshness_stamp(outputs):
    """Validate the outputs and return the collection time for data_freshness.json."""
    outputs = Path(outputs)
    summary = json.loads((outputs / OUTPUTS[0]).read_text())
    trades = json.loads((outputs / OUTPUTS[1]).read_text())
    missing = [key for key in SUMMARY_KEYS if key not in summary]
    if missing or 'by_ticker' not in trades:
        raise ValueError(f'Stock whale outputs are malformed (missing {missing or ["by_ticker"]})')
    collected = datetime.fromisoformat(summary['metadata']['collection_timestamp'])
    if collected.tzinfo is None:
        raise ValueError('collection_timestamp must include a timezone')
    return collected.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def write_outputs(worktree, outputs, stamp):
    outputs = Path(outputs)
    section = worktree / SECTION
    section.mkdir(parents=True, exist_ok=True)
    for name in OUTPUTS:
        shutil.copy2(outputs / name, section / name)
    # Replace the store, so sessions the collector pruned are deleted too.
    store = worktree / STORE
    shutil.rmtree(store, ignore_errors=True)
    store.mkdir(parents=True)
    for path in sorted((outputs / 'sessions').glob('*.json')):
        shutil.copy2(path, store / path.name)
    fp = worktree / FRESHNESS
    freshness = json.loads(fp.read_text()) if fp.exists() else {}
    freshness.setdefault('sections', {})[SECTION] = {'last_updated': stamp}
    fp.write_text(json.dumps(freshness, indent=2))


def publish(repo, outputs, base, message, attempts=3):
    """Returns 'published', 'unchanged' or 'superseded'; raises on any other failure."""
    repo = Path(repo).resolve()
    stamp = freshness_stamp(outputs)
    for attempt in range(attempts):
        git(repo, 'fetch', 'origin', 'main')
        remote = git(repo, 'rev-parse', 'FETCH_HEAD').stdout.strip()
        current = store_tree(repo, remote)
        if current != base:
            # Another publish changed the store after this run checked it out. Its cursors
            # and directions are newer than ours; the next collection starts from them.
            print(f'::warning::Session store changed during collection ({base} -> {current}); '
                  'keeping the remote store and skipping this publish.')
            return 'superseded'
        with tempfile.TemporaryDirectory(prefix='stock-whales-publish-') as temp:
            worktree = Path(temp) / 'data'
            git(repo, 'worktree', 'add', '--detach', str(worktree), remote)
            try:
                write_outputs(worktree, outputs, stamp)
                git(worktree, 'add', '-A', '--', SECTION, FRESHNESS)
                if git(worktree, 'diff', '--cached', '--quiet', check=False).returncode == 0:
                    print('No stock whale changes to commit')
                    return 'unchanged'
                git(worktree, 'commit', '-m', message)
                pushed = git(worktree, 'push', 'origin', 'HEAD:refs/heads/main', check=False)
                if pushed.returncode == 0:
                    print('Published stock whale data')
                    return 'published'
                # Only a concurrent push to main is retryable (deanfi-data's own workflows
                # also push); auth, hook and network failures fail the job.
                if not any(reason in pushed.stderr for reason in RETRYABLE_PUSH):
                    raise RuntimeError(pushed.stderr)
                print(f'Remote advanced during publication; retrying ({attempt + 1}/{attempts})')
            finally:
                git(repo, 'worktree', 'remove', '--force', str(worktree))
    raise RuntimeError('Stock whale publication exhausted retries because main kept advancing')


if __name__ == '__main__':
    command = sys.argv[1] if len(sys.argv) > 1 else ''
    if command == 'base' and len(sys.argv) == 3:
        print(store_tree(sys.argv[2]))
    elif command == 'publish' and len(sys.argv) == 6:
        publish(*sys.argv[2:6])
    else:
        sys.exit(__doc__)
