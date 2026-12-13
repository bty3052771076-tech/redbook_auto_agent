import os
from time import perf_counter

import pytest
from playwright.sync_api import sync_playwright

from src.publish.playwright_steps import (
    _click_draft,
    _fill_text_fields,
    _maybe_select_cover,
    _read_back_saved_draft,
    _wait_for_any_locator,
)
from src.storage.models import AssetInfo, Post


@pytest.fixture
def page():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=os.getenv(
            'REDBOOK_CHROME_EXECUTABLE', r'C:\Program Files\Google\Chrome\Application\chrome.exe'))
        page = browser.new_page(viewport={'width': 1280, 'height': 720})
        page.set_default_timeout(1000)
        yield page
        browser.close()


def test_closed_shadow_save_targets_real_button_not_host(page):
    page.set_content('''<xhs-publish-btn save-text="暂存离开"></xhs-publish-btn>
        <script>
        window.saved=0; window.published=0;
        const host=document.querySelector('xhs-publish-btn');
        const root=host.attachShadow({mode:'closed'});
        root.innerHTML='<button id="save">暂存离开</button><button id="publish">发布</button>';
        root.querySelector('#save').onclick=()=>window.saved++;
        root.querySelector('#publish').onclick=()=>window.published++;
        </script>''')
    ok, detail = _click_draft(page)
    assert ok, detail
    assert page.evaluate('window.saved') == 1
    assert page.evaluate('window.published') == 0


def test_no_save_button_never_clicks_publish_or_coordinates(page):
    page.set_content('''<style>button {position:fixed; bottom:0; left:0; width:100%; height:100px}</style>
        <button onclick="window.published++">发布</button><script>window.published=0</script>''')
    ok, detail = _click_draft(page)
    assert not ok
    assert page.evaluate('window.published') == 0


def test_disabled_save_does_not_fall_through_to_publish(page):
    page.set_content('''<xhs-publish-btn save-text="暂存离开" save-disabled="true"></xhs-publish-btn>
        <script>window.saved=0; window.published=0;
        const root=document.querySelector('xhs-publish-btn').attachShadow({mode:'closed'});
        root.innerHTML='<button disabled>暂存离开</button><button>发布</button>';
        root.querySelectorAll('button')[0].onclick=()=>window.saved++;
        root.querySelectorAll('button')[1].onclick=()=>window.published++;</script>''')
    assert _click_draft(page)[0] is False
    assert page.evaluate('window.saved+window.published') == 0


def test_text_entry_without_pacing_preserves_trusted_input_and_saved_revision(page, monkeypatch):
    title = '模拟稿件标题'
    body = '消息来源：公开资料\n\n内容：' + '这段文字仅用于检查编辑器保存完整内容。' * 14 + '\n\n评价：保留证据。'
    post = Post(title=title, body=body)
    fixture = '''<main id="editor">
      <input id="title" placeholder="标题"><div id="body" contenteditable="true"></div>
      <button onclick="storeDraft()">暂存离开</button></main>
      <script>
      const state = {}; window.events = [];
      for (const el of document.querySelectorAll('#title,#body')) {
        for (const type of ['input','blur']) {
          el.addEventListener(type, event => {
            if (!event.isTrusted) return;
            events.push([el.id, type]);
            if (type === 'blur') state[el.id] = el.value ?? el.innerText;
          });
        }
      }
      function storeDraft() {
        const editor = document.querySelector('#editor');
        const row = document.createElement('article'); row.className = 'draft-item';
        const title = document.createElement('p'); title.className = 'draft-title-text';
        title.textContent = state.title; row.append(title);
        const actions = document.createElement('div'); actions.className = 'draft-actions';
        const edit = document.createElement('button'); edit.textContent = '编辑';
        edit.onclick = () => {
          editor.querySelector('#title').value = state.title;
          editor.querySelector('#body').innerText = state.body;
          editor.querySelector('button').textContent = '发布笔记';
          row.replaceWith(editor);
        };
        actions.append(edit); row.append(actions); editor.replaceWith(row);
      }
      </script>'''
    for delay in ('5', None):
        if delay is None:
            monkeypatch.delenv('XHS_TYPE_DELAY_MS', raising=False)
        else:
            monkeypatch.setenv('XHS_TYPE_DELAY_MS', delay)
        page.goto('about:blank')
        page.set_content(fixture)
        started = perf_counter()
        assert _fill_text_fields(page, title, body) == (True, True)
        print(f'fill_title_body(delay={delay}): {perf_counter()-started:.3f}s')
        assert set(map(tuple, page.evaluate('window.events'))) == {
            (field, event) for field in ('title', 'body') for event in ('input', 'blur')}
        assert _click_draft(page)[0]
        assert _read_back_saved_draft(page, post, wait_timeout_ms=1000).ok


def test_any_editor_locator_respects_visibility_and_attach_states(page):
    page.set_content('''<input type="file" id="hidden-upload" hidden>
        <textarea id="editor" hidden></textarea>
        <script>setTimeout(() => document.querySelector('#editor').hidden = false, 30)</script>''')
    selectors = ['.missing-button', '#hidden-upload', '#editor']
    assert _wait_for_any_locator(page, selectors, 1000, state='attached') == '#hidden-upload'
    assert _wait_for_any_locator(page, selectors, 1000) == '#editor'


@pytest.mark.parametrize('preview_matches,multiple', [(True, False), (False, False), (True, True)])
def test_default_cover_only_skips_the_verified_single_image_preview(page, preview_matches, multiple):
    first = 'data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 width=%2232%22 height=%2232%22/%3E'
    second = first.replace('32', '40')
    image = lambda src: f'<div class="img-container"><img class="preview" src="{src}"></div>'
    page.set_content(f'''<div class="img-preview-area">{image(first)}{image(second) if multiple else ''}</div>
        <div class="publish-page-preview"><div class="swiper-slide-active">
          <img src="{first if preview_matches else second}">
        </div></div>
        <button onclick="window.opened++; document.querySelector('section').hidden=false">获取封面建议</button>
        <section role="dialog" class="cover-dialog" hidden>
          <img onclick="window.selected++" src="{first}"><button onclick="window.confirmed++">使用</button>
        </section>
        <script>window.opened=window.selected=window.confirmed=0</script>''')
    selected, detail = _maybe_select_cover(page)
    assert selected
    if preview_matches and not multiple:
        assert detail == 'default_cover=verified_single_image'
        assert page.evaluate('[window.opened, window.selected, window.confirmed]') == [0, 0, 0]
    else:
        assert detail == 'selected=True confirmed=True'
        assert page.evaluate('[window.opened, window.selected, window.confirmed]') == [1, 1, 1]


@pytest.mark.parametrize('stored_body,passed', [('已保存的正文', True), ('另一版的正文', False)])
def test_draft_readback_waits_for_any_visible_editor_label_without_skipping_verification(
    page, stored_body, passed,
):
    page.route('**/*', lambda route: route.abort())
    page.set_content(f'''<article class="draft-item">
        <p class="draft-title-text">回读夹具标题</p><time class="draft-time">最近</time>
        <div class="draft-actions"><button onclick="openDraft()">编辑</button></div></article>
        <p hidden>上传图文</p>
        <template id="editor"><p>发布笔记</p>
        <input placeholder="标题" value="回读夹具标题">
        <textarea placeholder="正文">{stored_body}</textarea>
        <div class="upload-item"><img src="https://clip.invalid/preview" width="32" height="32"></div>
        </template>
        <script>function openDraft() {{
          setTimeout(() => document.body.append(document.querySelector('#editor').content.cloneNode(true)), 40)
        }}</script>''')
    post = Post(title='回读夹具标题', body='已保存的正文', assets=[AssetInfo(path='fixture.png')])
    start = perf_counter()
    result = _read_back_saved_draft(page, post, wait_timeout_ms=1000)
    assert perf_counter() - start < 4
    assert result.title_ok and result.image_ok
    assert result.body_ok is passed and result.ok is passed
