"""Same-thread rollover with real PostgreSQL and offline tool effects."""

from datetime import datetime, timedelta
from threading import Barrier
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
