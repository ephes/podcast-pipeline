from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from typing import Any

import httpx

from podcast_pipeline.example_corpus import write_example_corpus
from podcast_pipeline.rss_examples import normalize_html, normalize_text


class CmsExamplesError(RuntimeError):
    pass


def safe_cms_url(value: str, *, source: bool = False) -> str:
    """Keep URL provenance without transport credentials, queries or fragments."""
    try:
        url = httpx.URL(value)
        raw_path = url.raw_path.split(b"?", 1)[0]
        if source:
            raw_path = raw_path.rstrip(b"/")
        return str(url.copy_with(username="", password="", query=None, fragment=None, raw_path=raw_path))
    except (httpx.InvalidURL, ValueError) as exc:
        raise CmsExamplesError("Invalid CMS provenance URL.") from exc


# Privacy first: a stem anywhere in the normalized name (accesstoken, clientsecret,
# jsessionid, X-Amz-Credential) or a short credential word as a whole name part.
_CREDENTIAL_QUERY_STEMS = (
    "token", "secret", "passw", "pwd", "apikey", "privatekey", "secretkey", "accesskey", "signingkey",
    "sessionkey", "authkey", "clientkey", "accountkey", "masterkey", "licensekey", "encryptionkey",
    "signature", "sessionid", "sessid", "credential", "jwt", "oauth", "bearer", "authorization",
)  # fmt: skip
_CREDENTIAL_QUERY_PARTS = frozenset({"key", "sig", "auth", "sid", "pass", "session"})


def _is_credential_query_name(name: str) -> bool:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)  # accessToken -> access_Token
    parts = [part for part in re.split(r"[^a-z0-9]+", spaced.lower()) if part]
    normalized = "".join(parts)
    return any(stem in normalized for stem in _CREDENTIAL_QUERY_STEMS) or any(
        part in _CREDENTIAL_QUERY_PARTS for part in parts
    )


def public_cms_link(value: str) -> str | None:
    """Public episode link without userinfo, fragment or credential-like query parameters.

    Ordinary query parameters stay: they can be the only thing that identifies an
    episode (e.g. ``/?p=123``). An unparseable link is dropped, not fatal.
    """
    try:
        url = httpx.URL(value)
        params = [(name, item) for name, item in url.params.multi_items() if not _is_credential_query_name(name)]
        if params:
            return str(url.copy_with(username="", password="", fragment=None, params=params))
        return str(url.copy_with(username="", password="", fragment=None, query=None))
    except (httpx.InvalidURL, ValueError, TypeError):
        return None


@dataclass(frozen=True)
class CmsFieldMapping:
    title: str = "title"
    summary: str | None = "summary"
    description: str | None = "description"
    shownotes: str | None = "shownotes"
    tags: str | None = "tags"
    link: str | None = "url"
    slug: str | None = "slug"
    published: str | None = "first_published_at"
    page_id: str | None = "id"


@dataclass(frozen=True)
class CmsEpisodeExample:
    title: str
    description_html: str | None
    shownotes_html: str | None
    tags: tuple[str, ...]
    summary: str | None
    link: str | None
    slug: str | None
    published: str | None
    page_id: str | None
    api_url: str

    def example_id(self) -> str:
        source = safe_cms_url(self.api_url, source=True)
        seed = json.dumps(
            [source, self.page_id or (public_cms_link(self.link) if self.link else None) or self.title],
            ensure_ascii=False,
        )
        digest = sha256(seed.encode()).hexdigest()[:12]
        return f"cms_{digest}"

    def build_input_text(self) -> str:
        parts = [f"Title: {self.title}"]
        if self.summary:
            parts.append(f"Summary: {self.summary}")
        return "\n".join(parts)

    def build_output_text(self) -> str:
        if self.description_html:
            return self.description_html
        if self.shownotes_html:
            return self.shownotes_html
        return ""

    def to_record(self) -> dict[str, Any]:
        return {
            "version": 1,
            "source": "cms",
            "example_id": self.example_id(),
            "input": self.build_input_text(),
            "output": self.build_output_text(),
            "title": self.title,
            "summary": self.summary,
            "link": public_cms_link(self.link) if self.link else None,
            "slug": self.slug,
            "published": self.published,
            "tags": list(self.tags),
            "description_html": self.description_html,
            "shownotes_html": self.shownotes_html,
            "api_url": safe_cms_url(self.api_url, source=True),
            "page_id": self.page_id,
        }


_TAG_SPLIT_RE = re.compile(r"[;,]")
_MAX_CMS_RESPONSE_BYTES = 8 * 1024 * 1024
_MAX_CMS_REDIRECTS = 5
_MAX_CMS_PAGES = 100


def fetch_cms_examples(
    *,
    api_url: str,
    limit: int,
    timeout_seconds: float = 20.0,
    fields: CmsFieldMapping | None = None,
) -> list[CmsEpisodeExample]:
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise CmsExamplesError("CMS timeout must be finite and > 0.")

    try:
        with httpx.Client(follow_redirects=False, timeout=httpx.Timeout(timeout_seconds)) as client:
            return _fetch_pages(client, api_url, limit, fields or CmsFieldMapping())
    except httpx.TimeoutException as exc:
        raise CmsExamplesError("CMS API request exceeded its timeout.") from exc
    except (httpx.RequestError, httpx.InvalidURL) as exc:
        raise CmsExamplesError("Failed to fetch CMS API.") from exc


def _fetch_pages(client: httpx.Client, api_url: str, limit: int, mapping: CmsFieldMapping) -> list[CmsEpisodeExample]:
    examples: dict[str, CmsEpisodeExample] = {}
    remaining_bytes = _MAX_CMS_RESPONSE_BYTES
    seen_pages: set[bytes] = set()
    cookie_jars: dict[str, CookieJar] = {}
    headers = {"Accept-Encoding": "identity"}
    request = client.build_request("GET", httpx.URL(api_url).copy_set_param("limit", limit), headers=headers)
    for _ in range(_MAX_CMS_PAGES):
        body, effective_request = _read_cms_response(client, request, remaining_bytes, cookie_jars)
        remaining_bytes -= len(body)
        payload = _decode_cms_json(body)
        items = _extract_items(payload)
        if not items:
            break

        next_url = _next_page_url(effective_request.url, payload, len(items))
        if seen_pages or next_url is not None:
            digest = sha256(json.dumps(items, sort_keys=True).encode()).digest()
            if digest in seen_pages:
                break
            seen_pages.add(digest)

        page = _parse_items(items, api_url=api_url, fields=mapping)
        _collect_unique_examples(page, examples, limit)
        if len(examples) == limit or next_url is None:
            break
        request = client.build_request("GET", next_url, headers=headers)
        # next_url changes only the offset on the effective request's origin.
        if "Authorization" in effective_request.headers:
            request.headers["Authorization"] = effective_request.headers["Authorization"]
    else:
        raise CmsExamplesError(f"CMS API pagination exceeds the {_MAX_CMS_PAGES}-page limit.")

    if not examples:
        raise CmsExamplesError("CMS API returned no usable episodes.")
    return list(examples.values())


def _collect_unique_examples(
    page: Iterator[CmsEpisodeExample], examples: dict[str, CmsEpisodeExample], limit: int
) -> None:
    for example in page:
        example_id = example.example_id()
        previous = examples.setdefault(example_id, example)
        if previous != example:
            raise CmsExamplesError(f"Conflicting CMS records for example ID {example_id}.")
        if len(examples) == limit:
            break


def _next_page_url(url: httpx.URL, payload: Any, item_count: int) -> str | None:
    meta = payload.get("meta") if isinstance(payload, dict) else None
    total = meta.get("total_count") if isinstance(meta, dict) else None
    if type(total) is not int or total < 0:
        return None
    try:
        offsets = url.params.get_list("offset")
        offset = int(offsets[-1]) if offsets else 0
    except ValueError:
        return None
    next_offset = offset + item_count
    if offset < 0 or next_offset >= total:
        return None
    return str(url.copy_set_param("offset", next_offset))


def parse_cms_examples(
    payload: Any,
    *,
    api_url: str,
    limit: int,
    fields: CmsFieldMapping | None = None,
) -> list[CmsEpisodeExample]:
    if limit < 1:
        raise ValueError("limit must be >= 1")
    items = _parse_items(_extract_items(payload), api_url=api_url, fields=fields or CmsFieldMapping())
    examples = []
    for example in items:
        examples.append(example)
        if len(examples) == limit:
            break
    if not examples:
        raise CmsExamplesError("CMS API returned no usable episodes.")
    return examples


def _parse_items(items: list[Any], *, api_url: str, fields: CmsFieldMapping) -> Iterator[CmsEpisodeExample]:
    for item in items:
        if not isinstance(item, Mapping):
            continue
        example = _parse_item(item, api_url=api_url, fields=fields)
        if example is not None:
            yield example


def write_cms_examples_jsonl(
    *,
    examples: Sequence[CmsEpisodeExample],
    output_path: Path,
) -> None:
    write_example_corpus((example.to_record() for example in examples), output_path, error_type=CmsExamplesError)


def _decode_cms_json(body: bytes) -> Any:
    try:
        payload = json.loads(body, object_pairs_hook=_unique_cms_members)
        _check_cms_depth(payload)
        return payload
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise CmsExamplesError("CMS API returned invalid JSON.") from exc


def _unique_cms_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def _check_cms_depth(payload: Any) -> None:
    pending = [(payload, 0)]
    while pending:
        value, depth = pending.pop()
        if isinstance(value, (dict, list)):
            if depth >= 64:
                raise ValueError("CMS JSON depth limit")
            children = value.values() if isinstance(value, dict) else value
            pending.extend((child, depth + 1) for child in children)


def _read_cms_response(
    client: httpx.Client, request: httpx.Request, byte_limit: int, cookie_jars: dict[str, CookieJar]
) -> tuple[bytes, httpx.Request]:
    # Automatic redirects would read intermediate bodies outside the fetch budget.
    for _ in range(_MAX_CMS_REDIRECTS + 1):
        url = request.url
        if url.scheme not in {"https", "http"} or not url.host:
            raise CmsExamplesError("CMS API requires an absolute HTTP or HTTPS URL.")
        auth = httpx.BasicAuth(url.username, url.password) if url.username or url.password else None
        if url.userinfo:
            request.url = url.copy_with(username="", password="")
        # CookieJar aliases a single-label host to <host>.local. Isolate those
        # hosts, while fully qualified names share standard Domain cookies.
        scope = url.host if "." not in url.host else ""
        if scope not in cookie_jars:
            policy = DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain)
            cookie_jars[scope] = CookieJar(policy)
        client.cookies = cookie_jars[scope]
        request.headers.pop("Cookie", None)
        client.cookies.set_cookie_header(request)
        response = client.send(request, stream=True, auth=auth)
        try:
            if response.next_request is None:
                return _read_bounded_body(response, byte_limit), response.request
            request = response.next_request
        finally:
            response.close()
    raise CmsExamplesError(f"CMS API redirected more than {_MAX_CMS_REDIRECTS} times.")


def _read_bounded_body(response: httpx.Response, byte_limit: int) -> bytes:
    if response.status_code >= 400:
        raise CmsExamplesError(f"CMS API request failed with HTTP {response.status_code}.")
    # Refuse unsolicited compression instead of expanding an unbounded
    # compressed chunk before the byte limit can be checked.
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise CmsExamplesError("CMS API returned unsupported Content-Encoding; request uncompressed JSON.")
    body = bytearray()
    for chunk in response.iter_raw(chunk_size=64 * 1024):
        if len(body) + len(chunk) > byte_limit:
            raise CmsExamplesError("CMS API fetch exceeds the 8 MiB byte limit.")
        body.extend(chunk)
    return bytes(body)


def _extract_items(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, Mapping):
        for key in ("items", "results", "pages"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    raise CmsExamplesError("CMS API response missing items list.")


def _parse_item(
    item: Mapping[str, Any],
    *,
    api_url: str,
    fields: CmsFieldMapping,
) -> CmsEpisodeExample | None:
    title = _coerce_text(_extract_field(item, fields.title))
    if not title:
        return None

    description = _coerce_html(_extract_field(item, fields.description))
    shownotes = _coerce_html(_extract_field(item, fields.shownotes))
    tags = _coerce_tags(_extract_field(item, fields.tags))
    summary = _coerce_text(_extract_field(item, fields.summary))
    link = _coerce_text(_extract_field(item, fields.link))
    if link is None:
        link = _coerce_text(
            _extract_meta(item, "html_url") or _extract_meta(item, "url") or _extract_meta(item, "detail_url")
        )
    slug = _coerce_text(_extract_field(item, fields.slug))
    if slug is None:
        slug = _coerce_text(_extract_meta(item, "slug"))
    published = _coerce_text(_extract_field(item, fields.published))
    if published is None:
        published = _coerce_text(_extract_meta(item, "first_published_at") or _extract_meta(item, "published_at"))
    page_id = _coerce_id(_extract_field(item, fields.page_id))

    if not description and not shownotes:
        return None

    return CmsEpisodeExample(
        title=title,
        description_html=description,
        shownotes_html=shownotes,
        tags=tags,
        summary=summary,
        link=public_cms_link(link) if link else None,
        slug=slug,
        published=published,
        page_id=page_id,
        api_url=safe_cms_url(api_url, source=True),
    )


def _extract_field(item: Mapping[str, Any], field: str | None) -> Any:
    if not field:
        return None
    current: Any = item
    for part in field.split("."):
        if not isinstance(current, Mapping):
            return None
        current = current.get(part)
    return current


def _extract_meta(item: Mapping[str, Any], field: str) -> Any:
    meta = item.get("meta")
    if not isinstance(meta, Mapping):
        return None
    return meta.get(field)


def _coerce_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = normalize_text(value)
        return text or None
    if isinstance(value, Mapping):
        nested = value.get("value") or value.get("text") or value.get("html")
        return _coerce_text(nested)
    return normalize_text(str(value)) or None


def _coerce_html(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        html_value = normalize_html(value)
        return html_value or None
    if isinstance(value, Mapping):
        nested = value.get("html") or value.get("value")
        return _coerce_html(nested)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        parts = [_coerce_html(item) for item in value]
        combined = "\n\n".join(part for part in parts if part)
        return normalize_html(combined) if combined else None
    return normalize_html(str(value)) or None


def _coerce_id(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if type(value) is int:
        return str(value)
    return None


def _coerce_tags(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = _TAG_SPLIT_RE.split(value)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        items = [_coerce_tag(item) for item in value]
    elif isinstance(value, Mapping):
        items = [_coerce_tag(value)]
    else:
        items = [str(value)]

    cleaned = []
    for item in items:
        if not item:
            continue
        text = normalize_text(item)
        if text:
            cleaned.append(text)

    seen: set[str] = set()
    deduped: list[str] = []
    for item in cleaned:
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return tuple(deduped)


def _coerce_tag(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        for key in ("name", "title", "slug"):
            nested = value.get(key)
            if isinstance(nested, str) and nested.strip():
                return nested
    return str(value)
