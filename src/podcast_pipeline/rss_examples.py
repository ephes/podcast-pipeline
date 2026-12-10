from __future__ import annotations

import asyncio
import codecs
import html
import json
import math
import os
import re
import stat
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx
from parsec_html import HTMLParser, Node, xml

from podcast_pipeline.example_corpus import MAX_CORPUS_BYTES, write_example_corpus


class RssExamplesError(RuntimeError):
    pass


@dataclass(frozen=True)
class RssEpisodeExample:
    title: str
    description_html: str
    summary: str | None
    link: str | None
    guid: str | None
    published: str | None
    feed_url: str
    keywords: tuple[str, ...] = ()

    def example_id(self) -> str:
        seed = json.dumps([safe_rss_source(self.feed_url), self.guid or self.link or self.title], ensure_ascii=False)
        digest = sha256(seed.encode()).hexdigest()[:12]
        return f"rss_{digest}"

    def build_input_text(self) -> str:
        parts = [f"Title: {self.title}"]
        if self.summary:
            parts.append(f"Summary: {self.summary}")
        return "\n".join(parts)

    def to_record(self) -> dict[str, Any]:
        return {
            "version": 1,
            "source": "rss",
            "example_id": self.example_id(),
            "input": self.build_input_text(),
            "output": self.description_html,
            "title": self.title,
            "summary": self.summary,
            "link": self.link,
            "guid": self.guid,
            "published": self.published,
            "feed_url": safe_rss_source(self.feed_url),
            "keywords": list(self.keywords),
        }


_INLINE_SPACE_RE = re.compile(r"[ \t]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def safe_rss_source(value: str) -> str:
    """Canonical provenance; the original URL belongs only to the transport."""
    try:
        url = httpx.URL(value)
        if url.scheme not in {"http", "https"} or not url.host:
            raise ValueError
        return str(url.copy_with(username="", password="", query=None, fragment=None))
    except (httpx.InvalidURL, ValueError) as exc:
        raise RssExamplesError("Invalid RSS source URL.") from exc


MAX_XML_ELEMENTS = 100_000
MAX_XML_DEPTH = 64
MAX_XML_TEXT_BYTES = 4 * 1024 * 1024


class _ExampleTarget:
    """Count all XML work, retaining only one requested item subtree at a time."""

    def __init__(self, *, feed_url: str, document_url: str, limit: int) -> None:
        self.atom_link_bytes = 0
        self.atom_base: str | None = document_url
        self.feed_url = feed_url
        self.limit = limit
        self.depth = 0
        self.elements = 0
        self.text_bytes = 0
        self.atom = False
        self.in_channel = False
        self.found_channel = False
        self.builder: ElementTree.TreeBuilder | None = None
        self.examples_by_id: dict[str, RssEpisodeExample] = {}

    def start(self, tag: str, attrs: dict[str, str]) -> None:
        self.elements += 1
        self.depth += 1
        if self.elements > MAX_XML_ELEMENTS or self.depth > MAX_XML_DEPTH:
            raise RssExamplesError("RSS XML element/depth limit exceeded.")
        self._charge_text(sum(len(k.encode()) + len(v.encode()) for k, v in attrs.items()))
        if self.depth == 1:
            self.atom = tag == f"{_ATOM}feed"
            if self.atom:
                self.atom_base = _atom_url(self.atom_base, attrs.get(_XML_BASE), self._charge_link)
            elif tag != "rss":
                raise RssExamplesError("Unsupported feed root (expected RSS 2.0 or Atom 1.0).")
        if not self.atom and self.depth == 2 and tag == "channel" and not self.found_channel:
            self.in_channel = True
            self.found_channel = True
        is_entry = self.atom and self.depth == 2 and tag == f"{_ATOM}entry"
        is_item = self.in_channel and self.depth == 3 and tag == "item"
        if (is_entry or is_item) and len(self.examples_by_id) < self.limit:
            self.builder = ElementTree.TreeBuilder()
        if self.builder is not None:
            self.builder.start(tag, attrs)

    def end(self, tag: str) -> None:
        if self.builder is not None:
            self.builder.end(tag)
            if self.depth == (2 if self.atom else 3):
                item = self.builder.close()
                self.builder = None
                if self.atom:
                    example = _parse_atom_entry(
                        item, feed_url=self.feed_url, feed_base=self.atom_base, charge=self._charge_link
                    )
                else:
                    example = _parse_item(item, feed_url=self.feed_url)
                if example is not None:
                    example_id = example.example_id()
                    if self.examples_by_id.setdefault(example_id, example) != example:
                        raise RssExamplesError(f"Conflicting RSS examples for ID {example_id}.")
        if self.depth == 2:
            self.in_channel = False
        self.depth -= 1

    def _charge_link(self, size: int) -> None:
        self.atom_link_bytes += size
        if self.atom_link_bytes > MAX_CORPUS_BYTES:
            raise RssExamplesError("Resolved Atom links exceed the corpus byte limit.")

    def _charge_text(self, size: int) -> None:
        self.text_bytes += size
        if self.text_bytes > MAX_XML_TEXT_BYTES:
            raise RssExamplesError("RSS XML text limit exceeded.")

    def data(self, data: str) -> None:
        self._charge_text(len(data.encode("utf-8")))
        if self.builder is not None:
            self.builder.data(data)

    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise RssExamplesError("RSS DTD/entity declarations are unsupported.")

    def close(self) -> None:
        if not self.atom and not self.found_channel:
            raise RssExamplesError("RSS feed missing an unnamespaced channel directly under rss (expected RSS 2.0).")
        if not self.examples_by_id:
            raise RssExamplesError("RSS feed returned no usable episodes.")


def fetch_rss_examples(
    *,
    feed_url: str,
    limit: int,
    timeout_seconds: float = 20.0,
) -> list[RssEpisodeExample]:
    if limit < 1:
        raise ValueError("limit must be >= 1")
    safe_rss_source(feed_url)
    xml_payload, document_url = _fetch_rss_xml(feed_url=feed_url, timeout_seconds=timeout_seconds)
    # The transport already bounded the raw bytes (decoding may change the size).
    return _parse_rss_payload(xml_payload, feed_url=feed_url, limit=limit, document_url=document_url)


def read_rss_examples(path: Path, *, feed_url: str, limit: int, charset: str | None = None) -> list[RssEpisodeExample]:
    if limit < 1:
        raise ValueError("limit must be >= 1")
    safe_rss_source(feed_url)
    try:
        # O_NONBLOCK keeps a FIFO swapped in for the snapshot from blocking the open.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as exc:
        raise RssExamplesError(f"Cannot read RSS file: {path}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RssExamplesError(f"Expected a regular RSS file: {path}")
        chunks: list[bytes] = []
        remaining = MAX_RSS_BYTES + 1
        while remaining > 0 and (chunk := os.read(fd, min(remaining, 1024 * 1024))):
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError as exc:
        raise RssExamplesError(f"Cannot read RSS file: {path}") from exc
    finally:
        os.close(fd)
    return _parse_rss_payload(_rss_xml_payload(b"".join(chunks), charset), feed_url=feed_url, limit=limit)


# Expat decodes these itself; other declared encodings (multi-byte ones such as
# Shift_JIS or GB18030 in particular) are decoded by Python before parsing.
_EXPAT_ENCODINGS = frozenset({"utf-8", "ascii", "iso8859-1", "utf-16", "utf-16-le", "utf-16-be"})
_XML_DECLARED_ENCODING_RE = re.compile(
    rb"""\A(?:\xef\xbb\xbf)?<\?xml\s[^>]*?\bencoding\s*=\s*["']([A-Za-z][A-Za-z0-9._-]*)["']"""
)


def _rss_xml_payload(body: bytes, charset: str | None) -> str | bytes:
    if len(body) > MAX_RSS_BYTES:
        raise RssExamplesError("RSS feed exceeds 8 MiB byte limit")
    if not charset:
        # Only the XML declaration itself is searched, however much whitespace it holds.
        declaration_end = body.find(b"?>")
        declared = _XML_DECLARED_ENCODING_RE.match(body, 0, declaration_end) if declaration_end != -1 else None
        if declared is None:
            return body
        charset = declared.group(1).decode("ascii")
        try:
            if codecs.lookup(charset).name in _EXPAT_ENCODINGS:
                return body
        except LookupError as exc:
            raise RssExamplesError("Invalid RSS feed charset or encoding.") from exc
    try:
        return body.decode(charset)
    except (LookupError, UnicodeError) as exc:
        raise RssExamplesError("Invalid RSS feed charset or encoding.") from exc


def parse_rss_examples(
    xml_payload: str | bytes,
    *,
    feed_url: str,
    limit: int,
) -> list[RssEpisodeExample]:
    if limit < 1:
        raise ValueError("limit must be >= 1")
    safe_rss_source(feed_url)
    try:
        size = len(xml_payload.encode("utf-8")) if isinstance(xml_payload, str) else len(xml_payload)
    except UnicodeError as exc:
        raise RssExamplesError("RSS feed returned invalid XML.") from exc
    if size > MAX_RSS_BYTES:
        raise RssExamplesError("RSS feed exceeds 8 MiB byte limit")
    return _parse_rss_payload(xml_payload, feed_url=feed_url, limit=limit)


def _parse_rss_payload(
    xml_payload: str | bytes, *, feed_url: str, limit: int, document_url: str | None = None
) -> list[RssEpisodeExample]:
    """Parse a payload whose raw size the caller has already bounded."""
    target = _ExampleTarget(
        feed_url=safe_rss_source(feed_url), document_url=safe_rss_source(document_url or feed_url), limit=limit
    )
    try:
        parser = ElementTree.XMLParser(target=target)
        for offset in range(0, len(xml_payload), 16 * 1024):
            parser.feed(xml_payload[offset : offset + 16 * 1024])
        parser.close()
        return list(target.examples_by_id.values())
    except (ElementTree.ParseError, LookupError, ValueError) as exc:
        raise RssExamplesError("RSS feed returned invalid XML.") from exc


def write_rss_examples_jsonl(
    *,
    examples: Sequence[RssEpisodeExample],
    output_path: Path,
) -> int:
    """Publish unique records atomically and return the number written."""
    return write_example_corpus(_unique_records(examples), output_path, error_type=RssExamplesError)


def _unique_records(examples: Sequence[RssEpisodeExample]) -> Iterator[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for example in examples:
        record = example.to_record()
        example_id = record["example_id"]
        if example_id in seen:
            if seen[example_id] != record:
                raise RssExamplesError(f"Conflicting RSS examples for ID {example_id}.")
            continue
        seen[example_id] = record
        yield record


MAX_RSS_BYTES = 8 * 1024 * 1024
MAX_RSS_REDIRECTS = 5


def _fetch_rss_xml(*, feed_url: str, timeout_seconds: float) -> tuple[str | bytes, str]:
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise RssExamplesError("RSS timeout must be finite and positive")
    try:
        return asyncio.run(_read_rss_xml(feed_url=feed_url, timeout_seconds=timeout_seconds))
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise RssExamplesError("RSS transfer exceeded its deadline") from exc
    except httpx.RequestError as exc:
        raise RssExamplesError(f"Failed to fetch RSS feed ({type(exc).__name__})") from exc


async def _read_rss_xml(*, feed_url: str, timeout_seconds: float) -> tuple[str | bytes, str]:
    # Manual streamed redirects avoid reading unbounded intermediate bodies.
    deadline = monotonic() + timeout_seconds
    async with asyncio.timeout(timeout_seconds):
        async with httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=False) as client:
            request = client.build_request("GET", feed_url, headers={"Accept-Encoding": "identity"})
            for _ in range(MAX_RSS_REDIRECTS + 1):
                response = await client.send(request, stream=True)
                try:
                    if monotonic() >= deadline:
                        raise TimeoutError
                    if response.next_request is not None:
                        request = response.next_request
                        continue
                    return await _read_rss_body(response, deadline=deadline), str(response.url)
                finally:
                    await response.aclose()
    raise RssExamplesError("RSS feed exceeded redirect limit")


async def _read_rss_body(response: httpx.Response, *, deadline: float) -> str | bytes:
    if response.status_code >= 400:
        raise RssExamplesError(f"RSS feed request failed with HTTP {response.status_code}.")
    if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
        raise RssExamplesError("RSS feed returned unsupported Content-Encoding; use an uncompressed feed")
    body = bytearray()
    async for chunk in response.aiter_raw():
        if monotonic() >= deadline:
            raise TimeoutError
        if len(body) + len(chunk) > MAX_RSS_BYTES:
            raise RssExamplesError("RSS feed exceeds 8 MiB byte limit")
        body.extend(chunk)
    if monotonic() >= deadline:
        raise TimeoutError
    return _rss_xml_payload(bytes(body), response.charset_encoding)


_CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
_ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
_ATOM = "{http://www.w3.org/2005/Atom}"
_DC = "{http://purl.org/dc/elements/1.1/}"


def _atom_inline(entry: ElementTree.Element, name: str, *, as_html: bool = False) -> str | None:
    element = entry.find(f"{_ATOM}{name}")
    if element is None or len(element) or "src" in element.attrib:
        return None
    kind = element.get("type", "text")
    value = element.text or ""
    if kind == "text":
        value = value.strip()
        return (normalize_html(html.escape(value, quote=False)) if as_html else value) or None
    if kind == "html":
        return normalize_html(value) or None
    return None


_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"


def _atom_url(base: str | None, reference: str | None, charge: Callable[[int], None]) -> str | None:
    if not reference:
        return base
    # Resolution work is linear in base and reference; charge it even when the result is unusable or a duplicate.
    charge(len(reference.encode()) + (len(base.encode()) if base else 0))
    try:
        parts = urlsplit(reference)
        if reference.startswith("//") and not parts.netloc:
            return None
        # Preserve absolute href spelling: entries without an ID hash the link verbatim.
        if parts.scheme:
            target = reference
        elif base is None:
            return None
        else:
            target = _resolve_reference(base, reference)
        if "\\" in target or any(c.isspace() or ord(c) < 32 for c in reference):
            return None
        urlsplit(target).port  # noqa: B018 - refuses port spellings (such as "+443") that HTTPX would normalize
        url = httpx.URL(target)
        if url.scheme in {"http", "https"} and url.host and (url.port is None or 0 < url.port <= 65535):
            return target
    except (ValueError, httpx.InvalidURL):
        pass
    return None


def _resolve_reference(base: str, reference: str) -> str:
    """Resolve a relative reference per RFC 3986 section 5.2 (`urljoin` drops empty path segments)."""
    ref = urlsplit(reference)
    head, has_fragment, _ = reference.partition("#")
    has_query = "?" in head
    if reference.startswith("//"):
        authority, path, query = ref.netloc, _remove_dot_segments(ref.path), ref.query
    else:
        parent = urlsplit(base)
        authority = parent.netloc
        if not ref.path:
            path = parent.path
            if not has_query:
                query, has_query = parent.query, "?" in base.partition("#")[0]
            else:
                query = ref.query
        else:
            if ref.path.startswith("/"):
                merged = ref.path
            elif authority and not parent.path:
                merged = "/" + ref.path
            else:
                merged = parent.path[: parent.path.rfind("/") + 1] + ref.path
            path, query = _remove_dot_segments(merged), ref.query
    return (
        f"{urlsplit(base).scheme}://{authority}{path}"
        + (f"?{query}" if has_query else "")
        + (f"#{ref.fragment}" if has_fragment else "")
    )


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 section 5.2.4 for the absolute (or empty) paths of HTTP(S) references, keeping empty segments."""
    if not path:
        return ""
    segments = path.split("/")[1:]
    output: list[str] = []
    for index, segment in enumerate(segments):
        if segment in {".", ".."}:
            if segment == ".." and output:
                output.pop()
            if index == len(segments) - 1:
                output.append("")
        else:
            output.append(segment)
    return "/" + "/".join(output)


def _parse_atom_entry(
    entry: ElementTree.Element, *, feed_url: str, feed_base: str | None, charge: Callable[[int], None]
) -> RssEpisodeExample | None:
    title = _atom_inline(entry, "title")
    description = _atom_inline(entry, "content", as_html=True) or _atom_inline(entry, "summary", as_html=True)
    if not title or not description:
        return None
    entry_base = _atom_url(feed_base, entry.get(_XML_BASE), charge)
    link = next(
        (
            _atom_url(_atom_url(entry_base, el.get(_XML_BASE), charge), href, charge)
            for el in entry.iterfind(f"{_ATOM}link")
            if el.get("rel", "alternate") in {"alternate", "http://www.iana.org/assignments/relation/alternate"}
            and (href := el.get("href", "").strip())
        ),
        None,
    )
    return RssEpisodeExample(
        title=title,
        description_html=description,
        summary=_atom_inline(entry, "summary"),
        link=link,
        guid=entry.findtext(f"{_ATOM}id", "").strip() or None,
        published=_extract_first_text(entry, (f"{_ATOM}published", f"{_ATOM}updated")),
        feed_url=feed_url,
        keywords=_episode_keywords(el.get("term", "") for el in entry.iterfind(f"{_ATOM}category")),
    )


def _parse_item(item: ElementTree.Element, *, feed_url: str) -> RssEpisodeExample | None:
    title = _extract_first_text(item, ("title",))
    description_html = _extract_first_html(item, (f"{_CONTENT}encoded", "encoded", "description"))
    if not title or not description_html:
        return None

    summary = _extract_first_text(
        item, (f"{_ITUNES}summary", f"{_ATOM}summary", "summary", f"{_ITUNES}subtitle", "subtitle")
    )
    published = _extract_first_text(
        item, ("pubDate", f"{_ATOM}published", "published", f"{_ATOM}updated", "updated", f"{_DC}date", "date")
    )
    keywords = _extract_first_text(item, (f"{_ITUNES}keywords", "keywords"))

    return RssEpisodeExample(
        title=normalize_text(title),
        description_html=description_html,
        summary=normalize_text(summary) if summary else None,
        link=_extract_first_text(item, ("link",)),
        guid=_extract_first_text(item, ("guid",)),
        published=normalize_text(published) if published else None,
        feed_url=feed_url,
        keywords=_episode_keywords((el.text or "" for el in item.iterfind("category")), keywords),
    )


def _episode_keywords(categories: Iterable[str], keyword_list: str | None = None) -> tuple[str, ...]:
    terms = [normalize_text(part) for part in keyword_list.split(",")] if keyword_list else []
    terms.extend(category.strip() for category in categories)
    return tuple(dict.fromkeys(term for term in terms if term))


def _extract_first_text(item: ElementTree.Element, tags: Sequence[str]) -> str | None:
    for tag in tags:
        for child in item.iterfind(tag):
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return None


def _extract_first_html(item: ElementTree.Element, tags: Sequence[str]) -> str | None:
    for tag in tags:
        for child in item.iterfind(tag):
            html_value = normalize_html(_element_inner_xml(child), xml_elements=bool(len(child)))
            if html_value:
                return html_value
    return None


def _element_inner_xml(element: ElementTree.Element) -> str:
    parts: list[str] = []
    if element.text:
        # With XML children, leading text belongs to the XML text layer, just
        # like tails already escaped by tostring(). Childless RSS fields carry
        # an HTML string (XML-escaped or CDATA), decoded exactly once by XMLParser.
        parts.append(html.escape(element.text, quote=False) if len(element) else element.text)
    for child in element:
        parts.append(ElementTree.tostring(child, encoding="unicode", method="xml"))
    return "".join(parts)


def normalize_text(value: str) -> str:
    text = html.unescape(value)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\xa0", " ")
    text = _INLINE_SPACE_RE.sub(" ", text)
    return text.strip()


def _inert_body(node: Node) -> str:
    # HTML template contents live in a separate fragment. Foreign elements named
    # template have ordinary children (or are empty).
    return node.inner_html if node.tag == "template" and node.first_child is None else ""


def _template_contains_pre(body: str) -> bool:
    if "<pre" not in body.lower():
        return False
    # Expose nested inert fragments while identifying elements. Only the
    # original source is ever copied to the export.
    visible = re.sub(r"(<\/?)template(?=[\t\n\f\r />])", r"\1section", body, flags=re.IGNORECASE | re.ASCII)
    return bool(HTMLParser(visible, is_fragment=True).tags("pre"))


def _implicit_pre_end(node: Node, opening_end: int, eof: int) -> int:
    """Find the following source boundary for a pre without an explicit end tag."""
    while True:
        sibling = node.next
        # A malformed table can precede this pre in the source but follow it
        # in the DOM. Look for an enclosing boundary if the sibling is earlier.
        if sibling is not None and sibling.source_range and sibling.source_range[0] >= opening_end:
            return sibling.source_range[0]
        parent = node.parent
        if parent is None:
            return eof
        closing = parent.end_tag_range
        if closing and closing[0] >= opening_end:
            return closing[0]
        node = parent


def _descendant_end(node: Node, eof: int) -> int:
    end = 0
    stack = [node.first_child] if node.first_child is not None else []
    while stack:
        child = stack.pop()
        if child.next is not None:
            stack.append(child.next)
        for source_range in (child.source_range, child.end_tag_range):
            if source_range:
                end = max(end, source_range[1])
        if not child.end_tag_range and _inert_body(child):
            # Unclosed HTML template content is outside the tree and runs to EOF.
            end = eof
        if child.first_child is not None:
            stack.append(child.first_child)
    return end


def _html_pre_spans(text: str) -> Iterator[tuple[int, int]]:
    document = HTMLParser(text, is_fragment=True, positions=True)
    # Template bodies are inert source markup, separate from rendered prose.
    # Preserve the complete template when it contains preformatted examples.
    elements = document.tags("pre") + document.tags("template")
    candidates = sorted((node.source_range[0], i, node) for i, node in enumerate(elements) if node.source_range)
    covered = 0
    for start, _, node in candidates:
        if start < covered:
            continue
        opening = node.source_range
        assert opening is not None
        closing = node.end_tag_range
        if node.tag == "template":
            if not _template_contains_pre(_inert_body(node)):
                continue
            end = closing[1] if closing else len(text)
        else:
            end = closing[1] if closing else _implicit_pre_end(node, opening[1], len(text))
            # Misnested end tags (e.g. </form>) can leave later text inside the
            # pre; its own content always belongs to the preserved span.
            end = max(end, _descendant_end(node, len(text)))
        covered = end
        yield start, covered


def _preformatted_spans(text: str, *, xml_elements: bool) -> Iterator[tuple[int, int]]:
    if xml_elements:
        # ElementTree already serialized this mixed XML fragment. XML source
        # ranges preserve its empty-element semantics as well as its spelling.
        prefix = "<root>"
        stack = list(reversed(xml.parse(prefix + text + "</root>").root.children))
        while stack:
            child = stack.pop()
            if (child.local_name or "").lower() == "pre" and child.namespace in {None, "http://www.w3.org/1999/xhtml"}:
                start, end = child.source_range
                yield start - len(prefix), end - len(prefix)
            else:
                stack.extend(reversed(child.children))
        return

    yield from _html_pre_spans(text)


def _normalize_html_space(text: str) -> str:
    text = text.replace("\xa0", " ")
    return _BLANK_LINES_RE.sub("\n\n", _INLINE_SPACE_RE.sub(" ", text))


def normalize_html(value: str, *, xml_elements: bool = False) -> str:
    # XML decoding is complete. Copy HTML entity syntax from the source.
    # Line endings are normalized before comments are removed, as before.
    text = _remove_html_comments(value.replace("\r\n", "\n").replace("\r", "\n"))
    folded = text.lower()
    if "<pre" not in folded and not (xml_elements and ":pre" in folded):
        return _normalize_html_space(text).strip()

    parts: list[str] = []
    pos = 0
    for start, end in _preformatted_spans(text, xml_elements=xml_elements):
        parts.extend((_normalize_html_space(text[pos:start]), text[start:end]))
        pos = end
    parts.append(_normalize_html_space(text[pos:]).rstrip())
    return "".join(parts).lstrip()


def _remove_html_comments(text: str) -> str:
    """Scan each comment once; an unterminated opener owns the remaining suffix."""
    parts = []
    pos = 0
    while True:
        start = text.find("<!--", pos)
        if start < 0:
            parts.append(text[pos:])
            break
        parts.append(text[pos:start])
        end = text.find("-->", start + 4)
        if end < 0:
            break
        pos = end + 3
    return "".join(parts)
