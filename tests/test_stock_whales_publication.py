"""Stock whale publication: never roll the session store back, retry concurrent pushes."""

import json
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
    write(outputs, 'stock_whale_summary.json', {
        **{key: {} for key in publisher.SUMMARY_KEYS},
        'metadata': {'collection_timestamp': '2026-11-24T21:40:00+00:00'},
    })
    write(outputs, 'stock_whale_trades.json', {'by_ticker': {}})
    write(outputs, 'sessions/2026-11-24.json', {'cursor': 'new'})
    write(outputs, 'sessions/2026-11-25.json', {'cursor': 'new'})
    return remote, seed, data, outputs


def test_publish_replaces_the_store_and_sets_freshness(setup):
    remote, _, data, outputs = setup
    base = publisher.store_tree(data)
    assert publisher.publish(data, outputs, base, 'publish') == 'published'

    assert remote_file(remote, 'stock-whales/sessions/2026-11-24.json') == {'cursor': 'new'}
    assert remote_file(remote, 'stock-whales/sessions/2026-11-25.json') == {'cursor': 'new'}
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
    assert remote_file(remote, 'stock-whales/sessions/2026-11-25.json') == {'cursor': 'new'}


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
    assert remote_file(remote, 'stock-whales/sessions/2026-11-25.json') == {'cursor': 'new'}


def test_malformed_outputs_are_refused(setup):
    _, _, data, outputs = setup
    write(outputs, 'stock_whale_summary.json', {'metadata': {'collection_timestamp': '2026-11-24T21:40:00+00:00'},
                                                'overall_sentiment': {}})
    with pytest.raises(ValueError):
        publisher.publish(data, outputs, publisher.store_tree(data), 'publish')


def test_workflow_serializes_runs_and_skips_publishing_test_runs():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    assert workflow['concurrency'] == {'group': 'stock-whales', 'queue': 'max', 'cancel-in-progress': False}
    publish_job = workflow['jobs']['publish-stock-whales']
    assert publish_job['concurrency']['group'] == 'deanfi-data-repo'
    assert publish_job['if'] == '${{ inputs.test_mode != true }}'
    runs = '\n'.join(step.get('run', '') for step in publish_job['steps'])
    assert 'scripts/publish_stock_whales.py publish' in runs
    assert 'STORE_BASE' in runs
