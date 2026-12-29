"""Public, date-scoped sources for the two illustrated editions."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from io import BytesIO
import json
import re
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

import httpx
from bs4 import BeautifulSoup
from PIL import Image

from .dialogue_batch import BEIJING

BRANDS = {
    'Gemini': ('gemini-color', r'Gemini|Google(?: AI)?|谷歌'),
    'Grok': ('grok', r'Grok|\bxAI\b|x\.ai'),
    'ChatGPT': ('openai', r'ChatGPT|OpenAI|\bGPT\b'),
    'Claude': ('claude-color', r'Claude|Anthropic'),
}


def fetch(url, *, limit=4_000_000):
    if urlsplit(url).netloc in {'openai.com', 'blog.google', 'www.anthropic.com', 'www.kimi.ai'}:
        try:
            return _download(url, limit, 6)
        except (httpx.ConnectError, httpx.TimeoutException, httpx.ReadError, httpx.RemoteProtocolError):
            return _download(url, limit, 6)
    timeout = 4 if url.startswith(('https://www.theguardian.com/', 'https://www.france24.com/')) else 14
    if url.startswith(('https://huggingface.co/', 'https://arxiv.org/html/')):
        timeout = 8
    return _download(url, limit, timeout)


def _download(url, limit, timeout):
    with httpx.stream('GET', url, timeout=timeout, headers={'User-Agent': 'RedbookEditorial/2.0 (public sources)'}) as resp:
        resp.raise_for_status()
        data = bytearray()
        for part in resp.iter_bytes():
            data.extend(part)
            if len(data) > limit:
                raise ValueError('SOURCE_SIZE_LIMIT')
        return bytes(data)


def soup(url):
    return BeautifulSoup(fetch(url).decode('utf-8', 'replace'), 'html.parser')


def _reset_receipt(doc, day):
    date = f'{day.month}月{day.day}日'
    for article in doc.select('aside article'):
        labels = [tag.get_text(' ', strip=True) for tag in article.find_all('span', recursive=False)]
        title = article.h4.get_text(' ', strip=True) if article.h4 else ''
        if '已确认重置' not in labels or title not in {'Codex 自动重置', 'Codex 额度重置'}:
            continue
        # The quoted posts can contain forecasts and dates of other events.
        details = ' '.join(p.get_text(' ', strip=True) for p in article.find_all('p', recursive=False))
        if not re.search(r'到账日期\s*' + date, details):
            continue
        scope = re.search(r'官方确认\s*(Pro|Plus|Team|Business)\s*批次', details, re.I)
        clock = re.search(r'实测到账\s*([01]\d:[0-5]\d|2[0-3]:[0-5]\d)(?![\d:–—~-])', details)
        audience = f'{scope[1]} 批次' if scope else '部分账户'
        text = f'{date} Codex {audience}已重置'
        if clock:
            text += f'（AIHOT 实测 {clock[1]}）'
        else:
            text += '（据 AIHOT）'
        return dict(text=text, provider='Codex', benefit=text, title=title,
                    url=f'https://aihot.news/codex-reset/history/{day}', published_at=day.isoformat(),
                    source='AIHOT', status='confirmed', evidence=details)


def _codex_reset(now):
    """Use the calendar for discovery only; verify the matching dated receipt."""
    url = 'https://aihot.news/codex-reset'
    today = now.astimezone(BEIJING).date()
    failed = dict(status='unavailable', text='Codex 重置暂未核实', source='AIHOT', url=url)
    try:
        doc = soup(url)
    except (httpx.HTTPError, ValueError):
        try:
            doc = soup(f'{url}/history/{today}')
        except (httpx.HTTPError, ValueError):
            return failed
    calendar = {a['data-day']: a for a in doc.select('[data-day]')}
    for offset in range(3 if calendar else 2):
        day = today - timedelta(days=offset)
        if calendar:
            link = calendar.get(day.isoformat())
            if not link:
                if not offset:
                    return failed
                continue
            label = link.get('aria-label', '')
            if not label.startswith(day.isoformat()):
                return failed
            if '已确认重置' not in label:
                if '重置预告' in label and not offset:
                    return dict(status='pending', text='Codex 重置预告，到账待核实', source='AIHOT', url=url)
                continue
            receipt = _reset_receipt(doc, day)
            if not receipt:
                try:
                    detail = soup(f'{url}/history/{day}')
                except (httpx.HTTPError, ValueError):
                    return failed
                if detail.find('a', href=f'/codex-reset/history/{day}'):
                    receipt = _reset_receipt(detail, day)
            return receipt or failed
        # Previous AIHOT layout.
        date = f'{day.month}月{day.day}日'
        heading = doc.find('h2', string=f'上一次额度重置：{date}到账')
        if not heading or not doc.find('a', href=f'/codex-reset/history/{day}'):
            continue
        scope = heading.find_next_sibling('p')
        if not scope or '已核实部分账户到账' not in heading.parent.get_text(strip=True):
            continue
        match = re.match(r'适用范围：\s*部分\s*(Pro|Plus|Team|Business)\s*账户已(?:陆续)?到账',
                         scope.get_text(' ', strip=True), re.I)
        if match:
            text = f'{date}部分 {match[1]} 账户 Codex 额度已重置（据 AIHOT）'
            return dict(text=text, provider='Codex', benefit=text, title=heading.get_text(strip=True),
                        url=f'{url}/history/{day}', published_at=day.isoformat(), source='AIHOT', status='confirmed')
    if not calendar and not doc.find('h2', string=re.compile('上一次额度重置')):
        return failed
    return None


def offers(now, release_pool=None):
    from src.wool.collect import collect_daily_wool_offers

    found, meta = collect_daily_wool_offers(now=now, max_age_days=2, prompt_hint='', performance_mode='speed')
    if release_pool is not None:
        release_pool.extend(meta.get('source_meta', {}).get('_fresh_items', ()))
    brands = {name: dict(name=name, icon=icon, text='无') for name, (icon, _) in BRANDS.items()}
    other, seen = [], set()
    for entry in sorted(found, key=lambda o: o.published_at, reverse=True):
        if entry.source_type != 'official' or not entry.url.startswith('https://') or entry.url in seen:
            continue
        try:
            dt = datetime.fromisoformat(entry.published_at.replace('Z', '+00:00'))
            dt = dt if dt.tzinfo else dt.replace(tzinfo=BEIJING)
        except ValueError:
            continue
        if not now - timedelta(days=2) <= dt <= now:
            continue
        benefit = ' '.join(entry.benefit.split())
        if (not re.search(r'免费(?!版|用户)|赠送|赠金|赠额|限免|\bfree (?:trial|access|credits|tokens|for|until)|complimentary', benefit, re.I)
                or re.search(r'取消免费|停止免费|不再免费|已过期|已结束|常规额度|每.{0,6}(?:重置|刷新)|no longer free|free trial ended', entry.title + benefit, re.I)):
            continue
        seen.add(entry.url)
        provider = entry.provider or entry.source_name
        label = next((name for name, (_, pattern) in BRANDS.items()
                      if re.search(pattern, provider or entry.title, re.I)), None)
        item = dict(provider=provider, benefit=benefit, title=entry.title, url=entry.url, published_at=entry.published_at)
        if label:
            if brands[label]['text'] == '无':
                brands[label].update(item, text=benefit if len(benefit) <= 43 else entry.title)
        elif len(other) < 3:
            other.append(item)
    return list(brands.values()), other, bool(found or meta.get('candidate_updates'))


def _vendor_rank(item):
    vendor = item['vendor']
    if re.search(r'OpenAI|Anthropic|Google|DeepMind|Meta\b|Microsoft|Amazon|NVIDIA|Apple|xAI\b|Mistral|'
                 r'DeepSeek|MiniMax|Alibaba|Qwen|ByteDance|Baidu|Tencent|Huawei|Moonshot|Zhipu|Cloudflare|'
                 r'阿里|通义|腾讯|百度|字节|豆包|智谱|月之暗面|华为|小米|快手|商汤|阶跃|科大讯飞', vendor, re.I):
        return 0
    if re.search(r'大学|研究院|研究所|学院|实验室|科学院|\b(?:university|institute|college|academy|laboratory|MIT|CMU)\b', vendor, re.I):
        return 2
    return 1


def _model_key(name):
    return re.sub(r'[\s_\u2010-\u2015-]+', '', name.casefold())


def _release_url(url):
    return url.partition('#')[0].partition('?')[0].rstrip('/').casefold()


def delivered_ai_items():
    from src.storage.delivery_history import delivered_post_history

    models, papers = set(), set()
    for post in delivered_post_history():
        edition = post.platform.get('edition_v2') or {}
        if isinstance(edition, dict) and edition.get('column') == 'ai_digest_v2':
            models.update(_model_key(item.get('name')) for item in edition.get('releases') or []
                          if isinstance(item, dict) and isinstance(item.get('name'), str))
            models.update(_release_url(item['url']) for item in edition.get('releases') or []
                          if isinstance(item, dict) and isinstance(item.get('url'), str) and item['url'])
            models.update(item['family_key'] for item in edition.get('releases') or []
                          if isinstance(item, dict) and isinstance(item.get('family_key'), str))
            papers.update(item['id'] for item in edition.get('papers') or []
                          if isinstance(item, dict) and isinstance(item.get('id'), str))
    return models, papers


def releases(now, exclude=()):
    """Use the dated release index for discovery, not a platform relisting as a new model."""
    origin = 'https://blog.jiufeng.ai'
    rows = soup(origin + '/releases').select('li[data-testid=release-row]')
    pages, result, seen = {}, [], set(exclude)
    for row in rows:
        try:
            stamp = datetime.fromisoformat(row.time['datetime'].replace('Z', '+00:00')).astimezone(BEIJING)
            name, vendor, kind = [s.get_text(strip=True) for s in row.select('span')[:3]]
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if not (now.date() - timedelta(days=1) <= stamp.date() and stamp <= now):
            continue
        link = row.select_one('a[href^="/blog/"]')
        key = _model_key(name)
        if (not key or not vendor or key in seen or not link
                or kind.lower() not in {'new model', 'open weights', 'new version'}):
            continue
        href = origin + link['href']
        page, _, fragment = href.partition('#')
        try:
            if page not in pages:
                # Several rows can share a failed daily page. Don't request it once per model.
                pages[page] = None
                pages[page] = soup(page)
            if pages[page] is None:
                continue
            heading = pages[page].find(id=fragment)
            if not heading:
                continue
            body, refs = [], []
            for part in heading.parent.find_next_siblings():
                if part.find(['h2', 'h3']) or part.name in {'hr', 'h2', 'h3'}:
                    break
                body.append(part.get_text(' ', strip=True))
                refs.extend(a['href'] for a in part.select('a[href^="https://"]'))
            if not body or not refs:
                continue
            primary = next((ref for ref in refs if urlsplit(ref).hostname in ('huggingface.co', 'github.com')), refs[0])
            if _release_url(primary) in seen:
                continue
            seen.update((key, _release_url(primary)))
            result.append(dict(name=name, vendor=vendor, url=primary, report=href,
                               date=stamp.date().isoformat(), evidence=' '.join(body)[:1500]))
        except (httpx.HTTPError, ValueError):
            continue
    # Prioritize vendors before applying the issue limit; never promote a third-party relisting.
    return sorted(result, key=_vendor_rank)


def _launch_quote(body, name):
    """Require an affirmative release sentence, not just a 'Meet …' headline."""
    match = re.search(r"(?:^|[.!?]\s+)(?:today[, ]+\s*)?(?:we(?:['’]re| are)? )?"
                      r"(?:introduc(?:e|ing)|launch(?:ing)?|releas(?:e|ing)) "
                      + re.escape(name) + r'(?=\s*[,.:;!]|$)', body, re.I)
    return match[0].lstrip('.!? ') if match else ''


def supplement_releases(now, rows, candidates, exclude):
    """Use explicit first-party launches already fetched for the benefits page."""
    from src.ai_digest.collect import _is_known_official_discovery_url, _matches_vendor_official_host
    from src.ai_digest.fetchers import _aihot_vendor
    from src.ai_digest.rank import (_MODEL_FAMILY_VERSION_RE, _MODEL_HISTORY_VARIANT_WORDS,
        ai_update_category, ai_update_effective_published_datetime, ai_update_is_high_impact)

    seen = set(exclude).union(_model_key(row['name']) for row in rows)
    urls = {_release_url(row['url']) for row in rows}
    result = list(rows)
    for item in candidates:
        if (item.source_type != 'official' or not item.url.startswith('https://')
                or not _is_known_official_discovery_url(item.url)
                or not _matches_vendor_official_host(item, item.url)
                or ai_update_category(item) != 'model_release' or not ai_update_is_high_impact(item)):
            continue
        try:
            parts = urlsplit(item.url)
            if parts.username is not None or parts.port not in (None, 443):
                continue
        except ValueError:
            continue
        stamp = ai_update_effective_published_datetime(item)
        if not stamp or stamp > now or (now.date() - stamp.astimezone(BEIJING).date()).days not in (0, 1):
            continue
        title = item.title.strip()
        match = re.fullmatch(r'(?:(?:Introducing|Announcing|Releasing|Launching|Meet)\s+|正式(?:发布|开源)\s*)'
                             r'(.+?)|(.+?)\s*(?:正式)?(?:发布|开源)', title, re.I)
        if not match:
            continue
        name = (match[1] or match[2]).strip()
        body = (item.summary or item.raw_excerpt or '').strip()
        if title.lower().startswith('meet '):
            name = name.partition(',')[0].strip()
            body = (item.raw_excerpt or body).strip()
            if not _launch_quote(body, name):
                continue
        version = _MODEL_FAMILY_VERSION_RE.match(name)
        # An SDK, price change or migration for a named model is not a release.
        if not version or any(word.lower() not in _MODEL_HISTORY_VARIANT_WORDS
                              for word in re.split(r'[\s_-]+', name[version.end():]) if word):
            continue
        # A vendor's own blog can also announce availability of a rival's model.
        family = version['family'].lower()
        owner = {'gemma': 'Google DeepMind', 'llama': 'Meta AI', 'seedream': '火山方舟/豆包'}.get(family)
        owner = owner or _aihot_vendor(family, '')
        if not _matches_vendor_official_host(item.model_copy(update={'vendor': owner}), item.url):
            continue
        key, url = _model_key(name), item.url.split('#')[0]
        if key in seen or _release_url(url) in seen or _release_url(url) in urls or len(body) < 40:
            continue
        result.append(dict(name=name, vendor=item.vendor, url=url, report=url,
                           date=stamp.astimezone(BEIJING).date().isoformat(), evidence=title + '\n' + body[:1500]))
        seen.add(key)
        urls.add(_release_url(url))
    return sorted(result, key=_vendor_rank)


_LAUNCH_FEEDS = {
    'https://blog.google/rss/': ('Google', r'(?:Gemini|Gemma|Imagen|Veo)\s+(?:\d+(?:\.\d+)*|(?-i:[A-Z][a-z]{2,18}))'),
    'https://openai.com/news/rss.xml': ('OpenAI', r'(?:GPT[- ](?:Live-|Image-|Realtime-)?\d[\d.]*[a-z]?|o\d+)'),
}


def _recent(stamp, now):
    return (stamp.tzinfo is not None and stamp <= now
            and (now.date() - stamp.astimezone(BEIJING).date()).days in (0, 1))


_ANTHROPIC = 'https://www.anthropic.com/news'
_KIMI = 'https://www.kimi.ai/blog/'


def _kimi_launches(now, progress):
    """Kimi lists research cards twice; only the article itself can establish a launch."""
    cards = {}
    for link in soup(_KIMI).select('main a[href^="/blog/"]'):
        if not re.fullmatch(r'/blog/[\w-]+/?', link['href']):
            continue
        heading = link.parent.find('h2')
        date = link.parent.find(string=re.compile(r'^\s*\d{4}-\d{2}-\d{2}\s*$'))
        if not heading or not date:
            continue
        try:
            stamp = datetime.fromisoformat(date.strip()).replace(tzinfo=BEIJING)
        except ValueError:
            continue
        cards[urljoin(_KIMI, link['href'])] = (heading.get_text(' ', strip=True), stamp)
    if not cards:
        progress('Kimi 公告列表未解析到带日期的文章，请检查页面结构')
        return []

    rows = []
    for url, (name, stamp) in cards.items():
        if not _recent(stamp, now) or not re.fullmatch(r'Kimi[ -]K\d+(?:\.\d+)*(?:[ -]\w+){0,3}', name, re.I):
            continue
        try:
            doc = soup(url)
        except (httpx.HTTPError, ValueError) as exc:
            progress(f'Kimi 公告正文不可用：{type(exc).__name__}')
            continue
        day = stamp.date().isoformat()
        dates = set()
        for tag in doc.select('script[type="application/ld+json"]'):
            try:
                data = json.loads(tag.get_text())
            except ValueError:
                continue
            if isinstance(data, dict):
                data = data.get('@graph', [data])
            for node in data if isinstance(data, list) else ():
                if isinstance(node, dict) and node.get('@type') in ('Article', 'BlogPosting') and node.get('datePublished'):
                    try:
                        published = datetime.fromisoformat(str(node['datePublished']).replace('Z', '+00:00'))
                    except ValueError:
                        continue
                    if published.tzinfo is None:
                        published = published.replace(tzinfo=BEIJING)
                    dates.add(published.astimezone(BEIJING).date().isoformat() if published <= now else 'future')
        body = ' '.join(p.get_text(' ', strip=True) for p in (doc.main or doc).select('p'))
        quote = _launch_quote(body, name)
        if dates != {day} or not quote or not doc.h1 or name not in doc.h1.get_text(' ', strip=True):
            progress(f'Kimi 跳过 {name}：发布日期、标题或发布原句不一致')
            continue
        rows.append(dict(name=name, vendor='Moonshot AI', url=url, report=url, date=day,
                         launch_quote=quote, evidence=body[:4500]))
    progress('Kimi 官方发布：' + ('、'.join(r['name'] for r in rows) or '近两日未核实到新型号'))
    return rows


def _anthropic_news(now):
    for link in soup(_ANTHROPIC).select('article > a[href]'):
        heading = link.find(['h2', 'h3'])
        stamp = link.find_parent('article').find('time')
        if not heading or not stamp or not re.fullmatch(r'/(?:news/)?[a-zA-Z0-9_-]+/?', link['href']):
            continue
        try:
            date = parsedate_to_datetime(stamp.get_text(strip=True) + ' 00:00:00 +0800')
        except ValueError:
            continue
        if _recent(date, now):
            yield dict(vendor='Anthropic', url=urljoin(_ANTHROPIC, link['href']),
                       title=heading.get_text(' ', strip=True), date=date.date().isoformat(),
                       summary=link.get_text(' ', strip=True))


def _launch_feed(feed, now, articles):
    vendor, family = _LAUNCH_FEEDS[feed]
    pattern = re.compile(r'(?:Introducing|Announcing|Releasing)\s+(' + family +
                         r'(?:[ -](?:Flash|Lite|Pro|Ultra|Mini|Nano|Preview|Thinking|\d+B))*)', re.I)
    rows = []
    for item in ET.fromstring(fetch(feed)).findall('.//item'):
        title = item.findtext('title', '').strip()
        name = pattern.fullmatch(title)
        url = item.findtext('link', '').strip()
        if not re.fullmatch('https://' + re.escape(urlsplit(feed).netloc) + r'/[a-zA-Z0-9_/-]+', url):
            continue
        if url.startswith('https://openai.com/index/'):
            url = url.rstrip('/') + '/'
        try:
            stamp = parsedate_to_datetime(item.findtext('pubDate', ''))
        except (ValueError, TypeError, OverflowError):
            continue
        if not _recent(stamp, now):
            continue
        body = BeautifulSoup(item.findtext('description', ''), 'html.parser').get_text(' ', strip=True)
        if re.search(r'introducing|announc|launch|releas|new model|now available|usage limits?|free credits?', title + ' ' + body, re.I):
            articles.append(dict(vendor=vendor, url=url, title=title, summary=body,
                                 date=stamp.astimezone(BEIJING).date().isoformat()))
        if not name:
            continue
        if not re.search(r'\d', name[1]) and (name[1] not in body or not re.search(
                r'\b(?:model|intelligence|reasoning|inference|multimodal|encoder)\b', body, re.I)):
            continue
        if len(body) >= 40:
            rows.append(dict(name=name[1], vendor=vendor, url=url, report=url,
                             date=stamp.astimezone(BEIJING).date().isoformat(), evidence=title + '\n' + body[:1500]))
    return rows


def official_sources(now, progress):
    """Read recent first-party articles even when the third-party index is full."""
    def index(feed):
        articles = []
        try:
            if feed == _ANTHROPIC:
                return [], list(_anthropic_news(now))
            if feed == _KIMI:
                return _kimi_launches(now, progress), []
            return _launch_feed(feed, now, articles), articles
        except (httpx.HTTPError, ET.ParseError, ValueError) as exc:
            progress(f'{urlsplit(feed).hostname} 公告不可用：{type(exc).__name__}')
            return [], []

    def read(row):
        try:
            doc = soup(row['url'])
            time_tag = doc.select_one('main time[datetime]') if row['vendor'] == 'Anthropic' else None
            if time_tag and time_tag['datetime'][:10] != row['date']:
                return None
            parts = [' '.join(node.stripped_strings) for node in (doc.main or doc).select('p, li')]
        except (httpx.HTTPError, ValueError) as exc:
            progress(f"{row['vendor']} 公告正文不可用：{type(exc).__name__}")
            parts = []
        # Keep launch and eligibility paragraphs even below a long benchmark section.
        highlights = [p for p in parts if re.search(
            r'usage limits?|eligible plans?|free credits?|first model|making available|we.re (?:launching|introducing)', p, re.I)]
        content = dict.fromkeys([row['title'], row['summary'], *highlights, *parts[:10]])
        return dict(row, evidence=' '.join(' '.join(content).split())[:4500])

    direct, pages = [], {}
    with ThreadPoolExecutor(5) as pool:
        for rows, articles in pool.map(index, (_ANTHROPIC, *_LAUNCH_FEEDS, _KIMI)):
            direct.extend(rows)
            for row in articles[:4]:
                pages.setdefault(row['url'], row)
        return direct, [doc for doc in pool.map(read, pages.values()) if doc]


_HUB = 'https://huggingface.co'
_REPACK = re.compile(r'gguf|gptq|awq\b|mlx\b|exl[23]|[48][-_]?bit|quantiz|uncensor|abliterat|'
                     r'refusal[-_ ]direction|(?:^|[-_])(?:m?xfp[48]|nvfp4|[bf]?fp[48]|int[48]|i?q[2-8]\w*|'
                     r'ktq|derisked|heretic|onnx|rtn|dflash\d*|x|merge)(?:$|[-_])|mirror|reupload', re.I)


def _hub_candidates(groups, now, seen):
    candidates = {}
    for group in groups:
        for row in group:
            if not isinstance(row, dict):
                continue
            ident, tags = row.get('id'), row.get('tags')
            if (not isinstance(ident, str) or ident in candidates or not isinstance(tags, list)
                    or not all(isinstance(t, str) for t in tags) or row.get('private') or row.get('gated')
                    or not re.fullmatch(r'[A-Za-z0-9][\w.-]{0,40}/[A-Za-z0-9][\w.-]{1,60}', ident)
                    or _REPACK.search(ident) or {'gguf', 'drafter', 'mergekit', 'diffusers:lora'}.intersection(tags)
                    or any(t.startswith('base_model:quantized:') for t in tags)
                    or not isinstance(row.get('likes'), int) or not isinstance(row.get('downloads', 0), int)
                    or not (row['likes'] or row.get('downloads'))):
                continue
            try:
                stamp = datetime.fromisoformat(str(row.get('createdAt')).replace('Z', '+00:00'))
            except ValueError:
                continue
            vendor, name = ident.split('/')
            key = _model_key(name)
            # Only group derivatives carrying the same base name. Two independently
            # named applications trained on Qwen, for example, are not one release.
            bases = [_model_key(t.split('/')[-1]) for t in tags if t.startswith('base_model:') and '/' in t]
            family = next((b for b in bases if len(b) >= 6 and key.startswith(b)), key)
            if not _recent(stamp, now) or {key, family, _release_url(_HUB + '/' + ident)} & seen:
                continue
            candidates[ident] = {**row, 'vendor': vendor, 'family_key': family, 'derived': bool(bases)}
    return sorted(candidates.values(), key=lambda r: (_vendor_rank(r), r['derived'],
                  not r.get('pipeline_tag'), -r['likes'], -r.get('downloads', 0)))


def _weights(row, now):
    # An updated README or a repository creation date alone does not establish a release.
    ident = row['id']
    vendor, name = ident.split('/')
    url = _HUB + '/' + ident
    files = json.loads(fetch(_HUB + '/api/models/' + ident + '/tree/main?recursive=true&expand=true'))
    commits = []
    for f in files:
        if (f.get('type') == 'file' and f.get('size', 0) > 1_000_000
                and re.search(r'\.(?:safetensors|pth|pt|bin)$', f['path'], re.I)
                and not re.search(r'optimizer|training_args|scheduler|tokenizer', f['path'], re.I)):
            date = (f.get('lastCommit') or {}).get('date')
            if date:
                commits.append(datetime.fromisoformat(date.replace('Z', '+00:00')))
    if not commits or not all(_recent(stamp, now) for stamp in commits):
        return None
    md = fetch(url + '/raw/main/README.md').decode('utf-8', 'replace')
    md = re.sub(r'\A---\s*\n.*?\n---\s*\n', '', md, flags=re.S)
    body = ' '.join(BeautifulSoup(md, 'html.parser').get_text(' ', strip=True).split())
    if (len(body) < 100 or _model_key(name) not in _model_key(body[:1000])
            or not re.search(r'model|encoder|decoder|transformer|distill|language|speech|模型|编码器|生成', body, re.I)
            or re.search(r're-?upload|quantiz(?:ed version|ation of)|mirror of|converted from|'
                         r'fork of|no model card|more information needed', body[:800], re.I)):
        return None
    # Full-precision mirrors often omit base_model tags. Require the repository
    # itself to be listed, and reject a later copy of an existing named release.
    matches = json.loads(fetch(_HUB + '/api/models?search=' + name + '&limit=100'))
    created = datetime.fromisoformat(row['createdAt'].replace('Z', '+00:00'))
    if not any(r.get('id') == ident for r in matches):
        return None
    for other in matches:
        if (other['id'] != ident and _model_key(other['id'].split('/')[-1]) == _model_key(name)
                and datetime.fromisoformat(other['createdAt'].replace('Z', '+00:00')) < created):
            return None
    adapter = (any('adapter' in f.get('path', '') for f in files) or 'lora' in row['tags']
               or any(tag.startswith('base_model:adapter:') for tag in row['tags']))
    derivative = (any(tag.startswith('base_model:') for tag in row['tags'])
                  or re.search(r'fine[- ]?tun(?:e|ed|ing)|merged on top of|derived from', body[:800], re.I))
    kind = '专项适配器权重' if adapter else '衍生模型权重' if derivative else '模型权重'
    return dict(name=name, vendor=vendor, url=url, report=url + '/tree/main',
                date=max(commits).astimezone(BEIJING).date().isoformat(), release_kind=kind,
                family_key=row['family_key'],
                evidence=f'{vendor} 在 Hugging Face 发布{kind}，不代表基座首发。仅概括功能，不引用自报跑分或宣传。' + body[:1500])


def expand_releases(now, rows, exclude, progress):
    """Only fill remaining slots with verified public weights."""
    result, seen = list(rows), set(exclude)
    for row in rows:
        seen.update((_model_key(row['name']), _release_url(row['url'])))

    def add(row):
        if row:
            keys = {_model_key(row['name']), _release_url(row['url'])}
            if row.get('family_key'):
                keys.add(row['family_key'])
            if not keys & seen:
                result.append(row)
                seen.update(keys)

    def lookup(source):
        try:
            return json.loads(fetch(_HUB + '/api/models?sort=' + source + '&limit=1000'))
        except (httpx.HTTPError, ValueError) as exc:
            return type(exc).__name__

    with ThreadPoolExecutor(4) as pool:
        if len(result) < 3:
            progress(f'官方公告与发布索引共核实 {len(result)} 条，正在交叉核对公开权重和模型卡')
            queries = ('trendingScore', 'createdAt', 'createdAt&filter=transformers',
                       'createdAt&pipeline_tag=text-generation', 'createdAt&pipeline_tag=image-text-to-text',
                       'createdAt&pipeline_tag=automatic-speech-recognition', 'createdAt&pipeline_tag=audio-to-audio')
            groups = [g for g in pool.map(lookup, queries) if isinstance(g, list)]
            ranked = _hub_candidates(groups, now, seen)
            progress(f'公开权重目录可用 {len(groups)}/{len(queries)}，去重初筛 {len(ranked)} 个候选')
            for offset in range(0, min(12, len(ranked)), 4):
                checks = [pool.submit(_weights, row, now) for row in ranked[offset:offset + 4]
                          if row['family_key'] not in seen]
                for check in checks:
                    try:
                        add(check.result())
                    except (httpx.HTTPError, ValueError, KeyError, AttributeError, TypeError):
                        continue
                if len(result) >= 3:
                    break
    return sorted(result, key=lambda r: (_vendor_rank(r), r.get('release_kind') in
                                        {'衍生模型权重', '专项适配器权重'}))[:4]


def _figure(paper):
    ident = paper['id']
    base = 'https://arxiv.org/html/' + ident + 'v1'
    doc = soup(base)
    figures = []
    for fig in doc.select('figure.ltx_figure'):
        if not fig.figcaption or len(fig.select('img')) != 1:
            continue
        caption = ' '.join(fig.figcaption.get_text(' ', strip=True).split())
        phased_steps = (re.search(r'\bsteps\b', caption[:100], re.I)
                        and 'offline phase' in caption.lower() and 'online phase' in caption.lower())
        if not re.search(r'^Figure\s*\d+', caption) or not (
                phased_steps or re.search(r'architecture|framework|overview of|pipeline', caption, re.I)):
            continue
        if re.search(r'benchmark|dataset|teaser|examples? of|problem overview|qualitative|ablation', caption[:90], re.I):
            continue
        url = urljoin(base, fig.img.get('src', ''))
        if not url.startswith(base + '/') or '..' in url or not url.lower().endswith(('.jpg', '.jpeg', '.png')):
            continue
        score = len(re.findall(r'encoder|decoder|architecture|framework|pipeline|module|network|method|training|inference', caption, re.I))
        figures.append((score, url, caption, fig.get('id', '')))
    if not figures:
        raise ValueError('NO_ARCHITECTURE')
    _, url, caption, anchor = max(figures)
    raw = fetch(url, limit=12_000_000)
    with Image.open(BytesIO(raw)) as im:
        if im.width < 600 or im.width * im.height > 28_000_000:
            raise ValueError('FIGURE_SIZE')
        im.verify()
    return dict(url=url, caption=caption[:1500], source=base + '#' + anchor,
                number=re.match(r'Figure\s*(\d+)', caption)[1]), raw


def _paper_page(day):
    # Keep the SDK's nested publication-date parser without using its global
    # unbounded HTTP session or sending any account tokens to a public feed.
    from huggingface_hub.hf_api import PaperInfo
    path = '/api/daily_papers?limit=50' + (f'&date={day}' if day else '')
    entries = json.loads(fetch(_HUB + path))
    if not isinstance(entries, list):
        raise ValueError('Invalid daily paper list')
    papers = []
    for entry in entries:
        try:
            papers.append(PaperInfo(**entry))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return papers


def _paper_batches(now, pool):
    """Prefer curated lists, then consult arXiv directly if discovery fails."""
    def daily(day):
        try:
            return _paper_page(day)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            return exc

    dates = [(now.date() - timedelta(days=k)).isoformat() for k in range(1, 15)]
    for days in [[None], *(dates[k:k + 2] for k in range(0, len(dates), 2))]:
        groups = list(pool.map(daily, days))
        yield [p for group in groups if isinstance(group, list) for p in group]
        failures = [error for error in groups if isinstance(error, Exception)]
        if len(failures) == 2 or any(getattr(getattr(e, 'response', None), 'status_code', None) == 429
                                     for e in failures):
            break

    for category, limit in [('cs.CL', 40), ('cs.CV', 100), ('cs.LG', 100)]:
        url = (f'https://export.arxiv.org/api/query?search_query=cat:{category}'
               f'&sortBy=submittedDate&sortOrder=descending&max_results={limit}')
        try:
            yield _arxiv_papers(fetch(url))
        except (httpx.HTTPError, ET.ParseError, ValueError, OSError):
            return


def _arxiv_papers(raw):
    from types import SimpleNamespace
    entries = ET.fromstring(raw).findall('{http://www.w3.org/2005/Atom}entry')
    papers = []
    for entry in entries:
        ident = re.fullmatch(r'https?://arxiv\.org/abs/(\d{4}\.\d{4,5})v1', entry.findtext('{*}id', ''))
        if not ident:
            continue
        try:
            stamp = datetime.fromisoformat(entry.findtext('{*}published', '').replace('Z', '+00:00'))
        except ValueError:
            continue
        papers.append(SimpleNamespace(id=ident[1], title=' '.join(entry.findtext('{*}title', '').split()),
                                      summary=entry.findtext('{*}summary', ''), published_at=stamp, upvotes=0))
    return papers


def papers(now, exclude=()):
    focused = re.compile(r'language model|\bLLMs?\b|multimodal (?:foundation |large )?models?|'
                         r'diffusion (?:language )?models?|speculative decoding|transformer|'
                         r'distillation|instruction tuning|post.training|reinforcement learning', re.I)

    # A daily listing is discovery only. Filter on the paper's original date,
    # and probe each diagram once even when several lists repeat a paper.
    items, probed = {}, set()
    with ThreadPoolExecutor(2) as pool:
        for group in _paper_batches(now, pool):
            for p in group:
                if (not isinstance(p.id, str) or p.id in exclude or p.id in items
                        or not re.fullmatch(r'\d{4}\.\d{4,5}', p.id)
                        or not isinstance(p.published_at, datetime) or not p.published_at.tzinfo
                        or not now - timedelta(days=14) <= p.published_at <= now
                        or not isinstance(p.title, str) or not focused.search(p.title)
                        or not isinstance(p.summary, str) or not p.summary.strip()
                        or not re.search(r'large (?:audio |vision[- ]|multimodal )?language model|\bLLMs?\b|'
                                         r'multimodal|transformer|diffusion model|language models',
                                         p.title + ' ' + p.summary, re.I)):
                    continue
                items[p.id] = dict(id=p.id, date=p.published_at.astimezone(BEIJING).date().isoformat(),
                                   title=p.title, evidence=p.summary[:2600],
                                   votes=p.upvotes if isinstance(p.upvotes, int) else 0,
                                   url='https://arxiv.org/abs/' + p.id)
            if len(items) < 3:
                continue
            ranked = sorted(items.values(), key=lambda p: (p['date'], p['votes']), reverse=True)
            pending = [p for p in ranked if p['id'] not in probed]
            for start in range(0, min(8, len(pending)), 2):
                pair = [(p, pool.submit(_figure, p)) for p in pending[start:start + 2]]
                unavailable = 0
                for lead, result in pair:
                    probed.add(lead['id'])
                    try:
                        figure, raw = result.result()
                    except httpx.HTTPError as exc:
                        status = getattr(getattr(exc, 'response', None), 'status_code', None)
                        if status in {None, 429} or status >= 500:
                            unavailable += 1
                        continue
                    except (ValueError, OSError):
                        continue
                    lead['figure'] = figure
                    return [lead, *[p for p in ranked if p is not lead][:2]], raw
                if unavailable == 2:
                    raise ValueError('PAPER_SOURCE_GAP: 两个原图请求均超时或服务受限，未取得可核验的架构原图')
    raise ValueError('PAPER_SOURCE_GAP: 未取得三篇近期模型论文和可核验的架构原图')


OPINION = re.compile(r'评论员|时评|述评|(?:^|[｜丨|])(?:社论|专栏|(?:ToB)?产业观察|财经评论)(?:[：:｜丨|]|$)', re.I)

# Fetch only canonical article URLs on the feed's own host. Keep inline RSS
# articles for publishers whose web pages are JavaScript shells.
_FEEDS = {
    **{'https://www.chinanews.com.cn/rss/' + topic + '.xml': ('中国新闻网', 'www.chinanews.com.cn')
       for topic in ('scroll-news', 'world', 'china', 'finance', 'society')},
    'https://www.ithome.com/rss/': ('IT之家', 'www.ithome.com'),
    'https://www.36kr.com/feed': ('36氪', '36kr.com'),
    'https://www.tmtpost.com/rss/': ('钛媒体', 'www.tmtpost.com'),
    'https://feeds.bbci.co.uk/news/world/rss.xml': ('BBC', 'www.bbc.co.uk'),
    'https://www.theguardian.com/international/rss': ('The Guardian', 'www.theguardian.com'),
    'https://www.france24.com/en/rss': ('France 24', 'www.france24.com'),
}


_INTERNATIONAL = {
    'The Guardian': (r'/(?:world|business|politics|us-news|uk-news|australia-news|technology|science|environment)'
                     r'/\d{4}/[a-z]{3}/\d{2}/[\w-]+', 'article .article-body-viewer-selector p'),
    'France 24': (r'/en/(?:africa|americas|asia-pacific|europe|france|middle-east|business|environment|'
                  r'technology|live-news)/\d{8}-[\w-]+', '.t-content__body p'),
}


def _rss(url, now):
    source, domain = _FEEDS[url]
    for item in ET.fromstring(fetch(url)).findall('.//item'):
        try:
            value = ' '.join(item.findtext('pubDate', '').split())
            stamp = (datetime.strptime(value, '%Y-%m-%d %H:%M:%S %z') if source == '36氪'
                     else parsedate_to_datetime(value)).astimezone(BEIJING)
        except (TypeError, ValueError, OverflowError):
            continue
        link = item.findtext('link', '').partition('?')[0]
        title = item.findtext('title', '').strip()
        if (not link.startswith('https://' + domain + '/') or not title
                or stamp > now or (now.date() - stamp.date()).days > 1 or now - stamp > timedelta(hours=36)
                or OPINION.search(title) or re.search(r'新闻汇总|视频丨|早报|早知道|广告|低至|优惠券|特惠', title)):
            continue
        if source in _INTERNATIONAL and (not re.fullmatch(_INTERNATIONAL[source][0], urlsplit(link).path)
                or re.search(r'\b(?:live updates?|opinion|editorial|podcast|in pictures)\b| \| ', title, re.I)):
            continue
        row = dict(title=title, url=link, date=stamp.isoformat(timespec='minutes'),
                   source=source, category=urlsplit(link).path.split('/')[1])
        if source in ('IT之家', '36氪', '钛媒体'):
            markup = item.findtext('{http://purl.org/rss/1.0/modules/content/}encoded') or item.findtext('description', '')
            html = BeautifulSoup(markup, 'html.parser')
            row['evidence'] = ' '.join(p.get_text(' ', strip=True) for p in html.select('p'))[:2600]
        yield row


def _daily_channel(url, now):
    for a in soup(url).select('a[href]'):
        title = a.get_text(' ', strip=True)
        link = urljoin(url, a['href'])
        match = re.fullmatch(r'https://www\.news\.cn/([\w/-]+?)/(\d{8})/[a-z0-9]+/c\.html', link)
        if not match or not 9 <= len(title) <= 86 or OPINION.search(title) or re.search(r'视频|图集|早报|观点|微纪录', title):
            continue
        if match[2] not in {now.strftime('%Y%m%d'), (now - timedelta(days=1)).strftime('%Y%m%d')}:
            continue
        yield dict(title=title, url=link, date=datetime.strptime(match[2], '%Y%m%d').date().isoformat(),
                   source='新华社', category=match[1])


def news_feed(now):
    def channel(url):
        try:
            rows = _rss(url, now) if url in _FEEDS else _daily_channel(url, now)
            return list({r['url']: r for r in rows}.values())[:32]
        except (httpx.HTTPError, ET.ParseError, ValueError, TypeError):
            return []

    with ThreadPoolExecutor(7) as pool:
        groups = pool.map(channel, [*_FEEDS, 'https://www.news.cn/'])
        seen = {}
        for group in groups:
            for item in group:
                seen[item['url']] = item
    return list(seen.values())


def article(row):
    if len(row.get('evidence', '')) >= 125:
        return row['evidence']
    selectors = {'中国新闻网': '.left_zw p', '新华社': '#detailContent p', 'IT之家': '#paragraph p',
                 'BBC': 'article p', '钛媒体': 'article p'}
    selector = (_INTERNATIONAL[row['source']][1] if row['source'] in _INTERNATIONAL
                else selectors.get(row['source']))
    if not selector:
        return ''
    try:
        doc = soup(row['url'])
        paragraphs = doc.select(selector)
        if row['source'] in _INTERNATIONAL:
            published = doc.select_one('meta[property="article:published_time"][content]')
            if not published:
                return ''
            stamp = datetime.fromisoformat(published['content'].replace('Z', '+00:00'))
            if not stamp.tzinfo or stamp.astimezone(BEIJING).date().isoformat() != row['date'][:10]:
                return ''
            paragraphs = [p for p in paragraphs if not p.find_parent(['figure', 'aside', 'blockquote', 'footer'])
                          and not re.match(r'(?:Read more|Sign up|Follow us|To display this content)\b',
                                           p.get_text(strip=True), re.I)]
        if row['source'] == 'BBC':
            paragraphs = doc.select('article [data-testid="rich-text"] p') or [
                p for p in paragraphs if not p.find_parent(['figure', 'figcaption', 'noscript', 'aside'])]
        parts = [p.get_text(' ', strip=True) for p in paragraphs]
        # Photo galleries repeat the same caption. Count only distinct evidence before clipping.
        text = ' '.join(dict.fromkeys(p for p in parts if len(p) >= 15))[:2600]
        if row['source'] == '新华社':
            stamp = doc.select_one('meta[name="publishdate"]')
            if not stamp or stamp.get('content', '')[:10] != row['date']:
                return ''
            byline = doc.select_one('.source')
            byline = byline.get_text(strip=True).split('：')[-1].strip() if byline else ''
            if 1 < len(byline) <= 18 and byline not in ('新华网', '新华社'):
                row['source'] = byline
        elif row['source'] == '中国新闻网':
            if text.startswith('新华社'):
                row['source'] = '新华社'
            elif text.startswith(('央视网消息', '央视新闻客户端')):
                row['source'] = '央视网'
        return text
    except (httpx.HTTPError, ValueError):
        return ''
