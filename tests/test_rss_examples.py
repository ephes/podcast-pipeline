from __future__ import annotations

import json
from pathlib import Path
from typing import SupportsIndex

import pytest

from podcast_pipeline.few_shot_selector import FewShotExampleRecord, load_few_shot_records, select_few_shot_records
from podcast_pipeline.rss_examples import (
    RssEpisodeExample,
    RssExamplesError,
    _remove_html_comments,
    normalize_html,
    parse_rss_examples,
    write_rss_examples_jsonl,
)

_RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>Test Feed</title>
    <item>
      <title>Episode 1</title>
      <content:encoded><![CDATA[<p>Hello&nbsp;world</p><!--comment-->]]></content:encoded>
      <summary>  Short summary  </summary>
      <link>https://example.com/1</link>
      <guid>guid-1</guid>
      <pubDate>Tue, 01 Jan 2024 00:00:00 GMT</pubDate>
    </item>
    <item>
      <title>Episode 2</title>
      <description>Plain desc</description>
    </item>
    <item>
      <title>Episode 3</title>
    </item>
    <item>
      <description>Missing title</description>
    </item>
  </channel>
</rss>
"""


def test_parse_rss_examples_skips_incomplete_items() -> None:
    examples = parse_rss_examples(_RSS_XML, feed_url="https://example.com/feed", limit=10)

    assert len(examples) == 2
    assert examples[0].title == "Episode 1"
    assert examples[0].description_html == "<p>Hello&nbsp;world</p>"
    assert examples[0].summary == "Short summary"
    assert examples[0].feed_url == "https://example.com/feed"
    assert examples[1].title == "Episode 2"


def test_limit_counts_distinct_examples_in_feed_order() -> None:
    first = "<item><title>A</title><description>First</description></item>"
    second = "<item><title>B</title><description>Second</description></item>"
    later_conflict = first.replace("First", "Revised")
    xml = f"<rss><channel>{first}{first}{second}{later_conflict}</channel></rss>"

    examples = parse_rss_examples(xml, feed_url="https://example.com/feed", limit=2)

    assert [example.title for example in examples] == ["A", "B"]


def test_parse_rss_examples_empty_feed_raises() -> None:
    xml_payload = """<?xml version="1.0"?>
    <rss version="2.0"><channel></channel></rss>
    """
    with pytest.raises(RssExamplesError, match="no usable episodes"):
        parse_rss_examples(xml_payload, feed_url="https://example.com/feed", limit=5)


def test_parse_rss_examples_missing_channel_raises() -> None:
    xml_payload = """<?xml version="1.0"?>
    <rss version="2.0"></rss>
    """
    with pytest.raises(RssExamplesError, match="expected RSS 2.0"):
        parse_rss_examples(xml_payload, feed_url="https://example.com/feed", limit=5)


@pytest.mark.parametrize(
    "xml",
    [
        "<wrapper><channel>{item}</channel></wrapper>",
        "<channel>{item}</channel>",
        '<rss xmlns="urn:foreign"><channel>{item}</channel></rss>',
    ],
)
def test_parse_rss_examples_rejects_non_rss_channel_parents(xml: str) -> None:
    item = "<item><title>Episode</title><description>Desc</description></item>"
    with pytest.raises(RssExamplesError, match="expected RSS 2.0"):
        parse_rss_examples(xml.format(item=item), feed_url="https://example.test/feed", limit=1)


def test_parse_rss_examples_ignores_foreign_channel_before_real_channel() -> None:
    xml = """<rss version="2.0" xmlns:foreign="urn:foreign">
      <foreign:channel><item><title>Foreign</title><description>Desc</description></item></foreign:channel>
      <channel><item><title>Episode</title><description>Desc</description></item></channel>
    </rss>"""
    examples = parse_rss_examples(xml, feed_url="https://example.test/feed", limit=1)
    assert [example.title for example in examples] == ["Episode"]


def test_only_direct_rss_items_count_toward_limit() -> None:
    xml = """<rss xmlns:f="urn:foreign"><channel>
      <f:item><title>Extension</title><description>Desc</description></f:item>
      <f:list><item><title>Nested</title><description>Desc</description></item></f:list>
      <item><f:title>Extension only</f:title><description>Desc</description></item>
      <item><title>Extension content only</title><f:description>Desc</f:description></item>
      <item><title>Episode</title><description>Desc</description><guid>first</guid></item>
    </channel></rss>"""
    examples = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)
    assert [(example.title, example.guid) for example in examples] == [("Episode", "first")]


def test_fields_match_module_uris_and_ignore_foreign_names() -> None:
    xml = """<rss xmlns:f="urn:foreign" xmlns:long="http://purl.org/rss/1.0/modules/content/"
      xmlns:pod="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:a="http://www.w3.org/2005/Atom">
      <channel><item>
        <f:title>Other</f:title><title>Episode</title><f:guid>wrong</f:guid><guid>first</guid>
        <f:link>wrong</f:link><f:pubDate>wrong</f:pubDate><a:published>2026-12-10</a:published>
        <f:encoded>Other</f:encoded><description>Short</description><long:encoded>Full</long:encoded>
        <f:summary>Other</f:summary><pod:summary>Summary</pod:summary>
        <f:keywords>other</f:keywords><pod:keywords>python</pod:keywords>
      </item></channel></rss>"""
    example = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)[0]
    assert (example.title, example.guid, example.link) == ("Episode", "first", None)
    assert (example.description_html, example.summary, example.keywords) == ("Full", "Summary", ("python",))
    assert example.published == "2026-12-10"


def test_comment_only_content_falls_back_before_charging_item_limit() -> None:
    xml = """<rss xmlns:c="http://purl.org/rss/1.0/modules/content/"><channel>
      <item><title>Empty</title><description><![CDATA[<!--placeholder-->]]></description></item>
      <item><title>Episode</title><encoded>Fallback</encoded>
        <c:encoded><![CDATA[<!--placeholder-->]]></c:encoded></item>
    </channel></rss>"""
    examples = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)
    assert [(example.title, example.description_html) for example in examples] == [("Episode", "Fallback")]


def test_parse_rss_examples_invalid_xml_raises() -> None:
    with pytest.raises(RssExamplesError, match="invalid XML"):
        parse_rss_examples("<rss", feed_url="https://example.com/feed", limit=5)


def test_normalize_html_collapses_noise() -> None:
    raw = "One&nbsp;two<!--c-->\n\n\nThree"
    assert normalize_html(raw) == "One&nbsp;two\n\nThree"


def test_preformatted_shownotes_survive_rss_to_jsonl(tmp_path: Path) -> None:
    block = '<PRE class="python" data-label="a > b"><code>if x &lt; &#49;:\n    a()\n\n\n\tb()&nbsp;</code></PRE>'
    xml = (
        "<rss><channel><item><title>Code</title><description><![CDATA["
        f"  Before   code <!--skip-->{block}  between   blocks <pre>    end\t</pre>   after   code  "
        "]]></description></item></channel></rss>"
    )
    examples = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)
    output = tmp_path / "rss.jsonl"
    write_rss_examples_jsonl(examples=examples, output_path=output)
    assert (
        json.loads(output.read_text())["output"]
        == f"Before code {block} between blocks <pre>    end\t</pre> after code"
    )


def test_pre_tag_in_attribute_does_not_change_prose_handling() -> None:
    assert normalize_html('<p title="<pre>">two   words</p>') == '<p title="<pre>">two words</p>'


def test_pre_detection_leaves_numeric_attribute_entities_opaque() -> None:
    paragraph = '<p title="&#' + "9" * 5000 + ';">'
    assert (
        normalize_html(f"{paragraph}two   words</p><pre>  code</pre>") == f"{paragraph}two words</p><pre>  code</pre>"
    )


def test_pre_end_tag_in_textarea_is_literal_text() -> None:
    block = "<pre><textarea>literal </pre></textarea>\n    code</pre>"
    assert normalize_html(f"{block}   after") == f"{block} after"


@pytest.mark.parametrize("block", ["<pre>  code</pre>", "<pre>  code\t\n"])
def test_unknown_declaration_keeps_prose_cleanup_and_pre_whitespace(block: str) -> None:
    assert normalize_html(f"  before   <![unknown]>  {block}") == f"before <![unknown]> {block}"


@pytest.mark.parametrize(
    "inner",
    [
        "<svg><![CDATA[1 > </pre>]]></svg>",
        "<textarea>literal </ textarea> </pre></textarea>",
        "<textarea>literal </pre></textarea/>",
    ],
)
def test_literal_end_tags_do_not_cut_pre_short(inner: str) -> None:
    block = f"<pre>{inner}\n    code</pre>"
    assert normalize_html(f"  <![unknown]>  {block}   after") == f"<![unknown]> {block} after"


def test_empty_svg_title_in_mixed_rss_leaves_following_pre_visible() -> None:
    xml = (
        "<rss><channel><item><title>T</title><description><svg><title/></svg>"
        "<pre>    code</pre></description></item></channel></rss>"
    )
    example = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)[0]
    assert example.description_html.endswith("<pre>    code</pre>")


def test_apparent_pre_end_inside_bogus_comment_is_literal() -> None:
    block = "<pre>one</0 </pre>\n    two</pre>"
    assert normalize_html(block) == block


@pytest.mark.parametrize("block", ["<pre/>    code</pre>", "<pre><textarea/>literal </pre></textarea>    code</pre>"])
def test_html_nonvoid_start_tags_ignore_trailing_slash(block: str) -> None:
    assert normalize_html(f"{block}   after") == f"{block} after"


def test_empty_xml_pre_only_protects_its_own_content() -> None:
    xml = "<rss><channel><item><title>T</title><description><pre/>    after</description></item></channel></rss>"
    example = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)[0]
    assert example.description_html == "<pre /> after"


def test_pre_spans_html_inside_svg_foreign_object() -> None:
    block = "<pre><svg><foreignObject><textarea>literal </pre></textarea></foreignObject></svg>    code</pre>"
    assert normalize_html(f"{block}   after") == f"{block} after"


def test_nested_svg_keeps_outer_title_in_svg() -> None:
    source = "<svg><svg></svg><title /></svg><pre>    code</pre>"
    assert normalize_html(source) == source


@pytest.mark.parametrize("encoding", ["text/html", "application/xhtml+xml"])
def test_math_html_annotation_does_not_close_outer_pre(encoding: str) -> None:
    annotation = f'<annotation-xml encoding="{encoding}"><textarea>literal </pre></textarea></annotation-xml>'
    block = f"<pre><math>{annotation}</math>    code</pre>"
    assert normalize_html(f"{block}   after") == f"{block} after"


@pytest.mark.parametrize(
    "graphic",
    [
        "<svg><title><title>literal </pre></title></title></svg>",
        '<math><annotation-xml encoding="text/plain"><svg><foreignObject><textarea>literal </pre></textarea>'
        "</foreignObject></svg></annotation-xml></math>",
        '<math><annotation-xml encoding="text/html" data-note="&#'
        + "0" * 5000
        + '65;"><textarea>literal </pre></textarea></annotation-xml></math>',
    ],
)
def test_foreign_content_cannot_close_a_surrounding_pre(graphic: str) -> None:
    block = f"<pre>{graphic}    code</pre>"
    assert normalize_html(f"{block}   after") == f"{block} after"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "<svg><foreignObject><pre/>    code</pre></foreignObject></svg>",
            "<svg><foreignObject><pre/>    code</pre></foreignObject></svg>",
        ),
        (
            '<math><annotation-xml encoding="application/xml"><plaintext></plaintext>'
            "</annotation-xml></math>  <pre>    code</pre>",
            '<math><annotation-xml encoding="application/xml"><plaintext></plaintext>'
            "</annotation-xml></math> <pre>    code</pre>",
        ),
        ("é<div><pre>    code</div>   two   words", "é<div><pre>    code</div> two words"),
    ],
)
def test_html_tree_determines_preformatted_source_ranges(source: str, expected: str) -> None:
    assert normalize_html(source) == expected


def test_pre_before_table_row_preserves_source_order() -> None:
    source = "<table><pre>    code<tr>"
    assert normalize_html(source) == source


def test_misnested_form_end_keeps_remaining_pre_content() -> None:
    source = "<form><pre>    first</form>\n\n\n\tsecond\n"
    assert normalize_html(f"  {source}") == source
    nested = "<form><pre>    first</form><template><pre>    code\t\n\n\n"
    assert normalize_html(nested) == nested


def test_line_endings_normalize_before_comment_removal() -> None:
    assert normalize_html("a\r<!-- c -->\nb") == "a\n\nb"


def test_pre_inside_nested_templates_keeps_whitespace() -> None:
    block = "<template><template><pre>    code\t\n\n\n</pre></template></template>"
    assert normalize_html(f"before   code {block}   after") == f"before code {block} after"


@pytest.mark.parametrize("parent", ["", "<table>"])
def test_open_pre_with_unclosed_template_retains_content_through_eof(parent: str) -> None:
    source = parent + "<pre><template><b>    code   </b>"
    assert normalize_html(source) == source


def test_template_boundary_separates_code_from_visible_prose() -> None:
    source = "<template><pre>    code</template><p>two   words</p>"
    assert normalize_html(source) == "<template><pre>    code</template><p>two words</p>"


@pytest.mark.parametrize(
    "inner",
    ['<p title="<pre>">two   words</p>', "<script>let s = '<pre>';  </script>", "<prefix>two   words</prefix>"],
)
def test_inert_templates_require_an_actual_pre_element(inner: str) -> None:
    source = f"<template>{inner}</template>"
    assert normalize_html(source) == f"<template>{normalize_html(inner)}</template>"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("<svg><template /></svg>   words <pre>    x</pre>", "<svg><template /></svg> words <pre>    x</pre>"),
        ("<div><pre>    x<svg><template /></svg></div>   words", "<div><pre>    x<svg><template /></svg></div> words"),
    ],
)
def test_empty_foreign_templates_do_not_extend_preformatted_spans(source: str, expected: str) -> None:
    assert normalize_html(source) == expected


@pytest.mark.parametrize("parent", ["", "<table>"])
def test_open_pre_keeps_discarded_source_inside_an_unclosed_template(parent: str) -> None:
    source = parent + "<pre><template><!DOCTYPE    html>"
    assert normalize_html(source) == source


def test_mixed_xml_preserves_only_html_pre_elements() -> None:
    xml = (
        '<rss xmlns:h="http://www.w3.org/1999/xhtml" xmlns:f="urn:other"><channel><item><title>T</title>'
        "<description><h:div><h:pre><h:code>    x\n\n\n\ty</h:code></h:pre></h:div>"
        "<f:pre>two   words</f:pre></description></item></channel></rss>"
    )
    example = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)[0]
    assert ">    x\n\n\n\ty<" in example.description_html
    assert ">two words<" in example.description_html


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "<div><pre>    x<svg><template></svg></div>   two   words",
            "<div><pre>    x<svg><template></svg></div> two words",
        ),
        ("<pre><template/><!DOCTYPE    html>", "<pre><template/><!DOCTYPE    html>"),
    ],
)
def test_implicit_pre_end_uses_the_surrounding_fragment(source: str, expected: str) -> None:
    assert normalize_html(source) == expected


@pytest.mark.parametrize(
    "tail",
    ["<template><!DOCTYPE    html><p     ", "    code<tr><td>after   code</td></tr></table>   trailing   prose"],
)
def test_ambiguous_end_in_malformed_table_keeps_source_through_eof(tail: str) -> None:
    source = "<table><pre>" + tail
    assert normalize_html(source) == source


def test_enclosing_end_bounds_a_pre_reordered_before_its_table() -> None:
    source = "<div><table><pre>    code</table></div>   two   words"
    assert normalize_html(source) == "<div><table><pre>    code</table></div> two words"


def test_unclosed_pre_preserves_trailing_whitespace() -> None:
    assert normalize_html("  Code   follows <pre>    x\n\n\n") == "Code follows <pre>    x\n\n\n"


def test_write_rss_examples_jsonl_writes_records(tmp_path: Path) -> None:
    examples = [
        RssEpisodeExample(
            title="Episode",
            description_html="<p>Desc</p>",
            summary=None,
            link="https://example.com/ep",
            guid="guid-1",
            published=None,
            feed_url="https://example.com/feed",
        )
    ]
    output_path = tmp_path / "rss.jsonl"

    write_rss_examples_jsonl(examples=examples, output_path=output_path)

    lines = output_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["source"] == "rss"
    assert payload["title"] == "Episode"
    assert payload["keywords"] == []


def test_parse_rss_examples_reads_itunes_keywords() -> None:
    xml_payload = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <item>
      <title>Python 3.13</title>
      <description>Desc</description>
      <itunes:keywords>python,python3.13, pypy ,,jit</itunes:keywords>
    </item>
  </channel>
</rss>
"""
    examples = parse_rss_examples(xml_payload, feed_url="https://example.com/feed", limit=5)

    assert examples[0].keywords == ("python", "python3.13", "pypy", "jit")
    record = FewShotExampleRecord.from_value(examples[0].to_record())
    assert record.keywords == ("python", "python3.13", "pypy", "jit")


@pytest.mark.parametrize("repeat", [1, 2000, 4000, 8000])
def test_unterminated_html_comments_discard_the_remaining_comment(repeat: int) -> None:
    assert normalize_html("<p>Keep</p>" + "<!--" * repeat + "hidden") == "<p>Keep</p>"


def test_multiple_html_comments_preserve_surrounding_text() -> None:
    assert normalize_html("before<!--one-->between<!--two-->after") == "beforebetweenafter"


class _CountedSearchText(str):
    work: int = 0

    def find(self, sub: str, start: SupportsIndex | None = 0, end: SupportsIndex | None = None) -> int:
        begin, stop, _ = slice(start, end).indices(len(self))
        result = super().find(sub, start, end)
        self.work += (result + len(sub) if result >= 0 else stop) - begin
        return result


@pytest.mark.parametrize("count", [1000, 2000, 4000, 8000])
@pytest.mark.parametrize("unit", ["<!--", "<!--ok-->"])
def test_comment_search_work_is_linear(count: int, unit: str) -> None:
    text = _CountedSearchText("before" + unit * count + "after")
    _remove_html_comments(text)
    assert text.work <= 2 * len(text)


def test_comment_scanner_preserves_escaped_delimiters() -> None:
    text = "&lt;!-- literal --&gt;<!--real comment-->text"
    assert _remove_html_comments(text) == "&lt;!-- literal --&gt;text"


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("before<p>inside</p>after", "before<p>inside</p>after"),
        ("start<b>bold</b>middle<i>italic</i>end", "start<b>bold</b>middle<i>italic</i>end"),
        ("plain text", "plain text"),
        ("<![CDATA[<p>CDATA</p>tail]]>", "<p>CDATA</p>tail"),
    ],
)
def test_rss_mixed_content_tails_appear_once(description: str, expected: str) -> None:
    xml = f"<rss><channel><item><title>Episode</title><description>{description}</description></item></channel></rss>"
    example = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)[0]
    assert example.description_html == expected


def test_rss_namespaced_child_tail_appears_once() -> None:
    from xml.etree import ElementTree

    xml = """<rss xmlns:x="urn:example"><channel><item><title>Episode</title>
    <description>before<x:p>inside</x:p>after</description></item></channel></rss>"""
    example = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)[0]
    result = ElementTree.fromstring("<description>" + example.description_html + "</description>")
    assert result.text == "before"
    assert result[0].tag == "{urn:example}p"
    assert result[0].text == "inside"
    assert result[0].tail == "after"


@pytest.mark.parametrize("reverse", [False, True])
def test_rss_declared_content_preferences_override_document_order(reverse: bool) -> None:
    fields = [
        "<description>Short description</description>",
        "<content:encoded><![CDATA[<p>Full content</p>]]></content:encoded>",
        "<itunes:subtitle>Subtitle</itunes:subtitle>",
        "<summary>Preferred summary</summary>",
        "<date>Other date</date>",
        "<updated>Updated</updated>",
        "<published>Published</published>",
        "<pubDate>Preferred publication</pubDate>",
    ]
    if reverse:
        fields.reverse()
    xml = (
        '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"'
        ' xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel><item><title>Episode</title>'
        + "".join(fields)
        + "</item></channel></rss>"
    )
    example = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)[0]
    assert example.description_html == "<p>Full content</p>"
    assert example.summary == "Preferred summary"
    assert example.published == "Preferred publication"


@pytest.mark.parametrize(
    ("fields", "description", "summary"),
    [
        (
            "<description>Fallback</description><encoded> </encoded><summary> </summary><subtitle>Sub</subtitle>",
            "Fallback",
            "Sub",
        ),
        (
            "<description>Fallback</description><encoded/><encoded>First</encoded><encoded>Second</encoded>"
            "<subtitle>Sub</subtitle><summary/><summary>First summary</summary><summary>Second summary</summary>",
            "First",
            "First summary",
        ),
    ],
)
def test_rss_preferences_fall_back_and_keep_same_tag_order(fields: str, description: str, summary: str) -> None:
    xml = "<rss><channel><item><title>Episode</title>" + fields + "</item></channel></rss>"
    example = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)[0]
    assert example.description_html == description
    assert example.summary == summary


@pytest.mark.parametrize(
    "description",
    [
        "<![CDATA[<p>&lt;script&gt;quoted&lt;/script&gt; &amp; &copy;</p>]]>",
        "&lt;p&gt;&amp;lt;script&amp;gt;quoted&amp;lt;/script&amp;gt; &amp;amp; &amp;copy;&lt;/p&gt;",
        "<p>&lt;script&gt;quoted&lt;/script&gt; &amp; &#169;</p>",
    ],
    ids=["cdata-html", "xml-escaped-html", "xml-children"],
)
def test_rss_entities_do_not_create_html_elements(description: str) -> None:
    from html.parser import HTMLParser

    class Structure(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.tags: list[str] = []
            self.text: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self.tags.append(tag)

        def handle_data(self, data: str) -> None:
            self.text.append(data)

    xml = f"<rss><channel><item><title>Episode</title><description>{description}</description></item></channel></rss>"
    example = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)[0]
    parsed = Structure()
    parsed.feed(example.description_html)
    parsed.close()
    assert parsed.tags == ["p"]
    assert "".join(parsed.text) == "<script>quoted</script> & ©"


def test_rss_mixed_content_leading_text_stays_text() -> None:
    xml = """<rss><channel><item><title>Episode</title><description>
    &lt;script&gt;literal&lt;/script&gt; &amp; <p>inside</p>tail &lt;tag&gt;
    </description></item></channel></rss>"""
    example = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)[0]
    assert example.description_html == "&lt;script&gt;literal&lt;/script&gt; &amp; <p>inside</p>tail &lt;tag&gt;"


def test_normalize_html_keeps_entities_in_text_and_attributes() -> None:
    source = '<p title="&quot; &lt;tag&gt; &amp;">&lt;!--literal--&gt; &amp; &nbsp; &#60;code&#62;</p>'
    assert normalize_html(source + "<!--real-->") == source


def test_rss_xml_escaped_ampersand_remains_literal() -> None:
    xml = (
        "<rss><channel><item><title>Episode</title><description><p>&amp;copy;</p></description></item></channel></rss>"
    )
    example = parse_rss_examples(xml, feed_url="https://feed.example/", limit=1)[0]
    assert example.description_html == "<p>&amp;copy;</p>"


@pytest.mark.parametrize(
    ("feed", "expected"),
    [
        (
            """<rss xmlns:i="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:x="urn:other"><channel>
              <category>Feed topic</category>
              <item><guid>first</guid><title>Episode</title><description>Notes</description></item>
              <item><guid>second</guid><title>Episode</title><description>Notes</description>
                <category> Shared </category><category> Data Science </category>
                <i:keywords>Original, Shared,Original</i:keywords>
                <category>Data Science</category><category> </category><category>Art, Design</category>
                <x:category>Foreign</x:category><x:group><category>Nested</category></x:group>
              </item></channel></rss>""",
            ("Original", "Shared", "Data Science", "Art, Design"),
        ),
        (
            """<feed xmlns="http://www.w3.org/2005/Atom" xmlns:x="urn:other"><category term="Feed topic"/>
              <entry><id>first</id><title>Episode</title><content>Notes</content></entry>
              <entry><id>second</id><title>Episode</title><content>Notes</content>
                <category term=" Data Science " label="Display name"/><category term="Data Science"/>
                <category term="Art, Design"/><category term=" "/><category label="No term"/>
                <x:category term="Foreign"/><source><category term="Nested"/></source>
              </entry></feed>""",
            ("Data Science", "Art, Design"),
        ),
    ],
    ids=["rss", "atom"],
)
def test_episode_categories_rank_exported_examples(feed: str, expected: tuple[str, ...], tmp_path: Path) -> None:
    first, second = parse_rss_examples(feed, feed_url="https://feed.example/", limit=2)
    output = tmp_path / "examples.jsonl"
    write_rss_examples_jsonl(examples=(first, second), output_path=output)
    records = load_few_shot_records(output)
    assert [record.keywords for record in records] == [(), expected]
    (selected,) = select_few_shot_records(examples=records, topics=["Data Science"], limit=1)
    assert selected.example_id == second.example_id()


def test_oversized_episode_category_preserves_previous_corpus(tmp_path: Path) -> None:
    category = "ü" * (128 * 1024)
    feed = (
        "<rss><channel><item><title>A</title><description>B</description>"
        f"<category>{category}</category></item></channel></rss>"
    )
    episodes = parse_rss_examples(feed, feed_url="https://feed.example/", limit=1)
    output = tmp_path / "examples.jsonl"
    output.write_bytes(b"previous corpus\n")
    with pytest.raises(RssExamplesError, match="line limit"):
        write_rss_examples_jsonl(examples=episodes, output_path=output)
    assert output.read_bytes() == b"previous corpus\n"
