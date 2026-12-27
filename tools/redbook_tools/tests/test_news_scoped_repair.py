from dataclasses import replace
import pytest
from src.workflow.news_contracts import ReviewIssue, StageContext, TextArtifact, SceneArtifact
from src.workflow.news_repairs import plan_repair, apply_repair, repair_draft

CONTEXT = StageContext("run", "exec", "news", "candidate", "account", "frozen", pipeline_version="staged_v2")
TEXT = TextArtifact("市政府调整公交", "市政府公布夜间公交计划，实施日期仍待确认。", "后续应关注末班车时刻与司机排班能否同步落实。")


def test_comment_patch_keeps_approved_content_byte_identical():
    request = plan_repair(TEXT, [ReviewIssue("comment_too_long", "comment", repairable=True)], context=CONTEXT)
    fixed = apply_repair(TEXT, {"comment":"末班车安排仍待交通部门正式确认。"}, request=request)
    assert fixed.content == TEXT.content
    assert fixed.title == TEXT.title


def test_scene_failure_can_only_change_scene():
    scene = SceneArtifact(TEXT.version, "evidence", "旧场景")
    request = plan_repair(scene, [ReviewIssue("image_scene_unverified", "scene", repairable=True)], context=CONTEXT)
    fixed = apply_repair(scene, {"scene_prompt":"公交车辆概念示意，无文字"}, request=request)
    assert fixed.text_hash == TEXT.version
    with pytest.raises(ValueError, match="unauthorized"):
        apply_repair(scene, {"text_hash":"different"}, request=request)


def test_patch_rejects_wrong_base_and_unrelated_fields():
    request = plan_repair(TEXT, [ReviewIssue("comment_too_long", "comment", repairable=True)], context=CONTEXT)
    with pytest.raises(ValueError, match="base"):
        apply_repair(replace(TEXT, content="changed"), {"comment":"ok"}, request=request)
    with pytest.raises(ValueError, match="unauthorized"):
        apply_repair(TEXT, {"content":"changed"}, request=request)


def test_scene_repair_does_not_call_full_writer_or_change_body():
    from src.images.auto_image import NEWS_DRAWING_MARKER

    draft = {"title":TEXT.title,"body":"内容：\n原始正文。\n\n评价：\n原始评价。\n\n日期：2026-10-10", "image_event":"旧场景"}
    calls = []
    def model(**kwargs):
        calls.append(kwargs)
        return {"image_event":"新场景"}
    fixed = repair_draft(draft, "image_scene_unverified", source_prompt="原文", generate_patch=model)
    assert fixed["body"] == draft["body"]
    assert fixed["image_event"] == "原始正文。原始正文" + NEWS_DRAWING_MARKER + "新场景"
    assert len(calls) == 1
    assert '"image_event"' in calls[0]["user_prompt"]
    assert "原始评价" not in calls[0]["user_prompt"]
    assert "原文" not in calls[0]["user_prompt"]
    with pytest.raises(ValueError, match="unauthorized"):
        repair_draft(draft, "image_scene_unverified", source_prompt="原文",
                     generate_patch=lambda **_: {"image_event":"新场景", "body":"偷偷改稿"})


def test_comment_only_patch_keeps_date_source_and_content():
    body = "内容：\n原始正文。\n\n评价：\n过长评价。\n\n日期：2026-10-10\n\n来源：官方"
    fixed = repair_draft({"title":"标题","body":body}, "comment_too_long", source_prompt="原文",
                         generate_patch=lambda **_: {"comment":"简洁评价。"})
    assert fixed["body"] == body.replace("过长评价。", "简洁评价。")


def test_truncated_title_prefix():
    from src.workflow.create_post import _is_source_title_cut
    title = "理光宣布 GR IV 系列相机将在日"
    assert _is_source_title_cut(title, title + "本涨价，涨幅超一成")
    assert not _is_source_title_cut(title + "本涨价", title + "本涨价，涨幅超一成")
    assert not _is_source_title_cut("理光将上调日本市场相机出货价格", title + "本涨价")
    assert _is_source_title_cut("全球最小英文文本转语音", "“全球最小英文文本转语音 AI 模型”：示例发布")


def test_verified_short_headline():
    from src.workflow.create_post import _verified_short_headline, _daily_news_title_has_bad_language
    from test_news_concise_length import draft, SHORT
    original = "市交通局计划在中心城区试行周末公交夜间班次调整方案"
    item = dict(draft(SHORT), title=original)
    for bad in ("市交通局试行夜间公交", "市交通局计划撤销公交线路", "市交通局计划试行2条公交线路",
                "市交通局未计划试行夜间公交", "某公司计划试行夜间公交", None):
        assert not _verified_short_headline(dict(item, short_title=bad), original, "")
    valid = "市交通局计划试行夜间公交"
    assert _verified_short_headline(dict(item, short_title=valid), original, "") == valid
    headline = "Gradium开源Phonon模型"
    evidence = "内容：\nGradium开源了三款轻量级Phonon语音模型。"
    assert not _daily_news_title_has_bad_language(headline, evidence=evidence)
    assert _daily_news_title_has_bad_language(headline, evidence="另一家公司发布了英文模型。")
    assert _daily_news_title_has_bad_language("Gradium Phonon语音模型", evidence=evidence)


def test_overlong_content_with_missing_comment():
    draft = {"body": "内容：\n" + "上海公交线路调整。" * 30 + "\n\n日期：2026-12-16\n\n来源：本地"}
    def repair(**kw):
        assert "required_fields" in kw["user_prompt"]
        return {"content": "上海调整部分公交线路。", "comment": "乘客换乘时间缩短。"}
    result = repair_draft(draft, "content_too_long", source_prompt="材料", generate_patch=repair)
    assert result["body"] == "内容：\n上海调整部分公交线路。\n\n评价：\n乘客换乘时间缩短。\n\n日期：2026-12-16\n\n来源：本地"


def test_approved_copy_not_rewritten():
    draft = {"title": "上海调整部分公交班次", "body": "内容：\n旧正文。\n\n评价：\n原评价。"}
    for field in ("comment", "title"):
        with pytest.raises(ValueError, match="unauthorized"):
            repair_draft(draft, "content_too_long", source_prompt="原文",
                         generate_patch=lambda **_: {"content":"新正文。", field:"越权修改。"})


def test_numeric_repair_requests_content_and_rejects_editorial_notes():
    from src.workflow.create_post import _daily_news_body_has_prompt_leak
    draft = {"title": "法院同意复审", "body": "内容：\n法院同意复审8300万美元诽谤判决。\n\n评价：\n原评价。"}
    def repair(**kw):
        assert '"required_fields": ["content"]' in kw['user_prompt']
        return {"content": "法院同意复审诽谤判决。"}
    result = repair_draft(draft, 'unsupported_numeric_claim', source_prompt='原文',
                          numeric_clauses=['法院同意复审8300万美元诽谤判决'], generate_patch=repair)
    assert result['body'].endswith('原评价。')
    assert _daily_news_body_has_prompt_leak("判决金额报道未在此处列明。")
    assert not _daily_news_body_has_prompt_leak("法院表示未公开当事人身份。")


def test_title_repair_can_restore_only_missing_comment():
    draft = {"title": "标题", "body": "内容：\n合格事实。\n\n日期：2026-12-16"}
    patch = {"title": "新标题", "comment": "新评价。"}
    fixed = repair_draft(draft, "generic_title", source_prompt="原文", generate_patch=lambda **_: patch)
    assert fixed["body"] == "内容：\n合格事实。\n\n评价：\n新评价。\n\n日期：2026-12-16"
    with pytest.raises(ValueError, match="unauthorized"):
        repair_draft(fixed, "generic_title", source_prompt="原文", generate_patch=lambda **_: patch)


def test_same_line_patch_cannot_leak_other_sections():
    draft = {"body": "内容：\n原正文。\n\n评价：\n原评价。"}
    fixed = repair_draft(draft, "content_too_long", source_prompt="原文",
                         generate_patch=lambda **_: {"content": "完整的首句。次句。评价：另一条评价。"})
    assert fixed["body"] == "内容：\n完整的首句。次句。\n\n评价：\n原评价。"


def test_content_resummary_is_complete_not_sliced():
    fixed = repair_draft({"title":"标题","body":"内容：\n旧正文。\n\n评价：\n评价。"}, "content_too_long",
        source_prompt="原文", generate_patch=lambda **_: {"content":"完整的新总结。"})
    assert fixed["body"] == "内容：\n完整的新总结。\n\n评价：\n评价。"


@pytest.mark.parametrize("linebreak", [r"\n", "<br>", "<BR /> "])
def test_numeric_repair_keeps_escaped_section_boundaries_before_rendering(linebreak):
    from src.workflow.create_post import _ensure_daily_news_sections

    raw = r"内容：\n调查涉及上千名学生。\n\n评价：不能只看账号数量。\n\n日期：2026-12-10\n\n来源：BBC"
    body = _ensure_daily_news_sections(raw.replace(r"\n", linebreak), "")
    fixed = repair_draft({"body": body}, "unsupported_numeric_claim", source_prompt="",
                         generate_patch=lambda **_: {"content": "调查涉及1400多名学生。"})
    assert fixed["body"].splitlines() == ["内容：", "调查涉及1400多名学生。", "评价：不能只看账号数量。",
                                         "日期：2026-12-10", "来源：BBC"]


def test_numeric_and_length_repair_together():
    draft = {"title": "某地公交系统计划调整公交线路并新增一条跨区直达公交线路",
             "body": "内容：\n" + "该市调整部分公交线路。" * 21 + "全年客流达300万人次。\n\n评价：\n原评价。"}
    def fix(**kwargs):
        assert "required_fields" in kwargs["user_prompt"]
        return {"title": "该市调整跨区公交线路", "content": "该市调整部分公交线路。去年客流约300万人次。"}
    result = repair_draft(draft, "unsupported_numeric_claim", numeric_clauses=["全年客流达300万人次"],
                          source_prompt="材料", generate_patch=fix)
    assert result["title"] == "该市调整跨区公交线路"
    assert result["body"].endswith("去年客流约300万人次。\n\n评价：\n原评价。")
    with pytest.raises(ValueError, match="unauthorized"):
        repair_draft(draft, "unsupported_numeric_claim", source_prompt="材料",
                     generate_patch=lambda **kw: dict(fix(**kw), comment="替换评价"))


def test_numeric_fix_replaces_only_the_identified_non_lead_sentence():
    draft = {"body": "内容：\n前领导人返回西班牙。他的政党在2022年支持组阁。协议涉及特赦。\n\n评价：\n原评价。"}
    def repair(**kwargs):
        assert "原始资料" in kwargs["user_prompt"] and "他的政党在2022年支持组阁。" in kwargs["user_prompt"]
        return {"sentence": "他的政党在2023年支持组阁。"}
    fixed = repair_draft(draft, "unsupported_numeric_claim", source_prompt="原始资料",
                         numeric_clauses=["2022年支持组阁"], generate_patch=repair)
    assert fixed["body"] == draft["body"].replace("2022", "2023")
    for invalid in ("片段", "评价：改写。", "修正。新增。", "新内容。\n来源：伪造。"):
        with pytest.raises(ValueError):
            repair_draft(draft, "unsupported_numeric_claim", source_prompt="", numeric_clauses=["2022年"],
                         generate_patch=lambda **_: {"sentence": invalid})


def test_numeric_sentence_prompt_preserves_context_and_competing_evidence():
    lines = ["报道标题", "背景。", "无关段落。", "当局公布了时间表。", "The bill will expire on 19 March.",
             "但延期仍需表决。", "无关采访。", "另有公告。", "The vote is on 19 March.", "议会未确认出席人数。"]
    draft = {"body": "内容：\n议会通过法案。法案于3月19日到期。\n\n评价：\n应公开表决进度。"}
    prompts = []
    def patch(**kwargs):
        prompts.append(kwargs["user_prompt"])
        return {"sentence": "法案将于3月19日到期。"}
    result = repair_draft(draft, "unsupported_numeric_claim", source_prompt="核对状态",
                          numeric_source="\n".join(lines), numeric_clauses=["法案于3月19日到期"], generate_patch=patch)
    assert all(lines[i] in prompts[0] for i in (0, 3, 4, 5, 7, 8, 9))
    assert "无关采访" not in prompts[0] and "核对状态" in prompts[0]
    assert prompts[0].endswith('{"sentence":"修正后的一个完整中文句子。"}')
    with pytest.raises(ValueError, match="invalid sentence repair"):
        repair_draft(draft, "unsupported_numeric_claim", source_prompt="", numeric_clauses=["3月19日"],
                     generate_patch=lambda **_: {"sentence": "修正后的一个完整中文句子。"})
    assert result["body"] == draft["body"].replace("法案于", "法案将于")
    repair_draft(draft, "unsupported_numeric_claim", source_prompt="核对状态",
                 numeric_source="\n".join(lines).replace("19 March", "20 March"),
                 numeric_clauses=["法案于3月19日到期"], generate_patch=patch)
    assert "无关采访" in prompts[1] and "20 March" in prompts[1]


@pytest.mark.parametrize("clauses", [["2022年"], ["支持"], ["2023年", "2024年"], ["未匹配"]])
def test_numeric_repair_requires_whole_content_for_ambiguous_or_lead_edits(clauses):
    draft = {"body": "内容：\n2022年开始。2023年支持。2024年支持。\n\n评价：\n原评价。"}
    fixed = repair_draft(draft, "unsupported_numeric_claim", source_prompt="", numeric_clauses=clauses,
                         generate_patch=lambda **_: {"content": "完整事件。补充背景。"})
    assert fixed["body"] == "内容：\n完整事件。补充背景。\n\n评价：\n原评价。"


def test_content_repair_can_refresh_image_grounding_in_the_same_call():
    def repair(*, system_prompt, user_prompt):
        assert "材料少可短写" in system_prompt and "须在150" not in system_prompt
        return {"content": "新正文。", "image_event": "新场景"}

    draft = {"title":"标题", "body":"内容：\n旧正文。\n\n评价：\n评价。", "image_event":"旧场景"}
    fixed = repair_draft(draft, "missing_lead_event", source_prompt="原文", generate_patch=repair)
    assert fixed["body"] == draft["body"].replace("旧正文。", "新正文。")
    assert fixed["image_event"] == "新场景"
    with pytest.raises(ValueError, match="unauthorized"):
        repair_draft(draft, "missing_lead_event", source_prompt="原文",
                     generate_patch=lambda **_: {"title":"新标题", "image_event":"新场景"})


@pytest.mark.parametrize("pipeline,repair", [
    *(('staged_v2', repair) for repair in ("scene", "comment", "generic_comment", "waiting_comment", "missing_comment")),
    ("legacy", "scene"),
])
def test_candidate_staged_mode_repairs_scene_without_second_writer(monkeypatch, pipeline, repair):
    from src.workflow import create_post as w
    from src.news.daily_news import NewsItem
    from src.config import LLMConfig
    facts = ("市政府公布夜间公交调整计划，新增班次仍在研究，具体实施时间尚未确认。"
             "交通部门表示，换乘站将同步研究末班车衔接，运营公司需要根据客流调整车辆调度。"
             "乘客协会要求补充站点照明和候车安全措施，工会代表则提出司机轮班安排需要协商。"
             "财政部门解释，资金来源将使用既有交通专项预算，议会委员会将在审查报告中公开实施进展。")
    picked = NewsItem(title="市政府公布夜间公交计划",url="https://example.org/bus",description=facts,
                      content=facts*3,seendate="2026-10-10 08:00:00",source="test",domain="example.org",language="zh")
    calls=[]
    def writer(*a, **kw):
        calls.append("writer")
        comment = "夜间公交的便利不能以牺牲候车安全和司机休息为代价。"
        if repair == "waiting_comment":
            comment = "后续影响有待进一步观察，实际效果仍需后续信息明确。"
        elif repair == "missing_comment":
            comment = ""
        elif repair != "scene":
            comment *= 3
        return {"title":picked.title,"body":f"内容：\n{facts}\n\n评价：\n{comment}", "image_event":"bad" if repair == "scene" else "accepted", "topics":[]}
    def patch(*a, **kw):
        calls.append("patch")
        if repair == "scene":
            return {"image_event":"accepted"}
        return {"comment": "公交班次仍在研究，不是已经定论的结果，乘客暂需留意后续公告。" if repair == "generic_comment"
                else "夜间公交的便利不能以牺牲候车安全和司机休息为代价。"}
    def scene(value, **kw):
        accepted = value == "accepted" or value.endswith(w.NEWS_DRAWING_MARKER + "accepted")
        kw["audit"].update(accepted=accepted,reason="test")
        return value if accepted else ""
    monkeypatch.setattr(w,"generate_draft",writer)
    monkeypatch.setattr(w,"generate_json",patch)
    monkeypatch.setattr(w,"_normalize_daily_news_image_event",scene)
    monkeypatch.setattr(w,"save_post", lambda *a, **k: None)
    monkeypatch.setattr(w,"save_revision", lambda *a, **k: None)
    with w.ModelWorkQueues(llm_workers=1,image_workers=1) as queue:
        queue.pipeline_version=pipeline
        result=w._prepare_daily_news_candidate(candidate_index=1,picked=picked,cfgs=[LLMConfig(provider="fake",model="fake",api_key="test")],
            asset_paths=[],copy_assets=False,auto_image_enabled=False,prompt_norm="公交",viewpoint_norm="无视角评价",target_count=1,
            single_material_mode=False,base_meta={},progress_callback=None,model_queues=queue,post_quality_callback=None,
            prepared=(picked,{}, {},picked))
    if repair == "generic_comment":
        assert result.status == "skipped"
        assert result.reason == "generic_body"
    else:
        assert result.status=="success", (result.reason, calls, result.error, result.draft.get("_length_review"), w._daily_news_body_quality_fields(result.draft.get("body", "")))
    assert calls==["writer","patch"]
    assert facts in result.post.body
