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
    - Autolinks: `<https://…>`, `<mailto:…>` and `<name@example.org>`
    - Links and autolinks only accept `http`, `https`, `mailto` and relative
      URLs; any other scheme renders as plain text
    - Inline code: `` `code` ``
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
    """
    return _render_blocks(markdown_text, depth=0) + "\n"


def _render_blocks(markdown_text: str, *, depth: int) -> str:
    """Render block Markdown; `depth` counts the blockquotes around the text."""
    renderer = _BlockRenderer(depth)
    for raw in markdown_text.splitlines():
        _consume_markdown_line(renderer, raw)

    renderer.flush_blocks()
    return "\n".join(renderer.out).rstrip()


@dataclass
class _OpenList:
    kind: str  # "ul" | "ol"
    indent: int  # indentation of this list's item markers
    item_open: bool = False
    item_lines: list[str] = field(default_factory=list)
    # True once "<li>text" was written because a nested list opened in the item.
    item_head_written: bool = False


class _BlockRenderer:
    def __init__(self, depth: int = 0) -> None:
        self.depth = depth
        self.out: list[str] = []
        self.paragraph_lines: list[str] = []
        self.lists: list[_OpenList] = []
        self.quote_lines: list[str] = []

    @property
    def in_list(self) -> bool:
        return bool(self.lists)

    def flush_paragraph(self) -> None:
        if not self.paragraph_lines:
            return
        text = " ".join(line.strip() for line in self.paragraph_lines if line.strip())
        if text:
            self.out.append(f"<p>{_render_inline(text)}</p>")
        self.paragraph_lines = []

    def close_list(self) -> None:
        """Close every open list, innermost first."""
        while self.lists:
            self._pop_list()

    def flush_quote(self) -> None:
        """Render the collected blockquote lines as one `<blockquote>`."""
        if not self.quote_lines:
            return
        inner = _render_blocks("\n".join(self.quote_lines), depth=self.depth + 1)
        self.out.extend(["<blockquote>", inner, "</blockquote>"] if inner else ["<blockquote></blockquote>"])
        self.quote_lines = []

    def flush_blocks(self) -> None:
        """End the open paragraph, lists and blockquote."""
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

    def add_list_item(self, kind: str, indent: int, text: str, *, start: str = "1") -> None:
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

    def add_item_continuation(self, text: str) -> None:
        """Append a continuation line to the innermost open list item."""
        self.lists[-1].item_lines.append(text)

    def add_heading(self, level: int, text: str) -> None:
        self.out.append(f"<h{level}>{_render_inline(text)}</h{level}>")

    def add_paragraph_line(self, line: str) -> None:
        self.paragraph_lines.append(line)

    def _open_list(self, kind: str, indent: int, start: str) -> None:
        self.out.append(f"<{kind}>" if start == "1" else f'<{kind} start="{start}">')
        self.lists.append(_OpenList(kind=kind, indent=indent))

    def _pop_list(self) -> None:
        current = self.lists.pop()
        self._close_item(current)
        self.out.append(f"</{current.kind}>")

    def _write_item_head(self, current: _OpenList) -> None:
        if current.item_head_written:
            return
        self.out.append(f"<li>{_render_item_text(current.item_lines)}")
        current.item_lines = []
        current.item_head_written = True

    def _close_item(self, current: _OpenList) -> None:
        if not current.item_open:
            return
        text = _render_item_text(current.item_lines)
        if current.item_head_written:
            if text:
                self.out.append(text)
            self.out.append("</li>")
        else:
            self.out.append(f"<li>{text}</li>")
        current.item_open = False
        current.item_lines = []
        current.item_head_written = False


_NESTED_LIST_MIN_EXTRA_INDENT = 2
_TAB_WIDTH = 4


def _render_item_text(lines: list[str]) -> str:
    return _render_inline(" ".join(line.strip() for line in lines if line.strip()))


def _split_indent(line: str) -> tuple[int, str]:
    """Return the width of the leading whitespace (tabs to the next multiple of
    four columns) and the rest of the line."""
    body = line.lstrip(" \t")
    return len(line[: len(line) - len(body)].expandtabs(_TAB_WIDTH)), body


def _consume_markdown_line(renderer: _BlockRenderer, raw: str) -> None:
    line = raw.rstrip()
    if not line.strip():
        renderer.flush_blocks()
        return

    # Checked before lists, so `* * *` or `- - -` never becomes a list item.
    if _THEMATIC_BREAK_RE.match(line) is not None:
        renderer.add_thematic_break()
        return

    if renderer.in_list:
        indent, body = _split_indent(line)
        if indent > 0:
            if not _add_list_item(renderer, body, indent):
                renderer.add_item_continuation(body)
            return

    if renderer.depth < _MAX_QUOTE_DEPTH and (match := _QUOTE_RE.match(line)) is not None:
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
        _add_list_item(renderer, line, 0)
        return

    renderer.close_list()
    renderer.add_paragraph_line(line)


def _add_list_item(renderer: _BlockRenderer, body: str, indent: int) -> bool:
    """Add `body` as a list item at `indent` if it is one; return whether it was."""
    if (match := _UL_ITEM_RE.match(body)) is not None:
        renderer.add_list_item("ul", indent, match.group("text").strip())
        return True
    if (match := _OL_ITEM_RE.match(body)) is not None:
        renderer.add_list_item("ol", indent, match.group("text").strip(), start=_list_start(match.group("num")))
        return True
    return False


def _list_start(num: str) -> str:
    """Return an item number as ASCII digits without leading zeros.

    Works digit by digit, so any length stays exact and other decimal digits that
    `\\d` matches are converted instead of copied into the attribute.
    """
    return "".join(str(int(digit)) for digit in num).lstrip("0") or "0"


class _InlineScan:
    """Scan state for one `_render_inline` call; it is dropped when the call returns.

    It indexes the unescaped `]` positions once and remembers the earliest start
    from which a closer search failed, so many `[` or emphasis openers without a
    closer cost one scan of the text instead of one each.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self._close_brackets: list[int] | None = None
        self._failed_from: dict[tuple[str, str], int] = {}

    def label_end(self, start: int) -> int | None:
        """Return the index of the first `]` at or after `start` that is not escaped."""
        if self._close_brackets is None:
            self._close_brackets = [m.end() - 1 for m in _UNESCAPED_CLOSE_BRACKET_RE.finditer(self.text)]
        pos = bisect.bisect_left(self._close_brackets, start)
        return self._close_brackets[pos] if pos < len(self._close_brackets) else None

    def search_failed(self, kind: str, marker: str, start: int) -> bool:
        """Whether a `kind` closer search for `marker` already failed from `start` or earlier."""
        failed = self._failed_from.get((kind, marker))
        return failed is not None and start >= failed

    def record_failed_search(self, kind: str, marker: str, start: int) -> None:
        key = (kind, marker)
        self._failed_from[key] = min(start, self._failed_from.get(key, start))


def _render_inline(text: str, *, allow_links: bool = True) -> str:
    """Render inline Markdown; `allow_links=False` keeps link labels free of nested anchors."""
    out: list[str] = []
    scan = _InlineScan(text)
    idx = 0
    while idx < len(text):
        rendered = _try_render_inline_token(scan, idx, allow_links=allow_links)
        if rendered is None:
            out.append(html.escape(text[idx]))
            idx += 1
            continue
        rendered_html, next_idx = rendered
        out.append(rendered_html)
        idx = next_idx

    return "".join(out)


def _try_render_inline_token(scan: _InlineScan, idx: int, *, allow_links: bool) -> tuple[str, int] | None:
    text = scan.text
    rendered = _try_render_escape(text, idx)
    if rendered is None:
        rendered = _try_render_code(text, idx)
    if rendered is None:
        rendered = _try_render_autolink(text, idx, allow_links=allow_links)
    if rendered is None and allow_links:
        rendered = _try_render_link(scan, idx)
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


def _code_span_end(text: str, idx: int) -> int | None:
    """Return the index after the code span that starts at `idx`, if one does."""
    if not text.startswith("`", idx):
        return None
    end = text.find("`", idx + 1)
    return None if end == -1 else end + 1


def _try_render_code(text: str, idx: int) -> tuple[str, int] | None:
    end = _code_span_end(text, idx)
    if end is None:
        return None
    return f"<code>{html.escape(text[idx + 1 : end - 1])}</code>", end


def _inline_token_end(scan: _InlineScan, idx: int) -> int | None:
    """Return the index after a backslash escape, code span, autolink or link starting at `idx`.

    Emphasis scans jump over these tokens, so a `*` inside a URL or code span, or
    an escaped `\\*`, never closes emphasis.
    """
    text = scan.text
    end = _escape_end(text, idx)
    if end is None:
        end = _code_span_end(text, idx)
    if end is None and (target := _autolink_target(text, idx)) is not None:
        end = idx + len(target) + 2
    if end is None and (span := _link_span(scan, idx)) is not None:
        end = span[1] + 1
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
_URI_AUTOLINK_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{1,31}:[^\s<>]*")
_EMAIL_AUTOLINK_RE = re.compile(
    r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)*"
)
# Characters an address may keep unencoded in a `mailto:` URI (RFC 6068 `some-delims`
# plus unreserved); `&`, `=`, `#`, `?`, `/` and `%` are percent-encoded.
_MAILTO_SAFE = "@!$'*+.-_~"


def _autolink_target(text: str, idx: int) -> str | None:
    """Return the target of a `<…>` autolink at `idx` (any scheme), if one starts there."""
    if not text.startswith("<", idx):
        return None
    close = text.find(">", idx + 1)
    if close == -1:
        return None
    target = text[idx + 1 : close]
    if _EMAIL_AUTOLINK_RE.fullmatch(target) is None and _URI_AUTOLINK_RE.fullmatch(target) is None:
        return None
    return target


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


def _link_span(scan: _InlineScan, idx: int) -> tuple[int, int] | None:
    """Return the indices of `]` and of the closing `)` of a link starting at `idx`."""
    text = scan.text
    if not text.startswith("[", idx):
        return None
    close = scan.label_end(idx + 1)
    if close is None or close + 1 >= len(text) or text[close + 1] != "(":
        return None
    end = _find_link_destination_end(text, close + 2)
    if end is None:
        return None
    return close, end


# A `]` after an even number of backslashes (none counts), so it is not escaped.
_UNESCAPED_CLOSE_BRACKET_RE = re.compile(r"(?<!\\)(?:\\\\)*\]")


def _is_escaped(text: str, pos: int) -> bool:
    """Whether the character at `pos` follows an odd number of backslashes."""
    backslashes = 0
    while pos - backslashes > 0 and text[pos - backslashes - 1] == "\\":
        backslashes += 1
    return backslashes % 2 == 1


def _try_render_link(scan: _InlineScan, idx: int) -> tuple[str, int] | None:
    text = scan.text
    span = _link_span(scan, idx)
    if span is None:
        return None
    close, end = span
    url, title = _split_link_title(text[close + 2 : end].strip())
    url = _unescape(url)
    title = None if title is None else _unescape(title)
    label_html = _render_inline(text[idx + 1 : close], allow_links=False)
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


def _find_link_destination_end(text: str, start: int) -> int | None:
    """Return the index of the `)` that closes a link destination starting at `start`.

    Parentheses inside the destination must be balanced, as in CommonMark, so URLs
    such as `https://en.wikipedia.org/wiki/Python_(programming_language)` stay whole.
    A quoted title after whitespace (`"…"` or `'…'`) whose closing quote is followed
    only by optional whitespace and `)` is skipped whole, so a `)` in it does not
    end the link. Returns None when the destination is never closed.
    """
    depth = 0
    pos = start
    while pos < len(text):
        if (escape_end := _escape_end(text, pos)) is not None:
            pos = escape_end
            continue
        char = text[pos]
        if char in "\"'" and pos > start and text[pos - 1].isspace():
            title_end = _quoted_title_end(text, pos)
            if title_end is not None:
                pos = title_end
                continue
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                return pos
            depth -= 1
        pos += 1
    return None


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
    inner = _render_inline(text[idx + 3 : pos], allow_links=allow_links)
    if run >= 3:
        return f"<em><strong>{inner}</strong></em>", pos + 3
    if run == 2:
        em_end = _find_em_closer(scan, pos + 2, marker)
        if em_end is None:
            return single, idx + 1
        rest = _render_inline(text[pos + 2 : em_end], allow_links=allow_links)
        return f"<em><strong>{inner}</strong>{rest}</em>", em_end + 1
    strong_end = _find_strong_closer(scan, pos + 1, marker)
    if strong_end is None:
        return double, idx + 2
    rest = _render_inline(text[pos + 1 : strong_end], allow_links=allow_links)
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
    return f"<strong>{_render_inline(inner, allow_links=allow_links)}</strong>", end + 2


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
    return f"<em>{_render_inline(inner, allow_links=allow_links)}</em>", end + 1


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
