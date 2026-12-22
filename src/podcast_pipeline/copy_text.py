"""Read values from selected copy that may carry a Markdown heading above them."""

from __future__ import annotations

import re

# As in Markdown, a heading needs a space after its marker: "#Python" and "#1 im Ranking" are text.
_HEADING_MARKER_RE = re.compile(r"^#{1,6}(?:\s+|$)")


def is_heading(line: str) -> bool:
    return _HEADING_MARKER_RE.match(line.strip()) is not None


def value_lines(text: str | None) -> list[str]:
    """Return the nonblank lines without Markdown headings. A heading that stands alone is the value itself."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if len(lines) == 1:
        value = _HEADING_MARKER_RE.sub("", lines[0], count=1)
        return [value] if value else []
    return [line for line in lines if not is_heading(line)]
