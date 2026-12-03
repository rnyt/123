"""Расписание: разбор текста, числитель/знаменатель, замены и примерный подсчёт часов.

Всё здесь — чистые функции без базы и Telegram. Одна пара = 2 академических часа.
По расписанию и часам из учебного плана бот примерно прикидывает, сколько пар уже прошло,
когда была последняя и когда предмет закончится.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from .logic import match_subjects
from .models import Change, Lesson, Subject

PAIR_HOURS = 2  # пара — два академических часа
MAX_PAIRS = 8
MAX_HOURS = 999
STUDY_DAYS = 6  # пн–сб
HORIZON_DAYS = 200  # если даты сессии не указаны — считаем на столько дней вперёд

WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
WEEKDAYS_FULL = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")
WEEKDAYS_ACC = ("понедельник", "вторник", "среду", "четверг", "пятницу", "субботу", "воскресенье")
EVERY, ODD, EVEN = 0, 1, 2
PARITY_LABEL = {EVERY: "каждую неделю", ODD: "числитель (верх)", EVEN: "знаменатель (низ)"}
PARITY_SHORT = {EVERY: "", ODD: "числ.", EVEN: "знам."}

# Обычное время пар в колледжах: 2 × 45 минут без перерыва, перемены по 10 минут, большая — 30.
DEFAULT_BELLS: tuple[tuple[time, time], ...] = tuple(
    (time(*a), time(*b))
    for a, b in (
        ((8, 30), (10, 0)),
        ((10, 10), (11, 40)),
        ((12, 10), (13, 40)),
        ((13, 50), (15, 20)),
        ((15, 30), (17, 0)),
        ((17, 10), (18, 40)),
        ((18, 50), (20, 20)),
    )
)

_DAY_WORDS: tuple[tuple[str, int], ...] = (
    ("понедельник", 0), ("вторник", 1), ("среда", 2), ("среду", 2), ("четверг", 3),
    ("пятница", 4), ("пятницу", 4), ("суббота", 5), ("субботу", 5), ("воскресенье", 6),
    ("пн", 0), ("вт", 1), ("ср", 2), ("чт", 3), ("пт", 4), ("сб", 5), ("вс", 6),
)  # fmt: skip
_DAY_PREFIX = re.compile(
    r"^\s*(?:в\s+)?(" + "|".join(w for w, _ in _DAY_WORDS) + r")(?![^\W\d_])\.?\s*[:\-–—]?\s*", re.IGNORECASE
)
_NUMBERED = re.compile(r"^(\d{1,2})\s*(?:[.)]|пара\b|[-–—:])?\s*(.*)$", re.IGNORECASE)
_BULLET = re.compile(r"^[•*·▪►\-–—]\s+(?=\S)")
_EMPTY = {"-", "—", "–", "нет", "окно", "x", "х", "0"}
_RANGE = re.compile(r"(\d{1,2})[:.](\d{2})\s*[-–—]+\s*(\d{1,2})[:.](\d{2})")


# ---------------------------------------------------------------- разбор текста


@dataclass(slots=True)
class Parsed:
    """Разобранный день: (пара, неделя, предмет) и что не удалось понять."""

    entries: list[tuple[int, int, int]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _find(name: str, subjects: Sequence[Subject]) -> tuple[Subject | None, str | None]:
    found = match_subjects(name, subjects)
    if len(found) == 1:
        return found[0], None
    if not found:
        return None, f"«{name}» — нет такого предмета"
    exact = [s for s in found if s.name.lower() == name.lower() or (s.short or "").lower() == name.lower()]
    if len(exact) == 1:
        return exact[0], None
    return None, f"«{name}» — подходит несколько предметов, напиши точнее"


def parse_day(text: str, subjects: Sequence[Subject], allow_parity: bool = True) -> Parsed:
    """«Матан, -, Физика/ТОЭ» → пары 1 и 3; «/» делит числитель и знаменатель, «-» — пары нет.

    Можно указывать номера: «2. Физика» или «3 матан». Пары через запятую или с новой строки.
    """
    result = Parsed()
    pair = 1
    taken: set[tuple[int, int]] = set()
    for raw in re.split(r"[\n,;]+", text):
        part = raw.strip().strip(".").strip()
        if not part:
            continue
        number = _NUMBERED.match(part)
        if number and 1 <= int(number.group(1)) <= MAX_PAIRS and not part.isdigit():
            pair = int(number.group(1))
            part = number.group(2).strip()
        elif part.isdigit() and part not in _EMPTY:
            result.problems.append(f"«{part}» — это не предмет")
            continue
        part = _BULLET.sub("", part).strip()
        if pair > MAX_PAIRS:
            result.problems.append(f"«{part}» — больше {MAX_PAIRS} пар в день не бывает")
            break
        halves = [h.strip() for h in part.split("/")] if "/" in part else [part]
        if len(halves) > 2 or (len(halves) == 2 and not allow_parity):
            result.problems.append(f"«{part}» — " + ("тут без «/»" if not allow_parity else "не больше двух через «/»"))
            pair += 1
            continue
        parities = (EVERY,) if len(halves) == 1 else (ODD, EVEN)
        for parity, name in zip(parities, halves, strict=False):
            if not name or name.lower() in _EMPTY:
                continue
            subject, problem = _find(name, subjects)
            if subject is None:
                result.problems.append(problem or f"«{name}»")
                continue
            key = (pair, parity)
            clash = any(p == pair for p, _ in taken) if parity == EVERY else (pair, EVERY) in taken
            if key in taken or clash:
                result.problems.append(f"{pair}-я пара указана дважды")
                continue
            taken.add(key)
            result.entries.append((pair, parity, subject.id))
        pair += 1
    return result


def parse_week(text: str, subjects: Sequence[Subject]) -> tuple[dict[int, Parsed], list[str]]:
    """Расписание на неделю: каждый день с новой строки — «Пн: матан, физ» — или день, а под ним пары."""
    days: dict[int, list[str]] = {}
    problems: list[str] = []
    current: int | None = None
    for line in text.split("\n"):
        if not line.strip():
            continue
        match = _DAY_PREFIX.match(line)
        if match:
            word = match.group(1).lower()
            current = next(n for w, n in _DAY_WORDS if w == word)
            days.setdefault(current, [])
            rest = line[match.end() :].strip()
            if rest:
                days[current].append(rest)
        elif current is None:
            problems.append(f"«{line.strip()[:30]}» — сначала напиши день: «Пн: …»")
        else:
            days[current].append(line.strip())
    parsed = {day: parse_day("\n".join(lines), subjects) for day, lines in days.items()}
    for day, p in parsed.items():
        problems += [f"{WEEKDAYS[day]}: {x}" for x in p.problems]
    return parsed, problems


def has_day_prefix(text: str) -> bool:
    return bool(_DAY_PREFIX.match(text.strip().split("\n")[0]))


def parse_bells(text: str) -> list[tuple[time, time]] | None:
    """«8:30-10:00, 10:10-11:40, …» → время пар. None — если не понял или время идёт не по порядку."""
    bells: list[tuple[time, time]] = []
    for m in _RANGE.finditer(text):
        h1, m1, h2, m2 = (int(x) for x in m.groups())
        if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
            return None
        start, end = time(h1, m1), time(h2, m2)
        if end <= start or (bells and start < bells[-1][1]):
            return None
        bells.append((start, end))
    return bells if 0 < len(bells) <= MAX_PAIRS else None


def bells_to_text(bells: Sequence[tuple[time, time]]) -> str:
    return ",".join(f"{a:%H:%M}-{b:%H:%M}" for a, b in bells)


def load_bells(value: str | None) -> tuple[tuple[time, time], ...]:
    parsed = parse_bells(value or "")
    return tuple(parsed) if parsed else DEFAULT_BELLS


def fmt_bell(bells: Sequence[tuple[time, time]], pair: int) -> str:
    if 1 <= pair <= len(bells):
        a, b = bells[pair - 1]
        return f"{a:%H:%M}–{b:%H:%M}"
    return "—"


_HOURS_LINE = re.compile(r"^(.*?)[\s:=\-–—]+(\d{1,4}|-)\s*(?:ч|час\w*)?\.?$", re.IGNORECASE)


def parse_hours(text: str, subjects: Sequence[Subject]) -> tuple[dict[int, int | None], list[str]]:
    """Часы по предметам: «72 54 - 36» по порядку списка или «Матан 72» ⏎ «Физика 54». 0 — стереть."""
    result: dict[int, int | None] = {}
    problems: list[str] = []
    if not re.search(r"[^\W\d_]", text):
        tokens = re.findall(r"\d+|-", text)
        if len(tokens) > len(subjects):
            problems.append(f"чисел больше, чем предметов ({len(subjects)})")
        for subject, token in zip(subjects, tokens, strict=False):
            if token == "-":
                continue
            value = int(token)
            if value > MAX_HOURS:
                problems.append(f"{token} — слишком много часов")
                continue
            result[subject.id] = value or None
        return result, problems
    for raw in re.split(r"[\n,;]+", text):
        part = raw.strip()
        if not part:
            continue
        m = _HOURS_LINE.match(part)
        if not m or not m.group(1).strip():
            problems.append(f"«{part[:30]}» — нужно «предмет число»")
            continue
        subject, problem = _find(m.group(1).strip(), subjects)
        if subject is None:
            problems.append(problem or part)
            continue
        if m.group(2) == "-":
            continue
        value = int(m.group(2))
        if value > MAX_HOURS:
            problems.append(f"«{part[:30]}» — слишком много часов")
            continue
        result[subject.id] = value or None
    return result, problems


# ---------------------------------------------------------------- расписание на семестр


@dataclass(slots=True)
class Slot:
    pair: int
    subject_id: int | None
    status: str  # "plan" — по расписанию, "changed" — замена, "cancelled" — пару убрали


def default_start(term: int | None, created: date, previous_holidays_end: date | None = None) -> date:
    """Начало занятий, если его не указали: 1 сентября или день после зимних каникул (иначе 1 февраля)."""
    if (term or 1) == 1:
        year = created.year if created.month >= 6 else created.year - 1
        return date(year, 9, 1)
    if previous_holidays_end is not None and abs((previous_holidays_end - created).days) < 120:
        return previous_holidays_end + timedelta(days=1)
    year = created.year if created.month <= 7 else created.year + 1
    return date(year, 2, 1)


@dataclass(slots=True)
class Timetable:
    lessons: Sequence[Lesson]
    changes: dict[date, list[Change]]
    start: date
    bells: Sequence[tuple[time, time]] = DEFAULT_BELLS
    flip: bool = False
    session: tuple[date, date] | None = None
    holidays: tuple[date, date] | None = None
    practices: Sequence[tuple[date, date, int]] = ()  # (с, по, предмет-практика): пар в эти дни нет

    def practice_on(self, day: date) -> tuple[date, date, int] | None:
        return next((p for p in self.practices if p[0] <= day <= p[1]), None)

    @staticmethod
    def group_changes(changes: Sequence[Change]) -> dict[date, list[Change]]:
        result: dict[date, list[Change]] = {}
        for c in changes:
            try:
                day = date.fromisoformat(c.day)
            except ValueError:
                continue
            result.setdefault(day, []).append(c)
        return result

    @property
    def empty(self) -> bool:
        return not self.lessons and not self.changes

    def week_parity(self, day: date) -> int:
        """1 — числитель, 2 — знаменатель. Первая неделя занятий — числитель (или наоборот, если flip)."""
        monday = self.start - timedelta(days=self.start.weekday())
        odd = ((day - monday).days // 7) % 2 == 0
        if self.flip:
            odd = not odd
        return ODD if odd else EVEN

    def flip_for(self, day: date, parity: int) -> bool:
        """Какой flip нужен, чтобы неделя с днём day стала parity (числитель или знаменатель)."""
        monday = self.start - timedelta(days=self.start.weekday())
        odd = ((day - monday).days // 7) % 2 == 0
        return (ODD if odd else EVEN) != parity

    def planned(self, day: date) -> list[Slot]:
        parity = self.week_parity(day)
        found = [
            Slot(x.pair, x.subject_id, "plan")
            for x in self.lessons
            if x.weekday == day.weekday() and x.parity in (EVERY, parity)
        ]
        return sorted(found, key=lambda s: s.pair)

    def is_study_day(self, day: date) -> bool:
        if day < self.start or self.practice_on(day) is not None:
            return False
        if self.session and self.session[0] <= day:
            return False
        return not (self.holidays and self.holidays[0] <= day <= self.holidays[1])

    def day(self, day: date, with_cancelled: bool = False) -> list[Slot]:
        """Пары на день с учётом замен и практики (в дни практики пар нет, если не внесены замены)."""
        changed = self.changes.get(day)
        if changed is None:
            return [] if self.practice_on(day) is not None else self.planned(day)
        plan = {s.pair: s.subject_id for s in self.planned(day)}
        given = {c.pair: c.subject_id for c in changed if c.pair > 0}
        slots = []
        for pair in sorted(set(plan) | set(given)):
            if pair in given and given[pair] is not None:
                status = "plan" if plan.get(pair) == given[pair] else "changed"
                slots.append(Slot(pair, given[pair], status))
            elif with_cancelled and plan.get(pair) is not None:
                slots.append(Slot(pair, plan[pair], "cancelled"))
        return slots

    def end_bound(self) -> date:
        if self.session:
            return self.session[0] - timedelta(days=1)
        return self.start + timedelta(days=HORIZON_DAYS)

    def occurrences(self, sid: int) -> Iterator[tuple[date, int]]:
        """Все пары предмета за семестр: (дата, номер пары) по порядку."""
        day = self.start
        last = self.end_bound()
        while day <= last:
            if self.is_study_day(day) or day in self.changes:
                for slot in self.day(day):
                    if slot.subject_id == sid:
                        yield day, slot.pair
            day += timedelta(days=1)

    def is_past(self, day: date, pair: int, now: datetime) -> bool:
        if day != now.date():
            return day < now.date()
        if 1 <= pair <= len(self.bells):
            return self.bells[pair - 1][1] <= now.time()
        return False


@dataclass(slots=True)
class Progress:
    """Где предмет по расписанию: сколько пар прошло, последняя и следующая, когда закончится."""

    held: int
    planned: int  # всего пар по расписанию до сессии (или на HORIZON_DAYS дней)
    last: tuple[date, int] | None
    next: tuple[date, int] | None
    hours: int | None
    end: date | None  # пара, на которой наберутся все часы
    short_by: int = 0  # сколько часов не влезает в расписание до сессии

    @property
    def hours_done(self) -> int:
        return self.held * PAIR_HOURS

    @property
    def left_pairs(self) -> int | None:
        if self.hours is None:
            return None
        return max(0, -(-(self.hours - self.hours_done) // PAIR_HOURS))

    @property
    def finished(self) -> bool:
        return self.hours is not None and self.hours_done >= self.hours


def progress(table: Timetable, subject: Subject, now: datetime) -> Progress:
    held = 0
    planned = 0
    last = nxt = None
    end = None
    need = -(-subject.hours // PAIR_HOURS) if subject.hours else None
    for day, pair in table.occurrences(subject.id):
        planned += 1
        if need is not None and planned == need:
            end = day
        if table.is_past(day, pair, now):
            if need is None or held < need:
                held += 1
                last = (day, pair)
        elif nxt is None and (need is None or held < need):
            nxt = (day, pair)
    short_by = 0
    if need is not None and planned < need:
        short_by = (need - planned) * PAIR_HOURS
    return Progress(held, planned, last, nxt, subject.hours, end, short_by)


def week_of(day: date) -> tuple[date, date]:
    """Понедельник и воскресенье недели, в которую попадает день."""
    monday = day - timedelta(days=day.weekday())
    return monday, monday + timedelta(days=6)


def fmt_when(item: tuple[date, int] | None, today: date | None = None) -> str:
    if item is None:
        return "—"
    day, pair = item
    if today is not None:
        if day == today:
            return f"сегодня, {pair}-я пара"
        if day == today + timedelta(days=1):
            return f"завтра, {pair}-я пара"
        if day == today - timedelta(days=1):
            return f"вчера, {pair}-я пара"
    return f"{WEEKDAYS[day.weekday()].lower()} {day:%d.%m}, {pair}-я пара"
