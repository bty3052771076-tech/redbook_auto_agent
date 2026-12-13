from types import SimpleNamespace
import pytest
from src.workflow.news_contracts import StageContext
from src.workflow.news_evidence import build_evidence_bundle, review_numeric_claims, validate_claim_refs

CONTEXT = StageContext("run", "exec", "news", "candidate", "account", "frozen", pipeline_version="staged_v2")


def evidence(text):
    return build_evidence_bundle(SimpleNamespace(url="https://example.org/report", source="report",
        seendate="2026-10-10"), snapshot=text, context=CONTEXT)


@pytest.mark.parametrize("source,claim", [
    ("The company recalled 30,000 bottles.", "该公司召回3万瓶产品。"),
    ("Three officials were injured.", "3名官员受伤。"),
    ("At least three people were injured.", "至少3人受伤。"),
    ("收入增长10%。", "收入增长10%。"),
    ("The survey ran between 8 September 2025 and 8 September 2026.", "调查覆盖2025年9月8日至2026年9月8日。"),
    ("The survey ran from September 8, 2025 to September 8, 2026.", "调查覆盖2025年9月8日至2026年9月8日。"),
    ("Usage went up 52% in the year to 2025.", "截至2025年的一年内，用量上涨52%。"),
    ("It was 105% more than the previous year.", "比前一年增加105%。"),
    ("Misleading claims about London came largely from the US in the last year.",
     "过去一年，关于伦敦的误导性说法多来自美国。"),
    ("The House passed a bill.", "众议院通过一项法案。"),
    ("A carpenter moved out of the area.", "一名木匠离开当地。"),
    ("The husband of a murdered educational assistant filed a lawsuit.", "一名遇害教育助理的丈夫提起诉讼。"),
    ("The House passed a bill with proposed limits on lawmakers' stock trading.", "众议院通过一项拟限制国会议员股票交易的法案。"),
    ("A 42-year-old carpenter moved out of the area.", "一名木匠离开当地。"),
    ("The letter is dated 22 November 2024.", "信函日期为2024年11月。"),
    ("The book will be published in October 2027.", "该书计划于2027年10月出版。"),
    ("The book is adapted from his 2025 bestseller.", "该书改编自他2025年的畅销作品。"),
    ("The book, which will be published in October 2027, is adapted from his 2025 bestseller.",
     "该书计划于2027年10月出版，改编自他2025年的畅销作品。"),
    ("He returned to the company just 11 days later.", "他11天后回归公司。"),
    ("Police said the group included 14 girls and 11 boys.", "警方称其中有14名女生、11名男生。"),
    ("The interest rate increased by a quarter percentage point.", "利率上调了0.25个百分点。"),
    ("The interest rate increased by a quarter of a percentage point.", "利率上调了四分之一个百分点。"),
    ("The target range is between 4 and 4.25%.", "目标区间为4%至4.25%。"),
    ("The coalition holds 54 of the 120 parliamentary seats.", "联盟拥有120个议席中的54席。"),
    ("The party has 46 seats.", "该党拥有46个席位。"),
    ("The survey included more than 1,400 kids.", "调查覆盖1400多名儿童。"),
    ("The survey included more than 1,400 kids under 16.", "调查覆盖1400多名未满16岁的儿童。"),
    ("Children used eight banned platforms more often.", "儿童使用八个受禁平台的频率上升。"),
    ("Children visited at least one of the banned social media sites.", "儿童访问至少一个受禁平台。"),
    ("The party wants to gain a foothold.", "该党想争取一席之地。"),
    ("The filing was published with quotes from the nearly 29,000 messages.", "聊天记录共近2.9万条。"),
    ("The filing was published with quotes from the nearly 29,000 messages.", "双方之间的消息总量近2.9万条。"),
    ("The filing was published with quotes from the nearly 29,000 messages.", "诉状引述近2.9万条聊天记录中的一部分。"),
    ("The filing was published with quotes from the nearly 29,000 messages.", "诉状援引近2.9万条聊天记录中的引文。"),
    ("The filing quotes nearly 29,000 messages.", "诉状引用近2.9万条聊天消息。"),
])
def test_equivalent_quantity_has_evidence(source, claim):
    assert review_numeric_claims(claim, evidence(source)) == []


@pytest.mark.parametrize("source,claim", [
    ("At least three people were injured.", "3人受伤。"),
    ("Three officials were injured.", "3名官员死亡。"),
    ("The husband of a murdered teacher filed a lawsuit.", "一名遇害教育助理的丈夫提起诉讼。"),
    ("公司计划裁员30人。", "公司已裁员30人。"),
    ("甲公司裁员30人，乙公司招聘30人。", "乙公司裁员30人。"),
    ("苹果公司裁员30人。微软公司招聘30人。", "微软公司裁员30人。"),
    ("苹果裁员30人。微软招聘30人。", "微软裁员30人。"),
    ("Acme laid off 30 people. Globex hired 30 people.", "Globex laid off 30 people."),
    ("事故造成3人死亡和4人受伤。", "事故造成3人受伤。"),
    ("公司于10月10日公告此事。", "事故发生于10月10日。"),
    ("收入增长10%。", "收入增长10个百分点。"),
    ("没有3名官员受伤。", "3名官员受伤。"),
    ("The survey ran between 8 September 2025 and 8 September 2026.", "调查于2025年9月8日启动。"),
    ("One survey ran from September 8, 2025 to September 8, 2026. The other ran from April 8, 2025 to April 8, 2026.",
     "调查覆盖2025年9月8日至2026年4月8日。"),
    ("The survey did not run between 8 September 2025 and 8 September 2026.", "调查覆盖2025年9月8日至2026年9月8日。"),
    ("Usage went up 52% in the year to 2025.", "截至2024年的一年内，用量上涨52%。"),
    ("Misleading claims about London came largely from the US last year.",
     "过去一年，关于伦敦的误导性说法多来自美国。"),
    ("The team received alerts during the last year of the three-year project.", "过去一年，团队收到警报。"),
    ("Studies tracked claims about London in the last year.", "过去两年，研究追踪了关于伦敦的说法。"),
    ("The House passed a bill.", "众议院仅通过一项法案。"),
    ("The survey ran between 8 September 2025 and 8 September 2026.", "调查于2025年9月启动。"),
    ("The letter is dated 22 November 2024.", "信函日期为2024年10月。"),
    ("The book will be published in October 2027.", "该书计划于2027年10月17日出版。"),
    ("The book will be published in October 2027.", "该书计划于2027年11月出版。"),
    ("The book will be published between October 2027 and December 2027.", "该书计划于2027年12月出版。"),
    ("He returned to the company just 11 days later.", "他11天后回归其他公司。"),
    ("Police said the group included 14 girls and 11 boys.", "警方称其中有14名男生、11名女生。"),
    ("The interest rate increased by a quarter percentage point.", "利率上调了0.25%。"),
    ("The target range is between 4 and 4.25%.", "目标利率为4.25%。"),
    ("One range is between 4 and 4.25%. The other is between 5 and 5.25%.", "目标区间为4%—5.25%。"),
    ("The interest rate rose from 4% to 4.25%.", "目标区间为4%至4.25%。"),
    ("The filing was published with quotes from the nearly 29,000 messages.", "诉状引用近2.9万条聊天记录。"),
    ("The filing was published with quotes from the nearly 29,000 messages.", "诉状所引近2.9万条聊天记录显示对话曾被公开。"),
    ("The filing was published with quotes from the nearly 29,000 messages.", "公开的诉状附有双方近2.9万条聊天信息的引述。"),
    ("The coalition holds 54 of the 120 parliamentary seats.", "联盟拥有54席中的120席。"),
    ("The coalition holds 54 of the 120 parliamentary seats.", "联盟共有120席。"),
    ("The coalition holds over 54 of the 120 parliamentary seats.", "联盟拥有120席中的54席。"),
    ("The survey included more than 1,400 kids.", "调查正好覆盖1400名儿童。"),
    ("The survey included more than 1,400 people.", "调查覆盖1400多名儿童。"),
    ("The survey included more than 1,400 kids under 16.", "调查覆盖1400多名14岁以下儿童。"),
    ("The survey covered eight provinces.", "调查覆盖八个受禁平台。"),
    ("A child visited one of the banned social media sites.", "儿童只能访问一个受禁平台。"),
])
def test_same_digits_do_not_prove_different_fact(source, claim):
    issues = review_numeric_claims(claim, evidence(source))
    assert issues and all(issue.clause and issue.clause in claim for issue in issues)


@pytest.mark.parametrize("claim, valid", [
    ("目标利率上调至4%至4.25%的区间。", True),
    ("目标利率上调至4.25%。", False),
    ("目标利率上调至4%至4.3%的区间。", False),
])
def test_postposed_interval_marker_keeps_rate_endpoints_together(claim, valid):
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim

    source = "The target rate increased to a range between 4 and 4.25%. GDP grew at 4.3%."
    picked = SimpleNamespace(title="", description="", content=source)
    assert (not _daily_news_has_unsupported_numeric_claim(claim, picked)) is valid
    assert (not review_numeric_claims(claim, evidence(source))) is valid


@pytest.mark.parametrize("source,claim,valid", [
    ("The central bank raised the interest rate by a quarter percentage point.",
     "美联储利率制定委员会一致投票，将基准借贷利率上调0.25个百分点。", True),
    ("The central bank raised the interest rate by a quarter percentage point.",
     "委员会尚未一致投票，将基准借贷利率上调0.25个百分点。", False),
    ("The central bank raised the interest rate by a quarter percentage point.",
     "若经济过热，委员会一致投票，将基准借贷利率上调0.25个百分点。", False),
    ("The committee will raise the interest rate by a quarter percentage point.",
     "委员会一致投票，将基准借贷利率上调0.25个百分点。", False),
    ("France classified it as a historic monument in 1978.",
     "法国于1978年将其列为历史古迹。", True),
    ("France classified it as a historic monument in 1978.",
     "法国计划于1978年将其列为历史古迹。", False),
    ("France classified it as a historic monument in 1978.",
     "一份预测报告预计，法国于1978年将其列为历史古迹。", False),
    ("France classified it as a historic monument in 2027.",
     "法国于2027年将其列为历史古迹。", False),
])
def test_explicit_completed_actions_do_not_match_future_or_tentative_numbers(source, claim, valid):
    issues = review_numeric_claims(claim, evidence(source))
    assert not issues if valid else issues and all(issue.clause in claim for issue in issues)


@pytest.mark.parametrize("source, claim, valid", [
    ("The bill would extend federal farm programs through the end of September.",
     "法案将农业项目延至9月底。", True),
    ("The bill would extend federal farm programs through the end of September.",
     "法案将农业项目延至8月底。", False),
    ("The bill would extend federal farm programs for nine months.",
     "法案将农业项目延至9月底。", False),
    ("The House approved a narrowly-tailored stopgap measure.",
     "众议院通过一项临时拨款案。", True),
    ("The House approved a narrowly-tailored stopgap measure.",
     "众议院共通过两项临时拨款案。", False),
    ("The House approved a defense bill.",
     "众议院通过一项临时拨款案。", False),
])
def test_month_end_and_stopgap_keep_their_own_meaning(source, claim, valid):
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim

    picked = SimpleNamespace(title="", description="", content=source)
    assert (not _daily_news_has_unsupported_numeric_claim(claim, picked)) is valid
    assert (not review_numeric_claims(claim, evidence(source))) is valid


def test_proposed_month_end_is_not_already_in_effect():
    source = "The bill would extend federal farm programs through the end of September."
    assert review_numeric_claims("农业项目已经延期至9月底。", evidence(source))


@pytest.mark.parametrize("source, claim, valid", [
    ("Almost 30% of children had a social media account shut down.",
     "近30%的儿童有社交媒体账号被关停。", True),
    ("Almost 30% of children had a social media account shut down.",
     "近30%的儿童账号被关停。", False),
    ("Almost 30% of children's accounts were shut down.",
     "近30%的儿童账号被关停。", True),
    ("Almost 30% of children's accounts were shut down.",
     "近30%的儿童有账号被关停。", False),
])
def test_account_share_cannot_be_substituted_for_share_of_children(source, claim, valid):
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim

    picked = SimpleNamespace(title="", description="", content=source)
    assert (not _daily_news_has_unsupported_numeric_claim(claim, picked)) is valid
    assert (not review_numeric_claims(claim, evidence(source))) is valid


@pytest.mark.parametrize("source, claim, valid", [
    ("False claims disproportionately came from the US.", "虚假说法主要来自美国。", False),
    ("False claims disproportionately came from the US.", "来自美国的虚假说法比例偏高。", True),
    ("False claims came largely from the US.", "虚假说法主要来自美国。", True),
    ("Most false claims came from the United States.", "虚假说法大多来自美国。", True),
    ("Most false claims did not come from the US.", "虚假说法大多来自美国。", False),
    ("False claims came mostly from Britain. The US share was high.", "虚假说法主要来自美国。", False),
    ("False claims disproportionately came from the US. 82% of online posts were on X.", "虚假说法主要来自美国。", False),
    ("60% of the false claims came from the United States.", "虚假说法主要来自美国。", True),
    ("47.9% of the false claims came from the United States.", "虚假说法主要来自美国。", False),
    ("Up to 60% of the false claims came from the United States.", "虚假说法主要来自美国。", False),
    ("60% of the false claims did not come from the United States.", "虚假说法主要来自美国。", False),
])
def test_relative_overrepresentation_does_not_establish_dominant_origin(source, claim, valid):
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim

    picked = SimpleNamespace(title="", description="", content=source)
    assert (not _daily_news_has_unsupported_numeric_claim(claim, picked)) is valid
    assert (not review_numeric_claims(claim, evidence(source))) is valid


def test_reference_requires_exact_snapshot_span():
    bundle = evidence("公司召回30000瓶产品。")
    assert not validate_claim_refs([{"start":0,"end":2,"quote":"公司"}], bundle)
    assert validate_claim_refs([{"start":0,"end":2,"quote":"政府"}], bundle)
    assert validate_claim_refs([{"start":-1,"end":2,"quote":"公司"}], bundle)


@pytest.mark.parametrize("source,equivalent,wrong", [
    ("The coalition holds 54 of the 120 parliamentary seats.", "联盟在120席中拥有54席。", "联盟在120席中拥有55席。"),
    ("Use increased on eight banned platforms.", "八个受限平台的使用增加。", "九个受限平台的使用增加。"),
    ("The incident injured 27 others.", "另有27人受伤。", "另有28人受伤。"),
    ("Up to half a million passengers were affected.", "最多50万名乘客受到影响。", "50万名乘客受到影响。"),
    ("About 15,000 passengers were affected.", "约1.5万名乘客受影响。", "约15万名乘客受影响。"),
    ("Output rose in October.", "10月产量上升。", "产量上升持续10个月。"),
    ("Output rose for 10 months.", "产量上升持续10个月。", "10月产量上升。"),
    ("Output rose in September.", "9月产量上升。", "10月产量上升。"),
    ("Output may rise.", "产量或将上升。", "5月产量或将上升。"),
    ("They decided to march.", "他们决定游行。", "他们决定3月游行。"),
    ("Protesters Gather to March Against Cuts", "抗议者集会。", "抗议者3月集会。"),
    ("统计涉及1，200万人。", "统计涉及1200万人。", "统计涉及200万人。"),
    ("去年5月完成。", "去年 5月完成。", "今年5月完成。"),
    ("统计涉及1,200万人。", "统计涉及1200万人。", "统计涉及200万人。"),
    ("Four killed in an accident.", "4人死亡。", "5人死亡。"),
    ("It was the largest exchange in this war.", "这是规模最大的一次交换。", "只进行过一次交换。"),
    ("They announced an exchange.", "双方宣布交换。", "这是规模最大的一次交换。"),
    ("The incident injured at least 27 others.", "另有至少27人受伤。", "另有27人受伤。"),
    ("They counted 27 others.", "数量未注明单位。", "他们统计了27人。"),
    ("Use increased on eight banned platforms.", "八个受禁社交平台的使用增加。", "九个受禁社交平台的使用增加。"),
    ("Children visited at least one of the banned social media sites.", "儿童访问至少一个受禁网站。", "儿童访问至少两个受禁网站。"),
    ("The committee voted to raise the benchmark rate to a range between 4 and 4.25%.",
     "利率制定委员会一致投票，将基准借款利率调至4%至4.25%。", "利率制定委员会一致投票，将基准借款利率调至4%至4.3%。"),
    ("A key commitment in the deal is to establish an inquiry.", "一项关键承诺是展开调查。", "协议只有一项关键承诺。"),
    ("The committee voted to raise the benchmark rate by a quarter percentage point, to a range between 4 and 4.25%.",
     "委员会把基准利率上调0.25个百分点至4%至4.25%。", "委员会把基准利率上调0.25个百分点至4.25%。"),
    ("The interest rate rose from 4% to 4.25%.", "利率从4%升至4.25%。", "利率上调至4%至4.25%。"),
])
def test_bilingual_alternates_preserve_quantity_and_scope(source, equivalent, wrong):
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim

    picked = SimpleNamespace(content=source)
    assert not _daily_news_has_unsupported_numeric_claim(equivalent, picked)
    assert _daily_news_has_unsupported_numeric_claim(wrong, picked)
    assert not review_numeric_claims(equivalent, evidence(source))
    assert review_numeric_claims(wrong, evidence(source))


@pytest.mark.parametrize("source,correct,wrong", [
    ("They backed a resolution on Thursday.", "通过一项决议。", "只通过一项决议。"),
    ("They approved a spending package.", "通过一项支出方案。", "通过两项支出方案。"),
    ("In their final year.", "在最后一年。", "持续一年。"),
    ("The treaty is set to expire on 12 December.", "条约将于12月12日到期。", "条约已于12月12日到期。"),
    ("About 95% have become not only illegal but costly.", "约95%变为非法。", "95%变为非法。"),
    ("At least 37.5% were affected.", "至少37.5%受影响。", "37.5%受影响。"),
    ("A 19-year-old left one person dead and wounded another at a centre.", "造成一人死亡、另一人受伤。", "造成一人死亡、两人受伤。"),
])
def test_bilingual_quantity_bounds(source, correct, wrong):
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim

    picked = SimpleNamespace(content=source)
    assert not _daily_news_has_unsupported_numeric_claim(correct, picked)
    assert not review_numeric_claims(correct, evidence(source))
    assert review_numeric_claims(wrong, evidence(source))


def test_bilingual_false_friends_remain_unsupported():
    assert review_numeric_claims("通过一项决议。", evidence("They hope for a resolution to the dispute."))
    assert review_numeric_claims("约95%受影响。", evidence("About 95% were not affected."))
    assert review_numeric_claims("造成一人死亡、另一人受伤。", evidence(
        "Police denied the incident left one person dead and wounded another in the city."))
    assert review_numeric_claims("造成一人死亡、另一人受伤。", evidence(
        "It left one person dead and wounded another 12 people."))


def test_aggregate_casualties_do_not_support_either_component():
    report = evidence("The shelling of two towns in September left at least 62 civilians dead or wounded.")
    for text in ("9月两座城镇遭到炮击。", "造成至少62名平民死伤。", "至少62名平民死亡或受伤。"):
        assert not review_numeric_claims(text, report)
    for text in ("9月三座城镇遭到炮击。", "至少62人死亡。", "至少62人受伤。", "造成62名平民死伤。"):
        assert review_numeric_claims(text, report)
    assert review_numeric_claims("至少62人死伤。", evidence("At least 62 civilians were injured."))


def test_pair_of_ceasefires_is_not_a_generic_quantity():
    report = evidence("He backed a pair of holiday ceasefires.")
    assert not review_numeric_claims("他支持两项节日期间停火安排。", report)
    assert review_numeric_claims("他支持三项停火安排。", report)
    assert review_numeric_claims("他支持两项停火安排。", evidence("He backed a pair of agreements."))


def test_paired_casualty_counts_remain_bound_to_their_roles():
    source = "The incident killed 11 people and injured 27 others."
    bundle = evidence(source)
    assert not review_numeric_claims("杀害11人、致27人受伤。", bundle)
    assert not review_numeric_claims("27人受伤。", bundle)
    for claim in ("杀害27人、致11人受伤。", "11人受伤。", "27人死亡。"):
        assert review_numeric_claims(claim, bundle)
    assert review_numeric_claims("27人受伤。", evidence("Police denied the incident killed 11 people and injured 27 others."))
    report = "The incident left 20 people dead and 11 injured."
    assert not review_numeric_claims("事故造成20人死亡、11人受伤。", evidence(report))
    assert review_numeric_claims("事故造成11人死亡、20人受伤。", evidence(report))
    assert review_numeric_claims("11人受伤。", evidence("Police denied " + report))
    separate = evidence("甲公司3人死亡、5人受伤。乙公司1人死亡、2人受伤。")
    assert review_numeric_claims("甲公司3人死亡、2人受伤。", separate)
    assert review_numeric_claims("甲公司3人死亡、2人受伤。", evidence("甲公司3人死亡、5人受伤。乙公司2人受伤。"))
    historical = "官方于2020年将其列为重大事故：3人死亡、5人受伤。"
    assert not review_numeric_claims(historical, evidence(historical))


def test_legacy_gate_also_rejects_message_corpus_as_quoted_count():
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim, _daily_news_numeric_claims

    picked = SimpleNamespace(content="The filing was published with quotes from the nearly 29,000 messages.")
    claim = "诉状引用近2.9万条聊天记录。"
    unsupported = _daily_news_numeric_claims(claim) - _daily_news_numeric_claims(picked.content)
    assert ("2.9E+4", "quoted_message", "approx") in unsupported
    assert _daily_news_has_unsupported_numeric_claim(claim, picked)
    assert not _daily_news_has_unsupported_numeric_claim("消息总量近2.9万条；诉状只摘引了部分消息。", picked)
