"""Retained source materials remain usable after context compaction, offline."""
from dataclasses import asdict, replace
import json
from pathlib import Path

from backend import dialogue_tool_worker as domain
from src.news.daily_news import NewsItem
from test_conversational_agent_cancellation import no_external_work
from test_conversational_agent_store import dialogue_store
from test_conversational_agent_domain_execute import action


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
    monkeypatch.setattr(history, 'collect_used_news_url_keys', lambda: set())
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

    monkeypatch.setattr(delivery_history, 'delivered_post_history', lambda: [])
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
