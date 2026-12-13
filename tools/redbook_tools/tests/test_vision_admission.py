from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event, Lock
from types import SimpleNamespace

import pytest

from src.workflow import vision_review


@pytest.mark.parametrize(("metadata", "pixels_first"), [
    ({}, False),
    ({"news": {"content_type": "daily_wow"}}, False),
    ({"news": {"image_event": "scene"}}, True),
])
def test_daily_news_review_compares_observed_pixels_to_copy(metadata, pixels_first, tmp_path):
    from src.storage.models import AssetInfo, Post

    path = tmp_path / "draft.png"
    post = Post(title="news", body="confirmed facts", assets=[AssetInfo(path=str(path))], platform=metadata)

    def invoke(config, *, prompt, image_path):
        assert ("实际画面" in prompt and "与标题和正文合读" in prompt) is pixels_first
        assert "正文：confirmed facts" in prompt
        assert "retry_prompt" in prompt
        assert image_path == path
        return {"ok": False, "score": 72, "issues": ["generic scene"]}

    config = SimpleNamespace(provider="test", model="test")
    assert not vision_review.review_post_image(post, config=config, invoke=invoke).ok


def test_independent_callers_share_two_vision_request_slots(monkeypatch):
    start = Barrier(6)
    two_entered = Event()
    release = Event()
    lock = Lock()
    active = 0
    peak = 0
    calls = 0

    def transport(config, **kwargs):
        nonlocal active, peak, calls
        with lock:
            active += 1
            calls += 1
            peak = max(peak, active)
            if active == 2:
                two_entered.set()
        try:
            assert release.wait(5)
            return "reviewed"
        finally:
            with lock:
                active -= 1

    def caller():
        start.wait(timeout=5)
        return vision_review.invoke_vision_review(
            SimpleNamespace(provider="test"), prompt="facts", image_path=Path("unused.png")
        )

    monkeypatch.setattr(vision_review, "_invoke_vision_review_request", transport)
    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(caller) for _ in range(5)]
        try:
            start.wait(timeout=5)
            assert two_entered.wait(5)
            with lock:
                assert calls == active == peak == 2
        finally:
            release.set()
        assert [future.result(timeout=5) for future in futures] == ["reviewed"] * 5
    assert calls == 5 and active == 0 and peak == 2


def test_transport_exception_releases_vision_slot(monkeypatch):
    calls = 0

    def transport(config, **kwargs):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise RuntimeError("failed request")
        return "reviewed"

    monkeypatch.setattr(vision_review, "_invoke_vision_review_request", transport)
    options = dict(prompt="facts", image_path=Path("unused.png"))
    config = SimpleNamespace(provider="test")
    for _ in range(2):
        with pytest.raises(RuntimeError, match="failed request"):
            vision_review.invoke_vision_review(config, **options)
    assert vision_review.invoke_vision_review(config, **options) == "reviewed"


def test_ccswitch_review_reuses_only_the_bound_subscription_route(monkeypatch, tmp_path):
    from src.model_platforms import integration
    from src.workflow.review_cache import reviewer_configuration

    snapshot = {"adapter": "ccswitch_responses", "billing": "subscription", "model_ref": "m_visual_a"}
    config = SimpleNamespace(model="gpt-6-luna", platform_snapshot=snapshot)
    monkeypatch.setenv("VLM_REVIEW_PROVIDER", "ccswitch")
    monkeypatch.delenv("VLM_REVIEW_MODEL", raising=False)
    monkeypatch.setattr(integration, "platform_config", lambda role: config if role == "writer" else None)
    assert vision_review.configured_vision_review_model() == "gpt-6-luna"
    assert vision_review.load_vision_review_config() is config
    old_key = reviewer_configuration()["ccswitch_reviewer"]
    snapshot["model_ref"] = "m_visual_b"
    assert reviewer_configuration()["ccswitch_reviewer"] != old_key

    def review(bound, messages, **kwargs):
        assert bound is config and kwargs["max_tokens"] == 1100
        assert messages[1]["content"][0] == {"type": "input_text", "text": "facts"}
        assert messages[1]["content"][1]["type"] == "input_image"
        assert messages[1]["content"][1]["image_url"].startswith("data:image/png;base64,")
        return SimpleNamespace(content="reviewed")

    image = tmp_path / "draft.png"
    image.write_bytes(b"fixture")
    monkeypatch.setattr(integration, "invoke", review)
    assert vision_review.invoke_vision_review(config, prompt="facts", image_path=image) == "reviewed"

    monkeypatch.setenv("VLM_REVIEW_MODEL", "different")
    with pytest.raises(RuntimeError, match="不一致"):
        vision_review.load_vision_review_config()
    monkeypatch.delenv("VLM_REVIEW_MODEL")
    snapshot.update(adapter="openai_responses", billing="paygo")
    assert not vision_review.configured_vision_review_model()
    with pytest.raises(RuntimeError, match="不自动更换连接"):
        vision_review.load_vision_review_config()


@pytest.mark.parametrize(("errors", "calls"), [
    (["CCSWITCH_HTTP_502"], 2),
    (["CCSWITCH_HTTP_503", "CCSWITCH_HTTP_504"], 2),
    (["CCSWITCH_AUTH_FAILED"], 1),
    (["CCSWITCH_QUOTA_OR_RATE_LIMIT"], 1),
    (["OUTPUT_INCOMPLETE"], 1),
])
def test_ccswitch_rechecks_the_same_image_once_only_for_a_gateway_error(monkeypatch, tmp_path, errors, calls):
    from src.model_platforms import integration
    from src.model_platforms.security import PlatformError

    config = SimpleNamespace(platform_snapshot={"adapter": "ccswitch_responses"})
    image = tmp_path / "draft.png"
    image.write_bytes(b"fixture")
    seen = []

    def review(bound, messages, **kwargs):
        seen.append((bound, messages, kwargs))
        if len(seen) <= len(errors):
            raise PlatformError(errors[len(seen) - 1], "test")
        return SimpleNamespace(content="reviewed")

    monkeypatch.setattr(integration, "invoke", review)
    if len(errors) < calls:
        assert vision_review.invoke_vision_review(config, prompt="facts", image_path=image) == "reviewed"
    else:
        with pytest.raises(PlatformError, match=errors[calls - 1]):
            vision_review.invoke_vision_review(config, prompt="facts", image_path=image)
    assert seen == [seen[0]] * calls
