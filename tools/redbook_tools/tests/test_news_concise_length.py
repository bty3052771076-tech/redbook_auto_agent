import json
import socket
from copy import deepcopy
from types import SimpleNamespace

import pytest

from src.config import LLMConfig
from src.llm import generate as llm
from src.news.daily_news import NewsItem
from src.workflow import create_post as w


LEAD = "市交通局公布周末公交夜间班次调整方案，计划在中心城区试行。"
DETAILS = [
    "运营公司将调整末班车时刻，并在正式上线前完成车辆设备调试。",
    "交通部门表示新增班次覆盖通勤线路与换乘站，现有交通专项资金承担试行支出。",
    "工会代表提出司机轮班需要协商，乘客协会要求同步改善站点照明安全设施。",
    "试行阶段将收集客流与投诉数据，议会委员会据此审查后续实施安排。",
    "当地高校协助开展客流调查，运营公司根据调查结果评估站点服务需求。",
    "交通局要求公布线路调整清单，避免乘客因新旧时刻混淆而错过末班车。",
    "相关部门将在试行结束后统一汇总反馈，确定是否延续新增的夜间服务。",
    "公交站工作人员会更新站牌信息，并告知乘客试行安排尚未全面实施。",
    "换乘站将开展设备巡检，运营单位也会检查夜间车辆的维护与调度情况。",
    "乘客协会将跟踪郊区接驳需求，要求评估通勤线路之间的衔接条件。",
    "运营公司与工会继续讨论轮班安排，双方尚未公布最终协商结果。",
]
SHORT = LEAD + "".join(DETAILS[:4])
LONG = LEAD + "".join(DETAILS)
COMMENT = "周末夜班公交给晚班乘客增加换乘选择，运营公司提前公布时刻表也能减少乘客按旧时刻候车的风险。"


def article(content, comment=COMMENT):
    return f"内容：\n{content}\n\n评价：\n{comment}\n\n日期：2026-10-03\n\n来源：市交通局"


def source(content=LONG):
    return NewsItem(title="市交通局公布周末公交夜间班次调整方案",
                    url="https://example.invalid/bus", content=content,
                    description="", source="市交通局", domain="example.invalid",
                    seendate="2026-10-03 08:00:00", language="zh")


@pytest.fixture(autouse=True)
def no_external_effects(monkeypatch, tmp_path):
    def denied(*args, **kwargs):
        raise AssertionError("length tests must not access the network")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.chdir(tmp_path)


@pytest.mark.parametrize("size,complexity,reason,evidence,expected_limit,expected_issue", [
    (220, "normal", "", [], 220, ""),
    (221, "normal", "", [], 220, "content_too_long"),
    (300, "complex", "需交代资金来源及司机轮班两项执行条件", ["司机轮班需要协商", "站点照明安全设施"], 300, ""),
    (301, "complex", "需交代资金来源及司机轮班两项执行条件", ["司机轮班需要协商", "站点照明安全设施"], 300, "content_too_long"),
    (250, "complex", "", ["司机轮班需要协商", "站点照明安全设施"], 220, "content_too_long"),
    (250, "complex", "只是原文较长所以希望延长", ["原文不存在的说明", "另一条无依据说明"], 220, "content_too_long"),
])
def test_length_limits_require_grounded_complexity(size, complexity, reason, evidence, expected_limit, expected_issue):
    from src.news.length_policy import assess_news_length

    review = assess_news_length("事" * (size - 1) + "。", COMMENT,
                                {"complexity": complexity, "complexity_reason": reason,
                                 "complexity_evidence": evidence}, source())
    assert review["content_limit"] == expected_limit
    assert review["issue"] == expected_issue


def test_comment_upper_bound_and_sparse_facts_do_not_require_padding():
    from src.news.length_policy import assess_news_length

    assert assess_news_length("机构宣布暂停服务。", "后续安排仍待确认。", {}, source())["issue"] == ""
    assert assess_news_length(SHORT, "评" * 100 + "。", {}, source())["issue"] == "comment_too_long"
    assert assess_news_length(SHORT, "评" * 99 + "。", {}, source())["issue"] == ""


@pytest.mark.parametrize("size,below_target", [(49, True), (50, False), (75, False), (100, False)])
def test_comment_target_range_uses_non_whitespace_characters(size, below_target):
    from src.news.length_policy import assess_news_length

    comment = " 评 " * (size - 1) + "。\n"
    review = assess_news_length(SHORT, comment, {}, source())
    assert review["issue"] == ""
    assert review["comment_chars"] == size
    assert review["comment_limit"] == 100
    assert ("comment_below_target" in review["warnings"]) is below_target


def test_normalization_retains_complete_overlong_single_sentence_for_resummary():
    content = "市交通局公布夜间公交服务方案，" + "公交服务设施" * 220 + "仍需按原计划逐步完成。"
    picked = source(content)
    result = w._finalize_daily_news_body(article(content), picked, "公交", preserve_length=True)
    result = w._repair_daily_news_mismatched_comment(result, picked, "公交", preserve_length=True)
    assert w._daily_news_body_quality_fields(result)["内容"] == content
    assert result.endswith("来源：市交通局")
    assert "…" not in result


def run_candidate(monkeypatch, drafts, *, column="daily_news", auto_image_enabled=False, managed=False):
    calls = []
    saved = []
    progress = []

    def generate(*args, **kwargs):
        calls.append(kwargs)
        return deepcopy(drafts[min(len(calls) - 1, len(drafts) - 1)])

    monkeypatch.setattr(w, "generate_json" if managed else "generate_draft", generate)
    monkeypatch.setattr(w, "save_post", lambda post: saved.append(post))
    monkeypatch.setattr(w, "save_revision", lambda revision: None)
    picked = source()
    queue = w.ModelWorkQueues(llm_workers=1, image_workers=1)
    if managed:
        queue.pipeline_version = "staged_v2"
    try:
        result = w._prepare_daily_news_candidate(
            candidate_index=1, picked=picked, cfgs=[LLMConfig("fake", "test", provider="fake")],
            asset_paths=[], copy_assets=False, auto_image_enabled=auto_image_enabled,
            prompt_norm="公交", viewpoint_norm="无视角评价", target_count=1,
            single_material_mode=False, base_meta={},
            progress_callback=lambda stage, status, details: progress.append((stage, status, details)),
            model_queues=queue, post_quality_callback=None, prepared=(picked, {}, {}, picked), column=column,
            managed_writer=managed,
        )
    finally:
        queue.close()
    return result, calls, saved


def draft(content, comment=COMMENT, **extras):
    return {"title": "市交通局调整周末夜间公交班次", "body": article(content, comment),
            "topics": ["每日新闻"], **extras}


@pytest.mark.parametrize("overlong", [False, True])
def test_managed_writer_uses_short_fields_and_rechecks_patches(monkeypatch, overlong):
    drawing = "市交通局以无字公交车图标和夜间时钟展示公交班次调整方案。"
    fields = dict(title="市交通局调整周末夜间公交班次", content=LONG if overlong else SHORT,
                  comment=COMMENT, topics=["公交"], drawing=drawing)
    changed = SHORT.replace("公布", "公布了")
    result, calls, _ = run_candidate(monkeypatch, [fields, {"content": changed, "image_event": drawing}], managed=True)
    assert result.status == "success", (result.reason, result.error, calls[-1]["user_prompt"][-200:])
    assert len(calls) == (2 if overlong else 1)
    assert json.loads(calls[0]["user_prompt"])["原文"] == LONG
    assert (changed if overlong else SHORT) in result.post.body
    assert "2026-10-03" in result.post.body and "来源：市交通局" in result.post.body
    if overlong:
        assert "image_event_audit" not in calls[1]["user_prompt"]
        assert calls[1]["user_prompt"].count(drawing) == 1
        assert result.draft["image_event"].startswith(changed.split("。")[0] + "。")


@pytest.mark.parametrize("extra", [{}, {"content": SHORT}, {"comment": COMMENT}, {"image_event": "换图"}])
def test_incomplete_managed_title_is_repaired_without_rewriting_body(monkeypatch, extra):
    drawing = "市交通局以无字公交车图标和夜间时钟展示公交班次调整方案。"
    fields = dict(title="市交通局称公交班次调整未必", content=SHORT, comment=COMMENT,
                  topics=["公交"], drawing=drawing)
    patch = {"title": "市交通局调整周末夜间公交班次", **extra}
    result, requests, _ = run_candidate(monkeypatch, [fields, patch], managed=True)
    assert len(requests) == 2 and "incomplete_title" in requests[-1]["user_prompt"]
    if extra:
        assert result.status != "success"
    else:
        assert result.status == "success" and result.post.title == patch["title"]
        assert SHORT in result.post.body and COMMENT in result.post.body
        assert result.draft["image_event"].endswith(drawing)


def test_managed_writer_does_not_use_the_injected_lead_to_prove_drawing(monkeypatch):
    fields = dict(title="市交通局调整周末夜间公交班次", content=SHORT, comment=COMMENT,
                  topics=["公交"], drawing="一艘邮轮缓缓离港，不画夜间公交。")
    result, calls, _ = run_candidate(monkeypatch, [fields, {"image_event": "夜间公交车停在换乘站。"}], managed=True)
    assert result.status == "success" and len(calls) == 2
    assert json.loads(calls[1]["user_prompt"])["reason"] == "missing_drawn_subject"
    assert "邮轮" not in result.draft["image_event"]
    assert "夜间公交车" in result.draft["image_event"]


def test_managed_scene_respects_scope():
    news = "首都地区部署警员加强安保。"
    drawing = "参议院大楼外，警员在路口看守隔离栏。"
    assert w._managed_drawing(drawing, news) == "无明显地标的街道，警员在路口看守隔离栏。"
    assert w._managed_drawing(drawing, "参议院大楼正在修缮。") == drawing
    facts = "被告承认在假期中袭击并勒住妻子。法院将在下月量刑。"
    assert "审判庭" in w._managed_drawing("法庭内放着合拢的卷宗。", facts)
    assert "法庭" not in w._managed_drawing("卷宗放在法院旁听席。", facts)
    safe = w._managed_drawing("一名男子将手按在他人颈部。", facts)
    assert "卷宗" in safe and "颈部" not in safe
    assert w._managed_drawing("工人搬运材料。", facts) == "工人搬运材料。"


def test_managed_story_guardrails():
    fields = dict(title="炮火击中联和哨", content="炮火击中当地的联合国观察员部队阵地。",
                  comment=COMMENT, drawing="远处有山脊。")
    assert w._managed_news_draft(fields, source())["title"] == "炮火击中联合国观察员部队阵地"
    assert w._managed_news_draft(dict(fields, title="联和街恢复公交服务"), source())["title"] == "联和街恢复公交服务"
    assert not w._daily_news_comment_issue(COMMENT, SHORT)
    repeat = DETAILS[1].replace("表示", "介绍").replace("新增", "新开")
    assert w._daily_news_comment_issue(repeat, SHORT) == "comment_generic"


def test_managed_writer_keeps_provenance_and_scene_review():
    item = source()
    fields = dict(title="市交通局调整周末夜间公交班次", content=SHORT, comment=COMMENT,
                  topics=["公交"], drawing="市交通局以无字公交车图标和夜间时钟表示计划调整班次。",
                  date="2040-01-01", source="无关网站", body="错误正文")
    request = w._managed_news_request(item, "公交", "司机权益")
    assert "司机权益" in request["system_prompt"]
    material = json.loads(request["user_prompt"])
    assert material["原文"] == item.content and material["信源时间"] == item.seendate
    assert "原定" in request["system_prompt"] and "使用动作" in request["system_prompt"]
    result = w._managed_news_draft(fields, item)
    with pytest.raises(ValueError):
        w._managed_news_draft(dict(fields, content='{"body":"text"}'), item)
    assert "换乘" in w._managed_news_draft(dict(fields, content=SHORT.replace("。", "。\n")), item)["body"]
    assert result["body"] == article(SHORT)
    assert result["image_event"] == LEAD + LEAD[:-1] + w.NEWS_DRAWING_MARKER + fields["drawing"]
    for bad in [dict(content=None), dict(content={}), dict(comment="评论\n来源：错误"),
                dict(drawing=""), dict(title="标题：错误")]:
        with pytest.raises(ValueError):
            w._managed_news_draft({**fields, **bad}, item)
    audit = {}
    wrong = w._managed_news_draft(dict(fields, drawing="两国领导人握手签署协议。"), item)
    w._normalize_daily_news_image_event(wrong["image_event"], picked=item, title=wrong["title"],
                                        body=wrong["body"], prompt_norm="", audit=audit)
    assert not audit["accepted"]


@pytest.mark.parametrize("report,drawing,expected", [
    ("一名官员称，双方代表签订协议。", "已签署的协议文件放在桌上。", True),
    ("一名官员称，双方代表签订协议。", "概念示意，一名官员向旁人展示协议文件。", False),
    ("双方代表签订协议。", "一位发言人向旁人展示协议文件。", False),
    ("双方代表会面，尚未达成协议。", "双方代表握手。", False),
    ("双方代表会面，计划签订协议。", "双方代表在文件上签字。", False),
    ("双方代表下个月将签约。", "双方代表签署协议。", False),
    ("双方代表已签订协议。", "双方代表签署协议，不画握手。", True),
    ("双方代表会面并握手。", "双方代表握手并签字。", False),
    ("双方代表会面并握手。", "双方代表握手。", True),
])
def test_drawing_actions_need_independent_support(report, drawing, expected):
    row = w._managed_news_draft(dict(title="双方代表会面", content=report, comment=COMMENT,
                                     drawing=drawing), source())
    audit = {}
    w._normalize_daily_news_image_event(row["image_event"], picked=source(), title=row["title"],
                                        body=row["body"], prompt_norm="", audit=audit)
    assert audit["accepted"] is expected, audit


def test_long_initial_copy_is_resummarized_once_and_retains_core_facts(monkeypatch):
    result, calls, _ = run_candidate(monkeypatch, [draft(LONG), draft(SHORT)])
    assert result.status == "success", (result.reason, result.draft)
    assert len(calls) == 2
    assert LONG in calls[1]["prompt_hint"]  # do not feed a previously sliced version
    assert result.post.body.startswith("内容：\n" + LEAD)
    assert "计划在中心城区试行" in result.post.body
    assert "尚未全面实施" not in result.post.body
    assert "现有交通专项资金" in result.post.body
    assert result.post.platform["news"]["length_review"]["rewrite_count"] == 1
    assert calls[0]["preserve_body"] is True
    assert all(call.get("concise_news") is True for call in calls)


def test_candidate_excludes_recommended_stories_from_source_and_prompt(monkeypatch):
    picked = source(LONG + " 推荐阅读 另一项完全无关的新闻")
    monkeypatch.setattr(__import__(__name__), "source", lambda: picked)
    result, calls, _ = run_candidate(monkeypatch, [draft(SHORT)])
    assert result.status == "success"
    assert "另一项完全无关的新闻" not in calls[0]["prompt_hint"]
    assert result.post.platform["news"]["picked"]["content"] == LONG


def test_overlong_news_title_rewrites_instead_of_slicing_a_word(monkeypatch):
    title = "市交通局发布全市周末夜间公交末班车运营调整安排"
    result, calls, _ = run_candidate(monkeypatch, [draft(SHORT, title=title), draft(SHORT)])
    assert result.status == "success"
    assert len(calls) == 2 and "title_too_long" in calls[1]["prompt_hint"]
    assert result.post.title == draft(SHORT)["title"]

def test_single_post_entry_resummarizes_before_saving(monkeypatch):
    picked = source()
    calls, saved = [], []
    scene = LEAD + "市交通局公布公交夜间班次调整方案的概念示意，以市交通局的非写实侧影表达计划立场，背景为纯色色面，所有物面留白。"
    versions = [draft(LONG, image_event=scene), draft(SHORT, image_event=scene)]

    def generate(*args, **kwargs):
        calls.append(kwargs)
        return deepcopy(versions[min(len(calls) - 1, 1)])

    monkeypatch.setattr(w, "generate_draft", generate)
    monkeypatch.setattr(w, "load_llm_configs", lambda: [LLMConfig("fake", "test", provider="fake")])
    monkeypatch.setattr(w, "_fetch_daily_news_candidates_for_upload", lambda *a, **kw: ([picked], {}))
    monkeypatch.setattr(w, "_enrich_daily_news_item", lambda item: (item, {}))
    monkeypatch.setattr(w, "_focus_daily_news_item", lambda item: (item, {}))
    monkeypatch.setattr(w, "save_post", lambda post: saved.append(post))
    monkeypatch.setattr(w, "save_revision", lambda revision: None)
    post = w.create_post_with_draft(
        title_hint="每日新闻", prompt_hint="公交", asset_paths=[], copy_assets=False, auto_image=False,
    )
    assert len(calls) == 2
    assert saved == [post]
    assert w._daily_news_body_quality_fields(post.body)["内容"] == SHORT
    assert post.platform["news"]["length_review"]["rewrite_count"] == 1
    assert post.platform["news"]["image_event"].startswith(LEAD)


def test_single_length_rewrite_rechecks_unfinished_comment(monkeypatch):
    initial = draft(SHORT, COMMENT + "公交司机轮班安排仍需")
    calls = []
    monkeypatch.setattr(w, "generate_draft", lambda *a, **kw: (calls.append(kw) or draft(SHORT)))
    revised, issue = w._resummarize_daily_news_length_once(
        initial, cfgs=[LLMConfig("fake", "test", provider="fake")],
        picked=source(), prompt_norm="公交", news_prompt=w._daily_news_prompt(source(), "公交"), asset_paths=[],
    )
    assert not issue
    assert len(calls) == 1
    assert w._daily_news_body_quality_fields(revised["body"])["评价"] == COMMENT


def test_llm_default_body_limit_is_unchanged_for_other_columns(monkeypatch):
    content = LEAD + "公交服务设施" * 220 + "仍需按原计划逐步完成。"
    monkeypatch.setattr(llm, "init_chat_model", lambda *args, **kwargs: SimpleNamespace(
        invoke=lambda messages: SimpleNamespace(content=json.dumps(draft(content), ensure_ascii=False),
                                                response_metadata={"finish_reason": "stop"}, usage_metadata={})
    ))
    result = llm.generate_draft(LLMConfig("fake", "test", provider="fake"),
                                title_hint="其他栏目", prompt_hint="已提供材料", asset_paths=[])
    assert len(result["body"]) <= 1000



def test_fit_copy_does_not_add_a_model_call(monkeypatch):
    result, calls, _ = run_candidate(monkeypatch, [draft(SHORT)])
    assert result.status == "success", (result.reason, result.draft)
    assert len(calls) == 1
    assert result.post.platform["news"]["length_review"]["content_chars"] <= 220
    assert result.post.platform["news"]["length_review"]["rewrite_count"] == 0


def test_second_overlong_copy_is_rejected_without_third_call_or_clipping(monkeypatch):
    result, calls, _ = run_candidate(monkeypatch, [draft(LONG), draft(LONG)])
    assert result.status == "skipped"
    assert result.reason == "content_too_long"
    assert len(calls) == 2
    assert w._daily_news_body_quality_fields(result.draft["body"])["内容"] == LONG
    assert not result.post.assets


def test_long_comment_is_rewritten_without_cutting_it(monkeypatch):
    long_comment = ("新增的夜间公交服务有利于乘客出行，但司机轮班、站点照明以及线路之间的衔接条件仍需要相关部门继续协商并依据试行数据评估，"
                    "班次增加不能以司机休息和乘客候车安全为代价，交通部门应把排班协商与站点照明作为试行评估的重要条件，"
                    "确保便利和安全在同一套安排中落实。")
    assert len(long_comment) > 100
    result, calls, _ = run_candidate(monkeypatch, [draft(SHORT, long_comment), draft(SHORT)])
    assert result.status == "success", (result.reason, result.draft)
    assert len(calls) == 2
    assert long_comment in calls[1]["prompt_hint"]
    assert w._daily_news_body_quality_fields(result.post.body)["评价"] == COMMENT


def test_comment_in_new_target_range_does_not_trigger_a_rewrite(monkeypatch):
    comment = "新增的夜间公交服务有利于乘客出行，但司机轮班、站点照明以及线路之间的衔接条件仍需要相关部门继续协商并依据试行数据评估。"
    assert 50 <= len(comment) <= 100
    result, calls, _ = run_candidate(monkeypatch, [draft(SHORT, comment)])
    assert result.status == "success", (result.reason, result.draft)
    assert len(calls) == 1
    assert w._daily_news_body_quality_fields(result.post.body)["评价"] == comment
    assert result.post.platform["news"]["length_review"]["rewrite_count"] == 0


def test_complete_llm_body_is_kept_when_caller_requests_resummary(monkeypatch):
    content = LEAD + "公交服务设施" * 220 + "仍需按原计划逐步完成。"
    monkeypatch.setattr(llm, "init_chat_model", lambda *args, **kwargs: SimpleNamespace(
        invoke=lambda messages: SimpleNamespace(content=json.dumps(draft(content), ensure_ascii=False),
                                                response_metadata={"finish_reason": "stop"}, usage_metadata={})
    ))
    result = llm.generate_draft(LLMConfig("fake", "test", provider="fake"),
                                title_hint="每日新闻", prompt_hint="已提供原始材料",
                                asset_paths=[], preserve_body=True)
    assert result["body"] == article(content)

def test_preserved_comment_does_not_discard_an_unfinished_tail():
    comment = COMMENT + "公交司机轮班安排仍需"
    result = w._finalize_daily_news_body(article(SHORT, comment), source(), "公交", preserve_length=True)
    assert w._daily_news_body_quality_fields(result)["评价"] == comment


def test_complete_comment_missing_period_is_punctuated_without_model_call(monkeypatch):
    result, calls, _ = run_candidate(monkeypatch, [draft(SHORT, COMMENT.rstrip("。"))])
    assert result.status == "success", (result.reason, result.draft)
    assert len(calls) == 1
    assert w._daily_news_body_quality_fields(result.post.body)["评价"] == COMMENT


def test_legacy_date_metadata_is_not_counted_as_comment():
    candidate = {"body": f"内容：\n{SHORT}\n\n评价：\n{COMMENT}\n\n发布时间：2026-10-03 08:00:00"}
    assert w._review_daily_news_length(candidate, source()) == ""
    assert candidate["_length_review"]["comment_chars"] == len(COMMENT)


def test_prompt_uses_new_targets_without_changing_daily_wow():
    prompt = w._daily_news_prompt(source(), "公交")
    assert "150–220" in prompt
    assert "50–100" in prompt
    assert "20–40字" not in prompt
    assert "220-350" not in prompt
    wow_prompt = w._daily_news_prompt(source(), "公交", column=w.DAILY_WOW_CONTENT_TYPE)
    assert "220-350" in wow_prompt
    assert "concise-news" not in wow_prompt


def test_complexity_with_real_evidence_allows_bounded_extension(monkeypatch):
    content = LEAD + "".join(DETAILS[:7])
    assert 220 < len(content) <= 300
    result, calls, _ = run_candidate(monkeypatch, [draft(
        content, complexity="complex",
        complexity_reason="需交代资金来源、司机轮班及试行评估三个执行环节",
        complexity_evidence=["司机轮班需要协商", "现有交通专项资金承担试行支出"],
    )])
    assert result.status == "success", (result.reason, result.draft)
    assert len(calls) == 1
    assert result.post.platform["news"]["length_review"]["content_limit"] == 300


def test_unknown_complexity_cannot_skip_resummary(monkeypatch):
    content = LEAD + "".join(DETAILS[:7])
    result, calls, _ = run_candidate(monkeypatch, [
        draft(content, complexity="complex", complexity_reason="原文很长", complexity_evidence=["虚构依据"]),
        draft(SHORT),
    ])
    assert result.status == "success", (result.reason, result.draft)
    assert len(calls) == 2

def test_length_audit_excludes_labels_dates_and_sources():
    candidate = draft(SHORT)
    assert w._review_daily_news_length(candidate, source()) == ""
    assert candidate["_length_review"]["content_chars"] == len(SHORT)
    assert candidate["_length_review"]["comment_chars"] == len(COMMENT)


def test_second_overlong_copy_never_starts_image_generation(monkeypatch):
    monkeypatch.setattr(w, "_fetch_daily_news_related_images",
                        lambda *a, **kw: pytest.fail("rejected copy must not generate an image"))
    result, calls, _ = run_candidate(monkeypatch, [draft(LONG), draft(LONG)], auto_image_enabled=True)
    assert result.status == "skipped"
    assert len(calls) == 2


def test_failed_resummary_keeps_original_copy_without_third_call(monkeypatch):
    result, calls, _ = run_candidate(monkeypatch, [
        draft(LONG), {"_fallback_error": "simulated model unavailable"},
    ])
    assert result.status in {"skipped", "failed"}
    assert len(calls) == 2
    assert w._daily_news_body_quality_fields(result.draft["body"])["内容"] == LONG


def test_initial_candidate_enables_concise_writer_before_first_request(monkeypatch):
    result, calls, _ = run_candidate(monkeypatch, [draft(SHORT)])
    assert result.status == "success"
    assert calls[0].get("concise_news") is True
    assert "180–200字" in calls[0]["prompt_hint"]
    assert "60–80字" in calls[0]["prompt_hint"]


def test_daily_wow_does_not_enable_concise_news_writer(monkeypatch):
    _, calls, _ = run_candidate(monkeypatch, [draft(SHORT)], column=w.DAILY_WOW_CONTENT_TYPE)
    assert calls and not calls[0].get("concise_news", False)
    assert "180–200字" not in calls[0]["prompt_hint"]


def test_length_resummary_uses_same_front_loaded_writer_policy(monkeypatch):
    calls = []
    monkeypatch.setattr(w, "generate_draft", lambda *a, **kw: (calls.append(kw) or draft(SHORT)))
    _, issue = w._resummarize_daily_news_length_once(
        draft(LONG), cfgs=[LLMConfig("fake", "test", provider="fake")],
        picked=source(), prompt_norm="公交", news_prompt=w._daily_news_prompt(source(), "公交"), asset_paths=[],
    )
    assert not issue
    assert len(calls) == 1 and calls[0].get("concise_news") is True


def test_single_post_enables_concise_writer_at_actual_request_boundary(monkeypatch):
    requests = []
    cfg = LLMConfig("fake", "test", provider="fake")
    scene = LEAD + "市交通局公布公交夜间班次调整方案的概念示意，以非写实侧影表达计划立场，背景为纯色色面，所有物面留白。"

    def invoke(messages):
        requests.append(messages)
        return SimpleNamespace(content=json.dumps(draft(SHORT, image_event=scene), ensure_ascii=False),
                               response_metadata={"finish_reason": "stop"}, usage_metadata={})

    monkeypatch.setattr(llm, "init_chat_model", lambda *a, **kw: SimpleNamespace(invoke=invoke))
    monkeypatch.setattr(w, "load_llm_configs", lambda: [cfg])
    monkeypatch.setattr(w, "_fetch_daily_news_candidates_for_upload", lambda *a, **kw: ([source()], {}))
    monkeypatch.setattr(w, "_enrich_daily_news_item", lambda item: (item, {}))
    monkeypatch.setattr(w, "_focus_daily_news_item", lambda item: (item, {}))
    monkeypatch.setattr(w, "save_post", lambda post: None)
    monkeypatch.setattr(w, "save_revision", lambda revision: None)
    post = w.create_post_with_draft(
        title_hint="每日新闻", prompt_hint="公交", asset_paths=[], copy_assets=False, auto_image=False,
    )
    assert post.platform["news"]["length_review"]["rewrite_count"] == 0
    assert len(requests) == 1
    system, user = (str(message.content) for message in requests[0])
    assert "150–220字" in system and "50–100字" in system
    assert "180–200字" in system and "60–80字" in system
    assert "180–200字" not in user and "60–80字" not in user
    assert "Body <= 1000" not in system
    assert "at least 200" not in system
    assert "expand it" not in system
    assert "<= 900" not in user


def test_concise_writer_keeps_full_overlong_response_for_rejection(monkeypatch):
    content = LEAD + "公交服务设施" * 220 + "仍需按原计划逐步完成。"
    monkeypatch.setattr(llm, "init_chat_model", lambda *a, **kw: SimpleNamespace(
        invoke=lambda messages: SimpleNamespace(content=json.dumps(draft(content), ensure_ascii=False),
                                                response_metadata={"finish_reason": "stop"}, usage_metadata={})
    ))
    result = llm.generate_draft(LLMConfig("fake", "test", provider="fake"),
                                title_hint="每日新闻", prompt_hint="已提供原始材料", asset_paths=[],
                                concise_news=True)
    assert result["body"] == article(content)
    assert w._review_daily_news_length(result, source(content)) == "content_too_long"
