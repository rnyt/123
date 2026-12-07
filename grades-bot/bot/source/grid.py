"""Расписание на семестр из PDF-сетки: группы — колонки, в каждой дни сверху вниз, пары с номерами.

Так выглядит расписание многих колледжей (например, БГУТ Брест): в ячейке пары — предмет,
под ним преподаватель, справа аудитория. Две строки без преподавателя — числитель и знаменатель,
одна строка в нижней половине ячейки — только знаменатель.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from bot.source.pdf import Chunk, Frag, chunks, fragments

# Название группы: «А-108б», «ИСП-21-1», «ИС 21», «П-31/9», «21-ИС», «Г-402к».
GROUP = re.compile(
    r"^(?:[А-ЯЁA-Z]{1,6}\s?-?\s?\d{1,4}(?:[-/.]\d{1,3})?\s?[а-яёa-z]{0,2}|\d{1,3}\s?-\s?[А-ЯЁ]{1,6}(?:-\d{1,3})?)$"
)
ROOM = re.compile(
    r"^(?:\d{2,4}[а-яё]?(?:\s*/\s*\d{2,4}[а-яё]?)*|с/з|с\.з\.?|спорт\.?\s*зал|акт\.?\s*зал|дист\w*)$", re.I
)
# «Иванов И.И.», «Иванова И.», «Иванов И» (одна буква в конце), два преподавателя через пробел.
_INITIALS = r"(?:[А-ЯЁ]\s?\.\s?(?:[А-ЯЁ]\s?\.?)?|[А-ЯЁ](?=\s|,|$))"
TEACHER = re.compile(rf"^(?:[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?\s+{_INITIALS}\s*,?\s*)+$")
# То же, когда PDF растянул буквы пробелами: «Ма рч ук Л .Г» → «МарчукЛ.Г».
_COMPACT_TEACHER = re.compile(r"^(?:[А-ЯЁ][а-яё]{2,}(?:-[А-ЯЁ][а-яё]+)?[А-ЯЁ]\.(?:[А-ЯЁ]\.?)?,?)+$")
ROOM_TAIL = re.compile(r"(?:\s*(?:\d\s?){3}[а-яё]?|\s+с/з)\s*$")
HOURS = re.compile(r"\s*\(?\s*\d\s*ч\.?\s*\)?\s*$", re.I)
TITLE = re.compile(r"распис|семестр|курс|утвержд", re.I)
EXPAND = {
    "инф час": "Информационный час",
    "информ час": "Информационный час",
    "кураторск час": "Кураторский час",
    "кураторский час": "Кураторский час",
    "кур час": "Кураторский час",
}
EVERY, ODD, EVEN = 0, 1, 2


@dataclass(slots=True)
class Item:
    pair: int
    parity: int
    name: str
    room: str = ""  # аудитория справа в ячейке: «325», «с/з»


@dataclass(slots=True)
class Week:
    group: str
    days: dict[int, list[Item]] = field(default_factory=dict)
    header: str = ""  # «2 курс 3 семестр»

    def text(self) -> str:
        """Неделя в формате бота: «Пн: 1. Физика, 2. Химия/Биология»."""
        names = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб")
        lines = []
        for wd in sorted(self.days):
            by_pair: dict[int, dict[int, str]] = {}
            for it in self.days[wd]:
                by_pair.setdefault(it.pair, {})[it.parity] = it.name
            parts = []
            for pair in sorted(by_pair):
                p = by_pair[pair]
                if EVERY in p:
                    parts.append(f"{pair}. {p[EVERY]}")
                else:
                    parts.append(f"{pair}. {p.get(ODD, '-')}/{p.get(EVEN, '-')}")
            if parts:
                lines.append(f"{names[wd]}: " + ", ".join(parts))
        return "\n".join(lines)

    @property
    def count(self) -> int:
        return sum(len(v) for v in self.days.values())


_LONE_CAP = re.compile(r"(?<![А-ЯЁа-яё])([А-ЯЁ]) (?=[А-ЯЁ]{1,5}(?![а-яё]))")
_LONE_LOW = re.compile(r"(?<![А-ЯЁа-яё])([а-яё]) ([а-яё])(?![А-ЯЁа-яё])")


def squash(name: str) -> str:
    """Склеивает то, что PDF разорвал: «С РД» → «СРД», «УП п о УД» → «УП по УД»."""
    name = _LONE_CAP.sub(r"\1", name)
    return _LONE_LOW.sub(r"\1\2", name)


def is_teacher(text: str) -> bool:
    return bool(TEACHER.match(text)) or ("." in text and bool(_COMPACT_TEACHER.match(text.replace(" ", ""))))


_SUB_MARK = re.compile(r"\(\s*[12]\s*(?:п\w*\.?)?\s*\)")


def has_subgroup(name: str) -> bool:
    """«ТОЭ(1)» — пара только у 1-й подгруппы."""
    return bool(_SUB_MARK.search(name))


def subgroup_halves(text: str) -> list[str] | None:
    """«ТОЭ(1)/Эл.приборы(2)» — у 1-й подгруппы ТОЭ, у 2-й приборы → ["ТОЭ(1)", "Эл.приборы(2)"]."""
    if "/" not in text or not _SUB_MARK.search(text):
        return None
    parts = [clean_name(p) for p in text.split("/")]
    parts = [p for p in parts if p]
    return parts[:2] if len(parts) >= 2 else None


def clean_name(text: str) -> str:
    text = ROOM_TAIL.sub("", text)
    text = HOURS.sub("", text).strip(" .,;")
    text = text.replace(",", " ").replace("/", " ").replace(";", " ")
    text = re.sub(r"\s+", " ", text).strip()
    key = re.sub(r"[.\s]+", " ", text.lower()).strip()
    for prefix in ("ф ", "ф. "):
        if key.startswith(prefix) and key[len(prefix) :] in EXPAND:
            return "ф " + EXPAND[key[len(prefix) :]]
    if key in EXPAND:
        return "ф " + EXPAND[key]  # классные часы — без оценок, как факультатив
    return text


def is_class_hour(name: str) -> bool:
    return "час" in name.lower() and name.lower().startswith("ф ")


@dataclass(slots=True)
class _Col:
    group: str
    gx: float  # центр заголовка группы
    nx: float = 0.0  # x номеров пар
    left: float = 0.0
    right: float = 0.0
    header: str = ""


def _pair_numbers(frags: list[Frag]) -> dict[float, list[Frag]]:
    """Номера пар: одиночные цифры 1–8, выстроенные в вертикальные колонки."""
    cols: dict[float, list[Frag]] = {}
    for f in frags:
        t = f.text.strip().rstrip(".")
        if t.isdigit() and 1 <= int(t) <= 8 and len(t) == 1:
            key = next((k for k in cols if abs(k - f.x) < 3), f.x)
            cols.setdefault(key, []).append(f)
    return {k: v for k, v in cols.items() if len(v) >= 10}


def parse_page(frags: list[Frag], page_width: float = 600.0) -> list[Week]:
    lines = chunks(frags)
    groups = [c for c in lines if GROUP.match(c.text)]
    numbers = _pair_numbers(frags)
    if not groups or not numbers:
        return []
    num_xs = sorted(numbers)
    cols: list[_Col] = []
    for g in sorted(groups, key=lambda c: c.x):
        center = (g.x + g.x2) / 2
        left_nums = [x for x in num_xs if x < center]
        if not left_nums:
            continue
        col = _Col(re.sub(r"\s+", "", g.text), center, left_nums[-1])
        if cols and cols[-1].nx == col.nx:
            continue  # два заголовка на одну колонку — берём первый
        above = [c for c in lines if c.y > g.y and abs(c.y - g.y) < 40 and abs((c.x + c.x2) / 2 - center) < 60]
        col.header = next(
            (c.text for c in sorted(above, key=lambda c: c.y) if "курс" in c.text or "семестр" in c.text), ""
        )
        cols.append(col)
    for i, col in enumerate(cols):
        col.left = col.nx + 4
        col.right = cols[i + 1].nx - 14 if i + 1 < len(cols) else page_width
    weeks = []
    for col in cols:
        weeks.append(_parse_column(col, numbers[col.nx], lines))
    return weeks


def _parse_column(col: _Col, nums: list[Frag], lines: list[Chunk]) -> Week:
    week = Week(col.group, header=col.header)
    nums = sorted(nums, key=lambda f: -f.y)
    heights = [a.y - b.y for a, b in zip(nums, nums[1:], strict=False) if 0 < a.y - b.y < 60]
    step = sorted(heights)[len(heights) // 2] if heights else 24.0
    day = -1
    prev = 99
    inside = [c for c in lines if col.left <= c.x < col.right and not (len(c.text) == 1 and c.text.isalpha())]
    for i, n in enumerate(nums):
        pair = int(n.text.strip().rstrip("."))
        if pair <= prev:
            day += 1
        prev = pair
        if day > 5:
            break
        top = n.y + step * 0.25
        nxt = nums[i + 1].y if i + 1 < len(nums) and nums[i + 1].y < n.y else n.y - step
        bottom = max(nxt + step * 0.25, n.y - step * 0.95)
        cell = [c for c in inside if bottom < c.y <= top and c is not n]
        items = _cell(cell, n.y, step)
        for parity, name, room in items:
            week.days.setdefault(day, []).append(Item(pair, parity, name, room))
    return week


def _room_text(text: str) -> str:
    text = re.sub(r"\s+", " ", text.strip()).lower()
    return "с/з" if text.startswith(("с/з", "с.з", "спорт")) else text


def _cell(cell: list[Chunk], top_y: float, step: float) -> list[tuple[int, str, str]]:
    """Пары ячейки: (неделя, название, аудитория)."""
    subjects: list[Chunk] = []
    rooms: list[tuple[float, str]] = []
    teacher = False
    for c in sorted(cell, key=lambda c: (-c.y, c.x)):
        text = c.text.strip()
        if text and ROOM.match(text):
            rooms.append((c.y, _room_text(text)))
            continue
        if not text or text.isdigit():
            continue
        tail = ROOM_TAIL.search(text)
        if tail and not is_teacher(ROOM_TAIL.sub("", text)) and ROOM.match(tail.group().replace(" ", "")):
            rooms.append((c.y, _room_text(tail.group().replace(" ", ""))))
        if is_teacher(ROOM_TAIL.sub("", text)):
            teacher = True
            continue
        if TITLE.search(text) or GROUP.match(text):
            continue
        if subjects and abs(subjects[-1].y - c.y) < 2:
            subjects[-1].text += " " + text  # тот же ряд
            continue
        subjects.append(Chunk(c.x, c.y, c.size, text))
    for s in subjects:
        halves = subgroup_halves(s.text)
        if halves:  # подгруппы в одной строке — а не числитель/знаменатель
            both = rooms[0][1].split("/") if rooms else []
            pick = both if len(both) == 2 else [rooms[0][1], rooms[0][1]] if rooms else ["", ""]
            return [(ODD, halves[0], pick[0]), (EVEN, halves[1], pick[1])]
    named = [(s, clean_name(s.text)) for s in subjects]
    named = [(s, n) for s, n in named if n]
    if not named:
        return []
    named = named[:2]
    found = _match_rooms([s for s, _ in named], rooms)
    if len(named) == 2:
        return [(ODD, named[0][1], found[0]), (EVEN, named[1][1], found[1])]
    first, name = named[0]
    low = top_y - first.y > step * 0.3
    if teacher or is_class_hour(name):
        return [(EVERY, name, found[0])]
    return [(EVEN if low else ODD, name, found[0])]


def _match_rooms(subjects: list[Chunk], rooms: list[tuple[float, str]]) -> list[str]:
    """Каждой аудитории — ближайшая по высоте строка с предметом (одна аудитория — одному предмету)."""
    out = [""] * len(subjects)
    for y, room in rooms:
        free = [i for i in range(len(subjects)) if not out[i]]
        if free:
            i = min(free, key=lambda i: abs(subjects[i].y - y))
            out[i] = room
    return out


def parse_schedule(data: bytes) -> list[Week]:
    """Все группы из PDF. Пусто — формат не похож на сетку расписания."""
    from pypdf import PdfReader  # noqa: F401 — проверка, что библиотека есть

    result: dict[str, Week] = {}
    for page in fragments(data):
        for week in parse_page(page):
            if week.group not in result or week.count > result[week.group].count:
                result[week.group] = week
    weeks = list(result.values())
    _fix_spacing(weeks)
    return weeks


def _fix_spacing(weeks: list[Week]) -> None:
    """PDF иногда растягивает буквы, и в названии появляются лишние пробелы («Мате мати ка»).

    Если то же название без пробелов встречается в файле чаще в другом написании — берём его.
    """
    counts: dict[str, dict[str, int]] = {}
    for w in weeks:
        for items in w.days.values():
            for it in items:
                it.name = squash(it.name)
                key = it.name.replace(" ", "").lower()
                counts.setdefault(key, {}).setdefault(it.name, 0)
                counts[key][it.name] += 1
    best = {k: max(v.items(), key=lambda kv: (kv[1], -kv[0].count(" ")))[0] for k, v in counts.items()}
    for w in weeks:
        for items in w.days.values():
            for it in items:
                it.name = best[it.name.replace(" ", "").lower()]
