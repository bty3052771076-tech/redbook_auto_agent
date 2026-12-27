"""Separate a daily batch from the conversation's retained history."""

from datetime import datetime, timedelta, timezone
import re
import unicodedata

from src.ai_digest.generate import ai_digest_is_unqualified_fallback
from src.news.daily_news import NewsItem, _cjk_story_event_signature, _same_cjk_story_event
from src.news.history import normalize_news_url_key, same_numeric_headline_claim
from src.publish.draft_delivery import has_current_draft_receipt, content_revision_fingerprint
from src.storage.files import load_post
from src.storage.models import PostStatus
from src.workflow.content_evidence import news_source_beijing_date


BEIJING = timezone(timedelta(hours=8))
DAILY_COLUMNS = {"daily_news": "每日新闻", "ai_digest": "每日AI资讯",
                 "daily_news_v2": "每日新闻v2", "ai_digest_v2": "每日AI讯息v2",
                 "daily_wow": "每日我去", "ai_wool": "AI鸡蛋", "global_map": "全球事件关注图"}

_EDITION = re.compile(r'(每日新闻|(?:每日\s*)?AI\s*(?:资讯|讯息|信息))\s*(?:v\s*2(?!\d)|\(\s*v\s*2\s*\))', re.I)

_TOPIC_SYNONYMS = {
    "女性权益": ("女性权益", "女性", "妇女", "女童", "女权", "性别平等", "职场性别", "反家暴", "妇联"),
    "妇女权益": ("妇女权益", "女性权益", "女性", "妇女", "女童", "性别平等"),
}
_IGNORED_REQUIREMENT_WORDS = {
    "每日新闻", "每日ai资讯", "每日ai讯息", "ai资讯", "ai讯息", "每日我去",
    "ai鸡蛋", "ai福利", "ai羊毛", "全球事件关注图", "全球新闻热力图",
    "草稿箱", "小红书", "本地", "图片评分", "账号数据", "今天", "今日",
}


def is_quality_only_topic(phrase: str) -> bool:
    """Quality checks are not literal subject keywords that must appear in a post."""
    atom = (r"(?:日期(?:明确|可核验)?|内容(?:完整|真实|准确)|(?:来源|信源)(?:可靠|可核验)|"
            r"原文依据|真实|新鲜|互?不重复|可核验|完整)")
    return bool(re.fullmatch(atom + r"(?:(?:且|和|与|及|、|并且)?" + atom + r")*", phrase.strip()))


def _clean_topic_phrase(raw: str) -> str:
    """清理从用户原话中提取的必选主题短语，排除栏目名或泛化动作词。"""
    phrase = re.sub(r"^(?:一条|一篇|1条|1篇|关于|有关|涉及|针对)\s*", "", raw.strip())
    phrase = re.sub(r"(?:相关|方面|方向|主题|题材|领域)?(?:的)?(?:每日新闻|新闻|资讯|讯息|动态|事件|报道|内容|文章|稿件)$", "", phrase).strip()
    phrase = phrase.strip("“”\"'《》【】()（） ")
    if len(phrase) < 2 or len(phrase) > 20:
        return ""
    if phrase.lower() in _IGNORED_REQUIREMENT_WORDS:
        return ""
    if is_quality_only_topic(phrase):
        return ""
    if any(word in phrase for word in ("草稿", "上传", "保存", "评分", "门槛", "刷新", "同步", "不要", "不用", "无需")):
        return ""
    return phrase


def explicit_requirements(text: str) -> list[dict]:
    """提取用户在指令中明确要求必须包含的主题条件（不恢复旧式固定硬配额）。"""
    normalized = unicodedata.normalize("NFKC", text or "").strip()
    if not normalized:
        return []
    patterns = (
        r"(?:必须|务必|需要|需|要|记得|请)?(?:包含|涵盖|包括|加入|加上|写一条|(?<![具富含所现持拥带附])有)\s*(?:一条|一篇|1条|1篇)?\s*([^，,。！？；;\n]{2,24}?)(?:的)?(?:新闻|资讯|讯息|动态|事件|报道)",
        r"其中(?:要有|需有|必须有|至少有一[条篇]|包含)\s*([^，,。！？；;\n]{2,24})",
    )
    found: list[dict] = []
    seen: set[str] = set()
    for pattern in patterns:
        for match in re.finditer(pattern, normalized, re.I):
            prefix = re.split(r"[,，。！？；;\n]", normalized[:match.start()])[-1]
            if re.search(r"(?:不要|不用|无需|不必|不需要|别)\s*$", prefix):
                continue
            if (re.search(r"优先|偏好|偏向|倾向|尽量|最好|建议", prefix)
                    and not re.search(r"必须|务必|至少|需要", match.group() + prefix)):
                continue
            topic = _clean_topic_phrase(match.group(1))
            if not topic or topic.lower() in seen:
                continue
            seen.add(topic.lower())
            keywords = list(_TOPIC_SYNONYMS.get(topic, (topic,)))
            if topic not in keywords:
                keywords.insert(0, topic)
            found.append({"kind": "topic", "topic": topic, "keywords": keywords})
    return found


def _title_core_tokens(text: str) -> set[str]:
    """提取标题核心词块（2字中文滑窗 + 英文数字实体），用于补充事件词表未覆盖的同事件判重。"""
    cleaned = re.sub(r"[\s\W_]+", " ", (text or "").lower()).strip()
    tokens: set[str] = set()
    for word in re.findall(r"[a-z0-9]{2,}", cleaned):
        tokens.add(word)
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", text or ""):
        if len(chunk) <= 3:
            tokens.add(chunk)
        else:
            for idx in range(len(chunk) - 1):
                tokens.add(chunk[idx:idx + 2])
    return tokens


def same_news_story_items(item_a: NewsItem, item_b: NewsItem) -> bool:
    """综合标准化 URL、CJK 事件签名与核心词高度重合判断两条新闻是否属于同一业务事件。"""
    url_a = normalize_news_url_key(item_a.url)
    url_b = normalize_news_url_key(item_b.url)
    if url_a and url_b and url_a == url_b:
        return True
    if same_numeric_headline_claim(item_a.title, item_b.title):
        day = news_source_beijing_date(item_a.seendate)
        if day is not None and day == news_source_beijing_date(item_b.seendate):
            return True
    sig_a = _cjk_story_event_signature(item_a)
    sig_b = _cjk_story_event_signature(item_b)
    if _same_cjk_story_event(sig_a, sig_b):
        return True
    title_a = re.sub(r"\s+", "", (item_a.title or "").lower())
    title_b = re.sub(r"\s+", "", (item_b.title or "").lower())
    if title_a and title_b and (title_a == title_b or (len(title_a) >= 10 and (title_a in title_b or title_b in title_a))):
        return True
    tokens_a = _title_core_tokens(item_a.title)
    tokens_b = _title_core_tokens(item_b.title)
    if len(tokens_a) >= 4 and len(tokens_b) >= 4:
        overlap = len(tokens_a & tokens_b) / max(1, min(len(tokens_a), len(tokens_b)))
        if overlap >= 0.75:
            return True
        # Different outlets can lead with different people in the same incident.
        def subjects(tokens):
            return {word.removesuffix("s") for word in tokens if len(word) >= 5 and word.isascii() and word.isalpha()}

        if len(subjects(tokens_a) & subjects(tokens_b)) >= 2:
            a, b = (news_source_beijing_date(item.seendate) for item in (item_a, item_b))
            if a and b and abs((a - b).days) <= 1:
                names = [set(re.findall(r"\b[A-Z][a-z]{2,} [A-Z][a-z]{2,}\b", (item.content or "")[:6000]))
                         for item in (item_a, item_b)]
                return len(names[0] & names[1]) >= 4
    return False


def is_managed(text):
    return bool(re.match(r'^(?:请\s*)?完全托管\s*[：:]', text.strip()))


def request_permissions(text):
    text = unicodedata.normalize("NFKC", text).strip()
    # Only original user commands may authorize side effects, never tool output.
    managed = is_managed(text)
    text = re.sub(r"^(?:请\s*)?完全托管\s*:\s*", "", text)
    text = re.sub(r"^((?:请)?(?:生成|制作|写))北京时间\s*(?:今[日天]|\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日)"
                  r"\s*的?\s*(?=[1-9一二两三四五六七八九十]\d?\s*[条篇])", r"\1", text)
    command = bool(re.search(r"(?:生成|制作|写)(?:今天|今日|的|\s|[0-9一二两三四五六七八九十])+", text)
                   or re.search(r"(?:生成|制作|写)(?:一份|一版)?(?:" + _EDITION.pattern + ")", text, re.I))
    command &= not bool(re.match(r"(?:请)?(?:查看|查询|解释|为什么|如何|怎么|不要|不用|无需|不必|别)", text))
    before_command = re.split(r'生成|制作|写', text, maxsplit=1)[0]
    command &= not bool(re.search(r'如何|怎么|怎样|是否|能否|请问|我想知道|告诉我|教我', before_command))
    local = bool(re.search(r"(?:只|仅)[^，,。；;\n]{0,8}本地|(?:不要|不用|无需|不必|不需要|别|不)\s*(?:保存|存入|存到|上传|提交)", text))
    upload = bool(re.search(r'(?:上传|保存|存入|存到).{0,15}(?:草稿|小红书)', text))
    upload &= not bool(re.search(r'如何|怎么|怎样|是否|能否|请问|不要|不用|无需|不必|不需要|别', text))
    sync_request = r"(?:同步|刷新)[^,，。！？；;\n]{0,12}(?:账号|帖子|数据|偏好)"
    sync_denied = bool(re.search(rf"(?:不(?:要|用|必|需要|再)?|无需|禁止|别|跳过)\s*(?:先|再|进行)?\s*{sync_request}", text))
    # Only the user's specific account-preference instruction allows one bounded read.
    preference_read = (managed and re.search(r"(?:^|[,。;:：\n])\s*(?:请)?(?:根据|参考|依据|结合)账号(?:的)?(?:读者|用户|粉丝)偏好", text)
                       and not re.search(r"已有|只用本地|仅用本地|不(?:要)?(?:同步|刷新|访问|读取)(?!额度)|禁止同步|无需同步", text))
    return {"generate": command, "save": (command or upload) and not local, "save_denied": local,
            "sync": command and not sync_denied and bool(re.search(sync_request, text) or preference_read),
            "sync_denied": sync_denied}


def batch_date(timestamp=None):
    when = datetime.fromtimestamp(timestamp, BEIJING) if timestamp is not None else datetime.now(BEIJING)
    return when.date().isoformat()


def post_batch_date(post):
    saved = (post.platform.get("dialogue") or {}).get("batch_date")
    if isinstance(saved, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", saved):
        return saved
    try:
        created = datetime.fromisoformat(post.created_at.replace("Z", "+00:00"))
        return (created if created.tzinfo else created.replace(tzinfo=timezone.utc)).astimezone(BEIJING).date().isoformat()
    except (TypeError, ValueError):
        return None


def daily_request(text):
    # Verify explicit counts only; the model still interprets and plans the rest.
    text = unicodedata.normalize("NFKC", text).strip()
    permissions = request_permissions(text)
    if not permissions['generate']:
        return {}
    targets = {}
    for match in _EDITION.finditer(text):
        prefix = re.split(r"[,，。！？；;\n]", text[:match.start()])[-1]
        if not re.search(r"(?:不要|不用|无需|不必|不需要|别|跳过|不)\s*(?:生成|制作|写)?\s*(?:\d+|一)?[篇份条版]?\s*$", prefix):
            targets["daily_news_v2" if match[1] == "每日新闻" else "ai_digest_v2"] = 1
    text = _EDITION.sub("合集", text)
    for matched in re.finditer(r"(?<!\d)([1-9]\d?|[一二两三四五六七八九十])\s*[条篇]\s*"
                               r"(?:(?:今天|今日)(?:的)?\s*)?(每日新闻|(?:每日\s*)?AI\s*(?:资讯|讯息|信息)|每日我去|(?:每日)?AI(?:鸡蛋|福利|羊毛)|(?:每日)?(?:全球事件关注图|全球新闻热力图))", text, re.I):
        prefix = re.split(r"[,，。！？；;\n]", text[:matched.start()])[-1]
        if re.search(r"(?:不要|不用|无需|不必|不需要|别|跳过|不)\s*(?:生成|制作|写)?\s*$", prefix):
            continue
        count, name = matched.groups()
        count = int(count) if count.isdecimal() else "一二三四五六七八九十".index(count.replace("两", "二")) + 1
        name = re.sub(r'\s', '', name).lower()
        column = ('daily_news' if name == '每日新闻' else 'daily_wow' if name == '每日我去' else
                  'global_map' if '全球' in name else 'ai_wool' if any(s in name for s in ('鸡蛋', '羊毛', '福利')) else 'ai_digest')
        targets[column] = count
    save = permissions['save']
    return {"targets": targets, "save": save} if targets else {}


def _latest_review_failure(post_id: str, revision: str, actions: list[dict] | None) -> list[str]:
    """查找动作账本中针对该草稿当前版本的未通过审查或保存前审查失败记录。"""
    if not actions:
        return []
    for action in actions:
        args = action.get("arguments") or {}
        result = action.get("result") or {}
        if args.get("post_id") != post_id and result.get("post_id") != post_id:
            continue
        tool = action.get("tool")
        act_rev = result.get("revision_fingerprint")
        if act_rev and act_rev != revision:
            continue
        if (tool == "revise_draft" and action.get("status") == "succeeded"
                and act_rev == revision and isinstance(result.get("review"), dict)):
            review = result["review"]
            if review.get("passed") is True:
                return []
            if review.get("passed") is False:
                return [str(err) for err in (review.get("errors") or ["修订后审查未通过"])
                        if err not in (review.get("readiness_errors") or [])][:3]
        if tool == "review_draft" and action.get("status") == "succeeded":
            if result.get("passed") is True:
                return []
            if result.get("passed") is False:
                # Missing assets need image generation, not a rewrite of valid text.
                return [str(err) for err in (result.get("errors") or ["审查未通过"])
                        if err not in (result.get("readiness_errors") or [])][:3]
        if tool == "save_draft":
            if result.get("platform_receipt_confirmed") is True:
                return []
            code = action.get("error_code") or result.get("error_code")
            if action.get("status") == "failed" and code == "DRAFT_REVIEW_FAILED":
                review = result.get("review")
                if isinstance(review, dict) and review.get("errors"):
                    return [str(err) for err in review["errors"]
                            if err not in (review.get("readiness_errors") or [])][:3]
                err = result.get("error")
                msg = err.get("message") if isinstance(err, dict) else str(err or "保存前审查未通过")
                return [str(msg)[:240]]
    return []


def _post_topic_blob(post) -> str:
    """汇总草稿标题、正文、话题与原始信源摘要，用于核验用户明确指定的主题要求。"""
    parts = [post.title or "", post.body or "", " ".join(post.topics or [])]
    news = post.platform.get("news") if isinstance(post.platform, dict) else None
    if isinstance(news, dict):
        picked = news.get("picked")
        if isinstance(picked, dict):
            parts.extend([str(picked.get("title") or ""), str(picked.get("description") or "")[:300]])
    digest = post.platform.get("ai_digest") if isinstance(post.platform, dict) else None
    if isinstance(digest, dict):
        for item in (digest.get("items") or [])[:15]:
            if isinstance(item, dict):
                parts.extend([str(item.get("title") or ""), str(item.get("summary") or "")[:200]])
    return "\n".join(p for p in parts if p).lower()


def additive_request(text):
    """解析“再加/另外/追加/新增 N 条栏目”式的补充数量；不授予生成或保存权限。"""
    text = unicodedata.normalize("NFKC", text or "").strip()
    if not re.search(r"再(?:加|生成|写|来|补)?|新增|追加|另外(?:再)?|多(?:写|加|来)", text):
        return {}
    targets = {}
    if _EDITION.search(text):
        return {"targets": daily_request("生成今日" + text).get("targets", {})}
    for matched in re.finditer(r"(?<!\d)([1-9]\d?|[一二两三四五六七八九十])\s*[条篇]\s*(?:(?:今天|今日)(?:的)?\s*)?"
                               r"(每日新闻|(?:每日\s*)?AI\s*(?:资讯|讯息|信息)|每日我去|(?:每日)?AI(?:鸡蛋|福利|羊毛))", text, re.I):
        prefix = re.split(r"[,，。！？；;\n]", text[:matched.start()])[-1]
        if re.search(r"(?:不要|不用|无需|不必|不需要|别|跳过)\s*$", prefix):
            continue
        count, name = matched.groups()
        count = int(count) if count.isdecimal() else "一二三四五六七八九十".index(count.replace("两", "二")) + 1
        name = re.sub(r"\s", "", name).lower()
        column = ("daily_news" if name == "每日新闻" else "daily_wow" if name == "每日我去" else
                  "ai_wool" if any(s in name for s in ("鸡蛋", "羊毛", "福利")) else "ai_digest")
        targets[column] = count
    return {"targets": targets} if targets else {}


def draft_inventory(post_ids, day, *, base=None, include_history=False, actions=None):
    current, history = [], []
    historical_count = 0
    seen_news: list[tuple[str, str, str, NewsItem | None]] = []
    for identity in post_ids:
        try:
            post = load_post(identity, base=base) if base is not None else load_post(identity)
        except FileNotFoundError:
            continue
        date = post_batch_date(post)
        if date != day:
            historical_count += 1
            if not include_history:
                continue
        receipt = has_current_draft_receipt(post, platform="xhs")
        column = ((post.platform.get("dialogue") or {}).get("column")
                  or (post.platform.get("edition_v2") or {}).get("column"))
        if not column:
            if "news" in post.platform:
                column = (post.platform["news"] or {}).get("column") or "daily_news"
            elif "ai_digest" in post.platform:
                column = "ai_digest"
            elif "daily_wool" in post.platform:
                column = "ai_wool"
            elif "global_map" in post.platform:
                column = "global_map"
        revision = content_revision_fingerprint(post)
        digest_meta = post.platform.get("ai_digest") if isinstance(post.platform, dict) else None
        fallback_unqualified = ai_digest_is_unqualified_fallback(digest_meta)
        news_meta = (post.platform.get("news") or {}) if isinstance(post.platform, dict) else {}
        picked = news_meta.get("picked") if isinstance(news_meta, dict) else None
        material_id = str(news_meta.get("material_id") or "") if isinstance(news_meta, dict) else ""
        raw_url = str((picked or {}).get("url") or news_meta.get("source_url") or "") if isinstance(news_meta, dict) else ""
        url_key = normalize_news_url_key(raw_url)
        news_item = None
        if isinstance(picked, dict) and (picked.get("title") or raw_url):
            news_item = NewsItem(**{
                "title": str(picked.get("title") or post.title or ""),
                "url": raw_url,
                **{k: v for k, v in picked.items() if k in NewsItem.__dataclass_fields__ and k not in {"title", "url"}},
            })
        duplicate_of = None
        if date == day and column in {"daily_news", "daily_wow"}:
            for prev_id, prev_mat, prev_url, prev_item in seen_news:
                if (material_id and prev_mat and material_id == prev_mat) or (url_key and prev_url and url_key == prev_url):
                    duplicate_of = prev_id
                    break
                if news_item is not None and prev_item is not None and same_news_story_items(news_item, prev_item):
                    duplicate_of = prev_id
                    break
            if duplicate_of is None:
                seen_news.append((post.id, material_id, url_key, news_item))
        review_errors = _latest_review_failure(post.id, revision, actions) if date == day else []
        quality_failed = bool(fallback_unqualified or duplicate_of or review_errors)
        row = {"post_id": post.id, "title": post.title, "status": str(post.status),
               "image_count": len(post.assets), "batch_date": date, "column": column,
               "revision_fingerprint": revision,
               "material_id": material_id, "source_url": raw_url,
               "fallback_unqualified": fallback_unqualified,
               "is_duplicate": bool(duplicate_of),
               "duplicate_of": duplicate_of,
               "quality_failed": quality_failed,
               "quality_errors": review_errors,
               "topic_blob": _post_topic_blob(post),
               "has_remote_version": bool(post.platform.get('xhs_draft') or post.uploaded or post.status == PostStatus.published),
               "local_ready": bool(post.title.strip() and post.body.strip() and post.assets) and not quality_failed,
               "current_draft_receipt": receipt,
               "saved_platform_draft": receipt and post.status == PostStatus.saved_draft and not quality_failed}
        (current if date == day else history).append(row)
    return {"batch_date": day, "drafts": current, "count": len(current), "historical_count": historical_count,
            **({"historical_drafts": history} if include_history else {})}


def verify_daily_delivery(delivery, inventory, *, requirements=None):
    lines, complete = [], True
    empty_confirmed = set(inventory.get("empty_confirmed_columns") or ())
    for column, target in delivery["targets"].items():
        posts = [row for row in inventory["drafts"] if row["column"] == column]
        duplicates = sum(bool(row.get("is_duplicate")) for row in posts)
        unqualified = sum(bool(row.get("fallback_unqualified") or row.get("quality_failed")) for row in posts)
        saved = sum(bool(row["saved_platform_draft"]) for row in posts)
        ready = sum(bool(row.get('local_ready', False)) for row in posts)
        if column == "ai_wool" and not posts and "ai_wool" in empty_confirmed:
            lines.append(f"{DAILY_COLUMNS[column]}：当日经核验无可领取条目（0 条，已确认空结果）")
            continue
        complete &= (saved if delivery['save'] else ready) >= target
        line = f"{DAILY_COLUMNS[column]}：本地 {len(posts)}/{target} 条"
        if delivery["save"]:
            line += f"，平台草稿回执 {saved}/{target} 条"
        else:
            line += f"，图文就绪 {ready}/{target} 条"
        notes = []
        if duplicates:
            notes.append(f"重复事件 {duplicates} 条不计入")
        if unqualified:
            notes.append(f"待修复/兜底未达标 {unqualified} 条")
        if notes:
            line += f"（{'，'.join(notes)}）"
        lines.append(line)
    active_reqs = requirements if requirements is not None else (delivery.get("requirements") or [])
    qualified_blobs = [
        str(row.get("topic_blob") or row.get("title") or "").lower()
        for row in inventory["drafts"]
        if not row.get("is_duplicate") and not row.get("fallback_unqualified")
        and (row.get("saved_platform_draft") if delivery.get("save") else row.get("local_ready"))
    ]
    missing_topics = []
    for req in active_reqs:
        if req.get("kind") != "topic":
            continue
        if is_quality_only_topic(str(req.get("topic") or "")):
            continue
        keywords = [str(k).lower() for k in (req.get("keywords") or [req.get("topic", "")]) if k]
        if keywords and not any(any(kw in blob for kw in keywords) for blob in qualified_blobs):
            missing_topics.append(str(req.get("topic") or keywords[0]))
    if missing_topics:
        complete = False
        lines.append("未满足明确主题要求：" + "、".join(missing_topics))
    return complete, f'{inventory["batch_date"]} 批次验收：' + "；".join(lines) + "。历史稿件不计入。"
