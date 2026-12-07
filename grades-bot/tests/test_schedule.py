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
    split_elective,
    split_kind,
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


def lesson(sid: int, wd: int, pair: int, parity: int = EVERY, kind: str = "", subgroup: int = 0) -> Lesson:
    return Lesson(id=0, subject_id=sid, weekday=wd, pair=pair, parity=parity, kind=kind, subgroup=subgroup)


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
    assert hours == {1: (72, None), 2: (54, None), 4: (None, None)} and problems == []
    hours, problems = parse_hours("Матан 72\nТОЭ: 90 ч\nхимия 10", SUBJECTS)
    assert hours == {1: (72, None), 3: (90, None)} and any("химия" in x for x in problems)
    hours, problems = parse_hours("72/16 54", SUBJECTS)
    assert hours == {1: (72, 16), 2: (54, None)} and problems == []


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
    assert "🏫 Завтра, числитель (верх): 1. Физика" in c.text  # среда 15:00 — сегодняшние пары уже прошли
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
    assert "Неделя 09.11–15.11 — <b>числитель (верх)</b>" in c.text
    await c.press("◀️")
    await c.press("◀️")
    assert "Пн, 09.11" in c.text and "2. 10:10–11:40 · Физика" in c.text
    await c.press("📅 Вся неделя")
    assert "Неделя 09.11–15.11 — <b>числитель (верх)</b> · эта неделя" in c.text
    assert "<b>Пн 09.11</b>: 1. Высшая математика · 2. Физика" in c.text
    assert "<b>Ср 11.11</b> 👈: 2. Высшая математика · 3. Английский язык" in c.text
    assert "Следующая неделя (16.11–22.11) — знаменатель (низ)" in c.text
    await c.press("Неделя ▶️")
    assert "Неделя 16.11–22.11 — <b>знаменатель (низ)</b> · следующая" in c.text
    assert "<b>Пн 16.11</b>: 1. Высшая математика · 2. Программирование" in c.text
    await c.press("Изменить")
    assert "<b>Пн</b>: 1. Высшая математика · 2. Физика / Программирование" in c.text  # шаблон «верх / низ»
    await c.press("Чт")
    assert "Четверг" in c.text and "1. Физика" in c.text
    await c.send("англ, тоэ")
    assert "Чт: 1 пара" in c.text and "«тоэ» — нет такого предмета" in c.text
    await c.press("Пт")
    await c.send("Ср: матан")  # несколько дней сразу можно и с экрана одного дня
    assert "Сохранил: Ср — 1 пара" in c.text and "<b>Ср 11.11</b> 👈: 1. Высшая математика" in c.text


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
    assert "🏫 Сегодня, числитель (верх): 2. Физика · 3. Высшая математика" in c.text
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


# ---------------------------------------------------------------- практика


def test_practice_days_have_no_pairs_and_shift_the_end() -> None:
    now = datetime(2026, 11, 11, 15, 0, tzinfo=MINSK)
    t = table(practices=[(date(2026, 11, 16), date(2026, 11, 29), 9)])
    assert t.day(date(2026, 11, 16)) == [] and t.practice_on(date(2026, 11, 20))[2] == 9
    p = progress(t, subj(1, "Матан", hours=72), now)
    assert p.next == (date(2026, 11, 30), 1) and p.end == date(2027, 1, 18)


def test_practice_title_from_text() -> None:
    from bot.handlers.practice import split_title

    assert split_title("Практика по программированию 02.03–28.03") == "Практика по программированию"
    assert split_title("с 2 марта по 28 марта") == ""
    assert split_title("02.03-28.03") == ""


async def test_practice_days_grades_and_mark(env) -> None:
    c: Client = env.client
    await onboard(c, hours="72", schedule=WEEK)
    await c.press("🗓 Расписание")
    await c.press("🏭 Практика")
    assert "Положению о практике" in c.text and "общей успеваемости" in c.text
    await c.press("Указать дни практики")
    await c.press("Технологическая практика")
    await c.send("какие-то даты")
    assert "Не понял даты" in c.text
    await c.send("16.11–29.11")
    text = c.text
    assert "Добавил: <b>Технологическая практика</b>, 16.11–29.11" in text
    assert "начнётся 16.11 (через 5 дней)" in text and "Отметка за практику: <b>ещё не выставлена</b>" in text
    # Пары в дни практики пропадают, подсчёт часов сдвигается.
    await c.send("матан")
    assert "следующая пн 30.11, 1-я пара" in c.text and "Закончится примерно 18.01" in c.text
    await c.press("Меню")
    await c.press("🗓 Расписание")
    for _ in range(5):
        await c.press("▶️")
    assert "Пн, 16.11" in c.text and "🏭 <b>Технологическая практика</b> до 29.11 — пар нет" in c.text
    # Во время практики — строка в главном меню, оценки за практику.
    env.clock.set_local(2026, 11, 17, 10, 0)
    await c.send("/menu")
    assert "🏭 Сейчас практика: Технологическая практика (до 29.11) — пар нет" in c.text
    await c.send("техн 8 9")
    assert "Средний за практику: 8,50" in c.text and "идёт: день 2 из 14" in c.text
    await c.press("Отметка за практику")
    await c.press("2")
    assert "ниже 3, это задолженность" in c.text and "Задолженность:</b> практика на 2" in c.text
    await c.press("Меню")
    assert "🆘 Задолженности: Технологическая практика (практика на 2)" in c.text
    await c.send("техн")
    await c.press("Отметка за практику")
    await c.send("9")
    assert "практика сдана ✅" in c.text and "✅ <b>Практика сдана</b>" in c.text
    user = await env.repo.get_user(c.id)
    found = {v.name: v for v in await env.repo.views(user)}
    assert found["Технологическая практика"].mark == 9  # входит в средний балл
    assert found["Технологическая практика"].status_icon == "🏁"


async def test_practice_by_credit_and_prediploma(env) -> None:
    c: Client = env.client
    await onboard(c)
    await c.press("🗓 Расписание")
    await c.press("🏭 Практика")
    await c.press("Указать дни практики")
    await c.press("Преддипломная практика")
    await c.send("Преддипломная по специальности 01.12–20.12")
    assert "Преддипломная по специальности" in c.text
    assert "Для допуска к итоговой аттестации нужна отметка не ниже 3" in c.text
    await c.press("Отметка за практику")
    await c.press("Оценивается «зачтено / не зачтено»")
    await c.press("✅ Зачтено")
    assert "Практика зачтена" in c.text and "Зачёт за практику: <b>зачтено ✅</b>" in c.text
    await c.press("📅 Даты практики")
    await c.send("02.12-21.12")
    assert "Практика: 02.12–21.12" in c.text
    await c.press("⚙️ Предмет")
    assert "🗑 Удалить практику" in c.labels and "ОКР: 1" not in c.labels


async def test_practice_is_not_a_lesson_and_not_carried_over(env) -> None:
    c: Client = env.client
    await onboard(c)
    user = await env.repo.get_user(c.id)
    await env.repo.add_practice(user, "Учебная практика", "study", date(2026, 11, 16), date(2026, 11, 20))
    await c.press("🗓 Расписание")
    await c.press("Заполнить расписание")
    await c.send("Пн: учебн")
    assert "«учебн» — нет такого предмета" in c.text
    await c.press("Назад")
    await c.press("Часы предметов")
    assert "Учебная практика" not in c.text
    old = user.semester_id
    await env.repo.start_new_semester(user)
    user = await env.repo.get_user(c.id)
    assert await env.repo.copy_subjects(user, old, user.semester_id) == 4
    names = [s.name for s in await env.repo.list_subjects(user.id, user.semester_id)]
    assert "Учебная практика" not in names


async def test_numerator_and_denominator_alternate_by_themselves(env) -> None:
    """Пример пользователя: 30.11–06.12 — знаменатель (низ), со следующей недели — числитель (верх)."""
    c: Client = env.client
    env.clock.set_local(2026, 12, 3, 9, 0)  # четверг
    await onboard(c, schedule="Пн: матан/физ\nЧт: англ/программирование")
    await c.press("🗓 Расписание")
    assert "Неделя 30.11–06.12 — <b>знаменатель (низ)</b>" in c.text and "1. 08:30–10:00 · Программирование" in c.text
    await c.press("📅 Вся неделя")
    assert "<b>Пн 30.11</b>: 1. Физика" in c.text
    assert "Следующая неделя (07.12–13.12) — числитель (верх)" in c.text
    await c.press("Неделя ▶️")
    assert (
        "Неделя 07.12–13.12 — <b>числитель (верх)</b>" in c.text and "<b>Пн 07.12</b>: 1. Высшая математика" in c.text
    )
    await c.press("Неделя ▶️")
    assert "Неделя 14.12–20.12 — <b>знаменатель (низ)</b>" in c.text
    # В колледже эта неделя — верх? Одна кнопка, дальше всё чередуется само.
    await c.press("Эта неделя")
    await c.press("Числитель (верх)")
    assert "с 07.12 — знаменатель (низ), и дальше по очереди" in c.text
    assert "✅ Числитель (верх)" in c.labels and "<b>Пн 30.11</b>: 1. Высшая математика" in c.text
    await c.press("Неделя ▶️")
    assert "Неделя 07.12–13.12 — <b>знаменатель (низ)</b>" in c.text


async def test_onboarding_asks_which_week_it_is(env) -> None:
    c: Client = env.client
    env.clock.set_local(2026, 12, 3, 9, 0)
    await c.send("/start")
    await c.press("2 курс")
    await c.send("Матан, Физика")
    await c.press("Дальше")
    await c.press("Дальше")
    await c.press("Пропустить")
    await c.send("Пн: матан/физ")
    assert "Сейчас: Неделя 30.11–06.12 — <b>знаменатель (низ)</b>. Так?" in c.text
    await c.press("Сейчас числитель (верх)")
    assert "Неделя 30.11–06.12 — <b>числитель (верх)</b>" in c.text and "Шаг 5 из 6" in c.text


# ---------------------------------------------------------------- лабораторные и подгруппы


def test_lab_and_practical_marks_in_schedule_text() -> None:
    assert split_kind("Физика лр2") == ("Физика", "lab", 2)
    assert split_kind("ОАиП (пр 1 подгр.)") == ("ОАиП", "prac", 1)
    assert split_kind("Физика (лаб)") == ("Физика", "lab", 0)
    assert split_kind("лр") == ("лр", "", 0)  # одно слово — не метка
    p = parse_day("матан, физ лр1/физ лр2, тоэ пр", SUBJECTS)
    assert p.problems == []
    assert p.entries == [(1, EVERY, 1), (2, ODD, 2), (2, EVEN, 2), (3, EVERY, 3)]
    assert p.kinds == {(2, ODD): ("lab", 1), (2, EVEN): ("lab", 2), (3, EVERY): ("prac", 0)}


def test_subgroup_hides_other_labs_and_counts_lab_hours() -> None:
    lessons = [lesson(2, 0, 1), lesson(2, 2, 2, kind="lab", subgroup=1), lesson(2, 2, 3, kind="lab", subgroup=2)]
    common = dict(changes={}, start=date(2026, 9, 1))
    wed = date(2026, 11, 11)
    assert [s.pair for s in Timetable(lessons=lessons, **common).day(wed)] == [2, 3]  # не делимся — видно всё
    t = Timetable(lessons=lessons, subgroup=2, **common)
    assert [(s.pair, s.kind, s.subgroup) for s in t.day(wed)] == [(3, "lab", 2)]
    physics = subj(2, "Физика", hours=90)
    physics.lab_hours = 30
    p = progress(t, physics, datetime(2026, 11, 11, 15, 0, tzinfo=MINSK))
    assert p.lab_held == 11 and p.lab_hours == 30  # среды с 02.09 по 11.11


async def test_labs_in_bot_hours_and_subgroup_button(env) -> None:
    c: Client = env.client
    await onboard(c, hours="72 54/16 - 36", schedule="Пн: матан, физ лр1\nСр: физ")
    await c.send("физ")
    assert "🔬 ЛР" in c.text and "из них ЛР и ПР" not in c.text
    assert "🔬 Все 16 ч ЛР и ПР уже прошли" in c.text  # с 07.09 прошло 10 понедельников
    await c.press("⬅️ Меню") if "⬅️ Меню" in c.labels else None
    await c.send("/start")
    await c.press("🗓 Расписание")
    await c.press("👥 Подгруппа: не делимся")
    assert "1-й подгруппе" in c.text and "👥 Подгруппа: 1-я" in c.labels
    await c.press("👥 Подгруппа: 1-я")
    assert "👥 Подгруппа: 2-я" in c.labels
    await c.press("📅 Вся неделя")
    assert (
        "<b>Пн 09.11</b>: 1. Высшая математика" in c.text
        and "2. Физика" not in c.text.split("Пн 09.11")[1].split("\n")[0]
    )
    await c.press("Изменить")
    assert "физика лр1" in c.text.lower()


async def test_hours_with_labs_from_subject_settings(env) -> None:
    c: Client = env.client
    await onboard(c)
    await c.send("физ")
    await c.press("⚙️ Предмет")
    await c.press("⏱ Часы")
    await c.send("54/16")
    assert "⏱ Часы: 54 ч, из них ЛР и ПР 16 ч" in c.text
    await c.press("Назад")
    assert "🔬 ЛР и ПР по плану: 16 ч ≈ 8 работ по 2 ч" not in c.text  # без расписания — только часы


# ---------------------------------------------------------------- факультативы


def test_elective_marks() -> None:
    assert split_elective("ф Робототехника") == "Робототехника"
    assert split_elective("Факультатив: шахматы") == "Шахматы"
    assert split_elective("Робототехника (ф)") == "Робототехника"
    assert split_elective("факультатив") == "Факультатив"
    assert split_elective("ф-ра") is None and split_elective("Физика") is None  # физкультура — не факультатив
    p = parse_day("матан, ф Робототехника, -/факультатив: шахматы", SUBJECTS)
    assert p.problems == []
    assert p.entries == [(1, EVERY, 1), (2, EVERY, 0), (3, EVEN, 0)]
    assert p.titles == {(2, EVERY): "Робототехника", (3, EVEN): "Шахматы"}


async def test_elective_only_in_schedule(env) -> None:
    c: Client = env.client
    await onboard(c, schedule="Пн: матан, ф Робототехника\nСр: -, матан, англ, Шахматы (ф)")
    await c.press("🗓 Расписание")
    assert "· Шахматы ✨" in c.text  # сегодня среда
    await c.press("📅 Вся неделя")
    assert "2. Робототехника ✨" in c.text
    await c.press("Изменить")
    assert "2. ф Робототехника" in c.text  # шаблон можно отправить обратно
    subjects = await env.repo.list_subjects(777, (await env.repo.get_user(777)).semester_id)
    assert [s.name for s in subjects] == ["Высшая математика", "Физика", "Программирование", "Английский язык"]
    await c.send("/menu")
    assert "Робототехника" not in " ".join(c.labels)  # не предмет: нет кнопки и оценок


async def test_migration_keeps_lessons_and_allows_electives() -> None:
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        for number, script in enumerate(MIGRATIONS[:6], start=1):
            await db.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
        await db.execute("INSERT INTO users (id, created_at) VALUES (1, 0)")
        await db.execute("INSERT INTO semesters (id, user_id, title, created_at) VALUES (1, 1, 'x', 0)")
        await db.execute(
            "INSERT INTO subjects (id, user_id, semester_id, name, position, created_at) VALUES (5, 1, 1, 'Физика', 1, 0)"
        )
        await db.execute(
            "INSERT INTO lessons (user_id, semester_id, subject_id, weekday, pair, kind) VALUES (1, 1, 5, 0, 2, 'lab')"
        )
        await db.commit()
        await migrate(db)
        rows = [
            tuple(r) for r in await (await db.execute("SELECT subject_id, pair, kind, title FROM lessons")).fetchall()
        ]
        assert rows == [(5, 2, "lab", "")]
        await db.execute(
            "INSERT INTO lessons (user_id, semester_id, weekday, pair, title) VALUES (1, 1, 0, 3, 'Шахматы')"
        )


async def test_subgroups_in_one_pair(env) -> None:
    """«Физика лр1 / Программирование лр2» — каждую неделю, у каждой подгруппы своё; чужие часы не считаются."""
    from datetime import timedelta

    from bot.schedule import EVEN, EVERY, ODD, parse_day
    from tests.conftest import onboard

    await onboard(env.client, no_okr=("Высшая", "Физика", "Программирование", "Английский"))
    user = await env.repo.get_user(777)
    subjects = await env.repo.list_subjects(user.id, user.semester_id)
    sid = {s.name: s.id for s in subjects}

    parsed = parse_day("Матан, Физика лр1 / Программирование лр2", subjects)
    assert not parsed.problems
    assert sorted(parsed.entries) == sorted(
        [(1, EVERY, sid["Высшая математика"]), (2, EVERY, sid["Физика"]), (2, EVERY, sid["Программирование"])]
    )
    same = parse_day("Физика лр1 / Физика лр2", subjects)  # один предмет — чередуются по неделям
    assert sorted(p for _, p, _ in same.entries) == [ODD, EVEN]

    await env.repo.set_lessons(user, {0: parsed.entries}, {0: parsed.kinds})
    for sub, mine, other in ((1, "Физика", "Программирование"), (2, "Программирование", "Физика")):
        user = await env.repo.update_user(777, subgroup=sub)
        table = await env.repo.timetable(user)
        monday = table.start + timedelta(days=(7 - table.start.weekday()) % 7)
        for week in range(2):  # и в числитель, и в знаменатель
            names = [s.subject_id for s in table.day(monday + timedelta(weeks=week))]
            assert names == [sid["Высшая математика"], sid[mine]], (sub, week)
        # замена, поставленная для другой подгруппы, мне не засчитывается
        day = monday + timedelta(weeks=2)
        await env.repo.set_change(
            user,
            day.isoformat(),
            [(1, sid["Высшая математика"]), (2, sid[other], "", "lab", 3 - sub, "")],
            source="site",
        )
        table = await env.repo.timetable(user)
        assert [s.subject_id for s in table.day(day)] == [sid["Высшая математика"]]
        await env.repo.set_change(user, day.isoformat(), [], source="site")

    user = await env.repo.update_user(777, subgroup=0)
    table = await env.repo.timetable(user)
    assert len(table.day(monday)) == 3  # подгруппа не выбрана — видно обе


async def test_migration_fixes_old_subgroup_pairs(tmp_path) -> None:
    """Старые «Физика лр1 / Химия лр2», записанные как числитель/знаменатель, становятся «каждую неделю»."""
    import aiosqlite

    from bot.db import MIGRATIONS, migrate

    path = tmp_path / "old.db"
    async with aiosqlite.connect(path) as db:
        for number, script in enumerate(MIGRATIONS[:13], start=1):
            await db.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
        await db.execute("INSERT INTO users (id, name, created_at) VALUES (1, 'Старый', 0)")
        await db.execute("INSERT INTO semesters (id, user_id, title, created_at) VALUES (1, 1, 'Осень', 0)")
        await db.execute(
            "INSERT INTO subjects (id, user_id, semester_id, name, created_at) VALUES (1, 1, 1, 'Физика', 0), (2, 1, 1, 'Химия', 0)"
        )
        await db.execute(
            "INSERT INTO lessons (user_id, semester_id, subject_id, weekday, pair, parity, kind, subgroup) VALUES"
            " (1, 1, 1, 0, 2, 1, 'lab', 1), (1, 1, 2, 0, 2, 2, 'lab', 2),"  # разные предметы — подгруппы
            " (1, 1, 1, 1, 3, 1, 'lab', 1), (1, 1, 1, 1, 3, 2, 'lab', 2)"  # один предмет — чередование
        )
        await db.commit()
    async with aiosqlite.connect(path) as db:
        await migrate(db)
        async with db.execute("SELECT weekday, parity FROM lessons ORDER BY weekday, parity") as cur:
            rows = [tuple(r) for r in await cur.fetchall()]
    assert rows == [(0, 0), (0, 0), (1, 1), (1, 2)]


async def test_site_subgroups_in_parentheses(env) -> None:
    """Как на сайте колледжа: «ТОЭ(1)/Эл.приборы(2)» — у 1-й подгруппы ТОЭ, у 2-й приборы, каждую неделю."""
    from datetime import timedelta

    from bot.schedule import EVERY, parse_day, split_kind
    from bot.source.grid import clean_name, subgroup_halves
    from tests.conftest import onboard

    assert split_kind("ТОЭ(1)") == ("ТОЭ", "", 1)
    assert split_kind("Эл. приборы (2 подгр.)") == ("Эл. приборы", "", 2)
    assert split_kind("Англ 2п") == ("Англ", "", 2)
    assert split_kind("Физика (лаб)") == ("Физика", "lab", 0)
    assert subgroup_halves("ТОЭ(1)/Эл.приборы(2)") == ["ТОЭ(1)", "Эл.приборы(2)"]
    assert subgroup_halves("Физика/Химия") is None and clean_name("ТОЭ(1)") == "ТОЭ(1)"

    await onboard(env.client, no_okr=("Высшая", "Физика", "Программирование", "Английский"))
    user = await env.repo.get_user(777)
    subjects = await env.repo.list_subjects(user.id, user.semester_id)
    sid = {s.name: s.id for s in subjects}
    parsed = parse_day("Физика(1)/Программирование(2), Матан", subjects)
    assert not parsed.problems
    assert sorted(parsed.entries) == sorted(
        [(1, EVERY, sid["Физика"]), (1, EVERY, sid["Программирование"]), (2, EVERY, sid["Высшая математика"])]
    )
    await env.repo.set_lessons(user, {0: parsed.entries}, {0: parsed.kinds})
    for sub, mine in ((1, "Физика"), (2, "Программирование")):
        user = await env.repo.update_user(777, subgroup=sub)
        table = await env.repo.timetable(user)
        monday = table.start + timedelta(days=(7 - table.start.weekday()) % 7)
        for week in range(2):
            assert [s.subject_id for s in table.day(monday + timedelta(weeks=week))] == [
                sid[mine],
                sid["Высшая математика"],
            ]
    # текст для правки: подгруппы сохраняются
    from bot.webapp import build_state

    state = await build_state(env.repo, user)
    text = state["plan"]["days"][0]["text"]
    assert text == "1. Физика(1)/Программирование(2), 2. Высшая математика"
    assert sorted(parse_day(text.replace("1. ", "").replace("2. ", ""), subjects).entries) == sorted(parsed.entries)


def test_bells_with_break_inside_pair() -> None:
    from bot.schedule import Bell, bells_to_text, load_bell_list, parse_bell_list

    bells = parse_bell_list("8:30-9:15/9:20-10:05, 10:15-11:50\n12:20-13:05 / 13:10-13:55")
    assert bells == [
        Bell(time(8, 30), time(10, 5), (time(9, 15), time(9, 20))),
        Bell(time(10, 15), time(11, 50)),
        Bell(time(12, 20), time(13, 55), (time(13, 5), time(13, 10))),
    ]
    assert parse_bells("8:30-9:15/9:20-10:05") == [(time(8, 30), time(10, 5))]  # пара целиком — для расписания
    text = bells_to_text(bells)
    assert text == "08:30-09:15/09:20-10:05,10:15-11:50,12:20-13:05/13:10-13:55"
    assert list(load_bell_list(text)) == bells
    assert parse_bell_list("8:30-9:15/9:10-10:05") is None  # второй час раньше конца первого
    assert parse_bell_list("8:30-10:05, 10:00-11:30") is None  # пары налезают
    assert parse_bell_list("8:00-9:30 9:40-11:10") == [Bell(time(8, 0), time(9, 30)), Bell(time(9, 40), time(11, 10))]


def test_bells_written_in_words() -> None:
    """Звонки как их пишут в колледже: у каждой пары заголовок, время уроков — словами."""
    from bot.schedule import Bell, parse_bell_list

    text = """I пара
начало первого урока 8:30
конец первого урока 9:15
начало второго урока 9 : 20
конец второго урока 10.05

II пара
начало первого урока : 10:15
конец первого урока : 11:00
начало второго урока : 11:05
конец второго урока : 11:50
III пара 12:35-13:20/13:25-14:10"""
    assert parse_bell_list(text) == [
        Bell(time(8, 30), time(10, 5), (time(9, 15), time(9, 20))),
        Bell(time(10, 15), time(11, 50), (time(11, 0), time(11, 5))),
        Bell(time(12, 35), time(14, 10), (time(13, 20), time(13, 25))),
    ]
    # белорусская «І», «2-я пара», «Пара 3», пара без перемены
    assert parse_bell_list("І пара 8:00-9:30\n2-я пара 9:40 – 11:10\nПара 3: 11:30-13:00") == [
        Bell(time(8, 0), time(9, 30)),
        Bell(time(9, 40), time(11, 10)),
        Bell(time(11, 30), time(13, 0)),
    ]
    # перемена в скобках — время по порядку не обязательно
    assert parse_bell_list("1 пара 8:30–10:05 (перемена 9:15–9:20)") == [
        Bell(time(8, 30), time(10, 5), (time(9, 15), time(9, 20)))
    ]
    # номер после времени
    assert parse_bell_list("8:30-10:00 — 1 пара, 10:10-11:40 — 2 пара") == [
        Bell(time(8, 30), time(10, 0)),
        Bell(time(10, 10), time(11, 40)),
    ]
    # всё через запятую — одной пары с переменой не получится сломать
    assert parse_bell_list("I пара: 8:30-9:15, 9:20-10:05, II пара: 10:15-11:00, 11:05-11:50") == [
        Bell(time(8, 30), time(10, 5), (time(9, 15), time(9, 20))),
        Bell(time(10, 15), time(11, 50), (time(11, 0), time(11, 5))),
    ]
    assert parse_bell_list("I пара 8:30 9:15 9:20") is None  # три времени — непонятно
    assert parse_bell_list("I пара 9:30-10:00\nII пара 9:40-11:00") is None  # налезают
    assert parse_bell_list("8:00-9:30, 9:40-11:10") == [Bell(time(8, 0), time(9, 30)), Bell(time(9, 40), time(11, 10))]
