"""File-versioned projections for the agent's historical event checks."""
from __future__ import annotations

import os
from pathlib import Path

from .files import DATA_ROOT
from .models import Post, PostStatus


def _version(path: Path) -> list[int]:
    stamp = path.stat()
    return [stamp.st_mtime_ns, stamp.st_ctime_ns, stamp.st_size, stamp.st_ino]


def _project(post: Post) -> dict | None:
    if not (post.uploaded or post.status in {PostStatus.saved_draft, PostStatus.published}):
        return None
    platform = {}
    for key, fields in (
        ("global_map", ("target_date",)),
        ("daily_wool", ("offers", "issue_date", "generated_at", "has_wool")),
        ("ai_digest", ("items",)),
    ):
        metadata = post.platform.get(key)
        if isinstance(metadata, dict):
            platform[key] = {field: metadata.get(field) for field in fields} if metadata else {}
    news = post.platform.get("news")
    if isinstance(news, dict):
        platform["news"] = {key: news[key] for key in ("source_url", "material_id") if key in news}
        picked = news.get("picked")
        if isinstance(picked, dict):
            platform["news"]["picked"] = {
                key: picked[key] for key in ("title", "url", "description", "seendate", "published_at", "date", "pubDate")
                if key in picked
            }
    return {
        "id": post.id, "title": post.title, "created_at": post.created_at,
        "status": post.status.value, "uploaded": post.uploaded, "platform": platform,
    }


def delivered_post_history(base: Path = DATA_ROOT) -> list[Post]:
    """Read current delivered records; cache derived fields, never approval decisions."""
    from src.workflow.resources import read_state, write_state

    root = base / "posts"
    if not root.is_dir():
        return []
    cache_file = base / "cache" / "delivery-history-v2.json"
    old = read_state(cache_file)
    entries, result = {}, []
    for name in os.listdir(root):
        path = root / name / "post.json"
        try:
            version = _version(path)
        except OSError:
            continue
        entry = old.get(name)
        if isinstance(entry, dict) and entry.get("version") == version and "post" in entry:
            try:
                if entry["post"] is not None:
                    result.append(Post.model_validate(entry["post"]))
                entries[name] = entry
                continue
            except ValueError:
                pass
        try:
            post = Post.model_validate_json(path.read_bytes())
            projected = _project(post)
            if projected is not None:
                result.append(Post.model_validate(projected))
            if {"id", "created_at"} <= post.model_fields_set and _version(path) == version:
                entries[name] = {"version": version, "post": projected}
        except (OSError, ValueError):
            continue
    if entries != old:
        try:
            write_state(cache_file, entries)
        except OSError:
            pass  # A cache write failure never discards validated history.
    return result
