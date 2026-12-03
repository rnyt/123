"""Экспорт оценок в таблицу Excel (.xlsx): открывается в Excel, Google Таблицах и на телефоне.

Оформлено как отчёт: заголовок, карточки с главными цифрами, цветная шапка таблицы, оценки
раскрашены так же, как в приложении (зелёные — высокие, красные — ниже проходной), шапка закреплена,
есть фильтр, печатается на одну страницу в ширину.
"""

from __future__ import annotations

from datetime import datetime, timezone

from . import clock
from .logic import Overview, SubjectView, fmt_date, fmt_num
from .models import CONTROL_LABEL, User
from .repo import Repo
from .xlsx import Cell, Sheet, Style, Styled, build, column

SUMMARY_HEADER = (
    "Предмет", "За семестр", "Средний", "Оценок", "ОКР", "Работы зачтены",
    "Курсовой", "Сессия", "Экзамен", "Прошлые семестры", "Итог", "Что не так",
)  # fmt: skip

# Палитра — как в приложении, но спокойнее для печати.
INK, MUTED, LINE = "1F2937", "6B7280", "D9DEE8"
ACCENT, ACCENT_DARK, ZEBRA, CARD = "3E6FD8", "2B4FA8", "F5F7FB", "EEF3FE"
TONES = {  # заливка, текст
    "good": ("DCFCE7", "166534"),
    "ok": ("DBEAFE", "1E40AF"),
    "mid": ("FEF3C7", "92400E"),
    "bad": ("FEE2E2", "991B1B"),
}

TITLE = Style(bold=True, size=18, color=INK)
SUBTITLE = Style(italic=True, color=MUTED)
HEAD = Style(bold=True, color="FFFFFF", fill=ACCENT, align="center", wrap=True, border=ACCENT_DARK)
CELL = Style(border=LINE, indent=1)
CARD_LABEL = Style(size=9, color=MUTED, fill=CARD, align="center", border=LINE)
CARD_VALUE = Style(bold=True, size=16, color=INK, fill=CARD, align="center", border=LINE)
NOTE = Style(size=9, italic=True, color=MUTED, wrap=True)


def tone(user: User, value: float | None) -> str:
    """Цвет оценки — как в приложении: ниже проходной красная, высокие зелёные."""
    if value is None:
        return ""
    if value < user.pass_mark:
        return "bad"
    t = (value - user.grade_min) / max(1, user.grade_max - user.grade_min)
    return "good" if t >= 0.7 else "ok" if t >= 0.45 else "mid"


def toned(base: Style, name: str, bold: bool = True) -> Style:
    if not name:
        return base
    fill, color = TONES[name]
    return base.merge(Style(fill=fill, color=color, bold=bold))


def _final(v: SubjectView) -> tuple[Cell, str]:
    """(что написать в «Итог», какой цвет)."""
    final = v.final
    if final is None:
        return None, ""
    if final.kind == "grade":
        return final.value, ""
    if final.kind == "pass":
        return "зачтено", "good"
    if final.kind == "debt":
        return f"задолженность ({final.note})", "bad"
    return "не аттестован", "bad"


def _okr(v: SubjectView) -> Cell:
    slots = v.okr_slots
    if not slots:
        return None
    if len(slots) == 1:
        grade = slots[0][1]
        return grade.value if grade else "—"
    return ", ".join(str(g.value) if g else "—" for _, g in slots)


def _project(v: SubjectView) -> Cell:
    if not v.subject.project:
        return None
    return v.subject.project_grade if v.subject.project_grade is not None else "не защищён"


def _exam(v: SubjectView) -> Cell:
    if v.control in ("exam", "diff") and v.subject.exam_grade is not None:
        return v.subject.exam_grade
    if v.control == "credit" and v.subject.credit is not None:
        return "зачтено" if v.subject.credit else "не зачтено"
    return None


def _graded(user: User, value: Cell, base: Style) -> Cell | Styled:
    """Число-оценка в цвете своей «зоны»; текст «зачтено»/«не зачтено» — зелёным/красным."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return Styled(value, toned(base, tone(user, value)))
    if value in ("зачтено",):
        return Styled(value, toned(base, "good", bold=False))
    if isinstance(value, str) and value.startswith(("не зачтено", "не защищён")):
        return Styled(value, toned(base, "bad", bold=False))
    return Styled(value, base)


def _cards(sheet: Sheet, cards: list[tuple[str, Cell, str]], spans: list[tuple[int, int]]) -> None:
    """Карточки с главными цифрами: подпись сверху, крупное значение снизу."""
    labels: list[Cell | Styled] = []
    values: list[Cell | Styled] = []
    for (label, value, color), (first, last) in zip(cards, spans, strict=True):
        while len(labels) < first:
            labels.append(None)
            values.append(None)
        for i in range(first, last + 1):
            labels.append(Styled(label if i == first else None, CARD_LABEL))
            style = toned(CARD_VALUE, color) if color else CARD_VALUE
            values.append(Styled(value if i == first else None, style))
    top = sheet.add(*labels, height=18)
    bottom = sheet.add(*values, height=30)
    for first, last in spans:
        if last > first:
            sheet.merge(f"{column(first)}{top}:{column(last)}{top}")
            sheet.merge(f"{column(first)}{bottom}:{column(last)}{bottom}")


SUMMARY_WIDTHS = (30, 11, 10, 8, 9, 13, 11, 12, 10, 14, 18, 46)
ALWAYS = {0, 1, 2, 3, 10, 11}  # предмет, отметка, средний, оценок, итог, что не так


def _value(cell: Cell | Styled) -> Cell:
    return cell.value if isinstance(cell, Styled) else cell


def _summary_cells(user: User, v: SubjectView, i: int) -> tuple[list[Cell | Styled], tuple[Style, float]]:
    """Строка предмета в «Итогах» (все 12 колонок) и (стиль строки, высота)."""
    base = CELL.merge(Style(fill=ZEBRA)) if i % 2 else CELL  # полосы через строку
    center = base.merge(Style(align="center"))
    final, final_tone = _final(v)
    reasons = "; ".join(v.reasons())
    cells = [
        Styled(v.title, base.merge(Style(bold=True, wrap=True))),
        _graded(user, v.semester_grade, center),
        Styled(v.semester_exact, center),
        Styled(len(v.grades) or None, center),
        _graded(user, _okr(v), center),
        Styled(f"{sum(w.passed for w in v.works)} из {len(v.works)}" if v.works else None, center),
        _graded(user, _project(v), center),
        Styled(CONTROL_LABEL[v.control] if v.has_session else None, center),
        _graded(user, _exam(v), center),
        Styled(", ".join(map(str, v.previous)) or None, center),
        _graded(user, final, center) if not final_tone else Styled(final, toned(center, final_tone)),
        Styled(reasons or None, base.merge(Style(wrap=True, size=10, color=TONES["bad"][1] if reasons else ""))),
    ]
    # Высота — по самому длинному переносу: название предмета или «Что не так».
    lines = max(-(-len(v.title) // 26), -(-len(reasons) // 50), 1)
    return cells, (base, max(22, 14 * lines + 8))


def _spans(width: int, count: int) -> list[tuple[int, int]]:
    """Карточки по ширине таблицы: первая — над «Предметом», остальные делят колонки поровну."""
    spans = [(0, 0)]
    rest, left = width - 1, count - 1
    start = 1
    for k in range(left):
        size = rest // left + (1 if k < rest % left else 0)
        spans.append((start, start + max(size, 1) - 1))
        start += max(size, 1)
    return spans


async def build_xlsx(repo: Repo, user: User) -> tuple[bytes, str]:
    """Возвращает (содержимое файла, имя файла)."""
    views = await repo.views(user)
    semester = await repo.get_semester(user.id, user.semester_id)
    title = semester.label if semester else "семестр"
    ov = Overview(views)
    now = clock.now()
    table = [_summary_cells(user, v, i) for i, v in enumerate(views)]
    # Пустые колонки (нет курсовых, сессии, прошлых семестров) не показываем — таблица чище.
    keep = [c for c in range(len(SUMMARY_HEADER)) if c in ALWAYS or any(_value(row[c]) is not None for row, _ in table)]
    width = len(keep)
    last = column(width - 1)

    summary = Sheet(
        "Итоги", widths=[SUMMARY_WIDTHS[c] for c in keep], gridlines=False, landscape=True, tab_color=ACCENT,
    )  # fmt: skip
    summary.add(f"Оценки — {title}", style=TITLE, height=30)
    summary.merge(f"A1:{last}1")
    summary.add(f"Выгружено {fmt_date(now, user.tz, with_year=True)} · предметов: {len(views)}", style=SUBTITLE)
    summary.merge(f"A2:{last}2")
    summary.add(height=8)

    debts = sum(1 for v in views if v.reasons())  # столько строк, где заполнено «Что не так»
    cards = [
        ("Средний балл", round(ov.avg, 2) if ov.avg is not None else "—", tone(user, ov.avg)),
        ("Без округления", round(ov.avg_exact, 2) if ov.avg_exact is not None else "—", ""),
        ("Работы зачтены", f"{ov.works_done} из {ov.works_total}" if ov.works_total else "—", ""),
        ("Оценок всего", sum(len(v.grades) for v in views), ""),
        ("Предметов с проблемами", debts if debts else "всё в порядке", "bad" if debts else "good"),
    ]
    _cards(summary, cards, _spans(width, len(cards)))
    summary.add(height=10)

    header = summary.add(*(SUMMARY_HEADER[c] for c in keep), style=HEAD, height=32)
    for row, (base, height) in table:
        summary.add(*(row[c] for c in keep), style=base, height=height)
    end = len(summary.rows)
    if views:
        summary.freeze = f"B{header + 1}"
        summary.autofilter = f"A{header}:{last}{end}"

    summary.add()
    if ov.avg is not None:
        marks = ov.marks
        summary.add(
            f"Средний балл {fmt_num(ov.avg)} = {sum(marks)} / {len(marks)}: среднее отметок по предметам, как в ведомости. "
            f"Без округления {fmt_num(ov.avg_exact)} — среднее точных значений за семестр (столбец «Средний»)."
            + (f" Средний балл сессии: {fmt_num(ov.session_avg)}." if ov.session_avg is not None else ""),
            style=NOTE, height=30,
        )  # fmt: skip
        summary.merge(f"A{len(summary.rows)}:{last}{len(summary.rows)}")
    summary.add(
        "Цвет оценки: зелёный — высокая, синий — хорошая, жёлтый — средняя, красный — ниже проходной.", style=NOTE
    )
    summary.merge(f"A{len(summary.rows)}:{last}{len(summary.rows)}")

    grades = Sheet("Все оценки", widths=[30, 30, 10, 14, 14], gridlines=False, tab_color="2FB36B")
    grades.add(f"Все оценки — {title}", style=TITLE, height=30)
    grades.merge("A1:E1")
    grades.add(height=6)
    head = grades.add("Предмет", "Что", "Оценка", "Статус", "Дата", style=HEAD, height=24)
    for i, v in enumerate(views):
        base = CELL.merge(Style(fill=ZEBRA)) if i % 2 else CELL  # полоса — на весь предмет
        center = base.merge(Style(align="center"))
        works = {w.id: w for w in v.works}
        name = v.subject.short if len(v.title) > 32 and v.subject.short else v.title  # «ТОЭ» вместо обрезка
        for g in v.grades:
            if g.is_okr:
                kind = v.okr_label(g.okr_no or 1)
            elif g.work_id in works:
                kind = f"Оценка за {works[g.work_id].full}"
            else:
                kind = "Оценка"
            grades.add(
                name, kind, _graded(user, g.value, center), Styled(None, center),
                Styled(fmt_date(g.created_at, user.tz, with_year=True), center), style=base, height=20,
            )  # fmt: skip
        for w in v.labs + v.pracs:
            status = "зачтено" if w.passed else "не зачтено" if w.failed else "не сдавал"
            when = fmt_date(w.defended_at, user.tz, with_year=True) if w.defended_at else None
            status_cell = (
                Styled(status, toned(center, "good" if w.passed else "bad", bold=False))
                if w.passed or w.failed
                else Styled(status, center.merge(Style(color=MUTED)))
            )
            grades.add(name, w.full, Styled(None, center), status_cell, Styled(when, center), style=base, height=20)
    if len(grades.rows) > head:
        grades.freeze = f"A{head + 1}"
        grades.autofilter = f"A{head}:E{len(grades.rows)}"

    data = build([summary, grades], title=f"Оценки — {title}", created=datetime.fromtimestamp(now, timezone.utc))
    # Только буквы, цифры и пробелы: Telegram и телефоны теряют «—», а «·» превращалась в «_».
    safe_title = " ".join("".join(ch if ch.isalnum() else " " for ch in title).split())
    return data, f"Оценки {safe_title}.xlsx"
