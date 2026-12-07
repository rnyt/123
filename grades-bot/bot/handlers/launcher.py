"""Режим приложения: когда Mini App включено, чат — только вход в приложение.

Любое сообщение или нажатие старой кнопки показывает сводку и кнопку «📱 Открыть приложение».
Админ-панель владельца (/apanel) работает в чате как раньше — её роутер стоит раньше этого.
"""

from __future__ import annotations

from aiogram import Router
from aiogram.types import CallbackQuery, Message

from .. import screens
from ..context import Ctx

router = Router(name="launcher")


def app_mode(*_: object) -> bool:
    return screens.WEBAPP_URL is not None


router.message.filter(app_mode)
router.callback_query.filter(app_mode)


@router.message()
async def any_message(message: Message, ctx: Ctx) -> None:
    await ctx.mode()
    screen = await screens.main_screen(ctx.repo, ctx.user)
    await ctx.fresh(message, screen)


@router.callback_query()
async def any_button(cq: CallbackQuery, ctx: Ctx) -> None:
    await ctx.mode()
    await ctx.show(cq, await screens.main_screen(ctx.repo, ctx.user))
