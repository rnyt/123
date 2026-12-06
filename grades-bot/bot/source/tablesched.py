"""Расписание из таблицы (Excel, Word, веб-страница): группа — в заголовке колонки.

Ищем ячейку с названием группы, колонку дней недели и колонку номеров пар (или времени).
Пара, занимающая одну ячейку, — каждую неделю; две ячейки подряд с одним номером —
числитель (верх) и знаменатель (низ).
"""

from __future__ import annotations

import re

from bot.source.grid import (
    EVEN,
    EVERY,
    GROUP,
    ODD,
    ROOM,
    ROOM_TAIL,
    Item,
    Week,
    _fix_spacing,
    clean_name,
    has_subgroup,
    is_teacher,
    subgroup_halves,
)
from bot.source.tables import Cell, Grid

DAYS = (
    ("понедельник", "пн"),
    ("вторник", "вт"),
    ("среда", "ср"),
    ("четверг", "чт"),
    ("пятница", "пт"),
    ("суббота", "сб"),
)
_TIME = re.compile(r"(\d{1,2})[.:](\d{2})")
_PAIR = re.compile(r"^(?:(\d)\s*(?:пара|п\.?)?|([IVX]{1,4}))\.?$", re.I)
EMPTY = re.compile(r"^(?:[-–—_.\s]+|нет|окно)$", re.I)
_ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8}
_INLINE_TEACHER = re.compile(r"\s+[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?\s+[А-ЯЁ]\.\s?(?:[А-ЯЁ]\.?)?.*$")
_ROOM_WORD = re.compile(r"\s*(?:ауд\.?|каб\.?|аудитория|кабинет)\s*\S+\s*$", re.I)


def weekday_of(text: str) -> int | None:
    t = text.strip().lower().replace(" ", "")
    if not t:
        return None
    for i, (full, short) in enumerate(DAYS):
        if t.startswith(full[:4]) or t in (short, short + "."):
            return i
    return None


def _pair_of(text: str) -> tuple[str, int] | None:
    """('n', номер) — номер пары; ('t', минуты) — время начала."""
    t = text.strip()
    m = _PAIR.match(t)
    if m:
        n = int(m.group(1)) if m.group(1) else _ROMAN.get(m.group(2).upper(), 0)
        return ("n", n) if 1 <= n <= 8 else None
    m = _TIME.search(t)
    if m and t[: m.start()].strip() in ("", "-"):
        return ("t", int(m.group(1)) * 60 + int(m.group(2)))
    return None


def _subjects(text: str) -> tuple[list[str], bool]:
    """Названия предметов в ячейке и есть ли преподаватель."""
    names: list[str] = []
    teacher = False
    for line in text.split("\n"):
        line = _ROOM_WORD.sub("", ROOM_TAIL.sub("", line.strip())).strip()
        if not line or ROOM.match(line) or line.isdigit() or EMPTY.match(line):
            continue
        if is_teacher(line):
            teacher = True
            continue
        stripped = _INLINE_TEACHER.sub("", line).strip()
        if stripped != line:
            teacher = True
        halves = subgroup_halves(stripped)
        if halves:
            names += halves
            continue
        name = clean_name(stripped)
        if name:
            names.append(name)
    return names, teacher


def _best_column(grid: Grid, start: int, end: int, test) -> int | None:
    best, hits = None, 0
    for c in range(end):
        n = sum(1 for r in range(start, len(grid)) if test(grid[r][c].text))
        if n > hits:
            best, hits = c, n
    return best if hits >= 3 else None


def _week(grid: Grid, r0: int, c0: int, name: str) -> Week | None:
    day_col = _best_column(grid, r0 + 1, c0, lambda t: weekday_of(t) is not None)
    pair_col = _best_column(grid, r0 + 1, c0, lambda t: _pair_of(t) is not None)
    if day_col is None or pair_col is None:
        return None
    week = Week(name)
    day: int | None = None
    slots: dict[tuple[int, int], list[Cell]] = {}
    times: dict[int, list[int]] = {}
    for r in range(r0 + 1, len(grid)):
        row = grid[r]
        if any(GROUP.match(c.text) for c in row[c0 : c0 + 1]) and r > r0 + 1:
            break  # началась следующая таблица групп
        wd = weekday_of(row[day_col].text)
        if wd is not None:
            day = wd
        p = _pair_of(row[pair_col].text)
        if day is None or p is None:
            continue
        kind, value = p
        if kind == "t":
            times.setdefault(day, [])
            if value not in times[day]:
                times[day].append(value)
            pair = sorted(times[day]).index(value) + 1
        else:
            pair = value
        cell = row[c0]
        cells = slots.setdefault((day, pair), [])
        if not cells or cells[-1].id != cell.id:
            cells.append(cell)
    for (day, pair), cells in sorted(slots.items()):
        items: list[tuple[int, str]] = []
        if len(cells) == 1:
            names, teacher = _subjects(cells[0].text)
            if len(names) >= 2 and (not teacher or (has_subgroup(names[0]) and has_subgroup(names[1]))):
                items = [(ODD, names[0]), (EVEN, names[1])]
            elif names:
                items = [(EVERY, names[0])]
        else:
            for parity, cell in zip((ODD, EVEN), cells[:2], strict=False):
                names, _ = _subjects(cell.text)
                if names:
                    items.append((parity, names[0]))
        for parity, subject in items:
            week.days.setdefault(day, []).append(Item(pair, parity, subject))
    return week if week.count else None


def schedule_from_grids(grids: list[Grid]) -> list[Week]:
    result: dict[str, Week] = {}
    for grid in grids:
        for r, row in enumerate(grid[:200]):
            seen: set[int] = set()
            for c, cell in enumerate(row):
                text = cell.text.strip()
                if cell.id in seen or not GROUP.match(text):
                    continue
                seen.add(cell.id)
                name = re.sub(r"\s+", "", text)
                week = _week(grid, r, c, name)
                if week and (name not in result or week.count > result[name].count):
                    result[name] = week
    weeks = list(result.values())
    _fix_spacing(weeks)
    return weeks


def changes_rows(grids: list[Grid]) -> list[list[str]]:
    """Строки таблиц для разбора замен (объединённые ячейки — один раз)."""
    rows = []
    for grid in grids:
        for row in grid:
            cells, seen = [], set()
            for c in row:
                if c.id and c.id not in seen:
                    seen.add(c.id)
                    cells.append(c.text.replace("\n", " "))
            rows.append(cells)
    return rows
