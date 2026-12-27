"""Conservative sentence-local evidence alignment; unknown claims stay unresolved."""
from __future__ import annotations

from decimal import Decimal
import re
from typing import Any
from unicodedata import normalize

from .news_contracts import EvidenceBundle, ReviewIssue, StageContext, content_hash

_ROLES = {
    "casualties": r"死伤|伤亡",
    "injured": r"受伤|伤者|\b(?:injur|wound)(?:ed|ing)\b",
    "dead": r"死亡|死者|身亡|遇难|杀害|\bkill(?:ed|ing)\b|\bdead\b|\bdied\b",
    "layoff": r"裁员|解雇|\blaid off\b|\blayoffs?\b",
    "hire": r"招聘|录用|\bhir(?:e|ed|ing)\b",
    "recall": r"召回|\brecalled?\b",
    "announcement": r"公告|公布消息|内部宣布|对内宣布|\bannounced\b",
    "founded": r"成立于|创立于|创办于|\b(?:founded|established) in\b",
    "remote": r"线上(?:教学|上课|授课)|网课",
    "in_person": r"线下(?:教学|上课|授课)",
    "station_stop": r"停靠时间|停站时长|\bstop(?:ping)? time\b",
    "peak": r"高峰(?=[^。；]{0,24}分钟)|\bpeak hours?\b",
    "serious_injury": r"重伤员|重伤者|伤势严重|\b(?:seriously|critically) injured\b",
    "last_day": r"最后(?:一个)?(?:运营|营业|交易|工作)日|\blast (?:trading|working|operating) day\b",
    "incident": r"事故发生|袭击发生|\boccurred\b",
}
_QUALITIES = {
    "forecast": (r"预计|预期|预测|\b(?:expected|projected|forecast) (?:to|by)\b|"
                 r"\b(?:forecast|expects?) (?:a |an |the )?(?:loss|profit|revenue|earnings|rise|fall|increase|drop|decline)\b|"
                 r"\bexpects? (?:the )?(?:CPI|inflation|prices?|rates?) to\b"),
    "planned": (r"计划|(?<!决)定于(?=\s*\d)|(?<!虚)(?<!模)拟|(?<!预计)(?<!预期)将|\bplan(?:s|ned)?\b|\bwill\b|\bproposed\b|"
                r"\b(?:is|are) (?:set to|scheduled (?:to|in|for|on))\b|\b(?:bill|proposal|measure|draft)\s+(?:that\s+)?would\b|"
                r"\bannounced that\b[^.;!?\n]{1,160}\bwould be\b"),
    "negative": r"没有|并未|否认|暂无|尚无|未计划|不计划|\bno\b(?!\s+(?:more|fewer|less) than\b)|\bnot\b(?!\s+only\b)|\bdenied\b",
    "conditional": r"如果|假如|即使|即便|转(?:换)?[成为][\u4e00-\u9fff]{1,8}需|\b(?:if|unless|only when)\b",
}
_RATE_OBJECT = r"(?:基准|政策|目标|借款|借贷|贷款|联邦基金){0,3}利率(?:目标区间)?"
RATE_RAISE_OBJECT = _RATE_OBJECT + r"(?:上调|调高|提高)"
PERSON_AGE_ASIDE = re.compile(
    r"\b(a|an|another|one|1) +(man|woman), *aged +(\d{1,3})(?:,|(?=[.;!?](?:\s|$)|$))", re.I)
_EXTENDED = re.compile(
    r"(?P<bound>至少|约|近|超过|at least\s+|about\s+|nearly\s+|around\s+|over\s+)?"
    r"(?<![\d.,])(?P<n>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"\s*(?P<scale>万|亿|thousand\s+|million\s+|billion\s+)?"
    r"(?P<unit>瓶|bottles?|个百分点|percentage points?|条(?:(?:聊天|对话)(?:消息|信息|记录)|消息)?|(?:chat\s+)?messages?\b)", re.I)

_CURRENCY = {
    "USD": ("美元", "美金", "us dollars", "us dollar", "us$", "usd"),
    "HKD": ("港元", "港币", "hk$", "hkd"), "JPY": ("日元", "日圆", "yen", "jpy"),
    "CNY": ("元人民币", "人民币", "元", "yuan", "cny", "rmb"),
    "EUR": ("欧元", "euro", "euros", "€", "eur"), "GBP": ("英镑", "£", "gbp"),
    "AUD": ("澳元", "澳币", "australian dollars", "aud"), "CAD": ("加元", "canadian dollars", "cad"),
    "KRW": ("韩元", "krw"), "dollar": ("$", "dollar", "dollars"),
}
_UNITS = {alias: code for code, aliases in _CURRENCY.items() for alias in aliases}
_CURRENCY_MARK = re.compile("|".join(map(re.escape, _UNITS)), re.I)
_POWERS = {"万亿": 12, "trillion": 12, "billion": 9, "亿": 8, "million": 6, "万": 4, "thousand": 3}
_SHORT_POWERS = {"tn": 12, "bn": 9, "m": 6}
_BOUNDS = {
    "approx": ("约合", "大约", "接近", "近", "约", "about", "approximately", "nearly", "around"),
    "gt": ("超过", "超", "逾", "多于", "more than", "over"), "gte": ("至少", "不低于", "at least"),
    "lt": ("不足", "低于", "不到", "少于", "less than", "under"), "lte": ("不超过", "不超", "最多", "at most", "up to", "no more than"),
}
_BOUND_MAP = {alias: bound for bound, aliases in _BOUNDS.items() for alias in aliases}
_CN_NUM = "零〇一二两三四五六七八九十百千"
_AMOUNT = re.compile(
    rf"(?:(?P<bound>{'|'.join(_BOUND_MAP)})[ \t]*(?:蒸发|损失|下降|增长|增加|减少|亏损|盈利|投资|增至|降至|为|达)?[ \t]*)?"
    r"(?:(?P<pre>US\$|HK\$|[$€£]|人民币|港币|USD|HKD|CNY|EUR|JPY|GBP|CAD|AUD)[ \t]*)?"
    rf"(?<![\d.])(?P<number>[+-]?(?:\d{{1,3}}(?:,\d{{3}})+|\d+)(?:\.\d+)?|(?<![数几第{_CN_NUM}])[{_CN_NUM}]{{1,12}})"
    rf"[ \t]*(?P<scale>{'|'.join(_POWERS)}|(?:{'|'.join(_SHORT_POWERS)})(?![a-z]))?[ \t]*"
    rf"(?:(?P<post>{_CURRENCY_MARK.pattern})(?![a-z]|素|件|器件|旦))?", re.I)
_APPROX_SUFFIX = re.compile(r"\s*(?:[（(][^()（）\n]{1,52}[)）]\s*)?左右")
_DIRECTION = {"loss": r"亏损|损失|蒸发|缩水|下跌|下降|减少|\blost\b|\bloss(?:es)?\b",
              "gain": r"上涨|增加|增长|上升|\bgain(?:s|ed)?\b"}
_METRIC = {"revenue": r"营收|营业收入|销售收入|进账|\brevenue\b",
           "profit": r"净赚|利润|盈利|获利|\bprofits?\b|\bnet income\b"}


def extract_amounts(text: str):
    """Keep currency, magnitude and precision together; never infer USD from a bare dollar sign."""
    amounts = set()

    def collect(match):
        pre, post = (_UNITS.get((match[k] or "").lower()) for k in ("pre", "post"))
        if not (pre or post):
            return match[0]
        raw = match["number"].replace(",", "")
        if raw[0] in _CN_NUM:
            from .create_post import _daily_news_numeric_value
            raw = _daily_news_numeric_value(raw)
        unit = (match["scale"] or "").lower()
        scale = _POWERS.get(unit, _SHORT_POWERS.get(unit, 0))
        amount = format(Decimal(raw).scaleb(scale).normalize(), "f") if raw is not None else None
        bound = _BOUND_MAP.get((match["bound"] or "").lower(), "exact")
        if bound == "exact" and _APPROX_SUFFIX.match(text, match.end()):
            bound = "approx"
        if pre and post and pre != post and post != "dollar":
            amount = None
        amounts.add((amount, "money:" + (pre or post), bound))
        return "|" * len(match[0])

    masked = _AMOUNT.sub(collect, text) if _CURRENCY_MARK.search(text) else text
    return amounts, masked


def _amount_compatible(claim, sentence, part):
    # The same amount reported for sales is not evidence of profit. For a list
    # bind each amount to its own field, preserving sentence-level modality.
    def metric(text):
        if "、" in text:
            fields = [f for f in text.split("、") if claim in extract_amounts(f)[0]]
            if len(fields) == 1:
                text = fields[0]
        return _tags(text, _METRIC)
    direction, kind = _tags(sentence, _DIRECTION), metric(sentence)
    return (("可能" in sentence) == ("可能" in part)
            and (not direction or direction == _tags(part, _DIRECTION))
            and (not kind or kind == metric(part)))


_WEATHER_WINDOW = r"未来[\d一二三四五六七八九十两]+天(?:[（(][\d年月日至到、\s-]{3,24}[）)])?"
_WEATHER_AHEAD = r"(?=[^，,。！？；;\n]{0,24}(?:气温|降温|冷空气|雨雪|降雨|降雪|暴雪))"


def _clauses(text: str):
    # Keep decimal points and commas inside numbers or month-day-year dates.
    clauses = []
    paired = re.compile(r"\bkilled \d+ people( and )(?:injured|wounded) \d+ (?:others|people)\b"
                        r"|\b\d+ people (?:dead|(?:have been |were )killed)( and )\d+(?:,\d{3})* (?:injured|wounded)\b"
                        r"|杀害\d+人(、)致\d+人受伤|\d+人死亡(、)\d+人受伤", re.I)
    # A second casualty count can be mixed into the pair; a later mention
    # without a quantity cannot supply a competing number.
    single_pair = len(paired.findall(text)) == 1 and not any(
        _tags(other, _ROLES) & {"dead", "injured", "casualties"} and _claims(other)
        for other in re.split(r"[。！？!?；;\n]|\.(?!\d)", paired.sub("", text))
    )
    # Preserve "Dec. 2" and original string offsets for evidence citations.
    separators = (r"[。！？!?;；\n]|(?![,，]\s*至\d+(?:\.\d+)?[%％]至)(?:(?<!\d)[,，]|[,，](?!\s*\d))|(?<!\d)\.(?=\d)|"
                  r"(?<!\b(?:jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec))(?<!\bsept)\.(?!\d)")
    # A list of origins can separate a quantity from its verb. Mask only the
    # separators, then take the evidence from the unmodified text.
    boundaries = re.sub(r"\bfrom (?:[A-Z][a-z]+, ){1,4}[A-Z][a-z]+,? and [A-Z][a-z]+\b",
                        lambda m: m[0].replace(",", " "), text) if "from " in text else text
    if "aged " in boundaries.lower():
        boundaries = PERSON_AGE_ASIDE.sub(lambda m: m[0].replace(",", " "), boundaries)
    if " times" in boundaries.lower():
        boundaries = re.sub(r"\bshot [a-z -]{1,32}, an? [a-z -]{1,32},(?= [a-z\d-]+ times\b)",
                            lambda m: m[0].replace(",", " "), boundaries, flags=re.I)
    # A leading date or reporting verb governs the following clause. Mask the
    # separator only, so the quoted text and character offsets stay unchanged.
    boundaries = re.sub(r"(?<=日电)\s(?=\s*(?:\d{4}年)?\d{1,2}月\d{1,2}日)", "\n", boundaries)
    boundaries = re.sub(
        r"(?:^|(?<=[。；！？\n，,]))\s*(?:\d{4}年|今年)?\d{1,2}月(?:\d{1,2}日)?[，,]"
        r"(?=\s*[\u4e00-\u9fffA-Za-z0-9_-]{1,24}(?:发布|公布消息|公告|宣布|推出))"
        r"|在(?:当地时间)?\s*(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*日\s*(?:开幕|举办|召开)的"
        r"[^，,。！？；;\n]{1,32}(?:上|中|期间)[，,](?=[^，,。！？；;\n]{0,20}将)"
        rf"|{_WEATHER_WINDOW}[，,]{_WEATHER_AHEAD}"
        r"|(?:预计|预期)[，,](?=\s*(?:全年|本年|今年|明年|该年|本月|下月|季度))"
        r"|(?:即使|即便)[^，,。；;\n\d]{1,22}[，,](?=[^，,。；;\n\d]{0,12}也(?:将)?按)",
        lambda m: m[0][:-1] + " ", boundaries)
    start = 0
    for sep in re.finditer(separators + r"|\Z", boundaries, flags=re.I):
        part = text[start:sep.start()]
        start = sep.end()
        if not part.strip():
            continue
        # Separate explicitly paired casualty counts, never a shared negation or forecast.
        pair = single_pair and paired.search(part)
        if pair and not _tags(part, _QUALITIES) and not re.search(r"预计|可能|尚未|并非|\b(?:may|might|could|never|possibly)\b", part, re.I):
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


_OBJECT_UNITS = {
    "document": r"份(?:相关|机密|解密)?(?:文件|档案)|(?:documents?|files?)\b",
    "police": r"(?:名|位)?(?:警员|警察|民警|警力)|police(?: officers?)?\b",
    "student": r"(?:名|位)?学生|students?\b",
    "mm": r"毫米(?!汞柱)|(?:mm|millimet(?:er|re)s?)(?![a-z²³])",
    "cm": r"厘米|(?:cm|centimet(?:er|re)s?)(?![a-z²³])",
}
_OBJECT = re.compile(
    rf"(?:(?P<bound>{'|'.join(_BOUND_MAP)})\s*)?(?<![\d.数几第{_CN_NUM}])"
    rf"(?P<n>(?:\d{{1,3}}(?:,\d{{3}})+|\d+)(?:\.\d+)?|[{_CN_NUM}]{{1,12}}|\b(?:one|two|three|four|five|six|seven|eight|nine|ten)\b)"
    rf"\s*(?P<scale>{'|'.join(_POWERS)})?\s*(?:{'|'.join(f'(?P<{k}>{v})' for k,v in _OBJECT_UNITS.items())})",
    re.I)


def _counted_objects(text):
    from .create_post import _daily_news_numeric_value
    # Two events can share the day number but not the same time or status.
    for stamp in re.finditer(r"(?<!\d)(\d{1,2})\s*日\s*(\d{1,2})\s*时(?!间)", text):
        yield str(int(stamp[1])) + ":" + str(int(stamp[2])), "day_hour", "exact"
    for m in _OBJECT.finditer(text):
        if m['n'] == "一" and not m['scale'] and not m['bound'] and m.lastgroup in ("student", "police"):
            continue  # An indefinite mention need not assert a count.
        n = _daily_news_numeric_value(m['n'].replace(',', ''))
        if n is not None:
            n = str(Decimal(n).scaleb(_POWERS.get((m['scale'] or '').lower(), 0)).normalize())
        yield n, m.lastgroup, _BOUND_MAP.get((m['bound'] or '').lower(), "exact")
    # Vote fractions are thresholds, not two independent integer mentions.
    if re.search(r"多数|投票|表决|议员|票数|\b(?:vote|majority)\b", text, re.I):
        for m in re.finditer(r"([二三四五六七八九十\d])分之([一二三四五六七八九\d])"
                             r"|\b(one|two|three)[- ](half|thirds?|quarters?|fourths?)\b", text, re.I):
            denominator = (_daily_news_numeric_value(m[1]) if m[1] else
                           {"half": "2", "third": "3"}.get(m[4].lower().rstrip("s"), "4"))
            yield _daily_news_numeric_value(m[2] or m[3]) + "/" + denominator, "vote_fraction", "exact"


def _claims(text: str, *, prefix: str = ""):
    # Reuse the regression-covered ordinal/date/person parser; new units extend it.
    from .create_post import _daily_news_numeric_claims
    return _daily_news_numeric_claims(text, prefix=prefix) | _extended_claims(text) | set(_counted_objects(text))


def _tags(text: str, patterns: dict[str, str]):
    if patterns is _QUALITIES and "未来" in text and re.search(_WEATHER_WINDOW + "[，,]?" + _WEATHER_AHEAD, text):
        # A weather outlook is a forecast, not an organizational commitment.
        text = "预计" + re.sub(r"将(?=影响|下降|上升|出现|迎来|持续|再迎|较|有)", "", text)
    if patterns is _QUALITIES and "计划" in text:
        # A named project's budget is not evidence of an intention to act.
        text = re.sub(r"(?:这项|该项?|本项)计划(?=的?总(?:耗资|支出|费用))|计划(?=总耗资)", "项目", text)
        text = re.sub(r"(?<=百日)计划|(?<=千日)计划|(?<=[\d十百千]天)计划|(?<=\d{3}日)计划", "方案", text)
    if patterns is _QUALITIES and "-day" in text:
        text = re.sub(r"\b(\d+)-day plan\b", r"\1-day programme", text, flags=re.I)
    if patterns is _QUALITIES and ("即使" in text or "即便" in text):
        text = text.replace("也将按", "也按")
    if patterns is _QUALITIES and re.search("预计|预期|预测", text):
        # "预计全年将达" and "预计全年达" both describe a forecast, not a separate plan.
        text = re.sub(r"((?:预计|预期|预测)[，,]?\s*[^。！？,，；;\n将]{0,22})将(?=达|增长|下降|超过|突破|提升至|升至|降至|加息|降息)", r"\1", text)
    if patterns is _ROLES:
        # A reported total must not support either component on its own.
        text = re.sub(r"\b(?:dead|killed) or (?:wounded|injured)\b|死亡或受伤", "死伤", text, flags=re.I)
    return {name for name, pattern in patterns.items() if re.search(pattern, text, re.I)}


def _entities(text: str):
    # Currency suffixes in “18亿欧元的合资公司” are not part of the entity.
    named_text = extract_amounts(text)[1] if "公司" in text and _CURRENCY_MARK.search(text) else text
    named_text = re.sub(r"(?:回归|返回|重返)(?:这家|该)?公司", "", named_text)
    # The actor and preceding verb are not part of the name of an organization.
    named_text = named_text.replace("二十国集团", " 二十国集团")
    named_text = re.sub(r"(?:要求|敦促)(?=其?政府)", " ", named_text).replace("其政府", " 政府")
    if "分别" in named_text:
        named_text = re.sub(r"(?<=公司)[和与及]", "、", named_text)
    named_text = re.sub(r"(?<=\d)[年月日](?=(?:该)?(?:公司|集团|政府|法院))", "", named_text)
    # ASCII word boundaries keep a model identifier intact when it touches Chinese text.
    entities = set(re.findall(r"[\u4e00-\u9fff]{1,20}(?:公司|集团|政府|法院)|(?a:\b[A-Z][\w-]+(?:\.\d+)*(?:\s+(?:Corp|Inc|Ltd))?\b)", named_text))
    subject = re.match(r"\s*([\u4e00-\u9fff]{2,20}?)(?:计划|拟|已|将)?(?:裁员|招聘|召回|解雇|录用)", text)
    if subject:
        entities.add(subject[1])
    generic = {"The", "A", "At", "Three", "One", "Two", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
               "AI", "CEO", "CFO", "CTO", "该公司", "这家公司", "公司", "集团", "政府"}
    return entities-generic


def _unambiguous(part: str, sentence: str) -> bool:
    # A bag of numbers and roles cannot associate two casualty counts. Preserve
    # an exact clause, otherwise require a narrower evidence span or a rewrite.
    roles = _tags(part, _ROLES)-{"announcement", "incident"}
    if roles == {"dead", "injured"} and not _tags(sentence, _ROLES):
        # A singular identified role (e.g. a witness) is not a casualty count.
        if all(unit == "person_mention" or unit.startswith("age:") for _, unit, _ in _claims(sentence)):
            return True
    if (roles == {"dead", "injured"} and re.fullmatch(r"(?:造成|导致)?一人死亡、另?一人受伤", sentence.strip())
            and re.search(r"\b(?:one person dead and (?:wounded|injured)|killing[\s\u200b-\u200d]+one person and (?:wounding|injuring))"
                          r" another(?=\s+(?:at|in|on|before)\b|\s*$)", part, re.I)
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
        if match[0].endswith("将") and prefix.endswith(("线报后，", "线索后，", "通报后，")):
            prefix = re.sub(r"(?:接获|收到)[^，。；]{1,42}(?:线报|线索|通报)后", "接报后", prefix)
        if _tags(prefix, _QUALITIES) or re.search(r"预计|可能|尚未|未能|未获|不会|如果|假如|若|待表决|明天|明日|下周|未来|准备|打算|届时|即将", prefix):
            return match[0]
        return match[1] + "把"

    text = re.sub(
        rf"(?<![^{stop}])([^{stop}]*(?:(?:一致投票(?:决定|通过)?|表决通过)[，,]|全票通过(?:决定)?[，,]?)\s*)将"
        rf"(?={RATE_RAISE_OBJECT}|{_RATE_OBJECT}调至)",
        use_disposal,
        text,
    )
    if "将" in text and "改为" in text:
        text = re.sub(
            rf"(?<![^{stop}])([^{stop}]*?(?:已|已经|私自|擅自))将"
            r"(?=\s*\d+\s*(?:毫|厘)米[^，。；\n]{0,16}改为\s*\d+\s*(?:毫|厘)米)",
            use_disposal, text)
    if re.search(r"将一[名位]", text):
        # A hypothetical event inside a received tip is not a hypothetical disposition.
        text = re.sub(
            rf"(?<![^{stop}])([^{stop}]*?(?:已|已经|随后|后[，,]?|昨日|昨天|警方|救援人员))将"
            r"(?=一[名位](?:\d{1,3}岁)?(?:男子|女子|患者|乘客)(?:预防性)?(?:拘留|送往|送医|救出|移交))",
            use_disposal, text,
        )
    year = re.match(r"\d{4}(?=-|$)", published_at or "")
    if year:
        text = re.sub(rf"(?<![^{stop}])([^{stop}]*于(\d{{4}})年)将(?=[其之它](?:列为|定为|认定为))",
                      lambda m: use_disposal(m) if m[2] < year[0] else m[0], text)
        text = re.sub(rf"(?<![^{stop}])([^{stop}]*?(\d{{4}})年(?:正式|已)?)将(?=[^{stop}]{{1,16}}从[^{stop}]{{1,30}}改为)",
                      lambda m: use_disposal(m) if m[2] < year[0] else m[0], text)
    return text


def _year_boundary(text: str, year: str) -> str:
    """A date attached to the start of an interval cannot prove its end."""
    mark = re.search(rf"(?<!\d){re.escape(year)}(?!\d)年?", text)
    if not mark:
        return ""
    if text.startswith(("底", "末"), mark.end()):
        return "year_end"
    if text.startswith("初", mark.end()):
        return "year_start"
    before = text[:mark.start()].rstrip()
    if re.search(r"(?:截至|直至|至|持续到|延长到|关押到|\buntil|\bthrough)$", before, re.I):
        return "end"
    if (re.search(r"(?:自从?|从|\bfrom|\bsince(?:\s+(?:the )?(?:start|beginning) of [^\d,;.]{1,82})?)$",
                  before, re.I) or re.match(r"(?:起|以来)", text[mark.end():])):
        return "start"
    return ""


# Compound identifiers must occur intact, not as two unrelated numbers.
_FIGURE = re.compile(r"\d+[/／]\d+决赛|\d{4}财年[上下]半年|\d+(?:[+＋](?:\d+|[A-Za-zＡ-Ｚａ-ｚ])){2,}"
                     r"|\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")
_LOCAL_UNIT = re.compile(r"[万亿]?(?:家|起|台|只|股|个(?!月|百分点)|所|辆|艘|架|份|场|件|座|项|套|枚|部)"
                         r"|(?:千|兆|吉)瓦|平方(?:千)?米|纳米|公里|英里|厘米|℃|度|寸|岁|免赔额|时(?!间)|日(?!本)")
_INTERVAL = re.compile(r"\s*(?:至|到|[-~～–—])\s*(\d+(?:\.\d+)?)\s*")
_DELTA = re.compile(r"([\u4e00-\u9fff]{2,4}?)(?:进一步|同比|环比|累计|平均)?"
                    r"(提升|提高|增加|增长|上升|减少|降低|下降|下滑)了?(?:多达|约|近|至少|超过)?$")


def _figure_value(match):
    value = normalize("NFKC", match[0]).replace(",", "")
    if "." in value and match.string[match.end():].lstrip().startswith(("%", "％", "个百分点")):
        return value.rstrip("0").rstrip(".")
    return value


def _figure_keys(text, match, context=""):
    """Only compare like contexts present in both texts, not translated or converted units."""
    right = text[match.end():match.end() + 32].lstrip()
    interval = _INTERVAL.match(right)
    unit = _LOCAL_UNIT.match(right, interval.end() if interval else 0)
    if unit:
        name = "度" if unit[0] == "℃" else unit[0]
        yield ("range", name, interval[1]) if interval else ("unit", name)
    after = re.match(r"[\u4e00-\u9fff]{5,8}", right)
    if after:
        yield ("after", after[0])
    if re.match(r"日(?:凌晨|早晨|上午|下午|午后|傍晚|晚间|晚上)", right):
        yield ("time", right[:3])
    if right.startswith("日") and text[:match.start()].rstrip().endswith("截至"):
        yield ("deadline", "日")
    left = text[max(0, match.start() - 52):match.start()].rstrip()
    if len(match[0]) == 4 and re.search(
            r"(?:首次|第一次)(?:电话)?通话[^\d，。；]{0,8}$|\bfirst (?:phone )?call\b[^.;!?\d]{0,16}$", left, re.I):
        yield ("first_call", "year")
    if len(match[0]) == 4 and (re.search(r"\b(?:another|a separate) (?:case|lawsuit) in$", left, re.I)
            or re.search(r"另(?:在|于)$", left) and re.match("年判", right)):
        yield ("separate_case", "year")
    if len(match[0]) == 4 and (re.search(r"\bwon the judg(?:e)?ment in$", left, re.I)
            or left.endswith("陪审团于") and right.startswith("年判")):
        yield ("judgment", "year")
    if right.startswith(("秒", "毫秒", "分钟", "小时")):
        version = r"(公开版|正式版|旧版|新版|预览版|测试版|稳定版|重构版)"
        variant = re.search(version + r"[^版，。；、\d]{0,18}$", left)
        if variant:
            yield ("version", variant[1], "秒" if right[0] == "秒" else right[:2])
        # A benchmark following a semicolon can inherit the subject. Never
        # carry it over an explicit version, another sentence or a second test.
        window = (context[-64:] + left)[-80:]
        if re.search(r"重构(?:预览|测试|正式)?版[^版。！？；]{0,40}(?:；(?:官方)?实测[^版。！？；，\d]{0,14})?$", window):
            yield ("rebuild", "秒" if right[0] == "秒" else right[:2])
    if right.startswith(("%", "％", "个百分点")):
        if re.fullmatch(r"[\u4e00-\u9fff]{3}率", left[-4:]):
            yield ("metric", left[-4:], "points" if right[0] == "个" else "percent")
        delta = _DELTA.search(left)
        if delta and not re.search(r"(?:上|去|前|本)(?:月|年|季度|周|期|季)$|同期$", delta[1]):
            yield ("change", delta[1], delta[2] in ("提升", "提高", "增加", "增长", "上升"))


def _unmatched_figure(sentence, source_figures, claims, prefix):
    """Audit uncatalogued quantities and IDs without breaking translations or unit conversions."""
    for match in _FIGURE.finditer(sentence):
        value = _figure_value(match)
        if value in source_figures[None]:
            for key in _figure_keys(sentence, match, prefix):
                if key in source_figures and value not in source_figures[key]:
                    return True
                if key[0] == "change" and key not in source_figures and ("change", key[1], not key[2]) in source_figures:
                    return True
            continue
        # If hiding the digits removes a typed claim, the stricter alignment below
        # already checks its normalized value, including e.g. “five hundred” vs 500.
        masked = sentence[:match.start()] + "|" + sentence[match.end():]
        if not claims or not claims.difference(_claims(masked, prefix=prefix)):
            return True
    return False


def article_only_text(text: str) -> str:
    """Keep the article, not timestamps and headlines in the publisher's recommendation feed."""
    # A player error and its quoted caption can add negation and future tense
    # to the first wire sentence. Do not guess where unquoted captions end.
    text = re.sub(r'(?im)^[ \t]*this video can ?not be played[ \t]+["“][^"”\n]{1,150}["”][ \t]+[-–][ \t]+',
                  "", text)
    return re.split(r"\s+推荐阅读\s+|(?:[（(]\s*责任编辑\s*[：:][^）)\r\n]{1,36}[）)]|全文\s*共\s*\d+\s*页\s*下一页)"
                    r"\s*(?:关闭|推荐阅读)(?=\s|$)", text, maxsplit=1)[0].rstrip()


def _rate_changes(part: str):
    """Bind explicit price changes in order, e.g. A、B分别涨1%和2%."""
    if "%" not in part and "％" not in part:
        return {}
    match = re.fullmatch(r"([\w、]{1,64}?)(分别)?(上涨|上升|下跌|下降|涨|跌)(.+)", re.sub(r"\s+", "", part))
    if not match:
        return {}
    names = re.split(r"[、与和及]", match[1]) if match[2] else [match[1]]
    values = re.split(r"[、与和及]", match[4])
    if len(names) != len(values) or len(set(names)) != len(names):
        return {}
    changes = {}
    for name, value in zip(names, values):
        rate = re.fullmatch(r"(超过?|约|近|逾|至少)?(\d+(?:\.\d+)?)[%％]", value)
        if not name or not rate:
            return {}
        changes[name] = (match[3] in {"涨", "上涨", "上升"}, _BOUND_MAP.get(rate[1], "exact"), Decimal(rate[2]))
    return changes


def _joint_injury_report(source, sentence):
    """Bind a non-numeric injury clause to the same incident as the death toll."""
    toll = re.fullmatch(r"(?:造成|导致)?(?:至少)?(\d+)(人|名平民)(?:死亡|遇难)、(?:另有)?多人受伤", sentence.strip())
    if not toll:
        return False
    victims = "civilians" if toll[2] == "名平民" else "(?:people|civilians)"
    death = rf"\b(?:deaths of|killed) (?:at least )?{toll[1]} {victims}\b"
    injuries = r"\b(?:adding(?: that)?|and|while) (?:at least )?(?:[2-9]|\d{2,}) (?:people|others|civilians) were (?:wounded|injured)\b"
    return any(re.search(death + r".{0,200}?" + injuries, part, re.I)
               and not _tags(part, _QUALITIES)
               and not re.search(r"\b(?:elsewhere|separate|another|previous|different|may|might|could|never)\b", part, re.I)
               for part in re.split(r"[.!?;\n]", source))


def review_numeric_claims(text: str, bundle: EvidenceBundle) -> list[ReviewIssue]:
    source = article_only_text(bundle.snapshot)
    evidence = [(part, _claims(part)) for part in _clauses(_explicit_disposals(source, bundle.published_at))]
    source_figures = {None: set()}
    for match in _FIGURE.finditer(source):
        value = _figure_value(match)
        source_figures[None].add(value)
        for key in _figure_keys(source, match):
            source_figures.setdefault(key, set()).add(value)
    rates = {part: changes for part, _ in evidence if (changes := _rate_changes(part))}
    subjects = {name for changes in rates.values() for name in changes}
    issues = []
    normalized = _explicit_disposals(text, bundle.published_at)
    offset = 0
    for sentence in _clauses(normalized):
        # Disposal normalization is length-preserving but can change clause boundaries.
        start = normalized.index(sentence, offset)
        offset = start + len(sentence)
        original = text[start:offset]
        prefix = normalized[:start] if "这" in sentence or re.search("人(?:死亡|遇难|受伤)|秒|分钟|小时", sentence) else ""
        claims = _claims(sentence, prefix=prefix)
        if _unmatched_figure(sentence, source_figures, claims, prefix):
            issues.append(ReviewIssue("unsupported_numeric_claim", "text", field="content",
                                      evidence_id=bundle.snapshot_hash, repairable=True,
                                      verdict="unresolved", clause=original.strip()))
            continue
        if not claims:
            continue
        roles, quality, entities = _tags(sentence, _ROLES), _tags(sentence, _QUALITIES), _entities(sentence)
        if roles == {"dead", "injured"} and _joint_injury_report(source, sentence):
            # Only the death count has a numeric claim. Its exact bound still has to match.
            roles = {"dead"}
        for claim in claims:
            matches = [part for part, values in evidence if claim[0] is not None and claim in values]
            if claim[1].startswith("money:"):
                matches = [part for part in matches if _amount_compatible(claim, sentence, part)]
            if claim[1] == "%" and rates:
                for name, change in _rate_changes(sentence).items():
                    if name in subjects and claim[0] is not None and Decimal(claim[0]) == change[2]:
                        matches = [part for part in matches if rates.get(part, {}).get(name) == change]
            if claim[1] == "calendar_year" and matches and (boundary := _year_boundary(sentence, claim[0])):
                matches = [part for part in matches if _year_boundary(part, claim[0]) == boundary]
            if claim[1] == "calendar_month" and matches:
                deadline = r"\bby [a-z]+ \d{4}\b|最迟(?:于|在)?\s*\d{4}年|月(?:底)?(?:以)?前"
                matches = [part for part in matches if bool(re.search(deadline, part, re.I))
                           == bool(re.search(deadline, sentence, re.I))]
            # Some publishers put the product/market in the headline and the
            # absolute year in the next sentence. Require both, not a bag of names.
            if claim[1] == "calendar_year" and matches and "暂无国内" in sentence:
                plan = re.fullmatch(r"([A-Z][A-Za-z\d.-]{0,20}\d(?:[\u4e00-\u9fff]{1,8}版)?)"
                                    r"(\d{4})年内暂无国内(上市|发售)计划", re.sub(r"\s", "", sentence))
                year = re.match(r"\d{4}", bundle.published_at or "")
                if plan and year and int(plan[2]) == int(year[0]) + 1:
                    model, event = re.escape(plan[1]), plan[3]
                    compact = re.sub(r"\s", "", source)
                    if (re.search(rf"(?<![A-Za-z0-9]){model}明年国内暂不{event}", compact)
                            and re.search(rf"(?<![A-Za-z0-9]){model}[^。！？]{{0,128}}。考虑到国内[^。，]{{1,30}}，"
                                          rf"{plan[2]}年内暂无{event}计划", compact)):
                        continue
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
