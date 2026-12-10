from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path

from podcast_pipeline.workspace_store import atomic_write_text

MAX_CORPUS_BYTES = 8 * 1024 * 1024
MAX_CORPUS_LINE_BYTES = 256 * 1024
MAX_CORPUS_RECORDS = 10_000


def write_example_corpus(
    records: Iterable[Mapping[str, object]], path: Path, *, error_type: type[RuntimeError]
) -> int:
    lines: list[str] = []
    total = 0
    for number, record in enumerate(records, start=1):
        if number > MAX_CORPUS_RECORDS:
            raise error_type(f"Record {number} exceeds the corpus limit of {MAX_CORPUS_RECORDS} records.")
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        size = len(line.encode("utf-8"))
        if size > MAX_CORPUS_LINE_BYTES:
            raise error_type(f"Record {number} exceeds the line limit of {MAX_CORPUS_LINE_BYTES} bytes.")
        total += size
        if total > MAX_CORPUS_BYTES:
            raise error_type(f"Record {number} exceeds the corpus limit of {MAX_CORPUS_BYTES} bytes.")
        lines.append(line)
    atomic_write_text(path.expanduser(), "".join(lines))
    return len(lines)
