from datetime import datetime
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

from PIL import Image, ImageColor
import pytest

from backend import edition_cards as cards
from backend import editions as ed
from backend.dialogue_batch import BEIJING, daily_request, draft_inventory
from backend.dialogue_goal import delivery_goal
from backend.dialogue_tool_worker import _invoke
from backend.dialogue_tools import resource_id
from backend.evidence import source_evidence
from src.storage.files import load_post

NOW = datetime(2026, 12, 14, 12, tzinfo=BEIJING)
DAY = NOW.date().isoformat()


def test_v2_keyword_is_one_issue_not_ten_posts():
    text = '完全托管：生成今日每日新闻v2和每日AI讯息V２，各一份，仅保留本地，不上传。'
    delivery = daily_request(text)
    assert delivery == {'targets': {ed.NEWS: 1, ed.AI: 1}, 'save': False}
    assert delivery_goal(delivery, text, 'message')['target'] == 2
    assert daily_request('生成每日新闻v2，含10条新闻')['targets'] == {ed.NEWS: 1}
    assert daily_request('生成1份AI资讯 v2，不要生成每日新闻v2')['targets'] == {ed.AI: 1}
    assert daily_request('生成10条每日新闻和1篇每日AI讯息')['targets'] == {'daily_news': 10, 'ai_digest': 1}
    assert not daily_request('如何生成每日AI讯息v2？')


@pytest.mark.parametrize('col', [ed.NEWS, ed.AI])
def test_v2_managed(col):
    from backend.dialogue_slots import scope_reason, replacement_available
    slot = dict(column=col, replacements_used=5)
    goal = dict(objective='完全托管：生成两份合集', delivery=dict(targets={col: 1}),
                slots={'slot': slot}, generation_attempts={col: 100})
    args = goal, 'generate_digest', 'generate_digest:' + col
    assert scope_reason(*args) == ''
    assert replacement_available(goal, slot)
    slot['active_action_id'] = 'pending'
    assert scope_reason(*args) == 'ACTIVE_ACTION_PENDING'
    slot.update(active_action_id=None, post_id='done', state='confirmed')
    assert scope_reason(*args) == 'TARGET_ALREADY_DELIVERED'
    goal['objective'] = '普通任务'
    assert scope_reason(*args) == 'ATTEMPT_BUDGET_EXHAUSTED'
    assert not replacement_available(goal, slot)


def test_v2_duplicates(tmp_path):
    from src.storage.delivery_history import delivered_post_history
    from src.storage.files import save_post
    from src.workflow.quality_gate import _same_event
    def issue(names, ids):
        meta = dict(column=ed.AI, releases=[dict(name=n) for n in names], papers=[dict(id=i) for i in ids])
        return ed.Post(title='Reset快报与AI新刊', body='相同的模板', platform={'edition_v2': meta})
    old = issue('ABC', '123')
    assert not _same_event(old, issue('DEF', '234'))
    assert _same_event(old, issue('CBA', '456'))
    assert _same_event(old, issue('ABD', '124'))
    old.uploaded = True
    save_post(old, base=tmp_path)
    for _ in range(2):
        stored, = delivered_post_history(tmp_path)
        assert not _same_event(stored, issue('DEF', '234'))
        assert _same_event(stored, issue('CBA', '456'))


def test_v2_review(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    data, paths, _ = material(ed.NEWS)
    stories = data['stories']
    articles = [dict(url=s['url'], source=s['source'], evidence=s['detail']) for s in stories]
    monkeypatch.setattr(ed, '_choose_articles', lambda *args: articles)
    monkeypatch.setattr(ed, '_news_copy', lambda *args: stories)
    monkeypatch.setattr(ed, '_illustrate', lambda *args: paths[0])
    writer = Mock(side_effect=[dict(issues=[], comment='太短'), dict(comment=stories[0]['comment'])])
    monkeypatch.setattr(ed, '_writer', writer)
    ed.prepare_news(NOW, [], '', tmp_path, Mock())
    assert writer.call_count == 2
    assert DAY in writer.call_args_list[0].args[1]
    assert writer.call_args_list[0].args[2][0]['date'] == DAY
    writer.side_effect = [dict(issues=['事实错误'])]
    with pytest.raises(ValueError, match='事实错误'):
        ed.prepare_news(NOW, [], '', tmp_path, Mock())


def test_v2_titles():
    day = NOW.replace(day=15).date()
    assert ed._edition_title(ed.NEWS, {}, day) == '12月15日｜要闻速览'
    release = dict(name='DeepSeek-V4.1-Flash-1214', vendor='DeepSeek')
    data = dict(releases=[release])
    assert ed._edition_title(ed.AI, data, day) == 'AI快报1215｜DeepSeek4.1'
    assert release['name'] == 'DeepSeek-V4.1-Flash-1214'
    release['name'] = 'Hy ASR 3.0'
    assert ed._edition_title(ed.AI, data, day.replace(month=1, day=5)) == 'AI快报0105｜Hy ASR 3.0'
    release.update(name='Nemotron 3.5 Decision', vendor='NVIDIA')
    assert ed._edition_title(ed.AI, data, day) == 'AI快报1215｜Nemotron3.5'
    release.update(name='Gemini Titanium', vendor='Google')
    assert ed._edition_title(ed.AI, data, day) == 'AI快报1215｜Gemini新模型'
    release.update(name='Kimi K3.2 Flash', vendor='Moonshot AI')
    assert ed._edition_title(ed.AI, data, day) == 'AI快报1215｜K3.2 Flash'
    assert release['name'] == 'Kimi K3.2 Flash'


def test_units_and_scope_do_not_match_bare_digits():
    assert ed._unsupported_numbers('营救12人', '12月发布')
    assert ed._unsupported_numbers('公司与其他14家机构', '公司等14家机构')
    assert not ed._unsupported_numbers('公司等14家机构', '公司等14家机构')
    assert not ed._unsupported_numbers('12月14日覆盖171个地区', '12 月 14 日覆盖 171 个地区')
    assert not ed._unsupported_numbers('目标是2030年', 'target by 2030')
    assert ed._unsupported_numbers('2030年', '2030 customers')


def material(col):
    img = Path('original.png')
    Image.new('RGB', (930, 410), '#dcebe1').save(img)
    digest = sha256(img.read_bytes()).hexdigest()
    if col == ed.NEWS:
        stories = [dict(title=f'第{i}项新规落地', detail='公开报道说明了执行日期与适用条件。' * 8,
                        source='新闻', url=f'https://example.org/news/{i}', event=f'event{i}',
                        major=i == 0, date=DAY, illustration=dict(provider='test', sha256=digest)) for i in range(10)]
        stories[0]['comment'] = '落实政策的关键在于公开办理条件和时限，方便群众查询。' * 2
        paths = []
        for i, story in enumerate(stories):
            path = Path(f'illustration-{i}.png')
            Image.new('RGB', (930, 410), (22, 90, i)).save(path)
            story['illustration']['sha256'] = sha256(path.read_bytes()).hexdigest()
            paths.append(path)
        return dict(stories=stories), paths, ed.news_body(NOW, stories)
    papers = [dict(title=f'Paper {i}: Training Large Language Models', id=f'2612.0000{i}', date=DAY, text='研究方法简介',
                   url=f'https://arxiv.org/abs/2612.0000{i}') for i in range(3)]
    papers[0].update(flow='架构流程', innovation='方法创新', value='应用举例',
                     figure=dict(number='1', url='https://arxiv.org/html/2612.00000v1/x.png', sha256=digest))
    data = dict(brands=[dict(name=k, icon=v[0], text='无')
                        for k, v in ed.sources.BRANDS.items()], offers=[], notice='无',
                cutoff=DAY + ' 12:00', papers=papers,
                releases=[dict(name=f'模型{i}', vendor='研究所', date=DAY, text='模型能力介绍',
                               url=f'https://example.org/m/{i}') for i in range(3)])
    return data, [img], ed.ai_body(data)


def _announcement(**changes):
    from src.ai_digest.models import AIUpdateItem
    defaults = dict(title='Introducing GPT-5.1', vendor='OpenAI', published_at=NOW.isoformat(),
                    url='https://openai.com/index/gpt-5-1/',
                    summary='This new model is now available for reasoning, text generation and tool use.')
    return AIUpdateItem(**{**defaults, **changes})


def test_model_backup_rejects_unverified_relistings_and_wrong_dates():
    original = _announcement()
    bad = [
        _announcement(url='https://openai.com.not-the-vendor.org/index/launch'),
        _announcement(url='https://[broken'),
        _announcement(url='https://proxy.example@openai.com/news'),
        _announcement(url='https://openai.com:not-a-port/news'),
        _announcement(title='Introducing Gemini 3.1', vendor='Google', url='https://www.google.com/url?q=ad'),
        _announcement(vendor='Google', url='https://blog.google/news'),
        _announcement(title='Introducing GPT-5.1 SDK'),
        _announcement(title='GPT-5.1 now offered by another platform'),
        _announcement(source_type='search'),
        _announcement(title='Introducing GPT-5.1', published_at='2026-12-14T05:00:00Z'),
        _announcement(published_at='2026-12-12T15:59:00Z'),
        _announcement(raw_excerpt='2026年12月10日发布模型。'),
        _announcement(summary=''),
    ]
    assert ed.sources.supplement_releases(NOW, [], bad, set()) == []
    assert ed.sources.supplement_releases(NOW, [], [original], {'gpt5.1'}) == []
    rows = ed.sources.supplement_releases(NOW, [], [
        *bad, original, _announcement(title='Introducing GPT 5.1', url='https://openai.com/again'),
        _announcement(title='Introducing GPT-5.2', url=original.url + '#other')], set())
    assert [r['name'] for r in rows] == ['GPT-5.1']
    google = _announcement(title='Introducing Gemini 3.1', vendor='Google', url='https://blog.google/launch')
    assert ed.sources.supplement_releases(NOW, [], [google], set())[0]['name'] == 'Gemini 3.1'


def test_model_backup_uses_vendor_scoped_versions_and_launch_evidence():
    source = _announcement(title='Meet Kimi K3.2 Flash, our new model', vendor='Moonshot AI',
                           url='https://www.kimi.ai/blog/announcement',
                           summary="Today, we're introducing Kimi K3.2 Flash, a new multimodal model for everyday work.")
    rejected = [source.model_copy(update=change) for change in (
        {'url': 'https://www.kimi.ai/share/announcement'}, {'url': 'https://user.www.kimi.ai/blog/new'},
        {'url': 'https://other@www.kimi.ai/blog/new'}, {'vendor': 'Google'},
        {'summary': 'Read our guide for the previously released Kimi K3.2 Flash model.'},
        {'summary': 'We are not introducing Kimi K3.2 Flash, despite recent reports to the contrary.'},
        {'summary': 'Today we are launching Kimi K3.2 Pro, a model for use on mobile devices.'},
    )]
    rejected.append(_announcement(title='Launching GPT-K3.2'))
    assert not ed.sources.supplement_releases(NOW, [], rejected, set())
    releases = ed.sources.supplement_releases(NOW, [], [source, _announcement(title='Launching GPT-5.1')], set())
    assert [r['name'] for r in releases] == ['Kimi K3.2 Flash', 'GPT-5.1']


def test_official_announcements_do_not_trigger_another_fetch(monkeypatch, tmp_path):
    monkeypatch.setattr(ed.sources, 'official_sources', lambda *args: ([], []))
    from src.wool import collect
    from httpx import ReadTimeout
    monkeypatch.chdir(tmp_path)
    sample, paths, _ = material(ed.AI)
    for row in sample['papers']:
        row['evidence'] = 'example'
    updates = [_announcement(),
               _announcement(title='DeepSeek-V4.1-Flash 正式发布', vendor='DeepSeek', url='https://api-docs.deepseek.com/news/launch'),
               _announcement(title='Qwen4 正式开源', vendor='Qwen', url='https://qwen.ai/blog/models')]
    benefits = Mock(return_value=([], {'source_meta': {'_fresh_items': updates}}))
    monkeypatch.setattr(collect, 'collect_daily_wool_offers', benefits)
    monkeypatch.setattr(ed.sources, 'delivered_ai_items', lambda: (set(), set()))
    monkeypatch.setattr(ed.sources, 'papers', lambda *args: (sample['papers'], paths[0].read_bytes()))
    monkeypatch.setattr(ed.sources, '_codex_reset', lambda now: None)
    monkeypatch.setattr(ed.sources, 'releases', Mock(side_effect=ReadTimeout('fixture')))
    expand = Mock(side_effect=lambda now, rows, exclude, progress: rows)
    monkeypatch.setattr(ed.sources, 'expand_releases', expand)
    summary = '通过知识蒸馏减少语音生成对计算资源的需求。'
    writer = Mock(return_value=dict(
        **{f'{kind}_{i}': summary for kind in ('models', 'papers') for i in range(3)},
        flow=summary * 5, innovation=summary * 4, value=summary * 4))
    monkeypatch.setattr(ed, '_writer', writer)
    progress = []
    data, _, _ = ed.prepare_ai(NOW, [], '', tmp_path, progress.append)
    assert [r['name'] for r in data['releases']] == ['GPT-5.1', 'DeepSeek-V4.1-Flash', 'Qwen4']
    assert any('索引连接失败' in msg for msg in progress)
    benefits.assert_called_once()
    expand.assert_not_called()
    updates.pop()
    with pytest.raises(ValueError, match='MODEL_RELEASE_GAP'):
        ed.prepare_ai(NOW, [], '', tmp_path, progress.append)
    expand.assert_called_once()
    writer.assert_called_once()


def test_paper_titles(tmp_path, monkeypatch):
    monkeypatch.setattr(ed.sources, 'official_sources', lambda *args: ([], []))
    monkeypatch.chdir(tmp_path)
    sample, paths, _ = material(ed.AI)
    titles = [
        'WaveRL: Reinforcement Learning for Expressive Speech Distillation in Large Audio Language Models',
        'Can We Linearize Transformers without Training? An Analysis of Random Feature Approximation for Attention Maps',
        'JoyAI-Retail-VL: E-Commerce Native Multimodal Foundation Models',
    ]
    for paper, title in zip(sample['papers'], titles):
        paper['title'] = title
    for item in sample['papers'] + sample['releases']:
        item['evidence'] = 'source'
    monkeypatch.setattr(ed.sources, 'delivered_ai_items', lambda: (set(), set()))
    monkeypatch.setattr(ed.sources, 'papers', lambda now, exclude: (sample['papers'], paths[0].read_bytes()))
    monkeypatch.setattr(ed.sources, 'releases', lambda now, exclude: sample['releases'])
    monkeypatch.setattr(ed.sources, 'offers', lambda now, release_pool: (sample['brands'], [], {}))
    monkeypatch.setattr(ed.sources, '_codex_reset', lambda now: None)
    summary = '通过知识蒸馏减少语音生成对计算资源的需求。'
    monkeypatch.setattr(ed, '_writer', Mock(return_value=dict(
        **{f'{kind}_{i}': summary for kind in ('models', 'papers') for i in range(3)},
        name='另拟简称', title='错误译名',
        focus='另拟标题', flow=summary * 5, innovation=summary * 4, value=summary * 4)))
    data, originals, body = ed.prepare_ai(NOW, [], '', tmp_path, lambda msg: None)
    assert len(body) <= 800 and all(body.count(t) == 1 for t in titles)
    from unittest.mock import patch
    with patch.object(cards.Page, 'text', autospec=True, side_effect=cards.Page.text) as draw:
        cards.render_edition(data, originals, DAY, tmp_path / 'rendered')
    labels = [call.args[1] for call in draw.call_args_list]
    assert all(labels.count(t) == 1 for t in titles) and summary in labels
    assert not any(text in body or text in labels for text in ('另拟简称', '错误译名', '另拟标题'))
    data['papers'][0]['title'] = ''
    with pytest.raises(ValueError, match='PAPER_TITLE_MISSING'):
        ed.ai_body(data)


@pytest.mark.parametrize('issue', ['valid', 'mixed', 'missing', 'invalid_patch'])
def test_ai_summary_repairs_only_unverified_fields(monkeypatch, issue):
    releases = [dict(name='Alpha 3.5', evidence='8 billion parameters', url='https://example.org/90'),
                dict(name='Beta', evidence='45B model, 90% accuracy')]
    papers = [dict(title='Study', evidence='Architecture', figure={'caption': '30 tasks'})]
    text = '通过减少重复计算降低处理长文档时的推理成本。'
    result = dict(models_1='使用45B参数的模型支持文档和图像检索。',
                  papers_0='实验涵盖30类任务，比较在不同任务间迁移的方法。',
                  models_0='开放8B参数的模型，可用于多轮对话与决策。',
                  flow=text * 2, innovation=text, value=text)
    repair = Mock(return_value={'models_0': text, 'models_1': text, 'value': text})
    monkeypatch.setattr(ed, '_writer', repair)
    if issue == 'missing':
        del result['models_0']
    if issue in ('mixed', 'invalid_patch'):
        result['models_0'] = '模型规模为45B，可用于多轮对话与决策。'
        result['value'] = '在工具调用任务中，作者称其准确率能达到30%。'
    if issue == 'invalid_patch':
        repair.return_value['models_0'] = '模型表现明显提升，分类任务的准确率达到90%。'
        with pytest.raises(ValueError, match='EDITION_COPY_INVALID: models_0'):
            ed._apply_ai_copy([], result, releases, papers, lambda _: None)
        assert repair.call_count == 1
        assert all('evidence' in r and 'text' not in r for r in releases + papers)
        return
    ed._apply_ai_copy([], result, releases, papers, lambda _: None)
    assert all('evidence' not in r for r in releases + papers)
    assert papers[0]['text'] == result['papers_0']
    assert releases[1]['text'] == result['models_1']
    if issue == 'valid':
        repair.assert_not_called()
        assert releases[0]['text'] == result['models_0']
    else:
        assert repair.call_count == 1 and releases[0]['text'] == text
        expected = {'models_0'} if issue == 'missing' else {'models_0', 'value'}
        assert set(repair.call_args.args[2]) == expected


def test_v2_palette():
    for color in (cards.INK, cards.PAPER, cards.BLUE, cards.GOLD, cards.MUTED, cards.RULE, cards.ORANGE, cards.NOTE):
        r, g, b = ImageColor.getrgb(color)
        assert g <= max(r, b), color


@pytest.mark.parametrize('col,cap,amount', [(ed.AI, 'ai', 4), (ed.NEWS, 'news', 10)])
def test_v2_tool_dispatch_save_and_integrity(tmp_path, monkeypatch, col, cap, amount):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ed, 'datetime', type('Clock', (datetime,), {'now': staticmethod(lambda tz: NOW)}))
    monkeypatch.setattr(ed, 'load_llm_configs', lambda: [Mock(model='test')])
    monkeypatch.setattr(ed, 'prepare_' + cap, lambda *args: material(col))
    args = {'column': col}
    context = dict(directory=str(tmp_path), current_date=DAY, action_id='job', namespace='test',
                   conversation_id='conv', thread_id='thread')
    assert resource_id('generate_digest', args) == f'builtin:{cap}.generate'
    dispatcher = Mock()
    result = _invoke('generate_digest', args, {}, context, None, dispatcher)
    dispatcher.check.assert_called_with(f'builtin:{cap}.search', 'preparation')
    pid, = result['post_ids']
    post = load_post(pid)
    assert not ed.edition_errors(post, NOW.date())
    assert len(post.assets) == amount
    assert len(source_evidence(post.platform)) == (10 if col == ed.NEWS else 6)
    row, = draft_inventory([pid], DAY)['drafts']
    assert row['column'] == col and row['local_ready'] and not row['saved_platform_draft']
    assert not post.uploaded
    with Image.open(post.assets[0].path) as cover:
        assert cover.size == (1200, 1600)
    for asset in post.assets:
        with Image.open(asset.path) as im:
            assert len(im.crop((0, 1480, 1200, 1600)).getcolors()) == 1
    if col == ed.AI:
        assert 'Reset 快报' in post.body and '其他平台：无' in post.body
        assert '刷新' not in post.body
    post.body += '变更'
    assert ed.edition_errors(post, NOW.date())
    post = load_post(pid)
    Path(post.assets[0].path).write_bytes(b'corrupt')
    assert ed.edition_errors(post, NOW.date())


@pytest.mark.parametrize('section', ['stories', 'releases', 'papers', 'brands'])
def test_missing_required_section_is_rejected_before_render(tmp_path, monkeypatch, section):
    monkeypatch.chdir(tmp_path)
    col = ed.NEWS if section == 'stories' else ed.AI
    data, paths, body = material(col)
    data[section].pop()
    with pytest.raises(ValueError, match='INCOMPLETE'):
        ed.build_edition(col, data, paths, body, NOW, 0, 'model')


def test_no_fake_figure_or_duplicate_newspaper(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data, paths, body = material(ed.AI)
    data['papers'][0]['figure']['sha256'] = 'wrong'
    with pytest.raises(ValueError, match='ORIGINAL_MISMATCH'):
        ed.build_edition(ed.AI, data, paths, body, NOW, 0, 'model')
    data, paths, body = material(ed.NEWS)
    data['stories'][1]['event'] = data['stories'][0]['event']
    with pytest.raises(ValueError, match='INCOMPLETE'):
        ed.build_edition(ed.NEWS, data, paths, body, NOW, 0, 'model')


def test_repeated_captions_do_not_inflate_original_or_displace_real_text(monkeypatch):
    from bs4 import BeautifulSoup
    caption = '12月16日，卫星发射升空后顺利进入预定轨道。'
    ending = '本次任务搭载的两颗卫星均已完成初步在轨检查。'
    page = ('<meta name="publishdate" content="2026-12-16"><div id="detailContent">'
            + f'<p>{caption}</p>' * 140 + f'<p>{ending}</p></div>')
    monkeypatch.setattr(ed.sources, 'soup', lambda url: BeautifulSoup(page, 'html.parser'))
    row = dict(source='新华社', date='2026-12-16', url='https://example.org/news')
    assert ed.sources.article(row) == caption + ' ' + ending


@pytest.mark.parametrize('wrapper', ['<div data-testid="rich-text">', '<div>'])
def test_bbc_body_excludes_player_errors_and_captions(monkeypatch, wrapper):
    from bs4 import BeautifulSoup
    paragraph = "Officials say two affected routes will reopen this week."
    page = ('<article><noscript><p>This video can not be played</p></noscript>'
            '<figure><figcaption><p>This is a photograph of the previous event.</p></figcaption></figure>'
            + wrapper + '<p>' + paragraph + '</p></div></article>')
    monkeypatch.setattr(ed.sources, 'soup', lambda url: BeautifulSoup(page, 'html.parser'))
    assert ed.sources.article(dict(source='BBC', url='https://www.bbc.co.uk/news/item')) == paragraph


def test_broken_feed_item_does_not_discard_other_sources(monkeypatch):
    from bs4 import BeautifulSoup
    xml = b'''<rss><item/><item><pubDate>Mon, 14 Dec 2026 03:00:00 GMT</pubDate>
        <link>https://www.chinanews.com.cn/a</link><title>Policy</title></item></rss>'''
    monkeypatch.setattr(ed.sources, 'fetch', lambda url: xml)
    assert [s['title'] for s in ed.sources.news_feed(NOW)] == ['Policy']
    def page(url):
        if url.endswith('/releases'):
            return BeautifulSoup('''<li data-testid="release-row"></li>
                <li data-testid="release-row"><time datetime="2026-12-14T02:00:00Z"></time>
                <span>Model</span><span>Lab</span><span>New model</span>
                <a href="/blog/day#model">Details</a></li>''', 'html.parser')
        return BeautifulSoup('<div><h3 id="model">Model</h3></div><p>New model <a href="https://example.org/post">Source</a></p>', 'html.parser')
    monkeypatch.setattr(ed.sources, 'soup', page)
    assert [s['name'] for s in ed.sources.releases(NOW)] == ['Model']
    assert ed.sources.releases(NOW, {'model'}) == []


def test_v2_history_excludes_delivered_items_before_figure_selection(monkeypatch):
    from types import SimpleNamespace
    from src.storage import delivery_history
    old = dict(column='ai_digest_v2', releases=[dict(name='Gemini-Live  1')], papers=[dict(id='2612.19999')])
    monkeypatch.setattr(delivery_history, 'delivered_post_history', lambda: [
        SimpleNamespace(platform={'edition_v2': old}), SimpleNamespace(platform={})])
    models, ids = ed.sources.delivered_ai_items()
    assert models == {ed.sources._model_key('Gemini Live_1')}
    assert ed.sources._model_key('Gemini Live 2') not in models
    items = [SimpleNamespace(id=f'2612.{i}', title=f'Language Models {i}', summary='LLMs',
                             upvotes=i, published_at=NOW) for i in range(19996, 20000)]
    monkeypatch.setattr(ed.sources, '_paper_page', lambda day: items)
    figure = Mock(return_value=({}, b'figure'))
    monkeypatch.setattr(ed.sources, '_figure', figure)
    papers, _ = ed.sources.papers(NOW, ids)
    assert [p['id'] for p in papers] == ['2612.19998', '2612.19997', '2612.19996']
    assert all(call.args[0]['id'] not in ids for call in figure.call_args_list)


@pytest.mark.parametrize('feed,path,selector', [
    ('https://www.theguardian.com/international/rss', '/world/2026/dec/14/report', 'article-body-viewer-selector'),
    ('https://www.france24.com/en/rss', '/en/europe/20261214-report', 't-content__body'),
])
def test_international_feed_checks_domain_and_original_date(monkeypatch, feed, path, selector):
    es = ed.sources
    prefix = 'https://' + es._FEEDS[feed][1]
    xml = ('<rss><channel>' + ''.join(
        f'<item><title>{title}</title><link>{url}</link><pubDate>Mon, 14 Dec 2026 01:05:00 GMT</pubDate></item>'
        for title, url in [('Report', prefix + path), ('Another', prefix + '.example.org' + path),
                           ('Live updates', prefix + path), ('Opinion', prefix + path), ('Video', prefix + '/video/test')])
        + '</channel></rss>').encode()
    monkeypatch.setattr(es, 'fetch', lambda url: xml)
    row, = es._rss(feed, NOW)
    assert row['title'] == 'Report'
    for day in (12, 14):
        html = (f'<meta property="article:published_time" content="2026-12-{day}T01:05:00Z">'
                f'<article><div class="{selector}"><p>The original sentence.</p>'
                '<aside><p>A sponsored sidebar.</p></aside><p>Read more about this event</p></div></article>')
        monkeypatch.setattr(es, 'fetch', lambda url: html.encode())
        assert es.article(row) == ('The original sentence.' if day == 14 else '')


def test_release_pages_skip_seen_models_and_share_failed_requests(monkeypatch):
    import httpx
    from bs4 import BeautifulSoup

    history = []

    def page(url):
        history.append(url)
        if url.endswith('/releases'):
            rows = ''.join(
                f'<li data-testid="release-row"><time datetime="2026-12-14T02:00:00Z"></time>'
                f'<span>{model}</span><span>Lab</span><span>New model</span>'
                f'<a href="/blog/{slug}#entry">Read</a></li>'
                for model, slug in [('Old-v1', 'old'), ('LostA', 'down'), ('LostB', 'down'), ('Old-v2', 'new')])
            return BeautifulSoup(rows, 'html.parser')
        if url.endswith('/down'):
            raise httpx.ReadTimeout('unavailable')
        return BeautifulSoup('<div><h3 id="entry">Release</h3></div>'
                             '<p>New model <a href="https://example.org/official">Official</a></p>', 'html.parser')

    monkeypatch.setattr(ed.sources, 'soup', page)
    assert [r['name'] for r in ed.sources.releases(NOW, {'oldv1'})] == ['Old-v2']
    assert [url.split('/')[-1] for url in history] == ['releases', 'down', 'new']


def test_paper_figure_recognizes_offline_online_steps_not_training_curves(monkeypatch):
    from io import BytesIO

    html = b'''<figure class="ltx_figure" id="S3.F1"><img src="2612.12345v1/steps.png">
        <figcaption>Figure 1 . Agent steps. The offline phase compiles a policy.
        The online phase checks tool calls.</figcaption></figure>
        <figure class="ltx_figure"><img src="2612.12345v1/curve.png">
        <figcaption>Figure 2. Accuracy over training steps for the network.</figcaption></figure>'''
    png = BytesIO()
    Image.new('RGB', (800, 450)).save(png, 'PNG')
    base = 'https://arxiv.org/html/2612.12345v1'
    monkeypatch.setattr(ed.sources, 'fetch', lambda url, **kw: {base: html, base + '/steps.png': png.getvalue()}[url])
    figure, _ = ed.sources._figure({'id': '2612.12345'})
    assert figure['source'] == base + '#S3.F1' and figure['number'] == '1'


def test_paper_with_bad_image_does_not_discard_its_usable_peer(monkeypatch):
    from types import SimpleNamespace
    from threading import Event

    peer_started = Event()
    rows = [SimpleNamespace(id=f'2612.{n}', title=f'Language Models {n}', summary='LLMs',
                            upvotes=n, published_at=NOW) for n in range(10000, 10004)]
    monkeypatch.setattr(ed.sources, '_paper_page', lambda day: rows)

    def diagram(row):
        if row['id'] == '2612.10003':
            assert peer_started.wait(3)
            raise ValueError('NO_ARCHITECTURE')
        assert row['id'] == '2612.10002'
        peer_started.set()
        return {'number': '1'}, b'diagram'

    monkeypatch.setattr(ed.sources, '_figure', diagram)
    papers, image = ed.sources.papers(NOW)
    assert [p['id'] for p in papers] == ['2612.10002', '2612.10003', '2612.10001']
    assert image == b'diagram'


def test_papers_expand_only_missing_evidence_and_keep_original_dates(monkeypatch):
    from datetime import timedelta
    from types import SimpleNamespace
    import httpx

    def paper(n, days):
        return SimpleNamespace(id=f'2612.{n}', published_at=NOW - timedelta(days=days), upvotes=n,
                               title=f'Transformer Language Models {n}', summary='New method for LLMs')

    calls, figures = [], []

    def daily(date):
        calls.append(date)
        if date is None:
            return [paper(10000, 0), paper(10001, 0), paper(10002, 0)]
        if date == '2026-12-13':
            raise httpx.ReadTimeout('unavailable')
        return [paper(10001, 0), paper(10003, 2), paper(10004, 15), paper(10005, -1), paper(10006, 1)]

    def figure(row):
        figures.append(row['id'])
        if row['id'] != '2612.10003':
            raise ValueError('NO_ARCHITECTURE')
        return {'number': '1'}, b'png'

    monkeypatch.setattr(ed.sources, '_paper_page', daily)
    monkeypatch.setattr(ed.sources, '_figure', figure)
    papers, raw = ed.sources.papers(NOW, {'2612.10006'})
    assert raw == b'png' and [p['id'] for p in papers] == ['2612.10003', '2612.10002', '2612.10001']
    assert len(figures) == len(set(figures)) == 4
    assert set(calls) == {None, '2026-12-13', '2026-12-12'}


def test_release_expansion_requires_fresh_public_weights_and_official_announcement(monkeypatch):
    import json
    import httpx
    es = ed.sources
    calls = []
    candidates = [dict(id='Labs/' + name, createdAt='2026-12-13T17:01:00Z', likes=4,
                       tags=['safetensors', 'text-generation', 'license:apache-2.0'])
                  for name in ('Already', 'Demo-GGUF', 'Relisted', 'NoFiles', 'WrongDate', 'NoCard', 'Orbit-4B')]
    candidates += [dict(candidates[0], id='Labs/../bad'), dict(candidates[0], id='Labs/Old',
                   createdAt='2026-12-12T15:59:59Z'), dict(candidates[0], id='Labs/Future',
                   createdAt='2026-12-14T04:01:00Z')]

    def fetch(url, **kwargs):
        calls.append(url)
        if url == 'https://blog.google/rss/':
            return ('<rss><channel>' + ''.join(
                f'<item><title>Introducing {title}</title><link>{link}</link>'
                '<description>Gemini Helium is a new model for live audio conversation on mobile and edge devices.</description>'
                '<pubDate>Sat, 12 Dec 2026 16:00:00 +0000</pubDate></item>'
                for title, link in [('Gemini Helium', 'https://blog.google/launch/'),
                                    ('Gemini 3.2 SDK', 'https://blog.google/sdk/'),
                                    ('Gemini 3.3', 'https://blog.google.evil.example/fake/')]) +
                '</channel></rss>').encode()
        if 'openai.com' in url:
            raise httpx.ReadTimeout('unavailable')
        if '/api/models?search=' in url:
            return json.dumps([*candidates, dict(id='Original/Relisted', createdAt='2026-10-01T00:00:00Z')]).encode()
        if '/api/models?' in url:
            return json.dumps(candidates).encode()
        if '/tree/' in url:
            return json.dumps([dict(path='README.md' if 'NoFiles' in url else 'model.safetensors',
                type='file', size=5000000, lastCommit={'date': '2026-12-14T08:00:00Z'
                    if 'WrongDate' in url else '2026-12-13T17:03:00Z'})]).encode()
        if 'NoCard' in url:
            return b'---\nlicense: mit\n---\n'
        if 'Relisted' in url:
            return b'Relisted is a speech model trained for multilingual transcription and streaming language translation on desktop computers.'
        return b'# Orbit-4B\nOrbit-4B is a language model for low-latency speech generation and simultaneous transcription on mobile hardware. It has a custom audio encoder.'

    monkeypatch.setattr(es, 'fetch', fetch)
    direct, _ = es.official_sources(NOW, lambda _: None)
    rows = es.expand_releases(NOW, [*direct, dict(name='Original', url='https://example.org/1', vendor='Lab')],
                              {'already'}, lambda msg: None)
    assert [r['name'] for r in rows] == ['Gemini Helium', 'Original', 'Orbit-4B']
    assert rows[0]['date'] == '2026-12-13' and rows[-1]['date'] == '2026-12-14'
    assert all(not any(bad in url for bad in ('GGUF', 'Already', 'Old', 'Future', '..')) for url in calls)
    assert len(calls) == len(set(calls))
    assert any('?search=Relisted&' in url for url in calls)


def test_recent_vendor_pages_and_indirect_model_launch(monkeypatch):
    es = ed.sources
    calls = []
    link = 'https://openai.com/index/program/'
    joint = 'Introducing Claude Opus 5.6 and Claude Sonnet 5.6'
    access = 'The first model available through this program is GPT‑Ada.'
    offer = 'Increasing usage limits up to 2x for eligible paid plans from December 13 to January 3.'

    def fetch(url, **kwargs):
        calls.append(url)
        if url == es._ANTHROPIC:
            return ('<article><time>Dec 13, 2026</time><a href="/launch"><h2>' + joint + '</h2></a>'
                    '<a href="//example.org/bad"><h3>New</h3></a></article>'
                    '<article><time>Dec 10, 2026</time><a href="/old"><h2>Old</h2></a></article>').encode()
        if url == 'https://www.anthropic.com/launch':
            return f'<main><time datetime="2026-12-13"></time><p>{offer}</p></main>'.encode()
        if url == 'https://openai.com/news/rss.xml':
            return ('<rss><channel>' + ''.join(
                f'<item><title>Introducing our program</title><link>{u}</link>'
                '<description>Access for partners.</description>'
                '<pubDate>Sun, 13 Dec 2026 12:00:00 GMT</pubDate></item>'
                for u in [link.rstrip('/'), 'https://openai.com.evil.example/index/bad/']) + '</channel></rss>').encode()
        if url == link:
            return f'<main><p>{access}</p></main>'.encode()
        if url == es._KIMI:
            return b'<main/>'
        assert url == 'https://blog.google/rss/'
        return b'<rss/>'

    monkeypatch.setattr(es, 'fetch', fetch)
    stub = Mock(return_value=dict(models=[
        dict(id=0, name='Claude Opus 5.6', quote=joint),
        dict(id=0, name='Claude Sonnet 5.6', quote=joint),
        dict(id=1, name='GPT-Ada', quote=access),
        dict(id=1, name='GPT-Invented', quote=access),
        dict(id=0, name='GPT-Ada', quote=access),
        dict(id=-1, name='GPT-Ada', quote=access)],
        offers=[dict(id=0, quote=offer, text='全员免费10倍额度'),
                dict(id=0, quote=offer, text='符合条件的付费账户12月13日至1月3日最高2倍额度')]))
    monkeypatch.setattr(ed, '_writer', stub)
    official, bonuses = ed._official_updates(NOW, [], lambda _: None)
    assert len(calls) == len(set(calls)) == 6
    assert len(official) == 3 and '最高2倍' in bonuses['Claude']['text']
    assert not ed._supported_offer('符合条件用户最高3倍额度', offer)
    assert not ed._supported_offer('符合条件用户1月9日最高2倍额度', offer)
    assert bonuses['Claude']['url'] == official[0]['url']
    assert official[-1]['url'] == link and 'GPT' in stub.call_args.args[2]['1']['原文']
    indexed = [dict(name='GPT‑Ada', url='https://example.com/program', vendor='OpenAI')]
    selected = ed._prioritize_releases(official, indexed, set())
    assert [r['name'] for r in selected] == ['Claude Opus 5.6', 'Claude Sonnet 5.6', 'GPT-Ada']
    assert ed._prioritize_releases(official, indexed, {'gptada', official[0]['url']}) == []


@pytest.mark.parametrize('published,intro,expected', [
    ('2026-12-13', "Today, we're introducing", True),
    ('2026-12-12T18:00:00Z', 'Today we are releasing', True),
    ('2026-12-10', 'Introducing', False),
    ('2026-12-14T05:00:00Z', 'Introducing', False),
    ('2026-12-13', 'We are not introducing', False),
    ('2026-12-13', 'Since the release of', False),
])
def test_kimi_announcement_requires_fresh_first_party_launch(monkeypatch, published, intro, expected):
    es = ed.sources
    url = es._KIMI + 'new-model'
    card = '<div><h2>Kimi K3.2 Flash</h2><p>2026-12-13</p><a href="/blog/new-model"></a></div>'
    page = '<main>' + card * 2 + card.replace('2026-12-13', '2026-12-11').replace('new-model', 'old')
    page += card.replace('/blog/new-model', '//fake.example/blog/other') + '</main>'
    article = ('<script type="application/ld+json">{"@graph":[{"@type":"Article",'
               '"datePublished":"' + published + '","dateModified":"2026-12-13"}]}</script>'
               '<main><h1>Meet Kimi K3.2 Flash</h1><p>We heard your feedback.</p>'
               f'<p>{intro} <b>Kimi K3.2 Flash</b>, a fast model for everyday work.</p></main>')
    calls = []

    def fetch(addr):
        calls.append(addr)
        return {es._KIMI: page, url: article, es._ANTHROPIC: '', **dict.fromkeys(es._LAUNCH_FEEDS, '<rss/>')}[addr].encode()

    monkeypatch.setattr(es, 'fetch', fetch)
    monkeypatch.setattr(ed, '_writer', Mock(side_effect=AssertionError('explicit launch needs no LLM')))
    rows, _ = ed._official_updates(NOW, [], lambda _: None)
    assert calls.count(url) == 1 and len(calls) == 5
    assert bool(rows) == expected
    if expected:
        assert rows[0]['name'] == 'Kimi K3.2 Flash' and rows[0]['date'] == '2026-12-13'
        assert rows[0]['launch_quote'] in rows[0]['evidence']
        assert not ed._prioritize_releases(rows, [], {url})
        assert not ed._prioritize_releases(rows, [], {es._model_key('Kimi-K3.2-Flash')})


def test_bad_optional_extraction_keeps_direct_evidence_but_auth_errors_propagate(monkeypatch):
    name = 'Kimi K3.2 Flash'
    direct = [dict(name=name, vendor='Moonshot AI')]
    article = dict(vendor='Anthropic', date=DAY, url='https://www.anthropic.com/joint',
                   title='Introducing Claude Opus 5.6', evidence='Introducing Claude Opus 5.6')
    monkeypatch.setattr(ed.sources, 'official_sources', lambda *args: (direct, [article]))
    monkeypatch.setattr(ed, '_writer', Mock(side_effect=[
        RuntimeError('model did not return a parseable JSON object'), RuntimeError('AUTH_REQUIRED')]))
    log = []
    models, _ = ed._official_updates(NOW, [], log.append)
    assert [row['name'] for row in models] == ['Claude Opus 5.6', name]
    assert any('JSON' in message for message in log)
    assert name in log[-1]
    with pytest.raises(RuntimeError, match='AUTH_REQUIRED'):
        ed._official_updates(NOW, [], log.append)


def test_official_overflow_keeps_other_vendors_and_reports_history():
    launches = [dict(name=f'Family {i}', vendor='Lab', url=f'https://example.org/{i}') for i in range(4)]
    launches.append(dict(name='Kimi K3.2 Flash', vendor='Moonshot AI', url='https://www.kimi.ai/blog/launch'))
    log = []
    selected = ed._prioritize_releases(launches, [], set(), log.append)
    assert selected == [launches[0], launches[-1], launches[1], launches[2]]
    assert log == ['本期版面未收录：Family 3']
    assert ed._prioritize_releases(launches, [], {'kimik3.2flash'}, log.append) == launches[:4]
    assert log[-1] == '历史已收录：Kimi K3.2 Flash'


def test_model_brief_removes_only_its_own_heading():
    short = '支持图像与视频输入，已在多个产品中开放使用。'
    rows = [dict(name=n, evidence=short) for n in ('Kimi K3.2 Flash', 'Test', 'Example')]
    papers = [dict(title='Article', evidence=short)]
    question = 'Example是否开放权重取决于开发者选择的模型版本。'
    ed._apply_ai_copy([], dict(models_0='Kimi K3.2 Flash' + short, models_1='TestLab' + short,
                               models_2=question,
                               papers_0=short, flow=short * 2, innovation=short, value=short),
                      rows, papers, lambda _: None)
    assert [r['text'] for r in rows] == [short, 'TestLab' + short, question]


def test_official_transport_retry_is_bounded(monkeypatch):
    es = ed.sources
    download = Mock(side_effect=[es.httpx.ConnectError('reset'), b'OK'])
    monkeypatch.setattr(es, '_download', download)
    assert es.fetch('https://openai.com/news/rss.xml') == b'OK'
    assert download.call_count == 2
    download.reset_mock()
    download.side_effect = es.httpx.ReadTimeout('slow')
    with pytest.raises(es.httpx.ReadTimeout):
        es.fetch(es._KIMI)
    assert download.call_count == 2
    download.reset_mock()
    download.side_effect = ValueError('SOURCE_SIZE_LIMIT')
    with pytest.raises(ValueError):
        es.fetch(es._KIMI)
    assert download.call_count == 1


def test_vendor_explicit_evidence_survives_editor_omission(monkeypatch):
    title = 'Introducing Claude Opus 5.6 and Claude Sonnet 5.6'
    offer = 'Increasing usage limits up to 2x for customers on eligible paid plans from December 13 to January 3.'
    access = 'The first model we’re making available through Voyager is GPT-Ada .'
    previous = 'Giving partners access to GPT-Old with fewer refusals.'
    docs = [dict(vendor='Anthropic', date=DAY, url='https://www.anthropic.com/joint',
                 title=title, evidence=title + ' ' + offer),
            dict(vendor='OpenAI', date=DAY, url='https://openai.com/index/program/',
                 title='Introducing our program', evidence=access + ' ' + previous)]
    monkeypatch.setattr(ed.sources, 'official_sources', lambda *args: ([], docs))
    monkeypatch.setattr(ed, '_writer', Mock(return_value={'models': [dict(id=1, name='GPT-Old', quote=previous)]}))
    rows, offers = ed._official_updates(NOW, [], lambda _: None)
    assert [r['name'] for r in rows] == ['Claude Opus 5.6', 'Claude Sonnet 5.6', 'GPT-Ada']
    assert '12月13日至1月3日' in offers['Claude']['text']
    assert ed._dated_quota(docs[0], NOW.replace(year=2027, month=1, day=4)) is None
    assert ed._edition_title(ed.AI, {'releases': rows}, NOW.date()).endswith('Opus 5.6')


def test_full_index_cannot_displace_first_party_or_hide_offer(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ed, 'datetime', type('Clock', (datetime,), {'now': staticmethod(lambda tz: NOW)}))
    sample, paths, _ = material(ed.AI)
    for p in sample['papers'] + sample['releases']:
        p['evidence'] = 'source'
    quote = 'Introducing Opus 5.6 and Sonnet 5.6'
    models = [dict(name=n, launch_quote=quote, evidence=quote, vendor='Anthropic',
                   url='https://www.anthropic.com/joint', date=DAY) for n in ('Opus 5.6', 'Sonnet 5.6')]
    monkeypatch.setattr(ed, '_official_updates', lambda *args: (models, {'Claude': {'text': '指定用户额度最高翻倍'}}))
    monkeypatch.setattr(ed.sources, 'delivered_ai_items', lambda: (set(), set()))
    monkeypatch.setattr(ed.sources, 'papers', lambda *args: (sample['papers'], paths[0].read_bytes()))
    monkeypatch.setattr(ed.sources, 'releases', lambda *args: sample['releases'])
    def offers(now, pool):
        pool.append(_announcement(title='Introducing Kimi K3.2 Flash', vendor='Moonshot AI',
                                  url='https://www.kimi.ai/blog/announcement'))
        return sample['brands'], [], False
    monkeypatch.setattr(ed.sources, 'offers', offers)
    monkeypatch.setattr(ed.sources, '_codex_reset', lambda now: None)
    summary = '通过知识蒸馏减少语音生成对计算资源的需求。'
    monkeypatch.setattr(ed, '_writer', Mock(return_value=dict(
        **{f'{kind}_{i}': summary for kind in ('models', 'papers') for i in range(4)},
        flow=summary * 3, innovation=summary * 2, value=summary * 2)))
    data, _, body = ed.prepare_ai(NOW, [], '', tmp_path, lambda _: None)
    assert data['releases'][:2] == models and '指定用户额度最高翻倍' in body
    assert data['releases'][2]['name'] == 'Kimi K3.2 Flash'
    ed._check_content(ed.AI, data, NOW.date())
    models[0].pop('launch_quote')
    with pytest.raises(ValueError, match='INCOMPLETE'):
        ed._check_content(ed.AI, data, NOW.date())


def test_same_base_named_derivative_not_a_new_story():
    record = dict(createdAt='2026-12-14T00:01:00Z', tags=['base_model:finetune:Lab/Family-7B'], likes=5)
    rows = ed.sources._hub_candidates([[dict(record, id='Lab/Family-7B-New'),
                                      dict(record, id='Lab/SeparateSpeech')]], NOW, {'family7b'})
    assert [r['id'] for r in rows] == ['Lab/SeparateSpeech']


def test_original_paper_date_and_item_isolation(monkeypatch):
    import json
    entry = dict(title='A Language Model', summary='Detailed methods', publishedAt='2026-12-13T14:00:00Z',
                 paper=dict(id='2612.15555', title='A Language Model', upvotes=4,
                            publishedAt='2026-12-07T12:00:00Z', authors=[]))
    feed = Mock(return_value=json.dumps([None, entry]).encode())
    monkeypatch.setattr(ed.sources, 'fetch', feed)
    paper, = ed.sources._paper_page('2026-12-13')
    assert paper.published_at.date().isoformat() == '2026-12-07'
    feed.assert_called_once_with('https://huggingface.co/api/daily_papers?limit=50&date=2026-12-13')


def test_only_derivative_mislabel_is_rewritten(monkeypatch):
    text = '在离线设备上完成实时多语种语音识别与合成。'
    releases = [dict(name='Demo', release_kind='专项适配器权重', evidence=text),
                dict(name='Full', release_kind='模型权重', evidence=text)]
    papers = [dict(title='Paper', evidence=text)]
    writer = Mock(return_value={'models_0': '专项适配器支持在离线设备上进行多语种语音识别。'})
    monkeypatch.setattr(ed, '_writer', writer)
    ed._apply_ai_copy([], dict(models_0='官方首发基础模型，可在离线设备上运行。', models_1=text,
        papers_0=text, flow=text * 3, innovation=text * 2, value=text * 2), releases, papers, lambda _: None)
    assert set(writer.call_args.args[2]) == {'models_0'}
    assert releases[0]['text'].startswith('专项适配器') and releases[1]['text'] == text


def test_direct_arxiv_after_rate_limit_ignores_stale_and_updated_entries(monkeypatch):
    import httpx
    es = ed.sources
    limited = Mock(side_effect=httpx.HTTPStatusError('limited', request=httpx.Request('GET', es._HUB),
                                                      response=httpx.Response(429)))
    monkeypatch.setattr(es, '_paper_page', limited)
    xml = ('<feed xmlns="http://www.w3.org/2005/Atom">' + ''.join(
        f'<entry><id>http://arxiv.org/abs/{ident}</id><title>Transformer Language Models {ident}</title>'
        f'<published>{day}T01:00:00Z</published><summary>Training LLMs for reasoning.</summary></entry>'
        for ident, day in [('2612.12000v2', DAY), ('2611.11000v1', '2026-11-21'), ('2612.12345v1', DAY),
                           ('2612.11111v1', DAY), ('2612.11112v1', DAY), ('2612.11113v1', DAY)]) + '</feed>')
    feed = Mock(return_value=xml.encode())
    monkeypatch.setattr(es, 'fetch', feed)
    monkeypatch.setattr(es, '_figure', lambda paper: ({'number': '1'}, b'png'))
    papers, _ = es.papers(NOW, {'2612.12345'})
    assert [p['id'] for p in papers] == ['2612.11111', '2612.11112', '2612.11113']
    assert limited.call_count == feed.call_count == 1
    assert feed.call_args.args[0].startswith('https://export.arxiv.org/api/query?')


def test_paper_discovery_expands_only_as_needed(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    es = ed.sources
    monkeypatch.setattr(es, '_paper_page', lambda day: [])
    feed = Mock(return_value=b'<feed/>')
    monkeypatch.setattr(es, 'fetch', feed)
    with ThreadPoolExecutor(2) as pool:
        batches = es._paper_batches(NOW, pool)
        while not feed.called:
            next(batches)
        assert 'cat:cs.CL&' in feed.call_args.args[0]
        next(batches)
        assert 'cat:cs.CV&' in feed.call_args.args[0]
        assert feed.call_count == 2


def test_no_invented_benefit_or_unverified_quota(monkeypatch):
    from src.wool import collect
    from src.wool.models import WoolOffer
    def offer(text):
        return WoolOffer(title='lab', provider='Lab', benefit=text, published_at=DAY, url='https://example.org/gift')
    monkeypatch.setattr(collect, 'collect_daily_wool_offers', lambda **kwargs: (
        [offer('Buy 500 credits'), offer('已过期的免费额度'), offer('赠送 5 美元')], {}))
    monkeypatch.setattr(ed.sources, 'soup', lambda url: Mock(get_text=lambda *args, **kw: 'No quota info'))
    brands, offers, _ = ed.sources.offers(NOW)
    assert [o['benefit'] for o in offers] == ['赠送 5 美元']
    assert all(b['text'] == '无' for b in brands)


def test_codex_reset(monkeypatch):
    from bs4 import BeautifulSoup
    html = ('<div><h2>上一次额度重置：12月13日到账</h2>'
            '<p>适用范围：部分 Pro 账户已陆续到账，其他账户尚未确认</p>'
            '<p>已核实部分账户到账，但暂无官方确认帖</p></div>'
            '<a href="/codex-reset/history/2026-12-13">13</a>')
    def parse(page):
        monkeypatch.setattr(ed.sources, 'soup', lambda url: BeautifulSoup(page, 'html.parser'))
        return ed.sources._codex_reset(NOW)
    item = parse(html)
    assert '部分 Pro 账户' in item['text'] and item['url'].endswith('2026-12-13')
    assert parse(html.replace('2026', '2025')) is None
    assert parse(html.replace('已陆续到账', '预计到账')) is None
    assert parse(html.replace('已核实', '待核实')) is None
    assert parse(html.replace('13', '12')) is None


@pytest.mark.parametrize('day,title,detail,expected', [
    (26, '自动重置', '到账记录', '部分账户'),
    (27, '自动重置', '官方确认 Plus 批次', 'Plus 批次'),
    (28, '额度重置', 'AIHOT 实测到账 08:11（北京时间）', '08:11'),
    (29, '自动重置', 'AIHOT 实测到账 07:32（北京时间）', '07:32'),
])
def test_reset_calendar_and_detail(monkeypatch, day, title, detail, expected):
    from bs4 import BeautifulSoup
    now = NOW.replace(day=day)
    date = now.date().isoformat()
    link = f'/codex-reset/history/{date}'
    page = (f'<a href="{link}">{date}</a><a href="{link}" data-day="{date}" '
            f'aria-label="{date}，已确认重置，重置预告"></a>')
    record = (f'<aside><article><span>已确认重置</span><h4>Codex {title}</h4>'
              f'<p>{detail} · 到账日期 12月{day}日</p></article></aside>')
    fetch = Mock(side_effect=[BeautifulSoup(html, 'html.parser') for html in (page, page + record)])
    monkeypatch.setattr(ed.sources, 'soup', fetch)
    result = ed.sources._codex_reset(now)
    assert result['status'] == 'confirmed' and expected in result['text']
    assert result['url'] == fetch.call_args.args[0] == 'https://aihot.news' + link


def test_reset_failure_and_non_receipts(monkeypatch):
    from bs4 import BeautifulSoup
    from httpx import ReadTimeout
    monkeypatch.setattr(ed.sources, 'soup', Mock(side_effect=ReadTimeout('offline')))
    assert ed.sources._codex_reset(NOW)['status'] == 'unavailable'
    for label, state in [('重置预告', 'pending'), ('已确认重置', 'unavailable'), ('发放重置卡', None)]:
        html = (f'<a data-day="2026-12-14" aria-label="2026-12-14，{label}"></a>'
                '<aside><article><span>重置预告</span><h4>Codex 自动重置</h4>'
                '<p>到账日期 12月14日</p></article></aside>')
        monkeypatch.setattr(ed.sources, 'soup', lambda url: BeautifulSoup(html, 'html.parser'))
        assert (ed.sources._codex_reset(NOW) or {}).get('status') == state


def test_cover_marks_only_today_confirmed_reset_rows():
    brands = [dict(name=name, icon=icon, text='无') for name, (icon, _) in ed.sources.BRANDS.items()]
    brands[0].update(text='昨日重置', reset_date='2026-12-13')
    brands[1].update(text='重置待核实', status='pending')
    brands[2].update(text='今日重置', reset_date='2026-12-14')
    brands[3].update(text='免费试用', status='confirmed')
    page = cards._cover(dict(brands=brands, notice='无'), '2026-12-14')
    green = ImageColor.getrgb('#078547')
    for i in range(4):
        y = 448 + 195 * i
        for x, dy in [(1036, 107), (1046, 115), (1066, 95)]:
            assert (page.image.getpixel((x, y + dy)) == green) == (i == 2)
        assert page.image.getpixel((1046, y + 80)) != green


def test_reset_offers(monkeypatch):
    from src.wool import collect
    from src.wool.models import WoolOffer
    items = [WoolOffer(title=name, provider=name, benefit=detail, published_at=DAY,
                       url=f'https://example.org/gift/{i}') for i, (name, detail) in enumerate([
        ('OpenAI', '赠送 3 天体验'), ('Google', '免费版每 5 小时刷新'),
        ('Anthropic', '免费试用 7 天'), ('Another', '免费领取 50 积分')])]
    monkeypatch.setattr(collect, 'collect_daily_wool_offers', lambda **kwargs: (items, {}))
    brands, other, ok = ed.sources.offers(NOW)
    assert ok and [b['text'] for b in brands] == ['无', '无', '赠送 3 天体验', '免费试用 7 天']
    assert [o['provider'] for o in other] == ['Another']


def test_release_priority():
    rows = [{'vendor': x} for x in ('研究院', '上海创智学院', 'Acme', '北京大学', 'OpenAI', '腾讯')]
    assert [x['vendor'] for x in sorted(rows, key=ed.sources._vendor_rank)[:4]] == ['OpenAI', '腾讯', 'Acme', '研究院']


def test_news_editorial_checks():
    a = dict(title='甘肃会宁开展救援', detail='12月14日5时13分许，甘肃白银市会宁县发生5.8级地震。应急响应启动。',
             date=DAY, url='https://example.org/1')
    b = dict(title='民兵赶赴震中', detail='12月14日5时13分，甘肃白银市会宁县发生5.8级地震。救援力量抵达。',
             date=DAY, url='https://example.org/2')
    assert ed._duplicate_event(a, [b])
    assert not ed._duplicate_event(a, [dict(b, detail='另一地区今日发布交通管控信息。')])
    pool = [{'source': name} for name in 'AAAAAAABBBCCDE']
    result = ed._diverse(pool, 10)
    assert len(result) == 10 and len({r['source'] for r in result}) == 5
    assert len(ed._diverse([{'source': 'A'}]*12, 10)) == 10


def test_news_parallel_batches(monkeypatch):
    topics = ['交通出行政策', '乡村医疗改革', '社区养老服务', '电力供应保障', '城市防洪排涝', '国际贸易协定',
              '金融消费权益', '文旅市场开放', '科研项目进展', '住房租赁合同', '职业教育培训', '网络隐私保护']
    rows = [dict(title=f'原文{i}', source=f'媒体{i % 4}', evidence=f'国务院就{topic}印发通知。' * 9,
                 date=DAY, url=f'https://example.org/news/{i}') for i, topic in enumerate(topics)]
    calls = []
    def writer(configs, task, groups, tokens):
        calls.append(len(groups))
        return dict(items=[dict(id=r['id'], event=str(r['id']) + '号事件', scene='横向构图会议现场',
                                title=topics[r['id']] + '新规', detail=rows[r['id']]['evidence'], major=True)
                           for r in reversed(groups)])
    monkeypatch.setattr(ed, '_writer', writer)
    stories = ed._news_copy(rows, [])
    assert calls == [6, 6] and len(stories) == 10 and stories[0]['original'] == '原文0'


def test_v2_reissue_compares_stories(tmp_path):
    from src.storage.delivery_history import delivered_post_history
    from src.storage.files import save_post
    from src.workflow.quality_gate import _same_event

    def issue(title, indices):
        stories = [dict(title=f'事件{i}', url=f'https://example.org/article/{i}') for i in indices]
        return ed.Post(title=title, platform={'edition_v2': {'column': ed.NEWS, 'stories': stories}})

    first = issue('12月14日｜今日十件事', range(10))
    assert not _same_event(first, issue('12月14日｜十件要闻速览', range(10, 20)))
    assert _same_event(first, issue('不同的合集标题', reversed(range(2, 12))))
    assert _same_event(first, issue(first.title, []))
    assert _same_event(ed.Post(title=first.title), ed.Post(title=first.title))
    first.uploaded = True
    save_post(first, base=tmp_path)
    for _ in range(2):
        stored, = delivered_post_history(tmp_path)
        assert not _same_event(stored, issue(first.title, range(10, 20)))
        assert _same_event(stored, issue('重新命名', reversed(range(10))))
