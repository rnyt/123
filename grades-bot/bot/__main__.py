"""Запуск: python -m bot"""

from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import PRODUCTION, TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError

from .access import Access
from .app import build_dispatcher
from .commands import setup_bot_profile, setup_menu_button
from .config import Config, load_config
from .db import connect
from .panel import Panel
from .reminders import reminder_loop
from .repo import Repo
from .screens import set_webapp_url
from .source.sync import site_loop
from .storage import SQLiteStorage

try:
    from .lowmem import is_enabled as low_memory
except ImportError:  # bot/lowmem.py не загрузили на хостинг

    def low_memory() -> bool:
        return False


log = logging.getLogger("bot")


async def start_tunnel(bot: Bot, config: Config, panel: Panel) -> None:
    """WEBAPP_URL=auto: поднять туннель (localhost.run или Cloudflare) и ставить кнопку на каждый новый адрес."""
    from pathlib import Path

    from .tunnel import ensure_binary, run_tunnel, tunnel_command

    async def on_url(url: str) -> None:
        set_webapp_url(url)
        await setup_menu_button(bot, url)
        # Адрес новый после каждого перезапуска — старые кнопки в чатах вели бы в никуда.
        try:
            count = await panel.refresh_app_buttons(bot, url)
        except Exception:  # noqa: BLE001
            log.warning("Не обновил кнопки приложения в чатах", exc_info=True)
        else:
            log.info("📱 Кнопки приложения в чатах обновлены: %s", count)

    from . import lhr

    if config.tunnel == "lhr":
        if lhr.available():
            await lhr.run_lhr_tunnel(config.webapp_port or 8080, on_url)
            return
        log.error(
            "❌ Нет библиотеки asyncssh для туннеля localhost.run — проверь, что requirements.txt "
            "из архива лежит рядом с app.py, и перезапусти. Пока пробую туннель Cloudflare."
        )
    try:
        proxy = config.proxy if config.proxy and config.proxy.startswith("http") else None
        binary = await ensure_binary(Path(config.db_path).parent, proxy)
    except Exception as exc:  # noqa: BLE001
        log.error("❌ Mini App: не получилось подготовить туннель: %s", exc)
        return
    await run_tunnel(tunnel_command(binary, config.webapp_port or 8080), on_url)


async def refresh_buttons(bot: Bot, panel: Panel, url: str) -> None:
    """Постоянный адрес: кнопки в чатах, оставшиеся от туннеля, переставить на него (один раз при запуске)."""
    try:
        count = await panel.refresh_app_buttons(bot, url)
    except Exception:  # noqa: BLE001
        log.warning("Не обновил кнопки приложения в чатах", exc_info=True)
    else:
        log.info("📱 Кнопки приложения в чатах обновлены: %s", count)


async def run(config: Config) -> None:
    db = await connect(config.db_path)
    repo = Repo(db, default_tz=config.default_tz)
    storage = SQLiteStorage(db, repo.lock)
    api = TelegramAPIServer.from_base(config.api_url) if config.api_url else PRODUCTION
    session = AiohttpSession(proxy=config.proxy, api=api)
    bot = Bot(
        token=config.bot_token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    access = Access(repo, owner=config.owner, allowed_ids=config.allowed_users)
    dp = build_dispatcher(repo, storage, access)
    tasks: list[asyncio.Task[None]] = []
    runners = []
    tunnel = config.webapp_url == "auto"
    if config.webapp_url and not tunnel:
        set_webapp_url(config.webapp_url)

    async def on_startup(bot: Bot) -> None:
        me = await bot.me()
        await setup_bot_profile(bot, await access.owner_id())
        if config.webapp_port:
            from .webapp import make_app, start_server

            app = make_app(repo, config.bot_token, access, bot, dp["panel"])
            runners.append(await start_server(app, config.webapp_host, config.webapp_port))
        if not config.webapp_url:
            log.info("📱 Mini App выключено — чтобы включить, добавь в .env строку WEBAPP_URL=auto")
        if tunnel:
            tasks.append(asyncio.create_task(start_tunnel(bot, config, dp["panel"])))
        elif config.webapp_url:
            await setup_menu_button(bot, config.webapp_url)
            log.info("📱 Mini App: постоянный адрес %s (порт %s)", config.webapp_url, config.webapp_port)
            tasks.append(asyncio.create_task(refresh_buttons(bot, dp["panel"], config.webapp_url)))
        tasks.append(asyncio.create_task(reminder_loop(bot, repo, dp["panel"], storage, config.reminder_check_seconds)))
        tasks.append(asyncio.create_task(site_loop(bot, repo)))
        log.info("Бот @%s запущен. Владелец: %s. База: %s", me.username, config.owner, config.db_path)
        log.info(
            "✅ Всё работает: открой t.me/%s и нажми /start. Бот отвечает, пока запущен этот процесс.", me.username
        )

    async def on_shutdown() -> None:
        for task in tasks:
            task.cancel()
        for runner in runners:
            await runner.cleanup()
        log.info("Бот остановлен")

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    try:
        log.info("Подключаюсь к Telegram…")
        try:
            await bot.get_me()
        except TelegramUnauthorizedError:
            raise SystemExit("Telegram не принял токен. Проверь BOT_TOKEN в .env (его выдаёт @BotFather).") from None
        except TelegramNetworkError as exc:
            raise SystemExit(
                f"Не получается подключиться к Telegram ({exc}). Проверь интернет или задай PROXY_URL в .env."
            ) from None
        await bot.delete_webhook(drop_pending_updates=False)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()
        await db.close()


def main() -> None:
    config = load_config()
    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    log.info("Python %s · экономия памяти: %s", sys.version.split()[0], "вкл" if low_memory() else "выкл")
    try:
        asyncio.run(run(config))
    except KeyboardInterrupt:
        pass
    except Exception:
        log.exception(
            "❌ Бот остановился из-за ошибки (подробности ниже). Пришли этот текст тому, кто настраивал бота."
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
