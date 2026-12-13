from pathlib import Path

from backend.dialogue_batch import draft_inventory, same_news_story_items
from src.news.daily_news import NewsItem
from src.storage.delivery_history import delivered_post_history
from src.storage.files import iter_posts, post_dir, save_post
from src.storage.models import Post, PostStatus
from src.workflow.quality_gate import validate_post_batch


def test_delivery_history_reuses_unchanged_records_and_rechecks_updates(tmp_path, monkeypatch):
    published = Post(title="Original", status=PostStatus.published)
    draft = Post(title="Not delivered")
    save_post(published, base=tmp_path)
    save_post(draft, base=tmp_path)
    assert [(post.id, post.title) for post in delivered_post_history(tmp_path)] == [(published.id, "Original")]

    reads = []
    read_bytes = Path.read_bytes

    def count_post_reads(path):
        if path.name == "post.json":
            reads.append(path.parent.name)
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", count_post_reads)
    assert [post.id for post in delivered_post_history(tmp_path)] == [published.id]
    assert reads == []
    published.title = "Revised"
    draft.status = PostStatus.saved_draft
    save_post(published, base=tmp_path)
    save_post(draft, base=tmp_path)
    assert {post.title for post in delivered_post_history(tmp_path)} == {"Revised", "Not delivered"}
    assert set(reads) == {published.id, draft.id}
    (post_dir(published.id, tmp_path) / "post.json").unlink()
    assert [post.id for post in delivered_post_history(tmp_path)] == [draft.id]


def test_delivery_history_preserves_news_and_digest_duplicate_decisions(tmp_path):
    metadata = [
        {"news": {"picked": {"url": "https://fixture.invalid/story", "title": "市政府调整夜间公交",
                             "description": "新增班次", "content": "Long source text" * 50}}},
        {"ai_digest": {"items": [{"url": "https://fixture.invalid/release", "title": "厂商发布模型"}],
                       "extra": "unused discovery data"}},
        {"global_map": {"target_date": "2026-12-10", "extra": "unused map data"}},
        {"daily_wool": {"offers": [{"url": "https://fixture.invalid/offer", "published_at": "2026-12-10"}]}},
    ]
    drafts = []
    for platform in metadata:
        save_post(Post(title="History", status=PostStatus.saved_draft, platform=platform), base=tmp_path)
        drafts.append(Post(title="Candidate", platform=platform))
    legacy = validate_post_batch(drafts, expected_count=4, historical_posts=iter_posts(tmp_path))
    history = delivered_post_history(tmp_path)
    for candidate in (history, delivered_post_history(tmp_path)):
        assert validate_post_batch(drafts, expected_count=4, historical_posts=candidate) == legacy
    assert sum(issue.code == "historical_duplicate" for issue in legacy.issues) == 4
    assert "content" not in next(post.platform["news"]["picked"] for post in history if "news" in post.platform)


def test_cross_publisher_subjects_need_corresponding_entities_and_dates():
    from dataclasses import replace

    report = "Alex Quinn, Chris Taylor, Terry Shaw and Sam Bell"
    a = NewsItem(title="Security flaws exposed passport data of world leaders", url="https://first.invalid/a",
                 content="The data included " + report, seendate="2026-12-11")
    b = NewsItem(title="Passports of former leaders exposed in breach", url="https://second.invalid/b",
                 content=report + " appeared in the files.", seendate="2026-12-12")
    assert same_news_story_items(a, b)
    assert not same_news_story_items(a, replace(b, content="Alex Quinn reported a separate incident."))
    assert not same_news_story_items(a, replace(b, title="Leaders meet to debate stricter border controls"))
    assert not same_news_story_items(a, replace(b, seendate="2026-12-17"))


def test_different_suffixes_cannot_hide_the_same_dated_numeric_headline(tmp_path):
    title = "Nvidia cuts Jensen Huang's pay to $1"
    day = "2026-12-10"
    a = NewsItem(title=title + " after return to AI chipmaker", url="https://first.invalid/a", seendate=day)
    b = NewsItem(title=title + " and warns of potential fines in unrelated court case",
                 url="https://second.invalid/b", seendate=day)
    assert same_news_story_items(a, b)
    assert not same_news_story_items(a, NewsItem(title=b.title.replace("$1", "$2"), url=b.url, seendate=day))
    assert not same_news_story_items(a, NewsItem(title=b.title, url=b.url, seendate="2026-12-11"))

    def post(item, identifier):
        return Post(id=identifier, title=identifier, status=PostStatus.saved_draft,
                    platform={"news": {"picked": vars(item)}, "dialogue": {"batch_date": day}})

    first, second = post(a, "first"), post(b, "second")
    save_post(first, base=tmp_path)
    save_post(second, base=tmp_path)
    assert draft_inventory([first.id, second.id], day, base=tmp_path)["drafts"][1]["duplicate_of"] == first.id
    assert "duplicate_event" in {issue.code for issue in validate_post_batch([first, second], expected_count=2).issues}
    for _ in range(2):
        report = validate_post_batch([second], expected_count=1, historical_posts=delivered_post_history(tmp_path))
        assert "historical_duplicate" in {issue.code for issue in report.issues}
