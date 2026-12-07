"""Текст PDF с координатами: из него собираются таблицы расписания и замен."""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)


@dataclass(slots=True)
class Frag:
    """Кусочек текста: x, x2 — начало и конец по горизонтали, y — снизу вверх, как в PDF."""

    x: float
    y: float
    size: float
    text: str
    x2: float = 0.0

    def __post_init__(self) -> None:
        if not self.x2:
            self.x2 = self.x + len(self.text) * self.size * 0.5


Chunk = Frag  # склеенные кусочки одной строки — то же самое


class NotPdf(ValueError):
    pass


def _groups(page: Any) -> list[Frag]:
    """Строки текста с точной шириной — через разбор pypdf для режима layout."""
    from pypdf._text_extraction import _layout_mode
    from pypdf.generic import ContentStream

    fonts = page._layout_mode_fonts()
    ops = iter(ContentStream(page["/Contents"].get_object(), page.pdf, "bytes").operations)
    out = []
    for g in _layout_mode.text_show_operations(ops, fonts):
        out.append(
            Frag(round(g["tx"], 1), round(g["ty"], 1), round(g["font_size"], 1), g["text"], round(g["displaced_tx"], 1))
        )
    return out


def _visited(page: Any) -> list[Frag]:
    """Запасной путь: обычное извлечение текста с координатами (ширина — на глаз)."""
    out: list[Frag] = []

    def visit(text: str, cm: list[float], tm: list[float], _font: object, size: float) -> None:
        if not text.strip():
            return
        x = cm[0] * tm[4] + cm[2] * tm[5] + cm[4]
        y = cm[1] * tm[4] + cm[3] * tm[5] + cm[5]
        scale = abs(tm[0] * cm[0]) or 1.0
        out.append(Frag(round(x, 1), round(y, 1), round(size * scale, 1), text))

    page.extract_text(visitor_text=visit)
    return out


def fragments(data: bytes, max_pages: int = 40) -> list[list[Frag]]:
    """Кусочки текста по страницам; одинаковые (жирный шрифт рисуют дважды) — один раз."""
    if not data.lstrip()[:5].startswith(b"%PDF"):
        raise NotPdf("это не PDF")
    from pypdf import PdfReader  # тяжёлый импорт — только когда нужен

    try:
        reader = PdfReader(io.BytesIO(data))
        pages = list(reader.pages[:max_pages])
    except Exception as exc:  # noqa: BLE001 — битый файл
        log.info("PDF не открылся: %s", exc)
        raise NotPdf("PDF не открылся — файл повреждён или скачался не до конца") from exc
    result: list[list[Frag]] = []
    for page in pages:
        try:
            frags = _groups(page)
        except Exception:  # noqa: BLE001 — внутренний API pypdf мог поменяться
            log.debug("layout-разбор не удался, беру обычный", exc_info=True)
            try:
                frags = _visited(page)
            except Exception:  # noqa: BLE001
                continue
        seen: set[tuple[float, float, str]] = set()
        unique = []
        for f in frags:
            key = (f.x, f.y, f.text)
            if f.text.strip() and key not in seen:
                seen.add(key)
                unique.append(f)
        result.append(unique)
    return result


def chunks(frags: list[Frag], tol: float = 1.5, gap: float = 4.0) -> list[Frag]:
    """Склеивает кусочки одной строки, если между ними нет большого промежутка."""
    rows: list[list[Frag]] = []
    for f in sorted(frags, key=lambda f: (-f.y, f.x)):
        if rows and abs(rows[-1][0].y - f.y) <= tol:
            rows[-1].append(f)
        else:
            rows.append([f])
    out: list[Frag] = []
    for row in rows:
        row.sort(key=lambda f: f.x)
        cur: Frag | None = None
        for f in row:
            if cur is not None and f.x >= cur.x and f.x - cur.x2 <= gap:
                if f.x - cur.x2 > f.size * 0.12 and not cur.text.endswith(" ") and not f.text.startswith(" "):
                    cur.text += " "
                cur.text += f.text
                cur.x2 = max(cur.x2, f.x2)
            else:
                cur = Frag(f.x, f.y, f.size, f.text, f.x2)
                out.append(cur)
    for c in out:
        c.text = re.sub(r"\s+", " ", c.text).strip()
    return [c for c in out if c.text]


def lines(frags: list[Frag], tol: float = 1.5) -> list[list[Frag]]:
    """Строки страницы сверху вниз: в каждой — склеенные кусочки слева направо."""
    rows: list[list[Frag]] = []
    for c in sorted(chunks(frags, tol), key=lambda f: (-f.y, f.x)):
        if rows and abs(rows[-1][0].y - c.y) <= tol:
            rows[-1].append(c)
        else:
            rows.append([c])
    return rows


def plain_text(frags: list[Frag]) -> str:
    return "\n".join(" ".join(c.text for c in row) for row in lines(frags))
