"""Pure exchange/draft regressions; DOM and keyboard coverage lives in Chromium tests."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from podcast_pipeline.entrypoints import pick_web
from podcast_pipeline.entrypoints.pick_web import _build_html_page
from tests.session_support import HANG_GUARD_SECONDS

SETUP = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
global.document = {getElementById: id => fields[id]};
const fields = {'custom-text':{value:'A'}, 'custom-error':{textContent:''},
 'refine-instruction':{value:'shorter'},'refine-source':{value:'editor'}};
const realTimeout = setTimeout;
global.timeoutDelays = [];
global.setTimeout = (fn, delay) => { timeoutDelays.push(delay); return realTimeout(fn, delay >= 30000 ? 10 : delay); };
global.alert = () => {};
"""
INIT = r"""
renderMain = renderSidebar = updateProgress = () => {};
assets = ['description', 'shownotes'].map(asset_id => ({asset_id, candidates:[], has_selection:false}));
activeAsset = 'description';
const response = data => ({ok:true, json: async () => data});
"""


def run_script(code: str, html: str | None = None) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Optional Node exchange tests require node; Chromium remains the UI gate")
    script = (html or _build_html_page()).split("<script>")[1].split("</script>")[0].rsplit("init();", 1)[0]
    result = subprocess.run(
        [node],
        input=SETUP
        + "\nvm.runInThisContext("
        + json.dumps(script)
        + ");\n"
        + INIT
        + "\nconst watchdog = realTimeout(() => {console.error('Unsettled operation'); process.exit(1)}, 1000);"
        + "\n(async () => {"
        + code
        # The page's keep-alive interval would keep Node running.
        + "})().then(() => process.exit(0)).catch(e => {console.error(e); process.exit(1)});",
        text=True,
        capture_output=True,
        timeout=HANG_GUARD_SECONDS,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("body_stall", [False, True])
@pytest.mark.parametrize("operation", ["select", "custom", "refine", "tags", "assets", "done"])
def test_exchange_deadline_settles_and_releases_choice(body_stall: bool, operation: str) -> None:
    stall = "{ok:true,json:() => new Promise(() => {})}" if body_stall else "new Promise(() => {})"
    actions = {
        "select": "handleSelect('description','c1')",
        "custom": "handleSaveCustom('description')",
        "refine": "handleRefine('description')",
        "tags": "saveTags(assets[0], ['Python'])",
        "assets": "init()",
        "done": "handleDone()",
    }
    code = r"""
      fetch = async path => path === '/api/assets' && 'OPERATION' !== 'assets' ? response(assets) : STALL;
      let settled = false;
      Promise.resolve(ACTION).catch(() => {}).finally(() => settled = true);
      await new Promise(resolve => realTimeout(resolve, 80));
      assert.equal(settled, true);
      assert.equal(pendingChoices.size, 0);
      assert.equal(refining.size, 0);
      fetch = async path => path === '/api/assets'
        ? response([{...assets[0], selected_candidate_id:'c2'}, assets[1]]) : response({ok:true});
      await handleSelect('description','c2');
      assert.equal(assets[0].selected_candidate_id, 'c2');
    """
    run_script(code.replace("STALL", stall).replace("ACTION", actions[operation]).replace("OPERATION", operation))


def test_selection_one_pending_choice() -> None:
    run_script(r"""
      let finish;
      let calls = 0;
      fetch = async path => {
        if (path === '/api/assets') return response([{...assets[0], selected_candidate_id:'c1'}, assets[1]]);
        calls++; return new Promise(resolve => finish = resolve);
      };
      const first = handleSelect('description','c1');
      await handleSelect('description','c2');
      assert.equal(calls, 1);
      finish(response({ok:true}));
      await first;
      assert.equal(assets[0].selected_candidate_id, 'c1');
    """)


def test_custom_save_acknowledges_only_submitted_revision() -> None:
    run_script(r"""
      let finish;
      fetch = async () => new Promise(resolve => finish = resolve);
      const saving = handleSaveCustom('description');
      currentDraft(assets[0]).text = 'B';
      currentDraft(assets[0]).revision = 1;
      currentDraft(assets[0]).dirty = true;
      activeAsset = 'shownotes';
      fields['custom-text'].value = 'Other editor';
      finish(response({text:'A'}));
      await saving;
      assert.equal(drafts.description.text, 'B');
      assert.equal(drafts.description.dirty, true);
      assert.equal(fields['custom-text'].value, 'Other editor');
    """)


@pytest.mark.parametrize(
    "event",
    [
        "{key:'Enter',isComposing:true}",
        "{key:'Enter',keyCode:229}",
        "{key:'Enter',defaultPrevented:true}",
    ],
)
def test_composing_enter_is_not_submission(event: str) -> None:
    run_script(f"assert.equal(committedEnter({event}), false); assert.equal(committedEnter({{key:'Enter'}}), true);")


def test_focus_restores_equivalent_control_and_caret() -> None:
    run_script(r"""
      let focused = false, caret;
      const old = {id:'custom-text',isConnected:true,selectionStart:2,selectionEnd:5,selectionDirection:'forward'};
      document.activeElement = old;
      document.querySelector = () => ({focus:() => focused = true, setSelectionRange:(...args) => caret = args});
      global.CSS = {escape: value => value};
      withFocus(() => old.isConnected = false);
      assert.equal(focused, true);
      assert.deepEqual(caret, [2,5,'forward']);
    """)


def test_sidebar_uses_native_buttons() -> None:
    run_script(r"""
      const nodes = [];
      const sidebar = {appendChild: node => nodes.push(node)};
      document.getElementById = () => sidebar;
      document.createElement = tag => ({tag, dataset:{}, appendChild:() => {}, setAttribute:() => {}});
      _renderSidebar();
      assert.equal(nodes.length, 2);
      assert.equal(nodes[0].tag, 'button');
      assert.equal(nodes[0].type, 'button');
      assert.equal(nodes[0].dataset.assetId, 'description');
    """)


def test_custom_error_stays_with_submitting_asset() -> None:
    run_script(r"""
      let finish;
      fetch = async path => path === '/api/assets' ? response(assets) : new Promise(resolve => finish = resolve);
      const saving = handleSaveCustom('description');
      activeAsset = 'shownotes';
      fields['custom-error'].textContent = '';
      finish({ok:false,json:async () => ({error:'Save failed'})});
      await saving;
      assert.equal(fields['custom-error'].textContent, '');
      assert.match(drafts.description.error, /Save failed/);
    """)


def test_matching_custom_ack_clears_its_dirty_state() -> None:
    run_script(r"""
      currentDraft(assets[0]).dirty = true;
      fetch = async () => response({text:'A'});
      await handleSaveCustom('description');
      assert.equal(drafts.description.dirty, false);
      assert.equal(drafts.description.text, 'A');
    """)


def test_unreachable_picker_is_named_instead_of_the_browser_error() -> None:
    run_script(r"""
      fetch = async () => { throw new TypeError('Failed to fetch'); };
      await handleSaveCustom('description');
      assert.match(drafts.description.error, /No answer from the picker/);
      assert.doesNotMatch(drafts.description.error, /Failed to fetch/);
    """)


def test_done_asks_before_discarding_unsaved_text() -> None:
    run_script(r"""
      const asked = [], posted = [];
      global.confirm = text => { asked.push(text); return false; };
      fetch = async path => { posted.push(path); return response({}); };
      Object.assign(currentDraft(assets[0]), {text: 'Unsaved', dirty: true});
      await handleDone();
      assert.equal(asked.length, 1);
      assert.match(asked[0], /description/);
      assert.deepEqual(posted, []);
      let warned = false;
      onbeforeunload({preventDefault: () => { warned = true; }});
      assert.equal(warned, true);
      Object.assign(currentDraft(assets[0]), {dirty: false});
      warned = false;
      onbeforeunload({preventDefault: () => { warned = true; }});
      assert.equal(warned, false);
    """)


def test_refine_uses_the_server_refine_deadline_and_reconciles_after_unknown_outcome() -> None:
    code = r"""
      const published = {candidate_id: 'r1', content: 'Refined', content_html: '<p>Refined</p>'};
      fetch = async path => path === '/api/assets'
        ? response([{...assets[0], candidates: [published]}, assets[1]])
        : new Promise(() => {});
      timeoutDelays.length = 0;
      await handleRefine('description');
      assert.ok(timeoutDelays.includes(123456), String(timeoutDelays));
      assert.equal(refining.size, 0);
      assert.deepEqual(assets[0].candidates.map(c => c.candidate_id), ['r1']);
      assert.match(drafts.description.error, /outcome unknown/);
    """
    run_script(code, _build_html_page(refine_deadline_ms=123456))


def test_conflicting_draft_keeps_its_baseline_until_explicit_reload() -> None:
    run_script(r"""
      const asset = assets[0];
      Object.assign(asset, {selection_version:'A', custom_selected:true, selected_text:'original'});
      const draft = currentDraft(asset);
      Object.assign(draft, {text:'C', dirty:true});
      fields['custom-text'].value = 'C';
      const versions = [];
      fetch = async (path, options) => {
        if (path === '/api/assets')
          return response([{...asset, selected_text:'B', selection_version:'new'}, assets[1]]);
        versions.push(JSON.parse(options.body).selection_version);
        return {ok:false, status:409, json:async () => ({error:'changed',code:'selection_changed'})};
      };
      await handleSaveCustom('description');
      assert.equal(draft.text, 'C');
      assert.equal(draft.conflict, true);
      fields['custom-text'].value = 'C2';
      await handleSaveCustom('description');
      assert.deepEqual(versions, ['A','A']);
      assert.equal(draft.text, 'C2');
      await reloadSavedSelection(asset);
      assert.equal(draft.text, 'B');
      assert.equal(draft.version, 'new');
      assert.equal(draft.dirty, false);
    """)


@pytest.mark.parametrize(("page", "name"), [("pick", "editableText"), ("dashboard", "editableCandidateText")])
def test_edit_keeps_plain_text_that_starts_with_a_hash(page: str, name: str) -> None:
    html = (Path(pick_web.__file__).parents[1] / "static" / f"{page}.html").read_text(encoding="utf-8")
    source = "\n".join(re.findall(rf"^const SINGLE_LINE_ASSET.*?$|^function {name}\(.*?^}}$", html, re.M | re.S))
    cases = [
        ["title_detail", "#100DaysOfCode im Rückblick", "#100DaysOfCode im Rückblick"],
        ["title_detail", "# Titel (Kandidat 1)\n\nPython 3.15\n", "Python 3.15"],
        ["title_detail", "# Python 3.15", "Python 3.15"],
        ["title_detail", "C# und F#", "C# und F#"],
        ["summary_short", "# Kurz\n\n#Python\nMehr dazu.", "#Python\nMehr dazu."],
    ]
    run_script(
        "".join(
            f"assert.equal({name}({{asset_id: {json.dumps(asset)}, selection_format: 'plain'}},"
            f" {{content: {json.dumps(content)}}}), {json.dumps(expected)});"
            for asset, content, expected in cases
        ),
        f"<script>{source}</script>",
    )
