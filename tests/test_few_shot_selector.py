from __future__ import annotations

import heapq
import json
from collections.abc import Iterable
from pathlib import Path

import pytest

from podcast_pipeline import few_shot_selector as selector
from podcast_pipeline.few_shot_selector import select_few_shot_examples


def test_select_few_shot_examples_bounded_and_relevant() -> None:
    examples = [
        {"example_id": "one", "input": "Input A", "output": "Output A", "tags": ["ai", "ml"]},
        {"example_id": "two", "input": "Input B", "output": "Output B", "tags": ["gardening"]},
        {"example_id": "three", "input": "Input C", "output": "Output C", "tags": ["ai"]},
    ]

    selected = select_few_shot_examples(examples=examples, topics={"AI"}, limit=2)

    assert len(selected) == 2
    assert selected[0].input_text == "Input A"
    assert selected[1].input_text == "Input C"


def test_select_few_shot_examples_falls_back_to_order() -> None:
    examples = [
        {"example_id": "first", "input": "Input 1", "output": "Output 1"},
        {"example_id": "second", "input": "Input 2", "output": "Output 2"},
    ]

    selected = select_few_shot_examples(examples=examples, topics=[], limit=1)

    assert len(selected) == 1
    assert selected[0].input_text == "Input 1"


def test_select_few_shot_examples_deduplicates_ids() -> None:
    examples = [
        {"example_id": "dup", "input": "Input A", "output": "Output A", "tags": ["ai"]},
        {"example_id": "dup", "input": "Input B", "output": "Output B", "tags": ["ai"]},
        {"example_id": "unique", "input": "Input C", "output": "Output C", "tags": ["ai"]},
    ]

    selected = select_few_shot_examples(examples=examples, topics={"ai"}, limit=2)

    assert [example.input_text for example in selected] == ["Input A", "Input C"]


def test_multiline_pairs_keep_distinct_stable_ids_and_selection(tmp_path: Path) -> None:
    first = {"input": "a\nb", "output": "c"}
    second = {"input": "a", "output": "b\nc"}
    named = {**first, "example_id": "named"}
    path = tmp_path / "examples.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in [first, second, first, named]), encoding="utf-8")

    records = selector.load_few_shot_records(path)
    first_id, second_id, duplicate_id, named_id = (record.example_id for record in records)
    assert first_id != second_id
    assert duplicate_id == first_id
    assert named_id == "named"
    expected = (records[0], records[1], records[3])
    for topics in ([], ["a"]):
        assert selector.select_few_shot_records(examples=records, topics=topics) == expected
        reloaded = selector.load_few_shot_records(path)
        assert selector.select_few_shot_records(examples=reloaded, topics=topics) == expected


def test_empty_topics_fill_limit_with_unique_ids() -> None:
    for topics in ([], ["", "   "]):
        examples = [
            {"id": "dup", "input": "first", "output": "one"},
            {"id": "dup", "input": "second", "output": "two"},
            {"input": "generated", "output": "three"},
            {"input": "generated", "output": "three"},
            {"id": "last", "input": "last", "output": "four"},
        ]
        selected = select_few_shot_examples(examples=examples, topics=topics, limit=3)
        assert [example.input_text for example in selected] == ["first", "generated", "last"]


@pytest.mark.parametrize("topics", [[], ["python"], ["unmatched"]])
def test_fallback_matches_reference_without_resorting(topics: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    records = [
        selector.FewShotExampleRecord("duplicate", "early duplicate", "text"),
        selector.FewShotExampleRecord("fallback", "first fallback", "text"),
        selector.FewShotExampleRecord("duplicate", "python", "text"),
        selector.FewShotExampleRecord("tie", "python topic", "text"),
        selector.FewShotExampleRecord("tagged", "tag match", "text", tags=("python",)),
        selector.FewShotExampleRecord("fallback", "late fallback", "text"),
        selector.FewShotExampleRecord("last", "last fallback", "text"),
    ]
    ranked = sorted(records, key=lambda record: -record.match_score(set(topics)))
    expected: dict[str, selector.FewShotExampleRecord] = {}
    for record in ranked:
        expected.setdefault(record.example_id, record)

    def unexpected_sort(*args: object, **kwargs: object) -> None:
        pytest.fail("Fallback must scan records in corpus order without sorting")

    monkeypatch.setattr(selector, "sorted", unexpected_sort, raising=False)
    for limit in (1, 4, 10):
        assert selector.select_few_shot_records(examples=records, topics=topics, limit=limit) == tuple(
            list(expected.values())[:limit]
        )


def test_unicode_words_match_without_fragments() -> None:
    from podcast_pipeline.few_shot_selector import FewShotExampleRecord, _tokens_from_values

    for word in ("für", "Überprüfung", "Möglichkeiten", "fu\u0308r", "ÜBERPRÜFUNG"):
        tokens = _tokens_from_values([word])
        assert len(tokens) == 1
        unrelated = FewShotExampleRecord("fragment", "r", "output")
        assert unrelated.match_score(tokens) == 0
        matching = FewShotExampleRecord("match", "für Überprüfung Möglichkeiten", "output")
        assert matching.match_score(tokens) == 1
        tagged = FewShotExampleRecord("tag", "unrelated", "output", tags=(word,))
        assert tagged.match_score(tokens) == 3
        selected = select_few_shot_examples(examples=[unrelated, matching], topics=[word], limit=1)
        assert selected[0].input_text == matching.input_text


def test_english_numeric_words_and_casefolding() -> None:
    from podcast_pipeline.few_shot_selector import _tokens_from_values

    assert _tokens_from_values(["AI Python_3 123 STRASSE Straße"]) == {"ai", "python", "3", "123", "strasse"}


def test_ranking_only_considers_positive_distinct_records_for_top_five(monkeypatch: pytest.MonkeyPatch) -> None:
    records = [
        selector.FewShotExampleRecord(str(index), "python" if index % 2 else "unrelated", "example")
        for index in range(selector.MAX_CORPUS_RECORDS - 2)
    ]
    records.extend(
        [
            selector.FewShotExampleRecord("1", "higher-scoring duplicate", "example", tags=("python",)),
            selector.FewShotExampleRecord("3", "python tied duplicate", "example"),
        ]
    )
    expected: dict[str, selector.FewShotExampleRecord] = {}
    for record in sorted(records, key=lambda record: -record.match_score({"python"})):
        expected.setdefault(record.example_id, record)

    nsmallest = heapq.nsmallest
    ranking_sizes: list[tuple[int, int]] = []

    def track_ranking(limit: int, candidates: Iterable[selector.ScoredRecord]) -> list[selector.ScoredRecord]:
        pool = list(candidates)
        ranking_sizes.append((limit, len(pool)))
        return nsmallest(limit, pool)

    monkeypatch.setattr(heapq, "nsmallest", track_ranking)
    assert selector.select_few_shot_records(examples=records, topics=["python"], limit=5) == tuple(
        list(expected.values())[:5]
    )
    assert ranking_sizes == [(5, (selector.MAX_CORPUS_RECORDS - 2) // 2)]
