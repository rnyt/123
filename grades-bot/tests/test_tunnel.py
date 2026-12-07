"""WEBAPP_URL=auto: бот берёт адрес из вывода cloudflared (тут — подставной скрипт вместо cloudflared)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from bot.config import load_config
from bot.tunnel import asset_name, run_tunnel, tunnel_command

FAKE = """
import sys, time
print("2026-12-03T10:00:00Z INF Requesting new quick Tunnel on trycloudflare.com...", file=sys.stderr, flush=True)
print("2026-12-03T10:00:01Z INF |  https://quiet-owl-study-7.trycloudflare.com  |", file=sys.stderr, flush=True)
time.sleep(0.2)
"""


async def test_tunnel_reports_url_and_restarts(tmp_path: Path) -> None:
    script = tmp_path / "fake_cloudflared.py"
    script.write_text(FAKE)
    seen: list[str] = []

    async def on_url(url: str) -> None:
        seen.append(url)

    await run_tunnel([sys.executable, str(script)], on_url, delays=(0,), max_runs=2)
    assert seen == ["https://quiet-owl-study-7.trycloudflare.com"] * 2  # после перезапуска — снова сообщает


async def test_missing_binary_does_not_crash() -> None:
    async def on_url(url: str) -> None:  # pragma: no cover
        raise AssertionError

    await run_tunnel(["/nonexistent/cloudflared"], on_url, delays=(0,), max_runs=1)


def test_helpers() -> None:
    assert asset_name("x86_64", "Linux") == "cloudflared-linux-amd64"
    assert asset_name("aarch64", "Linux") == "cloudflared-linux-arm64"
    assert asset_name("x86_64", "Windows") is None
    assert tunnel_command(Path("/data/cloudflared"), 8080)[-1] == "http://127.0.0.1:8080"


def test_config_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123:abc")
    monkeypatch.setenv("WEBAPP_URL", "auto")
    monkeypatch.delenv("WEBAPP_PORT", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    monkeypatch.delenv("WEBAPP_HOST", raising=False)
    config = load_config()
    assert (config.webapp_url, config.webapp_host, config.webapp_port) == ("auto", "127.0.0.1", 8080)
    monkeypatch.setenv("WEBAPP_URL", "http://example.org")
    with pytest.raises(SystemExit):
        load_config()


def test_tunnel_memory_limit(monkeypatch) -> None:
    """cloudflared (Go) получает лимит кучи — бот и туннель вместе влезают в 128 МБ."""
    from bot.tunnel import tunnel_env

    monkeypatch.delenv("GOMEMLIMIT", raising=False)
    env = tunnel_env()
    assert env["GOMEMLIMIT"] == "24MiB" and env["GOGC"] == "50"
    monkeypatch.setenv("GOMEMLIMIT", "64MiB")  # своё значение в .env не перетираем
    assert tunnel_env()["GOMEMLIMIT"] == "64MiB"


def test_config_hosting_public_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Public URL хостинга (fps.ms): адрес без https:// и порт сервера из SERVER_PORT."""
    monkeypatch.setenv("BOT_TOKEN", "123:abc")
    monkeypatch.setenv("WEBAPP_URL", "steep-heron.example.ms/")
    for name in ("WEBAPP_PORT", "PORT", "WEBAPP_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SERVER_PORT", "11705")
    config = load_config()
    assert (config.webapp_url, config.webapp_host, config.webapp_port) == (
        "https://steep-heron.example.ms",
        "0.0.0.0",
        11705,
    )
    monkeypatch.setenv("WEBAPP_PORT", "8080")  # 8080 из шаблона .env не мешает
    assert load_config().webapp_port == 11705
    monkeypatch.delenv("WEBAPP_PORT")
    monkeypatch.setenv("WEBAPP_URL", "auto")  # для туннеля порт хостинга не нужен
    assert load_config().webapp_port == 8080
