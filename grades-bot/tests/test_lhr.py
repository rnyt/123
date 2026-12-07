"""Туннель localhost.run: подключение по SSH, адрес из вывода сервера, проброс запросов к боту."""

from __future__ import annotations

import asyncio
import socket

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from bot import lhr

asyncssh = pytest.importorskip("asyncssh")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeLocalhostRun(asyncssh.SSHServer):
    """Как localhost.run: пускает nokey без ключа, разрешает -R и пишет адрес в сессию."""

    requested: list = []

    def begin_auth(self, username: str) -> bool:
        return False  # без пароля и ключа

    session_open: asyncio.Event | None = None

    def server_requested(self, listen_host: str, listen_port: int):
        FakeLocalhostRun.requested.append((listen_host, listen_port))
        opened = FakeLocalhostRun.session_open

        async def after_session() -> bool:
            # Как localhost.run: отвечает на -R только когда сессия уже открыта.
            if opened is not None:
                await asyncio.wait_for(opened.wait(), 10)
            return True

        return after_session()


def silent_server_requests(monkeypatch) -> None:
    """Как localhost.run: на «терминал» и «оболочку» сервер не отвечает (вывод при этом шлёт)."""
    from asyncssh.channel import SSHServerChannel

    report = SSHServerChannel._report_response

    def no_reply(self, result: bool) -> None:
        request, packet, _ = self._request_queue[0]
        if request in ("pty-req", "shell"):
            self._request_queue[0] = (request, packet, False)
        report(self, result)

    monkeypatch.setattr(SSHServerChannel, "_report_response", no_reply)


def own_address_in_connections(monkeypatch) -> None:
    """Как localhost.run: входящие соединения приходят со своим адресом, а не «localhost:80»."""
    from asyncssh.connection import SSHServerConnection

    create = SSHServerConnection.create_connection

    async def with_domain(self, factory, remote_host, remote_port, *args, **kwargs):
        return await create(self, factory, "abc123.lhr.life", 443, *args, **kwargs)

    monkeypatch.setattr(SSHServerConnection, "create_connection", with_domain)


async def handle_session(process) -> None:
    if FakeLocalhostRun.session_open is not None:
        FakeLocalhostRun.session_open.set()
    process.stdout.write("\x1b[1mWelcome!\x1b[0m see https://md11aa.app.lhr.life for help\r\n===\r\n")
    await asyncio.sleep(0.2)
    process.stdout.write("abc123.lhr.life tunneled with tls termination, https://abc123.lhr.life\r\n")
    await asyncio.sleep(3600)


async def test_tunnel_through_fake_localhost_run(monkeypatch) -> None:
    async def hello(_: web.Request) -> web.Response:
        return web.Response(text="бот на месте")

    app = web.Application()
    app.router.add_get("/", hello)
    remote = free_port()
    monkeypatch.setattr(lhr, "REMOTE_PORT", remote)
    monkeypatch.setattr(FakeLocalhostRun, "session_open", asyncio.Event())
    silent_server_requests(monkeypatch)
    own_address_in_connections(monkeypatch)
    key = asyncssh.generate_private_key("ssh-ed25519")
    server = await asyncssh.create_server(
        FakeLocalhostRun, "127.0.0.1", 0, server_host_keys=[key], process_factory=handle_session
    )
    ssh_port = server.sockets[0].getsockname()[1]
    urls: list[str] = []
    got = asyncio.Event()

    async def on_url(url: str) -> None:
        urls.append(url)
        got.set()

    async with TestServer(app) as bot_site:
        task = asyncio.create_task(lhr.run_lhr_tunnel(bot_site.port, on_url, host="127.0.0.1", ssh_port=ssh_port))
        try:
            await asyncio.wait_for(got.wait(), 15)
            assert urls == ["https://abc123.lhr.life"]
            assert FakeLocalhostRun.requested == [("localhost", remote)]
            # Запрос, пришедший на «порт 80» сервера, доходит до бота через туннель.
            async with ClientSession() as http:
                for _ in range(50):  # порт на «сервере» открывается сразу после ответа на -R
                    try:
                        async with http.get(f"http://127.0.0.1:{remote}/") as resp:
                            assert await resp.text() == "бот на месте"
                            break
                    except OSError:
                        await asyncio.sleep(0.1)
                else:
                    raise AssertionError("туннель не пропустил запрос")
        finally:
            task.cancel()
            server.close()
            with pytest.raises(asyncio.CancelledError):
                await task


async def test_tunnel_retries_when_server_is_down(monkeypatch) -> None:
    async def nothing(url: str) -> None:
        raise AssertionError

    await asyncio.wait_for(
        lhr.run_lhr_tunnel(8080, nothing, host="127.0.0.1", ssh_port=free_port(), delays=(0,), max_runs=2),
        20,
    )


def test_url_pattern() -> None:
    line = "a1b2c3d4e5f6.lhr.life tunneled with tls termination, https://a1b2c3d4e5f6.lhr.life"
    assert lhr.find_url(line) == "https://a1b2c3d4e5f6.lhr.life"
    assert lhr.find_url('{"address":"x9.lhr.life"}') == "https://x9.lhr.life"
    assert lhr.find_url("go to https://admin.localhost.run/") is None


async def test_no_address_means_reconnect(monkeypatch) -> None:
    monkeypatch.setattr(lhr, "URL_WAIT", 0.5)
    monkeypatch.setattr(lhr, "REMOTE_PORT", free_port())
    key = asyncssh.generate_private_key("ssh-ed25519")

    async def silent(process) -> None:
        process.stdout.write("Welcome! Please login.\r\n")
        await asyncio.sleep(3600)

    server = await asyncssh.create_server(
        FakeLocalhostRun, "127.0.0.1", 0, server_host_keys=[key], process_factory=silent
    )
    port = server.sockets[0].getsockname()[1]

    async def nothing(url: str) -> None:
        raise AssertionError

    try:
        await asyncio.wait_for(
            lhr.run_lhr_tunnel(8080, nothing, host="127.0.0.1", ssh_port=port, delays=(0,), max_runs=1), 20
        )
    finally:
        server.close()


async def test_tunnel_is_renewed_before_server_drops_it(monkeypatch) -> None:
    monkeypatch.setattr(lhr, "OVERLAP", 0.3)
    monkeypatch.setattr(lhr, "REMOTE_PORT", free_port())
    key = asyncssh.generate_private_key("ssh-ed25519")
    sessions = 0

    async def numbered(process) -> None:
        nonlocal sessions
        sessions += 1
        process.stdout.write(f"t{sessions}.lhr.life tunneled with tls termination, https://t{sessions}.lhr.life\r\n")
        try:
            await asyncio.sleep(3600)
        finally:
            process.close()

    server = await asyncssh.create_server(
        FakeLocalhostRun, "127.0.0.1", 0, server_host_keys=[key], process_factory=numbered
    )
    port = server.sockets[0].getsockname()[1]
    urls: list[str] = []

    async def on_url(url: str) -> None:
        urls.append(url)

    try:
        await asyncio.wait_for(
            lhr.run_lhr_tunnel(8080, on_url, host="127.0.0.1", ssh_port=port, max_runs=3, rotate_every=0.5), 20
        )
    finally:
        server.close()
    assert urls == ["https://t1.lhr.life", "https://t2.lhr.life", "https://t3.lhr.life"]
