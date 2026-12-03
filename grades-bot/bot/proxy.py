"""Постоянный адрес Mini App: Cloudflare Worker (cloudflare/worker.js) пересылает запросы на туннель.

Адрес туннеля trycloudflare.com меняется при каждом перезапуске бота. Если в .env указаны
APP_PROXY_URL и APP_PROXY_SECRET, бот после запуска туннеля сообщает Worker новый адрес,
а в Telegram ставит постоянный адрес Worker — он не меняется, и кнопки в чатах всегда рабочие.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

log = logging.getLogger(__name__)

ATTEMPTS = (0, 3, 10)


async def publish(proxy_url: str, secret: str, target: str, http_proxy: str | None = None) -> bool:
    """Сказать Worker текущий адрес туннеля. True — принял."""
    import aiohttp

    for delay in ATTEMPTS:
        await asyncio.sleep(delay)
        try:
            timeout = aiohttp.ClientTimeout(total=20)
            async with (
                aiohttp.ClientSession(timeout=timeout) as session,
                session.post(
                    f"{proxy_url}/__set", json={"url": target}, headers={"X-Secret": secret}, proxy=http_proxy
                ) as resp,
            ):
                if resp.status == 200:
                    return True
                if resp.status == 403:
                    log.error("❌ Постоянный адрес: Worker не принял секрет — APP_PROXY_SECRET не совпадает с SECRET")
                    return False
                log.warning("Постоянный адрес: Worker ответил %s", resp.status)
        except (aiohttp.ClientError, TimeoutError) as exc:
            log.warning("Постоянный адрес: не достучался до %s: %s", proxy_url, exc)
    return False


def last_url(folder: Path) -> str | None:
    try:
        return (folder / "webapp_url.txt").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def remember_url(folder: Path, url: str) -> None:
    try:
        (folder / "webapp_url.txt").write_text(url, encoding="utf-8")
    except OSError:
        log.debug("Не записал адрес приложения", exc_info=True)
