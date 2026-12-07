"""Минимальная запись таблиц Excel (.xlsx) без сторонних библиотек: листы с текстом и числами.

В отличие от CSV, .xlsx открывается одинаково в Excel, Google Таблицах, Numbers и в просмотре
файлов на телефоне: не нужно угадывать разделитель, а «7,75» не разваливается на две колонки.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from xml.sax.saxutils import escape, quoteattr

Cell = str | int | float | None

_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_BAD_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")
_BAD_SHEET = re.compile(r"[\[\]:*?/\\]")


@dataclass(frozen=True)
class Style:
    """Оформление ячейки. Цвета — RRGGBB. Пустой стиль — как в Excel по умолчанию."""

    bold: bool = False
    italic: bool = False
    size: float = 11
    color: str = ""  # цвет текста
    fill: str = ""  # заливка
    align: str = ""  # left / center / right
    wrap: bool = False
    border: str = ""  # цвет тонкой рамки вокруг ячейки
    decimal: bool = False  # число как 0,00
    indent: int = 0  # отступ текста от левого края (в «символах» Excel)

    def merge(self, other: Style | None) -> Style:
        """Свои настройки поверх общих настроек строки."""
        if other is None:
            return self
        base = Style()
        return Style(**{k: getattr(other, k) if getattr(other, k) != getattr(base, k) else getattr(self, k)
                        for k in self.__dataclass_fields__})  # fmt: skip


PLAIN = Style()
BOLD = Style(bold=True)


@dataclass(frozen=True)
class Styled:
    """Ячейка со своим стилем: Styled(9, Style(fill="C6EFCE"))."""

    value: Cell
    style: Style


@dataclass
class _Row:
    cells: list[Cell | Styled]
    style: Style
    height: float | None = None


class _Styles:
    """Таблица стилей книги: шрифты, заливки, рамки и их сочетания (cellXfs)."""

    def __init__(self) -> None:
        self.fonts: dict[tuple, int] = {(False, False, 11.0, ""): 0}
        self.fills: dict[str, int] = {"": 0, "gray125": 1}
        self.borders: dict[str, int] = {"": 0}
        self.xfs: dict[Style, int] = {PLAIN: 0}

    def index(self, style: Style) -> int:
        if style not in self.xfs:
            font = (style.bold, style.italic, float(style.size), style.color)
            self.fonts.setdefault(font, len(self.fonts))
            self.fills.setdefault(style.fill, len(self.fills))
            self.borders.setdefault(style.border, len(self.borders))
            self.xfs[style] = len(self.xfs)
        return self.xfs[style]

    def xml(self) -> str:
        fonts = []
        for bold, italic, size, color in self.fonts:
            fonts.append(
                "<font>" + ("<b/>" if bold else "") + ("<i/>" if italic else "") + f'<sz val="{size:g}"/>'
                + (f'<color rgb="FF{color}"/>' if color else "") + '<name val="Calibri"/><family val="2"/></font>'
            )  # fmt: skip
        fills = []
        for fill in self.fills:
            if fill in ("", "gray125"):
                fills.append(f'<fill><patternFill patternType="{fill or "none"}"/></fill>')
            else:
                fills.append(
                    f'<fill><patternFill patternType="solid"><fgColor rgb="FF{fill}"/><bgColor indexed="64"/></patternFill></fill>'
                )
        borders = []
        for color in self.borders:
            if not color:
                borders.append("<border><left/><right/><top/><bottom/><diagonal/></border>")
            else:
                side = f'style="thin"><color rgb="FF{color}"/>'
                borders.append(
                    f"<border><left {side}</left><right {side}</right><top {side}</top><bottom {side}</bottom><diagonal/></border>"
                )
        xfs = []
        for style in self.xfs:
            font = self.fonts[(style.bold, style.italic, float(style.size), style.color)]
            attrs = (
                f'numFmtId="{2 if style.decimal else 0}" fontId="{font}" fillId="{self.fills[style.fill]}" '
                f'borderId="{self.borders[style.border]}" xfId="0"'
            )
            if style != PLAIN:
                attrs += ' applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"'
                if style.decimal:
                    attrs += ' applyNumberFormat="1"'
            horizontal = style.align or ("left" if style.indent else "")
            align = ' vertical="center"' + (f' horizontal="{horizontal}"' if horizontal else "")
            align += f' indent="{style.indent}"' if style.indent and horizontal == "left" else ""
            align += ' wrapText="1"' if style.wrap else ""
            xfs.append(f"<xf {attrs}><alignment{align}/></xf>")
        return (
            f'{_HEAD}<styleSheet xmlns="{_NS}">'
            f'<fonts count="{len(fonts)}">{"".join(fonts)}</fonts>'
            f'<fills count="{len(fills)}">{"".join(fills)}</fills>'
            f'<borders count="{len(borders)}">{"".join(borders)}</borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            f'<cellXfs count="{len(xfs)}">{"".join(xfs)}</cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            "</styleSheet>"
        )


@dataclass
class Sheet:
    """Лист: строки ячеек; float показывается как 0,00, int — как есть, None и "" — пустые ячейки.

    Оформление: стиль строки (add(..., style=...)), стиль ячейки (Styled), объединение ячеек (merge),
    закреплённая шапка (freeze), фильтр (autofilter), без сетки (gridlines=False).
    """

    name: str
    widths: list[float] = field(default_factory=list)
    rows: list[_Row] = field(default_factory=list)
    merges: list[str] = field(default_factory=list)
    freeze: str = ""  # «B5»: строки выше 5 и колонка A всегда на экране
    autofilter: str = ""  # «A4:L12»
    gridlines: bool = True
    landscape: bool = False
    tab_color: str = ""

    def add(
        self, *cells: Cell | Styled, bold: bool = False, style: Style | None = None, height: float | None = None
    ) -> int:
        """Добавить строку; возвращает её номер (с 1)."""
        base = style or (BOLD if bold else PLAIN)
        if bold and style is not None:
            base = Style(**{**{k: getattr(style, k) for k in style.__dataclass_fields__}, "bold": True})
        self.rows.append(_Row(list(cells), base, height))
        return len(self.rows)

    def merge(self, ref: str) -> None:
        self.merges.append(ref)


def column(index: int) -> str:
    """0 → A, 25 → Z, 26 → AA."""
    name = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(65 + rest) + name
    return name


def _text(value: str) -> str:
    return escape(_BAD_XML.sub("", value))


class _Strings:
    """Общая таблица строк (sharedStrings) — так пишет сам Excel, понимают все программы."""

    def __init__(self) -> None:
        self.index: dict[str, int] = {}
        self.count = 0

    def ref(self, value: str) -> int:
        self.count += 1
        return self.index.setdefault(value, len(self.index))

    def xml(self) -> str:
        items = "".join(f'<si><t xml:space="preserve">{_text(value)}</t></si>' for value in self.index)
        return f'{_HEAD}<sst xmlns="{_NS}" count="{self.count}" uniqueCount="{len(self.index)}">{items}</sst>'


def _cell_xml(ref: str, value: Cell, style: Style, strings: _Strings, styles: _Styles) -> str:
    if isinstance(value, bool):
        value = "да" if value else "нет"
    if isinstance(value, float):
        style = style.merge(Style(decimal=True))
    s = styles.index(style)
    attr = f' s="{s}"' if s else ""
    if value is None or value == "":
        return f'<c r="{ref}"{attr}/>' if style.fill or style.border else ""  # пустая, но в заливке/рамке
    if isinstance(value, (int, float)):
        return f'<c r="{ref}"{attr}><v>{value!r}</v></c>'
    return f'<c r="{ref}" t="s"{attr}><v>{strings.ref(str(value))}</v></c>'


def _sheet_xml(sheet: Sheet, strings: _Strings, styles: _Styles, index: int) -> str:
    out = [f'{_HEAD}<worksheet xmlns="{_NS}" xmlns:r="{_REL}">']
    pr = (f'<tabColor rgb="FF{sheet.tab_color}"/>' if sheet.tab_color else "") + (
        '<pageSetUpPr fitToPage="1"/>' if sheet.landscape else ""
    )
    if pr:
        out.append(f"<sheetPr>{pr}</sheetPr>")
    flags = ("" if sheet.gridlines else ' showGridLines="0"') + (' tabSelected="1"' if index == 0 else "")
    view = f'<sheetView workbookViewId="0"{flags}>'
    if sheet.freeze:
        m = re.match(r"([A-Z]+)(\d+)$", sheet.freeze)
        assert m, sheet.freeze
        xs = sum((ord(ch) - 64) * 26**i for i, ch in enumerate(reversed(m.group(1)))) - 1
        ys = int(m.group(2)) - 1
        pane = "bottomRight" if xs and ys else "bottomLeft" if ys else "topRight"
        split = (f' xSplit="{xs}"' if xs else "") + (f' ySplit="{ys}"' if ys else "")
        view += (
            f'<pane{split} topLeftCell="{sheet.freeze}" activePane="{pane}" state="frozen"/>'
            f'<selection pane="{pane}" activeCell="{sheet.freeze}" sqref="{sheet.freeze}"/>'
        )
    out.append(f"<sheetViews>{view}</sheetView></sheetViews>")
    out.append('<sheetFormatPr defaultRowHeight="15"/>')
    if sheet.widths:
        cols = "".join(
            f'<col min="{i}" max="{i}" width="{width}" customWidth="1"/>' for i, width in enumerate(sheet.widths, 1)
        )
        out.append(f"<cols>{cols}</cols>")
    out.append("<sheetData>")
    for r, row in enumerate(sheet.rows, 1):
        parts = []
        for c, cell in enumerate(row.cells):
            value, style = (cell.value, row.style.merge(cell.style)) if isinstance(cell, Styled) else (cell, row.style)
            parts.append(_cell_xml(f"{column(c)}{r}", value, style, strings, styles))
        height = f' ht="{row.height:g}" customHeight="1"' if row.height else ""
        out.append(f'<row r="{r}"{height}>{"".join(parts)}</row>')
    out.append("</sheetData>")
    if sheet.autofilter:
        out.append(f'<autoFilter ref="{sheet.autofilter}"/>')
    if sheet.merges:
        out.append(f'<mergeCells count="{len(sheet.merges)}">')
        out += [f'<mergeCell ref="{ref}"/>' for ref in sheet.merges]
        out.append("</mergeCells>")
    out.append('<pageMargins left="0.4" right="0.4" top="0.5" bottom="0.5" header="0.3" footer="0.3"/>')
    if sheet.landscape:
        out.append('<pageSetup paperSize="9" orientation="landscape" fitToWidth="1" fitToHeight="0"/>')
    out.append("</worksheet>")
    return "".join(out)


def _sheet_names(sheets: list[Sheet]) -> list[str]:
    names: list[str] = []
    for i, sheet in enumerate(sheets, 1):
        name = _BAD_SHEET.sub(" ", _BAD_XML.sub("", sheet.name)).strip(" '")[:31] or f"Лист{i}"
        while name in names:
            name = f"{name[:28]}~{i}"
        names.append(name)
    return names


def _defined_names(sheets: list[Sheet], names: list[str]) -> str:
    """Фильтр в Excel держится на скрытом имени _FilterDatabase у листа."""
    items = []
    for i, (sheet, name) in enumerate(zip(sheets, names, strict=True)):
        if sheet.autofilter:
            a, b = sheet.autofilter.split(":")
            ref = (
                "'"
                + name.replace("'", "''")
                + "'!"
                + "$"
                + re.sub(r"(\d+)", r"$\1", a)
                + ":$"
                + re.sub(r"(\d+)", r"$\1", b)
            )
            items.append(
                f'<definedName name="_xlnm._FilterDatabase" localSheetId="{i}" hidden="1">{_text(ref)}</definedName>'
            )
    return f"<definedNames>{''.join(items)}</definedNames>" if items else ""


def build(sheets: list[Sheet], title: str = "", created: datetime | None = None) -> bytes:
    """Собрать файл .xlsx из листов."""
    strings = _Strings()
    styles = _Styles()
    bodies = [_sheet_xml(sheet, strings, styles, i) for i, sheet in enumerate(sheets)]
    names = _sheet_names(sheets)
    when = (created or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sheet_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"

    content_types = (
        f'{_HEAD}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        + "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="{sheet_type}"/>'
            for i in range(1, len(sheets) + 1)
        )
        + '<Override PartName="/docProps/core.xml" '
        'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        "</Types>"
    )
    root_rels = (
        f'{_HEAD}<Relationships xmlns="{_PKG_REL}">'
        f'<Relationship Id="rId1" Type="{_REL}/officeDocument" Target="xl/workbook.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/'
        'core-properties" Target="docProps/core.xml"/>'
        "</Relationships>"
    )
    core = (
        f"{_HEAD}<cp:coreProperties "
        'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"<dc:title>{_text(title)}</dc:title><dc:creator>Бот «Мои оценки»</dc:creator>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{when}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{when}</dcterms:modified>'
        "</cp:coreProperties>"
    )
    workbook = (
        f'{_HEAD}<workbook xmlns="{_NS}" xmlns:r="{_REL}">'
        '<bookViews><workbookView activeTab="0"/></bookViews><sheets>'
        + "".join(f'<sheet name={quoteattr(name)} sheetId="{i}" r:id="rId{i}"/>' for i, name in enumerate(names, 1))
        + "</sheets>"
        + _defined_names(sheets, names)
        + "</workbook>"
    )
    count = len(sheets)
    workbook_rels = (
        f'{_HEAD}<Relationships xmlns="{_PKG_REL}">'
        + "".join(
            f'<Relationship Id="rId{i}" Type="{_REL}/worksheet" Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, count + 1)
        )
        + f'<Relationship Id="rId{count + 1}" Type="{_REL}/styles" Target="styles.xml"/>'
        f'<Relationship Id="rId{count + 2}" Type="{_REL}/sharedStrings" Target="sharedStrings.xml"/>'
        "</Relationships>"
    )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("docProps/core.xml", core)
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        archive.writestr("xl/styles.xml", styles.xml())
        archive.writestr("xl/sharedStrings.xml", strings.xml())
        for i, body in enumerate(bodies, 1):
            archive.writestr(f"xl/worksheets/sheet{i}.xml", body)
    return buffer.getvalue()
