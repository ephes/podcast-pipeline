from __future__ import annotations

import asyncio
import codecs
import html
import json
import math
import os
import re
import stat
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any
from xml.etree import ElementTree

import httpx
from parsec_html import HTMLParser, Node, xml

from podcast_pipeline.example_corpus import write_example_corpus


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

    def __init__(self, *, feed_url: str, limit: int) -> None:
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
            if not self.atom and tag != "rss":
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
                parse = _parse_atom_entry if self.atom else _parse_item
                example = parse(item, feed_url=self.feed_url)
                if example is not None:
                    example_id = example.example_id()
                    if self.examples_by_id.setdefault(example_id, example) != example:
                        raise RssExamplesError(f"Conflicting RSS examples for ID {example_id}.")
        if self.depth == 2:
            self.in_channel = False
        self.depth -= 1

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
    xml_payload = _fetch_rss_xml(feed_url=feed_url, timeout_seconds=timeout_seconds)
    # The transport already bounded the raw bytes (decoding may change the size).
    return _parse_rss_payload(xml_payload, feed_url=feed_url, limit=limit)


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


def _parse_rss_payload(xml_payload: str | bytes, *, feed_url: str, limit: int) -> list[RssEpisodeExample]:
    """Parse a payload whose raw size the caller has already bounded."""
    target = _ExampleTarget(feed_url=safe_rss_source(feed_url), limit=limit)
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


def _fetch_rss_xml(*, feed_url: str, timeout_seconds: float) -> str | bytes:
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise RssExamplesError("RSS timeout must be finite and positive")
    try:
        return asyncio.run(_read_rss_xml(feed_url=feed_url, timeout_seconds=timeout_seconds))
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise RssExamplesError("RSS transfer exceeded its deadline") from exc
    except httpx.RequestError as exc:
        raise RssExamplesError(f"Failed to fetch RSS feed ({type(exc).__name__})") from exc


async def _read_rss_xml(*, feed_url: str, timeout_seconds: float) -> str | bytes:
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
                    return await _read_rss_body(response, deadline=deadline)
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


def _parse_atom_entry(entry: ElementTree.Element, *, feed_url: str) -> RssEpisodeExample | None:
    title = _atom_inline(entry, "title")
    description = _atom_inline(entry, "content", as_html=True) or _atom_inline(entry, "summary", as_html=True)
    if not title or not description:
        return None
    link = next(
        (
            href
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
        keywords=_split_keywords(keywords),
    )


def _split_keywords(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(item for item in (normalize_text(part) for part in value.split(",")) if item)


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


def _templates_closed_at_eof(text: str, templates: list[Node]) -> set[int]:
    if all(node.end_tag_range is not None for node in templates):
        return set()
    # Ask the parser which template would consume a closing tag at EOF. An
    # empty serialized body cannot distinguish discarded source from an empty
    # foreign element. Nested HTML templates belong to their own fragment.
    probe = HTMLParser(text + "</template>", is_fragment=True, positions=True)
    return {
        span[0]
        for node in probe.tags("template")
        if (span := node.source_range) and node.end_tag_range and node.end_tag_range[0] == len(text)
    }


def _implicit_pre_end(node: Node, text: str, opening_end: int, open_templates: set[int]) -> int:
    ancestor = node
    while True:
        sibling = ancestor.next
        if sibling is not None and sibling.source_range:
            boundary = sibling.source_range[0]
            if boundary >= opening_end:
                return boundary
            # A table can foster-parent its pre before the table in DOM order,
            # even though its source follows the table opener.
            break
        parent = ancestor.parent
        if parent is None:
            return len(text)
        if parent.end_tag_range and parent.end_tag_range[0] >= opening_end:
            return parent.end_tag_range[0]
        ancestor = parent

    newline = re.match(r"\r\n?|\n", text[opening_end : opening_end + 2])
    end = opening_end + (newline.end() if newline else 0)
    for child in node.traverse(include_text=True):
        if (
            child.end_tag_range is None
            and child.source_range
            and (child.source_range[0] in open_templates or _inert_body(child))
        ):
            return len(text)
        for span in (child.source_range, child.end_tag_range):
            if span:
                end = max(end, span[1])
    return end


def _html_pre_spans(text: str) -> Iterator[tuple[int, int]]:
    document = HTMLParser(text, is_fragment=True, positions=True)
    # Template bodies are inert source markup, separate from rendered prose.
    # Preserve the complete template when it contains preformatted examples.
    templates = document.tags("template")
    open_templates = _templates_closed_at_eof(text, templates)
    elements = document.tags("pre") + templates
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
            end = closing[1] if closing else _implicit_pre_end(node, text, opening[1], open_templates)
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
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    return _BLANK_LINES_RE.sub("\n\n", _INLINE_SPACE_RE.sub(" ", text))


def normalize_html(value: str, *, xml_elements: bool = False) -> str:
    # XML decoding is complete. Copy HTML entity syntax from the source.
    text = _remove_html_comments(value)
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
