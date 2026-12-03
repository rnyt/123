"""Бесплатный HTTPS-адрес для Mini App без домена: Cloudflare Quick Tunnel (WEBAPP_URL=auto).

Бот сам скачивает cloudflared (один раз, в папку data/), запускает
`cloudflared tunnel --url http://127.0.0.1:<порт>` и берёт из его вывода адрес
вида https://xxx.trycloudflare.com. Адрес меняется при каждом перезапуске — поэтому
кнопку меню бот ставит сам, как только адрес появился.
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import re
import shutil
import stat
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

log = logging.getLogger(__name__)

URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
RELEASES = "https://github.com/cloudflare/cloudflared/releases/latest/download/"
ASSETS = {
    "x86_64": "cloudflared-linux-amd64",
    "amd64": "cloudflared-linux-amd64",
    "aarch64": "cloudflared-linux-arm64",
    "arm64": "cloudflared-linux-arm64",
    "armv7l": "cloudflared-linux-arm",
}
RESTART_DELAYS = (5, 15, 30, 60, 120)


def asset_name(machine: str | None = None, system: str | None = None) -> str | None:
    if (system or platform.system()) != "Linux":
        return None
    return ASSETS.get((machine or platform.machine()).lower())


async def ensure_binary(folder: Path, proxy: str | None = None) -> Path:
    """Готовый cloudflared: CLOUDFLARED_PATH, установленный в системе или скачанный в folder."""
    custom = os.getenv("CLOUDFLARED_PATH", "").strip()
    if custom:
        return Path(custom)
    found = shutil.which("cloudflared")
    if found:
        return Path(found)
    target = folder / "cloudflared"
    if target.is_file() and target.stat().st_size > 1_000_000:
        return target
    name = asset_name()
    if name is None:
        raise RuntimeError(
            f"Не могу скачать cloudflared для {platform.system()} {platform.machine()} — "
            "установи его сам и укажи путь в CLOUDFLARED_PATH."
        )
    import aiohttp

    folder.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(".part")
    log.info("📥 Скачиваю cloudflared (~35 МБ, один раз)…")
    timeout = aiohttp.ClientTimeout(total=600)
    async with aiohttp.ClientSession(timeout=timeout) as http, http.get(RELEASES + name, proxy=proxy) as resp:
        resp.raise_for_status()
        with part.open("wb") as file:
            async for chunk in resp.content.iter_chunked(1 << 16):
                file.write(chunk)
    part.chmod(part.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    part.replace(target)
    return target


def tunnel_env() -> dict[str, str]:
    """cloudflared написан на Go: без лимита он держит лишнюю память. На хостинге со 128 МБ это бот
    и туннель вместе — просим Go чаще убирать мусор и не раздуваться больше ~24 МБ кучи."""
    env = dict(os.environ)
    env.setdefault("GOMEMLIMIT", "24MiB")
    env.setdefault("GOGC", "50")
    return env


def tunnel_command(binary: Path, port: int) -> list[str]:
    return [str(binary), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"]


async def run_tunnel(
    command: Sequence[str],
    on_url: Callable[[str], Awaitable[None]],
    delays: Sequence[float] = RESTART_DELAYS,
    max_runs: int | None = None,
) -> None:
    """Держать туннель запущенным; при каждом новом адресе — on_url(адрес)."""
    runs = failures = 0
    while max_runs is None or runs < max_runs:
        runs += 1
        got_url = False
        try:
            proc = await asyncio.create_subprocess_exec(
                *command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE, env=tunnel_env(),
            )  # fmt: skip
        except OSError as exc:
            log.error("Не удалось запустить cloudflared: %s", exc)
            proc = None
        if proc is not None:
            try:
                assert proc.stderr is not None
                async for raw in proc.stderr:
                    line = raw.decode(errors="replace")
                    match = URL_RE.search(line)
                    if match and not got_url:
                        got_url = True
                        failures = 0
                        log.info("🌐 Mini App доступно по адресу %s", match.group(0))
                        await on_url(match.group(0))
                    elif " ERR " in line:
                        log.debug("cloudflared: %s", line.strip())
                await proc.wait()
            except asyncio.CancelledError:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), 5)
                    except TimeoutError:
                        proc.kill()
                raise
        if max_runs is not None and runs >= max_runs:
            break
        delay = delays[min(failures, len(delays) - 1)]
        failures += 0 if got_url else 1
        log.warning("Туннель Mini App остановился — перезапуск через %s с", delay)
        await asyncio.sleep(delay)
