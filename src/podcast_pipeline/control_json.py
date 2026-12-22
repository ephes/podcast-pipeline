"""Strict JSON decoding: shared rules for every reader, plus full admission for control documents."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from typing import Any

MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_JSON_TOKENS = 100_000  # Container starts, member names and scalar values.
MAX_JSON_NUMBER_CHARS = 256
# Possessive string scanning consumes an unterminated string once instead of rescanning
# from every later quote, which keeps admission linear in the input size.
_JSON_TOKEN = re.compile(
    r'"(?:[^"\\]++|\\.)*+(?:(?P<close>")|\\?\Z)|[{}\[\]]|[^\s,:{}\[\]"]+',
    re.DOTALL,
)


def _admit_text_utf8(raw: str) -> None:
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError("JSON byte limit")
    if raw.isascii():
        return

    remaining = MAX_JSON_BYTES
    for start in range(0, len(raw), 4096):
        # Strict encoding also rejects literal surrogates before hydration.
        remaining -= len(raw[start : start + 4096].encode("utf-8"))
        if remaining < 0:
            raise ValueError("JSON byte limit")


def _admit_structure(raw: str) -> None:
    depth = tokens = 0
    for match in _JSON_TOKEN.finditer(raw):
        token = match.group()
        if token in ("}", "]"):
            depth -= 1
            continue
        tokens += 1
        if tokens > MAX_JSON_TOKENS:
            raise ValueError("JSON token limit")
        if token in ("{", "["):
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ValueError("JSON depth limit")
        elif token.startswith('"'):
            if match.group("close") is None:
                raise ValueError("JSON unterminated string")
            # Escaped surrogate code points must not survive hydration.
            continue
        elif len(token) > MAX_JSON_NUMBER_CHARS:
            raise ValueError("JSON scalar limit")


def unique_json_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """JSON object hook that refuses duplicate members instead of keeping the last one."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def reject_json_constant(_: str) -> Any:
    """JSON constant hook that refuses ``NaN`` and ``Infinity``."""
    raise ValueError("nonfinite JSON number")


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("nonfinite JSON number")
    return number


def decode_strict_json(body: str | bytes, *, parse_int: Callable[[str], Any] | None = None) -> Any:
    """Decode JSON without duplicate members or nonfinite numbers. The caller bounds size and depth."""
    return json.loads(
        body,
        object_pairs_hook=unique_json_members,
        parse_constant=reject_json_constant,
        parse_float=_finite_json_float,
        parse_int=parse_int,
    )


def json_depth_allowed(value: Any) -> bool:
    """Return whether decoded JSON nests containers at most ``MAX_JSON_DEPTH`` levels deep."""
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, (dict, list)):
            if depth > MAX_JSON_DEPTH:
                return False
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, depth + 1) for child in children)
    return True


def load_control_json(raw: str | bytes | bytearray) -> Any:
    """Raise a content-free ValueError for invalid or excessive control JSON."""
    try:
        if isinstance(raw, str):
            _admit_text_utf8(raw)
        else:
            # Keep a bytearray's length fixed from admission through decoding.
            with memoryview(raw) as data:
                if len(data) > MAX_JSON_BYTES:
                    raise ValueError("JSON byte limit")
                raw = raw.decode("utf-8")
        _admit_structure(raw)
        value = decode_strict_json(raw)
        pending = [value]
        while pending:
            item = pending.pop()
            if isinstance(item, str):
                item.encode("utf-8")
            elif isinstance(item, dict):
                pending.extend(item.keys())
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
        return value
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        raise ValueError("Invalid or excessive control JSON") from None
