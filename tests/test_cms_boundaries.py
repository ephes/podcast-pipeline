"""Synthetic CMS preview, privacy, path and publication-boundary regressions."""

import asyncio
import gc
import json
import warnings
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import typer
import yaml

from podcast_pipeline.cms_api import CmsApiError, CmsRevisionConflictError, DjangoCastClient
from podcast_pipeline.entrypoints import cms_draft as entry
from tests.test_cms_draft import BASE, PODCAST_ID, TOKEN, FakeCast, _config, _run, _workspace, _write_selected


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeCast:
    server = FakeCast()
    monkeypatch.setattr(
        entry,
        "DjangoCastClient",
        lambda base_url, token: DjangoCastClient(base_url, token, transport=server.transport()),
    )
    return server


def test_dry_run_reports_options_without_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = _workspace(tmp_path)
    _config(tmp_path, monkeypatch)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("dry run attempted token lookup, client creation or locking")

    monkeypatch.setattr(entry, "load_cms_token", forbidden)
    monkeypatch.setattr(entry, "DjangoCastClient", forbidden)
    monkeypatch.setattr(entry, "_cms_lock", forbidden)
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    plans = []
    for new_audio, transcript in [(False, False), (True, False), (False, True)]:
        entry.run_cms_draft(workspace=workspace, dry_run=True, new_audio=new_audio, transcript=transcript)
        plans.append(json.loads(capsys.readouterr().out))
    assert plans[0] != plans[1] != plans[2] != plans[0]
    assert plans[1]["intent"]["audio"] == "force_upload"
    assert plans[0]["intent"]["audio"] == "reuse_or_upload"
    assert plans[2]["intent"]["transcript"] == "requested"
    assert "unresolved" in plans[0]["intent"]["remote_decisions"]
    assert before == {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


def test_dry_run_shows_bound_local_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = _workspace(tmp_path)
    _config(tmp_path, monkeypatch)
    path = workspace / "cms/draft.json"
    path.parent.mkdir()
    path.write_text(
        json.dumps(
            {
                "base_url": BASE,
                "parent_id": PODCAST_ID,
                "audio_id": 83,
                "audio_attached": False,
                "transcript_pending": True,
            }
        )
    )
    before = path.read_bytes()
    entry.run_cms_draft(workspace=workspace, dry_run=True)
    plan = json.loads(capsys.readouterr().out)
    assert plan["intent"]["local_audio_id"] == 83
    assert plan["intent"]["transcript"] == "pending"
    assert path.read_bytes() == before


@pytest.mark.parametrize("kind", ["redirect", "plain", "json", "conflict", "validation"])
def test_untrusted_errors_hide_private_payloads(kind: str) -> None:
    calls = []
    secret = "SIGNED_PRIVATE_SENTINEL"

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if kind == "redirect":
            return httpx.Response(
                302, headers={"Location": f"https://{secret}:password@other.test/api/?token={secret}#{secret}"}
            )
        if kind == "plain":
            return httpx.Response(500, text=secret)
        if kind == "conflict":
            return httpx.Response(409, json={"code": "revision_conflict", "current_revision_id": secret})
        if kind == "validation":
            return httpx.Response(
                400,
                json={
                    "code": "validation_error",
                    "errors": {"slug": [{"code": "invalid", "message": secret}], secret: secret},
                },
            )
        return httpx.Response(400, json={"code": secret, "detail": secret})

    client = DjangoCastClient(BASE, TOKEN, transport=httpx.MockTransport(handle))
    error_type = CmsRevisionConflictError if kind == "conflict" else CmsApiError
    with pytest.raises(error_type) as exc:
        client.create_episode({})
    assert secret not in str(exc.value)
    assert "POST" in str(exc.value) and "api/editor/episodes/" in str(exc.value)
    if kind != "redirect":
        assert "HTTP" in str(exc.value)
    if kind == "conflict":
        assert "draft changed" in str(exc.value)
    if kind == "validation":
        assert "slug: invalid" in str(exc.value)
    assert len(calls) == 1


def test_a_busy_upload_is_named_without_the_answer_of_the_site() -> None:
    secret = "SIGNED_PRIVATE_SENTINEL"
    answer = httpx.Response(429, json={"code": "rate_limited", "detail": secret})
    client = DjangoCastClient(BASE, TOKEN, transport=httpx.MockTransport(lambda request: answer))
    with pytest.raises(CmsApiError, match="HTTP 429: the site is still taking .* without --new-audio") as exc:
        client.create_episode({})
    assert secret not in str(exc.value)


@pytest.mark.parametrize("key", ["episode_id", "output_basename"])
@pytest.mark.parametrize("value", ["../outside", "/tmp/outside", "..\\outside"])
def test_implicit_basename_stays_inside_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeCast, key: str, value: str
) -> None:
    workspace = _workspace(tmp_path)
    _config(tmp_path, monkeypatch)
    path = workspace / "episode.yaml"
    data = yaml.safe_load(path.read_text())
    if key == "episode_id":
        data[key] = value
    else:
        data["auphonic"][key] = value
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(typer.BadParameter, match="file name without directories"):
        _run(workspace)
    assert not fake.requests


@pytest.mark.parametrize("suffix", ["mp3", "m4a"])
def test_implicit_symlink_escape_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeCast, suffix: str
) -> None:
    workspace = _workspace(tmp_path)
    _config(tmp_path, monkeypatch)
    outside = tmp_path / f"outside.{suffix}"
    outside.write_bytes(b"synthetic")
    link = workspace / f"auphonic/outputs/pp_73.{suffix}"
    link.unlink()
    link.symlink_to(outside)
    with pytest.raises(typer.BadParameter, match="outside.*outputs"):
        _run(workspace)
    assert not fake.requests


def test_explicit_audio_can_be_outside_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeCast
) -> None:
    workspace = _workspace(tmp_path)
    _config(tmp_path, monkeypatch)
    path = workspace / "episode.yaml"
    data = yaml.safe_load(path.read_text())
    outside = tmp_path / "explicit.mp3"
    outside.write_bytes(b"synthetic")
    data["cms"] = {"audio_file": str(outside)}
    data["auphonic"]["output_basename"] = "../unused"
    path.write_text(yaml.safe_dump(data))
    _run(workspace)
    assert len(fake.episodes) == 1


def test_implicit_mp3_fallback_ignores_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeCast, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = _workspace(tmp_path, extra_formats=False)
    _config(tmp_path, monkeypatch)
    outputs = workspace / "auphonic/outputs"
    fallback = outputs / "alternate.mp3"
    (outputs / "pp_73.mp3").rename(fallback)
    (outputs / "scratch.mp3").mkdir()

    entry.run_cms_draft(workspace=workspace, dry_run=True)
    assert json.loads(capsys.readouterr().out)["audio_upload"]["file"] == {"mp3": str(fallback)}

    fallback.unlink()
    with pytest.raises(typer.BadParameter, match="No MP3 found"):
        _run(workspace)
    assert not fake.requests


@pytest.mark.parametrize("change", ["description", "slug", "config", "invalid_slug", "heading_only", "invalid_config"])
@pytest.mark.parametrize("existing", [False, True])
def test_copy_or_config_change_during_audio_setup_stops_episode_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeCast, change: str, existing: bool
) -> None:
    workspace = _workspace(tmp_path)
    config_path = _config(tmp_path, monkeypatch)
    if existing:
        _run(workspace)
        fake.requests.clear()
    original = fake._upload
    changed = []

    def upload(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if response.status_code == 201:
            changed.append(True)
            if change in {"config", "invalid_config"}:
                data = yaml.safe_load(config_path.read_text())
                data["cms"]["detail_intro_html"] = "<p>New intro</p>" if change == "config" else None
                config_path.write_text(yaml.safe_dump(data))
            else:
                name = "slug.txt" if "slug" in change else "description.md"
                if change == "heading_only":
                    path = workspace / "copy/selected/description.md"
                    _write_selected(workspace, name, path.read_text().replace("Python 3.15 ist da!", "New heading"))
                else:
                    _write_selected(workspace, name, "Bad Slug!" if change == "invalid_slug" else "changed-selection")
        return response

    monkeypatch.setattr(fake, "_upload", upload)
    with pytest.raises(typer.BadParameter, match="inputs changed.*retry"):
        _run(workspace, new_audio=True)
    assert changed == [True]
    assert not [
        r for r in fake.requests if r.url.path.startswith("/api/editor/episodes/") and r.method in {"POST", "PATCH"}
    ]
    state = json.loads((workspace / "cms/draft.json").read_text())
    assert state["audio_id"] == (84 if existing else 83)
    assert state["audio_attached"] is False


def test_plan_loaded_under_cms_ownership(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeCast) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    workspace = _workspace(tmp_path)
    _config(tmp_path, monkeypatch)

    @contextmanager
    def ownership(*args: Any) -> Iterator[None]:
        _write_selected(workspace, "slug.txt", "selected-after-lock")
        yield

    monkeypatch.setattr(entry, "_cms_lock", ownership)
    _run(workspace)
    assert fake.episodes[141]["slug"] == "selected-after-lock"


def test_transport_error_omits_private_exception_text() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("SIGNED_PRIVATE_SENTINEL", request=request)

    client = DjangoCastClient(BASE, TOKEN, transport=httpx.MockTransport(fail))
    with pytest.raises(CmsApiError, match="transport error") as exc:
        client.list_parents()
    assert "SIGNED_PRIVATE_SENTINEL" not in str(exc.value)


def test_sync_cms_client_refuses_running_event_loop_without_coroutine_warning() -> None:
    def unexpected_request(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Unexpected {request.method} request")

    client = DjangoCastClient(BASE, TOKEN, transport=httpx.MockTransport(unexpected_request))

    async def embed() -> None:
        with pytest.raises(CmsApiError, match=r"running event loop.*asyncio\.to_thread"):
            client.list_parents()

    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always", RuntimeWarning)
        asyncio.run(embed())
        gc.collect()
    assert not [warning for warning in recorded if issubclass(warning.category, RuntimeWarning)]


@pytest.mark.parametrize("endpoint", ["upload", "create"])
def test_malformed_remote_success_stops_followup_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeCast, endpoint: str
) -> None:
    workspace = _workspace(tmp_path)
    _config(tmp_path, monkeypatch)
    original = fake._upload if endpoint == "upload" else fake._create

    def malformed(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if response.status_code == 201:
            return httpx.Response(201, json={"id": True, "private": "SIGNED_PRIVATE_SENTINEL"})
        return response

    monkeypatch.setattr(fake, "_upload" if endpoint == "upload" else "_create", malformed)
    with pytest.raises(typer.BadParameter, match="invalid id") as exc:
        _run(workspace)
    assert "SIGNED_PRIVATE_SENTINEL" not in str(exc.value)
    assert len(fake.audios) == 1
    assert len(fake.episodes) == (0 if endpoint == "upload" else 1)
    assert not [r for r in fake.requests if r.method == "PATCH"]


@pytest.mark.parametrize(
    ("success_body", "endpoint"),
    [
        (b'{"id":83,"id":84}', "upload"),
        (b'{"id":141,"latest_revision_id":8,"latest_revision_id":9}', "create"),
        (b'{"id":83,"extra":{"sentinel":0,"sentinel":1}}', "upload"),
        (b'{"id":83,"extra":NaN}', "upload"),
        (b'{"id":83,"extra":1e999}', "upload"),
    ],
)
def test_ambiguous_mutation_receipt_stops_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeCast, success_body: bytes, endpoint: str
) -> None:
    workspace = _workspace(tmp_path)
    _config(tmp_path, monkeypatch)
    original = fake._upload if endpoint == "upload" else fake._create

    def malformed(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if response.status_code == 201:
            return httpx.Response(201, content=success_body)
        return response

    monkeypatch.setattr(fake, "_upload" if endpoint == "upload" else "_create", malformed)
    with pytest.raises(typer.BadParameter, match=r"returned invalid JSON \(HTTP 201\).*check Wagtail") as exc:
        _run(workspace)
    assert "sentinel" not in str(exc.value)
    expected_path = "/api/editor/media/audios/" if endpoint == "upload" else "/api/editor/episodes/"
    assert fake.requests[-1].method == "POST"
    assert fake.requests[-1].url.path == expected_path


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/editor/episodes/141/"),
        ("PATCH", "/api/editor/episodes/141/"),
        ("POST", "/api/editor/episodes/141/publish/"),
    ],
)
def test_wrong_episode_identity_stops_workflow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeCast,
    capsys: pytest.CaptureFixture[str],
    method: str,
    path: str,
) -> None:
    workspace = _workspace(tmp_path, extra_formats=False)
    _config(tmp_path, monkeypatch)
    _run(workspace)
    state_path = workspace / "cms/draft.json"
    checkpoint = state_path.read_bytes()
    fake.episodes[142] = {**fake.episodes[141], "id": 142}
    _write_selected(workspace, "title_seo.txt", "Changed\n")
    fake.requests.clear()
    capsys.readouterr()
    original = fake.handle

    def handle(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if request.method == method and request.url.path == path and response.status_code == 200:
            return httpx.Response(200, json={**response.json(), "id": 142})
        return response

    monkeypatch.setattr(fake, "handle", handle)
    with pytest.raises(typer.BadParameter, match=rf"{method} {path[1:]} returned a mismatched episode id") as exc:
        if method == "POST":
            entry.run_cms_publish(workspace=workspace, yes=True)
        else:
            _run(workspace)

    assert state_path.read_bytes() == checkpoint
    assert fake.requests[-1].method == method
    assert fake.requests[-1].url.path == path
    writes = [(request.method, request.url.path) for request in fake.requests if request.method in {"POST", "PATCH"}]
    assert writes == ([] if method == "GET" else [(method, path)])
    if method != "GET":
        assert "check Wagtail for the remote outcome before retrying" in str(exc.value)
    output = capsys.readouterr().out
    assert "Updated draft episode" not in output
    assert "Published episode" not in output


@pytest.mark.parametrize(
    ("errors", "upload_mode"),
    [
        pytest.param(
            {"non_field_errors": [{"code": "required", "message": "Submit one audio file."}]},
            "enabled",
            id="missing-file",
        ),
        pytest.param(
            {"transcript_diarization_mode": [{"code": "invalid_choice", "message": "Choose a mode."}]},
            "inherit",
            id="rejected-mode",
        ),
        pytest.param({"collection": [{"code": "invalid", "message": "PRIVATE_SENTINEL"}]}, None, id="collection"),
        pytest.param({}, None, id="empty"),
        pytest.param(
            {"non_field_errors": [{"code": "required", "message": "PRIVATE_SENTINEL"}]},
            None,
            id="other-required-error",
        ),
        pytest.param(
            {
                "non_field_errors": [{"code": "required", "message": "Submit one audio file."}],
                "collection": [{"code": "invalid"}],
            },
            None,
            id="mixed-errors",
        ),
        pytest.param({"transcript_diarization_mode": []}, None, id="empty-mode-error"),
    ],
)
def test_diarization_probe_requires_positive_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeCast,
    errors: dict[str, Any],
    upload_mode: str | None,
) -> None:
    workspace = _workspace(tmp_path, extra_formats=False)
    _config(tmp_path, monkeypatch)
    fake.accept_enabled_diarization = True
    original = fake._upload

    def upload(request: httpx.Request) -> httpx.Response:
        if request.headers["Content-Type"] == "application/x-www-form-urlencoded":
            assert parse_qs(request.read().decode()) == {
                "transcript_diarization_mode": ["enabled"],
                "collection": ["1"],
            }
            return httpx.Response(400, json={"code": "validation_error", "errors": errors})
        return original(request)

    monkeypatch.setattr(fake, "_upload", upload)
    if upload_mode is None:
        with pytest.raises(typer.BadParameter, match="HTTP 400.*upload diarization support is indeterminate") as exc:
            _run(workspace)
        assert "PRIVATE_SENTINEL" not in str(exc.value)
        assert len(fake.calls("POST", "/api/editor/media/audios/")) == 1
        assert not fake.audios and not fake.episodes
        assert not (workspace / "cms/draft.json").exists()
    else:
        _run(workspace)
        assert len(fake.calls("POST", "/api/editor/media/audios/")) == 2
        assert fake.audios[83]["mode"] == upload_mode


def test_audio_lookup_reports_absence_after_valid_terminal_page() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"results": [], "next": None}))
    with DjangoCastClient(BASE, TOKEN, transport=transport) as client:
        assert client.find_audio(83, max_pages=1) is None


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ([], "invalid page"),
        ({"results": {}, "next": None}, "invalid page"),
        ({"results": []}, "invalid page"),
        ({"results": [], "next": False}, "invalid page"),
        ({"results": [{"id": "83"}], "next": None}, "invalid audio ID"),
        ({"results": [{"id": 84}], "next": "https://elsewhere.test/?page=2"}, "page limit"),
        ({"results": [], "next": "https://elsewhere.test/?page=2"}, "page limit"),
    ],
)
def test_audio_lookup_reports_incomplete_inventory(body: Any, reason: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "cms.test"
        assert request.url.params["page"] == "1"
        return httpx.Response(200, json=body)

    with DjangoCastClient(BASE, TOKEN, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(CmsApiError, match=f"incomplete audio inventory.*{reason}"):
            client.find_audio(83, max_pages=1)


@pytest.mark.parametrize("status", [200, 502, 400])
@pytest.mark.parametrize(
    "kind",
    ["malformed", "nested", "duplicate"],
)
def test_unreadable_cms_json_has_safe_diagnostic(status: int, kind: str) -> None:
    secret = b"SIGNED_PRIVATE_SENTINEL"
    bodies = {
        "malformed": b'{"detail": "' + secret,
        "nested": b'{"detail":' + b"[" * 2000 + b'"' + secret + b'"' + b"]" * 2000 + b"}",
        "duplicate": b'{"code":"required","code":"revision_conflict","detail":"' + secret + b'"}',
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(status, content=bodies[kind]))
    with DjangoCastClient(BASE, TOKEN, transport=transport) as client:
        with pytest.raises(CmsApiError) as exc:
            if status == 400:
                client.supports_upload_diarization_mode("enabled", collection=None)
            else:
                client.list_parents()
    assert not isinstance(exc.value, CmsRevisionConflictError)
    if status == 200:
        assert str(exc.value) == "GET api/editor/parents/ returned invalid JSON (HTTP 200)"
    elif status == 502:
        assert str(exc.value) == "GET api/editor/parents/ failed with HTTP 502"
    else:
        assert str(exc.value) == "POST api/editor/media/audios/ failed with HTTP 400"
