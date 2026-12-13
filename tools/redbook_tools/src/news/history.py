from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Iterable
import urllib.parse

TRACKING_QUERY_NAMES = {
    "fbclid",
    "gclid",
    "gbraid",
    "wbraid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "spm",
}


def news_history_dedupe_enabled() -> bool:
    raw = (os.getenv("NEWS_HISTORY_DEDUPE") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


_ENGLISH_NUMBER_HEAD = re.compile(
    r"^([a-z][^,;:\n]{20,}?(?:[$£€]\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?%))"
    r"(?=\s*(?:$|[,;:–—]|\b(?:after|and|amid|while)\b))", re.I,
)


def same_numeric_headline_claim(left: str, right: str) -> bool:
    """Match the same quantified headline before a publisher-specific suffix."""
    a = _ENGLISH_NUMBER_HEAD.match(left.strip())
    b = _ENGLISH_NUMBER_HEAD.match(right.strip())
    return bool(a and b and len(a[1].split()) >= 7 and a[1].casefold().split() == b[1].casefold().split())


def normalize_news_url_key(url: str | None) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    if not parsed.netloc:
        return raw.rstrip("/")

    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]

    path = urllib.parse.unquote(parsed.path or "")
    if path and path != "/":
        path = path.rstrip("/")
    query_pairs = []
    for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        key_lc = key.lower()
        if key_lc.startswith("utm_") or key_lc in TRACKING_QUERY_NAMES:
            continue
        query_pairs.append((key, value))
    query = urllib.parse.urlencode(sorted(query_pairs))
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def _news_urls_from_post_data(data: dict[str, Any]) -> Iterable[str]:
    platform = data.get("platform")
    if not isinstance(platform, dict):
        return []
    news = platform.get("news")
    if not isinstance(news, dict):
        return []

    urls: list[str] = []
    source_url = news.get("source_url")
    if isinstance(source_url, str):
        urls.append(source_url)
    picked = news.get("picked")
    if isinstance(picked, dict):
        picked_url = picked.get("url")
        if isinstance(picked_url, str):
            urls.append(picked_url)
    return urls


def collect_used_news_url_keys(*, data_root: Path | str = Path("data")) -> set[str]:
    posts_root = Path(data_root) / "posts"
    if not posts_root.exists():
        return set()

    cache_file = Path(data_root) / 'cache' / 'news-history-v1.json'
    try:
        cached = json.loads(cache_file.read_text(encoding='utf-8'))
        if not isinstance(cached, dict):
            cached = {}
    except (OSError, ValueError):
        cached = {}
    entries = {}
    keys: set[str] = set()
    for post_file in posts_root.glob("*/post.json"):
        try:
            stamp = post_file.stat()
            version = [stamp.st_mtime_ns, stamp.st_ctime_ns, stamp.st_size]
            old = cached.get(post_file.parent.name)
            if (isinstance(old, dict) and old.get('version') == version
                    and isinstance(old.get('keys'), list) and all(isinstance(k, str) for k in old['keys'])):
                entries[post_file.parent.name] = old
                keys.update(old['keys'])
                continue
            data = json.loads(post_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        record_keys = set()
        # Incomplete generation batches are persisted as local drafts, but
        # they were never delivered to a platform and must not block a later
        # retry. Only platform-delivered or platform-saved posts belong to
        # cross-run URL history. Older records predate these delivery fields;
        # when neither field exists, preserve the legacy behavior and treat
        # the record as historical rather than silently losing dedupe data.
        status = str(data.get("status") or "").strip().lower()
        has_delivery_fields = "status" in data or "uploaded" in data
        delivered = not has_delivery_fields or bool(data.get('uploaded')) or status in {'saved_as_draft', 'published'}
        if delivered:
            for url in _news_urls_from_post_data(data):
                key = normalize_news_url_key(url)
                if key:
                    record_keys.add(key)
        entries[post_file.parent.name] = {'version': version, 'keys': sorted(record_keys)}
        keys.update(record_keys)
    if entries != cached:
        # Atomic replacement is sufficient: each caller validates every file version.
        # Concurrent older snapshots cost a reparse next time, never stale URL reuse.
        from src.workflow.resources import write_state
        try:
            write_state(cache_file, entries)
        except OSError:
            pass  # A read-only data directory must still support exact deduplication.
    return keys


def filter_used_news_items(items: list[Any], used_url_keys: set[str]) -> tuple[list[Any], list[dict[str, str]]]:
    if not used_url_keys:
        return items, []

    kept: list[Any] = []
    skipped: list[dict[str, str]] = []
    for item in items:
        url = str(getattr(item, "url", "") or "").strip()
        key = normalize_news_url_key(url)
        if key and key in used_url_keys:
            skipped.append(
                {
                    "title": str(getattr(item, "title", "") or ""),
                    "url": url,
                    "key": key,
                }
            )
            continue
        kept.append(item)
    return kept, skipped
