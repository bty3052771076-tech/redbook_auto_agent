"""Delivery accounting helpers; callers hold the PostgreSQL session row lock."""

from .dialogue_batch import is_managed

GENERATION = {'generate_news', 'generate_digest'}
LOCAL_WRITES = {'create_image', 'revise_draft', 'review_draft'}
WRITES = GENERATION | LOCAL_WRITES | {'save_draft'}
PENDING = {'running', 'pending', 'queued', 'uncertain'}


def post_ids(action):
    result = action.get('result') or {}
    return {p for p in [*(result.get('post_ids') or []), result.get('post_id')]
            if isinstance(p, str) and p}


def slot_for_post(goal, post_id):
    return next((s for s in goal.get('slots', {}).values() if s.get('post_id') == post_id and post_id), None)


def generation_used(goal, column):
    keys = {key for key, bucket in goal.get('reservations', {}).items()
            if bucket.partition(':')[0] in GENERATION and bucket.partition(':')[2] == column}
    return max(len(keys), goal.get('generation_attempts', {}).get(column, 0))


def generation_available(goal, column):
    target = goal['delivery']['targets'].get(column, 0)
    # Managed generation is bounded by vacant slots, not failed calls.
    if is_managed(goal.get('objective', '')):
        return target > 0
    return generation_used(goal, column) < 2 * target


def replacement_available(goal, slot):
    return is_managed(goal.get('objective', '')) or slot.get('replacements_used', 0) < 2


def _effective_bucket_usage(goal, tool, bucket):
    """统计有效消耗的动作预算：确定未开始写入的预检拦截或单次可恢复网络超时允许受限补偿。"""
    refs = goal.get('reservation_slots', {})
    raw_keys = [key for key, b in goal.get('reservations', {}).items() if b == bucket]
    if not raw_keys:
        return 0
    not_started_count = 0
    transient_count = 0
    effective = 0
    for key in raw_keys:
        ref = refs.get(key) or {}
        if tool == 'save_draft' and ref.get('not_started_failed') and not_started_count < 2:
            # 保存前的本地审查失败或版本预检未接触平台，最多豁免2次前置纠正，不永久锁死保存机会。
            not_started_count += 1
            continue
        if ref.get('transient_failed') and transient_count < 1:
            # 确定无副作用的暂时性超时/限流允许最多补偿1次重试。
            transient_count += 1
            continue
        effective += 1
    return effective


def scope_reason(goal, tool, bucket, *, limit=None):
    """Return a reason code (empty when allowed); not a substitute for reservation."""
    prefix, _, identity = bucket.partition(':')
    if prefix != tool:
        return 'POST_OUT_OF_SCOPE'
    slots = list(goal.get('slots', {}).values())
    if tool in GENERATION:
        target = goal.get('delivery', {}).get('targets', {}).get(identity, 0)
        if not target or not any(s['column'] == identity for s in slots):
            return 'POST_OUT_OF_SCOPE'
        if not generation_available(goal, identity):
            return 'ATTEMPT_BUDGET_EXHAUSTED'
        if identity == 'ai_wool' and all(s.get('state') == 'no_qualified_items' for s in slots if s['column'] == identity):
            return 'NO_QUALIFIED_ITEMS_CONFIRMED'
        candidates = [s for s in slots if s['column'] == identity and not s.get('post_id')]
        if any(not s.get('active_reservation_key') and not s.get('active_action_id') for s in candidates):
            return ''
        if candidates or any(s.get('active_reservation_key') or s.get('active_action_id')
                             for s in slots if s['column'] == identity):
            return 'ACTIVE_ACTION_PENDING'
        return ('TARGET_ALREADY_DELIVERED' if all(s.get('state') == 'confirmed'
                for s in slots if s['column'] == identity) else 'REPLACEMENT_REQUIRED')
    if identity:
        slot = slot_for_post(goal, identity)
        if not slot:
            return 'POST_OUT_OF_SCOPE'
        if tool in WRITES and (slot.get('active_reservation_key') or slot.get('active_action_id')):
            return 'ACTIVE_ACTION_PENDING'
        if tool in WRITES and (slot.get('delivery_receipt') or slot.get('state') == 'confirmed'):
            return 'TARGET_ALREADY_DELIVERED'
    if limit is not None and _effective_bucket_usage(goal, tool, bucket) >= limit:
        return 'ATTEMPT_BUDGET_EXHAUSTED'
    return ''


def migrate_slots(goal, inventory, actions):
    """Migrate once, refusing ambiguous or still-active legacy generation."""
    if goal.get('accounting_version') == 2:
        return goal
    targets = goal['delivery']['targets']
    drafts = inventory.get('drafts', [])
    if inventory.get('batch_date') != goal['batch_date']:
        raise ValueError('DELIVERY_MIGRATION_CONFLICT: batch date changed')
    by_post = {d['post_id']: d for d in drafts}
    if (len(by_post) != len(drafts) or any(not d['post_id'] or d.get('column') not in targets
            or d.get('batch_date', goal['batch_date']) != goal['batch_date']
            or d['post_id'] in goal.get('excluded_post_ids', []) for d in drafts)):
        raise ValueError('DELIVERY_MIGRATION_CONFLICT: invalid inventory ownership')
    slots = {}
    for column, target in targets.items():
        current = [d for d in drafts if d['column'] == column]
        if len(current) > target:
            raise ValueError('DELIVERY_MIGRATION_CONFLICT: inventory exceeds target')
        for index in range(target):
            draft = current[index] if index < len(current) else {}
            identity = f'{column}:{index + 1:02d}'
            receipt = bool(draft.get('current_draft_receipt') or draft.get('saved_platform_draft'))
            slots[identity] = {'slot_id': identity, 'column': column, 'version': 1,
                'post_id': draft.get('post_id'), 'current_revision': draft.get('revision_fingerprint'),
                'state': 'confirmed' if receipt else 'text_ready' if draft else 'pending',
                'history': [], 'generation_attempts': 0, 'replacements_used': 0,
                'active_action_id': None, 'active_reservation_key': None,
                'delivery_receipt': ({'post_id': draft['post_id'],
                    'revision_fingerprint': draft.get('revision_fingerprint')} if receipt else None)}
    reservations = dict(goal.get('reservations', {}))
    relevant = {}
    for action in actions:
        if action['tool'] not in GENERATION:
            continue
        key = action['dedupe_key']
        if key not in reservations and action['created_at'] < goal.get('started_at', 0):
            continue
        ids = post_ids(action)
        if ids and ids <= set(goal.get('excluded_post_ids', [])) and key not in reservations:
            continue
        column = action.get('arguments', {}).get('column')
        if key in reservations:
            column = reservations[key].partition(':')[2]
        if not column:
            columns = {by_post[p]['column'] for p in ids if p in by_post}
            column = next(iter(columns)) if len(columns) == 1 else (
                'ai_digest' if action['tool'] == 'generate_digest' else 'daily_news')
        if column not in targets:
            raise ValueError('DELIVERY_MIGRATION_CONFLICT: generation column unmapped')
        reservations.setdefault(key, action['tool'] + ':' + column)
        if action['status'] in PENDING:
            raise ValueError('ACTIVE_ACTION_PENDING: legacy generation has not settled')
        if ids - by_post.keys():
            raise ValueError('DELIVERY_MIGRATION_CONFLICT: generation product missing')
        relevant[key] = action
    migrated = {**goal, 'accounting_version': 2, 'slots': slots, 'reservations': reservations,
                'reservation_slots': {}, 'generation_attempts': {},
                'progress_revision': goal.get('progress_revision', 0)}
    for key, bucket in reservations.items():
        tool, _, column = bucket.partition(':')
        if tool not in GENERATION:
            continue
        if key not in relevant:
            raise ValueError('ACTIVE_ACTION_PENDING: legacy generation reservation unresolved')
        ids = post_ids(relevant[key])
        candidates = [s for s in slots.values() if s['column'] == column]
        if len(ids) > 1:
            raise ValueError('DELIVERY_MIGRATION_CONFLICT: generation returned multiple products')
        slot = next((s for s in candidates if s['post_id'] in ids), None)
        slot = slot or min(candidates, key=lambda s: s['generation_attempts'])
        slot['generation_attempts'] += 1
        migrated['reservation_slots'][key] = {'slot_id': slot['slot_id'], 'version': 1,
            'post_id': next(iter(ids), None), 'tool': tool}
    migrated['generation_attempts'] = {c: generation_used(migrated, c) for c in targets}
    known_products = set().union(*(post_ids(a) for a in relevant.values())) if relevant else set()
    for slot in slots.values():
        if slot['post_id'] and slot['post_id'] not in known_products:
            # Imported legacy files still represent a real generation, even without a dialogue action.
            slot['generation_attempts'] += 1
            migrated['generation_attempts'][slot['column']] += 1
    for action in actions:
        slot = slot_for_post(migrated, action.get('arguments', {}).get('post_id'))
        if not slot:
            slot = next((s for s in slots.values() if s['post_id'] and s['post_id'] in post_ids(action)), None)
        if not slot or action['tool'] not in WRITES | {'reconcile_draft'}:
            continue
        result = action.get('result') or {}
        if action['tool'] in WRITES and action['status'] in PENDING:
            raise ValueError('ACTIVE_ACTION_PENDING: legacy candidate writer has not settled')
        if result.get('platform_receipt_confirmed') is True:
            if not slot.get('delivery_receipt'):
                slot['delivery_receipt'] = {'post_id': slot['post_id'], 'action_id': action['id'],
                                           'revision_fingerprint': result.get('revision_fingerprint')}
        elif action['tool'] == 'save_draft':
            code = action.get('error_code') or result.get('error_code') or result.get('code')
            if not (action['status'] == 'failed' and (code == 'DRAFT_REVIEW_FAILED'
                    or result.get('side_effect_state') == 'not_started')):
                raise ValueError('WRITE_UNCERTAIN: legacy platform write is unresolved')
    return migrated


def finish_slot(goal, action):
    """Fence old completions by their reservation's slot version."""
    reference = goal.get('reservation_slots', {}).get(action['dedupe_key'])
    slot = goal.get('slots', {}).get((reference or {}).get('slot_id'))
    if not slot or slot['version'] != reference['version']:
        return False
    result = action['result']
    if (action['tool'] == 'reconcile_draft' and action['status'] == 'succeeded'
            and result.get('platform_receipt_confirmed') is True
            and result.get('revision_fingerprint')
            and result['revision_fingerprint'] == slot.get('current_revision')
            and reference.get('post_id') == slot.get('post_id')
            and action.get('arguments', {}).get('post_id') == slot.get('post_id')):
        receipt = {'action_id': action['id'], 'post_id': slot['post_id'],
                   'revision_fingerprint': result.get('revision_fingerprint')}
        if slot.get('delivery_receipt') != receipt:
            goal['progress_revision'] = goal.get('progress_revision', 0) + 1
        slot['delivery_receipt'] = receipt
        slot['state'] = 'confirmed'
        return True
    if slot.get('active_reservation_key') != action['dedupe_key']:
        return False
    status = action['status']
    if status in PENDING:
        slot['active_action_id'] = action['id']
        if status == 'uncertain':
            slot['state'] = 'write_unknown' if action['tool'] == 'save_draft' else 'action_unknown'
        return True
    if status in {'failed', 'missing_capability'}:
        code = action.get('error_code') or result.get('error_code') or result.get('code') or ''
        side_effect = result.get('side_effect_state')
        if action['tool'] == 'save_draft' and (
                code in {'DRAFT_REVIEW_FAILED', 'DRAFT_VERSION_CHANGED', 'PROFILE_NOT_CONFIGURED'}
                or side_effect == 'not_started'):
            reference['not_started_failed'] = True
            if slot.get('state') == 'write_unknown' and side_effect == 'not_started':
                slot['state'] = 'text_ready'
        elif result.get('retryable') is True and side_effect in {'not_started', 'read_only'}:
            reference['transient_failed'] = True
    if action['tool'] == 'save_draft' and result.get('platform_receipt_confirmed') is not True:
        code = action.get('error_code') or result.get('error_code') or result.get('code')
        if not (status in {'failed', 'missing_capability'} and (code == 'DRAFT_REVIEW_FAILED'
                or result.get('side_effect_state') == 'not_started')):
            slot['state'] = 'write_unknown'
            return True
    if (action['tool'] == 'save_draft' and result.get('platform_receipt_confirmed') is True
            and slot.get('current_revision') and result.get('revision_fingerprint')
            and slot['current_revision'] != result['revision_fingerprint']):
        slot['state'] = 'write_unknown'
        return True
    if action['tool'] in GENERATION and status == 'succeeded' and result.get('ok') is not False:
        ids = post_ids(action)
        if not ids and (result.get('gap') is True or result.get('empty_result') is True) and not slot.get('post_id'):
            # 明确无可核验候选（如当日无有效 AI 福利）属于确定空结果，释放预留锁，不标为未知在途。
            slot['active_action_id'] = None
            slot['active_reservation_key'] = None
            slot['state'] = 'no_qualified_items'
            slot['empty_reason'] = str(result.get('reason') or '当日无可核验合格条目')[:240]
            goal['progress_revision'] = goal.get('progress_revision', 0) + 1
            return True
        unavailable = {s.get('post_id') for s in goal['slots'].values()}
        unavailable.update(h['post_id'] for s in goal['slots'].values() for h in s['history'])
        if len(ids) != 1 or ids & unavailable or slot.get('post_id'):
            slot['state'] = 'action_unknown'
            return True
        slot['post_id'] = next(iter(ids))
        reference['post_id'] = slot['post_id']
        slot['current_revision'] = result.get('revision_fingerprint')
        slot['state'] = 'quality_failed' if result.get('fallback_unqualified') else 'text_ready'
        goal['progress_revision'] = goal.get('progress_revision', 0) + 1
    elif action['tool'] in LOCAL_WRITES and status == 'succeeded':
        slot['current_revision'] = result.get('revision_fingerprint')
        if slot.get('state') == 'quality_failed' and not result.get('fallback_unqualified'):
            slot['state'] = 'text_ready'
    if action['tool'] == 'save_draft' and result.get('platform_receipt_confirmed') is True:
        slot['delivery_receipt'] = {'action_id': action['id'], 'post_id': slot['post_id'],
            'revision_fingerprint': result.get('revision_fingerprint')}
        slot['state'] = 'confirmed'
    slot['active_action_id'] = None
    slot['active_reservation_key'] = None
    if not slot.get('post_id') and slot.get('state') != 'no_qualified_items':
        slot['state'] = 'pending'
    return True


def action_quality_failure_code(action, draft=None):
    """从动作账本记录中识别结构化质量/交付失败原因，区分工具运行状态与稿件合格状态。"""
    if not action:
        return ''
    tool = action.get('tool')
    status = action.get('status')
    result = action.get('result') or {}
    code = str(action.get('error_code') or result.get('error_code') or result.get('code') or '')
    message = str((result.get('error') or {}).get('message') if isinstance(result.get('error'), dict)
                  else result.get('message') or result.get('error') or '')
    if tool == 'create_image' and status == 'failed':
        if code == 'IMAGE_POLICY_REJECTED' or ('1026' in message and 'input new_sensitive' in message):
            return 'IMAGE_POLICY_REJECTED'
        return code or 'IMAGE_GENERATION_FAILED'
    if tool == 'review_draft' and result.get('passed') is False:
        errors = result.get('errors') or []
        blocking = [e for e in errors if e not in (result.get('readiness_errors') or [])]
        if errors and not blocking:
            return ''
        if 'historical_duplicate' in (result.get('issue_codes') or []):
            return 'DUPLICATE_STORY'
        errors_text = ' '.join(str(e) for e in blocking)
        if 'SOURCE_EXPIRED' in errors_text:
            return 'SOURCE_EXPIRED'
        if 'FALLBACK_UNQUALIFIED' in errors_text:
            return 'FALLBACK_UNQUALIFIED'
        return 'QUALITY_REVIEW_FAILED'
    if tool == 'revise_draft':
        if status == 'failed' or result.get('ok') is False:
            return code or 'DRAFT_REVISION_FAILED'
        review = result.get('review')
        if isinstance(review, dict) and review.get('passed') is False:
            blocking = [e for e in (review.get('errors') or []) if e not in (review.get('readiness_errors') or [])]
            if blocking:
                return 'QUALITY_REVIEW_FAILED'
    if tool == 'save_draft' and status == 'failed':
        review = result.get('review') or {}
        if (code == 'DRAFT_REVIEW_FAILED' and review.get('errors')
                and all(e in (review.get('readiness_errors') or []) for e in review['errors'])):
            return ''
        if code == 'DRAFT_REVIEW_FAILED' and 'historical_duplicate' in (review.get('issue_codes') or []):
            return 'DUPLICATE_STORY'
        if code == 'DRAFT_REVIEW_FAILED' or result.get('side_effect_state') == 'not_started':
            return code or 'DRAFT_REVIEW_FAILED'
    if tool in GENERATION and status == 'succeeded':
        if result.get('fallback_unqualified') is True or result.get('quality_passed') is False:
            return 'FALLBACK_UNQUALIFIED'
        if draft and (draft.get('fallback_unqualified') or draft.get('is_duplicate')):
            return 'DUPLICATE_STORY' if draft.get('is_duplicate') else 'FALLBACK_UNQUALIFIED'
    return ''


def replacement_reason(goal, slot, draft, actions, evidence_action_id, *, user_requested=False):
    """Validate trusted file inventory against the durable action ledger."""
    post_id = slot['post_id']
    if (draft.get('has_remote_version') or draft.get('current_draft_receipt')
            or draft.get('saved_platform_draft') or slot.get('delivery_receipt')):
        return 'TARGET_ALREADY_DELIVERED'
    if draft.get('has_remote_version') is not False:
        return 'WRITE_UNCERTAIN'
    states = {a['dedupe_key']: a for a in actions}
    evidence = None
    evidence_failure = ''
    has_quality_failure = bool(
        draft.get('quality_failed') or draft.get('fallback_unqualified') or draft.get('is_duplicate')
    )
    for action in actions:
        ref = goal.get('reservation_slots', {}).get(action['dedupe_key'], {})
        related = (action.get('arguments', {}).get('post_id') == post_id or post_id in post_ids(action)
                   or ref.get('post_id') == post_id)
        if not related or action['tool'] == 'replace_local_draft':
            continue
        result = action.get('result') or {}
        if result.get('platform_receipt_confirmed') is True:
            return 'TARGET_ALREADY_DELIVERED'
        if action['tool'] in WRITES and action['status'] in PENDING:
            return 'WRITE_UNCERTAIN' if action['status'] == 'uncertain' else 'ACTIVE_ACTION_PENDING'
        code = action.get('error_code') or result.get('error_code') or result.get('code')
        if action['tool'] == 'save_draft':
            safe_failure = (action['status'] == 'failed' and (code == 'DRAFT_REVIEW_FAILED'
                or result.get('side_effect_state') == 'not_started'))
            if not safe_failure:
                return 'WRITE_UNCERTAIN'
        failure_code = action_quality_failure_code(action, draft)
        if failure_code:
            has_quality_failure = True
        if action['id'] == evidence_action_id:
            evidence = action
            evidence_failure = failure_code
    if not goal['delivery'].get('save') and draft.get('local_ready') and not has_quality_failure:
        return 'TARGET_ALREADY_DELIVERED'
    for key, ref in goal.get('reservation_slots', {}).items():
        if ref.get('slot_id') != slot['slot_id'] or ref.get('version') != slot['version']:
            continue
        tool = ref.get('tool') or goal.get('reservations', {}).get(key, '').partition(':')[0]
        if tool in WRITES and key not in states and not ref.get('cancelled'):
            return 'ACTIVE_ACTION_PENDING'
    if slot.get('active_reservation_key') or slot.get('active_action_id'):
        return 'ACTIVE_ACTION_PENDING'
    if evidence and evidence_failure:
        return ''
    if user_requested and (draft.get('image_count') == 0 or has_quality_failure):
        return ''
    return 'REPLACEMENT_EVIDENCE_REQUIRED'
