"""One host-owned action per process; no batch agent, arbitrary shell or routing."""
from __future__ import annotations

from contextlib import contextmanager, redirect_stdout
from dataclasses import asdict, replace
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal
import io
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from threading import RLock
from uuid import UUID, uuid4

from jsonschema import Draft202012Validator

from backend.dialogue_tools import TOOL_CATALOG, resource_id, capability_view
from src.agent.capabilities.dispatcher import ToolDispatcher
from src.agent.capabilities.models import CapabilityError, safe
from src.agent.capabilities.policy import validate_tool
from src.agent.capabilities.service import CapabilityService
from src.agent.capabilities.store import CapabilityStore
from src.model_platforms.security import PlatformError
from src.model_platforms.store import atomic_json


_ENV_LOCK = RLock()
_OUTPUT = sys.stdout


class _ActionStopped(BaseException):
    """Do not let browser progress handlers swallow a control or revocation gate."""
    def __init__(self, error):
        self.error, self.code = error, error["code"]


def _private_directory(value):
    path = Path(value).resolve()
    if path.drive.lower() != "e:" or path == Path(path.anchor):
        raise CapabilityError("ACTION_DIRECTORY_INVALID", "Action directories must be private directories on E:")
    return path


def _redact(value, env):
    value = safe(value)
    secrets = [str(v) for k, v in env.items() if v and len(str(v)) >= 4
               and re.search(r"KEY|TOKEN|SECRET|PASSWORD|DATABASE_URL", k, re.I)]
    def clean(item):
        if isinstance(item, str):
            for secret in secrets:
                item = item.replace(secret, "[redacted]")
            return item
        if isinstance(item, dict):
            return {k: clean(v) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [clean(v) for v in item]
        return item
    return clean(value)


class _ResultContractError(ValueError):
    def __init__(self, path):
        self.path = path
        super().__init__("Tool result does not match the JSON contract")


def _normalize_result(value, tool, path=()):
    location = "$" + "".join(f"[{key}]" if isinstance(key, int) else
        "." + key if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) else ".[key]" for key in path)
    row = tool == "knowledge_search" and len(path) >= 3 and path[0] == "rows" and isinstance(path[1], int)
    metadata = row and path[2] == "metadata" and len(path) > 3
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise _ResultContractError(location)
        # RRF scores are numbers; open document metadata retains exact decimals.
        if row and path[2:] == ("score",):
            number = float(value)
            if not math.isfinite(number):
                raise _ResultContractError(location)
            return number
        if metadata:
            return str(value)
        raise _ResultContractError(location)
    if isinstance(value, UUID) and (metadata or row and path[2:] in (("record_id",), ("chunk_id",))):
        return str(value)
    if isinstance(value, (date, datetime)) and (metadata or row and path[2:] in (
            ("source_published_at",), ("observed_at",))):
        return value.isoformat()
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        raise _ResultContractError(location)
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise _ResultContractError(location)
        return {key: _normalize_result(item, tool, (*path, key)) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_result(item, tool, (*path, index)) for index, item in enumerate(value)]
    raise _ResultContractError(location)


def _persist_result(result, name, context, env, directory, side_effect_state):
    try:
        result = _normalize_result({**result, "tool": name, "action_id": context["action_id"],
                                    "side_effect_state": side_effect_state}, name)
        result = _redact(result, env)
        json.dumps(result, allow_nan=False)
        atomic_json(directory / "result.json", result)
    except Exception as exc:
        # Never include the offending value or exception text: either may contain documents or credentials.
        if side_effect_state == 'local_confirmed':
            side_effect_state = 'unknown'
        result = {"ok": False, "status": "uncertain" if side_effect_state == "unknown" else "failed",
            "tool": name, "action_id": context["action_id"], "error_code": "RESULT_SERIALIZATION_FAILED",
            "retryable": False, "side_effect_state": side_effect_state,
            "error": {"code": "RESULT_SERIALIZATION_FAILED", "message": "Tool result could not be persisted",
                      "field_path": exc.path if isinstance(exc, _ResultContractError) else "$",
                      "exception_type": type(exc).__name__}}
        try:
            atomic_json(directory / "result.json", result)
        except Exception:
            result["result_persisted"] = False
            try:
                _OUTPUT.write(json.dumps({"type": "tool_result_error", "action_id": context["action_id"],
                                          "tool": name, "result": result}, allow_nan=False) + "\n")
                _OUTPUT.flush()
            except (OSError, ValueError):
                pass
    return result


def _image_policy_error(exc):
    from src.images.minimax_images import MiniMaxImageAPIError
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, MiniMaxImageAPIError) and exc.code == "1026":
            return {"provider": "minimax", "provider_code": exc.code,
                    "provider_message": exc.message, "provider_status": exc.status}
        match = re.search(r"MiniMax image API error:\s*(?:(\d{3}):\s*)?1026:\s*(input new_sensitive)\b", str(exc), re.I)
        if match:
            return {"provider": "minimax", "provider_code": "1026", "provider_message": match[2],
                    "provider_status": int(match[1]) if match[1] else None}
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return None


def _progress(env, **event):
    event = _redact(event, env)
    if "detail" in event and not isinstance(event["detail"], str):
        event["detail"] = json.dumps(event["detail"], ensure_ascii=True, default=str)
    _OUTPUT.write(json.dumps(event, ensure_ascii=True, default=str) + "\n")
    _OUTPUT.flush()


class _ProgressOutput(io.TextIOBase):
    def __init__(self, env):
        self.env, self.pending = env, ""

    def write(self, value):
        self.pending += value
        while "\n" in self.pending:
            line, self.pending = self.pending.split("\n", 1)
            if line.strip():
                _progress(self.env, type="progress", detail=line[:4000])
        if len(self.pending) > 8000:
            self.pending = ""
        return len(value)

    def flush(self):
        if self.pending.strip():
            _progress(self.env, type="progress", detail=self.pending[:4000])
        self.pending = ""


@contextmanager
def _environment(env):
    # execute is also importable for offline tests; production uses a fresh process.
    with _ENV_LOCK:
        previous, cwd = dict(os.environ), Path.cwd()
        try:
            os.environ.update(env)
            root = _private_directory(env.get("REDBOOK_RUNTIME_ROOT") or cwd)
            os.chdir(root)
            yield root
        finally:
            os.chdir(cwd)
            os.environ.clear()
            os.environ.update(previous)


def _check_execution(context, store):
    if not context.get("execution_id"):
        raise CapabilityError("EXECUTION_NOT_ACTIVE", "Missing host execution identity")
    with store.knowledge_store.connection() as conn:
        row = conn.execute("""SELECT state,execution_id,thread_id FROM agent.dialogue_sessions
            WHERE namespace=%s AND conversation_id=%s""",
            (context["namespace"], context["conversation_id"])).fetchone()
    if (not row or row["state"] != "running" or row["execution_id"] != context["execution_id"]
            or row["thread_id"] != context["thread_id"]):
        raise CapabilityError("EXECUTION_NOT_ACTIVE", "Execution was paused, cancelled or replaced")


class _ActionDispatcher(ToolDispatcher):
    def __init__(self, store, snapshot, context, manager, tool_name, **kwargs):
        super().__init__(store, snapshot, **kwargs)
        self.context, self.manager, self.tool_name = context, manager, tool_name

    def check(self, identity, stage):
        _check_execution(self.context, self.store)
        rows = {row["id"]: row for row in self.manager.all_tools()}
        for row in rows.values():
            if row.get("revoked_at") or row.get("connection", {}).get("revoked_at"):
                row["enabled"] = False
                row["revoked_at"] = row.get("revoked_at") or row["connection"]["revoked_at"]
        if self.tool_name == "generate_news":
            for key in ("builtin:news.generate", "builtin:wow.generate"):
                if key in rows:
                    rows[key] = {**rows[key], "dependencies": [dependency for dependency in
                        rows[key].get("dependencies", []) if dependency != "builtin:image.generate"]}
        self.snapshot["tools"] = rows
        validate_tool(rows, identity, stage, revoked=bool(rows.get(identity, {}).get("revoked_at")))

    def call(self, *args, **kwargs):
        self.check(args[0], kwargs["stage"])
        return super().call(*args, **kwargs)


def _manager(root, store):
    # Reuse the read-only domain API without running its schema/operation setup.
    from src.agent.capabilities.mcp_service import MCPConnectionService
    from src.agent.capabilities.skill_service import SkillService
    from src.agent.capabilities.knowledge_service import KnowledgeManagement
    manager = object.__new__(CapabilityService)
    manager.root, manager.store, manager.workbench = root, store, None
    manager.mcp = MCPConnectionService(root, store)
    manager.skills = SkillService(root, store)
    manager.knowledge = KnowledgeManagement(store.knowledge_store, store)
    return manager


def _owned_post(arguments, context):
    from src.storage.files import load_post
    identity = arguments["post_id"]
    if identity not in context.get("owned_post_ids", []):
        raise CapabilityError("POST_SCOPE_DENIED", "Draft is not owned by this conversation")
    return load_post(identity)


def _now(context):
    value = datetime.fromisoformat(context["current_date"])
    return value.replace(tzinfo=value.tzinfo or timezone(timedelta(hours=8)))


def _prefetch_managed_articles(picks, progress, remaining):
    from src.workflow.create_post import (_daily_news_context_is_incomplete, _daily_news_source_is_multi_story,
                                          _prefetch_daily_news_context, _source_lookup_enabled)
    if not _source_lookup_enabled():
        return {}
    # Speculative requests never follow redirects or use arbitrary feed links.
    origins = ('https://www.bbc.co.uk/', 'https://www.bbc.com/', 'https://www.theguardian.com/',
               'https://www.cbc.ca/', 'https://www.npr.org/', 'https://www.france24.com/', 'https://www.dw.com/')
    direct = [p for p in picks if p.url.startswith(origins) and
              (p.provider == 'bbc_rss' or (p.provider or '').startswith('wm_'))]
    # Only speculate on the open slots and a small reserve. Other links stay selectable.
    articles = _prefetch_daily_news_context(direct[:remaining + min(remaining, 4)],
                                            progress_callback=progress, verify_direct=True)
    return {item.url: (item, meta, focus) for item, meta, focus, _ in articles.values()
            if meta['source_lookup'].get('ok') and meta['source_lookup']['chars'] >= 600
            and not _daily_news_context_is_incomplete(item) and not _daily_news_source_is_multi_story(item)}


def _old_event_lead(text, today):
    """Skip clear recaps in the fast lane, not fresh updates with older background."""
    # Preserve spaces elsewhere; some feeds write dates as "12 月 17 日".
    text = re.sub(r'(?<=\d)\s+(?=[年月日号])|(?<=[年月])\s+(?=\d)', '', text)
    # An aside such as "时至今日" or "今天未必" is not a new event.
    if re.search(r'(?:^|[。！？\s])刚刚[，,]|(?<!至)(?:今日|今天|昨日|昨天|近日|今晨|昨晚)'
                 r'(?!未必|看来|仍|依然)[^。！？；\n]{0,28}'
                 r'(?:宣布|发布|确认|披露|通报|回应|获悉|通过|公布|恢复|生效|发生|启动|签署|抵达|举行|完成|落地)', text):
        return False
    yesterday = today - timedelta(days=1)
    if re.search(rf'(?<![月\d])(?:{today.day}|{yesterday.day})日[，,]', text):
        return False
    old_lead = False
    relative = {'去年': -1, '前年': -2, '明年': 1}
    for stamp in re.finditer(r'(?<!\d)(?:(\d{4}年|去年|前年|明年))?(\d{1,2})月(\d{1,2})[日号]', text):
        year, month, day = stamp.groups()
        try:
            base_year = int(year[:-1]) if year and year[0].isdigit() else today.year + relative.get(year, 0)
            when = date(base_year, int(month), int(day))
        except ValueError:
            continue
        if not year and today.month == 1 and when.month == 12:
            when = when.replace(year=today.year - 1)
        if yesterday <= when <= today:
            return False
        # A future hearing or closing date cannot make an old report fresh.
        if when < yesterday and stamp.start() < 240:
            old_lead = True
    return old_lead


def _decision_update_due(text, now):
    """Flag a same-day preview for ranking, never infer that the vote took place."""
    if not text or not re.search(r"投票|表决|宣判|裁决", text):
        return False
    compact = re.sub(r"\s+", "", text)
    if re.search(r"(?:已经?|正式)(?:开始投票|开始表决|宣判|作出裁决|宣布延期|推迟|取消)|"
                 r"(?:投票|表决)(?:结果显示|已经?结束)|(?:以|获得)\d+票.{0,12}(?:通过|否决)", compact):
        return False
    stamp = rf"(?:(?:{now.year}年)?(?:0?{now.month}月)?0?{now.day}日|今日|今天)"
    for m in re.finditer(rf"(?:定于|将于|计划于|预计于)(?:北京时间)?{stamp}([01]?\d|2[0-3])"
                         r"(?:[时点](?:([0-5]?\d)分|(?!\d))|[：:]([0-5]\d))"
                         r"[^。；，\n]{0,16}(?:投票|表决|宣判|裁决)", compact):
        if "当地时间" not in compact[max(0, m.start()-24):m.start()] and (
                int(m[1]), int(m[2] or m[3] or 0)) <= (now.hour, now.minute):
            return True
    return False


def _quick_news_sources(now, used, remaining, progress):
    """Prefetch dated originals from the edition feeds; never turn a teaser into evidence."""
    from collections import defaultdict
    from concurrent.futures import ThreadPoolExecutor
    from itertools import zip_longest
    from urllib.parse import urlsplit
    from backend import edition_sources as feeds
    from backend.editions import MAJOR
    from src.news.daily_news import NewsItem
    from src.news.history import normalize_news_url_key
    from src.workflow.create_post import (_daily_news_context_is_incomplete, _daily_news_source_is_multi_story,
                                          _focus_daily_news_item, _source_lookup_enabled)
    if not _source_lookup_enabled():
        return {}
    groups = defaultdict(list)
    seen = set()
    for row in feeds.news_feed(now):
        title = re.sub(r'\W', '', row['title']).casefold()
        if (row['date'][:10] != now.date().isoformat() or not title or title in seen
                or normalize_news_url_key(row['url']) in used
                or feeds.OPINION.search(row['title'])
                or re.search(r'使用指南|早报|点1氪|合集|汇总|盘点|导购|广告|优惠|传闻|网传|曝料|爆料|曝.{1,6}将', row['title'])):
            continue
        seen.add(title)
        groups[row['source']].append(row)
    # Round-robin by feed before requesting pages. Avoid starving smaller outlets.
    for source, group in groups.items():
        group.sort(key=lambda r: (not MAJOR.search(r['title']), len(r.get('evidence', '')) < 600))
        if source in ('中国新闻网', '新华社'):
            sections = defaultdict(list)
            for item in group:
                sections[item['category']].append(item)
            groups[source] = [r for row in zip_longest(*sections.values()) for r in row if r]
    rows = [r for batch in zip_longest(*groups.values()) for r in batch if r][:max(18, remaining * 4)]
    progress('优先检索', 'in_progress', {'candidates': len(rows)})

    def read(row):
        start = time.monotonic()
        # v1 needs more than the short excerpt accepted by the v2 newspaper.
        excerpt = row.get('evidence') or ''
        if 125 <= len(excerpt) < 600 and row['source'] in ('IT之家', '钛媒体'):
            row = {**row, 'evidence': ''}
        content = feeds.article(row)
        if len(content) < 600 or _old_event_lead(content, now.date()):
            return None
        item = NewsItem(title=row['title'], url=row['url'], source=row['source'], content=content,
                        seendate=row['date'], domain=urlsplit(row['url']).hostname, provider='edition_feed')
        item, focus = _focus_daily_news_item(item)
        if len(item.content or '') < 600 or _daily_news_context_is_incomplete(item) or _daily_news_source_is_multi_story(item):
            return None
        lookup = dict(ok=True, needed=True, chars=len(item.content), url=item.url,
                      method='publisher_feed' if row.get('evidence') else 'publisher_article',
                      elapsed_seconds=round(time.monotonic() - start, 3))
        return item, {'source_lookup': lookup}, focus

    with ThreadPoolExecutor(8) as pool:
        articles = {a[0].url: a for a in pool.map(read, rows) if a}
    progress('优先检索', 'success', {'originals': len(articles)})
    return articles


def _news_search(arguments, context, env):
    from src.news.daily_news import fetch_daily_news_candidates, filter_recent_news_items, _limit_single_domain, _relevance_score
    from src.news.history import collect_used_news_url_keys, filter_used_news_items
    from src.sources.registry import DEFAULT_REGISTRY_PATH
    limit, days = arguments.get("limit", 10), arguments.get("days", 1)
    query = arguments['query'].strip()
    score = lambda item: _relevance_score(replace(item, source='', domain=''), query)
    def qualified_count(candidates):
        recent, _ = filter_recent_news_items(candidates, max_age_days=days, now=_now(context))
        return sum(score(item) > 0 for item in recent)
    # Category feeds ignore query terms; a full raw pool is not a topic match.
    registry = Path(os.getenv("NEWS_SOURCE_REGISTRY") or DEFAULT_REGISTRY_PATH)
    used = set(collect_used_news_url_keys()).union(context.get('tried_news_urls', ()))
    remaining = context.get('news_remaining', limit)
    progress = lambda stage, status, detail: _progress(env, stage=stage, status=status, detail=detail)
    articles = {}
    default = Path(__file__).resolve().parents[1] / 'tools/redbook_tools/config/news_sources.json'
    if (context.get('broad_news') and context.get('managed_news') and context.get('execution_id')
            and not query and days == 1 and limit >= 10 and remaining and not context.get('tried_news_urls')
            and registry.is_file() and default.is_file() and registry.read_bytes() == default.read_bytes()
            and not os.getenv('UNIFIED_NEWS_SOURCES')):
        now = datetime.now(_now(context).tzinfo)
        if now.date() == _now(context).date():
            articles = _quick_news_sources(now, used, remaining, progress)
    items = [entry[0] for entry in articles.values()]
    metadata = {'publisher_originals': len(items)}
    if len(items) < remaining + min(remaining, 4) or len({i.source for i in items}) < 3:
        more, metadata = fetch_daily_news_candidates(query, max_records=60,
            search_days=days, expand_query_variants=False, exhaustive_sources=limit >= 10,
            _unified_sources=True if limit >= 10 and not os.getenv("UNIFIED_NEWS_SOURCES") and registry.is_file() else None,
            persist_source_health=False, minimum_qualified_records=1 if query else None,
            qualified_count_callback=qualified_count if query else None, progress_callback=progress)
        items.extend(i for i in more if i.url not in articles)
    items, freshness = filter_recent_news_items(items, max_age_days=days, now=_now(context))
    items, duplicates = filter_used_news_items(items, used)
    items.sort(key=lambda item: (score(item), not item.url.lower().startswith(
        ("https://news.google.com/", "http://news.google.com/"))), reverse=True)
    matched = sum(score(item) > 0 for item in items)
    picks = _limit_single_domain(items[:matched] if matched else items, count=limit)
    if matched:
        picks.extend(items[matched:matched + limit - len(picks)])
    due = set()
    if context.get('managed_news') and context.get('execution_id') and limit >= 10 and remaining:
        from backend.dialogue_batch import same_news_story_items
        if any(item.url not in articles for item in picks):
            articles.update(_prefetch_managed_articles(picks, progress, remaining))
        # Prefer a follow-up over its preview before same-story deduplication.
        if not query and context.get('broad_news'):
            current = datetime.now(_now(context).tzinfo)
            if current.date() == _now(context).date():
                due = {url for url, (article, _, _) in articles.items()
                       if _decision_update_due(article.content, current)}
        picks.sort(key=lambda p: (score(p) > 0, p.url in articles, p.url not in due), reverse=True)
        kept = []
        for candidate in picks:
            if candidate.url in articles and any(
                same_news_story_items(articles[candidate.url][0], articles[other.url][0])
                for other in kept if other.url in articles
            ):
                continue
            kept.append(candidate)
        if due and sum(p.url in articles and p.url not in due for p in kept) >= remaining + min(remaining, 4):
            kept = [p for p in kept if p.url not in due]
        if due:
            metadata['decision_previews'] = len(due)
        picks = kept
    materials = _private_directory(context["session_directory"]) / "materials"
    materials.mkdir(parents=True, exist_ok=True)
    rows = []
    for item in picks:
        if not item.url.startswith(("https://", "http://")) or not (item.source or item.domain):
            continue
        identity = uuid4().hex
        evidence = {}
        if item.url in articles:
            original, lookup, focus = articles[item.url]
            evidence = {'execution_id': context['execution_id'], 'fetched_at': time.time(),
                        'original': asdict(original), 'lookup': lookup, 'focus': focus}
        atomic_json(materials / (identity + ".json"), {
            "conversation_id": context["conversation_id"], "namespace": context["namespace"],
            "material_id": identity, "days": days, "item": asdict(item), **evidence})
        rows.append({"material_id": identity, "title": item.title, "date": item.seendate,
                     "source": item.source or item.domain, "url": item.url,
                     "relevance_score": score(item), "description_excerpt": str(item.description or '')[:240],
                     "has_content": bool(item.content or evidence),
                     **({"decision_preview": True} if item.url in due else {}),
                     "original_chars": lookup['source_lookup']['chars'] if evidence else 0})
    return {"materials": rows, "count": len(rows), "freshness": freshness,
            "duplicates": duplicates, "collection": {k: v for k, v in metadata.items() if k != "source_snapshot"}, "gap": not bool(rows),
            "query_match_count": matched, "query_gap": bool(query) and matched == 0}


def _article_chars(saved, item, context):
    if (not context.get('execution_id') or saved.get('execution_id') != context['execution_id']
            or saved.get('namespace') != context['namespace'] or saved.get('conversation_id') != context['conversation_id']):
        return 0
    article = saved.get('original') or {}
    lookup = (saved.get('lookup') or {}).get('source_lookup') or {}
    if (lookup.get('ok') is True and isinstance(saved.get('fetched_at'), (int, float))
            and 0 <= time.time() - saved['fetched_at'] < 1800 and article.get('content')
            and all(article.get(key) == getattr(item, key) for key in ('url', 'source', 'seendate'))):
        return lookup.get('chars', 0)
    return 0


def _list_materials(arguments, context):
    from src.news.daily_news import NewsItem, filter_recent_news_items, _relevance_score
    from src.news.history import collect_used_news_url_keys, filter_used_news_items, normalize_news_url_key
    from src.storage.files import load_post
    directory = _private_directory(context['session_directory']) / 'materials'
    used = set(collect_used_news_url_keys()).union(context.get('tried_news_urls', ()))
    used_material_ids = set(context.get('used_material_ids') or ())
    for active_pid in context.get('delivery_post_ids', []):
        try:
            existing = load_post(active_pid)
        except FileNotFoundError:
            continue
        news_meta = (existing.platform or {}).get('news') or {}
        if isinstance(news_meta, dict):
            if news_meta.get('material_id'):
                used_material_ids.add(str(news_meta['material_id']))
            for u in (news_meta.get('source_url'), (news_meta.get('picked') or {}).get('url')):
                norm = normalize_news_url_key(u)
                if norm:
                    used.add(norm)
    rows, seen, skipped = [], set(), 0
    for path in sorted(directory.glob('*.json')):
        try:
            if not path.resolve().is_relative_to(directory.resolve()):
                raise ValueError('MATERIAL_PATH_INVALID')
            saved = json.loads(path.read_text(encoding='utf-8'))
            if (saved.get('conversation_id') != context['conversation_id']
                    or saved.get('namespace') != context['namespace']
                    or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', path.stem)):
                raise ValueError('MATERIAL_SCOPE_DENIED')
            if path.stem in used_material_ids:
                skipped += 1
                continue
            item = NewsItem(**saved['item'])
            fresh, _ = filter_recent_news_items([item], max_age_days=int(saved['days']), now=_now(context))
            fresh, _ = filter_used_news_items(fresh, used)
            key = normalize_news_url_key(item.url)
            if (not fresh or not item.url.startswith(('https://', 'http://')) or not (item.source or item.domain)
                    or key in seen):
                skipped += 1
                continue
            seen.add(key)
            original_chars = _article_chars(saved, item, context)
            rows.append({'material_id': path.stem, 'title': item.title, 'date': item.seendate,
                'source': item.source or item.domain, 'url': item.url,
                'description_excerpt': str(item.description or '')[:240], 'has_content': bool(item.content or original_chars),
                'original_chars': original_chars,
                'relevance_score': _relevance_score(item, arguments.get('query', ''))})
        except (OSError, ValueError, TypeError, KeyError):
            skipped += 1
    rows.sort(key=lambda row: (row['relevance_score'], str(row['date'] or ''), row['material_id']), reverse=True)
    offset, limit = arguments.get('offset', 0), arguments.get('limit', 10)
    visible = rows[offset:offset + limit]
    return {'materials': visible, 'count': len(visible), 'total': len(rows), 'skipped_records': skipped,
        'next_offset': offset + limit if offset + limit < len(rows) else None, 'network_collection': False,
        'gap': not bool(rows)}


def _generate_news(arguments, context, env):
    from itertools import chain
    from backend.dialogue_batch import same_news_story_items
    from src.news.daily_news import NewsItem, filter_recent_news_items
    from src.news.history import collect_used_news_url_keys, filter_used_news_items, normalize_news_url_key
    from src.config import load_llm_configs
    from src.storage.delivery_history import delivered_post_history
    from src.storage.files import load_post, save_revision
    from src.storage.models import Revision, RevisionSource
    from src.workflow.create_post import _prepare_daily_news_candidate, _supervise_daily_news_candidates
    from src.workflow.model_queues import ModelWorkQueues, infer_llm_provider
    materials = _private_directory(context["session_directory"]) / "materials"
    path = materials / (arguments["material_id"] + ".json")
    if not path.is_file() or not path.resolve().is_relative_to(materials.resolve()):
        raise CapabilityError("MATERIAL_NOT_FOUND", "Select a material ID from this conversation's news_search result")
    material = json.loads(path.read_text(encoding="utf-8"))
    if material.get("conversation_id") != context["conversation_id"] or material.get("namespace") != context["namespace"]:
        raise CapabilityError("MATERIAL_SCOPE_DENIED", "Material belongs to another conversation")
    item = NewsItem(**material["item"])
    fresh, _ = filter_recent_news_items([item], max_age_days=material["days"], now=_now(context))
    versions = {}
    fresh, _ = filter_used_news_items(fresh, collect_used_news_url_keys(file_versions=versions))
    if not fresh:
        raise CapabilityError("MATERIAL_STALE_OR_USED", "The selected material is stale, undated or already used")
    prepared = None
    if (context.get('managed_news') and arguments['column'] == 'daily_news'
            and material.get('material_id') == arguments['material_id'] and _article_chars(material, item, context)):
        item = NewsItem(**material['original'])
        prepared = (item, material['lookup'], material['focus'], None)
    item_url_key = normalize_news_url_key(item.url)
    active_ids = set(context.get("delivery_post_ids") if "delivery_post_ids" in context else context.get("owned_post_ids", []))
    history = delivered_post_history(file_versions=versions)
    del versions

    def active_posts():
        for identity in sorted(active_ids - {post.id for post in history if post.uploaded}):
            try:
                yield load_post(identity)
            except (OSError, ValueError):
                continue

    for previous in chain((post for post in history if post.uploaded), active_posts()):
        news_meta = previous.platform.get("news") or {}
        if not isinstance(news_meta, dict):
            continue
        if news_meta.get("material_id") == arguments["material_id"]:
            raise CapabilityError("MATERIAL_DUPLICATE", "This material ID already has an active or delivered draft")
        picked = news_meta.get("picked")
        prev_url = str((picked or {}).get("url") or news_meta.get("source_url") or "")
        if item_url_key and prev_url and normalize_news_url_key(prev_url) == item_url_key:
            raise CapabilityError("MATERIAL_DUPLICATE", "This source URL already has an active or delivered draft")
        if isinstance(picked, dict) and (picked.get("title") or prev_url):
            old = NewsItem(**{
                "title": str(picked.get("title") or previous.title or ""),
                "url": prev_url,
                **{key: value for key, value in picked.items()
                   if key in NewsItem.__dataclass_fields__ and key not in {"title", "url"}},
            })
            if same_news_story_items(item, old):
                raise CapabilityError("MATERIAL_DUPLICATE", "This event already has a retained or delivered draft")
    configs = load_llm_configs()
    progress = lambda stage, status, detail: _progress(env, stage=stage, status=status, detail=detail)
    selected, selection = _supervise_daily_news_candidates([item], cfgs=configs,
        prompt_hint=arguments.get("instructions", ""), target_count=1, required_china_count=0,
        required_international_conflict_count=0, progress_callback=progress, column=arguments["column"])
    if not selected:
        raise CapabilityError("MATERIAL_REJECTED", "The selected material failed column evidence checks")
    # Use the one-candidate helper, not the batch coordinator or manual-mode bypasses.
    managed = context.get("managed_news") and arguments["column"] == "daily_news"
    writer = getattr(configs[0], "platform_snapshot", None) if managed and len(configs) == 1 else None
    with ModelWorkQueues(llm_workers=1, image_workers=1, llm_provider=infer_llm_provider(configs),
                         managed_writer=writer) as queues:
        if managed:
            from src.workflow.news_execution import build_stage_runtime
            build_stage_runtime(configs, job_key="daily_news", options=arguments).bind_queues(queues)
        result = _prepare_daily_news_candidate(candidate_index=1, picked=selected[0], cfgs=configs,
            asset_paths=[], copy_assets=True, auto_image_enabled=False,
            prompt_norm=arguments.get("instructions", ""), viewpoint_norm="",
            target_count=1, single_material_mode=False,
            base_meta={"material_id": arguments["material_id"], "search_days": material["days"],
                       "selection_pool": {"llm_supervisor": selection}},
            progress_callback=progress, model_queues=queues, post_quality_callback=None, column=arguments["column"],
            prepared=prepared, managed_writer=bool(context.get("managed_news") and prepared))
    if result.status != "success" or result.post is None:
        if 'MODEL_CAPACITY_UNCERTAIN' in str(result.error):
            raise CapabilityError('MODEL_CAPACITY_UNCERTAIN', '上轮模型请求尚未核清，本次写稿未发送；不要换材料重试。')
        raise CapabilityError("MATERIAL_GENERATION_FAILED", result.error or result.reason or "Selected material did not produce a draft")
    save_revision(Revision(post_id=result.post.id, source=RevisionSource.llm, content=result.draft))
    return [result.post]


def _generate_digest(arguments, context, env, dispatcher):
    column = arguments["column"]
    if column in ("daily_news_v2", "ai_digest_v2"):
        from .editions import make_edition
        dispatcher.check("builtin:news.search" if column == "daily_news_v2" else "builtin:ai.search", "preparation")
        return [make_edition(column, arguments.get("instructions", ""), Path(context["directory"]) / "edition",
                             lambda detail: _progress(env, stage="edition_v2", detail=detail))]
    if column == "ai_digest":
        from src.storage.files import load_post
        from src.workflow.create_post import create_daily_ai_digest_posts
        replacing = None
        replacing_id = context.get("replacing_post_id")
        if replacing_id and replacing_id in context.get("owned_post_ids", []):
            try:
                replacing = load_post(replacing_id)
            except FileNotFoundError:
                replacing = None
        return create_daily_ai_digest_posts(asset_paths=[], count=1, auto_image=False,
            prompt_hint=arguments.get("instructions", ""), lookback_days=2, replacing_post=replacing)
    if column == "ai_wool":
        from src.wool.workflow import create_daily_wool_posts
        return create_daily_wool_posts(count=1, prompt_hint=arguments.get("instructions", ""),
            now=_now(context), progress=lambda stage, detail: _progress(env, stage=stage, detail=detail))
    from src.global_map import service
    if str(env.get("GLOBAL_MAP_ENABLED", "0")).lower() not in {"1", "true", "yes", "on"}:
        raise CapabilityError("GLOBAL_MAP_DISABLED", "Enable the registered global-map capability before using it")
    client, runtime = service._service_client_and_runtime()
    try:
        dispatcher.check("builtin:news.search", "preparation")
        probe = runtime.ensure_ready()
        if not probe.ready:
            raise CapabilityError(probe.error_code or "WM_NOT_READY", probe.message)
        batch = dispatcher.call("builtin:news.search", lambda: service._fetch_current_digest(client),
            stage="preparation", arguments={"source": "configured_worldmonitor"})
        def translate(snapshot):
            return dispatcher.call("builtin:writer.generate", lambda: service.translate_map_snapshot(snapshot),
                stage="generate", arguments={"column": "global_map", "operation": "translate"})
        post = service.create_global_map_post(batch, output_dir=Path(context["directory"]) / "map",
            target_date=_now(context).date().isoformat(), cutoff=datetime.now(timezone.utc),
            translate_events=translate)
        return [post] if post else []
    finally:
        runtime.release()


def _retain(posts, context, column):
    from src.ai_digest.generate import ai_digest_is_unqualified_fallback
    from src.publish.draft_delivery import content_revision_fingerprint
    from src.storage.files import save_post
    if len(posts) > 1:
        raise CapabilityError("SINGLE_POST_CONTRACT", "A bounded tool unexpectedly returned multiple drafts")
    if not posts:
        return {"post_ids": [], "posts": [], "gap": True, "empty_result": True,
                "outcome": "no_qualified_items", "reason": "当日无可核验且符合条件的候选条目"}
    extra: dict[str, object] = {}
    for post in posts:
        post.platform["dialogue"] = {**{key: context[key] for key in
            ("conversation_id", "thread_id", "action_id", "namespace")},
            "batch_date": _now(context).date().isoformat(), "column": column}
        save_post(post)
        extra["revision_fingerprint"] = content_revision_fingerprint(post)
        digest = post.platform.get("ai_digest") if isinstance(post.platform, dict) else None
        if isinstance(digest, dict):
            unqualified = ai_digest_is_unqualified_fallback(digest)
            extra["generation_mode"] = str(digest.get("generation_mode") or "llm")
            if digest.get("llm_error"):
                extra["llm_error"] = str(digest["llm_error"])[:500]
            extra["fallback_unqualified"] = unqualified
            extra["quality_passed"] = not unqualified
            if unqualified:
                extra["recovery_hint"] = "当前AI资讯为写稿失败后的兜底记录，不可直接交付；请调用 revise_draft 基于保留信源重新成稿，或调用 replace_local_draft 替换。"
    return {"post_ids": [post.id for post in posts], "posts": [post.model_dump(mode="json") for post in posts],
            "gap": False, **extra}


def _review(post, context):
    from src.storage.delivery_history import delivered_post_history
    from src.validation.rules import validate_post
    from src.workflow.quality_gate import validate_post_batch
    from src.global_map.review import stored_global_map_review_issues
    from src.publish.draft_delivery import content_revision_fingerprint
    errors = list(validate_post(post).errors)
    if "edition_v2" in post.platform:
        from .editions import edition_errors
        errors.extend(edition_errors(post, _now(context).date()))
    readiness = [error for error in errors if error == "at least 1 image asset is required" and not post.assets]
    image_meta = post.platform.get("images")
    if not isinstance(image_meta, list):
        image_meta = [post.platform.get("image")]
    missing_provenance = not post.assets and not any(
        isinstance(item, dict) and item.get("provider") for item in image_meta)
    issues = validate_post_batch([post], expected_count=1, historical_posts=delivered_post_history()).issues
    for issue in issues:
        errors.append(issue.message)
        if issue.code == "ai_image_required" and missing_provenance:
            readiness.append(issue.message)
    if post.platform.get("news"):
        from src.news.daily_news import NewsItem, filter_recent_news_items
        picked = post.platform["news"].get("picked") or {}
        item = NewsItem(**{"title": "", "url": "", **{
            key: value for key, value in picked.items() if key in NewsItem.__dataclass_fields__}})
        days = post.platform["news"].get("search_days") or 1
        current, _ = filter_recent_news_items([item], max_age_days=int(days), now=_now(context))
        if not current:
            errors.append("NEWS_SOURCE_EXPIRED: source date is missing or outside this draft's date window")
        if post.platform["news"].get("column") == "daily_wow":
            from apps.cli import _daily_wow_source_issues
            errors.extend(_daily_wow_source_issues([post]))
    if post.platform.get("ai_digest"):
        from apps.cli import _agent_ai_digest_review_issues
        from backend.dialogue_batch import post_batch_date
        pub_day = post_batch_date(post) or _now(context).date().isoformat()
        errors.extend(_agent_ai_digest_review_issues(post, min_official=0, publication_date=pub_day))
    if "global_map" in post.platform:
        errors.extend(stored_global_map_review_issues(post.platform["global_map"]))
    from apps.cli import (image_score_gate_required, _local_ai_digest_vision_result,
                          _local_global_map_vision_result, cached_vision_matches)
    required = image_score_gate_required()
    if required:
        vision = (post.platform.get("quality_gate") or {}).get("vision") or {}
        local = _local_ai_digest_vision_result(post) or _local_global_map_vision_result(post)
        viewpoint = post.platform.get("news", {}).get("evaluation_viewpoint", "")
        if local is None and not (cached_vision_matches(post, vision, viewpoint)
                and vision.get("ok") and int(vision.get("score") or 0) >= 70):
            errors.append("VISION_REVIEW_REQUIRED: the configured mandatory image review has no passing current result")
    return {"post_id": post.id, "passed": not errors, "errors": list(dict.fromkeys(errors)),
            "readiness_errors": list(dict.fromkeys(readiness)),
            "issue_codes": list(dict.fromkeys(issue.code for issue in issues)),
            "revision_fingerprint": content_revision_fingerprint(post), "image_score_mode": "required" if required else "advisory"}


def _sync_account(arguments, context, manager, dispatcher):
    from src.publish.playwright_steps import run_collect_published_metrics_sync
    from src.storage.models import PublishedMetric
    from src.storage.files import save_published_metrics_snapshot, load_post
    from src.analytics.post_sync import sync_published_metrics_to_posts
    from src.analytics.published_metrics import analyze_published_metrics
    from src.knowledge.ingest import document_from_post
    from src.knowledge.models import KnowledgeDocument
    if not os.environ.get("XHS_CHROME_USER_DATA_DIR"):
        raise CapabilityError("PROFILE_NOT_CONFIGURED", "Configure the dedicated account profile before synchronization")

    def progress(detail):
        try:
            dispatcher.check("builtin:account.sync", "preparation")
        except CapabilityError as exc:
            raise _ActionStopped(exc.public()) from None
        _progress(os.environ, type="progress", detail=detail)

    result = run_collect_published_metrics_sync(limit=arguments.get("limit", 100), login_hold=0,
        wait_timeout_ms=120000, headless=True, progress_callback=progress)
    metrics = [PublishedMetric.model_validate(item) for item in result.get("items", [])]
    if not metrics or result.get("complete") is not True:
        raise CapabilityError("ACCOUNT_SYNC_INCOMPLETE", "Account collection was empty or incomplete; previous local analytics were not overwritten")
    dispatcher.check("builtin:account.sync", "preparation")
    snapshot = save_published_metrics_snapshot(metrics)
    synced = sync_published_metrics_to_posts(metrics)
    analysis = analyze_published_metrics(top_n=6)
    documents = [replace(document_from_post(load_post(identity)), account_namespace=context["namespace"])
                 for identity in synced.get("updated_post_ids", [])]
    documents.append(KnowledgeDocument(record_id="account-reader-preferences", record_type="account_metrics",
        account_namespace=context["namespace"], title="Account reader preferences",
        body=json.dumps(asdict(analysis), ensure_ascii=True), allowed_purposes=("operations", "style_reference"),
        metadata={"metrics_count": len(metrics), "source": "dedicated_profile_published_metrics"}))
    dispatcher.check("builtin:account.sync", "preparation")
    knowledge = manager.store.knowledge_store.upsert_documents(documents)
    indexing = manager.store.knowledge_store.index_progress(account_namespace=context["namespace"])
    return {"fetched": len(metrics), "complete": True, "scope_limit": arguments.get("limit", 100),
            "target_total": result.get("target_total"), "required_total": result.get("required_total"),
            "missing_count": result.get("missing_count", 0), "snapshot_count": snapshot["count"],
            "synced": synced, "reader_preferences": asdict(analysis), "knowledge": knowledge,
            "knowledge_status": "pending_index" if indexing.get("pending_documents") else "ready",
            "index_progress": indexing, "platform_readonly": True}


def _readback_evidence(execution, post):
    if execution.result not in {"saved_draft", "verified_draft"} or execution.post_id != post.id:
        return None
    for step in execution.steps:
        if step.name != "readback_saved_draft" or step.status != "success":
            continue
        # This is the persisted positive evidence emitted by the existing browser runner.
        match = re.fullmatch(r"title=True body=True images=(\d+)/(\d+)", step.detail or "")
        if match and int(match[1]) == int(match[2]) == len(post.assets) and int(match[1]) > 0:
            return {"execution_id": execution.id, "step": step.name, "title_ok": True, "body_ok": True,
                    "actual_image_count": int(match[1]), "expected_image_count": int(match[2])}
        if execution.result == 'verified_draft':
            try:
                readback = json.loads(step.detail)
            except (ValueError, TypeError):
                continue
            if (isinstance(readback, dict) and all(readback.get(k) is True for k in ('read_only', 'title_ok', 'body_ok', 'image_ok'))
                    and readback.get('actual_image_count') == readback.get('expected_image_count') == len(post.assets) > 0):
                return {**readback, 'execution_id': execution.id, 'step': step.name}
    return None


def _create_image(post):
    from src.storage.files import save_post, post_dir
    if post.platform.get("news", {}).get("column") == "daily_wow":
        from src.workflow.create_post import (_fetch_daily_news_related_images, _daily_wow_image_prompt_for_post,
            _preferred_image_title, _preferred_image_hint, _build_asset_infos)
        paths, metadata, _ = _fetch_daily_news_related_images(title=_preferred_image_title(post, post.title),
            body=post.body, topics=post.topics, prompt_hint=_preferred_image_hint(post, ""),
            dest_dir=post_dir(post.id) / "assets", ai_first=True, image_policy="ai_required",
            prompt_override=_daily_wow_image_prompt_for_post(post))
        if not paths:
            raise CapabilityError("IMAGE_GENERATION_FAILED", "No daily_wow illustration was created")
        post.assets, post.platform["images"] = _build_asset_infos(paths), metadata
        if metadata:
            post.platform["image"] = metadata[0]
        save_post(post)
    elif post.platform.get("news"):
        from src.workflow.create_post import regenerate_daily_news_post_image
        if not regenerate_daily_news_post_image(post, ""):
            raise CapabilityError("IMAGE_GENERATION_FAILED", "No image was created for this draft")
    elif post.platform.get("daily_wool"):
        from src.wool.image_edit import create_wool_image
        from src.wool.models import WoolOffer
        from src.wool.workflow import _asset_info
        wool = post.platform["daily_wool"]
        path, metadata = create_wool_image(post_id=post.id,
            offers=[WoolOffer(**offer) for offer in wool["offers"]], issue_date=wool["issue_date"])
        post.assets, post.platform["images"] = [_asset_info(path)], [metadata]
        save_post(post)
    elif not post.assets:
        raise CapabilityError("IMAGE_STRATEGY_UNAVAILABLE", "This draft has no registered image strategy")
    return {"post_ids": [post.id], "post_id": post.id, "assets": [asset.model_dump(mode="json") for asset in post.assets]}


def _save_draft(post, context, dispatcher):
    from src.storage.files import load_post
    from src.publish.concurrency import xhs_upload_slot
    from src.publish.draft_delivery import content_revision_fingerprint
    # Keep receipt recheck, submission and receipt commit inside the same shared lock.
    version = content_revision_fingerprint(post)
    phase_path = _private_directory(context["directory"]) / "phase.json"
    initial_phase = {**_save_phase_identity(post, context), "phase": "not_started"}
    if phase_path.exists():
        try:
            previous_phase = json.loads(phase_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous_phase = None
        if previous_phase != initial_phase:
            raise CapabilityError("DRAFT_SAVE_UNCERTAIN", "Existing action phase requires reconciliation; do not replay")
    atomic_json(phase_path, initial_phase)
    with xhs_upload_slot():
        dispatcher.check("builtin:xhs.drafts.save_batch", "upload")
        current = load_post(post.id)
        if content_revision_fingerprint(current) != version:
            raise CapabilityError("DRAFT_VERSION_CHANGED", "Draft changed while waiting for the profile; approval must be renewed")
        return _save_draft_locked(current, context, dispatcher)


def _save_phase_identity(post, context):
    from src.publish.draft_delivery import content_revision_fingerprint
    profile = os.environ.get("XHS_CHROME_USER_DATA_DIR", "")
    return {"action_id": context["action_id"], "tool": "save_draft", "post_id": post.id,
            "revision": content_revision_fingerprint(post),
            "profile": os.path.normcase(str(Path(profile).resolve())) if profile else ""}


def _save_side_effect_state(arguments, context):
    try:
        identity = _save_phase_identity(_owned_post(arguments, context), context)
        phase = json.loads((_private_directory(context["directory"]) / "phase.json").read_text(encoding="utf-8"))
        if not isinstance(phase, dict) or any(phase.get(key) != value for key, value in identity.items()):
            return "unknown"
        return {"not_started": "not_started", "write_started": "unknown",
                "confirmed": "write_confirmed"}.get(phase.get("phase"), "unknown")
    except Exception:
        return "unknown"


def _save_draft_locked(post, context, dispatcher):
    from src.storage.files import save_post, list_executions
    from src.storage.models import Execution, PostStatus, now_iso
    from src.publish.draft_delivery import has_current_draft_receipt, content_revision_fingerprint
    from src.publish.playwright_steps import _run_save_draft_sync_unlocked
    phase_path = _private_directory(context["directory"]) / "phase.json"
    identity = _save_phase_identity(post, context)
    if not os.environ.get("XHS_CHROME_USER_DATA_DIR"):
        raise CapabilityError("PROFILE_NOT_CONFIGURED", "Configure the dedicated browser profile before saving")
    review = _review(post, context)
    if not review["passed"]:
        needs_image = (bool(review["errors"]) and not post.assets
                       and all(e in review.get("readiness_errors", []) for e in review["errors"]))
        return {"ok": False, "status": "failed", "error_code": "DRAFT_REVIEW_FAILED",
                "error": "; ".join(review["errors"][:5]), "errors": review["errors"],
                "post_id": post.id, "revision_fingerprint": identity["revision"], "review": review,
                **({"next_action": "create_image", "instruction": "只缺配图，先为当前稿件生图，不要重写或替换新闻。"}
                   if needs_image else {})}
    if has_current_draft_receipt(post, platform="xhs"):
        receipt = post.platform["xhs_draft"]
        previous = next((item for item in list_executions(post.id) if item.id == receipt.get("execution_id")), None)
        evidence = _readback_evidence(previous, post) if previous else None
        if not evidence:
            raise CapabilityError("DRAFT_RECEIPT_UNCERTAIN", "Existing fingerprint has no retained positive platform read-back evidence; do not upload again")
        atomic_json(phase_path, {**identity, "phase": "confirmed"})
        return {"post_ids": [post.id], "post_id": post.id, "receipt": receipt, "already_current": True,
                "revision_fingerprint": receipt["revision_fingerprint"],
                "platform_receipt_confirmed": True, "readback_evidence": evidence}
    if post.platform.get("xhs_draft"):
        raise CapabilityError("DRAFT_REPLACEMENT_REQUIRED", "An older remote version exists; do not create a second draft")

    def progress(detail):
        try:
            dispatcher.check("builtin:xhs.drafts.save_batch", "upload")
        except CapabilityError as exc:
            raise _ActionStopped(exc.public()) from None
        _progress(os.environ, type="progress", detail=detail)

    dispatcher.check("builtin:xhs.drafts.save_batch", "upload")
    # The caller holds the existing xhs_upload_slot; use its original browser implementation.
    atomic_json(phase_path, {**identity, "phase": "write_started"})
    execution = _run_save_draft_sync_unlocked(post, assets=[asset.path for asset in post.assets],
        dry_run=False, login_hold=0, wait_timeout_ms=120000, headless=True,
        execution=Execution(post_id=post.id, result="pending"), progress_callback=progress)
    evidence = _readback_evidence(execution, post)
    if evidence is None:
        raise CapabilityError("DRAFT_SAVE_UNCERTAIN", "No verified read-back receipt; do not replay the upload")
    post.status, post.uploaded, post.uploaded_at = PostStatus.saved_draft, True, now_iso()
    post.updated_at = now_iso()
    post.platform["xhs_draft"] = {"title": post.title, "saved_at": post.updated_at,
        "execution_id": execution.id, "revision_fingerprint": content_revision_fingerprint(post)}
    save_post(post)
    if not has_current_draft_receipt(post, platform="xhs"):
        raise CapabilityError("DRAFT_RECEIPT_UNCERTAIN", "The stored receipt does not match the retained content revision")
    atomic_json(phase_path, {**identity, "phase": "confirmed"})
    return {"post_ids": [post.id], "post_id": post.id, "receipt": post.platform["xhs_draft"],
            "revision_fingerprint": post.platform["xhs_draft"]["revision_fingerprint"],
            "platform_receipt_confirmed": True, "readback_evidence": evidence}


def _revise_ai_digest_draft(post, arguments, context):
    """保持原始信源 URL、发布日期窗口与图卡完全一致地修订或重成稿 AI 资讯草稿。"""
    from shutil import copy2
    from backend.dialogue_batch import post_batch_date
    from src.ai_digest.render import render_ai_digest_cards
    from src.ai_digest.generate import (
        AI_DIGEST_BODY_LIMIT,
        _ai_digest_repair_context,
        _apply_ai_digest_repairs,
        ai_digest_is_unqualified_fallback,
        generate_ai_digest_brief_with_llm,
        render_ai_digest_body,
        repair_ai_digest_brief_with_llm,
        validate_ai_digest_concrete_content,
    )
    from src.ai_digest.models import AIDigestBrief, AIUpdateItem
    from src.config import load_llm_configs
    from src.publish.draft_delivery import content_revision_fingerprint
    from src.storage.files import post_dir, save_post, save_revision
    from src.storage.models import PostStatus, Revision, now_iso
    from src.workflow.content_evidence import ai_digest_items_in_beijing_window
    from src.workflow.create_post import _ai_digest_post_title, _build_asset_infos

    digest = dict(post.platform.get('ai_digest') or {})
    raw_items = digest.get('items')
    if not isinstance(raw_items, list) or not raw_items:
        raise CapabilityError('DRAFT_REPAIR_UNSUPPORTED', 'AI digest draft has no retained source items to revise')
    source_items = [AIUpdateItem.model_validate(item) for item in raw_items]
    batch_day = post_batch_date(post) or _now(context).date().isoformat()
    valid_items, date_meta = ai_digest_items_in_beijing_window(
        source_items, publication_date=batch_day, now=_now(context)
    )
    if not valid_items:
        return {
            'ok': False, 'status': 'failed', 'error_code': 'AI_DIGEST_SOURCE_EXPIRED',
            'errors': [f"保留条目均不在北京时间窗口 {date_meta['earliest_date']}..{batch_day} 内，请调用 replace_local_draft 重新采集"],
            'unchanged': True,
        }
    retain_urls = arguments.get('retain_urls')
    if retain_urls is not None:
        available_urls = {item.url for item in valid_items}
        if (not isinstance(retain_urls, list) or not retain_urls
                or any(not isinstance(url, str) or url not in available_urls for url in retain_urls)
                or len(set(retain_urls)) != len(retain_urls)):
            return {'ok': False, 'status': 'failed', 'error_code': 'UNMATCHED_SOURCE_URL',
                    'errors': ['retain_urls 必须为非空且不重复的已保留、仍在日期窗口内的来源 URL'],
                    'unchanged': True}
        valid_items = [item for item in valid_items if item.url in retain_urls]
    brief_raw = digest.get('brief')
    current_brief = (
        AIDigestBrief.model_validate(brief_raw).model_copy(update={'items': valid_items, 'date': batch_day})
        if isinstance(brief_raw, dict) and brief_raw.get('items')
        else AIDigestBrief(title=post.title or '每日AI讯息', date=batch_day, items=valid_items)
    )
    patch_items = arguments.get('items')
    if patch_items:
        source_by_url = {item.url: item for item in valid_items}
        patch_urls = {row['url'] for row in patch_items}
        target_issues = {
            idx: '用户或主控指定按原始信源修订该条目'
            for idx, item in enumerate(current_brief.items)
            if item.url in patch_urls
        }
        if not target_issues or len(target_issues) != len(patch_urls):
            return {
                'ok': False, 'status': 'failed', 'error_code': 'UNMATCHED_SOURCE_URL',
                'errors': ['items 中的 url 必须精确匹配草稿已保留的原始来源 URL，不得增删或替换信源'],
                'unchanged': True,
            }
        repaired_brief, remaining = _apply_ai_digest_repairs(
            json.dumps({'items': patch_items}, ensure_ascii=False),
            current_brief, source_by_url, target_issues,
        )
        if remaining:
            return {
                'ok': False, 'status': 'failed', 'error_code': 'DRAFT_REVIEW_FAILED',
                'errors': [f'第{idx + 1}条：{msg}' for idx, msg in remaining.items()],
                'unchanged': True,
            }
    else:
        cfgs = load_llm_configs()
        _, existing_issues = _ai_digest_repair_context(current_brief, valid_items)
        if ai_digest_is_unqualified_fallback(digest) or not existing_issues:
            repaired_brief = generate_ai_digest_brief_with_llm(
                cfgs, valid_items, target_count=len(valid_items), date=batch_day,
            )
        else:
            repaired_brief = repair_ai_digest_brief_with_llm(cfgs, current_brief, valid_items)

    try:
        validate_ai_digest_concrete_content(repaired_brief)
    except ValueError as exc:
        return {'ok': False, 'status': 'failed', 'error_code': 'DRAFT_REVIEW_FAILED',
                'errors': [str(exc)], 'unchanged': True}

    source_meta = dict(digest.get('source_meta') or {})
    rendered_body = render_ai_digest_body(repaired_brief, selection_meta=source_meta)
    if len(rendered_body) > AI_DIGEST_BODY_LIMIT:
        return {'ok': False, 'status': 'failed', 'error_code': 'AI_DIGEST_BODY_LIMIT',
                'errors': [f'修订后正文长度 {len(rendered_body)} 超过上限 {AI_DIGEST_BODY_LIMIT}'],
                'unchanged': True}

    staging_cards_dir = Path(context['directory']) / 'staged_cards'
    staged_paths = render_ai_digest_cards(repaired_brief, staging_cards_dir)

    candidate = post.model_copy(deep=True)
    candidate.title = arguments.get('title') or _ai_digest_post_title(repaired_brief)
    candidate.body = rendered_body
    candidate.assets = _build_asset_infos(staged_paths)
    candidate.platform['ai_digest'] = {
        **digest,
        'actual_items': len(repaired_brief.items),
        'generation_mode': 'llm',
        'llm_error': '',
        'fallback_unqualified': False,
        'brief': repaired_brief.model_dump(),
        'items': [item.model_dump() for item in repaired_brief.items],
    }
    review = _review(candidate, context)
    blocking = [error for error in review['errors'] if error not in review.get('readiness_errors', [])]
    if not review['passed'] and (blocking or not review['errors']):
        return {'ok': False, 'status': 'failed', 'error_code': 'DRAFT_REVIEW_FAILED',
                'errors': blocking, 'unchanged': True}

    # Commit the reviewed bytes without overwriting assets referenced by the old revision.
    final_assets_dir = post_dir(post.id) / 'assets' / context['action_id']
    final_assets_dir.mkdir(parents=True, exist_ok=True)
    final_paths = [Path(copy2(path, final_assets_dir / Path(path).name)) for path in staged_paths]
    candidate.assets = _build_asset_infos(final_paths)
    save_revision(Revision(post_id=post.id, content={
        'before': post.model_dump(mode='json'),
        'after': {'title': candidate.title, 'body': candidate.body,
                  'items': candidate.platform['ai_digest']['items']},
        'action_id': context['action_id'],
    }))
    candidate.updated_at = now_iso()
    candidate.status = PostStatus.draft
    candidate.platform.pop('quality_gate', None)
    save_post(candidate)
    final_review = _review(candidate, context)
    return {
        'post_id': candidate.id, 'post_ids': [candidate.id],
        'post': candidate.model_dump(mode='json'),
        'review': final_review,
        'revision_fingerprint': content_revision_fingerprint(candidate),
        'generation_mode': 'llm',
        'fallback_unqualified': False,
        'review_invalidated': True,
        'delivery_ready': bool(final_review['passed']),
    }


def _revise_draft(post, arguments, context, dispatcher=None):
    from src.storage.files import save_post, save_revision, load_post, post_dir
    from src.storage.models import Revision, PostStatus, now_iso
    from src.publish.draft_delivery import content_revision_fingerprint
    from src.workflow.resources import shared_lock
    with shared_lock(post_dir(post.id) / 'revision.lock'):
        post = load_post(post.id)
        if post.platform.get('xhs_draft') or post.uploaded or post.status == PostStatus.published:
            raise CapabilityError('DRAFT_ALREADY_DELIVERED', 'Do not revise an existing platform version')
        if content_revision_fingerprint(post) != arguments['expected_revision']:
            raise CapabilityError('DRAFT_VERSION_CHANGED', 'Inspect the latest version before revising')
        if post.platform.get('ai_digest'):
            if dispatcher is not None:
                dispatcher.check('builtin:ai.generate', 'generate')
            return _revise_ai_digest_draft(post, arguments, context)
        if not post.platform.get('news') or not any(k in arguments for k in ('title', 'body')):
            raise CapabilityError('DRAFT_REPAIR_UNSUPPORTED', 'News revisions require title or body; AI digest requires ai_digest metadata')
        if dispatcher is not None:
            news_col = (post.platform.get('news') or {}).get('column')
            dispatcher.check('builtin:wow.generate' if news_col == 'daily_wow' else 'builtin:news.generate', 'generate')
        candidate = post.model_copy(deep=True)
        for field in ('title', 'body'):
            if field in arguments:
                setattr(candidate, field, arguments[field])
        from src.news.daily_news import NewsItem
        from src.workflow.create_post import _daily_news_has_unsupported_numeric_claim, _daily_news_body_quality_fields
        picked = post.platform['news'].get('picked') or {}
        source = NewsItem(**{'title': '', 'url': '', **{
            k: v for k, v in picked.items() if k in NewsItem.__dataclass_fields__}})
        fields = _daily_news_body_quality_fields(candidate.body)
        narrative = '\n'.join(fields.get(k, '') for k in ('内容', '评价')).strip() or candidate.body
        if _daily_news_has_unsupported_numeric_claim(candidate.title + '\n' + narrative, source):
            raise CapabilityError('UNSUPPORTED_NUMERIC_CLAIM', 'Revised numbers must remain supported by the retained source')
        review = _review(candidate, context)
        blocking = [error for error in review['errors'] if error not in review.get('readiness_errors', [])]
        if not review['passed'] and (blocking or not review['errors']):
            return {'ok': False, 'status': 'failed', 'error_code': 'DRAFT_REVIEW_FAILED',
                    'errors': blocking, 'unchanged': True}
        save_revision(Revision(post_id=post.id, content={'before': post.model_dump(mode='json'),
            'after': {k: getattr(candidate, k) for k in ('title', 'body')}, 'action_id': context['action_id']}))
        candidate.updated_at = now_iso()
        candidate.status = PostStatus.draft
        candidate.platform.pop('quality_gate', None)
        save_post(candidate)
        return {'post_id': candidate.id, 'post_ids': [candidate.id], 'post': candidate.model_dump(mode='json'),
                'review': review, 'revision_fingerprint': content_revision_fingerprint(candidate),
                'review_invalidated': True, 'delivery_ready': False}


def _reconcile_draft(post, context, dispatcher):
    from src.storage.files import load_post, save_post
    from src.storage.models import PostStatus, now_iso
    from src.publish.concurrency import xhs_upload_slot
    from src.publish.draft_delivery import content_revision_fingerprint
    from src.publish.playwright_steps import _run_update_draft_sync_unlocked
    if not os.environ.get('XHS_CHROME_USER_DATA_DIR'):
        raise CapabilityError('PROFILE_NOT_CONFIGURED', 'Configure the dedicated profile before checking receipts')
    version = content_revision_fingerprint(post)
    with xhs_upload_slot():
        post = load_post(post.id)
        if content_revision_fingerprint(post) != version:
            raise CapabilityError('DRAFT_VERSION_CHANGED', 'Draft changed before reconciliation')
        def progress(detail):
            try:
                dispatcher.check('builtin:xhs.drafts.read', 'evidence')
            except CapabilityError as exc:
                raise _ActionStopped(exc.public()) from None
            _progress(os.environ, type='progress', detail=detail)
        dispatcher.check('builtin:xhs.drafts.read', 'evidence')
        execution = _run_update_draft_sync_unlocked(post, dry_run=True, headless=True,
            login_hold=0, wait_timeout_ms=60000, progress_callback=progress)
        evidence = _readback_evidence(execution, post)
        if evidence is None:
            raise CapabilityError('DRAFT_RECEIPT_UNCERTAIN', 'Read-only verification found no exact positive receipt; do not upload again')
        dispatcher.check('builtin:xhs.drafts.read', 'evidence')
        current = load_post(post.id)
        if content_revision_fingerprint(current) != version:
            raise CapabilityError('DRAFT_VERSION_CHANGED', 'Draft changed during reconciliation')
        current.status, current.uploaded, current.uploaded_at = PostStatus.saved_draft, True, now_iso()
        current.updated_at = now_iso()
        current.platform['xhs_draft'] = {'title': current.title, 'saved_at': current.updated_at,
            'execution_id': execution.id, 'revision_fingerprint': version}
        save_post(current)
        return {'post_id': current.id, 'post_ids': [current.id], 'platform_receipt_confirmed': True,
                'receipt': current.platform['xhs_draft'], 'revision_fingerprint': version,
                'readback_evidence': evidence, 'platform_readonly': True}


def _invoke(name, arguments, env, context, manager, dispatcher):
    if name in {"capabilities", "list_capabilities"}:
        return capability_view(list(dispatcher.snapshot["tools"].values()))
    if name == "list_skills":
        return manager.skills.list()
    if name == "read_skill":
        registered = manager.skills.get(arguments["skill_id"])
        if registered.get("revoked_at"):
            raise CapabilityError("CAPABILITY_REVOKED", "Skill was revoked", resource_id=registered["id"])
        skill = manager.skills.select("", mode="manual", names=[arguments["skill_id"]])[0]
        if skill.get("revoked_at"):
            raise CapabilityError("CAPABILITY_REVOKED", "Skill was revoked", resource_id=skill["id"])
        resource = arguments.get("resource_id")
        if resource:
            from src.agent.capabilities.skill_runtime import read_resource
            return read_resource(skill, {"path": resource})
        return {"skill_id": skill["id"], "body": skill["body"], "version": skill.get("version_hash"),
                "resource_ids": list(skill.get("resources", {}))}
    if name == "mcp_call":
        from src.agent.capabilities.mcp_runtime import MCPRuntime
        from src.agent.mcp_manager import MCPManager
        with MCPRuntime(manager_factory=lambda connection: MCPManager(manager.root, connection=connection,
                credentials=manager.mcp.credentials, namespace=manager.store.namespace)) as runtime:
            return {"output": runtime.call(dispatcher.snapshot["tools"][arguments["tool_id"]], arguments["arguments"])}
    if name == "knowledge_search":
        return manager.knowledge.search({**arguments, "namespace": context["namespace"]})
    if name == "sync_account":
        return _sync_account(arguments, context, manager, dispatcher)
    if name == "news_search":
        return _news_search(arguments, context, env)
    if name == 'list_materials':
        return _list_materials(arguments, context)
    if name == "generate_news":
        return _retain(_generate_news(arguments, context, env), context, arguments["column"])
    if name == "generate_digest":
        return _retain(_generate_digest(arguments, context, env, dispatcher), context, arguments["column"])
    if name == "list_drafts":
        from .dialogue_batch import draft_inventory
        return draft_inventory(context.get("delivery_post_ids", context.get("owned_post_ids", [])), _now(context).date().isoformat(),
                               include_history=arguments.get("include_history", False))
    post = _owned_post(arguments, context)
    if name == "inspect_draft":
        from .dialogue_batch import post_batch_date
        from src.publish.draft_delivery import content_revision_fingerprint
        date = post_batch_date(post)
        return {"post_id": post.id, "post": post.model_dump(mode="json"), "batch_date": date,
                "belongs_to_current_batch": date == _now(context).date().isoformat(),
                "revision_fingerprint": content_revision_fingerprint(post)}
    if name == "review_draft":
        return _review(post, context)
    if name == "create_image":
        return _create_image(post)
    if name == 'revise_draft':
        return _revise_draft(post, arguments, context, dispatcher)
    if name == 'reconcile_draft':
        return _reconcile_draft(post, context, dispatcher)
    return _save_draft(post, context, dispatcher)


def execute(name, args, env, context) -> dict:
    env = {**os.environ, **env}
    directory = _private_directory(context["directory"])
    output = _ProgressOutput(env)
    side_effect_state = "not_started"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if name not in TOOL_CATALOG:
            raise CapabilityError("CAPABILITY_UNKNOWN", "Tool is not registered", resource_id=name)
        try:
            valid_json = isinstance(args, dict) and len(json.dumps(args, allow_nan=False)) <= 24000
        except (TypeError, ValueError):
            valid_json = False
        if not valid_json:
            raise CapabilityError("TOOL_ARGUMENTS_INVALID", "Arguments must be a bounded JSON object")
        validator = Draft202012Validator(TOOL_CATALOG[name]["parameters"])
        if not validator.is_valid(args):
            raise CapabilityError("TOOL_ARGUMENTS_INVALID", "Arguments do not match this tool's strict schema")
        _progress(env, type="tool", name=name, status="started", action_id=context["action_id"])
        with _environment(env) as root, redirect_stdout(output):
            store = CapabilityStore(namespace=context["namespace"])
            _check_execution(context, store)
            manager = _manager(root, store)
            rows = {row["id"]: row for row in manager.all_tools()}
            for row in rows.values():
                if row.get("revoked_at") or row.get("connection", {}).get("revoked_at"):
                    row["enabled"] = False
            identity = resource_id(name, args)
            dispatcher = _ActionDispatcher(store, {"run_id": context["action_id"], "tools": rows}, context, manager, name)
            if name in {"generate_news", "generate_digest", "create_image", "revise_draft"}:
                from src.model_platforms.integration import freeze_run_environment
                os.environ.update(freeze_run_environment(dict(os.environ), roles=("writer",)))
                os.environ.update(LLM_RATE_LIMIT_MAX_RETRIES="0", LLM_TRANSIENT_RETRY_MAX="0",
                                  DAILY_NEWS_CANDIDATE_RETRY_LIMIT="0", ALLOW_PAID_LLM_FALLBACK="0",
                                  OPENCODEX_IMAGE_FALLBACK="none")
            invoke_returned = False
            before_post_bytes = None
            before_post_names: set[str] | None = None
            if name in {"create_image", "revise_draft"} and args.get("post_id"):
                target_file = Path("data/posts") / str(args["post_id"]) / "post.json"
                before_post_bytes = target_file.read_bytes() if target_file.is_file() else None
            elif name in {"generate_news", "generate_digest"}:
                posts_dir = Path("data/posts")
                before_post_names = {p.name for p in posts_dir.iterdir()} if posts_dir.is_dir() else set()
            def callback():
                nonlocal side_effect_state, invoke_returned
                side_effect_state = "read_only" if TOOL_CATALOG[name]["risk"] in {"readonly", "platform_read"} else "unknown"
                try:
                    out = _invoke(name, args, env, context, manager, dispatcher)
                    invoke_returned = True
                    return out
                except BaseException:
                    if name in {"create_image", "revise_draft"} and args.get("post_id"):
                        target_file = Path("data/posts") / str(args["post_id"]) / "post.json"
                        after_bytes = target_file.read_bytes() if target_file.is_file() else None
                        if after_bytes == before_post_bytes:
                            side_effect_state = "not_started"
                    elif name in {"generate_news", "generate_digest"} and before_post_names is not None:
                        posts_dir = Path("data/posts")
                        after_names = {p.name for p in posts_dir.iterdir()} if posts_dir.is_dir() else set()
                        if after_names == before_post_names:
                            side_effect_state = "not_started"
                    raise
                finally:
                    if name == "save_draft":
                        side_effect_state = _save_side_effect_state(args, context)
            with dispatcher.bound():
                if identity:
                    row = rows.get(identity)
                    if row is None:
                        raise CapabilityError("CAPABILITY_UNKNOWN", "Capability is not registered", resource_id=identity)
                    stage = "preparation" if name == "mcp_call" else row["stages"][0]
                    payload = dispatcher.call(identity, callback, stage=stage, arguments=args)
                else:
                    payload = callback()
        result = {"ok": True, "status": "succeeded", **payload}
        if name != "save_draft" and payload.get("platform_receipt_confirmed") is True:
            side_effect_state = "write_confirmed"
        if name in {"generate_news", "generate_digest", "create_image", "revise_draft"}:
            result['platform_write_attempted'] = False
            if result.get('ok') is True and result.get('status') == 'succeeded':
                side_effect_state = 'local_confirmed'
    except (Exception, _ActionStopped) as exc:
        import traceback
        diagnostic_path = None
        try:
            diagnostic = _redact(traceback.format_exc(), env)
            (directory / 'error.log').write_text(diagnostic, encoding='utf-8')
            diagnostic_path = str(directory / 'error.log')
        except Exception:
            pass
        domain_error = re.match(r"^([A-Z][A-Z0-9_]{3,}):\s*(.+)", str(exc), re.S)
        code = getattr(exc, "code", None) or (domain_error.group(1) if domain_error else "TOOL_EXECUTION_FAILED")
        from psycopg import Error as PostgresError
        if isinstance(exc, PostgresError):
            code = "POSTGRES_UNAVAILABLE"
        policy_error = _image_policy_error(exc) if name == "create_image" else None
        if policy_error:
            code = "IMAGE_POLICY_REJECTED"
        elif name == "create_image" and code == "TOOL_EXECUTION_FAILED":
            # The required-image wrapper preserves the typed provider error as its cause.
            from src.images.ccswitch_images import CCSwitchImageError
            if isinstance(exc.__cause__, CCSwitchImageError):
                code = exc.__cause__.code
        transient_codes = {"MODEL_TIMEOUT", "MODEL_QUEUE_TIMEOUT", "CONNECTION_FAILED",
                           "RATE_LIMITED", "POSTGRES_UNAVAILABLE", "RESOURCE_MEMORY_WAIT_TIMEOUT"}
        is_transient = (not policy_error and code not in {"IMAGE_POLICY_REJECTED", "OUTPUT_REFUSED"}
                        and (bool(getattr(exc, "retryable", False)) or code in transient_codes))
        missing = (not is_transient) and (
            code.startswith(("CAPABILITY_", "SKILL_", "MCP_", "CREDENTIAL_", "BILLING_",
                             "PROFILE_", "KNOWLEDGE_", "SNAPSHOT_", "CCSWITCH_AUTH_"))
            or code in {"MODEL_NOT_CONFIGURED", "ADAPTER_UNSUPPORTED", "REQUEST_BUDGET_EXHAUSTED",
                        "GLOBAL_MAP_DISABLED", "WM_NOT_READY",
                        "WOOL_PERSONA_NOT_CONFIGURED", "WOOL_IMAGE_RESOURCE_MISSING"}
        )
        if name == "save_draft" and "UNCERTAIN" in code:
            side_effect_state = "unknown"
        uncertain = "UNCERTAIN" in code or name == "save_draft" and side_effect_state == "unknown"
        error = exc.error if isinstance(exc, _ActionStopped) else exc.public() if isinstance(exc, (CapabilityError, PlatformError)) else {
            "code": code, "message": domain_error.group(2)[:2000] if domain_error else
            str(exc)[:2000] or type(exc).__name__, "exception_type": type(exc).__name__}
        if policy_error:
            error = {**error, **policy_error, "code": code}
        retryable = bool(is_transient and not uncertain and side_effect_state in {"not_started", "read_only"})
        result = {"ok": False, "status": "uncertain" if uncertain else "missing_capability" if missing else "failed",
                  "error": error, "error_code": code, "retryable": retryable}
        if diagnostic_path:
            result["diagnostic"] = diagnostic_path
        if missing:
            result["missing_capability"] = error
    result = _persist_result(result, name, context, env, directory, side_effect_state)
    try:
        output.flush()
        _progress(env, type="tool", name=name, status=result["status"], action_id=context["action_id"])
    except (OSError, ValueError):
        pass
    return result


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m backend.dialogue_tool_worker <request.json>")
    request_path = Path(sys.argv[1]).resolve()
    request = json.loads(request_path.read_text(encoding="utf-8"))
    if _private_directory(request["context"]["directory"]) != request_path.parent:
        raise SystemExit("Request must reside in the host action directory")
    execute(request["name"], request["arguments"], request.get("env", {}), request["context"])


if __name__ == "__main__":
    main()
