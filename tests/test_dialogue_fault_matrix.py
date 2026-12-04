"""组合故障矩阵与持续交付契约测试（真实 LangGraph + 隔离 PostgreSQL，无外部发布与付费调用）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
from uuid import uuid4

import httpx
from langchain_core.messages import AIMessage
import pytest

from backend.dialogue_batch import BEIJING, batch_date, draft_inventory, verify_daily_delivery
from backend.dialogue_worker import AgentRuntime, _model_tool_payload, run_agent
from backend import dialogue_tool_worker as domain
from src.ai_digest import generate as ai_gen
from src.ai_digest.models import AIDigestBrief, AIUpdateItem
from src.model_platforms import PlatformError, PlatformStore
from src.model_platforms.integration import configuration
from src.publish.draft_delivery import content_revision_fingerprint
from src.storage.files import load_post, save_post
from src.storage.models import AssetInfo, Post, PostStatus
from src.workflow import create_post as workflow
from tools.redbook_tools.tests.test_ccswitch_images import configured as ccswitch_configured
from test_conversational_agent_cancellation import no_external_work
from test_conversational_agent_domain_execute import action as domain_action
from test_conversational_agent_framework import ScriptedToolChatModel, pg_agent_checkpointer
from test_conversational_agent_service import host, set_execution
from test_conversational_agent_store import dialogue_store
from test_conversational_agent_worker import call
from test_dialogue_autonomous_delivery import LongTaskModel, begin


def _make_ai_item(url, title, summary, *, now=None):
    """构造带有效时间戳与原始摘录的 AI 资讯候选条目。"""
    stamp = (now or datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    return AIUpdateItem(title=title, summary=summary, raw_excerpt=summary, source_name="OpenAI",
                        vendor="OpenAI", product="GPT", url=url, published_at=stamp, tags=["AI动态"])


@pytest.mark.parametrize('code', ['MODEL_TIMEOUT', 'CCSWITCH_AUTH_FAILED', 'REQUEST_BUDGET_EXHAUSTED'])
def test_optional_digest_impact_falls_back_only_for_request_timeout(monkeypatch, code):
    from types import SimpleNamespace

    item = _make_ai_item('https://vendor.test/release', '模型版本发布', '厂商官方发布模型版本并开放下载。')
    cfg = SimpleNamespace(platform_snapshot={'frozen': True})
    calls = []

    def invoke(*args, **kwargs):
        calls.append(args[0])
        raise PlatformError(code, 'fixture')

    monkeypatch.setattr(ai_gen, '_invoke_ai_digest_llm', invoke)
    if code == 'MODEL_TIMEOUT':
        scores, meta = ai_gen.evaluate_ai_digest_impact_with_llm([cfg, cfg], [item])
        assert scores == ai_gen.evaluate_ai_digest_impact_with_llm([], [item])[0]
        assert meta['mode'] == 'deterministic_fallback' and code in meta['error']
    else:
        with pytest.raises(PlatformError, match=code):
            ai_gen.evaluate_ai_digest_impact_with_llm([cfg, cfg], [item])
    assert calls == [cfg]


@pytest.mark.parametrize('tool', ['generate_news', 'generate_digest', 'create_image', 'revise_draft'])
def test_local_success_is_not_unknown_platform_write(tool):
    old = {'ok': True, 'status': 'succeeded', 'side_effect_state': 'unknown', 'post_ids': ['fixture']}
    view = _model_tool_payload(tool, old)
    assert view['platform_write_attempted'] is False
    assert view['side_effect_state'] == 'local_confirmed'
    assert old['side_effect_state'] == 'unknown'
    remote = _model_tool_payload('save_draft', {'status': 'uncertain', 'side_effect_state': 'unknown'})
    assert remote['side_effect_state'] == 'unknown'


def test_ccswitch_snapshot_drives_ai_digest_impact_write_and_repair(ccswitch_configured, tmp_path, monkeypatch):
    """CC Switch 快照在 AI 评分、写稿、修订中全程走统一适配器，平台错误不被伪装成兜底成功稿。"""
    (ccswitch_configured[1] / "models_cache.json").write_text(json.dumps({"client_version": "0.171.0"}), encoding="utf-8")
    store = PlatformStore(tmp_path / "platforms", namespace="agent")
    conn = store.add_connection({"name": "CC Switch subscription", "adapter": "ccswitch_responses",
        "base_url": "http://127.0.0.1:15721/v1", "network": "local", "auth_mode": "none", "billing": "subscription"})
    model = store.add_model({"connection_id": conn["connection_id"], "upstream_model_id": "gpt-6-luna", "enabled": True},
                            store.state()["revision"])
    store.authorize(conn["connection_id"], {"roles": ["agent", "writer"], "risk_accepted": True,
                    "max_requests": 30, "expires_at": time.time() + 3600}, store.state()["revision"])
    cfg = configuration(store, store.resolve("writer", model["model_ref"], require_verified=False))
    assert cfg.api_key == ""
    monkeypatch.setattr(ai_gen, "init_chat_model",
                        lambda *a, **k: pytest.fail("platform_snapshot 不得绕过适配器调用 init_chat_model"))
    item = _make_ai_item("https://openai.test/release-note", "OpenAI adds model routing API",
                         "OpenAI adds model routing API for workspace deployments.",
                         now=datetime.now(timezone.utc) - timedelta(minutes=10))
    seen, timeouts, mode = [], [], {"fail_auth": False}
    monkeypatch.setenv("AI_DIGEST_IMPACT_TIMEOUT_S", "150")
    monkeypatch.setenv("AI_DIGEST_LLM_TIMEOUT_S", "180")

    def respond(req):
        body = json.loads(req.content)
        seen.append(body)
        timeouts.append(req.extensions["timeout"]["read"])
        if mode["fail_auth"]:
            return httpx.Response(401, json={"error": {"message": "missing oauth token"}})
        text = json.dumps(body.get("input", []), ensure_ascii=False)
        if "impact_score" in text:
            payload = {"scores": [{"index": 1, "impact_score": 92, "high_impact": True, "reason": "核心接口发布"}]}
        elif "仅修复以下失败条目" in text:
            payload = {"items": [{"url": item.url, "title": "OpenAI新增模型路由API",
                                  "summary": "OpenAI在工作区部署中新增模型路由API，支持统一配置接口调用。"}]}
        else:
            payload = {"title": "每日AI讯息", "subtitle": "OpenAI新增模型路由API",
                       "date": datetime.now(BEIJING).date().isoformat(), "source_summary": "主要来源：OpenAI。",
                       "items": [{**item.model_dump(), "title": "OpenAI新增模型路由API",
                                  "summary": "OpenAI在工作区部署中新增模型路由API，支持统一配置接口调用。"}]}
        event = {"type": "response.completed", "response": {"status": "completed", "id": "fixture",
            "output": [{"type": "message", "content": [{"type": "output_text",
                "text": json.dumps(payload, ensure_ascii=False)}]}]}}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content="data: " + json.dumps(event, ensure_ascii=False) + "\n\n")

    from src.model_platforms import runtime as mp_runtime
    orig = mp_runtime.RuntimeClient.__init__
    monkeypatch.setattr(mp_runtime.RuntimeClient, "__init__",
        lambda self, st, *, transport=None: orig(self, st, transport=transport or httpx.MockTransport(respond)))

    scores, meta = ai_gen.evaluate_ai_digest_impact_with_llm([cfg], [item], threshold=70)
    assert meta["mode"] == "llm_hybrid" and scores[item.dedupe_key]["high_impact"] is True
    brief = ai_gen.generate_ai_digest_brief_with_llm([cfg], [item], target_count=1)
    assert len(brief.items) == 1 and "路由API" in brief.items[0].title
    repaired = ai_gen.repair_ai_digest_brief_with_llm([cfg], brief.model_copy(update={"items": [item]}), [item])
    assert repaired.items[0].title == "OpenAI新增模型路由API"
    assert len(seen) == 3
    assert timeouts[:2] == [150, 180]

    mode["fail_auth"] = True
    monkeypatch.setattr(workflow, "collect_ai_digest_updates", lambda **kw: ([item], {}))
    monkeypatch.setattr(workflow, "_uploaded_ai_digest_history_keys", lambda **kw: set())
    monkeypatch.setattr(workflow, "load_llm_configs", lambda: [cfg])
    monkeypatch.setenv("AI_DIGEST_IMPACT_SUPERVISOR", "0")
    monkeypatch.setenv("AI_DIGEST_HIGH_IMPACT_SCORE", "0")
    with pytest.raises(PlatformError, match="CCSWITCH_AUTH_FAILED"):
        workflow.create_daily_ai_digest_posts(asset_paths=[], lookback_days=2)


def test_unqualified_fallback_digest_is_exposed_and_rejected_by_inventory_and_review(domain_action):
    """未经模型成稿的 fallback 简报暴露错误状态，且不被库存或审查当作合格成稿。"""
    from PIL import Image
    day = domain_action.context["current_date"][:10]
    now = datetime.fromisoformat(domain_action.context["current_date"])
    item = _make_ai_item("https://vendor.test/ai-update", "某厂商发布新版推理引擎",
                         "某厂商今日发布新版推理引擎，支持本地批量离线部署与量化加载。", now=now - timedelta(hours=2))
    card = domain_action.root / "fallback-card.png"
    Image.new("RGB", (64, 64), color=(240, 240, 240)).save(card)
    post = Post(title="每日AI讯息", body="1. 某厂商发布新版推理引擎\n某厂商今日发布新版推理引擎。",
        assets=[AssetInfo(path=str(card))],
        platform={"dialogue": {"batch_date": day, "column": "ai_digest"},
                  "ai_digest": {"generation_mode": "fallback",
                                "llm_error": "daily ai digest LLM generation failed: Missing credentials",
                                "fallback_unqualified": True, "items": [item.model_dump()],
                                "brief": AIDigestBrief(date=day, items=[item]).model_dump(), "source_meta": {}}})
    with domain._environment(domain_action.env):
        retained = domain._retain([post], domain_action.context, "ai_digest")
    assert retained["fallback_unqualified"] is True and retained["quality_passed"] is False
    assert "Missing credentials" in retained["llm_error"]
    compact = _model_tool_payload("generate_digest", retained)
    assert compact["fallback_unqualified"] is True and "Missing credentials" in compact["llm_error"]
    assert compact["posts"][0]["ai_digest_status"]["fallback_unqualified"] is True

    domain_action.context["owned_post_ids"].append(post.id)
    review = domain_action.execute("review_draft", {"post_id": post.id})
    assert review["passed"] is False, json.dumps(review, ensure_ascii=False, default=str)[:1200]
    assert any("AI_DIGEST_FALLBACK_UNQUALIFIED" in e for e in review["errors"])
    inv = draft_inventory([post.id], day, base=domain_action.root / "data")
    assert inv["drafts"][0]["fallback_unqualified"] is True and inv["drafts"][0]["local_ready"] is False
    complete, report = verify_daily_delivery({"targets": {"ai_digest": 1}, "save": False}, inv)
    assert complete is False and "待修复/兜底未达标 1 条" in report


@pytest.mark.parametrize('retain_subset', [False, True])
def test_ai_digest_revise_draft_regenerates_body_and_cards_synchronously(domain_action, monkeypatch, retain_subset):
    """revise_draft 支持 AI 资讯按原 URL 修订，保持来源、日期与图卡一致。"""
    from PIL import Image
    from src.ai_digest import render as ai_render
    day = domain_action.context["current_date"][:10]
    now = datetime.fromisoformat(domain_action.context["current_date"]) - timedelta(hours=2)
    item = _make_ai_item("https://cedar.test/release", "Cedar AI releases batch SDK",
                         "Cedar AI releases batch SDK so developers can submit offline inference queues.", now=now)
    original_items = [item.model_dump()]
    if retain_subset:
        original_items.append(_make_ai_item('https://search.test/snippet', '搜索结果称有模型发布',
                                            '现有材料没有提供可核对细节。', now=now).model_dump())
    old_card = domain_action.root / "old-card.png"
    Image.new("RGB", (32, 32), color=(100, 100, 100)).save(old_card)
    old_card_bytes = old_card.read_bytes()
    post = Post(title="每日AI讯息", body="旧兜底正文", assets=[AssetInfo(path=str(old_card))],
        platform={"dialogue": {"batch_date": day, "column": "ai_digest"},
                  "ai_digest": {"generation_mode": "fallback", "llm_error": "initial timeout",
                                "fallback_unqualified": True, "items": original_items,
                                "brief": AIDigestBrief(date=day, items=original_items).model_dump(), "source_meta": {}}})
    save_post(post, base=domain_action.root / "data")
    domain_action.context["owned_post_ids"].append(post.id)

    renders = []
    def fake_render_cards(brief, dest_dir):
        renders.append(str(dest_dir))
        dest = Path(dest_dir)
        dest.mkdir(parents=True, exist_ok=True)
        out = dest / "card-1.png"
        img = Image.new("RGB", (256, 256))
        img.putdata([((x * 7) % 256, (y * 5) % 256, ((x + y) * 3) % 256) for y in range(256) for x in range(256)])
        img.save(out)
        return [out]

    monkeypatch.setattr(ai_render, "render_ai_digest_cards", fake_render_cards)
    bad = domain_action.execute("revise_draft", {"post_id": post.id,
        "expected_revision": content_revision_fingerprint(post),
        "items": [{"url": "https://unknown.test/fake", "title": "Cedar发布批量SDK", "summary": "Cedar发布批量SDK支持离线推理队列。"}]})
    assert bad["ok"] is False and bad["error_code"] == "UNMATCHED_SOURCE_URL"
    if retain_subset:
        for urls in ([], ['https://unknown.test/fake'], [item.url, item.url]):
            invalid = domain._revise_ai_digest_draft(post, {'retain_urls': urls}, domain_action.context)
            assert invalid['unchanged'] and invalid['error_code'] == 'UNMATCHED_SOURCE_URL'
    good = domain_action.execute("revise_draft", {"post_id": post.id,
        "expected_revision": content_revision_fingerprint(post),
        **({'retain_urls': [item.url]} if retain_subset else {}),
        "items": [{"url": item.url, "title": "Cedar AI发布批量推理SDK",
                   "summary": "Cedar AI发布批量推理SDK，开发者可提交离线推理队列任务。"}]})
    assert good["ok"] is True, json.dumps(good, ensure_ascii=False, default=str)[:1500]
    assert good["generation_mode"] == "llm" and good["fallback_unqualified"] is False
    reloaded = load_post(post.id, base=domain_action.root / "data")
    assert "Cedar AI发布批量推理SDK" in reloaded.body
    assert reloaded.platform["ai_digest"]["fallback_unqualified"] is False
    assert len(reloaded.assets) == 1
    assert (domain_action.root / reloaded.assets[0].path).is_file()
    assert old_card.read_bytes() == old_card_bytes
    assert len(renders) == 1
    assert [row['url'] for row in reloaded.platform['ai_digest']['items']] == [item.url]
    revisions = list((domain_action.root / 'data' / 'posts' / post.id / 'revisions').glob('*.json'))
    assert len(revisions) == 1
    before = json.loads(revisions[0].read_text(encoding='utf-8'))['content']['before']
    assert len(before['platform']['ai_digest']['items']) == len(original_items)


def test_ai_digest_blocked_does_not_interrupt_independent_news_and_replaces_cleanly(
        dialogue_store, pg_agent_checkpointer, tmp_path):
    """AI 稿审查不通过且连续被名额拒绝时不中断独立新闻，并可凭审查结论完成替换。"""
    from src.agent.capabilities.store import CapabilityStore
    store, cid = dialogue_store
    CapabilityStore(store.knowledge, namespace=store.namespace).ensure_schema()
    _, saver = pg_agent_checkpointer
    execution = begin(store, cid, "生成2条每日新闻和1篇每日AI资讯，保存到草稿箱")
    env = {"REDBOOK_RUNTIME_ROOT": str(tmp_path)}
    news_ids = [uuid4().hex, uuid4().hex]
    bad_ai_id, good_ai_id = uuid4().hex, uuid4().hex
    today = batch_date()

    def execute(name, args, action):
        if name == "generate_digest":
            first = not (tmp_path / "data/posts" / bad_ai_id / "post.json").exists()
            pid = bad_ai_id if first else good_ai_id
            post = Post(id=pid, title="AI资讯候选", body="内容正文", assets=[AssetInfo(path=str(tmp_path / "card.png"))],
                platform={"dialogue": {"batch_date": today, "column": "ai_digest"},
                          "ai_digest": {"generation_mode": "llm", "items": [{"title": "x", "summary": "y", "url": "https://a.test"}]}})
            save_post(post, base=tmp_path / "data")
            return {"ok": True, "post_ids": [pid], "revision_fingerprint": content_revision_fingerprint(post)}
        if name == "generate_news":
            idx = int(args["material_id"])
            post = Post(id=news_ids[idx], title=f"独立新闻{idx}", body="经过核验的新闻正文。",
                assets=[AssetInfo(path=str(tmp_path / "news.png"))],
                platform={"dialogue": {"batch_date": today, "column": "daily_news"},
                          "news": {"column": "daily_news", "material_id": args["material_id"], "source_url": f"https://news.test/{idx}"}})
            save_post(post, base=tmp_path / "data")
            return {"ok": True, "post_ids": [news_ids[idx]], "revision_fingerprint": content_revision_fingerprint(post)}
        if name == "review_draft":
            p = load_post(args["post_id"], base=tmp_path / "data")
            rev = content_revision_fingerprint(p)
            if args["post_id"] == bad_ai_id:
                return {"ok": True, "post_id": p.id, "passed": False,
                        "errors": ["AI_DIGEST_SOURCE_EXPIRED: 条目已过期"], "revision_fingerprint": rev}
            return {"ok": True, "post_id": p.id, "passed": True, "revision_fingerprint": rev}
        assert name == "save_draft"
        p = load_post(args["post_id"], base=tmp_path / "data")
        p.status = PostStatus.saved_draft
        p.platform["xhs_draft"] = {"revision_fingerprint": content_revision_fingerprint(p)}
        save_post(p, base=tmp_path / "data")
        return {"ok": True, "post_ids": [p.id], "platform_receipt_confirmed": True,
                "revision_fingerprint": p.platform["xhs_draft"]["revision_fingerprint"]}

    class SmartFaultModel(LongTaskModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            res = super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
            for tc in res.generations[0].message.tool_calls:
                if tc["name"] == "replace_local_draft":
                    goal = store.session(cid)["goal"]
                    slot = next(s for s in goal["slots"].values() if s.get("post_id") == bad_ai_id)
                    rev = next(a for a in store.actions(cid) if a["tool"] == "review_draft")
                    tc["args"] = {"post_id": bad_ai_id, "expected_slot_version": slot["version"],
                                  "expected_revision": content_revision_fingerprint(load_post(bad_ai_id, base=tmp_path / "data")),
                                  "evidence_action_id": rev["id"]}
            return res

    responses = [
        call("generate_digest", {"column": "ai_digest"}, "ai-1"),
        call("review_draft", {"post_id": bad_ai_id}, "rev-bad-ai"),
        call("generate_digest", {"column": "ai_digest", "instructions": "retry-1"}, "ai-dup-1"),
        call("generate_digest", {"column": "ai_digest", "instructions": "retry-2"}, "ai-dup-2"),
        call("generate_digest", {"column": "ai_digest", "instructions": "retry-3"}, "ai-dup-3"),
        call("generate_news", {"material_id": "0", "column": "daily_news"}, "n-0"),
        call("save_draft", {"post_id": news_ids[0]}, "s-0"),
        call("generate_news", {"material_id": "1", "column": "daily_news"}, "n-1"),
        call("save_draft", {"post_id": news_ids[1]}, "s-1"),
        call("replace_local_draft", {"post_id": bad_ai_id, "expected_revision": "0" * 64,
                                     "expected_slot_version": 1, "evidence_action_id": "placeholder"}, "rep-ai"),
        call("generate_digest", {"column": "ai_digest", "instructions": "fresh"}, "ai-2"),
        call("review_draft", {"post_id": good_ai_id}, "rev-good-ai"),
        call("save_draft", {"post_id": good_ai_id}, "s-ai"),
        AIMessage(content="全部 2 条新闻与 1 篇 AI 资讯已保存草稿。"),
    ]
    with saver() as (checkpoint, _):
        outcome = run_agent(store, cid, execution, SmartFaultModel(responses=responses), checkpoint, env=env, executor=execute)
    info = json.dumps({"state": outcome["state"], "goal": outcome["goal"].get("reason"),
                       "reqs": outcome["requests"],
                       "acts": [(a["tool"], a["status"], a["error_code"]) for a in outcome["actions"]]},
                      ensure_ascii=False, default=str)[:3000]
    assert outcome["state"] == "idle" and outcome["goal"]["state"] == "completed", info
    assert outcome["requests"] == [] and outcome["goal"]["counts"]["saved"] == 3, info
    slot = outcome["goal"]["slots"]["ai_digest:01"]
    assert slot["post_id"] == good_ai_id and slot["history"][0]["post_id"] == bad_ai_id
    assert slot["history"][0]["reason_code"] in {"SOURCE_EXPIRED", "QUALITY_REVIEW_FAILED"}


def test_duplicate_material_instruction_variant_and_same_event_deduplication(
        dialogue_store, pg_agent_checkpointer, tmp_path):
    """同材料改 instructions、同 URL 换 material_id 均不会重复生成第二篇有效草稿。"""
    store, cid = dialogue_store
    _, saver = pg_agent_checkpointer
    execution = begin(store, cid, "生成2条每日新闻，只保留本地")
    env = {"REDBOOK_RUNTIME_ROOT": str(tmp_path)}
    mat_dir = tmp_path / "dialogue" / cid / "materials"
    mat_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(BEIJING).strftime("%Y%m%dT%H%M%SZ")
    for mid, url, title in [("m1", "https://example.org/story-alpha?utm_source=feed", "某地启动城市地下管网智能化改造工程"),
                            ("m2", "https://example.org/story-alpha", "某地启动城市地下管网智能化改造工程"),
                            ("m3", "https://example.org/story-beta", "国家天文台公布脉冲星阵列最新巡天观测数据")]:
        (mat_dir / f"{mid}.json").write_text(json.dumps({"conversation_id": cid, "namespace": store.namespace,
            "material_id": mid, "days": 1, "item": {"title": title, "url": url, "seendate": stamp,
            "source": "示例日报", "domain": "example.org", "description": title}}, ensure_ascii=False), encoding="utf-8")
    created = []

    def execute(name, args, action):
        raw = json.loads((mat_dir / f"{args['material_id']}.json").read_text(encoding="utf-8"))["item"]
        p = Post(title=raw["title"][:18], body="核验正文。", assets=[AssetInfo(path=str(tmp_path / "img.png"))],
            platform={"dialogue": {"batch_date": batch_date(), "column": "daily_news"},
                      "news": {"column": "daily_news", "material_id": args["material_id"], "source_url": raw["url"], "picked": raw}})
        save_post(p, base=tmp_path / "data")
        created.append(p.id)
        return {"ok": True, "post_ids": [p.id], "revision_fingerprint": content_revision_fingerprint(p)}

    responses = [
        call("generate_news", {"material_id": "m1", "column": "daily_news", "instructions": "正常写"}, "g-1"),
        call("generate_news", {"material_id": "m1", "column": "daily_news", "instructions": "换个角度写"}, "g-dup-mid"),
        call("generate_news", {"material_id": "m2", "column": "daily_news"}, "g-dup-url"),
        call("generate_news", {"material_id": "m3", "column": "daily_news"}, "g-3"),
        AIMessage(content="完成两篇独立新闻。"),
    ]
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, ScriptedToolChatModel(responses=responses), checkpoint,
                           env=env, directory=tmp_path / "dialogue", executor=execute)
    assert len(created) == 2
    assert result["goal"]["state"] == "completed" and result["requests"] == []


def test_transient_timeout_retries_once_and_pre_save_review_failure_keeps_save_budget(
        dialogue_store, pg_agent_checkpointer, tmp_path):
    """暂时超时允许受限重试一次，且保存前本地审查失败不永久耗尽保存配额。"""
    store, cid = dialogue_store
    _, saver = pg_agent_checkpointer
    execution = begin(store, cid, "生成1条每日新闻，保存到草稿箱")
    env = {"REDBOOK_RUNTIME_ROOT": str(tmp_path)}
    pid = uuid4().hex
    attempts = {"gen": 0, "save": 0}

    def execute(name, args, action):
        if name == "generate_news":
            attempts["gen"] += 1
            if attempts["gen"] == 1:
                return {"ok": False, "status": "failed", "error_code": "MODEL_TIMEOUT", "retryable": True,
                        "side_effect_state": "not_started", "error": {"code": "MODEL_TIMEOUT", "message": "temporary timeout"}}
            post = Post(id=pid, title="初稿", body="缺少配图前的初稿", assets=[AssetInfo(path=str(tmp_path / "img.png"))],
                platform={"dialogue": {"batch_date": batch_date(), "column": "daily_news"},
                          "news": {"column": "daily_news", "material_id": "m1"}})
            save_post(post, base=tmp_path / "data")
            return {"ok": True, "post_ids": [pid], "revision_fingerprint": content_revision_fingerprint(post)}
        if name == "save_draft":
            attempts["save"] += 1
            post = load_post(pid, base=tmp_path / "data")
            if attempts["save"] == 1:
                return {"ok": False, "status": "failed", "error_code": "DRAFT_REVIEW_FAILED", "retryable": False,
                        "side_effect_state": "not_started", "error": "DRAFT_REVIEW_FAILED: 日期格式需修正"}
            post.status = PostStatus.saved_draft
            post.platform["xhs_draft"] = {"revision_fingerprint": content_revision_fingerprint(post)}
            save_post(post, base=tmp_path / "data")
            return {"ok": True, "post_ids": [pid], "platform_receipt_confirmed": True,
                    "revision_fingerprint": post.platform["xhs_draft"]["revision_fingerprint"]}
        assert name == "revise_draft"
        post = load_post(pid, base=tmp_path / "data")
        post.body = args["body"]
        save_post(post, base=tmp_path / "data")
        return {"ok": True, "post_id": pid, "post_ids": [pid], "revision_fingerprint": content_revision_fingerprint(post)}

    class ReviseHelperModel(LongTaskModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            res = super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
            for tc in res.generations[0].message.tool_calls:
                if tc["name"] == "revise_draft":
                    tc["args"]["expected_revision"] = content_revision_fingerprint(load_post(pid, base=tmp_path / "data"))
            return res

    responses = [
        call("generate_news", {"material_id": "m1", "column": "daily_news"}, "gen-timeout"),
        call("generate_news", {"material_id": "m1", "column": "daily_news"}, "gen-retry-ok"),
        call("save_draft", {"post_id": pid}, "save-precheck-fail"),
        call("revise_draft", {"post_id": pid, "expected_revision": "0" * 64, "body": "修正后的合格正文"}, "rev-1"),
        call("save_draft", {"post_id": pid}, "save-after-fix"),
        AIMessage(content="恢复并保存成功。"),
    ]
    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, ReviseHelperModel(responses=responses), checkpoint, env=env, executor=execute)
    assert attempts == {"gen": 2, "save": 2}
    assert result["goal"]["state"] == "completed" and result["requests"] == []


@pytest.mark.parametrize('side_effect,expected', [('not_started', 2), ('unknown', 1)])
def test_legacy_image_admission_timeout_retries_once_only_when_not_started(
        dialogue_store, pg_agent_checkpointer, tmp_path, side_effect, expected):
    store, cid = dialogue_store
    _, saver = pg_agent_checkpointer
    execution = begin(store, cid, '为已有草稿生成配图')
    post = Post(title='Retained text', body='Verified body.')
    save_post(post, base=tmp_path / 'data')
    action, _ = store.claim_action(cid, execution, 'seed', 'generate_news', {})
    store.finish_action(action['id'], 'succeeded', {'post_ids': [post.id]})
    store.grant(cid, 'create_image', calls=3, post_ids=[post.id])
    attempts = []
    def execute(name, args, action):
        attempts.append(name)
        return {'ok': False, 'status': 'failed', 'error_code': 'TOOL_EXECUTION_FAILED',
                'retryable': False, 'side_effect_state': side_effect,
                'error': {'message': 'AI image required; provider=ccswitch failed: '
                    'RESOURCE_MEMORY_WAIT_TIMEOUT: image waited 120s; pressure=normal; no remote action started'}}
    with saver() as (checkpoint, _):
        state = run_agent(store, cid, execution, ScriptedToolChatModel(responses=[
            *[call('create_image', {'post_id': post.id}, f'image-{n}') for n in range(3)],
            AIMessage(content='Waiting for recovery.')]), checkpoint,
            env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert attempts == ['create_image'] * expected
    assert state['requests'] and state['requests'][0]['tool'] == 'create_image'
    assert load_post(post.id, base=tmp_path / 'data').body == post.body


def test_ai_wool_empty_result_releases_slot_and_reports_honestly(dialogue_store, pg_agent_checkpointer, tmp_path):
    """AI 福利 0 条合格结果时释放预留并标记 no_qualified_items，不残留 action_unknown。"""
    store, cid = dialogue_store
    _, saver = pg_agent_checkpointer
    execution = begin(store, cid, "生成1条AI鸡蛋，只保留本地")

    def execute(name, args, action):
        return {"ok": True, "post_ids": [], "posts": [], "gap": True, "empty_result": True,
                "outcome": "no_qualified_items", "reason": "今日没有可核验且仍可领取的AI福利"}

    with saver() as (checkpoint, _):
        result = run_agent(store, cid, execution, ScriptedToolChatModel(responses=[
            call("generate_digest", {"column": "ai_wool"}, "wool-0"),
            AIMessage(content="今日没有查到可领取的AI福利，未伪造空稿。")]),
            checkpoint, env={"REDBOOK_RUNTIME_ROOT": str(tmp_path)}, executor=execute)
    slot = result["goal"]["slots"]["ai_wool:01"]
    assert slot["state"] == "no_qualified_items"
    assert slot["active_reservation_key"] is None and slot["active_action_id"] is None
    assert result["goal"]["state"] == "completed" and "无可领取条目" in result["goal"]["reason"]


@pytest.mark.parametrize('stop_before_result', [False, True], ids=['after-ledger-commit', 'before-ledger-commit'])
def test_mid_conversation_supplement_crash_recovery_and_explicit_topic_gate(
        dialogue_store, pg_agent_checkpointer, tmp_path, stop_before_result):
    """同一对话中途补充必选主题与数量、旧执行中断后本地草稿恢复及主题硬验收。"""
    store, cid = dialogue_store
    _, saver = pg_agent_checkpointer
    env = {"REDBOOK_RUNTIME_ROOT": str(tmp_path)}
    p1_id, p2_id, p3_id = uuid4().hex, uuid4().hex, uuid4().hex
    today = batch_date()
    exec1 = begin(store, cid, "生成2条每日新闻，保存到草稿箱")

    def execute_phase1(name, args, action):
        if name == "generate_news" and args["material_id"] == "1":
            p = Post(id=p1_id, title="高铁调图新进展", body="全国铁路实施新运行图。",
                     assets=[AssetInfo(path=str(tmp_path / "1.png"))],
                     platform={"dialogue": {"batch_date": today, "column": "daily_news"},
                               "news": {"column": "daily_news", "material_id": "1", "source_url": "https://n.test/1"}})
            save_post(p, base=tmp_path / "data")
            return {"ok": True, "post_ids": [p1_id], "revision_fingerprint": content_revision_fingerprint(p)}
        if name == "save_draft" and args["post_id"] == p1_id:
            p = load_post(p1_id, base=tmp_path / "data")
            p.status = PostStatus.saved_draft
            p.platform["xhs_draft"] = {"revision_fingerprint": content_revision_fingerprint(p)}
            save_post(p, base=tmp_path / "data")
            return {"ok": True, "post_ids": [p1_id], "platform_receipt_confirmed": True,
                    "revision_fingerprint": p.platform["xhs_draft"]["revision_fingerprint"]}
        p2 = Post(id=p2_id, title="新能源汽车出口增长", body="一季度汽车出口数据公布。",
                  assets=[AssetInfo(path=str(tmp_path / "2.png"))],
                  platform={"dialogue": {"batch_date": today, "column": "daily_news", "action_id": action["id"],
                                         "conversation_id": cid},
                            "news": {"column": "daily_news", "material_id": "2", "source_url": "https://n.test/2"}})
        save_post(p2, base=tmp_path / "data")
        goal = store.session(cid)["goal"]
        store.transition(cid, state="paused", goal={**goal, "state": "paused"})
        if stop_before_result:
            raise RuntimeError('DIALOGUE_STOPPED: fixture pause after saving post.json')
        return {"ok": True, "post_ids": [p2_id]}

    with saver() as (checkpoint, _):
        with pytest.raises(RuntimeError, match="DIALOGUE_STOPPED"):
            run_agent(store, cid, exec1, LongTaskModel(responses=[
                call("generate_news", {"material_id": "1", "column": "daily_news"}, "g1"),
                call("save_draft", {"post_id": p1_id}, "s1"),
                call("generate_news", {"material_id": "2", "column": "daily_news"}, "g2")]),
                checkpoint, env=env, directory=tmp_path / "dialogue", executor=execute_phase1)
    store.abandon(cid, exec1)

    exec2 = begin(store, cid, "再加1条每日新闻，包含一条女性权益新闻")
    saved_calls = []

    def execute_phase2(name, args, action):
        if name == "save_draft":
            saved_calls.append(args["post_id"])
            p = load_post(args["post_id"], base=tmp_path / "data")
            p.status = PostStatus.saved_draft
            p.platform["xhs_draft"] = {"revision_fingerprint": content_revision_fingerprint(p)}
            save_post(p, base=tmp_path / "data")
            return {"ok": True, "post_ids": [p.id], "platform_receipt_confirmed": True,
                    "revision_fingerprint": p.platform["xhs_draft"]["revision_fingerprint"]}
        assert name == "generate_news" and args["material_id"] == "3"
        p3 = Post(id=p3_id, title="多地完善职场女性权益保障机制", body="人社部门出台生育友好与女性平等就业支持措施。",
                  assets=[AssetInfo(path=str(tmp_path / "3.png"))],
                  platform={"dialogue": {"batch_date": today, "column": "daily_news"},
                            "news": {"column": "daily_news", "material_id": "3", "source_url": "https://n.test/3"}})
        save_post(p3, base=tmp_path / "data")
        return {"ok": True, "post_ids": [p3_id], "revision_fingerprint": content_revision_fingerprint(p3)}

    with saver() as (checkpoint, _):
        final = run_agent(store, cid, exec2, LongTaskModel(responses=[
            call("save_draft", {"post_id": p2_id}, "s2"),
            call("generate_news", {"material_id": "3", "column": "daily_news"}, "g3"),
            call("save_draft", {"post_id": p3_id}, "s3"),
            AIMessage(content="3条新闻（含女性权益主题）已全部保存。")]),
            checkpoint, env=env, directory=tmp_path / "dialogue", executor=execute_phase2)
    info = json.dumps({"state": final["state"], "goal": {k: final["goal"].get(k) for k in
                       ("state", "reason", "delivery", "requirements", "target")},
                       "msgs": [m["content"][:300] for m in final["messages"][-3:]],
                       "acts": [(a["tool"], a["status"], a["error_code"], str(a["result"])[:160]) for a in final["actions"]],
                       "reqs": final["requests"]}, ensure_ascii=False, default=str)[:4000]
    assert p1_id not in saved_calls
    assert saved_calls == [p2_id, p3_id], info
    assert final["goal"]["delivery"]["targets"] == {"daily_news": 3}, info
    assert any(r["topic"] == "女性权益" for r in final["goal"]["requirements"]), info
    assert final["goal"]["state"] == "completed" and final["goal"]["counts"]["saved"] == 3, info


@pytest.mark.parametrize('mismatch', ['', 'conversation_id', 'action_id', 'column', 'batch_date', 'missing-owner'])
def test_recovery_requires_exact_persisted_ownership(dialogue_store, tmp_path, mismatch):
    from test_dialogue_delivery_slots import begin as begin_slots, reserve, inventory, draft, DAY
    store, cid = dialogue_store
    execution, goal = begin_slots(store, cid)
    assert reserve(store, cid, execution, goal, 'crashed-generation')
    act, _ = store.claim_action(cid, execution, 'crashed-call', 'generate_news',
        {'column': 'daily_news', 'material_id': 'original'}, business_key='crashed-generation')
    binding = {'conversation_id': cid, 'action_id': act['id'], 'column': 'daily_news', 'batch_date': DAY}
    if mismatch == 'missing-owner':
        binding.pop('conversation_id')
    elif mismatch:
        binding[mismatch] = 'different-binding'
    post = Post(title='Retained artifact', body='Verified fixture.', platform={'dialogue': binding})
    save_post(post, base=tmp_path / 'data')
    store.abandon(cid, execution)
    resumed = uuid4().hex
    store.transition(cid, state='running', execution_id=resumed)
    # An unbound same-column inventory row must never be adopted as this action's output.
    result = store.ensure_delivery_slots(cid, resumed, inventory(draft('unrelated')),
                                         data_directory=tmp_path / 'data')
    slot = result['slots']['daily_news:01']
    assert slot['post_id'] == (None if mismatch else post.id)
    assert slot['active_action_id'] is None and slot['active_reservation_key'] is None
    assert load_post(post.id, base=tmp_path / 'data').id == post.id


def test_configured_profile_retries_only_unstarted_save(dialogue_store, pg_agent_checkpointer, tmp_path):
    store, cid = dialogue_store
    _, saver = pg_agent_checkpointer
    execution = begin(store, cid, '生成1条每日新闻，保存到草稿箱')
    pid = uuid4().hex
    attempts = []

    def execute(name, args, action):
        attempts.append(name)
        if name == 'generate_news':
            post = Post(id=pid, title='Fixture news', body='Verified fixture.',
                assets=[AssetInfo(path=str(tmp_path / 'image.png'))],
                platform={'dialogue': {'batch_date': batch_date(), 'column': 'daily_news'}})
            save_post(post, base=tmp_path / 'data')
            return {'ok': True, 'post_ids': [pid], 'revision_fingerprint': content_revision_fingerprint(post)}
        assert name == 'save_draft'
        if attempts.count(name) == 1:
            return {'ok': False, 'status': 'missing_capability', 'error_code': 'PROFILE_NOT_CONFIGURED',
                    'side_effect_state': 'not_started', 'error': 'PROFILE_NOT_CONFIGURED: fixture'}
        post = load_post(pid, base=tmp_path / 'data')
        revision = content_revision_fingerprint(post)
        post.status = PostStatus.saved_draft
        post.platform['xhs_draft'] = {'revision_fingerprint': revision}
        save_post(post, base=tmp_path / 'data')
        return {'ok': True, 'post_ids': [pid], 'revision_fingerprint': revision, 'platform_receipt_confirmed': True}

    env = {'REDBOOK_RUNTIME_ROOT': str(tmp_path)}
    with saver() as (checkpoint, _):
        first = run_agent(store, cid, execution, LongTaskModel(responses=[
            call('generate_news', {'column': 'daily_news', 'material_id': 'one'}, 'generate'),
            call('save_draft', {'post_id': pid}, 'first-save')]), checkpoint, env=env, executor=execute)
    request = first['requests'][0]
    assert request['diagnostics']['can_reconfigure_model'] is False
    assert first['goal']['slots']['daily_news:01']['state'] != 'write_unknown'
    store.answer(cid, request['id'], request['version'], {'decision': 'configured'})
    resumed = uuid4().hex
    store.transition(cid, state='starting', execution_id=resumed, input={
        'kind': 'resume', 'request_id': request['id'], 'answer': {'decision': 'configured'},
        'round_started_at': store.session(cid)['input']['round_started_at']})
    with saver() as (checkpoint, _):
        final = run_agent(store, cid, resumed, LongTaskModel(responses=[
            call('save_draft', {'post_id': pid}, 'retry-save'),
            AIMessage(content='保存完成。')]), checkpoint, env=env, executor=execute)
    assert attempts == ['generate_news', 'save_draft', 'save_draft']
    assert final['goal']['state'] == 'completed' and final['requests'] == []


@pytest.mark.parametrize('tool,reason,model_config', [
    ('mcp_call', 'CAPABILITY_UNKNOWN: missing server', False),
    ('save_draft', 'PROFILE_NOT_CONFIGURED: choose profile', False),
    ('generate_digest', 'CREDENTIAL_UNAVAILABLE: missing writer credentials', True),
    ('controller', 'MODEL_TIMEOUT: temporary timeout', True),
])
def test_diagnostics_only_offer_model_changes_for_model_errors(dialogue_store, tmp_path, tool, reason, model_config):
    store, cid = dialogue_store
    execution = begin(store, cid, '生成1条每日新闻')
    store.transition(cid, state='running')
    runtime = AgentRuntime(store, cid, execution, env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)})
    assert runtime.build_diagnostics('configuration', tool=tool, reason=reason)['can_reconfigure_model'] is model_config


def test_review_failures_belong_to_revision_and_verified_repairs_clear_legacy_failures(tmp_path):
    post = Post(title='Fixture revision', body='Verified revised body.',
        assets=[AssetInfo(path=str(tmp_path / 'image.png'))],
        platform={'dialogue': {'batch_date': batch_date(), 'column': 'daily_news'}})
    revision = content_revision_fingerprint(post)
    post.status = PostStatus.saved_draft
    post.platform['xhs_draft'] = {'revision_fingerprint': revision}
    save_post(post, base=tmp_path / 'data')
    old_failure = {'tool': 'save_draft', 'arguments': {'post_id': post.id}, 'status': 'failed',
                   'result': {'error_code': 'DRAFT_REVIEW_FAILED', 'error': 'Old review failure'}}
    repair = {'tool': 'revise_draft', 'arguments': {'post_id': post.id}, 'status': 'succeeded',
              'result': {'revision_fingerprint': revision, 'review': {'passed': True, 'errors': []}}}
    inv = lambda rows: draft_inventory([post.id], batch_date(), base=tmp_path / 'data', actions=rows)['drafts'][0]
    assert inv([old_failure])['quality_failed'] is True
    assert inv([old_failure])['saved_platform_draft'] is False
    assert inv([repair, old_failure])['quality_failed'] is False
    assert inv([repair, old_failure])['saved_platform_draft'] is True
    old_failure['result']['revision_fingerprint'] = 'previous-revision'
    assert inv([old_failure])['quality_failed'] is False
    new_failure = {'tool': 'review_draft', 'arguments': {'post_id': post.id}, 'status': 'succeeded',
                   'result': {'revision_fingerprint': revision, 'passed': False, 'errors': ['New failure']}}
    assert inv([new_failure, repair, old_failure])['saved_platform_draft'] is False


@pytest.mark.parametrize('tool', ['review_draft', 'revise_draft', 'save_draft'])
@pytest.mark.parametrize('quality_error', ['', 'NEWS_SOURCE_EXPIRED: stale material'])
def test_missing_image_review_routes_to_images_without_marking_delivery_ready(tmp_path, tool, quality_error):
    from backend.dialogue_slots import action_quality_failure_code, replacement_reason

    post = Post(title='Fixture missing image', body='Verified body.',
        platform={'dialogue': {'batch_date': batch_date(), 'column': 'daily_news'}})
    save_post(post, base=tmp_path / 'data')
    readiness = ['at least 1 image asset is required']
    review = {'passed': False, 'errors': readiness + ([quality_error] if quality_error else []),
              'readiness_errors': readiness, 'revision_fingerprint': content_revision_fingerprint(post)}
    action = {'id': 'review', 'dedupe_key': 'review-key', 'tool': tool,
              'arguments': {'post_id': post.id}, 'status': 'succeeded',
              'result': {**review, **({'review': review} if tool == 'revise_draft' else {})}}
    if tool == 'save_draft':
        action.update(status='failed', error_code='DRAFT_REVIEW_FAILED')
        action['result'].update(review=review, side_effect_state='not_started')
    assert bool(action_quality_failure_code(action)) is bool(quality_error)
    inventory = draft_inventory([post.id], batch_date(), base=tmp_path / 'data', actions=[action])
    row = inventory['drafts'][0]
    assert row['quality_failed'] is bool(quality_error)
    assert not row['local_ready'] and not row['saved_platform_draft']
    goal = {'delivery': {'targets': {'daily_news': 1}, 'save': True},
            'slots': {'daily_news:01': {'post_id': post.id, 'column': 'daily_news', 'state': 'text_ready'}}}
    slot = goal['slots']['daily_news:01']
    expected = '' if quality_error else 'REPLACEMENT_EVIDENCE_REQUIRED'
    assert replacement_reason(goal, slot, row, [action], action['id']) == expected
    runtime = AgentRuntime(None, 'fixture', 'fixture', env={})
    steps = runtime.actionable_summary(goal, inventory, actions=[])
    assert steps['actionable'][0]['tool'] == ('revise_draft' if quality_error else 'create_image')
    assert verify_daily_delivery(goal['delivery'], inventory)[0] is False


@pytest.mark.parametrize('phrase', ['日期且内容完整', '真实且不重复', '来源可靠且可核验'])
def test_quality_requirements_are_not_literal_topics_and_old_goals_recover(phrase):
    from backend.dialogue_batch import explicit_requirements
    from backend.dialogue_goal import settle_delivery
    assert explicit_requirements(f'请选择有{phrase}的事件补齐') == []
    topics = explicit_requirements('需要包含一条女性权益新闻和一条内容审核政策新闻')
    assert topics[0]['topic'] == '女性权益'
    quality = {'kind': 'topic', 'topic': phrase, 'keywords': [phrase]}
    goal = {'turns': 0, 'delivery': {'targets': {'daily_news': 1}, 'save': True},
            'requirements': [quality, topics[0]]}
    draft = {'post_id': 'fixture', 'column': 'daily_news', 'image_count': 1, 'local_ready': True,
             'saved_platform_draft': True, 'topic_blob': '职场女性权益新规'}
    inventory = {'drafts': [draft], 'batch_date': batch_date()}
    assert verify_daily_delivery(goal['delivery'], inventory, requirements=goal['requirements'])[0]
    recovered = settle_delivery(goal, inventory, [])
    assert recovered['state'] == 'completed'
    assert recovered['requirements'] == [topics[0]] and goal['requirements'] == [quality, topics[0]]
    draft['topic_blob'] = '无关事件'
    assert not verify_daily_delivery(goal['delivery'], inventory, requirements=goal['requirements'])[0]
    draft.update(topic_blob='女性权益', saved_platform_draft=False)
    assert not verify_daily_delivery(goal['delivery'], inventory, requirements=goal['requirements'])[0]
    assert explicit_requirements('包含一条内容审核政策新闻')[0]['topic'] == '内容审核政策'


def test_read_watchdog_allows_distinct_inspections_and_caps_same_call_loops(dialogue_store, tmp_path):
    """首次检查多篇不同草稿不误触空转阈值，相同请求重复空转被精准限流。"""
    store, cid = dialogue_store
    execution = begin(store, cid, "生成3条每日新闻")
    store.transition(cid, state="running")
    runtime = AgentRuntime(store, cid, execution, env={"REDBOOK_RUNTIME_ROOT": str(tmp_path)})
    runtime.register_delivery({"targets": {"daily_news": 3}, "save": True})
    assert runtime.count_delivery_read("list_materials", {"offset": 0, "limit": 10}) == 0
    assert runtime.count_delivery_read("list_materials", {"offset": 10, "limit": 10}) == 0
    assert runtime.count_delivery_read("list_materials", {"offset": 0, "limit": 10}) == 0
    assert runtime.count_delivery_read("list_materials", {"offset": 0, "limit": 10}) == 0
    assert runtime.count_delivery_read("list_materials", {"offset": 0, "limit": 10}) >= 6
    pids = []
    for idx in range(3):
        args = {"column": "daily_news", "material_id": f"m-{idx}"}
        assert runtime.task_authorized("generate_news", args, f"k-{idx}")
        act, _ = store.claim_action(cid, execution, f"c-{idx}", "generate_news", args, business_key=f"k-{idx}")
        p = Post(title=f"稿件{idx}", body="正文", platform={"news": {"column": "daily_news", "material_id": f"m-{idx}"}})
        save_post(p, base=tmp_path / "data")
        store.finish_action(act["id"], "succeeded", {"post_ids": [p.id]})
        pids.append(p.id)
    for pid in pids:
        assert runtime.count_delivery_read("inspect_draft", {"post_id": pid}) == 0
    assert runtime.count_delivery_read("inspect_draft", {"post_id": pids[0]}) == 1


@pytest.mark.parametrize("pause_on_conflict", [False, True])
def test_read_watchdog_contention_keeps_delivery_and_honors_pause(dialogue_store, tmp_path, monkeypatch, pause_on_conflict):
    store, cid = dialogue_store
    execution = begin(store, cid, "生成3条每日新闻")
    store.transition(cid, state="running")
    runtime = AgentRuntime(store, cid, execution, env={"REDBOOK_RUNTIME_ROOT": str(tmp_path)})
    runtime.register_delivery({"targets": {"daily_news": 3}, "save": True})
    transition = store.transition
    conflicts = []

    def contend(*args, **kwargs):
        if kwargs.get("expected_goal") is not None and len(conflicts) < 3:
            current = store.session(cid)["goal"]
            conflicts.append(True)
            transition(cid, goal={**current, "progress_revision": len(conflicts)})
            if pause_on_conflict and len(conflicts) == 3:
                transition(cid, state="paused")
            return None
        return transition(*args, **kwargs)

    monkeypatch.setattr(store, "transition", contend)
    args = {"offset": 0, "limit": 10}
    if pause_on_conflict:
        with pytest.raises(RuntimeError, match="DIALOGUE_STOPPED"):
            runtime.count_delivery_read("list_materials", args)
    else:
        assert runtime.count_delivery_read("list_materials", args) == 0
        assert store.session(cid)["goal"]["progress_revision"] == 3
        for _ in range(3):
            assert runtime.count_delivery_read("list_materials", args) == 0
        assert runtime.count_delivery_read("list_materials", args) >= 6


def test_structured_diagnostics_and_model_resume_refresh_controls(host, tmp_path, monkeypatch):
    """恢复时严格区分“刷新同一模型凭据快照”与“显式重配模型”。"""
    from backend import dialogue
    from src.model_platforms import RuntimeClient
    service, store, cid = host
    monkeypatch.setattr(dialogue, "Thread", type("NoThread", (), {"__init__": lambda self, **kw: None, "start": lambda self: None}))
    p_store = PlatformStore(tmp_path / "platforms", namespace="agent")
    c1 = p_store.add_connection({"name": "Conn A", "adapter": "openai_chat", "base_url": "http://127.0.0.1:18080/v1",
                                 "network": "local", "auth_mode": "none", "billing": "free"})
    m1 = p_store.add_model({"connection_id": c1["connection_id"], "upstream_model_id": "model-a", "enabled": True},
                           p_store.state()["revision"])
    p_store.authorize(c1["connection_id"], {"roles": ["agent", "writer"], "risk_accepted": True,
                      "max_requests": 10, "expires_at": time.time() + 1800}, p_store.state()["revision"])
    mock_client = RuntimeClient(p_store, transport=httpx.MockTransport(lambda req: httpx.Response(200, json={
        "id": "1", "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]})))
    p_store.check(m1["model_ref"], "text", mock_client)
    old_snap = p_store.resolve("writer", m1["model_ref"])
    p_store.authorize(c1["connection_id"], {"roles": ["agent", "writer"], "risk_accepted": True,
                      "max_requests": 50, "expires_at": time.time() + 7200}, p_store.state()["revision"])
    frozen = {"MODEL_PLATFORMS_DIR": str(tmp_path / "platforms"), "MODEL_PLATFORMS_NAMESPACE": "agent",
              "RUN_MODEL_SNAPSHOTS": json.dumps({"writer": old_snap}, ensure_ascii=False)}
    set_execution(store, cid, state="waiting_input", model_env=frozen)
    req1 = store.request(cid, store.session(cid)["execution_id"], "configuration", {
        "tool": "generate_digest", "arguments": {"column": "ai_digest"},
        "reason": "CREDENTIAL_UNAVAILABLE: 写稿连接授权已更新", "allowed_decisions": ["configured", "answer"]}, key="cfg-1")
    service.answer(cid, req1["id"], {"version": req1["version"], "decision": "configured", "refresh_model_env": False})
    snap = json.loads(store.session(cid)["model_env"]["RUN_MODEL_SNAPSHOTS"])["writer"]
    assert snap["model_ref"] == m1["model_ref"]
    assert snap["authorization"]["max_requests"] == 50

    store.transition(cid, state="waiting_input")
    req2 = store.request(cid, store.session(cid)["execution_id"], "configuration", {
        "tool": "controller", "arguments": {}, "reason": "MODEL_NOT_CONFIGURED",
        "allowed_decisions": ["configured", "answer"]}, key="cfg-2")
    service.answer(cid, req2["id"], {"version": req2["version"], "decision": "configured", "refresh_model_env": True})
    assert store.session(cid)["model_env"] == {}
    assert "model/reconfigured" in [e["kind"] for e in store.snapshot(cid)["events"]]
