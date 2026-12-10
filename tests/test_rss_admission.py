import json
import os
from pathlib import Path
from xml.etree import ElementTree

import httpx
import pytest
import typer
from typer.testing import CliRunner

from podcast_pipeline import rss_examples as rss
from podcast_pipeline.entrypoints.cli import app
from podcast_pipeline.entrypoints.rss_examples import run_rss_examples

ITEM = "<item><title>One</title><description>Desc</description><guid>episode-1</guid></item>"


@pytest.mark.parametrize(
    "body",
    [
        "<x/>" * 100_001,
        "<x>" * 65 + "</x>" * 65,
        "<title>" + "x" * (4 * 1024 * 1024 + 1) + "</title>",
    ],
    ids=["elements", "depth", "text"],
)
def test_xml_work_refusal_preserves_export(body: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output = tmp_path / "examples.jsonl"
    output.write_text("old corpus")
    monkeypatch.setattr(
        rss, "_fetch_rss_xml", lambda **kw: ("<rss><channel>" + ITEM + body + "</channel></rss>", kw["feed_url"])
    )
    with pytest.raises(typer.BadParameter, match="limit"):
        run_rss_examples(feed_url="https://feed.test/rss", output=output, limit=1, timeout_seconds=2)
    assert output.read_text() == "old corpus"


def test_dtd_is_refused() -> None:
    with pytest.raises(rss.RssExamplesError, match="DTD"):
        rss.parse_rss_examples(
            '<!DOCTYPE rss [<!ENTITY x "secret">]><rss><channel>' + ITEM.replace("Desc", "&x;") + "</channel></rss>",
            feed_url="https://feed.test/rss",
            limit=1,
        )


def test_only_requested_items_are_built(monkeypatch: pytest.MonkeyPatch) -> None:
    original = rss._parse_item
    seen = []

    def parse(item: ElementTree.Element, *, feed_url: str) -> rss.RssEpisodeExample | None:
        seen.append(item)
        return original(item, feed_url=feed_url)

    monkeypatch.setattr(rss, "_parse_item", parse)
    second = ITEM.replace("episode-1", "episode-2")
    xml = "<rss><channel>" + ITEM * 2 + second + ITEM * 100 + "</channel></rss>"
    result = rss.parse_rss_examples(xml, feed_url="https://feed.test/rss", limit=2)
    assert len(result) == 2
    assert len(seen) == 3


def test_source_is_private_in_export_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = "https://USR_SENTINEL:PWD_SENTINEL@FEED.test:443/rss?token=QUERY_SENTINEL#FRAG_SENTINEL"
    requested = []

    def fetch(**kwargs: str) -> tuple[str, str]:
        requested.append(kwargs["feed_url"])
        return "<rss><channel>" + ITEM + "</channel></rss>", kwargs["feed_url"]

    monkeypatch.setattr(rss, "_fetch_rss_xml", fetch)
    output = tmp_path / "examples.jsonl"
    run_rss_examples(feed_url=source, output=output, limit=1, timeout_seconds=2)
    assert requested == [source]
    rendered = output.read_text() + capsys.readouterr().out
    assert "https://feed.test/rss" in rendered
    assert "SENTINEL" not in rendered


def test_invalid_source_diagnostic_is_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rss, "_fetch_rss_xml", lambda **kw: "<rss><channel>" + ITEM + "</channel></rss>")
    with pytest.raises(rss.RssExamplesError) as error:
        rss.fetch_rss_examples(feed_url="https://SENTINEL@feed.test:bad/rss", limit=1)
    assert "SENTINEL" not in str(error.value)


def test_transport_error_diagnostic_is_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(**kwargs: object) -> str:
        raise httpx.ConnectError("https://SENTINEL@feed.test/?secret=SENTINEL")

    monkeypatch.setattr(rss, "_read_rss_xml", fail)
    with pytest.raises(rss.RssExamplesError) as error:
        rss.fetch_rss_examples(feed_url="https://SENTINEL@feed.test/rss", limit=1)
    assert "SENTINEL" not in str(error.value)


@pytest.mark.parametrize("guid", ["synthetic-guid-sentinel" * 1000, ""], ids=["guid", "title-fallback"])
def test_conflicting_rss_id_preserves_previous_corpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guid: str
) -> None:
    output = tmp_path / "examples.jsonl"
    output.write_text("old corpus")
    first = ITEM.replace("episode-1", guid)
    second = first.replace("Desc", "Different")
    monkeypatch.setattr(
        rss, "_fetch_rss_xml", lambda **kw: (f"<rss><channel>{first}{second}</channel></rss>", kw["feed_url"])
    )

    with pytest.raises(typer.BadParameter, match=r"^Conflicting RSS examples for ID rss_[0-9a-f]{12}\.$"):
        run_rss_examples(feed_url="https://feed.test/rss", output=output, limit=2, timeout_seconds=2)
    assert output.read_text() == "old corpus"
    assert list(tmp_path.iterdir()) == [output]


def test_identical_rss_records_are_exported_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "examples.jsonl"
    second = ITEM.replace("episode-1", "episode-2").replace("One", "Two")
    monkeypatch.setattr(
        rss, "_fetch_rss_xml", lambda **kw: (f"<rss><channel>{ITEM}{second}{ITEM}</channel></rss>", kw["feed_url"])
    )

    run_rss_examples(feed_url="https://feed.test/rss", output=output, limit=3, timeout_seconds=2)

    assert [json.loads(line)["title"] for line in output.read_text().splitlines()] == ["One", "Two"]
    assert "Episodes: 2" in capsys.readouterr().out


@pytest.mark.parametrize("charset", [None, "iso-8859-1"], ids=["xml-declaration", "http-charset"])
def test_snapshot_cli_matches_online_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, charset: str | None
) -> None:
    first = ITEM.replace("One", "Hörprobe").replace("<guid>episode-1</guid>", "")
    xml = "<rss><channel>" + first + ITEM + "</channel></rss>"
    snapshot = tmp_path / "saved.xml"
    if charset is None:
        xml = '<?xml version="1.0" encoding="ISO-8859-1"?>' + xml
    payload = xml.encode("latin-1")
    snapshot.write_bytes(payload)
    content_type = "application/rss+xml" + (f"; charset={charset}" if charset else "")

    def serve(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": content_type}, stream=httpx.ByteStream(payload))

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(serve), **kw))
    args = ["rss-examples", "--feed-url", "https://feed.test/rss?private=1", "--limit", "1"]
    online, offline = tmp_path / "online.jsonl", tmp_path / "offline.jsonl"
    runner = CliRunner()
    result = runner.invoke(app, [*args, "--output", str(online)])
    assert result.exit_code == 0, result.output
    monkeypatch.setattr(rss, "_fetch_rss_xml", lambda **kw: pytest.fail("unexpected network fetch"))
    if charset:
        args.extend(["--feed-charset", charset])
    result = runner.invoke(app, [*args, "--output", str(offline), "--feed-file", str(snapshot)])
    assert result.exit_code == 0, result.output
    assert offline.read_bytes() == online.read_bytes()
    record = json.loads(offline.read_bytes())
    assert record["feed_url"] == "https://feed.test/rss"
    assert record["title"] == "Hörprobe"


@pytest.mark.parametrize(("payload", "message"), [(b"<rss", "invalid XML"), (b"x" * 257, "byte limit")])
def test_bad_snapshot_preserves_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: bytes, message: str
) -> None:
    snapshot, output = tmp_path / "feed.xml", tmp_path / "out.jsonl"
    snapshot.write_bytes(payload)
    output.write_bytes(b"old corpus")
    monkeypatch.setattr(rss, "MAX_RSS_BYTES", 256)
    with pytest.raises(typer.BadParameter, match=message):
        run_rss_examples(
            feed_file=snapshot, feed_url="https://feed.test/rss", output=output, limit=1, timeout_seconds=2
        )
    assert output.read_bytes() == b"old corpus"


@pytest.mark.parametrize("alias", ["same", "symlink", "hardlink"])
def test_snapshot_cannot_be_output(tmp_path: Path, alias: str) -> None:
    snapshot = tmp_path / "feed.xml"
    xml = "<rss><channel>" + ITEM + "</channel></rss>"
    snapshot.write_text(xml)
    output = snapshot if alias == "same" else tmp_path / "output"
    if alias == "symlink":
        output.symlink_to(snapshot)
    elif alias == "hardlink":
        output.hardlink_to(snapshot)
    with pytest.raises(typer.BadParameter, match="different files"):
        run_rss_examples(
            feed_file=snapshot, feed_url="https://feed.test/rss", output=output, limit=1, timeout_seconds=2
        )
    assert output.samefile(snapshot)
    assert snapshot.read_text() == xml


@pytest.mark.parametrize("charset", [None, "utf-8"])
def test_misencoded_feed_preserves_export_in_both_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, charset: str | None
) -> None:
    payload = ("<rss><channel>" + ITEM + "</channel></rss>").encode().replace(b"One", b"caf\xe9")
    snapshot, output = tmp_path / "feed.xml", tmp_path / "out.jsonl"
    snapshot.write_bytes(payload)
    output.write_bytes(b"old corpus")
    content_type = "application/rss+xml" + (f"; charset={charset}" if charset else "")

    def serve(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": content_type}, stream=httpx.ByteStream(payload))

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(serve), **kw))
    for source in (None, snapshot):
        with pytest.raises(typer.BadParameter, match="invalid XML|charset or encoding"):
            run_rss_examples(
                feed_file=source,
                feed_charset=charset if source else None,
                feed_url="https://feed.test/rss",
                output=output,
                limit=1,
                timeout_seconds=2,
            )
        assert output.read_bytes() == b"old corpus"


@pytest.mark.parametrize("encoding", ["Shift_JIS", "GB18030"])
def test_multibyte_xml_declaration_matches_online_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    # Expat cannot decode multi-byte encodings itself; both modes must still honor the declaration.
    xml = (
        f'<?xml version="1.0" encoding="{encoding}"?><rss><channel>'
        + ITEM.replace("One", "日本語")
        + "</channel></rss>"
    )
    payload = xml.encode(encoding)
    snapshot, online, offline = tmp_path / "saved.xml", tmp_path / "online.jsonl", tmp_path / "offline.jsonl"
    snapshot.write_bytes(payload)

    def serve(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "application/rss+xml"}, stream=httpx.ByteStream(payload))

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(serve), **kw))
    run_rss_examples(feed_url="https://feed.test/rss", output=online, limit=1, timeout_seconds=2)
    run_rss_examples(feed_file=snapshot, feed_url="https://feed.test/rss", output=offline, limit=1, timeout_seconds=2)
    assert offline.read_bytes() == online.read_bytes()
    assert json.loads(offline.read_bytes())["title"] == "日本語"


def test_unknown_declared_encoding_preserves_export(tmp_path: Path) -> None:
    snapshot, output = tmp_path / "feed.xml", tmp_path / "out.jsonl"
    snapshot.write_bytes(
        b'<?xml version="1.0" encoding="x-unknown-1"?><rss><channel>' + ITEM.encode() + b"</channel></rss>"
    )
    output.write_bytes(b"old corpus")
    with pytest.raises(typer.BadParameter, match="charset or encoding"):
        run_rss_examples(
            feed_file=snapshot, feed_url="https://feed.test/rss", output=output, limit=1, timeout_seconds=2
        )
    assert output.read_bytes() == b"old corpus"


def test_fifo_snapshot_is_refused_without_blocking(tmp_path: Path) -> None:
    fifo, output = tmp_path / "feed.xml", tmp_path / "out.jsonl"
    os.mkfifo(fifo)
    with pytest.raises(typer.BadParameter, match="regular RSS file"):
        run_rss_examples(feed_file=fifo, feed_url="https://feed.test/rss", output=output, limit=1, timeout_seconds=2)
    assert not output.exists()


def test_snapshot_declaration_may_hold_long_whitespace(tmp_path: Path) -> None:
    xml = '<?xml version="1.0"' + " " * 205 + 'encoding="Shift_JIS"?><rss><channel>' + ITEM.replace("One", "日本語")
    snapshot, output = tmp_path / "feed.xml", tmp_path / "out.jsonl"
    snapshot.write_bytes((xml + "</channel></rss>").encode("shift_jis"))
    run_rss_examples(feed_file=snapshot, feed_url="https://feed.test/rss", output=output, limit=1, timeout_seconds=2)
    assert json.loads(output.read_bytes())["title"] == "日本語"


def test_size_limit_counts_raw_bytes_not_decoded_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    head = '<?xml version="1.0" encoding="windows-1252"?><rss><channel>' + ITEM + "<!--"
    payload = head.encode("cp1252") + b"\x80" * (1024 - len(head) - 3) + b"-->" + b"</channel></rss>"
    monkeypatch.setattr(rss, "MAX_RSS_BYTES", len(payload))
    snapshot, output = tmp_path / "feed.xml", tmp_path / "out.jsonl"
    snapshot.write_bytes(payload)
    run_rss_examples(feed_file=snapshot, feed_url="https://feed.test/rss", output=output, limit=1, timeout_seconds=2)
    assert json.loads(output.read_bytes())["title"] == "One"


def test_directory_snapshot_is_refused(tmp_path: Path) -> None:
    with pytest.raises(typer.BadParameter, match="regular RSS file"):
        run_rss_examples(
            feed_file=tmp_path,
            feed_url="https://feed.test/rss",
            output=tmp_path / "out.jsonl",
            limit=1,
            timeout_seconds=2,
        )


def test_snapshot_path_equal_to_output_is_refused_before_it_exists(tmp_path: Path) -> None:
    snapshot = tmp_path / "feed.xml"
    with pytest.raises(typer.BadParameter, match="different files"):
        run_rss_examples(
            feed_file=snapshot,
            feed_url="https://feed.test/rss",
            output=tmp_path / "." / "feed.xml",
            limit=1,
            timeout_seconds=2,
        )
    assert not snapshot.exists()


def test_read_rss_examples_rejects_nonpositive_limit(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="limit must be >= 1"):
        rss.read_rss_examples(tmp_path / "missing.xml", feed_url="https://feed.test/rss", limit=0)


def test_snapshot_symlink_loop_is_a_cli_error(tmp_path: Path) -> None:
    loop = tmp_path / "loop.xml"
    loop.symlink_to(loop)
    with pytest.raises(typer.BadParameter, match="Cannot (read RSS file|resolve path)"):
        run_rss_examples(
            feed_file=loop, feed_url="https://feed.test/rss", output=tmp_path / "out.jsonl", limit=1, timeout_seconds=2
        )


def test_output_resolution_error_names_the_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot, output = tmp_path / "feed.xml", tmp_path / "out.jsonl"
    snapshot.write_text("<rss/>")
    real_resolve = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if self == output:
            raise RuntimeError("Symlink loop")
        return real_resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(typer.BadParameter, match="Cannot resolve path: .*out.jsonl"):
        run_rss_examples(
            feed_file=snapshot, feed_url="https://feed.test/rss", output=output, limit=1, timeout_seconds=2
        )
