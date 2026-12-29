"""Request guards and single-flight behaviour of the local dashboard / pick UI.

The Auphonic API is never called: ``run_produce`` tests patch ``AuphonicClient``.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import threading
import time
from collections.abc import Generator
from functools import partial
from http.server import HTTPServer
from pathlib import Path
from typing import Any

import pytest
import typer
from starlette.testclient import TestClient

from podcast_pipeline.auphonic_api import AuphonicApiError, OutputDigest
from podcast_pipeline.dashboard_context import DashboardContext
from podcast_pipeline.domain.models import Asset, AssetKind, Candidate, EpisodeWorkspace, TextFormat
from podcast_pipeline.entrypoints import dashboard_jobs, dashboard_web, pick_web, produce
from podcast_pipeline.entrypoints.pick_web import _PickWebHandler, _ServerContext
from podcast_pipeline.local_web_guard import check_request
from podcast_pipeline.transcript_chunker import ChunkerConfig, write_transcript_chunks
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore
from tests.session_support import HANG_GUARD_SECONDS, SESSION_HEADERS, SESSION_TOKEN

_PORT = 8765
_BASE = f"http://127.0.0.1:{_PORT}"
_JSON = {"Content-Type": "application/json"}


def _workspace(tmp_path: Path) -> Path:
    EpisodeWorkspaceStore(tmp_path).write_episode_yaml({"episode_id": "ep1"})
    return tmp_path


@pytest.fixture()
def ctx(tmp_path: Path) -> DashboardContext:
    return DashboardContext(workspace=_workspace(tmp_path))


@pytest.fixture()
def client(ctx: DashboardContext) -> TestClient:
    return TestClient(
        dashboard_web.create_dashboard_app(ctx=ctx, port=_PORT, session_token=SESSION_TOKEN),
        base_url=_BASE,
        headers=SESSION_HEADERS,
    )


@pytest.fixture()
def no_job_threads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Record background job starts instead of running them (jobs stay "running")."""
    started: list[tuple[Any, ...]] = []
    monkeypatch.setattr(dashboard_web, "_start_daemon_thread", lambda target, *args: started.append((target, *args)))
    return started


def test_candidate_delete_reports_incomplete_retirement(
    client: TestClient, ctx: DashboardContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    candidate = Candidate(asset_id="description", content="Synthetic copy")
    ctx.store.write_candidate(candidate)
    companion = ctx.store.layout.candidate_text_path(candidate.asset_id, candidate.candidate_id, TextFormat.markdown)
    unlink = Path.unlink

    def fail_companion_unlink(path: Path, missing_ok: bool = False) -> None:
        if path == companion:
            raise OSError("synthetic unlink failure")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_companion_unlink)
    response = client.delete(f"/api/assets/description/candidates/{candidate.candidate_id}", headers=_JSON)

    assert response.status_code == 500
    assert response.json() == {"error": f"Candidate retirement incomplete at {companion}: synthetic unlink failure"}
    assert ctx.store.read_candidate(candidate.asset_id, candidate.candidate_id) == candidate


# --- check_request -----------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "expected_port", "ok"),
    [
        ("127.0.0.1:8765", 8765, True),
        ("localhost:8765", 8765, True),
        ("[::1]:8765", 8765, True),
        ("127.0.0.1:8765", None, True),
        ("127.0.0.1:9999", 8765, False),
        ("127.0.0.1", 8765, False),
        ("evil.example:8765", 8765, False),
        ("127.0.0.1.evil.example:8765", 8765, False),
        ("127.0.0.1:87x65", 8765, False),
        ("", 8765, False),
        (None, 8765, False),
    ],
)
def test_check_request_host(host: str | None, expected_port: int | None, ok: bool) -> None:
    rejection = check_request(
        method="GET",
        host=host,
        origin=None,
        sec_fetch_site=None,
        content_type=None,
        expected_port=expected_port,
    )
    assert (rejection is None) is ok
    if rejection is not None:
        assert rejection.status == 403


def test_check_request_get_ignores_origin_and_content_type() -> None:
    assert (
        check_request(
            method="GET",
            host="127.0.0.1:1",
            origin="http://evil.example",
            sec_fetch_site="cross-site",
            content_type="text/plain",
            expected_port=1,
        )
        is None
    )


# --- dashboard middleware ----------------------------------------------------


def test_foreign_origin_post_is_rejected(client: TestClient, ctx: DashboardContext, no_job_threads: list[Any]) -> None:
    resp = client.post("/api/produce", json={}, headers={"Origin": "http://evil.example"})
    assert resp.status_code == 403
    assert not ctx.jobs
    assert not no_job_threads


def test_null_origin_post_is_rejected(client: TestClient, ctx: DashboardContext) -> None:
    resp = client.post("/api/produce", json={}, headers={"Origin": "null"})
    assert resp.status_code == 403
    assert not ctx.jobs


def test_other_local_port_origin_is_rejected(client: TestClient, ctx: DashboardContext) -> None:
    resp = client.post("/api/produce", json={}, headers={"Origin": "http://127.0.0.1:3000"})
    assert resp.status_code == 403
    assert not ctx.jobs


def test_cross_site_fetch_metadata_is_rejected(client: TestClient, ctx: DashboardContext) -> None:
    resp = client.post("/api/produce", json={}, headers={"Sec-Fetch-Site": "cross-site"})
    assert resp.status_code == 403
    assert not ctx.jobs


def test_foreign_host_is_rejected_for_reads_and_writes(ctx: DashboardContext) -> None:
    rebinding = TestClient(
        dashboard_web.create_dashboard_app(ctx=ctx, port=_PORT, session_token=SESSION_TOKEN),
        base_url=f"http://attacker.example:{_PORT}",
        headers=SESSION_HEADERS,
    )
    assert rebinding.get("/api/episode").status_code == 403
    assert rebinding.post("/api/produce", json={}).status_code == 403
    assert not ctx.jobs


def test_wrong_port_host_is_rejected(ctx: DashboardContext) -> None:
    other = TestClient(
        dashboard_web.create_dashboard_app(ctx=ctx, port=_PORT, session_token=SESSION_TOKEN),
        base_url="http://127.0.0.1:1",
        headers=SESSION_HEADERS,
    )
    assert other.get("/api/episode").status_code == 403


def test_text_plain_post_is_rejected(client: TestClient, ctx: DashboardContext) -> None:
    resp = client.post("/api/produce", content=b"{}", headers={"Content-Type": "text/plain"})
    assert resp.status_code == 415
    assert not ctx.jobs


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_put_and_delete_require_json(client: TestClient, method: str) -> None:
    resp = client.request(method, "/api/assets/description/notes", content=b'{"notes": "x"}')
    assert resp.status_code == 415


def test_refine_requires_same_origin_json(client: TestClient, ctx: DashboardContext) -> None:
    path = "/api/assets/description/refine"
    body = {"instruction": "x", "text": "y"}
    assert client.post(path, content=b"{}", headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.post(path, json=body, headers={"Origin": "http://evil.example"}).status_code == 403
    assert not ctx.jobs


def test_custom_selection_put_requires_same_origin_json(client: TestClient, ctx: DashboardContext) -> None:
    path = "/api/assets/description/selection"
    assert client.put(path, content=b'{"text": "x"}', headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.put(path, json={"text": "x"}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.put(path, json={"text": "x"}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert not ctx.layout.copy_selected_dir.exists() or not any(ctx.layout.copy_selected_dir.iterdir())


def test_same_origin_post_is_accepted(client: TestClient, ctx: DashboardContext, no_job_threads: list[Any]) -> None:
    resp = client.post(
        "/api/produce",
        json={},
        headers={"Origin": _BASE, "Sec-Fetch-Site": "same-origin"},
    )
    assert resp.status_code == 200
    assert len(ctx.jobs) == 1
    assert len(no_job_threads) == 1


def test_get_dashboard_html_is_allowed(client: TestClient) -> None:
    assert client.get("/").status_code == 200


# --- single flight -----------------------------------------------------------


def test_second_produce_while_running_returns_409(
    client: TestClient, ctx: DashboardContext, no_job_threads: list[Any]
) -> None:
    first = client.post("/api/produce", json={})
    assert first.status_code == 200
    second = client.post("/api/produce", json={})
    assert second.status_code == 409
    assert second.json()["job_id"] == first.json()["job_id"]
    assert len(ctx.jobs) == 1
    assert len(no_job_threads) == 1


def test_produce_can_restart_after_job_finishes(
    client: TestClient, ctx: DashboardContext, no_job_threads: list[Any]
) -> None:
    first = client.post("/api/produce", json={})
    with ctx.lock:
        ctx.jobs[first.json()["job_id"]].status = "failed"
    assert client.post("/api/produce", json={}).status_code == 200
    assert len(no_job_threads) == 2


def test_second_transcribe_while_running_returns_409(client: TestClient, no_job_threads: list[Any]) -> None:
    assert client.post("/api/transcribe", json={}).status_code == 200
    assert client.post("/api/transcribe", json={}).status_code == 409


def test_regenerate_single_flight_is_per_asset(client: TestClient, no_job_threads: list[Any]) -> None:
    assert client.post("/api/assets/description/regenerate", json={}).status_code == 200
    assert client.post("/api/assets/description/regenerate", json={}).status_code == 409
    assert client.post("/api/assets/shownotes/regenerate", json={}).status_code == 200


def test_concurrent_produce_posts_start_one_job(ctx: DashboardContext, no_job_threads: list[Any]) -> None:
    app = dashboard_web.create_dashboard_app(ctx=ctx, port=_PORT, session_token=SESSION_TOKEN)
    statuses: list[int] = []
    barrier = threading.Barrier(8)

    def post() -> None:
        with TestClient(app, base_url=_BASE, headers=SESSION_HEADERS) as c:
            barrier.wait()
            statuses.append(c.post("/api/produce", json={}).status_code)

    threads = [threading.Thread(target=post) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(statuses) == [200] + [409] * 7
    assert len(no_job_threads) == 1


# --- count clamping ----------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [(1000, dashboard_web.MAX_CANDIDATES), (5, 5), (0, 3), (-1, 3), ("9", 3), (True, 3), (None, 3)],
)
def test_regenerate_candidates_is_clamped(
    client: TestClient, no_job_threads: list[Any], value: object, expected: int
) -> None:
    assert client.post("/api/assets/description/regenerate", json={"candidates": value}).status_code == 200
    _target, _ctx, _job, asset_id, count = no_job_threads[0]
    assert asset_id == "description"
    assert count == expected


@pytest.mark.parametrize("path", ["/api/draft", "/api/draft/candidates"])
def test_draft_candidates_is_clamped(client: TestClient, no_job_threads: list[Any], path: str) -> None:
    assert client.post(path, json={"candidates": 1000}).status_code == 200
    assert no_job_threads[0][3] == dashboard_web.MAX_CANDIDATES


def test_review_iterations_is_clamped(client: TestClient, no_job_threads: list[Any]) -> None:
    resp = client.post("/api/review", json={"asset_id": "description", "max_iterations": 1000})
    assert resp.status_code == 200
    assert no_job_threads[0][4] == dashboard_web.MAX_REVIEW_ITERATIONS


# --- run_produce: per-workspace lock and resume (Auphonic mocked) -------------


class _FakeProduction:
    def __init__(self, uuid: str) -> None:
        self.uuid = uuid
        self.status: object = 3
        self.status_string: str | None = "Done"
        self.is_multitrack: bool | None = None
        self.output_files = [{"download_url": "https://example.invalid/out.mp3"}]


class _FakeAuphonicClient:
    started: list[str] = []
    waited: list[str] = []
    on_start: Any = None

    def __init__(self, _credentials: object) -> None:
        pass

    def __enter__(self) -> _FakeAuphonicClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def start_production(self, _payload: object, *, on_created: Any = None) -> _FakeProduction:
        if _FakeAuphonicClient.on_start is not None:
            _FakeAuphonicClient.on_start()
        uuid = f"prod-{len(_FakeAuphonicClient.started) + 1}"
        if on_created is not None:
            on_created(uuid)
        _FakeAuphonicClient.started.append(uuid)
        return _FakeProduction(uuid)

    def fetch_production(self, uuid: str) -> _FakeProduction:
        return _FakeProduction(uuid)

    def fetch_stored_production(self, uuid: str, **_kwargs: object) -> _FakeProduction:
        return _FakeProduction(uuid)

    def wait_for_production(self, uuid: str, **_kwargs: object) -> _FakeProduction:
        _FakeAuphonicClient.waited.append(uuid)
        return _FakeProduction(uuid)

    def list_output_files(self, _uuid: str) -> list[object]:
        return []

    def download_outputs_with_receipt(self, _files: object, target: Path) -> dict[Path, OutputDigest]:
        target.mkdir(parents=True, exist_ok=True)
        output = target / "ep.mp3"
        output.write_bytes(b"mp3-bytes")
        return {output: OutputDigest(9, hashlib.sha256(b"mp3-bytes").hexdigest())}


@pytest.fixture()
def fake_auphonic(monkeypatch: pytest.MonkeyPatch) -> Generator[type[_FakeAuphonicClient], None, None]:
    _FakeAuphonicClient.started = []
    _FakeAuphonicClient.waited = []
    _FakeAuphonicClient.on_start = None
    monkeypatch.setattr(produce, "AuphonicClient", _FakeAuphonicClient)
    monkeypatch.setattr(produce, "load_auphonic_credentials", lambda: object())
    monkeypatch.setattr(produce, "build_auphonic_payload", lambda **_kwargs: {})
    yield _FakeAuphonicClient


def test_run_produce_starts_once_then_resumes(tmp_path: Path, fake_auphonic: type[_FakeAuphonicClient]) -> None:
    workspace = _workspace(tmp_path)
    produce.run_produce(workspace=workspace, dry_run=False)
    produce.run_produce(workspace=workspace, dry_run=False)
    assert fake_auphonic.started == ["prod-1"]
    assert fake_auphonic.waited == ["prod-1", "prod-1"]


def test_dashboard_production_log_says_what_ran_and_where_the_outputs_are(
    tmp_path: Path, fake_auphonic: type[_FakeAuphonicClient]
) -> None:
    ctx = DashboardContext(workspace=_workspace(tmp_path))
    logs = []
    with dashboard_jobs.serve_stderr():
        for _ in range(2):
            job = ctx.create_job("produce")
            dashboard_jobs.job_worker(dashboard_jobs.run_produce_job)(ctx, job)
            assert job.status == "completed", job.error
            logs.append("\n".join(entry.text for entry in job.progress))
    outputs = f"Auphonic outputs: {ctx.layout.auphonic_outputs_dir}"
    assert "Starting a" in logs[0] and outputs in logs[0]
    assert "Following the stored Auphonic production prod-1; no new one is started." in logs[1]
    assert "Starting a" not in logs[1] and outputs in logs[1]
    assert fake_auphonic.started == ["prod-1"]


def test_run_produce_rejects_concurrent_run_for_same_workspace(
    tmp_path: Path, fake_auphonic: type[_FakeAuphonicClient]
) -> None:
    workspace = _workspace(tmp_path)
    nested_errors: list[str] = []

    def start_concurrent_run() -> None:
        try:
            produce.run_produce(workspace=workspace, dry_run=False)
        except typer.BadParameter as exc:
            nested_errors.append(str(exc))

    fake_auphonic.on_start = start_concurrent_run
    produce.run_produce(workspace=workspace, dry_run=False)

    assert fake_auphonic.started == ["prod-1"]
    assert len(nested_errors) == 1
    assert "already running" in nested_errors[0]
    state = EpisodeWorkspaceStore(workspace).read_state()
    assert isinstance(state, EpisodeWorkspace)
    assert state.auphonic_production_uuid == "prod-1"


def test_stale_dashboard_state_does_not_drop_production_uuid(
    tmp_path: Path, fake_auphonic: type[_FakeAuphonicClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET assets caches state; produce saves a UUID then fails; a later selection must keep the UUID."""
    store = EpisodeWorkspaceStore(_workspace(tmp_path))
    candidate = Candidate(asset_id="description", content="# Description\n\nText.")
    store.write_candidate(candidate)
    ctx = DashboardContext(workspace=tmp_path)
    client = TestClient(
        dashboard_web.create_dashboard_app(ctx=ctx, port=_PORT, session_token=SESSION_TOKEN),
        base_url=_BASE,
        headers=SESSION_HEADERS,
    )
    assert client.get("/api/assets").status_code == 200  # caches workspace state without a UUID

    def wait_times_out(self: _FakeAuphonicClient, uuid: str, **_kwargs: object) -> _FakeProduction:
        raise AuphonicApiError("timed out")

    monkeypatch.setattr(_FakeAuphonicClient, "wait_for_production", wait_times_out)
    with pytest.raises(typer.BadParameter):
        produce.run_produce(workspace=tmp_path, dry_run=False)
    assert store.read_state().auphonic_production_uuid == "prod-1"

    resp = client.post(
        "/api/select",
        json={"asset_id": "description", "candidate_id": str(candidate.candidate_id)},
    )
    assert resp.status_code == 200
    state = store.read_state()
    assert state.auphonic_production_uuid == "prod-1"
    assert any(asset.selected_candidate_id == candidate.candidate_id for asset in state.assets)

    monkeypatch.undo()
    monkeypatch.setattr(produce, "AuphonicClient", _FakeAuphonicClient)
    monkeypatch.setattr(produce, "load_auphonic_credentials", lambda: object())
    monkeypatch.setattr(produce, "build_auphonic_payload", lambda **_kwargs: {})
    produce.run_produce(workspace=tmp_path, dry_run=False)
    assert fake_auphonic.started == ["prod-1"]


def test_set_production_uuid_keeps_concurrent_selection(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(_workspace(tmp_path))
    stale = EpisodeWorkspace(episode_id="ep1", root_dir=".")
    candidate = Candidate(asset_id="description", content="x")
    selected = stale.model_copy(
        update={
            "assets": [
                Asset(
                    asset_id="description",
                    kind=AssetKind.description,
                    candidates=[candidate],
                    selected_candidate_id=candidate.candidate_id,
                )
            ]
        }
    )
    store.write_state(selected)
    store.set_auphonic_production_uuid("prod-9", default=stale)
    state = store.read_state()
    assert state.auphonic_production_uuid == "prod-9"
    assert state.assets[0].selected_candidate_id == candidate.candidate_id


# --- pick UI -----------------------------------------------------------------


@pytest.fixture()
def pick_port(tmp_path: Path) -> Generator[int, None, None]:
    store = EpisodeWorkspaceStore(_workspace(tmp_path))
    ctx = _ServerContext(
        store=store,
        candidates_by_asset={},
        workspace_state=EpisodeWorkspace(episode_id="ep1", root_dir="."),
        session_token=SESSION_TOKEN,
    )
    server = HTTPServer(("127.0.0.1", 0), partial(_PickWebHandler, ctx))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield int(server.server_address[1])
    server.shutdown()
    server.server_close()


def _pick_request(port: int, method: str, path: str, headers: dict[str, str], body: bytes | None = None) -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=HANG_GUARD_SECONDS)
    try:
        conn.putrequest(method, path, skip_host=True)
        for name, value in {**SESSION_HEADERS, **headers}.items():
            conn.putheader(name, value)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        return conn.getresponse().status
    finally:
        conn.close()


def test_pick_web_rejects_foreign_host(pick_port: int) -> None:
    assert _pick_request(pick_port, "GET", "/api/assets", {"Host": f"evil.example:{pick_port}"}) == 403


def test_pick_web_rejects_foreign_origin(pick_port: int) -> None:
    headers = {"Host": f"127.0.0.1:{pick_port}", "Origin": "http://evil.example", **_JSON}
    assert _pick_request(pick_port, "POST", "/api/done", headers, b"{}") == 403


def test_pick_web_rejects_text_plain(pick_port: int) -> None:
    headers = {"Host": f"127.0.0.1:{pick_port}", "Content-Type": "text/plain"}
    body = json.dumps({"asset_id": "description", "candidate_id": "x"}).encode()
    assert _pick_request(pick_port, "POST", "/api/select", headers, body) == 415


def test_pick_web_custom_selection_requires_same_origin_json(pick_port: int) -> None:
    body = json.dumps({"asset_id": "description", "text": "x"}).encode()
    plain = {"Host": f"127.0.0.1:{pick_port}", "Content-Type": "text/plain"}
    assert _pick_request(pick_port, "POST", "/api/select-custom", plain, body) == 415
    foreign = {"Host": f"127.0.0.1:{pick_port}", "Origin": "http://evil.example", **_JSON}
    assert _pick_request(pick_port, "POST", "/api/select-custom", foreign, body) == 403
    same = {"Host": f"127.0.0.1:{pick_port}", "Origin": f"http://127.0.0.1:{pick_port}", **_JSON}
    # Reaches the handler: unknown asset -> 400, not a guard rejection.
    assert _pick_request(pick_port, "POST", "/api/select-custom", same, body) == 400


def test_pick_web_refine_requires_same_origin_json(pick_port: int) -> None:
    body = json.dumps({"asset_id": "description", "instruction": "x", "text": "y"}).encode()
    plain = {"Host": f"127.0.0.1:{pick_port}", "Content-Type": "text/plain"}
    assert _pick_request(pick_port, "POST", "/api/refine", plain, body) == 415
    foreign = {"Host": f"127.0.0.1:{pick_port}", "Origin": "http://evil.example", **_JSON}
    assert _pick_request(pick_port, "POST", "/api/refine", foreign, body) == 403


def test_pick_web_accepts_same_origin_json(pick_port: int) -> None:
    headers = {"Host": f"127.0.0.1:{pick_port}", "Origin": f"http://127.0.0.1:{pick_port}", **_JSON}
    body = json.dumps({"asset_id": "description", "candidate_id": "x"}).encode()
    # Reaches the handler: unknown candidate -> 400, not a guard rejection.
    assert _pick_request(pick_port, "POST", "/api/select", headers, body) == 400


def test_stale_dashboard_state_does_not_roll_back_restarted_production_uuid(
    tmp_path: Path, fake_auphonic: type[_FakeAuphonicClient]
) -> None:
    """A dashboard opened before ``produce --restart`` must not restore the old UUID on its next write."""
    store = EpisodeWorkspaceStore(_workspace(tmp_path))
    store.write_state(EpisodeWorkspace(episode_id="ep_001", root_dir=".", auphonic_production_uuid="old-prod"))
    candidate = Candidate(asset_id="description", content="# Description\n\nText.")
    store.write_candidate(candidate)
    ctx = DashboardContext(workspace=tmp_path)
    client = TestClient(
        dashboard_web.create_dashboard_app(ctx=ctx, port=_PORT, session_token=SESSION_TOKEN),
        base_url=_BASE,
        headers=SESSION_HEADERS,
    )
    assert client.get("/api/assets").status_code == 200  # caches state with old-prod

    produce.run_produce(workspace=tmp_path, dry_run=False, restart=True)
    assert store.read_state().auphonic_production_uuid == "prod-1"

    resp = client.post(
        "/api/select",
        json={"asset_id": "description", "candidate_id": str(candidate.candidate_id)},
    )
    assert resp.status_code == 200
    state = store.read_state()
    assert state.auphonic_production_uuid == "prod-1"
    assert any(asset.selected_candidate_id == candidate.candidate_id for asset in state.assets)


# --- agent CLI timeout ---------------------------------------------------------


def test_timed_out_summarize_job_fails_and_frees_the_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A hung drafter CLI must end the summarize job as failed so a retry is accepted (200, not 409)."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    store = EpisodeWorkspaceStore(workspace)
    store.write_episode_yaml({"episode_id": "ep1"})
    transcript_path = store.layout.transcript_dir / "transcript.txt"
    transcript_path.parent.mkdir(parents=True, exist_ok=True)
    transcript_path.write_text("Hello world transcript chunk.", encoding="utf-8")
    write_transcript_chunks(layout=store.layout, transcript_path=transcript_path, config=ChunkerConfig())

    config_path = tmp_path / "config.yaml"
    config_path.write_text("agents:\n  drafter:\n    command: sleep\n    args: ['30']\n", encoding="utf-8")
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config_path))
    monkeypatch.setenv("PODCAST_PIPELINE_AGENT_TIMEOUT", "0.3")

    ctx = DashboardContext(workspace=workspace)
    client = TestClient(
        dashboard_web.create_dashboard_app(ctx=ctx, port=_PORT, session_token=SESSION_TOKEN),
        base_url=_BASE,
        headers=SESSION_HEADERS,
    )

    first = client.post("/api/draft/summarize", json={})
    assert first.status_code == 200
    job_id = first.json()["job_id"]

    deadline = time.monotonic() + HANG_GUARD_SECONDS
    while time.monotonic() < deadline:
        with ctx.lock:
            job = ctx.jobs[job_id]
            if job.status != "running":
                break
        time.sleep(0.05)
    with ctx.lock:
        job = ctx.jobs[job_id]
        assert job.status == "failed"
        assert job.error == "Drafter CLI timed out after 0.3 s"

    monkeypatch.setattr(dashboard_web, "_start_daemon_thread", lambda target, *args: None)
    second = client.post("/api/draft/summarize", json={})
    assert second.status_code == 200
    assert second.json()["job_id"] != job_id


@pytest.mark.parametrize(
    "port",
    ["9" * 5000, "٠١", "²", "0", "65536", "999999", "-1", "+1", "", "1.0"],
    ids=[
        "long",
        "arabic",
        "superscript",
        "zero",
        "range",
        "six-digits",
        "negative",
        "positive-sign",
        "empty",
        "float",
    ],
)
@pytest.mark.parametrize("host", ["127.0.0.1", "[::1]"])
def test_invalid_host_port_is_forbidden(host: str, port: str) -> None:
    rejection = check_request(
        method="POST",
        host=f"{host}:{port}",
        origin=None,
        sec_fetch_site=None,
        content_type="application/json",
        expected_port=None,
    )
    assert rejection is not None
    assert rejection.status == 403
    assert rejection.message == "Forbidden host"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
@pytest.mark.parametrize("port", ["1", "8765", "65535"])
def test_valid_tcp_port_is_admitted(host: str, port: str) -> None:
    assert (
        check_request(
            method="POST",
            host=f"{host}:{port}",
            origin=f"http://{host}:{port}",
            sec_fetch_site=None,
            content_type="application/json",
            expected_port=int(port),
        )
        is None
    )


@pytest.mark.parametrize("port", ["9" * 5000, "²", "0", "65536"], ids=["long", "unicode", "zero", "range"])
def test_pick_malformed_port_is_rejected_before_body(
    pick_port: int, port: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No body is sent: accepting this Host would block reading the declared payload, longer than this client waits.
    monkeypatch.setattr(pick_web, "_REQUEST_TIMEOUT_SECONDS", 10 * HANG_GUARD_SECONDS)
    conn = http.client.HTTPConnection("127.0.0.1", pick_port, timeout=HANG_GUARD_SECONDS)
    try:
        conn.request(
            "POST",
            "/api/select",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Length": "2",
                **_JSON,
            },
        )
        response = conn.getresponse()
        assert response.status == 403
        assert json.loads(response.read()) == {"error": "Forbidden host"}
    finally:
        conn.close()


# --- anti-framing headers ----------------------------------------------------


def _assert_not_frameable(headers: Any) -> None:
    assert headers.get("X-Frame-Options") == "DENY"
    assert headers.get("Content-Security-Policy") == "frame-ancestors 'none'"
    assert headers.get("X-Content-Type-Options") == "nosniff"


@pytest.mark.parametrize("path", ["/", "/api/status", "/api/assets", "/does-not-exist"])
def test_dashboard_responses_forbid_framing(client: TestClient, path: str) -> None:
    _assert_not_frameable(client.get(path).headers)


def test_dashboard_guard_rejections_forbid_framing(ctx: DashboardContext) -> None:
    foreign = TestClient(
        dashboard_web.create_dashboard_app(ctx=ctx, port=_PORT, session_token=SESSION_TOKEN),
        base_url="http://evil.example",
        headers=SESSION_HEADERS,
    )
    response = foreign.get("/")
    assert response.status_code == 403
    _assert_not_frameable(response.headers)


def _pick_response_headers(port: int, method: str, path: str, headers: dict[str, str]) -> tuple[int, Any]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=HANG_GUARD_SECONDS)
    try:
        conn.putrequest(method, path, skip_host=True)
        for name, value in {**SESSION_HEADERS, **headers}.items():
            conn.putheader(name, value)
        conn.endheaders()
        response = conn.getresponse()
        response.read()
        return response.status, response.headers
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("path", "host", "status"),
    [("/", "127.0.0.1", 200), ("/missing", "127.0.0.1", 404), ("/", "evil.example", 403)],
)
def test_pick_web_responses_forbid_framing(pick_port: int, path: str, host: str, status: int) -> None:
    got, headers = _pick_response_headers(pick_port, "GET", path, {"Host": f"{host}:{pick_port}"})
    assert got == status
    _assert_not_frameable(headers)


def test_dashboard_unhandled_error_response_forbids_framing(
    ctx: DashboardContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> object:
        raise RuntimeError("storage failure")

    monkeypatch.setattr(ctx, "get_episode_json", broken)
    app = dashboard_web.create_dashboard_app(ctx=ctx, port=_PORT, session_token=SESSION_TOKEN)
    with TestClient(app, base_url=_BASE, raise_server_exceptions=False, headers=SESSION_HEADERS) as erroring:
        response = erroring.get("/api/episode")
    assert response.status_code == 500
    _assert_not_frameable(response.headers)


def test_pick_web_base_class_error_pages_forbid_framing(pick_port: int) -> None:
    headers = {"Host": f"127.0.0.1:{pick_port}", "Origin": f"http://127.0.0.1:{pick_port}", **_JSON}
    status, headers = _pick_response_headers(pick_port, "PATCH", "/", headers)
    assert status == 501
    _assert_not_frameable(headers)


@pytest.mark.parametrize("invalid_yaml", [b"episode_id: [synthetic", b"episode_id: \xff"])
def test_dashboard_episode_metadata_reports_invalid_file_and_recovers(
    ctx: DashboardContext, client: TestClient, monkeypatch: pytest.MonkeyPatch, invalid_yaml: bytes
) -> None:
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(ctx.workspace / "missing-config.yaml"))
    path = ctx.layout.episode_yaml
    path.unlink()

    missing = client.get("/api/status")
    assert missing.status_code == 200
    assert missing.json()["stages"]["episode_yaml"] is False
    assert client.get("/api/episode").json()["episode_id"] == ""

    path.write_bytes(invalid_yaml)
    invalid = client.get("/api/status")
    assert invalid.status_code == 200
    stages = invalid.json()["stages"]
    assert stages["episode_yaml"] is True
    diagnostic = stages["episode_yaml_error"]
    assert "episode.yaml" in diagnostic and "repair" in diagnostic.lower()
    assert "synthetic" not in diagnostic
    for method, url in [("GET", "/api/episode"), ("POST", "/api/produce/preview")]:
        response = client.request(method, url, json={} if method == "POST" else None)
        assert response.status_code == 400
        assert response.json() == {"error": diagnostic}
    assert path.read_bytes() == invalid_yaml

    (ctx.workspace / "speaker.flac").touch()
    path.write_text(
        "episode_id: synthetic\n"
        "hosts: [Host One]\n"
        "auphonic:\n"
        "  preset_id: test-preset\n"
        "  tracks: [{id: speaker, path: speaker.flac}]\n",
        encoding="utf-8",
    )
    repaired = client.get("/api/status").json()
    assert repaired["stages"]["episode_yaml_error"] is None
    assert repaired["episode_id"] == "synthetic"
    assert client.get("/api/episode").json()["hosts"] == ["Host One"]
    preview = client.post("/api/produce/preview", json={})
    assert preview.status_code == 200
    assert preview.json()["preset"] == "test-preset"
