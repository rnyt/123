"""Таблицы из Excel (.xlsx), Word (.docx) и веб-страниц: сетка ячеек с учётом объединений.

Объединённая ячейка повторяется во всех клетках, которые она занимает, с одним и тем же id —
так видно, что пара «на всю неделю» (одна ячейка на две строки), а не числитель и знаменатель.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

MAX_CELLS = 200_000


@dataclass(slots=True, frozen=True)
class Cell:
    text: str
    id: int


Grid = list[list[Cell]]


class _Builder:
    """Раскладывает ячейки с rowspan/colspan по сетке."""

    def __init__(self) -> None:
        self.rows: dict[int, dict[int, Cell]] = {}
        self.next_id = 0

    def put(self, r: int, c: int, text: str, rowspan: int = 1, colspan: int = 1) -> None:
        self.next_id += 1
        cell = Cell(text.strip(), self.next_id)
        for dr in range(max(rowspan, 1)):
            for dc in range(max(colspan, 1)):
                if len(self.rows) * 50 > MAX_CELLS:
                    return
                self.rows.setdefault(r + dr, {})[c + dc] = cell

    def free_col(self, r: int, c: int) -> int:
        row = self.rows.get(r, {})
        while c in row:
            c += 1
        return c

    def grid(self) -> Grid:
        if not self.rows:
            return []
        width = max((max(row) + 1 for row in self.rows.values() if row), default=0)
        out: Grid = []
        for r in range(max(self.rows) + 1):
            row = self.rows.get(r, {})
            out.append([row.get(c, Cell("", 0)) for c in range(width)])
        return out


# ---------------------------------------------------------------- HTML


class _Html(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[_Builder] = []
        self.stack: list[tuple[_Builder, int]] = []  # (таблица, текущая строка)
        self.cell: list[str] | None = None
        self.span = (1, 1)
        self.links: list[tuple[str, str]] = []
        self.link: tuple[str, list[str]] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "table":
            b = _Builder()
            self.tables.append(b)
            self.stack.append((b, -1))
        elif tag == "tr" and self.stack:
            b, r = self.stack[-1]
            self.stack[-1] = (b, r + 1)
        elif tag in ("td", "th") and self.stack:
            self.cell = []
            self.span = (_int(a.get("rowspan")), _int(a.get("colspan")))
        elif tag in ("br", "p", "div") and self.cell is not None:
            self.cell.append("\n")
        if tag == "a" and a.get("href"):
            self.link = (a["href"], [])

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self.stack and self.cell is not None:
            b, r = self.stack[-1]
            r = max(r, 0)
            c = b.free_col(r, 0)
            b.put(r, c, _norm_lines("".join(self.cell)), *self.span)
            self.cell = None
        elif tag == "table" and self.stack:
            self.stack.pop()
        elif tag == "a" and self.link:
            href, text = self.link
            self.links.append((href, " ".join("".join(text).split())))
            self.link = None

    def handle_data(self, data: str) -> None:
        if self.cell is not None:
            self.cell.append(data)
        if self.link is not None:
            self.link[1].append(data)


def _int(value: str | None) -> int:
    try:
        return max(1, min(int(value or 1), 50))
    except ValueError:
        return 1


def _norm_lines(text: str) -> str:
    lines = [" ".join(line.split()) for line in text.replace("\xa0", " ").split("\n")]
    return "\n".join(line for line in lines if line)


def decode_html(data: bytes, charset: str | None = None) -> str:
    head = data[:3000].decode("ascii", "ignore").lower()
    m = re.search(r"charset=[\"']?([\w-]+)", head)
    for enc in (charset, m.group(1) if m else None, "utf-8", "cp1251"):
        if not enc:
            continue
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", "replace")


def html_tables(text: str) -> tuple[list[Grid], list[tuple[str, str]]]:
    """Таблицы страницы и ссылки (адрес, текст)."""
    p = _Html()
    p.feed(text)
    return [b.grid() for b in p.tables if b.rows], p.links


# ---------------------------------------------------------------- DOCX

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_text(el: ET.Element) -> str:
    out = []
    for p in el.iter(W + "p"):
        out.append("".join(t.text or "" for t in p.iter(W + "t")))
    return _norm_lines("\n".join(out))


def docx_tables(data: bytes) -> tuple[list[Grid], str]:
    """Таблицы документа Word и весь его текст (для даты замен)."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    grids: list[Grid] = []
    for tbl in root.iter(W + "tbl"):
        b = _Builder()
        open_merge: dict[int, Cell] = {}
        for r, tr in enumerate(tbl.findall(W + "tr")):
            c = 0
            for tc in tr.findall(W + "tc"):
                pr = tc.find(W + "tcPr")
                span = 1
                vmerge = None
                if pr is not None:
                    gs = pr.find(W + "gridSpan")
                    if gs is not None:
                        span = _int(gs.get(W + "val"))
                    vm = pr.find(W + "vMerge")
                    if vm is not None:
                        vmerge = vm.get(W + "val") or "continue"
                if vmerge == "continue" and c in open_merge:
                    for dc in range(span):
                        b.rows.setdefault(r, {})[c + dc] = open_merge[c]
                else:
                    b.put(r, c, _docx_text(tc), 1, span)
                    open_merge[c] = b.rows[r][c]
                    if vmerge is None:
                        open_merge.pop(c, None)
                c += span
        if b.rows:
            grids.append(b.grid())
    return grids, _docx_text(root)


# ---------------------------------------------------------------- XLSX

S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REF = re.compile(r"([A-Z]+)(\d+)")


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


def xlsx_tables(data: bytes, max_sheets: int = 10) -> list[Grid]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(S + "si"):
                shared.append("".join(t.text or "" for t in si.iter(S + "t")))
        sheets = sorted(
            (n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)),
            key=lambda n: int(re.findall(r"\d+", n)[-1]),
        )[:max_sheets]
        grids = []
        for name in sheets:
            root = ET.fromstring(z.read(name))
            b = _Builder()
            for c in root.iter(S + "c"):
                m = _REF.match(c.get("r", ""))
                if not m:
                    continue
                kind = c.get("t")
                v = c.find(S + "v")
                if kind == "s" and v is not None and v.text and v.text.isdigit():
                    idx = int(v.text)
                    text = shared[idx] if idx < len(shared) else ""
                elif kind == "inlineStr":
                    text = "".join(t.text or "" for t in c.iter(S + "t"))
                else:
                    text = v.text if v is not None and v.text else ""
                b.put(int(m.group(2)) - 1, _col(m.group(1)), _norm_lines(text))
            for mc in root.iter(S + "mergeCell"):
                ref = mc.get("ref", "")
                if ":" not in ref:
                    continue
                a, z2 = (_REF.match(x) for x in ref.split(":"))
                if not a or not z2:
                    continue
                r1, c1, r2, c2 = int(a.group(2)) - 1, _col(a.group(1)), int(z2.group(2)) - 1, _col(z2.group(1))
                if (r2 - r1 + 1) * (c2 - c1 + 1) > 500:
                    continue
                top = b.rows.get(r1, {}).get(c1, Cell("", 0))
                if not top.id:
                    b.put(r1, c1, "")
                    top = b.rows[r1][c1]
                for r in range(r1, r2 + 1):
                    for c in range(c1, c2 + 1):
                        b.rows.setdefault(r, {})[c] = top
            if b.rows:
                grids.append(b.grid())
    return grids
