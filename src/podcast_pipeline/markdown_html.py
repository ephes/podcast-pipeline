from __future__ import annotations

import html
import re
import urllib.parse
from dataclasses import dataclass, field

_HEADING_RE = re.compile(r"^(?P<level>#{1,6})\s+(?P<text>.+?)\s*$")
_UL_ITEM_RE = re.compile(r"^(?P<bullet>[-*+])\s+(?P<text>.+?)\s*$")
_OL_ITEM_RE = re.compile(r"^(?P<num>\d+)\.\s+(?P<text>.+?)\s*$")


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
    - Inline links: `[label](url)` and `[label](url "title")` (titles in `"…"`,
      `'…'` or `(…)` become a `title` attribute); parentheses in the URL must be
      balanced
    - Autolinks: `<https://…>`, `<mailto:…>` and `<name@example.org>`
    - Links and autolinks only accept `http`, `https`, `mailto` and relative
      URLs; any other scheme renders as plain text
    - Inline code: `` `code` ``
    - Inline emphasis: `*em*`, `**strong**` and `***both***` (best-effort,
      including `***a** b*` and `***a* b**`); a single `*` opens emphasis only
      before non-whitespace and not between two letters or digits, and closes it
      only after non-whitespace, so `2*3*4` and `a * b * c` stay literal
      (intraword `foo*bar*` emphasis is not supported)
    """
    renderer = _BlockRenderer()
    for raw in markdown_text.splitlines():
        _consume_markdown_line(renderer, raw)

    renderer.flush_paragraph()
    renderer.close_list()
    return "\n".join(renderer.out).rstrip() + "\n"


@dataclass
class _OpenList:
    kind: str  # "ul" | "ol"
    indent: int  # indentation of this list's item markers
    item_open: bool = False
    item_lines: list[str] = field(default_factory=list)
    # True once "<li>text" was written because a nested list opened in the item.
    item_head_written: bool = False


class _BlockRenderer:
    def __init__(self) -> None:
        self.out: list[str] = []
        self.paragraph_lines: list[str] = []
        self.lists: list[_OpenList] = []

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
        renderer.flush_paragraph()
        renderer.close_list()
        return

    if renderer.in_list:
        indent, body = _split_indent(line)
        if indent > 0:
            if not _add_list_item(renderer, body, indent):
                renderer.add_item_continuation(body)
            return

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


def _render_inline(text: str, *, allow_links: bool = True) -> str:
    """Render inline Markdown; `allow_links=False` keeps link labels free of nested anchors."""
    out: list[str] = []
    idx = 0
    while idx < len(text):
        rendered = _try_render_inline_token(text, idx, allow_links=allow_links)
        if rendered is None:
            out.append(html.escape(text[idx]))
            idx += 1
            continue
        rendered_html, next_idx = rendered
        out.append(rendered_html)
        idx = next_idx

    return "".join(out)


def _try_render_inline_token(text: str, idx: int, *, allow_links: bool) -> tuple[str, int] | None:
    rendered = _try_render_code(text, idx)
    if rendered is None:
        rendered = _try_render_autolink(text, idx, allow_links=allow_links)
    if rendered is None and allow_links:
        rendered = _try_render_link(text, idx)
    for parser in (_try_render_triple, _try_render_strong, _try_render_em):
        if rendered is not None:
            break
        rendered = parser(text, idx, allow_links=allow_links)
    return rendered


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


def _inline_token_end(text: str, idx: int) -> int | None:
    """Return the index after a code span, autolink or link starting at `idx`.

    Emphasis scans jump over these tokens, so a `*` inside a URL or code span
    never closes emphasis.
    """
    end = _code_span_end(text, idx)
    if end is None and (target := _autolink_target(text, idx)) is not None:
        end = idx + len(target) + 2
    if end is None and (span := _link_span(text, idx)) is not None:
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
_LINK_TITLE_RE = re.compile(r"(?P<url>\S+)\s+(?:\"(?P<dq>[^\"]*)\"|'(?P<sq>[^']*)'|\((?P<pt>[^()]*)\))")


def _link_span(text: str, idx: int) -> tuple[int, int] | None:
    """Return the indices of `]` and of the closing `)` of a link starting at `idx`."""
    if not text.startswith("[", idx):
        return None
    close = text.find("]", idx + 1)
    if close == -1 or close + 1 >= len(text) or text[close + 1] != "(":
        return None
    end = _find_link_destination_end(text, close + 2)
    if end is None:
        return None
    return close, end


def _try_render_link(text: str, idx: int) -> tuple[str, int] | None:
    span = _link_span(text, idx)
    if span is None:
        return None
    close, end = span
    url, title = _split_link_title(text[close + 2 : end].strip())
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
    quote_end = text.find(text[pos], pos + 1)
    if quote_end == -1:
        return None
    after = quote_end + 1
    while after < len(text) and text[after].isspace():
        after += 1
    if after >= len(text) or text[after] != ")":
        return None
    return quote_end + 1


def _can_open_emphasis(text: str, idx: int) -> bool:
    """A `*` opens emphasis only when followed by non-whitespace and not flanked by
    alphanumerics on both sides (simplified CommonMark flanking rule)."""
    after = idx + 1
    if after >= len(text) or text[after].isspace():
        return False
    return not (idx > 0 and text[idx - 1].isalnum() and text[after].isalnum())


def _try_render_triple(text: str, idx: int, *, allow_links: bool) -> tuple[str, int] | None:
    """Render a `***` opener as CommonMark does for the usual closers.

    The first closing `*` run after it decides the nesting: `***a***` is
    `<em><strong>a</strong></em>`, `***a** b*` is `<em><strong>a</strong> b</em>`
    and `***a* b**` is `<strong><em>a</em> b</strong>`. Stars without a matching
    closer stay literal and the rest renders normally.
    """
    if not text.startswith("***", idx) or text.startswith("****", idx):
        return None
    if not _can_open_emphasis(text, idx + 2) or (idx > 0 and text[idx - 1] == "*"):
        return None
    closer = _find_closing_run(text, idx + 3)
    if closer is None:
        return "***", idx + 3
    pos, run = closer
    inner = _render_inline(text[idx + 3 : pos], allow_links=allow_links)
    if run >= 3:
        return f"<em><strong>{inner}</strong></em>", pos + 3
    if run == 2:
        em_end = _find_em_closer(text, pos + 2)
        if em_end is None:
            return "*", idx + 1
        rest = _render_inline(text[pos + 2 : em_end], allow_links=allow_links)
        return f"<em><strong>{inner}</strong>{rest}</em>", em_end + 1
    strong_end = _find_strong_closer(text, pos + 1)
    if strong_end is None:
        return "**", idx + 2
    rest = _render_inline(text[pos + 1 : strong_end], allow_links=allow_links)
    return f"<strong><em>{inner}</em>{rest}</strong>", strong_end + 2


def _find_closing_run(text: str, start: int) -> tuple[int, int] | None:
    """Return position and length of the first `*` run after `start` that follows
    non-whitespace, outside code spans, autolinks and links."""
    pos = start
    while pos < len(text):
        if (token_end := _inline_token_end(text, pos)) is not None:
            pos = token_end
            continue
        if text[pos] == "*":
            run_end = pos
            while run_end < len(text) and text[run_end] == "*":
                run_end += 1
            if not text[pos - 1].isspace():
                return pos, run_end - pos
            pos = run_end
            continue
        pos += 1
    return None


def _try_render_strong(text: str, idx: int, *, allow_links: bool) -> tuple[str, int] | None:
    if not text.startswith("**", idx):
        return None
    end = _find_strong_closer(text, idx + 2)
    if end is None:
        return None
    inner = text[idx + 2 : end]
    return f"<strong>{_render_inline(inner, allow_links=allow_links)}</strong>", end + 2


def _find_strong_closer(text: str, start: int) -> int | None:
    """Return the index of the next `**` outside code spans, autolinks and links."""
    pos = start
    while pos < len(text):
        if (token_end := _inline_token_end(text, pos)) is not None:
            pos = token_end
            continue
        if text.startswith("**", pos):
            return pos
        pos += 1
    return None


def _try_render_em(text: str, idx: int, *, allow_links: bool) -> tuple[str, int] | None:
    # A `*` right before another `*` belongs to a `**` run that found no closer; it
    # stays literal instead of opening emphasis that closes on its own run.
    if not text.startswith("*", idx) or text.startswith("**", idx) or not _can_open_emphasis(text, idx):
        return None
    end = _find_em_closer(text, idx + 1)
    if end is None:
        return None
    inner = text[idx + 1 : end]
    return f"<em>{_render_inline(inner, allow_links=allow_links)}</em>", end + 1


def _find_em_closer(text: str, start: int) -> int | None:
    """Return the index of the single `*` after non-whitespace that closes emphasis,
    outside code spans, autolinks and links."""
    pos = start
    while pos < len(text):
        if (token_end := _inline_token_end(text, pos)) is not None:
            pos = token_end
            continue
        if text.startswith("**", pos):
            # A `**` run belongs to nested strong emphasis, not to this `*`.
            pos += 2
            continue
        if text[pos] == "*" and not text[pos - 1].isspace():
            return pos
        pos += 1
    return None
