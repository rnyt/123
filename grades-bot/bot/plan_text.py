"""Расписание в тексте: строка «сегодня» в меню и строки о парах и часах в карточке предмета.

Без кнопок и без импорта screens — чтобы главное меню и карточка предмета могли это использовать.
"""

from __future__ import annotations

import html
from collections.abc import Sequence
from datetime import date, datetime, timedelta

from . import clock
from .dates import fmt_day, to_date
from .logic import DAY_FORMS, display_name, local_dt, plural, truncate
from .models import PRACTICE_LABEL, Subject, User
from .schedule import (
    EVEN,
    EVERY,
    KIND_ICON,
    KIND_LABEL,
    ODD,
    PAIR_HOURS,
    PARITY_LABEL,
    WEEKDAYS,
    Progress,
    Timetable,
    fmt_when,
    progress,
    slot_name,
    week_of,
)


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


PAIR_FORMS = ("пара", "пары", "пар")
HOUR_FORMS = ("час", "часа", "часов")
WORK_FORMS = ("работа", "работы", "работ")


def label(s: Subject, limit: int = 22) -> str:
    return truncate(s.short or display_name(s.name), limit)


def typed(s: Subject) -> str:
    """Как предмет удобно набирать в примерах: сокращение или первое слово («Высшая»)."""
    return s.short or truncate(display_name(s.name).split()[0], 20)


def practice_phase(s: Subject, today: date) -> str:
    """«идёт: день 5 из 27, до 28.03» / «начнётся 02.03 (через 3 дня)» / «закончилась 28.03»."""
    start, end = to_date(s.practice_start), to_date(s.practice_end)
    if start is None or end is None:
        return "даты не указаны"
    if today < start:
        return f"начнётся {fmt_day(start)} (через {plural((start - today).days, DAY_FORMS)})"
    if today > end:
        return f"закончилась {fmt_day(end)}"
    return f"идёт: день {(today - start).days + 1} из {(end - start).days + 1}, до {fmt_day(end)}"


def practice_kind(s: Subject) -> str:
    return PRACTICE_LABEL.get(s.practice or "", "Практика")


def uses_parity(table: Timetable) -> bool:
    return any(x.parity != EVERY for x in table.lessons)


def week_title(table: Timetable, day: date) -> str:
    """«Неделя 30.11–06.12 — знаменатель (низ)»."""
    monday, sunday = week_of(day)
    return f"Неделя {monday:%d.%m}–{sunday:%d.%m} — <b>{PARITY_LABEL[table.week_parity(day)]}</b>"


def now_local(user: User) -> datetime:
    return local_dt(clock.now(), user.tz)


def day_title(day: date, today: date) -> str:
    base = f"{WEEKDAYS[day.weekday()]}, {day:%d.%m}"
    if day == today:
        return base + " — сегодня"
    if day == today + timedelta(days=1):
        return base + " — завтра"
    if day == today - timedelta(days=1):
        return base + " — вчера"
    return base


def week_example(subjects: Sequence[Subject]) -> str:
    names = [typed(s) for s in subjects[:4]] or ["Матан", "Физика", "ТОЭ"]
    a = names[0]
    b = names[1 % len(names)]
    c = names[2 % len(names)]
    return f"Пн: {a}, {b}, -, {c}\nВт: {b}/{c}, {a}"


def _names(subjects: Sequence[Subject]) -> dict[int, str]:
    return {s.id: display_name(s.name) for s in subjects}


def _short_names(subjects: Sequence[Subject]) -> dict[int, str]:
    return {s.id: label(s, 22) for s in subjects}


# ---------------------------------------------------------------- главное меню: строка «сегодня»


def today_line(table: Timetable | None, subjects: Sequence[Subject], user: User) -> str | None:
    """«🏫 Сегодня: Матан, Физика» — или ближайший день с парами, если на сегодня всё."""
    if table is None:
        return None
    now = now_local(user)
    names = _short_names(subjects)
    practice = table.practice_on(now.date())
    if practice is not None and now.date() not in table.changes:
        title = esc(_names(subjects).get(practice[2], "Практика"))
        return f"🏭 Сейчас практика: {title} (до {fmt_day(practice[1])}) — пар нет"
    if not table.lessons:
        return None
    for shift in range(0, 8):
        day = now.date() + timedelta(days=shift)
        if not table.is_study_day(day) and day not in table.changes:
            continue
        slots = [s for s in table.day(day) if not (shift == 0 and table.is_past(day, s.pair, now))]
        if not slots:
            continue
        when = "Сегодня" if shift == 0 else "Завтра" if shift == 1 else f"{WEEKDAYS[day.weekday()]} {day:%d.%m}"
        if uses_parity(table):
            when += f", {PARITY_LABEL[table.week_parity(day)]}"
        items = [f"{s.pair}. {esc(slot_name(names, s.subject_id, s.title))}" for s in slots]
        return f"🏫 {when}: " + " · ".join(items)
    return None


# ---------------------------------------------------------------- карточка предмета


def subject_plan_lines(table: Timetable | None, subject: Subject, user: User, works: int = 0) -> list[str]:
    if table is None or subject.practice:
        return []
    has_lessons = any(x.subject_id == subject.id for x in table.lessons)
    if not has_lessons and not any(c.subject_id == subject.id for cs in table.changes.values() for c in cs):
        if subject.hours:
            return [f"⏱ По плану {plural(subject.hours, HOUR_FORMS)} · добавь предмет в 🗓 Расписание — посчитаю пары"]
        return []
    now = now_local(user)
    p = progress(table, subject, now, works)
    return progress_lines(p, now.date(), weekly_line(table, subject))


def weekly_line(table: Timetable, subject: Subject) -> str | None:
    items = []
    for x in sorted((x for x in table.lessons if x.subject_id == subject.id), key=lambda x: (x.weekday, x.pair)):
        suffix = {ODD: " (числ.)", EVEN: " (знам.)"}.get(x.parity, "")
        if x.kind:
            suffix += f" {KIND_ICON[x.kind]} {KIND_LABEL[x.kind]}" + (f" {x.subgroup} подгр." if x.subgroup else "")
        items.append(f"{WEEKDAYS[x.weekday].lower()} {x.pair}-я{suffix}")
    return "🗓 Пары: " + ", ".join(items) if items else None


def progress_lines(p: Progress, today: date, weekly: str | None) -> list[str]:
    lines = [weekly] if weekly else []
    if p.hours:
        if p.finished:
            lines.append(f"⏱ Все {plural(p.hours, HOUR_FORMS)} уже прошли (примерно)")
        else:
            lines.append(f"⏱ Прошло ~{p.hours_done} из {p.hours} ч · осталось ~{plural(p.left_pairs or 0, PAIR_FORMS)}")
    else:
        lines.append(f"⏱ Прошло ~{plural(p.held, PAIR_FORMS)} ({p.hours_done} ч) · часы по плану можно указать в ⚙️")
    if p.has_lab and p.lab_hours and p.lab_done >= p.lab_hours:
        lines.append(f"🔬 Все {p.lab_hours} ч ЛР и ПР уже прошли (примерно)")
    elif p.lab_planned or p.works or p.lab_adj:
        lab = f"🔬 ЛР и ПР: прошло ~{p.lab_done} ч"
        if p.lab_hours:
            left = max(p.lab_hours - p.lab_done, 0)
            lab += f" из {p.lab_hours} · осталось ~{plural(-(-left // PAIR_HOURS), WORK_FORMS)} по {PAIR_HOURS} ч"
        lines.append(lab)
    elif p.lab_hours:
        works = plural(-(-p.lab_hours // PAIR_HOURS), WORK_FORMS)
        lines.append(f"🔬 ЛР и ПР по плану: {p.lab_hours} ч ≈ {works} по {PAIR_HOURS} ч")
    when = [f"была {fmt_when(p.last, today)}"] if p.last else []
    if p.next and not p.finished:
        when.append(f"следующая {fmt_when(p.next, today)}")
    if when:
        joined = " · ".join(when)
        lines.append("📍 " + joined[:1].upper() + joined[1:])
    if p.hours and not p.finished:
        if p.end is not None:
            lines.append(f"🏁 Закончится примерно {fmt_day(p.end)} ({WEEKDAYS[p.end.weekday()].lower()})")
        elif p.short_by:
            lines.append(
                f"⚠️ До сессии по расписанию не хватает ~{plural(p.short_by, HOUR_FORMS)} — проверь часы или пары"
            )
    return lines
