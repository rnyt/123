"""Ответы на вопросы из уведомлений о заменах (моя подгруппа, «это ЛР или ПР?») и кнопка утренней сводки."""

from __future__ import annotations

from datetime import date

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ..callbacks import Site
from ..context import Ctx
from ..digest import DIGEST_OFF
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
            done = await sync_changes(ctx.repo, user, force=True)
        except SourceError as exc:
            await cq.answer(f"Подгруппу запомнил. Сайт: {exc}", show_alert=True)
            return
        await cq.answer(f"Запомнил: {callback_data.v}-я подгруппа")
        if done and isinstance(cq.message, Message):
            first, *rest = done
            await cq.message.edit_text(changes_message(first), reply_markup=changes_keyboard(first, _app()))
            for applied in rest:
                await cq.message.answer(changes_message(applied), reply_markup=changes_keyboard(applied, _app()))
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


@router.callback_query(F.data == DIGEST_OFF)
async def digest_off(cq: CallbackQuery, ctx: Ctx) -> None:
    """«🔕 Не присылать утром» под утренней сводкой. Включить обратно — в приложении, «Ещё»."""
    await ctx.repo.update_user(ctx.user.id, digest_on=False)
    await cq.answer("Больше не пришлю. Включить — в приложении: Ещё → Утренняя сводка", show_alert=True)
    if isinstance(cq.message, Message):
        from contextlib import suppress

        from aiogram.exceptions import TelegramAPIError

        with suppress(TelegramAPIError):
            await cq.message.edit_reply_markup(reply_markup=None)
