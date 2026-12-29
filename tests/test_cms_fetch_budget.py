from __future__ import annotations

import gzip
import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from podcast_pipeline import cms_examples
from podcast_pipeline.entrypoints.cli import app
from tests.cms_support import mock_cms_pages
from tests.session_support import HANG_GUARD_SECONDS

_REDIRECTS = {
    "/redirect-large": "/list",
    "/redirect-compressed": "/list",
    "/redirect-loop": "/redirect-loop",
}
# Far more than socket buffers hold: only a client that reads the whole body lets the server send all of it.
_LARGE_CHUNKS = 1024
_LARGE_BYTES = _LARGE_CHUNKS * 65536
_DRIP_TIMEOUT_SECONDS = 1.0
_released = threading.Event()  # Set when a test ends: the answers that a client must not wait for.


def _send_redirect(handler: BaseHTTPRequestHandler, path: str, sent: dict[str, int]) -> None:
    handler.send_response(302)
    handler.send_header("Location", _REDIRECTS[path])
    if path == "/redirect-compressed":
        handler.send_header("Content-Encoding", "gzip")
    handler.end_headers()
    sent[path] = 0
    try:
        if path == "/redirect-compressed":
            handler.wfile.write(gzip.compress(b"x" * (9 * 1024 * 1024)))
        elif path == "/redirect-large":
            for _ in range(_LARGE_CHUNKS):
                handler.wfile.write(b"x" * 65536)
                handler.wfile.flush()
                sent[path] += 65536
    except (BrokenPipeError, ConnectionResetError):
        pass


def _send_body(handler: BaseHTTPRequestHandler, path: str, sent: dict[str, int]) -> None:
    item = {"id": 42, "title": "Episode", "description": "<p>Notes</p>"}
    if path in {"/large", "/error"}:
        for _ in range(_LARGE_CHUNKS):
            handler.wfile.write(b"x" * 65536)
            handler.wfile.flush()
            sent[path] += 65536
    elif path == "/stall":
        handler.wfile.write(b"[")
        handler.wfile.flush()
        _released.wait(HANG_GUARD_SECONDS)
    elif path == "/drip":
        started = time.monotonic()
        while time.monotonic() - started < 1.1 * _DRIP_TIMEOUT_SECONDS:
            time.sleep(0.03)
            handler.wfile.write(b" ")
            handler.wfile.flush()
        handler.wfile.write(json.dumps([item]).encode())
    else:
        payload: object = [item, item] if path == "/list" else {"items": [item, item]}
        body = json.dumps(payload).encode()
        if path == "/compressed":
            body = gzip.compress(body)
        elif path == "/invalid":
            body = b"not JSON"
        handler.wfile.write(body)


@pytest.fixture
def cms_server() -> Iterator[tuple[str, dict[str, int]]]:
    sent: dict[str, int] = {}
    _released.clear()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            path = self.path.split("?")[0]
            if path == "/headers":
                _released.wait(HANG_GUARD_SECONDS)
            status = 500 if path == "/error" else 200
            if path in _REDIRECTS:
                _send_redirect(self, path, sent)
                return
            self.send_response(status)
            if path == "/compressed":
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            sent[path] = 0
            try:
                _send_body(self, path, sent)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", sent
    finally:
        _released.set()
        server.shutdown()
        server.server_close()
        thread.join(HANG_GUARD_SECONDS)


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("large", "byte limit"),
        ("error", "HTTP 500"),
        ("headers", "timeout"),
        ("stall", "timeout"),
        ("compressed", "Content-Encoding"),
        ("invalid", "invalid JSON"),
        ("redirect-loop", "redirected more than"),
    ],
)
def test_cms_fetch_failure_preserves_export(
    cms_server: tuple[str, dict[str, int]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    message: str,
) -> None:
    url, sent = cms_server
    monkeypatch.setattr(cms_examples, "_MAX_CMS_RESPONSE_BYTES", 128 * 1024, raising=False)
    output = tmp_path / "examples.jsonl"
    output.write_bytes(b"existing corpus\n")
    result = CliRunner().invoke(
        app,
        [
            "cms-examples",
            "--api-url",
            f"{url}/{path}",
            "--output",
            str(output),
            "--limit",
            "1",
            "--timeout-seconds",
            "0.3" if message == "timeout" else str(HANG_GUARD_SECONDS),
        ],
    )
    assert result.exit_code != 0
    assert message in result.output
    assert output.read_bytes() == b"existing corpus\n"
    assert list(tmp_path.iterdir()) == [output]
    if path in {"large", "error"}:
        assert sent[f"/{path}"] < _LARGE_BYTES


@pytest.mark.parametrize("path", ["list", "wagtail"])
def test_cms_fetch_small_response_and_local_limit(cms_server: tuple[str, dict[str, int]], path: str) -> None:
    url, _ = cms_server
    examples = cms_examples.fetch_cms_examples(api_url=f"{url}/{path}", limit=1)
    assert len(examples) == 1
    assert examples[0].page_id == "42"


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("nan"), float("inf")])
def test_cms_fetch_requires_finite_positive_deadline(timeout: float) -> None:
    with pytest.raises(cms_examples.CmsExamplesError, match="finite"):
        cms_examples.fetch_cms_examples(api_url="https://invalid.example", limit=1, timeout_seconds=timeout)


@pytest.mark.parametrize("path", ["redirect-large", "redirect-compressed"])
def test_cms_fetch_follows_redirect_without_reading_its_body(
    cms_server: tuple[str, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    url, sent = cms_server
    monkeypatch.setattr(cms_examples, "_MAX_CMS_RESPONSE_BYTES", 128 * 1024)

    def eager_read(self: httpx.Response) -> bytes:
        raise AssertionError("response body must only be read through the bounded stream")

    monkeypatch.setattr(httpx.Response, "read", eager_read)
    examples = cms_examples.fetch_cms_examples(api_url=f"{url}/{path}", limit=1, timeout_seconds=HANG_GUARD_SECONDS)
    assert len(examples) == 1
    assert examples[0].page_id == "42"
    if path == "redirect-large":
        assert sent[f"/{path}"] < _LARGE_BYTES


def test_cms_fetch_timeout_is_per_read_not_whole_request(cms_server: tuple[str, dict[str, int]]) -> None:
    # Documented limit: a slow drip inside the byte limit is not cut off by the timeout.
    url, _ = cms_server
    examples = cms_examples.fetch_cms_examples(api_url=f"{url}/drip", limit=1, timeout_seconds=_DRIP_TIMEOUT_SECONDS)
    assert len(examples) == 1


@pytest.mark.parametrize(
    "query",
    [
        "",
        "?limit=99",
        "?type=podcast.EpisodePage&tag=AI&tag=Tech&search=C%2B%2B&empty=",
        "?type=podcast.EpisodePage&limit=99&limit=100",
    ],
)
def test_cms_fetch_preserves_query_and_overrides_url_limit(monkeypatch: pytest.MonkeyPatch, query: str) -> None:
    requests: list[httpx.Request] = []
    item = {"id": 42, "title": "Episode", "description": "<p>Notes</p>"}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps([item, item]).encode()))

    client_class = httpx.Client

    def client(*, follow_redirects: bool, timeout: httpx.Timeout) -> httpx.Client:
        return client_class(follow_redirects=follow_redirects, timeout=timeout, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(cms_examples.httpx, "Client", client)
    api_url = f"https://cms.example/api/{query}"
    examples = cms_examples.fetch_cms_examples(api_url=api_url, limit=1)

    assert len(requests) == 1
    expected_filters = [(key, value) for key, value in httpx.URL(api_url).params.multi_items() if key != "limit"]
    actual_filters = [(key, value) for key, value in requests[0].url.params.multi_items() if key != "limit"]
    assert actual_filters == expected_filters
    assert requests[0].url.params.get_list("limit") == ["1"]
    assert len(examples) == 1
    assert examples[0].api_url == "https://cms.example/api"


def test_cli_replaces_skipped_items_from_following_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [
        {"meta": {"total_count": 20}, "items": [{"title": "No content"}, {"description": "No title"}]},
        {"meta": {"total_count": 20}, "items": [{"title": t, "notes": t} for t in ("Second", "First")]},
    ]
    requests = mock_cms_pages(monkeypatch, pages)
    output = tmp_path / "examples.jsonl"
    result = CliRunner().invoke(
        app,
        [
            "cms-examples",
            "--api-url",
            "https://cms.example/?tag=x&tag=y&offset=3",
            "--description-field",
            "notes",
            "--limit",
            "2",
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    assert [json.loads(line)["title"] for line in output.read_text().splitlines()] == ["Second", "First"]
    assert [url.params["offset"] for url in requests] == ["3", "5"]
    assert all(url.params.get_list("tag") == ["x", "y"] for url in requests)


@pytest.mark.parametrize("end", ["empty", "total", "repeat"])
def test_short_pages_end_with_partial_results(monkeypatch: pytest.MonkeyPatch, end: str) -> None:
    item = {"title": "Only", "description": "ok"}
    pages = [
        {"meta": {"total_count": 50}, "items": [item]},
        {"meta": {"total_count": 2 if end == "total" else 50}, "items": [] if end == "empty" else [{}]},
    ]
    if end == "repeat":
        pages.append({"meta": {"total_count": 49}, "items": [item]})
    requests = mock_cms_pages(monkeypatch, pages)
    examples = cms_examples.fetch_cms_examples(api_url="https://cms.example/", limit=5)
    assert [example.title for example in examples] == ["Only"]
    assert [url.params.get("offset") for url in requests] == [None, "1", "2"][: len(pages)]


@pytest.mark.parametrize("budget", ["pages", "bytes"])
def test_pagination_budget_failure_preserves_corpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: str
) -> None:
    page = {"meta": {"total_count": 50}, "items": [{"title": "Only", "description": "ok"}]}
    if budget == "pages":
        monkeypatch.setattr(cms_examples, "_MAX_CMS_PAGES", 1)
    else:
        monkeypatch.setattr(cms_examples, "_MAX_CMS_RESPONSE_BYTES", len(json.dumps(page)) + 1)
    requests = mock_cms_pages(monkeypatch, [page, page])
    output = tmp_path / "examples.jsonl"
    output.write_bytes(b"old corpus")
    result = CliRunner().invoke(app, ["cms-examples", "--api-url", "https://cms.example/", "--output", str(output)])
    assert result.exit_code == 2
    assert ("page limit" if budget == "pages" else "byte limit") in result.output
    assert len(requests) == (1 if budget == "pages" else 2)
    assert output.read_bytes() == b"old corpus"


@pytest.mark.parametrize(
    ("source", "target", "userinfo"),
    [
        ("cms.example", "cms.example", ""),
        ("cms.example", "cms.example", ":@"),
        ("cms.example", "cms.example", "user:test@"),
        ("cms.example", "cdn.cms.example", "user:test@"),
        ("cms", "cms.local", ""),
    ],
)
def test_pagination_continues_at_redirect_target_with_effective_offset(
    monkeypatch: pytest.MonkeyPatch, source: str, target: str, userinfo: str
) -> None:
    requests: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        if request.url.path == "/alias":
            return httpx.Response(
                302,
                headers={
                    "Location": f"https://{target}/pages?offset=1&offset=4&tag=x&limit=1",
                    "Set-Cookie": "page_session=test; Path=/pages",
                },
            )
        assert ("authorization" in request.headers) == (userinfo == "user:test@" and target == source)
        assert ("page_session=test" in request.headers.get("cookie", "")) == (target == source)
        assert request.url.params["limit"] == "1"
        offset = request.url.params.get_list("offset")[-1]
        item = {"title": offset, "description": "Notes"}
        page = {"meta": {"total_count": 6}, "items": [item]}
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(page).encode()))

    client_class = httpx.Client
    monkeypatch.setattr(
        cms_examples.httpx, "Client", lambda **kw: client_class(**kw, transport=httpx.MockTransport(handler))
    )
    examples = cms_examples.fetch_cms_examples(api_url=f"https://{userinfo}{source}/alias?filter=y", limit=2)
    assert [example.title for example in examples] == ["4", "5"]
    assert [url.path for url in requests] == ["/alias", "/pages", "/pages"]
    assert requests[-1].params.get_list("offset") == ["5"]
    assert requests[-1].params["tag"] == "x"
    assert "filter" not in requests[-1].params
    assert all(example.api_url == f"https://{source}/alias" for example in examples)


def test_redirect_shares_explicit_domain_cookie_with_subdomain(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "cms.example":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://cdn.cms.example/pages",
                    "Set-Cookie": "shared=test; Domain=cms.example; Path=/; Secure",
                },
            )
        assert request.headers.get("cookie") == "shared=test"
        return httpx.Response(200, stream=httpx.ByteStream(b'[{"title":"Episode","description":"Notes"}]'))

    client_class = httpx.Client
    monkeypatch.setattr(
        cms_examples.httpx, "Client", lambda **kw: client_class(**kw, transport=httpx.MockTransport(handler))
    )
    examples = cms_examples.fetch_cms_examples(api_url="https://cms.example/alias", limit=1)
    assert [example.title for example in examples] == ["Episode"]


def test_schemeless_cms_url_has_content_free_error(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        app,
        [
            "cms-examples",
            "--api-url",
            "cms.example/pages?token=private-test-value",
            "--output",
            str(tmp_path / "out.jsonl"),
        ],
    )
    assert result.exit_code == 2
    assert "absolute HTTP or HTTPS URL" in result.output
    assert "private-test-value" not in result.output
