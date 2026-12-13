"""Conservative sentence-local evidence alignment; unknown claims stay unresolved."""
from __future__ import annotations

from decimal import Decimal
import re
from typing import Any

from .news_contracts import EvidenceBundle, ReviewIssue, StageContext, content_hash

_ROLES = {
    "casualties": r"死伤|伤亡",
    "injured": r"受伤|伤者|\binjured\b|\bwounded\b",
    "dead": r"死亡|死者|身亡|遇难|杀害|\bkilled\b|\bdead\b|\bdied\b",
    "layoff": r"裁员|解雇|\blaid off\b|\blayoffs?\b",
    "hire": r"招聘|录用|\bhir(?:e|ed|ing)\b",
    "recall": r"召回|\brecalled?\b",
    "announcement": r"公告|公布消息|\bannounced\b",
    "incident": r"事故发生|袭击发生|\boccurred\b",
}
_QUALITIES = {
    "planned": r"计划|拟|将|\bplan(?:s|ned)?\b|\bwill\b|\b(?:is|are) set to\b|\bproposed\b|\b(?:bill|proposal|measure|draft)\s+would\b",
    "negative": r"没有|并未|否认|\bno\b|\bnot\b(?!\s+only\b)|\bdenied\b",
}
_RATE_OBJECT = r"(?:基准|政策|目标|借款|借贷|贷款|联邦基金){0,3}利率"
RATE_RAISE_OBJECT = _RATE_OBJECT + r"(?:上调|调高|提高)"
_EXTENDED = re.compile(
    r"(?P<bound>至少|约|近|超过|at least\s+|about\s+|nearly\s+|around\s+|over\s+)?"
    r"(?<![\d.,])(?P<n>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"\s*(?P<scale>万|亿|thousand\s+|million\s+|billion\s+)?"
    r"(?P<unit>瓶|bottles?|个百分点|percentage points?|条(?:(?:聊天|对话)(?:消息|信息|记录)|消息)?|(?:chat\s+)?messages?\b)", re.I)


def _clauses(text: str):
    # Keep decimal points and commas inside numbers or month-day-year dates.
    clauses = []
    paired = re.compile(r"\bkilled \d+ people( and )(?:injured|wounded) \d+ (?:others|people)\b"
                        r"|\b\d+ people dead( and )\d+ (?:injured|wounded)\b"
                        r"|杀害\d+人(、)致\d+人受伤|\d+人死亡(、)\d+人受伤", re.I)
    # Splitting multiple reports would let a draft mix the counts of two events.
    single_pair = len(paired.findall(text)) == 1 and not (
        _tags(paired.sub("", text), _ROLES) & {"dead", "injured", "casualties"}
    )
    for part in re.split(r"[。！？!?;；\n]|(?<!\d)[,，.]|[,，](?!\s*\d)|\.(?!\d)", text):
        if not part.strip():
            continue
        # Separate explicitly paired casualty counts, never a shared negation or forecast.
        pair = single_pair and paired.search(part)
        if pair and not _tags(part, _QUALITIES) and not re.search(r"预计|可能|尚未|并非|\b(?:may|could|never)\b", part, re.I):
            left, right = pair.span(pair.lastindex)
            clauses.extend((part[:left], part[right:]))
        else:
            clauses.append(part)
    return clauses


def _extended_claims(text: str):
    claims = set()
    for m in _EXTENDED.finditer(text):
        raw_unit = m["unit"].lower()
        unit = "bottle" if raw_unit.startswith("bottle") or raw_unit == "瓶" else "percentage_point"
        if raw_unit.startswith("条") or raw_unit.endswith(("message", "messages")):
            prefix, suffix = text[:m.start()], text[m.end():]
            if raw_unit == "条" and not re.search(
                r"(?:(?:聊天|对话)(?:消息|信息|记录)(?:总数|总量|一共|共有?|累计|有)?|消息总[数量])\s*$", prefix,
            ):
                continue
            # A count directly governed by 'quote' is not the size of the source corpus.
            subset = re.match(r"\s*(?:之)?中(?:的|摘取|摘引)?(?:一?部分|若干|一些|片段|少量|个别|引文|摘录)", suffix)
            quoted = re.search(
                r"(?:引用|引述|援引|摘引|所引|公开|公布|刊载)(?:了|的|其中|一?共|累计|达)*\s*$|"
                r"\b(?:quotes?|quoted|cites?|cited|published|released)\s+(?:all\s+)?(?:the\s+)?$", prefix, re.I,
            ) or re.match(r"\s*的(?:引述|引文|摘录|节选)", suffix)
            unit = "quoted_message" if quoted and not subset else "message_total"
        value = Decimal(m["n"].replace(",", ""))
        scale = (m["scale"] or "").strip().lower()
        value *= {"万": Decimal(10000), "亿": Decimal(100000000),
                  "thousand": Decimal(1000), "million": Decimal(1000000),
                  "billion": Decimal(1000000000)}.get(scale, Decimal(1))
        bound = {"至少":"gte", "at least":"gte", "约":"approx", "近":"approx", "about":"approx", "nearly":"approx", "around":"approx",
                 "超过":"gt", "over":"gt"}.get((m["bound"] or "").strip().lower(), "exact")
        claims.add((str(value.normalize()), unit, bound))
    return claims


def message_count_claims(text: str):
    return {claim for claim in _extended_claims(text) if claim[1] in {"message_total", "quoted_message"}}


def _claims(text: str):
    # Reuse the regression-covered ordinal/date/person parser; new units extend it.
    from .create_post import _daily_news_numeric_claims
    return _daily_news_numeric_claims(text) | _extended_claims(text)


def _tags(text: str, patterns: dict[str, str]):
    if patterns is _ROLES:
        # A reported total must not support either component on its own.
        text = re.sub(r"\b(?:dead|killed) or (?:wounded|injured)\b|死亡或受伤", "死伤", text, flags=re.I)
    return {name for name, pattern in patterns.items() if re.search(pattern, text, re.I)}


def _entities(text: str):
    named_text = re.sub(r"(?:回归|返回|重返)(?:这家|该)?公司", "", text)
    entities = set(re.findall(r"[\u4e00-\u9fff]{1,20}(?:公司|集团|政府|法院)|\b[A-Z][A-Za-z0-9_-]+(?:\s+(?:Corp|Inc|Ltd))?\b", named_text))
    subject = re.match(r"\s*([\u4e00-\u9fff]{2,20}?)(?:计划|拟|已|将)?(?:裁员|招聘|召回|解雇|录用)", text)
    if subject:
        entities.add(subject[1])
    generic = {"The", "A", "At", "Three", "One", "Two", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
               "该公司", "这家公司", "公司", "集团", "政府"}
    return entities-generic


def _unambiguous(part: str, sentence: str) -> bool:
    # A bag of numbers and roles cannot associate two casualty counts. Preserve
    # an exact clause, otherwise require a narrower evidence span or a rewrite.
    roles = _tags(part, _ROLES)-{"announcement", "incident"}
    if (roles == {"dead", "injured"} and re.fullmatch(r"(?:造成|导致)?一人死亡、另?一人受伤", sentence.strip())
            and re.search(r"\bone person dead and (?:wounded|injured) another(?=\s+(?:at|in|on)\b|\s*$)", part, re.I)
            and not re.search(r"\b(?:may|might|could|if|never|possibly|reportedly)\b", part, re.I)):
        return True
    return len(roles) <= 1 or len(_claims(part)) <= 1 or part.strip() == sentence.strip()


def build_evidence_bundle(item, *, snapshot: str, context: StageContext) -> EvidenceBundle:
    if not snapshot.strip():
        raise ValueError("source snapshot is empty")
    spans = []
    for match in re.finditer(r"[^\n]+", snapshot):
        spans.append({"id": f"p{len(spans)+1}", "start": match.start(), "end": match.end(), "quote": match.group()})
    return EvidenceBundle(context.candidate_id, content_hash(snapshot), str(getattr(item,"url","")),
                          str(getattr(item,"source", "")), str(getattr(item,"seendate", "")), snapshot, tuple(spans))


def validate_claim_refs(refs, bundle: EvidenceBundle) -> list[ReviewIssue]:
    issues = []
    for ref in refs:
        start, end = ref.get("start"), ref.get("end")
        if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(bundle.snapshot)
                or bundle.snapshot[start:end] != ref.get("quote")):
            issues.append(ReviewIssue("invalid_evidence_span", "text", field="claim_refs", repairable=True))
    return issues


def _explicit_disposals(text: str, published_at: str) -> str:
    # In these completed actions, 将 functions like 把, not a future marker.
    stop = r"。！？.!?；;\n"

    def use_disposal(match):
        prefix = match[1]
        if _tags(prefix, _QUALITIES) or re.search(r"预计|可能|尚未|不会|如果|假如|若|待表决", prefix):
            return match[0]
        return prefix + "把"

    text = re.sub(
        rf"(?<![^{stop}])([^{stop}]*(?:一致投票(?:决定|通过)?|表决通过)[，,]\s*)将(?={RATE_RAISE_OBJECT}|{_RATE_OBJECT}调至)",
        use_disposal,
        text,
    )
    year = re.match(r"\d{4}(?=-|$)", published_at or "")
    if year:
        text = re.sub(rf"(?<![^{stop}])([^{stop}]*于(\d{{4}})年)将(?=[其之它](?:列为|定为|认定为))",
                      lambda m: use_disposal(m) if m[2] < year[0] else m[0], text)
    return text


def review_numeric_claims(text: str, bundle: EvidenceBundle) -> list[ReviewIssue]:
    evidence = [(part, _claims(part)) for part in _clauses(_explicit_disposals(bundle.snapshot, bundle.published_at))]
    issues = []
    normalized = _explicit_disposals(text, bundle.published_at)
    offset = 0
    for sentence in _clauses(normalized):
        # Disposal normalization is length-preserving but can change clause boundaries.
        start = normalized.index(sentence, offset)
        offset = start + len(sentence)
        original = text[start:offset]
        claims = _claims(sentence)
        if not claims:
            continue
        roles, quality, entities = _tags(sentence, _ROLES), _tags(sentence, _QUALITIES), _entities(sentence)
        for claim in claims:
            matches = [part for part, values in evidence if claim[0] is not None and claim in values]
            compatible = [part for part in matches
                          if (not roles or roles <= _tags(part, _ROLES))
                          and quality == _tags(part, _QUALITIES)
                          and (not entities or entities <= _entities(part))
                          and _unambiguous(part, sentence)]
            if compatible:
                continue
            issues.append(ReviewIssue("unsupported_numeric_claim", "text", field="content",
                                      evidence_id=bundle.snapshot_hash, repairable=True,
                                      verdict="contradicted" if matches else "unresolved", clause=original.strip()))
    return issues
