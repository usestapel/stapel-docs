"""`render_pdf`: host template + untrusted data -> PDF bytes."""
import hashlib
import io
import os
import re
import subprocess
import sys
import time
from collections import namedtuple
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pypdf
import pytest

from stapel_docs.exporters import ExporterUnavailable
from stapel_docs.render import (
    LayoutError,
    PdfOptions,
    TemplateError,
    render_pdf,
    _TemplateSanitizer,
)

BALLOT = """\
<p align="center">{{ org }}</p>

# БЮЛЛЕТЕНЬ

{% if prefilled %}
*Copied from the electronic decision of {{ prefilled.at }}.*
{% endif %}

| Field | Value |
|---|---|
| Voter | {{ voter.name }} |
| Weight | {{ voter.weight }} |

<table>
<thead><tr><th width="8%">№</th><th width="56%">Item</th><th width="12%">For</th><th width="12%">Against</th><th width="12%">Abstain</th></tr></thead>
<tbody>
{% for item in items %}
<tr>
<td>{{ item.number }}</td>
<td><b>{{ item.title }}</b><br>{{ item.draft }}</td>
<td align="center">{{ "☒" if item.choice == "for" else "☐" }}</td>
<td align="center">{{ "☒" if item.choice == "against" else "☐" }}</td>
<td align="center">{{ "☒" if item.choice == "abstain" else "☐" }}</td>
</tr>
{% endfor %}
</tbody>
</table>

<div class="keep">
Signature <span class="sig" data-mm="50"></span> Date <span class="sig" data-mm="30"></span>

Representative <span class="sig" data-mm="80"></span>
</div>
"""


def ballot_data(rows=3, **overrides):
    return {
        "org": "Товарищество «Пример»",
        "prefilled": None,
        "voter": {"name": "Иванов Иван Иванович", "weight": Decimal("1.50")},
        "items": [
            {
                "number": n,
                "title": f"Вопрос {n}",
                "draft": "Утвердить проект решения",
                "choice": "for" if n == 1 else None,
            }
            for n in range(1, rows + 1)
        ],
        **overrides,
    }


def pages(out: bytes) -> list[str]:
    return [page.extract_text() for page in pypdf.PdfReader(io.BytesIO(out)).pages]


def text(out: bytes) -> str:
    return "\n".join(pages(out))


def squeezed(value: str) -> str:
    """Without whitespace: where a line wraps is not the subject."""
    return re.sub(r"\s+", "", value)


def links(out: bytes) -> list:
    return [
        annotation.get_object()
        for page in pypdf.PdfReader(io.BytesIO(out)).pages
        for annotation in (page.get("/Annots") or [])
    ]


def positions(out: bytes, page: int = 0) -> list[tuple[str, float, float]]:
    found = []

    def visit(chunk, cm, tm, font, size):
        if chunk.strip():
            found.append((chunk.strip(), tm[4], tm[5]))

    pypdf.PdfReader(io.BytesIO(out)).pages[page].extract_text(visitor_text=visit)
    return found


# --------------------------------------------------------------------------
# Content
# --------------------------------------------------------------------------


def test_cyrillic_and_checkboxes():
    body = text(render_pdf(BALLOT, ballot_data()))
    for expected in (
        "Товарищество «Пример»", "БЮЛЛЕТЕНЬ", "Иванов Иван Иванович", "1.50",
        "Вопрос 2", "Утвердить проект решения",
    ):
        assert expected in body
    assert body.count("☒") == 1
    assert body.count("☐") == 8


def test_optional_block():
    assert "Copied" not in text(render_pdf(BALLOT, ballot_data()))
    filled = ballot_data(prefilled={"at": "10.02.2027"})
    assert "Copied from the electronic decision of 10.02.2027." in text(render_pdf(BALLOT, filled))


def test_if_else_not_and_nested_loops():
    template = (
        "{% for unit in units %}{% if unit.people %}{{ unit.name }}:"
        "{% for person in unit.people %} {{ person }}/{{ unit.name }}{% endfor %};"
        "{% else %}{{ unit.name }} empty;{% endif %}{% endfor %}"
        "{% if not units %}none{% endif %}"
    )
    data = {"units": [{"name": "A", "people": ("x", "y")}, {"name": "B", "people": []}]}
    assert "A: x/A y/A;B empty;" in text(render_pdf(template, data))
    assert "none" in text(render_pdf(template, {"units": []}))


def test_conditions():
    template = (
        "{{ 'T' if v else 'F' }}{{ 'T' if not v else 'F' }}"
        """{{ "T" if v == "x" else "F" }}{{ "T" if v != "x" else "F" }}"""
        "{% if v == 'x' %}T{% else %}F{% endif %}{% if v != 'x' %}T{% endif %}."
    )
    for value, expected in (("x", "TFTFT."), ("y", "TFFTFT."), ("", "FTFTFT."), (None, "FTFTFT.")):
        assert text(render_pdf(template, {"v": value})).split()[0] == expected


def test_comments_are_dropped():
    out = render_pdf("| A |\n|---|\n{# one\n{{ two }} #}\n| b{# c #} |\n", {})
    assert text(out).split() == ["A", "b", "1"]


def test_signature_line_in_a_cell_and_markdown_in_a_keep_block():
    out = render_pdf(
        '<table><tr><td>Sign <span class="sig" data-mm="40"></span></td></tr></table>\n\n'
        '<div class="keep">\n**Bold** label\n\n- item\n</div>\n', {},
    )
    body = text(out)
    assert "Sign ____" in body and "Bold label" in body and "**" not in body


def test_markdown_table_with_a_loop_stays_one_table():
    template = "| A | B |\n|---|---|\n{% for r in rows %}\n| {{ r.a }} | {{ r.b }} |\n{% endfor %}\n"
    body = text(render_pdf(template, {"rows": [{"a": "a|1", "b": ""}, {"a": "a2", "b": "b2"}]}))
    assert "a|1" in body and "b2" in body
    assert "---" not in body and "| " not in body


def test_newlines_in_a_value_break_lines():
    for template in ("{{ v }}", "- {{ v }}", "# {{ v }}", "<table><tr><td>{{ v }}</td></tr></table>"):
        out = render_pdf(template, {"v": "first\r\nsecond"})
        found = {chunk: y for chunk, _, y in positions(out)}
        assert found["first"] > found["second"], template


def test_code_keeps_the_value_verbatim():
    body = text(render_pdf("`{{ v }}`\n\n```\n{{ v }}\n```\n", {"v": "**a** <b>"}))
    assert body.count("**a** <b>") == 2


# --------------------------------------------------------------------------
# Hostile data
# --------------------------------------------------------------------------

HOSTILE = [
    '<script>alert(1)</script>',
    '<img src="http://169.254.169.254/latest/">',
    '<a href="javascript:alert(1)">x</a>',
    '<a href="https://evil.example">x</a>',
    "[x](https://evil.example)",
    "![x](http://169.254.169.254/latest/)",
    "<https://evil.example>",
    "https://evil.example",
    "**bold** _it_ `code` # h",
    "| a | b |",
    "</td></tr></table><h1>x",
    '" align="right',
    "&lt;b&gt; &amp; &#60;",
    "{{ secret }} {% for x in y %} {% endfor %} {# c #}",
    '<span class="sig" data-mm="50"></span>',
    '</div>',
    '<div class="keep">',
    "{nb} {page} {pages}",
    "\ue0000\ue001 \ue002",
    "\\1 \\g<0>",
]


@pytest.mark.parametrize("value", HOSTILE)
def test_data_is_printed_never_interpreted(value):
    template = (
        "{{ v }}\n\n# {{ v }}\n\n- {{ v }}\n\n| {{ v }} |\n|---|\n| {{ v }} |\n\n"
        "<div class=\"keep\">\n{{ v }}\n</div>\n"
    )
    out = render_pdf(
        template,
        {"v": value, "secret": "LEAKED"},
        options=PdfOptions(header="H {{ v }}", footer="F {{ v }}"),
    )
    body = squeezed(text(out))
    if "\ue000" not in value:  # no glyph for those in the font
        assert body.count(squeezed(value)) == 8
    assert "LEAKED" not in body
    assert links(out) == []
    assert b"/Subtype /Image" not in out


def test_static_template_link_survives_with_a_value_as_its_text():
    out = render_pdf("[{{ v }}](https://example.com/a)", {"v": "](https://evil.example)"})
    assert {link["/A"]["/URI"] for link in links(out)} == {"https://example.com/a"}


@pytest.mark.parametrize(
    "template",
    [
        "x\n[a]({{ v }})",
        "x\n[a](https://example.com/{{ v }})",
        'x\n<p align="{{ v }}">a</p>',
        "x\n<!-- {{ v }} -->",
        "x\n<script>{{ v }}</script>",
    ],
)
def test_a_value_outside_printed_text_is_an_error(template):
    with pytest.raises(TemplateError) as caught:
        render_pdf(template, {"v": "https://evil.example"})
    assert caught.value.line == 2


def test_control_characters_and_surrogates_do_not_break_rendering():
    body = text(render_pdf("{{ v }}", {"v": "a\x00b\ud800c\x1b\u2028d"}))
    assert body.startswith("a") and "d" in body


def test_very_long_values():
    word = "Ж" * 10_000
    out = render_pdf("{{ v }}", {"v": word})
    assert len(pages(out)) > 1
    assert text(out).count("Ж") == 10_000
    cell = "<table><tr><td width=\"40%\">{{ v }}</td><td width=\"60%\">b</td></tr></table>"
    assert text(render_pdf(cell, {"v": "Ж" * 300})).count("Ж") == 300


def test_a_row_taller_than_a_page_is_a_typed_error():
    """fpdf2 does not split a row; a clipped record would be worse."""
    with pytest.raises(LayoutError):
        render_pdf("<table><tr><td>{{ v }}</td></tr></table>", {"v": "слово " * 1600})


@contextmanager
def seconds(limit: float):
    start = time.monotonic()
    yield
    assert time.monotonic() - start < limit


@pytest.mark.parametrize(
    "value",
    [
        Decimal("1E+100"), Decimal("1E-101"), Decimal("-1E+100"), Decimal("0E+1000"),
        Decimal("1." + "0" * 101), Decimal("1E+1000000"), Decimal("1E-1000000"),
        10**100, -(10**100), 10**5000,
    ],
    ids=lambda value: f"{type(value).__name__}-{str(value)[:12] if isinstance(value, Decimal) else value.bit_length()}",
)
def test_a_number_that_prints_too_long_is_refused(value):
    with seconds(1), pytest.raises(TemplateError, match="more than 100 digits") as caught:
        render_pdf("a\n{{ v }}", {"v": value})
    assert caught.value.line == 2


def test_numbers_print_in_plain_digits():
    values = [Decimal("1E+99"), Decimal("1E-100"), 10**100 - 1, 1e300, 0.1, -5, Decimal("NaN")]
    body = squeezed(text(render_pdf("{% for v in vs %}\n{{ v }}\n\n{% endfor %}", {"vs": values})))
    for expected in ("1" + "0" * 99, "0." + "0" * 99 + "1", "9" * 100, "1e+300", "0.1", "-5", "NaN"):
        assert expected in body


def test_a_number_subclass_cannot_choose_its_text():
    class Loud(int):
        def __str__(self):
            raise AssertionError("must not be called")
        __repr__ = __format__ = __abs__ = __str__

    assert "7" in text(render_pdf("{{ v }}", {"v": Loud(7)}))


def test_spaces_in_a_cell_cost_linear_time():
    options = PdfOptions(max_value_length=200_000)
    value = "a" + " " * 199_998 + "b"
    # Only the trimming is timed: the whole render is several times slower
    # under coverage on a CI runner, and it is not what this test is about.
    sanitizer = _TemplateSanitizer([], font_size=11, width_mm=190)
    sanitizer._runs = [(value, frozenset())]
    with seconds(1):
        assert sanitizer._cell_html() == value
    with pytest.raises(LayoutError):
        render_pdf("<table><tr><td>{{ v }}</td></tr></table>", {"v": value}, options=options)
    out = render_pdf("<table><tr><td>{{ v }}</td></tr></table>", {"v": " a  \n   b "})
    assert text(out).split("\n")[:2] == ["a", "b"]


@pytest.mark.parametrize("char", ["\u0301", "\u200d", "\u2060", "\ufffc", "\u200d\u00ad"])
def test_runs_of_zero_width_characters_are_refused(char):
    with seconds(1), pytest.raises(TemplateError, match="zero-width"):
        render_pdf("{{ v }}", {"v": "a" + (char * 10_000)[:9_999]})
    assert render_pdf("{{ v }}", {"v": "e\u0301" * 100 + "a" + "\u0301" * 8})


@pytest.mark.parametrize("template", ["{{ v }}", "# {{ v }}", "<table><tr><td>{{ v }}</td></tr></table>"])
@pytest.mark.parametrize("value", ["\n", "a\n", "a ", " ", "a", "a\u0301" , "a\u200b", "&", "日"])
def test_a_value_of_the_default_maximum_costs_bounded_time(template, value):
    with seconds(30):
        try:
            render_pdf(template, {"v": (value * 10_000)[:10_000]})
        except LayoutError:
            pass


def test_the_maximum_length_of_a_value():
    options = PdfOptions(max_value_length=5, header="{{ v }}")
    assert "12345" in text(render_pdf("a", {"v": "12345"}, options=options))
    with pytest.raises(TemplateError, match="^header line 1: 'v' has 6 characters") as caught:
        render_pdf("a", {"v": "123456"}, options=options)
    assert "123456" not in str(caught.value)
    with pytest.raises(TemplateError, match="max_value_length is 10000"):
        render_pdf("{{ v }}", {"v": "x" * 10_001})


def test_no_attribute_access_calls_or_foreign_types():
    class Thing:
        secret = "LEAKED"

        def __str__(self):
            raise AssertionError("must not be called")

        def __bool__(self):
            raise AssertionError("must not be called")

    Row = namedtuple("Row", "name")
    for template, data in [
        ("{{ v.secret }}", {"v": Thing()}),
        ("{{ v.__class__ }}", {"v": "text"}),
        ("{{ v.name }}", {"v": Row("x")}),
        ("{{ v }}", {"v": Thing()}),
        ("{% if v %}x{% endif %}", {"v": Thing()}),
        ("{{ v }}", {"v": None}),
        ("{{ v }}", {"v": True}),
        ("{{ v }}", {"v": datetime(2027, 1, 1)}),
        ("{{ v }}", {"v": ["a"]}),
        ("{% for x in v %}x{% endfor %}", {"v": "text"}),
        ("{% for x in v %}x{% endfor %}", {"v": {"a": 1}}),
    ]:
        with pytest.raises(TemplateError):
            render_pdf(template, data)


# --------------------------------------------------------------------------
# Template errors
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "template, line, message",
    [
        ("a\n\n{{ missing }}", 3, "unknown name 'missing'"),
        ("{{ voter.name }}\n{{ voter.missing }}", 2, "unknown name 'voter.missing'"),
        ("{% if missing %}{% endif %}", 1, "unknown name 'missing'"),
        ("{% for v in rows %}\n{{ v.b }}{% endfor %}", 2, "unknown name 'v.b'"),
        ("{% for v in rows %}{% endfor %}\n{{ v.a }}", 2, "unknown name 'v'"),
        ("a\n{{ voter.name", 2, "not closed"),
        ("{{ voter\n.name }}", 1, "not closed"),
        ("a\n{{ 1 + 1 }}", 2, "not a plain name"),
        ("{{ voter.name|upper }}", 1, "not a plain name"),
        ("{{ voter.name() }}", 1, "not a plain name"),
        ("{{ }}", 1, "not a plain name"),
        ("a\n{% include x %}", 2, "unknown tag"),
        ("{% if voter.name > 'x' %}{% endif %}", 1, "unknown tag"),
        ("{% %}", 1, "unknown tag"),
        ("a\n{% if voter %}b", 2, "never closed"),
        ("a\n{% endfor %}", 2, "does not close"),
        ("{% if voter %}\n{% endfor %}", 2, "does not close"),
        ("{% else %}", 1, "without an open"),
        ("{% if voter %}{% else %}\n{% else %}{% endif %}", 2, "without an open"),
        ("a\n{# b", 2, "not closed"),
        ("a\n{{ 'x' if voter.name }}", 2, "not a plain name"),
        ("{{ voter.name if voter else 'x' }}", 1, "not a plain name"),
        ("a\n{% if voter == 'x' %}{% endif %}", 2, "compared with text"),
        ("{% elif voter %}", 1, "unknown tag"),
        ("a\n{ voter }}", 2, "'}}' closes nothing"),
        ("{% if voter %}\n%} a{% endif %}", 2, "'%}' closes nothing"),
        ("{{ voter.name }}\n\na #}", 3, "'#}' closes nothing"),
        ("a\n" + "{% if voter %}" * 51 + "{% endif %}" * 51, 2, "nested more than 50"),
        ("{% if voter %}" * 600 + "{% endif %}" * 600, 1, "nested more than 50"),
        ("&#xE000;5&#xE001;", None, "reserved"),
        ("{{ voter.name }} &#xE000;0&#xE001;", None, "reserved"),
        ("&#xE000;" + "9" * 5000 + "&#xE001;", None, "reserved"),
        ("<tr><td>a</td></tr>", None, "<tr> outside a <table>"),
        ("<table><table></table></table>", None, "<table> inside a <table>"),
        ("<table><tr><td>a</td><tr><td>b</td></tr></table>", None, "<tr> is not closed"),
        ('<table><tr><td width="9%">a</td></tr><tr><td>a</td><td>b</td></tr></table>', None, "cannot be drawn"),
        ('<table><tr><th rowspan="2">a</th></tr><tr><td>b</td></tr></table>', None, "cannot be drawn"),
        ('<table><tr><td colspan="0">a</td></tr></table>', None, 'colspan="0"'),
        ('<table><tr><td colspan="99999999">a</td></tr></table>', None, 'colspan="99999999"'),
        ('<p align="middle">a</p>', None, 'align="middle"'),
        ('<ol start="x"><li>a</li></ol>', None, 'start="x"'),
        ('<ul type="square"><li>a</li></ul>', None, 'type="square"'),
        ('<span class="sig" data-mm="0"></span>', None, "1..190"),
        ('<span class="sig" data-mm="191"></span>', None, "1..190"),
        ('<span class="sig"></span>', None, "1..190"),
        ('<div class="keep">a</div>', None, "alone on a line"),
        ('<div class="keep">\n<div class="keep">\na\n</div>\n</div>', None, "alone on a line"),
        ("a\n\ue000", 2, "reserved"),
        ('<div>\n<div class="keep">\nb\n</div>\n</div>', None, "top level"),
        ("<td>a</td>", None, "outside a table row"),
        ("<table><tr><td>a<td>b</tr></table>", None, "inside an open"),
        ("<table><tr><td>a</tr></table>", None, "not closed"),
        ("<table>a<tr><td>b</td></tr></table>", None, "outside its cells"),
        ('<table><tr><td width="9">b</td></tr></table>', None, "percentage"),
    ],
)
def test_template_errors_name_the_line(template, line, message):
    with pytest.raises(TemplateError, match=re.escape(message)) as caught:
        render_pdf(template, {"voter": {"name": "x"}, "rows": [{"a": "1"}]})
    assert caught.value.line == line
    assert not isinstance(caught.value, LayoutError)


def test_the_nesting_limit_itself_is_allowed():
    assert "deep" in text(render_pdf("{% if v %}" * 50 + "deep" + "{% endif %}" * 50, {"v": 1}))


@pytest.mark.parametrize("depth", [300, 1500, 5000])
def test_deeply_nested_markdown_is_a_typed_error(depth):
    """Which one depends on how much stack the caller has left."""
    with seconds(20), pytest.raises(TemplateError):
        render_pdf("{% for r in rows %}- {% endfor %}x", {"rows": ["r"] * depth})


def test_too_many_columns_is_a_layout_error():
    with pytest.raises(LayoutError):
        render_pdf("<table><tr>" + "<td>x</td>" * 300 + "</tr></table>", {})


def test_our_own_bug_is_not_relabelled(monkeypatch):
    def broken(self, pdf, html):
        raise ValueError("a bug")

    monkeypatch.setattr("stapel_docs.exporters.PdfExporter._write_html", broken)
    with pytest.raises(ValueError, match="^a bug$") as caught:
        render_pdf("a", {})
    assert not isinstance(caught.value, TemplateError)


def test_header_and_footer_errors_say_which():
    for field in ("header", "footer"):
        with pytest.raises(TemplateError, match=f"^{field} line 1: unknown name 'x'"):
            render_pdf("a", {}, options=PdfOptions(**{field: "{{ x }}"}))


def test_options_are_validated():
    for bad in (
        {"orientation": "sideways"},
        {"creation_date": datetime(2027, 1, 1)},
        {"base_font_size": 0},
        {"max_value_length": 0},
    ):
        with pytest.raises(ValueError):
            PdfOptions(**bad)


# --------------------------------------------------------------------------
# Layout
# --------------------------------------------------------------------------


def test_header_row_repeats_on_every_page_of_a_table():
    out = render_pdf(BALLOT, ballot_data(rows=60))
    found = pages(out)
    assert len(found) >= 3
    for page in found:
        assert "Against" in page
    for n in range(1, 61):
        assert len(re.findall(rf"Вопрос {n}\b", "\n".join(found))) == 1


def test_markdown_table_repeats_its_header_too():
    template = "| Name | N |\n|---|---|\n{% for r in rows %}\n| {{ r }} | x |\n{% endfor %}\n"
    found = pages(render_pdf(template, {"rows": [f"row {n}" for n in range(120)]}))
    assert len(found) > 1
    assert all("Name" in page for page in found)


def test_a_table_without_th_repeats_nothing():
    template = "<table>{% for r in rows %}<tr><td>{{ r }}</td></tr>{% endfor %}</table>"
    body = text(render_pdf(template, {"rows": ["first", *["row"] * 120]}))
    assert body.count("first") == 1


def test_column_widths_follow_the_template():
    found = {chunk: x for chunk, x, _ in positions(render_pdf(
        '<table><tr><td width="12.5%">a</td><td width="67.5%">b</td><td width="20%">c</td></tr></table>', {}
    ))}
    usable = 190 * 72 / 25.4
    assert found["b"] - found["a"] == pytest.approx(0.125 * usable, abs=0.5)
    assert found["c"] - found["b"] == pytest.approx(0.675 * usable, abs=0.5)


def test_columns_without_a_width_share_the_rest():
    template = (
        '<table><tr><th width="40%">a</th>{% for c in cols %}<th>{{ c }}</th>{% endfor %}</tr>'
        "<tr><td>x</td>{% for c in cols %}<td>-</td>{% endfor %}</tr></table>"
    )
    for cols in (["b", "c"], ["b", "c", "d", "e", "f"]):
        found = {chunk: x for chunk, x, _ in positions(render_pdf(template, {"cols": cols}))}
        step = 60 / len(cols) / 100 * 190 * 72 / 25.4
        # Headings are centred: neighbours are one column apart.
        assert found["c"] - found["b"] == pytest.approx(step, abs=1.5)
    with pytest.raises(TemplateError, match="leave nothing"):
        render_pdf('<table><tr><td width="100%">a</td><td>b</td></tr></table>', {})


@pytest.mark.parametrize("before", ["**bold** first", "# heading", "*it*", "> quote"])
def test_table_cells_do_not_inherit_the_face_of_earlier_text(before):
    def visit(chunk, cm, tm, font, size):
        if chunk.strip() in ("head", "cell"):
            faces[chunk.strip()] = font["/BaseFont"]

    faces = {}
    out = render_pdf(f"{before}\n\n<table><tr><th>head</th></tr><tr><td>cell</td></tr></table>", {})
    pypdf.PdfReader(io.BytesIO(out)).pages[0].extract_text(visitor_text=visit)
    assert "Bold" in faces["head"]
    assert "Book" in faces["cell"]


def test_page_x_of_y_in_the_hosts_words():
    options = PdfOptions(header="Form {{ org }}", footer="Стр. {page} из {pages}")
    found = pages(render_pdf(BALLOT, ballot_data(rows=60), options=options))
    for number, page in enumerate(found, 1):
        assert f"Стр. {number} из {len(found)}" in page
        assert "Form Товарищество «Пример»" in page


def test_default_footer_is_the_page_number_and_can_be_off():
    template = "{% for r in rows %}\nline\n\n{% endfor %}"
    data = {"rows": ["x"] * 100}
    found = pages(render_pdf(template, data))
    assert [page.split()[-1] for page in found] == [str(n) for n in range(1, len(found) + 1)]
    assert set(text(render_pdf(template, data, options=PdfOptions(footer=""))).split()) == {"line"}


def test_long_running_text_wraps_and_does_not_meet_the_body():
    long = "слово " * 60
    options = PdfOptions(header=long, footer=long)
    out = render_pdf("{% for r in rows %}\nBODY\n\n{% endfor %}", {"rows": ["x"] * 100}, options=options)
    assert text(out).count("BODY") == 100
    for page in range(len(pages(out))):
        found = positions(out, page)
        body = [y for chunk, _, y in found if "BODY" in chunk]
        running = [y for chunk, _, y in found if "слово" in chunk]
        assert running and not [y for y in running if min(body) - 5 < y < max(body) + 5]
        assert min(running) > 0
    with pytest.raises(LayoutError):
        render_pdf("a", {}, options=PdfOptions(header="слово " * 2000))


def test_signature_line_has_the_asked_length():
    for size in (8, 11):
        out = render_pdf('<span class="sig" data-mm="60"></span>|', {}, options=PdfOptions(base_font_size=size))
        run = re.search("_+", text(out)).group()
        assert 60 <= len(run) * size / 2 * 25.4 / 72 < 62


def test_keep_moves_the_whole_block_to_the_next_page():
    template = (
        "{% for r in rows %}\nfiller\n\n{% endfor %}\n"
        '<div class="keep">\nSignature <span class="sig" data-mm="50"></span>\n\n'
        'Representative <span class="sig" data-mm="50"></span>\n\nLAST\n</div>\n'
    )
    moved = 0
    for rows in range(20, 60):
        found = pages(render_pdf(template, {"rows": ["x"] * rows}))
        holding = [n for n, page in enumerate(found) if "Signature" in page or "LAST" in page]
        assert len(holding) == 1, rows
        moved += "filler" not in found[holding[0]]
    assert moved > 1  # the sweep did cross a page end


def test_keep_taller_than_a_page_flows_on():
    template = "a\n<div class=\"keep\">\n{% for r in rows %}\nfiller\n\n{% endfor %}\n</div>\nz"
    assert text(render_pdf(template, {"rows": ["x"] * 150})).count("filler") == 150


def test_landscape():
    page = pypdf.PdfReader(
        io.BytesIO(render_pdf('<span class="sig" data-mm="277"></span>', {}, options=PdfOptions(orientation="landscape")))
    ).pages[0]
    assert page.mediabox.width > page.mediabox.height


def test_base_font_size_scales_the_body():
    template = "# h\n\n{{ v }}\n"
    data = {"v": "слово " * 1600}
    small = render_pdf(template, data, options=PdfOptions(base_font_size=8))
    assert len(pages(small)) < len(pages(render_pdf(template, data)))


def test_empty_template():
    assert len(pages(render_pdf("", {}))) == 1


# --------------------------------------------------------------------------
# Reproducibility
# --------------------------------------------------------------------------

_HASH_IN_A_NEW_PROCESS = """
import datetime, hashlib, sys
import fpdf.fpdf
# A different "now" and a different hash seed in every process.
class Any(type):
    def __instancecheck__(cls, value):
        return isinstance(value, datetime.datetime)
class Clock(datetime.datetime, metaclass=Any):
    @classmethod
    def now(cls, tz=None):
        return super().now(tz) + datetime.timedelta(days=int(sys.argv[1]))
fpdf.fpdf.datetime = Clock
from stapel_docs.tests.test_render import BALLOT, ballot_data
from stapel_docs.render import PdfOptions, render_pdf
out = render_pdf(BALLOT, ballot_data(rows=60), options=PdfOptions(title="Ballot", footer="{page}/{pages}"))
print(hashlib.sha256(out).hexdigest())
"""


def test_same_input_gives_the_same_bytes_across_processes_and_time():
    hashes = {
        subprocess.run(
            [sys.executable, "-c", _HASH_IN_A_NEW_PROCESS, day],
            capture_output=True, text=True, check=True,
            cwd=os.path.dirname(sys.executable),
            env={**os.environ, "PYTHONHASHSEED": day, "TZ": zone},
        ).stdout.strip()
        for day, zone in (("1", "UTC"), ("400", "Asia/Tokyo"))
    }
    options = PdfOptions(title="Ballot", footer="{page}/{pages}")
    here = render_pdf(BALLOT, ballot_data(rows=60), options=options)
    assert hashes == {hashlib.sha256(here).hexdigest()}


def test_creation_date_is_the_hosts_or_a_fixed_one():
    def stamped(**kwargs):
        out = render_pdf("a", {}, options=PdfOptions(title="Имя", **kwargs))
        metadata = pypdf.PdfReader(io.BytesIO(out)).metadata
        assert metadata.title == "Имя"
        return metadata.creation_date

    assert stamped().year == 1970
    when = datetime(2027, 2, 10, 12, 30, tzinfo=timezone(timedelta(hours=3)))
    assert stamped(creation_date=when) == when


# --------------------------------------------------------------------------
# Packaging
# --------------------------------------------------------------------------


@pytest.mark.parametrize("module", ["fpdf", "markdown"])
def test_missing_extra_is_the_exporters_error(module, monkeypatch):
    monkeypatch.setitem(sys.modules, module, None)
    with pytest.raises(ExporterUnavailable):
        render_pdf("a", {})


def test_renders_without_django():
    code = (
        "import sys\n"
        "from stapel_docs.render import render_pdf\n"
        "assert 'fpdf' not in sys.modules and 'markdown' not in sys.modules\n"
        "assert render_pdf('{{ a }}', {'a': 'b'}).startswith(b'%PDF')\n"
        "assert not [m for m in sys.modules if m.split('.')[0] == 'django']\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env,
        cwd=os.path.dirname(sys.executable),
    )
    assert result.returncode == 0, result.stderr
