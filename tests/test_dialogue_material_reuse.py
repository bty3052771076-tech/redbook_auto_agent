"""Retained source materials remain usable after context compaction, offline."""
from dataclasses import asdict, replace
import json
from pathlib import Path

from backend import dialogue_tool_worker as domain
from src.news.daily_news import NewsItem
from test_conversational_agent_cancellation import no_external_work
from test_conversational_agent_store import dialogue_store
from test_conversational_agent_domain_execute import action


def test_managed_explicit_version_labels():
    from backend.dialogue_batch import daily_request, request_permissions
    from backend.dialogue_goal import delivery_goal
    from backend.dialogue_worker import _standard_batch, _batch_context_limit

    text = '完全托管：生成今天的10条每日新闻（之前的v1）和1条AI讯息（v2），只保留本地。'
    assert daily_request(text) == {'targets': {'daily_news': 10, 'ai_digest_v2': 1}, 'save': False}
    assert daily_request('生成今日10条每日新闻，不要1条AI讯息（v2）')['targets'] == {'daily_news': 10}
    assert daily_request('如何生成每日AI资讯（v2）？') == {}
    assert daily_request('生成1条每日AI讯息（v1）')['targets'] == {'ai_digest': 1}
    actual = text.replace('1条AI讯息', '每日AI信息')
    assert daily_request(actual) == daily_request(text)
    assert daily_request('生成10条每日新闻，不要每日AI信息（v2）')['targets'] == {'daily_news': 10}
    assert _standard_batch(delivery_goal(daily_request(actual), actual, 'm', permissions=request_permissions(actual)))
    goal = delivery_goal(daily_request(text), text, 'm', permissions=request_permissions(text))
    assert _standard_batch(goal)
    assert not goal['authorized']['save']
    env = {'RUN_MODEL_SNAPSHOTS': json.dumps({'agent': {'context_window': 272000}})}
    assert _batch_context_limit(goal, env) == 48000
    assert _batch_context_limit(dict(goal, objective=text + '指定科技新闻'), env) == 12000
    for config in ('{}', 'not-json', '{"agent":{"context_window":null}}',
                   '{"agent":{"context_window":272000,"fallbacks":[{"context_window":32000}]}}'):
        assert _batch_context_limit(goal, {'RUN_MODEL_SNAPSHOTS': config}) == 12000


def test_standard_batch_dispatch():
    from backend.dialogue_batch import daily_request, request_permissions
    from backend.dialogue_goal import delivery_goal
    from backend.dialogue_worker import _managed_next_calls, _standard_batch

    text = ('完全托管：生成今日10条每日新闻和1份每日AI讯息v2，优先重要、新鲜且不重复的事件，'
            '图片评分仅供参考，仅保留本地，不上传，不公开发布，不同步账号。')
    goal = delivery_goal(daily_request(text), text, 'm', permissions=request_permissions(text))
    assert goal['delivery'] == {'targets': {'daily_news': 10, 'ai_digest_v2': 1}, 'save': False}
    assert _standard_batch(goal)
    for extra in ['至少一条女性权益新闻', '优先财经', '先写稿再配图', '使用我给的原文', '不同意自动配图']:
        assert not _standard_batch(dict(goal, objective=text + extra))
    goal['slots'] = {pid: dict(column='daily_news', post_id=pid) for pid in ('first', 'second')}
    live = {'actionable': [dict(tool='generate_news', branch='daily_news'),
                           dict(tool='generate_digest', branch='ai_digest_v2'),
                           dict(tool='create_image', branch='first'),
                           dict(tool='create_image', branch='second'),
                           dict(tool='create_image', branch='foreign'),
                           dict(tool='save_draft', branch='second')]}
    assert not _managed_next_calls(goal, live, [], {})
    assert not _managed_next_calls(goal, live, [], {k: {'denied': True} for k in
        ('create_image', 'generate_digest')}, writing=True)
    prior = [dict(tool='create_image', arguments={'post_id': 'first'}, status='failed',
                  created_at=goal['started_at'])]
    calls = _managed_next_calls(goal, live, prior, {}, writing=True)
    assert [c['name'] for c in calls] == ['generate_digest', 'create_image']
    assert calls[1]['args'] == {'post_id': 'second'}
    assert not _managed_next_calls(dict(goal, state='paused'), live, prior, {}, writing=True)
    prior[0]['status'] = 'uncertain'
    assert not _managed_next_calls(goal, live, prior, {}, writing=True)
    goal['slots']['first']['version'] = 2
    prior[0].update(status='failed', error_code='CCSWITCH_HTTP_503', id='outage',
                    result={'side_effect_state': 'not_started', 'revision_fingerprint': 'revision'})
    assert not any(c['name'] == 'replace_local_draft' for c in
                   _managed_next_calls(goal, live, prior, {}, writing=True))
    prior.append(dict(tool='create_image', arguments={'post_id': 'second'},
                      created_at=goal['started_at'], status='succeeded'))
    calls = _managed_next_calls(goal, live, prior, {}, writing=True)
    assert [c['args'] for c in calls if c['name'] == 'replace_local_draft'] == [
        dict(post_id='first', expected_slot_version=2, expected_revision='revision', evidence_action_id='outage')]
    for tool in ['create_image', 'replace_local_draft']:
        calls = _managed_next_calls(goal, live, prior, {tool: {'denied': True}}, writing=True)
        assert not any(c['name'] == 'replace_local_draft' for c in calls)
    for code in ['IMAGE_POLICY_REJECTED', 'CCSWITCH_RESULT_UNCERTAIN', 'CCSWITCH_AUTH_FAILED']:
        actions = [dict(prior[0], error_code=code), prior[1]]
        assert not any(c['name'] == 'replace_local_draft' for c in
                       _managed_next_calls(goal, live, actions, {}, writing=True))
    prior.append(dict(prior[0], tool='save_draft'))
    assert not any(c['name'] == 'replace_local_draft' for c in
                   _managed_next_calls(goal, live, prior, {}, writing=True))


def test_standard_batch_saves_only_authorized_ready_slots_in_series():
    from backend.dialogue_batch import daily_request, request_permissions
    from backend.dialogue_goal import delivery_goal
    from backend.dialogue_worker import _managed_next_calls
    text = '完全托管：生成今日2条每日新闻v1和1份每日AI讯息v2，保存到草稿箱，不公开发布。'
    goal = delivery_goal(daily_request(text), text, 'm', permissions=request_permissions(text))
    goal['slots'] = {'ai_digest_v2:01': dict(column='ai_digest_v2', post_id='digest'),
                     'daily_news:02': dict(column='daily_news', post_id='two'),
                     'daily_news:01': dict(column='daily_news', post_id='one')}
    live = {'actionable': [dict(tool='save_draft', branch=p) for p in ['digest', 'two', 'one']]}
    def calls(prior=(), permissions=None):
        return [c['args']['post_id'] for c in _managed_next_calls(goal, live, prior, permissions or {})]
    assert calls() == ['one']
    assert not calls(permissions={'save_draft': {'denied': True}})
    saved = dict(tool='save_draft', arguments={'post_id': 'one'}, created_at=goal['started_at'])
    for state in ('uncertain', 'running', 'queued', 'pending'):
        assert not calls([dict(saved, status=state)])
    assert calls([dict(saved, status='succeeded')]) == ['two']
    goal['authorized']['save_denied'] = True
    assert not calls()
    goal['authorized']['save_denied'] = False
    live['actionable'] = [dict(tool='save_draft', branch='foreign')]
    assert not calls()


def test_editorial_source_mix_keeps_reserves_and_deduplicates_links():
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage, SystemMessage
    from backend.dialogue_worker import _editorial_order
    request = SimpleNamespace(system_message=SystemMessage(content='test'), override=lambda **kw: kw)
    rows = [dict(material_id=str(i) * 32, source='甲' if i < 5 else '乙',
                 original_chars=800, url=f'https://example.com/story/{i}') for i in range(1, 7)]
    rows[-1]['url'] = rows[0]['url']
    def reply(req):
        return SimpleNamespace(result=[AIMessage(content='[1,2,3,4,5,6]')])
    assert _editorial_order(request, reply, rows, 4) == [str(i) * 32 for i in [1, 2, 3, 5, 4]]
    assert _editorial_order(request, reply, rows, 2, used_sources=['甲'] * 3) == [
        str(i) * 32 for i in [5, 1, 2, 3, 4]]
    assert _editorial_order(request, reply, rows, 2, used_sources=['甲'] * 2) == [
        str(i) * 32 for i in [1, 5, 2, 3, 4]]


def test_editorial_order():
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage, SystemMessage
    from backend.dialogue_worker import _editorial_order
    request = SimpleNamespace(system_message=SystemMessage(content='test'), override=lambda **kw: kw)
    rows = [dict(original_chars=800, material_id=str(i) * 32, title=f'新闻{i}') for i in (1,2,3)]
    rows += [dict(original_chars=0, material_id='4'*32, title='禁止选中')]
    def choose(raw):
        def reply(req):
            assert req['tools'] == [] and '禁止选中' not in req['messages'][0].content
            prompt = req['system_message'].content
            assert '最多返回3个不同序号' in prompt and '前2个是首选' in prompt
            return SimpleNamespace(result=[AIMessage(content=raw)])
        return _editorial_order(request, reply, rows, 2)
    assert choose('[3,1,1,2]') == ['3'*32, '1'*32, '2'*32]
    assert choose('[3,1]') == ['3'*32, '1'*32]  # No reserve without an editorial choice.
    rows[2]['decision_preview'] = True
    assert choose('[3,1,2]') == ['1'*32, '2'*32, '3'*32]
    for bad in ('[0]', '[4]', '[true,1]', '["2"]', 'not-json', '{"id": 2}'):
        assert choose(bad) == []
    from src.news.history import normalize_news_url_key
    for i, row in enumerate(rows):
        row['url'] = f'https://example.com/news/{i}'
    def fill_one(req):
        payload = json.loads(req['messages'][0].content)
        assert payload['待选'] == [[1, None, None, '新闻3']]
        assert payload['已尝试事件，不要重复'] == ['新闻1']
        return SimpleNamespace(result=[AIMessage(content='[1]')])
    assert _editorial_order(request, fill_one, rows, 1, attempted={'1'*32},
                            tried_urls={normalize_news_url_key(rows[1]['url'])}) == ['3'*32]


def test_ranked_writes():
    from backend.dialogue_worker import _ranked_writes
    goal = dict(id='g', slots={i:dict(column='daily_news') for i in range(6)})
    goal['slots'][0].update(active_action_id='owned')
    order = list('abcdefg')
    calls = _ranked_writes(goal, order, {'b'})
    assert [c['args']['material_id'] for c in calls] == list('acde')
    assert len(set(c['id'] for c in calls)) == 4
    for i in range(1,5):
        goal['slots'][i].update(post_id=str(i))
    assert len(_ranked_writes(goal, order, set())) == 1
    goal['slots'][5].update(active_reservation_key='reserved')
    assert not _ranked_writes(goal, order, set())
    assert order == ['g']


def test_batch_overlap_new_search():
    from backend.dialogue_worker import _can_overlap_batch
    from langchain_core.messages import AIMessage
    def batch(*names):
        return AIMessage(content='', tool_calls=[
            dict(name=n, args=dict(column='daily_news', material_id='m'), id=str(i))
            for i, n in enumerate(names)])
    assert _can_overlap_batch(batch('news_search'))
    assert _can_overlap_batch(batch('list_materials'))
    assert _can_overlap_batch(batch('generate_news', 'generate_news'))
    for name in ('create_image', 'save_draft', 'review_draft', 'generate_digest', 'request_user_input'):
        assert not _can_overlap_batch(batch('news_search', name))
    assert not _can_overlap_batch(batch())


def test_defer_digest():
    from backend.dialogue_worker import _defer_digest
    from langchain_core.messages import AIMessage
    args = dict(column='ai_digest_v2', instructions='按厂商排序')
    msg = AIMessage(content='', tool_calls=[dict(name='generate_digest', args=args, id='a'),
                                           dict(name='news_search', args={'query': ''}, id='b')])
    search, kept = _defer_digest(msg)
    assert kept == args and search.tool_calls == [msg.tool_calls[1]]
    assert len(msg.tool_calls) == 2
    msg.tool_calls[1]['args']['query'] = '指定主题'
    assert _defer_digest(msg) == (msg, None)


def test_duration_grounding():
    from src.workflow.create_post import _daily_news_numeric_claims as claims
    assert claims('一小时') == claims('left an hour early') == {('1', '小时', 'exact')}
    for other in ('at least an hour early', 'about an hour early', 'an hour and a half late',
                  'an hourglass', 'a day ago'):
        assert not claims('一小时') & claims(other)


def test_financing_is_an_event_not_a_company():
    from backend.dialogue_batch import same_news_story_items
    shot = NewsItem(title='「玮航科技」完成超亿元B轮融资，百米高度持续喷水量超30L/s', url='https://a.example/')
    unrelated = NewsItem(title='原料商「纽邦生物」获近2亿元C+轮融资', url='https://b.example/')
    other = NewsItem(title='玮航科技获新一轮融资，将用于产品研发', url='https://c.example/')
    assert not same_news_story_items(shot, unrelated)
    assert same_news_story_items(shot, other)


def test_expedited_original_freshness():
    from datetime import date
    day = date(2026, 12, 16)
    dated = domain._old_event_lead
    repost = '当地时间12月12日，发言人转发消息。12月11日，报道披露合作暂停。'
    assert dated(repost, day)
    assert dated(repost + '下一次听证会定在12月28日。', day)
    assert not dated(repost + '12月16日，当局确认听证会定在12月28日。', day)
    assert dated(repost + '就在一个月前，这家公司刚刚完成融资。', day)
    assert not dated(repost + '刚刚，双方宣布解除限制。', day)
    assert dated(repost + '时至今日，这仍是争论焦点。', day)
    assert dated('资本市场回顾。' * 29 + '12 月 11 日，双方暂停合作。今天未必适合继续合作。', day)
    assert dated('去年12月16日，公司决定暂停合作。', day)
    assert dated('2025 年 12 月 16 日，公司决定暂停合作。', day)
    assert dated(repost + '上月16日，公司确认暂停。', day)
    assert not dated(repost + '关于该项目，公司今天上午正式宣布重启。', day)
    assert not dated(repost + '12 月 16 日，双方宣布继续合作。', day)
    assert not dated(repost + '12 月 15 日，双方公布新安排。', day)
    assert dated('2025年12月16日，双方宣布暂停合作。', day)
    assert not dated(repost + '12月16日，双方确认已经恢复。', day)
    assert not dated(repost + '昨日，双方确认已经恢复。', day)
    assert not dated(repost + '16日，双方确认已经恢复。', day)
    assert not dated('12月31日，发布新规。', date(2027, 1, 1))
    assert not dated('合作双方将在12月20日举行听证会。', day)
    assert not dated('12月30日，新规发布。', date(2026, 12, 16))
    assert not dated('公司成立于2009年，现已暂停合作。', day)


def test_decision_update_due():
    from datetime import datetime
    from backend.dialogue_batch import BEIJING
    now = datetime(2026, 12, 17, 13, 30, tzinfo=BEIJING)
    due = domain._decision_update_due
    notice = '议会定于17日13时开始投票，作出裁决。'
    assert due(notice, now)
    assert due('法院将于北京时间12月17日13:30宣判。', now)
    assert not due(notice, now.replace(hour=12))
    assert not due('议会定于今日13时31分开始表决。', now)
    assert not due('议会定于18日13时投票。', now)
    assert not due('当地时间，' + notice, now)
    assert not due('议会定于当地时间17日13时表决。', now)
    assert not due('法院定于17日11时发布工作报告。', now)
    assert not due(notice + '会议已宣布延期。', now)
    assert not due(notice + '表决结果显示议案通过。', now)
    assert not due(notice + '现场已经开始投票。', now)


def test_standard_news_sources(monkeypatch):
    from datetime import datetime
    from backend import edition_sources as feeds
    from backend.dialogue_batch import BEIJING
    from src.news.history import normalize_news_url_key
    now = datetime(2026, 12, 16, 10, tzinfo=BEIJING)
    rows = [dict(title='标题' + str(i), date='2026-12-16', category='gj', source='中国新闻网',
                 url='https://www.chinanews.com.cn/gj/test' + str(i)) for i in range(6)]
    rows[0]['date'] = '2026-12-15'
    rows[1]['title'] = '新闻汇总'
    rows[3]['title'] = rows[2]['title']
    for i, title in enumerate(['新华时评：怎样看待新的变化', '环保技术的前景丨ToB产业观察']):
        rows.append({**rows[2], 'title': title, 'url': f'https://www.news.cn/news/{i}'})
    monkeypatch.setattr(feeds, 'news_feed', lambda now: rows)
    monkeypatch.setattr(feeds, 'article', lambda r: '短摘要' if r is rows[4] else
                        ''.join('今日该地区交通运输部门正式开通跨区域公共交通线路%d。' % i for i in range(35)))
    monkeypatch.setattr('src.workflow.create_post._source_lookup_enabled', lambda: True)
    used = {normalize_news_url_key(rows[5]['url'])}
    hits = domain._quick_news_sources(now, used, 10, lambda *a: None)
    assert list(hits) == [rows[2]['url']]
    assert hits[rows[2]['url']][1]['source_lookup']['chars'] >= 600


def test_managed_prefetch_treats_short_inline_text_as_a_teaser(monkeypatch):
    from datetime import datetime
    from backend import edition_sources as feeds
    from backend.dialogue_batch import BEIJING
    from bs4 import BeautifulSoup
    now = datetime(2026, 12, 16, 10, tzinfo=BEIJING)
    url = "https://www.ithome.com/0/verified.htm"
    row = dict(title='市交通局公布公交线路调整方案', source='IT之家', date='2026-12-16',
               url=url, evidence='这只是摘要。' * 40)
    monkeypatch.setattr(feeds, 'news_feed', lambda now: [row])
    monkeypatch.setattr('src.workflow.create_post._source_lookup_enabled', lambda: True)
    parts = ''.join('<p>今日交通运输部门正式开通跨区域公共交通线路%d。</p>' % i for i in range(35))
    monkeypatch.setattr(feeds, 'soup', lambda url: BeautifulSoup(f'<div id="paragraph">{parts}</div>', 'html.parser'))
    entry, lookup, _ = domain._quick_news_sources(now, set(), 10, lambda *a: None)[url]
    assert '摘要' not in entry.content and len(entry.content) >= 600
    assert lookup['source_lookup']['method'] == 'publisher_article'
    monkeypatch.setattr(feeds, 'soup', lambda url: BeautifulSoup('', 'html.parser'))
    assert domain._quick_news_sources(now, set(), 10, lambda *a: None) == {}


def material(action, identity, *, cid=None, date='2026-11-17T01:00:00Z', url=None):
    folder = Path(action.context['session_directory']) / 'materials'
    folder.mkdir(parents=True, exist_ok=True)
    payload = {'material_id': identity, 'conversation_id': cid or action.cid, 'namespace': action.caps.namespace,
        'days': 2, 'item': asdict(NewsItem(title=identity, url=url or 'https://fixture.invalid/' + identity,
            source='Offline fixture', seendate=date, description='Retained evidence summary.', content='Full verified fixture material.'))}
    (folder / (identity + '.json')).write_text(json.dumps(payload), encoding='utf-8')


def test_runtime_registry_survives_child_workdir(tmp_path, monkeypatch):
    import os
    from backend.settings import configure_runtime

    root = tmp_path / 'runtime'
    credentials = root / 'data/knowledge/postgresql-local/connection.json'
    credentials.parent.mkdir(parents=True)
    credentials.touch()
    registry = root / 'config/news_sources.json'
    monkeypatch.setattr(os, 'environ', os.environ.copy())
    monkeypatch.setenv('REDBOOK_RUNTIME_ROOT', str(root))
    monkeypatch.delenv('NEWS_SOURCE_REGISTRY', raising=False)
    configure_runtime()
    bundled = Path(os.environ['NEWS_SOURCE_REGISTRY'])
    assert bundled.is_absolute() and bundled.is_file()
    registry.parent.mkdir()
    registry.touch()
    monkeypatch.delenv('NEWS_SOURCE_REGISTRY')
    configure_runtime()
    assert Path(os.environ['NEWS_SOURCE_REGISTRY']) == registry
    monkeypatch.setenv('NEWS_SOURCE_REGISTRY', 'custom')
    configure_runtime()
    assert os.environ['NEWS_SOURCE_REGISTRY'] == 'custom'


def test_compaction_restores_only_untried_materials_from_current_execution():
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage
    from backend.dialogue_worker import DialogueCompaction

    rows = [dict(material_id=f'{i:032x}', title=f'Event {i}', url='private') for i in range(12)]
    goal = dict(objective='完全托管：生成10条每日新闻', delivery={'targets': {'daily_news': 10}},
                slots={'1': {'column': 'daily_news'}})
    search = dict(execution_id='run', tool='news_search', status='succeeded', result={'materials': rows})
    actions = [dict(execution_id='run', tool='generate_news', arguments={'material_id': rows[i]['material_id']},
                    status=status) for i, status in enumerate(['succeeded', 'failed'])]
    actions += [dict(search, execution_id='old', result={'materials': [rows[-1]]}), search]
    host = SimpleNamespace(active=lambda: {'goal': goal}, store=SimpleNamespace(actions=lambda cid: actions),
                           execution_id='run', cid='test', emit=lambda *args, **kwargs: None)
    model = SimpleNamespace(invoke=lambda _: AIMessage(content='summary'))
    worker = SimpleNamespace(host=host, model=model, summary_prompt='{messages}')
    result = DialogueCompaction._create_summary(worker, [])
    assert all((row['material_id'] in result) == (2 <= i < 10) for i, row in enumerate(rows))
    assert 'private' not in result
    goal['slots']['1']['post_id'] = 'filled'
    assert DialogueCompaction._create_summary(worker, []) == 'summary'


def test_managed_image_overlaps_only_independent_review_and_writing():
    from langchain.agents.middleware.types import ModelResponse
    from langchain_core.messages import AIMessage
    from backend.dialogue_worker import _overlap_managed_image

    goal = dict(id='g', state='active', objective='完全托管：生成新闻', authorized={'generate': True},
                slots={pid: dict(column='daily_news', post_id=pid) for pid in ['a', 'b']})
    steps = [dict(branch=pid, tool='create_image') for pid in goal['slots']]
    calls = [dict(id='1', name='generate_news', args={'material_id': 'm', 'column': 'daily_news'}),
             dict(id='2', name='review_draft', args={'post_id': 'a'})]
    response = ModelResponse(result=[AIMessage(content='', tool_calls=calls)])
    expanded = _overlap_managed_image(response, goal, steps)
    assert expanded.result[0].tool_calls[-1]['args'] == {'post_id': 'b'}
    assert len(response.result[0].tool_calls) == 2
    assert _overlap_managed_image(response, goal, steps[:1]) is response
    goal['objective'] += '，先写完再配图'
    assert _overlap_managed_image(response, goal, steps) is response


def test_managed_news_view_keeps_material_identity_and_ledger():
    from backend.dialogue_worker import _model_tool_payload

    row = dict(material_id='alpha', date='2026-12-12', title='A real title', source='Fixture',
               has_content=True, url='https://fixture.invalid/' + 'x'*250, description_excerpt='original')
    result = dict(ok=True, materials=[row], query_gap=True, next_offset=1, collection={'archive': 1})
    for tool in ('news_search', 'list_materials'):
        view = _model_tool_payload(tool, result, compact_news=True)
        assert view['query_gap'] and view['next_offset'] == 1
        assert view['materials'][0]['material_id'] == 'alpha'
        assert view['materials'][0]['date'] == row['date'] and view['materials'][0]['source'] == row['source']
        assert len(json.dumps(view)) < len(json.dumps(result))
        assert _model_tool_payload(tool, result)['materials'][0]['url'] == row['url']
        assert result['materials'][0]['description_excerpt'] == 'original'

    raw = {'title': 'source', 'seendate': '2026-12-12', 'content': 'evidence' * 500}
    output = {'ok': True, 'post': {'body': 'draft', 'platform': {'news': {'picked': raw}}}}
    view = _model_tool_payload('generate_news', output, compact_news=True)['post']
    assert 'content' not in view['source_excerpt'] and view['body'] == 'draft'
    assert view['source_excerpt']['seendate'] == raw['seendate']
    assert _model_tool_payload('inspect_draft', output, compact_news=True)['post']['source_excerpt']['content'] == raw['content']

    slot = {'state': 'empty', 'history': [], 'post_id': None, 'generation_attempts': 0}
    draft = {'local_ready': False, 'saved_platform_draft': False, 'current_draft_receipt': False,
             'revision_fingerprint': 'rev', 'quality_failed': True, 'quality_errors': ['missing source']}
    result = {'slots': {'news:01': slot}, 'drafts': [dict(draft, is_duplicate=False, topic_blob='text')]}
    view = _model_tool_payload('inspect_delivery', result, compact_news=True)
    assert view['slots']['news:01'] == {'state': 'empty', 'generation_attempts': 0}
    assert view['drafts'] == [draft]
    assert 'history' in slot and 'is_duplicate' in result['drafts'][0]


def test_refill_excludes_attempted_urls_even_when_ids_change(action, monkeypatch):
    from src.news import daily_news, history
    items = [NewsItem(title=f'Event {i}', url=f'https://www.bbc.com/{i}', source='bbc', provider='wm_bbc',
                      seendate='2026-11-17T02:00:00Z') for i in range(2)]
    monkeypatch.setattr(daily_news, 'fetch_daily_news_candidates', lambda *a, **k: (items, {}))
    monkeypatch.setattr(history, 'collect_used_news_url_keys', lambda: set())
    args = {'query': 'Event', 'days': 2}
    assert action.execute('news_search', args)['count'] == 2
    action.context.update(tried_news_urls=[history.normalize_news_url_key(items[0].url)])
    for tool in ('news_search', 'list_materials'):
        rows = action.execute(tool, {'query': 'Event'})['materials']
        assert [row['url'] for row in rows] == [items[1].url]


def test_managed_search_reads_originals_once_and_retains_other_sources(action, monkeypatch):
    from src.news import daily_news, history
    from src.workflow import create_post
    from backend.dialogue_worker import _model_tool_payload

    item = NewsItem(title='Event report', url='https://www.bbc.com/report', provider='wm_bbc_world',
                    seendate='2026-11-17T02:00:00Z', source='bbc', description='Feed summary. ' * 20)
    items = [replace(item, title='Event elsewhere', url='https://external.invalid/article', provider='custom'),
             replace(item, title='Event coverage', url='https://www.bbc.com.fake.invalid/article'),
             replace(item, title='Event bulletin', url='https://www.bbc.com/brief'), item]
    reads = []

    def fetch(url, **kwargs):
        assert not kwargs['follow_redirects']
        reads.append(url)
        if url.endswith('brief'):
            raise OSError('publisher unavailable')
        return ' '.join('Independent sentence number %d with full article context.' % i for i in range(20))

    action.context.update(managed_news=True, news_remaining=1)
    items.append(replace(item, title='Event standby', url='https://www.dw.com/not-prefetched'))
    monkeypatch.setattr(create_post, '_fetch_original_news_excerpt', fetch)
    monkeypatch.setattr(daily_news, 'fetch_daily_news_candidates', lambda *a, **k: (items, {}))
    monkeypatch.setattr(history, 'collect_used_news_url_keys', lambda **k: set())
    args = {'query': 'Event', 'days': 2, 'limit': 10}
    result = action.execute('news_search', args)
    assert result['ok'] and result['count'] == len(items)
    assert sorted(reads) == ['https://www.bbc.com/brief', item.url]
    first = result['materials'][0]
    assert first['url'] == item.url and first['original_chars'] > 600
    view = _model_tool_payload('news_search', result, compact_news=True)
    assert view['materials'][0]['original_chars'] == first['original_chars']
    assert 'Independent sentence' not in json.dumps(view)
    saved = json.loads((Path(action.context['session_directory']) / 'materials' /
                        (first['material_id'] + '.json')).read_text('utf-8'))
    assert domain._article_chars(saved, item, action.context) == first['original_chars']
    assert not domain._article_chars(saved, replace(item, url='https://different.invalid'), action.context)
    assert not domain._article_chars(dict(saved, fetched_at=0), item, action.context)
    for key in ('execution_id', 'namespace', 'conversation_id'):
        assert not domain._article_chars(saved, item, dict(action.context, **{key: 'other'}))
    assert sum(bool(row['original_chars']) for row in action.execute('list_materials', {})['materials']) == 1
    from src import config
    from src.storage import delivery_history
    from src.workflow import news_execution
    from types import SimpleNamespace
    import pytest

    def prepare(**kwargs):
        assert kwargs['prepared'][0].content == saved['original']['content']
        assert kwargs['prepared'][1] == saved['lookup']
        raise StopIteration

    monkeypatch.setattr(delivery_history, 'delivered_post_history', lambda **k: [])
    monkeypatch.setattr(config, 'load_llm_configs', lambda: [config.LLMConfig(provider='fake', model='fixture', api_key='offline')])
    monkeypatch.setattr(create_post, '_supervise_daily_news_candidates', lambda picks, **k: (picks, {}))
    monkeypatch.setattr(create_post, '_prepare_daily_news_candidate', prepare)
    monkeypatch.setattr(news_execution, 'build_stage_runtime', lambda *a, **k: SimpleNamespace(bind_queues=lambda _: None))
    with pytest.raises(StopIteration):
        domain._generate_news({'material_id': first['material_id'], 'column': 'daily_news'}, action.context, action.env)
    assert len(reads) == 2
    action.context['news_remaining'] = 0
    assert action.execute('news_search', args)['ok'] and len(reads) == 2
    action.context['managed_news'] = False
    assert action.execute('news_search', args)['ok'] and len(reads) == 2


def test_managed_summary_preserves_only_current_failed_news_materials():
    from backend.dialogue_worker import AgentRuntime

    runtime = AgentRuntime(None, 'test', 'run', env={})
    goal = dict(objective='完全托管：写两篇新闻', delivery={'targets': {'daily_news': 2}},
                slots={'1': {'column': 'daily_news', 'state': 'pending'}})
    failure = dict(execution_id='run', status='failed', error_code='MATERIAL_GENERATION_FAILED',
                   arguments={'material_id': 'a', 'column': 'daily_news'})
    actions = [failure, failure, dict(failure, execution_id='old', arguments=dict(failure['arguments'], material_id='b'))]
    assert runtime.actionable_summary(goal, {}, actions)['failed_material_ids'] == ['a']
    goal['objective'] = '写两篇新闻'
    assert 'failed_material_ids' not in runtime.actionable_summary(goal, {}, actions)


def test_parallel_selection_resolves_by_message_order_and_conversation(tmp_path):
    from backend.dialogue_worker import _same_turn_duplicate

    folder = tmp_path / 'chat' / 'materials'
    folder.mkdir(parents=True)
    calls = []
    for key, owner, title in [('a', 'chat', '铁路开通'), ('b', 'chat', '铁路开通'),
                              ('c', 'chat', '冰川研究'), ('d', 'other', '铁路开通')]:
        mid = key * 32
        item = dict(title=title, url='https://fixture.invalid/' + key, source='Test')
        (folder / (mid + '.json')).write_text(json.dumps(dict(conversation_id=owner, namespace='scope', item=item)))
        calls.append(dict(id=key, name='generate_news', args=dict(material_id=mid, column='daily_news')))
    assert [_same_turn_duplicate(calls, k, tmp_path, 'chat', 'scope') for k in 'abcd'] == [False, True, False, False]


def test_list_materials_reuses_owned_fresh_cache_without_network(action, monkeypatch):
    material(action, 'fresh')
    material(action, 'duplicate', url='https://fixture.invalid/fresh?spm=tracking')
    material(action, 'foreign', cid='another-conversation')
    material(action, 'stale', date='2025-05-29T01:00:00Z')
    monkeypatch.setattr(domain, '_news_search', lambda *args: (_ for _ in ()).throw(AssertionError('No new source collection allowed')))
    result = action.execute('list_materials', {})
    assert result['ok'] is True and result['network_collection'] is False
    assert result['total'] == result['count'] == 1
    assert result['skipped_records'] == 3
    assert result['materials'][0]['material_id'] in {'fresh', 'duplicate'}
    assert result['materials'][0]['description_excerpt'] == 'Retained evidence summary.'
    assert result['materials'][0]['has_content'] is True


def test_material_paging_preserves_ids_and_excludes_published_urls(action, monkeypatch):
    from src.news import history
    for index in range(4):
        material(action, 'source' + str(index))
    monkeypatch.setattr(history, 'collect_used_news_url_keys', lambda: {'https://fixture.invalid/source3'})
    first = action.execute('list_materials', {'limit': 2})
    second = action.execute('list_materials', {'limit': 2, 'offset': first['next_offset']})
    assert first['total'] == 3 and first['next_offset'] == 2
    assert second['count'] == 1 and second['next_offset'] is None
    assert {row['material_id'] for row in first['materials'] + second['materials']} == {'source0', 'source1', 'source2'}


def test_empty_material_cache_reports_gap_without_new_collection(action):
    result = action.execute('list_materials', {})
    assert result['ok'] is True and result['gap'] is True
    assert result['materials'] == [] and result['total'] == 0


def test_topic_search_uses_existing_qualified_fallback_and_ranks_visible_evidence(action, monkeypatch):
    from src.news import daily_news, history
    unrelated = NewsItem(title='Museum opens', url='https://fixture.invalid/museum', source='quantum provider',
                         seendate='2026-11-17T01:00:00Z')
    matched = NewsItem(title='Quantum chip announced', url='https://fixture.invalid/chip', source='Fixture lab',
                       seendate='2026-11-17T01:00:00Z', description='Verified quantum device announcement.')
    observed = {}
    def fetch(query, **kwargs):
        observed.update(kwargs)
        check = kwargs['qualified_count_callback']
        assert check([unrelated]) == 0  # Provider label alone is not a topic match.
        assert check([replace(matched, seendate='2025-05-29T01:00:00Z')]) == 0
        assert check([unrelated, matched]) == 1
        return [unrelated, matched], {'provider_attempts': ['category_fixture', 'topic_fixture']}
    monkeypatch.setattr(daily_news, 'fetch_daily_news_candidates', fetch)
    monkeypatch.setattr(history, 'collect_used_news_url_keys', lambda: set())
    result = action.execute('news_search', {'query': 'quantum', 'limit': 2, 'days': 2})
    assert result['ok'] is True and observed['minimum_qualified_records'] == 1
    assert observed['max_records'] == 60 and observed['expand_query_variants'] is False
    assert result['count'] == 2 and result['query_match_count'] == 1 and result['query_gap'] is False
    assert result['materials'][0]['url'] == matched.url
    assert result['materials'][1]['relevance_score'] == 0
    assert result['collection']['provider_attempts'] == ['category_fixture', 'topic_fixture']


def test_unmatched_search_reports_topic_gap_without_erasing_retained_material(action, monkeypatch):
    from src.news import daily_news, history
    monkeypatch.setattr(daily_news, 'fetch_daily_news_candidates', lambda *args, **kwargs: ([
        NewsItem(title='Museum opens', url='https://fixture.invalid/museum', source='Fixture feed',
                 seendate='2026-11-17T01:00:00Z')], {'collection_stop_reason': 'provider_plan_exhausted'}))
    monkeypatch.setattr(history, 'collect_used_news_url_keys', lambda: set())
    result = action.execute('news_search', {'query': 'quantum', 'days': 2})
    assert result['ok'] is True and result['query_gap'] is True and result['query_match_count'] == 0
    assert result['count'] == 1 and result['gap'] is False
    assert action.execute('list_materials', {})['total'] == 1


def test_batch_search_prefers_multiple_domains_without_requiring_them(action, monkeypatch):
    from src.news import daily_news, history
    items = [NewsItem(title=f'Event {index}', url=f'https://{host}/{index}', source=host,
                      seendate='2026-11-17T01:00:00Z')
             for host, size in [('first.invalid', 12), ('second.invalid', 3), ('third.invalid', 3)]
             for index in range(size)]

    def fetch(query, **kwargs):
        assert kwargs['exhaustive_sources'] is True
        return items, {}

    monkeypatch.setattr(daily_news, 'fetch_daily_news_candidates', fetch)
    monkeypatch.setattr(history, 'collect_used_news_url_keys', lambda: set())
    result = action.execute('news_search', {'query': 'Event', 'limit': 10, 'days': 2})
    assert result['count'] == 10 and len({row['source'] for row in result['materials']}) == 3
    items[12:] = []
    assert action.execute('news_search', {'query': 'Event', 'limit': 10, 'days': 2})['count'] == 10


def test_batch_search_uses_registry_unless_explicitly_disabled(action, monkeypatch):
    from src.news import daily_news, history
    registry = action.root / 'config' / 'news_sources.json'
    registry.parent.mkdir()
    registry.write_text('{"sources":[]}', encoding='utf-8')
    monkeypatch.delenv('NEWS_SOURCE_REGISTRY', raising=False)
    monkeypatch.delenv('UNIFIED_NEWS_SOURCES', raising=False)
    gateway, original = [
        NewsItem(title='Event ' + host, url=f'https://{host}/one', source='publisher',
                 seendate='2026-11-17T01:00:00Z')
        for host in ('news.google.com', 'publisher.invalid')
    ]
    flags = []

    def fetch(query, **kwargs):
        flags.append(kwargs['_unified_sources'])
        return [gateway, original], {'source_snapshot': {'items': []}, 'source_snapshot_id': 'fixture'}

    monkeypatch.setattr(daily_news, 'fetch_daily_news_candidates', fetch)
    monkeypatch.setattr(history, 'collect_used_news_url_keys', lambda: set())
    args = {'query': 'Event', 'limit': 10, 'days': 2}
    result = action.execute('news_search', args)
    assert result['materials'][0]['url'] == original.url
    assert result['collection'] == {'source_snapshot_id': 'fixture'}
    action.env['UNIFIED_NEWS_SOURCES'] = '0'
    assert action.execute('news_search', args)['ok']
    assert flags == [True, None]


def test_local_luna_capacity_requires_single_managed_subscription():
    from src.workflow.model_queues import ModelWorkQueues

    writer = dict(adapter="ccswitch_responses", namespace="agent", role="writer", upstream_model_id="gpt-6-luna",
                  network="local", billing="subscription", auth_mode="none")
    for changes in ({}, {"namespace": "workflow"}, {"role": "agent"}, {"fallbacks": ["other"]},
                    {"billing": "paid"}, {"adapter": "other"}, {"network": "remote"}, {"credential_ref": "secret"}):
        with ModelWorkQueues(llm_workers=1, managed_writer={**writer, **changes}) as queues:
            assert queues.text_capacity == (2 if changes else 3)
            assert queues.llm_workers == 1 and queues.image_workers == 2
