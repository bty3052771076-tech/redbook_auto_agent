"""Offline regression for admission, history cache, repair and receipt boundaries."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Timer

import pytest

from backend import dialogue_tool_worker as domain
from src.news.history import collect_used_news_url_keys
from src.publish.draft_delivery import content_revision_fingerprint
from src.storage.files import load_post, save_post
from src.storage.models import Execution, StepResult
from src.workflow import resources
from test_conversational_agent_domain_execute import action, retained_post
from test_conversational_agent_store import dialogue_store
from test_conversational_agent_cancellation import no_external_work
from test_memory_optimization import simulated_resources


def test_critical_memory_recovers_even_below_normal_threshold():
    state = {'pressure': 'critical'}
    sample = resources.MemorySample(16 * resources.GIB, int(1.8 * resources.GIB))
    assert resources._pressure(state, sample, 100) == 'critical'
    assert resources._pressure(state, sample, 106) == 'critical'
    assert resources._pressure(state, sample, 112) == 'tight'
    low_commit = resources.MemorySample(16 * resources.GIB, 3 * resources.GIB, 128 * resources.MIB)
    state = {'pressure': 'critical'}
    assert all(resources._pressure(state, low_commit, t) == 'critical' for t in (100, 106, 112, 118))


def test_resource_wait_has_diagnostic_deadline_without_starting_remote_work(simulated_resources, monkeypatch):
    monkeypatch.setenv('REDBOOK_MEMORY_WAIT_TIMEOUT_SECONDS', '0.001')
    monkeypatch.setattr(resources, 'sample_memory', lambda: resources.MemorySample(16 * resources.GIB, 128 * resources.MIB))
    with pytest.raises(RuntimeError, match='RESOURCE_MEMORY_WAIT_TIMEOUT'):
        with resources.memory_slot('image'):
            pytest.fail('Image generation must not start under critical pressure')
    assert resources.resource_status()['active'] == {}


def test_healthy_concurrency_queue_does_not_consume_memory_deadline(simulated_resources, monkeypatch):
    monkeypatch.setenv('REDBOOK_MEMORY_WAIT_TIMEOUT_SECONDS', '0.01')
    ready, release = Event(), Event()
    def hold_slot():
        with resources.memory_slot('image', limit=1):
            ready.set()
            assert release.wait(5)
    with ThreadPoolExecutor(max_workers=1) as pool:
        held = pool.submit(hold_slot)
        assert ready.wait(3)
        timer = Timer(1, release.set)
        timer.start()
        try:
            with resources.memory_slot('image', limit=1):
                assert release.is_set()
        finally:
            release.set()
            timer.cancel()
            held.result(timeout=3)


def test_missing_history_is_not_an_unreadable_history(tmp_path, monkeypatch):
    from src.news import history

    assert history.collect_used_news_url_keys(data_root=tmp_path) == set()
    (tmp_path / 'posts').mkdir()
    original = history.os.listdir

    def denied(path):
        if path == tmp_path / 'posts':
            raise PermissionError('unreadable')
        return original(path)

    monkeypatch.setattr(history.os, 'listdir', denied)
    with pytest.raises(PermissionError):
        history.collect_used_news_url_keys(data_root=tmp_path)


def test_history_versions_are_shared_only_inside_one_candidate(tmp_path, monkeypatch):
    from src.storage.delivery_history import delivered_post_history

    post = tmp_path / 'posts' / 'one' / 'post.json'
    post.parent.mkdir(parents=True)

    def write(name):
        url = 'https://example.test/' + name
        post.write_text(json.dumps(dict(id='one', status='saved_as_draft', created_at='2026-10-01T10:00:00',
                                        platform={'news': {'source_url': url}})), encoding='utf-8')
        return url

    first = write('one')
    stamp = post.stat().st_mtime - 60
    os.utime(post, (stamp, stamp))
    assert delivered_post_history(tmp_path)[0].platform['news']['source_url'] == first
    versions = {}
    stat = Path.stat
    checked = []

    def watch(path, *a, **k):
        if path == post:
            checked.append(path)
        return stat(path, *a, **k)

    monkeypatch.setattr(Path, 'stat', watch)
    assert collect_used_news_url_keys(data_root=tmp_path, file_versions=versions) == {first}
    assert delivered_post_history(tmp_path, file_versions=versions)[0].platform['news']['source_url'] == first
    assert checked == [post]
    second = write('two')
    assert collect_used_news_url_keys(data_root=tmp_path, file_versions=versions) == {second}
    assert delivered_post_history(tmp_path, file_versions=versions)[0].platform['news']['source_url'] == second
    third = write('three')
    assert delivered_post_history(tmp_path)[0].platform['news']['source_url'] == third


def test_incremental_history_invalidation_and_corrupt_cache(tmp_path, monkeypatch):
    post = tmp_path / 'posts' / 'one' / 'post.json'
    post.parent.mkdir(parents=True)
    def write(url, status='saved_as_draft'):
        post.write_text(json.dumps({'status': status, 'platform': {'news': {'source_url': url}}}), encoding='utf-8')
    write('https://example.test/one')
    # An old record may skip the read. The next test covers rapid same-stamp rewrites.
    stamp = post.stat().st_mtime - 60
    os.utime(post, (stamp, stamp))
    assert collect_used_news_url_keys(data_root=tmp_path) == {'https://example.test/one'}
    reads = []
    original = Path.read_bytes
    def read(path, *a, **k):
        reads.append(path)
        return original(path, *a, **k)
    monkeypatch.setattr(Path, 'read_bytes', read)
    assert collect_used_news_url_keys(data_root=tmp_path) == {'https://example.test/one'}
    assert post not in reads
    write('https://example.test/two')
    assert collect_used_news_url_keys(data_root=tmp_path) == {'https://example.test/two'}
    write('https://example.test/three', 'draft')
    assert collect_used_news_url_keys(data_root=tmp_path) == set()
    write('https://example.test/new')
    cache = tmp_path / 'cache/news-history-v1.json'
    cache.write_text('broken', encoding='utf-8')
    assert collect_used_news_url_keys(data_root=tmp_path) == {'https://example.test/new'}
    post.unlink()
    assert collect_used_news_url_keys(data_root=tmp_path) == set()


def test_history_detects_equal_size_rewrite_with_same_timestamp(tmp_path, monkeypatch):
    import time

    post = tmp_path / 'posts' / 'one' / 'post.json'
    post.parent.mkdir(parents=True)
    def write(name):
        url = 'https://example.test/' + name
        post.write_text(json.dumps({'platform': {'news': {'source_url': url}}}), encoding='utf-8')
        return {url}

    first = write('one')
    stamp = post.stat()
    stat = Path.stat
    monkeypatch.setattr(Path, 'stat', lambda p, *a, **kw: stamp if p == post else stat(p, *a, **kw))
    monkeypatch.setattr(time, 'time_ns', lambda: stamp.st_mtime_ns)
    assert collect_used_news_url_keys(data_root=tmp_path) == first
    second = write('two')
    assert collect_used_news_url_keys(data_root=tmp_path) == second
    monkeypatch.setattr(time, 'time_ns', lambda: stamp.st_mtime_ns + 60_000_000_000)
    assert collect_used_news_url_keys(data_root=tmp_path) == second
    open_file = Path.open
    def cached_only(path, *args, **kwargs):
        assert path != post, 'An unchanged historical post must not be reread'
        return open_file(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', cached_only)
    assert collect_used_news_url_keys(data_root=tmp_path) == second


def test_tool_exception_keeps_cause_and_redacts_stack(action, monkeypatch):
    secret = 'do-not-leak-fixture-secret'
    action.env['FIXTURE_API_KEY'] = secret
    def fail(*args, **kwargs):
        raise RuntimeError('Unexpected failure in parser; secret=' + secret)
    monkeypatch.setattr(domain, '_invoke', fail)
    result = action.execute('capabilities', {})
    assert result['error_code'] == 'TOOL_EXECUTION_FAILED'
    assert 'failure in parser' in result['error']['message']
    retained = Path(result['diagnostic']).read_text(encoding='utf-8')
    assert 'RuntimeError' in retained
    assert secret not in retained + json.dumps(result) + action.output.getvalue()


def test_revision_is_versioned_reviewed_local_and_preserves_source(action, monkeypatch):
    post = retained_post(action, news=True)
    version = content_revision_fingerprint(post)
    monkeypatch.setattr(domain, '_review', lambda post, context: {'passed': True, 'errors': []})
    result = action.execute('revise_draft', {'post_id': post.id, 'expected_revision': version, 'title': 'Clear subject'})
    assert result['ok']
    current = load_post(post.id, base=action.root / 'data')
    assert current.title == 'Clear subject' and current.platform == post.platform and current.assets == post.assets
    assert list((action.root / 'data/posts' / post.id / 'revisions').glob('*.json'))
    stale = action.execute('revise_draft', {'post_id': post.id, 'expected_revision': version, 'title': 'Stale version'})
    assert stale['error_code'] == 'DRAFT_VERSION_CHANGED'
    current.platform['xhs_draft'] = {'revision_fingerprint': content_revision_fingerprint(current)}
    save_post(current, base=action.root / 'data')
    blocked = action.execute('revise_draft', {'post_id': post.id, 'expected_revision': content_revision_fingerprint(current), 'title': 'No remote edits'})
    assert blocked['error_code'] == 'DRAFT_ALREADY_DELIVERED'


@pytest.mark.parametrize('positive', [False, True])
def test_reconcile_never_writes_platform_or_trusts_incomplete_evidence(action, monkeypatch, positive):
    from src.publish import playwright_steps
    post = retained_post(action)
    calls = []
    def readonly(post, **kwargs):
        calls.append(kwargs)
        return Execution(post_id=post.id, result='verified_draft', steps=[StepResult(
            name='readback_saved_draft', status='success', detail=json.dumps({
                'read_only': True, 'title_ok': True, 'body_ok': positive, 'image_ok': True,
                'actual_image_count': 1, 'expected_image_count': 1}))])
    monkeypatch.setattr(playwright_steps, '_run_update_draft_sync_unlocked', readonly)
    result = action.execute('reconcile_draft', {'post_id': post.id})
    assert result['ok'] is positive
    assert calls and calls[0]['dry_run'] is True and calls[0]['headless'] is True
    if positive:
        assert result['platform_receipt_confirmed'] is True and result['platform_readonly'] is True
    else:
        assert result['error_code'] == 'DRAFT_RECEIPT_UNCERTAIN'
        assert not load_post(post.id, base=action.root / 'data').platform.get('xhs_draft')
