from types import SimpleNamespace
import pytest
from src.workflow.news_contracts import StageContext
from src.workflow.news_evidence import build_evidence_bundle, review_numeric_claims, validate_claim_refs

CONTEXT = StageContext("run", "exec", "news", "candidate", "account", "frozen", pipeline_version="staged_v2")


def evidence(text):
    return build_evidence_bundle(SimpleNamespace(url="https://example.org/report", source="report",
        seendate="2026-10-10"), snapshot=text, context=CONTEXT)


@pytest.mark.parametrize("source,claim,wrong", [
    ("More than two million documents were released.", "公开了逾两百万份文件。", "公开了两百万份文件。"),
    ("At least 20,000 files were released.", "公开至少2万份档案。", "公开至少2亿份档案。"),
    ("A two-thirds majority vote is required.", "需三分之二多数票通过。", "需二分之一多数票通过。"),
    ("须经四分之三多数同意。", "须经四分之三多数同意。", "须经三分之二多数同意。"),
    ("首都部署逾1.5万警员。", "部署超过1.5万警力。", "部署1.5万警员。"),
    ("当地有2万学生。", "有2万学生。", "有2万警员。"),
    ("部署2万警员。", "当地部署2万警员。", "当地有2万学生。"),
    ("设备长 1450mm。", "设备长1450毫米。", "设备长1450厘米。"),
    ("设备长21厘米。", "长21cm。", "长21毫米。"),
    ("业主私自将100毫米的管道改为45毫米。", "管道由100毫米改为45毫米。", "管道被改为45厘米。"),
    ("公司计划将50毫米的管道改为25毫米。", "公司计划将管道改为25毫米。", "公司已把管道改为25毫米。"),
    ("市议会定于18日15时投票。", "市议会将于18日15时投票。", "市议会已于18日15时投票。"),
    ("媒体18日报道，市议会定于18日15时投票。", "定于18日15时投票。", "已于18日15时投票。"),
    ("The first phone call came in 1998. They met in 2001.", "首次通话发生于1998年。", "首次通话发生于2001年。"),
    ("She won a separate case in 2014. Another trial began in 2017.",
     "法院另在2014年判她胜诉。", "法院另在2017年判她胜诉。"),
])
def test_quantities_keep_scale_and_people(source, claim, wrong):
    assert not review_numeric_claims(claim, evidence(source))
    assert review_numeric_claims(wrong, evidence(source))


@pytest.mark.parametrize("source,claim,wrong", [
    ("启动速度进一步提升了多达43%、内存占用减少了多达30%。", "启动速度提升多达43%。", "启动速度提升多达30%。"),
    ("启动速度提升43%、内存占用减少30%。", "内存占用下降30%。", "内存占用增加30%。"),
    ("财年研发投入同比增长17%，销售费用增长27%。", "研发投入增长17%。", "研发投入增长27%。"),
    ("较上月上升3个百分点。比上月上升0.2个百分点。", "较上月上升0.2个百分点。", "较上月上升0.8个百分点。"),
    ("公开版加载需要 8.5 秒，预览版仅 2.1 秒。", "公开版加载需8.5秒。", "公开版加载需2.1秒。"),
    ("公开版用时8.5秒，预览版仅需2.1秒。", "预览版为2.1秒。", "预览版为8.5秒。"),
])
def test_event_measurements_keep_metric_and_direction(source, claim, wrong):
    assert not review_numeric_claims(claim, evidence(source))
    assert review_numeric_claims(wrong, evidence(source))


@pytest.mark.parametrize("source,claim,wrong", [
    ("自 11 月更新起出现异常。", "自11月更新起出现异常。", "自12月更新起出现异常。"),
    ("12 月 16 日发布更新。", "12月16日发布更新。", "12月15日发布更新。"),
    ("2026 年 12 月 16 日发布更新。", "2026年12月16日发布更新。", "2025年12月16日发布更新。"),
    ("At least 50 miners were trapped.", "至少50名矿工被困。", "50名矿工被困。"),
    ("At least 50 miners were trapped.", "至少50名矿工被困。", "至少50名消防员被困。"),
    ("Signs were created for 100 artificial intelligence terms.", "为100个AI术语设计了手势。", "为101个AI术语设计了手势。"),
    ("100 new AI terms were added.", "新增100个人工智能术语。", "新增100个席位。"),
    ("This is a scenario.", "这是一个假设情境。", "共有一个假设情境。"),
    ("Four UN peacekeepers were killed. 12 peacekeepers were wounded.",
     "4名联合国维和人员死亡，12名维和人员受伤。", "12名维和人员死亡，4名维和人员受伤。"),
    ("Four peacekeepers from Nepal were killed.", "4名尼泊尔籍维和人员死亡。", "4名囚犯死亡。"),
    ("More than 700 prisoners were released.", "逾700名囚犯获释。", "700名囚犯获释。"),
    ("At least 10 political prisoners were released.", "至少10名政治犯获释。", "至少11名政治犯获释。"),
    ("A bus driver was assaulted.", "一名公交车司机遭袭。", "一名摩托车手遭袭。"),
    ("A motorcyclist had an accident.", "一名骑摩托车者发生事故。", "两名骑摩托车者发生事故。"),
])
def test_counted_roles_and_calendar_spacing(source, claim, wrong):
    report = evidence(source)
    assert not review_numeric_claims(claim, report)
    assert review_numeric_claims(wrong, report)


@pytest.mark.parametrize("source,claim,wrong", [
    ("The protest took place in January.", "抗议发生在一月。", "抗议持续一个月。"),
    ("The protest took place in January.", "抗议发生在一月。", "抗议发生在明年一月。"),
    ("He was arrested on 3 October.", "他于十月三日被捕。", "他于十月十三日被捕。"),
    ("It opened on 21 November.", "十一月二十一日开放。", "十一月二日开放。"),
    ("He will be sentenced in January.", "他将于一月接受量刑。", "他已于一月接受量刑。"),
    ("代表出席二十国集团领导人第二十一次峰会。", "代表在二十国集团领导人第二十一次峰会发言。",
     "代表在二十国集团领导人第十二次峰会发言。"),
    ("Four UN peacekeepers were killed. Twelve Nepalese peacekeepers were wounded.",
     "四名维和人员死亡，十二名尼泊尔维和人员受伤。", "十二名维和人员死亡，四名维和人员受伤。"),
    ("The president vetoed a bill that would require the government to disclose files.",
     "总统否决了一项原本将要求政府公开档案的法案。", "总统否决了两项原本将要求政府公开档案的法案。"),
    ("The officer faces two murder charges.", "他面临两项谋杀指控。", "他面临三项谋杀指控。"),
    ("He shot the victim eight times.", "他向受害者开枪八次。", "他向受害者开枪九次。"),
    ("The deal has a 1:20 ratio.", "按1:20比例合并。", "交易在1:20开始。"),
    ("As many as 60 other people were missing.", "另有最多六十人失踪。", "另有六十人失踪。"),
    ("The town lies about 320km from the city.", "距该市约三百二十公里。", "距该市320公里。"),
    ("The mine has only one entrance.", "矿井只有一个入口。", "矿井有两个入口。"),
    ("A decision is expected by March 2028.", "预计最迟于2028年3月作出决定。", "已于2028年3月作出决定。"),
    ("A decision is expected by March 2028.", "预计于2028年3月前作出决定。", "预计于2028年3月作出决定。"),
    ("She plans to return between 25 and 27 December.", "她计划于12月25日至27日返回。", "她计划于12月24日至27日返回。"),
    ("She plans to return between 25 and 27 December.", "她计划于12月25日至27日返回。", "她已于12月25日至27日返回。"),
])
def test_wire_translations_keep_units_and_context(source, claim, wrong):
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim
    report = evidence(source)
    assert not _daily_news_has_unsupported_numeric_claim(claim, SimpleNamespace(content=source))
    assert not review_numeric_claims(claim, report)
    assert review_numeric_claims(wrong, report)


@pytest.mark.parametrize("source,claim,wrong", [
    ("GB200 单柜需要120kW。", "GB200单柜需要120千瓦。", "GB200单柜需要120千瓦时。"),
    ("该机柜接近150 kW。", "机柜接近150千瓦。", "机柜需要150千瓦。"),
    ("用电量为50kWh。", "用电量50千瓦时。", "机柜功率50千瓦。"),
    ("消耗50千瓦时。", "消耗50kWh。", "消耗50kW。"),
    ("单柜20到25kW，试验组从19起。", "单柜20至25千瓦。", "单柜19至25千瓦。"),
    ("单柜20到25kW。", "单柜20至25千瓦。", "单柜为25千瓦。"),
    ("up to 100 kW", "最多100千瓦。", "额定功率100千瓦。"),
    ("A nine kilowatt hour battery.", "电池容量为9千瓦时。", "电池功率为9千瓦。"),
    ("It stores nine kilowatt-hours.", "储能9千瓦时。", "功率为9千瓦。"),
    ("The unit needs nine kilowatts.", "功率9千瓦。", "用电9千瓦时。"),
])
def test_power_does_not_borrow_energy_or_a_range_endpoint(source, claim, wrong):
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim
    assert not _daily_news_has_unsupported_numeric_claim(claim, SimpleNamespace(content=source))
    assert not review_numeric_claims(claim, evidence(source))
    assert review_numeric_claims(wrong, evidence(source))


def test_english_action_marker_and_discrete_dates():
    from src.workflow.create_post import _daily_news_content_is_unsupported, _daily_news_numeric_claims

    source = SimpleNamespace(content="Both parties deny targeting civilians in their military actions.")
    assert not _daily_news_content_is_unsupported("双方均否认在军事行动中袭击平民。", source)
    assert _daily_news_content_is_unsupported("对伊朗发起军事行动。", source)
    assert _daily_news_content_is_unsupported("已采取军事行动。", SimpleNamespace(content="A military band played."))
    assert not any(unit == "month_day_range" for _, unit, _ in _daily_news_numeric_claims("On 25 and 27 December."))


def test_software_switch_headline_requires_both_names_and_action():
    from src.workflow.create_post import _daily_news_title_has_bad_language, _verified_short_headline
    detail = "微软团队重构XBOX应用。新版界面改用第三方的GPUI框架。"
    short = "微软XBOX应用转用GPUI"
    assert not _daily_news_title_has_bad_language(short, evidence=detail)
    assert not _daily_news_title_has_bad_language(short, evidence=(
        "微软使用Rust重构XBOX PC应用，已邀请部分成员体验。媒体挖掘发现，重构版未采用WinUI，而使用第三方的GPUI。"))
    assert _daily_news_title_has_bad_language(short, evidence="微软重写XBOX应用。团队改用其他框架。")
    assert _daily_news_title_has_bad_language(short, evidence="微软重写XBOX应用。团队否认改用GPUI框架。")
    assert _daily_news_title_has_bad_language(short, evidence="XBOX应用正测试，其他软件改用GPUI。")
    assert _daily_news_title_has_bad_language(short, evidence="XBOX应用不会改用GPUI。")
    assert _daily_news_title_has_bad_language(short, evidence="微软重写XBOX应用。其他产品使用GPUI框架。")
    draft = dict(title="微软XBOX应用Rust重写改用GPUI", short_title=short,
                 body=f"内容：{detail}\n\n评价：新版加载提速直接影响玩家等待时间。\n\n日期：2026-12-17\n\n来源：技术报道")
    assert _verified_short_headline(draft, "微软介绍应用重写", "") == short


def test_market_scope_is_not_global():
    from src.workflow.create_post import _daily_news_quality_issue
    body = ("内容：旅行版计划于明年在欧洲上市，目前暂无国内上市计划。厂商表示首批新车将以海外市场为主。"
            "\n\n评价：对于国内消费者而言，海外市场的新车供应并不代表可以在本地购买。"
            "\n\n日期：2026-12-17\n\n来源：媒体")
    assert _daily_news_quality_issue("厂商称旅行版明年暂不上市", body) == "headline_overclaim"
    assert _daily_news_quality_issue("厂商称旅行版国内暂不上市", body) != "headline_overclaim"
    assert _daily_news_quality_issue("厂商称旅行版明年在欧洲上市", body) != "headline_overclaim"


def test_headline_scope_repair_requires_matched_source():
    from src.workflow.create_post import _verified_short_headline
    draft = dict(title="厂商称旅行版明年暂不上市",
                 body="内容：厂商称旅行版国内暂无上市计划，但已计划明年在欧洲上市。"
                      "\n\n评价：消费者需要区分国内与海外市场供应。\n\n日期：2026-12-17\n\n来源：媒体")
    assert not _verified_short_headline(draft, "厂商回应上市时间", "")
    assert _verified_short_headline(draft, "旅行版明年国内暂不上市，先去欧洲", "") == "厂商称旅行版明年国内暂不上市"


def test_quantity_scopes_in_translated_news():
    from src.workflow.create_post import _daily_news_comment_is_unsupported
    item = SimpleNamespace(content="研究团队正在测试照护传感器。")
    assert not _daily_news_comment_is_unsupported("照护者多了一项判断是否需要就医的参考。", item)
    assert _daily_news_comment_is_unsupported("团队只进行了一项研究。", item)
    assert _daily_news_comment_is_unsupported("他们多了两项研究。", item)
    shots = evidence("They say he shot Smith, a nurse, eight times during the event.")
    assert not review_numeric_claims("他向受害者开枪八次。", shots)
    assert review_numeric_claims("他向受害者开枪八次。", evidence("He fired at least eight times."))
    assert review_numeric_claims("他通话八次。", shots)
    patrol = evidence("Four UN peacekeepers were killed. Twelve peacekeepers were wounded.")
    assert not review_numeric_claims("维和人员遭袭，四人死亡。", patrol)
    assert review_numeric_claims("维和人员遭袭，四人受伤。", patrol)
    assert review_numeric_claims("维和人员和记者遭袭，四人死亡。", patrol)
    assert review_numeric_claims("四名囚犯被维和人员杀害。", patrol)


def test_player_caption_does_not_control_reported_charges():
    record = evidence('This video cannot be played "He will face consequences" - Officials say a man faces two murder charges.')
    assert not review_numeric_claims("他面临两项谋杀指控。", record)
    assert review_numeric_claims("他面临三项谋杀指控。", record)
    assert review_numeric_claims("他面临两项谋杀指控。", evidence(
        'This video cannot be played "He faces two murder charges" - Officials deny the allegation.'))
    assert review_numeric_claims("他面临两项谋杀指控。", evidence(
        'This video cannot be played "Officials comment" - He will face two murder charges.'))


def test_attributed_charge_counts():
    record = evidence("Prosecutors say a man faces two murder charges.")
    assert not review_numeric_claims("检方指控他在该案中犯有两项谋杀罪。", record)
    for wrong in ("检方指控他犯有三项谋杀罪。", "法院判决他犯有两项谋杀罪。",
                  "检方指控他盗窃并已判决两项谋杀罪成立。", "他承认犯有两项谋杀罪。"):
        assert review_numeric_claims(wrong, record)
    assert review_numeric_claims("检方指控他犯有两项谋杀罪。", evidence("He faces two robbery charges."))


def test_domestic_plan_scoped_to_model():
    record = evidence("厂商确认 NX 07 旅行版明年国内暂不上市，优先面向海外市场。\n"
                      "NX 07 旅行版计划于明年欧洲上市。考虑到国内旅行车市场仍在发展，2027 年内 暂无上市计划。")
    assert not review_numeric_claims("厂商称，NX 07旅行版2027年内暂无国内上市计划。", record)
    for wrong in ("NX 07旅行版2027年内暂无欧洲上市计划。", "NX 07旅行版2027年国内上市。",
                  "NX 08旅行版2027年内暂无国内上市计划。", "NX 07旅行版2028年内暂无国内上市计划。",
                  "NX 07旅行版2027年内暂无国内裁员计划。"):
        assert review_numeric_claims(wrong, record)
    assert review_numeric_claims("NX 07旅行版2027年内暂无国内上市计划。",
        evidence("NX 07 旅行版明年国内暂不上市。另一款 NX 08 考虑到国内市场仍在发展，2027 年内 暂无上市计划。"))


def test_case_year_binding():
    record = evidence("She won the judgement in 2024 based on an earlier complaint. She won a separate case in 2023.")
    copy = "陪审团于2024年判被告承担诽谤责任，另在2023年判他承担其他责任。"
    assert not review_numeric_claims(copy, record)
    assert review_numeric_claims(copy.replace("2024", "2023"), record)
    assert review_numeric_claims(copy.replace("2023", "2024"), record)


def test_version_duration_contrasts():
    record = evidence("当前公开版到达主屏幕需要 10.7 秒，而重构预览版仅 1.7 秒。")
    copy = "重构版初始加载速度提升；官方实测主屏加载为1.7秒，公开版为10.7秒。"
    assert not review_numeric_claims(copy, record)
    assert review_numeric_claims(copy.replace("1.7秒", "10.7秒"), record)
    assert review_numeric_claims(copy.replace("10.7秒", "1.7秒"), record)
    assert not review_numeric_claims("重构版初始加载速度提升；官方实测公开版加载为10.7秒。", record)


def test_role_requires_exact_modifier_and_plans_retain_negation():
    patrol = evidence("Four UN peacekeepers were killed.")
    assert review_numeric_claims("四名囚犯遭维和人员杀害。", patrol)
    assert review_numeric_claims("四名记者与维和人员死亡。", patrol)
    assert not review_numeric_claims("四名联合国维和人员死亡。", patrol)
    assert review_numeric_claims("2027年计划上市。", evidence("2027年暂无上市计划。"))
    assert review_numeric_claims("2027年暂无上市计划。", evidence("2027年计划上市。"))


def test_adjacent_date_and_forecast():
    report = evidence("在此之前，2026年11月26日，欧盟理事会已发布公告。")
    assert not review_numeric_claims("欧盟理事会已于2026年11月26日发布公告。", report)
    assert review_numeric_claims("事故发生于2026年11月26日。", report)
    assert review_numeric_claims("欧盟理事会于2026年11月25日公告。", report)
    assert review_numeric_claims("理事会于11月26日公告。", evidence("事故发生于11月26日，理事会发布公告。"))
    wire = evidence("中新网 北京12月16日电  2026年12月14日，中国商务部发布公告。")
    assert not review_numeric_claims("商务部于2026年12月14日发布公告。", wire)
    assert review_numeric_claims("商务部于12月16日发布公告。", wire)
    report = evidence("《年度报告》预计，全年入境游客达208万人次。")
    assert not review_numeric_claims("年度报告预计全年入境游客人数将达208万人次。", report)
    assert review_numeric_claims("全年入境游客达208万人次。", report)
    assert review_numeric_claims("年度报告预计全年入境游客达208万人次。", evidence("全年入境游客达208万人次。"))


def test_scheduled_exhibition_date_preserves_future_action():
    report = evidence("在当地时间 2027 年 1 月 5 日开幕的 CES 2027 展览会中，新款厨电即将亮相。")
    assert not review_numeric_claims("厨电将于2027年1月5日开幕的CES 2027展览会上亮相。", report)
    assert review_numeric_claims("厨电已于2027年1月5日在CES 2027展览会上亮相。", report)
    assert review_numeric_claims("厨电将于2027年1月6日开幕的CES 2027展览会上亮相。", report)


def test_future_weather_window_is_a_forecast_not_an_observed_period():
    report = evidence("未来三天，受冷空气影响，多地气温将下降。")
    assert not review_numeric_claims("预计未来三天冷空气将影响多地。", report)
    assert review_numeric_claims("过去三天气温已经下降。", report)
    assert review_numeric_claims("预计未来四天冷空气将影响多地。", report)
    assert review_numeric_claims("预计未来三天冷空气将影响多地。", evidence("过去三天，受冷空气影响。"))


def test_parenthetical_forecast_dates_keep_their_window_and_event():
    report = evidence("未来三天（12月17日至19日），多地将有雨雪。未来三天，多地将再迎一次大范围雨雪。")
    assert not review_numeric_claims("未来三天（12月17日至19日），多地将再迎一次大范围雨雪。", report)
    assert review_numeric_claims("未来三天（12月18日至20日），多地将再迎一次大范围雨雪。", report)
    assert review_numeric_claims("过去三天，多地出现一次大范围雨雪。", report)


def test_decimal_numbers_are_not_list_markers():
    from src.workflow.create_post import _daily_news_story_lines
    report = "投资组合市值下降 18.52 万亿元，另一指数下跌 2.6%，软件版本 3.1 已发布。"
    assert _daily_news_story_lines(report) == [report]
    assert _daily_news_story_lines("1. 首项新闻完整标题 2. 次项新闻完整标题") == [
        "首项新闻完整标题", "次项新闻完整标题"]


@pytest.mark.parametrize("source,claim,wrong", [
    ("市值蒸发了 18.1 万亿美元。", "市值缩水18.1万亿美元。", "市值蒸发18万亿美元。"),
    ("市值蒸发了 18.1 万亿美元。", "市值缩水18.1万亿美元。", "市值增长18.1万亿美元。"),
    ("投资金额为约 3.12 亿港元。", "投资约31200万港币。", "投资31200万港币。"),
    ("投资金额为约 3.12 亿港元。", "投资约31200万港币。", "投资约3.12亿美元。"),
    ("The loss reached 2.15 billion US dollars.", "亏损21.5亿美元。", "亏损2.15亿美元。"),
    ("The loss was at least US$2 million.", "损失至少200万美元。", "损失200万美元。"),
    ("售价为 211,800 日元。", "售价211800日元。", "售价211800元。"),
    ("售价为 $100.", "售价为$100。", "售价为100美元。"),
    ("US$83m was awarded.", "获赔8300万美元。", "获赔83美元。"),
    ("A $83m judgement.", "判赔$83000000。", "判赔8300万美元。"),
    ("The price is £1.75bn.", "售价17.5亿英镑。", "售价175万英镑。"),
    ("The investment was €13M.", "投资1300万欧元。", "投资13欧元。"),
    ("双方将成立一家 资本总额达 18 亿欧元 （注：约合 129.28 亿元人民币） 的电动汽车合资公司。",
     "双方将成立一家资本总额达18亿欧元的电动汽车合资公司。", "双方已成立一家资本总额达18亿欧元的电动汽车合资公司。"),
    ("预计投资20亿元。", "预计投资20亿元。", "已投资20亿元。"),
])
def test_amount_evidence(source, claim, wrong):
    report = evidence(source)
    assert not review_numeric_claims(claim, report)
    assert review_numeric_claims(wrong, report)


def test_monetary_bounds_with_verbs():
    report = evidence("科技股蒸发了约 12 万亿美元。")
    assert not review_numeric_claims("科技股约蒸发12万亿美元。", report)
    assert review_numeric_claims("科技股蒸发12万亿美元。", report)
    report = evidence("这项计划的总耗资可能达到 100 亿欧元 （约合721亿元人民币） 左右。")
    assert not review_numeric_claims("计划总耗资可能达100亿欧元左右。", report)
    for wrong in ("耗资达100亿欧元。", "可能达到100亿欧元。", "耗资达到100亿欧元左右。"):
        assert review_numeric_claims(wrong, report)


def test_exchange_ordinal():
    for sentence in ("Tuesday's swap - the 78th, according to the parties.", "It was the 78th prisoner swap."):
        report = evidence(sentence)
        assert not review_numeric_claims("这是第78次交换。", report)
        for wrong in ("共交换78人。", "这是第78次会面。", "这是第79次交换。", "交换了78次。"):
            assert review_numeric_claims(wrong, report)
    assert review_numeric_claims("这是第78次交换。", evidence("This was the 78th conference."))
    assert review_numeric_claims("这是第21次交换。", evidence("This was the 21th swap."))
    assert not review_numeric_claims("一名数学家声称解决了难题。", evidence("A mathematician claimed to have solved it."))


def test_known_disposal():
    report = evidence("2022年，该公司调整品牌定位。")
    assert not review_numeric_claims("该公司于2022年正式将品牌定位从区域改为全国。", report)
    assert review_numeric_claims("该公司原计划在2022年将品牌定位从区域改为全国。", report)
    assert review_numeric_claims("该公司将于2022年调整品牌定位。", report)


def test_article_amount_precedes_rounded_title():
    from src.workflow.create_post import (_daily_news_has_unsupported_numeric_claim,
        _daily_news_quality_issue, _daily_news_numeric_claims)
    item = SimpleNamespace(title="全球组合市值蒸发18万亿美元", content="报告称组合市值蒸发18.1万亿美元。")
    assert _daily_news_has_unsupported_numeric_claim(item.title, item)
    assert not _daily_news_has_unsupported_numeric_claim(item.content, item)
    assert _daily_news_quality_issue(item.title, "内容：\n" + item.content) == "headline_overclaim"
    assert _daily_news_quality_issue("全球组合市值蒸发18.1万亿", "内容：\n" + item.content) == "headline_overclaim"
    assert _daily_news_numeric_claims("售价211,800日元") == {("211800", "money:JPY", "exact")}
    arrest = evidence("警方随后逮捕了第二名嫌疑人。")
    assert not review_numeric_claims("第二名嫌疑人也被捕。", arrest)
    assert review_numeric_claims("两名嫌疑人也被捕。", arrest)


@pytest.mark.parametrize("source,claim,wrong", [
    ('公司将投资约2.35亿美元。', '公司拟投资约2.35亿美元。', '公司已投资约2.35亿美元。'),
    ('Surplus reached HK$355 million.', '盈余达3.55亿港元。', '盈余达3.55亿元。'),
    ('净利润约增至1250万元。', '净利润约为1250万元。', '净利润为1250万元。'),
    ('门票售价为12,500日元。', '门票定价12500日元。', '门票定价1250日元。'),
    ('公司上半年亏损2700万美元。', '该公司亏损2700万美元。', '该公司盈利2700万美元。'),
    ('A total of 1.2 million euros was allocated.', '共拨出120万欧元。', '共拨出120万美元。'),
    ('初步估算将投入3亿元左右。', '拟投入约3亿元。', '已投入约3亿元。'),
    ('Losses totaled 13 billion dollars.', '损失达130亿dollars。', '损失达130亿美元。'),
    ('The company lost 1.3 billion US dollars.', '公司损失13亿美元。', '公司盈利13亿美元。'),
    ('两家分部共招聘50人。', '招聘50人。', '裁员50人。'),
    ('至少35名工人受伤。', '至少35名工人受伤。', '35名工人死亡。'),
    ('A doctor was freed.', '一名医生获释。', '一名律师获释。'),
    ('No more than 15 people took part.', '最多15人参加。', '至少15人参加。'),
    ('事故造成7人死亡，13人受伤。', '事故致7人死亡，13人受伤。', '事故致13人死亡，7人受伤。'),
    ('A spokesperson said the service would resume in June.', '有发言人称该服务6月恢复。', '有发言人称该服务5月恢复。'),
    ('The commission expects a loss of 10 million USD.', '委员会预计亏损1000万美元。', '委员会已亏损1000万美元。'),
    ('11月30日完成备案。', '备案于11月30日完成。', '备案于12月1日完成。'),
    ('截至今年7月，已有18个席位空缺。', '今年7月已有18个席位空缺。', '明年7月已有18个席位空缺。'),
    ('The 31st prisoner exchange took place.', '这是第31次战俘交换。', '交换了31人。'),
    ('预计全年订单同比增长12%。', '预计全年订单增长12%。', '全年订单已经增长12%。'),
    ('售价约合2380元人民币。', '售价约2380元。', '售价2380元。'),
    ('A 17-year-old girl was injured.', '一名17岁女孩受伤。', '一名17岁男性受伤。'),
    ('这是第二名嫌疑人。', '这是第2名嫌疑人。', '这是第三名嫌疑人。'),
    ('项目金额超过5亿港元。', '项目金额逾五亿港元。', '项目金额五亿港元。'),
    ('The share rose by 2.5 percentage points.', '占比增加2.5个百分点。', '占比增加2.5%。'),
    ('公司利润达到1.6亿元。', '利润为1.6亿元。', '营收达到1.6亿元。'),
    ('王甲公司收入300万元，李乙公司收入700万元。', '王甲公司收入300万元。', '王甲公司收入700万元。'),
    ('研究团队记录83条聊天消息。', '团队记录83条消息。', '团队公开83条消息。'),
    ('2025年将旧设备从一楼移至二楼。', '2025年将旧设备从一楼移至二楼。', '2024年将旧设备从一楼移至二楼。'),
    ('The project will cost at most 300 million euros.', '项目将耗资最多3亿欧元。', '项目将耗资至少3亿欧元。'),
    # Second set, evaluated separately before adding to the regression suite.
    ('市财政局已拨付约4500万元。', '市财政局拨付约4500万元。', '市财政局拨付4500万元。'),
    ('公司拟从明年起每年投入30万英镑。', '公司拟每年投入30万英镑。', '公司每年已投入30万英镑。'),
    ('本季度营收为13.4亿元，利润为1.2亿元。', '本季度利润为1.2亿元。', '本季度利润为13.4亿元。'),
    ('本季度净利润为48万元。', '本季度盈利48万元。', '本季度亏损48万元。'),
    ('项目总投资超过3.8亿欧元。', '投资超过38000万欧元。', '项目总投资至少3.8亿欧元。'),
    ('Rooms cost 80000 yen.', '价格为80000日元。', '价格为80000美元。'),
    ('The company lost over US$4.8 billion.', '损失超过48亿美元。', '损失超过48亿港元。'),
    ('当地时间12月3日公布调整。', '调整于12月3日公布。', '调整于12月2日公布。'),
    ('比赛定在2027年1月。', '比赛定在2027年1月。', '比赛定在2026年1月。'),
    ('The company plans to hire 70 people.', '公司计划招聘70人。', '公司裁员70人。'),
    ('5名消防员参加了演练。', '5名消防员参加演练。', '5名医生参加演练。'),
    ('国际会议在4月3日召开。', '4月3日召开会议。', '4月4日召开会议。'),
    ('Three hundred people departed the station.', '300人离开车站。', '30人离开车站。'),
    ('At most 22 people attended.', '至多22人出席。', '超过22人出席。'),
    ('共有28名男生、39名女生。', '共有39名女生和28名男生。', '共有28名女生和39名男生。'),
    ('A 22-year-old man arrived.', '一名22岁男子抵达。', '一名23岁男子抵达。'),
    ('预计全年市场将增长3.8%。', '预计全年市场增长3.8%。', '全年市场已增长3.8%。'),
    ('席位从30个增加到32个席位。', '增加到32个席位。', '增加到30个席位。'),
    ('自去年12月起已有300人参与。', '去年12月起有300人参与。', '今年12月起有300人参与。'),
    ('The service lasted 240 hours.', '服务持续240个小时。', '服务持续240天。'),
    ('累计查扣700瓶。', '共查扣700瓶。', '共查扣70瓶。'),
    ('公司拟投入四千万元。', '公司拟投入4000万元。', '公司拟投入400万元。'),
    ('工作会议为期3天。', '会议为期3天。', '会议为期3个月。'),
    ('市值下跌15亿港元。', '市值下降15亿港元。', '市值上涨15亿港元。'),
    ('当地共有16人死亡，19人受伤。', '16人死亡，19人受伤。', '19人死亡，16人受伤。'),
    ('双方举行了第五次会面。', '双方第五次会面。', '双方第六次会面。'),
    ('The committee issued 87 messages.', '委员会发出87条消息。', '委员会发出78条消息。'),
    ('协议涉及1000万加元。', '协议涉及1000万加元。', '协议涉及1000万澳元。'),
    ('旅客人数增长2.5%。', '旅客人数增长2.5%。', '旅客人数增长2.5个百分点。'),
    ('南山公司收入550万元，西海公司收入770万元。', '南山公司收入550万元。', '南山公司收入770万元。'),
    ('Kuka-T 的免费体验时间为 12 月 3 日 12:00 至 12 月 17 日 12:00。',
     'Kuka-T免费体验从12月3日12:00持续至12月17日12:00。', 'Kuka-X免费体验至12月17日12:00。'),
    ('模型Kuka-T免费体验至12月17日。', 'Kuka-T体验至12月17日。', '模型Kuka-X体验至12月17日。'),
    ('如果转成文本需超过 2,100 万个词元。', '转成文本需超过2100万词元。', '转成文本已用掉超过2100万个词元。'),
    ('如果转成文本需超过 2,100 万个词元。', '转成文本需超过2100万个词元。', '转成文本需超过2100万个字符。'),
    ('The model accepts 8192 tokens.', '模型接受8192个词元。', '模型接受8192个用户。'),
    ('总人数超过三千人。', '总人数超过三千。', '总人数超过四千。'),
    ('预计人数将超过3000人。', '预计总人数将超过三千。', '总人数超过三千。'),
    ('人数至少2.5万人。', '人数至少2.5万。', '人数至少二万。'),
    ('今年11月10日，Mercor宣布完成7.5亿美元D轮融资。11月11日，Bravo宣布完成融资。',
     'Mercor于11月10日宣布完成7.5亿美元D轮融资。', 'Bravo于11月10日宣布完成融资。'),
    ('2026年7月，团队发布模型Orca1.0。2026年9月，团队发布模型Orca1.1。',
     '2026年7月发布的Orca1.0。', '2026年7月发布的Orca1.1。'),
    ('今年物理 AI 相关研发投入预计提升至70亿元。', '企业CEO曾预计，今年物理AI研发投入将提升至70亿元。',
     '企业CEO称今年物理AI研发投入提升至70亿元。'),
    ('地震局记录到5.8级地震。', '发生5.8级地震。', '发生5.9级地震。'),
    ('7个乡镇共32所中小学校复课。', '7个乡镇32所中小学复课。', '7个乡镇33所中小学复课。'),
    ('6个乡镇的28所学校线下上课，1个乡镇的4所学校线上上课。',
     '6个乡镇28所学校线下教学。', '1个乡镇28所学校线上教学。'),
    ('7个乡镇32所学校复课，其中6个乡镇28所学校线下上课。',
     '6个乡镇恢复线下上课。', '7个乡镇恢复线下上课。'),
    ('今年9月内部宣布。今年10月另有产品推出。', '消息今年9月在内部宣布。', '消息今年10月在内部宣布。'),
    ('团队成立于2026年6月，2026年7月推出产品。', '公司成立于2026年6月。', '公司成立于2026年7月。'),
    ('在100米高度实现喷水流量30.9升/秒。', '100米高度流量30.9升/秒。', '101米高度流量30.9升/秒。'),
    ('每台流量达到30.9升/秒。', '每台流量30.9L/s。', '每台流量30.9升/分。'),
    ('The system covers 350 metres.', '该系统覆盖350米。', '该系统覆盖350公里。'),
    ('Schools opened in 7 townships.', '7个乡镇开学。', '7所学校开学。'),
    ('喷水流量超30L/s。', '流量超过30升/秒。', '流量达到30.0升/秒。'),
    ('参加人数不超30人。', '参加人数不超过30人。', '参加人数超过30人。'),
    ('预算不超30万元。', '预算不超过30万元。', '预算超过30万元。'),
    ('当地搭建100间活动板房。', '搭建100间活动板房。', '搭建101间活动板房。'),
    ('设备型号为神农4号，面积30平方米。', '神农4号的面积为30平方米。', '神农5号的面积为30平方米。'),
    ('当天共查获120盒和22公斤原料。', '查获120盒、原料22公斤。', '查获121盒、原料22公斤。'),
    ('The group includes five hundred people.', '该组包括500人。', '该组包括501人。'),
    ('该项目涉及2,100项。', '涉及2100项。', '涉及2101项。'),
    ('发射时间为12月16日11时21分。', '12月16日11:21发射。', '12月16日12时21分发射。'),
    ('列车一般停1至3分钟，邻站有2分钟和4分钟两档。', '通常停1到3分钟。', '通常停2至4分钟。'),
    ('各站停靠时间调整为1分钟，另外车站2分钟。', '停靠时间为1分钟。', '停靠时间为2分钟。'),
    ('高峰时按1分钟执行，邻站为2分钟。', '客流高峰时按1分钟执行。', '高峰时按2分钟执行。'),
    ('即便是春运等客流高峰，富阳站也将按 1 分钟安排执行。邻站为2分钟。',
     '即使春运客流高峰也按1分钟安排。', '即使客流高峰，车站也按2分钟安排。'),
    ('12月24日停服，12月23日为最后运营日。', '最后运营日为12月23日。', '最后运营日为12月24日。'),
    ('医院接收4名伤员，另有3名重伤员转院。', '3名重伤员转院。', '4名重伤员转院。'),
    ('原文摘录：取出35颗磁力珠。 ( 责任编辑 ：zx0176) 关闭 其他新闻 2026-12-01 09:36:23',
     '取出35颗磁力珠。', '取出36颗磁力珠。'),
    ('入口关闭，当天启用8台设备。 1 2 全文 共 2 页 下一页 关闭 其他新闻投入9台设备。',
     '启用8台设备。', '启用9台设备。'),
    ('市场预期美联储将加息25个基点。', '市场预期将加息25个基点。', '加息25个基点。'),
    ('球队以4比1获胜，上半场0比0。', '最终4比1获胜。', '球队1比4获胜。'),
    ('常规时间0比0，点球4比1。', '常规时间0比0。', '常规时间1比0。'),
    ('皇马4-2客胜阿森纳。', '皇马4比2取胜。', '皇马2比4取胜。'),
    ('球队在1/16决赛中以2比1取胜。', '球队在1/16决赛中取胜。', '球队在2/16决赛中取胜。'),
    ('球队在1/16决赛中以3比2取胜。第17轮开赛。', '球队在1/16决赛中取胜。', '球队在1/17决赛中取胜。'),
    ('球队打进16强，第17轮开赛。', '球队晋级16强。', '球队晋级17强。'),
    ('球队2比3惜败，随后2比2战平。', '球队2比2战平。', '球队2比3战平。'),
    ('两地举办6场论坛，7位专家参与。', '举办6场论坛。', '举办7场论坛。'),
    ('取得2枚奖牌，3人参加。', '取得两枚奖牌。', '取得3枚奖牌。'),
    ('去年增长近5倍，共有6家门店。', '去年增长近5倍。', '去年增长近6倍。'),
    ('新增1款车型，2家门店开售。', '新增1款车型。', '新增2款车型。'),
    ('项目装机2000万千瓦，始建于2001年。', '装机2000万千瓦。', '装机2001万千瓦。'),
    ('虚拟电厂调节能力达到30万千瓦。', '调节能力达到30万千瓦。', '拟达到30万千瓦。'),
    ('模型实时系数为86.2x，其他为80倍。', '模型实时系数为86.2倍。', '模型实时系数为86.3倍。'),
    ('原定于2027财年下半年量产，推迟到2028财年。', '原定2027财年下半年量产。', '原定2028财年下半年量产。'),
    ('上海、广州和深圳分别上涨0.4%、0.1%和0.2%。', '广州上涨0.1%。', '广州上涨0.2%。'),
    ('上海、广州和深圳分别上涨0.4%、0.1%和0.2%。', '深圳涨0.2%。', '深圳下跌0.2%。'),
    ('甲公司与乙公司分别上涨1.6%和1.7%。', '甲公司上涨1.6%。', '甲公司上涨1.7%。'),
    ('特斯拉涨1.6%，微软涨1.7%。', '特斯拉上涨1.6%。', '特斯拉涨1.7%。'),
    ('北京下降0.2%，南京下降0.3%。', '北京下降0.2%。', '北京下降0.3%。'),
    ('谷歌涨超过1%，其他公司涨2%。', '谷歌上涨超1%。', '谷歌涨超2%。'),
    ('体重2到3公斤，售价4元。', '体重2至3千克。', '体重3至3公斤。'),
    ('长11公里，面积超10平方公里。', '面积超10平方公里。', '面积超11平方公里。'),
    ('开放5家工厂，展示6类技术。', '开放5家工厂。', '开放6家工厂。'),
    ('一名14岁少年在15日到场。', '一名14岁少年到场。', '一名15岁少年到场。'),
    ('2025年底投产，2026年初停产。', '2025年末投产。', '2026年底投产。'),
    ('10日和11日暂停营业。', '10日和11日暂停营业。', '11日和11日暂停营业。'),
    ('预计2至6周内上线，另有3家参与。', '预计2到6周内上线。', '预计3到6周内上线。'),
])
def test_additional_evidence_pairs(source, claim, wrong):
    report = evidence(source)
    assert not review_numeric_claims(claim, report)
    assert review_numeric_claims(wrong, report)


@pytest.mark.parametrize("source,claim,wrong", [
    ("Economists had forecast a rise to 3.7%.", "经济学家原预计升至3.7%。", "实际升至3.7%。"),
    ("The Bank expects the CPI to increase to 5%.", "央行预计价格指数将升至5%。", "价格指数已升至5%。"),
    ("Inflation rose to 3.6%.", "通胀率升至3.6%。", "预计通胀率升至3.6%。"),
    ("The incident happened in early December.", "事件发生在12月初。", "事件发生在12月底。"),
    ("The event started in early December 2026.", "活动于2026年12月初开始。", "活动于2025年12月初开始。"),
    ("这家店在去年12月初开张。", "去年12月初开业。", "今年12月初开业。"),
    ("The event started in December.", "活动在12月举行。", "活动在12月初举行。"),
])
def test_forecasts_and_calendar_scope(source, claim, wrong):
    assert not review_numeric_claims(claim, evidence(source))
    assert review_numeric_claims(wrong, evidence(source))


@pytest.mark.parametrize("source,claim,wrong", [
    ("People had been held since the start of the crisis in 2022.", "部分人员自2022年起被关押。", "有人被关押至2022年危机开始后。"),
    ("The company operated until 2023.", "公司运营持续至2023年。", "公司自2023年开始运营。"),
    ("活动自2024年起举办。", "从2024年开始。", "活动持续到2024年。"),
    ("项目持续至2025年。", "项目持续到2025年。", "该项目从2025年开始。"),
    ("人数超过3000人。", "总人数超过3000。", "总人数超过4000。"),
    ("人数达到3000人。", "人数达到3000。", "人数超过3000。"),
])
def test_year_boundaries(source, claim, wrong):
    assert not review_numeric_claims(claim, evidence(source))
    assert review_numeric_claims(wrong, evidence(source))


def test_time_units_keep_bounds():
    assert not review_numeric_claims("百日计划", evidence("A 100-day programme was announced."))
    assert review_numeric_claims("15日访问", evidence("A 15-day visit."))
    report = evidence("2025年，公司营收18.7亿元，净利润2.2亿元。")
    assert not review_numeric_claims("2025年公司营收18.7亿元、净利润2.2亿元。", report)
    assert review_numeric_claims("2025年公司营收2.2亿元、净利润18.7亿元。", report)
    report = evidence("三名员工每年合计节省约500个小时。")
    assert not review_numeric_claims("三名员工每年合计节省约500小时。", report)
    assert review_numeric_claims("三名员工每年合计节省500小时。", report)
    assert review_numeric_claims("三名员工每年合计节省约500天。", report)


def test_english_hundreds():
    report = evidence("Five hundred people on each side were exchanged on Tuesday.")
    assert not review_numeric_claims("周二双方各交换500人。", report)
    assert review_numeric_claims("周二双方各交换5人。", report)
    assert review_numeric_claims("周二双方各交换500人。", evidence("At least five hundred people on each side."))
    assert review_numeric_claims("双方共交换1000人。", report)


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
    ("They invested billions of US dollars.", "投资数十亿美元。"),
    ("The outage cost millions of Australian dollars.", "损失数百万澳元。"),
    ("The outage cost millions of USD.", "损失数百万美元。"),
    ("Draw at the 2027 Women's World Cup.", "2027年女足世界杯抽签。"),
    ("Women's World Cup 2027: teams drawn.", "2027年女足世界杯抽签。"),
    ("Rights to the 2030 and 2034 Men's World Cups.", "2030年和2034年男足世界杯转播权。"),
    ("Rights to the 2030, 2034 Men’s World Cups.", "2030年和2034年男足世界杯转播权。"),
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
    ("A dazzling billion dollar investment.", "投资数十亿美元。"),
    ("They invested billions of dollars.", "投资数十亿美元。"),
    ("The outage cost millions of dollars.", "损失数百万美元。"),
    ("The outage cost millions of dollars.", "损失数百万澳元。"),
    ("The outage cost millions of Australian dollars.", "损失数百万美元。"),
    ("The outage cost millions of US dollars.", "损失数十亿美元。"),
    ("Draw at the 2027 Women's World Cup.", "2027名女性。"),
    ("Draw at the 2027 Women's World Cup.", "2028年女足世界杯抽签。"),
    ("They sold 2027 World Cup tickets.", "2027年世界杯售票。"),
    ("A $2027 World Cup ticket.", "2027年世界杯售票。"),
    ("After the 2027 Women's World Cup.", "2027年世界杯。"),
    ("Not the 2030 and 2034 Men's World Cups.", "2034年男足世界杯。"),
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
    ("Police took a 38-year-old man into custody.", "警方接获可能存在风险的线报后，将一名38岁男子预防性拘留。", True),
    ("Police took a 38-year-old man into custody.", "警方已将一名39岁男子拘留。", False),
    ("Police took a 38-year-old man into custody.", "明日警方将一名38岁男子拘留。", False),
    ("Police took a 38-year-old man into custody.", "如果警方将一名38岁男子拘留。", False),
    ("Police will take a 38-year-old man into custody.", "警方将一名38岁男子拘留。", False),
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
    ("The airline contacted 75,000 customers.", "航空公司称，75,000名客户已获通知。", "航空公司称，70,000名客户已获通知。"),
    ("The airline contacted 75,000 customers.", "航空公司称，75，000名客户已获通知。", "航空公司称，75,000名乘客已获通知。"),
    ("A playoff will take place from Feb. 23-March 6.", "附加赛将在2月23日至3月6日举行。", "附加赛将在2月23日至3月7日举行。"),
    ("The remaining three qualifiers will be decided in international playoffs.",
     "剩余3个参赛名额将由国际附加赛决出。", "剩余4个参赛名额将由国际附加赛决出。"),
    ("There were 11,000 extra spots on coaches.", "另有1.1万个长途客车座位。", "另有1.1万个议席。"),
    ("Trains carried 35,000 – 40,000 people, and 11,000 extra spots on coaches were available.",
     "列车运送3.5万至4万人，另有1.1万个大巴座位。", "列车运送4万人。"),
    ("About 35,000 to 40,000 people took the train.", "约3.5万至4万人乘坐列车。", "3.5万至4万人乘坐列车。"),
    ("美联储以12比0的结果全票通过决定，将联邦基金利率目标区间上调25个基点，至4%至4.25%。",
     "以12比0全票通过将联邦基金利率目标区间上调25个基点至4%至4.25%。", "联邦基金利率目标区间上调25个百分点。"),
    ("The bank raised rates by 25 basis points.", "银行加息25个基点。", "银行加息25个百分点。"),
    ("About 500,000 passengers and 75,000 customers were affected.", "约50万名乘客和7.5万名客户受影响。", "7.5万名乘客受影响。"),
    ("They contacted 23 customers.", "23名客户受影响，已联系这23人。", "他们联系了23名乘客。"),
    ("They contacted 23 customers.", "他们联系了23名客户。", "23名客户受影响，已联系这24人。"),
    ("They contacted 23 customers.", "他们联系了23名客户。", "23名客户受影响。另一起事件中这23人受影响。"),
    ("About 23 customers were affected.", "约23名客户受影响。", "约23名客户受影响，已联系这23人。"),
    ("They contacted 23 customers.", "他们联系了23名客户。", "他们联系了23名官员。"),
    ("A doctor reported around 300 patients.", "一名医生称约300名患者。", "一名医生称300名患者。"),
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
    ("One firefighter is reportedly among those killed.", "据报一名消防员遇难。", "据报一名医生遇难。"),
    ("Approximately 75,000 of our customers.", "约7.5万名客户。", "7.5万名客户。"),
    ("Approximately 75,000 of our customers.", "约7.5万名客户。", "约7.5万名乘客。"),
    ("Data relating to approximately 75,000 of our customers.", "涉及约75,000名客户。", "涉及75,000名客户。"),
    ("According to a survey by the group, they polled 1,300 individuals.",
     "一项调查访问了1300人。", "两项调查访问了1300人。"),
    ("3 to 40,000 people.", "涉及多人。", "涉及3至4万人。"),
])
def test_bilingual_alternates_preserve_quantity_and_scope(source, equivalent, wrong):
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim

    picked = SimpleNamespace(content=source)
    assert not _daily_news_has_unsupported_numeric_claim(equivalent, picked)
    assert _daily_news_has_unsupported_numeric_claim(wrong, picked)
    assert not review_numeric_claims(equivalent, evidence(source))
    assert review_numeric_claims(wrong, evidence(source))


def test_forecast_is_neither_a_commitment_nor_an_observed_turnout():
    forecast = evidence("More than 100,000 people are expected to attend the rally.")
    assert not review_numeric_claims("预计将有超过10万人参加集会。", forecast)
    assert not review_numeric_claims("预计超过10万人参加集会。", forecast)
    for claim in ("超过10万人参加了集会。", "将有超过10万人参加集会。", "预计将有10万人参加集会。"):
        assert review_numeric_claims(claim, forecast)
    assert review_numeric_claims("预计超过10万人参加集会。", evidence("More than 100,000 people attended."))
    assert review_numeric_claims("预计将有3人到场。", evidence("Three people are not expected to attend."))


def test_announced_plan_keeps_its_origin_list_and_bound():
    source = evidence("Officials announced that up to 500 workers from Sweden, Norway and Finland "
                      "would be deployed within 60 days. Another 30 workers arrived.")
    assert not review_numeric_claims("拟在60天内派出最多500名工人。", source)
    for wrong in ("已派出最多500名工人。", "拟派出500名工人。", "已在60天内派出。", "拟派出30名工人。"):
        assert review_numeric_claims(wrong, source)
    assert review_numeric_claims("将在84座城市举行集会。", evidence("Rallies were not scheduled in 84 cities."))
    scheduled = evidence("Rallies are scheduled in 84 cities.")
    assert not review_numeric_claims("将在84座城市举行集会。", scheduled)
    assert review_numeric_claims("已在84座城市举行集会。", scheduled)
    for condition in ("would not be deployed", "would be deployed only if authorized"):
        notice = evidence(f"Officials announced that 30 workers {condition}.")
        assert review_numeric_claims("将派遣30名工人。", notice)


def test_award_edition_requires_a_named_prize_not_a_cash_amount():
    assert not review_numeric_claims("公司获2026年环保奖。", evidence("The company won the 2026 Clean Air Prize."))
    for source in ("The company won a $2026 prize.", "The company won 2026 dollars.",
                   "The company won the 2025 Clean Air Prize.", "The company did not win the 2026 Clean Air Prize."):
        assert review_numeric_claims("公司获2026年环保奖。", evidence(source))


@pytest.mark.parametrize("source,correct,wrong", [
    ("They backed a resolution on Thursday.", "通过一项决议。", "只通过一项决议。"),
    ("They approved a spending package.", "通过一项支出方案。", "通过两项支出方案。"),
    ("In their final year.", "在最后一年。", "持续一年。"),
    ("The treaty is set to expire on 12 December.", "条约将于12月12日到期。", "条约已于12月12日到期。"),
    ("About 95% have become not only illegal but costly.", "约95%变为非法。", "95%变为非法。"),
    ("At least 37.5% were affected.", "至少37.5%受影响。", "37.5%受影响。"),
    ("They will receive up to 500 people.", "最多将接收500人。", "将接收500人。"),
    ("They can accommodate at most 300 people.", "至多容纳300人。", "至少容纳300人。"),
    ("Up to 200 people arrived.", "到达不超过200人。", "到达超过200人。"),
    ("A 19-year-old left one person dead and wounded another at a centre.", "造成一人死亡、另一人受伤。", "造成一人死亡、两人受伤。"),
])
def test_bilingual_quantity_bounds(source, correct, wrong):
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim

    picked = SimpleNamespace(content=source)
    assert not _daily_news_has_unsupported_numeric_claim(correct, picked)
    assert not review_numeric_claims(correct, evidence(source))
    assert review_numeric_claims(wrong, evidence(source))


def test_rate_decision_and_competition_place_scope_are_not_transferable():
    actual = "全票通过将联邦基金利率目标区间上调25个基点至4%至4.25%。"
    for condition in ("预计", "若", "未能", "不会", "明日"):
        assert review_numeric_claims(actual, evidence(condition + actual))
    assert review_numeric_claims(actual, evidence("利率目标区间上调25个基点，至4%至4.5%。"))
    assert review_numeric_claims("加息25个基点。", evidence("本次共有25个议题。"))
    assert review_numeric_claims("航空公司称，75,000名客户获通知。", evidence("Officials confirmed 0 customers."))
    assert review_numeric_claims("剩余3个参赛名额将由附加赛决出。", evidence("Three qualifiers will attend the event."))
    assert review_numeric_claims("3月6日至2月23日。", evidence("Feb. 23-March 6."))


def test_bilingual_false_friends_remain_unsupported():
    assert review_numeric_claims("通过一项决议。", evidence("They hope for a resolution to the dispute."))
    assert review_numeric_claims("约95%受影响。", evidence("About 95% were not affected."))
    assert review_numeric_claims("造成一人死亡、另一人受伤。", evidence(
        "Police denied the incident left one person dead and wounded another in the city."))
    assert review_numeric_claims("造成一人死亡、另一人受伤。", evidence(
        "It left one person dead and wounded another 12 people."))


@pytest.mark.parametrize("source,correct,wrong", [
    ("from 31 December to 2 January and again from 6-8 January", "12月31日至1月2日、1月6日至8日", "12月31日至1月8日"),
    ("from 24 to 26 December", "12月24日至26日", "12月24日至27日"),
    ("from 6 to 8 January 2026", "2026年1月6日至8日", "2025年1月6日至8日"),
])
def test_paired_range(source, correct, wrong):
    assert not review_numeric_claims(correct, evidence(source))
    for invalid in (wrong, "1月8日至6日", "2月28日至30日"):
        assert review_numeric_claims(invalid, evidence(source))


@pytest.mark.parametrize("period,valid", [("今年5月", True), ("去年5月", False), ("今年4月", False)])
def test_relative_month_keeps_year_and_month(period, valid):
    source = evidence("By May this year, the figure had reached 19%.")
    assert bool(review_numeric_claims(f"升至{period}的19%。", source)) is not valid
    assert review_numeric_claims("升至今年5月的19%。", evidence("In May the figure reached 19%."))
    assert review_numeric_claims("升至今年5月的19%。", evidence("In May last year the figure reached 19%."))


def test_month_abbreviation_and_paired_reports():
    source = evidence("The firm noticed suspicious activity on Dec. 2. It issued a statement on Dec. 4.")
    assert not review_numeric_claims("12月2日发现异常。", source)
    assert review_numeric_claims("12月3日发现异常。", source)
    event = "killing \u200cone person and wounding another before he fled."
    assert not review_numeric_claims("造成一人死亡、一人受伤。", evidence(event))
    assert review_numeric_claims("造成一人死亡、两人受伤。", evidence(event))
    assert review_numeric_claims("造成一人死亡、一人受伤。", evidence("They denied " + event))
    other = "killing one person and injuring another"
    assert not review_numeric_claims("造成一人死亡、另一人受伤。", evidence(other))
    assert review_numeric_claims("造成一人死亡、两人受伤。", evidence(other))
    assert review_numeric_claims("造成一人死亡、另一人受伤。", evidence("They denied " + other))
    witness = evidence("A gunman fled, killing one person and wounding another before an armed bystander arrived.")
    assert not review_numeric_claims("一名旁观者到场。", witness)
    assert review_numeric_claims("一名旁观者死亡。", witness)


def test_singular_roles_retain_age_and_independent_counts():
    source = evidence("A 38-year-old man and a 41-year-old woman arrived.")
    assert not review_numeric_claims("一名38岁男子到达。", source)
    assert review_numeric_claims("一名41岁男子到达。", source)
    aside = evidence("Another man, aged 27, arrived. A woman, aged 18, was injured.")
    assert not review_numeric_claims("一名27岁男子到达。一名18岁女子受伤。", aside)
    for text in ("一名18岁男子到达。", "一名27岁女子受伤。", "一名27岁男子受伤。"):
        assert review_numeric_claims(text, aside)
    for age in ("18 to 27", "18 months", "18.5"):
        assert review_numeric_claims("一名18岁女子受伤。", evidence(f"A woman, aged {age}, was injured."))
    assert review_numeric_claims("一名18岁女子受伤。", evidence("A woman, aged 18, was not injured."))
    report = evidence("A decorated commander and three other people died.")
    assert not review_numeric_claims("一名指挥官和另外三人死亡。", report)
    assert review_numeric_claims("一名指挥官和另外四人死亡。", report)
    assert review_numeric_claims("三人死亡。", evidence("One hundred and three other people died."))
    witness = evidence("A 45-year-old bystander saw one person dead and another injured.")
    assert not review_numeric_claims("一名45岁旁观者在场。", witness)
    assert review_numeric_claims("一名45岁旁观者受伤。", witness)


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
    assert not review_numeric_claims("他支持两项节日停火提议。", report)
    assert review_numeric_claims("他支持三项节日停火提议。", report)
    assert review_numeric_claims("他支持三项停火安排。", report)
    assert review_numeric_claims("他支持两项停火安排。", evidence("He backed a pair of agreements."))
    window = evidence("They agreed to two ceasefire periods.")
    assert not review_numeric_claims("双方同意两个停火时段。", window)
    assert review_numeric_claims("双方同意两个停火时段。", evidence("They discussed one to two ceasefire periods."))
    assert review_numeric_claims("双方同意两项停火安排。", window)


@pytest.mark.parametrize("source,valid,invalid", [
    ("Representatives from about 35 countries will attend.", "约35个国家的代表将出席。",
     ["35个国家的代表将出席。", "约35个城市的代表将出席。", "约35个国家队将出席。"]),
    ("Events in at least 84 cities across 45 states.", "活动覆盖至少84个城市，分布于45个州。",
     ["活动覆盖84个城市。", "活动覆盖至少84个州。", "活动遍及45座城市。"]),
    ("新增装机容量连续5年位居全球首位。", "装机容量连续5年位列世界第一。",
     ["装机容量连续5年位居全国首位。", "装机容量连续6年位居全球首位。", "首位女科学家。"]),
    ("产量连续5年位居全国首位。", "产量连续5年排名全国第一。",
     ["产量连续5年位居全球首位。", "产量连续5年位居全国第二名。"]),
])
def test_numeric_locations_and_ranks_keep_scope_and_bound(source, valid, invalid):
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim
    picked = SimpleNamespace(content=source)
    assert not _daily_news_has_unsupported_numeric_claim(valid, picked)
    assert not review_numeric_claims(valid, evidence(source))
    for wrong in invalid:
        assert _daily_news_has_unsupported_numeric_claim(wrong, picked)
        assert review_numeric_claims(wrong, evidence(source))


@pytest.mark.parametrize("source,claim,wrong", [
    ("7月公布与6家顶级金融机构合作。", "与6家金融机构合作。", "与7家金融机构合作。"),
    ("第13号台风，截至12时。", "截至当日12时。", "截至当日13时。"),
    ("8分钟制冰，支持6-7℃冰水模式。", "支持6至7℃冰水模式。", "支持6至8℃冰水模式。"),
    ("5至7岁适用，8人参加。", "5到7岁适用。", "5到8岁适用。"),
    ("共7起典型案例，涉及8个省。", "公布7起典型案例。", "公布8起典型案例。"),
    ("面积4平方米，5台设备。", "面积达4平方米。", "面积达5平方米。"),
    ("2家企业联合开发1吉瓦园区。", "规模1吉瓦。", "规模2吉瓦。"),
    ("该项目采用1+3+2+N架构。", "采用1+3+2+N架构。", "采用2+3+2+N架构。"),
    ("发布《2025中国行业蓝皮书》，2026年更新。", "发布《2025中国行业蓝皮书》。", "发布《2026中国行业蓝皮书》。"),
    ("2025年毛入园率92.9%，就业率92%。", "毛入园率92.9%。", "毛入园率92.0%。"),
    ("A地平均年龄35岁，B地平均年龄36岁。", "平均年龄35岁。", "平均年龄37岁。"),
    ("降温10℃或3度，还有8台设备。", "降温10度。", "降温8度。"),
    ("该项目采用1＋N＋Ｘ架构。", "采用1+N+X架构。", "采用1+X+N架构。"),
    ("毛入园率92%，就业率93.5%。", "毛入园率92.0%。", "毛入园率93.5%。"),
    ("8月10日午后开幕，8月11日结束。", "8月10日午后开幕。", "8月11日午后开幕。"),
])
def test_unrelated_numeric_occurrence_cannot_substitute_for_same_context(source, claim, wrong):
    report = evidence(source)
    assert not review_numeric_claims(claim, report)
    assert review_numeric_claims(wrong, report)


def test_meeting_ordinal_is_not_duration():
    source = evidence("The dinner will be the pair's fourth meeting this year.")
    assert not review_numeric_claims("这将是今年的第四次会面。", source)
    for claim in ("这是第四次会晤。", "这将是第三次会晤。", "会谈将持续四年。"):
        assert review_numeric_claims(claim, source)
    assert review_numeric_claims("持续四年。", evidence("The fourth event this year."))
    assert not review_numeric_claims("持续四年。", evidence("It lasted four years."))


def test_forecast_half_year_and_scaled_counts_stay_scoped():
    forecast = evidence("The transaction is expected to complete in the first half of 2027.")
    assert not review_numeric_claims("预计于2027年上半年完成。", forecast)
    for claim in ("预计于2027年下半年完成。", "已于2027年上半年完成。", "预计于2026年上半年完成。"):
        assert review_numeric_claims(claim, forecast)
    visitors = evidence("The parks attract more than 60 million visitors a year.")
    assert not review_numeric_claims("每年吸引逾6000万名游客。", visitors)
    for claim in ("每年吸引6000万名游客。", "每年吸引逾6000名游客。", "每年吸引逾6000万名乘客。"):
        assert review_numeric_claims(claim, visitors)


def test_kinship_counts_and_referents_keep_their_role():
    family = evidence("She had two daughters. She is survived by three grandchildren and five great-grandchildren.")
    assert not review_numeric_claims("育有两名女儿，留下三名孙辈和五名曾孙辈。", family)
    assert review_numeric_claims("育有两名儿子。", family)
    assert review_numeric_claims("留下五名孙辈和三名曾孙辈。", family)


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
    report = "At least 11 people have been killed and 1,772 injured in an accident."
    assert not review_numeric_claims("至少11人死亡、1772人受伤。", evidence(report))
    assert not review_numeric_claims("至少11人死亡、1772人受伤。", evidence(report + " Many were injured."))
    assert review_numeric_claims("至少11人死亡、19人受伤。", evidence(report + " Elsewhere 19 people were injured."))
    for claim in ("11人死亡。", "至少11人受伤。", "1772人死亡。", "177人受伤。"):
        assert review_numeric_claims(claim, evidence(report))
    for prefix in ("Police denied that ", "If "):
        assert review_numeric_claims("1772人受伤。", evidence(prefix + report))
    separate = evidence("甲公司3人死亡、5人受伤。乙公司1人死亡、2人受伤。")
    assert review_numeric_claims("甲公司3人死亡、2人受伤。", separate)
    assert review_numeric_claims("甲公司3人死亡、2人受伤。", evidence("甲公司3人死亡、5人受伤。乙公司2人受伤。"))
    historical = "官方于2020年将其列为重大事故：3人死亡、5人受伤。"
    assert not review_numeric_claims(historical, evidence(historical))


def test_non_numeric_injuries_require_independent_evidence_in_same_report():
    lead = "A strike killed at least 19 people. "
    report = "The strike resulted in the deaths of 19 civilians, the spokesperson said, adding 35 people were wounded."
    claim = "造成至少19名平民死亡、多人受伤。"
    assert not review_numeric_claims(claim, evidence(lead + report))
    for other in ("", report.replace("19 civilians", "18 civilians"), "Officials denied that " + report,
                  report.replace("35 people were", "one person was"), report.replace("adding", "elsewhere"),
                  report.replace("were wounded", "were not wounded"), report.replace("civilians", "soldiers")):
        assert review_numeric_claims(claim, evidence(lead + other))
    for wrong in ("至少19人受伤、多人死亡。", "造成至少35名平民死亡、多人受伤。", "造成至少19名平民死亡、25人受伤。"):
        assert review_numeric_claims(wrong, evidence(lead + report))


def test_legacy_gate_also_rejects_message_corpus_as_quoted_count():
    from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim, _daily_news_numeric_claims

    picked = SimpleNamespace(content="The filing was published with quotes from the nearly 29,000 messages.")
    claim = "诉状引用近2.9万条聊天记录。"
    unsupported = _daily_news_numeric_claims(claim) - _daily_news_numeric_claims(picked.content)
    assert ("2.9E+4", "quoted_message", "approx") in unsupported
    assert _daily_news_has_unsupported_numeric_claim(claim, picked)
    assert not _daily_news_has_unsupported_numeric_claim("消息总量近2.9万条；诉状只摘引了部分消息。", picked)
