"""Opt-in offline queue replay: pytest -q -s tests/bench_managed_delivery.py.

Recorded 2026-12-17, conversation 55a7aa5c. Replays service times, NOT
content, quality or live success. No internet, browser or provider requests.
"""
from itertools import count
import os
from threading import BoundedSemaphore
from time import monotonic, sleep
from uuid import uuid4

from langchain_core.messages import AIMessage

from src.agent.capabilities.store import CapabilityStore
from src.publish.draft_delivery import content_revision_fingerprint
from src.storage.files import load_post, save_post
from src.storage.models import AssetInfo, Post, PostStatus
from test_dialogue_daily_batch import (LongTaskModel, begin, dialogue_store, no_external_work,
                                       pg_agent_checkpointer, run_agent)


# Ordered candidate (initial recording, repair if still required). Rejections
# are the outcomes of the archived writer replay, not estimates of model quality.
COPY = [(19.81,), (14.47,), (16.15,), (18.33,), (20.77, 9.75), (20.12,), (17.5,), (24.98,),
        (15.28, 10.66), (17.38, 2.78), (19.33, 14.19), (21.39, 15.59), (22.03, 9.46),
        (25.60,), (23.20, 14.13)]
REJECTED = {4, 8, 9, 11}
IMAGES = [36.16, 30.06, 31.70, 39.47, 30.27, 29.25, 12.38, 15.86, 16.94, 17.64]
SAVES = [20.279, 19.307, 19.071, 18.071, 18.343, 19.552, 20.324, 18.372, 18.446, 19.617, 33.098]


def test_recorded_latency(dialogue_store, pg_agent_checkpointer, tmp_path):
    scale = float(os.getenv('REDBOOK_REPLAY_SCALE', '1'))
    assert 0 < scale <= 1
    store, cid = dialogue_store
    CapabilityStore(store.knowledge, namespace=store.namespace).ensure_schema()
    ids = [uuid4().hex for _ in COPY]
    digest = uuid4().hex
    selected = [pid for i, pid in enumerate(ids) if i not in REJECTED][:10] + [digest]
    base = tmp_path / 'data'
    writers, images = BoundedSemaphore(2), BoundedSemaphore(2)
    sequence, saves, attempts = count(), [], []
    started = monotonic()
    execution = begin(store, cid, '完全托管：生成今日10条每日新闻v1和1份每日AI讯息v2，优先重要、新鲜且不重复的事件，图片评分仅供参考，保存到小红书创作者中心草稿箱，不公开发布，不同步账号。')

    def execute(name, args, action):
        if name == 'news_search':
            # Intake + search + ranking, excluding the two redundant controller calls.
            sleep(max(0, 36.52 * scale - (monotonic() - started)))
            return dict(ok=True, materials=[dict(material_id=pid, original_chars=900,
                        source='fixture', title=pid, url='https://example.org/' + pid) for pid in ids])
        if name in ('generate_news', 'generate_digest'):
            pid = args.get('material_id', digest)
            attempts.append(pid)
            if pid == digest:
                sleep(94.254 * scale)
                meta = {'edition_v2': {'column': 'ai_digest_v2'}}
            else:
                i = ids.index(pid)
                sleep(5.5 * scale)
                for duration in COPY[i]:
                    with writers:
                        sleep(duration * scale)
                sleep(0.4 * scale)
                if i in REJECTED:
                    reason = ('model did not return a parseable JSON object' if i in (4, 9)
                              else 'unsupported_numeric_claim')
                    return dict(ok=False, status='failed', error_code='MATERIAL_GENERATION_FAILED',
                                error={'message': reason})
                meta = {'news': {'column': 'daily_news', 'material_id': pid}}
            post = Post(id=pid, title='Event ' + pid, body='Recorded ' + pid, platform=meta,
                        assets=[AssetInfo(path=str(tmp_path / 'digest.png'))] if pid == digest else [])
            save_post(post, base=base)
            return dict(ok=True, post_ids=[pid])
        post = load_post(args['post_id'], base=base)
        if name == 'create_image':
            sleep(3.3 * scale)
            with images:
                index = next(sequence)
                sleep(IMAGES[index] * scale)
            post.assets = [AssetInfo(path=str(tmp_path / (post.id + '.png')))]
            save_post(post, base=base)
            print('Offline image', index + 1, round(monotonic() - started, 2), flush=True)
            return dict(ok=True, post_ids=[post.id])
        assert name == 'save_draft' and post.assets and post.id == selected[len(saves)]
        if not saves:
            print('Offline first save', round(monotonic() - started, 2), flush=True)
        sleep(SAVES[len(saves)] * scale)
        saves.append(post.id)
        rev = content_revision_fingerprint(post)
        post.status = PostStatus.saved_draft
        post.platform['xhs_draft'] = {'revision_fingerprint': rev}
        save_post(post, base=base)
        return dict(ok=True, post_ids=[post.id], revision_fingerprint=rev, platform_receipt_confirmed=True)

    model = LongTaskModel(responses=[AIMessage(content=str(list(range(1, 16)))), AIMessage(content='完成。')])
    _, saver = pg_agent_checkpointer
    with saver() as (checkpoint, _):
        state = run_agent(store, cid, execution, model, checkpoint,
                          env={'REDBOOK_RUNTIME_ROOT': str(tmp_path)}, executor=execute)
    assert state['goal']['state'] == 'completed' and not state['requests']
    assert saves == selected and len(attempts) == len(set(attempts)) == 15
    print('Offline total', round(monotonic() - started, 2), 'scale', scale)
