"""Result and revision contracts: disposable PostgreSQL, no external work."""
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from uuid import UUID

import pytest

from backend import dialogue_tool_worker as domain
from src.agent.capabilities.models import CapabilityError
from src.images.minimax_images import MiniMaxImageAPIError
from src.knowledge.store import KnowledgeStore
from src.publish.draft_delivery import content_revision_fingerprint
from src.storage.files import load_post, save_post
from src.storage.models import Execution, Post, PostStatus, StepResult
from test_conversational_agent_cancellation import no_external_work
from test_conversational_agent_domain_execute import action, retained_post
from test_conversational_agent_store import dialogue_store


def test_postgres_numeric_scores_round_trip_without_requery(action, monkeypatch):
    calls = []
    secret = 'contract-secret-must-not-leak'
    action.env['FIXTURE_API_KEY'] = secret

    def search(self, query, **kwargs):
        calls.append((query, kwargs))
        with action.store.knowledge.connection() as conn:
            assert conn.execute('SELECT current_database() AS db').fetchone()['db'].startswith('redbook_agent_test_')
            rows = conn.execute("""SELECT 1.0 / (60 + rank) AS score,
                'd262555e-4b47-4635-bbbf-802388134179'::uuid AS record_id,
                '2026-11-20'::date AS source_published_at,
                '2026-11-20 04:00:00+00'::timestamptz AS observed_at,
                12345678901234567890.123456789::numeric AS exact
                FROM generate_series(1, 2) AS rank ORDER BY score DESC""").fetchall()
        for row in rows:
            assert isinstance(row['score'], Decimal)
            row['metadata'] = {'nested': [{'amount': row.pop('exact'), 'document': secret,
                'identity': UUID('d262555e-4b47-4635-bbbf-802388134179'), 'date': date(2026, 11, 20),
                'time': datetime(2026, 11, 20, 4, tzinfo=timezone.utc)}]}
        return rows

    monkeypatch.setattr(KnowledgeStore, 'search', search)
    result = action.execute('knowledge_search', {'query': 'contract', 'purpose': 'evidence'})
    assert result['ok'] and len(calls) == 1
    assert calls[0][1]['account_namespace'] == action.caps.namespace
    assert all(type(row['score']) is float for row in result['rows'])
    assert result['rows'][0]['score'] > result['rows'][1]['score']
    assert result['rows'][0]['score'] == pytest.approx(1 / 61)
    row = result['rows'][0]
    assert row['source_published_at'] == '2026-11-20'
    assert datetime.fromisoformat(row['observed_at']).tzinfo is not None
    metadata = row['metadata']['nested'][0]
    assert metadata['amount'] == '12345678901234567890.123456789'
    assert metadata['identity'] == row['record_id']
    assert metadata['time'] == '2026-11-20T04:00:00+00:00'
    assert metadata['date'] == '2026-11-20'
    assert secret not in json.dumps(result, allow_nan=False) + action.output.getvalue()


@pytest.mark.parametrize('field,value', [
    ('score', Decimal('NaN')), ('score', Decimal('sNaN')), ('score', Decimal('Infinity')),
    ('score', Decimal('-Infinity')), ('score', Decimal('1e9999')),
    ('score', float('nan')), ('score', float('inf')),
    ('body', object()), ('body', Decimal('1.23')), ('body', date(2026, 11, 20)),
])
def test_invalid_result_is_locatable_not_missing(action, monkeypatch, field, value):
    monkeypatch.setattr(KnowledgeStore, 'search', lambda *a, **k: [{field: value}])
    result = action.execute('knowledge_search', {'query': 'contract'})
    assert result['error_code'] == 'RESULT_SERIALIZATION_FAILED'
    assert result['error']['field_path'] == '$.rows[0].' + field
    assert result['status'] == 'failed' and result['side_effect_state'] == 'read_only'
    assert result['retryable'] is False
    assert json.loads(json.dumps(result, allow_nan=False)) == result


@pytest.mark.parametrize('value', [object(), Decimal('NaN'), float('-inf')])
def test_nested_metadata_is_not_silently_stringified(action, monkeypatch, value):
    monkeypatch.setattr(KnowledgeStore, 'search', lambda *a, **k: [{'metadata': {'items': [{'value': value}]}}])
    result = action.execute('knowledge_search', {'query': 'contract'})
    assert result['error_code'] == 'RESULT_SERIALIZATION_FAILED'
    assert result['error']['field_path'] == '$.rows[0].metadata.items[0].value'


@pytest.mark.parametrize('failure', ['public_error', 'stopped', 'redaction', 'diagnostic'])
def test_exception_results_and_diagnostics_are_protected(action, monkeypatch, failure):
    class InvalidPublicError(CapabilityError):
        def public(self):
            return {'code': self.code, 'detail': object()}

    def invoke(*args):
        if failure == 'public_error':
            raise InvalidPublicError('CONTRACT_ERROR', 'fixture')
        if failure == 'stopped':
            raise domain._ActionStopped({'code': 'EXECUTION_NOT_ACTIVE', 'detail': object()})
        raise RuntimeError('fixture failure')

    monkeypatch.setattr(domain, '_invoke', invoke)
    original_redact, original_write = domain._redact, Path.write_text
    if failure == 'redaction':
        def redact(value, env):
            if isinstance(value, dict) and 'tool' in value:
                raise ValueError('private document must not be echoed')
            return original_redact(value, env)
        monkeypatch.setattr(domain, '_redact', redact)
    if failure == 'diagnostic':
        def write(path, *args, **kwargs):
            if path.name == 'error.log':
                raise PermissionError('diagnostic is not writable')
            return original_write(path, *args, **kwargs)
        monkeypatch.setattr(Path, 'write_text', write)
    result = action.execute('capabilities', {})
    assert result['error_code'] == ('TOOL_EXECUTION_FAILED' if failure == 'diagnostic' else 'RESULT_SERIALIZATION_FAILED')
    assert 'private document' not in json.dumps(result) + action.output.getvalue()
    if failure in {'public_error', 'stopped'}:
        assert result['error']['field_path'] == '$.error.detail'


def test_first_atomic_write_failure_persists_error_not_success(action, monkeypatch):
    original, attempts = domain.atomic_json, []

    def write(path, result):
        attempts.append(result)
        if len(attempts) == 1:
            raise OSError('postgresql://user:private-password@host/private-document')
        return original(path, result)

    monkeypatch.setattr(domain, 'atomic_json', write)
    result = action.execute('capabilities', {})
    assert len(attempts) == 2 and attempts[0]['ok'] is True
    assert result['error_code'] == 'RESULT_SERIALIZATION_FAILED'
    assert 'private-password' not in json.dumps(result) + action.output.getvalue()
    assert not any(json.loads(line).get('status') == 'succeeded' for line in action.output.getvalue().splitlines())


def test_unwritable_result_uses_minimal_stdout_error(action, monkeypatch):
    def write(*args):
        raise PermissionError('private document and password must not be emitted')

    monkeypatch.setattr(domain, 'atomic_json', write)
    result = domain.execute('capabilities', {}, action.env, action.context)
    assert result['ok'] is False and result['result_persisted'] is False
    assert not (Path(action.context['directory']) / 'result.json').exists()
    envelopes = [json.loads(line) for line in action.output.getvalue().splitlines()]
    envelope = next(item for item in envelopes if item['type'] == 'tool_result_error')
    assert envelope['action_id'] == action.context['action_id']
    assert envelope['tool'] == 'capabilities'
    assert envelope['result'] == result
    assert envelope['result']['error_code'] == 'RESULT_SERIALIZATION_FAILED'
    assert 'private document' not in action.output.getvalue()


def test_unwritable_action_directory_does_not_start_work(action, monkeypatch):
    original = Path.mkdir
    directory = Path(action.context['directory'])

    def mkdir(path, *args, **kwargs):
        if path == directory:
            raise PermissionError('fixture directory is not writable')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'mkdir', mkdir)
    monkeypatch.setattr(domain, '_invoke', lambda *a: pytest.fail('Business work must not start'))
    result = domain.execute('capabilities', {}, action.env, action.context)
    assert result['error_code'] == 'RESULT_SERIALIZATION_FAILED'
    assert result['side_effect_state'] == 'not_started' and result['result_persisted'] is False
    assert not directory.exists()


@pytest.mark.parametrize('name,args,confirmed', [
    ('generate_news', {'material_id': 'fixture', 'column': 'daily_news'}, False),
    ('create_image', {'post_id': 'fixture'}, False),
    ('save_draft', {'post_id': 'fixture'}, False),
])
def test_writeback_failure_never_erases_possible_side_effects(action, monkeypatch, name, args, confirmed):
    calls = []

    def invoke(*args):
        calls.append(args[0])
        return {'value': object(), 'platform_receipt_confirmed': confirmed}

    monkeypatch.setattr(domain, '_invoke', invoke)
    result = action.execute(name, args)
    assert calls == [name]
    assert result['error_code'] == 'RESULT_SERIALIZATION_FAILED' and not result['retryable']
    assert result['side_effect_state'] == ('write_confirmed' if confirmed else 'unknown')
    assert result['status'] == ('failed' if confirmed else 'uncertain')


def test_wrapped_ccswitch_unavailable_is_not_retried(action, monkeypatch):
    from src.images.ccswitch_images import CCSwitchImageError
    from src.workflow import create_post
    post = retained_post(action, news=True)

    def unavailable(**kwargs):
        raise RuntimeError('AI image required; provider=ccswitch failed') from CCSwitchImageError('CCSWITCH_HTTP_503')

    monkeypatch.setattr(create_post, '_fetch_daily_news_related_images', unavailable)
    result = action.execute('create_image', {'post_id': post.id})
    assert result['error_code'] == result['error']['code'] == 'CCSWITCH_HTTP_503'
    assert result['status'] == 'failed' and result['side_effect_state'] == 'not_started'
    assert result['retryable'] is False


@pytest.mark.parametrize('kind', ['typed', 'wrapped', 'legacy'])
def test_minimax_policy_rejection_retains_code_without_retry(action, monkeypatch, kind):
    from src.workflow import create_post
    post = retained_post(action, news=True)
    calls = []

    def reject(**kwargs):
        calls.append(kwargs)
        error = MiniMaxImageAPIError(url='https://fixture.invalid/images', status=200,
            code='1026', message='input new_sensitive')
        if kind == 'wrapped':
            raise RuntimeError('AI image required; provider=minimax failed') from error
        if kind == 'legacy':
            raise RuntimeError('AI image required; provider=minimax failed: MiniMax image API error: 200: 1026: input new_sensitive')
        raise error

    monkeypatch.setattr(create_post, '_fetch_daily_news_related_images', reject)
    result = action.execute('create_image', {'post_id': post.id})
    assert result['error_code'] == result['error']['code'] == 'IMAGE_POLICY_REJECTED'
    assert result['error']['provider_code'] == '1026'
    assert result['error']['provider_message'] == 'input new_sensitive'
    assert result['error']['provider_status'] == 200
    assert result['status'] == 'failed' and not result['retryable'] and len(calls) == 1
    assert load_post(post.id, base=action.root / 'data').assets == post.assets


@pytest.mark.parametrize('name,error', [
    ('create_image', RuntimeError('input new_sensitive in unrelated local text')),
    ('create_image', MiniMaxImageAPIError(url='https://fixture.invalid', status=429, code='1008', message='rate limit')),
    ('knowledge_search', RuntimeError('MiniMax image API error: 200: 1026: input new_sensitive')),
])
def test_nonpolicy_and_nonimage_errors_keep_their_classification(action, monkeypatch, name, error):
    def invoke(*args):
        raise error
    monkeypatch.setattr(domain, '_invoke', invoke)
    result = action.execute(name, {'post_id': 'fixture'} if name == 'create_image' else {'query': 'fixture'})
    assert result['error_code'] != 'IMAGE_POLICY_REJECTED'


@pytest.fixture
def revision_post(action):
    action.context['current_date'] = '2026-11-20T12:00:00+08:00'
    post = Post(title='实验结果更新', body='日期：2026-11-20\n内容：研究团队公布实验结果。\n评价：结果仍需后续验证。',
        status=PostStatus.approved, platform={'news': {'column': 'daily_news', 'image_policy': 'ai_required',
            'picked': {'title': '研究团队公布实验结果', 'url': 'https://fixture.invalid/experiment',
                'seendate': '20261120T040000Z', 'description': '研究团队公布实验结果。结果仍需后续验证。'}},
            'quality_gate': {'ok': True, 'vision': {'ok': True, 'score': 99}}})
    save_post(post, base=action.root / 'data')
    action.context['owned_post_ids'].append(post.id)
    return post


def test_missing_images_do_not_rollback_valid_text_but_still_block_upload(action, revision_post):
    post = revision_post
    result = action.execute('revise_draft', {'post_id': post.id,
        'expected_revision': content_revision_fingerprint(post), 'title': '研究结果更新'})
    assert result['ok'] and result['review_invalidated'] and not result['delivery_ready']
    assert not result['review']['passed'] and len(result['review']['readiness_errors']) == 2
    current = load_post(post.id, base=action.root / 'data')
    assert current.title == '研究结果更新' and current.status == PostStatus.draft
    assert current.platform['news'] == post.platform['news'] and not current.assets
    assert 'quality_gate' not in current.platform
    revisions = list((action.root / 'data/posts' / post.id / 'revisions').glob('*.json'))
    assert len(revisions) == 1
    assert json.loads(revisions[0].read_text(encoding='utf-8'))['content']['before']['platform']['quality_gate']['ok']
    review = action.execute('review_draft', {'post_id': post.id})
    assert not review['passed']
    saved = action.execute('save_draft', {'post_id': post.id})
    assert saved['error_code'] == 'DRAFT_REVIEW_FAILED'
    assert saved['next_action'] == 'create_image'
    assert not load_post(post.id, base=action.root / 'data').uploaded


def test_revision_with_image_preserves_asset_and_invalidates_old_review(action, revision_post):
    post = revision_post
    post.assets = retained_post(action).assets
    post.platform['images'] = [{'provider': 'minimax'}]
    save_post(post, base=action.root / 'data')
    result = action.execute('revise_draft', {'post_id': post.id,
        'expected_revision': content_revision_fingerprint(post), 'title': '研究结果更新'})
    assert result['ok'] and result['review']['passed'] and result['review_invalidated']
    current = load_post(post.id, base=action.root / 'data')
    assert current.assets == post.assets and current.platform['images'] == post.platform['images']
    assert 'quality_gate' not in current.platform and current.status == PostStatus.draft


@pytest.mark.parametrize('failure', ['source_url', 'expired', 'body_date', 'duplicate', 'numeric',
    'body_integrity', 'required_vision', 'wrong_provider', 'broken_image', 'other_review'])
def test_revision_keeps_every_nonreadiness_gate(action, revision_post, monkeypatch, failure):
    from src.workflow import quality_gate
    post, body = revision_post, revision_post.body
    if failure == 'source_url':
        post.platform['news']['picked']['url'] = ''
    elif failure == 'expired':
        post.platform['news']['picked']['seendate'] = '20260101T040000Z'
    elif failure == 'body_date':
        body = body.replace('2026-11-20', '2026-11-19')
    elif failure == 'duplicate':
        previous = post.model_copy(deep=True)
        previous.id, previous.status, previous.uploaded = 'previous-delivered', PostStatus.saved_draft, True
        save_post(previous, base=action.root / 'data')
    elif failure == 'numeric':
        body = body.replace('公布实验结果', '公布9999项实验结果')
    elif failure == 'body_integrity':
        body = ''
    elif failure == 'required_vision':
        action.env['AUTO_VLM_SCORE_REQUIRED'] = '1'
    elif failure in {'wrong_provider', 'broken_image'}:
        post.assets = retained_post(action).assets
        post.platform['images'] = [{'provider': 'pexels' if failure == 'wrong_provider' else 'minimax'}]
        if failure == 'broken_image':
            Path(post.assets[0].path).write_bytes(b'not an image')
    elif failure == 'other_review':
        original = quality_gate.validate_post_batch
        def review(*args, **kwargs):
            report = original(*args, **kwargs)
            return quality_gate.BatchQualityReport((*report.issues,
                quality_gate.QualityIssue('unrecognized_guard', 'A mandatory guard failed', post.id)))
        monkeypatch.setattr(quality_gate, 'validate_post_batch', review)
    save_post(post, base=action.root / 'data')
    path = action.root / 'data/posts' / post.id / 'post.json'
    before = path.read_bytes()
    result = action.execute('revise_draft', {'post_id': post.id,
        'expected_revision': content_revision_fingerprint(post), 'title': '研究结果更新', 'body': body})
    assert not result['ok']
    assert result['error_code'] in {'DRAFT_REVIEW_FAILED', 'UNSUPPORTED_NUMERIC_CLAIM', 'TOOL_ARGUMENTS_INVALID'}
    assert path.read_bytes() == before
    assert not list((path.parent / 'revisions').glob('*.json'))


def test_review_failure_retains_not_started_phase(action, revision_post):
    result = action.execute('save_draft', {'post_id': revision_post.id})
    assert result['error_code'] == 'DRAFT_REVIEW_FAILED'
    assert result['status'] == 'failed' and result['side_effect_state'] == 'not_started'
    phase = json.loads((Path(action.context['directory']) / 'phase.json').read_text(encoding='utf-8'))
    assert phase['phase'] == 'not_started'
    assert phase['action_id'] == action.context['action_id'] and phase['post_id'] == revision_post.id
    assert phase['revision'] == content_revision_fingerprint(revision_post)


def test_browser_admission_failure_never_marks_remote_write_unknown(action, monkeypatch):
    from contextlib import contextmanager
    from src.publish import concurrency

    post = retained_post(action)

    @contextmanager
    def no_memory(kind):
        assert kind == 'browser'
        raise RuntimeError('RESOURCE_MEMORY_WAIT_TIMEOUT: browser waited 120s; pressure=critical; no remote action started')
        yield

    monkeypatch.setattr(concurrency, 'memory_slot', no_memory)
    result = action.execute('save_draft', {'post_id': post.id})
    phase = json.loads((Path(action.context['directory']) / 'phase.json').read_text(encoding='utf-8'))
    assert phase['phase'] == 'not_started'
    assert result['status'] == 'failed' and result['side_effect_state'] == 'not_started'
    assert result['error_code'] == 'RESOURCE_MEMORY_WAIT_TIMEOUT' and result['retryable']


@pytest.mark.parametrize('outcome', ['confirmed', 'missing_receipt', 'exception', 'stopped'])
def test_save_phase_is_durable_before_platform_call(action, monkeypatch, outcome):
    from src.publish import playwright_steps
    post = retained_post(action)
    calls = []

    def save(current, **kwargs):
        phase = json.loads((Path(action.context['directory']) / 'phase.json').read_text(encoding='utf-8'))
        calls.append(phase)
        assert phase == {'phase': 'write_started', 'tool': 'save_draft', 'post_id': post.id,
            'action_id': action.context['action_id'], 'revision': content_revision_fingerprint(post),
            'profile': str(Path(action.env['XHS_CHROME_USER_DATA_DIR']).resolve()).lower()}
        if outcome == 'exception':
            raise RuntimeError('Browser failed after starting the write')
        if outcome == 'stopped':
            raise domain._ActionStopped({'code': 'EXECUTION_NOT_ACTIVE', 'message': 'stopped'})
        return Execution(post_id=current.id, result='saved_draft', steps=[] if outcome == 'missing_receipt' else
            [StepResult(name='readback_saved_draft', status='success', detail='title=True body=True images=1/1')])

    monkeypatch.setattr(playwright_steps, '_run_save_draft_sync_unlocked', save)
    result = action.execute('save_draft', {'post_id': post.id})
    phase = json.loads((Path(action.context['directory']) / 'phase.json').read_text(encoding='utf-8'))
    assert len(calls) == 1
    assert phase['phase'] == ('confirmed' if outcome == 'confirmed' else 'write_started')
    assert result['side_effect_state'] == ('write_confirmed' if outcome == 'confirmed' else 'unknown')
    assert result['status'] == ('succeeded' if outcome == 'confirmed' else 'uncertain')
    if outcome == 'confirmed':
        assert result['revision_fingerprint'] == result['receipt']['revision_fingerprint']
        assert result['revision_fingerprint'] == content_revision_fingerprint(post)
    assert action.env['MINIMAX_TOKEN_PLAN_API_KEY'] not in json.dumps(phase)


@pytest.mark.parametrize('failed_phase', ['write_started', 'confirmed'])
def test_phase_write_failure_never_permits_unrecorded_upload(action, monkeypatch, failed_phase):
    from src.publish import playwright_steps
    post = retained_post(action)
    original, calls = domain.atomic_json, []

    def write(path, value):
        if path.name == 'phase.json' and value.get('phase') == failed_phase:
            raise PermissionError('fixture phase write failed')
        return original(path, value)

    def save(current, **kwargs):
        calls.append(current.id)
        return Execution(post_id=current.id, result='saved_draft', steps=[
            StepResult(name='readback_saved_draft', status='success', detail='title=True body=True images=1/1')])

    monkeypatch.setattr(domain, 'atomic_json', write)
    monkeypatch.setattr(playwright_steps, '_run_save_draft_sync_unlocked', save)
    result = action.execute('save_draft', {'post_id': post.id})
    assert not result['ok'] and not result['retryable']
    assert calls == ([] if failed_phase == 'write_started' else [post.id])
    assert result['side_effect_state'] == ('not_started' if failed_phase == 'write_started' else 'unknown')
    assert result['status'] == ('failed' if failed_phase == 'write_started' else 'uncertain')


@pytest.mark.parametrize('tamper', ['action_id', 'post_id', 'revision', 'profile', 'missing', 'corrupt', 'write_started'])
def test_missing_or_mismatched_phase_never_claims_not_started(action, monkeypatch, tamper):
    post = retained_post(action)

    def invoke(*args):
        path = Path(action.context['directory']) / 'phase.json'
        phase = {**domain._save_phase_identity(post, action.context), 'phase': 'not_started'}
        if tamper == 'missing':
            pass
        elif tamper == 'corrupt':
            path.write_text('invalid json', encoding='utf-8')
        else:
            phase['phase' if tamper == 'write_started' else tamper] = 'write_started' if tamper == 'write_started' else 'other'
            domain.atomic_json(path, phase)
        raise RuntimeError('fixture save failed')

    monkeypatch.setattr(domain, '_invoke', invoke)
    result = action.execute('save_draft', {'post_id': post.id})
    assert result['status'] == 'uncertain' and result['side_effect_state'] == 'unknown'
    assert not result['retryable']


@pytest.mark.parametrize('previous', ['write_started', 'confirmed', 'corrupt'])
def test_existing_action_phase_is_not_reset_for_replay(action, monkeypatch, previous):
    post = retained_post(action)
    directory = Path(action.context['directory'])
    directory.mkdir(parents=True)
    with domain._environment(action.env):
        marker = {**domain._save_phase_identity(post, action.context), 'phase': previous}
    path = directory / 'phase.json'
    path.write_text('invalid json' if previous == 'corrupt' else json.dumps(marker), encoding='utf-8')
    before = path.read_bytes()
    result = domain.execute('save_draft', {'post_id': post.id}, action.env, action.context)
    assert result['error_code'] == 'DRAFT_SAVE_UNCERTAIN'
    assert result['side_effect_state'] == 'unknown' and result['status'] == 'uncertain'
    assert path.read_bytes() == before


def test_confirmed_save_result_write_failure_keeps_confirmation_phase(action, monkeypatch):
    from src.publish import playwright_steps
    post = retained_post(action)
    original = domain.atomic_json

    def save(current, **kwargs):
        return Execution(post_id=current.id, result='saved_draft', steps=[
            StepResult(name='readback_saved_draft', status='success', detail='title=True body=True images=1/1')])

    def write(path, value):
        if path.name == 'result.json' and value.get('ok'):
            raise PermissionError('fixture result write failed')
        return original(path, value)

    monkeypatch.setattr(playwright_steps, '_run_save_draft_sync_unlocked', save)
    monkeypatch.setattr(domain, 'atomic_json', write)
    result = action.execute('save_draft', {'post_id': post.id})
    assert result['error_code'] == 'RESULT_SERIALIZATION_FAILED' and not result['retryable']
    assert result['side_effect_state'] == 'write_confirmed'
    phase = json.loads((Path(action.context['directory']) / 'phase.json').read_text(encoding='utf-8'))
    assert phase['phase'] == 'confirmed'


@pytest.mark.parametrize('outcome', ['confirmed', 'missing_receipt', 'stale_revision', 'stale_slot'])
def test_reconcile_persisted_tool_result_finishes_slot(action, monkeypatch, outcome):
    from backend.dialogue_batch import draft_inventory
    from backend.dialogue_goal import delivery_goal
    from src.publish import playwright_steps

    post = retained_post(action, news=True)
    post.created_at = action.context['current_date']
    save_post(post, base=action.root / 'data')
    version = content_revision_fingerprint(post)
    store, cid, execution = action.store, action.cid, action.context['execution_id']
    day = action.context['current_date'][:10]
    goal = delivery_goal({'targets': {'daily_news': 1}, 'save': True}, 'offline fixture',
        'fixture-user', day=day, permissions={'generate': True, 'save': True})
    store.transition(cid, goal=goal)
    goal = store.ensure_delivery_slots(cid, execution,
        draft_inventory([post.id], day, base=action.root / 'data'))
    arguments = {'post_id': post.id}
    writer, created = store.claim_action(cid, execution, 'save', 'save_draft', arguments, business_key='save')
    assert created
    store.finish_action(writer['id'], 'uncertain', {'ok': False, 'side_effect_state': 'unknown'})
    assert store.reserve_delivery(cid, execution, goal['id'], 'reconcile_draft', 'read',
        'reconcile_draft:' + post.id, 2)
    reader, created = store.claim_action(cid, execution, 'read', 'reconcile_draft', arguments, business_key='read')
    assert created
    action.context['action_id'] = reader['id']
    action.context['directory'] = str(action.root / 'actions' / reader['id'])
    calls = []

    def readonly(current, **kwargs):
        calls.append(kwargs)
        return Execution(post_id=current.id, result='verified_draft', steps=[StepResult(
            name='readback_saved_draft', status='success', detail=json.dumps({
                'read_only': True, 'title_ok': True, 'body_ok': outcome != 'missing_receipt',
                'image_ok': True, 'actual_image_count': 1, 'expected_image_count': 1}))])

    monkeypatch.setattr(playwright_steps, '_run_update_draft_sync_unlocked', readonly)
    monkeypatch.setattr(playwright_steps, '_run_save_draft_sync_unlocked',
        lambda *a, **k: pytest.fail('Reconciliation must not upload'))
    result = domain.execute('reconcile_draft', arguments, action.env, action.context)
    persisted = json.loads((Path(action.context['directory']) / 'result.json').read_text(encoding='utf-8'))
    assert persisted == result
    assert len(calls) == 1 and calls[0]['dry_run'] is True
    if outcome == 'missing_receipt':
        assert not result['ok'] and not result.get('platform_receipt_confirmed')
    else:
        assert result['ok'] and result['platform_receipt_confirmed']
        current = load_post(post.id, base=action.root / 'data')
        assert result['revision_fingerprint'] == result['receipt']['revision_fingerprint'] == version
        assert result['revision_fingerprint'] == current.platform['xhs_draft']['revision_fingerprint']
    goal = store.session(cid)['goal']
    slot = goal['slots']['daily_news:01']
    if outcome == 'stale_revision':
        slot['current_revision'] = '0' * 64
        store.transition(cid, goal=goal)
    elif outcome == 'stale_slot':
        slot['version'] += 1
        store.transition(cid, goal=goal)
    store.finish_action(reader['id'], persisted['status'], persisted)
    slot = store.session(cid)['goal']['slots']['daily_news:01']
    assert slot['active_action_id'] == writer['id'] and slot['active_reservation_key'] == 'save'
    if outcome == 'confirmed':
        assert slot['state'] == 'confirmed'
        assert slot['delivery_receipt'] == {'action_id': reader['id'], 'post_id': post.id,
                                            'revision_fingerprint': version}
    else:
        assert slot['state'] == 'write_unknown' and slot['delivery_receipt'] is None
