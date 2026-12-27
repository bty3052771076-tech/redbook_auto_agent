"""Evidence-based, conversation-scoped goal accounting."""

import sys
import time
from uuid import uuid4

GENERATION = {"generate_news", "generate_digest"}
STAGES = {"local": "本地生成", "reviewed": "审查通过", "saved": "平台草稿已确认"}


def event_time() -> float:
    """Keep sub-tick ordering across processes on Windows with coarse wall time."""
    if sys.platform == 'win32' and time.get_clock_info('time').resolution >= 0.001:
        from ctypes import byref, c_uint64, windll

        stamp = c_uint64()
        windll.kernel32.GetSystemTimePreciseAsFileTime(byref(stamp))
        # FILETIME uses 100 ns intervals from 1601; the database stores Unix seconds.
        return (stamp.value - 116444736000000000) / 10_000_000
    return time.time()


def delivery_goal(delivery, text, message_id, *, previous=None, day=None, permissions=None):
    from .dialogue_batch import DAILY_COLUMNS, batch_date, explicit_requirements
    targets = delivery.get('targets', {})
    if (not targets or set(targets) - set(DAILY_COLUMNS)
            or any(type(n) is not int or not 1 <= n <= 30 for n in targets.values())
            or sum(targets.values()) > 100):
        raise ValueError('DELIVERY_TARGET_INVALID: 栏目数量必须为1至30，总数不超过100')
    reqs = explicit_requirements(text)
    goal = {'id': uuid4().hex, 'version': (previous or {}).get('version', 0) + 1,
            'state': 'active', 'objective': text, 'source_message_id': message_id,
            'started_at': event_time(), 'turns': 0, 'max_turns': 50, 'auto': True,
            'stage': 'saved' if delivery.get('save') else 'local', 'target': sum(targets.values()),
            'delivery': {'targets': dict(targets), 'save': bool(delivery.get('save'))},
            'batch_date': day or batch_date(), 'authorized': permissions or {}, 'stalled': 0}
    if reqs:
        goal['requirements'] = reqs
    return goal


def merge_supplemental_goal(goal, text, message_id, *, extra_request=None):
    """在同一对话未完成目标上合并用户的补充主题要求或新增栏目，保留已有稿件与回执。"""
    import re
    from .dialogue_batch import daily_request, explicit_requirements

    text = (text or '').strip()
    if not text or not goal.get('auto') or not goal.get('delivery'):
        return goal, False
    seen_ids = list(goal.get('supplement_message_ids') or [])
    if message_id and (message_id == goal.get('source_message_id') or message_id in seen_ids):
        return goal, False

    new_reqs = explicit_requirements(text)
    existing_reqs = list(goal.get('requirements') or [])
    existing_topics = {str(r.get('topic') or '').lower() for r in existing_reqs}
    added_reqs = [r for r in new_reqs if str(r.get('topic') or '').lower() not in existing_topics]

    targets = dict(goal['delivery']['targets'])
    slots = {k: dict(v) for k, v in (goal.get('slots') or {}).items()}
    additive = bool(re.search(r'再(?:加|生成|写|来|补)|新增|追加|多(?:写|加|来)|另外再', text))
    authorized = goal.get('authorized') or {}
    confirmed_generation = (
        not authorized.get('generate') and not additive
        and bool(re.match(r'^(?:请)?生成', text))
        and daily_request(text).get('targets') == targets
    )
    added_targets = False
    if extra_request and extra_request.get('targets'):
        for col, count in extra_request['targets'].items():
            old_count = targets.get(col, 0)
            new_count = (old_count + count) if (old_count and additive) else max(old_count, count)
            if new_count > old_count and sum(targets.values()) - old_count + new_count <= 100 and new_count <= 30:
                targets[col] = new_count
                added_targets = True
                if goal.get('accounting_version') == 2:
                    for idx in range(old_count, new_count):
                        slot_id = f'{col}:{idx + 1:02d}'
                        if slot_id not in slots:
                            slots[slot_id] = {
                                'slot_id': slot_id, 'column': col, 'version': 1,
                                'post_id': None, 'current_revision': None, 'state': 'pending',
                                'history': [], 'generation_attempts': 0, 'replacements_used': 0,
                                'active_action_id': None, 'active_reservation_key': None,
                                'delivery_receipt': None,
                            }

    if not added_reqs and not added_targets and not confirmed_generation:
        return goal, False

    merged_reqs = existing_reqs + added_reqs
    updated = {
        **goal,
        'version': goal.get('version', 0) + 1,
        'state': 'active',
        'stalled': 0,
        'objective': (goal.get('objective', '') + '；补充要求：' + text)[:4000],
        'target': sum(targets.values()),
        'delivery': {**goal['delivery'], 'targets': targets},
        'supplement_message_ids': ([*seen_ids, message_id] if message_id else seen_ids)[-30:],
    }
    if merged_reqs:
        updated['requirements'] = merged_reqs
    if confirmed_generation:
        updated['authorized'] = {**authorized, 'generate': True}
    if goal.get('accounting_version') == 2:
        updated['slots'] = slots
    updated.pop('ended_at', None)
    return updated, True


def correct_topic_requirements(goal):
    """Repair legacy soft-preference matches without discarding explicit requirements."""
    from .dialogue_batch import explicit_requirements, is_quality_only_topic
    if not goal.get('requirements'):
        return goal
    text = goal.get('objective', '')
    explicit = {req['topic'] for req in explicit_requirements(text)}
    corrections = [req for req in goal.get('requirements', [])
                   if req.get('kind') == 'topic' and (is_quality_only_topic(str(req.get('topic') or ''))
                       or (req.get('topic') and req['topic'] not in explicit and '具有' + req['topic'] in text))]
    if corrections:
        # Keep the original request and correction evidence; normal draft review still applies.
        goal = {**goal, 'requirements': [req for req in goal['requirements'] if req not in corrections],
                'requirement_corrections': [*goal.get('requirement_corrections', []),
                    {'reason': 'quality_condition_not_topic', 'requirements': corrections}]}
    return goal


def settle_delivery(goal, inventory, actions):
    from .dialogue_batch import verify_daily_delivery
    goal = correct_topic_requirements(goal)
    empty_cols = []
    if goal.get('slots'):
        for col in goal['delivery']['targets']:
            col_slots = [s for s in goal['slots'].values() if s.get('column') == col]
            if col_slots and all(s.get('state') == 'no_qualified_items' for s in col_slots):
                empty_cols.append(col)
    enriched_inventory = {**inventory, 'empty_confirmed_columns': empty_cols} if empty_cols else inventory
    complete, report = verify_daily_delivery(
        goal['delivery'], enriched_inventory, requirements=goal.get('requirements')
    )
    progress = sum(
        (0 if row.get('fallback_unqualified') or row.get('is_duplicate') else 1)
        + bool(row.get('image_count') and not row.get('fallback_unqualified') and not row.get('is_duplicate'))
        + bool(row.get('saved_platform_draft'))
        for row in inventory['drafts']
    )
    signature = delivery_signature(goal, inventory, actions)
    stalled = 0 if signature != goal.get('progress_signature') else goal.get('stalled', 0) + 1
    updated = {**goal, 'turns': goal['turns'] + 1, 'progress': progress, 'stalled': stalled,
               'progress_signature': signature,
               'state': 'completed' if complete else 'blocked' if stalled >= 3 else 'active', 'reason': report}
    if complete:
        updated['ended_at'] = event_time()
    return updated


def goal_evidence(goal, actions):
    posts = {stage: set() for stage in STAGES}
    materials = set()
    actions_done = set()
    for row in actions:
        if (not goal["started_at"] <= row["created_at"] <= goal.get("ended_at", float("inf"))
                or row["status"] != "succeeded"):
            continue
        result = row["result"]
        if result.get("ok") is False or result.get("status") == "uncertain":
            continue
        tool = row["tool"]
        ids = {item for item in [*(result.get("post_ids") or []), result.get("post_id")]
               if isinstance(item, str) and item}
        if tool in GENERATION:
            if not result.get("fallback_unqualified") and result.get("quality_passed") is not False:
                posts["local"].update(ids)
        elif tool == "review_draft" and result.get("passed") is True:
            post_id = row.get("arguments", {}).get("post_id")
            posts["reviewed"].update(ids | ({post_id} if post_id else set()))
        elif tool in {"save_draft", "reconcile_draft"} and result.get("platform_receipt_confirmed") is True:
            posts["saved"].update(ids)
        elif tool in {"news_search", "list_materials"} and not result.get("query_gap"):
            materials.update(item["material_id"] for item in result.get("materials", [])
                             if item.get("material_id"))
        elif tool == "create_image":
            actions_done.update((tool, post_id) for post_id in ids)
        elif tool in {"sync_account", "knowledge_search", "mcp_call"}:
            actions_done.add((tool,))
    counts = {stage: len(ids) for stage, ids in posts.items()}
    if goal.get('slots'):
        active = {slot.get('post_id') for slot in goal['slots'].values()} - {None, ''}
        counts = {stage: len(ids & active) for stage, ids in posts.items()}
    return counts, sum(counts.values()) + len(materials) + len(actions_done)


def delivery_signature(goal, inventory, actions=None):
    """汇总可核验交付、质量结论与名额状态签名；单纯重复读取不会改变此签名。"""
    import hashlib
    import json
    reviewed = {}
    if actions:
        for act in actions:
            if act.get('tool') == 'review_draft' and act.get('status') == 'succeeded':
                pid = (act.get('arguments') or {}).get('post_id') or (act.get('result') or {}).get('post_id')
                if pid and pid not in reviewed:
                    res = act.get('result') or {}
                    reviewed[pid] = (res.get('passed'), res.get('revision_fingerprint'))
    rows = [(row['post_id'], row.get('revision_fingerprint'), bool(row.get('image_count')),
             bool(row.get('saved_platform_draft')), bool(row.get('local_ready', True)),
             bool(row.get('quality_failed')), reviewed.get(row['post_id']))
            for row in inventory['drafts']]
    slots = [(key, value.get('version'), value.get('post_id'), value.get('state'))
             for key, value in goal.get('slots', {}).items()]
    return hashlib.sha256(json.dumps([sorted(rows, key=lambda r: r[0]), sorted(slots, key=lambda s: s[0])],
                                     sort_keys=True, default=str).encode()).hexdigest()


def settle_goal(goal, actions):
    counts, progress = goal_evidence(goal, actions)
    turns = goal["turns"] + 1
    stage = goal["stage"]
    if stage in counts and counts[stage] >= goal["target"]:
        state, reason = "completed", "已核对目标所需的交付记录。"
        goal = {**goal, "ended_at": event_time()}
    elif turns >= goal["max_turns"]:
        state, reason = "blocked", "已到轮次上限，现有产物保留。可调整上限后恢复。"
    elif progress <= goal.get("progress", 0):
        state = "blocked"
        reason = ("本轮没有新的可核验进展。补充要求后恢复，或核对产物并确认完成。"
                  if stage == "manual" else "本轮没有新的可核验进展，请检查结果或补充要求后恢复。")
    else:
        state, reason = "active", ""
    return {**goal, "state": state, "reason": reason, "turns": turns, "progress": progress}
