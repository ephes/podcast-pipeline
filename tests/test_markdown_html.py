from __future__ import annotations

import time

import pytest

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
    # No link to the label; the URL after `(` is a bare URL and links on its own.
    assert _inline("[x](https://example.com/a_(b and more") == (
        '[x](<a href="https://example.com/a_(b">https://example.com/a_(b</a> and more'
    )
    assert _inline("[x](/a_(b and more") == "[x](/a_(b and more"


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


def _render(*lines: str) -> str:
    return markdown_to_deterministic_html("\n".join(lines))


@pytest.mark.parametrize("line", ["---", "***", "___", "* * *", "- - -", "_ _ _", " ----  ", "*\t*\t*"])
def test_markdown_thematic_breaks_render_hr(line: str) -> None:
    assert _render("Vorher", line, "Nachher") == "<p>Vorher</p>\n<hr>\n<p>Nachher</p>\n"


def test_markdown_spaced_star_break_is_never_a_list_item() -> None:
    assert _render("* * *") == "<hr>\n"
    assert _render("- Eins", "* * *", "- Zwei") == "<ul>\n<li>Eins</li>\n</ul>\n<hr>\n<ul>\n<li>Zwei</li>\n</ul>\n"
    assert _render("- Eins", "  * * *") == "<ul>\n<li>Eins</li>\n</ul>\n<hr>\n"


def test_markdown_short_or_mixed_runs_are_no_break() -> None:
    assert _render("--") == "<p>--</p>\n"
    assert _render("-*-") == "<p>-*-</p>\n"
    assert _render("***fett***") == "<p><em><strong>fett</strong></em></p>\n"


def test_markdown_backslash_escapes_keep_punctuation_literal() -> None:
    assert _inline(r"a \*not em\* b") == "a *not em* b"
    assert _inline(r"\_x\_ \[x](y) \`code\` \<https://a.example> \\") == (
        "_x_ [x](y) `code` &lt;https://a.example&gt; \\"
    )
    assert _inline(r"a\b C:\Users") == "a\\b C:\\Users"


def test_markdown_escaped_markers_never_close_emphasis() -> None:
    assert _inline(r"*a \* b*") == "<em>a * b</em>"
    assert _inline(r"**a \** b**") == "<strong>a ** b</strong>"
    assert _inline(r"_a \_ b_") == "<em>a _ b</em>"
    assert _inline(r"\\*em*") == "\\<em>em</em>"


def test_markdown_escapes_stay_literal_in_code_and_autolinks() -> None:
    assert _inline(r"`a\*b` <https://a.example/\*>") == (
        '<code>a\\*b</code> <a href="https://a.example/\\*">https://a.example/\\*</a>'
    )


def test_markdown_escapes_in_link_label_url_and_title() -> None:
    assert _inline(r"[a\]b](https://x.example/\(y) [c](/d 'it\'s')") == (
        '<a href="https://x.example/(y">a]b</a> <a href="/d" title="it&#x27;s">c</a>'
    )
    assert _inline(r'[t](/u "say \") ok")') == '<a href="/u" title="say &quot;) ok">t</a>'


def test_markdown_escaped_scheme_colon_is_still_rejected() -> None:
    assert _inline(r"[x](javascript\:alert(1))") == "x"


def test_markdown_blockquote_renders_inner_blocks() -> None:
    assert _render("> Zitat mit *em*", "> zweite Zeile", ">", "> - Punkt", "Danach") == (
        "<blockquote>\n<p>Zitat mit <em>em</em> zweite Zeile</p>\n<ul>\n<li>Punkt</li>\n</ul>\n</blockquote>\n"
        "<p>Danach</p>\n"
    )


def test_markdown_blockquote_nests_and_ends_at_blank_line() -> None:
    assert _render(">Eins", ">> Zwei", "", "> Drei") == (
        "<blockquote>\n<p>Eins</p>\n<blockquote>\n<p>Zwei</p>\n</blockquote>\n</blockquote>\n"
        "<blockquote>\n<p>Drei</p>\n</blockquote>\n"
    )
    assert _render(">") == "<blockquote></blockquote>\n"


def test_markdown_blockquote_interrupts_paragraph_and_list() -> None:
    assert _render("Text", "> Zitat", "- Punkt", "> Zitat") == (
        "<p>Text</p>\n<blockquote>\n<p>Zitat</p>\n</blockquote>\n<ul>\n<li>Punkt</li>\n</ul>\n"
        "<blockquote>\n<p>Zitat</p>\n</blockquote>\n"
    )
    assert _render("- Punkt", "  > weiter") == "<ul>\n<li>Punkt &gt; weiter</li>\n</ul>\n"


def test_markdown_blockquote_depth_is_bounded() -> None:
    rendered = _render(">" * 5000 + " tief")
    assert rendered.count("<blockquote>") == 8
    assert rendered.count("</blockquote>") == 8
    assert "&gt;" * 4992 + " tief" in rendered


def test_markdown_underscore_emphasis() -> None:
    assert _inline("__fett__ und _kursiv_ und ___beides___") == (
        "<strong>fett</strong> und <em>kursiv</em> und <em><strong>beides</strong></em>"
    )
    assert _inline("___a__ b_ ___a_ b__") == "<em><strong>a</strong> b</em> <strong><em>a</em> b</strong>"
    assert _inline("**_x_** _**y**_ (_z_).") == "<strong><em>x</em></strong> <em><strong>y</strong></em> (<em>z</em>)."


def test_markdown_intraword_underscores_stay_literal() -> None:
    assert _inline("snake_case_name foo_bar_ 1_000_000 _ a _") == "snake_case_name foo_bar_ 1_000_000 _ a _"
    assert _inline("_foo_bar_") == "<em>foo_bar</em>"
    assert _inline("https://x.example/a_b_c") == '<a href="https://x.example/a_b_c">https://x.example/a_b_c</a>'


def test_markdown_underscore_emphasis_skips_links_and_code() -> None:
    assert _inline("_a [x](/p_q_) `r_` b_") == '<em>a <a href="/p_q_">x</a> <code>r_</code> b</em>'


def test_markdown_underscore_closer_checks_the_whole_run() -> None:
    assert _inline("__Chapter___2__") == "<strong>Chapter___2</strong>"
    assert _inline("_a___b_") == "<em>a___b</em>"
    assert _inline("__a ___") == "__a ___"


def test_markdown_escaped_marker_before_triple_opener_stays_literal() -> None:
    assert _inline(r"\****x***") == "*<em><strong>x</strong></em>"
    assert _inline(r"\____x___") == "_<em><strong>x</strong></em>"


def test_markdown_url_with_underscores_stays_whole_as_autolink() -> None:
    assert _inline("<https://x.example/_pfad_>") == ('<a href="https://x.example/_pfad_">https://x.example/_pfad_</a>')


@pytest.mark.parametrize(
    "markdown",
    [
        "a" + "_" * 200_000 + "x",
        "(" + "_" * 200_000 + "x",
        "[" * 100_000 + "x",
        "[a\\]" * 50_000,
        "__a___b " * 50_000,
        "_a " * 50_000,
        "*a " * 50_000,
        "_a" + "_" * 200_000 + " b",
    ],
)
def test_markdown_long_underscore_and_bracket_runs_render_quickly(markdown: str) -> None:
    started = time.perf_counter()
    markdown_to_deterministic_html(markdown)
    assert time.perf_counter() - started < 5


def test_markdown_bare_urls_become_links_without_trailing_punctuation() -> None:
    assert _inline("Siehe https://example.org/a.") == (
        'Siehe <a href="https://example.org/a">https://example.org/a</a>.'
    )
    assert _inline("https://x.org/a?b=1, weiter: http://y.org!") == (
        '<a href="https://x.org/a?b=1">https://x.org/a?b=1</a>, weiter: <a href="http://y.org">http://y.org</a>!'
    )
    assert _inline("„https://x.org/z“") == '„<a href="https://x.org/z">https://x.org/z</a>“'


def test_markdown_bare_url_keeps_balanced_parentheses() -> None:
    url = "https://en.wikipedia.org/wiki/Python_(programming_language)"
    assert _inline(f"({url})") == f'(<a href="{url}">{url}</a>)'
    assert _inline("Mehr unter https://x.org/a)") == 'Mehr unter <a href="https://x.org/a">https://x.org/a</a>)'


def test_markdown_bare_urls_in_code_and_links_are_not_linked_twice() -> None:
    assert _inline("`https://code.org`") == "<code>https://code.org</code>"
    assert _inline("[Mehr https://in.label](https://x.org)") == '<a href="https://x.org">Mehr https://in.label</a>'
    assert _inline("[https://x.org](https://x.org)") == '<a href="https://x.org">https://x.org</a>'
    assert _inline("<https://auto.org>") == '<a href="https://auto.org">https://auto.org</a>'


def test_markdown_bare_url_resolves_escapes_and_leaves_labels_alone() -> None:
    assert _inline("https://x.example/a\\_b") == '<a href="https://x.example/a_b">https://x.example/a_b</a>'
    assert _inline("https://x.example/a\\_") == '<a href="https://x.example/a_">https://x.example/a_</a>'
    assert _inline("[https://x.example/a\\_b](/p)") == '<a href="/p">https://x.example/a_b</a>'


def test_markdown_bare_url_ends_before_a_code_span() -> None:
    assert _inline("https://x.example/`code`") == (
        '<a href="https://x.example/">https://x.example/</a><code>code</code>'
    )
    assert _inline("https://x.example/a\\` and `plain`") == (
        '<a href="https://x.example/a">https://x.example/a</a>` and <code>plain</code>'
    )


def test_markdown_bare_url_before_a_backslash_break() -> None:
    assert markdown_to_deterministic_html("https://x.example/a.\\\nb\n") == (
        '<p><a href="https://x.example/a">https://x.example/a</a>.<br />\nb</p>\n'
    )
    # A literal trailing backslash (end of block, before a space break) stays in the URL.
    assert _inline("https://x.example/#a.\\") == '<a href="https://x.example/#a.\\">https://x.example/#a.\\</a>'
    assert markdown_to_deterministic_html("https://x.example/a\\  \nb\n") == (
        '<p><a href="https://x.example/a\\">https://x.example/a\\</a><br />\nb</p>\n'
    )


def test_markdown_link_label_emphasis_ignores_bare_urls() -> None:
    assert _inline("[*https://x.example/a*b](/p)") == '<a href="/p"><em>https://x.example/a</em>b</a>'


def test_markdown_bare_url_needs_http_scheme_and_word_boundary() -> None:
    assert _inline("javascript:alert(1) data:text/html,x ftp://x.org") == (
        "javascript:alert(1) data:text/html,x ftp://x.org"
    )
    assert _inline("xhttps://nope.org https://_ https://") == "xhttps://nope.org https://_ https://"


def test_markdown_bare_url_inside_emphasis_keeps_the_closer() -> None:
    assert _inline("*https://em.org* und **https://strong.org**") == (
        '<em><a href="https://em.org">https://em.org</a></em> und '
        '<strong><a href="https://strong.org">https://strong.org</a></strong>'
    )
    assert _inline("_a https://x.org/b_c_ d_") == '<em>a <a href="https://x.org/b_c">https://x.org/b_c</a></em> d_'


def test_markdown_fenced_code_renders_escaped_pre_block() -> None:
    markdown = "Vorher\n```python\nx = 1 < 2 *nicht*\n\n  [a](b) `c`\n```\nNachher\n"
    assert markdown_to_deterministic_html(markdown) == (
        "<p>Vorher</p>\n<pre><code>x = 1 &lt; 2 *nicht*\n\n  [a](b) `c`\n</code></pre>\n<p>Nachher</p>\n"
    )


def test_markdown_tilde_fence_closes_only_on_a_long_enough_run() -> None:
    assert markdown_to_deterministic_html("~~~~\n~~~\n```\n~~~~~\nweiter\n") == (
        "<pre><code>~~~\n```\n</code></pre>\n<p>weiter</p>\n"
    )


def test_markdown_unclosed_fence_runs_to_the_end() -> None:
    assert markdown_to_deterministic_html("```\ncode\n# kein Titel\n") == (
        "<pre><code>code\n# kein Titel\n</code></pre>\n"
    )


def test_markdown_backtick_fence_info_with_backtick_is_no_fence() -> None:
    assert _inline("``` a`b") == "``` a`b"


def test_markdown_fence_in_quote_and_list() -> None:
    assert markdown_to_deterministic_html("> ```\n> *q*\n> ```\n") == (
        "<blockquote>\n<pre><code>*q*\n</code></pre>\n</blockquote>\n"
    )
    # An indented fence belongs to the item; its indentation is removed from the code lines.
    assert markdown_to_deterministic_html("- item\n  ```\n  code\n    more\n  ```\n  after\n- next\n") == (
        "<ul>\n<li>item\n<pre><code>code\n  more\n</code></pre>\nafter\n</li>\n<li>next</li>\n</ul>\n"
    )
    # An unindented fence ends the list.
    assert markdown_to_deterministic_html("- item\n```\ncode\n```\n") == (
        "<ul>\n<li>item</li>\n</ul>\n<pre><code>code\n</code></pre>\n"
    )


def test_markdown_fences_in_list_items_keep_text_order_and_ownership() -> None:
    assert markdown_to_deterministic_html("- a\n  ```\n  x\n  ```\n  mid\n  ```\n  y\n  ```\n  end\n") == (
        "<ul>\n<li>a\n<pre><code>x\n</code></pre>\nmid\n<pre><code>y\n</code></pre>\nend\n</li>\n</ul>\n"
    )
    assert markdown_to_deterministic_html("- a\n  ```\n  x\n  ```\n  mid\n  - b\n") == (
        "<ul>\n<li>a\n<pre><code>x\n</code></pre>\nmid\n<ul>\n<li>b</li>\n</ul>\n</li>\n</ul>\n"
    )
    # A fence left open at the end still closes inside its item.
    assert (
        markdown_to_deterministic_html("- a\n  ```\n  x\n")
        == "<ul>\n<li>a\n<pre><code>x\n</code></pre>\n</li>\n</ul>\n"
    )


def test_markdown_fence_after_tab_strips_by_columns() -> None:
    assert markdown_to_deterministic_html("-\t```\n    code\n\t```\n") == (
        "<ul>\n<li>\n<pre><code>code\n</code></pre>\n</li>\n</ul>\n"
    )
    # Trailing spaces after the opener do not move its column; a tab past it keeps its rest.
    assert markdown_to_deterministic_html("- ```  \n    code\n\tdeep\n  ```\n") == (
        "<ul>\n<li>\n<pre><code>  code\n  deep\n</code></pre>\n</li>\n</ul>\n"
    )


def test_markdown_fence_right_after_list_marker_stays_in_the_item() -> None:
    assert markdown_to_deterministic_html("- ```\n  code\n  ```\n- next\n") == (
        "<ul>\n<li>\n<pre><code>code\n</code></pre>\n</li>\n<li>next</li>\n</ul>\n"
    )
    assert markdown_to_deterministic_html("- a\n  1. ~~~py\n     deep\n     ~~~\n  2. b\n") == (
        "<ul>\n<li>a\n<ol>\n<li>\n<pre><code>deep\n</code></pre>\n</li>\n<li>b</li>\n</ol>\n</li>\n</ul>\n"
    )


def test_markdown_hard_line_breaks_render_br() -> None:
    assert markdown_to_deterministic_html("eins  \nzwei\\\ndrei\n") == "<p>eins<br />\nzwei<br />\ndrei</p>\n"
    assert markdown_to_deterministic_html("- a  \n  b\n- c\\\n  d\n") == (
        "<ul>\n<li>a<br />\nb</li>\n<li>c<br />\nd</li>\n</ul>\n"
    )
    assert markdown_to_deterministic_html("> a  \n> b\n") == "<blockquote>\n<p>a<br />\nb</p>\n</blockquote>\n"


def test_markdown_hard_break_is_ignored_at_the_end_of_a_block() -> None:
    assert _inline("ende\\") == "ende\\"
    assert _inline("ende  ") == "ende"
    # A backslash before trailing spaces stays literal; the spaces make the break.
    assert markdown_to_deterministic_html("a\\  \nb\n") == "<p>a\\<br />\nb</p>\n"
    assert markdown_to_deterministic_html("a\\\\\nb\n") == "<p>a\\ b</p>\n"


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("``a`b``", "<code>a`b</code>"),
        ("*before ``a`b* [x](/p) <c> ```z`` after*", "<em>before <code>a`b* [x](/p) &lt;c&gt; ```z</code> after</em>"),
        ("``a`  \nb``", "<code>a` b</code>"),
        ("a ``x``` *ok* `y`", "a ``x``` <em>ok</em> <code>y</code>"),
        (r"\``a`", "`<code>a</code>"),
        (r"``a\``", "<code>a\\</code>"),
    ],
)
def test_inline_code_pairs_equal_backtick_runs(markdown: str, expected: str) -> None:
    assert _inline(markdown) == expected


def test_code_in_link_label_preserves_inner_link_syntax() -> None:
    assert _inline("[``a`b [docs](/inside)``](/outside)") == '<a href="/outside"><code>a`b [docs](/inside)</code></a>'


def test_backtick_in_autolink_inside_link_label_stays_literal() -> None:
    assert _inline("[<https://example.org/a`b>](/outside) and `tail`") == (
        '<a href="/outside">&lt;https://example.org/a`b&gt;</a> and <code>tail</code>'
    )


@pytest.mark.parametrize(
    "markdown",
    [
        "[" * 50_000 + "](" + "x" * 50_000,
        "[``x](/p)`` " * 12_500 + "](" + "y" * 50_000,
    ],
    ids=["brackets", "code-labels"],
)
def test_unclosed_destination_shared_by_many_openers_renders_quickly(markdown: str) -> None:
    # Openers that share a closing bracket must not rescan its unclosed destination each.
    started = time.perf_counter()
    rendered = markdown_to_deterministic_html(markdown)
    assert time.perf_counter() - started < 5
    assert "<a " not in rendered


def test_literal_angle_brackets_in_link_labels_render_quickly() -> None:
    # Each invalid autolink must fail locally, even with a distant closing angle bracket.
    links = "[<](/a) " * 40_000
    code = "x" * 12_000_000
    started = time.perf_counter()
    rendered = markdown_to_deterministic_html(f"{links}`{code}`>")
    assert time.perf_counter() - started < 5
    assert rendered.count('<a href="/a">&lt;</a>') == 40_000


def test_markdown_hard_break_in_code_span_is_a_space() -> None:
    assert _inline("a `x  \ny` b") == "a <code>x y</code> b"
    assert _inline("a `x\\\ny` b") == "a <code>x\\ y</code> b"
    assert _inline("a `x\\  \ny` b") == "a <code>x\\ y</code> b"
    assert _inline("a `x \\\ny` b") == "a <code>x \\ y</code> b"


def test_markdown_image_becomes_link_with_alt_text() -> None:
    assert _inline('![Alt *x*](https://img.org/a.png "T")') == (
        '<a href="https://img.org/a.png" title="T">Alt <em>x</em></a>'
    )
    assert _inline("![](https://img.org/b.png)") == '<a href="https://img.org/b.png">https://img.org/b.png</a>'
    assert _inline("![x](javascript:alert(1))") == "x"
    assert _inline("\\![x](/p)") == '!<a href="/p">x</a>'


def test_markdown_strikethrough_renders_s() -> None:
    assert _inline("~~weg~~ bleibt") == "<s>weg</s> bleibt"
    assert _inline("~~*a* [b](/c)~~") == '<s><em>a</em> <a href="/c">b</a></s>'


def test_markdown_strikethrough_needs_double_tildes_next_to_text() -> None:
    assert _inline("~nein~ ~~~nein~~~ ~~ nein~~ ~~nein ~~") == "~nein~ ~~~nein~~~ ~~ nein~~ ~~nein ~~"
    assert _inline("\\~~nein~~") == "~~nein~~"
    assert _inline("~~`a~~`~~") == "<s><code>a~~</code></s>"


@pytest.mark.parametrize(
    "markdown",
    [
        "*a " + " https://x.org/" * 50_000,
        "https://x.org/" + ")" * 200_000,
        "~~a " * 50_000,
        "~~ *a https://x.org/~~ " * 20_000,
        "a\\\n" * 50_000,
        "```\n" + "x\n" * 100_000,
    ],
)
def test_markdown_bare_urls_strikethrough_and_breaks_render_quickly(markdown: str) -> None:
    started = time.perf_counter()
    markdown_to_deterministic_html(markdown)
    assert time.perf_counter() - started < 5


def test_explicit_references_share_the_first_document_definition() -> None:
    assert _render(
        "# [Quelle][Q]",
        "> *[Details][q]*",
        '[q]: ./folge?a=1&b=2 "A & B"',
        "[q]: /unused",
        "- [Mehr][q]",
    ) == (
        '<h1><a href="./folge?a=1&amp;b=2" title="A &amp; B">Quelle</a></h1>\n'
        '<blockquote>\n<p><em><a href="./folge?a=1&amp;b=2" title="A &amp; B">Details</a></em></p>\n</blockquote>\n'
        '<ul>\n<li><a href="./folge?a=1&amp;b=2" title="A &amp; B">Mehr</a></li>\n</ul>\n'
    )


def test_reference_definitions_follow_block_boundaries() -> None:
    assert _render(
        "- ```",
        "[q]: /code",
        "[a][q]",
        "  ```",
        "  [q]: /list",
        "> [q]: /quote",
        "`[a][q]` [a][q]",
        "",
        "[q]: /doc",
        "~~~",
        "[q]: /still-code",
    ) == (
        "<ul>\n<li>\n<pre><code>[q]: /code\n[a][q]\n</code></pre>\n[q]: /list\n</li>\n</ul>\n"
        "<blockquote>\n<p>[q]: /quote</p>\n</blockquote>\n"
        '<p><code>[a][q]</code> <a href="/doc">a</a></p>\n<pre><code>[q]: /still-code\n</code></pre>\n'
    )


def test_missing_and_disallowed_reference_destinations() -> None:
    assert _render("[Quelle][q] [*Klick*][bad]", "[q]:", "", r"[bad]: javascript\:alert(1)", "[bad]: /ok") == (
        "<p>[Quelle][q] <em>Klick</em> [q]:</p>\n"
    )


def test_multiline_code_keeps_definition_in_paragraph() -> None:
    assert _render("vor `code", "[docs]: /hidden", "ende`", "[Other][docs]", "", "[yes]: /ok", "[Yes][yes]") == (
        '<p>vor <code>code [docs]: /hidden ende</code> [Other][docs]</p>\n<p><a href="/ok">Yes</a></p>\n'
    )


def test_reference_links_match_balanced_and_escaped_brackets() -> None:
    assert _render(r"[note [Guide][g]] [Guide [2026]][g] [Year][a\]b]", "", "[g]: /g", r"[a\]b]: /year") == (
        '<p>[note <a href="/g">Guide</a>] <a href="/g">Guide [2026]</a> <a href="/year">Year</a></p>\n'
    )
    assert _render(r"[Guide][a\]", r"[a\]: /guide") == "<p>[Guide][a] [a]: /guide</p>\n"


def test_reference_destinations_in_angle_brackets() -> None:
    assert _render("[Guide][g] [Bad][b]", "", '[g]: <https://example.org/a?x=1&y=2> "Guide"', "[b]: <data:bad>") == (
        '<p><a href="https://example.org/a?x=1&amp;y=2" title="Guide">Guide</a> Bad</p>\n'
    )


def test_definition_shaped_line_in_prose_or_link_title_stays_visible() -> None:
    assert _render("before", "[doc]: /path", "[Docs][doc]") == "<p>before [doc]: /path [Docs][doc]</p>\n"
    assert _render('[before](/a "title', "[doc]: /path", 'end")', "[Docs][doc]") == (
        '<p><a href="/a" title="title [doc]: /path end">before</a> [Docs][doc]</p>\n'
    )


def test_reference_label_delimiters_stay_in_their_inline_tokens() -> None:
    assert _render('[A](/a "tick `") [Docs][doc] `code`', "", "[doc]: /path") == (
        '<p><a href="/a" title="tick `">A</a> <a href="/path">Docs</a> <code>code</code></p>\n'
    )
    assert _render("[Read <https://example.org/a[b>][doc]", "[Use `x](oops)`][doc]", "", "[doc]: /path") == (
        '<p><a href="/path">Read &lt;https://example.org/a[b&gt;</a> '
        '<a href="/path">Use <code>x](oops)</code></a></p>\n'
    )


def test_reference_syntax_inside_complete_inline_link_title_is_literal() -> None:
    assert _render('[A](/a "x ][doc]")', "", "[doc]: /path") == '<p><a href="/a" title="x ][doc]">A</a></p>\n'


def test_code_span_across_inline_brackets_leaves_a_reference_link() -> None:
    # The code span binds before the brackets, so no inline link closes inside it.
    assert _render('[A `](/a "tick `][doc]")', "", "[doc]: /path") == (
        '<p><a href="/path">A <code>](/a &quot;tick </code></a>&quot;)</p>\n'
    )


@pytest.mark.parametrize("before", [False, True])
def test_multiline_code_in_reference_label_keeps_definition_literal(before: bool) -> None:
    lines = ["[Explain `some code", "[hidden]: /hidden", "continues`][ref]", "[Other][hidden]"]
    lines = ["[ref]: /ref", *lines] if before else [*lines, "", "[ref]: /ref"]
    assert _render(*lines) == (
        '<p><a href="/ref">Explain <code>some code [hidden]: /hidden continues</code></a> [Other][hidden]</p>\n'
    )


def test_document_definitions_and_nested_reference_labels_scale() -> None:
    n = 4000
    started = time.perf_counter()
    assert (
        _render(*(line for i in range(n) for line in ("[x](unclosed", "", f"[d{i}]: /path")))
        == "<p>[x](unclosed</p>\n" * n
    )
    assert _render("[Label [inner](][doc] " * n, "", "[doc]: /path").count('href="/path"') == n
    assert time.perf_counter() - started < 5


def test_only_escaped_backticks_belong_to_reference_ids() -> None:
    assert _render("[r`]: /inner", "", "[A][r`]") == "<p>[r`]: /inner</p>\n<p>[A][r`]</p>\n"
    assert _render(r"[r\`]: /inner", "[outer]: /outer", r"[Guide [intro][r\`]][outer] `code`") == (
        '<p><a href="/outer">Guide [intro][r`]</a> <code>code</code></p>\n'
    )


def test_code_in_unresolved_reference_and_nested_label_preserves_definition_line() -> None:
    assert _render("[A][missing`]", "[hidden]: /hidden", "end`", "[Other][hidden]") == (
        "<p>[A][missing<code>] [hidden]: /hidden end</code> [Other][hidden]</p>\n"
    )
    assert _render("[outer]: /outer", "[Outer [A][r`]", "[hidden]: /hidden", "end`]][outer]") == (
        '<p><a href="/outer">Outer [A][r<code>] [hidden]: /hidden end</code>]</a></p>\n'
    )


@pytest.mark.parametrize("before", [False, True])
def test_definition_cannot_interrupt_code_after_a_reference(before: bool) -> None:
    paragraph = "[A][r](/url`\n[hidden]: /hidden\nend`)\n[Other][hidden]"
    blocks = ["[r]: /r", paragraph] if before else [paragraph, "[r]: /r"]
    assert markdown_to_deterministic_html("\n\n".join(blocks)) == (
        '<p><a href="/r">A</a>(/url<code> [hidden]: /hidden end</code>) [Other][hidden]</p>\n'
    )


@pytest.mark.parametrize(
    ("malformed", "visible"),
    [
        ("<./incomplete", "&lt;./incomplete"),
        ("<>", "&lt;&gt;"),
        ("<./a<b>", "&lt;./a&lt;b&gt;"),
        ("<./guide\\>", "&lt;./guide&gt;"),
    ],
)
def test_malformed_bracketed_definition_stays_text_and_reserves_no_id(malformed: str, visible: str) -> None:
    rendered = _render("[Source][docs]", "", f"[docs]: {malformed}", "", "[docs]: ./guide")
    assert rendered == f'<p><a href="./guide">Source</a></p>\n<p>[docs]: {visible}</p>\n'


def test_bracketed_definition_destination_drops_its_brackets() -> None:
    assert _render("[Source][docs]", "", '[docs]: <./guide> "Guide"') == (
        '<p><a href="./guide" title="Guide">Source</a></p>\n'
    )
    assert _render("[Source][docs]", "", "[docs]: <./a\\>b>") == '<p><a href="./a&gt;b">Source</a></p>\n'


@pytest.mark.parametrize(("destination", "href"), [("./guide\\>", "./guide&gt;"), ("./x>", "./x&gt;")])
def test_bare_definition_destination_keeps_angle_brackets(destination: str, href: str) -> None:
    assert _render("[Source][docs]", "", f"[docs]: {destination}") == f'<p><a href="{href}">Source</a></p>\n'


def test_emphasis_closes_inside_a_reference_link_nested_in_a_label() -> None:
    expected = '<p><a href="/outer">Read <em>the [note</em>][note] first</a></p>\n'
    assert _render("[Read *the [note*][note] first][outer]", "", "[outer]: /outer") == expected
    assert _render("[Read *the [note*][note] first][outer]", "", "[outer]: /outer", "[note]: /other") == expected
