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
    # (пара, неделя) → (ЛР/ПР, подгр.); у пары по подгруппам ключ (пара, неделя, предмет)
    kinds: dict[tuple[int, ...], tuple[str, int]] = field(default_factory=dict)
    titles: dict[tuple[int, int], str] = field(default_factory=dict)  # (пара, неделя) → факультатив (предмет 0)


LAB, PRAC = "lab", "prac"
KIND_LABEL = {LAB: "ЛР", PRAC: "ПР"}
KIND_ICON = {LAB: "🔬", PRAC: "🛠"}
# «Физика лр», «Физика лр2» (у 2-й подгруппы), «Физика (лаб)», «ОАиП пр 1п».
_KIND = re.compile(
    r"\s+[(\[]?\s*(лр|лаб\w*|пр|практ\w*)\.?\s*(?:([12])\s*(?:п|пг|подгр\w*)?\.?)?\s*[)\]]?\s*$", re.IGNORECASE
)


ELECTIVE = 0  # «предмет» факультатива в Parsed.entries: в расписании есть, оценок нет
ELECTIVE_ICON = "✨"
_ELECTIVE = re.compile(
    r"^(?:факультатив\w*(?:\s*[:\-–—]\s*|\s+)|(?:фак\.|ф\.?)(?:\s*:\s*|\s+))(?P<a>\S.*)$"
    r"|^(?P<b>\S.*?)\s*[(\[]\s*(?:ф|фак\w*\.?)\s*[)\]]$"
    r"|^(?P<c>факультатив)$",
    re.IGNORECASE,
)
MAX_TITLE = 40


def split_elective(name: str) -> str | None:
    """«ф Робототехника», «Факультатив: Робототехника», «Робототехника (ф)» → «Робототехника»."""
    m = _ELECTIVE.match(name.strip())
    if not m:
        return None
    title = (m.group("a") or m.group("b") or "Факультатив").strip()
    return title[:1].upper() + title[1:MAX_TITLE]


# «ТОЭ(1)», «Эл. приборы (2)», «Англ (1 подгр.)», «Англ 2п» — пара только у подгруппы (как на сайте колледжа).
_SUBGROUP_ONLY = re.compile(
    r"\s*(?:[(\[]\s*([12])\s*(?:п|пг|подгр\w*)?\.?\s*[)\]]|\s([12])\s*(?:п|пг|подгр\w*)\.?)\s*$", re.I
)


def split_kind(name: str) -> tuple[str, str, int]:
    """«Физика лр2» → («Физика», "lab", 2); «ТОЭ(1)» → («ТОЭ», "", 1)."""
    m = _KIND.search(name)
    if not m or not name[: m.start()].strip():
        g = _SUBGROUP_ONLY.search(name)
        if g and name[: g.start()].strip():
            return name[: g.start()].strip(), "", int(g.group(1) or g.group(2))
        return name, "", 0
    kind = LAB if m.group(1).lower().startswith("л") else PRAC
    return name[: m.start()].strip(), kind, int(m.group(2) or 0)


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
        # «Физика лр1 / Химия лр2» — не числитель/знаменатель, а подгруппы: каждую неделю, у каждой своё.
        # Один предмет («Физика лр1 / Физика лр2») — подгруппы чередуются по неделям, это числитель/знаменатель.
        split = [split_kind(h) for h in halves] if len(halves) == 2 else []
        by_subgroup = (
            len(split) == 2
            and all(s[2] for s in split)
            and split[0][2] != split[1][2]
            and split[0][0].lower() != split[1][0].lower()
        )
        if by_subgroup:
            if any(p == pair for p, _ in taken):
                result.problems.append(f"{pair}-я пара указана дважды")
                pair += 1
                continue
            parities = (EVERY, EVERY)
        seen_sids: set[int] = set()
        for parity, name in zip(parities, halves, strict=False):
            if not name or name.lower() in _EMPTY:
                continue
            key = (pair, parity)
            elective = split_elective(name)
            if elective is not None:
                kind, subgroup, sid = "", 0, ELECTIVE
            else:
                name, kind, subgroup = split_kind(name)
                subject, problem = _find(name, subjects)
                if subject is None:
                    result.problems.append(problem or f"«{name}»")
                    continue
                sid = subject.id
            if by_subgroup:
                if sid in seen_sids:  # «Физика лр1 / Физика лр2» — у всей группы, просто по половинкам
                    result.kinds[(pair, EVERY, sid)] = (kind, 0)
                    continue
                seen_sids.add(sid)
                result.kinds[(pair, EVERY, sid)] = (kind, subgroup)
                result.entries.append((pair, EVERY, sid))
                continue
            if kind or subgroup:
                result.kinds[key] = (kind, subgroup)
            clash = any(p == pair for p, _ in taken) if parity == EVERY else (pair, EVERY) in taken
            if key in taken or clash:
                result.problems.append(f"{pair}-я пара указана дважды")
                continue
            taken.add(key)
            if elective is not None:
                result.titles[key] = elective
            result.entries.append((pair, parity, sid))
        if by_subgroup:
            taken.add((pair, EVERY))
        pair += 1
    return result


def change_entries(parsed: Parsed) -> list[tuple[int, int | None, str, str, int]]:
    """Замены из разобранного текста для repo.set_change: (пара, предмет, название, ЛР/ПР, подгруппа).

    Раньше брали только (пара, предмет) — замена «физика лр» становилась обычной парой
    (часы ЛР не шли), а факультатив по замене пропадал совсем."""
    out: list[tuple[int, int | None, str, str, int]] = []
    for pair, parity, sid in parsed.entries:
        kind, subgroup = parsed.kinds.get((pair, parity, sid)) or parsed.kinds.get((pair, parity)) or ("", 0)
        title = parsed.titles.get((pair, parity), "") if sid == ELECTIVE else ""
        out.append((pair, sid or None, title, kind, subgroup))
    return out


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


@dataclass(frozen=True, slots=True)
class Bell:
    """Пара по звонкам: с start до end; если внутри перемена — первый час до brk[0], второй с brk[1]."""

    start: time
    end: time
    brk: tuple[time, time] | None = None

    def text(self) -> str:
        if self.brk:
            return f"{self.start:%H:%M}-{self.brk[0]:%H:%M}/{self.brk[1]:%H:%M}-{self.end:%H:%M}"
        return f"{self.start:%H:%M}-{self.end:%H:%M}"

    def as_dict(self) -> dict[str, str | None]:
        """Для приложения: a — начало, b — конец, x и y — перемена внутри пары (или None)."""
        return {
            "a": f"{self.start:%H:%M}",
            "b": f"{self.end:%H:%M}",
            "x": f"{self.brk[0]:%H:%M}" if self.brk else None,
            "y": f"{self.brk[1]:%H:%M}" if self.brk else None,
        }


def _range(m: re.Match) -> tuple[time, time] | None:
    h1, m1, h2, m2 = (int(x) for x in m.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        return None
    start, end = time(h1, m1), time(h2, m2)
    return (start, end) if start < end else None


# Звонки словами, как их пишут в колледже: «I пара: начало первого урока 8:30, конец первого урока 9:15,
# начало второго урока 9:20, …». Номер пары — римский или обычный («II пара», «2 пара», «2-я пара», «Пара 2»).
_CLOCK = re.compile(r"(?<![\d:.])(\d{1,2})[ \t]*[:.][ \t]*([0-5]\d)(?![\d])")
_PAIR_NO = r"(?:viii|vii|vi|iv|v|iii|ii|i|[1-8])"
_PAIR_MARK = re.compile(
    rf"(?<![\w]){_PAIR_NO}[ \t]*(?:-?[ао]?я)?[ \t]*[-–.)]?[ \t]*пар[аыу]?(?![\w])"
    rf"|(?<![\w])пар[аы][ \t]*№?[ \t]*{_PAIR_NO}(?![\w:.])",
    re.I,
)


def _parse_bell_words(text: str) -> list[Bell] | None:
    """Звонки, где у каждой пары свой заголовок («I пара», «2 пара»). None — если формат не этот."""
    text = text.replace("І", "I").replace("і", "i")  # белорусская «І» вместо латинской
    marks = list(_PAIR_MARK.finditer(text))
    if not marks:
        return None
    cuts = [0, *(m.start() for m in marks), len(text)]
    chunks = [text[a:b] for a, b in zip(cuts, cuts[1:], strict=False)]
    # заголовок перед временем («I пара 8:30…») или после него («8:30-10:00 — 1 пара»)
    for i, m in enumerate(marks):
        chunks[i + 1] = chunks[i + 1][m.end() - m.start() :]
    first, last = bool(_CLOCK.search(chunks[0])), bool(_CLOCK.search(chunks[-1]))
    if first and last:
        return None
    blocks = chunks[:-1] if first else chunks[1:]
    bells: list[Bell] = []
    for block in blocks:
        times = []
        for m in _CLOCK.finditer(block):
            hour, minute = int(m.group(1)), int(m.group(2))
            if hour > 23:
                return None
            times.append(time(hour, minute))
        times.sort()  # «8:30–10:05 (перемена 9:15–9:20)» — тоже понятно
        if len(times) == 2 and times[0] < times[1]:
            bell = Bell(times[0], times[1])
        elif len(times) == 4 and times[0] < times[1] <= times[2] < times[3]:
            bell = Bell(times[0], times[3], (times[1], times[2]))
        else:
            return None
        if bells and bell.start < bells[-1].end:
            return None
        bells.append(bell)
    return bells if 0 < len(bells) <= MAX_PAIRS else None


def parse_bell_list(text: str) -> list[Bell] | None:
    """«8:30-10:00, 10:10-11:40» или с переменой внутри пары: «8:30-9:15/9:20-10:05, …».

    Пары — через запятую или с новой строки; два часа одной пары — через «/».
    Понимает и словами: «I пара: начало первого урока 8:30, конец 9:15, начало второго 9:20, конец 10:05».
    None — если не понял или время идёт не по порядку.
    """
    words = _parse_bell_words(text)
    if words is not None:
        return words
    bells: list[Bell] = []
    for token in re.split(r"[,;\n]+", text):
        halves = [list(_RANGE.finditer(h)) for h in token.split("/")]
        if len(halves) == 2 and all(len(h) == 1 for h in halves):
            first, second = _range(halves[0][0]), _range(halves[1][0])
            if first is None or second is None or second[0] < first[1]:
                return None
            items = [Bell(first[0], second[1], (first[1], second[0]))]
        else:
            items = []
            for m in _RANGE.finditer(token):
                r = _range(m)
                if r is None:
                    return None
                items.append(Bell(*r))
        for bell in items:
            if bells and bell.start < bells[-1].end:
                return None
            bells.append(bell)
    return bells if 0 < len(bells) <= MAX_PAIRS else None


def parse_bells(text: str) -> list[tuple[time, time]] | None:
    """«8:30-10:00, 10:10-11:40, …» → время пар (начало и конец). None — если не понял."""
    found = parse_bell_list(text)
    return [(b.start, b.end) for b in found] if found else None


def bells_to_text(bells: Sequence[Bell | tuple[time, time]]) -> str:
    return ",".join(b.text() if isinstance(b, Bell) else f"{b[0]:%H:%M}-{b[1]:%H:%M}" for b in bells)


def load_bell_list(value: str | None) -> tuple[Bell, ...]:
    parsed = parse_bell_list(value or "")
    return tuple(parsed) if parsed else tuple(Bell(a, b) for a, b in DEFAULT_BELLS)


def load_bells(value: str | None) -> tuple[tuple[time, time], ...]:
    return tuple((b.start, b.end) for b in load_bell_list(value))


# Классный / кураторский / информационный час идёт один урок, а не всю пару.
_HALF_BY_DEFAULT = re.compile(r"(?<![а-яё])час(?![а-яё])", re.I)


def load_halves(value: str | None) -> dict[str, bool]:
    """Какие факультативы «полпары»: {название в нижнем регистре: да/нет} — то, что человек переключил."""
    import json

    try:
        data = json.loads(value) if value else {}
    except ValueError:
        return {}
    return {str(k): bool(v) for k, v in data.items()} if isinstance(data, dict) else {}


def dump_halves(halves: dict[str, bool]) -> str | None:
    import json

    return json.dumps(halves, ensure_ascii=False, sort_keys=True) if halves else None


def half_key(title: str) -> str:
    return " ".join(title.lower().replace("ё", "е").split())


def is_half_title(title: str, halves: dict[str, bool]) -> bool:
    key = half_key(title)
    return halves.get(key, bool(_HALF_BY_DEFAULT.search(key)))


def half_span(bell: Bell) -> tuple[time, time]:
    """Первый урок пары: до перемены внутри пары, а если её нет — первая половина."""
    if bell.brk:
        return bell.start, bell.brk[0]
    a = bell.start.hour * 60 + bell.start.minute
    b = bell.end.hour * 60 + bell.end.minute
    m = a + (b - a) // 2
    return bell.start, time(m // 60, m % 60)


def fmt_bell(bells: Sequence[tuple[time, time]], pair: int) -> str:
    if 1 <= pair <= len(bells):
        a, b = bells[pair - 1]
        return f"{a:%H:%M}–{b:%H:%M}"
    return "—"


_HOURS_LINE = re.compile(r"^(.*?)[\s:=\-–—]+(\d{1,4}(?:\s*/\s*\d{1,4})?|-)\s*(?:ч|час\w*)?\.?$", re.IGNORECASE)


def _hours_value(token: str) -> tuple[int | None, int | None] | None:
    """«72» → (72, None), «72/16» → (72, 16): из 72 часов 16 — на ЛР и ПР. None — слишком много."""
    total, _, labs = token.partition("/")
    hours, lab = int(total), int(labs) if labs else None
    if hours > MAX_HOURS or (lab is not None and lab > hours):
        return None
    return hours or None, lab


def parse_hours(text: str, subjects: Sequence[Subject]) -> tuple[dict[int, tuple[int | None, int | None]], list[str]]:
    """Часы: «72 54 - 36» по порядку или «Матан 72» ⏎ «Физика 54/16» (из них 16 на ЛР и ПР). 0 — стереть."""
    result: dict[int, tuple[int | None, int | None]] = {}
    problems: list[str] = []
    if not re.search(r"[^\W\d_]", text):
        tokens = re.findall(r"\d+(?:\s*/\s*\d+)?|-", text)
        if len(tokens) > len(subjects):
            problems.append(f"чисел больше, чем предметов ({len(subjects)})")
        for subject, token in zip(subjects, tokens, strict=False):
            if token == "-":
                continue
            value = _hours_value(token.replace(" ", ""))
            if value is None:
                problems.append(f"{token} — так не бывает (часов слишком много или ЛР больше всего)")
                continue
            result[subject.id] = value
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
        value = _hours_value(m.group(2).replace(" ", ""))
        if value is None:
            problems.append(f"«{part[:30]}» — так не бывает (часов слишком много или ЛР больше всего)")
            continue
        result[subject.id] = value
    return result, problems


# ---------------------------------------------------------------- расписание на семестр


@dataclass(slots=True)
class Slot:
    pair: int
    subject_id: int | None
    status: str  # "plan" — по расписанию, "changed" — замена, "cancelled" — пару убрали
    kind: str = ""  # lab / prac — лабораторная или практическая
    subgroup: int = 0
    title: str = ""  # факультатив: subject_id None, название здесь
    room: str = ""  # аудитория — если её знают (из файла расписания или замен)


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
    subgroup: int = 0  # моя подгруппа: пары другой подгруппы не показываем и не считаем
    bell_list: Sequence[Bell] = ()  # звонки с переменами внутри пары (для «полпары»)
    halves: dict[str, bool] = field(default_factory=dict)  # факультативы «полпары», что переключили

    def is_half(self, s: Slot) -> bool:
        """Факультатив идёт полпары (один урок)?"""
        return s.subject_id is None and bool(s.title) and is_half_title(s.title, self.halves)

    def slot_bell(self, s: Slot) -> tuple[time, time] | None:
        if not 1 <= s.pair <= len(self.bells):
            return None
        a, b = self.bells[s.pair - 1]
        if not self.is_half(s):
            return a, b
        bell = self.bell_list[s.pair - 1] if s.pair <= len(self.bell_list) else Bell(a, b)
        return half_span(bell)

    def slot_time(self, s: Slot) -> str:
        span = self.slot_bell(s)
        return f"{span[0]:%H:%M}–{span[1]:%H:%M}" if span else "—"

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
            Slot(x.pair, x.subject_id, "plan", x.kind, x.subgroup, x.title, x.room or "")
            for x in self.lessons
            if x.weekday == day.weekday()
            and x.parity in (EVERY, parity)
            and not (self.subgroup and x.subgroup and x.subgroup != self.subgroup)
        ]
        unique: dict[tuple, Slot] = {}
        for s in found:  # один и тот же предмет в одной паре — одна пара (и одни часы)
            unique.setdefault((s.pair, s.subject_id, s.title), s)
        return sorted(unique.values(), key=lambda s: s.pair)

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
        planned = {s.pair: s for s in self.planned(day)}
        # Замена только у другой подгруппы — у меня этой пары нет (и часы мне не идут).
        others = {c.pair for c in changed if self.subgroup and c.subgroup and c.subgroup != self.subgroup}
        for pair in others:
            planned.pop(pair, None)
        given = {
            c.pair: c for c in changed if c.pair > 0 and (c.subject_id is not None or c.title) and c.pair not in others
        }
        slots = []
        for pair in sorted(set(planned) | set(given)):
            if pair in given:
                c = given[pair]
                old = planned.get(pair)
                same = old is not None and (old.subject_id, old.title if old.subject_id is None else "") == (
                    c.subject_id,
                    c.title if c.subject_id is None else "",
                )
                kind = c.kind or (old.kind if same and old else "")
                sub = c.subgroup or (old.subgroup if same and old else 0)
                title = c.title if c.subject_id is None else ""
                # Та же пара, но теперь только у подгруппы (или стала ЛР/ПР) — это тоже замена.
                regrouped = same and old is not None and bool(c.subgroup) and c.subgroup != old.subgroup
                status = "plan" if same and not regrouped else "changed"
                room = c.room or (old.room if same and old else "")  # замена без кабинета — кабинет прежний
                slots.append(Slot(pair, c.subject_id, status, kind, sub, title, room))
            elif with_cancelled and pair in planned:
                old = planned[pair]
                slots.append(Slot(pair, old.subject_id, "cancelled", old.kind, old.subgroup, old.title))
        return slots

    def end_bound(self) -> date:
        if self.session:
            return self.session[0] - timedelta(days=1)
        return self.start + timedelta(days=HORIZON_DAYS)

    def occurrences(self, sid: int) -> Iterator[tuple[date, Slot]]:
        """Все пары предмета за семестр: (дата, пара) по порядку."""
        day = self.start
        last = self.end_bound()
        while day <= last:
            if self.is_study_day(day) or day in self.changes:
                for slot in self.day(day):
                    if slot.subject_id == sid:
                        yield day, slot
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
    lab_held: int = 0  # прошло пар ЛР/ПР (если в расписании они отмечены)
    lab_planned: int = 0
    lab_hours: int | None = None
    works: int = 0  # записано работ (ЛР + ПР): каждая — пара, которая уже была
    hours_adj: int = 0  # ручная поправка, ч
    lab_adj: int = 0
    chg_plus: int = 0  # прошедшие часы, которые добавили замены
    chg_minus: int = 0  # прошедшие часы, которые замены убрали (пару отменили или поставили другую)

    @property
    def hours_done(self) -> int:
        return max(0, self.held * PAIR_HOURS + self.hours_adj)

    @property
    def lab_done(self) -> int:
        """Часы ЛР и ПР: по меткам в расписании или по записанным работам — что больше, плюс поправка.

        Больше, чем по плану, не бывает: метка «пр» стоит каждую неделю, а часы на ЛР/ПР кончаются раньше.
        """
        done = max(0, max(self.lab_held, self.works) * PAIR_HOURS + self.lab_adj)
        return min(done, self.lab_hours) if self.lab_hours else done

    @property
    def has_lab(self) -> bool:
        return bool(self.lab_planned or self.lab_hours or self.works or self.lab_adj)

    @property
    def left_pairs(self) -> int | None:
        if self.hours is None:
            return None
        return max(0, -(-(self.hours - self.hours_done) // PAIR_HOURS))

    @property
    def finished(self) -> bool:
        return self.hours is not None and self.hours_done >= self.hours


def progress(table: Timetable, subject: Subject, now: datetime, works: int = 0) -> Progress:
    held = 0
    planned = 0
    last = nxt = None
    end = None
    need = -(-subject.hours // PAIR_HOURS) if subject.hours else None
    lab_held = lab_planned = 0
    for day, slot in table.occurrences(subject.id):
        pair = slot.pair
        planned += 1
        if slot.kind:
            lab_planned += 1
            if table.is_past(day, pair, now):
                lab_held += 1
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
    adj = subject.hours_adj or 0
    if need is not None and adj:
        # С поправкой часы могут закончиться раньше или позже — пересчитаем, где именно.
        target = need - (-(-adj // PAIR_HOURS) if adj > 0 else -((-adj) // PAIR_HOURS))
        end = next((day for n, (day, _) in enumerate(table.occurrences(subject.id), 1) if n == target), None)
        short_by = max(0, (target - planned) * PAIR_HOURS) if target > 0 else 0
    plus, minus = _changes_effect(table, subject.id, now)
    return Progress(
        held, planned, last, nxt, subject.hours, end, short_by, lab_held, lab_planned, subject.lab_hours,
        works, adj, subject.lab_adj or 0, plus * PAIR_HOURS, minus * PAIR_HOURS,
    )  # fmt: skip


def _changes_effect(table: Timetable, sid: int, now: datetime) -> tuple[int, int]:
    """Сколько прошедших пар предмета замены добавили и сколько убрали — видно, откуда «лишние» часы."""
    plus = minus = 0
    for day in table.changes:
        if day > now.date() or day < table.start or day > table.end_bound():
            continue
        planned = {s.pair for s in table.planned(day) if s.subject_id == sid}
        actual = {s.pair for s in table.day(day) if s.subject_id == sid}
        if table.practice_on(day) is not None:
            planned = set()
        plus += sum(1 for p in actual - planned if table.is_past(day, p, now))
        minus += sum(1 for p in planned - actual if table.is_past(day, p, now))
    return plus, minus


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


def slot_name(names: dict[int, str], subject_id: int | None, title: str = "") -> str:
    """Как подписать пару: предмет по названию, факультатив — своим названием."""
    if subject_id is None and title:
        return f"{title} {ELECTIVE_ICON}"
    return names.get(subject_id or 0, "?")
