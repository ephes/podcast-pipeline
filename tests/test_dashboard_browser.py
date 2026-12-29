"""Synthetic browser regressions against the shipped dashboard, without a server or agents."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, expect

from podcast_pipeline.entrypoints.pick_web import _build_html_page

DASHBOARD = Path(__file__).parents[1] / "src/podcast_pipeline/static/dashboard.html"
FAKE_API = r"""
window.server = {
  assets: ['title_detail', 'description', 'cms_tags'].map(asset_id => ({
    asset_id, candidates: ['c1', 'c2'].map(candidate_id => ({
      candidate_id, format: 'plain', content: 'Synthetic copy', content_html: '<p>Synthetic copy</p>'
    })), selected_tags: [], tag_pool: [{tag: 'Python', count: 2}], selected_text: ''
  })),
  requests: [], pending: [], holds: [], bodyHolds: [], fail: [], notes: {}, jobStatus: {},
};
window.response = body => ({ok: true, text: async () => JSON.stringify(body)});
window.fetch = async (path, options = {}) => {
  const method = options.method || 'GET';
  const body = options.body ? JSON.parse(options.body) : {};
  const key = method + ' ' + path;
  server.requests.push({key, body, signal: options.signal});
  if (server.bodyHolds.includes(key)) {
    return {ok: true, text: () => new Promise((resolve, reject) => server.pending.push({key, resolve, reject, body}))};
  }
  if (server.holds.includes(key)) {
    return new Promise((resolve, reject) => server.pending.push({key, resolve, reject, body}));
  }
  if (server.fail.includes(key)) throw new Error('Synthetic failure');
  if (path === '/api/assets') return response(server.assets);
  if (path === '/api/status') return response({stages: {}});
  if (path === '/api/jobs') return response([]);
  if (path.startsWith('/api/jobs/')) return response(server.jobStatus);
  if (path === '/api/episode') return response({episode_id: 'synthetic', hosts: ['Host']});
  if (path.endsWith('/notes')) {
    if (method === 'PUT') server.notes[path] = body.notes;
    return response({notes: server.notes[path] || 'Stored notes'});
  }
  if (path.endsWith('/tags') && method === 'PUT') {
    server.assets.find(a => path.includes(a.asset_id)).selected_tags = body.tags;
  }
  if (method === 'DELETE') {
    const asset = server.assets.find(a => path.includes(a.asset_id));
    asset.candidates = asset.candidates.filter(c => !path.endsWith(c.candidate_id));
    server.assets = server.assets.filter(a => a.candidates.length);
  }
  return response({});
};
window.EventSource = class { addEventListener() {} close() {} };
window.alert = message => { window.lastAlert = message; };
window.confirm = () => true;
"""


@pytest.fixture
def page(request: pytest.FixtureRequest, browser: Browser) -> Iterator[Page]:
    page = browser.new_page()
    held_episode = getattr(request, "param", False)
    setup = "\nserver.holds = ['GET /api/episode'];" if held_episode else ""
    page.add_init_script(FAKE_API + setup)
    page.route(
        "http://dashboard.test/", lambda route: route.fulfill(body=DASHBOARD.read_text(), content_type="text/html")
    )
    page.goto("http://dashboard.test/")
    if held_episode:
        page.wait_for_function("server.pending.length === 1")
    else:
        page.wait_for_function("state.episodeData !== null")
    yield page
    page.close()


def pick(page: Page, asset: str = "title_detail") -> None:
    page.locator('[data-tab="pick"]').click()
    page.locator(f'#pick-sidebar [data-asset-id="{asset}"]').click()
    expect(page.locator("#pick-notes")).to_have_attribute("data-asset-id", asset)


def test_status_marks_texts_of_an_earlier_transcript(page: Page) -> None:
    grid = page.locator("#status-grid")
    show = """outdated => {
        state.statusData = {stages: {
            summary: true, summary_outdated: outdated, candidates: 3,
            candidates_outdated: outdated, draft_unfinished: false,
        }};
        renderStatus();
    }"""
    page.evaluate(show, False)
    expect(grid.locator(".status-ok .value")).to_have_text(["Ready", "3 total"])
    page.evaluate(show, True)
    expect(grid.locator(".status-ok")).to_have_count(0)
    expect(grid).to_contain_text("Outdated: run the draft again")
    expect(grid).to_contain_text("3 total (earlier transcript)")
    page.evaluate(
        "state.statusData.stages.summary_outdated = state.statusData.stages.candidates_outdated = false;"
        "state.statusData.stages.draft_unfinished = true; renderStatus()"
    )
    expect(grid.locator(".status-ok .value")).to_have_text(["Ready"])
    expect(grid).to_contain_text("3 total (draft unfinished)")


def test_render_generation(page: Page) -> None:
    pick(page)
    page.evaluate("server.holds = ['GET /api/assets/description/notes', 'GET /api/assets/title_detail/notes']")
    for asset in ["description", "title_detail", "description"]:
        page.locator(f'#pick-sidebar [data-asset-id="{asset}"]').click()
    page.wait_for_function("server.pending.length === 3")
    page.evaluate("server.pending[2].resolve(response({notes:'Winning notes'}))")
    expect(page.locator("#pick-notes")).to_have_value("Winning notes")
    page.evaluate(
        "server.pending[1].resolve(response({notes:'Stale A'}));server.pending[0].resolve(response({notes:'Stale B'}))"
    )
    page.wait_for_timeout(30)
    expect(page.locator("#pick-notes")).to_have_count(1)
    expect(page.locator("#pick-notes")).to_have_value("Winning notes")
    page.locator("#pick-custom-text").fill("Current text")
    page.locator('[data-action="save-custom"]').click()
    page.wait_for_function("server.requests.some(r => r.key === 'PUT /api/assets/description/selection')")
    assert page.evaluate("server.requests.find(r => r.key.endsWith('/selection')).body.text") == "Current text"


def test_notes_draft_retention(page: Page) -> None:
    pick(page)
    page.locator("#pick-notes").fill("Unsaved notes")
    page.locator('#pick-sidebar [data-asset-id="description"]').click()
    page.locator('#pick-sidebar [data-asset-id="title_detail"]').click()
    expect(page.locator("#pick-notes")).to_have_value("Unsaved notes")
    page.evaluate("server.fail = ['PUT /api/assets/title_detail/notes']")
    page.locator('[data-action="save-notes"]').click()
    page.wait_for_function("window.lastAlert?.includes('Failed')")
    page.evaluate("loadAssets()")
    expect(page.locator("#pick-notes")).to_have_value("Unsaved notes")
    page.evaluate("server.fail = []; server.holds = ['PUT /api/assets/title_detail/notes']")
    page.locator('[data-action="save-notes"]').click()
    page.wait_for_function("server.pending.length === 1")
    expect(page.locator('[data-action="save-notes"]')).to_be_disabled()
    count = page.evaluate("server.requests.length")
    page.evaluate("void saveNotes('title_detail')")
    assert page.evaluate("server.requests.length") == count
    page.locator("#pick-notes").fill("Newer notes")
    page.evaluate("server.pending[0].resolve(response({}))")
    page.wait_for_function("window.lastAlert === 'Notes saved.'")
    page.evaluate("loadAssets()")
    expect(page.locator("#pick-notes")).to_have_value("Newer notes")
    page.evaluate("server.holds = []")
    page.locator('[data-action="save-notes"]').click()
    page.wait_for_function("!Object.hasOwn(noteDrafts, 'title_detail')")


def test_unloaded_notes_cannot_be_overwritten(page: Page) -> None:
    page.evaluate("server.fail = ['GET /api/assets/title_detail/notes']")
    pick(page)
    expect(page.locator("#pick-notes-error")).to_contain_text("Notes not loaded: Synthetic failure")
    expect(page.locator("#pick-notes")).to_be_disabled()
    expect(page.locator('[data-action="save-notes"]')).to_have_count(0)
    page.evaluate("server.fail = []")
    page.locator('[data-action="retry-notes"]').click()
    expect(page.locator("#pick-notes")).to_have_value("Stored notes")
    expect(page.locator("#pick-notes")).to_be_enabled()

    # A draft that began with the loaded notes stays editable when a refresh fails.
    page.locator("#pick-notes").fill("Stored notes and more")
    page.evaluate("server.fail = ['GET /api/assets/title_detail/notes']; loadAssets()")
    page.wait_for_function("!document.getElementById('pick-main').hasAttribute('aria-busy')")
    expect(page.locator("#pick-notes")).to_have_value("Stored notes and more")
    page.locator('[data-action="save-notes"]').click()
    page.wait_for_function("server.notes['/api/assets/title_detail/notes'] === 'Stored notes and more'")


def test_custom_save_owns_only_submitted_draft(page: Page) -> None:
    pick(page)
    page.evaluate("server.holds = ['PUT /api/assets/title_detail/selection']")
    page.locator("#pick-custom-text").fill("A")
    page.locator('[data-action="save-custom"]').click()
    page.wait_for_function("server.pending.length === 1")
    expect(page.locator('[data-action="save-custom"]')).to_be_disabled()
    page.locator("#pick-custom-text").fill("B")
    page.evaluate("void saveCustomSelection('title_detail')")  # duplicate is refused while A is pending
    assert page.evaluate("server.pending.length") == 1
    page.evaluate("server.pending[0].resolve(response({}))")
    page.wait_for_function("!customSaves.has('title_detail')")
    expect(page.locator("#pick-custom-text")).to_have_value("B")
    expect(page.locator("#pick-custom-status")).to_have_text("Unsaved custom text.")
    page.evaluate("server.holds = []; server.fail = ['PUT /api/assets/title_detail/selection']")
    page.locator('[data-action="save-custom"]').click()
    expect(page.locator("#pick-custom-error")).to_have_text("Synthetic failure")
    page.evaluate("loadAssets()")
    expect(page.locator("#pick-custom-text")).to_have_value("B")
    expect(page.locator("#pick-custom-status")).to_have_text("Unsaved custom text.")
    page.evaluate("server.fail = []")
    page.locator('[data-action="save-custom"]').click()
    page.wait_for_function("!customSaves.has('title_detail') && customDrafts.title_detail.revision === 0")


def test_notes_save_preserves_streaming_job(page: Page) -> None:
    pick(page)
    page.evaluate("""() => {
      const log = document.getElementById('pick-regen-log');
      document.getElementById('pick-regen').style.display = '';
      window.originalLog = log;
      streamJob('synthetic', log, document.getElementById('pick-regen-progress'));
      state.currentJobStreams.synthetic.onmessage({data: JSON.stringify({type:'progress', message:'Before save'})});
    }""")
    page.locator("#pick-notes").fill("Updated")
    page.locator('[data-action="save-notes"]').click()
    page.wait_for_function("window.lastAlert === 'Notes saved.'")
    page.evaluate("""state.currentJobStreams.synthetic.onmessage({
      data: JSON.stringify({type:'progress', message:'After save'})
    })""")
    expect(page.locator("#pick-regen-log")).to_contain_text("After save")
    assert page.evaluate("originalLog.isConnected")
    expect(page.locator("#pick-regen")).to_be_visible()


def test_notes_ack_keeps_pending_candidate_refresh(page: Page) -> None:
    pick(page)
    page.locator("#pick-notes").fill("Saved during refresh")
    page.evaluate("""() => {
      server.assets[0].candidates.push({...server.assets[0].candidates[0], candidate_id:'c3'});
      server.holds = ['GET /api/assets/title_detail/notes'];
      void loadAssets();
    }""")
    page.wait_for_function("server.pending.length === 1")
    page.locator('[data-action="save-notes"]').click()
    page.wait_for_function("window.lastAlert === 'Notes saved.'")
    page.evaluate("server.pending[0].resolve(response({notes:'Stale stored notes'}))")
    expect(page.locator('[data-action="select-candidate"]')).to_have_count(3)
    expect(page.locator("#pick-notes")).to_have_value("Saved during refresh")


def test_keyboard_panel_navigation(page: Page) -> None:
    tabs = page.locator("#tabs button")
    expect(tabs).to_have_count(5)
    tabs.nth(0).focus()
    for index, name in enumerate(["overview", "draft", "review", "pick", "produce"]):
        if index:
            page.keyboard.press("Tab")
        expect(tabs.nth(index)).to_be_focused()
        page.keyboard.press("Enter" if index % 2 else "Space")
        expect(tabs.nth(index)).to_have_attribute("aria-pressed", "true")
        expect(page.locator(f"#panel-{name}")).to_be_visible()
        expect(page.get_by_role("region", name=name.title(), exact=True)).to_be_visible()
        assert page.locator(".tab-panel:not([hidden])").count() == 1
    page.keyboard.press("Shift+Tab")
    expect(tabs.nth(3)).to_be_focused()
    tabs.nth(1).click()
    expect(tabs.nth(1)).to_be_focused()
    expect(page.locator("#panel-draft")).to_be_visible()


def test_pick_focus_after_select_tag_switch_and_delete(page: Page) -> None:
    pick(page)
    select = page.locator('[data-action="select-candidate"][data-candidate-id="c1"]')
    select.focus()
    select.press("Enter")
    page.wait_for_function("server.requests.some(r => r.key === 'POST /api/select')")
    page.wait_for_timeout(50)
    expect(select).to_be_focused()
    sidebar = page.locator('#pick-sidebar [data-asset-id="cms_tags"]')
    sidebar.focus()
    sidebar.press("Enter")
    expect(page.locator("#pick-tag-input")).to_be_visible()
    expect(sidebar).to_be_focused()
    tag = page.locator('[data-action="toggle-tag"]')
    tag.focus()
    tag.press("Space")
    expect(tag).to_have_attribute("aria-pressed", "true")
    expect(tag).to_be_focused()
    page.locator('#pick-sidebar [data-asset-id="title_detail"]').click()
    delete = page.locator('[data-action="delete-candidate"][data-candidate-id="c1"]')
    delete.focus()
    delete.press("Enter")
    expect(delete).to_have_count(0)
    successor = page.locator('[data-action="delete-candidate"][data-candidate-id="c2"]')
    expect(successor).to_be_focused()
    successor.press("Enter")
    expect(page.locator("#pick-asset-heading")).to_have_text("description")
    expect(page.locator("#pick-asset-heading")).to_be_focused()


def test_background_refresh_preserves_latest_focus_and_caret(page: Page) -> None:
    pick(page)
    notes = page.locator("#pick-notes")
    notes.fill("Draft")
    page.evaluate("server.holds = ['GET /api/assets/title_detail/notes']; void loadAssets()")
    page.wait_for_function("server.pending.length === 1")
    notes.press("End")
    notes.press("!")
    page.evaluate("server.pending[0].resolve(response({notes:'Stored'}))")
    expect(notes).to_have_value("Draft!")
    expect(notes).to_be_focused()
    assert notes.evaluate("el => el.selectionStart") == 6
    page.evaluate("void loadAssets()")
    page.wait_for_function("server.pending.length === 2")
    sidebar = page.locator('#pick-sidebar [data-asset-id="description"]')
    sidebar.click()
    expect(notes).to_have_attribute("data-asset-id", "description")
    page.evaluate("server.pending[1].resolve(response({notes:'Stale'}))")
    page.wait_for_timeout(30)
    expect(sidebar).to_be_focused()
    expect(notes).to_have_attribute("data-asset-id", "description")


@pytest.mark.parametrize(
    "asset,input_id,key",
    [
        ("title_detail", "pick-refine-instruction", "POST /api/assets/title_detail/refine"),
        ("cms_tags", "pick-tag-input", "PUT /api/assets/cms_tags/tags"),
    ],
)
def test_composition_enter_does_not_submit(page: Page, asset: str, input_id: str, key: str) -> None:
    pick(page, asset)
    control = page.locator(f"#{input_id}")
    control.fill("Python")
    for properties in [{"isComposing": True}, {"keyCode": 229}]:
        prevented = control.evaluate(
            """(el, properties) => {
          el.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));
          const event = new KeyboardEvent('keydown', {key:'Enter', bubbles:true, cancelable:true, ...properties});
          el.dispatchEvent(event);
          return event.defaultPrevented;
        }""",
            properties,
        )
        assert prevented is False
    control.evaluate("""el => {
      el.addEventListener('keydown', event => event.preventDefault(), {once:true});
      el.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', bubbles:true, cancelable:true}));
    }""")
    assert page.evaluate("key => server.requests.filter(r => r.key === key).length", key) == 0
    control.evaluate("el => el.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}))")
    control.press("Enter")
    page.wait_for_function("key => server.requests.filter(r => r.key === key).length === 1", arg=key)


def test_removed_asset_focus_survives_superseding_refresh(page: Page) -> None:
    pick(page)
    page.evaluate("server.holds = ['GET /api/assets/description/notes']")
    first = page.locator('[data-action="delete-candidate"][data-candidate-id="c1"]')
    first.focus()
    first.press("Enter")
    expect(first).to_have_count(0)
    last = page.locator('[data-action="delete-candidate"][data-candidate-id="c2"]')
    last.focus()
    last.press("Enter")
    page.wait_for_function("server.pending.length === 1")
    page.evaluate("void loadAssets()")
    page.wait_for_function("server.pending.length === 2")
    page.evaluate("server.pending[1].resolve(response({notes:'Current'}))")
    expect(page.locator("#pick-asset-heading")).to_have_text("description")
    expect(page.locator("#pick-asset-heading")).to_be_focused()
    page.evaluate("server.pending[0].resolve(response({notes:'Stale'}))")
    expect(page.locator("#pick-asset-heading")).to_be_focused()


def test_superseded_tag_read_preserves_current_editor_and_focus(page: Page) -> None:
    pick(page)
    page.evaluate("""() => {
      delete state.assets.find(a => a.asset_id === 'cms_tags').selected_tags;
      server.holds = ['GET /api/assets/cms_tags/tags'];
    }""")
    page.locator('#pick-sidebar [data-asset-id="cms_tags"]').click()
    page.wait_for_function("server.pending.length === 1")
    current = page.locator('#pick-sidebar [data-asset-id="title_detail"]')
    current.click()
    expect(page.locator("#pick-notes")).to_have_attribute("data-asset-id", "title_detail")
    page.evaluate("server.pending[0].resolve(response({tags:['Stale tag']}))")
    expect(page.locator("#pick-notes")).to_have_count(1)
    expect(page.locator("#pick-tag-input")).to_have_count(0)
    expect(current).to_be_focused()


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/api/jobs/synthetic", False),
        ("GET", "/api/assets/title_detail/notes", True),
        ("PUT", "/api/assets/title_detail/selection", False),
        ("PUT", "/api/assets/title_detail/selection", True),
    ],
)
def test_api_deadline_covers_headers_and_body(page: Page, method: str, path: str, body: bool) -> None:
    page.clock.install()
    page.evaluate(
        """({method,path,body}) => {
      const key = method + ' ' + path;
      server[body ? 'bodyHolds' : 'holds'] = [key];
      window.deadlineResult = null;
      void apiJson(method, path, method === 'GET' ? undefined : {text:'A'})
        .catch(error => { window.deadlineResult = error.message; });
    }""",
        {"method": method, "path": path, "body": body},
    )
    page.wait_for_function("server.pending.length === 1")
    page.clock.run_for(30001)
    page.wait_for_function("window.deadlineResult !== null", timeout=1000)
    message = page.evaluate("window.deadlineResult")
    assert "timed out" in message
    if method != "GET":
        assert "outcome unknown" in message
    request_key = f"{method} {path}"
    assert page.evaluate("key => server.requests.filter(r => r.key === key).at(-1).signal.aborted", request_key)
    count = page.evaluate("key => server.requests.filter(r => r.key === key).length", request_key)
    page.evaluate("server.holds = []; server.bodyHolds = []")
    page.evaluate(
        "({method,path}) => apiJson(method, path, method === 'GET' ? undefined : {text:'B'})",
        {"method": method, "path": path},
    )
    assert page.evaluate("key => server.requests.filter(r => r.key === key).length", request_key) == count + 1
    page.clock.run_for(30001)
    assert (
        page.evaluate("key => server.requests.filter(r => r.key === key).at(-1).signal.aborted", request_key) is False
    )  # successful timer was cleared


def test_timeout_releases_custom_save_without_repeating_mutation(page: Page) -> None:
    pick(page)
    page.clock.install()
    page.evaluate("server.bodyHolds = ['PUT /api/assets/title_detail/selection']")
    page.locator("#pick-custom-text").fill("A")
    page.locator('[data-action="save-custom"]').click()
    page.wait_for_function("server.pending.length === 1")
    page.clock.run_for(30001)
    expect(page.locator('[data-action="save-custom"]')).to_be_enabled()
    expect(page.locator("#pick-custom-error")).to_contain_text("outcome unknown")
    expect(page.locator("#pick-custom-text")).to_have_value("A")
    assert page.evaluate("server.requests.filter(r => r.key.endsWith('/selection')).length") == 1
    page.evaluate("server.bodyHolds = []")
    page.locator("#pick-custom-text").fill("B")
    page.locator('[data-action="save-custom"]').click()
    page.wait_for_function("server.requests.filter(r => r.key.endsWith('/selection')).length === 2")


def test_close_conflict_preserves_progress_and_allows_retry(page: Page) -> None:
    page.wait_for_function("state.jobPollInterval !== null")
    page.evaluate("""() => {
      server.holds = ['POST /api/done'];
      streamJob('synthetic', elements.produceLog, elements.produceProgress);
      window.jobStream = state.currentJobStreams.synthetic;
    }""")
    close = page.get_by_role("button", name="Close", exact=True)
    close.click()
    page.wait_for_function("server.pending.length === 1")
    error = "A produce job is still running. Wait for it to finish, then close the dashboard."
    page.evaluate(
        """error => server.pending.shift().resolve({
          ok: false, status: 409, text: async () => JSON.stringify({error, job_id: 'synthetic'})
        })""",
        error,
    )
    page.wait_for_function("error => window.lastAlert === error", arg=error)
    assert page.evaluate("state.currentJobStreams.synthetic === window.jobStream && state.jobPollInterval !== null")
    expect(close).to_be_enabled()

    page.evaluate("server.holds = []")
    close.click()
    expect(page.get_by_text("Dashboard closed.")).to_be_visible()
    assert page.evaluate("state.jobPollInterval === null && Object.keys(state.currentJobStreams).length === 0")


def test_close_finishes_when_server_is_already_gone(page: Page) -> None:
    page.wait_for_function("state.jobPollInterval !== null")
    page.evaluate("""() => {
      server.holds = ['POST /api/done'];
      streamJob('synthetic', elements.produceLog, elements.produceProgress);
    }""")
    page.get_by_role("button", name="Close", exact=True).click()
    page.wait_for_function("server.pending.length === 1")
    page.evaluate("server.pending.shift().reject(new TypeError('Failed to fetch'))")
    expect(page.get_by_text("Dashboard closed.")).to_be_visible()
    assert page.evaluate("window.lastAlert === undefined")
    assert page.evaluate("state.jobPollInterval === null && Object.keys(state.currentJobStreams).length === 0")


def test_stalled_health_check_can_recover(page: Page) -> None:
    page.clock.install()
    page.evaluate("""() => {
      server.holds = ['GET /api/jobs/synthetic'];
      window.finished = false;
      streamJob('synthetic', elements.draftLog, elements.draftProgress, () => { window.finished = true; });
      void state.currentJobStreams.synthetic.onerror();
    }""")
    page.wait_for_function("server.pending.length === 1")
    page.clock.run_for(30001)
    page.evaluate("""() => {
      server.holds = [];
      server.jobStatus = {status: 'completed'};
      void state.currentJobStreams.synthetic.onerror();
    }""")
    page.wait_for_function("window.finished", timeout=1000)
    assert page.evaluate("server.requests.filter(r => r.key === 'GET /api/jobs/synthetic').length") == 2
    assert page.evaluate("server.requests.some(r => r.key === 'POST /api/draft')") is False


@pytest.mark.parametrize("page", [True], indirect=True)
def test_metadata_load_preserves_typing_and_intentional_clear(page: Page) -> None:
    expect(page.locator("#save-metadata-btn")).to_be_disabled()
    expect(page.locator("#metadata-status")).to_contain_text("Loading")
    page.locator("#meta-episode-id").fill("Typed title")
    page.locator("#meta-hosts").fill("Temporary")
    page.locator("#meta-hosts").fill("")
    page.evaluate("server.pending[0].resolve(response({episode_id:'Stored', hosts:['Stored host']}))")
    expect(page.locator("#save-metadata-btn")).to_be_enabled()
    expect(page.locator("#meta-episode-id")).to_have_value("Typed title")
    expect(page.locator("#meta-hosts")).to_have_value("")
    page.locator("#save-metadata-btn").click()
    page.wait_for_function("server.requests.some(r => r.key === 'POST /api/episode')")
    assert page.evaluate("server.requests.find(r => r.key === 'POST /api/episode').body") == {
        "episode_id": "Typed title",
        "hosts": [],
    }


@pytest.mark.parametrize("page", [True], indirect=True)
def test_metadata_failure_requires_baseline_and_explicit_retry(page: Page) -> None:
    page.evaluate("server.pending[0].reject(new Error('Synthetic read failure'))")
    expect(page.locator("#metadata-status")).to_contain_text("Synthetic read failure")
    expect(page.locator("#save-metadata-btn")).to_be_disabled()
    page.evaluate("saveMetadata()")
    assert page.evaluate("server.requests.some(r => r.key === 'POST /api/episode')") is False
    page.locator("#meta-episode-id").fill("Retained draft")
    page.evaluate("server.holds = []")
    page.locator("#retry-metadata-btn").click()
    expect(page.locator("#save-metadata-btn")).to_be_enabled()
    expect(page.locator("#meta-episode-id")).to_have_value("Retained draft")
    expect(page.locator("#meta-hosts")).to_have_value("Host")
    page.locator("#save-metadata-btn").click()
    page.wait_for_function("server.requests.some(r => r.key === 'POST /api/episode')")


@pytest.mark.parametrize("page", [True], indirect=True)
def test_metadata_retry_keeps_keyboard_focus(page: Page) -> None:
    page.evaluate("server.pending[0].reject(new Error('First failure'))")
    retry = page.locator("#retry-metadata-btn")
    expect(retry).to_be_visible()
    retry.focus()
    retry.press("Enter")
    page.wait_for_function("server.pending.length === 2")
    expect(retry).to_be_focused()
    expect(retry).to_have_attribute("aria-disabled", "true")
    retry.press("Enter")
    assert page.evaluate("server.pending.length") == 2
    page.evaluate("server.pending[1].reject(new Error('Second failure'))")
    expect(page.locator("#metadata-status")).to_contain_text("Second failure")
    expect(retry).to_be_focused()
    expect(retry).to_have_attribute("aria-disabled", "false")
    page.evaluate("server.holds = []")
    retry.press("Enter")
    expect(page.locator("#save-metadata-btn")).to_be_enabled()
    expect(retry).to_be_focused()
    expect(retry).to_have_text("Reload metadata")


@pytest.mark.parametrize("page", [True], indirect=True)
@pytest.mark.parametrize("save_timeout", [False, True])
def test_metadata_reload_cannot_hide_pending_save_failure(page: Page, save_timeout: bool) -> None:
    page.evaluate("server.pending[0].reject(new Error('Initial load failed'))")
    reload = page.locator("#retry-metadata-btn")
    expect(reload).to_be_visible()
    page.evaluate("server.holds = []")
    reload.click()
    expect(page.locator("#save-metadata-btn")).to_be_enabled()
    if save_timeout:
        page.clock.install()
    page.evaluate("server.holds = ['POST /api/episode']")
    page.locator("#save-metadata-btn").click()
    page.wait_for_function("server.pending.length === 2")
    expect(reload).to_have_attribute("aria-disabled", "true")
    reload.focus()
    reload.press("Enter")
    assert page.evaluate("server.requests.filter(r => r.key === 'GET /api/episode').length") == 2
    if save_timeout:
        page.clock.run_for(30001)
        expect(page.locator("#metadata-status")).to_contain_text("outcome unknown")
    else:
        page.evaluate("server.pending[1].reject(new Error('Synthetic save failure'))")
        expect(page.locator("#metadata-status")).to_contain_text("Synthetic save failure")
    expect(reload).to_have_attribute("aria-disabled", "false")
    expect(reload).to_be_focused()


def test_failed_regeneration_keeps_its_reason_visible(page: Page) -> None:
    pick(page)
    page.evaluate("""() => {
      const answer = window.fetch;
      window.fetch = (path, options) => path.endsWith('/regenerate') ?
        Promise.resolve(response({job_id: 'synthetic'})) : answer(path, options);
    }""")
    page.locator('[data-action="regenerate"]').click()
    page.wait_for_function("state.currentJobStreams.synthetic")
    page.evaluate("""state.currentJobStreams.synthetic.onmessage({
      data: JSON.stringify({type: 'done', status: 'failed', error: 'Drafter CLI failed'})
    })""")
    page.wait_for_timeout(100)  # A refresh would replace the panel by now.
    expect(page.locator("#pick-regen-log")).to_contain_text("Drafter CLI failed")
    expect(page.locator("#pick-regen")).to_be_visible()


JOBS_API = """() => {
  window.jobs = {}; window.streams = [];
  window.EventSource = class { constructor(url) { this.url = url; streams.push(this); } close() {} };
  const answer = window.fetch;
  window.fetch = async (path, options = {}) => {
    if (path === '/api/jobs') return response(Object.values(jobs));
    if (path.startsWith('/api/jobs/')) return response(jobs[path.split('/').pop()]);
    const job = /\\/(regenerate|refine)$/.exec(path);
    if (job || ['/api/draft', '/api/review', '/api/produce'].includes(path)) {
      server.requests.push({key: 'POST ' + path, body: JSON.parse(options.body)});
      const job_id = 'job' + (Object.keys(jobs).length + 1);
      jobs[job_id] = {job_id, stage: 'synthetic', status: 'running', progress: []};
      return response({job_id});
    }
    return answer(path, options);
  };
}"""
FINISH_STREAM = """([index, status, error]) => streams[index].onmessage({
  data: JSON.stringify({type: 'done', status, error})
})"""


def posts(page: Page, suffix: str) -> int:
    count = page.evaluate("suffix => server.requests.filter(r => r.key.endsWith(suffix)).length", suffix)
    assert isinstance(count, int)
    return count


def test_many_jobs_leave_connections_for_other_requests(page: Page) -> None:
    """A browser opens six connections per server; a stream per job would block every further request."""
    page.clock.install()
    page.evaluate(JOBS_API)
    page.evaluate("""() => {
      window.done = [];
      for (let i = 1; i <= 7; i++) {
        jobs['job' + i] = {job_id: 'job' + i, stage: 'regenerate:a' + i, status: 'running', progress: ['Line ' + i]};
        streamJob('job' + i, elements.draftLog, elements.draftProgress, result => done.push([i, result.status]));
      }
    }""")
    expect(page.locator("#draft-log")).to_contain_text("Line 7")
    assert page.evaluate("streams.length") == 1
    page.evaluate("""() => {
      jobs.job7.progress.push('More of 7');
      jobs.job7.status = 'failed';
      jobs.job7.error = 'Synthetic reason';
    }""")
    page.clock.run_for(2001)  # The other jobs are polled every two seconds.
    expect(page.locator("#draft-log")).to_contain_text("Job failed: Synthetic reason")
    assert page.evaluate("done") == [[7, "failed"]]
    lines = page.locator("#draft-log .log-line").all_inner_texts()
    assert (lines.count("Line 7"), lines.count("More of 7")) == (1, 1)


def test_reload_follows_running_jobs(page: Page) -> None:
    page.evaluate(JOBS_API)
    page.evaluate("""() => {
      for (const [id, stage] of [['d', 'summarize'], ['p', 'produce'], ['r', 'refine:title_detail']])
        jobs[id] = {job_id: id, stage, status: 'running', progress: []};
      jobs.old = {job_id: 'old', stage: 'review:title_detail', status: 'completed', progress: []};
      return loadJobs().then(followRunningJobs);
    }""")
    assert page.evaluate("streams.map(s => s.url)") == ["/api/jobs/d/stream"]
    assert page.evaluate("Object.keys(state.currentJobStreams)") == ["d", "p", "r"]
    page.locator('[data-tab="draft"]').click()
    expect(page.locator("#run-draft-btn")).to_be_disabled()
    expect(page.locator("#draft-log")).to_have_text("Following the running summarize job...")
    expect(page.locator("#run-produce-btn")).to_be_disabled()
    expect(page.locator("#run-review-btn")).to_be_enabled()
    pick(page)
    expect(page.locator("#pick-regen-log")).to_contain_text("Following the running refine:title_detail job...")
    expect(page.locator('[data-action="regenerate"]')).to_have_attribute("aria-disabled", "true")
    page.evaluate(FINISH_STREAM, [0, "completed", ""])
    page.locator('[data-tab="draft"]').click()
    expect(page.locator("#run-draft-btn")).to_be_enabled()


def test_page_follows_running_jobs_when_it_opens(page: Page) -> None:
    page.add_init_script("""
      const answer = window.fetch;
      window.fetch = async (path, options) => path === '/api/jobs' ?
        response([{job_id: 'd', stage: 'draft', status: 'running'}]) : answer(path, options);
    """)
    page.reload()
    expect(page.locator("#draft-log")).to_have_text("Following the running draft job...")
    expect(page.locator("#run-draft-btn")).to_be_disabled()


def test_pick_job_starts_once_and_keeps_its_reason_across_assets(page: Page) -> None:
    page.evaluate(JOBS_API)
    pick(page)
    page.locator('[data-action="regenerate"]').dblclick()
    page.wait_for_function("streams.length === 1")
    page.locator("#pick-refine-instruction").fill("shorter")
    page.locator("#pick-refine-instruction").press("Enter")
    assert (posts(page, "/regenerate"), posts(page, "/refine")) == (1, 0)
    expect(page.locator("#pick-regen-progress")).to_be_visible()

    page.locator('#pick-sidebar [data-asset-id="description"]').click()
    expect(page.locator("#pick-notes")).to_have_attribute("data-asset-id", "description")
    expect(page.locator("#pick-regen")).to_be_hidden()
    expect(page.locator('[data-action="regenerate"]')).to_have_attribute("aria-disabled", "false")
    page.evaluate(FINISH_STREAM, [0, "failed", "Drafter CLI failed"])
    page.locator('#pick-sidebar [data-asset-id="title_detail"]').click()
    expect(page.locator("#pick-regen-log")).to_contain_text("Job failed: Drafter CLI failed")
    expect(page.locator('[data-action="regenerate"]')).to_have_attribute("aria-disabled", "false")

    page.locator('[data-action="regenerate"]').click()
    page.wait_for_function("streams.length === 2")
    expect(page.locator("#pick-regen-log")).to_have_text("Regenerating candidates...")
    page.evaluate(FINISH_STREAM, [1, "completed", ""])
    expect(page.locator("#pick-regen")).to_be_hidden()


def test_refused_refinement_keeps_its_reason_across_assets(page: Page) -> None:
    page.evaluate("server.fail = ['POST /api/assets/title_detail/refine']")
    pick(page)
    page.locator('[data-action="refine"]').click()
    expect(page.locator("#pick-custom-error")).to_have_text("Synthetic failure")
    pick(page, "description")
    expect(page.locator("#pick-custom-error")).to_have_text("")
    pick(page)
    expect(page.locator("#pick-custom-error")).to_have_text("Synthetic failure")
    page.evaluate("server.fail = ['PUT /api/assets/title_detail/selection']")
    page.locator("#pick-custom-text").fill("Text")
    page.locator('[data-action="save-custom"]').click()
    page.wait_for_function("!customSaves.has('title_detail') && customDrafts.title_detail.refineError === ''")


def test_review_keeps_its_asset_and_refuses_an_invalid_limit(page: Page) -> None:
    page.evaluate(JOBS_API)
    page.locator('[data-tab="review"]').click()
    page.locator("#review-asset-select").select_option("description")
    page.locator('[data-tab="pick"]').click()
    page.locator('[data-tab="review"]').click()
    page.wait_for_timeout(100)  # The list is loaded again.
    expect(page.locator("#review-asset-select")).to_have_value("description")
    limit = page.get_by_label("Max iterations")
    for value in ["0", "11", ""]:
        limit.fill(value)
        page.locator("#run-review-btn").click()
    assert posts(page, "/api/review") == 0
    limit.fill("10")
    page.locator("#run-review-btn").click()
    page.wait_for_function("streams.length === 1")
    assert page.evaluate("server.requests.at(-1).body") == {"asset_id": "description", "max_iterations": 10}


def test_empty_episode_id_is_not_reported_as_saved(page: Page) -> None:
    page.locator("#meta-episode-id").fill(" ")
    page.locator("#save-metadata-btn").click()
    expect(page.locator("#metadata-status")).to_have_text("Not saved: enter an episode ID.")
    assert posts(page, "POST /api/episode") == 0


def test_close_asks_before_discarding_unsaved_edits(page: Page) -> None:
    unload = "() => !dispatchEvent(new Event('beforeunload', {cancelable: true}))"
    page.evaluate("window.confirm = message => { window.asked = message; return false; }")
    assert page.evaluate(unload) is False
    page.locator("#meta-hosts").fill("New host")
    pick(page)
    page.locator("#pick-custom-text").fill("Unsaved text")
    page.locator("#pick-notes").fill("Unsaved notes")
    close = page.get_by_role("button", name="Close", exact=True)
    close.click()
    asked = page.evaluate("window.asked")
    for edit in ["episode metadata", "title_detail (custom text)", "title_detail (notes)"]:
        assert edit in asked
    assert posts(page, "/api/done") == 0
    assert page.evaluate(unload) is True

    page.locator('[data-action="save-notes"]').click()
    page.locator('[data-action="save-custom"]').click()
    page.wait_for_function("Object.keys(noteDrafts).length === 0 && !customDrafts.title_detail?.textDirty")
    page.locator('[data-tab="overview"]').click()
    page.locator("#save-metadata-btn").click()
    expect(page.locator("#metadata-status")).to_have_text("Submitted metadata saved.")
    assert page.evaluate(unload) is False
    page.evaluate("window.asked = null")
    close.click()
    expect(page.get_by_text("Dashboard closed.")).to_be_visible()
    assert page.evaluate("window.asked") is None


def test_unreachable_dashboard_is_named_instead_of_the_browser_error(page: Page) -> None:
    pick(page)
    page.evaluate("() => { window.fetch = async () => { throw new TypeError('Failed to fetch'); }; }")
    page.locator("#pick-custom-text").fill("Text")
    page.locator('[data-action="save-custom"]').click()
    expect(page.locator("#pick-custom-error")).to_contain_text("No answer from the dashboard.")
    expect(page.locator("#pick-custom-text")).to_have_value("Text")


def test_empty_pick_tab_names_the_next_step(page: Page) -> None:
    page.evaluate("server.assets = []")
    page.locator('[data-tab="pick"]').click()
    expect(page.locator("#pick-main")).to_have_text("No candidates yet. Run the draft first.")


def test_phone_width_has_no_sideways_scrolling(page: Page) -> None:
    page.set_viewport_size({"width": 390, "height": 800})
    word = "Donaudampfschifffahrtsgesellschaftskapitaensmuetze"
    page.evaluate(
        """word => {
          const copy = `<p>${word}${word}</p><pre>${word}${word}</pre>`;
          server.assets.forEach(a => a.candidates.forEach(c => { c.content_html = copy; }));
          const answer = window.fetch;
          window.fetch = async (path, options) => path === '/api/jobs' ? response([{
            job_id: '5e7269b3-e4af-4e74-bf58-aea8efb2c895', stage: 'review:youtube_description', status: 'completed',
            result: {note: word}
          }]) : answer(path, options);
        }""",
        word,
    )
    for tab in ["pick", "draft", "review", "produce", "overview"]:
        page.locator(f'[data-tab="{tab}"]').click()
        if tab == "pick":
            pick(page)
        page.wait_for_timeout(50)
        beyond = page.evaluate("""() => [...document.querySelectorAll('body *')].filter(e => e.offsetParent &&
          !e.closest('pre') && e.getBoundingClientRect().right > 391).map(e => e.id || e.className || e.tagName)""")
        assert beyond == [], tab


def test_controls_have_names_and_readable_labels(page: Page) -> None:
    expect(page.locator("html")).to_have_attribute("lang", "en")
    pick(page)
    for name in ["Editorial Notes", "Custom text", "Text to refine", "Refine instruction"]:
        expect(page.get_by_label(name, exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Delete candidate 2")).to_be_visible()
    expect(page.locator('#pick-sidebar [aria-pressed="true"]')).to_have_text("title_detail")
    ratios = page.evaluate("""() => {
      const luminance = color => color.match(/[\\d.]+/g).slice(0, 3).map(v => v / 255)
        .map(v => v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
        .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
      const ratio = (a, b) => (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      const probe = document.body.appendChild(document.createElement('span'));
      const colour = value => { probe.style.color = value; return luminance(getComputedStyle(probe).color); };
      return [['--success', '--card-bg'], ['--warning', '--card-bg'], ['--info', '--card-bg'], ['--error', '--bg']]
        .map(([a, b]) => ratio(colour(`var(${a})`), colour(`var(${b})`)));
    }""")
    assert min(ratios) >= 4.5, ratios


def test_picker_fits_a_phone_and_names_its_controls(page: Page) -> None:
    page.set_viewport_size({"width": 390, "height": 800})
    page.add_init_script("""
      server.assets.forEach(a => {
        a.is_tag_asset = a.asset_id === 'cms_tags';
        a.max_tags = 12;
        a.selection_format = 'plain';
      });
      const answer = window.fetch;
      window.fetch = async (path, options) => {
        const body = JSON.parse(await (await answer(path, options)).text());
        return {ok: true, json: async () => body};
      };
    """)
    page.route("http://picker.test/", lambda route: route.fulfill(body=_build_html_page(), content_type="text/html"))
    page.goto("http://picker.test/")
    expect(page.locator("html")).to_have_attribute("lang", "en")
    for asset, names in {
        "title_detail": ["Custom text", "Text to refine", "Refine instruction"],
        "cms_tags": ["Add tag (comma-separated)"],
    }.items():
        page.locator(f'#sidebar [data-asset-id="{asset}"]').click()
        for name in names:
            expect(page.get_by_label(name, exact=True)).to_be_visible()
        beyond = page.evaluate("""() => [...document.querySelectorAll('body *')].filter(e => e.offsetParent &&
          e.getBoundingClientRect().right > 391).map(e => e.id || e.className || e.tagName)""")
        assert beyond == [], asset
