"""Real disposable PostgreSQL tests; no generation, upload, or production writes."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from uuid import uuid4

import pytest

from backend.dialogue_goal import delivery_goal
from backend.dialogue_slots import generation_used, scope_reason
from test_conversational_agent_cancellation import no_external_work
from test_conversational_agent_store import dialogue_store


DAY = '2026-11-20'


def inventory(*drafts):
    return {'batch_date': DAY, 'drafts': list(drafts)}


def draft(post_id='old', column='daily_news', **updates):
    return {'post_id': post_id, 'column': column, 'batch_date': DAY,
        'revision_fingerprint': 'revision-' + post_id, 'has_remote_version': False,
        'image_count': 0, 'local_ready': False, 'current_draft_receipt': False,
        'saved_platform_draft': False, **updates}


def begin(store, cid, *, target=1, migrate=True, drafts=(), targets=None):
    store.session(cid)
    execution = uuid4().hex
    goal = delivery_goal({'targets': targets or {'daily_news': target}, 'save': True},
        'offline fixture', 'fixture-user', day=DAY, permissions={'generate': True, 'save': True})
    store.transition(cid, state='running', execution_id=execution, goal=goal)
    if migrate:
        goal = store.ensure_delivery_slots(cid, execution, inventory(*drafts))
    return execution, goal


def reserve(store, cid, execution, goal, key, *, column='daily_news', tool='generate_news', limit=None):
    return store.reserve_delivery(cid, execution, goal['id'], tool, key, tool + ':' + column,
        limit or goal['delivery']['targets'][column], retry_failed=True)


def action(store, cid, execution, tool, arguments, result=None, *, status='failed', key=None):
    row, admitted = store.claim_action(cid, execution, uuid4().hex, tool, arguments,
                                      business_key=key or uuid4().hex)
    assert admitted
    if result is not None:
        row = store.finish_action(row['id'], status, result)
    return row


def policy(store, cid, execution, post_id='old'):
    return action(store, cid, execution, 'create_image', {'post_id': post_id},
                  {'ok': False, 'error_code': 'IMAGE_POLICY_REJECTED'})['id']


def replace(store, cid, execution, *, post_id='old', version=1, evidence='', current=None, user=False):
    current = current or draft(post_id)
    return store.replace_delivery_draft(cid, execution, post_id, version,
        current['revision_fingerprint'], evidence, current, user_requested=user)


def test_migration_keeps_twelve_calls_and_replacement_only_reuses_one_slot(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, migrate=False, targets={'daily_news': 10, 'ai_digest': 1})
    for i in range(12):
        key = 'legacy-' + str(i)
        assert reserve(store, cid, execution, goal, key)
        action(store, cid, execution, 'generate_news', {'column': 'daily_news'},
            {'post_ids': [f'news-{i - 2}']} if i >= 2 else {'ok': False},
            status='succeeded' if i >= 2 else 'failed', key=key)
    assert reserve(store, cid, execution, goal, 'ai', column='ai_digest', tool='generate_digest')
    action(store, cid, execution, 'generate_digest', {'column': 'ai_digest'},
        {'post_ids': ['ai']}, status='succeeded', key='ai')
    news = [draft(f'news-{i}', has_remote_version=i > 0,
                  current_draft_receipt=i > 0, saved_platform_draft=i > 0) for i in range(10)]
    ai = draft('ai', 'ai_digest', has_remote_version=True, current_draft_receipt=True)
    before = store.session(cid)['goal']['reservations']
    goal = store.ensure_delivery_slots(cid, execution, inventory(*news, ai))
    assert len(goal['slots']) == 11 and goal['reservations'] == before
    assert generation_used(goal, 'daily_news') == 12
    assert sum(s['generation_attempts'] for s in goal['slots'].values() if s['column'] == 'daily_news') == 12
    assert store.ensure_delivery_slots(cid, execution, inventory(*news, ai)) == goal
    evidence = policy(store, cid, execution, 'news-0')
    result = replace(store, cid, execution, post_id='news-0', evidence=evidence)
    assert result['ok'] and result['slot_version'] == 2
    assert result['goal']['slots']['daily_news:01']['history'][0]['post_id'] == 'news-0'
    assert generation_used(result['goal'], 'daily_news') == 12
    assert not reserve(store, cid, execution, goal, 'extra-ai', column='ai_digest', tool='generate_digest')
    assert reserve(store, cid, execution, goal, 'replacement')
    completed = action(store, cid, execution, 'generate_news', {'column': 'daily_news'},
        {'post_ids': ['new']}, status='succeeded', key='replacement')
    saved = store.session(cid)['goal']
    assert saved['slots']['daily_news:01']['post_id'] == 'new'
    assert generation_used(saved, 'daily_news') == 13
    assert len(store.actions(cid)) == 15 and completed['result']['post_ids'] == ['new']
    assert store.ensure_delivery_slots(cid, execution, inventory(*news, ai)) == saved
    assert replace(store, cid, execution, post_id='news-0', evidence=evidence) == result
    assert not reserve(store, cid, execution, goal, 'full-again')


def test_parallel_generation_claim_and_finish_bind_exactly_once(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid)
    with ThreadPoolExecutor(4) as pool:
        winners = list(pool.map(lambda i: reserve(store, cid, execution, goal, str(i)), range(4)))
    assert sum(winners) == 1
    key = str(winners.index(True))
    assert reserve(store, cid, execution, goal, key)
    def claim(i):
        return store.claim_action(cid, execution, str(i), 'generate_news', {'column': 'daily_news'}, business_key=key)
    with ThreadPoolExecutor(4) as pool:
        claims = list(pool.map(claim, range(4)))
    assert sum(created for _, created in claims) == 1
    identity = claims[0][0]['id']
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: store.finish_action(identity, 'succeeded', {'post_ids': ['new']}), range(4)))
    saved = store.session(cid)['goal']
    assert saved['slots']['daily_news:01']['post_id'] == 'new'
    assert saved['slots']['daily_news:01']['generation_attempts'] == 1
    assert generation_used(saved, 'daily_news') == 1


@pytest.mark.parametrize('status', ['running', 'uncertain', 'unclaimed'])
def test_pending_generation_does_not_release_capacity(dialogue_store, status):
    store, cid = dialogue_store
    execution, goal = begin(store, cid)
    assert reserve(store, cid, execution, goal, 'first')
    if status != 'unclaimed':
        row = action(store, cid, execution, 'generate_news', {'column': 'daily_news'}, key='first')
        if status == 'uncertain':
            store.finish_action(row['id'], status, {'status': 'uncertain'})
    assert not reserve(store, cid, execution, goal, 'second')
    assert scope_reason(store.session(cid)['goal'], 'generate_news', 'generate_news:daily_news') == 'ACTIVE_ACTION_PENDING'


def test_failure_releases_capacity_but_never_refunds_attempts(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid)
    for key in ['first', 'second']:
        assert reserve(store, cid, execution, goal, key)
        action(store, cid, execution, 'generate_news', {'column': 'daily_news'}, {'ok': False}, key=key)
    assert not reserve(store, cid, execution, goal, 'third')
    assert generation_used(store.session(cid)['goal'], 'daily_news') == 2


def test_late_old_version_completion_stays_in_ledger(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid)
    assert reserve(store, cid, execution, goal, 'first')
    old = action(store, cid, execution, 'generate_news', {'column': 'daily_news'},
        {'post_ids': ['old']}, status='succeeded', key='first')
    assert replace(store, cid, execution, evidence=policy(store, cid, execution))['ok']
    assert reserve(store, cid, execution, goal, 'new')
    action(store, cid, execution, 'generate_news', {'column': 'daily_news'},
        {'post_ids': ['new']}, status='succeeded', key='new')
    before = store.session(cid)['goal']
    late = store.finish_action(old['id'], 'succeeded', {'post_ids': ['late-old-worker']})
    assert late['result']['post_ids'] == ['late-old-worker']
    assert store.session(cid)['goal'] == before


def test_parallel_replacement_is_one_event_and_one_version(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, drafts=[draft()])
    evidence = policy(store, cid, execution)
    action(store, cid, execution, 'replace_local_draft', {'post_id': 'old'})
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: replace(store, cid, execution, evidence=evidence), range(4)))
    assert all(r == results[0] for r in results) and results[0]['ok']
    slot = store.session(cid)['goal']['slots']['daily_news:01']
    assert slot['version'] == 2 and slot['replacements_used'] == len(slot['history']) == 1
    events = store.query('SELECT * FROM agent.dialogue_events WHERE namespace=%s AND kind=%s',
                         (store.namespace, 'goal/draft_replaced'))
    assert len(events) == 1


@pytest.mark.parametrize('tool,status,result,reason', [
    ('save_draft', 'running', None, 'ACTIVE_ACTION_PENDING'),
    ('save_draft', 'uncertain', {}, 'WRITE_UNCERTAIN'),
    ('save_draft', 'failed', {'error_code': 'ACTION_RESULT_MISSING'}, 'WRITE_UNCERTAIN'),
    ('save_draft', 'succeeded', {'platform_receipt_confirmed': True}, 'TARGET_ALREADY_DELIVERED'),
    ('create_image', 'running', None, 'ACTIVE_ACTION_PENDING'),
    ('create_image', 'uncertain', {}, 'WRITE_UNCERTAIN'),
    ('revise_draft', 'running', None, 'ACTIVE_ACTION_PENDING'),
    ('revise_draft', 'uncertain', {}, 'WRITE_UNCERTAIN'),
    ('save_draft', 'failed', {'error_code': 'DRAFT_REVIEW_FAILED'}, None),
    ('save_draft', 'failed', {'side_effect_state': 'not_started'}, None),
    ('reconcile_draft', 'uncertain', {}, None),
])
def test_replacement_distinguishes_write_risk_from_reads(dialogue_store, tool, status, result, reason):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, drafts=[draft()])
    action(store, cid, execution, tool, {'post_id': 'old'}, result, status=status)
    replaced = replace(store, cid, execution, user=True)
    assert replaced['ok'] is (reason is None)
    if reason:
        assert replaced['reason_code'] == reason
        assert store.session(cid)['goal']['slots']['daily_news:01']['post_id'] == 'old'


@pytest.mark.parametrize('change,reason', [
    ({'has_remote_version': True}, 'TARGET_ALREADY_DELIVERED'),
    ({'has_remote_version': None}, 'WRITE_UNCERTAIN'),
    ({'column': 'ai_digest'}, 'POST_OUT_OF_SCOPE'),
    ({'batch_date': '2026-11-19'}, 'POST_OUT_OF_SCOPE'),
    ({'image_count': 1, 'local_ready': True}, 'REPLACEMENT_EVIDENCE_REQUIRED'),
])
def test_trusted_inventory_replacement_guards(dialogue_store, change, reason):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, drafts=[draft()])
    result = replace(store, cid, execution, current=draft(**change), user=True)
    assert not result['ok'] and result['reason_code'] == reason


def test_wrong_versions_denial_and_evidence_do_not_retire(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, drafts=[draft()])
    assert replace(store, cid, execution, version=2, user=True)['reason_code'] == 'SLOT_VERSION_CONFLICT'
    result = store.replace_delivery_draft(cid, execution, 'old', 1, 'stale', '', draft(), user_requested=True)
    assert result['reason_code'] == 'CONTENT_VERSION_CONFLICT'
    assert replace(store, cid, execution)['reason_code'] == 'REPLACEMENT_EVIDENCE_REQUIRED'
    store.grant(cid, 'generate_news', denied=True)
    assert replace(store, cid, execution, user=True)['reason_code'] == 'USER_DENIED'
    assert store.session(cid)['goal']['slots']['daily_news:01']['post_id'] == 'old'


def test_unclaimed_writer_blocks_replace_then_new_execution_fences_it(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, drafts=[draft()])
    assert store.reserve_delivery(cid, execution, goal['id'], 'create_image', 'image', 'create_image:old', 2)
    assert replace(store, cid, execution, user=True)['reason_code'] == 'ACTIVE_ACTION_PENDING'
    new_execution = uuid4().hex
    store.transition(cid, execution_id=new_execution)
    store.ensure_delivery_slots(cid, new_execution, inventory(draft()))
    with pytest.raises(ValueError, match='DIALOGUE_STOPPED'):
        store.claim_action(cid, execution, 'late', 'create_image', {'post_id': 'old'}, business_key='image')
    assert replace(store, cid, new_execution, user=True)['ok']
    with pytest.raises(ValueError, match='SLOT_VERSION_CONFLICT'):
        store.claim_action(cid, new_execution, 'late', 'create_image', {'post_id': 'old'}, business_key='image')
    assert not store.reserve_delivery(cid, new_execution, goal['id'], 'create_image', 'image', 'create_image:old', 2)


@pytest.mark.parametrize('managed', [False, True])
@pytest.mark.parametrize('migrate', [False, True])
def test_attempt_limit_never_replaces_slot_limit(dialogue_store, managed, migrate):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, migrate=migrate)
    if managed:
        goal['objective'] = '完全托管：生成1条每日新闻。'
        store.transition(cid, goal=goal)
    for index in range(2):
        key = f'failed-{index}'
        assert reserve(store, cid, execution, goal, key)
        action(store, cid, execution, 'generate_news', {'column': 'daily_news'},
               {'ok': False, 'error_code': 'MATERIAL_GENERATION_FAILED'}, key=key)
    with ThreadPoolExecutor(max_workers=3) as pool:
        accepted = list(pool.map(lambda i: reserve(store, cid, execution, goal, f'next-{i}'), range(3)))
    assert sum(accepted) == (1 if managed else 0)


def test_replacement_limit_and_total_generation_budget(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, target=2, drafts=[draft()])
    for version, post in [(1, 'old'), (2, 'second')]:
        assert replace(store, cid, execution, post_id=post, version=version, user=True)['ok']
        key = 'gen-' + str(version)
        assert reserve(store, cid, execution, goal, key)
        next_post = 'second' if version == 1 else 'third'
        action(store, cid, execution, 'generate_news', {'column': 'daily_news'},
               {'post_ids': [next_post]}, status='succeeded', key=key)
    result = replace(store, cid, execution, post_id='third', version=3, user=True)
    assert result['reason_code'] == 'REPLACEMENT_BUDGET_EXHAUSTED'
    saved = store.session(cid)['goal']
    saved['generation_attempts']['daily_news'] = 4
    store.transition(cid, goal=saved)
    assert replace(store, cid, execution, post_id='third', version=3, user=True)['reason_code'] == 'ATTEMPT_BUDGET_EXHAUSTED'


@pytest.mark.parametrize('case', ['overfull', 'duplicate', 'pending', 'missing'])
def test_legacy_ambiguous_migration_rolls_back(dialogue_store, case):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, migrate=False)
    drafts = [draft()]
    if case == 'overfull':
        drafts.append(draft('extra'))
    elif case == 'duplicate':
        drafts.append(draft())
    else:
        assert reserve(store, cid, execution, goal, 'legacy')
        if case == 'missing':
            action(store, cid, execution, 'generate_news', {'column': 'daily_news'},
                {'post_ids': ['missing']}, status='succeeded', key='legacy')
    before = deepcopy(store.session(cid)['goal'])
    with pytest.raises(ValueError, match='DELIVERY_MIGRATION_CONFLICT|ACTIVE_ACTION_PENDING'):
        store.ensure_delivery_slots(cid, execution, inventory(*drafts))
    assert store.session(cid)['goal'] == before


def test_generation_and_replacement_preserve_legacy_fallback(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, migrate=False)
    assert reserve(store, cid, execution, goal, 'one')
    action(store, cid, execution, 'generate_news', {}, {'post_ids': ['old']}, status='succeeded', key='one')
    assert not reserve(store, cid, execution, goal, 'two')
    assert 'slots' not in store.session(cid)['goal']


def test_claim_checks_reserved_tool_and_column(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid)
    assert reserve(store, cid, execution, goal, 'first')
    for tool, column in [('generate_digest', 'daily_news'), ('generate_news', 'daily_wow')]:
        with pytest.raises(ValueError, match='SLOT_VERSION_CONFLICT'):
            store.claim_action(cid, execution, 'forged', tool, {'column': column}, business_key='first')
    assert store.actions(cid) == []


def test_imported_product_counts_toward_small_task_budget(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, drafts=[draft()])
    assert generation_used(goal, 'daily_news') == 1
    assert replace(store, cid, execution, user=True)['ok']
    assert reserve(store, cid, execution, goal, 'replacement')
    action(store, cid, execution, 'generate_news', {'column': 'daily_news'},
        {'post_ids': ['new']}, status='succeeded', key='replacement')
    assert replace(store, cid, execution, post_id='new', version=2, user=True)['reason_code'] == 'ATTEMPT_BUDGET_EXHAUSTED'


def test_replacement_and_unreserved_local_claim_are_serialized(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, drafts=[draft()])
    def compete(operation):
        if operation == 'replace':
            return replace(store, cid, execution, user=True)['ok']
        try:
            return store.claim_action(cid, execution, 'image', 'create_image', {'post_id': 'old'},
                                      business_key='image')[1]
        except ValueError as error:
            assert 'POST_OUT_OF_SCOPE' in str(error)
            return False
    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(compete, ['replace', 'claim']))
    assert sum(outcomes) == 1


@pytest.mark.parametrize('tool', ['create_image', 'revise_draft', 'save_draft'])
def test_legacy_live_writer_blocks_migration(dialogue_store, tool):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, migrate=False)
    action(store, cid, execution, tool, {'post_id': 'old'})
    with pytest.raises(ValueError, match='ACTIVE_ACTION_PENDING'):
        store.ensure_delivery_slots(cid, execution, inventory(draft()))
    assert 'slots' not in store.session(cid)['goal']


def test_reconcile_confirmation_updates_slot_without_releasing_writer(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, drafts=[draft()])
    writer = action(store, cid, execution, 'save_draft', {'post_id': 'old'},
                    {'side_effect_state': 'unknown'}, status='uncertain', key='save')
    assert store.reserve_delivery(cid, execution, goal['id'], 'reconcile_draft', 'read', 'reconcile_draft:old', 2)
    reader = action(store, cid, execution, 'reconcile_draft', {'post_id': 'old'},
        {'platform_receipt_confirmed': True, 'revision_fingerprint': 'revision-old'}, status='succeeded', key='read')
    slot = store.session(cid)['goal']['slots']['daily_news:01']
    assert slot['state'] == 'confirmed' and slot['delivery_receipt']['action_id'] == reader['id']
    assert slot['active_action_id'] == writer['id']
    assert replace(store, cid, execution, user=True)['reason_code'] == 'TARGET_ALREADY_DELIVERED'


def test_late_reconcile_cannot_confirm_replaced_candidate(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, drafts=[draft()])
    assert store.reserve_delivery(cid, execution, goal['id'], 'reconcile_draft', 'read', 'reconcile_draft:old', 2)
    reader = action(store, cid, execution, 'reconcile_draft', {'post_id': 'old'}, key='read')
    assert replace(store, cid, execution, user=True)['ok']
    before = store.session(cid)['goal']
    store.finish_action(reader['id'], 'succeeded', {'platform_receipt_confirmed': True})
    assert store.session(cid)['goal'] == before


@pytest.mark.parametrize('receipt,revision', [(False, 'revision-old'), (True, 'stale'), (True, None)])
def test_reconcile_false_or_stale_receipt_does_not_confirm(dialogue_store, receipt, revision):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, drafts=[draft()])
    assert store.reserve_delivery(cid, execution, goal['id'], 'reconcile_draft', 'read', 'reconcile_draft:old', 2)
    action(store, cid, execution, 'reconcile_draft', {'post_id': 'old'},
        {'platform_receipt_confirmed': receipt, 'revision_fingerprint': revision}, status='succeeded', key='read')
    slot = store.session(cid)['goal']['slots']['daily_news:01']
    assert slot['state'] == 'text_ready' and slot['delivery_receipt'] is None


def test_ensure_only_syncs_matching_current_positive_receipt(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, drafts=[draft()])
    for current in [draft(current_draft_receipt=False, saved_platform_draft=True),
                    draft(current_draft_receipt=True, saved_platform_draft=True, revision_fingerprint='stale')]:
        assert store.ensure_delivery_slots(cid, execution, inventory(current)) == goal
    current = draft(current_draft_receipt=True, saved_platform_draft=True)
    synced = store.ensure_delivery_slots(cid, execution, inventory(current))
    assert synced['slots']['daily_news:01']['state'] == 'confirmed'
    assert store.ensure_delivery_slots(cid, execution, inventory(current)) == synced


def test_migration_keeps_current_receipt_over_old_ledger_version(dialogue_store):
    store, cid = dialogue_store
    execution, goal = begin(store, cid, migrate=False)
    action(store, cid, execution, 'save_draft', {'post_id': 'old'},
        {'platform_receipt_confirmed': True, 'revision_fingerprint': 'older-receipt'}, status='succeeded')
    current = draft(current_draft_receipt=True, saved_platform_draft=True, has_remote_version=True)
    migrated = store.ensure_delivery_slots(cid, execution, inventory(current))
    slot = migrated['slots']['daily_news:01']
    assert slot['state'] == 'confirmed'
    assert slot['delivery_receipt']['revision_fingerprint'] == current['revision_fingerprint']
