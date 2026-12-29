"""Same-thread rollover with real PostgreSQL and offline tool effects."""

from datetime import datetime, timedelta
from threading import Barrier, Event
import time
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage
import pytest

from backend.dialogue_batch import BEIJING, batch_date, daily_request, draft_inventory, verify_daily_delivery
from backend.dialogue_store import fingerprint
from backend.dialogue_worker import run_agent
from src.publish.draft_delivery import content_revision_fingerprint
from src.storage.files import load_post, save_post
from src.storage.models import AssetInfo, Post, PostStatus
from test_conversational_agent_cancellation import no_external_work
from test_conversational_agent_framework import ScriptedToolChatModel, pg_agent_checkpointer
from test_conversational_agent_store import dialogue_store
from test_conversational_agent_worker import call
from test_dialogue_autonomous_delivery import LongTaskModel, begin


REQUEST = '生成1条每日新闻，1条每日AI资讯，并保存到草稿箱中，不需要对图片进行评分硬门槛。'


MANAGED = ('完全托管：生成今日10条每日新闻和1篇每日AI讯息。根据账号读者偏好选择重要、新鲜且不重复的新闻，'
           '优先具有意外转折、公众关注度和实际权益影响的事件。逐篇配图并审核，全部保存至小红书草稿箱，不公开发布。')


def test_completed_batch_does_not_replace_followup_reply(dialogue_store, pg_agent_checkpointer, tmp_path,
                                                         monkeypatch):
    from backend.dialogue_goal import delivery_goal
    from backend import dialogue_worker

    store, cid = dialogue_store
    goal = delivery_goal(daily_request(MANAGED), MANAGED, uuid4().hex)
    goal.update(state='completed', ended_at=time.time())
    store.session(cid)
    store.transition(cid, goal=goal)
    execution = begin(store, cid, '检查本账号是否有公开发布工具，不重复提交。')
    reply = '只提供草稿工具，本次没有发布。'
    model = LongTaskModel(responses=[AIMessage(content=reply)])
    monkeypatch.setattr(dialogue_worker, 'verify_daily_delivery', lambda *a, **kw: (True, '旧草稿已齐'))
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, model, checkpoint, env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)})
    assert result['messages'][-1]['content'] == reply
    assert result['goal']['state'] == 'completed' and result['goal']['id'] == goal['id']
    assert not store.actions(cid)


def test_uncertain_capacity_stops_without_replacing_sources(dialogue_store, pg_agent_checkpointer, tmp_path):
    store, cid = dialogue_store
    execution = begin(store, cid, '完全托管：生成2条每日新闻，仅保留本地。')
    def execute(name, args, action):
        assert name == 'generate_news'
        return {'ok': False, 'error_code': 'MODEL_CAPACITY_UNCERTAIN', 'status': 'failed',
                'error': {'message': 'MODEL_CAPACITY_UNCERTAIN'}}
    model = LongTaskModel(responses=[call('generate_news', {'column': 'daily_news',
        'material_id': uuid4().hex}, 'first')])
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        state = run_agent(store, cid, execution, model, checkpoint,
                          env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert len(store.actions(cid)) == 1
    assert state['state'] == 'waiting_input'
    assert state['requests'][0]['kind'] == 'error'
    assert '未核清' in str(state['requests'][0])


def test_managed_preferences_are_not_required_topics_or_blanket_permissions():
    from backend.dialogue_batch import explicit_requirements, request_permissions
    from backend.dialogue_goal import correct_topic_requirements

    assert not explicit_requirements(MANAGED)
    assert not explicit_requirements('优先包含科技新闻，选择有原文依据且互不重复的事件')
    hard = explicit_requirements('必须包含一条女性权益新闻')
    assert hard[0]['topic'] == '女性权益'
    old = {'kind': 'topic', 'topic': '意外转折、公众关注度和实际权益影响'}
    fixed = correct_topic_requirements({'objective': MANAGED, 'requirements': [old, *hard]})
    assert fixed['requirements'] == hard
    assert fixed['requirement_corrections'][0]['requirements'] == [old]
    assert request_permissions(MANAGED)['sync']
    assert not request_permissions(MANAGED + '不同步账号。')['sync']
    assert not request_permissions('完全托管：生成2条每日新闻，参考已有账号偏好。')['sync']
    assert not request_permissions('完全托管：生成2条每日新闻，不上传。')['save']
    assert not request_permissions('完全托管：不要生成2条每日新闻')['generate']


@pytest.mark.parametrize('reject_reserve', [False, True])
@pytest.mark.parametrize('reason', ['unsupported_numeric_claim', 'content_too_long'])
def test_managed_editorial_ranking_replaces_one_failed_choice(dialogue_store, pg_agent_checkpointer, tmp_path,
                                                             reject_reserve, reason):
    store, cid = dialogue_store
    execution = begin(store, cid, '完全托管：生成今日2条每日新闻，仅保留本地，不上传。')
    ids = [uuid4().hex for _ in range(4)]
    selected = []
    peer_started = Event()
    replacement_started = Event()

    def execute(name, args, action):
        if name == 'news_search':
            return {'ok': True, 'materials': [
                dict(material_id=mid, source='测试', title=mid, original_chars=800,
                     url='https://example.org/' + mid) for mid in ids]}
        assert name == 'generate_news'
        pid = args['material_id']
        selected.append(pid)
        if pid == ids[2]:
            assert peer_started.wait(5)
            return dict(ok=False, status='failed', error_code='MATERIAL_GENERATION_FAILED',
                        error={'message': reason})
        if pid == ids[0]:
            peer_started.set()
            assert replacement_started.wait(5), "a rejected story should not wait for the other writer"
        if reject_reserve and pid == ids[3]:
            return dict(ok=False, status='failed', error_code='MATERIAL_GENERATION_FAILED',
                        error={'message': 'model did not return a parseable JSON object'})
        if pid == (ids[1] if reject_reserve else ids[3]):
            replacement_started.set()
        post = Post(id=pid, title='事件 ' + pid, body='Verified event.',
                    assets=[AssetInfo(path=str(tmp_path / 'image.png'))],
                    platform={'news': {'column': 'daily_news', 'material_id': pid}})
        save_post(post, base=tmp_path/'data')
        return {'ok': True, 'post_ids': [pid]}

    responses = [call('news_search', {'query': '', 'days': 1, 'limit': 30}, 'search'),
                 AIMessage(content='[3,1,4,2]'), AIMessage(content='检查交付')]
    _, saver = pg_agent_checkpointer
    with saver() as (checkpointer, _):
        result = run_agent(store, cid, execution, LongTaskModel(responses=responses), checkpointer,
                           env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert result['goal']['state'] == 'completed' and not result['requests']
    assert set(selected[:2]) == {ids[2], ids[0]}
    assert selected[2:] == ([ids[3], ids[1]] if reject_reserve else [ids[3]])
    assert not any(a['error_code'] and a['error_code'] != 'MATERIAL_GENERATION_FAILED'
                   for a in store.actions(cid))


@pytest.mark.parametrize('condition', ['slow_digest', 'MODEL_RELEASE_GAP', 'PAPER_SOURCE_GAP', 'EDITION_COPY_INVALID', 'news_capacity',
                                       'digest_denied', 'empty_search'])
def test_managed_independent_branches(dialogue_store, pg_agent_checkpointer, tmp_path, condition, monkeypatch):
    """Use actual tool authorization, slots, checkpointer and settlement, not a standalone scheduler."""
    from src.agent.capabilities.store import CapabilityStore

    store, cid = dialogue_store
    CapabilityStore(store.knowledge, namespace=store.namespace).ensure_schema()
    execution = begin(store, cid, '完全托管：生成今日 10 条每日新闻 v1 加 1 份 AI 讯息 v2，'
                                 '逐篇配图并审查，保存到小红书创作者中心草稿箱，不公开发布。')
    ids = [uuid4().hex for _ in range(10)]
    digest = uuid4().hex
    base, writes = tmp_path / 'data', []
    started, news_saved, digest_ready = Event(), Event(), Event()
    if condition == 'digest_denied':
        store.grant(cid, 'generate_digest', calls=0, denied=True)
    if condition == 'empty_search':
        finish = store.finish_action
        def finish_and_notify(action_id, status, result):
            value = finish(action_id, status, result)
            if digest in result.get('post_ids', []):
                digest_ready.set()
            return value
        monkeypatch.setattr(store, 'finish_action', finish_and_notify)

    def execute(name, args, action):
        if name == 'news_search':
            assert condition == 'digest_denied' or started.wait(6), 'digest must start during search'
            if condition == 'empty_search':
                if not args['query']:
                    assert digest_ready.wait(6)
                    return dict(ok=True, materials=[], gap=True)
                assert writes == [digest]
            return dict(ok=True, materials=[dict(material_id=pid, original_chars=900,
                        source='fixture', title=pid, url='https://example.org/' + pid) for pid in ids])
        if name == 'generate_digest':
            started.set()
            if condition.isupper():
                return dict(ok=False, status='failed', error_code=condition,
                            error={'message': condition + ': insufficient verified sources'})
            if condition == 'slow_digest':
                assert news_saved.wait(15), 'news saved independently of the digest'
        if name in {'generate_news', 'generate_digest'}:
            if name == 'generate_news' and condition == 'news_capacity':
                return dict(ok=False, status='failed', error_code='MODEL_CAPACITY_UNCERTAIN')
            pid = args.get('material_id', digest)
            meta = ({'edition_v2': {'column': 'ai_digest_v2'}} if pid == digest
                    else {'news': {'column': 'daily_news', 'material_id': pid}})
            post = Post(id=pid, title='Event ' + pid, body='Source ' + pid, platform=meta,
                        assets=[AssetInfo(path=str(tmp_path / (pid + '.png')))] if pid == digest else [])
            save_post(post, base=base)
            return dict(ok=True, post_ids=[pid])
        post = load_post(args['post_id'], base=base)
        if name == 'create_image':
            post.assets = [AssetInfo(path=str(tmp_path / (post.id + '.png')))]
            save_post(post, base=base)
            return dict(ok=True, post_ids=[post.id])
        assert name == 'save_draft' and post.assets and post.id not in writes
        writes.append(post.id)
        rev = content_revision_fingerprint(post)
        post.status = PostStatus.saved_draft
        post.platform['xhs_draft'] = {'revision_fingerprint': rev}
        save_post(post, base=base)
        if len(writes) == len(ids):
            news_saved.set()
        return dict(ok=True, post_ids=[post.id], revision_fingerprint=rev, platform_receipt_confirmed=True)

    responses = [AIMessage(content=str(list(range(1, 11))))]
    if condition == 'empty_search':
        responses.insert(0, call('news_search', {'query': '要闻', 'days': 1, 'limit': 30}, 'refill'))
    model = LongTaskModel(responses=responses)
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        state = run_agent(store, cid, execution, model, checkpoint,
                          env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    actions = store.actions(cid)
    assert len([a for a in actions if a['tool'] == 'generate_digest']) == int(condition != 'digest_denied')
    assert not any(a['status'] == 'running' for a in actions)
    assert writes == ([digest] if condition == 'news_capacity' else [digest, *ids] if condition == 'empty_search'
                      else ids + [digest] if condition == 'slow_digest' else ids)
    assert len(model.requests) == (2 if condition == 'empty_search' else 1)
    assert not any(r['kind'] == 'approval' for r in state['requests'])
    if condition.isupper() or condition == 'digest_denied':
        assert state['goal']['state'] == 'blocked' and not state['requests']
        assert ('已被拒绝' if condition == 'digest_denied' else condition) in state['goal']['reason']
        assert state['goal']['turns'] == 1 and state['state'] == 'idle'
    elif condition in {'slow_digest', 'empty_search'}:
        assert state['goal']['state'] == 'completed'
    else:
        assert state['state'] == 'waiting_input'


@pytest.mark.parametrize('state', ['paused', 'cancelled'])
def test_managed_branches_join_on_stop(dialogue_store, pg_agent_checkpointer, tmp_path, state):
    from threading import current_thread
    store, cid = dialogue_store
    execution = begin(store, cid, '完全托管：生成今日10条每日新闻v1和1份AI讯息v2，保存到草稿箱。')
    started, stopped, threads = Event(), Event(), []

    def execute(name, args, action):
        if name == 'generate_digest':
            threads.append(current_thread())
            started.set()
            assert stopped.wait(6)
            return dict(ok=False, status='failed', error_code='ACTION_STOPPED')
        assert name == 'news_search' and started.wait(6)
        assert store.transition(cid, expected_execution_id=execution, state=state)
        stopped.set()
        return dict(ok=True, materials=[])

    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _), pytest.raises(RuntimeError, match='DIALOGUE_STOPPED'):
        run_agent(store, cid, execution, LongTaskModel(responses=[]), checkpoint,
                  env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert store.session(cid)['state'] == state
    assert len(threads) == 1 and not threads[0].is_alive()
    assert sorted(a['tool'] for a in store.actions(cid)) == ['generate_digest', 'news_search']


@pytest.mark.parametrize('outage', [False, True])
@pytest.mark.parametrize('reserves', [0, 2])
def test_managed_verified_batch_fills_after_short_ranking(dialogue_store, pg_agent_checkpointer, tmp_path, outage, reserves):
    """10 individual stories, a v2 digest, rejected picks, serial simulated receipts."""
    from src.agent.capabilities.store import CapabilityStore
    store, cid = dialogue_store
    CapabilityStore(store.knowledge, namespace=store.namespace).ensure_schema()
    execution = begin(store, cid, '完全托管：生成今日10条每日新闻（v1）和1条每日AI信息（v2），上传至草稿箱。')
    ids = [uuid4().hex for _ in range(12 + reserves)]
    digest = uuid4().hex
    rejected = max(1, reserves)
    start = rejected + int(outage)
    chosen = ids[start:start + 10] + [digest]
    base = tmp_path / 'data'
    writes = []
    first_image = Event()
    retiring = Barrier(rejected, timeout=8)
    refilling = Barrier(rejected, timeout=8)

    def execute(name, args, action):
        if name == 'news_search':
            return dict(ok=True, materials=[dict(material_id=pid, original_chars=900,
                        source='测试', title=pid, url='https://example.org/' + pid) for pid in ids])
        if name in ('generate_news', 'generate_digest'):
            pid = args.get('material_id', digest)
            if pid == digest:
                assert first_image.wait(timeout=8), "the digest must not block approved news images"
            if pid in ids[:rejected]:
                retiring.wait()
                reason = ('unsupported_numeric_claim' if pid == ids[0]
                          else 'model did not return a parseable JSON object')
                return dict(ok=False, status='failed', error_code='MATERIAL_GENERATION_FAILED',
                            error={'message': reason})
            if pid in ids[10:10 + reserves]:
                refilling.wait()
            meta = ({'edition_v2': {'column': 'ai_digest_v2'}} if pid == digest
                    else {'news': {'column': 'daily_news', 'material_id': pid}})
            post = Post(id=pid, title='Event ' + pid, body='Specific source ' + pid, platform=meta,
                        assets=[AssetInfo(path=str(tmp_path / 'fixture.png'))] if pid == digest else [])
            save_post(post, base=base)
            return dict(ok=True, post_ids=[pid])
        post = load_post(args['post_id'], base=base)
        if name == 'create_image':
            assert not post.assets and post.id != digest
            first_image.set()
            if outage and post.id == ids[rejected]:
                return dict(ok=False, status='failed', error_code='CCSWITCH_HTTP_503',
                            side_effect_state='not_started', retryable=False)
            post.assets = [AssetInfo(path=str(tmp_path / (post.id + '.png')))]
            save_post(post, base=base)
            return dict(ok=True, post_ids=[post.id])
        assert name == 'save_draft' and post.assets
        assert post.id not in writes
        writes.append(post.id)
        revision = content_revision_fingerprint(post)
        post.status = PostStatus.saved_draft
        post.platform['xhs_draft'] = {'revision_fingerprint': revision}
        save_post(post, base=base)
        return dict(ok=True, post_ids=[post.id], revision_fingerprint=revision, platform_receipt_confirmed=True)

    model = LongTaskModel(responses=[
        AIMessage(content=str(list(range(1, 11 + reserves)))), AIMessage(content='[1,2]'),
        *(call('save_draft', {'post_id': pid}, 'save-' + pid) for pid in chosen),
        AIMessage(content='完成。')])
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        state = run_agent(store, cid, execution, model, checkpoint,
                          env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    actions = store.actions(cid)
    assert state['goal']['state'] == 'completed' and not state['requests'], (
        [(a['tool'], a['error_code'], a['result'].get('reason_code')) for a in actions if a['status'] != 'succeeded'],
        [(s['slot_id'], s['state']) for s in state['goal']['slots'].values() if s['state'] != 'confirmed'],
        [a['status'] for a in actions if a['tool'] == 'replace_local_draft'],
    )
    assert writes == chosen
    first = min(actions, key=lambda action: action['created_at'])
    assert first['tool'] == 'news_search'
    assert first['arguments'] == {'query': '', 'days': 1, 'limit': 30}
    assert not any(a['tool'] == 'set_delivery_goal' for a in actions)
    assert '主编' in model.requests[0][0].content
    digest_action, = (a for a in actions if a['tool'] == 'generate_digest')
    assert any(a['tool'] == 'create_image' and a['created_at'] < digest_action['updated_at'] for a in actions)
    generation = [a for a in actions if a['tool'] in ('generate_news', 'generate_digest', 'create_image')]
    assert max(sum(b['created_at'] <= a['created_at'] < b['updated_at'] for b in generation) for a in generation) <= 5
    saves = sorted((a for a in actions if a['tool'] == 'save_draft'), key=lambda a: a['created_at'])
    assert saves[0]['created_at'] >= max(a['updated_at'] for a in generation)
    assert all(a['updated_at'] <= b['created_at'] for a, b in zip(saves, saves[1:]))
    assert sum(a['tool'] == 'news_search' for a in actions) == 1
    attempted = [a['arguments']['material_id'] for a in actions if a['tool'] == 'generate_news']
    assert len(attempted) == len(set(attempted)) == 10 + rejected + int(outage)
    images = [a['arguments']['post_id'] for a in actions if a['tool'] == 'create_image']
    assert len(images) == len(set(images)) == 10 + int(outage)
    if outage:
        assert not load_post(ids[rejected], base=base).assets
        assert [a['arguments']['post_id'] for a in actions if a['tool'] == 'replace_local_draft'] == [ids[rejected]]
    assert sum(a['tool'] == 'generate_digest' for a in actions) == 1
    assert all(s['state'] == 'confirmed' for s in state['goal']['slots'].values())


def test_managed_batch_replenishes_after_rejections_without_approval_or_duplicate_saves(
        dialogue_store, pg_agent_checkpointer, tmp_path):
    store, cid = dialogue_store
    execution = begin(store, cid, MANAGED)
    base = tmp_path / 'data'
    ids = [uuid4().hex for _ in range(23)]
    digest = uuid4().hex
    searches, saved, syncs = [], [], []

    def execute(name, args, action):
        if name == 'sync_account':
            syncs.append(args['limit'])
            return {'ok': True}
        if name == 'news_search':
            searches.append(args)
            selected = ids[:20] if len(searches) == 1 else ids[20:]
            return {'ok': True, 'materials': [
                {'material_id': mid, 'title': mid, 'url': 'https://example.org/' + mid} for mid in selected]}
        if name in ('generate_digest', 'generate_news'):
            pid = args.get('material_id', digest)
            if pid in ids[:13]:
                return {'ok': False, 'error_code': 'MATERIAL_GENERATION_FAILED', 'status': 'failed',
                        'error': {'message': 'unsupported_numeric_claim'}}
            meta = {'ai_digest': {}} if pid == digest else {'news': {'column': 'daily_news', 'material_id': pid}}
            post = Post(id=pid, title='Event ' + pid, body='Verified event.',
                        assets=[AssetInfo(path=str(tmp_path / 'image.png'))], platform=meta)
            save_post(post, base=base)
            return {'ok': True, 'post_ids': [pid]}
        assert name == 'save_draft'
        post = load_post(args['post_id'], base=base)
        saved.append(post.id)
        rev = content_revision_fingerprint(post)
        post.status = PostStatus.saved_draft
        post.platform['xhs_draft'] = {'revision_fingerprint': rev}
        save_post(post, base=base)
        return {'ok': True, 'post_ids': [post.id], 'revision_fingerprint': rev, 'platform_receipt_confirmed': True}

    responses = [call('sync_account', {'limit': 100}, 'sync'),
                 call('sync_account', {'limit': 200}, 'out-of-scope'),
                 call('request_user_input', {'question': '可以增加权限吗？'}, 'unnecessary'),
                 call('generate_digest', {'column': 'ai_digest'}, 'ai'),
                 call('save_draft', {'post_id': digest}, 'save-ai'),
                 call('news_search', {'query': '民生', 'limit': 20, 'days': 2}, 'search')]
    for pid in ids:
        responses.append(call('generate_news', {'material_id': pid, 'column': 'daily_news'}, 'write-' + pid))
        if pid not in ids[:13]:
            responses.append(call('save_draft', {'post_id': pid}, 'save-' + pid))
    responses.append(AIMessage(content='Complete.'))
    _, saver = pg_agent_checkpointer
    with saver() as (checkpointer, _):
        result = run_agent(store, cid, execution, LongTaskModel(responses=responses), checkpointer,
                           env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert result['goal']['state'] == 'completed' and not result['requests']
    assert syncs == [100]
    assert searches == [{'query': '民生', 'limit': limit, 'days': 2} for limit in (20, 30)]
    assert saved == [digest, *ids[13:]]
    assert result['goal']['generation_attempts']['daily_news'] == 23
    assert all(slot['state'] == 'confirmed' for slot in result['goal']['slots'].values())


def test_continue_managed_goal_after_legacy_budget_block(dialogue_store, pg_agent_checkpointer, tmp_path):
    from backend.dialogue_batch import request_permissions
    from backend.dialogue_goal import delivery_goal
    from backend.dialogue_slots import migrate_slots

    store, cid = dialogue_store
    text = '完全托管：生成1条每日新闻，优先具有意外转折的事件，仅保留本地。'
    execution = begin(store, cid, '继续')
    old = delivery_goal(daily_request(text), text, 'old', permissions=request_permissions(text))
    old = migrate_slots(old, {'batch_date': old['batch_date'], 'drafts': []}, [])
    old['slots']['daily_news:01']['generation_attempts'] = 20
    old.update(state='blocked', stalled=3, generation_attempts={'daily_news': 20},
               requirements=[{'kind': 'topic', 'topic': '意外转折'}],
               scope_rejection={'branch': 'daily_news', 'reason_code': 'ATTEMPT_BUDGET_EXHAUSTED', 'count': 3})
    store.transition(cid, goal=old, permissions={'sync_account': {'denied': True}})
    pid = uuid4().hex

    def execute(name, args, action):
        assert name == 'generate_news'
        goal = store.session(cid)['goal']
        assert goal['stalled'] == 0 and 'scope_rejection' not in goal
        assert goal['requirements'] == []
        save_post(Post(id=pid, title='Event', body='Verified event.',
                       assets=[AssetInfo(path=str(tmp_path / 'image.png'))],
                       platform={'news': {'column': 'daily_news'}}), base=tmp_path / 'data')
        return {'ok': True, 'post_ids': [pid]}

    responses = [call('sync_account', {}, 'denied'),
                 call('generate_news', {'material_id': pid, 'column': 'daily_news'}, 'write'),
                 AIMessage(content='Complete.')]
    _, saver = pg_agent_checkpointer
    with saver() as (checkpointer, _):
        result = run_agent(store, cid, execution, LongTaskModel(responses=responses), checkpointer,
                           env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert result['goal']['id'] == old['id'] and result['goal']['state'] == 'completed'
    assert not result['requests'] and result['goal']['generation_attempts']['daily_news'] == 21


def test_only_explicit_generation_quantities_activate_the_delivery_guard():
    assert daily_request(REQUEST) == {'targets': {'daily_news': 1, 'ai_digest': 1}, 'save': True}
    assert daily_request('生成１０条每日新闻，不用生成１条每日AI讯息，只保留本地') == {
        'targets': {'daily_news': 10}, 'save': False}
    assert daily_request('查看上次生成10条每日新闻的状态') == {}
    assert daily_request('不要生成10条每日新闻') == {}


@pytest.mark.parametrize('managed,review', [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize('count', [2, 10])
def test_first_image_can_overlap_next_managed_news_without_platform_writes(
        dialogue_store, pg_agent_checkpointer, tmp_path, managed, review, count):
    store, cid = dialogue_store
    prefix = '完全托管：' if managed else ''
    extra = '逐篇配图并审查，' if review else ''
    execution = begin(store, cid, prefix + f'生成{count}条每日新闻，{extra}仅保留本地。')
    base = tmp_path / 'data'
    ids = [uuid4().hex for _ in range(count)]
    first = ids[0]
    peers = ids[1:3]
    pair = Barrier(1 + len(peers), timeout=10)

    def execute(name, arguments, action):
        if name == 'generate_news':
            pid = arguments['material_id']
            assert pid in ids
            if managed and pid in peers:
                pair.wait()
            post = Post(id=pid, title='Event ' + pid, body='Unchanged verified source content.',
                        platform={'news': {'column': 'daily_news'}})
        elif name == 'review_draft':
            post = load_post(arguments['post_id'], base=base)
            assert post.assets
            return {'ok': True, 'passed': True, 'revision_fingerprint': content_revision_fingerprint(post)}
        else:
            assert name == 'create_image'
            post = load_post(arguments['post_id'], base=base)
            if managed and post.id == first:
                pair.wait()
            post.assets = [AssetInfo(path=str(tmp_path / (post.id + '.png')))]
        save_post(post, base=base)
        return {'ok': True, 'post_ids': [post.id]}

    def write(pid):
        return call('generate_news', {'material_id': pid, 'column': 'daily_news'}, 'make-' + pid)

    def paint(pid):
        return call('create_image', {'post_id': pid}, 'paint-' + pid)

    responses = [write(first), AIMessage(content='', tool_calls=[write(pid).tool_calls[0] for pid in peers])]
    if not managed:
        responses.append(paint(first))
    responses.extend(paint(pid) for pid in peers)
    for pid in ids[3:]:
        responses.append(write(pid))
        if not managed or pid == ids[-1]:
            responses.append(paint(pid))
    if review:
        responses.append(AIMessage(content='', tool_calls=[
            call('review_draft', {'post_id': pid}, 'review-' + pid).tool_calls[0] for pid in ids]))
    responses.append(AIMessage(content='Complete.'))
    model = LongTaskModel(responses=responses)
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, model, checkpoint,
                           env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)

    assert result['goal']['state'] == 'completed' and not result['requests']
    actions = store.actions(cid)
    assert sorted(a['tool'] for a in actions) == sorted(
        (['create_image', 'generate_news'] + (['review_draft'] if review else [])) * count)
    assert all(a['status'] == 'succeeded' for a in actions)
    for pid in ids:
        post = load_post(pid, base=base)
        assert post.body == 'Unchanged verified source content.' and len(post.assets) == 1
    assert len(model.requests) == len(responses)
    if managed:
        answer = store.conversations.get(cid)['messages'][-1]['content']
        assert f'本轮每日新闻写稿 {count} 次' in answer and '同一材料编号 0 次' in answer


def test_mistyped_material_does_not_reserve_a_managed_slot(dialogue_store, pg_agent_checkpointer, tmp_path):
    store, cid = dialogue_store
    execution = begin(store, cid, '完全托管：生成2条每日新闻，仅保留本地。')
    directory = tmp_path / 'dialogue'
    folder = directory / cid / 'materials'
    folder.mkdir(parents=True)
    ids = [uuid4().hex, uuid4().hex]
    for mid in ids:
        (folder / (mid + '.json')).write_text('{}', encoding='utf-8')

    def execute(name, args, action):
        assert name == 'generate_news' and args['material_id'] in ids
        post = Post(title=args['material_id'], body='Verified independent event.',
                    assets=[AssetInfo(path=str(tmp_path / 'fixture.png'))], platform={'news': {'column': 'daily_news'}})
        save_post(post, base=tmp_path / 'data')
        return {'ok': True, 'post_ids': [post.id]}

    model = LongTaskModel(responses=[
        *[call('generate_news', {'material_id': mid, 'column': 'daily_news'}, mid) for mid in [ids[0][:-2], *ids]],
        AIMessage(content='Complete.')])
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, model, checkpoint, directory=directory,
                           env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert result['goal']['state'] == 'completed'
    assert result['goal']['generation_attempts']['daily_news'] == 2
    assert len(store.actions(cid)) == 2


def test_managed_review_is_bound_to_current_local_revision(tmp_path):
    from types import SimpleNamespace
    from backend.dialogue_worker import AgentRuntime

    post = Post(title='News', body='Verified body', assets=[AssetInfo(path='news.png')],
                platform={'news': {'column': 'daily_news'}})
    base = tmp_path / 'data'
    save_post(post, base=base)
    actions = []
    runtime = AgentRuntime(SimpleNamespace(actions=lambda cid: actions), 'test', 'run',
                           env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)})
    runtime.owned_posts = lambda: [post.id]
    goal = dict(objective='完全托管：生成两条每日新闻，逐篇配图并审查', batch_date=batch_date(),
                delivery={'targets': {'daily_news': 2}, 'save': False},
                slots={'01': dict(post_id=post.id, version=1, column='daily_news')})
    row = runtime.inventory(goal)['drafts'][0]
    assert not row['local_ready'] and row['needs_review']
    assert runtime.actionable_summary(goal)['actionable'][0]['tool'] == 'review_draft'
    actions.append(dict(tool='review_draft', status='succeeded', arguments={'post_id': post.id},
                        result={'passed': True, 'revision_fingerprint': row['revision_fingerprint']}))
    assert runtime.inventory(goal)['drafts'][0]['local_ready']
    post.body = 'Revised body'
    save_post(post, base=base)
    assert not runtime.inventory(goal)['drafts'][0]['local_ready']
    goal['objective'] = '完全托管：生成两条每日新闻，无需逐篇审查'
    assert runtime.inventory(goal)['drafts'][0]['local_ready']


def test_published_or_stale_receipt_does_not_count_as_a_saved_draft(tmp_path):
    stamp = '2026-11-18T16:00:00Z'
    post = Post(title='Draft fixture', body='Current content.',
                created_at=stamp, updated_at=stamp, platform={'ai_digest': {}})
    post.platform['xhs_draft'] = {'revision_fingerprint': content_revision_fingerprint(post)}
    post.status = PostStatus.published
    save_post(post, base=tmp_path)
    inventory = draft_inventory([post.id], '2026-11-19', base=tmp_path)
    assert inventory['drafts'][0]['current_draft_receipt'] is True
    assert inventory['drafts'][0]['saved_platform_draft'] is False
    post.status = PostStatus.saved_draft
    post.body = 'Changed after receipt.'
    save_post(post, base=tmp_path)
    inventory = draft_inventory([post.id], '2026-11-19', base=tmp_path)
    complete, report = verify_daily_delivery(daily_request('生成1条每日AI资讯，保存到草稿箱'), inventory)
    assert not complete and '平台草稿回执 0/1' in report


@pytest.mark.parametrize('proceed', [False, True])
def test_same_conversation_yesterday_does_not_complete_today(dialogue_store, pg_agent_checkpointer, tmp_path, proceed):
    store, cid = dialogue_store
    store.session(cid)
    _, open_saver = pg_agent_checkpointer
    now = datetime.now(BEIJING)
    today = now.date().isoformat()
    yesterday = now - timedelta(days=1)
    base = tmp_path / 'data'
    ledger = []

    def begin(text, started):
        identity, execution = uuid4().hex, uuid4().hex
        store.message(cid, 'user', text, identity=identity)
        store.event(cid, 'user/message', {'text': text, 'message_id': identity})
        store.transition(cid, state='starting', execution_id=execution, permissions={},
            input={'kind': 'message', 'text': text, 'message_id': identity, 'round_started_at': started})
        return execution

    old_post = Post(title='Yesterday complete', body='Old content.',
                    created_at=yesterday.isoformat(), status=PostStatus.saved_draft,
                    platform={'news': {'column': 'daily_news'}})
    old_post.platform['xhs_draft'] = {'revision_fingerprint': content_revision_fingerprint(old_post)}
    save_post(old_post, base=base)
    prior = begin(REQUEST, yesterday.timestamp())
    old_action, _ = store.claim_action(cid, prior, 'old-call', 'generate_news',
                                      {'material_id': 'old-source', 'column': 'daily_news'})
    store.finish_action(old_action['id'], 'succeeded', {'post_ids': [old_post.id]})
    store.query('UPDATE agent.dialogue_actions SET created_at=%s WHERE id=%s',
                (yesterday.timestamp(), old_action['id']))
    with open_saver() as (saver, _):
        from backend.dialogue_worker import AgentRuntime, build_agent
        thread = store.session(cid)['thread_id']
        previous = build_agent(AgentRuntime(store, cid, prior), ScriptedToolChatModel(responses=[]), saver)
        previous.update_state({'configurable': {'thread_id': thread}}, {'messages': [
            HumanMessage(content=REQUEST), AIMessage(content='Yesterday was completed.')]}, as_node='model')
        store.transition(cid, state='idle')

    today_execution = begin(REQUEST, time.time())
    new_ids = {'daily_news': uuid4().hex, 'ai_digest': uuid4().hex}
    for tool in ('generate_news', 'generate_digest', 'save_draft'):
        store.grant(cid, tool, calls=2)

    def execute(name, arguments, action):
        ledger.append(name)
        if name == 'list_drafts':
            return {'ok': True, **draft_inventory([old_post.id], today, base=base)}
        if name in ('generate_news', 'generate_digest'):
            identity = new_ids[arguments['column']]
            post = Post(id=identity, title='Today new', body='Independent content.',
                        platform={'dialogue': {'batch_date': today, 'column': arguments['column']}})
            save_post(post, base=base)
            return {'ok': True, 'post_ids': [identity]}
        assert name == 'save_draft' and arguments['post_id'] != old_post.id
        post = load_post(arguments['post_id'], base=base)
        post.platform['xhs_draft'] = {'revision_fingerprint': content_revision_fingerprint(post)}
        post.status = PostStatus.saved_draft
        save_post(post, base=base)
        return {'ok': True, 'post_ids': [post.id], 'platform_receipt_confirmed': True}

    responses = [call('list_drafts', {}, 'read-retained'), AIMessage(content='Old receipts mean today is complete.')]
    if proceed:
        responses += [
            call('generate_news', {'material_id': 'new-source', 'column': 'daily_news'}, 'generate-news-today'),
            call('generate_digest', {'column': 'ai_digest'}, 'generate-digest-today'),
            call('save_draft', {'post_id': old_post.id}, 'refuse-yesterday-save'),
            call('save_draft', {'post_id': new_ids['daily_news']}, 'save-news-today'),
            call('save_draft', {'post_id': new_ids['ai_digest']}, 'save-digest-today'),
            AIMessage(content='Today was completed using two new drafts.'),
        ]
    else:
        responses.extend(AIMessage(content='Still claim all completed.') for _ in range(4))
    model = ScriptedToolChatModel(responses=responses)
    with open_saver() as (saver, _):
        outcome = run_agent(store, cid, today_execution, model, saver,
            env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert outcome['state'] == ('idle' if proceed else 'waiting_input')
    assert store.session(cid)['thread_id'] == thread
    assert any(message.content == 'Yesterday was completed.' for message in model.requests[0])
    assert today == batch_date(store.session(cid)['input']['round_started_at'])
    assert '宿主核验' in model.requests[2][0].content
    assert 'Old receipts mean' not in str(outcome['messages'])
    if proceed:
        assert ledger == ['list_drafts', 'generate_news', 'generate_digest', 'save_draft', 'save_draft']
        assert 'Today was completed' in outcome['messages'][-1]['content']
        continuation = begin('继续', time.time())
        with open_saver() as (saver, _):
            resumed = run_agent(store, cid, continuation,
                ScriptedToolChatModel(responses=[AIMessage(content='Same-day receipts retained.')]), saver,
                env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
        assert resumed['messages'][-1]['content'] == 'Same-day receipts retained.'
        assert ledger.count('generate_news') == ledger.count('generate_digest') == 1
        assert ledger.count('save_draft') == 2
    else:
        assert outcome['goal']['state'] == 'blocked'
        assert ledger == ['list_drafts']
        assert '本批次未完成' in outcome['messages'][-1]['content']
        assert '平台草稿回执 0/1' in outcome['messages'][-1]['content']
