import importlib
import json
from types import SimpleNamespace

from src.config import LLMConfig
from src.workflow.create_post import _normalize_daily_news_image_event
import pytest


def test_writer_requests_subject_action_before_conceptual_composition(monkeypatch):
    generate = importlib.import_module("src.llm.generate")
    fact = "英国央行行长警告人工智能热潮可能引发市场冲击。"
    scene = fact + "英国央行行长警告人工智能热潮的概念示意，以非写实侧影表达立场，背景为纯色色面，物面无字。"
    answer = {"title": "英国央行警告AI市场风险", "body": "内容：\n" + fact + "\n\n评价：\n仍需关注风险。",
              "topics": [], "image_event": scene}
    calls = []

    def invoke(messages):
        calls.append(messages)
        return SimpleNamespace(content=json.dumps(answer, ensure_ascii=False))

    monkeypatch.setattr(generate, "init_chat_model", lambda *args, **kwargs: SimpleNamespace(invoke=invoke))
    draft = generate.generate_draft(LLMConfig(provider="fake", model="fake", api_key="test"),
                                    title_hint="每日新闻", prompt_hint=fact, asset_paths=[])
    system = calls[0][0].content
    assert "的概念示意，绘制：" in system
    assert "Do not put reported allegations, quotations, statistics or proposed outcomes in the drawable part" in system
    assert "Thursday means 周四, not a calendar date derived from metadata" in system
    assert "only if the source explicitly confirms their physical co-presence" in system
    assert "show only the identified speaker" in system
    assert draft["body"] == answer["body"]
    assert _normalize_daily_news_image_event(scene, picked=SimpleNamespace(title=fact, description=fact),
                                            title=draft["title"], body=draft["body"], prompt_norm="每日新闻") == scene


@pytest.mark.parametrize("subject", ["英国央行", "法国央行"])
def test_compact_scene_expands_only_the_writers_own_lead(subject):
    from src.workflow.create_post import _daily_news_alternate_scene

    fact = "英国央行行长警告人工智能热潮可能引发市场冲击。"
    lead = fact.replace("英国央行", subject)
    scene = "非写实央行行长侧影，背景为纯色色面。"
    body = "内容：\n" + fact
    prefix = lead + lead[:-1] + "的概念示意，绘制："
    assert _daily_news_alternate_scene(lead + "绘制：无字剪影。", fact, body) == prefix + "无字剪影。"
    accepted = _normalize_daily_news_image_event(lead + "绘制：" + scene, picked=SimpleNamespace(content=fact),
                                                title="英国央行警告AI市场风险", body=body, prompt_norm="")
    assert accepted == (prefix + scene if lead == fact else "")


def test_single_sentence_editorial_scene_keeps_verified_subject_and_action():
    fact = "英国央行行长警告人工智能热潮可能引发市场冲击。"
    scene = "英国央行行长警告人工智能热潮的概念示意，以非写实侧影表达立场，背景为纯色色面。"
    audit = {}
    assert _normalize_daily_news_image_event(scene, picked=SimpleNamespace(title=fact, description=fact),
                                            title="英国央行警告AI市场风险", body="内容：\n" + fact,
                                            prompt_norm="每日新闻", audit=audit) == scene
    assert audit["accepted"] is True
    assert audit["evidence_sentence"] in fact
    assert audit["supported_anchors"]


def test_explicit_drawing_keeps_evidence_but_rejects_an_unverified_setting():
    fact = "检方称这名议员涉嫌在办公室伪造采购文件。"
    prefix = fact + fact[:-1] + "的概念示意，绘制："
    body = "内容：\n" + fact + "被告否认指控。"
    args = dict(picked=SimpleNamespace(content="prosecutors alleged procurement fraud"),
                title="检方指称议员伪造采购文件", body=body, prompt_norm="每日新闻")
    scene = prefix + "几张没有标识的文件叠在纯色底上。"
    assert _normalize_daily_news_image_event(scene, **args) == scene
    excluded_setting = prefix + "几张没有标识的采购文件叠在纯色底上，不画办公室、麦克风。"
    assert _normalize_daily_news_image_event(excluded_setting, **args) == excluded_setting
    assert _normalize_daily_news_image_event(prefix + "不画麦克风，办公室里两人相对而坐。", **args) == ""
    assert _normalize_daily_news_image_event(prefix + "两人在会议室相对而坐。", **args) == ""
    assert _normalize_daily_news_image_event(fact + "议员被定罪的概念示意，绘制：空白纸张。", **args) == ""


@pytest.mark.parametrize(("detail", "drawing", "accepted"), [
    ("", "一只手将无字投票纸放入投票箱。", False),
    ("报道未说明是否使用纸票或票箱。", "一只手将无字投票纸放入投票箱。", False),
    ("委员通过纸质选票表决，选票现场投入票箱。", "手把投票纸投入投票箱。", True),
    ("", "纯色底上以非写实色块表达上调，不要画投票纸或投票箱。", True),
    ("", "多名无特征议员举手投票。", False),
    ("报道问是否采用举手表决。", "多名委员以举手表决。", False),
    ("委员以举手表决方式决定是否调整利率。", "多名委员以举手表决。", True),
])
def test_vote_result_does_not_invent_the_voting_method(detail, drawing, accepted):
    fact = "美联储利率制定委员会一致投票，将基准利率上调。"
    scene = fact + fact[:-1] + "的概念示意，绘制：" + drawing
    assert bool(_normalize_daily_news_image_event(scene,
        picked=SimpleNamespace(content=fact + detail),
        title="美联储上调基准利率", body="内容：\n" + fact + detail, prompt_norm="每日新闻")) is accepted


@pytest.mark.parametrize("visual", [
    "英国央行行长的概念示意，以非写实侧影表达立场。",
    "英国央行行长驾驶赛车的概念示意，背景为纯色色面。",
    "概念示意图采用纯色背景，以无名人物侧影表达立场。",
])
def test_editorial_scene_still_needs_source_action_not_only_copied_provenance(visual):
    fact = "英国央行行长警告人工智能热潮可能引发市场冲击。"
    for scene in (visual, fact + visual):
        assert _normalize_daily_news_image_event(scene, picked=SimpleNamespace(title=fact, description=fact),
                                                title="英国央行警告AI市场风险", body="内容：\n" + fact,
                                                prompt_norm="每日新闻") == ""


def test_students_reported_abducted_does_not_establish_school_gate_scene():
    lead = "警方称，一所中学遇袭，学生遭绑架。"
    prefix = lead + lead[:-1] + "的概念示意，绘制："
    args = dict(picked=SimpleNamespace(content=lead), title="中学遇袭学生遭绑架", body="内容：\n" + lead, prompt_norm="")
    assert not _normalize_daily_news_image_event(prefix + "几名学生被武装人员带离校门。", **args)
    assert not _normalize_daily_news_image_event(prefix + "数名学生剪影正被带离校门。", **args)
    assert not _normalize_daily_news_image_event(prefix + "用封闭的深色框体围住一群学生剪影。", **args)
    assert not _normalize_daily_news_image_event(prefix + "学生剪影身处铁笼中。", **args)
    assert not _normalize_daily_news_image_event(prefix + "教室里门框破裂，地面散落碎片。", **args)
    assert _normalize_daily_news_image_event(prefix + "校舍轮廓旁，落下的书袋与空座形成醒目对照。", **args)
    args["body"] += "警方确认中学校舍门框破裂。"
    assert _normalize_daily_news_image_event(prefix + "中学校舍门框破裂。", **args)


@pytest.mark.parametrize("drawing, accepted", [
    ("法国边界轮廓外有一支指向外侧但未越过边界的箭头，轮廓内陈列文物。", False),
    ("一支箭头从法国轮廓内指向境外。", False),
    ("一件文物陈列在静态的法国轮廓内，不画指向外侧的箭头。", True),
    ("一件文物陈列在封闭展柜内，使用简洁的玻璃边框。", True),
    ("展柜轮廓旁有指向外侧的箭头，用于指引观众离场。", True),
])
def test_permanent_export_restriction_cannot_be_drawn_as_outbound_motion(drawing, accepted):
    lead = "苏富比将拍卖一件文物。"
    args = dict(picked=SimpleNamespace(content=lead), title="苏富比将拍卖一件文物",
                body="内容：\n" + lead + "买家不得让它永久离开法国，但经批准可临时出境。", prompt_norm="")
    scene = lead + lead[:-1] + "的概念示意，绘制：" + drawing
    assert bool(_normalize_daily_news_image_event(scene, **args)) is accepted


def test_actual_approved_temporary_loan_can_have_a_directional_scene():
    lead = "文物已获准临时送抵意大利展出。"
    scene = lead + lead[:-1] + "的概念示意，绘制：法国边界旁向外箭头示意本次借展，展柜内陈列文物。"
    assert _normalize_daily_news_image_event(scene, picked=SimpleNamespace(content=lead), title="文物获准借展意大利",
        body="内容：\n" + lead + "文物不能永久离开法国。", prompt_norm="")
