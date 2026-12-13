"""Checkpoint-window cases; intentionally not executed in this delivery."""

from types import SimpleNamespace

import pytest

from apps import cli
from src.storage.models import AssetInfo, Post
from src.workflow import create_post as news
from src.workflow.image_repair import merge_pending_local_image, retained_image_repair
from src.workflow.review_cache import cached_vision_matches, stamp_vision_cache
from src.workflow.vision_review import VisionReviewResult


def _post(tmp_path):
    image = tmp_path / "first.png"
    image.write_bytes(b"first-image")
    return Post(id="repair-one", title="A source event", body="Complete factual content",
                assets=[AssetInfo(path=str(image))],
                platform={"news": {"picked": {"title": "A source event", "url": "https://example.com/one"},
                                   "image_event": "One supported scene"},
                          "image": {"prompt": "One scene without text"}})


def _review(score):
    return VisionReviewResult(ok=score >= 70, score=score, issues=() if score >= 70 else ("bad scene",),
                              retry_prompt="fix scene", provider="test", model="vision")


def _options(review, redraw, checkpoint=None):
    return dict(config=SimpleNamespace(provider="test", model="vision"), viewpoint="neutral",
                max_repairs=5, review_fn=review, regenerate_fn=redraw, checkpoint_fn=checkpoint)


def test_resume_after_redraw_saved_only_reviews_second_image(tmp_path, monkeypatch):
    post = _post(tmp_path)
    saved = []
    monkeypatch.setattr(cli, "save_post", lambda value: saved.append(value.model_copy(deep=True)))
    calls = {"redraw": 0, "review": 0}

    def review(value, **kwargs):
        calls["review"] += 1
        if calls["review"] == 2:
            raise KeyboardInterrupt("stop during second review")
        return _review(40)

    def redraw(value, prompt):
        calls["redraw"] += 1
        path = tmp_path / "second.png"
        path.write_bytes(b"second-image")
        value.assets = [AssetInfo(path=str(path))]
        return True

    with pytest.raises(KeyboardInterrupt):
        cli._review_with_bounded_image_repair(post, **_options(review, redraw))
    restored = saved[-1]
    assert restored.platform["image_repair"]["phase"] == "redraw_saved"
    result, repairs, errors, history = cli._review_with_bounded_image_repair(
        restored, **_options(lambda *args, **kwargs: _review(88), redraw))
    assert calls["redraw"] == 1
    assert result.score == 88 and repairs == 1 and len(history) == 2 and not errors


def test_uncertain_redraw_is_not_resubmitted(tmp_path, monkeypatch):
    post = _post(tmp_path)
    monkeypatch.setattr(cli, "save_post", lambda value: None)
    calls = []

    def redraw(value, prompt):
        calls.append("redraw")
        raise KeyboardInterrupt("remote result not committed")

    with pytest.raises(KeyboardInterrupt):
        cli._review_with_bounded_image_repair(post, **_options(lambda *args, **kwargs: _review(40), redraw))
    result, repairs, errors, history = cli._review_with_bounded_image_repair(
        post, **_options(lambda *args, **kwargs: pytest.fail("first verdict is retained"), redraw))
    assert calls == ["redraw"]
    assert result.score == 40 and repairs == 1 and len(history) == 1
    assert any("IMAGE_REDRAW_UNCERTAIN" in error for error in errors)


@pytest.mark.parametrize("route", ["recompose", "unverified", "invalid_patch", "cancelled", "text_only", "first_pass", "alternate"])
def test_structural_visual_failure_can_recompose_without_a_third_image(tmp_path, monkeypatch, route):
    post = _post(tmp_path)
    lead = "美联储决定上调基准利率，目的是抑制需求。"
    prefix = lead + lead[:-1] + news.NEWS_DRAWING_MARKER
    old_scene = prefix + "桌面上放着一份空白文件。"
    new_drawing = "用上升的调节杆与金融机构轮廓表现利率变化，单幅无字插画。"
    post.title = "美联储上调利率"
    post.body = f"内容：\n{lead}\n\n评价：\n借款人将面对更高的融资成本。"
    post.platform["news"]["image_event"] = old_scene
    if route == "alternate":
        post.platform["news"]["image_alternate"] = {"scene": prefix + new_drawing, "evidence": lead}
    initial_body, redraws, patches, reviewed = post.body, [], [], []

    def patch(*args, **kwargs):
        assert post.platform["image_repair"]["phase"] == "redraw_requested"
        patches.append(kwargs)
        if route == "cancelled":
            raise news.CancelledError("scene correction cancelled")
        return {"image_event": "两位官员在未经证实的会议室面对面。" if route == "invalid_patch" else new_drawing}

    def fetch(**kwargs):
        redraws.append(kwargs)
        path = tmp_path / "second.png"
        path.write_bytes(b"second-image")
        return [path], [{"provider": "test"}], None

    def review(candidate, **kwargs):
        reviewed.append(candidate.assets[0].path)
        if route == "first_pass" or len(reviewed) > 1:
            return _review(89)
        issue = {"text_only": "含可辨认文字", "unverified": "报道并未证实这些具体过程或场景。"}.get(route, "画面缺少独特线索")
        return VisionReviewResult(False, 55, (issue,),
                                  "不出现人物或机构标志")

    monkeypatch.setattr(news, "load_llm_configs", lambda: [SimpleNamespace(model="test")])
    monkeypatch.setattr(news, "generate_json", patch)
    monkeypatch.setattr(news, "_fetch_daily_news_related_images", fetch)
    monkeypatch.setattr(news, "post_dir", lambda _: tmp_path)
    monkeypatch.setattr(news, "save_post", lambda _: None)
    monkeypatch.setattr(cli, "save_post", lambda _: None)
    options = _options(review, news.regenerate_daily_news_post_image)
    result, repairs, errors, history = cli._review_with_bounded_image_repair(post, **options)
    if route == "cancelled":
        assert not result.ok and repairs == 1 and len(history) == 1
        assert len(patches) == 1 and not redraws and len(reviewed) == 1
        cli._review_with_bounded_image_repair(post, **options)
        assert len(patches) == len(reviewed) == 1 and not redraws
        return
    assert result.ok and not errors
    assert repairs == len(redraws) == (0 if route == "first_pass" else 1)
    assert len(patches) == (1 if route in {"recompose", "unverified", "invalid_patch"} else 0)
    assert len(history) == len(reviewed) == 1 + repairs
    assert post.body == initial_body
    if redraws:
        assert "不出现任何人物或肖像" in redraws[0]["repair_hint"]
        assert redraws[0]["prompt_hint"] == (prefix + new_drawing if route in {"recompose", "unverified", "alternate"} else old_scene)
    if route in {"recompose", "unverified", "alternate"}:
        assert post.platform["image"]["redraw_scene"] == ("writer_alternate" if route == "alternate" else "targeted_recomposition")
    cli._review_with_bounded_image_repair(post, **options)
    assert len(reviewed) == 1 + repairs and len(redraws) == repairs


def test_first_verdict_commits_before_remote_redraw(tmp_path, monkeypatch):
    post = _post(tmp_path)
    checkpoints = []
    monkeypatch.setattr(cli, "save_post", lambda value: None)

    def checkpoint(value):
        checkpoints.append(value.model_copy(deep=True))

    def redraw(value, prompt):
        assert checkpoints[-1].platform["image_repair"]["phase"] == "redraw_requested"
        assert checkpoints[-1].platform["image_repair"]["first"]["review"]["score"] == 40
        return False

    cli._review_with_bounded_image_repair(
        post, **_options(lambda *args, **kwargs: _review(40), redraw, checkpoint))
    assert checkpoints[0].platform["image_repair"]["phase"] == "first_reviewed"


def test_recovery_merges_only_reserved_local_second_image(tmp_path, monkeypatch):
    post = _post(tmp_path)
    saved = []
    monkeypatch.setattr(cli, "save_post", lambda value: saved.append(value.model_copy(deep=True)))

    def redraw(value, prompt):
        path = tmp_path / "second.png"
        path.write_bytes(b"second-image")
        value.assets = [AssetInfo(path=str(path))]
        raise KeyboardInterrupt("after local save before artifact commit")

    with pytest.raises(KeyboardInterrupt):
        cli._review_with_bounded_image_repair(post, **_options(lambda *args, **kwargs: _review(40), redraw))
    authoritative = saved[-1]
    assert merge_pending_local_image(authoritative, post)
    assert authoritative.assets[0].path.endswith("second.png")
    changed = post.model_copy(deep=True)
    changed.body = "unrelated revision"
    assert not merge_pending_local_image(saved[-1], changed)


def test_better_first_candidate_preserves_delivery_fields(tmp_path, monkeypatch):
    post = _post(tmp_path)
    monkeypatch.setattr(cli, "save_post", lambda value: None)
    results = iter([_review(60), _review(30)])

    def redraw(value, prompt):
        path = tmp_path / "second.png"
        path.write_bytes(b"second-image")
        value.assets = [AssetInfo(path=str(path))]
        value.platform["xhs_draft"] = {"execution_id": "preserve-receipt"}
        return True

    result, _, _, _ = cli._review_with_bounded_image_repair(
        post, **_options(lambda *args, **kwargs: next(results), redraw))
    assert result.score == 60 and not result.ok
    assert post.assets[0].path.endswith("first.png")
    assert post.platform["xhs_draft"]["execution_id"] == "preserve-receipt"


def test_passing_redraw_beats_higher_failed_score(tmp_path, monkeypatch):
    post = _post(tmp_path)
    monkeypatch.setenv("AUTO_VLM_SCORE_REQUIRED", "1")
    monkeypatch.setattr(cli, "save_post", lambda value: None)
    results = iter([VisionReviewResult(False, 82, ("wrong subject",), "fix the subject"), _review(76)])

    def redraw(value, prompt):
        path = tmp_path / "second.png"
        path.write_bytes(b"second-image")
        value.assets = [AssetInfo(path=str(path))]
        return True

    result, repairs, _, history = cli._review_with_bounded_image_repair(
        post, **_options(lambda *args, **kwargs: next(results), redraw))
    assert result.ok and result.score == 76 and repairs == 1 and len(history) == 2
    assert post.platform["vision_selection"]["selected_index"] == 2
    assert post.assets[0].path.endswith("second.png")


def test_completed_repair_does_not_undo_changed_scene(tmp_path, monkeypatch):
    post = _post(tmp_path)
    monkeypatch.setattr(cli, "save_post", lambda value: None)
    cli._review_with_bounded_image_repair(
        post, **_options(lambda *args, **kwargs: _review(88), lambda *args: False))
    assert retained_image_repair(post, "neutral") is not None
    post.platform["news"]["image_event"] = "The manually corrected scene"
    assert retained_image_repair(post, "neutral") is None


@pytest.mark.parametrize("field", ["image_event", "generation_prompt", "reviewer"])
def test_cache_invalidates_complete_review_inputs(tmp_path, monkeypatch, field):
    post = _post(tmp_path)
    cached = stamp_vision_cache(post, {"ok": True, "score": 88}, "neutral")
    assert cached_vision_matches(post, cached, "neutral")
    if field == "image_event":
        post.platform["news"]["image_event"] = "A different intended scene"
    elif field == "generation_prompt":
        post.platform["image"]["prompt"] = "A different actual prompt"
    else:
        monkeypatch.setenv("VLM_REVIEW_MODEL", "another-reviewer")
    assert not cached_vision_matches(post, cached, "neutral")
