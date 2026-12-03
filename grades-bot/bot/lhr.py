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
import warnings
from collections.abc import Awaitable, Callable, Sequence

log = logging.getLogger(__name__)

HOST = "localhost.run"
SSH_PORTS = (22, 443)  # 22 бывает закрыт хостингом — тогда пробуем 443
URL_WAIT = 60  # сколько ждать адрес после подключения
REMOTE_PORT = 80  # localhost.run принимает HTTP на «порт 80» и сам выдаёт HTTPS
URL_RE = re.compile(r"(?:https://)?([a-z0-9-]+(?:\.[a-z0-9-]+)*\.lhr\.(?:life|pro))\b")


def find_url(line: str) -> str | None:
    match = URL_RE.search(line)
    return f"https://{match.group(1)}" if match else None


RESTART_DELAYS = (3, 10, 30, 60, 120)


def _quiet_import():
    # asyncssh при импорте сыплет CryptographyDeprecationWarning про DSA — это не ошибка.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import asyncssh
    return asyncssh


def available() -> bool:
    try:
        _quiet_import()
    except ImportError:
        return False
    return True


def _forward_done(task: asyncio.Future) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning("localhost.run не дал туннель: %s: %s", type(exc).__name__, exc)


async def _session(port: int, on_url: Callable[[str], Awaitable[None]], host: str, ssh_port: int) -> bool:
    """Одно подключение: держим, пока сервер не закроет. True — адрес успели получить."""
    asyncssh = _quiet_import()
    log.info("🔌 Подключаюсь к %s (порт %s)…", host, ssh_port)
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
        log.info("Подключился к %s, прошу туннель…", host)
        # Как обычный ssh: просьбу о туннеле и сессию — одновременно. localhost.run отвечает на
        # просьбу только когда сессия (куда он печатает адрес) уже открыта — ждать ответа заранее нельзя.
        forward = asyncio.ensure_future(conn.forward_remote_port("localhost", REMOTE_PORT, "127.0.0.1", port))
        try:
            # С терминалом, как ssh в консоли: так localhost.run точно печатает адрес.
            proc = await asyncio.wait_for(
                conn.create_process(term_type="xterm", term_size=(200, 50), stderr=asyncssh.STDOUT), 30
            )
        except BaseException:
            forward.cancel()
            raise
        log.info("Сессия открыта, жду адрес…")
        forward.add_done_callback(_forward_done)
        shown = 0

        async def read_line() -> str:
            return await proc.stdout.readline()

        while True:
            if got:
                line = await read_line()
            else:
                try:
                    line = await asyncio.wait_for(read_line(), URL_WAIT)
                except TimeoutError:
                    raise TimeoutError(f"{host} не прислал адрес за {URL_WAIT} с") from None
            if not line:
                break
            url = find_url(line)
            if url and not got:
                got = True
                log.info("🌐 Mini App доступно по адресу %s", url)
                await on_url(url)
            elif not got and line.strip() and shown < 15:
                shown += 1
                log.info("localhost.run: %s", line.strip()[:200])
        log.info("localhost.run закрыл соединение")
    return got


async def run_lhr_tunnel(
    port: int,
    on_url: Callable[[str], Awaitable[None]],
    host: str = HOST,
    ssh_ports: Sequence[int] = SSH_PORTS,
    delays: Sequence[float] = RESTART_DELAYS,
    max_runs: int | None = None,
) -> None:
    """Держать туннель; при каждом новом адресе — on_url(адрес). Обрывы — переподключение."""
    logging.getLogger("asyncssh").setLevel(logging.WARNING)
    runs = failures = last = 0
    got_once = False
    while max_runs is None or runs < max_runs:
        runs += 1
        got = False
        try:
            ssh_port = ssh_ports[(runs - 1) % len(ssh_ports)] if not got_once else ssh_ports[last]
            got = await _session(port, on_url, host, ssh_port)
            if got:
                got_once, last = True, ssh_ports.index(ssh_port)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — сеть, отказ сервера: переподключимся
            log.warning("Туннель localhost.run: %s: %s", type(exc).__name__, exc)
        if max_runs is not None and runs >= max_runs:
            break
        failures = 0 if got else failures + 1
        delay = delays[min(max(failures - 1, 0), len(delays) - 1)]
        log.warning("Туннель Mini App отключился — переподключаюсь через %s с", delay)
        await asyncio.sleep(delay)
