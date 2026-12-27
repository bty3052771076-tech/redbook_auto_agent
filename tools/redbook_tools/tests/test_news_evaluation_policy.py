import socket

import httpx
import pytest

from src.workflow import create_post as news
from test_news_concise_length import SHORT, COMMENT, draft, source, run_candidate


@pytest.fixture(autouse=True)
def isolated_evaluation_test(monkeypatch, tmp_path):
    def denied(*args, **kwargs):
        raise AssertionError('evaluation unit tests must not contact external services')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.chdir(tmp_path)


@pytest.mark.parametrize('comment', [
    '调查尚处早期，最终结论与影响仍待后续信息明确。',
    '银行及支付信息未泄露这一限定，也意味着风险不能被扩大表述为支付资料外泄。',
    '需要进一步查看。',
    '阻止第三批货物遭窃，降低了这批货物继续面临被盗风险的可能；警方尚未公布货物原始所有者。',
    '后续影响有待持续观察。',
    '这件事关系乘客权益，但还需要后续信息补充。',
    '两颗卫星进入预定轨道意味着任务取得圆满成功；现有信息确认了入轨结果，但未说明卫星的具体服务能力。',
    '还不能据此判断乘客成本会下降。',
    '内部复核由谁负责是家属追责的关键，但不能据此认定风险处置足以阻止事件发生。',
    '对于关注执法合作范围的公众，具体会见对象仍未明晰，使这次访问的沟通边界难以从已公开信息中辨认。',
    '公交服务事关民生，后续更值得关注执行细节。',
    '调整增加夜间出行选择，具体效果仍待试行数据验证。',
    '这项优惠能否惠及乘客还取决于落实。',
    '这项订阅费是否值得，关键在于相关功能能否带来更大的价值。',
    '宣传投向相关地区，但效果仍取决于受众能否接触到相关内容。',
    '把贸易议题纳入会谈，具体成果仍取决于谈判进展。',
    '拓展伙伴关系带来的机会需要通过具体谈判体现，相关合作能否回应各方发展利益，取决于协商内容。',
    '法案保留持有和出售既有股票的空间，公众仍需关注规则边界是否清晰。',
    '限制购买股票能降低利益冲突，但相关限制目前还未确定能否生效。',
    '民众的安全风险并未解除，当局应说明处置进展。',
    '谈到执法合作，相关机构应说明工作范围。',
    '合作机会取决于谈判能否形成具体安排，访问本身并不等于利益已经兑现。',
    '访问目的与具体会面对象尚未公开，相关机构应说明交流范围，避免公众无法核实涉及哪些议题。',
    '这关系到消费者的权益，主管部门应说明是否推进。',
    '平民仍在逃离，当局应说明如何落实保护。',
    '法案保留基金例外，参议院应说明是否推进审议，避免把众议院通过误当成限制已经生效。',
    '居民为逃离暴力付出步行数日和被收费的代价，海地警方应说明如何落实保护平民的处置。',
    '获释者结束了被关押状态，但报道没有说明具体人数，不能把总人数当作这类人员的数量。',
])
def test_waiting_alone_cannot_replace_event_evaluation(comment):
    assert news._daily_news_comment_is_generic(comment)


def test_concrete_judgment_can_preserve_necessary_uncertainty(monkeypatch):
    assert not news._daily_news_comment_is_generic(COMMENT)
    assert not news._daily_news_comment_is_generic('商家未说明退款期限，消费者就无法提前安排退货和垫款。')
    result, calls, _ = run_candidate(monkeypatch, [draft(SHORT)])
    assert result.status == 'success'
    assert len(calls) == 1


def test_waiting_check_does_not_treat_factual_uncertainty_as_empty_evaluation():
    body = draft(SHORT + '实施时间仍待正式确认。', '公交服务的便利不能以牺牲司机休息为代价。')['body']
    assert not news._daily_news_body_is_too_generic(body)
    assert not news._daily_news_comment_is_generic('平台经济竞争仍需依靠可观察的监管和合规行动。')
    assert not news._daily_news_comment_is_generic('维修补贴的覆盖取决于房屋受损程度，轻度受损的住户不能领取。')
    assert not news._daily_news_comment_is_generic('合作对象仍未公布，涉及数据交换的机构应向公众说明共享范围与访问权限。')
    assert not news._daily_news_comment_is_generic('小额供应商能否进入市场，取决于双方是否取消对首单的最低担保金要求。')
    assert not news._daily_news_comment_is_generic('小额供应商能否接单取决于谈判能否达成首单免担保的共识。')
    assert not news._daily_news_comment_is_generic('监管机构应说明交流范围是否涉及用户的个人银行流水。')
    assert not news._daily_news_comment_is_generic('保留旧持仓意味着利益冲突仍可能存在，公众可核对持仓披露是否覆盖受表决影响的公司。')
    assert not news._daily_news_comment_is_generic('监管机构应说明工作范围是否包括收集未成年用户的位置数据，以及用户能否拒绝共享。')


def test_mixed_script_headline_requires_a_title_only_repair():
    from src.workflow.news_repairs import repair_draft

    original = {**draft(SHORT), "title": "FBI局长帕텔近期访问俄罗斯"}
    issue = news._daily_news_quality_issue(original["title"], original["body"])
    assert issue == "bad_title_language"
    fixed = repair_draft(original, issue, source_prompt="原文", generate_patch=lambda **_: {"title":"FBI局长帕特尔近期访问俄罗斯"})
    assert fixed["body"] == original["body"]
    assert not news._daily_news_title_has_bad_language(fixed["title"])


@pytest.mark.parametrize('preserve_length', [True, False])
def test_empty_evaluation_is_not_silently_filled_with_canned_text(preserve_length):
    normalized = news._finalize_daily_news_body(draft(SHORT, '')['body'], source(), '公交',
                                               preserve_length=preserve_length)
    assert news._daily_news_body_quality_fields(normalized)['评价'] == ''


def test_generic_evaluation_uses_only_existing_one_rewrite(monkeypatch):
    result, calls, _ = run_candidate(monkeypatch, [
        draft(SHORT, '公交换乘成本还不能判断，还需要后续信息补充。'), draft(SHORT)])
    assert result.status == 'success', result.reason
    assert len(calls) == 2
    assert news._daily_news_body_quality_fields(result.post.body)['评价'] == COMMENT
    assert '中国国家利益' in calls[0]['prompt_hint']
    assert '人民立场' in calls[1]['prompt_hint']


def test_second_empty_evaluation_is_not_published_or_rewritten_again(monkeypatch):
    monkeypatch.setattr(news, '_fetch_daily_news_related_images',
                        lambda *a, **kw: pytest.fail('rejected commentary must not generate images'))
    result, calls, saved = run_candidate(monkeypatch, [draft(SHORT, ''), draft(SHORT, '')],
                                         auto_image_enabled=True)
    assert result.status == 'skipped'
    assert len(calls) == 2
    assert result.post is None or not result.post.assets
    assert all(post.status.value != 'saved_as_draft' for post in saved)


@pytest.mark.parametrize("retain", [True, False])
def test_numeric_rewrite_must_keep_verified_rate_change(monkeypatch, retain):
    tail = SHORT.split("。", 1)[1]
    lead = "市交通局公布周末公交票价调整方案，拟上调0.25个百分点至4%—4.25%的区间。"
    title = "市交通局公布周末公交票价调整"
    facts = lead + tail
    monkeypatch.setattr("test_news_concise_length.source", lambda: source(facts))
    initial = draft(facts + "此次新设99个公交换乘站。", title=title)
    revised = draft(facts if retain else "市交通局公布周末公交票价调整方案，拟上调部分线路票价。" + tail, title=title)
    result, calls, _ = run_candidate(monkeypatch, [initial, revised])
    assert len(calls) == 2
    assert "首句的已核验幅度或区间必须保留" in calls[1]["prompt_hint"]
    if retain:
        assert result.status == "success", result.reason
    else:
        assert result.status == "skipped" and result.reason == "missing_verified_rate_change"


def test_overlong_rewrite_can_retain_short_title_when_it_still_matches(monkeypatch):
    original = draft(SHORT, "还需要后续信息补充。")
    overlong = draft(SHORT, title="市交通局公布调整周末夜间公交班次并优化夜间公交站点方案")
    result, calls, _ = run_candidate(monkeypatch, [original, overlong])
    assert result.status == "success", result.reason
    assert result.post.title == original["title"] and len(calls) == 2


def test_base_salary_headline_can_copy_confirmed_scope_without_a_model_patch(monkeypatch):
    content = "市交通局公告总经理的基本年薪降至1美元。" + SHORT.split("。", 1)[1]
    monkeypatch.setattr("test_news_concise_length.source", lambda: source(content))
    monkeypatch.setattr(news, "generate_json", lambda *a, **kw: pytest.fail("scope is explicit in the lead"))
    result, calls, _ = run_candidate(monkeypatch, [draft(content, title="市交通局总经理年薪降至1美元")])
    assert result.status == "success", result.reason
    assert result.post.title == "市交通局总经理基本年薪降至1美元" and len(calls) == 1


def test_headline_does_not_present_interval_endpoint_as_new_rate():
    body = "内容：\n美联储将基准利率上调0.25个百分点至4%—4.25%。"
    assert news._daily_news_quality_issue("美联储上调基准利率至4%", body) == "headline_overclaim"
    assert news._daily_news_quality_issue("美联储上调利率至4%—4.25%", body) != "headline_overclaim"
    assert news._daily_news_quality_issue("美联储上调基准利率", body) != "headline_overclaim"
    assert news._daily_news_quality_issue("美联储上调基准利率至4%", "内容：\n美联储将基准利率上调至4%。") != "headline_overclaim"


def test_headline_drops_only_unsupported_endpoint_without_another_request(monkeypatch):
    content = "市交通局公告，将试行调价幅度上调0.25个百分点至4%—4.25%的利率区间。" + SHORT.split("。", 1)[1]
    monkeypatch.setattr("test_news_concise_length.source", lambda: source(content))
    monkeypatch.setattr(news, "generate_json", lambda *a, **kw: pytest.fail("the endpoint can be dropped locally"))
    result, calls, _ = run_candidate(monkeypatch, [draft(content, title="市交通局上调试行利率至4%")])
    assert result.status == "success", result.reason
    assert result.post.title == "市交通局上调试行利率" and len(calls) == 1
    assert "4%—4.25%" in result.post.body


def test_custom_viewpoint_keeps_fact_and_public_interest_boundaries():
    prompt = news._daily_news_prompt(source(), '公交', evaluation_viewpoint='司机的劳动权益')
    assert '司机的劳动权益' in prompt
    assert '人民立场' in prompt
    assert '不得新增事实' in prompt
    assert '不把要求问责写成已证实的失职' in prompt
    assert 'JSON 首字段 reporting_evidence' in prompt
    assert '不把摘录字段写进正文' in prompt
    assert '携至不等于使用' in prompt and '身份未明的第三方不等同于被调查者' in prompt
    assert '保留 image_event 完全相同的首句和固定前缀' in prompt


@pytest.mark.parametrize('evidence_in_content', [True, False])
def test_locally_uses_a_verified_alternate_before_retrying_the_scene(monkeypatch, evidence_in_content):
    fact = SHORT.split('。', 1)[0] + '。'
    prefix = fact + fact[:-1] + news.NEWS_DRAWING_MARKER
    fallback = prefix + '公交车与站牌轮廓相对，背景纯色，画面无字。'
    initial = draft(SHORT, image_event=prefix + '两名官员在未获证实的会议室面对面。',
                    image_event_alternate=fallback, alternate_evidence=fact if evidence_in_content else COMMENT)
    repairs = []

    def patch(*args, **kwargs):
        repairs.append(kwargs)
        return {}

    monkeypatch.setattr(news, 'generate_json', patch)
    result, calls, _ = run_candidate(monkeypatch, [initial])
    assert len(calls) == 1
    if evidence_in_content:
        assert result.status == 'success', result.reason
        assert not repairs
        assert result.draft['image_event'] == fallback
        assert result.draft['image_event_audit']['repair_strategy'] == 'writer_alternate'
        assert news._daily_news_body_quality_fields(result.post.body)['内容'] == SHORT
    else:
        assert result.status == 'skipped'
        assert len(repairs) == 1


def test_source_passage_keeps_late_reply_available_to_writer():
    late_reply = '涉事部门表示试行仅限中心城区。'
    prompt = news._daily_news_prompt(source('原文材料' * 1050 + '\n' + late_reply), '公交')
    assert late_reply in prompt


@pytest.mark.parametrize('title, expected', [
    ('总统称无人机袭击针对自己', True),
    ('总统称遭无人机袭击', True),
    ('总统称疑遭无人机袭击', False),
    ('总统称无人机袭击疑针对自己', False),
    ('总统回应无人机袭击', False),
])
@pytest.mark.parametrize('qualified_action', ['似乎针对自己', '似乎以他为目标'])
def test_headline_preserves_uncertainty_about_the_action_it_states(title, expected, qualified_action):
    body = f'内容：\n总统称，无人机袭击{qualified_action}，调查已启动。'
    assert (news._daily_news_quality_issue(title, body) == 'headline_overclaim') == expected


@pytest.mark.parametrize('title, rejected', [
    ('特朗普称普京愿谈泽连斯基不愿', True),
    ('特朗普称泽连斯基愿意谈判', True),
    ('特朗普称泽连斯基拒绝谈判', True),
    ('特朗普称普京愿谈泽连斯基态度未明', False),
    ('特朗普称普京愿谈判', False),
])
def test_uncertain_consent_is_not_a_refusal(title, rejected):
    body = '内容：\n特朗普称普京愿意谈判，但不确定乌克兰总统泽连斯基是否愿意。'
    assert (news._daily_news_quality_issue(title, body) == 'headline_overclaim') == rejected


def test_unannounced_visit_is_not_an_assertion_of_secrecy():
    body = '内容：\n机构负责人未预先宣布访问计划，随后抵达对方首都。'
    assert news._daily_news_quality_issue('机构负责人秘密访问对方首都', body) == 'headline_overclaim'
    assert news._daily_news_quality_issue('机构负责人访问对方首都', body) != 'headline_overclaim'


@pytest.mark.parametrize('title, content, rejected', [
    ('尼日利亚中学遇袭致师生伤亡', '警方称中学遇袭，一名教师死亡，多名学生遭绑架。', True),
    ('尼日利亚中学遇袭多名学生被绑', '警方称中学遇袭，一名教师死亡，多名学生遭绑架。', False),
    ('尼日利亚中学遇袭致师生伤亡', '警方称中学遇袭，一名教师死亡，多名学生遭绑架。另有两名学生受伤。', False),
    ('尼日利亚中学遇袭致师生死亡', '警方称中学遇袭，一名教师死亡，多名学生遭绑架。另有两名学生受伤。', True),
    ('尼日利亚中学遇袭致师生死亡', '警方称中学遇袭，一名教师死亡，多名学生遭绑架。另有一名学生遇难。', False),
    ('尼日利亚中学遇袭致师生伤亡', '警方称中学遇袭，一名教师死亡，多名学生遭绑架。学生伤亡情况仍未确认。', True),
    ('海地卡夫雷尔居民逃离帮派攻势', '卡夫雷尔社区数百名居民正逃离，海地及外国力量加大针对帮派的攻势。', True),
    ('海地卡夫雷尔居民逃离帮派攻势', '卡夫雷尔社区数百名居民正逃离。海地及外国力量加大针对帮派的攻势。', True),
    ('海地居民逃离针对帮派的攻势', '卡夫雷尔社区数百名居民正逃离，海地及外国力量加大针对帮派的攻势。', False),
    ('海地居民逃离帮派攻势', '帮派发动攻势，卡夫雷尔社区数百名居民正逃离。', False),
])
def test_headline_does_not_reassign_harm_or_attacker(title, content, rejected):
    assert (news._daily_news_quality_issue(title, f'内容：\n{content}') == 'headline_overclaim') is rejected


def test_legacy_headline_repair_preserves_the_written_body(monkeypatch):
    content = '交通局负责人未预先宣布公交调整计划，随后公开发布安排。' + SHORT
    original = draft(content, title='交通局秘密调整周末夜间公交班次')
    patches = []

    def patch(*args, **kwargs):
        patches.append(kwargs)
        return {'title': '市交通局调整周末夜间公交班次'}

    monkeypatch.setattr(news, 'generate_json', patch)
    result, calls, _ = run_candidate(monkeypatch, [original])
    assert result.status == 'success', result.reason
    assert len(calls) == len(patches) == 1
    assert '"allowed_fields": ["title"]' in patches[0]['user_prompt']
    assert news._daily_news_body_quality_fields(result.post.body)['内容'] == content
    assert news._daily_news_body_quality_fields(result.post.body)['评价'] == COMMENT


def test_legacy_headline_and_comment_share_one_rewrite(monkeypatch):
    content = '交通局负责人未预先宣布公交调整计划，随后公开发布安排。' + SHORT
    initial = draft(content, '公交成本还不能判断。', title='交通局秘密调整周末夜间公交班次')
    monkeypatch.setattr(news, 'generate_json', lambda *a, **kw: pytest.fail('one full rewrite fixes both fields'))
    result, calls, _ = run_candidate(monkeypatch, [initial, draft(content)])
    assert result.status == 'success', result.reason
    assert len(calls) == 2
    assert news._daily_news_body_quality_fields(result.post.body)['评价'] == COMMENT


def test_share_and_total_growth_must_have_distinct_subjects():
    prefix = "市政厅公布网络讨论统计，负面提及共777515条，"
    bad = prefix + "其中82%出现在社交平台，较前一年增加105%。"
    good = prefix + "总量较前一年增加105%；其中82%出现在社交平台。"
    explicit_share = prefix + "其中82%出现在社交平台，该平台占比较前一年上升。"
    for content, repair in ((bad, True), (good, False), (explicit_share, False)):
        assert (news._daily_news_quality_issue("市政厅发布网络讨论统计", f"内容：\n{content}") == "ambiguous_stat_base") is repair


def test_base_pay_headline_does_not_turn_into_overall_compensation():
    body = "内容：\n公司决定把总经理的年度基本工资降至1美元，其他奖金按既有合同执行。"
    assert news._daily_news_quality_issue("总经理年薪降至1美元", body) == "headline_overclaim"
    assert news._daily_news_quality_issue("总经理基本年薪降至1美元", body) != "headline_overclaim"
    assert news._daily_news_quality_issue("总经理年薪调整方案获批", body) != "headline_overclaim"


def test_donated_profits_are_not_gross_receipts():
    from src.storage.models import Post
    from src.workflow.quality_gate import validate_post_batch
    from src.workflow.news_repairs import repair_scope

    content = '画廊称全部利润将捐给基金会。'
    comment = '版画收入全部用于慈善机构，使购买者的支出也成为该基金会的资金来源。'
    issue = news._daily_news_comment_issue(comment, content)
    assert issue == 'comment_overclaim' and repair_scope(issue) == 'comment'
    assert not news._daily_news_comment_issue('全部利润不等于全部收入，制作成本会影响捐款数额。', content)
    assert not news._daily_news_comment_issue(comment, '画廊承诺将全部收入捐给基金会。')
    post = Post(id='test', title='画廊捐出全部利润', body=draft(content, comment)['body'],
                platform={'news': {'length_review': {'status': 'accepted'}}})
    assert issue in {i.code for i in validate_post_batch([post], expected_count=1).issues}


def test_delivery_rechecks_manually_edited_evaluation():
    from src.storage.models import Post
    from src.workflow.quality_gate import validate_post_batch

    post = Post(id="test", type="image", title="公交线路新增站点", body=draft(SHORT)['body'],
                platform={"news": {"length_review": {"status": "accepted"}}})
    assert "comment_generic" not in {i.code for i in validate_post_batch([post], expected_count=1).issues}
    post.body = draft(SHORT, '乘客的时间成本还不能判断。')['body']
    assert "comment_generic" in {i.code for i in validate_post_batch([post], expected_count=1).issues}


@pytest.fixture
def serve_article(monkeypatch):
    client = httpx.Client

    def serve(url, data, charset='utf-8'):
        def handler(request):
            if str(request.url) != url:
                return httpx.Response(302, headers={'Location': url})
            return httpx.Response(200, content=data, headers={'Content-Type': 'text/html; charset=' + charset})

        def make_client(**kwargs):
            assert kwargs['trust_env'] and kwargs['verify'] and kwargs['follow_redirects']
            return client(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(httpx, 'Client', make_client)
    return serve


@pytest.mark.parametrize('final_url, expected', [
    ('https://publisher.invalid/story', '市交通局公布周末公交方案。'),
    ('https://news.google.com/read/example', ''),
])
def test_original_news_evidence_excludes_page_shell(serve_article, final_url, expected):
    serve_article(final_url, ('导航<p>频道简介</p><script>var menu = "<p>JavaScript</p>"</script>'
                              '<article><p>市交通局<b>公布</b>周末公交方案。</p></article>').encode())
    assert news._fetch_original_news_excerpt('https://news.google.com/read/example') == expected


def test_article_transport_keeps_charset_and_byte_cap(serve_article):
    url = 'https://publisher.invalid/story'
    serve_article(url, '<p>当地时间。</p>'.encode('gbk') + b' ' * 600_000 + b'<p>after cap</p>', 'gbk')
    assert news._fetch_original_news_excerpt(url) == '当地时间。'


def test_original_news_evidence_keeps_negation_in_its_own_paragraph(serve_article):
    from src.workflow.news_contracts import StageContext
    from src.workflow.news_evidence import build_evidence_bundle, review_numeric_claims

    url = 'https://publisher.invalid/story'
    serve_article(url, b'<article><p>No group has claimed responsibility</p>'
                       b'<p>At least 25 students were abducted.</p></article>')
    picked, _ = news._focus_daily_news_item(
        source('原文摘录：' + news._fetch_original_news_excerpt(url))
    )
    context = StageContext('test', 'test', 'news', 'test', 'test', 'test', pipeline_version='staged_v2')
    evidence = build_evidence_bundle(picked, snapshot=news._daily_news_context_text(picked), context=context)
    assert not review_numeric_claims('至少25名学生被绑架。', evidence)
    assert review_numeric_claims('25名学生被绑架。', evidence)


@pytest.mark.parametrize('comment', ['', '后续影响有待进一步观察，实际效果仍需后续信息明确。'])
def test_staged_evaluation_repair_changes_only_comment(monkeypatch, comment):
    from src.workflow.news_repairs import repair_draft

    calls = []

    def patch(**kwargs):
        calls.append(kwargs)
        return {'comment': COMMENT}

    fixed = repair_draft(draft(SHORT, comment), 'comment_missing' if not comment else 'comment_generic',
                         source_prompt=news._daily_news_evaluation_viewpoint_instruction('司机的劳动权益'), generate_patch=patch)
    assert fixed['body'] == draft(SHORT)['body']
    assert len(calls) == 1
    prompt = calls[0]['user_prompt']
    assert '"allowed_fields": ["comment"]' in prompt and '司机的劳动权益' in prompt and SHORT in prompt
    assert 'image_event' not in prompt and '后续影响有待进一步观察' not in prompt


def test_staged_repair_does_not_embed_a_second_copy_of_the_article():
    from src.workflow.news_repairs import repair_draft

    initial = draft(SHORT)
    patched_content = SHORT + '交通局将在周末试行。'
    result = repair_draft(initial, 'unsupported_numeric_claim', source_prompt='公交',
                          generate_patch=lambda **_: {'content': draft(patched_content, '不应覆盖评价。')['body']})
    assert result['body'] == initial['body'].replace(SHORT, patched_content)
