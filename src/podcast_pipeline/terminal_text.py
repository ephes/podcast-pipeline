"""Bound untrusted human-readable terminal fields without changing stored text."""

from __future__ import annotations

import unicodedata

_ELLIPSIS = "..."


def terminal_text(value: str, *, limit: int = 1000) -> str:
    """Return `value` with control and format characters escaped, at most `limit` characters long.

    Newlines, carriage returns and tabs become `\\n`, `\\r` and `\\t`, other C0/C1
    controls `\\xNN`, and format characters (Unicode category Cf) `\\uNNNN`, or
    `\\UNNNNNNNN` above U+FFFF. A value whose escaped form fits in `limit` is returned
    whole; a longer one is cut between escapes and ends with `...`, so the result
    never exceeds `limit` (a limit below 3 yields that many dots).
    """
    limit = max(limit, 0)
    parts: list[str] = []
    size = 0
    for char in value:
        escaped = _escape_char(char)
        parts.append(escaped)
        size += len(escaped)
        if size > limit:
            break
    else:
        return "".join(parts)
    budget = limit - len(_ELLIPSIS)
    while parts and size > budget:
        size -= len(parts.pop())
    return "".join(parts) + _ELLIPSIS[:limit]


def _escape_char(char: str) -> str:
    number = ord(char)
    if char in "\n\r\t":
        return {"\n": r"\n", "\r": r"\r", "\t": r"\t"}[char]
    if number < 32 or 127 <= number <= 159:
        return f"\\x{number:02x}"
    if unicodedata.category(char) == "Cf":
        return f"\\u{number:04x}" if number <= 0xFFFF else f"\\U{number:08x}"
    return char
