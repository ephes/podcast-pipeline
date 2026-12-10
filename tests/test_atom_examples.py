import json
from pathlib import Path

import httpx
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


def test_snapshot_resolves_atom_bases_and_preserves_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rss, "_fetch_rss_xml", lambda **kw: pytest.fail("unexpected fetch"))
    snapshot = tmp_path / "saved.xml"
    source = "https://feed.test/pod/feed.xml"
    snapshot.write_text(
        '<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://example.test/show/">'
        '<entry xml:base="archiv/"><id>episode:1</id><title>One</title><content>A</content>'
        '<link href="folge"/></entry>'
        '<entry><title>Two</title><content>B</content><link rel="self" href="ignored"/>'
        '<link xml:base="../other/" href="two?q=1#notes"/></entry>'
        "<entry><title>Three</title><content>C</content>"
        '<link href="https://EXAMPLE.test:443/three"/></entry></feed>'
    )
    output = tmp_path / "examples.jsonl"
    result = CliRunner().invoke(
        app, ["rss-examples", "--feed-file", str(snapshot), "--feed-url", source, "--output", str(output)]
    )
    assert result.exit_code == 0, result.output
    one, two, three = [json.loads(line) for line in output.read_text().splitlines()]
    assert [r["link"] for r in (one, two, three)] == [
        "https://example.test/show/archiv/folge",
        "https://example.test/other/two?q=1#notes",
        "https://EXAMPLE.test:443/three",
    ]

    def identity(title: str, link: str, guid: str | None = None) -> str:
        return rss.RssEpisodeExample(title, "", None, link, guid, None, source).example_id()

    assert one["example_id"] == identity("One", "folge", "episode:1")
    assert two["example_id"] == identity("Two", two["link"])
    assert two["example_id"] != identity("Two", "two?q=1#notes")
    assert three["example_id"] == identity("Three", "https://EXAMPLE.test:443/three")


@pytest.mark.parametrize("href", ["mailto:editor@example.test", "https://", "https://[bad", "https://host:bad/"])
def test_invalid_atom_target_falls_back_to_title(href: str) -> None:
    feed = (
        f'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title><content>D</content>'
        f'<link href="{href}"/></entry></feed>'
    )
    source = "https://feed.test/rss"
    (example,) = rss.parse_rss_examples(feed, feed_url=source, limit=1)
    assert example.link is None
    assert example.example_id() == rss.RssEpisodeExample("T", "D", None, None, None, None, source).example_id()


def test_atom_document_base_online_and_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    xml = (
        b'<feed xmlns="http://www.w3.org/2005/Atom" xml:base="entries/"><entry><title>T</title>'
        b'<content>D</content><link href="one"/></entry></feed>'
    )
    source = "https://feed.test/old/feed"
    final = "https://cdn.test/current/feed?private=1"

    def serve(request: httpx.Request) -> httpx.Response:
        if str(request.url) == source:
            return httpx.Response(302, headers={"Location": final})
        assert str(request.url) == final
        return httpx.Response(200, stream=httpx.ByteStream(xml))

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(serve), **kw))
    (online,) = rss.fetch_rss_examples(feed_url=source, limit=1)
    assert (online.feed_url, online.link) == (source, "https://cdn.test/current/entries/one")
    snapshot = tmp_path / "feed.xml"
    snapshot.write_bytes(xml)
    (offline,) = rss.read_rss_examples(snapshot, feed_url=source, limit=1)
    assert offline.link == "https://feed.test/old/entries/one"


def test_link_resolution_work_counts_duplicates_toward_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    base = "https://example.test/episodes/"
    source = "https://feed.test/feed"
    per_entry = len(base) + len("one")
    monkeypatch.setattr(rss, "MAX_CORPUS_BYTES", len(source) + len(base) + per_entry * 2)
    entry = '<entry><title>T</title><content>D</content><link href="one"/></entry>'
    feed = f'<feed xmlns="http://www.w3.org/2005/Atom" xml:base="{base}">'
    assert len(rss.parse_rss_examples(feed + entry * 2 + "</feed>", feed_url=source, limit=3)) == 1
    with pytest.raises(rss.RssExamplesError, match="corpus byte limit"):
        rss.parse_rss_examples(feed + entry * 3 + "</feed>", feed_url=source, limit=3)


@pytest.mark.parametrize(
    ("base", "href", "expected"),
    [
        ("https://example.test/show//archive/", "episode", "https://example.test/show//archive/episode"),
        ("https://example.test/a/b/", "../../../c", "https://example.test/c"),
        ("https://example.test/a//b/", "../c?x#y", "https://example.test/a//c?x#y"),
        ("https://example.test/a/", "//cdn.test/x/./y", "https://cdn.test/x/y"),
        ("https://example.test/a/", "https://example.test:+443/e", None),
        ("https://example.test/a/", "https://example.test:443/e", "https://example.test:443/e"),
    ],
)
def test_atom_link_resolution_follows_rfc3986(base: str, href: str, expected: str | None) -> None:
    feed = (
        f'<feed xmlns="http://www.w3.org/2005/Atom" xml:base="{base}"><entry><title>T</title><content>D</content>'
        f'<link href="{href}"/></entry></feed>'
    )
    (example,) = rss.parse_rss_examples(feed, feed_url="https://feed.test/feed", limit=1)
    assert example.link == expected
