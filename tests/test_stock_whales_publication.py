"""Stock whale publication: never roll the session store back, retry concurrent pushes."""

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import publish_stock_whales as publisher

WORKFLOW = Path(__file__).parents[1] / '.github/workflows/stock-whales.yml'


def write(root, path, data):
    target = Path(root) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data))


def clone(tmp_path, remote, name):
    repo = tmp_path / name
    publisher.git(tmp_path, 'clone', str(remote), str(repo))
    for key, value in [('user.name', 'Test'), ('user.email', 'test@example.com')]:
        publisher.git(repo, 'config', key, value)
    return repo


def push_change(repo, path, data, message='other'):
    publisher.git(repo, 'pull', '--quiet', 'origin', 'main')
    write(repo, path, data)
    publisher.git(repo, 'add', '.')
    publisher.git(repo, 'commit', '-m', message)
    publisher.git(repo, 'push', 'origin', 'main')


def remote_file(remote, path):
    shown = publisher.git(remote, 'show', f'main:{path}', check=False)
    return json.loads(shown.stdout) if shown.returncode == 0 else None


@pytest.fixture
def setup(tmp_path):
    remote = tmp_path / 'remote.git'
    publisher.git(tmp_path, 'init', '--bare', '--initial-branch=main', str(remote))
    seed = clone(tmp_path, remote, 'seed')
    write(seed, 'stock-whales/sessions/2026-11-10.json', {'old': True})
    write(seed, 'stock-whales/sessions/2026-11-24.json', {'cursor': 'old'})
    write(seed, publisher.FRESHNESS, {'sections': {'options-whales': {'last_updated': 'keep'}}})
    publisher.git(seed, 'add', '.')
    publisher.git(seed, 'commit', '-m', 'baseline')
    publisher.git(seed, 'push', 'origin', 'main')

    data = clone(tmp_path, remote, 'data')
    outputs = tmp_path / 'outputs'
    write_summary(outputs, '2026-11-24T21:40:00+00:00')
    write(outputs, 'stock_whale_trades.json', {'by_ticker': {}})
    write(outputs, 'sessions/2026-11-24.json', {'session_date': '2026-11-24', 'cursor': 'new'})
    write(outputs, 'sessions/2026-11-25.json', {'session_date': '2026-11-25', 'cursor': 'new'})
    write(outputs, publisher.MANIFEST, {'count': 2, 'files': ['2026-11-24.json', '2026-11-25.json']})
    return remote, seed, data, outputs


def write_summary(outputs, collected):
    write(outputs, 'stock_whale_summary.json', {
        **{key: {} for key in publisher.SUMMARY_KEYS},
        'metadata': {'collection_timestamp': collected},
        'tier_breakdown': {tier: {'count': 0, 'value': 0, 'dark_pool_count': 0} for tier in publisher.TIERS},
    })


def test_publish_replaces_the_store_and_sets_freshness(setup):
    remote, _, data, outputs = setup
    base = publisher.store_tree(data)
    assert publisher.publish(data, outputs, base, 'publish') == 'published'

    assert remote_file(remote, 'stock-whales/sessions/2026-11-24.json') == {'session_date': '2026-11-24', 'cursor': 'new'}
    assert remote_file(remote, 'stock-whales/sessions/2026-11-25.json') == {'session_date': '2026-11-25', 'cursor': 'new'}
    assert remote_file(remote, 'stock-whales/sessions/2026-11-10.json') is None  # pruned
    assert remote_file(remote, 'stock-whales/stock_whale_trades.json') == {'by_ticker': {}}
    assert remote_file(remote, publisher.FRESHNESS)['sections'] == {
        'options-whales': {'last_updated': 'keep'},
        'stock-whales': {'last_updated': '2026-11-24T21:40:00Z'},
    }


def test_stale_store_base_is_never_published(setup):
    remote, seed, data, outputs = setup
    base = publisher.store_tree(data)
    # A newer run publishes its store after this run checked the store out.
    push_change(seed, 'stock-whales/sessions/2026-11-24.json', {'cursor': 'newer'})

    assert publisher.publish(data, outputs, base, 'publish') == 'superseded'
    assert remote_file(remote, 'stock-whales/sessions/2026-11-24.json') == {'cursor': 'newer'}
    assert remote_file(remote, 'stock-whales/stock_whale_trades.json') is None


def test_first_publish_to_an_empty_store(tmp_path, setup):
    remote, seed, _, outputs = setup
    publisher.git(seed, 'rm', '-r', '--quiet', 'stock-whales')
    publisher.git(seed, 'commit', '-m', 'drop store')
    publisher.git(seed, 'push', 'origin', 'main')
    data = clone(tmp_path, remote, 'fresh')
    assert publisher.store_tree(data) == 'none'
    assert publisher.publish(data, outputs, 'none', 'publish') == 'published'
    assert remote_file(remote, 'stock-whales/sessions/2026-11-25.json') == {'session_date': '2026-11-25', 'cursor': 'new'}


def test_concurrent_push_is_retried_and_rechecks_the_base(setup, monkeypatch):
    remote, seed, data, outputs = setup
    base = publisher.store_tree(data)
    real_git = publisher.git
    raced = []

    def racing_git(repo, *args, **kwargs):
        # Another workflow pushes to main between our fetch and our first push.
        if args[:1] == ('push',) and not raced:
            raced.append(True)
            push_change(seed, 'daily/snapshot.json', {'value': 1})
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(publisher, 'git', racing_git)
    assert publisher.publish(data, outputs, base, 'publish') == 'published'
    assert remote_file(remote, 'daily/snapshot.json') == {'value': 1}
    assert remote_file(remote, 'stock-whales/sessions/2026-11-25.json') == {'session_date': '2026-11-25', 'cursor': 'new'}


def test_malformed_outputs_are_refused(setup):
    _, _, data, outputs = setup
    write(outputs, 'stock_whale_summary.json', {'metadata': {'collection_timestamp': '2026-11-24T21:40:00+00:00'},
                                                'overall_sentiment': {}})
    with pytest.raises(ValueError):
        publisher.publish(data, outputs, publisher.store_tree(data), 'publish')


def test_summary_without_every_tier_is_refused(setup):
    _, _, data, outputs = setup
    summary = json.loads((outputs / 'stock_whale_summary.json').read_text())
    summary['tier_breakdown'] = {}
    write(outputs, 'stock_whale_summary.json', summary)
    with pytest.raises(ValueError):
        publisher.publish(data, outputs, publisher.store_tree(data), 'publish')


def test_incomplete_store_artifact_never_replaces_the_store(setup):
    remote, _, data, outputs = setup
    base = publisher.store_tree(data)
    (outputs / 'sessions/2026-11-25.json').unlink()  # listed in the manifest, missing
    with pytest.raises(FileNotFoundError):
        publisher.publish(data, outputs, base, 'publish')

    for path in (outputs / 'sessions').glob('*.json'):
        path.unlink()
    write(outputs, publisher.MANIFEST, {'count': 0, 'files': []})
    with pytest.raises(ValueError):
        publisher.publish(data, outputs, base, 'publish')
    assert remote_file(remote, 'stock-whales/sessions/2026-11-24.json') == {'cursor': 'old'}


def test_older_collection_never_replaces_newer_published_data(setup):
    remote, _, data, outputs = setup
    base = publisher.store_tree(data)
    assert publisher.publish(data, outputs, base, 'publish') == 'published'
    # A rerun of an older run's publish job, with the store unchanged since.
    write_summary(outputs, '2026-11-24T20:40:00+00:00')
    assert publisher.publish(data, outputs, publisher.store_tree(data, 'origin/main'), 'rerun') == 'superseded'
    published = remote_file(remote, 'stock-whales/stock_whale_summary.json')
    assert published['metadata']['collection_timestamp'] == '2026-11-24T21:40:00+00:00'


def test_naive_published_timestamp_from_the_old_collector_is_read_as_utc(setup):
    # The pre-session-store collector wrote naive UTC timestamps; the first publish over
    # one must compare them, not crash.
    remote, seed, data, outputs = setup
    push_change(seed, 'stock-whales/stock_whale_summary.json',
                {'metadata': {'collection_timestamp': '2026-11-24T10:41:17'}}, 'old collector summary')
    publisher.git(data, 'pull', '--quiet', 'origin', 'main')
    assert publisher.publish(data, outputs, publisher.store_tree(data), 'publish') == 'published'
    published = remote_file(remote, 'stock-whales/stock_whale_summary.json')
    assert published['metadata']['collection_timestamp'] == '2026-11-24T21:40:00+00:00'


def test_store_tree_raises_on_git_errors(setup, tmp_path, monkeypatch):
    _, _, data, _ = setup
    with pytest.raises(subprocess.CalledProcessError):
        publisher.store_tree(data, 'no-such-ref')
    plain = tmp_path / 'plain'
    plain.mkdir()
    monkeypatch.setenv('GIT_CEILING_DIRECTORIES', str(tmp_path))  # not inside any repository
    with pytest.raises(subprocess.CalledProcessError):
        publisher.store_tree(plain)


def test_failed_ref_update_is_retried_after_a_fresh_base_check(setup, monkeypatch):
    remote, _, data, outputs = setup
    base = publisher.store_tree(data)
    real_git = publisher.git
    failed = []

    def flaky_git(repo, *args, **kwargs):
        if args[:1] == ('push',) and not failed:
            failed.append(True)
            return subprocess.CompletedProcess(args, 1, '', ' ! [remote rejected] HEAD -> main (failed to update ref)')
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(publisher, 'git', flaky_git)
    assert publisher.publish(data, outputs, base, 'publish') == 'published'
    assert remote_file(remote, 'stock-whales/sessions/2026-11-25.json') == {'session_date': '2026-11-25', 'cursor': 'new'}


def test_workflow_serializes_runs_and_skips_publishing_test_runs():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    assert workflow['concurrency'] == {'group': 'stock-whales', 'queue': 'max', 'cancel-in-progress': False}
    publish_job = workflow['jobs']['publish-stock-whales']
    assert publish_job['concurrency']['group'] == 'deanfi-data-repo'
    assert publish_job['if'] == '${{ inputs.test_mode != true }}'
    runs = '\n'.join(step.get('run', '') for step in publish_job['steps'])
    assert 'scripts/publish_stock_whales.py publish' in runs
    assert 'STORE_BASE' in runs
