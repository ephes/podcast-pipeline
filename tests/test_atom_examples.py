import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from podcast_pipeline import rss_examples as rss
from podcast_pipeline.entrypoints.cli import app


def test_import_atom_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rss, "_fetch_rss_xml", lambda **kw: pytest.fail("unexpected fetch"))
    snapshot = Path(__file__).parent / "fixtures" / "atom-examples.xml"
    output = tmp_path / "examples.jsonl"
    result = CliRunner().invoke(
        app,
        [
            "rss-examples",
            "--feed-file",
            str(snapshot),
            "--feed-url",
            "https://feed.test/feed",
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    one, two = [json.loads(line) for line in output.read_text().splitlines()]
    assert two["published"] == "2026-12-10"
    assert one["example_id"] != two["example_id"]
    assert (one["guid"], one["title"], one["link"]) == (
        "urn:episode:one",
        "Text &amp; entities",
        "https://feed.test/one",
    )
    assert (one["output"], one["summary"], one["published"]) == (
        "&lt;code&gt; &amp; &amp;amp;",
        "Editorial summary",
        "2026-12-01",
    )
    assert (two["guid"], two["output"], two["link"]) == (
        "urn:episode:two",
        "<p>A &amp; B</p>",
        "https://feed.test/two",
    )


@pytest.mark.parametrize("resource", ["MAX_RSS_BYTES", "MAX_XML_TEXT_BYTES", "MAX_XML_ELEMENTS", "MAX_XML_DEPTH"])
def test_atom_checks_whole_snapshot_after_limit(
    tmp_path: Path, resource: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = "<entry><title>T</title><content>First</content></entry>"
    prefix = '<feed xmlns="http://www.w3.org/2005/Atom">' + entry
    maximum = {"MAX_RSS_BYTES": len(prefix) + 10, "MAX_XML_TEXT_BYTES": 6, "MAX_XML_ELEMENTS": 4, "MAX_XML_DEPTH": 3}
    monkeypatch.setattr(rss, resource, maximum[resource])
    snapshot = tmp_path / "feed.xml"
    snapshot.write_text(prefix + "<extra><nested><child>tail</child></nested></extra></feed>")
    with pytest.raises(rss.RssExamplesError, match="limit"):
        rss.read_rss_examples(snapshot, feed_url="https://feed.test/feed", limit=1)


def test_prefixed_atom_entries_share_distinct_selection() -> None:
    first = (
        "<a:entry><a:id>one</a:id><a:title>HTML</a:title><a:content type='html'>"
        "&lt;b&gt;&amp;amp;&lt;/b&gt;</a:content><a:summary>Short</a:summary></a:entry>"
    )
    second = (
        "<a:entry><a:id>two</a:id><a:title>Fallback</a:title><a:content type='xhtml'><div/></a:content>"
        "<a:summary>&lt;literal&gt;</a:summary></a:entry>"
    )
    feed = f'<a:feed xmlns:a="http://www.w3.org/2005/Atom">{first}{first}{second}</a:feed>'
    examples = rss.parse_rss_examples(feed, feed_url="https://feed.test/feed", limit=2)
    assert [(example.guid, example.description_html) for example in examples] == [
        ("one", "<b>&amp;</b>"),
        ("two", "&lt;literal&gt;"),
    ]


def test_inline_html_with_unclosed_pre_preserves_trailing_whitespace() -> None:
    feed = (
        '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title>'
        '<content type="html">&lt;pre&gt;  code\t\n\n\n</content></entry></feed>'
    )
    example = rss.parse_rss_examples(feed, feed_url="https://feed.test/feed", limit=1)[0]
    assert example.description_html == "<pre>  code\t\n\n\n"
