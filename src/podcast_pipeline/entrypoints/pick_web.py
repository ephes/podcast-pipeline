from __future__ import annotations

import hashlib
import json
import socket
import sys
import threading
from dataclasses import dataclass
from functools import partial
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID, uuid4

from podcast_pipeline import asset_refine_llm
from podcast_pipeline.asset_refine_llm import RefineRequest, build_refine_request
from podcast_pipeline.domain.models import Candidate, EpisodeWorkspace, TextFormat
from podcast_pipeline.local_web_guard import (
    RESPONSE_SECURITY_HEADERS,
    SESSION_BOOTSTRAP_PAGE,
    SESSION_HEADER,
    check_request,
    check_session,
    new_session_token,
    open_in_browser,
    session_bootstrap_cookie,
    session_url,
)
from podcast_pipeline.markdown_html import markdown_to_deterministic_html
from podcast_pipeline.pick_core import (
    CandidateCatalogTooLarge,
    CandidateSelectionChanged,
    CustomSelectionChanged,
    candidate_generation,
    custom_selection_format,
    find_candidate_by_id,
    load_candidates,
    load_workspace,
    normalize_custom_selection_text,
    read_current_selection,
    save_candidate_selection,
    save_custom_selection,
    selection_version,
    tag_pool_json,
    validate_asset_id,
    write_selected_tags,
)
from podcast_pipeline.tag_assets import (
    TAG_ASSET_IDS,
    load_episode_tag_settings,
    render_selected_tags_markdown,
    tag_cap_error,
)
from podcast_pipeline.tag_parsing import parse_tag_list
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore

_MAX_BODY_BYTES = 64 * 1024
_REQUEST_TIMEOUT_SECONDS = 10.0


def _unique_members(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate member")
        result[key] = value
    return result


def _bounded_integer(value: str) -> int:
    if len(value) > 256:
        raise ValueError("Integer too large")
    return int(value)


def _invalid_constant(value: str) -> object:
    raise ValueError("Invalid JSON constant")


def _validate_object_tree(payload: dict[str, object]) -> None:
    pending: list[tuple[object, int]] = [(payload, 0)]
    while pending:
        value, depth = pending.pop()
        if isinstance(value, (dict, list)):
            if depth >= 64:
                raise ValueError("Too deep")
            children = [*value.keys(), *value.values()] if isinstance(value, dict) else value
            pending.extend((child, depth + 1) for child in children)
        elif isinstance(value, str):
            value.encode("utf-8")  # Refuse escaped lone surrogates too.


class _PickHTTPServer(ThreadingHTTPServer):
    """Bound accepted handlers; non-daemon workers are joined on close."""

    daemon_threads = False

    def __init__(self, *args: object, **kwargs: object) -> None:
        self.stop_requested = threading.Event()
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    def process_request(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        assert isinstance(request, socket.socket)
        if not self.slots.acquire(blocking=False):
            try:
                request.settimeout(0.1)
                request.sendall(b"HTTP/1.0 503 Busy\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: object
    ) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


_SHUTDOWN_TIMEOUT_SECONDS = 30 * 60  # 30 minutes


def run_pick_web(*, workspace: Path, asset_id: str | None) -> None:
    """Launch a local web UI for picking candidates."""
    store = EpisodeWorkspaceStore(workspace)
    layout = store.layout
    try:
        candidates_by_asset = load_candidates(layout=layout, asset_id=asset_id)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if not candidates_by_asset:
        print(f"No candidates found under {layout.copy_candidates_dir}", file=sys.stderr)
        raise SystemExit(1)

    workspace_state = load_workspace(store)
    session_token = new_session_token()

    ctx = _ServerContext(
        store=store,
        candidates_by_asset=candidates_by_asset,
        workspace_state=workspace_state,
        session_token=session_token,
        asset_id=asset_id,
    )

    handler = partial(_PickWebHandler, ctx)
    # Threaded, so a long-running refine request does not block the rest of the UI.
    server = _PickHTTPServer(("127.0.0.1", 0), handler)
    host = str(server.server_address[0])
    port = int(server.server_address[1])
    url = session_url(f"http://{host}:{port}/", session_token)

    shutdown_timer: threading.Timer | None = None
    try:
        # The accept loop polls a stop event: startup never calls blocking shutdown
        # on a serve_forever loop that has not started.
        shutdown_timer = threading.Timer(_SHUTDOWN_TIMEOUT_SECONDS, server.stop_requested.set)
        shutdown_timer.daemon = True
        shutdown_timer.start()
        print(f"Pick UI: {url}", file=sys.stderr)
        with open_in_browser(url):
            server.timeout = 0.1
            while not server.stop_requested.is_set():
                server.handle_request()
    finally:
        with ctx.lock:
            ctx.closing = True
        if shutdown_timer is not None:
            shutdown_timer.cancel()
            if shutdown_timer.ident is not None:
                shutdown_timer.join()
        # Non-daemon handlers finish their bounded agent call and publication.
        server.server_close()

    print("Pick UI closed.", file=sys.stderr)


# The browser waits for /api/refine at least as long as the drafter may run, plus
# publication; the general 30-second exchange deadline would abandon most refinements.
_REFINE_DEADLINE_MARGIN_SECONDS = 60
_MAX_BROWSER_TIMEOUT_MS = 2**31 - 1


def _refine_deadline_ms(workspace: Path) -> int:
    from podcast_pipeline.agent_cli_config import (
        DEFAULT_AGENT_TIMEOUT_SECONDS,
        load_agent_cli_bundle,
        resolve_agent_timeout,
    )

    try:
        seconds = resolve_agent_timeout(None, load_agent_cli_bundle(workspace=workspace).drafter)
    except Exception:  # an unusable config fails the refinement itself, not the page
        seconds = DEFAULT_AGENT_TIMEOUT_SECONDS
    # Browsers fire setTimeout delays above 2**31 - 1 ms immediately; clamp to the largest valid delay.
    return min(int((seconds + _REFINE_DEADLINE_MARGIN_SECONDS) * 1000), _MAX_BROWSER_TIMEOUT_MS)


def _candidate_preview_html(content: str) -> str:
    try:
        return markdown_to_deterministic_html(content)
    except Exception:
        return f"<pre>{escape(content)}</pre>"


def _candidate_digest(candidate: Candidate) -> str:
    """Identify the candidate copy a browser displays, so a choice can be bound to it.

    Canonical JSON (sorted keys) keeps an in-memory copy and its reloaded file equal.
    """
    canonical = json.dumps(candidate.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _AssetSnapshot:
    asset_id: str
    candidates: list[Candidate]
    selected_id: str | None
    selection_text: str | None
    selection_version: str


class _ServerContext:
    """Shared mutable state for the pick web server."""

    def __init__(
        self,
        *,
        store: EpisodeWorkspaceStore,
        candidates_by_asset: dict[str, list[Candidate]],
        workspace_state: EpisodeWorkspace,
        session_token: str,
        asset_id: str | None = None,
    ) -> None:
        self.session_token = session_token
        self.asset_filter = asset_id
        self.store = store
        self.candidates_by_asset = candidates_by_asset
        self.catalog_error: str | None = None
        self.workspace_state: EpisodeWorkspace = workspace_state
        self.tag_settings, self.hosts = load_episode_tag_settings(store.layout.root)
        self.lock = threading.Lock()
        # The (format, text) the last candidate selection of this process published.
        self.last_selection: tuple[TextFormat, str] | None = None
        self.refining: set[str] = set()
        self.closing = False

    def get_selected_tags(self, asset_id: str) -> list[str]:
        current = read_current_selection(self.store.layout, asset_id)
        return parse_tag_list(current[1]) if current is not None else []

    def set_selected_tags(self, asset_id: str, tags: list[str]) -> str | None:
        """Write a curated tag selection. Returns error message on failure, None on success."""
        try:
            validate_asset_id(asset_id)
        except ValueError as exc:
            return str(exc)
        if asset_id not in TAG_ASSET_IDS or asset_id not in self.candidates_by_asset:
            return f"Asset {asset_id} does not support per-tag editing"
        self.workspace_state, error = write_selected_tags(
            store=self.store,
            workspace_state=self.workspace_state,
            asset_id=asset_id,
            tags=tags,
            max_tags=self.tag_settings.max_tags,
        )
        return error

    def get_assets_json(self) -> list[dict[str, object]]:
        with self.lock, self.store.read_snapshot(default=self.workspace_state) as ws:
            self.workspace_state = ws
            try:
                self.candidates_by_asset = load_candidates(layout=self.store.layout, asset_id=self.asset_filter)
            except CandidateCatalogTooLarge as exc:
                self.catalog_error = str(exc)
                raise
            self.catalog_error = None
            assets_by_id = {asset.asset_id: asset for asset in ws.assets}
            snapshots = []
            for asset_id, candidates in sorted(self.candidates_by_asset.items()):
                existing = assets_by_id.get(asset_id)
                selected_id = (
                    str(existing.selected_candidate_id) if existing and existing.selected_candidate_id else None
                )
                current = read_current_selection(self.store.layout, asset_id)
                snapshots.append(
                    _AssetSnapshot(
                        asset_id=asset_id,
                        candidates=candidates,
                        selected_id=selected_id,
                        selection_version=selection_version(ws, asset_id, current),
                        selection_text=current[1] if current is not None else None,
                    )
                )

        result: list[dict[str, object]] = []
        for snapshot in snapshots:
            asset_key = snapshot.asset_id
            candidates = snapshot.candidates
            selected_text = snapshot.selection_text if snapshot.selected_id is None else None
            custom_selected = selected_text is not None and bool(selected_text.strip())

            candidate_items: list[dict[str, object]] = []
            for c in candidates:
                candidate_items.append(
                    {
                        "candidate_id": str(c.candidate_id),
                        "candidate_digest": _candidate_digest(c),
                        "content": c.content,
                        "content_html": _candidate_preview_html(c.content),
                        "format": c.format.value,
                        "instruction": asset_refine_llm.refine_instruction(c),
                    }
                )

            asset_data: dict[str, object] = {
                "asset_id": asset_key,
                "selected_candidate_id": snapshot.selected_id,
                "has_selection": snapshot.selected_id is not None or custom_selected,
                "custom_selected": custom_selected,
                "selected_text": snapshot.selection_text if asset_key not in TAG_ASSET_IDS else selected_text,
                "selection_version": snapshot.selection_version,
                "selection_format": custom_selection_format(asset_key).value,
                "candidates": candidate_items,
                "is_tag_asset": asset_key in TAG_ASSET_IDS,
            }
            if asset_key in TAG_ASSET_IDS:
                asset_data["tag_pool"] = tag_pool_json(candidates, settings=self.tag_settings, hosts=self.hosts)
                asset_data["selected_tags"] = parse_tag_list(snapshot.selection_text)
                asset_data["max_tags"] = self.tag_settings.max_tags
            result.append(asset_data)
        return result

    def select_candidate(
        self, asset_id: str, candidate_id_str: str, displayed_digest: str | None = None
    ) -> str | None:
        """Select a candidate. Returns error message on failure, None on success.

        ``displayed_digest`` is the ``candidate_digest`` the browser rendered; the page always sends it.
        """
        try:
            validate_asset_id(asset_id)
        except ValueError as exc:
            return str(exc)

        if asset_id not in self.candidates_by_asset:
            return f"Unknown asset_id: {asset_id}"

        try:
            candidate_uuid = UUID(candidate_id_str)
        except ValueError:
            return f"Invalid candidate_id: {candidate_id_str}"

        candidates = self.candidates_by_asset[asset_id]
        match = find_candidate_by_id(candidates, candidate_uuid)
        if match is None:
            return f"candidate_id {candidate_id_str} not found for asset {asset_id}"

        if displayed_digest is not None and displayed_digest != _candidate_digest(match):
            # Another view reloaded a newer copy since this browser rendered the candidate.
            raise CandidateSelectionChanged("Candidate changed or disappeared; reload candidates and select again.")
        generation = candidate_generation(layout=self.store.layout, candidate=match)
        selected_format, selected_text = match.format, match.content
        if asset_id in TAG_ASSET_IDS:
            selected_tags = parse_tag_list(match.content)
            error = tag_cap_error(asset_id, len(selected_tags), self.tag_settings.max_tags)
            if error is not None:
                return error
            selected_format = TextFormat.markdown
            selected_text = render_selected_tags_markdown(asset_id, selected_tags)
        self.workspace_state = save_candidate_selection(
            store=self.store,
            workspace=self.workspace_state,
            candidate=match,
            candidates=candidates,
            selected_format=selected_format,
            selected_text=selected_text,
            expected_generation=generation,
        )
        published = selected_text if selected_text.endswith("\n") else selected_text + "\n"
        self.last_selection = (selected_format, published.replace("\r\n", "\n").replace("\r", "\n"))
        return None

    def select_custom_text(
        self, asset_id: str, text: str, based_on_candidate_id: str | None, expected_version: str | None = None
    ) -> str | None:
        """Use producer-written text as the selection. Returns error message on failure, None on success."""
        try:
            validate_asset_id(asset_id)
        except ValueError as exc:
            return str(exc)

        if asset_id not in self.candidates_by_asset:
            return f"Unknown asset_id: {asset_id}"
        candidates = self.candidates_by_asset[asset_id]

        based_on: Candidate | None = None
        if based_on_candidate_id is not None:
            try:
                based_on_uuid = UUID(based_on_candidate_id)
            except ValueError:
                return f"Invalid based_on_candidate_id: {based_on_candidate_id}"
            based_on = find_candidate_by_id(candidates, based_on_uuid)
            if based_on is None:
                return f"candidate_id {based_on_candidate_id} not found for asset {asset_id}"

        try:
            self.workspace_state = save_custom_selection(
                store=self.store,
                workspace=self.workspace_state,
                asset_id=asset_id,
                candidates=candidates,
                text=text,
                based_on=based_on,
                expected_version=expected_version,
            )
        except ValueError as exc:
            return str(exc)
        return None

    def prepare_refine(
        self,
        asset_id: str,
        instruction: str,
        candidate_id: str | None,
        text: str | None,
    ) -> RefineRequest | str:
        """Validate a refine request. Returns the request, or an error message."""
        try:
            validate_asset_id(asset_id)
        except ValueError as exc:
            return str(exc)
        if asset_id not in self.candidates_by_asset:
            return f"Unknown asset_id: {asset_id}"
        try:
            current = read_current_selection(self.store.layout, asset_id)
            return build_refine_request(
                asset_id=asset_id,
                instruction=instruction,
                candidates=self.candidates_by_asset[asset_id],
                candidate_id=candidate_id,
                text=text,
                current_selection_text=current[1] if current is not None else None,
                editorial_notes=self._editorial_notes(asset_id),
            )
        except ValueError as exc:
            return str(exc)

    def add_candidate(self, candidate: Candidate) -> None:
        self.store.write_candidate(candidate)
        self.candidates_by_asset[candidate.asset_id] = [*self.candidates_by_asset[candidate.asset_id], candidate]

    def _editorial_notes(self, asset_id: str) -> str | None:
        if not self.store.layout.episode_yaml.exists():
            return None
        try:
            notes = self.store.read_episode_yaml().get("editorial_notes")
        except Exception:
            return None
        value = notes.get(asset_id) if isinstance(notes, dict) else None
        return value if isinstance(value, str) and value.strip() else None


class _PickWebHandler(BaseHTTPRequestHandler):
    def __init__(self, ctx: _ServerContext, *args: object, **kwargs: object) -> None:
        self.ctx = ctx
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(_REQUEST_TIMEOUT_SECONDS)
        self.read_timer = threading.Timer(_REQUEST_TIMEOUT_SECONDS, self._expire_read)
        self.read_timer.daemon = True
        self.read_timer.start()

    def _expire_read(self) -> None:
        try:
            self.connection.shutdown(socket.SHUT_RD)
        except OSError:
            pass

    def finish(self) -> None:
        self.read_timer.cancel()
        self.read_timer.join()
        super().finish()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        # Suppress default stderr logging
        pass

    def end_headers(self) -> None:
        # Every response, including the base class's own error pages (send_error), forbids framing.
        for name, value in RESPONSE_SECURITY_HEADERS:
            self.send_header(name, value)
        super().end_headers()

    def parse_request(self) -> bool:
        """Parse the request line and headers, then apply the guards before any method dispatch."""
        if not super().parse_request():
            return False
        return not self._reject_unsafe_request()

    def _reject_unsafe_request(self) -> bool:
        """Apply the Host/Origin/Content-Type and session guards; respond and return True when handled.

        The opening ``GET /?token=...`` request is answered here with the session
        cookie and a page that forwards to ``/``.
        """
        address = self.server.server_address
        port = int(address[1]) if isinstance(address, tuple) else None
        rejection = check_request(
            method=self.command,
            host=self.headers.get("Host"),
            origin=self.headers.get("Origin"),
            sec_fetch_site=self.headers.get("Sec-Fetch-Site"),
            content_type=self.headers.get("Content-Type"),
            expected_port=port,
        )
        if rejection is None:
            path, _, query = self.path.partition("?")
            set_cookie = session_bootstrap_cookie(
                method=self.command,
                path=path,
                query_string=query,
                token=self.ctx.session_token,
                port=port,
            )
            if set_cookie is not None:
                self._send_session_bootstrap(set_cookie)
                return True
            rejection = check_session(
                token=self.ctx.session_token,
                cookie_header=self.headers.get("Cookie"),
                header_token=self.headers.get(SESSION_HEADER),
                port=port,
            )
        if rejection is None:
            return False
        self.close_connection = True
        self._respond(rejection.status, "application/json", json.dumps({"error": rejection.message}).encode())
        return True

    def _send_session_bootstrap(self, set_cookie: str) -> None:
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", set_cookie)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(SESSION_BOOTSTRAP_PAGE)))
            self.end_headers()
            self.wfile.write(SESSION_BOOTSTRAP_PAGE)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def do_GET(self) -> None:
        if self.path == "/":
            self._serve_html()
        elif self.path == "/api/assets":
            self._serve_assets_json()
        else:
            self._respond(404, "text/plain", b"Not found")

    def do_POST(self) -> None:
        if self.path == "/api/select":
            self._handle_select()
        elif self.path == "/api/tags":
            self._handle_tags()
        elif self.path == "/api/select-custom":
            self._handle_select_custom()
        elif self.path == "/api/refine":
            self._handle_refine()
        elif self.path == "/api/done":
            self._handle_done()
        else:
            self._respond(404, "text/plain", b"Not found")

    def _serve_html(self) -> None:
        html = _build_html_page(refine_deadline_ms=_refine_deadline_ms(self.ctx.store.layout.root))
        self._respond(200, "text/html; charset=utf-8", html.encode("utf-8"))

    def _serve_assets_json(self) -> None:
        try:
            data = self.ctx.get_assets_json()
        except CandidateCatalogTooLarge as exc:
            self._respond_json(409, {"error": str(exc)})
            return
        except Exception as exc:
            # Unreadable workspace state: answer without paths or diagnostics.
            reference = uuid4().hex[:12]
            print(f"Reading picker state failed [{reference}] ({type(exc).__name__})", file=sys.stderr)
            self._respond_json(500, {"error": f"Could not read the workspace state. Local reference: {reference}"})
            return
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._respond(200, "application/json", body)

    def _handle_select(self) -> None:
        payload = self._read_object()
        if payload is None:
            return

        asset_id = payload.get("asset_id")
        candidate_id = payload.get("candidate_id")
        if not isinstance(asset_id, str) or not isinstance(candidate_id, str):
            self._respond(400, "application/json", json.dumps({"error": "Missing asset_id or candidate_id"}).encode())
            return
        displayed_digest = payload.get("candidate_digest")
        if displayed_digest is not None and not isinstance(displayed_digest, str):
            self._respond_json(400, {"error": "candidate_digest must be a string"})
            return

        try:
            with self.ctx.lock:
                if self._reject_closing() or self._reject_catalog():
                    return
                error = self.ctx.select_candidate(asset_id, candidate_id, displayed_digest)
                if error is None:
                    # Describe exactly this write, not a later one by another picker.
                    current = self.ctx.last_selection
                    saved_version = selection_version(self.ctx.workspace_state, asset_id, current)
        except CandidateSelectionChanged as exc:
            self._respond_json(409, {"error": str(exc)})
            return

        if error:
            self._respond(400, "application/json", json.dumps({"error": error}).encode())
        else:
            self._respond_json(
                200,
                {
                    "ok": True,
                    "selected_text": current[1] if current is not None else None,
                    "selection_version": saved_version,
                },
            )

    def _handle_tags(self) -> None:
        payload = self._read_object()
        if payload is None:
            return

        asset_id = payload.get("asset_id") if isinstance(payload, dict) else None
        tags = payload.get("tags") if isinstance(payload, dict) else None
        if (
            not isinstance(asset_id, str)
            or not isinstance(tags, list)
            or not all(isinstance(tag, str) for tag in tags)
        ):
            self._respond(400, "application/json", json.dumps({"error": "Missing asset_id or tags"}).encode())
            return

        with self.ctx.lock:
            if self._reject_closing() or self._reject_catalog():
                return
            error = self.ctx.set_selected_tags(asset_id, tags)
            selected = self.ctx.get_selected_tags(asset_id) if error is None else None

        if error:
            self._respond(400, "application/json", json.dumps({"error": error}).encode())
        else:
            body_out = json.dumps({"ok": True, "tags": selected}, ensure_ascii=False).encode("utf-8")
            self._respond(200, "application/json", body_out)

    def _handle_select_custom(self) -> None:
        payload = self._read_object()
        if payload is None:
            return

        asset_id = payload.get("asset_id")
        text = payload.get("text")
        based_on = payload.get("based_on_candidate_id")
        if not isinstance(asset_id, str) or not isinstance(text, str):
            self._respond(400, "application/json", json.dumps({"error": "Missing asset_id or text"}).encode())
            return
        if based_on is not None and not isinstance(based_on, str):
            self._respond(
                400, "application/json", json.dumps({"error": "based_on_candidate_id must be a string"}).encode()
            )
            return

        version = payload.get("selection_version")
        if not isinstance(version, str):
            self._respond_json(400, {"error": "Load the selection before saving custom text."})
            return
        try:
            with self.ctx.lock:
                if self._reject_closing() or self._reject_catalog():
                    return
                error = self.ctx.select_custom_text(asset_id, text, based_on, version)
                if error is None:
                    # Acknowledge exactly this write even if another picker has already saved again.
                    saved_text = normalize_custom_selection_text(asset_id, text) + "\n"
                    saved_version = selection_version(
                        self.ctx.workspace_state, asset_id, (custom_selection_format(asset_id), saved_text)
                    )
        except CustomSelectionChanged as exc:
            self._respond_json(409, {"error": str(exc), "code": "selection_changed"})
            return
        if error is not None:
            self._respond_json(400, {"error": error})
            return
        self._respond_json(200, {"ok": True, "text": saved_text, "selection_version": saved_version})

    def _handle_refine(self) -> None:
        payload = self._read_object()
        if payload is None:
            return

        asset_id = payload.get("asset_id")
        instruction = payload.get("instruction")
        candidate_id = payload.get("candidate_id")
        text = payload.get("text")
        if not isinstance(asset_id, str) or not isinstance(instruction, str):
            self._respond_json(400, {"error": "Missing asset_id or instruction"})
            return
        if (candidate_id is not None and not isinstance(candidate_id, str)) or (
            text is not None and not isinstance(text, str)
        ):
            self._respond_json(400, {"error": "candidate_id and text must be strings"})
            return

        with self.ctx.lock:
            if self._reject_closing() or self._reject_catalog():
                return
            prepared = self.ctx.prepare_refine(asset_id, instruction, candidate_id, text)
            if isinstance(prepared, str):
                self._respond_json(400, {"error": prepared})
                return
            if asset_id in self.ctx.refining:
                self._respond_json(409, {"error": f"A refinement of {asset_id} is already running"})
                return
            self.ctx.refining.add(asset_id)
        try:
            # The drafter call can take minutes: run it without holding the lock.
            candidate = asset_refine_llm.refine_asset_text(workspace=self.ctx.store.layout.root, request=prepared)
            preview = _candidate_preview_html(candidate.content)
            with self.ctx.lock:
                self.ctx.add_candidate(candidate)
        except asset_refine_llm.RefinePromptTooLargeError as exc:
            # The message names only the limit and what to shorten.
            self._respond_json(400, {"error": str(exc), "code": "refine_prompt_too_large"})
            return
        except Exception as exc:
            reference = uuid4().hex[:12]
            # Correlate locally without printing prompts, paths or agent diagnostics.
            print(f"Refinement failed [{reference}] ({type(exc).__name__})", file=sys.stderr)
            self._respond_json(
                502,
                {
                    "error": f"Refinement failed. Local reference: {reference}",
                    "code": "refinement_failed",
                    "reference": reference,
                },
            )
            return
        finally:
            with self.ctx.lock:
                self.ctx.refining.discard(asset_id)
        self._respond_json(
            200,
            {
                "ok": True,
                "candidate": {
                    "candidate_id": str(candidate.candidate_id),
                    "candidate_digest": _candidate_digest(candidate),
                    "content": candidate.content,
                    "content_html": preview,
                    "format": candidate.format.value,
                    "instruction": prepared.instruction,
                },
            },
        )

    def _respond_json(self, status: int, data: dict[str, object]) -> None:
        self._respond(status, "application/json", json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _reject_closing(self) -> bool:
        if self.ctx.closing:
            self._respond_json(409, {"error": "Picker is closing"})
            return True
        return False

    def _reject_catalog(self) -> bool:
        if self.ctx.catalog_error is not None:
            self._respond_json(409, {"error": self.ctx.catalog_error})
            return True
        return False

    def _handle_done(self) -> None:
        if self._read_object() is None:
            return
        with self.ctx.lock:
            if self._reject_closing():
                return
            if self.ctx.refining:
                self._respond_json(409, {"error": "Refinement pending; wait before Done"})
                return
            self.ctx.closing = True
        try:
            self._respond_json(200, {"ok": True})
        finally:
            if isinstance(self.server, _PickHTTPServer):
                self.server.stop_requested.set()
            else:
                threading.Thread(target=self.server.shutdown, daemon=True).start()

    def _read_object(self) -> dict[str, object] | None:
        body = self._read_body()
        if body is None:
            return None

        try:
            payload = json.loads(
                body.decode("utf-8"),
                object_pairs_hook=_unique_members,
                parse_int=_bounded_integer,
                parse_constant=_invalid_constant,
            )
            if not isinstance(payload, dict):
                raise ValueError("Not an object")
            _validate_object_tree(payload)
            return payload
        except (ValueError, RecursionError):
            self._respond_json(400, {"error": "Invalid JSON object"})
            return None

    def _read_body(self) -> bytes | None:
        self.close_connection = True
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") or len(lengths) > 1:
            self._respond_json(400, {"error": "Ambiguous request framing"})
            return None
        if not lengths:
            self._respond_json(411, {"error": "Content-Length required"})
            return None
        value = lengths[0]
        if not value.isascii() or not value.isdecimal():
            self._respond_json(400, {"error": "Invalid Content-Length"})
            return None
        if len(value) > 8 or int(value) > _MAX_BODY_BYTES:
            self._respond_json(413, {"error": "Request too large"})
            return None
        length = int(value)
        try:
            body = self.rfile.read(length)
        except OSError:
            self._respond_json(400, {"error": "Incomplete request"})
            return None
        finally:
            self.read_timer.cancel()
        if len(body) != length:
            self._respond_json(400, {"error": "Incomplete request"})
            return None
        return body

    def _respond(self, status: int, content_type: str, body: bytes) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # The caller may have timed out; work still settles.


_DEFAULT_REFINE_DEADLINE_MS = (15 * 60 + _REFINE_DEADLINE_MARGIN_SECONDS) * 1000


def _build_html_page(*, refine_deadline_ms: int = _DEFAULT_REFINE_DEADLINE_MS) -> str:
    deadline = max(1, min(int(refine_deadline_ms), _MAX_BROWSER_TIMEOUT_MS))
    return _HTML_PAGE.replace("__REFINE_DEADLINE_MS__", str(deadline))


_HTML_PAGE = """<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Podcast Pipeline – Pick Candidates</title>
<style>
  :root {
    --bg: #f5f5f5; --card-bg: #fff; --border: #ddd; --accent: #2563eb;
    --accent-hover: #1d4ed8; --selected-bg: #e0f2fe; --selected-border: #2563eb;
    --text: #1a1a1a; --text-muted: #666; --success: #16a34a;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         background: var(--bg); color: var(--text); }
  header { background: var(--card-bg); border-bottom: 1px solid var(--border);
           padding: 1rem 2rem; display: flex; align-items: center; justify-content: space-between; }
  header h1 { font-size: 1.25rem; }
  .progress { color: var(--text-muted); font-size: 0.9rem; }
  .done-btn { background: var(--success); color: #fff; border: none; padding: 0.5rem 1.5rem;
              border-radius: 6px; cursor: pointer; font-size: 0.9rem; font-weight: 600; }
  .done-btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .done-btn:not(:disabled):hover { filter: brightness(0.9); }
  .container { display: flex; height: calc(100vh - 60px); }
  .sidebar { width: 240px; min-width: 200px; border-right: 1px solid var(--border);
             background: var(--card-bg); overflow-y: auto; }
  .sidebar-item { padding: 0.75rem 1rem; cursor: pointer; border: 0; background: none;
                  border-bottom: 1px solid var(--border); width: 100%; text-align: left;
                  color: inherit; font-family: inherit;
                  font-size: 0.85rem; display: flex; justify-content: space-between; align-items: center; }
  .sidebar-item:hover { background: #f0f0f0; }
  .sidebar-item.active { background: var(--selected-bg); font-weight: 600; }
  .sidebar-item .check { color: var(--success); font-weight: bold; }
  .main { flex: 1; overflow-y: auto; padding: 1.5rem; }
  .asset-header { font-size: 1.1rem; margin-bottom: 1rem; font-weight: 600; }
  .candidates-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(400px, 1fr));
                     gap: 1rem; }
  .candidate-card { background: var(--card-bg); border: 2px solid var(--border);
                    border-radius: 8px; padding: 1rem; position: relative; }
  .candidate-card.selected { border-color: var(--selected-border); background: var(--selected-bg); }
  .candidate-card .card-header { display: flex; justify-content: space-between;
                                 align-items: center; margin-bottom: 0.75rem; }
  .candidate-card .card-label { font-size: 0.8rem; color: var(--text-muted); }
  .select-btn { background: var(--accent); color: #fff; border: none; padding: 0.35rem 1rem;
                border-radius: 4px; cursor: pointer; font-size: 0.8rem; }
  .select-btn:hover { background: var(--accent-hover); }
  .candidate-card.selected .select-btn { background: var(--success); }
  .candidate-content { font-size: 0.9rem; line-height: 1.6; max-height: 60vh; overflow-y: auto; }
  .candidate-content h1, .candidate-content h2, .candidate-content h3 { margin: 0.5em 0 0.25em; }
  .candidate-content p { margin: 0.4em 0; }
  .candidate-content ul, .candidate-content ol { padding-left: 1.5em; margin: 0.4em 0; }
  .tag-hint { color: var(--text-muted); font-size: 0.85rem; margin-bottom: 0.75rem; }
  .tag-toolbar { display: flex; gap: 0.5rem; align-items: center; margin-bottom: 0.75rem; }
  .tag-toolbar input { flex: 1; max-width: 360px; padding: 0.35rem 0.5rem; border: 1px solid var(--border);
                       border-radius: 4px; }
  .tag-btn { background: var(--card-bg); border: 1px solid var(--border); padding: 0.35rem 0.8rem;
             border-radius: 4px; cursor: pointer; font-size: 0.8rem; }
  .tag-pool { display: flex; flex-wrap: wrap; gap: 0.4rem; }
  .tag-chip { border: 1px solid var(--border); background: var(--card-bg); border-radius: 999px;
              padding: 0.25rem 0.7rem; font-size: 0.85rem; cursor: pointer; }
  .tag-chip.on { border-color: var(--selected-border); background: var(--selected-bg); font-weight: 600; }
  .tag-chip:disabled { opacity: 0.45; cursor: not-allowed; }
  .tag-chip .count { color: var(--text-muted); font-weight: 400; margin-left: 0.3rem; font-size: 0.75rem; }
  .card-actions { display: flex; gap: 0.4rem; }
  .edit-btn { background: transparent; color: var(--accent); border: 1px solid var(--accent);
              padding: 0.35rem 0.8rem; border-radius: 4px; cursor: pointer; font-size: 0.8rem; }
  .edit-btn:hover { background: var(--selected-bg); }
  .custom-card { margin-top: 1rem; }
  .custom-card textarea { width: 100%; min-height: 4.5rem; font-family: ui-monospace, SFMono-Regular, monospace;
                          font-size: 0.85rem; padding: 0.5rem; border: 1px solid var(--border); border-radius: 4px;
                          resize: vertical; }
  .custom-card textarea.multiline { min-height: 14rem; }
  .custom-hint { font-size: 0.8rem; color: var(--text-muted); margin: 0.25rem 0 0.5rem; }
  .custom-error { font-size: 0.8rem; color: #dc2626; margin-top: 0.5rem; white-space: pre-wrap; }
  .custom-error:empty { display: none; }
  .refine-row { display: flex; gap: 0.5rem; margin-top: 0.75rem; align-items: center; }
  .refine-row select, .refine-row input { font-size: 0.85rem; padding: 0.35rem 0.5rem;
                                         border: 1px solid var(--border); border-radius: 4px; }
  .refine-row input { flex: 1; }
  .select-btn:disabled, .select-btn[aria-disabled="true"] { opacity: 0.5; cursor: wait; }
</style>
</head>
<body>
<header>
  <h1>Pick Candidates</h1>
  <span class="progress" id="progress">Loading...</span>
  <button class="done-btn" id="done-btn" disabled onclick="handleDone()">Done</button>
</header>
<div class="container">
  <nav class="sidebar" id="sidebar"></nav>
  <main class="main" id="main">
    <p style="color:var(--text-muted)">Select an asset from the sidebar.</p>
  </main>
</div>
<script>
let assets = [];
let activeAsset = null;
// Unsaved custom-text drafts per asset: {text, basedOn}
const drafts = {};
// Bumped when this page applies an acknowledged write; a snapshot fetched before it is stale for that asset.
const localWrites = {};
function noteLocalWrite(assetId) { localWrites[assetId] = (localWrites[assetId] || 0) + 1; }
// Assets with a refine request in flight
const refining = new Set();
const SINGLE_LINE_ASSETS = new Set(["slug", "title_detail", "title_seo", "subtitle_auphonic"]);

const pendingChoices = new Set();
const uncertainChoices = new Set();

const REFINE_DEADLINE_MS = __REFINE_DEADLINE_MS__;

async function exchange(path, options = {}, deadlineMs = 30000) {
  const controller = new AbortController();
  let timer;
  try {
    return await Promise.race([
      (async () => {
        const resp = await fetch(path, {...options, signal: controller.signal});
        const data = await resp.json();
        if (!resp.ok) throw Object.assign(new Error(data.error || "Request failed"), {code: data.code});
        return data;
      })(),
      new Promise((_, reject) => {
        timer = setTimeout(() => {
          controller.abort();
          reject(new Error(options.method
            ? "Request timed out; outcome unknown. Check stored state before retrying."
            : "Loading timed out. Retry loading."));
        }, deadlineMs);
      })
    ]);
  } finally {
    clearTimeout(timer);
  }
}

function post(path, body, deadlineMs = 30000) {
  const options = {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)};
  return exchange(path, options, deadlineMs);
}

const SELECTION_FIELDS = ["selected_candidate_id", "custom_selected", "has_selection", "selected_text",
  "selection_version", "selected_tags"];

async function refreshAssets() {
  const started = {...localWrites};
  const fresh = await exchange("/api/assets");
  const wroteSince = id => (localWrites[id] || 0) !== (started[id] || 0);
  const merged = fresh.map(a => {
    const old = assets.find(o => o.asset_id === a.asset_id);
    if (!old || !wroteSince(a.asset_id)) return Object.assign(old || {}, a);
    // Take catalog updates, but keep the selection this page saved after the snapshot was requested.
    return Object.assign(old, a, Object.fromEntries(SELECTION_FIELDS.map(key => [key, old[key]])));
  });
  const kept = assets.filter(o => wroteSince(o.asset_id) && !fresh.some(a => a.asset_id === o.asset_id));
  assets = merged.concat(kept);
}

async function choose(assetId, operation) {
  if (pendingChoices.has(assetId)) return;
  pendingChoices.add(assetId);
  renderMain();
  updateProgress();
  try {
    if (uncertainChoices.has(assetId)) {
      await refreshAssets();
      uncertainChoices.delete(assetId);
    }
    await operation();
  } catch (err) {
    uncertainChoices.add(assetId);
    currentDraft(assets.find(a => a.asset_id === assetId)).error = String(err);
    try {
      await refreshAssets();
      uncertainChoices.delete(assetId);
    } catch (_) { /* A deliberate next action must reconcile before writing. */ }
  } finally {
    pendingChoices.delete(assetId);
    renderSidebar();
    if (activeAsset === assetId) renderMain();
    updateProgress();
  }
}

function esc(s) {
  const d = document.createElement("div");
  d.textContent = s;
  return d.innerHTML;
}

async function init() {
  try {
    await refreshAssets();
    renderSidebar();
    updateProgress();
    if (assets.length > 0) selectAsset(activeAsset || assets[0].asset_id);
  } catch (err) {
    alert(String(err));
  }
}

function withFocus(render) {
  const el = document.activeElement;
  let selector;
  if (el.id) selector = "#" + CSS.escape(el.id);
  else if (el.dataset.assetId) selector = `[data-asset-id="${CSS.escape(el.dataset.assetId)}"]`;
  else if (el.dataset.candidate) {
    selector = `.${el.classList[0]}[data-candidate="${CSS.escape(el.dataset.candidate)}"]`;
  }
  else if (el.dataset.tag) selector = `[data-tag="${CSS.escape(el.dataset.tag)}"]`;
  const start = el.selectionStart, end = el.selectionEnd, direction = el.selectionDirection;
  render();
  if (selector && !el.isConnected) {
    const next = document.querySelector(selector);
    if (next) {
      next.focus({preventScroll: true});
      if (typeof start === "number" && next.setSelectionRange) next.setSelectionRange(start, end, direction);
    }
  }
}

function renderSidebar() { withFocus(_renderSidebar); }
function renderMain() { withFocus(_renderMain); }

function committedEnter(event) {
  return event.key === "Enter" && !event.defaultPrevented && !event.isComposing && event.keyCode !== 229;
}

function _renderSidebar() {
  const sb = document.getElementById("sidebar");
  sb.innerHTML = "";
  for (const a of assets) {
    const div = document.createElement("button");
    div.type = "button";
    div.dataset.assetId = a.asset_id;
    div.setAttribute("aria-pressed", String(activeAsset === a.asset_id));
    div.className = "sidebar-item" + (activeAsset === a.asset_id ? " active" : "");
    const label = document.createElement("span");
    label.textContent = a.asset_id;
    div.appendChild(label);
    if (a.is_tag_asset) {
      const n = document.createElement("span");
      n.className = "check";
      n.textContent = `${(a.selected_tags || []).length}/${a.max_tags}`;
      div.appendChild(n);
    } else if (a.has_selection) {
      const chk = document.createElement("span");
      chk.className = "check";
      chk.innerHTML = "&#10003;";
      div.appendChild(chk);
    }
    div.onclick = () => selectAsset(a.asset_id);
    sb.appendChild(div);
  }
}

function selectAsset(assetId) {
  activeAsset = assetId;
  renderSidebar();
  renderMain();
}

function escAttr(s) {
  return esc(s).replace(/"/g, "&quot;");
}

function tagKey(tag) {
  return String(tag).trim().toLowerCase();
}

function renderTagMain(main, asset) {
  const aid = esc(asset.asset_id);
  const selected = asset.selected_tags || [];
  const selectedKeys = new Set(selected.map(tagKey));
  const atLimit = selected.length >= asset.max_tags;
  const poolKeys = new Set(asset.tag_pool.map(e => tagKey(e.tag)));
  let html = `<div class="asset-header">${aid} (${selected.length}/${asset.max_tags})</div>`;
  html += `<p class="tag-hint">Suggestions from ${asset.candidates.length} candidate(s), most proposed first.
    Click to toggle; at most ${asset.max_tags} entries.</p>`;
  html += `<div class="tag-toolbar">
    <input id="tag-input" placeholder="Add tag (comma-separated)">
    <button class="tag-btn" id="tag-add">Add</button>
    <button class="tag-btn" id="tag-top">Use top ${Math.min(asset.max_tags, asset.tag_pool.length)}</button>
    <button class="tag-btn" id="tag-clear">Clear</button>
  </div>`;
  html += '<div class="tag-pool">';
  const extras = selected.filter(t => !poolKeys.has(tagKey(t)));
  for (const t of extras) {
    html += `<button class="tag-chip on" data-tag="${escAttr(t)}">${esc(t)}</button>`;
  }
  for (const e of asset.tag_pool) {
    const on = selectedKeys.has(tagKey(e.tag));
    const disabled = !on && atLimit ? " disabled" : "";
    html += `<button class="tag-chip${on ? " on" : ""}" data-tag="${escAttr(e.tag)}"${disabled}>`
      + `${esc(e.tag)}<span class="count">&times;${e.count}</span></button>`;
  }
  html += "</div>";
  main.innerHTML = html;
  main.querySelectorAll(".tag-chip").forEach(btn => {
    btn.onclick = () => {
      const tag = btn.dataset.tag;
      const key = tagKey(tag);
      updateTags(asset, current => current.some(t => tagKey(t) === key)
        ? current.filter(t => tagKey(t) !== key)
        : [...current, tag]);
    };
  });
  const input = document.getElementById("tag-input");
  const add = () => {
    const extra = input.value.split(",").map(t => t.trim()).filter(Boolean);
    if (extra.length) updateTags(asset, current => [...current, ...extra]);
  };
  document.getElementById("tag-add").onclick = add;
  input.onkeydown = (ev) => { if (committedEnter(ev)) { ev.preventDefault(); add(); } };
  document.getElementById("tag-top").onclick = () =>
    updateTags(asset, () => asset.tag_pool.slice(0, asset.max_tags).map(e => e.tag));
  document.getElementById("tag-clear").onclick = () => updateTags(asset, () => []);
}

// Tag saves run one at a time and each computes its selection from the state the
// previous save left, so quick successive clicks never overwrite each other.
let tagQueue = Promise.resolve();

function updateTags(asset, compute) {
  tagQueue = tagQueue
    .then(() => saveTags(asset, compute(asset.selected_tags || [])))
    .catch(err => alert(err instanceof Error ? err.message : String(err)));
  return tagQueue;
}

async function saveTags(asset, tags) {
  const data = await post("/api/tags", {asset_id: asset.asset_id, tags});
  noteLocalWrite(asset.asset_id);
  asset.selected_tags = data.tags;
  asset.selected_candidate_id = null;
  renderSidebar();
  renderMain();
  updateProgress();
}

function _renderMain() {
  const main = document.getElementById("main");
  const asset = assets.find(a => a.asset_id === activeAsset);
  if (!asset) { main.innerHTML = ""; return; }
  if (asset.is_tag_asset) { renderTagMain(main, asset); return; }
  const aid = esc(asset.asset_id);
  let html = `<div class="asset-header">${aid}</div>`;
  html += '<div class="candidates-grid">';
  for (let i = 0; i < asset.candidates.length; i++) {
    const c = asset.candidates[i];
    const isSel = c.candidate_id === asset.selected_candidate_id;
    const cls = isSel ? "candidate-card selected" : "candidate-card";
    const cid = esc(c.candidate_id);
    html += `<div class="${cls}" id="card-${cid}">
      <div class="card-header">
        <span class="card-label">Candidate ${i + 1} (${esc(c.format)})${
          c.instruction ? ` · refined: ${esc(c.instruction)}` : ""}</span>
        <span class="card-actions">
          <button class="edit-btn" data-candidate="${cid}"
            title="Copy this candidate into the custom text editor">Edit</button>
          <button class="select-btn"
            data-asset="${aid}" data-candidate="${cid}" data-digest="${esc(c.candidate_digest)}"
            aria-disabled="${pendingChoices.has(asset.asset_id)}">
            ${isSel ? "Selected" : "Select"}
          </button>
        </span>
      </div>
      <div class="candidate-content">${c.content_html}</div>
    </div>`;
  }
  html += "</div>";
  html += renderCustomCard(asset);
  main.innerHTML = html;
  main.querySelectorAll(".select-btn").forEach(btn => {
    btn.onclick = () => handleSelect(
      btn.dataset.asset, btn.dataset.candidate, btn.dataset.digest
    );
  });
  main.querySelectorAll(".edit-btn").forEach(btn => {
    btn.onclick = () => startFromCandidate(asset, btn.dataset.candidate);
  });
  const textarea = document.getElementById("custom-text");
  textarea.oninput = () => {
    const draft = currentDraft(asset);
    draft.text = textarea.value;
    draft.revision++;
    draft.dirty = true;
  };
  const reload = document.getElementById("custom-reload");
  if (reload) reload.onclick = () => reloadSavedSelection(asset);
  document.getElementById("custom-save").onclick = () => handleSaveCustom(asset.asset_id);
  document.getElementById("custom-clear").onclick = () => {
    drafts[asset.asset_id] = {...currentDraft(asset), text: "", basedOn: null,
      revision: currentDraft(asset).revision + 1, dirty: true};
    renderMain();
  };
  const instruction = document.getElementById("refine-instruction");
  instruction.oninput = () => {
    currentDraft(asset).instruction = instruction.value;
  };
  instruction.onkeydown = (event) => {
    if (committedEnter(event)) { event.preventDefault(); handleRefine(asset.asset_id); }
  };
  document.getElementById("refine-source").onchange = (event) => {
    currentDraft(asset).refineSource = event.target.value;
  };
  document.getElementById("refine-btn").onclick = () => handleRefine(asset.asset_id);
}

function refineSourceOptions(asset, draft) {
  // Default source: the editor if it has text, else the selected candidate, else the first one.
  const fallback = draft.text.trim() ? "editor" : (asset.selected_candidate_id || asset.candidates[0]?.candidate_id);
  const chosen = draft.refineSource || fallback;
  let html = `<option value="editor"${chosen === "editor" ? " selected" : ""}>Custom text (editor)</option>`;
  asset.candidates.forEach((c, i) => {
    const sel = c.candidate_id === chosen ? " selected" : "";
    html += `<option value="${esc(c.candidate_id)}"${sel}>Candidate ${i + 1}</option>`;
  });
  return html;
}

async function handleRefine(assetId) {
  const asset = assets.find(a => a.asset_id === assetId);
  if (!asset || refining.has(assetId)) return;
  const draft = currentDraft(asset);
  draft.text = document.getElementById("custom-text").value;
  draft.instruction = document.getElementById("refine-instruction").value;
  draft.refineSource = document.getElementById("refine-source").value;
  const body = {asset_id: assetId, instruction: draft.instruction};
  if (draft.refineSource === "editor") body.text = draft.text;
  else body.candidate_id = draft.refineSource;

  refining.add(assetId);
  updateProgress();
  renderMain();
  let data;
  let ok = false;
  try {
    data = await post("/api/refine", body, REFINE_DEADLINE_MS);
    ok = true;
  } catch (err) {
    data = {error: String(err)};
    // The outcome may be unknown (deadline, network): show any candidate the
    // server published meanwhile instead of leaving it invisible.
    try { await refreshAssets(); } catch (_) { /* keep the refinement error */ }
  } finally {
    refining.delete(assetId);
    updateProgress();
  }
  if (ok) {
    asset.candidates.push(data.candidate);
    draft.refineSource = data.candidate.candidate_id;
    draft.refineStatus = `Added Candidate ${asset.candidates.length}. Select it, press "Edit", or refine it further.`;
  } else {
    draft.refineStatus = "";
    draft.error = data.error;
  }
  if (activeAsset === assetId) renderMain();
}

function currentDraft(asset) {
  if (!drafts[asset.asset_id]) {
    drafts[asset.asset_id] = {text: asset.custom_selected ? (asset.selected_text || "").trimEnd() : "",
      version: asset.selection_version, basedOn: null, revision: 0, dirty: false};
  }
  return drafts[asset.asset_id];
}

async function reloadSavedSelection(asset) {
  const submittedRevision = currentDraft(asset).revision;
  await choose(asset.asset_id, async () => {
    await refreshAssets();
    const draft = currentDraft(asset);
    if (draft.revision !== submittedRevision) return;
    if (!assets.includes(asset)) throw new Error("Asset is no longer available.");
    Object.assign(draft, {text: (asset.selected_text || "").trimEnd(), version: asset.selection_version,
      basedOn: asset.selected_candidate_id, dirty: false, conflict: false, error: "", revision: draft.revision + 1});
  });
}

function editableText(asset, candidate) {
  if (asset.selection_format !== "plain") return candidate.content.trimEnd();
  // Plain selections carry only the value: drop markdown headings and blank lines.
  const lines = candidate.content.split("\\n").map(l => l.trim()).filter(l => l && !l.startsWith("#"));
  return lines.join(SINGLE_LINE_ASSETS.has(asset.asset_id) ? " " : "\\n");
}

function startFromCandidate(asset, candidateId) {
  const c = asset.candidates.find(item => item.candidate_id === candidateId);
  if (!c) return;
  drafts[asset.asset_id] = {...currentDraft(asset), text: editableText(asset, c), basedOn: candidateId,
    revision: currentDraft(asset).revision + 1, dirty: true};
  renderMain();
  const textarea = document.getElementById("custom-text");
  textarea.focus();
  textarea.scrollIntoView({block: "center"});
}

function renderCustomCard(asset) {
  const draft = currentDraft(asset);
  const cls = asset.custom_selected ? "candidate-card custom-card selected" : "candidate-card custom-card";
  const multiline = SINGLE_LINE_ASSETS.has(asset.asset_id) ? "" : " multiline";
  let hint = `Write your own ${esc(asset.asset_id)} or press "Edit" on a candidate to start from it. ` +
    `Saved as ${esc(asset.selection_format)} text.`;
  if (asset.asset_id === "slug") hint += " Slugs use lowercase letters, digits and hyphens (e.g. python-3-15).";
  const busy = refining.has(asset.asset_id);
  const status = busy ? "Refining with the drafter agent… this can take a minute." : (draft.refineStatus || "");
  const error = draft.error || "";
  draft.error = "";
  return `<div class="${cls}">
    <div class="card-header">
      <span class="card-label">Custom text${asset.custom_selected ? " (current selection)" : ""}
        ${draft.dirty ? " · unsaved" : ""}</span>
      <span class="card-actions">
        ${draft.conflict ? '<button id="custom-reload">Replace draft with saved text</button>' : ""}
        <button class="edit-btn" id="custom-clear">Clear</button>
        <button class="select-btn" id="custom-save" aria-disabled="${pendingChoices.has(asset.asset_id)}">
          ${asset.custom_selected ? "Save" : "Use custom text"}</button>
      </span>
    </div>
    <p class="custom-hint">${hint}</p>
    <textarea id="custom-text" class="${multiline.trim()}" spellcheck="true">${esc(draft.text)}</textarea>
    <div class="refine-row">
      <select id="refine-source" title="Text to refine">${refineSourceOptions(asset, draft)}</select>
      <input id="refine-instruction" type="text" value="${esc(draft.instruction || "").replace(/"/g, "&quot;")}"
        placeholder="Instruction for the drafter, e.g. kürzer, ohne Emojis, Slug nur python-315">
      <button class="select-btn" id="refine-btn"${busy ? " disabled" : ""}>Refine</button>
    </div>
    <p class="custom-hint" id="refine-status">${esc(status)}</p>
    <div class="custom-error" id="custom-error">${esc(error)}</div>
  </div>`;
}

async function handleSaveCustom(assetId) {
  const asset = assets.find(a => a.asset_id === assetId);
  if (!asset || pendingChoices.has(assetId)) return;
  const draft = currentDraft(asset);
  draft.text = document.getElementById("custom-text").value;
  const submitted = {text: draft.text, basedOn: draft.basedOn, revision: draft.revision, version: draft.version};
  await choose(assetId, async () => {
    let data;
    try {
      data = await post("/api/select-custom", {
        asset_id: assetId, text: submitted.text, based_on_candidate_id: submitted.basedOn,
        selection_version: submitted.version
      });
    } catch (err) {
      if (err.code === "selection_changed") currentDraft(asset).conflict = true;
      throw err;
    }
    noteLocalWrite(assetId);
    asset.selection_version = data.selection_version;
    asset.selected_candidate_id = null;
    asset.custom_selected = true;
    asset.has_selection = true;
    asset.selected_text = data.text;
    const current = currentDraft(asset);
    current.version = data.selection_version;
    current.conflict = false;
    if (current.revision === submitted.revision && current.text === submitted.text) {
      drafts[assetId] = {...current, text: data.text.trimEnd(), basedOn: null, dirty: false};
    }
  });
}

async function handleSelect(assetId, candidateId, candidateDigest) {
  // The digest names the copy this card rendered; the server refuses a newer one.
  await choose(assetId, async () => {
    const data = await post("/api/select", {asset_id: assetId, candidate_id: candidateId,
      candidate_digest: candidateDigest});
    const asset = assets.find(a => a.asset_id === assetId);
    noteLocalWrite(assetId);
    if (asset) {
      Object.assign(asset, {selected_candidate_id: candidateId, custom_selected: false, has_selection: true,
        selected_text: data.selected_text, selection_version: data.selection_version});
      const draft = currentDraft(asset);
      if (!draft.dirty) Object.assign(draft, {text: "", basedOn: null, version: data.selection_version});
    }
  });
}

function updateProgress() {
  // Tag assets are curated by toggling tags and never block Done.
  const required = assets.filter(a => !a.is_tag_asset);
  const done = required.filter(a => a.has_selection).length;
  document.getElementById("progress").textContent = `${done}/${required.length} selected`;
  document.getElementById("done-btn").disabled =
    done < required.length || refining.size > 0 || pendingChoices.size > 0;
  if (refining.size) document.getElementById("progress").textContent += " · refinement pending";
}

async function handleDone() {
  try {
    await tagQueue;
    if (refining.size || pendingChoices.size) return;
    await post("/api/done", {});
    const s = "display:flex;align-items:center;justify-content:center;";
    document.body.innerHTML = `<div style='${s}height:100vh;font-size:1.5rem;color:#16a34a'>All done!</div>`;
  } catch (err) {
    alert(String(err));
    updateProgress();
  }
}

init();
</script>
</body>
</html>"""
