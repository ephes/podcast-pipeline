from __future__ import annotations

from podcast_pipeline.markdown_html import markdown_to_deterministic_html


def test_markdown_to_deterministic_html_is_stable() -> None:
    markdown = "\n".join(
        [
            "# Title",
            "",
            "See [OpenAI](https://openai.com) and `code`.",
            "",
            "- One",
            "- Two",
            "",
        ],
    )

    expected = "\n".join(
        [
            "<h1>Title</h1>",
            '<p>See <a href="https://openai.com">OpenAI</a> and <code>code</code>.</p>',
            "<ul>",
            "<li>One</li>",
            "<li>Two</li>",
            "</ul>",
            "",
        ],
    )

    rendered = markdown_to_deterministic_html(markdown)
    assert rendered == expected
    assert rendered == markdown_to_deterministic_html(markdown)


def test_markdown_to_deterministic_html_renders_lists_and_paragraphs() -> None:
    markdown = "\n".join(
        [
            "Intro with <tags> & stuff.",
            "",
            "1. First",
            "2. Second with *em* and **strong**",
            "",
            "- Bullet `code`",
            "- Another",
            "",
            "Plain line one",
            "Plain line two",
            "",
        ],
    )

    expected = "\n".join(
        [
            "<p>Intro with &lt;tags&gt; &amp; stuff.</p>",
            "<ol>",
            "<li>First</li>",
            "<li>Second with <em>em</em> and <strong>strong</strong></li>",
            "</ol>",
            "<ul>",
            "<li>Bullet <code>code</code></li>",
            "<li>Another</li>",
            "</ul>",
            "<p>Plain line one Plain line two</p>",
            "",
        ],
    )

    rendered = markdown_to_deterministic_html(markdown)
    assert rendered == expected


def test_markdown_link_rejects_javascript_scheme() -> None:
    md = "[click me](javascript:alert(1))\n"
    rendered = markdown_to_deterministic_html(md)
    assert "javascript:" not in rendered
    assert "click me" in rendered
    assert "<a " not in rendered


def test_markdown_link_allows_https_and_mailto() -> None:
    md = "[site](https://example.com) and [email](mailto:a@b.com)\n"
    rendered = markdown_to_deterministic_html(md)
    assert 'href="https://example.com"' in rendered
    assert 'href="mailto:a@b.com"' in rendered


def test_markdown_link_allows_relative_urls() -> None:
    md = "[doc](./readme.md)\n"
    rendered = markdown_to_deterministic_html(md)
    assert 'href="./readme.md"' in rendered


def test_markdown_link_rejects_data_scheme() -> None:
    md = "[bad](data:text/html,<script>alert(1)</script>)\n"
    rendered = markdown_to_deterministic_html(md)
    assert "data:" not in rendered
    assert "<a " not in rendered
    assert "bad" in rendered


def _inline(markdown: str) -> str:
    rendered = markdown_to_deterministic_html(markdown + "\n")
    assert rendered.startswith("<p>") and rendered.endswith("</p>\n"), rendered
    return rendered[len("<p>") : -len("</p>\n")]


def test_markdown_link_keeps_balanced_parentheses_in_url() -> None:
    md = "- [Python](https://en.wikipedia.org/wiki/Python_(programming_language)) und mehr\n"
    assert markdown_to_deterministic_html(md) == "\n".join(
        [
            "<ul>",
            '<li><a href="https://en.wikipedia.org/wiki/Python_(programming_language)">Python</a> und mehr</li>',
            "</ul>",
            "",
        ],
    )


def test_markdown_link_keeps_nested_parentheses_in_url() -> None:
    assert _inline("See [x](https://example.com/a_(b_(c))_d) now") == (
        'See <a href="https://example.com/a_(b_(c))_d">x</a> now'
    )


def test_markdown_link_ends_at_first_unmatched_close_paren() -> None:
    assert _inline("([x](https://example.com/a) more)") == ('(<a href="https://example.com/a">x</a> more)')


def test_markdown_link_with_unbalanced_open_paren_stays_plain_text() -> None:
    assert _inline("[x](https://example.com/a_(b and more") == ("[x](https://example.com/a_(b and more")


def test_markdown_link_rejects_javascript_scheme_with_balanced_parens() -> None:
    assert _inline("[click me](javascript:alert(1)) after") == "click me after"


def test_markdown_rejected_data_link_leaves_no_stray_paren() -> None:
    assert _inline("[x](data:text/html,<script>alert(1)</script>) after") == "x after"


def test_markdown_asterisks_between_digits_stay_literal() -> None:
    assert _inline("2*3*4 math") == "2*3*4 math"


def test_markdown_asterisks_surrounded_by_spaces_stay_literal() -> None:
    assert _inline("a * b * c") == "a * b * c"


def test_markdown_emphasis_and_strong_still_render() -> None:
    assert _inline("*em* and **strong** and *x **y** z*") == (
        "<em>em</em> and <strong>strong</strong> and <em>x <strong>y</strong> z</em>"
    )


def test_markdown_emphasis_does_not_close_after_whitespace() -> None:
    assert _inline("*a * b*") == "<em>a * b</em>"
    assert _inline("*open but never closed *") == "*open but never closed *"


def test_markdown_relative_link_keeps_time_in_query() -> None:
    assert _inline("[Kapitel](./folge?t=01:20)") == '<a href="./folge?t=01:20">Kapitel</a>'


def test_markdown_relative_link_keeps_colon_in_fragment() -> None:
    assert _inline("[Ab 1:20](folge#t=1:20) und [hier](#t=00:01:20)") == (
        '<a href="folge#t=1:20">Ab 1:20</a> und <a href="#t=00:01:20">hier</a>'
    )


def test_markdown_relative_link_target_is_html_escaped() -> None:
    assert _inline('[x](/folge?t=1:20&a="b"<c>)') == ('<a href="/folge?t=1:20&amp;a=&quot;b&quot;&lt;c&gt;">x</a>')


def test_markdown_link_keeps_http_and_https_ports() -> None:
    assert _inline("[a](http://localhost:8000/x?t=1:20) [b](HTTPS://example.com:8443/#t=2:00)") == (
        '<a href="http://localhost:8000/x?t=1:20">a</a> <a href="HTTPS://example.com:8443/#t=2:00">b</a>'
    )


def test_markdown_link_rejects_schemes_before_query_or_fragment() -> None:
    assert _inline("[a](javascript:alert('?x=1:2')) [b](data:text/html#x:y) [c](vbscript:/x)") == "a b c"


def _blocks(markdown: str) -> list[str]:
    return markdown_to_deterministic_html(markdown).splitlines()


def test_markdown_ordered_list_keeps_continued_numbering() -> None:
    assert _blocks("4. Viertens\n5. Fünftens\n") == [
        '<ol start="4">',
        "<li>Viertens</li>",
        "<li>Fünftens</li>",
        "</ol>",
    ]


def test_markdown_ordered_lists_get_their_own_start_after_each_block() -> None:
    markdown = "\n".join(
        [
            "3. Drei",
            "Absatz",
            "7. Sieben",
            "## Teil",
            "1. Eins",
            "2. Zwei",
            "- Punkt",
            "04. Vier",
            "",
            "0. Null",
            "",
        ],
    )
    assert _blocks(markdown) == [
        '<ol start="3">',
        "<li>Drei</li>",
        "</ol>",
        "<p>Absatz</p>",
        '<ol start="7">',
        "<li>Sieben</li>",
        "</ol>",
        "<h2>Teil</h2>",
        "<ol>",
        "<li>Eins</li>",
        "<li>Zwei</li>",
        "</ol>",
        "<ul>",
        "<li>Punkt</li>",
        "</ul>",
        '<ol start="4">',
        "<li>Vier</li>",
        "</ol>",
        '<ol start="0">',
        "<li>Null</li>",
        "</ol>",
    ]


def test_markdown_ordered_list_start_uses_ascii_digits() -> None:
    assert _blocks("٤. Arabisch-indisch\n")[0] == '<ol start="4">'
    assert _blocks("1" * 5000 + ". Lang\n")[0] == f'<ol start="{"1" * 5000}">'


def test_markdown_indented_bullet_nests_inside_previous_item() -> None:
    assert _blocks("- A\n  - B\n- C\n") == [
        "<ul>",
        "<li>A",
        "<ul>",
        "<li>B</li>",
        "</ul>",
        "</li>",
        "<li>C</li>",
        "</ul>",
    ]


def test_markdown_nested_lists_mix_kinds_and_levels() -> None:
    markdown = "\n".join(
        [
            "1. Eins",
            "   - Unterpunkt",
            "     1. Tief",
            "     2. Tiefer",
            "   - Zweiter Unterpunkt",
            "\t3. Tab-Ebene",
            "2. Zwei",
            "",
        ],
    )
    assert _blocks(markdown) == [
        "<ol>",
        "<li>Eins",
        "<ul>",
        "<li>Unterpunkt",
        "<ol>",
        "<li>Tief</li>",
        "<li>Tiefer</li>",
        "</ol>",
        "</li>",
        "<li>Zweiter Unterpunkt</li>",
        "</ul>",
        '<ol start="3">',
        "<li>Tab-Ebene</li>",
        "</ol>",
        "</li>",
        "<li>Zwei</li>",
        "</ol>",
    ]


def test_markdown_slightly_indented_item_stays_a_sibling() -> None:
    assert _blocks("- A\n - B\n") == ["<ul>", "<li>A</li>", "<li>B</li>", "</ul>"]


def test_markdown_indented_continuation_lines_join_their_item() -> None:
    markdown = "\n".join(
        [
            "- Erster Punkt",
            "  geht hier *weiter*",
            "  - Unterpunkt",
            "    mit Fortsetzung",
            "- Zweiter",
            "",
        ],
    )
    assert _blocks(markdown) == [
        "<ul>",
        "<li>Erster Punkt geht hier <em>weiter</em>",
        "<ul>",
        "<li>Unterpunkt mit Fortsetzung</li>",
        "</ul>",
        "</li>",
        "<li>Zweiter</li>",
        "</ul>",
    ]


def test_markdown_indentation_outside_lists_keeps_paragraph_meaning() -> None:
    assert _blocks("Absatz\n  - kein Punkt\n    eingerückt\n") == ["<p>Absatz - kein Punkt eingerückt</p>"]
    assert _blocks("  - Eingerückt am Anfang\n") == ["<p>- Eingerückt am Anfang</p>"]


def test_markdown_unindented_line_or_blank_line_ends_nested_lists() -> None:
    assert _blocks("- A\n  - B\nDanach\n\n- C\n") == [
        "<ul>",
        "<li>A",
        "<ul>",
        "<li>B</li>",
        "</ul>",
        "</li>",
        "</ul>",
        "<p>Danach</p>",
        "<ul>",
        "<li>C</li>",
        "</ul>",
    ]


def test_markdown_nested_list_kind_switch_stays_inside_parent_item() -> None:
    assert _blocks("- A\n  - B\n  1. C\n") == [
        "<ul>",
        "<li>A",
        "<ul>",
        "<li>B</li>",
        "</ul>",
        "<ol>",
        "<li>C</li>",
        "</ol>",
        "</li>",
        "</ul>",
    ]


def test_markdown_link_title_becomes_attribute() -> None:
    assert _inline('[Doku](https://x/doc "Titel")') == '<a href="https://x/doc" title="Titel">Doku</a>'
    assert _inline("[a](./x 'Kapitel 1') [b](/y (Mehr & <so>))") == (
        '<a href="./x" title="Kapitel 1">a</a> <a href="/y" title="Mehr &amp; &lt;so&gt;">b</a>'
    )


def test_markdown_link_title_may_contain_closing_paren() -> None:
    assert _inline('[x](https://example.com "a) b") danach') == (
        '<a href="https://example.com" title="a) b">x</a> danach'
    )


def test_markdown_link_title_does_not_bypass_scheme_check() -> None:
    assert _inline('[klick](javascript:alert(1) "Titel") nach') == "klick nach"


def test_markdown_autolinks_render_allowed_schemes() -> None:
    assert _inline("<https://example.org/a> und <mailto:a@b.de> und <hallo@example.org>") == (
        '<a href="https://example.org/a">https://example.org/a</a> und '
        '<a href="mailto:a@b.de">mailto:a@b.de</a> und '
        '<a href="mailto:hallo@example.org">hallo@example.org</a>'
    )


def test_markdown_autolinks_escape_url_characters() -> None:
    assert _inline('<https://example.org/?a=1&b="2">') == (
        '<a href="https://example.org/?a=1&amp;b=&quot;2&quot;">https://example.org/?a=1&amp;b=&quot;2&quot;</a>'
    )


def test_markdown_autolinks_reject_other_schemes_and_plain_tags() -> None:
    assert _inline("<javascript:alert(1)> <data:text/html,x> <tags> <a b:c>") == (
        "&lt;javascript:alert(1)&gt; &lt;data:text/html,x&gt; &lt;tags&gt; &lt;a b:c&gt;"
    )


def test_markdown_autolink_inside_link_label_does_not_nest_anchors() -> None:
    assert _inline("[<https://a.example>](https://b.example)") == (
        '<a href="https://b.example">&lt;https://a.example&gt;</a>'
    )


def test_markdown_triple_asterisks_render_em_around_strong() -> None:
    assert _inline("***beides*** und x ***y*** z") == (
        "<em><strong>beides</strong></em> und x <em><strong>y</strong></em> z"
    )


def test_markdown_triple_asterisks_follow_first_closer() -> None:
    assert _inline("***a** b*") == "<em><strong>a</strong> b</em>"
    assert _inline("***a* b**") == "<strong><em>a</em> b</strong>"


def test_markdown_triple_asterisks_without_outer_closer_keep_literal_stars() -> None:
    assert _inline("***a** b") == "*<strong>a</strong> b"
    assert _inline("***a* b") == "**<em>a</em> b"


def test_markdown_emphasized_autolink_in_link_label_does_not_nest_anchors() -> None:
    assert _inline("[*<https://a.example>*](https://b.example)") == (
        '<a href="https://b.example"><em>&lt;https://a.example&gt;</em></a>'
    )


def test_markdown_emphasis_closers_skip_links_autolinks_and_code() -> None:
    assert _inline("***[x](https://example.org/a*b)***") == (
        '<em><strong><a href="https://example.org/a*b">x</a></strong></em>'
    )
    assert _inline("***a** `b*c` d*") == "<em><strong>a</strong> <code>b*c</code> d</em>"
    assert _inline("*a `*` b* **c `**` d** *x <https://a*b> y*") == (
        "<em>a <code>*</code> b</em> <strong>c <code>**</code> d</strong> "
        '<em>x <a href="https://a*b">https://a*b</a> y</em>'
    )


def test_markdown_unmatched_triple_asterisks_stay_literal() -> None:
    assert _inline("***a") == "***a"


def test_markdown_unclosed_title_does_not_swallow_following_link() -> None:
    assert _inline('[x](./a "open) then [y](/b "title")') == (
        '<a href="./a &quot;open">x</a> then <a href="/b" title="title">y</a>'
    )


def test_markdown_email_autolink_encodes_uri_delimiters() -> None:
    assert _inline("<name#tag@example.org> <a/b?c%d@example.org>") == (
        '<a href="mailto:name%23tag@example.org">name#tag@example.org</a> '
        '<a href="mailto:a%2Fb%3Fc%25d@example.org">a/b?c%d@example.org</a>'
    )


def test_markdown_emphasis_keeps_tokens_right_after_the_opener() -> None:
    assert _inline("*[doc](/a*b)* *`a*b`* *<https://a*b>*") == (
        '<em><a href="/a*b">doc</a></em> <em><code>a*b</code></em> <em><a href="https://a*b">https://a*b</a></em>'
    )


def test_markdown_star_runs_without_closer_stay_literal() -> None:
    assert _inline("***word ***") == "***word ***"
    assert _inline("**a*") == "*<em>a</em>"


def test_markdown_email_autolink_encodes_ampersand_and_equals() -> None:
    assert _inline("<a&b=c@example.org>") == '<a href="mailto:a%26b%3Dc@example.org">a&amp;b=c@example.org</a>'


def test_markdown_rejected_autolink_stays_escaped_text_whole() -> None:
    assert _inline("<ftp://[x](https://example.org)> danach") == "&lt;ftp://[x](https://example.org)&gt; danach"
    assert _inline("[<ftp://x*y*z>](https://u)") == '<a href="https://u">&lt;ftp://x*y*z&gt;</a>'
