"""Same-thread rollover with real PostgreSQL and offline tool effects."""

from datetime import datetime, timedelta
import time
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage
import pytest

from backend.dialogue_batch import BEIJING, batch_date, daily_request, draft_inventory, verify_daily_delivery
from backend.dialogue_store import fingerprint
from backend.dialogue_worker import run_agent
from src.publish.draft_delivery import content_revision_fingerprint
from src.storage.files import load_post, save_post
from src.storage.models import Post, PostStatus
from test_conversational_agent_cancellation import no_external_work
from test_conversational_agent_framework import ScriptedToolChatModel, pg_agent_checkpointer
from test_conversational_agent_store import dialogue_store
from test_conversational_agent_worker import call


REQUEST = '生成1条每日新闻，1条每日AI资讯，并保存到草稿箱中，不需要对图片进行评分硬门槛。'


def test_only_explicit_generation_quantities_activate_the_delivery_guard():
    assert daily_request(REQUEST) == {'targets': {'daily_news': 1, 'ai_digest': 1}, 'save': True}
    assert daily_request('生成１０条每日新闻，不用生成１条每日AI讯息，只保留本地') == {
        'targets': {'daily_news': 10}, 'save': False}
    assert daily_request('查看上次生成10条每日新闻的状态') == {}
    assert daily_request('不要生成10条每日新闻') == {}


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
