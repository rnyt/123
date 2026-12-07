"""Туннель localhost.run: бесплатный HTTPS-адрес вида https://xxxx.lhr.life без регистрации.

Работает там, где адреса Cloudflare (trycloudflare.com) заблокированы — например, в Беларуси.
Подключение по SSH (как `ssh -R 80:localhost:8080 nokey@localhost.run`), но без программы ssh:
через библиотеку asyncssh, поэтому на хостинге ничего ставить не нужно. Адрес меняется при
переподключении — кнопки в чатах бот обновляет сам.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import warnings
from collections.abc import Awaitable, Callable, Sequence

log = logging.getLogger(__name__)

HOST = "localhost.run"
SSH_PORT = 22
MODES = ("pty", "plain")  # с терминалом — как ssh в консоли (проверено: так запросы доходят); без — запасной
STEP_WAIT = 30
URL_WAIT = 60  # сколько ждать адрес после подключения
CANDIDATE_WAIT = 8  # ссылка нашлась, но не в строке «… tunneled with tls …» — столько ждём настоящую
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
REMOTE_PORT = 80  # localhost.run принимает HTTP на «порт 80» и сам выдаёт HTTPS
URL_RE = re.compile(r"(?:https://)?([a-z0-9-]+(?:\.[a-z0-9-]+)*\.lhr\.(?:life|pro))\b")


def find_url(line: str) -> str | None:
    match = URL_RE.search(line)
    return f"https://{match.group(1)}" if match else None


RESTART_DELAYS = (3, 10, 30, 60, 120)
ROTATE_EVERY = 25 * 60  # сервер рвёт бесплатный туннель через 30 мин — меняем заранее, без перерыва
OVERLAP = 6 * 60  # старый туннель живёт, пока сервер сам его не закроет: открытые приложения успевают переехать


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
    else:
        log.info("localhost.run дал туннель")


_NO_REPLY = (b"pty-req", b"shell")


class _AnyListener(dict):
    """Входящие соединения туннеля — на наш единственный туннель, какой бы адрес ни назвал сервер.

    Мы просим туннель на «localhost:80», а localhost.run присылает соединения со своим адресом
    (например, доменом ….lhr.life). asyncssh такие не узнаёт и отвечает «No such listener» —
    в приложении это «no tunnel». Обычный ssh к адресу не придирается, теперь и мы.
    """

    noted = False
    seen = 0  # первые запросы пишем в лог — видно, что туннель живой

    def get(self, key, default=None):
        found = super().get(key)
        if _AnyListener.seen < 5:
            _AnyListener.seen += 1
            log.info("📥 Запрос из интернета через туннель (%s)", _AnyListener.seen)
        if found is None and not self:
            log.warning("localhost.run прислал запрос на %s, а туннель ещё не готов", key)
        if found is None and len(self) == 1:
            if not _AnyListener.noted:
                _AnyListener.noted = True
                log.info("localhost.run шлёт запросы на %s — принимаю", key)
            return next(iter(self.values()))
        return found if found is not None else default


def _session_factory(asyncssh, lines: asyncio.Queue):
    """Сессия, которая отдаёт вывод сервера построчно в очередь.

    localhost.run не отвечает на запросы «терминал» и «оболочка» (обычный ssh ответа и не ждёт),
    а asyncssh ждёт ответа и до него придерживает весь вывод — с адресом. Поэтому эти два запроса
    шлём без просьбы об ответе и сразу считаем принятыми.
    """

    class Session(asyncssh.SSHClientSession):
        def __init__(self) -> None:
            self.buf = ""

        def connection_made(self, chan) -> None:
            make_request = chan._make_request

            async def make_request_no_wait(request: bytes, *args: bytes):
                if request in _NO_REPLY:
                    chan._send_request(request, *args, want_reply=False)
                    return True
                return await make_request(request, *args)

            chan._make_request = make_request_no_wait

        def data_received(self, data: str, datatype) -> None:
            self.buf += data
            *done, self.buf = re.split(r"[\r\n]+", self.buf)
            for line in done:
                lines.put_nowait(line)
            if len(self.buf) > 4096:
                lines.put_nowait(self.buf)
                self.buf = ""

        def connection_lost(self, exc) -> None:
            if self.buf:
                lines.put_nowait(self.buf)
            lines.put_nowait(None)

    return Session


async def _session(port: int, on_url: Callable[[str], Awaitable[None]], host: str, ssh_port: int, mode: str) -> bool:
    """Одно подключение: держим, пока сервер не закроет. True — адрес успели получить."""
    asyncssh = _quiet_import()
    log.info("🔌 Подключаюсь к %s (порт %s, сессия: %s)…", host, ssh_port, mode)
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
        connect_timeout=STEP_WAIT,
    ) as conn:
        log.info("Подключился к %s, прошу туннель…", host)
        # Как обычный ssh: просьбу о туннеле и сессию — одновременно. localhost.run может отвечать на
        # просьбу только когда сессия (куда он печатает адрес) уже открыта — ждать ответа заранее нельзя.
        conn._remote_listeners = _AnyListener(conn._remote_listeners)
        forward = asyncio.ensure_future(conn.forward_remote_port("localhost", REMOTE_PORT, "127.0.0.1", port))
        forward.add_done_callback(_forward_done)  # в лог: дал ли сервер туннель
        lines: asyncio.Queue[str | None] = asyncio.Queue()
        session = asyncio.ensure_future(
            conn.create_session(
                _session_factory(asyncssh, lines),
                encoding="utf-8",
                errors="replace",
                **({"term_type": "xterm", "term_size": (200, 50)} if mode == "pty" else {"request_pty": False}),
            )
        )
        try:
            await asyncio.wait_for(asyncio.shield(session), STEP_WAIT)
        except TimeoutError:
            forward.cancel()
            session.cancel()
            state = "ответил" if forward.done() and not forward.cancelled() else "не ответил"
            raise TimeoutError(f"сессию не открыл за {STEP_WAIT} с (на просьбу о туннеле {state})") from None
        except BaseException:
            forward.cancel()
            session.cancel()
            raise
        log.info("Сессия открыта, жду адрес…")
        shown = 0
        candidate: str | None = None  # ссылка не из строки «… tunneled …» — ждём, вдруг будет точнее
        loop = asyncio.get_running_loop()
        deadline = loop.time() + URL_WAIT
        while True:
            if got:
                line = await lines.get()
            else:
                try:
                    line = await asyncio.wait_for(lines.get(), max(deadline - loop.time(), 0.01))
                except TimeoutError:
                    if candidate is None:
                        tunnel = "туннель дал" if forward.done() and not forward.cancelled() else "туннель не дал"
                        raise TimeoutError(f"адрес не прислал за {URL_WAIT} с ({tunnel})") from None
                    line = ""  # строки «tunneled» не было — берём, что нашли
            if line is None:
                break
            text = _ANSI.sub("", line).strip()
            if got:
                continue  # адрес есть — дальше сервер только перерисовывает экран, в лог не пишем
            if text and shown < 60:
                shown += 1
                log.info("localhost.run: %s", text[:200])
            url = find_url(text)
            if url and "tunneled" in text:
                candidate, line = url, ""
            elif url and candidate is None:
                candidate = url
                deadline = loop.time() + CANDIDATE_WAIT
                continue
            if candidate and line == "":
                got = True
                log.info("🌐 Mini App доступно по адресу %s", candidate)
                logging.getLogger("asyncssh").setLevel(logging.WARNING)
                await on_url(candidate)
        log.info("localhost.run закрыл соединение")
    return got


async def _guarded(port: int, on_url, host: str, ssh_port: int, mode: str) -> bool:
    try:
        return await _session(port, on_url, host, ssh_port, mode)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — сеть, отказ сервера: переподключимся
        log.warning("Туннель localhost.run: %s: %s", type(exc).__name__, exc)
        return False


async def _retire(task: asyncio.Task, after: float) -> None:
    """Старый туннель держим ещё немного: кто уже открыл приложение, успеет догрузить."""
    await asyncio.sleep(after)
    task.cancel()
    with contextlib.suppress(BaseException):
        await task
    log.info("Старый туннель закрыт")


async def run_lhr_tunnel(
    port: int,
    on_url: Callable[[str], Awaitable[None]],
    host: str = HOST,
    ssh_port: int = SSH_PORT,
    delays: Sequence[float] = RESTART_DELAYS,
    max_runs: int | None = None,
    rotate_every: float | None = None,
) -> None:
    """Держать туннель; при каждом новом адресе — on_url(адрес).

    localhost.run бесплатно держит туннель 30 минут и рвёт его. Поэтому каждые ROTATE_EVERY бот
    сам заранее открывает новый туннель, переключает на него кнопки и только потом закрывает старый —
    приложение открывается без перерыва. Обрыв или ошибка — переподключение.
    """
    rotate = ROTATE_EVERY if rotate_every is None else rotate_every
    # Пока адреса нет — подробности SSH в логе: видно, на каком шаге встал сервер.
    logging.getLogger("asyncssh").setLevel(logging.INFO)
    runs = failures = 0
    mode = MODES[0]
    current: asyncio.Task | None = None
    retiring: set[asyncio.Task] = set()
    try:
        while max_runs is None or runs < max_runs:
            runs += 1
            ready = asyncio.Event()

            async def announce(url: str, ready: asyncio.Event = ready) -> None:
                ready.set()
                await on_url(url)

            task = asyncio.create_task(_guarded(port, announce, host, ssh_port, mode))
            waiter = asyncio.create_task(ready.wait())
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            waiter.cancel()
            if ready.is_set():
                failures = 0
                if current is not None and not current.done():
                    retire = asyncio.create_task(_retire(current, OVERLAP))
                    retiring.add(retire)
                    retire.add_done_callback(retiring.discard)
                current = task
                done, _ = await asyncio.wait({task}, timeout=rotate)
                if not done and (max_runs is None or runs < max_runs):
                    log.info("🔄 Плановая смена туннеля (localhost.run всё равно оборвёт его через 30 мин)")
                    continue
                if not done:
                    break
                current = None
                delay = delays[0]
            else:
                with contextlib.suppress(BaseException):
                    await task
                mode = MODES[(MODES.index(mode) + 1) % len(MODES)]  # не вышло — другой вид сессии
                failures += 1
                delay = delays[min(failures - 1, len(delays) - 1)]
            if max_runs is not None and runs >= max_runs:
                break
            log.warning("Туннель Mini App отключился — переподключаюсь через %s с", delay)
            await asyncio.sleep(delay)
    finally:
        for t in [current, *retiring]:
            if t is not None:
                t.cancel()
