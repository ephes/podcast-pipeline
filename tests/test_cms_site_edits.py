"""`podcast cms-draft` never replaces what somebody edited on the site, and sends finished transcripts.

The fake site follows the agreed editor API: chapter marks with ``metadata_revision`` and finished
transcripts through ``PUT``. ``FakeCast`` alone stands for a site without them.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import typer
from typer.testing import CliRunner

from podcast_pipeline import cms_transcript
from podcast_pipeline.cms_api import DjangoCastClient
from podcast_pipeline.cms_compare import CmsPart, audio_fingerprint, differing_fields
from podcast_pipeline.entrypoints import cms_draft as entry
from podcast_pipeline.entrypoints.cli import app
from tests.test_cms_draft import (
    FakeCast,
    _config,
    _finished_record,
    _plan,
    _production_history,
    _run,
    _set_episode_yaml,
    _workspace,
    _write_selected,
)

EPISODE = "/api/editor/episodes/141/"
TRANSCRIPT = "/api/editor/episodes/141/transcript/"
AUDIO = "/api/editor/media/audios/83/"
VTT = "WEBVTT\n\n00:00:00.000 --> 00:00:04.000\n<v Ada>Hallo.\n\n00:00:04.000 --> 00:01:02.500\n<v Ben>Hi.\n"
TEXT, AUDIO_PART, TRANSCRIPT_PART = CmsPart.text, CmsPart.audio, CmsPart.transcript


class ModernCast(FakeCast):
    def __init__(self) -> None:
        super().__init__()
        self.accept_enabled_diarization = True
        self.supports_contributors = True
        for audio_id in (83, 84):
            self.options_allow[f"/api/editor/media/audios/{audio_id}/"] = "GET, PATCH, OPTIONS"
        self.options_allow[TRANSCRIPT] = "GET, POST, PUT, OPTIONS"
        self.transcripts: dict[int, bytes] = {}
        self.generation_active = False
        self.lose_answer_to: tuple[str, str] | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        response = super().handle(request)
        if self.lose_answer_to == (request.method, request.url.path) and response.status_code < 400:
            self.lose_answer_to = None
            raise httpx.ReadTimeout("lost", request=request)
        return response

    def _episode_json(self, episode: dict[str, Any]) -> dict[str, Any]:
        """Wagtail stores rich text its own way."""
        data = super()._episode_json(episode)
        for section in ("overview", "detail"):
            data[section] = [
                {
                    **block,
                    "value": block["value"]
                    .replace("strong>", "b>")
                    .replace("em>", "i>")
                    .replace("\n", "")
                    .replace("<p>", '<p data-block-key="x1">'),
                }
                if isinstance(block["value"], str)
                else block
                for block in data[section]
            ]
        return data

    def _audio_json(self, audio_id: int) -> dict[str, Any]:
        audio = self.audios[audio_id]
        fields = {name: audio["fields"].get(name, "") for name in ("title", "subtitle", "chaptermarks")}
        state = json.dumps([fields, audio["mode"]], sort_keys=True).encode()
        return {
            **super()._audio_json(audio_id),
            **fields,
            "metadata_revision": hashlib.sha256(state).hexdigest(),
            "files_revision": self.files_of(audio_id),
        }

    def files_of(self, audio_id: int) -> str:
        audio = self.audios[audio_id]
        return hashlib.sha256(repr([audio["file"], audio.get("added")]).encode()).hexdigest()

    def replace_file(self, audio_id: int) -> None:
        """Somebody chooses another sound file for the Audio in Wagtail."""
        self.audios[audio_id]["file"] = (b"mp3", b"other-cut.mp3")

    def _patch_audio(self, audio_id: int, request: httpx.Request) -> httpx.Response:
        body = request.read()
        if request.headers["Content-Type"].startswith("application/x-www-form-urlencoded"):
            fields = {key: values[0] for key, values in parse_qs(body.decode(), keep_blank_values=True).items()}
        else:
            found = re.findall(rb'name="(\w+)"\r\n\r\n(.*?)\r\n--', body, re.S)
            fields = {key.decode(): value.decode() for key, value in found}
        base = fields.pop("base_metadata_revision", None)
        if base is not None and base != self._audio_json(audio_id)["metadata_revision"]:
            return httpx.Response(409, json={"code": "revision_conflict"})
        if fields.pop("base_files_revision") != self.files_of(audio_id):  # The pipeline always sends it.
            return httpx.Response(409, json={"code": "audio_changed"})
        if any(item["podcast_audio"] == {"id": audio_id} and item["live"] for item in self.episodes.values()):
            return httpx.Response(409, json={"code": "published_post"})
        self.audios[audio_id]["fields"].update({k: v for k, v in fields.items() if k != "transcript_diarization_mode"})
        if "transcript_diarization_mode" in fields or b"filename=" in body:
            return super()._patch_audio(audio_id, request)
        return httpx.Response(200, json=self._audio_json(audio_id))

    def _episode_route(self, request: httpx.Request, episode_id: int, action: str | None) -> httpx.Response:
        if action != "transcript/" or request.method == "POST" or episode_id not in self.episodes:
            return super()._episode_route(request, episode_id, action)
        audio_id = self.episodes[episode_id]["podcast_audio"]["id"]
        if request.method == "GET":
            return httpx.Response(200, json=self._transcript_json(episode_id, audio_id))
        assert request.method == "PUT"
        body = request.read()
        base = re.search(rb'name="base_revision"\r\n\r\n(.*?)\r\n--', body, re.S)
        sent = re.search(rb'name="transcript"; filename="[^"]+"\r\n.*?\r\n\r\n(.*?)\r\n--', body, re.S)
        source = [
            re.search(rb'name="%s"\r\n\r\n(.*?)\r\n--' % name, body) for name in (b"audio", b"base_files_revision")
        ]
        assert base is not None and sent is not None and source[0] and source[1]
        if (source[0][1].decode(), source[1][1].decode()) != (str(audio_id), self.files_of(audio_id)):
            return httpx.Response(409, json={"code": "audio_changed"})
        content, current = sent[1], self.transcripts.get(audio_id)
        if self.generation_active:
            return httpx.Response(409, json={"code": "generation_active"})
        if content != current:
            if base[1].decode() != self.revision_of(audio_id):
                return httpx.Response(409, json={"code": "revision_conflict"})
            self.transcripts[audio_id] = content
        return httpx.Response(
            200 if current else 201,
            json={**self._transcript_json(episode_id, audio_id), "changed": content != current},
        )

    def revision_of(self, audio_id: int) -> str:
        content = self.transcripts.get(audio_id)
        return hashlib.sha256(content).hexdigest() if content else ""

    def _transcript_json(self, episode_id: int, audio_id: int) -> dict[str, Any]:
        revision = self.revision_of(audio_id)
        return {
            "episode": {"id": episode_id},
            "audio": {"id": audio_id},
            "generation": None,
            "transcript": {"id": 5, "revision": revision} if revision else None,
        }

    def edit(self, **fields: Any) -> None:
        """Somebody saves the draft in Wagtail."""
        self.revision += 1
        self.episodes[141].update(fields, latest_revision_id=self.revision)

    def writes(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path) for r in self.requests if r.method not in {"GET", "OPTIONS"}]


@pytest.fixture(autouse=True)
def audio_length(monkeypatch: pytest.MonkeyPatch) -> dict[str, float | None]:
    length: dict[str, float | None] = {"seconds": 3600.0}
    monkeypatch.setattr(cms_transcript, "audio_seconds", lambda path: length["seconds"])
    return length


def _use(monkeypatch: pytest.MonkeyPatch, server: FakeCast) -> None:
    monkeypatch.setattr(
        entry,
        "DjangoCastClient",
        lambda base_url, token: DjangoCastClient(base_url, token, transport=server.transport()),
    )


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> ModernCast:
    server = ModernCast()
    _use(monkeypatch, server)
    return server


@pytest.fixture
def old_site(monkeypatch: pytest.MonkeyPatch) -> FakeCast:
    server = FakeCast()
    server.accept_enabled_diarization = True
    server.supports_contributors = True
    server.options_allow = {AUDIO: "PATCH", TRANSCRIPT: "GET, POST"}
    _use(monkeypatch, server)
    return server


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An episode with a finished transcript next to the audio file."""
    path = _workspace(tmp_path)
    (path / "final.vtt").write_text(VTT, encoding="utf-8")
    _set_episode_yaml(path, cms={"transcript_file": "final.vtt"})
    _config(tmp_path, monkeypatch)
    return path


def _state(workspace: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((workspace / "cms/draft.json").read_text(encoding="utf-8"))
    return data


def _forget(workspace: Path, *names: str) -> None:
    state = {key: value for key, value in _state(workspace).items() if key not in names}
    (workspace / "cms/draft.json").write_text(json.dumps(state), encoding="utf-8")


def _chapters(workspace: Path, title: str) -> None:
    _set_episode_yaml(workspace, auphonic={"chapters": [{"start": 0, "title": title}]})


def test_first_run_is_complete_and_the_second_writes_nothing(
    workspace: Path, site: ModernCast, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(workspace)
    assert site.transcripts == {83: VTT.encode()}
    assert ("POST", TRANSCRIPT) not in site.writes()
    assert "No manual steps remain." in capsys.readouterr().out
    state, before = _state(workspace), site.episodes[141]["latest_revision_id"]
    assert state["episode_revision"] == before
    assert state["audio_revision"] == site._audio_json(83)["metadata_revision"]
    assert state["audio_files_revision"] == site.files_of(83)
    assert state["transcript_revision"] == site.revision_of(83)
    assert state["transcript_sha256"] == hashlib.sha256(VTT.encode()).hexdigest()

    site.requests.clear()
    _run(workspace)
    assert site.writes() == []
    assert _state(workspace) == state
    assert (len(site.audios), len(site.episodes)) == (1, 1)
    assert "Nothing to change in draft episode 141" in capsys.readouterr().out


def test_changed_workspace_goes_to_the_same_audio_and_draft(workspace: Path, site: ModernCast) -> None:
    _run(workspace)
    site.requests.clear()
    _chapters(workspace, "Neues Kapitel")
    _write_selected(workspace, "title_seo.txt", "Neuer SEO-Titel\n")
    (workspace / "final.vtt").write_text(VTT.replace("Hallo", "Moin"), encoding="utf-8")
    base = _state(workspace)["audio_revision"]

    _run(workspace)

    assert site.writes() == [("PATCH", AUDIO), ("PATCH", EPISODE), ("PUT", TRANSCRIPT)]
    (patch,) = site.calls("PATCH", AUDIO)
    assert parse_qs(patch.read().decode())["base_metadata_revision"] == [base]
    assert site.audios[83]["fields"]["chaptermarks"] == "00:00:00 Neues Kapitel"
    assert site.episodes[141]["seo_title"] == "Neuer SEO-Titel"
    assert b"Moin" in site.transcripts[83]
    site.requests.clear()
    _run(workspace)
    assert site.writes() == []


def _edit_text(site: ModernCast) -> None:
    site.edit(title="Von Hand")


def _edit_chapters(site: ModernCast) -> None:
    site.audios[83]["fields"]["chaptermarks"] = "00:00:07 Von Hand"


def _edit_mode(site: ModernCast) -> None:
    site.audios[83]["mode"] = "disabled"


def _edit_transcript(site: ModernCast) -> None:
    site.transcripts[83] = b"by hand"


@pytest.mark.parametrize("local_change", [False, True])
@pytest.mark.parametrize(
    ("edit", "part", "place"),
    [
        (_edit_text, TEXT, "title.*: https://cms.test/cms/pages/141/edit/"),
        (_edit_chapters, AUDIO_PART, "chapter marks .*Audio 83: https://cms.test/cms/audio/audio/edit/83/"),
        (_edit_mode, AUDIO_PART, "speaker separation"),
        (_edit_transcript, TRANSCRIPT_PART, "transcript of Audio 83, .*https://cms.test/cms/pages/141/edit/"),
    ],
)
def test_edits_on_the_site_stop_the_run_until_the_part_is_named(
    workspace: Path, site: ModernCast, edit: Any, part: CmsPart, place: str, local_change: bool
) -> None:
    _run(workspace)
    edit(site)
    if local_change:
        _chapters(workspace, "Neu")
        _write_selected(workspace, "title_seo.txt", "Neu\n")
        (workspace / "final.vtt").write_text(VTT.replace("Hallo", "Moin"), encoding="utf-8")
    remote = json.dumps([site.episodes, site.audios, site.transcripts], default=str)
    state = _state(workspace)

    with pytest.raises(typer.BadParameter, match=rf"(?s)Nothing was sent.*  {part}: .*{place}.*--overwrite {part}"):
        _run(workspace)
    assert json.dumps([site.episodes, site.audios, site.transcripts], default=str) == remote
    assert _state(workspace) == state

    _run(workspace, keep=[part])
    kept = json.loads(remote)
    if part is TEXT:
        assert site.episodes[141]["title"] == "Von Hand"
        assert ("Neu" in site.audios[83]["fields"]["chaptermarks"]) is local_change
    elif part is AUDIO_PART:
        assert (site.audios[83]["fields"], site.audios[83]["mode"]) == (kept[1]["83"]["fields"], kept[1]["83"]["mode"])
        assert (site.episodes[141]["seo_title"] == "Neu") is local_change
    else:
        assert site.transcripts[83] == b"by hand"
        assert (site.episodes[141]["seo_title"] == "Neu") is local_change
    with pytest.raises(typer.BadParameter, match="Nothing was sent"):  # Keeping is not adopting.
        _run(workspace)

    _run(workspace, overwrite=[part])
    assert site.episodes[141]["title"] == "Was ist neu in Python 3.15?"
    assert "Von Hand" not in site.audios[83]["fields"]["chaptermarks"]
    assert site.audios[83]["mode"] == "enabled"
    assert site.transcripts[83] == (workspace / "final.vtt").read_bytes()
    site.requests.clear()
    _run(workspace)
    assert site.writes() == []


def test_draft_without_remembered_revision_counts_as_edited(workspace: Path, old_site: FakeCast) -> None:
    _run(workspace)
    _forget(workspace, "episode_revision", "episode_sent")
    _write_selected(workspace, "title_seo.txt", "Neu\n")
    old_site.requests.clear()

    with pytest.raises(typer.BadParameter, match="text: episode 141, differs from the workspace in seo_title"):
        _run(workspace)
    assert not old_site.calls("PATCH", EPISODE)
    _run(workspace, overwrite=[TEXT])
    assert old_site.episodes[141]["seo_title"] == "Neu"


@pytest.mark.parametrize("memory", ["draft.json", "revision"])
def test_unedited_draft_without_memory_is_adopted(workspace: Path, site: ModernCast, memory: str) -> None:
    _run(workspace)
    if memory == "revision":
        _forget(workspace, "episode_revision", "episode_sent", "audio_revision", "audio_sent", "transcript_revision")
    else:
        (workspace / "cms/draft.json").unlink()
    site.requests.clear()
    _run(workspace)
    # The site answers the repeated transcript with "changed: false".
    assert set(site.writes()) <= {("PUT", TRANSCRIPT)}
    assert _state(workspace)["episode_revision"] == site.episodes[141]["latest_revision_id"]


@pytest.mark.parametrize(
    ("lost", "first_run"),
    [
        (("POST", "/api/editor/episodes/"), True),
        (("PATCH", EPISODE), True),
        (("PATCH", EPISODE), False),
        (("PATCH", AUDIO), False),
        (("PUT", TRANSCRIPT), True),
        (("PUT", TRANSCRIPT), False),
    ],
)
def test_lost_answer_neither_duplicates_nor_blocks(
    workspace: Path, site: ModernCast, lost: tuple[str, str], first_run: bool
) -> None:
    if not first_run:
        _run(workspace)
        _chapters(workspace, "Neu")
        _write_selected(workspace, "title_seo.txt", "Neu\n")
        (workspace / "final.vtt").write_text(VTT.replace("Hallo", "Moin"), encoding="utf-8")
    site.lose_answer_to = lost
    with pytest.raises(typer.BadParameter, match="transport error"):
        _run(workspace)
    revision = site.episodes[141]["latest_revision_id"] if site.episodes else None

    _run(workspace)

    assert (len(site.audios), len(site.episodes)) == (1, 1)
    assert site.transcripts[83] == (workspace / "final.vtt").read_bytes()
    assert ("POST", TRANSCRIPT) not in site.writes()
    if lost == ("PUT", TRANSCRIPT):
        assert site.episodes[141]["latest_revision_id"] == revision
    site.requests.clear()
    _run(workspace)
    assert site.writes() == []


def test_lost_answer_to_a_format_asks_for_a_new_upload(workspace: Path, site: ModernCast) -> None:
    site.lose_answer_to = ("PATCH", AUDIO)  # Only the answer says which files the Audio has now.
    with pytest.raises(typer.BadParameter, match="transport error"):
        _run(workspace)
    with pytest.raises(typer.BadParameter, match="an earlier run added a format"):
        _run(workspace)
    _run(workspace, new_audio=True)
    assert site.transcripts == {84: VTT.encode()}
    site.requests.clear()
    _run(workspace)
    assert site.writes() == []


@pytest.mark.parametrize("change", ["file", "format"])
def test_replaced_recording_gets_neither_chapters_nor_transcript(
    workspace: Path, site: ModernCast, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    _run(workspace)
    if change == "file":
        site.replace_file(83)
    else:
        site.audios[83]["added"] = [(b"oga", b"by-hand.ogg")]
    state, chapters = _state(workspace), site.audios[83]["fields"]["chaptermarks"]
    _chapters(workspace, "Neu")
    _write_selected(workspace, "title_seo.txt", "Neu\n")
    (workspace / "final.vtt").write_text(VTT.replace("Hallo", "Moin"), encoding="utf-8")
    site.requests.clear()

    for overwrite in ([], [AUDIO_PART, TRANSCRIPT_PART]):  # Overwriting edits is no statement about the recording.
        with pytest.raises(typer.BadParameter, match=r"(?s)Nothing was sent.*Audio 83 no longer has.*--new-audio"):
            _run(workspace, overwrite=overwrite)
    assert site.writes() == []
    assert _state(workspace) == state

    capsys.readouterr()
    _run(workspace, keep=[AUDIO_PART])
    assert site.writes() == [("PATCH", EPISODE)]
    assert site.audios[83]["fields"]["chaptermarks"] == chapters
    assert "final.vtt was not sent: Audio 83 no longer has just the files" in capsys.readouterr().out
    assert _state(workspace)["audio_files_revision"] == state["audio_files_revision"]

    _run(workspace, new_audio=True)
    assert site.transcripts == {83: VTT.encode(), 84: (workspace / "final.vtt").read_bytes()}
    assert _state(workspace)["audio_files_revision"] == site.files_of(84)


def test_other_audio_in_the_draft_gets_neither_chapters_nor_formats(
    workspace: Path, site: ModernCast, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(workspace)
    site.audios[99] = {
        "file": (b"mp3", b"interview.mp3"),
        "fields": {"chaptermarks": "00:00:00 Cut"},
        "mode": "enabled",
    }
    site.edit(podcast_audio={"id": 99})
    other = json.dumps(site._audio_json(99))
    for overwrite in ([], [TEXT, AUDIO_PART, TRANSCRIPT_PART]):
        with pytest.raises(typer.BadParameter, match=r"the draft uses Audio 99, not Audio 83 of this workspace"):
            _run(workspace, overwrite=overwrite)
    _run(workspace, keep=[AUDIO_PART], overwrite=[TEXT])  # The text plays the Audio.
    assert "was not sent: the draft uses Audio 99" in capsys.readouterr().out

    # The workspace knows Audio 99 now, but not its recording: chapters need a decision, formats a new upload.
    with pytest.raises(typer.BadParameter, match=r"(?s)of Audio 99.*Nothing shows which recording this Audio has"):
        _run(workspace)
    assert json.dumps(site._audio_json(99)) == other
    site.options_allow["/api/editor/media/audios/99/"] = "GET, PATCH, OPTIONS"
    _run(workspace, overwrite=[AUDIO_PART])
    assert "No further formats were added to Audio 99" in capsys.readouterr().out
    assert "added" not in site.audios[99]
    assert 99 not in site.transcripts
    _chapters(workspace, "Neu")
    with pytest.raises(typer.BadParameter, match="Nothing shows which recording"):
        _run(workspace)
    _run(workspace, new_audio=True)
    assert site.transcripts == dict.fromkeys((83, 84), VTT.encode())


def test_older_production_is_named_for_an_audio_of_unknown_files(
    workspace: Path, site: ModernCast, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_episode_yaml(workspace, cms=None)
    outputs = sorted((workspace / "auphonic/outputs").glob("pp_73.*"))
    receipt = {path.relative_to(workspace).as_posix(): path.stat().st_size for path in outputs}
    _production_history(workspace, _finished_record(workspace, receipt))
    _run(workspace)
    _forget(workspace, "audio_files_revision")
    _production_history(
        workspace, {**_finished_record(workspace, receipt), "outputs_downloaded_at": "2026-12-11T12:00:00Z"}
    )
    capsys.readouterr()
    _run(workspace)  # The Audio has all formats, but still plays the older MP3.
    assert "was not uploaded from the current Auphonic download" in capsys.readouterr().out


def test_audio_that_the_site_does_not_list_gets_no_transcript_without_its_files(
    workspace: Path, site: ModernCast, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(workspace)
    _forget(workspace, "audio_files_revision")
    site.hidden_audios.add(83)
    (workspace / "final.vtt").write_text(VTT.replace("Hallo", "Moin"), encoding="utf-8")
    capsys.readouterr()
    _run(workspace)
    out = capsys.readouterr().out
    assert "the site did not report which files Audio 83 got" in out
    assert "Preview: " in out
    assert site.transcripts == {83: VTT.encode()}


@pytest.mark.parametrize("before", [("PATCH", AUDIO), ("PUT", TRANSCRIPT)])
def test_recording_replaced_during_the_run_gets_nothing(
    workspace: Path, site: ModernCast, monkeypatch: pytest.MonkeyPatch, before: tuple[str, str]
) -> None:
    _run(workspace)
    _chapters(workspace, "Neu")
    (workspace / "final.vtt").write_text(VTT.replace("Hallo", "Moin"), encoding="utf-8")
    remote, handle = dict(site.transcripts), site.handle

    def replace_first(request: httpx.Request) -> httpx.Response:
        if (request.method, request.url.path) == before:
            site.replace_file(83)
        return handle(request)

    monkeypatch.setattr(site, "handle", replace_first)
    with pytest.raises(typer.BadParameter, match="its sound file was changed during this run"):
        _run(workspace)
    assert site.transcripts == remote
    monkeypatch.setattr(site, "handle", handle)
    with pytest.raises(typer.BadParameter, match="Audio 83 no longer has just the files"):
        _run(workspace)


def test_transcript_needs_the_files_known_from_the_upload(
    workspace: Path, site: ModernCast, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(workspace)
    _forget(workspace, "audio_files_revision")  # Uploaded before the site reported it, maybe replaced since.
    _chapters(workspace, "Neu")
    (workspace / "final.vtt").write_text(VTT.replace("Hallo", "Moin"), encoding="utf-8")
    capsys.readouterr()
    with pytest.raises(typer.BadParameter, match="Nothing shows which recording this Audio has"):
        _run(workspace)
    _run(workspace, overwrite=[AUDIO_PART])
    assert site.transcripts == {83: VTT.encode()}
    assert "nothing shows that Audio 83 was uploaded from pp_73.mp3" in capsys.readouterr().out
    assert _state(workspace)["audio_files_revision"] is None


def test_edit_after_a_lost_answer_is_kept(workspace: Path, site: ModernCast) -> None:
    _run(workspace)
    _write_selected(workspace, "title_seo.txt", "Neu\n")
    site.lose_answer_to = ("PATCH", EPISODE)
    with pytest.raises(typer.BadParameter, match="transport error"):
        _run(workspace)
    _edit_text(site)
    with pytest.raises(typer.BadParameter, match="an earlier run ended before the answer"):
        _run(workspace)
    assert site.episodes[141]["title"] == "Von Hand"


def test_lost_upload_answer_names_the_possible_unused_audio(workspace: Path, site: ModernCast) -> None:
    upload = site._upload

    def lose(request: httpx.Request) -> httpx.Response:
        response = upload(request)
        if response.status_code == 201:
            raise httpx.ReadTimeout("lost", request=request)
        return response

    site._upload = lose  # type: ignore[method-assign]
    with pytest.raises(typer.BadParameter, match=r"(?s)transport error.*unused Audio can remain"):
        _run(workspace)


def test_slug_changed_on_the_site_stays_the_same_episode(workspace: Path, site: ModernCast) -> None:
    _run(workspace)
    site.edit(slug="von-hand")
    with pytest.raises(typer.BadParameter, match="differs from the workspace in slug"):
        _run(workspace)
    _chapters(workspace, "Neu")
    _run(workspace, keep=[TEXT])
    assert list(site.episodes) == [141]
    assert site.episodes[141]["slug"] == "von-hand"
    assert "Neu" in site.audios[83]["fields"]["chaptermarks"]


def test_deleted_episode_is_reported_and_not_created_again(workspace: Path, site: ModernCast) -> None:
    _run(workspace)
    site.episodes.clear()
    site.requests.clear()
    with pytest.raises(typer.BadParameter, match="Episode 141.*no longer exists on the site. Nothing new was created"):
        _run(workspace, overwrite=[TEXT])
    assert site.writes() == []


@pytest.mark.parametrize("changes", [{"live": True, "status": "live"}, {"status": "scheduled"}])
def test_public_or_scheduled_episode_is_refused(workspace: Path, site: ModernCast, changes: dict[str, Any]) -> None:
    _run(workspace)
    site.episodes[141].update(changes)
    _chapters(workspace, "Neu")
    site.requests.clear()
    with pytest.raises(typer.BadParameter, match="already published|scheduled for publication"):
        _run(workspace, overwrite=list(CmsPart))
    assert site.writes() == []


def test_refusal_of_the_site_for_a_public_audio_is_shown(workspace: Path, site: ModernCast) -> None:
    _run(workspace)
    site.episodes[7] = {**site.episodes[141], "id": 7, "slug": "other", "live": True}
    _chapters(workspace, "Neu")
    with pytest.raises(typer.BadParameter, match="media/audios/83/ failed with HTTP 409: published_post"):
        _run(workspace)
    assert "Neu" not in site.audios[83]["fields"]["chaptermarks"]


def test_running_generation_is_reported_and_sent_later(
    workspace: Path, site: ModernCast, capsys: pytest.CaptureFixture[str]
) -> None:
    site.generation_active = True
    _run(workspace)
    assert "1. Re-run `podcast cms-draft` later: the site is generating" in capsys.readouterr().out
    assert len(site.calls("PUT", TRANSCRIPT)) == 1
    assert _state(workspace)["transcript_revision"] is None

    site.generation_active = False
    site.transcripts[83] = b"generated"
    with pytest.raises(typer.BadParameter, match="  transcript: "):
        _run(workspace)
    assert site.transcripts[83] == b"generated"
    _run(workspace, overwrite=[TRANSCRIPT_PART])
    assert site.transcripts[83] == VTT.encode()


def test_generation_does_not_replace_an_unknown_transcript(
    workspace: Path, site: ModernCast, capsys: pytest.CaptureFixture[str]
) -> None:
    _set_episode_yaml(workspace, cms=None)
    _run(workspace)
    assert len(site.calls("POST", TRANSCRIPT)) == 1
    site.transcripts[83] = b"generated and corrected"
    with pytest.raises(typer.BadParameter, match="  transcript: "):
        _run(workspace, transcript=True)
    assert len(site.calls("POST", TRANSCRIPT)) == 1
    _run(workspace, transcript=True, overwrite=[TRANSCRIPT_PART])
    assert len(site.calls("POST", TRANSCRIPT)) == 2


def test_older_site_keeps_working_and_protects_the_text(
    workspace: Path, old_site: FakeCast, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(workspace)
    out = capsys.readouterr().out
    assert "takes no finished transcripts, so final.vtt was not sent" in out
    assert "Transcript generation enqueued" in out
    assert not old_site.calls("PUT", TRANSCRIPT)
    assert "To use it, upload it by hand for Audio 83" in out
    old_site.requests.clear()
    _run(workspace)
    assert not [r for r in old_site.requests if r.method in {"POST", "PATCH", "PUT"}]

    capsys.readouterr()
    _chapters(workspace, "Neu")
    _run(workspace)
    out = capsys.readouterr().out
    assert "enter the changed title, subtitle and chapter marks in https://cms.test/cms/audio/audio/edit/83/" in out
    assert "00:00:00 Neu" in out
    assert not old_site.calls("PATCH", AUDIO)

    old_site.episodes[141].update(title="Von Hand", latest_revision_id=999)
    with pytest.raises(typer.BadParameter, match="  text: "):
        _run(workspace)
    assert old_site.episodes[141]["title"] == "Von Hand"


def test_older_site_gets_no_advice_to_upload_a_transcript_of_other_audio(
    workspace: Path, old_site: FakeCast, audio_length: dict[str, float | None], capsys: pytest.CaptureFixture[str]
) -> None:
    audio_length["seconds"] = 50.0
    _run(workspace)
    out = capsys.readouterr().out
    assert "only if you know that it fits Audio 83: it ends at 00:01:02, but pp_73.mp3 is only 00:00:50 long" in out
    assert "To use it" not in out
    assert "Transcript generation enqueued" in out


def test_workspace_from_an_older_site_adopts_the_audio_after_the_update(workspace: Path, site: ModernCast) -> None:
    _run(workspace)
    _forget(workspace, "audio_revision")  # What a run against the older site leaves behind.
    _chapters(workspace, "Neu")
    _run(workspace)
    assert site.audios[83]["fields"]["chaptermarks"] == "00:00:00 Neu"


def test_contributor_removed_on_the_site_does_not_come_back(workspace: Path, site: ModernCast) -> None:
    _run(workspace)
    remaining = site.episodes[141]["contributors"][:1]
    site.edit(contributors=remaining)
    with pytest.raises(typer.BadParameter, match="differs from the workspace in contributors"):
        _run(workspace)
    assert site.episodes[141]["contributors"] == remaining


def test_new_audio_gets_its_own_transcript(
    workspace: Path, site: ModernCast, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(workspace)
    (workspace / "auphonic/outputs/pp_73.mp3").write_bytes(b"ID3 new cut")
    _run(workspace)
    out = capsys.readouterr().out
    assert "nothing shows that Audio 83 was uploaded from pp_73.mp3, and it was already sent for another" in out
    assert (
        "Name a transcript made from pp_73.mp3 in cms.transcript_file, then run `podcast cms-draft --new-audio`" in out
    )
    assert "by hand" not in out
    # The same transcript cannot belong to the new cut.
    for new_audio in (True, False):
        _run(workspace, new_audio=new_audio)
        assert 84 not in site.transcripts
        assert "Name a transcript made from pp_73.mp3" in capsys.readouterr().out
    (workspace / "final.vtt").write_text(VTT.replace("Hallo", "Moin"), encoding="utf-8")
    _run(workspace)
    assert b"Moin" in site.transcripts[84]
    assert site.transcripts[83] == VTT.encode()


def test_transcript_longer_than_the_audio_is_not_sent(
    workspace: Path,
    site: ModernCast,
    audio_length: dict[str, float | None],
    capsys: pytest.CaptureFixture[str],
) -> None:
    audio_length["seconds"] = 50.0
    _run(workspace)
    out = capsys.readouterr().out
    assert "it ends at 00:01:02, but pp_73.mp3 is only 00:00:50 long" in out
    assert "Name a transcript made from pp_73.mp3" in out
    assert site.transcripts == {}
    assert ("POST", TRANSCRIPT) not in site.writes()
    audio_length["seconds"] = None  # Without ffprobe the named file is trusted.
    _run(workspace)
    assert site.transcripts == {83: VTT.encode()}


def test_text_edited_on_the_site_prevents_keeping_it_with_new_audio(workspace: Path, site: ModernCast) -> None:
    with pytest.raises(typer.BadParameter, match="cannot be combined"):
        _run(workspace, new_audio=True, keep=[TEXT])
    with pytest.raises(typer.BadParameter, match="not both"):
        _run(workspace, overwrite=[TEXT], keep=[TEXT])
    assert not site.requests


def test_dry_run_names_the_transcript_and_the_cli_passes_the_parts(
    workspace: Path, site: ModernCast, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = ["cms-draft", "--workspace", str(workspace)]
    result = CliRunner().invoke(app, [*args, "--dry-run"])
    assert json.loads(result.output)["finished_transcript"]["file"] == str((workspace / "final.vtt").resolve())
    assert not site.requests
    assert not (workspace / "cms").exists()
    seen: dict[str, Any] = {}
    monkeypatch.setattr(entry, "run_cms_draft", lambda **kwargs: seen.update(kwargs))
    result = CliRunner().invoke(app, [*args, "--overwrite", "text", "--overwrite", "audio", "--keep", "transcript"])
    assert result.exit_code == 0, result.output
    assert (seen["overwrite"], seen["keep"]) == ([TEXT, AUDIO_PART], [TRANSCRIPT_PART])


def _download(workspace: Path, **files: str) -> None:
    outputs = workspace / "auphonic/outputs"
    receipt = {"auphonic/outputs/pp_73.mp3": 12}
    for name, text in files.items():
        path = outputs / name.replace("__", ".")
        path.write_text(text, encoding="utf-8")
        receipt[path.relative_to(workspace).as_posix()] = path.stat().st_size
    _production_history(workspace, _finished_record(workspace, receipt))


def test_auphonic_transcript_of_the_same_download_is_picked(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_episode_yaml(workspace, cms=None)
    _download(workspace, pp_73__vtt=VTT, pp_73__srt="1\n00:00:00,000 --> 00:00:01,000\nHi\n")
    transcript = _plan(tmp_path, monkeypatch, workspace).transcript
    assert (transcript.path.name, transcript.same_download) == ("pp_73.vtt", True)

    _download(workspace, pp_73__vtt=VTT.replace("<v Ada>", "").replace("<v Ben>", ""))
    plan = _plan(tmp_path, monkeypatch, workspace)
    assert plan.transcript is None
    assert "has no speaker names" in plan.transcript_note
    (workspace / "auphonic/outputs/pp_73.vtt").unlink()
    _download(workspace, a__vtt=VTT, b__vtt=VTT)
    assert "several transcripts (a.vtt, b.vtt)" in _plan(tmp_path, monkeypatch, workspace).transcript_note


def test_track_ids_of_auphonic_become_the_names_of_the_people(
    workspace: Path, site: ModernCast, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    text = VTT.replace("<v Ada>", "<v track_ada>").replace("<v Ben>", "<v track_ben_take_2>") + "\n<v track_x>"
    _download(workspace, pp_73__vtt=text)
    _set_episode_yaml(
        workspace,
        cms={"contributors": {"Ada": {"slug": "ada", "name": "Ada & Example"}}},
        tracks=[
            {"path": "a.wav", "track_id": "track_ada", "label": "Ada"},
            {"path": "a.wav", "track_id": "track_ben_take_2", "label": "Ben (take 2)"},
            {"path": "a.wav", "track_id": "track_x"},
        ],
    )
    transcript_json = site._transcript_json

    def with_mappings(episode_id: int, audio_id: int) -> dict[str, Any]:
        data = transcript_json(episode_id, audio_id)
        if data["transcript"]:
            data["transcript"]["speaker_mappings"] = [
                {"speaker_label": "Ada & Example", "contributor": {"id": 1, "slug": "ada"}, "display_name": "Ada"},
                {"speaker_label": "track_x", "contributor": None, "display_name": ""},
            ]
        return data

    monkeypatch.setattr(site, "_transcript_json", with_mappings)
    _run(workspace)
    sent = site.transcripts[83].decode()
    assert "<v Ada &amp; Example>" in sent
    assert "<v Ben>" in sent
    assert "track_ada" not in sent
    assert "1. Assign the speakers track_x to people" in capsys.readouterr().out
    _run(workspace)
    assert "1. Assign the speakers track_x to people" in capsys.readouterr().out

    # The names of a transcript that is being replaced are no longer a step.
    _set_episode_yaml(workspace, cms={"transcript_file": "none"})
    (workspace / "none").write_text(VTT.replace("00:01:02.500", "09:00:00.000"), encoding="utf-8")
    _run(workspace, transcript=True)
    out = capsys.readouterr().out
    assert "Transcript generation enqueued" in out
    assert "Assign the speakers" not in out


def test_speakers_known_after_the_run_are_no_step(
    workspace: Path, site: ModernCast, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    transcript_json = site._transcript_json

    def with_mappings(episode_id: int, audio_id: int) -> dict[str, Any]:
        data = transcript_json(episode_id, audio_id)
        known = bool(site.episodes[141].get("contributors"))
        if data["transcript"]:
            data["transcript"]["speaker_mappings"] = [
                {"speaker_label": "Ben", "contributor": {"id": 1} if known else None, "display_name": ""}
            ]
        return data

    monkeypatch.setattr(site, "_transcript_json", with_mappings)
    _run(workspace)
    site.episodes[141]["contributors"] = []
    capsys.readouterr()
    _run(workspace, keep=[TEXT])
    assert "Assign the speakers Ben" in capsys.readouterr().out
    _run(workspace, overwrite=[TEXT])
    assert site.episodes[141]["contributors"]
    assert "Assign the speakers" not in capsys.readouterr().out


def test_audio_of_unknown_origin_gets_no_transcript_until_it_is_uploaded_again(
    workspace: Path, site: ModernCast, capsys: pytest.CaptureFixture[str]
) -> None:
    transcript = workspace / "final.vtt"
    _set_episode_yaml(workspace, cms=None)
    _run(workspace)
    _forget(workspace, "audio_sha256")  # Uploaded before this was recorded.
    _set_episode_yaml(workspace, cms={"transcript_file": transcript.name})
    capsys.readouterr()
    _run(workspace)
    assert "Run `podcast cms-draft --new-audio` to upload pp_73.mp3 with its transcript" in capsys.readouterr().out
    assert site.transcripts == {}
    _run(workspace, new_audio=True)
    assert site.transcripts == {84: VTT.encode()}


def test_named_transcript_with_other_times_is_not_sent(
    workspace: Path, site: ModernCast, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _download(workspace)
    (workspace / "auphonic/outputs/old.vtt").write_text(VTT, encoding="utf-8")
    _set_episode_yaml(workspace, cms={"transcript_file": "auphonic/outputs/old.vtt"})
    assert "not part of the Auphonic download" in _plan(tmp_path, monkeypatch, workspace).transcript.mismatch
    _run(workspace)
    assert site.transcripts == {}

    (workspace / "state.json").unlink()
    keys = [
        hashlib.sha256((workspace / f"auphonic/outputs/pp_73.{suffix}").read_bytes()).hexdigest()[:16]
        for suffix in ("mp3", "m4a")
    ]
    for key in ("0" * 16, *keys):
        cache = workspace / "transcript/final/.podcast-transcript" / key
        cache.mkdir(parents=True)
        (cache / "mix.vtt").write_text(VTT, encoding="utf-8")
        name = (cache / "mix.vtt").relative_to(workspace).as_posix()
        _set_episode_yaml(workspace, cms={"transcript_file": name})
        mismatch = _plan(tmp_path, monkeypatch, workspace).transcript.mismatch
        assert mismatch is None if key in keys else "not made from pp_73.mp3" in mismatch


@pytest.mark.parametrize(
    ("content", "end", "speakers"),
    [
        (VTT, 62.5, True),
        ("1\n00:00:01,000 --> 01:00:02,250\nHi\n", 3602.25, False),
        ('{"transcripts": [{"start_ms": 0, "end_ms": 1500, "speaker": "Ada", "text": "Hi"}]}', 1.5, True),
        ('{"transcripts": [{"start": "00:00:01.000", "end": "00:01:00.000", "text": "Hi"}]}', 60.0, False),
        ('{"segments": [{"startTime": 1, "endTime": 2.5, "speaker": "Ada", "body": "Hi"}]}', 2.5, True),
    ],
)
def test_transcript_formats(tmp_path: Path, content: str, end: float, speakers: bool) -> None:
    path = tmp_path / "t"
    path.write_text(content, encoding="utf-8")
    transcript = cms_transcript.read_transcript(path)
    assert (transcript.end_seconds, transcript.has_speakers) == (end, speakers)


@pytest.mark.parametrize("content", ["Nur Text.", "{", '{"lines": []}', '{"segments": [{"text": "x"}]}', "{" * 9000])
def test_transcript_without_times_stops_before_the_site(workspace: Path, site: ModernCast, content: str) -> None:
    (workspace / "final.vtt").write_text(content, encoding="utf-8")
    with pytest.raises(typer.BadParameter, match="Cannot use cms.transcript_file"):
        _run(workspace)
    assert not site.requests


def test_audio_length_comes_from_ffprobe(tmp_path: Path) -> None:
    path = tmp_path / "broken.mp3"
    path.write_bytes(b"no audio")
    assert _real_audio_seconds(path) is None
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg is not installed")
    tone = tmp_path / "tone.wav"
    command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", str(tone)]
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL)
    assert _real_audio_seconds(tone) == pytest.approx(2.0, abs=0.1)


_real_audio_seconds = cms_transcript.audio_seconds


def test_comparison_ignores_only_what_the_site_rewrites() -> None:
    sent = {
        "overview": [{"type": "paragraph", "value": "<p>a <strong>b</strong> &amp; c</p>\n<p>d</p>"}],
        "tags": ["b", "a"],
    }
    stored = [
        {
            "type": "paragraph",
            "value": '<p data-block-key="k">a <b>b</b> &amp; c</p><p>d</p>',
            "existing_block_id": "x",
        }
    ]
    assert differing_fields({"overview": stored, "tags": ["a", "b"]}, sent) == []
    for old, new in (("a <b>", "a<b>"), ("d", "e"), ("<b>b</b>", "b")):
        changed = [{**stored[0], "value": stored[0]["value"].replace(old, new)}]
        assert differing_fields({"overview": changed, "tags": ["a"]}, sent) == ["overview", "tags"]
    marks = {"title": "T", "subtitle": "", "chaptermarks": "00:00:01.500000 A  B"}
    assert audio_fingerprint(marks) == audio_fingerprint({**marks, "chaptermarks": "0:00:01.5 A B\n"})
    assert audio_fingerprint(marks) != audio_fingerprint({**marks, "chaptermarks": "0:00:01.6 A B"})
