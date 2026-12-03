"""Ответы на вопросы из уведомлений о заменах: моя подгруппа и «это ЛР или ПР?»."""

from __future__ import annotations

from datetime import date

from aiogram import Router
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ..callbacks import Site
from ..context import Ctx
from ..models import LAB, PRAC, WORK_SHORT
from ..source import SourceError
from ..source.sync import changes_keyboard, changes_message, set_pair_kind, sync_changes

router = Router(name="site")


def _day(value: int) -> date | None:
    try:
        return date(value // 10000, value // 100 % 100, value % 100)
    except ValueError:
        return None


@router.callback_query(Site.filter())
async def site_answer(cq: CallbackQuery, callback_data: Site, ctx: Ctx) -> None:
    from ..source.sync import _app

    if callback_data.a == "g" and callback_data.v in (1, 2):
        user = await ctx.repo.update_user(ctx.user.id, subgroup=callback_data.v)
        try:
            applied = await sync_changes(ctx.repo, user, force=True)
        except SourceError as exc:
            await cq.answer(f"Подгруппу запомнил. Сайт: {exc}", show_alert=True)
            return
        await cq.answer(f"Запомнил: {callback_data.v}-я подгруппа")
        if applied is not None and isinstance(cq.message, Message):
            await cq.message.edit_text(changes_message(applied), reply_markup=changes_keyboard(applied, _app()))
        return
    if callback_data.a == "k":
        day = _day(callback_data.d)
        kind = {1: LAB, 2: PRAC}.get(callback_data.v, "")
        if day is None or not await set_pair_kind(ctx.repo, ctx.user, day, callback_data.p, callback_data.s, kind):
            await cq.answer("Эта замена уже неактуальна", show_alert=True)
            return
        done = f"{WORK_SHORT[kind]} добавлена в предмет" if kind else "Обычная пара"
        await cq.answer(f"✅ {done}")
        if isinstance(cq.message, Message):
            markup = cq.message.reply_markup
            rows = [
                row
                for row in (markup.inline_keyboard if markup else [])
                if not any(b.callback_data and f":{callback_data.p}:{callback_data.s}" in b.callback_data for b in row)
            ]
            text = (cq.message.html_text or "") + f"\n✅ {callback_data.p}-я пара: {done.lower()}"
            await cq.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
        return
    await cq.answer()
