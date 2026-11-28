"""Publish stock whale outputs and their session store to deanfi-data.

The session store (stock-whales/sessions/) is read back by the next collection, so a
publish must never replace a newer store with an older one. The collect job records the
store's git tree id when it checks the store out (`base`); `publish` re-checks it against
origin/main before every push attempt and keeps the remote store when it has moved.

Usage:
  python scripts/publish_stock_whales.py base <data-repo>
      Print the session store tree id at the checkout's HEAD ("none" when absent).
  python scripts/publish_stock_whales.py publish <data-repo> <outputs-dir> <base> <message>
      <outputs-dir> holds stock_whale_summary.json, stock_whale_trades.json,
      stock_whale_sessions_manifest.json and sessions/.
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
MANIFEST = 'stock_whale_sessions_manifest.json'
TIERS = ('notable', 'large', 'whale', 'mega_whale')
TIER_FIELDS = ('count', 'value', 'dark_pool_count')
# Keys the website reads from the summary; an empty view still carries all of them.
SUMMARY_KEYS = ('metadata', 'overall_sentiment', 'dark_pool_sentiment', 'lit_exchange_sentiment',
                'top_bullish_trades', 'top_bearish_trades', 'sector_sentiment', 'exchange_breakdown')
# A push that lost a race with another writer; anything else (auth, network) fails the job.
RETRYABLE_PUSH = ('(fetch first)', '(non-fast-forward)', 'rejected', 'failed to update ref')


def git(repo, *args, check=True):
    return subprocess.run(['git', *args], cwd=repo, capture_output=True, text=True, check=check)


def store_tree(repo, ref='HEAD'):
    """Git tree id of the session store at `ref`, or 'none' when the store is absent.

    Any git error (bad ref, not a repository) raises instead of reading as 'none'.
    """
    commit = git(repo, 'rev-parse', '--verify', f'{ref}^{{commit}}').stdout.strip()
    entry = git(repo, 'ls-tree', commit, '--', STORE).stdout.split()
    # "040000 tree <id>\t<path>"; no output when the path is absent.
    if not entry:
        return 'none'
    if entry[1] != 'tree':
        raise ValueError(f'{STORE} is not a directory at {ref}')
    return entry[2]


def published_collection_time(repo, ref):
    """collection_timestamp of the summary published at `ref`, or None."""
    shown = git(repo, 'show', f'{ref}:{SECTION}/{OUTPUTS[0]}', check=False)
    if shown.returncode != 0:
        return None
    try:
        published = datetime.fromisoformat(json.loads(shown.stdout)['metadata']['collection_timestamp'])
    except (ValueError, KeyError, TypeError):
        return None
    # Summaries from before this publisher stored naive timestamps; those runs used
    # datetime.now() on UTC runners, so read them as UTC.
    return published if published.tzinfo else published.replace(tzinfo=timezone.utc)


def validate(outputs):
    """Validate the outputs; return (collection time, session file names to publish)."""
    outputs = Path(outputs)
    summary = json.loads((outputs / OUTPUTS[0]).read_text())
    trades = json.loads((outputs / OUTPUTS[1]).read_text())
    missing = [key for key in SUMMARY_KEYS if key not in summary]
    if missing or 'by_ticker' not in trades:
        raise ValueError(f'Stock whale outputs are malformed (missing {missing or ["by_ticker"]})')
    tiers = summary.get('tier_breakdown') or {}
    if not all(isinstance(tiers.get(tier, {}).get(field), (int, float)) for tier in TIERS for field in TIER_FIELDS):
        raise ValueError(f'tier_breakdown must have {TIER_FIELDS} for every tier in {TIERS}')
    collected = datetime.fromisoformat(summary['metadata']['collection_timestamp'])
    if collected.tzinfo is None:
        raise ValueError('collection_timestamp must include a timezone')

    manifest = json.loads((outputs / MANIFEST).read_text())
    files = manifest['files']
    if manifest['count'] != len(files) or len(set(files)) != len(files):
        raise ValueError('Session manifest count does not match its file list')
    for name in files:
        # Raises when a listed file is missing or does not parse.
        session = json.loads((outputs / 'sessions' / name).read_text())
        if f"{session['session_date']}.json" != name:
            raise ValueError(f'Session file {name} holds session {session["session_date"]}')
    return collected, files


def write_outputs(worktree, outputs, stamp, session_files):
    outputs = Path(outputs)
    section = worktree / SECTION
    section.mkdir(parents=True, exist_ok=True)
    for name in OUTPUTS:
        shutil.copy2(outputs / name, section / name)
    # Replace the store, so sessions the collector pruned are deleted too.
    store = worktree / STORE
    shutil.rmtree(store, ignore_errors=True)
    store.mkdir(parents=True)
    for name in session_files:
        shutil.copy2(outputs / 'sessions' / name, store / name)
    fp = worktree / FRESHNESS
    freshness = json.loads(fp.read_text()) if fp.exists() else {}
    freshness.setdefault('sections', {})[SECTION] = {'last_updated': stamp}
    fp.write_text(json.dumps(freshness, indent=2))


def publish(repo, outputs, base, message, attempts=3):
    """Returns 'published', 'unchanged' or 'superseded'; raises on any other failure."""
    repo = Path(repo).resolve()
    collected, session_files = validate(outputs)
    if not session_files and base != 'none':
        # Never write an empty payload over a good store.
        raise ValueError('The artifact has no session files but the published store does')
    stamp = collected.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    for attempt in range(attempts):
        git(repo, 'fetch', 'origin', 'main')
        remote = git(repo, 'rev-parse', 'FETCH_HEAD').stdout.strip()
        current = store_tree(repo, remote)
        published = published_collection_time(repo, remote)
        if published is not None and collected < published:
            # A rerun of an older run's publish job: the published data is newer.
            print(f'::warning::Published stock whale data ({published.isoformat()}) is newer than this '
                  f'collection ({collected.isoformat()}); skipping this publish.')
            return 'superseded'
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
                write_outputs(worktree, outputs, stamp, session_files)
                git(worktree, 'add', '-A', '--', SECTION, FRESHNESS)
                if git(worktree, 'diff', '--cached', '--quiet', check=False).returncode == 0:
                    print('No stock whale changes to commit')
                    return 'unchanged'
                git(worktree, 'commit', '-m', message)
                pushed = git(worktree, 'push', 'origin', 'HEAD:refs/heads/main', check=False)
                if pushed.returncode == 0:
                    print('Published stock whale data')
                    return 'published'
                # Only a push that lost a race (deanfi-data's own workflows also push) is
                # retried, after a fresh fetch and base check; others fail the job.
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
