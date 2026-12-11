from __future__ import annotations

import json
from collections.abc import Sequence

import httpx
import pytest

from podcast_pipeline import cms_examples


def mock_cms_pages(monkeypatch: pytest.MonkeyPatch, pages: Sequence[object]) -> list[httpx.URL]:
    requests: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(pages[len(requests) - 1]).encode()))

    client_class = httpx.Client
    monkeypatch.setattr(
        cms_examples.httpx, "Client", lambda **kw: client_class(**kw, transport=httpx.MockTransport(handler))
    )
    return requests
