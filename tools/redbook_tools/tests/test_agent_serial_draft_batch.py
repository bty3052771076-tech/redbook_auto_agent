from contextlib import nullcontext
import json
import os
from pathlib import Path
from time import perf_counter

import pytest
from PIL import Image

from apps import cli
from src.agent.editorial_agent import AgentJob
from src.publish import playwright_steps as browser
from src.storage.models import AssetInfo, Post


@pytest.mark.parametrize("reason", ["XHS_WRITE_UNCERTAIN", "XHS_LOGIN_REQUIRED", "XHS_RISK_BLOCKED"])
def test_serial_draft_batch_stops_before_next_external_write(reason):
    posts = [Post(title=str(i)) for i in range(3)]
    called = []

    def upload(job, post, context):
        called.append(post.id)
        return (True, "saved") if len(called) == 1 else (False, reason)

    result = cli._upload_agent_drafts_serially(AgentJob("daily_news", "news"), posts, {}, upload)
    assert called == [post.id for post in posts[:2]]
    assert result[posts[0].id] == (True, "saved")
    assert result[posts[2].id][0] is False
    assert reason in result[posts[2].id][1]


def test_serial_draft_batch_keeps_independent_nonterminal_results():
    posts = [Post(title=str(i)) for i in range(3)]
    called = []

    def upload(job, post, context):
        called.append(post.id)
        return post is not posts[1], "local validation failed" if post is posts[1] else "saved"

    result = cli._upload_agent_drafts_serially(AgentJob("daily_news", "news"), posts, {}, upload)
    assert called == [post.id for post in posts]
    assert [result[post.id][0] for post in posts] == [True, False, True]


def test_serial_draft_batch_exception_is_not_blindly_retried():
    posts = [Post(title=str(i)) for i in range(2)]
    called = []

    def upload(job, post, context):
        called.append(post.id)
        raise ConnectionError("browser response lost")

    result = cli._upload_agent_drafts_serially(AgentJob("daily_news", "news"), posts, {}, upload)
    assert called == [posts[0].id]
    assert all("XHS_WRITE_UNCERTAIN" in value[1] for value in result.values())


@pytest.fixture
def offline_editor(monkeypatch, tmp_path):
    from playwright.sync_api import sync_playwright

    channel = os.getenv("REDBOOK_TEST_CHROMIUM_CHANNEL") or None
    if channel is None:
        with sync_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).is_file():
                pytest.skip("Playwright Chromium is not installed")
    drafts, launches, executions = {}, [], []
    png = tmp_path / "local.png"
    Image.new("RGB", (12, 12)).save(png)
    monkeypatch.setenv("XHS_UPLOAD_LOCK_PATH", str(tmp_path / "upload.lock"))
    monkeypatch.setenv("XHS_FILL_SETTLE_S", "0")
    monkeypatch.setattr(browser, "_resolve_cdp_url", lambda: None)
    monkeypatch.setattr(browser, "_resolve_profile_config", lambda: (tmp_path / "profile", channel, []))
    monkeypatch.setattr(browser, "evidence_dir", lambda post_id, run_id: tmp_path / "evidence" / run_id)
    monkeypatch.setattr(browser, "save_execution", executions.append)
    open_context = browser._launch_draft_context

    def launch(*args):
        context = open_context(*args)
        context.route("**/*", lambda route: route.abort())
        launches.append(context)
        return context

    def open_editor(page, *_args, **_kwargs):
        page.set_content('<input placeholder="标题"><textarea></textarea><input type="file">'
                         '<button onclick="this.dataset.clicked=1">暂存离开</button><span>上传图文</span>')

    def click_save(page):
        page.get_by_role("button", name="暂存离开").click()
        assert page.get_by_role("button", name="暂存离开").get_attribute("data-clicked") == "1"
        title = page.locator('input[placeholder="标题"]').input_value()
        assert title not in drafts, "a batch must not submit the same draft again"
        drafts[title] = (page.locator("textarea").input_value(), page.locator('input[type="file"]').evaluate("e => e.files.length"))
        page.get_by_role("button", name="暂存离开").evaluate("e => e.remove()")
        page.locator("span").evaluate("e => e.textContent='保存成功'")
        return True, "fixture-saved"

    def readback(_page, post, **_kwargs):
        contents, image_count = drafts[post.title]
        return browser._verify_draft_readback_snapshot(
            {"actual_title": post.title, "actual_body": contents}, post, actual_image_count=image_count,
        )

    monkeypatch.setattr(browser, "_launch_draft_context", launch)
    monkeypatch.setattr(browser, "_goto_xhs_page", open_editor)
    monkeypatch.setattr(browser, "_wait_for_xhs_ready", lambda *_a, **_k: "fixture-ready")
    monkeypatch.setattr(browser, "_assert_xhs_operable", lambda *_a, **_k: None)
    monkeypatch.setattr(browser, "_try_upload_with_button", lambda *_a, **_k: (False, "fixture"))
    monkeypatch.setattr(browser, "_wait_for_upload_ready", lambda page, count, **_k:
                        page.locator('input[type="file"]').evaluate("e => e.files.length") == count)
    monkeypatch.setattr(browser, "_wait_for_processing_done", lambda *_a, **_k: True)
    monkeypatch.setattr(browser, "_wait_for_upload_settle", lambda *_a, **_k: True)
    monkeypatch.setattr(browser, "_maybe_select_cover", lambda *_a, **_k: (True, "fixture"))
    monkeypatch.setattr(browser, "_click_draft", click_save)
    monkeypatch.setattr(browser, "_draft_count_poll_iterations", lambda _before: 0)
    monkeypatch.setattr(browser, "_open_draft_list_and_check_saved", lambda _p, post, **_k: (True, post.title in drafts))
    monkeypatch.setattr(browser, "_draft_item_exists", lambda _p, title: title in drafts)
    monkeypatch.setattr(browser, "_draft_item_has_cover", lambda _p, title: drafts[title][1] == 1)
    monkeypatch.setattr(browser, "_read_back_saved_draft", readback)
    return png, drafts, launches, executions


@pytest.mark.parametrize("reuse", [False, True])
def test_ten_serial_browser_saves_each_require_positive_readback(offline_editor, reuse):
    image, drafts, launches, executions = offline_editor
    posts = [Post(title=f"Fixture headline {i}", body=f"Unique fixture content {i}",
                  assets=[AssetInfo(path=str(image))]) for i in range(10)]
    started = perf_counter()
    session = browser.serial_xhs_draft_saver() if reuse else nullcontext(browser.run_save_draft_sync)
    with session as save:
        for post in posts:
            result = save(post, assets=[str(image)], headless=True, wait_timeout_ms=1000)
            assert result.result == "saved_draft", result.error
    print(json.dumps({"reuse": reuse, "drafts": len(drafts), "launches": len(launches),
                      "elapsed_seconds": round(perf_counter() - started, 3)}))
    assert len(launches) == (1 if reuse else 10)
    assert len(executions) == len(drafts) == 10
    for post, execution in zip(posts, executions):
        assert execution.post_id == post.id and execution.ended_at
        assert execution.steps[-1].name == "readback_saved_draft"
        assert execution.steps[-1].detail == "title=True body=True images=1/1"


@pytest.mark.parametrize("fault,code", [("readback", "XHS_WRITE_UNCERTAIN"), ("profile", "XHS_RISK_BLOCKED")])
def test_reused_browser_stops_serial_batch_on_untrusted_state(monkeypatch, offline_editor, fault, code):
    image, drafts, launches, executions = offline_editor
    posts = [Post(title=f"Fixture headline {i}", body="Verifiable body", assets=[AssetInfo(path=str(image))]) for i in range(3)]
    original = browser._read_back_saved_draft

    def readback(page, post, **kwargs):
        if fault == "readback" and post.id == posts[1].id:
            drafts[post.title] = ("Different remote body", 1)
        return original(page, post, **kwargs)

    monkeypatch.setattr(browser, "_read_back_saved_draft", readback)
    with browser.serial_xhs_draft_saver() as save:
        def upload(_job, post, _context):
            if fault == "profile" and post.id == posts[1].id:
                before, channel, args = browser._resolve_profile_config()
                monkeypatch.setattr(browser, "_resolve_profile_config", lambda: (before / "other", channel, args))
            execution = save(post, assets=[str(image)], headless=True, wait_timeout_ms=1000)
            return execution.result == "saved_draft", (execution.error or {}).get("message", "saved")

        result = cli._upload_agent_drafts_serially(AgentJob("daily_news", "news"), posts, {}, upload)
    assert len(launches) == 1
    assert [execution.post_id for execution in executions] == [post.id for post in posts[:2]]
    assert result[posts[0].id] == (True, "saved")
    assert len(drafts) == (2 if fault == "readback" else 1)
    assert all(code in result[post.id][1] for post in posts[1:])


def test_external_browser_is_not_adopted_by_the_batch_saver(monkeypatch):
    monkeypatch.setattr(browser, "_resolve_cdp_url", lambda: "http://127.0.0.1:9222")
    monkeypatch.setattr(browser, "xhs_upload_slot", lambda: pytest.fail("batch must not take an outer CDP lock"))
    with browser.serial_xhs_draft_saver() as save:
        assert save is browser.run_save_draft_sync
