"""Exercise the live failure shape with real checkpoints/PG and offline adapters."""
import json
from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage, ToolMessage
from pydantic import Field
import pytest

from backend.dialogue_worker import AgentRuntime, run_agent, _result_error_envelope
from backend.dialogue_goal import delivery_goal, settle_delivery
from src.agent.capabilities.store import CapabilityStore
from src.publish.draft_delivery import content_revision_fingerprint
from src.storage.files import load_post, save_post
from src.storage.models import AssetInfo, Post, PostStatus
from test_conversational_agent_cancellation import no_external_work
from test_conversational_agent_framework import ScriptedToolChatModel, pg_agent_checkpointer
from test_conversational_agent_store import dialogue_store
from test_conversational_agent_worker import call
from test_dialogue_autonomous_delivery import begin, LongTaskModel


@pytest.mark.parametrize('mode', ['read', 'revise', 'repeated_bad_references', 'write'])
def test_invalid_draft_reference_recovers_only_current_batch_local_operations(
        dialogue_store, pg_agent_checkpointer, tmp_path, mode):
    store, cid = dialogue_store
    CapabilityStore(store.knowledge, namespace=store.namespace).ensure_schema()
    execution = begin(store, cid, '完全托管：生成2条每日新闻，保存到小红书草稿箱。')
    base = tmp_path / 'data'
    prior, pending = uuid4().hex, uuid4().hex
    mixed = pending[:16] + prior[16:]
    invoked = []

    def make_post(pid):
        return Post(id=pid, title=f'Fixture {pid}', body='Verified offline event.',
                    assets=[AssetInfo(path=str(tmp_path / 'fixture.png'))],
                    platform={'news': {'column': 'daily_news'}})

    def execute(name, args, action):
        invoked.append((name, args.get('post_id')))
        if name == 'generate_news':
            pid = args['material_id']
            save_post(make_post(pid), base=base)
            return {'ok': True, 'post_ids': [pid]}
        post = load_post(args['post_id'], base=base)
        if name == 'inspect_draft':
            return {'ok': True, 'post_id': post.id}
        if name == 'revise_draft':
            assert args['expected_revision'] == content_revision_fingerprint(post)
            post.body = args['body']
            save_post(post, base=base)
            return {'ok': True, 'post_id': post.id, 'revision_fingerprint': content_revision_fingerprint(post)}
        assert name == 'save_draft'
        revision = content_revision_fingerprint(post)
        post.status = PostStatus.saved_draft
        post.platform['xhs_draft'] = {'revision_fingerprint': revision}
        save_post(post, base=base)
        return {'ok': True, 'post_ids': [post.id], 'revision_fingerprint': revision,
                'platform_receipt_confirmed': True}

    bad_tool = {'write': 'save_draft', 'revise': 'revise_draft'}.get(mode, 'inspect_draft')
    bad_args = {'post_id': mixed}
    if mode == 'revise':
        bad_args.update(expected_revision='0' * 64, body='Revised offline event.')
    responses = [call('generate_news', {'column': 'daily_news', 'material_id': prior}, 'make-prior'),
                 call('save_draft', {'post_id': prior}, 'save-prior'),
                 call('generate_news', {'column': 'daily_news', 'material_id': pending}, 'make-pending'),
                 call(bad_tool, bad_args, 'bad-reference')]

    if mode in {'read', 'revise'}:
        responses.append(call('inspect_draft', {'post_id': pending}, 'correct-reference'))
        if mode == 'revise':
            responses.append(call('revise_draft', {
                'post_id': pending, 'expected_revision': content_revision_fingerprint(make_post(pending)),
                'body': 'Revised offline event.',
            }, 'correct-revision'))
        responses += [call('save_draft', {'post_id': pending}, 'save-pending'), AIMessage(content='Complete.')]
    elif mode == 'repeated_bad_references':
        responses += [call(('inspect_draft', 'review_draft', 'create_image')[i % 3],
                           {'post_id': uuid4().hex}, f'bad-reference-{i}') for i in range(5)]
    model = LongTaskModel(responses=responses)
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, model, checkpoint,
                           env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)

    assert not any(pid == mixed for _, pid in invoked)
    assert not any(a['arguments'].get('post_id') == mixed for a in store.actions(cid))
    saved = [pid for name, pid in invoked if name == 'save_draft']
    if mode == 'write':
        assert result['state'] == 'waiting_input' and saved == [prior]
        assert not any(e['payload'].get('reason_code') == 'DRAFT_REFERENCE_INVALID' for e in result['events'])
        return
    hint = next(json.loads(m.content) for req in model.requests for m in req
                if isinstance(m, ToolMessage) and m.tool_call_id == 'bad-reference')
    assert hint['error_code'] == 'DRAFT_REFERENCE_INVALID'
    assert hint['side_effect_state'] == 'not_started'
    assert hint['pending_drafts'] == [{'post_id': pending, 'slot_id': 'daily_news:02', 'title': f'Fixture {pending}'}]
    if mode in {'read', 'revise'}:
        assert ('inspect_draft', pending) in invoked
        expected_revisions = [pending] if mode == 'revise' else []
        assert [pid for name, pid in invoked if name == 'revise_draft'] == expected_revisions
        assert result['goal']['state'] == 'completed' and not result['requests'] and saved == [prior, pending]
    else:
        assert result['state'] == 'waiting_input' and saved == [prior]
        assert not any(name == 'inspect_draft' for name, _ in invoked)


@pytest.mark.parametrize('gate', ['review_draft', 'save_draft'])
def test_managed_news_retires_verified_duplicate_without_model_replacement_call(
        dialogue_store, pg_agent_checkpointer, tmp_path, gate):
    store, cid = dialogue_store
    CapabilityStore(store.knowledge, namespace=store.namespace).ensure_schema()
    execution = begin(store, cid, '请完全托管：生成1条每日新闻，保存到小红书草稿箱，排除历史重复。')
    base = tmp_path / 'data'
    ids = {'duplicate': uuid4().hex, 'independent': uuid4().hex}
    written, saved = [], []

    def execute(name, args, action):
        if name == 'generate_news':
            material = args['material_id']
            written.append(material)
            post = Post(id=ids[material], title=f'News {material}', body='Verified offline event.',
                        assets=[AssetInfo(path=str(tmp_path / 'fixture.png'))],
                        platform={'news': {'column': 'daily_news'}})
            save_post(post, base=base)
            return {'ok': True, 'post_ids': [post.id], 'revision_fingerprint': content_revision_fingerprint(post)}
        post = load_post(args['post_id'], base=base)
        revision = content_revision_fingerprint(post)
        if post.id == ids['duplicate']:
            assert name == gate
            review = {'passed': False, 'errors': ['与历史草稿疑似重复。'],
                      'issue_codes': ['historical_duplicate'], 'readiness_errors': []}
            verdict = {'post_id': post.id, 'revision_fingerprint': revision}
            return ({**verdict, 'ok': True, **review} if name == 'review_draft' else
                    {**verdict, 'ok': False, 'status': 'failed', 'error_code': 'DRAFT_REVIEW_FAILED',
                     'review': review, 'side_effect_state': 'not_started'})
        assert name == 'save_draft'
        saved.append(post.id)
        post.status = PostStatus.saved_draft
        post.platform['xhs_draft'] = {'revision_fingerprint': revision}
        save_post(post, base=base)
        return {'ok': True, 'post_ids': [post.id], 'revision_fingerprint': revision,
                'platform_receipt_confirmed': True}

    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, LongTaskModel(responses=[
            call('generate_news', {'material_id': 'duplicate', 'column': 'daily_news'}, 'first'),
            call(gate, {'post_id': ids['duplicate']}, 'dedupe'),
            call('generate_news', {'material_id': 'duplicate', 'column': 'daily_news',
                                   'instructions': 'Different parameters'}, 'must-not-repeat'),
            call('generate_news', {'material_id': 'independent', 'column': 'daily_news'}, 'new'),
            call('save_draft', {'post_id': ids['independent']}, 'safe-save'),
            AIMessage(content='Complete.')]), checkpoint,
            env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert written == ['duplicate', 'independent'] and saved == [ids['independent']]
    assert result['goal']['state'] == 'completed' and result['requests'] == []
    slot = result['goal']['slots']['daily_news:01']
    assert slot['history'][0]['reason_code'] == 'DUPLICATE_STORY'
    assert slot['post_id'] == ids['independent']
    assert load_post(ids['duplicate'], base=base).status == PostStatus.draft
    assert {a['execution_id'] for a in store.actions(cid)} == {execution}


class ReplacementModel(LongTaskModel):
    resolve_replacement: Any = Field(exclude=True)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        result = super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        message = result.generations[0].message
        for tool in message.tool_calls:
            if tool['name'] == 'replace_local_draft':
                tool['args'] = self.resolve_replacement()
            elif tool['name'] == 'revise_draft':
                tool['args']['expected_revision'] = self.resolve_replacement()['expected_revision']
        return result


def test_ten_news_and_digest_replace_policy_rejection_without_increasing_target(
        dialogue_store, pg_agent_checkpointer, tmp_path):
    store, cid = dialogue_store
    CapabilityStore(store.knowledge, namespace=store.namespace).ensure_schema()
    execution = begin(store, cid, '生成今日10条每日新闻和1篇每日AI讯息，并保存到小红书草稿箱')
    env = {'REDBOOK_RUNTIME_ROOT': str(tmp_path)}
    ids = [uuid4().hex for _ in range(12)]
    calls = []

    def execute(name, args, action):
        calls.append((name, dict(args)))
        if name in {'generate_news', 'generate_digest'}:
            index = int(args['material_id']) if name == 'generate_news' else 10
            post = Post(id=ids[index], title=f'Fixture {index}', body='Verified offline event.',
                assets=[] if index == 9 else [AssetInfo(path=str(tmp_path / 'fixture.png'))],
                platform={'news': {'column': args['column']},
                          'dialogue': {'batch_date': store.session(cid)['goal']['batch_date'], 'column': args['column']}})
            save_post(post, base=tmp_path / 'data')
            return {'ok': True, 'post_ids': [post.id]}
        post = load_post(args['post_id'], base=tmp_path / 'data')
        if name == 'create_image':
            assert post.id == ids[9]
            return {'ok': False, 'status': 'failed', 'error_code': 'IMAGE_POLICY_REJECTED',
                    'error': 'MiniMax image API error: 200: 1026: input new_sensitive'}
        if name == 'revise_draft':
            post.body += ' Corrected factual detail.'
            save_post(post, base=tmp_path / 'data')
            return {'ok': True, 'post_id': post.id, 'revision_fingerprint': content_revision_fingerprint(post)}
        assert name == 'save_draft' and post.id != ids[9]
        post.status = PostStatus.saved_draft
        post.platform['xhs_draft'] = {'revision_fingerprint': content_revision_fingerprint(post)}
        save_post(post, base=tmp_path / 'data')
        return {'ok': True, 'post_ids': [post.id], 'platform_receipt_confirmed': True}

    def replacement():
        goal = store.session(cid)['goal']
        slot = next(s for s in goal['slots'].values() if s.get('post_id') == ids[9])
        failed = next(a for a in store.actions(cid) if a['tool'] == 'create_image')
        return {'post_id': ids[9], 'expected_revision': content_revision_fingerprint(load_post(ids[9], base=tmp_path / 'data')),
                'expected_slot_version': slot['version'], 'evidence_action_id': failed['id']}

    responses = []
    for index in range(10):
        responses.append(call('generate_news', {'material_id': str(index), 'column': 'daily_news'}, 'gen-' + str(index)))
        responses.append(call('create_image' if index == 9 else 'save_draft', {'post_id': ids[index]}, 'finish-' + str(index)))
    responses += [call('generate_digest', {'column': 'ai_digest'}, 'digest'),
                  call('save_draft', {'post_id': ids[10]}, 'save-ai'),
                  call('revise_draft', {'post_id': ids[9], 'body': 'Correct factual detail.'}, 'revise'),
                  call('create_image', {'post_id': ids[9]}, 'policy-retry-after-revision'),
                  call('replace_local_draft', {}, 'replace'),
                  call('generate_news', {'material_id': '11', 'column': 'daily_news'}, 'gen-replacement'),
                  call('save_draft', {'post_id': ids[11]}, 'save-replacement'), AIMessage(content='Complete.')]
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, ReplacementModel(responses=responses, resolve_replacement=replacement),
                           checkpoint, env=env, executor=execute)
    assert result['goal']['state'] == 'completed'
    assert result['goal']['delivery']['targets'] == {'daily_news': 10, 'ai_digest': 1}
    assert result['goal']['counts']['saved'] == 11
    assert sum(name == 'generate_news' for name, _ in calls) == 11
    assert sum(name == 'create_image' for name, _ in calls) == 1
    assert sum(name == 'revise_draft' for name, _ in calls) == 1
    saved = [args['post_id'] for name, args in calls if name == 'save_draft']
    assert len(saved) == len(set(saved)) == 11 and ids[9] not in saved
    assert load_post(ids[9], base=tmp_path / 'data').assets == []
    assert not result['requests']


def test_repeated_goal_registration_and_material_growth_do_not_reset_stall(dialogue_store, tmp_path):
    store, cid = dialogue_store
    execution = begin(store, cid, '生成1条每日新闻')
    store.transition(cid, state='running')
    runtime = AgentRuntime(store, cid, execution, env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)})
    runtime.register_delivery({'targets': {'daily_news': 1}, 'save': True})
    goal = {**store.session(cid)['goal'], 'stalled': 2}
    store.transition(cid, goal=goal)
    runtime.register_delivery({'targets': {'daily_news': 2}, 'save': False})
    assert store.session(cid)['goal']['stalled'] == 2
    inventory = {'drafts': [], 'batch_date': goal['batch_date']}
    first = settle_delivery(goal, inventory, [])
    actions = [{'tool': 'news_search', 'status': 'succeeded', 'created_at': goal['started_at'],
                'result': {'materials': [{'material_id': str(i)} for i in range(100)]}}]
    second = settle_delivery(first, inventory, actions)
    assert second['stalled'] == 1 and second['progress'] == 0


def test_child_error_envelope_is_owned_and_cannot_claim_success():
    result = {'ok': False, 'status': 'failed', 'tool': 'knowledge_search', 'action_id': 'action-1',
              'error_code': 'RESULT_SERIALIZATION_FAILED', 'side_effect_state': 'read_only'}
    envelope = {'type': 'tool_result_error', 'tool': 'knowledge_search', 'action_id': 'action-1', 'result': result}
    assert _result_error_envelope(json.dumps(envelope), 'knowledge_search', 'action-1') == result
    assert _result_error_envelope(json.dumps(envelope), 'knowledge_search', 'foreign') is None
    assert _result_error_envelope(json.dumps(envelope), 'save_draft', 'action-1') is None
    envelope['result'] = {**result, 'ok': True, 'status': 'succeeded'}
    assert _result_error_envelope(json.dumps(envelope), 'knowledge_search', 'action-1') is None
    assert _result_error_envelope('{not json', 'knowledge_search', 'action-1') is None


def test_rejection_identity_ignores_material_and_instruction_variants(dialogue_store, tmp_path):
    store, cid = dialogue_store
    execution = begin(store, cid, '生成1条每日新闻')
    store.transition(cid, state='running')
    runtime = AgentRuntime(store, cid, execution, env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)})
    runtime.register_delivery({'targets': {'daily_news': 1}, 'save': True})
    post = Post(title='Missing image', body='Verified text.', platform={'news': {'column': 'daily_news'}})
    args = {'column': 'daily_news', 'material_id': 'first'}
    assert runtime.task_authorized('generate_news', args, 'first')
    action, _ = store.claim_action(cid, execution, 'first', 'generate_news', args, business_key='first')
    save_post(post, base=tmp_path / 'data')
    store.finish_action(action['id'], 'succeeded', {'post_ids': [post.id]})
    first = runtime.scope_error('generate_news', {'column': 'daily_news', 'material_id': 'different-1'})
    second = runtime.scope_error('generate_news', {'column': 'daily_news', 'material_id': 'different-2', 'instructions': 'other'})
    assert first['reason_code'] == second['reason_code'] == 'REPLACEMENT_REQUIRED'
    assert second['repeated_without_progress'] == 2
    assert len(store.actions(cid)) == 1
    for expected in range(1, 9):
        assert runtime.count_delivery_read('list_materials') == expected
        runtime.register_delivery({'targets': {'daily_news': 2}, 'save': True})
    assert store.session(cid)['goal']['read_watchdog']['count'] == 8
