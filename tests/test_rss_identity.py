import json
from pathlib import Path

import pytest

from podcast_pipeline.few_shot_selector import load_few_shot_records, select_few_shot_records
from podcast_pipeline.rss_examples import parse_rss_examples, write_rss_examples_jsonl


def test_same_local_guid_in_independent_feeds_selects_both(tmp_path: Path) -> None:
    xml = (
        "<rss><channel><item><title>One</title><guid>episode-1</guid>"
        "<description>{}</description></item></channel></rss>"
    )
    first = parse_rss_examples(xml.format("First"), feed_url="https://ONE.test:443/rss", limit=1)[0]
    repeat = parse_rss_examples(xml.format("First"), feed_url="https://u:p@one.test/rss?token=secret#frag", limit=1)[0]
    second = parse_rss_examples(xml.format("Second"), feed_url="https://two.test/rss", limit=1)[0]
    assert first.example_id() == repeat.example_id()
    assert first.example_id() != second.example_id()
    corpus = tmp_path / "corpus.jsonl"
    write_rss_examples_jsonl(examples=[first, second], output_path=corpus)
    selected = select_few_shot_records(examples=load_few_shot_records(corpus), topics=[], limit=2)
    assert [record.output_text for record in selected] == ["First", "Second"]


@pytest.mark.parametrize("field", ["guid", "link"])
def test_rss_identity_preserves_xml_decoded_text(tmp_path: Path, field: str) -> None:
    prefix = "https://example.test/"
    item = f"<item><title>Episode</title><description>Copy</description><{field}>  {prefix}{{}}  </{field}></item>"
    ordinary = item.format("A&amp;B")
    literal = item.format("A&amp;amp;B")
    spaced = item.format("A  B")
    xml = f"<rss><channel>{ordinary}{ordinary}{literal}{spaced}</channel></rss>"
    examples = parse_rss_examples(xml, feed_url="https://example.test/rss", limit=4)
    corpus = tmp_path / "corpus.jsonl"
    write_rss_examples_jsonl(examples=examples, output_path=corpus)
    rows = [json.loads(line) for line in corpus.read_text().splitlines()]
    assert [row[field] for row in rows] == [prefix + "A&B", prefix + "A&amp;B", prefix + "A  B"]
    ids = [row["example_id"] for row in rows]
    assert ids[0] == "rss_705213773a04"  # Existing ID for the singly escaped ampersand.
    assert len(set(ids)) == 3
    selected = select_few_shot_records(examples=load_few_shot_records(corpus), topics=[], limit=4)
    assert [record.example_id for record in selected] == ids
