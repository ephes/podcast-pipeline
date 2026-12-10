from __future__ import annotations

import bisect
import html
import re
import urllib.parse
from dataclasses import dataclass, field

_HEADING_RE = re.compile(r"^(?P<level>#{1,6})\s+(?P<text>.+?)\s*$")
_UL_ITEM_RE = re.compile(r"^(?P<bullet>[-*+])\s+(?P<text>.+?)\s*$")
_OL_ITEM_RE = re.compile(r"^(?P<num>\d+)\.\s+(?P<text>.+?)\s*$")
# Three or more `-`, `*` or `_` of one kind, optionally separated by spaces or tabs.
_THEMATIC_BREAK_RE = re.compile(r"^[ \t]*([-*_])(?:[ \t]*\1){2,}[ \t]*$")
# A blockquote line: up to three spaces, `>` and one optional space before the content.
_QUOTE_RE = re.compile(r"^ {0,3}> ?(?P<text>.*)$")
# Blockquotes nested deeper than this render their extra `>` markers as text.
_MAX_QUOTE_DEPTH = 8
# CommonMark: a backslash before ASCII punctuation makes that character literal.
_ESCAPABLE = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
# A code fence: three or more backticks or tildes; a backtick fence's info string has no backtick.
_FENCE_OPEN_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
_FENCE_CLOSE_RE = re.compile(r"^[ \t]*(?P<fence>`{3,}|~{3,})[ \t]*$")
# Mark hard line breaks inside joined paragraph or list item text; lines from
# `str.splitlines()` contain neither. A backslash break keeps its backslash in
# front of `_BACKSLASH_BREAK`, so a code span that runs across it keeps the text.
_SPACES_BREAK = "\r"
_BACKSLASH_BREAK = "\n"


def markdown_to_deterministic_html(markdown_text: str) -> str:
    """Render a small, deterministic Markdown subset to HTML for RichText copy/paste.

    Supported:
    - Headings: `#` .. `######`
    - Unordered lists: `- `, `* `, `+ `
    - Ordered lists: `1. `; a list whose first item has another number keeps it as
      `<ol start="N">`
    - Nested lists: inside an open list, an item indented by at least two more
      spaces (a tab counts as four) than its parent item starts a nested list in
      that item; less indentation keeps it a sibling. Other indented lines continue
      the innermost open item. A blank line or an unindented line ends all lists.
      Indented lines outside a list keep their paragraph meaning.
    - Paragraphs (consecutive non-empty lines are joined with spaces)
    - Hard line breaks: a paragraph or list item line ending in two spaces or a
      backslash continues after `<br />` (Wagtail's rich-text converter rejects an
      unclosed `<br>`); at the end of a block the break is ignored and a backslash
      stays literal, as it does inside a code span that runs across the break
    - Fenced code: a line of three or more backticks or tildes opens a block that
      the next run of the same character, at least as long, closes (else the end of
      the text). Its lines render escaped in `<pre><code>`, without inline Markdown,
      the fence's indentation removed. A fence right after a list marker, or
      indented inside a list, belongs to the item it is indented under (as a
      nested list would); any other fence ends an open paragraph, list or
      blockquote. The info string is dropped, and a backtick fence whose info
      string contains a backtick is no fence
    - Thematic breaks: a line of three or more `-`, `*` or `_` of one kind, with
      optional spaces between them (`---`, `***`, `___`, `* * *`), becomes `<hr>`.
      It is checked before lists, so `* * *` is never a list item, and it ends any
      open paragraph, list or blockquote (a `---` under text is no setext heading)
    - Blockquotes: consecutive lines starting with `>` (after up to three spaces,
      one optional space after `>`) become a `<blockquote>` whose content renders
      as blocks again, so `>>` nests. A blank line or any line without `>` ends
      the quote (no lazy continuation); inside a list, an indented `> …` line
      continues the item as text. Quotes nest at most eight levels deep.
    - Inline links: `[label](url)` and `[label](url "title")` (titles in `"…"`,
      `'…'` or `(…)` become a `title` attribute); parentheses in the URL must be
      balanced
    - Explicit reference links: `[label][id]` uses the first document-level
      definition `[id]: url`, which can follow the link and include a title.
      Definitions start a block and cannot interrupt a paragraph
    - Autolinks: `<https://…>`, `<mailto:…>` and `<name@example.org>`
    - Bare URLs (GFM style): `http://…` and `https://…` at the start of the text,
      after whitespace or after `*`, `_`, `~`, `(`, `[` or a quote become links up to
      whitespace, `<` or a backtick. Trailing `?!.,:;*_~`, quotes and a `)` or `]`
      without its opener in the URL stay outside unless backslash-escaped; escapes
      count as in link URLs. Code spans, links and link labels keep them as text
    - Images: `![alt](url "title")` becomes a plain link with the alt text (the URL
      when the alt text is empty), never an `<img>`
    - Links and autolinks only accept `http`, `https`, `mailto` and relative
      URLs; any other scheme renders as plain text
    - Inline code: matching backtick runs of equal length enclose literal text.
      Other run lengths inside are preserved. Unmatched runs render as text.
    - Backslash escapes: `\\` before ASCII punctuation keeps that character
      literal, so `\\*not em\\*`, `\\_`, `\\[` and `\\`` render as text; escapes
      also work in link labels, URLs and titles, but not in code spans or autolinks
    - Inline emphasis: `*em*`, `**strong**` and `***both***` (best-effort,
      including `***a** b*` and `***a* b**`); a single `*` opens emphasis only
      before non-whitespace and not between two letters or digits, and closes it
      only after non-whitespace, so `2*3*4` and `a * b * c` stay literal
      (intraword `foo*bar*` emphasis is not supported)
    - Underscore emphasis: `_em_`, `__strong__` and `___both___` as with `*`, but a
      `_` run opens only when it does not follow a letter or digit and closes only
      when it is not followed by one, so `snake_case_name` and `1_000` stay literal
    - Strikethrough: `~~text~~` becomes `<s>` (Wagtail's `strikethrough` feature
      keeps `<s>` but drops `<del>`); the opener must precede and the closer follow
      non-whitespace, and single `~` or runs of three or more stay literal
    """
    references: dict[str, str] = {}
    blocks = _parse_blocks(markdown_text, depth=0, references=references)
    return (
        "\n".join(block.render(references) if isinstance(block, _InlineBlock) else block for block in blocks).rstrip()
        + "\n"
    )


@dataclass(frozen=True)
class _InlineBlock:
    """Defer inline formatting until all document-level definitions are known."""

    prefix: str
    text: str
    suffix: str

    def render(self, references: dict[str, str]) -> str:
        return self.prefix + _render_inline(self.text, references) + self.suffix


def _parse_blocks(markdown_text: str, *, depth: int, references: dict[str, str]) -> list[str | _InlineBlock]:
    renderer = _BlockRenderer(depth, references)
    for raw in markdown_text.splitlines():
        _consume_markdown_line(renderer, raw)
    renderer.flush_blocks()
    return renderer.out


@dataclass
class _OpenList:
    kind: str  # "ul" | "ol"
    indent: int  # indentation of this list's item markers
    item_open: bool = False
    item_lines: list[_Line] = field(default_factory=list)
    # True once "<li>text" was written because a nested list opened in the item.
    item_head_written: bool = False


@dataclass(frozen=True)
class _Line:
    """A stripped source line of a paragraph or list item.

    `broken` is the text to use when a hard line break follows the line: the
    text and `_SPACES_BREAK` after two trailing spaces, the text (with its
    backslash) and `_BACKSLASH_BREAK` after a trailing backslash; None without one.
    """

    text: str
    broken: str | None = None


@dataclass
class _OpenFence:
    fence: str  # the opening backtick or tilde run
    column: int  # where the fence starts, tabs to four columns
    lines: list[str] = field(default_factory=list)


class _BlockRenderer:
    def __init__(self, depth: int, references: dict[str, str]) -> None:
        self.depth = depth
        self.references = references
        self.out: list[str | _InlineBlock] = []
        self.paragraph_lines: list[_Line] = []
        self.lists: list[_OpenList] = []
        self.quote_lines: list[str] = []
        self.fence: _OpenFence | None = None

    @property
    def in_list(self) -> bool:
        return bool(self.lists)

    def flush_paragraph(self) -> None:
        if not self.paragraph_lines:
            return
        text = _join_lines(self.paragraph_lines)
        if text:
            self.out.append(_InlineBlock("<p>", text, "</p>"))
        self.paragraph_lines = []

    def open_fence(self, fence: str, column: int) -> None:
        """Open a code fence that starts `column` columns in (tabs to four); its lines
        lose leading whitespace up to that column.

        An indented fence inside an open list item becomes part of the innermost item
        it is indented under, as a nested list would; any other fence ends the open
        paragraph, lists and blockquote first.
        """
        if self.lists and column > 0 and self.lists[-1].item_open:
            while len(self.lists) > 1 and column < self.lists[-1].indent + _NESTED_LIST_MIN_EXTRA_INDENT:
                self._pop_list()
            self._write_item_head(self.lists[-1])
        else:
            self.flush_blocks()
        self.fence = _OpenFence(fence=fence, column=column)

    def add_fence_line(self, raw: str) -> None:
        """Add a line inside an open code fence, or close the fence with it."""
        fence = self.fence
        assert fence is not None
        match = _FENCE_CLOSE_RE.match(raw)
        closing = "" if match is None else match.group("fence")
        if closing[:1] == fence.fence[0] and len(closing) >= len(fence.fence):
            self.flush_fence()
            return
        fence.lines.append(_strip_fence_indent(raw, fence.column))

    def flush_fence(self) -> None:
        """Render the open code fence as `<pre><code>`; the end of the text closes it too."""
        fence = self.fence
        if fence is None:
            return
        code = "".join(line + "\n" for line in fence.lines)
        self.out.append(f"<pre><code>{html.escape(code)}</code></pre>")
        self.fence = None

    def close_list(self) -> None:
        """Close every open list, innermost first."""
        while self.lists:
            self._pop_list()

    def flush_quote(self) -> None:
        """Render the collected blockquote lines as one `<blockquote>`."""
        if not self.quote_lines:
            return
        inner = _parse_blocks("\n".join(self.quote_lines), depth=self.depth + 1, references=self.references)
        self.out.extend(["<blockquote>", *inner, "</blockquote>"] if inner else ["<blockquote></blockquote>"])
        self.quote_lines = []

    def flush_blocks(self) -> None:
        """End the open code fence, paragraph, lists and blockquote."""
        # The fence first, so a fence left open in a list item ends inside its `<li>`.
        self.flush_fence()
        self.flush_paragraph()
        self.close_list()
        self.flush_quote()

    def add_quote_line(self, text: str) -> None:
        self.flush_paragraph()
        self.close_list()
        self.quote_lines.append(text)

    def add_thematic_break(self) -> None:
        self.flush_blocks()
        self.out.append("<hr>")

    def add_list_item(self, kind: str, indent: int, text: _Line, *, start: str = "1") -> None:
        """Add an item whose marker sits at `indent`; `start` is its number for `ol`."""
        if not self.lists:
            self._open_list(kind, indent, start)
        else:
            while len(self.lists) > 1 and indent < self.lists[-1].indent:
                self._pop_list()
            top = self.lists[-1]
            if top.item_open and indent >= top.indent + _NESTED_LIST_MIN_EXTRA_INDENT:
                self._write_item_head(top)
                self._open_list(kind, indent, start)
            elif top.kind != kind:
                self._pop_list()
                self._open_list(kind, top.indent, start)
            else:
                self._close_item(top)
        current = self.lists[-1]
        current.item_open = True
        current.item_lines = [text]

    def add_item_continuation(self, text: _Line) -> None:
        """Append a continuation line to the innermost open list item."""
        self.lists[-1].item_lines.append(text)

    def add_heading(self, level: int, text: str) -> None:
        self.out.append(_InlineBlock(f"<h{level}>", text, f"</h{level}>"))

    def add_paragraph_line(self, line: _Line) -> None:
        self.paragraph_lines.append(line)

    def _open_list(self, kind: str, indent: int, start: str) -> None:
        self.out.append(f"<{kind}>" if start == "1" else f'<{kind} start="{start}">')
        self.lists.append(_OpenList(kind=kind, indent=indent))

    def _pop_list(self) -> None:
        current = self.lists.pop()
        self._close_item(current)
        self.out.append(f"</{current.kind}>")

    def _write_item_head(self, current: _OpenList) -> None:
        """Write the item's pending text before a child block: with `<li>` the first time."""
        text = _join_lines(current.item_lines)
        if not current.item_head_written:
            self.out.append(_InlineBlock("<li>", text, ""))
            current.item_head_written = True
        elif text:
            self.out.append(_InlineBlock("", text, ""))
        current.item_lines = []

    def _close_item(self, current: _OpenList) -> None:
        if not current.item_open:
            return
        text = _join_lines(current.item_lines)
        if current.item_head_written:
            if text:
                self.out.append(_InlineBlock("", text, ""))
            self.out.append("</li>")
        else:
            self.out.append(_InlineBlock("<li>", text, "</li>"))
        current.item_open = False
        current.item_lines = []
        current.item_head_written = False


_NESTED_LIST_MIN_EXTRA_INDENT = 2
_TAB_WIDTH = 4


def _join_lines(lines: list[_Line]) -> str:
    """Join lines with spaces, or with the break marker after a line that ends in a
    hard break. As in CommonMark, a hard break after the last line is ignored, so a
    trailing backslash there stays literal."""
    kept = [line for line in lines if line.text]
    parts: list[str] = []
    for line in kept[:-1]:
        parts.append(line.text + " " if line.broken is None else line.broken)
    if kept:
        parts.append(kept[-1].text)
    return "".join(parts)


def _source_line(text: str, raw: str) -> _Line:
    """Strip `text`, a part of the source line `raw`, and note a hard break at the end of `raw`."""
    text = text.strip()
    if raw.endswith("  "):
        return _Line(text, text + _SPACES_BREAK)
    if text.endswith("\\") and raw == raw.rstrip() and _is_escaped(raw, len(raw)):
        return _Line(text, text + _BACKSLASH_BREAK)
    return _Line(text)


def _strip_fence_indent(raw: str, column: int) -> str:
    """Drop leading spaces and tabs (tabs to four columns) from a code line up to the
    fence's column; a tab that reaches past it leaves its remaining columns as spaces."""
    pos = width = 0
    while pos < len(raw) and raw[pos] in " \t" and width < column:
        width += _TAB_WIDTH - width % _TAB_WIDTH if raw[pos] == "\t" else 1
        pos += 1
    return " " * max(0, width - column) + raw[pos:]


def _split_indent(line: str) -> tuple[int, str]:
    """Return the width of the leading whitespace (tabs to the next multiple of
    four columns) and the rest of the line."""
    body = line.lstrip(" \t")
    return len(line[: len(line) - len(body)].expandtabs(_TAB_WIDTH)), body


def _consume_markdown_line(renderer: _BlockRenderer, raw: str) -> None:
    # Inside a code fence every line is code until the closing fence.
    if renderer.fence is not None:
        renderer.add_fence_line(raw)
        return

    line = raw.rstrip()
    if not line.strip():
        renderer.flush_blocks()
        return

    # Checked before lists, so `* * *` or `- - -` never becomes a list item.
    if _THEMATIC_BREAK_RE.match(line) is not None:
        renderer.add_thematic_break()
        return

    # An indented fence in a list belongs to an item; any other fence ends the open blocks.
    if (match := _fence_opener(line)) is not None:
        renderer.open_fence(match.group("fence"), len(match.group("indent").expandtabs(_TAB_WIDTH)))
        return

    _consume_content_line(renderer, line, raw)


def _fence_opener(line: str) -> re.Match[str] | None:
    """Return the match of a code fence opener, if `line` is one."""
    match = _FENCE_OPEN_RE.match(line)
    if match is None or (match.group("fence")[0] == "`" and "`" in match.group("info")):
        return None
    return match


def _consume_content_line(renderer: _BlockRenderer, line: str, raw: str) -> None:
    """Consume a non-blank line that is no rule or code fence; `line` is `raw` without trailing whitespace."""
    if renderer.in_list:
        indent, body = _split_indent(line)
        if indent > 0:
            if not _add_list_item(renderer, body, indent, raw):
                renderer.add_item_continuation(_source_line(body, raw))
            return

    # Matched on the raw line, so trailing spaces of a hard break reach the quote's content.
    if renderer.depth < _MAX_QUOTE_DEPTH and (match := _QUOTE_RE.match(raw)) is not None:
        renderer.add_quote_line(match.group("text"))
        return
    # Any other line ends an open blockquote (no lazy continuation).
    renderer.flush_quote()

    if (match := _HEADING_RE.match(line)) is not None:
        renderer.flush_paragraph()
        renderer.close_list()
        renderer.add_heading(len(match.group("level")), match.group("text").strip())
        return

    if _UL_ITEM_RE.match(line) is not None or _OL_ITEM_RE.match(line) is not None:
        renderer.flush_paragraph()
        _add_list_item(renderer, line, 0, raw)
        return

    renderer.close_list()
    if (
        renderer.depth == 0
        and not renderer.paragraph_lines
        and (definition := _REFERENCE_DEFINITION_RE.fullmatch(line))
    ):
        key = _reference_key(definition)
        destination = definition["destination"]
        if key and _is_definition_destination(destination):
            renderer.references.setdefault(key, destination)
            return
    renderer.add_paragraph_line(_source_line(line, raw))


def _is_definition_destination(destination: str) -> bool:
    """A URL without whitespace, optionally in `<…>`, then an optional quoted title."""
    if any(c.isspace() for c in destination) and not _LINK_TITLE_RE.fullmatch(destination):
        return False
    url, _ = _split_link_title(destination)
    if not url.startswith("<"):
        return True
    # A bracketed URL needs its own unescaped `>` and no other unescaped angle
    # bracket; a malformed one stays text and reserves no ID.
    brackets = [pos for pos, char in enumerate(url) if char in "<>" and not _is_escaped(url, pos)]
    return len(url) > 2 and brackets == [0, len(url) - 1] and url.endswith(">")


def _add_list_item(renderer: _BlockRenderer, body: str, indent: int, raw: str) -> bool:
    """Add `body` (from source line `raw`) as a list item at `indent` if it is one; return whether it was.

    An item that starts with a code fence (`- ```py`) holds that fence; its lines
    lose the indentation up to the fence.
    """
    match = _UL_ITEM_RE.match(body) or _OL_ITEM_RE.match(body)
    if match is None:
        return False
    fence = _fence_opener(match.group("text"))
    text = _Line("") if fence is not None else _source_line(match.group("text"), raw)
    if "num" in match.groupdict():
        renderer.add_list_item("ol", indent, text, start=_list_start(match.group("num")))
    else:
        renderer.add_list_item("ul", indent, text)
    if fence is not None:
        # `body` is `raw` without its leading and trailing whitespace; the fence sits in the new item.
        prefix = raw[: len(raw) - len(raw.lstrip(" \t"))] + body[: match.start("text")]
        renderer.open_fence(fence.group("fence"), len(prefix.expandtabs(_TAB_WIDTH)))
    return True


def _list_start(num: str) -> str:
    """Return an item number as ASCII digits without leading zeros.

    Works digit by digit, so any length stays exact and other decimal digits that
    `\\d` matches are converted instead of copied into the attribute.
    """
    return "".join(str(int(digit)) for digit in num).lstrip("0") or "0"


_BACKTICK_RUN_RE = re.compile(r"`+")


class _InlineScan:
    """Scan state for one `_render_inline` call; it is dropped when the call returns.

    It caches link-label ends, pairs reference-label brackets once and remembers the earliest start
    from which a closer search failed, so many `[` or emphasis openers without a
    closer cost one scan of the text instead of one each.
    """

    def __init__(self, text: str, references: dict[str, str], *, allow_links: bool = True) -> None:
        self.references = references
        self.text = text
        # False in link labels: bare URLs are no tokens there, also for closer scans.
        self.allow_links = allow_links
        self._backticks_by_length: dict[int, list[int]] | None = None
        self._label_ends: dict[int, int | None] = {}
        self._paired_brackets: dict[int, int | None] = {}
        self._failed_from: dict[tuple[str, str], int] = {}
        # Destination ends by opening `(`, nested pairs and unclosed openers included:
        # openers that share a closing `]` share its destination, so it is scanned once.
        self.destination_ends: dict[int, int | None] = {}
        # `_link_span` results by start index, so an image's `!` and its `[` scan once.
        self.link_spans: dict[int, tuple[int, int] | None] = {}

    def backtick_token(self, idx: int) -> tuple[int, int] | None:
        """Return delimiter width and token end, consuming an unmatched opener whole."""
        opener = _BACKTICK_RUN_RE.match(self.text, idx)
        if opener is None:
            return None
        if self._backticks_by_length is None:
            self._backticks_by_length = {}
            for run in _BACKTICK_RUN_RE.finditer(self.text):
                self._backticks_by_length.setdefault(run.end() - run.start(), []).append(run.start())
        # An escape may have consumed the first tick of the opening run.
        width = opener.end() - idx
        starts = self._backticks_by_length.get(width, [])
        pos = bisect.bisect_right(starts, idx)
        return width, starts[pos] + width if pos < len(starts) else opener.end()

    def label_end(self, start: int) -> int | None:
        """Find the first closing bracket outside escapes, inline code and autolinks."""
        pos = start
        pending = [start]
        while pos < len(self.text):
            if pos in self._label_ends:
                end = self._label_ends[pos]
                break
            if self.text[pos] == "]":
                end = pos
                break
            if self.text[pos] == "[":
                # A label starting here will see the same closing bracket.
                pending.append(pos + 1)
            if (escaped := _escape_end(self.text, pos)) is not None:
                pos = escaped
            elif (token := self.backtick_token(pos)) is not None:
                pos = token[1]
            elif (target := _autolink_target(self.text, pos)) is not None:
                pos += len(target) + 2
            else:
                pos += 1
        else:
            end = None
        self._label_ends.update(dict.fromkeys(pending, end))
        return end

    def reference_label_end(self, opener: int) -> int | None:
        """Match nested brackets in reference labels, skipping escapes and code."""
        if opener in self._paired_brackets:
            return self._paired_brackets[opener]
        opens = [opener]
        pos = opener + 1
        while match := _REFERENCE_DELIMITER_RE.search(self.text, pos):
            pos = match.end()
            if match[0] == "[":
                opens.append(match.start())
            elif match[0] == "]":
                self._paired_brackets[opens.pop()] = match.start()
                if not opens:
                    return match.start()
            elif match[0] == "`" and (token := self.backtick_token(match.start())) is not None:
                pos = token[1]
            elif match[0] == "<" and (target := _autolink_target(self.text, match.start())) is not None:
                pos += len(target) + 1
        for unclosed in opens:
            self._paired_brackets[unclosed] = None
        return None

    def search_failed(self, kind: str, marker: str, start: int) -> bool:
        """Whether a `kind` closer search for `marker` already failed from `start` or earlier."""
        failed = self._failed_from.get((kind, marker))
        return failed is not None and start >= failed

    def record_failed_search(self, kind: str, marker: str, start: int) -> None:
        key = (kind, marker)
        self._failed_from[key] = min(start, self._failed_from.get(key, start))


def _render_inline(text: str, references: dict[str, str], *, allow_links: bool = True) -> str:
    """Render inline Markdown; `allow_links=False` keeps link labels free of nested anchors."""
    out: list[str] = []
    scan = _InlineScan(text, references, allow_links=allow_links)
    idx = 0
    while idx < len(text):
        if (break_end := _hard_break_end(text, idx)) is not None:
            # `<br />` rather than `<br>`: Wagtail's rich-text converter rejects an unclosed `<br>`.
            out.append("<br />\n")
            idx = break_end
            continue
        rendered = _try_render_inline_token(scan, idx, allow_links=allow_links)
        if rendered is None:
            out.append(html.escape(text[idx]))
            idx += 1
            continue
        rendered_html, next_idx = rendered
        out.append(rendered_html)
        idx = next_idx

    return "".join(out)


def _hard_break_end(text: str, idx: int) -> int | None:
    """Return the index after a hard line break marker (a backslash break with its backslash) at `idx`."""
    if text.startswith(_SPACES_BREAK, idx) or text.startswith(_BACKSLASH_BREAK, idx):
        return idx + 1
    if text.startswith("\\" + _BACKSLASH_BREAK, idx):
        return idx + 2
    return None


def _try_render_inline_token(scan: _InlineScan, idx: int, *, allow_links: bool) -> tuple[str, int] | None:
    text = scan.text
    rendered = _try_render_escape(text, idx)
    if rendered is None:
        rendered = _try_render_code(scan, idx)
    if rendered is None:
        rendered = _try_render_autolink(text, idx, allow_links=allow_links)
    if rendered is None and allow_links:
        rendered = _try_render_link(scan, idx)
    if rendered is None and allow_links and text.startswith("![", idx):
        rendered = _try_render_link(scan, idx + 1, image=True)
    if rendered is None:
        rendered = _try_render_bare_url(text, idx, allow_links=allow_links)
    if rendered is None:
        rendered = _try_render_strikethrough(scan, idx, allow_links=allow_links)
    for marker in _EMPHASIS_MARKERS:
        for parser in (_try_render_triple, _try_render_strong, _try_render_em):
            if rendered is not None:
                return rendered
            rendered = parser(scan, idx, marker, allow_links=allow_links)
    return rendered


def _escape_end(text: str, idx: int) -> int | None:
    """Return the index after a backslash escape (`\\*`, `\\_`, …) at `idx`, if one starts there."""
    if text.startswith("\\", idx) and idx + 1 < len(text) and text[idx + 1] in _ESCAPABLE:
        return idx + 2
    return None


def _try_render_escape(text: str, idx: int) -> tuple[str, int] | None:
    end = _escape_end(text, idx)
    if end is None:
        return None
    return html.escape(text[idx + 1]), end


def _unescape(text: str) -> str:
    """Drop the backslash of each backslash escape, as CommonMark does in link URLs and titles."""
    out: list[str] = []
    idx = 0
    while idx < len(text):
        if _escape_end(text, idx) is not None:
            idx += 1
        out.append(text[idx])
        idx += 1
    return "".join(out)


def _try_render_code(scan: _InlineScan, idx: int) -> tuple[str, int] | None:
    token = scan.backtick_token(idx)
    if token is None:
        return None
    width, end = token
    if idx + width == end:
        return scan.text[idx:end], end
    # A hard break inside a code span is a plain line ending, which renders as a
    # space; a backslash before it stays.
    code = scan.text[idx + width : end - width].replace(_SPACES_BREAK, " ").replace(_BACKSLASH_BREAK, " ")
    return f"<code>{html.escape(code)}</code>", end


def _inline_token_end(scan: _InlineScan, idx: int) -> int | None:
    """Return the index after a backslash escape, code span, autolink, link or bare
    URL starting at `idx`.

    Emphasis scans jump over these tokens, so a `*` inside a URL or code span, or
    an escaped `\\*`, never closes emphasis.
    """
    text = scan.text
    end = _escape_end(text, idx)
    if end is None and (token := scan.backtick_token(idx)) is not None:
        end = token[1]
    if end is None and (target := _autolink_target(text, idx)) is not None:
        end = idx + len(target) + 2
    if end is None and (span := _link_span(scan, idx)) is not None:
        # A link label renders nested reference links as text, so emphasis may close inside them.
        if scan.allow_links or text[span[0] + 1] != "[":
            end = span[1] + 1
    if end is None and scan.allow_links:
        end = _bare_url_end(text, idx)
    return end


_ALLOWED_URL_SCHEMES = frozenset({"http", "https", "mailto", ""})


_SCHEME_END_RE = re.compile(r"[:/?#]")


def _is_safe_url(url: str) -> bool:
    """Check if a URL uses a safe scheme (http, https, mailto, or relative).

    As in RFC 3986, only a colon before the first `/`, `?` or `#` ends a scheme, so
    relative references such as `./folge?t=01:20` or `#t=1:20` keep their link.
    """
    match = _SCHEME_END_RE.search(url)
    if match is None or match.group() != ":":
        return True  # relative URL, no scheme
    scheme = url[: match.start()].lower().strip()
    return scheme in _ALLOWED_URL_SCHEMES


# CommonMark URI autolink: a scheme of 2-32 characters, a colon, no spaces or `<>`.
_URI_AUTOLINK = r"[A-Za-z][A-Za-z0-9+.\-]{1,31}:[^\s<>]*"
_EMAIL_AUTOLINK_RE = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)*"
)
_AUTOLINK_RE = re.compile(rf"<({_URI_AUTOLINK}|{_EMAIL_AUTOLINK_RE.pattern})>")
# Characters an address may keep unencoded in a `mailto:` URI (RFC 6068 `some-delims`
# plus unreserved); `&`, `=`, `#`, `?`, `/` and `%` are percent-encoded.
_MAILTO_SAFE = "@!$'*+.-_~"


def _autolink_target(text: str, idx: int) -> str | None:
    """Return the target of a `<…>` autolink at `idx` (any scheme), if one starts there."""
    match = _AUTOLINK_RE.match(text, idx)
    return match[1] if match else None


def _try_render_autolink(text: str, idx: int, *, allow_links: bool) -> tuple[str, int] | None:
    """Render `<https://…>` or `<name@example.org>` as a link.

    Other schemes, and any autolink where links are not allowed, are consumed whole
    as escaped text, so nothing inside the angle brackets turns into markup.
    """
    target = _autolink_target(text, idx)
    if target is None:
        return None
    end = idx + len(target) + 2
    if not allow_links:
        return html.escape(text[idx:end]), end
    if _EMAIL_AUTOLINK_RE.fullmatch(target) is not None:
        # Encode `#`, `?`, `/`, `%` and the like so the whole address stays the recipient.
        href = "mailto:" + urllib.parse.quote(target, safe=_MAILTO_SAFE)
    elif _is_safe_url(target):
        href = target
    else:
        return html.escape(text[idx:end]), end
    return f'<a href="{html.escape(href, quote=True)}">{html.escape(target)}</a>', end


# A destination followed by whitespace and a title in "…", '…' or (…).
# Backslash escapes inside a title (`\\"`) do not end it.
_LINK_TITLE_RE = re.compile(
    r"(?P<url>\S+)\s+(?:\"(?P<dq>(?:[^\"\\]|\\.)*)\"|'(?P<sq>(?:[^'\\]|\\.)*)'|\((?P<pt>(?:[^()\\]|\\.)*)\))"
)


_REFERENCE_ID = r"\[(?P<id>(?:\\[^\r\n]|[^\[\]\\`\r\n]){1,999})\]"
_REFERENCE_USE_RE = re.compile(_REFERENCE_ID)
_REFERENCE_DEFINITION_RE = re.compile(r" {0,3}" + _REFERENCE_ID + r":[ \t]*(?P<destination>\S.*)")


def _reference_key(match: re.Match[str]) -> str:
    return _unescape(match["id"]).strip().casefold()


def _link_span(scan: _InlineScan, idx: int) -> tuple[int, int] | None:
    """Return the indices of `]` and of the final delimiter of a link starting at `idx`."""
    text = scan.text
    if not text.startswith("[", idx):
        return None
    if idx in scan.link_spans:
        return scan.link_spans[idx]
    span = None
    close = scan.label_end(idx + 1)
    if close is not None and text.startswith("(", close + 1):
        if (end := _find_link_destination_end(scan, close + 1)) is not None:
            span = (close, end)

    if scan.references and (close := scan.reference_label_end(idx)) is not None:
        # A reference suffix inside an inline destination or title belongs to
        # that inline link. A suffix beyond it can follow code in the label.
        if span is None or close > span[1]:
            ref = _REFERENCE_USE_RE.match(text, close + 1)
            if ref and _reference_key(ref) in scan.references:
                span = (close, ref.end() - 1)
    scan.link_spans[idx] = span
    return span


# Escaped brackets cannot delimit reference labels. An escaped backslash consumes its pair.
_BRACKET_OR_ESCAPE_RE = re.compile(r"\\[^\r\n]|[\[\]]")
_REFERENCE_DELIMITER_RE = re.compile(_BRACKET_OR_ESCAPE_RE.pattern + r"|[`<]")


def _is_escaped(text: str, pos: int) -> bool:
    """Whether the character at `pos` follows an odd number of backslashes."""
    backslashes = 0
    while pos - backslashes > 0 and text[pos - backslashes - 1] == "\\":
        backslashes += 1
    return backslashes % 2 == 1


def _try_render_link(scan: _InlineScan, idx: int, *, image: bool = False) -> tuple[str, int] | None:
    """Render a link at `idx`; with `image`, the link part of an image after its `!`.

    An image becomes a plain link whose text is the alt text (the URL when the alt
    text is empty); it never renders an `<img>`.
    """
    text = scan.text
    span = _link_span(scan, idx)
    if span is None:
        return None
    close, end = span
    destination = text[close + 2 : end].strip()
    if text[close + 1] == "[":
        destination = scan.references[_unescape(destination).strip().casefold()]
        url, title = _split_link_title(destination)
        if url.startswith("<") and url.endswith(">"):
            url = url[1:-1]
    else:
        url, title = _split_link_title(destination)
    url = _unescape(url)
    title = None if title is None else _unescape(title)
    label_html = _render_inline(text[idx + 1 : close], scan.references, allow_links=False)
    if image and not label_html.strip():
        label_html = html.escape(url)
    if not _is_safe_url(url):
        # Render label text only, skip the dangerous link
        return label_html, end + 1
    href = html.escape(url, quote=True)
    title_attr = "" if title is None else f' title="{html.escape(title, quote=True)}"'
    return f'<a href="{href}"{title_attr}>{label_html}</a>', end + 1


def _split_link_title(destination: str) -> tuple[str, str | None]:
    """Split `url "title"` into URL and title; anything else is all URL, as before."""
    match = _LINK_TITLE_RE.fullmatch(destination)
    if match is None:
        return destination, None
    title = next(group for group in (match.group("dq"), match.group("sq"), match.group("pt")) if group is not None)
    return match.group("url"), title


def _find_link_destination_end(scan: _InlineScan, opener: int) -> int | None:
    """Pair destination parentheses, skipping escapes and quoted titles.

    Remember nested pairs and unclosed openers too: several labels may probe
    the same stretch of text while choosing between inline and reference links.
    """
    ends = scan.destination_ends
    if opener in ends:
        return ends[opener]
    text = scan.text
    opens = [opener]
    pos = opener + 1
    while pos < len(text):
        if (token_end := _destination_token_end(text, pos)) is not None:
            pos = token_end
            continue
        char = text[pos]
        if char == "(":
            if pos in ends:
                end = ends[pos]
                if end is None:
                    break
                pos = end + 1
                continue
            opens.append(pos)
        elif char == ")":
            ends[opens.pop()] = pos
            if not opens:
                return pos
        pos += 1
    for unclosed in opens:
        ends[unclosed] = None
    return None


def _destination_token_end(text: str, pos: int) -> int | None:
    if text[pos] in "\"'" and text[pos - 1].isspace():
        return _quoted_title_end(text, pos)
    return _escape_end(text, pos)


def _quoted_title_end(text: str, pos: int) -> int | None:
    """Return the index after a quoted title at `pos` that is followed by the link's `)`."""
    quote_end = pos + 1
    while quote_end < len(text) and text[quote_end] != text[pos]:
        quote_end = _escape_end(text, quote_end) or quote_end + 1
    if quote_end >= len(text):
        return None
    after = quote_end + 1
    while after < len(text) and text[after].isspace():
        after += 1
    if after >= len(text) or text[after] != ")":
        return None
    return quote_end + 1


# GFM extended autolink: `http://` or `https://`, a domain character, then anything
# up to whitespace, `<` or a backtick; trailing punctuation is trimmed afterwards.
_BARE_URL_RE = re.compile(r"(?i:https?)://[\w-][^\s<`]*")
# A bare URL starts at the start of the text, after whitespace or after one of these.
_BARE_URL_PRECEDERS = frozenset("*_~([\"'„‚“‘«»‹›")
# Punctuation at the end of a bare URL belongs to the sentence, not to the URL.
_BARE_URL_TRAILING = frozenset("?!.,:;*_~'\"“”„‚‘’»«›‹")
_BARE_URL_BRACKETS = {")": "(", "]": "["}


def _bare_url_end(text: str, idx: int) -> int | None:
    """Return the index after a bare `http(s)://` URL starting at `idx`, if one does.

    As in GFM, trailing punctuation is not part of the URL, and neither is a
    trailing `)` or `]` without a matching opener inside the URL; backslash-escaped
    punctuation stays. A backtick ends the URL, so a code span after it renders.
    """
    if text[idx] not in "hH" or (idx > 0 and not text[idx - 1].isspace() and text[idx - 1] not in _BARE_URL_PRECEDERS):
        return None
    match = _BARE_URL_RE.match(text, idx)
    if match is None:
        return None
    end = match.end()
    if end < len(text) and _is_escaped(text, end) and (text[end] in _ESCAPABLE or text[end] == _BACKSLASH_BREAK):
        # The URL stopped at an escaped character or a backslash break: leave the backslash to it.
        end -= 1
    unmatched = {
        closer: text.count(closer, idx, end) - text.count(opener, idx, end)
        for closer, opener in _BARE_URL_BRACKETS.items()
    }
    while end > idx and not _is_escaped(text, end - 1):
        char = text[end - 1]
        if char in _BARE_URL_TRAILING:
            end -= 1
        elif char in unmatched and unmatched[char] > 0:
            unmatched[char] -= 1
            end -= 1
        else:
            break
    # The domain must survive the trimming, so `https://_` is no URL.
    return end if end > text.index("://", idx) + 3 else None


def _try_render_bare_url(text: str, idx: int, *, allow_links: bool) -> tuple[str, int] | None:
    """Link a bare `http(s)://` URL; backslash escapes in it count as in link URLs.

    Where links are not allowed (in a link label) it is no token, so the label
    renders as before.
    """
    if not allow_links:
        return None
    end = _bare_url_end(text, idx)
    if end is None:
        return None
    url = _unescape(text[idx:end])
    if not _is_safe_url(url):
        return html.escape(url), end
    return f'<a href="{html.escape(url, quote=True)}">{html.escape(url)}</a>', end


def _try_render_strikethrough(scan: _InlineScan, idx: int, *, allow_links: bool) -> tuple[str, int] | None:
    """Render `~~text~~` as `<s>`, which Wagtail's `strikethrough` feature keeps (it drops `<del>`).

    The opener must be followed and the closer preceded by non-whitespace; a run of
    one or of three or more `~` neither opens nor closes.
    """
    text = scan.text
    if not text.startswith("~~", idx) or text.startswith("~~~", idx):
        return None
    if idx > 0 and text[idx - 1] == "~" and not _is_escaped(text, idx - 1):
        return None
    if idx + 2 >= len(text) or text[idx + 2].isspace():
        return None
    end = _find_strikethrough_closer(scan, idx + 2)
    if end is None:
        return None
    return f"<s>{_render_inline(text[idx + 2 : end], scan.references, allow_links=allow_links)}</s>", end + 2


def _find_strikethrough_closer(scan: _InlineScan, start: int) -> int | None:
    """Return the index of the `~~` run that closes strikethrough, outside escapes,
    code spans, autolinks, links and bare URLs."""
    text = scan.text
    if scan.search_failed("strike", "~", start):
        return None
    pos = start
    while pos < len(text):
        if (token_end := _inline_token_end(scan, pos)) is not None:
            pos = token_end
            continue
        if text[pos] == "~":
            run_end = pos
            while run_end < len(text) and text[run_end] == "~":
                run_end += 1
            if run_end - pos == 2 and not text[pos - 1].isspace():
                return pos
            pos = run_end
            continue
        pos += 1
    scan.record_failed_search("strike", "~", start)
    return None


_EMPHASIS_MARKERS = ("*", "_")


# An `_` opener with this many unescaped `_` right before it lies too deep in a
# run to open emphasis; this bounds the look-back and keeps long runs linear.
_MAX_UNDERSCORES_BEFORE_OPENER = 3


def _can_open_emphasis(text: str, idx: int, marker: str = "*", *, start: int | None = None) -> bool:
    """Whether an opener whose last delimiter is at `idx` can open emphasis.

    It must be followed by non-whitespace. A `*` must not be flanked by
    alphanumerics on both sides (simplified CommonMark flanking rule). For `_`,
    `start` is the opener's first delimiter: the `_` run it belongs to must not
    follow a letter or digit at all, so `snake_case_name` stays literal.
    """
    after = idx + 1
    if after >= len(text) or text[after].isspace():
        return False
    if marker == "_":
        run_start = idx if start is None else start
        before = 0
        while run_start > 0 and text[run_start - 1] == "_" and not _is_escaped(text, run_start - 1):
            before += 1
            if before >= _MAX_UNDERSCORES_BEFORE_OPENER:
                return False
            run_start -= 1
        return not (run_start > 0 and text[run_start - 1].isalnum())
    return not (idx > 0 and text[idx - 1].isalnum() and text[after].isalnum())


def _can_close_emphasis(text: str, pos: int, end: int, marker: str) -> bool:
    """Whether the delimiter run `text[pos:end]` can close emphasis: it follows
    non-whitespace, and a `_` run is not followed by a letter or digit."""
    if text[pos - 1].isspace():
        return False
    return marker == "*" or not (end < len(text) and text[end].isalnum())


def _try_render_triple(scan: _InlineScan, idx: int, marker: str, *, allow_links: bool) -> tuple[str, int] | None:
    """Render a `***` (or `___`) opener as CommonMark does for the usual closers.

    The first closing run of the same marker after it decides the nesting:
    `***a***` is `<em><strong>a</strong></em>`, `***a** b*` is
    `<em><strong>a</strong> b</em>` and `***a* b**` is
    `<strong><em>a</em> b</strong>`. Markers without a matching closer stay
    literal and the rest renders normally.
    """
    text = scan.text
    single, double, triple = marker, marker * 2, marker * 3
    if not text.startswith(triple, idx) or text.startswith(marker * 4, idx):
        return None
    if not _can_open_emphasis(text, idx + 2, marker, start=idx) or (
        idx > 0 and text[idx - 1] == marker and not _is_escaped(text, idx - 1)
    ):
        return None
    closer = _find_closing_run(scan, idx + 3, marker)
    if closer is None:
        return triple, idx + 3
    pos, run = closer
    inner = _render_inline(text[idx + 3 : pos], scan.references, allow_links=allow_links)
    if run >= 3:
        return f"<em><strong>{inner}</strong></em>", pos + 3
    if run == 2:
        em_end = _find_em_closer(scan, pos + 2, marker)
        if em_end is None:
            return single, idx + 1
        rest = _render_inline(text[pos + 2 : em_end], scan.references, allow_links=allow_links)
        return f"<em><strong>{inner}</strong>{rest}</em>", em_end + 1
    strong_end = _find_strong_closer(scan, pos + 1, marker)
    if strong_end is None:
        return double, idx + 2
    rest = _render_inline(text[pos + 1 : strong_end], scan.references, allow_links=allow_links)
    return f"<strong><em>{inner}</em>{rest}</strong>", strong_end + 2


def _find_closing_run(scan: _InlineScan, start: int, marker: str) -> tuple[int, int] | None:
    """Return position and length of the first `marker` run after `start` that can
    close emphasis, outside escapes, code spans, autolinks and links."""
    text = scan.text
    if scan.search_failed("run", marker, start):
        return None
    pos = start
    while pos < len(text):
        if (token_end := _inline_token_end(scan, pos)) is not None:
            pos = token_end
            continue
        if text[pos] == marker:
            run_end = pos
            while run_end < len(text) and text[run_end] == marker:
                run_end += 1
            if _can_close_emphasis(text, pos, run_end, marker):
                return pos, run_end - pos
            pos = run_end
            continue
        pos += 1
    scan.record_failed_search("run", marker, start)
    return None


def _try_render_strong(scan: _InlineScan, idx: int, marker: str, *, allow_links: bool) -> tuple[str, int] | None:
    text = scan.text
    if not text.startswith(marker * 2, idx):
        return None
    if marker == "_" and not _can_open_emphasis(text, idx + 1, marker, start=idx):
        return None
    end = _find_strong_closer(scan, idx + 2, marker)
    if end is None:
        return None
    inner = text[idx + 2 : end]
    return f"<strong>{_render_inline(inner, scan.references, allow_links=allow_links)}</strong>", end + 2


def _find_strong_closer(scan: _InlineScan, start: int, marker: str) -> int | None:
    """Return the index of the next `**` (or `__` whose whole run can close)
    outside escapes, code spans, autolinks and links."""
    text = scan.text
    if scan.search_failed("strong", marker, start):
        return None
    double = marker * 2
    pos = start
    while pos < len(text):
        if (token_end := _inline_token_end(scan, pos)) is not None:
            pos = token_end
            continue
        if text.startswith(double, pos):
            if marker == "*":
                return pos
            run_end = pos + 2
            while run_end < len(text) and text[run_end] == marker:
                run_end += 1
            if _can_close_emphasis(text, pos, run_end, marker):
                return pos
            pos = run_end
            continue
        pos += 1
    scan.record_failed_search("strong", marker, start)
    return None


def _try_render_em(scan: _InlineScan, idx: int, marker: str, *, allow_links: bool) -> tuple[str, int] | None:
    text = scan.text
    # A marker right before another one belongs to a double run that found no
    # closer; it stays literal instead of opening emphasis that closes on its own run.
    if not text.startswith(marker, idx) or text.startswith(marker * 2, idx):
        return None
    if not _can_open_emphasis(text, idx, marker):
        return None
    end = _find_em_closer(scan, idx + 1, marker)
    if end is None:
        return None
    inner = text[idx + 1 : end]
    return f"<em>{_render_inline(inner, scan.references, allow_links=allow_links)}</em>", end + 1


def _find_em_closer(scan: _InlineScan, start: int, marker: str) -> int | None:
    """Return the index of the single `marker` that closes emphasis, outside
    escapes, code spans, autolinks and links. A `_` run that cannot close as a
    whole (it follows whitespace or precedes a letter or digit) is skipped."""
    text = scan.text
    if scan.search_failed("em", marker, start):
        return None
    double = marker * 2
    pos = start
    while pos < len(text):
        if (token_end := _inline_token_end(scan, pos)) is not None:
            pos = token_end
            continue
        if marker == "_" and text[pos] == marker:
            run_end = pos + 1
            while run_end < len(text) and text[run_end] == marker:
                run_end += 1
            # Pairs in the run belong to nested strong emphasis; an odd run leaves
            # its last `_` to close this one.
            if _can_close_emphasis(text, pos, run_end, marker) and (run_end - pos) % 2 == 1:
                return run_end - 1
            pos = run_end
            continue
        if text.startswith(double, pos):
            # A double run belongs to nested strong emphasis, not to this marker.
            pos += 2
            continue
        if text[pos] == marker and _can_close_emphasis(text, pos, pos + 1, marker):
            return pos
        pos += 1
    scan.record_failed_search("em", marker, start)
    return None
