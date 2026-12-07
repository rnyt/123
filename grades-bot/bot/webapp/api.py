"""Действия Mini App: знакомство, предметы, оценки, ОКР, работы, сессия, расписание, практика, настройки, архив.

Всё, что раньше делалось кнопками в чате, теперь — запросом POST /api/do {"op": "...", ...}.
Ответ — {"notice": "...", "state": {...}} или {"error": "..."} с кодом 400.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from .. import clock
from ..dates import fmt_range, parse_date, parse_range
from ..logic import (
    MAX_NAME_LEN,
    SCALES,
    SUBJECT_FORMS,
    clean_short,
    display_name,
    norm,
    parse_hhmm,
    parse_tz,
    plural,
    split_names,
)
from ..models import (
    CALC_MEAN,
    CALC_SSO,
    CONTROLS,
    FINAL_AVG,
    FINAL_EXAM,
    PRACTICE_CREDIT,
    PRACTICE_KINDS,
    PRACTICE_LABEL,
    PRACTICE_MARK,
    WORK_KINDS,
    User,
)
from ..schedule import (
    EVEN,
    ODD,
    PARITY_LABEL,
    WEEKDAYS,
    bells_to_text,
    change_entries,
    has_day_prefix,
    parse_bell_list,
    parse_day,
    parse_hours,
    parse_week,
    week_of,
)

if TYPE_CHECKING:
    from aiogram import Bot

    from ..repo import Repo

MAX_TEXT = 4000
MAX_OKR = 3
MAX_WORKS_AT_ONCE = 30
OPS: dict[str, Callable[..., Awaitable[str | None]]] = {}


class ApiError(Exception):
    """Понятная пользователю ошибка: показывается в приложении как есть."""


class Req:
    """Тело запроса с проверкой типов."""

    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body

    def int(self, key: str, lo: int | None = None, hi: int | None = None, default: Any = ...) -> int:
        value = self.body.get(key, default)
        if value is ... or isinstance(value, bool):
            raise ApiError("Не хватает данных")
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ApiError("Ожидалось число") from None
        if (lo is not None and number < lo) or (hi is not None and number > hi):
            raise ApiError(f"Нужно число от {lo} до {hi}")
        return number

    def opt_int(self, key: str, lo: int | None = None, hi: int | None = None) -> int | None:
        return None if self.body.get(key) is None else self.int(key, lo, hi)

    def text(self, key: str, default: str | None = None) -> str:
        value = self.body.get(key, default)
        if not isinstance(value, str):
            raise ApiError("Пустой текст")
        return value.strip()[:MAX_TEXT]

    def has(self, key: str) -> bool:
        return key in self.body

    def bool(self, key: str) -> bool:
        return bool(self.body.get(key))


def op(name: str):
    def wrap(func):
        OPS[name] = func
        return func

    return wrap


def today_of(user: User) -> date:
    from ..plan_text import now_local

    return now_local(user).date()


def problems_text(problems: list[str], limit: int = 5) -> str:
    shown = problems[:limit]
    more = f" …и ещё {len(problems) - limit}" if len(problems) > limit else ""
    return "Не понял: " + "; ".join(shown) + more


async def _subject(repo: Repo, user: User, sid: int):
    subject = await repo.get_subject(user, sid)
    if subject is None:
        raise ApiError("Предмет не найден — обнови приложение")
    return subject


async def lesson_subjects(repo: Repo, user: User) -> list:
    return [s for s in await repo.list_subjects(user.id, user.semester_id) if not s.practice]


def check_grade(user: User, value: int) -> int:
    if not user.grade_min <= value <= user.grade_max:
        raise ApiError(f"Отметки от {user.grade_min} до {user.grade_max}")
    return value


# ---------------------------------------------------------------- семестр и знакомство


@op("semester")
async def op_semester(repo: Repo, user: User, r: Req, bot: Bot | None) -> str | None:
    user = await repo.ensure_semester(user)
    fields: dict[str, Any] = {}
    if r.has("course"):
        fields["course"] = r.int("course", 1, 4)
    if r.has("term"):
        fields["term"] = r.int("term", 1, 2)
    if fields:
        semester = await repo.update_semester(user.id, user.semester_id, **fields)
        return f"🎓 {semester.label}" if semester else None
    return None


@op("dates")
async def op_dates(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    which = r.text("which")
    if which not in ("session", "holidays"):
        raise ApiError("Неизвестные даты")
    label = "Сессия" if which == "session" else "Каникулы"
    text = r.text("text", "")
    if not text:
        await repo.update_semester(user.id, user.semester_id, **{f"{which}_start": None, f"{which}_end": None})
        return f"🗑 {label}: даты убраны"
    parsed = parse_range(text, today_of(user))
    if parsed is None:
        raise ApiError("Не понял даты. Пример: 22.12–14.01")
    start, end = parsed
    await repo.update_semester(
        user.id, user.semester_id, **{f"{which}_start": start.isoformat(), f"{which}_end": end.isoformat()},
        archive_asked_at=None,
    )  # fmt: skip
    return f"✅ {label}: {fmt_range(start.isoformat(), end.isoformat())}"


@op("onboard_done")
async def op_onboard_done(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    if not await repo.list_subjects(user.id, user.semester_id):
        raise ApiError("Сначала добавь хотя бы один предмет")
    await repo.update_user(user.id, onboarded=True, last_data_at=clock.now())
    return "🎉 Готово! Нажимай на предмет, чтобы ставить оценки."


# ---------------------------------------------------------------- предметы


@op("subjects_add")
async def op_subjects_add(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    user = await repo.ensure_semester(user)
    names = split_names(r.text("text"))
    if not names:
        raise ApiError("Напиши названия предметов через запятую или с новой строки")
    okr = r.int("okr", 0, MAX_OKR, default=1)
    added, skipped = await repo.add_subjects(user, names, okr_count=okr)
    control = r.body.get("control")
    for subject in added:
        fields: dict[str, Any] = {}
        if control in CONTROLS:
            fields["control"] = control
        if r.bool("project"):
            fields["project"] = True
        if fields:
            await repo.update_subject(user, subject.id, **fields)
    if not added:
        raise ApiError("Такие предметы уже есть" if skipped else "Не нашёл названий")
    notice = f"➕ Добавил {plural(len(added), SUBJECT_FORMS)}"
    if skipped:
        notice += f" · пропустил: {', '.join(skipped[:5])}"
    return notice


@op("subject_set")
async def op_subject_set(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    subject = await _subject(repo, user, r.int("id"))
    fields: dict[str, Any] = {}
    if r.has("name"):
        name = " ".join(r.text("name").split())[:MAX_NAME_LEN].strip()
        if not norm(display_name(name)):
            raise ApiError("Название не может быть пустым")
        others = await repo.list_subjects(user.id, user.semester_id)
        if any(s.id != subject.id and norm(display_name(s.name)) == norm(display_name(name)) for s in others):
            raise ApiError("Такой предмет уже есть")
        fields["name"] = name
    if r.has("short"):
        fields["short"] = clean_short(r.text("short", ""))  # как в чате: «-» — убрать, скобки и пробелы — прочь
    if r.has("control"):
        if r.body["control"] not in CONTROLS:
            raise ApiError("Неизвестный вид контроля")
        fields["control"] = r.body["control"]
    for key in ("project", "general"):
        if r.has(key):
            fields[key] = r.bool(key)
    if r.has("hours"):
        fields["hours"] = r.opt_int("hours", 0, 999) or None
    if r.has("lab_hours"):
        fields["lab_hours"] = r.opt_int("lab_hours", 0, 999) or None
    if r.has("hours_adj"):
        fields["hours_adj"] = r.int("hours_adj", -400, 400)
    if r.has("lab_adj"):
        fields["lab_adj"] = r.int("lab_adj", -400, 400)
    if fields:
        await repo.update_subject(user, subject.id, **fields)
    if r.has("okr_count"):
        await repo.set_okr_count(user, subject.id, r.int("okr_count", 0, MAX_OKR))
    return "✅ Сохранил"


@op("hours_many")
async def op_hours_many(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    """Часы сразу для нескольких предметов — одним запросом (окно «Часы по учебному плану»)."""
    items = r.body.get("items")
    if not isinstance(items, list) or not items or len(items) > 100:
        raise ApiError("Не хватает данных")
    own = {s.id for s in await repo.list_subjects(user.id, user.semester_id)} if user.semester_id else set()
    changes: list[tuple[int, dict[str, Any]]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ApiError("Не хватает данных")
        one = Req(item)
        sid = one.int("id")
        if sid not in own:
            raise ApiError("Предмет не найден")
        changes.append(
            (
                sid,
                {"hours": one.opt_int("hours", 0, 999) or None, "lab_hours": one.opt_int("lab_hours", 0, 999) or None},
            )
        )
    for sid, fields in changes:  # сначала проверили всё, потом записываем — не останется «половины»
        await repo.update_subject(user, sid, **fields)
    return f"⏱ Часы сохранены: {len(changes)}"


@op("subject_delete")
async def op_subject_delete(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    subject = await _subject(repo, user, r.int("id"))
    await repo.delete_subject(user, subject.id)
    return f"🗑 Удалил «{display_name(subject.name)}»"


@op("subject_move")
async def op_subject_move(repo: Repo, user: User, r: Req, bot: Bot | None) -> None:
    await repo.move_subject(user, r.int("id"), -1 if r.int("delta") < 0 else 1)


@op("subjects_reset")
async def op_subjects_reset(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    if any(v.grades or v.works for v in await repo.views(user)):
        raise ApiError("В предметах уже есть оценки — удаляй предметы по одному")
    await repo.delete_semester_subjects(user)
    return "🗑 Список очищен"


# ---------------------------------------------------------------- оценки, ОКР, сессия


@op("grades_add")
async def op_grades_add(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    subject = await _subject(repo, user, r.int("id"))
    values = r.body.get("values")
    if not isinstance(values, list) or not values:
        raise ApiError("Выбери оценки")
    try:
        numbers = [check_grade(user, int(x)) for x in values[:20]]
    except (TypeError, ValueError):
        raise ApiError("Оценки — это числа") from None
    ids = await repo.add_grades(user, subject.id, numbers)
    r.body["_ids"] = ids
    return f"✅ {display_name(subject.short or subject.name)}: {' '.join(map(str, numbers))}"


@op("grades_delete")
async def op_grades_delete(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    ids = r.body.get("ids")
    if not isinstance(ids, list):
        raise ApiError("Не понял, что удалить")
    removed = 0
    try:
        gids = [int(x) for x in ids[:50]]
    except (TypeError, ValueError):
        raise ApiError("Не понял, что удалить") from None
    for gid in gids:
        removed += (await repo.delete_grade(user, gid)) is not None
    return f"🗑 Удалено: {removed}"


@op("okr")
async def op_okr(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    subject = await _subject(repo, user, r.int("id"))
    if subject.okr_count < 1:  # раньше ставилась «ОКР 1», которой нигде не видно
        raise ApiError("У предмета нет ОКР — добавь их в настройках предмета")
    slot = r.int("slot", 1, subject.okr_count)
    value = r.opt_int("value")
    if value is not None:
        check_grade(user, value)
    await repo.set_okr(user, subject.id, slot, value)
    return f"📌 ОКР {slot}: {value}" if value is not None else f"🗑 ОКР {slot} убрана"


@op("exam")
async def op_exam(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    subject = await _subject(repo, user, r.int("id"))
    if r.body.get("value") == "auto":
        view = await repo.view(user, subject.id)
        if view is None or not view.can_exempt or view.semester_grade is None:
            raise ApiError("Автомат — только при отметке за семестр 9 и выше")
        value: int | None = view.semester_grade
    else:
        value = r.opt_int("value")
        if value is not None:
            check_grade(user, value)
    await repo.set_session_result(user, subject.id, exam_grade=value)
    return f"🎓 Экзамен: {value}" if value is not None else "🗑 Отметка за экзамен убрана"


@op("credit")
async def op_credit(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    subject = await _subject(repo, user, r.int("id"))
    value = r.body.get("value")
    credit = None if value is None else bool(value)
    await repo.set_session_result(user, subject.id, credit=credit)
    return {True: "✅ Зачтено", False: "❌ Не зачтено", None: "🗑 Зачёт убран"}[credit]


@op("project")
async def op_project(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    subject = await _subject(repo, user, r.int("id"))
    value = r.opt_int("value")
    if value is not None:
        check_grade(user, value)
    await repo.set_session_result(user, subject.id, project_grade=value)
    return f"📐 Курсовой: {value}" if value is not None else "🗑 Отметка за курсовой убрана"


# ---------------------------------------------------------------- лабораторные и практические работы


@op("works_add")
async def op_works_add(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    subject = await _subject(repo, user, r.int("id"))
    kind = r.body.get("kind")
    if kind not in WORK_KINDS:
        raise ApiError("Неизвестный вид работы")
    count = r.int("count", 1, MAX_WORKS_AT_ONCE, default=1)
    added = await repo.add_works(user, subject.id, kind, [None] * count)
    if not added:
        raise ApiError("Больше работ добавить нельзя")
    return f"➕ Добавил работ: {len(added)}"


async def _work(repo: Repo, user: User, wid: int):
    work = await repo.get_work(user, wid)
    if work is None:
        raise ApiError("Работа не найдена")
    return work


@op("work_status")
async def op_work_status(repo: Repo, user: User, r: Req, bot: Bot | None) -> None:
    work = await _work(repo, user, r.int("wid"))
    status = r.body.get("status")
    if status not in ("passed", "failed", "pending"):
        raise ApiError("Неизвестный статус")
    await repo.set_work_status(user, work.id, status)


@op("work_done")
async def op_work_done(repo: Repo, user: User, r: Req, bot: Bot | None) -> None:
    """Трекер работ: отметить «сделал» или снять отметку."""
    work = await _work(repo, user, r.int("wid"))
    await repo.set_work_done(user, work.id, bool(r.body.get("done")))


@op("work_grade")
async def op_work_grade(repo: Repo, user: User, r: Req, bot: Bot | None) -> None:
    work = await _work(repo, user, r.int("wid"))
    value = r.opt_int("value")
    if value is not None:
        check_grade(user, value)
    await repo.set_work_grade(user, work.id, value)


@op("work_delete")
async def op_work_delete(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    work = await _work(repo, user, r.int("wid"))
    await repo.delete_works(user, work.subject_id, [work.id])
    return "🗑 Работа удалена"


# ---------------------------------------------------------------- расписание


@op("week")
async def op_week(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    subjects = await lesson_subjects(repo, user)
    if not subjects:
        raise ApiError("Сначала добавь предметы")
    text = r.text("text")
    if not has_day_prefix(text):
        raise ApiError("Начни с дня недели: «Пн: Матан, Физика» — каждый день с новой строки")
    parsed, problems = parse_week(text, subjects)
    days = {wd: p.entries for wd, p in parsed.items()}
    if not days:
        raise ApiError(problems_text(problems) if problems else "Не нашёл пар")
    count = await repo.set_lessons(
        user, days, {wd: p.kinds for wd, p in parsed.items()}, {wd: p.titles for wd, p in parsed.items()}
    )
    notice = f"✅ Сохранил: {', '.join(WEEKDAYS[d] for d in sorted(days))} — пар: {count}"
    return notice + ("\n⚠️ " + problems_text(problems) if problems else "")


@op("day")
async def op_day(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    wd = r.int("weekday", 0, 6)
    text = r.text("text", "")
    if not text or text in {"-", "нет"}:
        await repo.set_lessons(user, {wd: []})
        return f"🗑 {WEEKDAYS[wd]}: пар нет"
    parsed = parse_day(text, await lesson_subjects(repo, user))
    if not parsed.entries and parsed.problems:
        raise ApiError(problems_text(parsed.problems))
    count = await repo.set_lessons(user, {wd: parsed.entries}, {wd: parsed.kinds}, {wd: parsed.titles})
    notice = f"✅ {WEEKDAYS[wd]}: пар {count}"
    return notice + ("\n⚠️ " + problems_text(parsed.problems) if parsed.problems else "")


def _day(r: Req, user: User) -> date:
    text = r.text("date")
    try:
        day: date | None = date.fromisoformat(text)
    except ValueError:
        day = parse_date(text, today_of(user))
    if day is None or abs((day - today_of(user)).days) > 400:
        raise ApiError("Не понял дату")
    return day


@op("change")
async def op_change(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    day = _day(r, user)
    mode = r.body.get("mode", "set")
    if mode == "clear":
        await repo.clear_change(user, day.isoformat())
        return f"↩️ {day:%d.%m} — как по расписанию"
    if mode == "none":
        await repo.set_change(user, day.isoformat(), [])
        return f"✖️ {day:%d.%m} — пар не будет"
    parsed = parse_day(r.text("text"), await lesson_subjects(repo, user), allow_parity=False)
    entries = change_entries(parsed)
    if not entries:
        raise ApiError(problems_text(parsed.problems) if parsed.problems else "Не нашёл пар")
    await repo.set_change(user, day.isoformat(), entries)
    notice = f"🔁 Замены на {day:%d.%m} сохранены"
    return notice + ("\n⚠️ " + problems_text(parsed.problems) if parsed.problems else "")


@op("bells")
async def op_bells(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    text = r.text("text", "")
    if not text:
        await repo.update_user(user.id, bells=None)
        return "🔔 Время пар — стандартное"
    bells = parse_bell_list(text)
    if bells is None:
        raise ApiError("Время пар идёт не по порядку или пара заканчивается раньше, чем начинается — проверь")
    await repo.update_user(user.id, bells=bells_to_text(bells))
    return f"🔔 Сохранил звонки — пар: {len(bells)}"


@op("half")
async def op_half(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    """Факультатив идёт полпары (один урок) или всю пару."""
    from ..schedule import dump_halves, half_key, load_halves

    title = r.text("title")
    if not title:
        raise ApiError("Не хватает данных")
    halves = load_halves(user.half_titles)
    halves[half_key(title)] = r.bool("on")
    await repo.update_user(user.id, half_titles=dump_halves(halves))
    return f"⏱ {title} — " + ("полпары (один урок)" if r.bool("on") else "вся пара")


@op("bells_parse")
async def op_bells_parse(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    """Разобрать звонки из текста (как в колледже пишут) — без сохранения: приложение покажет, что поняло."""
    bells = parse_bell_list(r.text("text", ""))
    if bells is None:
        raise ApiError(
            "Не понял время. Пиши каждую пару с номером: «I пара 8:30–9:15, 9:20–10:05» "
            "или «1 пара: начало 8:30, конец 10:05» — до 8 пар, по порядку"
        )
    r.body["_data"] = {"bell_list": [b.as_dict() for b in bells]}
    return f"🔔 Понял пар: {len(bells)} — проверь и нажми «Сохранить»"


@op("study_start")
async def op_study_start(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    text = r.text("text", "")
    if not text:
        await repo.update_semester(user.id, user.semester_id, study_start=None)
        return "📅 Начало занятий — по умолчанию"
    day = parse_date(text, today_of(user))
    if day is None:
        raise ApiError("Не понял дату. Пример: 01.09")
    await repo.update_semester(user.id, user.semester_id, study_start=day.isoformat())
    return f"📅 Занятия с {day:%d.%m.%Y}"


@op("parity")
async def op_parity(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    """Эта неделя (или неделя с датой date) — числитель/знаменатель; дальше чередуются сами."""
    parity = ODD if r.int("parity", 1, 2) == ODD else EVEN
    table = await repo.timetable(user)
    if table is None:
        raise ApiError("Сначала заполни расписание")
    day = _day(r, user) if r.has("date") else today_of(user)
    monday = week_of(day)[0]
    await repo.update_semester(user.id, user.semester_id, week_flip=table.flip_for(monday, parity))
    return f"✅ Неделя {monday:%d.%m}–{monday + timedelta(days=6):%d.%m} — {PARITY_LABEL[parity]}"


@op("hours")
async def op_hours(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    hours, problems = parse_hours(r.text("text"), await lesson_subjects(repo, user))
    if not hours:
        raise ApiError(problems_text(problems) if problems else "Не нашёл чисел")
    labs = {sid: lab for sid, (_, lab) in hours.items() if lab is not None}
    await repo.set_hours(user, {sid: total for sid, (total, _) in hours.items()}, labs)
    return f"⏱ Записал часы: {len(hours)}" + ("\n⚠️ " + problems_text(problems) if problems else "")


@op("subgroup")
async def op_subgroup(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    value = r.int("value", 0, 2)
    await repo.update_user(user.id, subgroup=value)
    return f"👥 Подгруппа: {value}" if value else "👥 Подгруппы выключены"


# ---------------------------------------------------------------- практика


@op("practice_add")
async def op_practice_add(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    from ..handlers.practice import split_title

    kind = r.body.get("kind") if r.body.get("kind") in PRACTICE_KINDS else "other"
    text = r.text("text")
    parsed = parse_range(text, today_of(user))
    if parsed is None:
        raise ApiError("Не понял даты. Пример: 02.03–28.03")
    name = split_title(text) or PRACTICE_LABEL.get(kind, "Практика")
    subject = await repo.add_practice(user, name, kind, *parsed)
    if subject is None:
        raise ApiError(f"«{name}» уже есть — напиши другое название вместе с датами")
    return f"🏭 Добавил: {name}, {fmt_range(subject.practice_start, subject.practice_end)}. В эти дни пар нет."


@op("practice_set")
async def op_practice_set(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    subject = await _subject(repo, user, r.int("id"))
    if not subject.practice:
        raise ApiError("Это не практика")
    if r.has("dates"):
        parsed = parse_range(r.text("dates"), today_of(user))
        if parsed is None:
            raise ApiError("Не понял даты. Пример: 02.03–28.03")
        await repo.update_subject(
            user, subject.id, practice_start=parsed[0].isoformat(), practice_end=parsed[1].isoformat()
        )
        return f"📅 Практика: {fmt_range(parsed[0].isoformat(), parsed[1].isoformat())}"
    if r.has("mode"):
        mode = PRACTICE_CREDIT if r.body["mode"] == PRACTICE_CREDIT else PRACTICE_MARK
        await repo.update_subject(user, subject.id, practice_mode=mode, practice_grade=None, credit=None)
        return "Практика: зачтено / не зачтено" if mode == PRACTICE_CREDIT else "Практика: отметкой"
    if r.has("credit"):
        value = r.body["credit"]
        await repo.update_subject(user, subject.id, credit=None if value is None else bool(value))
        return "🏁 Отметка сохранена"
    value = r.opt_int("mark")
    if value is not None:
        check_grade(user, value)
    await repo.update_subject(user, subject.id, practice_grade=value)
    return f"🏁 Отметка за практику: {value}" if value is not None else "🗑 Отметка убрана"


# ---------------------------------------------------------------- настройки


@op("settings")
async def op_settings(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    fields: dict[str, Any] = {}
    if r.has("remind_every"):
        fields["remind_every"] = r.int("remind_every", 0, 3)
        fields["snooze_until"] = None
    if r.has("remind_time"):
        at = parse_hhmm(r.text("remind_time"))
        if at is None:
            raise ApiError("Не похоже на время. Пример: 19:30")
        fields["remind_time"] = at.strftime("%H:%M")
    if r.has("digest_time"):
        at = parse_hhmm(r.text("digest_time"))
        if at is None:
            raise ApiError("Не похоже на время. Пример: 7:30")
        fields["digest_time"] = at.strftime("%H:%M")
        if at.strftime("%H:%M") != user.digest_time:
            fields["digest_seen"] = None  # новое время сегодня ещё впереди — пусть придёт
    if r.has("stip_base"):
        fields["stip_base"] = _stip_base(r.body["stip_base"])
    if r.has("stip_rules"):
        from ..stipend import check_rules, format_rules

        raw = r.body["stip_rules"]
        if raw is None:
            fields["stip_rules"] = None
        else:
            try:
                fields["stip_rules"] = format_rules(check_rules(raw, user.scale))
            except ValueError as exc:
                raise ApiError(str(exc)) from None
    for key in ("skip_sunday", "works_reminders", "digest_on"):
        if r.has(key):
            fields[key] = r.bool(key)
    if r.has("tz"):
        parsed = parse_tz(r.text("tz"))
        if parsed is None:
            raise ApiError("Не знаю такой пояс. Пример: Europe/Minsk или +3")
        fields["tz"] = parsed[0]
    if r.has("calc_mode"):
        fields["calc_mode"] = CALC_MEAN if r.body["calc_mode"] == CALC_MEAN else CALC_SSO
    if r.has("final_mode"):
        fields["final_mode"] = FINAL_EXAM if r.body["final_mode"] == FINAL_EXAM else FINAL_AVG
    if r.has("scale"):
        scale = r.int("scale")
        if scale not in SCALES:
            raise ApiError("Шкала бывает 10 или 5")
        if scale != user.scale:
            if await repo.max_grade(user) > scale:
                raise ApiError(f"Есть оценки выше {scale} — сначала удали или исправь их")
            fields["scale"], fields["pass_mark"] = scale, SCALES[scale]
    if r.has("pass_mark"):
        fields["pass_mark"] = r.int("pass_mark", 1, fields.get("scale", user.scale))
    if fields:
        await repo.update_user(user.id, **fields)
    return "✅ Сохранил"


def _stip_base(value: Any) -> float | None:
    from ..stipend import MAX_BASE

    if value in (None, ""):
        return None
    try:
        number = float(str(value).replace(",", ".").replace(" ", ""))
    except ValueError:
        raise ApiError("Базовая стипендия — число, например 120 или 120,50") from None
    if not 0 < number <= MAX_BASE:
        raise ApiError("Базовая стипендия — больше нуля")
    return round(number, 2)


@op("digest_test")
async def op_digest_test(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    """Прислать сводку прямо сейчас — посмотреть, как она выглядит (на сегодня или ближайший учебный день)."""
    if bot is None:
        raise ApiError("Сейчас не получится")
    from ..digest import build_digest, keyboard

    day = today_of(user)
    for _ in range(8):
        text = await build_digest(repo, user, day)
        if text is not None:
            await bot.send_message(user.id, text, reply_markup=keyboard())
            return "☀️ Прислал сводку в чат"
        day += timedelta(days=1)
    raise ApiError("На ближайшую неделю пар нет — сводке нечего показать")


@op("look")
async def op_look(repo: Repo, user: User, r: Req, bot: Bot | None) -> None:
    """Оформление: присылают целиком (что выбрано), неизвестное отбрасываем. Пустое — как было по умолчанию."""
    from .. import look

    await repo.update_user(user.id, look=look.dump(look.clean(r.body.get("look"))))


@op("phone_link")
async def op_phone_link(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    """Личная ссылка на приложение вне Telegram (для экрана «Домой»). Старая перестаёт работать."""
    from .. import screens, webkey

    if bot is None:
        raise ApiError("Сейчас не получится")
    if not webkey.stable(screens.WEBAPP_URL):
        raise ApiError("Нужен постоянный адрес приложения (WEBAPP_URL в .env), а сейчас он временный")
    key = webkey.new_key()
    await repo.update_user(user.id, web_key=webkey.key_hash(key))
    await bot.send_message(user.id, webkey.phone_text(f"{screens.WEBAPP_URL}/?key={key}"))
    return "📲 Прислал ссылку в чат — открой её в Safari"


@op("export")
async def op_export(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    if bot is None:
        raise ApiError("Экспорт сейчас недоступен")
    from aiogram.types import BufferedInputFile

    from ..export import build_xlsx

    data, filename = await build_xlsx(repo, user)
    await bot.send_document(
        user.id, BufferedInputFile(data, filename=filename), caption="📤 Оценки и итоги семестра — таблица Excel."
    )
    return "📤 Файл Excel отправил в чат с ботом"


@op("wipe")
async def op_wipe(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    if r.text("confirm", "") != "УДАЛИТЬ":
        raise ApiError("Нужно подтверждение")
    name, username = user.name, user.username
    await repo.delete_user(user.id)
    await repo.ensure_user(user.id, name, username)
    return "🗑 Все данные удалены. Начнём заново!"


# ---------------------------------------------------------------- архив и новый семестр


@op("archive")
async def op_archive(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    if not await repo.list_subjects(user.id, user.semester_id):
        raise ApiError("В семестре нет предметов — архивировать нечего")
    previous = user.semester_id
    new = await repo.start_new_semester(user)
    r.body["_previous"] = previous
    return f"🗂 Семестр в архиве. Начался: {new.label}"


@op("copy_subjects")
async def op_copy(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    if await repo.list_subjects(user.id, user.semester_id):
        raise ApiError("Предметы уже есть")
    source = r.int("from")
    if source == user.semester_id or await repo.get_semester(user.id, source) is None:
        raise ApiError("Нет такого семестра")
    copied = await repo.copy_subjects(user, source, user.semester_id or 0)
    return f"📋 Перенёс {plural(copied, SUBJECT_FORMS)} — оценки начнутся заново"


@op("archive_ask")
async def op_archive_ask(repo: Repo, user: User, r: Req, bot: Bot | None) -> None:
    await repo.update_semester(user.id, user.semester_id, archive_asked_at=clock.now())


# ---------------------------------------------------------------- расписание и замены с сайта колледжа


async def _fetch(url: str):
    from .. import source

    if not url:
        raise ApiError("Вставь ссылку на расписание")
    try:
        return await source.fetch(url)
    except source.SourceError as exc:
        raise ApiError(str(exc)) from None


def _links(links: list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"title": t[:80], "url": u} for t, u in links]


@op("site_scan")
async def op_site_scan(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    """Скачать расписание по ссылке и показать, какие группы в нём есть."""
    from .. import source

    f = await _fetch(r.text("url", ""))
    try:
        result = await source.load_schedule(f)
    except source.SourceError as exc:
        raise ApiError(str(exc)) from None
    groups = [{"name": w.group, "pairs": w.count} for w in result.weeks]
    r.body["_data"] = {"url": f.url, "groups": groups, "links": _links(result.links)}
    if groups:
        return f"Нашёл групп: {len(groups)} — выбери свою"
    if result.links:
        return "Это страница сайта — выбери на ней файл с расписанием"
    raise ApiError(
        "Не нашёл в файле расписания групп. Такой формат я пока не понимаю — заполни расписание вручную "
        "(вкладка «Расписание» → «Изменить неделю»)"
    )


async def _site_week(r: Req):
    from .. import source

    f = await _fetch(r.text("url", ""))
    group = r.text("group", "")
    if not group:
        raise ApiError("Выбери группу")
    try:
        weeks = (await source.load_schedule(f)).weeks
    except source.SourceError as exc:
        raise ApiError(str(exc)) from None
    week = source.find_week(weeks, group)
    if week is None:
        raise ApiError(f"Группы «{group}» в файле нет")
    return f, week


@op("site_preview")
async def op_site_preview(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    """Неделя группы в формате бота и какие предметы будут созданы — до сохранения."""
    from ..source.sync import preview

    f, week = await _site_week(r)
    p = preview(week, await lesson_subjects(repo, user))
    r.body["_data"] = {
        "url": f.url,
        "group": week.group,
        "text": p.text,
        "create": p.create,
        "matched": [{"from": a, "to": b} for a, b in p.matched],
        "electives": p.electives,
        "pairs": p.pairs,
    }
    return f"{week.group}: пар в неделю — {p.pairs}"


@op("site_apply")
async def op_site_apply(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    """Поставить расписание: создать недостающие предметы и записать неделю."""
    from ..source.sync import preview, week_rooms

    user = await repo.ensure_semester(user)
    f, week = await _site_week(r)
    p = preview(week, await lesson_subjects(repo, user))
    text = r.text("text", "") or p.text
    if not has_day_prefix(text):
        raise ApiError("Начни с дня недели: «Пн: …»")
    created: list[str] = []
    if p.create:
        added, _ = await repo.add_subjects(user, p.create, okr_count=r.int("okr", 0, MAX_OKR, default=1))
        created = [s.name for s in added]
    parsed, problems = parse_week(text, await lesson_subjects(repo, user))
    days = {wd: x.entries for wd, x in parsed.items()}
    if not days:
        raise ApiError(problems_text(problems) if problems else "Не нашёл пар")
    count = await repo.set_lessons(
        user,
        days,
        {wd: x.kinds for wd, x in parsed.items()},
        {wd: x.titles for wd, x in parsed.items()},
        week_rooms(week),
    )
    fields: dict[str, Any] = {"src_url": f.url, "src_group": week.group, "src_hash": f.digest, "src_seen": f.digest}
    user = await repo.update_user(user.id, **fields)
    notice = f"✅ Расписание {week.group} поставлено — пар: {count}"
    if not user.chg_url:
        from ..source.sync import discover_changes

        try:
            found = await asyncio.wait_for(discover_changes(repo, user, bot, force=True), 30)
        except Exception:  # noqa: BLE001 — замены не главное, расписание уже стоит
            found = None
        if found is not None:
            notice += "\n🔁 Нашёл на сайте файл замен — буду ставить их сам"
    if created:
        notice += f"\n➕ Новые предметы: {', '.join(created[:12])}" + ("…" if len(created) > 12 else "")
        notice += "\nПереименовать можно в карточке предмета — в расписании имя поменяется само"
    return notice + ("\n⚠️ " + problems_text(problems) if problems else "")


@op("site_changes")
async def op_site_changes(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    """Настроить замены: ссылка, группа, ставить ли самому. Сразу проверяет файл и ставит замены."""
    from .. import source
    from ..source.sync import connect_changes

    url = r.text("url", "")
    auto = r.bool("auto") if r.has("auto") else True
    if not url:
        await repo.update_user(user.id, chg_url=None, chg_seen=None, chg_auto=False)
        return "🔕 Замены с сайта выключены"
    group = r.text("group", "") or user.src_group or ""
    if not group:
        raise ApiError("Сначала выбери свою группу")
    f = await _fetch(url)
    today = today_of(user)
    try:
        doc, links = await source.load_changes(f, today)
    except source.SourceError as exc:
        raise ApiError(str(exc)) from None
    if not doc.rows:
        if links:
            r.body["_data"] = {"links": _links(links)}
            return "Это страница сайта — выбери на ней файл с заменами"
        raise ApiError("Не нашёл в файле замен ни одной группы. Такой формат я пока не понимаю")
    done = await connect_changes(repo, user, f, doc, group, auto, bot)
    r.body["_data"] = done.data
    return done.notice


@op("site_off")
async def op_site_off(repo: Repo, user: User, r: Req, bot: Bot | None) -> str:
    await repo.update_user(user.id, src_url=None, src_hash=None, src_seen=None, chg_url=None, chg_seen=None)
    return "🔕 Сайт колледжа отключён — расписание осталось как есть"
