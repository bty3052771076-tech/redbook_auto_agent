"""Recovery consent contracts against disposable PostgreSQL, without workers."""

from copy import deepcopy
from uuid import uuid4

import pytest

from backend import dialogue
from backend.dialogue_goal import delivery_goal
from backend.dialogue_worker import AgentRuntime
from src.agent.capabilities.store import CapabilityStore
from test_conversational_agent_cancellation import no_external_work
from test_conversational_agent_service import host, set_execution
from test_conversational_agent_store import dialogue_store


REPLACE = '\u627e\u53e6\u5916\u4e00\u6761\u65b0\u95fb'
KEEP = '\u4e0d\u8981\u66ff\u6362'
OPTIONS = 'A. Keep this draft; B. \u66ff\u6362'
SLOT = 'daily_news:01'


@pytest.fixture
def held_threads(monkeypatch):
    starts = []

    class HeldThread:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def start(self):
            starts.append(self.kwargs)

    monkeypatch.setattr(dialogue, 'Thread', HeldThread)
    return starts


@pytest.fixture
def recovery(host, tmp_path, monkeypatch):
    _, store, cid = host
    goal = delivery_goal({'targets': {'daily_news': 1}, 'save': True},
        'Generate one news draft and save it.', 'original-message',
        permissions={'generate': True, 'save': True})
    post_id = uuid4().hex
    set_execution(store, cid, goal=goal)
    store.ensure_delivery_slots(cid, 'fixture-execution', {
        'batch_date': goal['batch_date'], 'drafts': [{
            'post_id': post_id, 'column': 'daily_news', 'batch_date': goal['batch_date'],
            'revision_fingerprint': 'a' * 64}]})

    # These tests isolate consent, not file inventory or external generation.
    def inventory(self, current):
        return {'drafts': [{'post_id': slot['post_id'], 'has_remote_version': False,
                           'local_ready': False} for slot in current['slots'].values()
                          if slot.get('post_id')]}

    monkeypatch.setattr(AgentRuntime, 'inventory', inventory)
    return AgentRuntime(store, cid, 'fixture-execution',
                        env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}), post_id


def failure(runtime, post_id):
    action, created = runtime.store.claim_action(runtime.cid, runtime.execution_id,
        uuid4().hex, 'create_image', {'post_id': post_id})
    assert created
    return runtime.store.finish_action(action['id'], 'failed', {
        'ok': False, 'error_code': 'IMAGE_GENERATION_FAILED'})


def answered_request(runtime, *, text=REPLACE, decision='answer', target=None):
    request = runtime.store.request(runtime.cid, runtime.execution_id, 'question', {
        'reason': OPTIONS, 'allowed_decisions': ['answer', 'deny'],
        'arguments': {'post_id': target} if target else {}}, key=uuid4().hex)
    return runtime.store.answer(runtime.cid, request['id'], request['version'], {
        'decision': decision, 'answer': text, 'max_calls': 1})


def request_payload(runtime, request_id):
    return runtime.store.query('''SELECT payload FROM agent.dialogue_requests
        WHERE namespace=%s AND conversation_id=%s AND id=%s''',
        (runtime.store.namespace, runtime.cid, request_id), one=True)['payload']


def binding(runtime, post_id):
    goal = runtime.store.session(runtime.cid)['goal']
    slot_id, slot = next((key, value) for key, value in goal['slots'].items()
                         if value['post_id'] == post_id)
    return {'goal_id': goal['id'], 'slot_id': slot_id,
            'version': slot['version'], 'post_id': post_id}


@pytest.mark.parametrize('goal_state', ['active', 'paused', 'blocked'])
def test_free_text_same_goal_preserves_denials_not_unused_grants(
        host, recovery, held_threads, goal_state):
    service, store, cid = host
    _, post_id = recovery
    goal = {**store.session(cid)['goal'], 'state': goal_state}
    store.transition(cid, state='paused', goal=goal)
    store.grant(cid, 'save_draft', calls=0, denied=True, post_ids=[post_id])
    store.grant(cid, 'generate_news', calls=0, denied=True)
    store.grant(cid, 'create_image', calls=2, post_ids=[post_id])
    before = store.session(cid)

    result = service.message(cid, REPLACE, uuid4().hex)
    after = store.session(cid)

    assert result['state'] == 'starting'
    assert len(held_threads) == 1
    assert after['execution_id'] != before['execution_id']
    assert after['permissions'] == {
        tool: {**before['permissions'][tool], 'execution_id': after['execution_id']}
        for tool in ('save_draft', 'generate_news')}
    assert after['goal'] == before['goal']
    assert store.actions(cid) == []


def test_answer_resume_preserves_denial(host, recovery, held_threads):
    service, store, cid = host
    runtime, _ = recovery
    store.grant(cid, 'save_draft', calls=0, denied=True)
    store.transition(cid, state='waiting_input')
    request = store.request(cid, runtime.execution_id, 'question', {
        'reason': OPTIONS, 'allowed_decisions': ['answer']}, key=uuid4().hex)

    service.answer(cid, request['id'], {'version': request['version'],
        'decision': 'answer', 'answer': REPLACE, 'max_calls': 1})

    session = store.session(cid)
    assert len(held_threads) == 1
    assert session['permissions']['save_draft']['denied'] is True
    assert session['permissions']['save_draft']['execution_id'] == session['execution_id']
    assert session['input']['kind'] == 'resume'
    assert session['input']['request_id'] == request['id']
    assert store.actions(cid) == []


def test_running_message_handoff_preserves_denial(host, recovery, held_threads):
    service, store, cid = host
    store.grant(cid, 'save_draft', calls=0, denied=True)
    message_id = uuid4().hex

    service.message(cid, REPLACE, message_id)
    assert store.session(cid)['state'] == 'stopping'
    assert len(held_threads) == 2
    # Complete only the host handoff; neither held worker is actually launched.
    store.transition(cid, state='paused', pid=None, process_identity=None)
    service._continue_queued(cid)

    session = store.session(cid)
    assert session['state'] == 'starting'
    assert session['input']['messages'] == [{'id': message_id, 'text': REPLACE}]
    assert session['permissions'].get('save_draft', {}).get('denied') is True
    assert store.actions(cid) == []


@pytest.mark.parametrize('text', [REPLACE, 'B'])
@pytest.mark.parametrize('explicit_target', [False, True])
def test_answer_binds_exact_candidate_and_survives_runtime_recreation(
        recovery, text, explicit_target):
    runtime, post_id = recovery
    failure(runtime, post_id)
    request = answered_request(runtime, text=text, target=post_id if explicit_target else None)
    expected = binding(runtime, post_id)

    assert runtime.replacement_requested(post_id) is True
    assert request_payload(runtime, request['id'])['replacement_binding'] == expected
    restarted = AgentRuntime(runtime.store, runtime.cid, runtime.execution_id, env=runtime.env)
    assert restarted.replacement_requested(post_id) is True
    assert request_payload(runtime, request['id'])['replacement_binding'] == expected
    assert len(runtime.store.actions(runtime.cid)) == 1


@pytest.mark.parametrize('changed', ['goal_id', 'slot_id', 'version', 'post_id'])
def test_bound_answer_cannot_authorize_a_different_binding(recovery, changed):
    runtime, post_id = recovery
    failure(runtime, post_id)
    request = answered_request(runtime)
    assert runtime.replacement_requested(post_id) is True
    expected = binding(runtime, post_id)
    goal = runtime.store.session(runtime.cid)['goal']
    if changed == 'goal_id':
        goal['id'] = uuid4().hex
    elif changed == 'slot_id':
        slot = goal['slots'].pop(SLOT)
        slot['slot_id'] = 'daily_news:02'
        goal['slots'][slot['slot_id']] = slot
    elif changed == 'version':
        goal['slots'][SLOT]['version'] += 1
    else:
        post_id = uuid4().hex
        goal['slots'][SLOT]['post_id'] = post_id
        goal['slots'][SLOT]['version'] += 1
    runtime.store.transition(runtime.cid, goal=goal)

    assert runtime.replacement_requested(post_id) is False
    assert request_payload(runtime, request['id'])['replacement_binding'] == expected


@pytest.mark.parametrize('created_before_answer,tied', [(False, False), (True, False), (True, True)])
def test_unbound_old_answer_cannot_use_failure_observed_after_answer(
        recovery, created_before_answer, tied, monkeypatch):
    from backend import dialogue_store as store_module
    runtime, original_post_id = recovery
    failure(runtime, original_post_id)
    goal = runtime.store.session(runtime.cid)['goal']
    second = deepcopy(goal['slots'][SLOT])
    post_id = uuid4().hex
    second.update(slot_id='daily_news:02', post_id=post_id)
    goal['slots'][second['slot_id']] = second
    goal['delivery']['targets']['daily_news'] = 2
    goal['target'] = 2
    runtime.store.transition(runtime.cid, goal=goal)
    action = None
    if created_before_answer:
        action, created = runtime.store.claim_action(runtime.cid, runtime.execution_id,
            uuid4().hex, 'create_image', {'post_id': post_id})
        assert created
    request = answered_request(runtime)
    # The original failed candidate retired before this legacy answer was bound.
    goal = runtime.store.session(runtime.cid)['goal']
    goal['slots'][SLOT].update(post_id=None, version=goal['slots'][SLOT]['version'] + 1)
    runtime.store.transition(runtime.cid, goal=goal)
    # Windows wall time can give both operations the same tick. Exercise both
    # orderings explicitly instead of relying on PostgreSQL round-trip latency.
    observed = request['updated_at'] + (0 if tied else 0.01)
    monkeypatch.setattr(store_module, 'event_time', lambda: observed)
    action = (runtime.store.finish_action(action['id'], 'failed', {
        'ok': False, 'error_code': 'IMAGE_GENERATION_FAILED'}) if action else failure(runtime, post_id))
    assert (action['created_at'] <= request['updated_at']) is created_before_answer
    assert action['updated_at'] == observed

    assert runtime.replacement_requested(post_id) is False
    assert 'replacement_binding' not in request_payload(runtime, request['id'])


def test_ambiguous_legacy_answer_does_not_bind_any_candidate(recovery):
    runtime, post_id = recovery
    failure(runtime, post_id)
    goal = runtime.store.session(runtime.cid)['goal']
    second = deepcopy(goal['slots'][SLOT])
    second.update(slot_id='daily_news:02', post_id=uuid4().hex)
    goal['slots'][second['slot_id']] = second
    goal['delivery']['targets']['daily_news'] = 2
    goal['target'] = 2
    runtime.store.transition(runtime.cid, goal=goal)
    failure(runtime, second['post_id'])
    request = answered_request(runtime)

    assert runtime.replacement_requested(post_id) is False
    assert runtime.replacement_requested(second['post_id']) is False
    assert 'replacement_binding' not in request_payload(runtime, request['id'])


@pytest.mark.parametrize('decision,text', [('answer', KEEP), ('deny', REPLACE)])
def test_negative_replacement_decision_does_not_bind(recovery, decision, text):
    runtime, post_id = recovery
    failure(runtime, post_id)
    request = answered_request(runtime, decision=decision, text=text)

    assert runtime.replacement_requested(post_id) is False
    assert 'replacement_binding' not in request_payload(runtime, request['id'])


def test_message_binding_is_durable_and_not_reusable_for_new_candidate(recovery):
    runtime, post_id = recovery
    failure(runtime, post_id)
    message_id = uuid4().hex
    runtime.store.transition(runtime.cid, input={
        'kind': 'message', 'text': REPLACE, 'message_id': message_id})
    expected = binding(runtime, post_id)

    assert runtime.replacement_requested(post_id) is True
    restarted = AgentRuntime(runtime.store, runtime.cid, runtime.execution_id, env=runtime.env)
    assert restarted.replacement_requested(post_id) is True
    goal = runtime.store.session(runtime.cid)['goal']
    assert goal['replacement_decisions'] == {message_id: expected}
    new_post_id = uuid4().hex
    goal['slots'][SLOT].update(post_id=new_post_id, version=goal['slots'][SLOT]['version'] + 1)
    runtime.store.transition(runtime.cid, goal=goal)

    assert restarted.replacement_requested(new_post_id) is False
    assert runtime.store.session(runtime.cid)['goal']['replacement_decisions'] == {message_id: expected}
    failure(runtime, new_post_id)
    next_message_id = uuid4().hex
    runtime.store.transition(runtime.cid, input={
        'kind': 'message', 'text': REPLACE, 'message_id': next_message_id})
    assert restarted.replacement_requested(new_post_id) is True
    assert runtime.store.session(runtime.cid)['goal']['replacement_decisions'] == {
        message_id: expected, next_message_id: binding(runtime, new_post_id)}


@pytest.mark.parametrize('channel', ['answer', 'message'])
def test_newer_keep_instruction_overrides_bound_replacement_consent(
        host, recovery, held_threads, channel):
    service, store, cid = host
    runtime, post_id = recovery
    failure(runtime, post_id)
    original = answered_request(runtime)
    assert runtime.replacement_requested(post_id) is True
    original_binding = request_payload(runtime, original['id'])['replacement_binding']

    if channel == 'answer':
        answered_request(runtime, text=KEEP, target=post_id)
    else:
        store.transition(cid, state='waiting_input')
        service.message(cid, KEEP, uuid4().hex)
        runtime = AgentRuntime(store, cid, store.session(cid)['execution_id'], env=runtime.env)

    assert runtime.replacement_requested(post_id) is False
    assert request_payload(runtime, original['id'])['replacement_binding'] == original_binding


def test_fresh_message_can_authorize_next_candidate_after_old_answer_was_bound(
        host, recovery, held_threads):
    service, store, cid = host
    runtime, post_id = recovery
    failure(runtime, post_id)
    original = answered_request(runtime)
    assert runtime.replacement_requested(post_id) is True
    original_binding = request_payload(runtime, original['id'])['replacement_binding']
    goal = store.session(cid)['goal']
    next_post_id = uuid4().hex
    goal['slots'][SLOT].update(post_id=next_post_id, version=goal['slots'][SLOT]['version'] + 1)
    store.transition(cid, goal=goal)
    failure(runtime, next_post_id)
    store.transition(cid, state='waiting_input')
    message_id = uuid4().hex

    service.message(cid, REPLACE, message_id)
    runtime = AgentRuntime(store, cid, store.session(cid)['execution_id'], env=runtime.env)

    assert runtime.replacement_requested(next_post_id) is True
    assert request_payload(runtime, original['id'])['replacement_binding'] == original_binding
    assert store.session(cid)['goal']['replacement_decisions'][message_id] == binding(runtime, next_post_id)


def test_running_handoff_replacement_message_binds_original_message_identity(
        host, recovery, held_threads):
    service, store, cid = host
    runtime, post_id = recovery
    failure(runtime, post_id)
    expected = binding(runtime, post_id)
    message_id = uuid4().hex

    service.message(cid, REPLACE, message_id)
    store.transition(cid, state='paused', pid=None, process_identity=None)
    service._continue_queued(cid)
    session = store.session(cid)
    assert session['input']['messages'] == [{'id': message_id, 'text': REPLACE}]
    runtime = AgentRuntime(store, cid, session['execution_id'], env=runtime.env)

    assert runtime.replacement_requested(post_id) is True
    assert store.session(cid)['goal']['replacement_decisions'][message_id] == expected
    assert len(store.actions(cid)) == 1


@pytest.mark.parametrize('denial', [None, 'answer', 'deny', 'message'])
def test_explicit_denial_blocks_actual_policy_replacement(recovery, monkeypatch, denial):
    runtime, post_id = recovery
    store, cid = runtime.store, runtime.cid
    CapabilityStore(store.knowledge, namespace=store.namespace).ensure_schema()
    evidence = failure(runtime, post_id)
    store.finish_action(evidence['id'], 'failed', {
        'ok': False, 'error_code': 'IMAGE_POLICY_REJECTED'})
    if denial == 'answer':
        answered_request(runtime, text=KEEP, target=post_id)
    elif denial == 'deny':
        answered_request(runtime, decision='deny', target=post_id)
    elif denial == 'message':
        store.message(cid, 'user', KEEP, identity=uuid4().hex)
    goal = store.session(cid)['goal']
    draft = {**runtime.inventory(goal)['drafts'][0], 'column': 'daily_news',
             'batch_date': goal['batch_date'], 'revision_fingerprint': 'a' * 64, 'image_count': 0}
    monkeypatch.setattr(runtime, 'inventory', lambda current: {'drafts': [draft]})
    arguments = {'post_id': post_id, 'expected_revision': 'a' * 64,
                 'expected_slot_version': goal['slots'][SLOT]['version'],
                 'evidence_action_id': evidence['id']}
    actions = store.actions(cid)

    assert runtime.replacement_requested(post_id) is False
    if denial is None:
        result = runtime.replace_local_draft(arguments)
        assert result['ok'] is True
        slot = store.session(cid)['goal']['slots'][SLOT]
        assert slot['post_id'] is None
        assert slot['history'][0]['post_id'] == post_id
        assert slot['replacements_used'] == 1
    else:
        with pytest.raises(ValueError, match='^REPLACEMENT_DENIED:'):
            runtime.replace_local_draft(arguments)
        assert store.session(cid)['goal'] == goal
    assert store.actions(cid) == actions


def test_hard_event_objectives_require_consent_but_generic_batch_does_not(recovery, monkeypatch):
    runtime, post_id = recovery
    store, cid = runtime.store, runtime.cid
    CapabilityStore(store.knowledge, namespace=store.namespace).ensure_schema()
    evidence = failure(runtime, post_id)
    store.finish_action(evidence['id'], 'failed', {
        'ok': False, 'error_code': 'IMAGE_POLICY_REJECTED'})
    goal = store.session(cid)['goal']
    draft = {**runtime.inventory(goal)['drafts'][0], 'column': 'daily_news',
             'batch_date': goal['batch_date'], 'revision_fingerprint': 'a' * 64, 'image_count': 0}
    monkeypatch.setattr(runtime, 'inventory', lambda current: {'drafts': [draft]})
    arguments = {'post_id': post_id, 'expected_revision': 'a' * 64,
                 'expected_slot_version': goal['slots'][SLOT]['version'],
                 'evidence_action_id': evidence['id']}
    for prefix in ('\u5fc5\u987b\u62a5\u9053', '\u5fc5\u987b\u751f\u6210', '\u53ea\u80fd\u62a5\u9053',
                   '\u4ec5\u9650', '\u4e3b\u9898\u4e3a', '\u56f4\u7ed5'):
        pinned = {**goal, 'objective': prefix + 'APEC\u4f1a\u8bae'}
        store.transition(cid, goal=pinned)
        with pytest.raises(ValueError, match='^REPLACEMENT_REQUIRES_USER:'):
            runtime.replace_local_draft(arguments)
        assert store.session(cid)['goal'] == pinned

    store.transition(cid, goal={**goal, 'objective': '\u751f\u621010\u6761\u65b0\u95fb\u5b58\u8349\u7a3f'})
    assert runtime.replace_local_draft(arguments)['ok'] is True
    slot = store.session(cid)['goal']['slots'][SLOT]
    assert slot['post_id'] is None
    assert slot['history'][0]['post_id'] == post_id
