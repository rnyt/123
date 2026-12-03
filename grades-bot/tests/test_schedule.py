"""Расписание: разбор текста, числитель/знаменатель, замены, подсчёт часов и сценарии в боте."""

from __future__ import annotations

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import aiosqlite

from bot.db import MIGRATIONS, migrate
from bot.models import Change, Lesson, Subject
from bot.schedule import (
    EVEN,
    EVERY,
    ODD,
    Timetable,
    default_start,
    parse_bells,
    parse_day,
    parse_hours,
    parse_week,
    progress,
)
from tests.conftest import onboard
from tests.harness import Client

MINSK = ZoneInfo("Europe/Minsk")


def subj(sid: int, name: str, short: str | None = None, hours: int | None = None) -> Subject:
    return Subject(
        id=sid, user_id=1, semester_id=1, name=name, short=short, okr_count=1, position=sid, created_at=0,
        control="none", exam_grade=None, credit=None, project=False, project_grade=None, general=False, hours=hours,
    )  # fmt: skip


SUBJECTS = [
    subj(1, "Высшая математика"),
    subj(2, "Физика"),
    subj(3, "Теоретические основы электротехники", "ТОЭ"),
    subj(4, "Английский язык"),
]


def lesson(sid: int, wd: int, pair: int, parity: int = EVERY) -> Lesson:
    return Lesson(id=0, subject_id=sid, weekday=wd, pair=pair, parity=parity)


# ---------------------------------------------------------------- разбор


def test_parse_day_order_gaps_parity_and_numbers() -> None:
    p = parse_day("матан, -, физ/тоэ\n5 англ", SUBJECTS)
    assert p.problems == []
    assert p.entries == [(1, EVERY, 1), (3, ODD, 2), (3, EVEN, 3), (5, EVERY, 4)]
    only_even = parse_day("-/ТОЭ, 2. Физика", SUBJECTS)
    assert only_even.entries == [(1, EVEN, 3), (2, EVERY, 2)]


def test_parse_day_reports_unknown_and_duplicates() -> None:
    p = parse_day("матан, химия, 1 физ", SUBJECTS)
    assert p.entries == [(1, EVERY, 1)]
    assert any("химия" in x for x in p.problems) and any("дважды" in x for x in p.problems)
    assert parse_day("физ/тоэ", SUBJECTS, allow_parity=False).entries == []


def test_parse_week_inline_and_block_styles() -> None:
    days, problems = parse_week("Пн: матан, физ\nвторник\nТОЭ\n-\nангл\nСр - физ", SUBJECTS)
    assert problems == []
    assert days[0].entries == [(1, EVERY, 1), (2, EVERY, 2)]
    assert days[1].entries == [(1, EVERY, 3), (3, EVERY, 4)]
    assert days[2].entries == [(1, EVERY, 2)]
    _, problems = parse_week("матан, физ", SUBJECTS)
    assert problems and "сначала напиши день" in problems[0]


def test_parse_bells_and_hours() -> None:
    assert parse_bells("8:00-9:30, 9:40–11:10") == [(time(8, 0), time(9, 30)), (time(9, 40), time(11, 10))]
    assert parse_bells("9:40-11:10, 8:00-9:30") is None  # не по порядку
    assert parse_bells("пары с утра") is None
    hours, problems = parse_hours("72 54 - 0", SUBJECTS)
    assert hours == {1: 72, 2: 54, 4: None} and problems == []
    hours, problems = parse_hours("Матан 72\nТОЭ: 90 ч\nхимия 10", SUBJECTS)
    assert hours == {1: 72, 3: 90} and any("химия" in x for x in problems)


def test_default_start() -> None:
    assert default_start(1, date(2026, 11, 11)) == date(2026, 9, 1)
    assert default_start(1, date(2027, 1, 10)) == date(2026, 9, 1)
    assert default_start(2, date(2027, 1, 20), date(2027, 2, 8)) == date(2027, 2, 9)
    assert default_start(2, date(2026, 12, 25)) == date(2027, 2, 1)


# ---------------------------------------------------------------- неделя, замены, часы


def table(**kw) -> Timetable:
    base = dict(
        lessons=[lesson(1, 0, 1), lesson(1, 2, 2), lesson(2, 0, 2, ODD), lesson(3, 0, 2, EVEN)],
        changes={},
        start=date(2026, 9, 1),
    )
    base.update(kw)
    return Timetable(**base)


def test_week_parity_and_flip() -> None:
    t = table()
    assert t.week_parity(date(2026, 9, 1)) == ODD  # первая неделя — числитель
    assert t.week_parity(date(2026, 9, 7)) == EVEN
    assert [s.subject_id for s in t.day(date(2026, 9, 7))] == [1, 3]
    assert [s.subject_id for s in t.day(date(2026, 9, 14))] == [1, 2]
    assert table(flip=True).week_parity(date(2026, 9, 1)) == EVEN


def test_changes_replace_the_day() -> None:
    day = date(2026, 11, 16)  # понедельник
    changes = [Change(0, day.isoformat(), 0, None), Change(0, day.isoformat(), 1, 4)]
    t = table(changes=Timetable.group_changes(changes))
    slots = t.day(day, with_cancelled=True)
    assert [(s.pair, s.subject_id, s.status) for s in slots] == [(1, 4, "changed"), (2, 3, "cancelled")]
    assert [s.subject_id for s in t.day(day)] == [4]


def test_progress_counts_pairs_hours_and_end() -> None:
    now = datetime(2026, 11, 11, 15, 0, tzinfo=MINSK)  # среда, 2-я пара уже прошла
    p = progress(table(), subj(1, "Матан", hours=72), now)
    assert p.held == 21 and p.hours_done == 42 and p.left_pairs == 15
    assert p.last == (date(2026, 11, 11), 2) and p.next == (date(2026, 11, 16), 1)
    assert p.end == date(2027, 1, 4) and p.short_by == 0
    # Сессия с 22.12 — до неё влезает 32 пары из 36.
    with_session = table(session=(date(2026, 12, 22), date(2027, 1, 14)))
    p = progress(with_session, subj(1, "Матан", hours=72), now)
    assert p.end is None and p.short_by == 8
    # Утром в среду пара ещё не прошла.
    p = progress(table(), subj(1, "Матан", hours=72), datetime(2026, 11, 11, 9, 0, tzinfo=MINSK))
    assert p.held == 20 and p.next == (date(2026, 11, 11), 2)


def test_progress_stops_when_hours_done() -> None:
    now = datetime(2026, 11, 11, 15, 0, tzinfo=MINSK)
    p = progress(table(), subj(1, "Матан", hours=20), now)
    assert p.finished and p.held == 10 and p.next is None and p.end == date(2026, 10, 5)


# ---------------------------------------------------------------- база: миграция старой базы


async def test_old_semesters_keep_old_flow_after_migration() -> None:
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    for number, script in enumerate(MIGRATIONS[:3], start=1):
        await db.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
    await db.execute("INSERT INTO users (id, created_at) VALUES (1, 0)")
    await db.execute("INSERT INTO semesters (user_id, title, created_at) VALUES (1, 'x', 0)")
    await db.commit()
    await migrate(db)
    async with db.execute("SELECT plan, week_flip, study_start FROM semesters") as cur:
        row = await cur.fetchone()
    assert tuple(row) == (0, 0, None)
    await db.close()


# ---------------------------------------------------------------- сценарии в боте


WEEK = "Пн: матан, физ/программирование\nСр: -, матан, англ\nЧт: физ"


async def test_new_user_fills_hours_and_schedule_while_onboarding(env) -> None:
    c: Client = env.client
    await onboard(c, hours="72 54 - 36", schedule=WEEK)
    assert "Готово!" in c.text
    assert "🏫 Завтра: 1. Физика" in c.text  # среда 15:00 — сегодняшние пары уже прошли
    await c.send("матан")
    text = c.text
    assert "🗓 Пары: пн 1-я, ср 2-я" in text
    assert "⏱ Прошло ~42 из 72 ч · осталось ~15 пар" in text
    assert "📍 Была сегодня, 2-я пара · следующая пн 16.11, 1-я пара" in text
    assert "🏁 Закончится примерно 04.01" in text


async def test_schedule_steps_show_problems_and_can_be_skipped(env) -> None:
    c: Client = env.client
    await onboard(c)  # всё пропустили
    assert "Готово!" in c.text and "🏫 Сегодня" not in c.text
    await c.press("🗓 Расписание")
    assert "Расписания пока нет" in c.text
    await c.press("Заполнить расписание")
    await c.send("матан, физ")
    assert "Начни с дня недели" in c.text
    await c.send("Пн: матан, химия")
    assert "Пн — 1 пара" in c.text and "«химия» — нет такого предмета" in c.text


async def test_schedule_menu_day_week_weekday_and_flip(env) -> None:
    c: Client = env.client
    await onboard(c, schedule=WEEK)
    await c.press("🗓 Расписание")
    assert "Ср, 11.11 — сегодня" in c.text and "2. 10:10–11:40 · Высшая математика" in c.text
    assert "Неделя: <b>числитель</b>" in c.text
    await c.press("◀️")
    await c.press("◀️")
    assert "Пн, 09.11" in c.text and "2. 10:10–11:40 · Физика" in c.text
    await c.press("📅 Вся неделя")
    assert "<b>Пн</b>: 1. Высшая математика · 2. Физика / Программирование" in c.text
    await c.press("🔀")
    assert "Эта неделя — <b>знаменатель</b>" in c.text
    await c.press("Изменить")
    await c.press("Чт")
    assert "Четверг" in c.text and "1. Физика" in c.text
    await c.send("англ, тоэ")
    assert "Чт: 1 пара" in c.text and "«тоэ» — нет такого предмета" in c.text
    await c.press("Пт")
    await c.send("Ср: матан")  # несколько дней сразу можно и с экрана одного дня
    assert "Сохранил: Ср — 1 пара" in c.text and "<b>Ср</b>: 1. Высшая математика" in c.text


async def test_changes_for_a_day(env) -> None:
    c: Client = env.client
    await onboard(c, schedule=WEEK)
    await c.press("🗓 Расписание")
    await c.press("▶️")
    await c.press("🔁 Замены")  # четверг, 12.11
    assert "Замены · Чт, 12.11 — завтра" in c.text and "1. Физика" in c.text
    await c.send("англ, матан")
    assert "Замены на 12.11 сохранены" in c.text and "1. Английский язык 🔁" in c.text
    await c.press("⬅️ Назад")
    assert "🔁 <b>Английский язык</b> <i>(замена)</i>" in c.text
    await c.press("🔁 Замены")
    await c.press("Пар не будет")
    assert "12.11 — пар не будет" in c.text
    await c.press("Как по расписанию")
    assert "снова как по расписанию" in c.text
    await c.send("16.11")
    assert "Пн, 16.11" in c.text


async def test_changes_shift_hours_and_menu_line(env) -> None:
    c: Client = env.client
    env.clock.set_local(2026, 11, 11, 9, 0)  # среда, утро
    await onboard(c, hours="72", schedule=WEEK)
    await c.press("🗓 Расписание")
    await c.press("🔁 Замены")
    await c.send("-, физ, матан")  # сегодня (ср): вместо матана 2-й парой — физика, матан — 3-й
    await c.press("Назад")
    await c.press("Меню")
    assert "🏫 Сегодня: 2. Физика · 3. Высшая математика" in c.text
    await c.send("матан")
    assert "следующая сегодня, 3-я пара" in c.text and "⏱ Прошло ~40 из 72 ч" in c.text


async def test_bells_start_and_hours_menu(env) -> None:
    c: Client = env.client
    await onboard(c, schedule=WEEK)
    await c.press("🗓 Расписание")
    await c.press("Время пар")
    assert "(стандартное)" in c.text and "1. 08:30–10:00" in c.text
    await c.send("8:00-9:30, 9:40-11:10, 11:20-12:50")
    assert "Сохранил время 3 пар" in c.text and "3. 11:20–12:50" in c.text
    await c.send("какое-то время")
    assert "Не понял время" in c.text
    await c.press("Стандартное время")
    assert "(стандартное)" in c.text
    await c.press("Назад")
    await c.press("Начало занятий")
    assert "01.09.2026" in c.text and "угадал сам" in c.text
    await c.send("7 сентября")
    assert "Занятия с 07.09.2026" in c.text
    await c.press("Назад")
    await c.press("Часы предметов")
    await c.send("Физика 54")
    assert "Физика — <b>54 ч</b>" in c.text


async def test_hours_from_subject_settings(env) -> None:
    c: Client = env.client
    await onboard(c)
    await c.send("физ")
    await c.press("⚙️ Предмет")
    await c.press("⏱ Часы")
    await c.send("много")
    assert "Нужно число" in c.text
    await c.send("54")
    assert "⏱ Часы: 54 ч" in c.text and "Часов по плану: <b>54</b>" in c.text
    await c.press("Назад")
    assert "⏱ По плану 54 часа · добавь предмет в 🗓 Расписание" in c.text


async def test_old_semester_adds_subjects_the_old_way(env) -> None:
    c: Client = env.client
    await onboard(c)
    user = await env.repo.get_user(c.id)
    await env.repo.update_semester(user.id, user.semester_id, plan=False)  # семестр начат до обновления
    await c.press("➕ Предметы")
    await c.send("Химия")
    assert "✅ Готово" in c.labels and "Дальше ➡️" not in c.labels
    await c.press("Готово")
    assert "Готово — предметы настроены" in c.text
    await c.press("🗓 Расписание")  # расписание всё равно можно настроить
    await c.press("Заполнить расписание")
    await c.send("Пт: химия")
    assert "Сохранил: Пт — 1 пара" in c.text


async def test_deleting_subject_removes_its_lessons(env) -> None:
    c: Client = env.client
    await onboard(c, schedule=WEEK)
    await c.send("англ")
    await c.press("⚙️ Предмет")
    await c.press("Удалить предмет")
    await c.press("Да, удалить")
    user = await env.repo.get_user(c.id)
    lessons = await env.repo.list_lessons(user.id, user.semester_id)
    assert {x.subject_id for x in lessons} and all(x.weekday != 2 or x.pair != 3 for x in lessons)
