"""Практика: дни практики (в них нет пар), предмет-практика с оценками и отметкой руководителя."""

from __future__ import annotations

import re

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message
from aiogram.utils.callback_answer import CallbackAnswer

from .. import plan_screens as ps
from .. import screens
from ..callbacks import Prc, Subj
from ..context import Ctx
from ..dates import fmt_range, parse_range
from ..logic import MAX_NAME_LEN
from ..models import PRACTICE_CREDIT, PRACTICE_KINDS, PRACTICE_LABEL, PRACTICE_MARK
from ..plan_text import now_local
from ..screens import esc
from ..states import Sch
from .common import NOT_FOUND, Event, go_main, go_subject

router = Router(name="practice")

_MONTHS = r"(?:январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр|ноябр|декабр)[а-яё]*"
_DATE = rf"(?:\d{{1,2}}\s*[./]\s*\d{{1,2}}(?:\s*[./]\s*\d{{2,4}})?|\d{{1,2}}\s+{_MONTHS}(?:\s+\d{{4}})?)"
_DATE_WITH_PREP = re.compile(rf"(?:(?:^|(?<=\s))(?:с|по|до)\s+)?{_DATE}", re.IGNORECASE)


def split_title(text: str) -> str:
    """«Практика по программированию 02.03–28.03» → «Практика по программированию»."""
    rest = _DATE_WITH_PREP.sub(" ", text)
    rest = re.sub(r"\s+[-–—]+(?=\s|$)", " ", f" {rest} ")
    rest = re.sub(r"\s+", " ", rest).strip(" -–—:,.")
    return rest[:MAX_NAME_LEN].strip()


async def _practice(event: Event, ctx: Ctx, sid: int):
    subject = await ctx.repo.get_subject(ctx.user, sid)
    if subject is None or not subject.practice:
        await go_main(event, ctx, notice=NOT_FOUND)
        return None
    return subject


@router.callback_query(Prc.filter(F.a == "list"))
async def practice_list(cq: CallbackQuery, ctx: Ctx) -> None:
    await ctx.mode()
    await ctx.show(cq, await ps.practice_list_screen(ctx.repo, ctx.user))


@router.callback_query(Prc.filter(F.a == "new"))
async def practice_new(cq: CallbackQuery, ctx: Ctx) -> None:
    await ctx.mode()
    await ctx.show(cq, ps.practice_kind_screen())


@router.callback_query(Prc.filter(F.a == "kind"))
async def practice_kind(cq: CallbackQuery, callback_data: Prc, ctx: Ctx) -> None:
    kind = PRACTICE_KINDS[min(max(callback_data.v, 0), len(PRACTICE_KINDS) - 1)]
    await ctx.mode(Sch.prac_new, kind=kind)
    await ctx.show(cq, ps.practice_dates_prompt(PRACTICE_LABEL[kind], Prc(a="new")))


@router.message(Sch.prac_new, F.text)
async def practice_new_text(message: Message, ctx: Ctx) -> None:
    kind = (await ctx.data()).get("kind") or "other"
    text = message.text or ""
    parsed = parse_range(text, now_local(ctx.user).date())
    title = PRACTICE_LABEL.get(kind, "Практика")
    if parsed is None:
        notice = "⚠️ Не понял даты. Пример: <code>02.03–28.03</code>"
        await ctx.show(message, ps.practice_dates_prompt(title, Prc(a="new"), notice))
        return
    name = split_title(text) or title
    subject = await ctx.repo.add_practice(ctx.user, name, kind, *parsed)
    if subject is None:
        notice = f"⚠️ «{esc(name)}» уже есть — пришли другое название вместе с датами."
        await ctx.show(message, ps.practice_dates_prompt(title, Prc(a="new"), notice))
        return
    notice = (
        f"🏭 Добавил: <b>{esc(name)}</b>, {fmt_range(subject.practice_start, subject.practice_end)}. В эти дни пар нет."
    )
    await go_subject(message, ctx, subject.id, notice)


@router.callback_query(Prc.filter(F.a == "dates"))
async def practice_dates(cq: CallbackQuery, callback_data: Prc, ctx: Ctx) -> None:
    subject = await _practice(cq, ctx, callback_data.s)
    if subject is None:
        return
    await ctx.mode(Sch.prac_dates, sid=subject.id)
    now = fmt_range(subject.practice_start, subject.practice_end)
    await ctx.show(cq, ps.practice_dates_prompt(subject.name, Subj(a="v", id=subject.id), f"Сейчас: {now}", new=False))


@router.message(Sch.prac_dates, F.text)
async def practice_dates_text(message: Message, ctx: Ctx) -> None:
    subject = await _practice(message, ctx, int((await ctx.data()).get("sid") or 0))
    if subject is None:
        return
    parsed = parse_range(message.text or "", now_local(ctx.user).date())
    if parsed is None:
        notice = "⚠️ Не понял даты. Пример: <code>02.03–28.03</code>"
        await ctx.show(message, ps.practice_dates_prompt(subject.name, Subj(a="v", id=subject.id), notice, new=False))
        return
    start, end = parsed
    await ctx.repo.update_subject(ctx.user, subject.id, practice_start=start.isoformat(), practice_end=end.isoformat())
    await go_subject(message, ctx, subject.id, f"📅 Практика: {fmt_range(start.isoformat(), end.isoformat())}")


# ---------------------------------------------------------------- отметка за практику


async def _mark(event: Event, ctx: Ctx, sid: int, notice: str | None = None) -> None:
    screen = await screens.practice_mark_screen(ctx.repo, ctx.user, sid, notice)
    if screen is None:
        await go_main(event, ctx, notice=NOT_FOUND)
        return
    await ctx.mode(Sch.prac_mark, sid=sid)
    await ctx.show(event, screen)


def _result_notice(value: int | None, pass_mark: int) -> str:
    if value is None:
        return "🗑 Отметка за практику убрана"
    if value >= pass_mark:
        return f"🏁 Отметка за практику: <b>{value}</b> — практика сдана ✅"
    return f"🆘 Отметка за практику: <b>{value}</b> — ниже {pass_mark}, это задолженность"


@router.callback_query(Prc.filter(F.a == "mark"))
async def practice_mark(cq: CallbackQuery, callback_data: Prc, ctx: Ctx) -> None:
    await _mark(cq, ctx, callback_data.s)


@router.callback_query(Prc.filter(F.a == "setm"))
async def practice_set_mark(cq: CallbackQuery, callback_data: Prc, ctx: Ctx, callback_answer: CallbackAnswer) -> None:
    subject = await _practice(cq, ctx, callback_data.s)
    if subject is None:
        return
    if not ctx.user.grade_min <= callback_data.v <= ctx.user.grade_max:
        callback_answer.text = "Такой отметки нет"
        return
    await ctx.repo.update_subject(ctx.user, subject.id, practice_grade=callback_data.v)
    await go_subject(cq, ctx, subject.id, _result_notice(callback_data.v, ctx.user.pass_mark))


@router.message(Sch.prac_mark, F.text)
async def practice_mark_text(message: Message, ctx: Ctx) -> None:
    sid = int((await ctx.data()).get("sid") or 0)
    subject = await _practice(message, ctx, sid)
    if subject is None:
        return
    text = (message.text or "").strip()
    if subject.practice_mode == PRACTICE_CREDIT or not text.isdigit():
        await _mark(message, ctx, sid, "👇 Выбери кнопкой ниже.")
        return
    value = int(text)
    if not ctx.user.grade_min <= value <= ctx.user.grade_max:
        await _mark(message, ctx, sid, f"⚠️ Отметка от {ctx.user.grade_min} до {ctx.user.grade_max}.")
        return
    await ctx.repo.update_subject(ctx.user, subject.id, practice_grade=value)
    await go_subject(message, ctx, subject.id, _result_notice(value, ctx.user.pass_mark))


@router.callback_query(Prc.filter(F.a.in_({"pass", "fail"})))
async def practice_credit(cq: CallbackQuery, callback_data: Prc, ctx: Ctx) -> None:
    subject = await _practice(cq, ctx, callback_data.s)
    if subject is None:
        return
    passed = callback_data.a == "pass"
    await ctx.repo.update_subject(ctx.user, subject.id, credit=passed)
    notice = "🏁 Практика зачтена ✅" if passed else "🆘 Практика не зачтена — это задолженность"
    await go_subject(cq, ctx, subject.id, notice)


@router.callback_query(Prc.filter(F.a == "clear"))
async def practice_clear(cq: CallbackQuery, callback_data: Prc, ctx: Ctx) -> None:
    subject = await _practice(cq, ctx, callback_data.s)
    if subject is None:
        return
    await ctx.repo.update_subject(ctx.user, subject.id, practice_grade=None, credit=None)
    await _mark(cq, ctx, subject.id, "🗑 Убрал.")


@router.callback_query(Prc.filter(F.a == "mode"))
async def practice_mode(cq: CallbackQuery, callback_data: Prc, ctx: Ctx) -> None:
    subject = await _practice(cq, ctx, callback_data.s)
    if subject is None:
        return
    mode = PRACTICE_MARK if subject.practice_mode == PRACTICE_CREDIT else PRACTICE_CREDIT
    await ctx.repo.update_subject(ctx.user, subject.id, practice_mode=mode, practice_grade=None, credit=None)
    notice = "Теперь практика оценивается «зачтено / не зачтено»." if mode == PRACTICE_CREDIT else "Теперь — отметкой."
    await _mark(cq, ctx, subject.id, notice)
