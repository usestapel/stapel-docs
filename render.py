"""Render a host-supplied template with data to PDF bytes.

A plain function: no models, no settings, no request, no
``INSTALLED_APPS`` entry. Needs the ``[pdf]`` extra, imported on call.

The template is host code: Markdown plus the HTML subset the PDF exporter
renders, plus a fixed subset of Jinja syntax (nothing else is accepted):

    {{ name }}  {{ row.name }}                      a value
    {{ "x" if CONDITION else "y" }}                 one of two literals
    {% for row in rows %} ... {% endfor %}          repeat over a list
    {% if CONDITION %} ... {% else %} ... {% endif %}
    {# comment #}

    CONDITION:  name  |  not name  |  name == "x"  |  name != "x"

and two constructs for forms:

    <span class="sig" data-mm="60"></span>          a line to sign on, 60 mm
    <div class="keep">                              do not split across pages;
    ...                                             both tags alone on their
    </div>                                          lines, Markdown inside

The data is untrusted text. Values never pass through the Markdown parser:
an opaque token does, and the escaped value replaces it while the
sanitizer writes its output. So a value cannot become markup, a link, a
fetch, or another placeholder.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping

from .exporters import (
    _DROP_CONTENT_TAGS,
    _FONT_DIR,
    _FONT_FAMILY,
    ExporterUnavailable,
    PdfExporter,
    _escape,
    _fpdf_class,
    _HtmlSanitizer,
    _markdown_module,
)

# Stamped when the host passes no date: "now" would make two renderings of
# the same template and data differ.
_FIXED_DATE = datetime(1970, 1, 1, tzinfo=timezone.utc)

_PAGE_SIZE = {"portrait": (210, 297), "landscape": (297, 210)}
_MARGIN = 10
_BOTTOM_MARGIN = 18
_RUNNING_SIZE = 8
_RUNNING_LINE_H = 4
# Advance width of "_" in every bundled DejaVu Sans face, in em.
_UNDERSCORE_EM = 0.5


class TemplateError(ValueError):
    """The template is malformed or does not match the data.

    ``line`` is the 1-based template line, or ``None`` when the fault is
    only visible in the parsed markup. ``source`` says which text it is in:
    ``template``, ``header`` or ``footer``.
    """

    def __init__(self, message: str, *, line: int | None = None, source: str = "template"):
        self.line = line
        self.source = source
        where = source if line is None else f"{source} line {line}"
        super().__init__(f"{where}: {message}")


class LayoutError(TemplateError):
    """The content cannot be laid out, e.g. a table row taller than a page.

    A long enough value can cause this, unlike a plain :class:`TemplateError`.
    """


@dataclass(frozen=True)
class PdfOptions:
    """Document-level options of :func:`render_pdf`.

    ``header`` / ``footer`` are plain text (no markup). They take the
    template's value and ``if`` tags plus ``{page}`` and ``{pages}``.
    """

    title: str = ""
    orientation: str = "portrait"
    header: str = ""
    footer: str = "{page}"
    creation_date: datetime | None = None
    base_font_size: float = 11

    def __post_init__(self):
        if self.orientation not in _PAGE_SIZE:
            raise ValueError(f"orientation must be one of {sorted(_PAGE_SIZE)}")
        if self.creation_date is not None and self.creation_date.utcoffset() is None:
            raise ValueError("creation_date must be timezone-aware")
        if not 4 <= self.base_font_size <= 72:
            raise ValueError("base_font_size must be between 4 and 72")


# --------------------------------------------------------------------------
# Template -> tree
# --------------------------------------------------------------------------

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_PATH = rf"{_NAME}(?:\.{_NAME})*"
_STRING = r"\"[^\"\\\n]*\"|'[^'\\\n]*'"
_CONDITION = (
    rf"(?:(?P<negate>not)\s+(?P<negated>{_PATH})"
    rf"|(?P<path>{_PATH})(?:\s*(?P<op>==|!=)\s*(?P<literal>{_STRING}))?)"
)
_TAG = re.compile(
    r"\{\{(?P<value>[^\n]*?)\}\}|\{%(?P<block>[^\n]*?)%\}|\{#(?P<comment>.*?)#\}", re.DOTALL
)
_OPENER = re.compile(r"\{\{|\{%|\{#")
_VALUE = re.compile(rf"\s*({_PATH})\s*")
_FOR = re.compile(rf"for\s+({_NAME})\s+in\s+({_PATH})")
_IF = re.compile(rf"if\s+{_CONDITION}")
_CHOICE = re.compile(
    rf"\s*(?P<then>{_STRING})\s+if\s+{_CONDITION}\s+else\s+(?P<other>{_STRING})\s*"
)

# Private-use characters that frame a token in the Markdown source.
_OPEN, _CLOSE = "\ue000", "\ue001"
_KEEP_ON, _KEEP_OFF = "\ue002", "\ue003"
_RESERVED = re.compile("[\ue000-\ue003]")
_TOKEN = re.compile(f"{_OPEN}([0-9]+){_CLOSE}")
_KEEP_BLOCK = re.compile(
    r"^[ \t]*<div class=\"keep\">[ \t]*\n(.*?)^[ \t]*</div>[ \t]*$", re.DOTALL | re.MULTILINE
)


def _condition(match: re.Match) -> dict[str, Any]:
    """The `_Node` fields of a matched ``_CONDITION``."""
    literal = match["literal"]
    return {
        "path": match["negated"] or match["path"],
        "negate": bool(match["negate"]) or match["op"] == "!=",
        "literal": None if literal is None else literal[1:-1],
    }


@dataclass
class _Node:
    kind: str  # root | text | value | choice | for | if
    line: int = 0
    text: str = ""
    path: str = ""
    var: str = ""
    negate: bool = False
    literal: str | None = None  # compared with the value, when given
    choices: tuple[str, str] = ("", "")
    body: list["_Node"] = field(default_factory=list)
    orelse: list["_Node"] | None = None


def _standalone(source: str, start: int, end: int) -> tuple[int, int]:
    """Widen a block tag alone on its line to the whole line.

    Without this a ``{% for %}`` line leaves a blank line in the output,
    and a blank line ends a Markdown table.
    """
    left = source.rfind("\n", 0, start) + 1
    right = source.find("\n", end)
    right = len(source) if right < 0 else right + 1
    if source[left:start].strip() or source[end:right].strip():
        return start, end
    return left, right


def _parse(source: str, name: str) -> _Node:
    source = source.replace("\r\n", "\n")

    def line_at(pos: int) -> int:
        return source.count("\n", 0, pos) + 1

    def fail(message: str, pos: int):
        raise TemplateError(message, line=line_at(pos), source=name)

    reserved = _RESERVED.search(source)
    if reserved:
        fail("private-use characters U+E000..U+E003 are reserved", reserved.start())

    root = _Node("root")
    stack = [root]

    def add(node: _Node) -> None:
        top = stack[-1]
        (top.body if top.orelse is None else top.orelse).append(node)

    pos = 0
    while True:
        opener = _OPENER.search(source, pos)
        if opener is None:
            break
        at = opener.start()
        match = _TAG.match(source, at)
        if match is None:
            fail(f"'{opener.group()}' is not closed" + ("" if opener.group() == "{#" else " on its line"), at)
        start, end = match.span()
        line = line_at(at)
        if match["value"] is None:
            start, end = _standalone(source, start, end)
        if source[pos:start]:
            add(_Node("text", text=source[pos:start]))
        if match["comment"] is not None:
            pos = end
            continue
        if match["value"] is None:
            node = _parse_block(match["block"].strip(), line, stack, fail, at)
        elif path := _VALUE.fullmatch(match["value"]):
            node = _Node("value", line, path=path[1])
        elif choice := _CHOICE.fullmatch(match["value"]):
            choices = (choice["then"][1:-1], choice["other"][1:-1])
            node = _Node("choice", line, choices=choices, **_condition(choice))
        else:
            fail(f"'{match.group()}' is not a plain name or \"x\" if name else \"y\"", at)
        if node is None:  # a closing tag
            stack.pop()
        elif node.kind != "else":
            add(node)
            if node.kind in ("for", "if"):
                stack.append(node)
        else:
            stack[-1].orelse = []
        pos = end
    if source[pos:]:
        add(_Node("text", text=source[pos:]))
    if len(stack) > 1:
        top = stack[-1]
        raise TemplateError(f"'{top.kind}' is never closed", line=top.line, source=name)
    return root


def _parse_block(text: str, line: int, stack: list[_Node], fail, at: int) -> _Node | None:
    """One ``{% ... %}`` tag; ``None`` for a tag that closes the open block."""
    top = stack[-1]
    if match := _FOR.fullmatch(text):
        return _Node("for", line, var=match[1], path=match[2])
    if match := _IF.fullmatch(text):
        return _Node("if", line, **_condition(match))
    if text == "else":
        if top.kind != "if" or top.orelse is not None:
            fail("'else' without an open 'if'", at)
        return _Node("else", line)
    if text in ("endfor", "endif"):
        if top.kind != text[3:]:
            fail(f"'{text}' does not close the open block ('{top.kind}')", at)
        return None
    fail(f"unknown tag '{{% {text} %}}'", at)


# --------------------------------------------------------------------------
# Tree + data -> Markdown with tokens
# --------------------------------------------------------------------------

# Line separators become "\n"; other controls and lone surrogates cannot be
# drawn (a surrogate cannot even be encoded).
_NEWLINES = re.compile("\r\n|[\r\v\f\x1c-\x1e\x85\u2028\u2029]")
_UNDRAWABLE = re.compile("[\x00-\x08\x0e-\x1f\x7f-\x9f\ud800-\udfff]")


def _clean(text: str) -> str:
    return _UNDRAWABLE.sub("\ufffd", _NEWLINES.sub("\n", text))


@dataclass
class _Value:
    text: str
    line: int
    label: str


class _Filler:
    """Walk the tree with the data; collect values, emit tokens."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.values: list[_Value] = []

    def fill(self, nodes: list[_Node], scope: dict[str, Any] | Mapping[str, Any]) -> str:
        return "".join(self._node(node, scope) for node in nodes)

    def _fail(self, message: str, node: _Node):
        raise TemplateError(message, line=node.line, source=self.name)

    def _token(self, text: str, node: _Node, label: str) -> str:
        self.values.append(_Value(text, node.line, label))
        return f"{_OPEN}{len(self.values) - 1}{_CLOSE}"

    def _node(self, node: _Node, scope) -> str:
        if node.kind == "text":
            return node.text
        if node.kind == "value":
            text = self._text(self._resolve(node, scope), node)
            return self._token(text, node, node.path)
        if node.kind == "choice":
            text = node.choices[0 if self._holds(node, scope) else 1]
            return self._token(_clean(text), node, node.path)
        if node.kind == "if":
            branch = node.body if self._holds(node, scope) else node.orelse or []
            return self.fill(branch, scope)
        value = self._resolve(node, scope)
        if not isinstance(value, (list, tuple)):
            self._fail(f"'{node.path}' is not a list or tuple", node)
        return "".join(
            self.fill(node.body, {**scope, node.var: item}) for item in value
        )

    def _resolve(self, node: _Node, scope) -> Any:
        value: Any = scope
        seen: list[str] = []
        for part in node.path.split("."):
            if not isinstance(value, Mapping):
                self._fail(
                    f"'{node.path}' cannot be read: '{'.'.join(seen)}' is not a mapping", node
                )
            seen.append(part)
            if part not in value:
                self._fail(f"unknown name '{'.'.join(seen)}'", node)
            value = value[part]
        return value

    def _holds(self, node: _Node, scope) -> bool:
        value = self._resolve(node, scope)
        if node.literal is not None:
            # A number compared with text is always false in Jinja, i.e. a
            # silently wrong box on a form.
            if value is not None and not isinstance(value, str):
                self._fail(f"'{node.path}' is {type(value).__name__}, compared with text", node)
            holds = value is not None and str.__str__(value) == node.literal
        elif value is None or isinstance(
            value, (bool, int, float, Decimal, str, list, tuple, Mapping)
        ):
            holds = bool(value)
        else:
            self._fail(f"'{node.path}' has unsupported type {type(value).__name__}", node)
        return holds != node.negate

    def _text(self, value: Any, node: _Node) -> str:
        if isinstance(value, str):
            return _clean(str.__str__(value))
        if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
            try:
                return format(value, "f") if isinstance(value, Decimal) else str(value)
            except ValueError as exc:  # an int beyond the interpreter's digit limit
                self._fail(f"'{node.path}' cannot be printed: {exc}", node)
        self._fail(
            f"'{node.path}' is {type(value).__name__}; only text and numbers are "
            "printed, format it in the data or guard it with 'if'",
            node,
        )


# --------------------------------------------------------------------------
# Markdown HTML with tokens -> sanitized HTML with escaped values
# --------------------------------------------------------------------------

_CELL_TAGS = ("td", "th")
_ALIGNABLE_TAGS = frozenset({"p", "h1", "h2", "h3", "h4", "h5", "h6"})
_CELL_EMPHASIS = {"b": "b", "strong": "b", "i": "i", "em": "i"}
_CELL_BREAKS = frozenset({"p", "li", "ul", "ol", "blockquote", "pre", "hr"})
_WIDTH = re.compile(r"([0-9]{1,3}(?:\.[0-9]+)?)%")


_KEEP_RULE = (
    '<div class="keep"> and its </div> must each be alone on a line, '
    "at the top level and not nested"
)


class _TemplateSanitizer(_HtmlSanitizer):
    """The exporter's allowlist, plus what a host template may use.

    - Substitutes values while writing the output, so a value is escaped
      once and parsed by nothing afterwards.
    - Lets a template set ``align`` on paragraphs and headings and a
      percentage ``width`` on cells.
    - Left-aligns cells the template does not align.
    - Shares the width left over by the sized columns among the others.
    - Flattens cells: fpdf2 takes one run of text per cell. Breaks become
      newlines, and bold/italic survive when they cover the whole cell.
    - Draws ``<span class="sig">`` as a line.
    - Cuts the output at the markers of a ``keep`` block.
    """

    def __init__(self, values: list[_Value], *, font_size: float, width_mm: float) -> None:
        super().__init__()
        self._values = values
        self._font_size = font_size
        self._width_mm = width_mm
        self._placed: set[int] = set()
        self._segments: list[tuple[bool, str]] = []
        self._keep = False
        self._cell: str | None = None
        self._runs: list[tuple[str, frozenset[str]]] = []
        self._emphasis: list[str] = []
        # First row of the open table: (index in _out, columns, percent).
        self._first_row: list[tuple[int, int, float | None]] | None = None

    def segments(self) -> list[tuple[bool, str]]:
        """``(keep together, html)`` in order; call after ``close()``."""
        if self._cell is not None:
            raise TemplateError(f"<{self._cell}> is not closed")
        for index, value in enumerate(self._values):
            if index not in self._placed:
                raise TemplateError(
                    f"'{value.label}' is where nothing is printed (a comment, "
                    "an attribute, a link target, a dropped tag)",
                    line=value.line,
                )
        self._cut(False)
        return self._segments

    def _cut(self, keep: bool) -> None:
        html = "".join(self._out)
        self._out.clear()
        if html.strip():
            self._segments.append((self._keep, html))
        self._keep = keep

    # -- HTMLParser hooks ---------------------------------------------------
    def handle_starttag(self, tag, attrs):
        for _, text in attrs:
            for match in _TOKEN.finditer(text or ""):
                value = self._values[int(match[1])]
                raise TemplateError(
                    f"'{value.label}' is inside an attribute of <{tag}>; values are text only",
                    line=value.line,
                )
        if self._muted or tag in _DROP_CONTENT_TAGS:
            super().handle_starttag(tag, attrs)
        elif tag == "span" and dict(attrs).get("class") == "sig":
            self._signature(dict(attrs).get("data-mm") or "")
            if self._cell is None:
                self._stack.append((tag, False))
        elif tag == "div" and dict(attrs).get("class") == "keep":
            raise TemplateError(_KEEP_RULE)
        elif self._cell is not None:
            self._start_in_cell(tag, attrs)
        elif tag in _CELL_TAGS:
            if not self._stack or self._stack[-1][0] != "tr":
                raise TemplateError(f"<{tag}> outside a table row")
            super().handle_starttag(tag, attrs)
            self._cell, self._runs, self._emphasis = tag, [], []
            if self._first_row is not None:
                self._first_row.append((len(self._out) - 1, *self._extent(dict(attrs))))
        else:
            super().handle_starttag(tag, attrs)
            if tag == "table":
                self._first_row = []
            elif tag == "tr" and self._first_row:
                self._write_widths()

    def handle_startendtag(self, tag, attrs):
        if tag in _CELL_TAGS:
            self.handle_starttag(tag, attrs)
            self.handle_endtag(tag)
        elif self._cell is not None:
            self.handle_starttag(tag, attrs)
            if tag != "img" and tag != "br":
                self.handle_endtag(tag)
        else:
            super().handle_startendtag(tag, attrs)

    def handle_endtag(self, tag):
        if self._cell is None or self._muted or tag in _DROP_CONTENT_TAGS:
            if tag in ("tr", "table") and self._first_row and not self._muted:
                self._write_widths()
            super().handle_endtag(tag)
        elif tag == self._cell:
            self._out.append(self._cell_html())
            self._cell = None
            super().handle_endtag(tag)
        elif tag in ("table", "thead", "tbody", "tr", *_CELL_TAGS):
            raise TemplateError(f"<{self._cell}> is not closed before </{tag}>")
        elif tag in _CELL_EMPHASIS:
            if _CELL_EMPHASIS[tag] in self._emphasis:
                self._emphasis.remove(_CELL_EMPHASIS[tag])
        elif tag in _CELL_BREAKS:
            self._run("\n")

    def handle_data(self, data):
        if self._muted:
            return
        if data.strip() in (_KEEP_ON, _KEEP_OFF):
            if self._stack != [("p", True)] or self._out[-1:] != ["<p>"]:
                raise TemplateError(_KEEP_RULE)
            self._out.pop()
            self._stack[-1] = ("p", False)
            self._cut(data.strip() == _KEEP_ON)
            return
        if _RESERVED.search(_TOKEN.sub("", data)):
            raise TemplateError(_KEEP_RULE)
        open_tags = [tag for tag, _ in self._stack]
        if self._cell is None and "table" in open_tags and data.strip():
            raise TemplateError("text inside a table but outside its cells")
        position = 0
        for match in _TOKEN.finditer(data):
            self._literal(data[position : match.start()])
            self._value(int(match[1]), "pre" in open_tags)
            position = match.end()
        self._literal(data[position:])

    # -- output -------------------------------------------------------------
    def _signature(self, mm: str) -> None:
        if not re.fullmatch("[0-9]{1,3}", mm) or not 0 < int(mm) <= self._width_mm:
            raise TemplateError(f'data-mm="{mm}" must be 1..{self._width_mm:g}')
        # An underscore run: joined glyphs, no break opportunity inside, and
        # it flows with the label like a word.
        glyph_mm = _UNDERSCORE_EM * self._font_size * 25.4 / 72
        self._literal("_" * math.ceil(int(mm) / glyph_mm))

    def _literal(self, text: str) -> None:
        if self._cell is not None:
            self._run(re.sub(r"\s+", " ", text))
        else:
            self._out.append(_escape(text))

    def _value(self, index: int, preformatted: bool) -> None:
        self._placed.add(index)
        text = self._values[index].text
        if self._cell is not None:
            self._run(text)
        elif preformatted:
            self._out.append(_escape(text))
        else:
            self._out.append(_escape(text).replace("\n", "<br />"))

    @staticmethod
    def _attrs(tag, attrs) -> str:
        out = _HtmlSanitizer._attrs(tag, attrs)
        given = dict(attrs)
        if tag in _ALIGNABLE_TAGS and given.get("align"):
            out += f' align="{_escape(given["align"], quote=True)}"'
        if tag == "td" and not given.get("align"):
            out += ' align="left"'  # fpdf2 justifies cells by default
        if tag in _CELL_TAGS and given.get("width") is not None:
            match = _WIDTH.fullmatch(given["width"].strip())
            if match is None or not 0 < float(match[1]) <= 100:
                raise TemplateError(f"<{tag}> width must be a percentage, e.g. width=\"20%\"")
        return out

    # -- cells --------------------------------------------------------------
    @staticmethod
    def _extent(attrs: dict[str, str | None]) -> tuple[int, float | None]:
        span = attrs.get("colspan") or ""
        width = attrs.get("width")
        return (
            max(1, int(span)) if re.fullmatch("[0-9]{1,3}", span) else 1,
            None if width is None else float(width.strip().rstrip("%")),
        )

    def _write_widths(self) -> None:
        """Put a width on every cell of the first row, if any has one.

        To fpdf2 widths are ratios. 2.8 needs all of them or none and reads
        whole numbers only, hence thousandths of a percent.
        """
        cells, self._first_row = self._first_row or [], None
        if all(width is None for _, _, width in cells):
            return
        unsized = sum(span for _, span, width in cells if width is None)
        left = 100 - sum(width for _, _, width in cells if width is not None)
        if unsized and left <= 0:
            raise TemplateError("column widths leave nothing for the columns without one")
        for index, span, width in cells:
            if width is None:
                width = left * span / unsized
            self._out[index] = f'{self._out[index][:-1]} width="{round(width * 1000)}%">'

    def _run(self, text: str) -> None:
        self._runs.append((text, frozenset(self._emphasis)))

    def _start_in_cell(self, tag, attrs) -> None:
        if tag in ("table", "thead", "tbody", "tr", *_CELL_TAGS):
            raise TemplateError(f"<{tag}> inside an open <{self._cell}>")
        if tag == "img":
            self._run(dict(attrs).get("alt") or "")
        elif tag == "br":
            self._run("\n")
        elif tag in _CELL_EMPHASIS:
            self._emphasis.append(_CELL_EMPHASIS[tag])
        elif tag in _CELL_BREAKS and any(text.strip() for text, _ in self._runs):
            self._run("\n")

    def _cell_html(self) -> str:
        text = "".join(text for text, _ in self._runs)
        text = re.sub(r" *\n *", "\n", text).strip()
        styles = [style for run, style in self._runs if run.strip()]
        shared = sorted(frozenset.intersection(*styles)) if styles else []
        html = _escape(text)
        for tag in shared:
            html = f"<{tag}>{html}</{tag}>"
        return html


# --------------------------------------------------------------------------
# HTML -> PDF
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Running:
    """A header or footer with its values tokenized, ``{page}`` still open."""

    text: str = ""
    values: tuple[str, ...] = ()

    def at(self, page: int, pages: int) -> str:
        # The page numbers go in first: a "{page}" inside a value is text.
        text = self.text.replace("{pages}", str(pages)).replace("{page}", str(page))
        return _TOKEN.sub(lambda match: self.values[int(match[1])], text)


class _TemplateRenderer(PdfExporter):
    def __init__(self, options: PdfOptions, header: _Running, footer: _Running) -> None:
        self._BODY_SIZE = options.base_font_size
        self._options = options
        self._header = header
        self._footer = footer
        base = _fpdf_class()

        class _Html(base.HTML2FPDF_CLASS):
            def handle_starttag(self, tag, attrs):
                if tag == "table":
                    # fpdf2 2.9 draws cells in the face of the document's
                    # first styled text, e.g. all bold.
                    self.pdf.set_font(self.font_family, "", self.font_size_pt)
                super().handle_starttag(tag, attrs)

        class _Base(base):
            HTML2FPDF_CLASS = _Html

        self._base_class = _Base

    def render(self, segments: list[tuple[bool, str]]) -> bytes:
        try:
            keep_heights = self._measure(segments)
            pages = 0
            pdf = self._draw(segments, keep_heights, pages)
            if "{pages}" in self._header.text + self._footer.text:
                # Drawn twice rather than through fpdf2's page-count alias,
                # which would also rewrite the alias inside a value.
                pdf = self._draw(segments, keep_heights, pdf.pages_count)
            return bytes(pdf.output())
        except TemplateError:
            raise
        except self._layout_failures() as exc:
            raise LayoutError(f"cannot be laid out: {exc}") from exc

    @staticmethod
    def _layout_failures() -> tuple[type[Exception], ...]:
        from fpdf.errors import FPDFException

        return (FPDFException, ValueError, NotImplementedError)

    def _draw(self, segments, keep_heights, pages: int):
        pdf = self._document(pages)
        top = pdf.y
        heights = iter(keep_heights)
        for keep, html in segments:
            if keep and pdf.will_page_break(next(heights)) and pdf.y > top:
                pdf.add_page()
            self._write_html(pdf, html)
        return pdf

    def _measure(self, segments) -> list[float]:
        """Heights of the ``keep`` blocks; sets the header/footer heights.

        Measured on one page too tall to break, so nothing here depends on
        fpdf2 rewinding a half-drawn document.
        """
        width, _ = _PAGE_SIZE[self._options.orientation]
        pdf = self._base_class(format=(width, 1_000_000))
        self._setup(pdf)
        pdf.footer = lambda: None
        pdf.add_page()
        pdf.set_font(_FONT_FAMILY, size=_RUNNING_SIZE)
        self._header_height = self._running_height(pdf, self._header)
        self._footer_height = self._running_height(pdf, self._footer)
        heights = []
        for keep, html in segments:
            if keep:
                pdf.set_font(_FONT_FAMILY, "", self._BODY_SIZE)
                top = pdf.y
                self._write_html(pdf, html)
                heights.append(pdf.y - top)
        return heights

    def _setup(self, pdf) -> None:
        pdf.add_font(_FONT_FAMILY, "", str(_FONT_DIR / "DejaVuSans.ttf"))
        pdf.add_font(_FONT_FAMILY, "B", str(_FONT_DIR / "DejaVuSans-Bold.ttf"))
        self._add_markdown_fonts(pdf)
        pdf.alias_nb_pages(None)
        pdf.set_margin(_MARGIN)
        pdf.set_font(_FONT_FAMILY, "", self._BODY_SIZE)

    def _document(self, pages: int):
        header, header_height = self._header, self._header_height
        footer, footer_height = self._footer, self._footer_height

        class _Form(self._base_class):
            def header(self):
                if header_height:
                    self._running(header.at(self.page_no(), pages), 6)
                    self.set_y(6 + header_height + 4)

            def footer(self):
                if footer_height:
                    # The last line sits where the exporter draws its number.
                    top = self.h - 7 - footer_height
                    self._running(footer.at(self.page_no(), pages), top)

            def _running(self, text, y):
                self.set_font(_FONT_FAMILY, size=_RUNNING_SIZE)
                # Absolute x: a page break inside a list or a table comes
                # with that block's left margin.
                self.set_xy(_MARGIN, y)
                self.multi_cell(
                    self.w - 2 * _MARGIN, _RUNNING_LINE_H, text=text, align="C"
                )

        pdf = _Form(format="A4", orientation=self._options.orientation)
        self._setup(pdf)
        pdf.set_creation_date(self._options.creation_date or _FIXED_DATE)
        if self._options.title:
            pdf.set_title(_clean(self._options.title))
        if header_height + footer_height > pdf.h / 3:
            raise LayoutError("header and footer take more than a third of the page")
        extra = max(0.0, footer_height - _RUNNING_LINE_H)
        pdf.set_auto_page_break(True, margin=_BOTTOM_MARGIN + extra)
        pdf.add_page()
        return pdf

    @staticmethod
    def _running_height(pdf, running: _Running) -> float:
        text = running.at(9999, 9999)
        if not text.strip():
            return 0.0
        lines = pdf.multi_cell(
            pdf.epw, _RUNNING_LINE_H, text=text, align="C", dry_run=True, output="LINES"
        )
        return len(lines) * _RUNNING_LINE_H


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def render_pdf(
    template: str,
    data: Mapping[str, Any],
    *,
    options: PdfOptions | None = None,
) -> bytes:
    """Render *template* with *data* to PDF bytes.

    The template syntax is in the module docstring. Values may be ``str``,
    ``int``, ``float`` or ``Decimal``; ``for`` takes a list or tuple and
    dotted paths read mappings only, never attributes.

    The same template, data and options give the same bytes under the same
    fpdf2, fonttools and Python-Markdown versions.

    Raises :class:`TemplateError` (syntax, unknown name, unprintable value),
    :class:`LayoutError` (content that does not fit a page) and
    ``ExporterUnavailable`` (the ``[pdf]`` extra is missing).
    """
    if not isinstance(data, Mapping):
        raise TypeError("data must be a mapping")
    options = options or PdfOptions()
    width_mm = _PAGE_SIZE[options.orientation][0] - 2 * _MARGIN

    def fill(source: str, name: str) -> tuple[str, list[_Value]]:
        filler = _Filler(name)
        return filler.fill(_parse(source, name).body, data), filler.values

    def running(source: str, name: str) -> _Running:
        text, values = fill(source, name)
        return _Running(text, tuple(value.text for value in values))

    body, values = fill(template, "template")
    # Markdown would take the <div> for a raw HTML block and not parse inside.
    body = _KEEP_BLOCK.sub(
        lambda match: f"\n\n{_KEEP_ON}\n\n{match[1]}\n\n{_KEEP_OFF}\n\n", body
    )
    header = running(options.header, "header")
    footer = running(options.footer, "footer")

    renderer = _TemplateRenderer(options, header, footer)
    html = _markdown_module().markdown(
        body, extensions=["tables", "fenced_code", "sane_lists"], output_format="html"
    )
    sanitizer = _TemplateSanitizer(
        values, font_size=options.base_font_size, width_mm=width_mm
    )
    sanitizer.feed(html)
    sanitizer.close()
    return renderer.render(sanitizer.segments())


__all__ = [
    "ExporterUnavailable",
    "LayoutError",
    "PdfOptions",
    "TemplateError",
    "render_pdf",
]
