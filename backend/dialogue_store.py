"""Durable control and action receipts beside the framework's native checkpoints."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone, timedelta
from uuid import uuid4

from psycopg.types.json import Jsonb
from psycopg import sql

from src.agent.capabilities.models import safe
from src.agent.conversation_store import PostgresConversationStore
from src.knowledge.store import KnowledgeStore
from .dialogue_batch import is_managed
from .dialogue_goal import event_time, goal_evidence
from .dialogue_slots import (GENERATION, LOCAL_WRITES, WRITES, action_quality_failure_code,
                            finish_slot, generation_available, generation_used, migrate_slots, replacement_available,
                            replacement_reason, scope_reason, slot_for_post)


ACTIVE = {'starting', 'running', 'stopping'}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


class DialogueStore:
    def __init__(self, knowledge=None, *, namespace='local'):
        self.knowledge = knowledge or KnowledgeStore.from_env()
        self.namespace = namespace
        self.conversations = PostgresConversationStore(self.knowledge, namespace=namespace)

    def setup(self):
        with self.knowledge.connection('migration') as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('redbook-dialogue-schema-v1'))")
            conn.execute('CREATE SCHEMA IF NOT EXISTS agent')
            conn.execute('''CREATE TABLE IF NOT EXISTS agent.dialogue_sessions (
                namespace text NOT NULL, conversation_id text NOT NULL, thread_id text NOT NULL,
                state text NOT NULL DEFAULT 'idle', execution_id text NOT NULL DEFAULT '',
                revision bigint NOT NULL DEFAULT 1, control_epoch bigint NOT NULL DEFAULT 0,
                input jsonb NOT NULL DEFAULT '{}', permissions jsonb NOT NULL DEFAULT '{}',
                model_env jsonb NOT NULL DEFAULT '{}', pid integer, process_identity text,
                updated_at double precision NOT NULL,
                PRIMARY KEY(namespace,conversation_id))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS agent.dialogue_events (
                id bigserial PRIMARY KEY, namespace text NOT NULL, conversation_id text NOT NULL,
                kind text NOT NULL, payload jsonb NOT NULL, event_key text NOT NULL,
                created_at double precision NOT NULL, UNIQUE(namespace,conversation_id,event_key))''')
            conn.execute("ALTER TABLE agent.dialogue_sessions ADD COLUMN IF NOT EXISTS goal jsonb NOT NULL DEFAULT '{}'")
            conn.execute('''CREATE TABLE IF NOT EXISTS agent.dialogue_actions (
                id text PRIMARY KEY, namespace text NOT NULL, conversation_id text NOT NULL,
                execution_id text NOT NULL, call_id text NOT NULL, tool text NOT NULL,
                dedupe_key text NOT NULL, arguments jsonb NOT NULL, status text NOT NULL,
                result jsonb NOT NULL DEFAULT '{}', error_code text NOT NULL DEFAULT '',
                created_at double precision NOT NULL, updated_at double precision NOT NULL,
                UNIQUE(namespace,conversation_id,dedupe_key))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS agent.dialogue_requests (
                id text PRIMARY KEY, namespace text NOT NULL, conversation_id text NOT NULL,
                execution_id text NOT NULL, request_key text NOT NULL, kind text NOT NULL,
                status text NOT NULL DEFAULT 'pending', version bigint NOT NULL DEFAULT 1,
                payload jsonb NOT NULL, answer jsonb NOT NULL DEFAULT '{}',
                created_at double precision NOT NULL, updated_at double precision NOT NULL,
                UNIQUE(namespace,conversation_id,request_key))''')
            conn.execute('CREATE INDEX IF NOT EXISTS dialogue_events_conversation ON agent.dialogue_events(namespace,conversation_id,id)')
            conn.execute('CREATE INDEX IF NOT EXISTS dialogue_actions_conversation ON agent.dialogue_actions(namespace,conversation_id,created_at)')
            app = self.knowledge._credentials('app')['user']
            for table in ('dialogue_sessions', 'dialogue_events', 'dialogue_actions', 'dialogue_requests'):
                conn.execute(sql.SQL('GRANT SELECT,INSERT,UPDATE,DELETE ON agent.{} TO {}').format(sql.Identifier(table), sql.Identifier(app)))
            conn.execute(sql.SQL('GRANT USAGE,SELECT ON SEQUENCE agent.dialogue_events_id_seq TO {}').format(sql.Identifier(app)))
        tables = self.query("SELECT to_regclass('checkpoints') AS native_checkpoints", one=True)
        if not tables['native_checkpoints']:
            from src.agent.postgres_checkpoint import setup_postgres_checkpointer
            setup_postgres_checkpointer(self.knowledge)

    def query(self, statement, args=(), *, one=False):
        with self.knowledge.connection() as conn:
            cursor = conn.execute(statement, args)
            if cursor.description:
                return cursor.fetchone() if one else cursor.fetchall()

    def session(self, cid):
        self.conversations.get(cid, message_limit=1)
        thread = 'dialogue-v1:' + fingerprint([self.namespace, cid])
        self.query('''INSERT INTO agent.dialogue_sessions(namespace,conversation_id,thread_id,updated_at)
            VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING''', (self.namespace, cid, thread, event_time()))
        return self.query('SELECT * FROM agent.dialogue_sessions WHERE namespace=%s AND conversation_id=%s',
                          (self.namespace, cid), one=True)

    def transition(self, cid, *, expected_execution_id=None, expected_goal=None, expected_state=None, **values):
        if set(values) - {'state', 'execution_id', 'input', 'permissions', 'model_env', 'pid', 'process_identity', 'control_epoch', 'goal'}:
            raise ValueError('INVALID_SESSION_UPDATE')
        values['updated_at'] = event_time()
        assignments = sql.SQL(',').join(sql.SQL('{}=%s').format(sql.Identifier(k)) for k in values)
        args = [Jsonb(v) if isinstance(v, dict) else v for v in values.values()]
        where = sql.SQL('namespace=%s AND conversation_id=%s')
        args.extend([self.namespace, cid])
        if expected_execution_id is not None:
            where += sql.SQL(' AND execution_id=%s')
            args.append(expected_execution_id)
        if expected_goal is not None:
            where += sql.SQL(' AND goal=%s')
            args.append(Jsonb(expected_goal))
        if expected_state is not None:
            where += sql.SQL(' AND state=%s')
            args.append(expected_state)
        return self.query(sql.SQL('UPDATE agent.dialogue_sessions SET {},revision=revision+1 WHERE {} RETURNING *').format(assignments, where),
                          tuple(args), one=True)

    def event(self, cid, kind, payload, *, key=None):
        return self.query('''INSERT INTO agent.dialogue_events
            (namespace,conversation_id,kind,payload,event_key,created_at) VALUES(%s,%s,%s,%s,%s,%s)
            ON CONFLICT(namespace,conversation_id,event_key) DO UPDATE SET event_key=excluded.event_key RETURNING *''',
            (self.namespace, cid, kind, Jsonb(safe(payload)), key or uuid4().hex, event_time()), one=True)

    def message(self, cid, role, text, *, identity=None):
        identity = identity or uuid4().hex
        with self.knowledge.connection() as conn, conn.transaction():
            row = conn.execute('''SELECT conversation_id FROM agent.conversations
                WHERE conversation_id=%s AND account_namespace=%s FOR UPDATE''', (cid, self.namespace)).fetchone()
            if not row:
                raise KeyError('CONVERSATION_NOT_FOUND')
            saved = self.conversations.get(cid, connection=conn, message_limit=1)
            existing = conn.execute('SELECT content FROM agent.messages WHERE conversation_id=%s AND message_id=%s', (cid, identity)).fetchone()
            if existing:
                if existing['content'].get('content') != text or existing['content'].get('role') != role:
                    raise ValueError('MESSAGE_ID_CONFLICT')
                return existing['content']
            message = {'id': identity, 'role': role, 'content': str(text), 'created_at': event_time()}
            saved['messages'].append(message)
            saved['updated_at'] = message['created_at']
            self.conversations.save(saved, connection=conn)
            return message

    def request(self, cid, execution_id, kind, payload, *, key):
        self.query('''INSERT INTO agent.dialogue_requests
            (id,namespace,conversation_id,execution_id,request_key,kind,payload,created_at,updated_at)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(namespace,conversation_id,request_key) DO NOTHING''',
            (uuid4().hex, self.namespace, cid, execution_id, key, kind, Jsonb(safe(payload)), event_time(), event_time()))
        return self.query('''SELECT * FROM agent.dialogue_requests
            WHERE namespace=%s AND conversation_id=%s AND request_key=%s''', (self.namespace, cid, key), one=True)

    def answer(self, cid, request_id, version, answer):
        row = self.query('''UPDATE agent.dialogue_requests SET status='answered',answer=%s,
            version=version+1,updated_at=%s WHERE namespace=%s AND conversation_id=%s AND id=%s
            AND status='pending' AND version=%s RETURNING *''',
            (Jsonb(answer), event_time(), self.namespace, cid, request_id, version), one=True)
        if row:
            return row
        old = self.query('SELECT * FROM agent.dialogue_requests WHERE namespace=%s AND conversation_id=%s AND id=%s',
                         (self.namespace, cid, request_id), one=True)
        if old and old['status'] == 'answered' and old['answer'] == answer:
            return old
        raise ValueError('REQUEST_VERSION_CONFLICT: 请刷新后核对，未重复执行')

    def claim_action(self, cid, execution_id, call_id, tool, arguments, *, business_key=None):
        key = business_key or fingerprint([tool, call_id, arguments])
        with self.knowledge.connection() as conn, conn.transaction():
            session = conn.execute('''SELECT goal,state,execution_id FROM agent.dialogue_sessions
                WHERE namespace=%s AND conversation_id=%s FOR UPDATE''', (self.namespace, cid)).fetchone()
            existing = conn.execute('''SELECT * FROM agent.dialogue_actions
                WHERE namespace=%s AND conversation_id=%s AND dedupe_key=%s''',
                (self.namespace, cid, key)).fetchone()
            if existing:
                return existing, False
            goal = session['goal'] if session else {}
            slot = None
            if goal.get('accounting_version') == 2 and tool in WRITES:
                if session['state'] != 'running' or session['execution_id'] != execution_id:
                    raise ValueError('DIALOGUE_STOPPED: action execution changed')
                ref = goal.get('reservation_slots', {}).get(key)
                if ref:
                    slot = goal['slots'].get(ref['slot_id'])
                    if (not slot or slot['version'] != ref['version'] or ref.get('cancelled')
                            or ref.get('tool') != tool
                            or (ref.get('execution_id') and ref['execution_id'] != execution_id)
                            or (tool in GENERATION and (slot.get('post_id')
                                or arguments.get('column') != slot['column']))
                            or (tool not in GENERATION and slot.get('post_id') != arguments.get('post_id'))
                            or slot.get('active_reservation_key') != key):
                        raise ValueError('SLOT_VERSION_CONFLICT: reserved candidate changed')
                elif tool in GENERATION:
                    raise ValueError('DELIVERY_RESERVATION_REQUIRED: reserve generation first')
                else:
                    slot = slot_for_post(goal, arguments.get('post_id'))
                    if not slot:
                        raise ValueError('POST_OUT_OF_SCOPE: candidate is not active')
                    if slot.get('active_reservation_key') or slot.get('active_action_id'):
                        raise ValueError('ACTIVE_ACTION_PENDING: candidate has a writer')
                    goal.setdefault('reservation_slots', {})[key] = {
                        'slot_id': slot['slot_id'], 'version': slot['version'],
                        'post_id': slot['post_id'], 'tool': tool, 'execution_id': execution_id}
                    slot['active_reservation_key'] = key
            row = conn.execute('''INSERT INTO agent.dialogue_actions
                (id,namespace,conversation_id,execution_id,call_id,tool,dedupe_key,arguments,status,created_at,updated_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'running',%s,%s)
                ON CONFLICT(namespace,conversation_id,dedupe_key) DO NOTHING RETURNING *''',
                (uuid4().hex, self.namespace, cid, execution_id, call_id, tool, key,
                 Jsonb(arguments), event_time(), event_time())).fetchone()
            if row:
                if slot:
                    slot['active_action_id'] = row['id']
                    self._save_delivery_goal(conn, cid, goal)
                return row, True
            return conn.execute('''SELECT * FROM agent.dialogue_actions
                WHERE namespace=%s AND conversation_id=%s AND dedupe_key=%s''',
                (self.namespace, cid, key)).fetchone(), False

    def _save_delivery_goal(self, conn, cid, goal):
        conn.execute('''UPDATE agent.dialogue_sessions SET goal=%s,revision=revision+1,updated_at=%s
            WHERE namespace=%s AND conversation_id=%s''',
            (Jsonb(goal), event_time(), self.namespace, cid))

    def ensure_delivery_slots(self, cid, execution_id, inventory, *, session_directory=None, data_directory=None):
        from pathlib import Path
        with self.knowledge.connection() as conn, conn.transaction():
            row = conn.execute('''SELECT goal,state,execution_id FROM agent.dialogue_sessions
                WHERE namespace=%s AND conversation_id=%s FOR UPDATE''', (self.namespace, cid)).fetchone()
            goal = row['goal'] if row else {}
            if (not row or row['state'] != 'running' or row['execution_id'] != execution_id
                    or not goal.get('auto') or goal.get('state') != 'active'):
                return goal
            actions = conn.execute('''SELECT * FROM agent.dialogue_actions
                WHERE namespace=%s AND conversation_id=%s''', (self.namespace, cid)).fetchall()
            if goal.get('accounting_version') == 2:
                by_key = {a['dedupe_key']: a for a in actions}
                by_id = {a['id']: a for a in actions}
                keys = set(by_key)
                drafts = {d['post_id']: d for d in inventory.get('drafts', [])}
                changed = False
                for slot in goal['slots'].values():
                    key = slot.get('active_reservation_key')
                    ref = goal.get('reservation_slots', {}).get(key, {})
                    # The new execution fences claim_action, so these never reached dispatch.
                    if key and key not in keys and ref.get('execution_id') not in {None, execution_id}:
                        ref['cancelled'] = True
                        slot['active_reservation_key'] = None
                        slot['active_action_id'] = None
                        slot['state'] = 'text_ready' if slot.get('post_id') else 'pending'
                        changed = True
                        continue
                    act_id = slot.get('active_action_id')
                    act = by_id.get(act_id) if act_id else (by_key.get(key) if key else None)
                    if (act and act['execution_id'] != execution_id
                            and act['status'] in {'running', 'uncertain'}
                            and act['tool'] in (GENERATION | LOCAL_WRITES)):
                        # 跨执行恢复：核对旧轮次中断的本地动作（绝不自动解锁 save_draft 未知平台写入）。
                        late_result = None
                        if session_directory:
                            res_file = Path(session_directory) / 'actions' / act['id'] / 'result.json'
                            if res_file.is_file():
                                try:
                                    late_result = json.loads(res_file.read_text(encoding='utf-8'))
                                except (OSError, ValueError):
                                    late_result = None
                        if isinstance(late_result, dict):
                            late_status = 'succeeded' if late_result.get('ok') else late_result.get('status', 'failed')
                            updated_act = conn.execute(
                                '''UPDATE agent.dialogue_actions SET status=%s,result=%s,error_code=%s,updated_at=%s
                                   WHERE namespace=%s AND id=%s RETURNING *''',
                                (late_status, Jsonb(safe(late_result)),
                                 str(late_result.get('error_code') or late_result.get('code') or ''),
                                 event_time(), self.namespace, act['id'])).fetchone()
                            if finish_slot(goal, updated_act):
                                changed = True
                                continue
                        # 若无 result.json，按严格 (conversation_id, action_id) 核对磁盘是否已有此动作落盘的草稿
                        occupied = {s.get('post_id') for s in goal['slots'].values() if s.get('post_id')}
                        occupied.update(h['post_id'] for s in goal['slots'].values() for h in s.get('history', []))
                        recovered_draft = None
                        if act['tool'] in GENERATION and not slot.get('post_id'):
                            if data_directory:
                                from src.ai_digest.generate import ai_digest_is_unqualified_fallback
                                from src.publish.draft_delivery import content_revision_fingerprint
                                from src.storage.files import load_post
                                posts_root = Path(data_directory) / 'posts'
                                if posts_root.is_dir():
                                    for post_json in sorted(posts_root.glob('*/post.json')):
                                        cand_id = post_json.parent.name
                                        if cand_id in occupied:
                                            continue
                                        try:
                                            cand = load_post(cand_id, base=Path(data_directory))
                                        except Exception:
                                            continue
                                        dlg = (cand.platform or {}).get('dialogue') or {}
                                        if (dlg.get('action_id') == act['id']
                                                and dlg.get('conversation_id') == cid
                                                and dlg.get('column') == slot['column']
                                                and dlg.get('batch_date') == goal['batch_date']):
                                            recovered_draft = {
                                                'post_id': cand.id,
                                                'revision_fingerprint': content_revision_fingerprint(cand),
                                                'fallback_unqualified': ai_digest_is_unqualified_fallback(
                                                    (cand.platform or {}).get('ai_digest')
                                                ),
                                            }
                                            break
                        if recovered_draft:
                            synth = {'ok': True, 'post_ids': [recovered_draft['post_id']],
                                     'revision_fingerprint': recovered_draft.get('revision_fingerprint'),
                                     'fallback_unqualified': bool(recovered_draft.get('fallback_unqualified')),
                                     'recovered_from_disk': True}
                            updated_act = conn.execute(
                                '''UPDATE agent.dialogue_actions SET status='succeeded',result=%s,error_code='',updated_at=%s
                                   WHERE namespace=%s AND id=%s RETURNING *''',
                                (Jsonb(synth), event_time(), self.namespace, act['id'])).fetchone()
                            if finish_slot(goal, updated_act):
                                changed = True
                                continue
                        fail_payload = {'ok': False, 'status': 'failed',
                                        'error_code': 'ACTION_INTERRUPTED_BEFORE_COMMIT',
                                        'side_effect_state': 'not_started',
                                        'error': '旧执行在本地动作完成前退出，未检测到残留平台写入，已释放本地锁'}
                        conn.execute(
                            '''UPDATE agent.dialogue_actions SET status='failed',result=%s,error_code=%s,updated_at=%s
                               WHERE namespace=%s AND id=%s''',
                            (Jsonb(fail_payload), 'ACTION_INTERRUPTED_BEFORE_COMMIT', event_time(),
                             self.namespace, act['id']))
                        if ref:
                            ref['not_started_failed'] = True
                        if slot.get('post_id') and slot['post_id'] in drafts:
                            slot['current_revision'] = drafts[slot['post_id']].get('revision_fingerprint')
                        slot['active_action_id'] = None
                        slot['active_reservation_key'] = None
                        slot['state'] = ('quality_failed' if drafts.get(slot.get('post_id'), {}).get('fallback_unqualified')
                                         else 'text_ready' if slot.get('post_id') else 'pending')
                        changed = True
                    current = drafts.get(slot.get('post_id'), {})
                    if (current.get('column') == slot['column']
                            and current.get('batch_date') == goal['batch_date']
                            and current.get('revision_fingerprint')
                            and current['revision_fingerprint'] == slot.get('current_revision')
                            and current.get('current_draft_receipt') is True
                            and current.get('saved_platform_draft') is True
                            and slot['state'] != 'confirmed' and not slot.get('active_reservation_key')
                            and not slot.get('active_action_id')):
                        slot['state'] = 'confirmed'
                        slot['delivery_receipt'] = {'post_id': slot['post_id'],
                            'revision_fingerprint': current['revision_fingerprint']}
                        goal['progress_revision'] = goal.get('progress_revision', 0) + 1
                        changed = True
                if changed:
                    self._save_delivery_goal(conn, cid, goal)
                return goal
            goal = migrate_slots(goal, inventory, actions)
            self._save_delivery_goal(conn, cid, goal)
            return goal

    def reserve_delivery(self, cid, execution_id, goal_id, tool, key, bucket, limit, *, completed=0, retry_failed=False):
        """Reserve before dispatch so parallel calls cannot spend the same task slot."""
        with self.knowledge.connection() as conn, conn.transaction():
            row = conn.execute('''SELECT goal,permissions,state,execution_id FROM agent.dialogue_sessions
                WHERE namespace=%s AND conversation_id=%s FOR UPDATE''', (self.namespace, cid)).fetchone()
            goal = row['goal'] if row else {}
            if (not row or row['execution_id'] != execution_id or row['state'] != 'running'
                    or goal.get('id') != goal_id or goal.get('state') != 'active'
                    or (row['permissions'].get(tool) or {}).get('denied')):
                return False
            reservations = dict(goal.get('reservations', {}))
            if goal.get('accounting_version') == 2:
                if not goal.get('auto'):
                    return False
                if tool in GENERATION and not goal.get('authorized', {}).get('generate'):
                    return False
                refs = goal.setdefault('reservation_slots', {})
                if key in reservations:
                    ref = refs.get(key)
                    slot = goal['slots'].get((ref or {}).get('slot_id'))
                    if bucket.partition(':')[0] != tool:
                        return False
                    if tool not in GENERATION and bucket.partition(':')[2] and not slot_for_post(goal, bucket.partition(':')[2]):
                        return False
                    return (reservations[key] == bucket and (not ref or bool(slot
                        and slot['version'] == ref['version'] and not ref.get('cancelled')
                        and (tool in GENERATION or slot.get('post_id') == bucket.partition(':')[2]))))
                if scope_reason(goal, tool, bucket, limit=limit):
                    return False
                identity = bucket.partition(':')[2]
                slot = None
                if tool in GENERATION:
                    vacant = (s for s in goal['slots'].values() if s['column'] == identity
                        and not s.get('post_id') and not s.get('active_reservation_key') and not s.get('active_action_id'))
                    if identity == 'daily_news' and is_managed(goal.get('objective', '')):
                        slot = min(vacant, key=lambda s: (-s['version'], s['generation_attempts'], s['slot_id']))
                    else:
                        slot = next(vacant)
                    used = generation_used(goal, identity)
                    goal.setdefault('generation_attempts', {})[identity] = used + 1
                    slot['generation_attempts'] += 1
                    slot['state'] = 'generating'
                elif identity:
                    slot = slot_for_post(goal, identity)
                if slot:
                    refs[key] = {'slot_id': slot['slot_id'], 'version': slot['version'],
                        'post_id': slot.get('post_id'), 'tool': tool, 'execution_id': execution_id}
                    if tool in WRITES:
                        slot['active_reservation_key'] = key
                reservations[key] = bucket
                goal['reservations'] = reservations
                self._save_delivery_goal(conn, cid, goal)
                return True
            if key in reservations:
                return reservations[key] == bucket
            keys = [k for k, value in reservations.items() if value == bucket]
            actions = conn.execute('''SELECT dedupe_key,status,result FROM agent.dialogue_actions
                WHERE namespace=%s AND conversation_id=%s AND dedupe_key=ANY(%s)''',
                (self.namespace, cid, keys)).fetchall() if keys else []
            states = {a['dedupe_key']: a for a in actions}
            if retry_failed:
                finished = {p for a in actions if a['status'] == 'succeeded' for p in a['result'].get('post_ids', [])}
                pending = sum(k not in states or states[k]['status'] in {'running', 'uncertain'} for k in keys)
                if (not generation_available(goal, bucket.partition(':')[2])
                        or max(completed, len(finished)) + pending >= limit):
                    return False
            elif len(keys) >= limit:
                return False
            reservations[key] = bucket
            conn.execute('''UPDATE agent.dialogue_sessions SET goal=%s,revision=revision+1,updated_at=%s
                WHERE namespace=%s AND conversation_id=%s''',
                (Jsonb({**goal, 'reservations': reservations}), event_time(), self.namespace, cid))
            return True

    def finish_action(self, action_id, status, result):
        with self.knowledge.connection() as conn, conn.transaction():
            identity = conn.execute('''SELECT conversation_id FROM agent.dialogue_actions
                WHERE namespace=%s AND id=%s''', (self.namespace, action_id)).fetchone()
            if not identity:
                return None
            cid = identity['conversation_id']
            session = conn.execute('''SELECT goal FROM agent.dialogue_sessions
                WHERE namespace=%s AND conversation_id=%s FOR UPDATE''', (self.namespace, cid)).fetchone()
            action = conn.execute('''UPDATE agent.dialogue_actions SET status=%s,result=%s,error_code=%s,updated_at=%s
                WHERE namespace=%s AND id=%s RETURNING *''',
                (status, Jsonb(safe(result)), str(result.get('error_code') or result.get('code') or ''),
                 event_time(), self.namespace, action_id)).fetchone()
            goal = session['goal'] if session else {}
            if goal.get('accounting_version') == 2 and finish_slot(goal, action):
                self._save_delivery_goal(conn, cid, goal)
            return action

    def replace_delivery_draft(self, cid, execution_id, post_id, expected_slot_version,
                               expected_revision, evidence_action_id, draft, *, user_requested=False):
        """Retire one candidate atomically; draft is read by the runtime under its file lock."""
        with self.knowledge.connection() as conn, conn.transaction():
            row = conn.execute('''SELECT goal,state,execution_id,permissions FROM agent.dialogue_sessions
                WHERE namespace=%s AND conversation_id=%s FOR UPDATE''', (self.namespace, cid)).fetchone()
            goal = row['goal'] if row else {}
            def rejected(reason, slot=None):
                return {'ok': False, 'error_code': 'TASK_SCOPE_LIMIT', 'reason_code': reason,
                    'post_id': post_id, 'slot_id': (slot or {}).get('slot_id'),
                    'slot_version': (slot or {}).get('version'), 'goal': goal}
            if (not row or row['state'] != 'running' or row['execution_id'] != execution_id
                    or goal.get('state') != 'active' or not goal.get('auto')
                    or goal.get('accounting_version') != 2):
                return rejected('GOAL_CHANGED')
            event_key = 'draft-replaced:' + fingerprint([goal['id'], post_id, expected_slot_version])
            previous = conn.execute('''SELECT payload FROM agent.dialogue_events
                WHERE namespace=%s AND conversation_id=%s AND event_key=%s''',
                (self.namespace, cid, event_key)).fetchone()
            if previous:
                if previous['payload']['expected_revision'] != expected_revision:
                    return rejected('CONTENT_VERSION_CONFLICT')
                return previous['payload']
            slot = slot_for_post(goal, post_id)
            if not slot:
                return rejected('POST_OUT_OF_SCOPE')
            if type(expected_slot_version) is not int or slot['version'] != expected_slot_version:
                return rejected('SLOT_VERSION_CONFLICT', slot)
            if (not expected_revision or draft.get('post_id') != post_id
                    or draft.get('revision_fingerprint') != expected_revision):
                return rejected('CONTENT_VERSION_CONFLICT', slot)
            if draft.get('column') != slot['column'] or draft.get('batch_date') != goal['batch_date']:
                return rejected('POST_OUT_OF_SCOPE', slot)
            generator = 'generate_news' if slot['column'] in {'daily_news', 'daily_wow'} else 'generate_digest'
            if (not goal.get('authorized', {}).get('generate')
                    or any((row['permissions'].get(name) or {}).get('denied')
                           for name in (generator, 'replace_local_draft'))):
                return rejected('USER_DENIED', slot)
            if not generation_available(goal, slot['column']):
                return rejected('ATTEMPT_BUDGET_EXHAUSTED', slot)
            if not replacement_available(goal, slot):
                return rejected('REPLACEMENT_BUDGET_EXHAUSTED', slot)
            actions = conn.execute('''SELECT * FROM agent.dialogue_actions
                WHERE namespace=%s AND conversation_id=%s''', (self.namespace, cid)).fetchall()
            reason = replacement_reason(goal, slot, draft, actions, evidence_action_id,
                                        user_requested=user_requested)
            if reason:
                return rejected(reason, slot)
            evidence_act = next((a for a in actions if a['id'] == evidence_action_id), None)
            inferred_reason = action_quality_failure_code(evidence_act, draft) if evidence_act else ''
            history_reason = ('USER_REQUESTED' if user_requested and not inferred_reason
                              else inferred_reason or ('USER_REQUESTED' if user_requested else 'QUALITY_REVIEW_FAILED'))
            slot['history'].append({'post_id': post_id, 'version': slot['version'],
                'revision_fingerprint': expected_revision, 'evidence_action_id': evidence_action_id,
                'reason_code': history_reason,
                'retired_at': event_time()})
            slot.update(post_id=None, current_revision=None, version=slot['version'] + 1,
                state='pending', active_action_id=None, active_reservation_key=None,
                delivery_receipt=None, replacements_used=slot['replacements_used'] + 1)
            goal['progress_revision'] = goal.get('progress_revision', 0) + 1
            result = {'ok': True, 'reason_code': 'DRAFT_REPLACED', 'post_id': post_id,
                'slot_id': slot['slot_id'], 'slot_version': slot['version'],
                'expected_revision': expected_revision, 'goal': goal}
            self._save_delivery_goal(conn, cid, goal)
            conn.execute('''INSERT INTO agent.dialogue_events
                (namespace,conversation_id,kind,payload,event_key,created_at) VALUES(%s,%s,%s,%s,%s,%s)''',
                (self.namespace, cid, 'goal/draft_replaced', Jsonb(result), event_key, event_time()))
            return result

    def actions(self, cid):
        return self.query('SELECT * FROM agent.dialogue_actions WHERE namespace=%s AND conversation_id=%s ORDER BY created_at DESC',
                          (self.namespace, cid))

    def action(self, cid, key):
        return self.query('''SELECT * FROM agent.dialogue_actions
            WHERE namespace=%s AND conversation_id=%s AND dedupe_key=%s''', (self.namespace, cid, key), one=True)

    def grant(self, cid, tool, *, calls=1, post_ids=None, arguments_scope=None, denied=False):
        with self.knowledge.connection() as conn, conn.transaction():
            row = conn.execute('''SELECT permissions,execution_id FROM agent.dialogue_sessions
                WHERE namespace=%s AND conversation_id=%s FOR UPDATE''', (self.namespace, cid)).fetchone()
            permissions = dict(row['permissions'])
            permissions[tool] = {'remaining': max(0, min(20, int(calls))),
                                 'execution_id': row['execution_id'],
                                 'post_ids': post_ids, 'denied': denied,
                                 'arguments_scope': arguments_scope or {},
                                 'date': datetime.now(timezone(timedelta(hours=8))).date().isoformat()}
            conn.execute('''UPDATE agent.dialogue_sessions SET permissions=%s,revision=revision+1,
                updated_at=%s WHERE namespace=%s AND conversation_id=%s''',
                (Jsonb(permissions), event_time(), self.namespace, cid))

    def consume_grant(self, cid, execution_id, tool, arguments):
        with self.knowledge.connection() as conn, conn.transaction():
            row = conn.execute('''SELECT permissions,state,execution_id FROM agent.dialogue_sessions
                WHERE namespace=%s AND conversation_id=%s FOR UPDATE''', (self.namespace, cid)).fetchone()
            if row['state'] != 'running' or row['execution_id'] != execution_id:
                raise ValueError('DIALOGUE_STOPPED: 执行身份已变化，未开始新动作')
            permissions = dict(row['permissions'])
            grant = dict(permissions.get(tool) or {})
            today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
            if (grant.get('execution_id') != execution_id or grant.get('denied')
                    or grant.get('date') != today or int(grant.get('remaining', 0)) < 1):
                return False
            if grant.get('post_ids') is not None and arguments.get('post_id') not in grant['post_ids']:
                return False
            if any(arguments.get(k) != v for k, v in grant.get('arguments_scope', {}).items()):
                return False
            grant['remaining'] -= 1
            permissions[tool] = grant
            conn.execute('''UPDATE agent.dialogue_sessions SET permissions=%s,revision=revision+1
                WHERE namespace=%s AND conversation_id=%s''', (Jsonb(permissions), self.namespace, cid))
            return True

    def abandon(self, cid, execution_id):
        self.query('''UPDATE agent.dialogue_actions SET status='uncertain',updated_at=%s
            WHERE namespace=%s AND conversation_id=%s AND execution_id=%s AND status='running' ''',
            (event_time(), self.namespace, cid, execution_id))

    def snapshot(self, cid):
        from src.llm.generate import _strip_reasoning_text
        def public_text(text):
            try:
                return _strip_reasoning_text(text)
            except ValueError:
                return '模型消息未完整分隔，已隐藏内部内容。'
        session = self.session(cid)
        events = self.query('''SELECT id,kind,payload,created_at FROM agent.dialogue_events
            WHERE namespace=%s AND conversation_id=%s ORDER BY id DESC LIMIT 100''', (self.namespace, cid))
        for event in events:
            if event['kind'] == 'assistant/message':
                event['payload']['text'] = public_text(event['payload'].get('text', ''))
        requests = self.query('''SELECT * FROM agent.dialogue_requests WHERE namespace=%s
            AND conversation_id=%s AND status='pending' ORDER BY created_at''', (self.namespace, cid))
        visible = []
        for row in requests:
            visible.append({'id': row['id'], 'kind': row['kind'], 'version': row['version'], **row['payload']})
        messages = []
        for message in self.conversations.get(cid, message_limit=100)['messages']:
            if message['role'] == 'assistant':
                message = {**message, 'content': public_text(message['content'])}
                if not message['content']:
                    continue
            messages.append(message)
        actions = self.actions(cid)
        goal = session['goal']
        public_goal = {**goal, 'counts': goal_evidence(goal, actions)[0]} if goal.get('state') != 'cleared' and goal else None
        return safe({'engine': 'langchain', 'state': session['state'], 'revision': session['revision'],
                     'execution_id': session['execution_id'], 'round_started_at': session['input'].get('round_started_at'),
                     'goal': public_goal, 'goal_version': goal.get('version', 0), 'events': list(reversed(events)),
                     'requests': visible, 'actions': actions,
                     'messages': messages})
