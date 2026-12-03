"""Туннель localhost.run: бесплатный HTTPS-адрес вида https://xxxx.lhr.life без регистрации.

Работает там, где адреса Cloudflare (trycloudflare.com) заблокированы — например, в Беларуси.
Подключение по SSH (как `ssh -R 80:localhost:8080 nokey@localhost.run`), но без программы ssh:
через библиотеку asyncssh, поэтому на хостинге ничего ставить не нужно. Адрес меняется при
переподключении — кнопки в чатах бот обновляет сам.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence

log = logging.getLogger(__name__)

HOST = "localhost.run"
SSH_PORT = 22
REMOTE_PORT = 80  # localhost.run принимает HTTP на «порт 80» и сам выдаёт HTTPS
URL_RE = re.compile(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.lhr\.(?:life|pro)")
RESTART_DELAYS = (3, 10, 30, 60, 120)


def available() -> bool:
    try:
        import asyncssh  # noqa: F401
    except ImportError:
        return False
    return True


async def _session(port: int, on_url: Callable[[str], Awaitable[None]], host: str, ssh_port: int) -> bool:
    """Одно подключение: держим, пока сервер не закроет. True — адрес успели получить."""
    import asyncssh

    got = False
    async with asyncssh.connect(
        host,
        port=ssh_port,
        username="nokey",
        known_hosts=None,  # localhost.run — публичный сервис, ключ сервера не проверяем
        client_keys=None,
        agent_path=None,
        keepalive_interval=30,
        keepalive_count_max=3,
        connect_timeout=30,
    ) as conn:
        await conn.forward_remote_port("localhost", REMOTE_PORT, "127.0.0.1", port)
        proc = await conn.create_process(stderr=asyncssh.STDOUT)
        async for line in proc.stdout:
            match = URL_RE.search(line)
            if match and not got:
                got = True
                log.info("🌐 Mini App доступно по адресу %s", match.group(0))
                await on_url(match.group(0))
        await conn.wait_closed()
    return got


async def run_lhr_tunnel(
    port: int,
    on_url: Callable[[str], Awaitable[None]],
    host: str = HOST,
    ssh_port: int = SSH_PORT,
    delays: Sequence[float] = RESTART_DELAYS,
    max_runs: int | None = None,
) -> None:
    """Держать туннель; при каждом новом адресе — on_url(адрес). Обрывы — переподключение."""
    logging.getLogger("asyncssh").setLevel(logging.WARNING)
    runs = failures = 0
    while max_runs is None or runs < max_runs:
        runs += 1
        got = False
        try:
            got = await _session(port, on_url, host, ssh_port)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — сеть, отказ сервера: переподключимся
            log.warning("Туннель localhost.run: %s", exc or type(exc).__name__)
        if max_runs is not None and runs >= max_runs:
            break
        failures = 0 if got else failures + 1
        delay = delays[min(max(failures - 1, 0), len(delays) - 1)]
        log.warning("Туннель Mini App отключился — переподключаюсь через %s с", delay)
        await asyncio.sleep(delay)
