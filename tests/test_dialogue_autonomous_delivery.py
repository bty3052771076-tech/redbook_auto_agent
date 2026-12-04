"""Real LangChain/LangGraph and disposable PostgreSQL, no external generation or uploads."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time
from uuid import uuid4

from langchain_core.messages import AIMessage
from pydantic import Field
import pytest

from backend.dialogue_batch import batch_date, daily_request, request_permissions
from backend.dialogue_goal import delivery_goal, merge_supplemental_goal
from backend.dialogue_worker import AgentRuntime, _model_tool_payload, run_agent
from src.publish.draft_delivery import content_revision_fingerprint
from src.storage.files import load_post, save_post
from src.storage.models import AssetInfo, Post, PostStatus
from test_conversational_agent_cancellation import no_external_work
from test_conversational_agent_framework import ScriptedToolChatModel, pg_agent_checkpointer
from test_conversational_agent_service import host, set_execution
from test_conversational_agent_store import dialogue_store
from test_conversational_agent_worker import call


class LongTaskModel(ScriptedToolChatModel):
    summary_model: ScriptedToolChatModel = Field(default_factory=lambda: ScriptedToolChatModel(
        responses=[AIMessage(content='用户要求十条新闻和一条AI资讯，保存草稿。以宿主目标和保留稿件为准，继续缺口。') for _ in range(20)]))

    def for_summary(self):
        return self.summary_model


def begin(store, cid, text):
    store.session(cid)
    identity, execution = uuid4().hex, uuid4().hex
    store.message(cid, 'user', text, identity=identity)
    store.event(cid, 'user/message', {'text': text, 'message_id': identity})
    store.transition(cid, state='starting', execution_id=execution, permissions={},
        input={'kind': 'message', 'text': text, 'message_id': identity, 'round_started_at': time.time()})
    return execution


@pytest.mark.parametrize('text,expected', [
    ('请帮我生成10条每日新闻和1条每日AI资讯', {'daily_news': 10, 'ai_digest': 1}),
    ('以最快速度生成5条每日新闻', {'daily_news': 5}),
    ('生成1条每日我去、1条AI鸡蛋、1条每日全球事件关注图', {'daily_wow': 1, 'ai_wool': 1, 'global_map': 1}),
])
def test_flexible_wording_records_all_requested_columns(text, expected):
    assert daily_request(text) == {'targets': expected, 'save': True}


@pytest.mark.parametrize('text,generate,save', [
    ('只需要生成1条每日新闻并上传至草稿箱', True, True),
    ('生成1条每日新闻，仅保留本地', True, False),
    ('生成1条每日新闻，不需要上传', True, False),
    ('查看上次生成10条每日新闻的状态', False, False),
    ('不要生成10条每日新闻', False, False),
    ('请问如何生成10条每日新闻', False, False),
    ('告诉我如何生成10条每日新闻', False, False),
])
def test_original_user_scope(text, generate, save):
    assert request_permissions(text)['generate'] is generate
    assert request_permissions(text)['save'] is save


@pytest.mark.parametrize('text,sync,denied', [
    ('请生成10条每日新闻，只保留本地，不同步账号。', False, True),
    ('请生成10条每日新闻，保存到小红书草稿箱，无需先刷新账号偏好。', False, True),
    ('请生成10条每日新闻，刷新已发布帖子数据。', True, False),
    ('请生成10条每日新闻，不同步额度，刷新账号数据。', True, False),
    ('请生成10条每日新闻，不同步额度，参考已有账号偏好。', False, False),
])
def test_account_sync_scope(text, sync, denied):
    scope = request_permissions(text)
    assert scope['sync'] is sync
    assert scope['sync_denied'] is denied


def test_explicit_no_sync_continues_without_asking(dialogue_store, pg_agent_checkpointer, tmp_path):
    store, cid = dialogue_store
    execution = begin(store, cid, '请生成1条每日新闻，只保留本地，不同步账号。')
    post = Post(title='New local draft', body='Verified material.',
                assets=[AssetInfo(path=str(tmp_path / 'fixture.png'))],
                platform={'news': {'column': 'daily_news'}})

    def execute(name, args, action):
        assert name == 'generate_news'
        save_post(post, base=tmp_path / 'data')
        return {'ok': True, 'post_ids': [post.id]}

    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, ScriptedToolChatModel(responses=[
            call('sync_account', {'limit': 2}, 'do-not-sync'),
            call('generate_news', {'material_id': 'source', 'column': 'daily_news'}, 'write-local'),
            AIMessage(content='Completed.')]), checkpoint, env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert result['goal']['state'] == 'completed'
    assert result['requests'] == []
    assert [row['tool'] for row in store.actions(cid)] == ['generate_news']


@pytest.mark.parametrize('text,granted', [
    ('请生成10条每日新闻和1篇每日AI讯息，沿用原批次。', True),
    ('请生成1条每日新闻，沿用原批次。', False),
    ('查看生成10条每日新闻和1篇每日AI讯息的状态。', False),
    ('不要生成10条每日新闻和1篇每日AI讯息。', False),
    ('继续', False),
])
def test_confirming_same_batch_grants_generation_only(text, granted):
    targets = {'daily_news': 10, 'ai_digest': 1}
    old = delivery_goal({'targets': targets, 'save': False}, '请完成今天的每日内容', 'original',
                        permissions={'generate': False, 'save': False, 'sync': False, 'save_denied': True})
    old['accounting_version'] = 2
    old['slots'] = {'daily_news:01': {'column': 'daily_news', 'post_id': 'retained'}}
    updated, changed = merge_supplemental_goal(old, text, 'confirm', extra_request=daily_request(text))
    assert changed is granted
    assert updated['authorized'] == {**old['authorized'], 'generate': granted}
    assert updated['id'] == old['id'] and updated['slots'] == old['slots']
    assert updated['delivery'] == old['delivery']


@pytest.mark.parametrize('pause_after_fifth', [False, True])
def test_one_request_completes_ten_news_and_digest_across_turns_and_restart(
        dialogue_store, pg_agent_checkpointer, tmp_path, pause_after_fifth):
    store, cid = dialogue_store
    _, saver = pg_agent_checkpointer
    execution = begin(store, cid, '请帮我生成10条每日新闻和1条每日AI资讯，保存到草稿箱')
    env = {'REDBOOK_RUNTIME_ROOT': str(tmp_path)}
    ids = [uuid4().hex for _ in range(11)]
    operations, paused = [], False

    def execute(name, args, action):
        nonlocal paused
        operations.append((name, dict(args)))
        if name in {'generate_news', 'generate_digest'}:
            index = int(args['material_id']) if name == 'generate_news' else 10
            post = Post(id=ids[index], title=f'Fixture {index}', body='Offline verified article.',
                assets=[AssetInfo(path=str(tmp_path / 'fixture.png'))],
                platform={'dialogue': {'batch_date': batch_date(), 'column': args['column']}})
            save_post(post, base=tmp_path / 'data')
            return {'ok': True, 'post_ids': [post.id]}
        post = load_post(args['post_id'], base=tmp_path / 'data')
        if name == 'review_draft':
            return {'ok': True, 'post_id': post.id, 'passed': True}
        if name == 'create_image':
            return {'ok': True, 'post_ids': [post.id]}
        assert name == 'save_draft'
        post.status = PostStatus.saved_draft
        post.platform['xhs_draft'] = {'revision_fingerprint': content_revision_fingerprint(post)}
        save_post(post, base=tmp_path / 'data')
        if pause_after_fifth and post.id == ids[4] and not paused:
            paused = True
            goal = store.session(cid)['goal']
            store.transition(cid, state='paused', goal={**goal, 'state': 'paused'})
        return {'ok': True, 'post_ids': [post.id], 'platform_receipt_confirmed': True}

    def steps(start, end):
        responses = []
        for i in range(start, end):
            responses += [call('generate_news', {'material_id': str(i), 'column': 'daily_news'}, f'generate-{i}'),
                          call('create_image', {'post_id': ids[i]}, f'image-{i}'),
                          call('review_draft', {'post_id': ids[i]}, f'review-{i}'),
                          call('save_draft', {'post_id': ids[i]}, f'save-{i}')]
        return responses

    responses = steps(0, 5 if pause_after_fifth else 1)
    if not pause_after_fifth:
        # A model closing its answer early must not end the actual delivery goal.
        responses += [AIMessage(content='Finished one article.'), *steps(1, 10)]
    tail = [call('generate_digest', {'column': 'ai_digest'}, 'generate-ai'),
            call('review_draft', {'post_id': ids[10]}, 'review-ai'),
            call('save_draft', {'post_id': ids[10]}, 'save-ai'), AIMessage(content='All delivered.')]
    with saver() as (checkpoint, _):
        if pause_after_fifth:
            with pytest.raises(RuntimeError, match='DIALOGUE_STOPPED'):
                run_agent(store, cid, execution, LongTaskModel(responses=responses), checkpoint,
                          env=env, executor=execute)
            assert len([op for op in operations if op[0] == 'save_draft']) == 5
        else:
            result = run_agent(store, cid, execution, LongTaskModel(responses=responses + tail), checkpoint,
                               env=env, executor=execute)
    if pause_after_fifth:
        execution = begin(store, cid, '继续')
        # Reopen the native PostgreSQL checkpoint as after a worker restart.
        with saver() as (checkpoint, _):
            result = run_agent(store, cid, execution, LongTaskModel(responses=steps(5, 10) + tail),
                               checkpoint, env=env, executor=execute)
    assert result['state'] == 'idle' and result['goal']['state'] == 'completed'
    assert result['requests'] == []
    assert len([op for op in operations if op[0] == 'generate_news']) == 10
    assert len([op for op in operations if op[0] == 'generate_digest']) == 1
    assert len([op for op in operations if op[0] == 'save_draft']) == 11
    assert result['goal']['delivery']['targets'] == {'daily_news': 10, 'ai_digest': 1}


def test_status_question_does_not_pause_or_clear_permissions(host, monkeypatch):
    service, store, cid = host
    set_execution(store, cid, permissions={'generate_news': {'remaining': 10}})
    monkeypatch.setattr(service, 'control', lambda *a, **k: pytest.fail('Status inquiry interrupted work'))
    before = store.session(cid)
    result = service.message(cid, '现在进度怎么样？', 'status-fixture')
    after = store.session(cid)
    assert result['state'] == 'running'
    assert after['execution_id'] == before['execution_id'] and after['permissions'] == before['permissions']
    assert '当前状态' in result['messages'][-1]['content']


def test_parallel_reservations_do_not_overspend_and_denial_wins(dialogue_store):
    store, cid = dialogue_store
    execution = begin(store, cid, '生成1条每日新闻')
    goal = delivery_goal({'targets': {'daily_news': 1}, 'save': True}, '生成1条每日新闻', 'fixture')
    store.transition(cid, state='running', goal=goal)
    def reserve(i):
        return store.reserve_delivery(cid, execution, goal['id'], 'generate_news', str(i), 'generate_news:daily_news', 1, retry_failed=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(reserve, range(4))) == 1
    store.grant(cid, 'generate_news', calls=0, denied=True)
    key = next(iter(store.session(cid)['goal']['reservations']))
    assert not store.reserve_delivery(cid, execution, goal['id'], 'generate_news', key, 'generate_news:daily_news', 1)


def test_new_same_day_goal_excludes_earlier_posts_and_cannot_be_shrunk(dialogue_store, tmp_path):
    store, cid = dialogue_store
    execution = begin(store, cid, '生成2条每日新闻')
    old = Post(title='Earlier today', body='Retained history.', platform={'news': {}})
    save_post(old, base=tmp_path / 'data')
    action, _ = store.claim_action(cid, execution, 'old', 'generate_news', {})
    store.finish_action(action['id'], 'succeeded', {'post_ids': [old.id]})
    store.transition(cid, state='running')
    runtime = AgentRuntime(store, cid, execution, env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)})
    created = runtime.register_delivery({'targets': {'daily_news': 1}, 'save': False})
    assert created['goal']['delivery'] == {'targets': {'daily_news': 2}, 'save': True}
    assert runtime.inventory(created['goal'])['count'] == 0
    runtime.register_delivery({'targets': {'daily_news': 1}, 'save': False})
    assert store.session(cid)['goal']['target'] == 2


def test_model_receives_bounded_sources_not_large_platform_tree():
    original = {'post': {'id': 'fixture', 'body': 'Retain exact draft body', 'platform': {
        'news': {'picked': {'url': 'https://example.test', 'content': 'source' * 3000}},
        'ai_digest': {'items': [{'title': 'Model release', 'url': 'https://example.test/ai'}]},
        'debug': 'x' * 500000}}, 'ok': True}
    compact = _model_tool_payload('inspect_draft', original)
    assert len(json.dumps(compact)) < 10000
    assert compact['post']['body'] == original['post']['body']
    assert compact['post']['digest_sources'][0]['title'] == 'Model release'
    assert len(original['post']['platform']['debug']) == 500000


def test_delivery_views_keep_receipts_and_recovery_without_repeating_full_bodies(monkeypatch):
    from types import SimpleNamespace
    from backend import dialogue_worker as module
    original = {'targets': {'daily_news': 1}, 'drafts': [{
        'post_id': 'fixture', 'title': 'Retained title', 'topic_blob': 'full body' * 10000,
        'revision_fingerprint': 'revision', 'saved_platform_draft': False,
        'quality_errors': ['source missing'], 'failure_actions': [{'action_id': 'failed-review'}]}],
        'slots': {'daily_news:01': {'post_id': 'fixture', 'version': 2}}}
    for name in ('inspect_delivery', 'list_drafts'):
        compact = _model_tool_payload(name, original)
        assert len(json.dumps(compact)) < 1000
        assert compact['drafts'][0]['failure_actions'] == original['drafts'][0]['failure_actions']
        assert compact['slots'] == original['slots']
    assert len(original['drafts'][0]['topic_blob']) == 90000
    monkeypatch.setattr(module, 'create_agent', lambda *args, **kwargs: kwargs)
    runtime = SimpleNamespace(active=lambda: {'input': {}, 'goal': {'state': 'active', 'objective': 'Generate',
        'stage': 'saved', 'target': 1, 'delivery': {'targets': {'daily_news': 1}}}},
        delivery_status=lambda: original, guarded_tools=lambda: [], middleware=lambda: [])
    built = module.build_agent(runtime, ScriptedToolChatModel(responses=[]), None)
    assert '启动时交付快照' in built['system_prompt'] and '后续以最新工具结果为准' in built['system_prompt']
    assert 'full body' not in built['system_prompt'] and 'failed-review' in built['system_prompt']


def test_local_only_then_explicit_upload_reuses_completed_draft(dialogue_store, pg_agent_checkpointer, tmp_path):
    store, cid = dialogue_store
    _, saver = pg_agent_checkpointer
    env = {'REDBOOK_RUNTIME_ROOT': str(tmp_path)}
    post = Post(title='Local only', body='Source-backed local content.',
        assets=[AssetInfo(path=str(tmp_path / 'fixture.png'))],
        platform={'dialogue': {'batch_date': batch_date(), 'column': 'daily_news'}})
    calls = []
    def execute(name, args, action):
        calls.append(name)
        if name == 'generate_news':
            save_post(post, base=tmp_path / 'data')
        else:
            assert name == 'save_draft'
            post.platform['xhs_draft'] = {'revision_fingerprint': content_revision_fingerprint(post)}
            post.status = PostStatus.saved_draft
            save_post(post, base=tmp_path / 'data')
        return {'ok': True, 'post_ids': [post.id], 'platform_receipt_confirmed': name == 'save_draft'}
    execution = begin(store, cid, '生成1条每日新闻，只保留本地')
    with saver() as (checkpoint, _):
        first = run_agent(store, cid, execution, ScriptedToolChatModel(responses=[
            call('generate_news', {'material_id': 'source', 'column': 'daily_news'}, 'write'),
            AIMessage(content='Local draft retained.')]), checkpoint, env=env, executor=execute)
    assert first['goal']['state'] == 'completed' and first['goal']['stage'] == 'local'
    execution = begin(store, cid, '把这篇保存到平台草稿箱')
    model = ScriptedToolChatModel(responses=[
        call('save_draft', {'post_id': post.id}, 'save'), AIMessage(content='Draft saved.')])
    with saver() as (checkpoint, _):
        second = run_agent(store, cid, execution, model,
            checkpoint, env=env, executor=execute)
    assert calls == ['generate_news', 'save_draft']
    assert second['goal']['state'] == 'completed' and second['goal']['stage'] == 'saved'
    assert not second['requests']
    marker = '本次模型调用前的实时交付状态'
    before = model.requests[0][0].content.split(marker)[-1]
    after = model.requests[-1][0].content.split(marker)[-1]
    assert '"tool": "save_draft"' in before and post.id in before
    assert '"completed": [{"post_id": "' + post.id in after
    assert '"actionable": []' in after


def test_mid_task_no_upload_revokes_automatic_permission(dialogue_store, pg_agent_checkpointer, tmp_path):
    store, cid = dialogue_store
    execution = begin(store, cid, '生成1条每日新闻')
    store.transition(cid, state='running')
    runtime = AgentRuntime(store, cid, execution, env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)})
    runtime.register_delivery({'targets': {'daily_news': 1}, 'save': True})
    post = Post(title='Do not upload', body='Retained.', assets=[AssetInfo(path=str(tmp_path / 'fixture.png'))],
                platform={'news': {'column': 'daily_news'}})
    save_post(post, base=tmp_path / 'data')
    arguments = {'material_id': 'written-fixture', 'column': 'daily_news'}
    assert runtime.task_authorized('generate_news', arguments, 'written-fixture')
    action, _ = store.claim_action(cid, execution, 'written', 'generate_news', arguments, business_key='written-fixture')
    store.finish_action(action['id'], 'succeeded', {'post_ids': [post.id]})
    execution = begin(store, cid, '不要上传，仅保留本地')
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, ScriptedToolChatModel(responses=[
            call('save_draft', {'post_id': post.id}, 'forbidden-save'), AIMessage(content='Kept local only.')]),
            checkpoint, env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=lambda *a: pytest.fail('Uploaded despite cancellation'))
    assert result['goal']['state'] == 'completed'
    assert result['goal']['authorized']['save'] is False


def test_failed_material_does_not_stop_another_independent_draft(dialogue_store, pg_agent_checkpointer, tmp_path):
    store, cid = dialogue_store
    execution = begin(store, cid, '生成1条每日新闻，只保留本地')
    post = Post(title='Good material', body='Verified.', assets=[AssetInfo(path=str(tmp_path / 'fixture.png'))],
                platform={'news': {'column': 'daily_news'}})
    attempted = []
    def execute(name, args, action):
        attempted.append(args['material_id'])
        if args['material_id'] == 'bad':
            return {'ok': False, 'status': 'failed', 'error_code': 'MATERIAL_INSUFFICIENT'}
        save_post(post, base=tmp_path / 'data')
        return {'ok': True, 'post_ids': [post.id]}
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, ScriptedToolChatModel(responses=[
            call('generate_news', {'material_id': 'bad', 'column': 'daily_news'}, 'bad'),
            call('generate_news', {'material_id': 'good', 'column': 'daily_news'}, 'good'),
            call('reconcile_draft', {'post_id': post.id}, 'unnecessary-platform-read'),
            AIMessage(content='Complete from verified replacement.')]), checkpoint,
            env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert attempted == ['bad', 'good'] and result['goal']['state'] == 'completed'
    assert result['requests'] == []


def test_failed_source_retry_limit_survives_new_material_ids(dialogue_store, pg_agent_checkpointer, tmp_path):
    store, cid = dialogue_store
    execution = begin(store, cid, '生成2条每日新闻，只保留本地')
    directory = tmp_path / 'dialogue'
    materials = directory / cid / 'materials'
    materials.mkdir(parents=True)
    for mid in ['bad-a', 'bad-b', 'bad-c']:
        (materials / (mid + '.json')).write_text(json.dumps({'item': {'url': 'https://source.test/same'}}), encoding='utf-8')
    attempted = []
    def execute(name, args, action):
        attempted.append(args['material_id'])
        if args['material_id'].startswith('bad'):
            return {'ok': False, 'status': 'failed', 'error_code': 'MATERIAL_GENERATION_FAILED'}
        post = Post(title=args['material_id'], body='Verified independent material.',
                    assets=[AssetInfo(path=str(tmp_path / 'fixture.png'))],
                    platform={'news': {'column': 'daily_news'}})
        save_post(post, base=tmp_path / 'data')
        return {'ok': True, 'post_ids': [post.id]}
    model = ScriptedToolChatModel(responses=[
        *[call('generate_news', {'material_id': mid, 'column': 'daily_news'}, mid)
          for mid in ['bad-a', 'bad-b', 'bad-c', 'good-one', 'good-two']],
        AIMessage(content='Completed with independent sources.')])
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, model, checkpoint,
                           env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, directory=directory, executor=execute)
    assert attempted == ['bad-a', 'bad-b', 'good-one', 'good-two']
    assert result['goal']['state'] == 'completed'


def test_framework_step_limit_is_checkpoint_boundary_not_delivery_completion(dialogue_store, pg_agent_checkpointer, tmp_path, monkeypatch):
    from backend import dialogue_worker
    from langgraph.errors import GraphRecursionError
    store, cid = dialogue_store
    execution = begin(store, cid, '生成1条每日新闻，只保留本地')
    original, turns = dialogue_worker._run_turn, []
    def turn(*args):
        turns.append(True)
        if len(turns) == 1:
            raise GraphRecursionError('Injected superstep boundary')
        return original(*args)
    monkeypatch.setattr(dialogue_worker, '_run_turn', turn)
    post = Post(title='Checkpoint continuation', body='Verified.', assets=[AssetInfo(path=str(tmp_path / 'fixture.png'))],
                platform={'news': {'column': 'daily_news'}})
    def execute(*args):
        save_post(post, base=tmp_path / 'data')
        return {'ok': True, 'post_ids': [post.id]}
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, ScriptedToolChatModel(responses=[
            call('generate_news', {'material_id': 'source', 'column': 'daily_news'}, 'continue-after-boundary'),
            AIMessage(content='Completed.')]), checkpoint, env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert len(turns) == 2 and result['goal']['state'] == 'completed'


def test_continue_keeps_denials_and_does_not_restart_active_worker(host, monkeypatch):
    from backend import dialogue
    service, store, cid = host
    set_execution(store, cid, permissions={'save_draft': {'denied': True}}, state='running')
    monkeypatch.setattr(service, 'control', lambda *a, **k: pytest.fail('Continue restarted a running task'))
    assert service.message(cid, '继续', 'already-running')['state'] == 'running'
    store.transition(cid, state='paused')
    class NoWorker:
        def __init__(self, **kwargs):
            pass
        def start(self):
            pass
    monkeypatch.setattr(dialogue, 'Thread', NoWorker)
    result = service.message(cid, '继续', 'resume-with-denial')
    assert result['state'] == 'starting'
    assert store.session(cid)['permissions']['save_draft']['denied'] is True
