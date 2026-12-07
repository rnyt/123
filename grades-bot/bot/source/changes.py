"""Замены занятий из PDF: дата, числитель/знаменатель и строки «группа — пара — что было — что будет».

Строка таблицы читается по смыслу, а не по колонкам, поэтому подходят разные оформления:
«А-108б | 3-4 | Бел.яз | 3-4 | Бел.лит | 229» или «А-108б | 2 | Физика | Химия | 110».
Строки без группы относятся к группе выше. «-----» — пары не было (добавили) или не будет.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

from bot.source.grid import GROUP, ROOM, squash
from bot.source.pdf import fragments, lines

MONTHS = ("январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август", "сентябр", "октябр", "ноябр", "декабр")
_DATE_WORDS = re.compile(r"\b(\d{1,2})\s+(" + "|".join(MONTHS) + r")[а-я]*", re.I)
_DATE_DIGITS = re.compile(r"\b(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?\b")
PAIRS = re.compile(r"^\d{1,2}(?:\s*[-–,.]\s*\d{1,2})*(?:\s*(?:пара|ч|урок))?\.?$", re.I)
DASHES = re.compile(r"^[-–—_\s.]*$")
CANCEL = re.compile(r"^(?:нет|отмен\w*|снят\w*|не будет|—)$", re.I)
_SUBGROUP = re.compile(r"^(.*?)\s*\(\s*([12])\s*(?:п\w*\.?)?\s*\)\s*$")
_GROUP_START = re.compile(r"^([А-ЯЁA-Z]{1,4}\s?-\s?\d{2,4}\s?[а-яёa-z]{0,2})(?:\s+|$)(.*)$")


@dataclass(slots=True)
class Row:
    group: str
    pairs_text: str
    old: str
    new: str
    room: str = ""
    old_given: bool = True  # в строке есть колонка «что было» (пусть и «-----»)

    def options(self) -> list[tuple[int, str]]:
        """Что будет: [(подгруппа, предмет)]; подгруппа 0 — вся группа. Пусто — пары не будет."""
        text = self.new.strip()
        if DASHES.match(text) or CANCEL.match(text):
            return []
        parts = [p.strip() for p in re.split(r"\s*/\s*", text) if p.strip()]
        out: list[tuple[int, str]] = []
        for i, part in enumerate(parts):
            m = _SUBGROUP.match(part)
            if m:
                out.append((int(m.group(2)), clean(m.group(1))))
            elif len(parts) > 1:
                out.append((i + 1 if i < 2 else 0, clean(part)))
            else:
                out.append((0, clean(part)))
        return [(sg, name) for sg, name in out if name]


@dataclass(slots=True)
class ChangesDoc:
    day: date | None
    parity: int = 0  # 1 — числитель, 2 — знаменатель, 0 — не сказано
    rows: list[Row] = field(default_factory=list)
    hours_mode: bool = False  # «3-4» — академические часы, а не пары 3 и 4
    more: list[ChangesDoc] = field(default_factory=list)  # ещё дни из того же файла («на 9 декабря» ниже)

    def days(self) -> list[ChangesDoc]:
        return [self, *self.more]

    def groups(self) -> list[str]:
        return sorted({r.group for r in self.rows})

    def for_group(self, group: str) -> list[Row]:
        key = group_key(group)
        return [r for r in self.rows if group_key(r.group) == key]

    def pairs(self, text: str) -> list[int]:
        return parse_pairs(text, self.hours_mode)


_LATIN = str.maketrans("ABCEHKMOPTXaceopxy", "АВСЕНКМОРТХасеорху")


def group_key(name: str) -> str:
    return re.sub(r"[\s\-–]+", "", name).translate(_LATIN).lower().replace("ё", "е")


def clean(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip(" ,;")
    return squash(text)


def parse_pairs(text: str, hours_mode: bool) -> list[int]:
    nums = [int(n) for n in re.findall(r"\d{1,2}", text)]
    if not nums:
        return []
    if hours_mode:
        # Часы 1-2 → 1-я пара, 3-4 → 2-я, 5-6 → 3-я, после большого перерыва 8-9 → 4-я, 10-11 → 5-я.
        first = nums[0]
        return [(first + 1) // 2 if first <= 7 else first // 2]
    if re.search(r"\d\s*[-–]\s*\d", text) and len(nums) == 2 and nums[1] > nums[0]:
        return list(range(nums[0], nums[1] + 1))
    return [n for n in nums if 1 <= n <= 8]


def _detect_hours(tokens: list[str]) -> bool:
    ranges = [tuple(int(x) for x in re.findall(r"\d{1,2}", t)) for t in tokens if re.search(r"\d\s*[-–]\s*\d", t)]
    ranges = [r for r in ranges if len(r) == 2]
    if not ranges:
        return False
    # Все интервалы — по два соседних числа, и встречаются номера больше 6 — это часы, не пары.
    return (
        all(b == a + 1 for a, b in ranges)
        and max(b for _, b in ranges) > 6
        or all(b == a + 1 and a % 2 == 1 for a, b in ranges)
    )


def find_date(text: str, today: date) -> date | None:
    m = _DATE_WORDS.search(text)
    day = month = None
    if m:
        month = MONTHS.index(m.group(2).lower()) + 1  # «март» в списке раньше «ма» — мая
        day = int(m.group(1))
    else:
        d = _DATE_DIGITS.search(text)
        if d:
            day, month = int(d.group(1)), int(d.group(2))
    if not day or not month:
        return None
    best = None
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            cand = date(year, month, day)
        except ValueError:
            continue
        if best is None or abs((cand - today).days) < abs((best - today).days):
            best = cand
    return best


def parse_rows(rows: list[list[str]]) -> tuple[list[Row], bool]:
    """Строки таблицы (ячейки слева направо) → замены по группам."""
    out: list[Row] = []
    group = ""
    pair_tokens: list[str] = []
    for cells in rows:
        cells = [c.strip() for c in cells if c and c.strip()]
        if not cells:
            continue
        m = _GROUP_START.match(cells[0])
        if m and GROUP.match(m.group(1)):
            group = re.sub(r"\s+", "", m.group(1))
            rest = m.group(2).strip()
            cells = ([rest] if rest else []) + cells[1:]
        elif not group:
            continue
        if not cells:
            continue
        room = ""
        if len(cells) > 1 and ROOM.match(cells[-1]):
            room = cells.pop()
        idx = [i for i, c in enumerate(cells) if PAIRS.match(c)]
        if not idx:
            continue
        first = idx[0]
        given = False
        if len(idx) >= 2:
            second = idx[1]
            old = " ".join(cells[first + 1 : second])
            new = " ".join(cells[second + 1 :])
        else:
            texts = cells[first + 1 :]
            given = len(texts) >= 2
            if given:
                old, new = texts[0], " ".join(texts[1:])
            elif texts:
                old, new = "", texts[0]
            else:
                continue
        pair_tokens.append(cells[first])
        old_given = len(idx) >= 2 or given
        out.append(Row(group, cells[first], "" if DASHES.match(old) else clean(old), new.strip(), room, old_given))
    return out, _detect_hours(pair_tokens)


# Заголовок дня: «на 8 декабря, ВТОРНИК», «на 09.12». В одном файле бывает несколько дней подряд.
DAY_LINE = re.compile(r"(?:^|\s)на\s+\d{1,2}(?:\s+(?:" + "|".join(MONTHS) + r")|\.\d{1,2})", re.I)


def parse_changes(data: bytes, today: date) -> ChangesDoc:
    pages = fragments(data, max_pages=10)
    all_rows: list[list[str]] = []
    head = []
    for page in pages:
        for row in lines(page, tol=2.5):
            texts = [c.text for c in row]
            all_rows.append(texts)
            head.append(" ".join(texts))
    starts = [
        i for i, t in enumerate(head) if DAY_LINE.search(t) and not GROUP.match(t.split()[0] if t.split() else "")
    ]
    days: list[ChangesDoc] = []
    for n, start in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(head)
        day = find_date(head[start], today)
        if day is None or any(d.day == day for d in days):
            continue
        rows, hours = parse_rows(all_rows[start:end])
        top = "\n".join(head[max(0, start - 6) : start + 2]).lower()  # «числитель» — над заголовком дня
        parity = 2 if "знаменат" in top else 1 if "числит" in top else 0
        days.append(ChangesDoc(day, parity, rows, hours))
    if len(days) >= 2:
        days[0].more = days[1:]
        return days[0]
    text = "\n".join(head)
    rows, hours = parse_rows(all_rows)
    top = "\n".join(head[:15]).lower()
    parity = 2 if "знаменат" in top else 1 if "числит" in top else 0
    return ChangesDoc(find_date(text, today), parity, rows, hours)
