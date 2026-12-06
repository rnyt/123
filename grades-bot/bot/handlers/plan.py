"""Раздел «🗓 Расписание»: пары на день и неделю, правка, замены, время пар, часы, начало занятий."""

from __future__ import annotations

import re
from datetime import timedelta

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from .. import plan_screens as ps
from .. import screens
from ..callbacks import Plan, Subj
from ..context import Ctx
from ..dates import fmt_day, parse_date
from ..logic import plural
from ..plan_text import PAIR_FORMS, now_local
from ..schedule import (
    EVEN,
    MAX_HOURS,
    ODD,
    PARITY_LABEL,
    WEEKDAYS,
    bells_to_text,
    has_day_prefix,
    load_bell_list,
    parse_bell_list,
    parse_day,
    parse_hours,
    parse_week,
    week_of,
)
from ..screens import esc
from ..states import Sch
from .common import NOT_FOUND, Event, go_main

router = Router(name="plan")

MAX_OFFSET = 200


def _clamp(offset: int) -> int:
    return max(-MAX_OFFSET, min(MAX_OFFSET, offset))


async def lesson_subjects(ctx: Ctx) -> list:
    """Предметы, которые бывают парами в расписании и считаются часами (без практики)."""
    return [s for s in await ctx.repo.list_subjects(ctx.user.id, ctx.user.semester_id) if not s.practice]


def problems_notice(problems: list[str], limit: int = 6) -> str:
    shown = [f"• {esc(p)}" for p in problems[:limit]]
    if len(problems) > limit:
        shown.append(f"…и ещё {len(problems) - limit}")
    return "⚠️ <b>Не понял:</b>\n" + "\n".join(shown)


def saved_notice(days: dict[int, list], count: int) -> str:
    names = ", ".join(WEEKDAYS[d] for d in sorted(days))
    return f"✅ Сохранил: {names} — {plural(count, PAIR_FORMS)}"


async def save_week(ctx: Ctx, text: str) -> tuple[bool, str]:
    """Сохранить расписание на неделю из текста. (успех, сообщение)."""
    subjects = await lesson_subjects(ctx)
    if not subjects:
        return False, "Сначала добавь предметы — «➕ Предмет»."
    if not has_day_prefix(text):
        return False, "⚠️ Начни с дня недели: <code>Пн: Матан, Физика</code> — каждый день с новой строки."
    parsed, problems = parse_week(text, subjects)
    days = {wd: p.entries for wd, p in parsed.items()}
    notice = []
    if days:
        count = await ctx.repo.set_lessons(
            ctx.user, days, {wd: p.kinds for wd, p in parsed.items()}, {wd: p.titles for wd, p in parsed.items()}
        )
        notice.append(saved_notice(days, count))
    if problems:
        notice.append(problems_notice(problems))
    return bool(days), "\n".join(notice)


# ---------------------------------------------------------------- просмотр


@router.callback_query(Plan.filter(F.a == "day"))
async def plan_day(cq: CallbackQuery, callback_data: Plan, ctx: Ctx) -> None:
    await ctx.mode()
    await ctx.show(cq, await ps.plan_screen(ctx.repo, ctx.user, _clamp(callback_data.v)))


@router.callback_query(Plan.filter(F.a == "subgr"))
async def plan_subgroup(cq: CallbackQuery, callback_data: Plan, ctx: Ctx) -> None:
    """Подгруппа для ЛР/ПР: не делимся → 1-я → 2-я → не делимся."""
    value = (ctx.user.subgroup + 1) % 3
    ctx.user = await ctx.repo.update_user(ctx.user.id, subgroup=value)
    notice = f"👥 Теперь ты в {value}-й подгруппе — чужие ЛР/ПР скрою." if value else "👥 Подгруппы выключены."
    await ctx.mode()
    await ctx.show(cq, await ps.plan_screen(ctx.repo, ctx.user, _clamp(callback_data.v), notice))


@router.callback_query(Plan.filter(F.a == "week"))
async def plan_week(cq: CallbackQuery, callback_data: Plan, ctx: Ctx) -> None:
    await ctx.mode()
    await ctx.show(cq, await ps.week_screen(ctx.repo, ctx.user, _clamp(callback_data.v)))


@router.callback_query(Plan.filter(F.a.in_({"par1", "par2"})))
async def plan_parity(cq: CallbackQuery, callback_data: Plan, ctx: Ctx) -> None:
    """«Эта неделя — знаменатель»: дальше недели чередуются сами."""
    offset = max(-60, min(60, callback_data.v))
    await ctx.mode()
    notice = await set_week_parity(ctx, offset, ODD if callback_data.a == "par1" else EVEN)
    await ctx.show(cq, await ps.week_screen(ctx.repo, ctx.user, offset, notice))


async def set_week_parity(ctx: Ctx, week_offset: int, parity: int) -> str:
    table = await ctx.repo.timetable(ctx.user)
    if table is None:
        return ""
    day = week_of(now_local(ctx.user).date())[0] + timedelta(weeks=week_offset)
    await ctx.repo.update_semester(ctx.user.id, ctx.user.semester_id, week_flip=table.flip_for(day, parity))
    following = day + timedelta(weeks=1)
    other = PARITY_LABEL[EVEN if parity == ODD else ODD]
    return (
        f"✅ Неделя {day:%d.%m}–{day + timedelta(days=6):%d.%m} — {PARITY_LABEL[parity]}, "
        f"с {following:%d.%m} — {other}, и дальше по очереди."
    )


@router.callback_query(Plan.filter(F.a == "flip"))
async def plan_flip(cq: CallbackQuery, callback_data: Plan, ctx: Ctx) -> None:
    semester = await ctx.repo.get_semester(ctx.user.id, ctx.user.semester_id)
    if semester is not None:
        await ctx.repo.update_semester(ctx.user.id, semester.id, week_flip=not semester.week_flip)
    await ctx.mode()
    await ctx.show(cq, await ps.week_screen(ctx.repo, ctx.user, _clamp(callback_data.v), "🔀 Поменял местами."))


# ---------------------------------------------------------------- правка расписания


@router.callback_query(Plan.filter(F.a == "edit"))
async def plan_edit(cq: CallbackQuery, ctx: Ctx) -> None:
    await ctx.mode(Sch.week)
    await ctx.show(cq, await ps.edit_screen(ctx.repo, ctx.user))


@router.message(Sch.week, F.text)
async def plan_week_text(message: Message, ctx: Ctx) -> None:
    ok, notice = await save_week(ctx, message.text or "")
    if ok:
        await ctx.mode()
        await ctx.show(message, await ps.week_screen(ctx.repo, ctx.user, 0, notice))
        return
    await ctx.show(message, await ps.edit_screen(ctx.repo, ctx.user, notice))


@router.callback_query(Plan.filter(F.a == "wd"))
async def plan_weekday(cq: CallbackQuery, callback_data: Plan, ctx: Ctx) -> None:
    wd = min(max(callback_data.v, 0), 6)
    await ctx.mode(Sch.day, wd=wd)
    await ctx.show(cq, await ps.weekday_screen(ctx.repo, ctx.user, wd))


@router.message(Sch.day, F.text)
async def plan_weekday_text(message: Message, ctx: Ctx) -> None:
    wd = int((await ctx.data()).get("wd") or 0)
    text = message.text or ""
    if has_day_prefix(text):  # прислали несколько дней сразу — тоже хорошо
        ok, notice = await save_week(ctx, text)
        if ok:
            await ctx.mode()
            await ctx.show(message, await ps.week_screen(ctx.repo, ctx.user, 0, notice))
        else:
            await ctx.show(message, await ps.weekday_screen(ctx.repo, ctx.user, wd, notice))
        return
    subjects = await lesson_subjects(ctx)
    parsed = parse_day(text, subjects)
    if parsed.problems and not parsed.entries:
        await ctx.show(message, await ps.weekday_screen(ctx.repo, ctx.user, wd, problems_notice(parsed.problems)))
        return
    count = await ctx.repo.set_lessons(ctx.user, {wd: parsed.entries}, {wd: parsed.kinds}, {wd: parsed.titles})
    notice = f"✅ {WEEKDAYS[wd]}: {plural(count, PAIR_FORMS)}"
    if parsed.problems:
        notice += "\n" + problems_notice(parsed.problems)
    await ctx.mode(Sch.week)
    await ctx.show(message, await ps.edit_screen(ctx.repo, ctx.user, notice))


@router.callback_query(Plan.filter(F.a == "wdclr"))
async def plan_weekday_clear(cq: CallbackQuery, callback_data: Plan, ctx: Ctx) -> None:
    wd = min(max(callback_data.v, 0), 6)
    await ctx.repo.set_lessons(ctx.user, {wd: []})
    await ctx.mode(Sch.week)
    await ctx.show(cq, await ps.edit_screen(ctx.repo, ctx.user, f"🗑 {WEEKDAYS[wd]} — пар больше нет."))


@router.callback_query(Plan.filter(F.a == "clear"))
async def plan_clear(cq: CallbackQuery, ctx: Ctx) -> None:
    await ctx.mode()
    await ctx.show(cq, ps.clear_confirm_screen())


@router.callback_query(Plan.filter(F.a == "clear_yes"))
async def plan_clear_yes(cq: CallbackQuery, ctx: Ctx) -> None:
    await ctx.repo.set_lessons(ctx.user, {wd: [] for wd in range(7)})
    await ctx.mode(Sch.week)
    await ctx.show(cq, await ps.edit_screen(ctx.repo, ctx.user, "🗑 Расписание очищено."))


# ---------------------------------------------------------------- замены


async def _change(event: Event, ctx: Ctx, offset: int, notice: str | None = None) -> None:
    offset = _clamp(offset)
    await ctx.mode(Sch.change, off=offset)
    await ctx.show(event, await ps.change_screen(ctx.repo, ctx.user, offset, notice))


def _day(ctx: Ctx, offset: int):
    return now_local(ctx.user).date() + timedelta(days=offset)


@router.callback_query(Plan.filter(F.a == "chg"))
async def plan_change(cq: CallbackQuery, callback_data: Plan, ctx: Ctx) -> None:
    await _change(cq, ctx, callback_data.v)


@router.callback_query(Plan.filter(F.a == "chgclr"))
async def plan_change_clear(cq: CallbackQuery, callback_data: Plan, ctx: Ctx) -> None:
    day = _day(ctx, _clamp(callback_data.v))
    await ctx.repo.clear_change(ctx.user, day.isoformat())
    await _change(cq, ctx, callback_data.v, f"↩️ {fmt_day(day)} — снова как по расписанию.")


@router.callback_query(Plan.filter(F.a == "chgnone"))
async def plan_change_none(cq: CallbackQuery, callback_data: Plan, ctx: Ctx) -> None:
    day = _day(ctx, _clamp(callback_data.v))
    await ctx.repo.set_change(ctx.user, day.isoformat(), [])
    await _change(cq, ctx, callback_data.v, f"✖️ {fmt_day(day)} — пар не будет.")


@router.message(Sch.change, F.text)
async def plan_change_text(message: Message, ctx: Ctx) -> None:
    offset = int((await ctx.data()).get("off") or 0)
    text = (message.text or "").strip()
    today = now_local(ctx.user).date()
    subjects = await lesson_subjects(ctx)
    target = parse_date(text, today) if not any(ch.isalpha() for ch in text) else None
    if target is None and len(text.split()) <= 3:
        target = parse_date(text, today)  # «15 ноября»
    if target is not None:
        await _change(message, ctx, (target - today).days)
        return
    day = today + timedelta(days=offset)
    if text.lower() in {"нет", "отмена", "нет пар", "-"}:
        await ctx.repo.set_change(ctx.user, day.isoformat(), [])
        await _change(message, ctx, offset, f"✖️ {fmt_day(day)} — пар не будет.")
        return
    parsed = parse_day(text, subjects, allow_parity=False)
    if not parsed.entries:
        await _change(message, ctx, offset, problems_notice(parsed.problems or [text[:30]]))
        return
    await ctx.repo.set_change(ctx.user, day.isoformat(), [(pair, sid) for pair, _, sid in parsed.entries if sid])
    notice = f"🔁 Замены на {fmt_day(day)} сохранены."
    if parsed.problems:
        notice += "\n" + problems_notice(parsed.problems)
    await _change(message, ctx, offset, notice)


# ---------------------------------------------------------------- время пар


@router.callback_query(Plan.filter(F.a == "bells"))
async def plan_bells(cq: CallbackQuery, ctx: Ctx) -> None:
    await ctx.mode(Sch.bells)
    await ctx.show(cq, ps.bells_screen(ctx.user, load_bell_list(ctx.user.bells)))


@router.callback_query(Plan.filter(F.a == "bellsdef"))
async def plan_bells_default(cq: CallbackQuery, ctx: Ctx) -> None:
    ctx.user = await ctx.repo.update_user(ctx.user.id, bells=None)
    await ctx.mode(Sch.bells)
    await ctx.show(cq, ps.bells_screen(ctx.user, load_bell_list(None), "↩️ Вернул стандартное время."))


@router.message(Sch.bells, F.text)
async def plan_bells_text(message: Message, ctx: Ctx) -> None:
    bells = parse_bell_list(message.text or "")
    if bells is None:
        notice = (
            "⚠️ Не понял время. Пример: <code>8:00-9:30, 9:40-11:10</code> — пары по порядку, до 8 штук; "
            "с переменой внутри пары: <code>8:30-9:15/9:20-10:05</code>."
        )
        await ctx.show(message, ps.bells_screen(ctx.user, load_bell_list(ctx.user.bells), notice))
        return
    ctx.user = await ctx.repo.update_user(ctx.user.id, bells=bells_to_text(bells))
    await ctx.show(message, ps.bells_screen(ctx.user, bells, f"✅ Сохранил время {plural(len(bells), PAIR_FORMS)}."))


# ---------------------------------------------------------------- часы и начало занятий


async def save_hours(ctx: Ctx, text: str) -> str:
    subjects = await lesson_subjects(ctx)
    hours, problems = parse_hours(text, subjects)
    parts = []
    if hours:
        labs = {sid: lab for sid, (_, lab) in hours.items() if lab is not None}
        await ctx.repo.set_hours(ctx.user, {sid: total for sid, (total, _) in hours.items()}, labs)
        parts.append(f"✅ Записал часы: {plural(len(hours), ('предмет', 'предмета', 'предметов'))}")
    if problems:
        parts.append(problems_notice(problems))
    return "\n".join(parts) or "⚠️ Не нашёл чисел — отправь, например, <code>72 54 36</code>."


@router.callback_query(Plan.filter(F.a == "hours"))
async def plan_hours(cq: CallbackQuery, ctx: Ctx) -> None:
    await ctx.mode(Sch.hours)
    await ctx.show(cq, await ps.hours_screen(ctx.repo, ctx.user))


@router.message(Sch.hours, F.text)
async def plan_hours_text(message: Message, ctx: Ctx) -> None:
    notice = await save_hours(ctx, message.text or "")
    await ctx.show(message, await ps.hours_screen(ctx.repo, ctx.user, notice))


@router.callback_query(Plan.filter(F.a == "start"))
async def plan_start(cq: CallbackQuery, ctx: Ctx) -> None:
    await ctx.mode(Sch.start)
    await ctx.show(cq, await ps.start_screen(ctx.repo, ctx.user))


@router.callback_query(Plan.filter(F.a == "startdef"))
async def plan_start_default(cq: CallbackQuery, ctx: Ctx) -> None:
    await ctx.repo.update_semester(ctx.user.id, ctx.user.semester_id, study_start=None)
    await ctx.mode(Sch.start)
    await ctx.show(cq, await ps.start_screen(ctx.repo, ctx.user, "↩️ Буду угадывать сам."))


@router.message(Sch.start, F.text)
async def plan_start_text(message: Message, ctx: Ctx) -> None:
    day = parse_date(message.text or "", now_local(ctx.user).date())
    if day is None:
        await ctx.show(
            message, await ps.start_screen(ctx.repo, ctx.user, "⚠️ Не понял дату. Пример: <code>01.09</code>")
        )
        return
    await ctx.repo.update_semester(ctx.user.id, ctx.user.semester_id, study_start=day.isoformat())
    await ctx.show(message, await ps.start_screen(ctx.repo, ctx.user, f"✅ Занятия с {fmt_day(day, with_year=True)}."))


# ---------------------------------------------------------------- часы из настроек предмета


@router.callback_query(Subj.filter(F.a == "hours"))
async def subject_hours(cq: CallbackQuery, callback_data: Subj, ctx: Ctx) -> None:
    subject = await ctx.repo.get_subject(ctx.user, callback_data.id)
    if subject is None:
        await go_main(cq, ctx, notice=NOT_FOUND)
        return
    await ctx.mode(Sch.subj_hours, sid=subject.id)
    await ctx.show(cq, ps.subject_hours_prompt(subject))


@router.message(Sch.subj_hours, F.text)
async def subject_hours_text(message: Message, ctx: Ctx) -> None:
    sid = int((await ctx.data()).get("sid") or 0)
    subject = await ctx.repo.get_subject(ctx.user, sid)
    if subject is None:
        await go_main(message, ctx, notice=NOT_FOUND)
        return
    text = (message.text or "").strip().lower().rstrip(".").removesuffix("часов").removesuffix("ч").strip()
    parsed, _ = parse_hours(text, [subject]) if re.fullmatch(r"\d+(?:\s*/\s*\d+)?", text) else ({}, [])
    if sid not in parsed:
        prompt = ps.subject_hours_prompt(subject)
        prompt.text = f"⚠️ Нужно число от 0 до {MAX_HOURS}, можно с ЛР: <code>72/16</code>.\n\n" + prompt.text
        await ctx.show(message, prompt)
        return
    value, lab = parsed[sid]
    await ctx.repo.set_hours(ctx.user, {sid: value}, {sid: lab} if lab is not None or value is None else None)
    await ctx.mode()
    notice = f"⏱ Часы: {value} ч" if value else "⏱ Часы стёрты"
    if value and lab:
        notice += f", из них ЛР и ПР {lab} ч"
    screen = await screens.subject_settings_screen(ctx.repo, ctx.user, sid, notice)
    if screen:
        await ctx.show(message, screen)
