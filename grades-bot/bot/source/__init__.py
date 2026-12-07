"""Расписание и замены с сайта колледжа: скачать по ссылке, понять формат, найти группу.

Поддерживается: PDF-сетка (группы колонками), таблицы в Excel (.xlsx), Word (.docx), на веб-странице
и в Google Таблицах. Если по ссылке страница со ссылками на файлы — вернём эти ссылки на выбор.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import pickle
import re
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlparse

from bot.source.changes import ChangesDoc, find_date, group_key, parse_changes, parse_rows
from bot.source.grid import Week, parse_schedule
from bot.source.pdf import NotPdf
from bot.source.tables import decode_html, docx_tables, html_tables, xlsx_tables
from bot.source.tablesched import changes_rows, schedule_from_grids

if TYPE_CHECKING:
    import aiohttp

log = logging.getLogger(__name__)

MAX_BYTES = 15 * 1024 * 1024
TIMEOUT = 40
DOC_EXT = (".pdf", ".docx", ".xlsx", ".doc", ".xls")
_GSHEET = re.compile(r"https://docs\.google\.com/spreadsheets/d/([\w-]+)")
_GDOC = re.compile(r"https://docs\.google\.com/document/d/([\w-]+)")
_GDRIVE = re.compile(r"https://drive\.google\.com/(?:file/d/|open\?id=)([\w-]+)")

__all__ = [
    "ChangesDoc",
    "Fetched",
    "SourceError",
    "Week",
    "changes_candidates",
    "fetch",
    "find_changes",
    "load_changes",
    "load_schedule",
    "find_week",
    "group_key",
    "read_changes",
    "read_schedule",
]


class SourceError(Exception):
    """Понятная пользователю причина, почему не получилось."""


@dataclass(slots=True)
class Fetched:
    url: str
    data: bytes
    ctype: str = ""

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.data).hexdigest()[:16]

    @property
    def kind(self) -> str:
        head = self.data[:8]
        path = urlparse(self.url).path.lower()
        if head.lstrip().startswith(b"%PDF"):
            return "pdf"
        if head.startswith(b"PK"):
            if b"word/" in self.data[:4000] or path.endswith(".docx"):
                return "docx"
            if b"xl/" in self.data[:4000] or path.endswith(".xlsx"):
                return "xlsx"
            return "zip"
        if head.startswith(b"\xd0\xcf\x11\xe0"):
            return "xls" if path.endswith(".xls") else "doc"
        if "html" in self.ctype or self.data.lstrip()[:1] == b"<":
            return "html"
        return "unknown"


@dataclass(slots=True)
class ScheduleResult:
    weeks: list[Week] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)  # (название, адрес) — если это страница


def normalize_url(url: str) -> str:
    url = url.strip().replace("\\", "/")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url.lstrip("/")
    if m := _GSHEET.match(url):
        return f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=xlsx"
    if m := _GDOC.match(url):
        return f"https://docs.google.com/document/d/{m.group(1)}/export?format=docx"
    if m := _GDRIVE.match(url):
        return f"https://drive.google.com/uc?export=download&id={m.group(1)}"
    return url


# DNS хостинга иногда не знает сайт колледжа («No address associated with hostname»), хотя сайт работает.
# Тогда спрашиваем адрес у публичного DNS через https — это обычный веб-запрос, его хостинг пропускает.
DOH = ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve")
_doh_cache: dict[str, tuple[float, list[str]]] = {}


async def doh_lookup(host: str) -> list[str]:
    """IPv4-адреса сайта через DNS-over-HTTPS (Cloudflare, потом Google). Пусто — не нашли."""
    import time

    import aiohttp

    hit = _doh_cache.get(host)
    if hit and time.monotonic() - hit[0] < 3600:
        return hit[1]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
        for url in DOH:
            try:
                async with s.get(
                    url, params={"name": host, "type": "A"}, headers={"accept": "application/dns-json"}
                ) as r:
                    data = await r.json(content_type=None)
            except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
                log.info("DNS через %s не ответил: %s", url, exc)
                continue
            ips = [a["data"] for a in data.get("Answer", []) if a.get("type") == 1 and isinstance(a.get("data"), str)]
            if ips:
                _doh_cache[host] = (time.monotonic(), ips)
                return ips
    return []


_resolver_cls = None


def make_resolver():
    """Обычный DNS, а если он не знает адрес — DNS-over-HTTPS. Класс создаём здесь, а не при импорте:
    процессу-«работнику» для PDF aiohttp не нужен."""
    global _resolver_cls
    if _resolver_cls is None:
        import socket

        from aiohttp.abc import AbstractResolver
        from aiohttp.resolver import ThreadedResolver

        class FallbackResolver(AbstractResolver):
            def __init__(self) -> None:
                self._base = ThreadedResolver()

            async def resolve(self, host: str, port: int = 0, family: int = 0):  # type: ignore[override]
                try:
                    return await self._base.resolve(host, port, family)
                except OSError as exc:
                    ips = await doh_lookup(host)
                    if not ips:
                        raise
                    log.warning("DNS хостинга не знает %s (%s) — адрес через DNS-over-HTTPS: %s", host, exc, ips[0])
                    return [
                        {"hostname": host, "host": ip, "port": port, "family": socket.AF_INET, "proto": 0,
                         "flags": socket.AI_NUMERICHOST}
                        for ip in ips
                    ]  # fmt: skip

            async def close(self) -> None:
                await self._base.close()

        _resolver_cls = FallbackResolver
    return _resolver_cls()


async def fetch(url: str, session: aiohttp.ClientSession | None = None) -> Fetched:
    import aiohttp  # здесь, а не наверху: процессу-«работнику» для PDF он не нужен

    url = normalize_url(url)
    host = urlparse(url).hostname or ""
    if not host or host in ("localhost",) or host.startswith(("127.", "10.", "192.168.", "169.254.")):
        raise SourceError("Нужна обычная ссылка на сайт")
    own = session is None
    session = session or aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=TIMEOUT),
        headers={"User-Agent": "Mozilla/5.0 (grades-bot schedule)"},
        trust_env=True,
        connector=aiohttp.TCPConnector(resolver=make_resolver()),
    )
    try:
        try:
            return await _get(session, url)
        except (aiohttp.ClientError, TimeoutError) as exc:
            if not url.lower().startswith("https://"):
                raise
            # Браузер открывает, а бот — нет: у сайтов колледжей часто неполная цепочка сертификата
            # (браузер её достраивает сам) или https работает через раз. Файлы открытые — пробуем по http.
            log.warning("Не открылся %s (%s: %s) — пробую по http", url, type(exc).__name__, exc)
            return await _get(session, "http://" + url[len("https://") :])
    except (aiohttp.ClientError, TimeoutError) as exc:
        log.warning("Не открылся %s: %s: %s", url, type(exc).__name__, exc)
        raise SourceError("Не получилось открыть сайт — проверь ссылку или попробуй позже") from exc
    finally:
        if own:
            await session.close()


async def _get(session: aiohttp.ClientSession, url: str) -> Fetched:
    async with session.get(url, allow_redirects=True) as resp:
        if resp.status == 404:
            raise SourceError("По ссылке ничего нет (404) — файл могли переименовать")
        if resp.status >= 400:
            raise SourceError(f"Сайт ответил ошибкой {resp.status}")
        if (resp.content_length or 0) > MAX_BYTES:
            raise SourceError("Файл слишком большой")
        data = b""
        async for chunk in resp.content.iter_chunked(65536):
            data += chunk
            if len(data) > MAX_BYTES:
                raise SourceError("Файл слишком большой")
        return Fetched(str(resp.url), data, resp.headers.get("Content-Type", "").lower())


def _page_links(f: Fetched) -> list[tuple[str, str]]:
    _, links = html_tables(decode_html(f.data))
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for href, text in links:
        href = href.strip().replace("\\", "/")
        full = urljoin(f.url, href)
        path = urlparse(full).path.lower()
        doc = path.endswith(DOC_EXT) or "docs.google.com" in full or "drive.google.com" in full
        if not doc or full in seen:
            continue
        seen.add(full)
        out.append((text or path.rsplit("/", 1)[-1], full))
    # Сначала то, что похоже на расписание и замены.
    out.sort(key=lambda t: 0 if re.search(r"распис|замен|измен", t[0], re.I) else 1)
    return out[:30]


def _old_format(kind: str) -> SourceError:
    what = "Excel (.xls)" if kind == "xls" else "Word (.doc)"
    return SourceError(f"Это старый формат {what} — его я не читаю. Нужен PDF, .xlsx, .docx или страница сайта")


def read_schedule(f: Fetched) -> ScheduleResult:
    kind = f.kind
    try:
        if kind == "pdf":
            return ScheduleResult(parse_schedule(f.data))
        if kind == "xlsx":
            return ScheduleResult(schedule_from_grids(xlsx_tables(f.data)))
        if kind == "docx":
            return ScheduleResult(schedule_from_grids(docx_tables(f.data)[0]))
        if kind == "html":
            grids, _ = html_tables(decode_html(f.data, _charset(f.ctype)))
            return ScheduleResult(schedule_from_grids(grids), _page_links(f))
    except NotPdf as exc:
        raise SourceError(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — любой мусор в файле
        log.warning("Не разобрал расписание %s: %s", f.url, exc)
        raise SourceError("Файл не получилось прочитать") from exc
    if kind in ("xls", "doc"):
        raise _old_format(kind)
    raise SourceError("Не понял, что это за файл")


def read_changes(f: Fetched, today: date) -> tuple[ChangesDoc, list[tuple[str, str]]]:
    kind = f.kind
    try:
        if kind == "pdf":
            return parse_changes(f.data, today), []
        if kind in ("docx", "xlsx", "html"):
            if kind == "docx":
                grids, text = docx_tables(f.data)
            elif kind == "xlsx":
                grids = xlsx_tables(f.data)
                text = "\n".join(c.text for g in grids for row in g[:15] for c in row if c.text)
            else:
                html = decode_html(f.data, _charset(f.ctype))
                grids, _ = html_tables(html)
                text = re.sub(r"<[^>]+>", " ", html)
            rows, hours = parse_rows(changes_rows(grids))
            top = text[:3000].lower()
            parity = 2 if "знаменат" in top else 1 if "числит" in top else 0
            doc = ChangesDoc(find_date(text[:3000], today), parity, rows, hours)
            return doc, _page_links(f) if kind == "html" else []
    except NotPdf as exc:
        raise SourceError(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        log.warning("Не разобрал замены %s: %s", f.url, exc)
        raise SourceError("Файл не получилось прочитать") from exc
    if kind in ("xls", "doc"):
        raise _old_format(kind)
    raise SourceError("Не понял, что это за файл")


# Как обычно называют файл замен рядом с расписанием (…/raspis/raspisanie.pdf → …/raspis/zamena.pdf).
CHANGES_NAMES = ("zamena", "zameny", "zameni", "zamen", "izmeneniya", "izmenenija", "izmenenia", "changes")
CHANGES_TITLE = re.compile(r"замен|изменени", re.I)


def changes_candidates(schedule_url: str, links: list[tuple[str, str]] = ()) -> list[str]:
    """Где может лежать файл замен: ссылки со страницы с «замен» в названии, потом соседние файлы."""
    out = [u for t, u in links if CHANGES_TITLE.search(t) or CHANGES_TITLE.search(u)]
    base, _, name = schedule_url.rpartition("/")
    stem, dot, ext = name.rpartition(".")
    if base.count("/") >= 3 and dot and ext.lower() in ("pdf", "docx", "xlsx"):
        exts = [ext] + [e for e in ("pdf", "docx", "xlsx") if e != ext.lower()]
        out += [f"{base}/{n}.{e}" for e in exts[:2] for n in CHANGES_NAMES]
    seen: set[str] = set()
    return [u for u in out if u != schedule_url and not (u in seen or seen.add(u))][:12]


async def find_changes(
    schedule_url: str, today: date, links: list[tuple[str, str]] = ()
) -> tuple[Fetched, ChangesDoc] | None:
    """Найти файл замен рядом с расписанием: первый, в котором правда есть замены групп."""
    for url in changes_candidates(schedule_url, links):
        try:
            f = await fetch(url)
            doc, _ = await load_changes(f, today)
        except SourceError:
            continue
        if doc.rows:
            return f, doc
    return None


# ---------------------------------------------------------------- разбор в отдельном процессе

ROOT = Path(__file__).resolve().parent.parent.parent
CHILD_TIMEOUT = 90
_child_lock: asyncio.Lock | None = None


async def _in_child(kind: str, f: Fetched, today: date | None):
    """PDF разбираем в коротком процессе: его память целиком вернётся системе, когда он закончит.

    Не вышло запустить (нет памяти, странный хостинг) — разбираем здесь же, как раньше.
    """
    global _child_lock
    _child_lock = _child_lock or asyncio.Lock()
    async with _child_lock:  # по одному: два PDF сразу — двойная память
        proc = None
        try:
            env = {**os.environ, "LOW_MEMORY": "0", "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "bot.source.worker", cwd=str(ROOT), env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip
            payload = pickle.dumps((kind, f.url, f.data, f.ctype, today))
            out, err = await asyncio.wait_for(proc.communicate(payload), CHILD_TIMEOUT)
            status, result = pickle.loads(out)
        except asyncio.TimeoutError:
            if proc is not None and proc.returncode is None:
                proc.kill()
            raise SourceError("Файл слишком долго разбирается — попробуй позже") from None
        except Exception as exc:  # noqa: BLE001
            log.warning("Разбор PDF в отдельном процессе не удался (%s) — разбираю здесь", exc)
            return None
    if status == "err":
        raise SourceError(result)
    return result


async def load_schedule(f: Fetched) -> ScheduleResult:
    """Как read_schedule, но PDF — в отдельном процессе (бот не разрастается в памяти)."""
    if f.kind == "pdf" and not os.getenv("PARSE_INLINE"):
        result = await _in_child("schedule", f, None)
        if result is not None:
            return result
    return read_schedule(f)


async def load_changes(f: Fetched, today: date) -> tuple[ChangesDoc, list[tuple[str, str]]]:
    """Как read_changes, но PDF — в отдельном процессе."""
    if f.kind == "pdf" and not os.getenv("PARSE_INLINE"):
        result = await _in_child("changes", f, today)
        if result is not None:
            return result
    return read_changes(f, today)


def _charset(ctype: str) -> str | None:
    m = re.search(r"charset=([\w-]+)", ctype)
    return m.group(1) if m else None


def find_week(weeks: list[Week], group: str) -> Week | None:
    key = group_key(group)
    return next((w for w in weeks if group_key(w.group) == key), None)
