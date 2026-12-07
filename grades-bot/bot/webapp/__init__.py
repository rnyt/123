"""Telegram Mini App: красивая страница с оценками, расписанием и практикой.

Сервер — aiohttp (он уже есть вместе с aiogram), страница — один файл index.html.
Каждый запрос подписан Telegram: проверяем initData по токену бота, чужие данные не отдаём.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl

from .. import clock, screens, webkey
from ..dates import fmt_range
from ..logic import Overview, display_name
from ..look import load as load_look
from ..models import PRACTICE_LABEL, User
from ..plan_text import now_local, practice_phase
from ..schedule import EVEN, KIND_LABEL, ODD, PARITY_LABEL, WEEKDAYS, progress, slot_name, week_of
from ..screens import TZ_CHOICES, phase_line, value_label
from ..stipend import compute as compute_stipend

if TYPE_CHECKING:
    from aiogram import Bot
    from aiohttp import web

    from ..access import Access
    from ..panel import Panel
    from ..repo import Repo

log = logging.getLogger(__name__)

PAGE = Path(__file__).with_name("index.html")
MAX_AGE = 24 * 3600  # initData старше суток не принимаем
MAX_GRADES = 20
# Оформление с фото и шестью своими стилями (у каждого своё фото до 16 КБ) — около 120 КБ.
MAX_BODY = 256 * 1024
PANEL_DELAY = 1.5  # меню в чате обновляем через полторы секунды после последнего действия в приложении
# Действия, после которых меню в чате не меняется — его и не трогаем.
QUIET_OPS = frozenset(
    {"look", "bells_parse", "digest_test", "phone_link", "export", "archive_ask", "site_scan", "site_preview"}
)


# ---------------------------------------------------------------- подпись Telegram


def check_init_data(init_data: str, token: str, max_age: int = MAX_AGE) -> dict[str, Any] | None:
    """Проверить подпись initData (core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app).

    Возвращает пользователя Telegram ({"id": ..., "first_name": ...}) или None, если подпись неверна.
    """
    try:
        fields = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received = fields.pop("hash", "")
    if not received:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        auth_date = int(fields.get("auth_date", "0"))
        user = json.loads(fields.get("user", "null"))
    except ValueError:
        return None
    if max_age and clock.now() - auth_date > max_age:
        return None
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        return None
    return user


def sign_init_data(fields: dict[str, str], token: str) -> str:
    """Подписать initData так же, как Telegram (для тестов и локальной проверки)."""
    from urllib.parse import urlencode

    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode({**fields, "hash": digest})


# ---------------------------------------------------------------- данные для страницы


def _num(value: float | None) -> float | None:
    return round(value, 2) if value is not None else None


async def build_state(repo: Repo, user: User) -> dict[str, Any]:
    """Всё, что показывает приложение: семестр, средний, предметы, сегодня, неделя, практика."""
    views = await repo.views(user)
    semester = await repo.get_semester(user.id, user.semester_id)
    previous = await repo.last_archived(user.id)
    table = await repo.timetable(user)
    now = now_local(user)
    today = now.date()
    names = {v.id: display_name(v.label) for v in views}

    ov = Overview(views)
    subjects = []
    for v in views:
        final = v.final
        item: dict[str, Any] = {
            "id": v.id,
            "name": v.name,
            "short": v.short,
            "icon": v.icon,
            "status": v.status_icon,
            "avg": _num(v.avg),
            "mark": v.mark,
            "value": value_label(v),
            "grades": [{"id": g.id, "v": g.value, "okr": g.okr_no} for g in v.grades if g.work_id is None],
            "works": {
                "done": sum(w.passed for w in v.works),
                "made": sum(w.done for w in v.works),
                "total": len(v.works),
            },
            "work_list": [
                {
                    "id": w.id,
                    "kind": w.kind,
                    "num": w.num,
                    "title": w.title,
                    "passed": w.passed,
                    "failed": w.failed,
                    "done": w.done,
                    "grade": v.work_grades[w.id].value if w.id in v.work_grades else None,
                }
                for w in v.works
            ],
            "okr": [{"slot": slot, "v": g.value if g else None} for slot, g in v.okr_slots],
            "control": v.control_label,
            "control_code": v.control,
            "project": bool(v.subject.project),
            "project_grade": v.subject.project_grade,
            "exam_grade": v.subject.exam_grade,
            "credit": v.subject.credit,
            "general": bool(v.subject.general),
            "hours": v.subject.hours,
            "lab_hours": v.subject.lab_hours,
            "semester_grade": v.semester_grade,
            "can_exempt": v.can_exempt,
            "formula": _plain(v.formula),
            "goal": _goal(v),
            "final": final.note if final is not None else None,
            "problems": v.reasons()[:3],
            "practice": v.is_practice,
            "practice_mode": v.subject.practice_mode,
            "practice_grade": v.subject.practice_grade,
            "plan": None,
        }
        if v.is_practice:
            s = v.subject
            item["plan"] = {
                "kind": PRACTICE_LABEL.get(s.practice or "", "Практика"),
                "dates": fmt_range(s.practice_start, s.practice_end),
                "phase": practice_phase(s, today),
            }
        elif table is not None and any(x.subject_id == v.id for x in table.lessons):
            p = progress(table, v.subject, now, len(v.labs) + len(v.pracs))
            item["plan"] = {
                "held": p.held,
                "hours": p.hours,
                "done": p.hours_done,
                "lab": [p.lab_done, p.lab_hours] if p.has_lab else None,
                "adj": p.hours_adj,
                "lab_adj": p.lab_adj,
                "chg": [p.chg_plus, p.chg_minus],
                "end": p.end.strftime("%d.%m") if p.end and not p.finished else None,
                "finished": p.finished,
            }
        subjects.append(item)

    week = []
    parity = None
    from ..schedule import load_bell_list

    brks = {  # перемена внутри пары: «09:15–09:20»
        n: f"{b.brk[0]:%H:%M}–{b.brk[1]:%H:%M}" for n, b in enumerate(load_bell_list(user.bells), start=1) if b.brk
    }
    if table is not None:
        monday, _ = week_of(today)
        for shift in range(14):
            day = monday + timedelta(days=shift)
            practice = table.practice_on(day)
            slots = []
            for s in table.day(day, with_cancelled=True):
                slots.append(
                    {
                        "pair": s.pair,
                        "time": table.slot_time(s),
                        "brk": "" if table.is_half(s) else brks.get(s.pair, ""),
                        "half": table.is_half(s),
                        "name": slot_name(names, s.subject_id, s.title) if s.subject_id or s.title else "Нет пары",
                        "elective": s.subject_id is None and bool(s.title),
                        "status": s.status,
                        "kind": KIND_LABEL.get(s.kind, ""),
                        "sub": s.subgroup,
                        "past": table.is_past(day, s.pair, now),
                        "room": s.room,
                    }
                )
            week.append(
                {
                    "date": day.isoformat(),
                    "label": f"{WEEKDAYS[day.weekday()]} {day:%d.%m}",
                    "today": day == today,
                    "parity": table.week_parity(day),
                    "practice": names.get(practice[2]) if practice and day not in table.changes else None,
                    "slots": slots,
                }
            )
        if any(x.parity in (ODD, EVEN) for x in table.lessons):
            parity = PARITY_LABEL[table.week_parity(today)]

    phase = phase_line(semester, today, previous)
    archive = []
    for sem in await repo.list_semesters(user.id):
        if sem.id == user.semester_id:
            continue
        sem_views = await repo.views(user, sem.id)
        archive.append(
            {"id": sem.id, "label": sem.label, "avg": _num(Overview(sem_views).avg), "count": len(sem_views)}
        )
    return {
        "user": {
            "name": user.name.split()[0] if user.name.strip() else "",
            "min": user.grade_min,
            "max": user.grade_max,
        },
        "semester": semester.label if semester else "Мой семестр",
        "phase": _plain(phase),
        "avg": _num(ov.avg),
        "exact": _num(ov.avg_exact),
        "grades": ov.grades_count,
        "pass": user.pass_mark,
        "today": today.isoformat(),
        "week": week,
        "parity": parity,
        "subjects": subjects,
        "onboarded": bool(user.onboarded),
        "settings": {
            "scale": user.scale,
            "pass_mark": user.pass_mark,
            "remind_every": user.remind_every,
            "remind_time": user.remind_time,
            "skip_sunday": bool(user.skip_sunday),
            "works_reminders": bool(user.works_reminders),
            "tz": user.tz,
            "calc_mode": user.calc_mode,
            "final_mode": user.final_mode,
            "subgroup": user.subgroup,
            "digest_on": bool(user.digest_on),
            "digest_time": user.digest_time or "07:30",
        },
        "look": load_look(user.look),
        "stipend": compute_stipend(user, ov).as_dict(),
        "site": {
            "url": user.src_url or "",
            "group": user.src_group or "",
            "changes_url": user.chg_url or "",
            "changes_auto": bool(user.chg_auto),
            "update": bool(user.src_seen and user.src_seen != user.src_hash),
        },
        "sem": {
            "id": semester.id if semester else None,
            "course": semester.course if semester else None,
            "term": semester.term if semester else None,
            "session": fmt_range(semester.session_start, semester.session_end)
            if semester and semester.session_start
            else None,
            "holidays": fmt_range(semester.holidays_start, semester.holidays_end)
            if semester and semester.holidays_start
            else None,
            # для виджета «Сколько осталось»
            "session_start": semester.session_start if semester else None,
            "session_end": semester.session_end if semester else None,
            "holidays_start": semester.holidays_start if semester else None,
            "study_start": table.start.strftime("%d.%m.%Y") if table is not None else None,
            "complete": bool(views) and ov.session_complete,
        },
        "plan": _plan_info(table, views, user),
        "archive": archive,
        "tz_choices": [{"label": label, "tz": tz} for label, tz in TZ_CHOICES],
    }


def _goal(v) -> str | None:
    goal = v.goal
    if goal is None or not goal.options:
        return None
    variants = " или ".join(f"{count} × {grade}" for grade, count in goal.options)
    return f"До {goal.target}: {variants}"


def _plan_info(table, views, user: User) -> dict[str, Any]:
    """Расписание для правки: текст по дням (его можно отправить обратно), время пар, недели."""
    from ..schedule import EVERY, is_half_title, load_bell_list, load_halves

    names = {v.id: (v.short or display_name(v.name)) for v in views}
    days = []
    for wd in range(7):
        items = sorted(
            (x for x in (table.lessons if table else []) if x.weekday == wd), key=lambda x: (x.pair, x.parity)
        )
        by_pair: dict[int, dict[int, str]] = {}
        for x in items:
            label = f"ф {x.title}" if x.subject_id is None else names.get(x.subject_id, "?")
            if x.kind:
                label += f" {KIND_LABEL[x.kind].lower()}{x.subgroup or ''}"
            elif x.subgroup:
                label += f"({x.subgroup})"
            by = by_pair.setdefault(x.pair, {})
            by[x.parity] = f"{by[x.parity]}/{label}" if x.parity == EVERY and x.parity in by else label
        parts = []
        for pair in sorted(by_pair):
            by = by_pair[pair]
            text = by[EVERY] if EVERY in by else f"{by.get(ODD, '-')}/{by.get(EVEN, '-')}"
            parts.append(f"{pair}. {text}")
        days.append({"wd": wd, "name": WEEKDAYS[wd], "text": ", ".join(parts)})
    bells = load_bell_list(user.bells)
    return {
        "has": bool(table and table.lessons),
        "days": days,
        "bells": ", ".join(b.text() for b in bells),
        "bell_list": [b.as_dict() for b in bells],
        "custom_bells": bool(user.bells),
        # факультативы из расписания и идут ли они полпары (переключается в настройках расписания)
        "electives": [
            {"title": t, "half": is_half_title(t, load_halves(user.half_titles))}
            for t in sorted({x.title for x in (table.lessons if table else []) if x.subject_id is None and x.title})
        ],
        "parity_used": bool(table and any(x.parity in (ODD, EVEN) for x in table.lessons)),
    }


def _plain(text: str | None) -> str | None:
    """Убрать HTML-теги бота: страница показывает текст как есть."""
    if text is None:
        return None
    import re

    return re.sub(r"<[^>]+>", "", text).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


# ---------------------------------------------------------------- сервер


def make_app(repo: Repo, token: str, access: Access | None = None, bot: Bot | None = None, panel: Panel | None = None):
    """aiohttp-приложение: GET / — страница, GET /api/state, POST /api/grades, POST /api/undo."""
    from aiohttp import web

    async def auth(request: web.Request) -> User:
        header = request.headers.get("Authorization", "")
        if header.lower().startswith(webkey.PREFIX):
            return await key_auth(header[len(webkey.PREFIX) :])
        init_data = header[4:] if header.lower().startswith("tma ") else request.headers.get("X-Init-Data", "")
        tg_user = check_init_data(init_data, token)
        if tg_user is None:
            old = check_init_data(init_data, token, max_age=0) is not None  # подпись верна, но вход старше суток
            error = (
                "Приложение открыто больше суток — закрой его и открой заново"
                if old
                else "Открой приложение из Telegram или по личной ссылке из бота"
            )
            raise web.HTTPUnauthorized(text=json.dumps({"error": error}))
        uid = tg_user["id"]
        user = await repo.get_user(uid)
        if user is None or user.blocked:
            raise web.HTTPForbidden(text=json.dumps({"error": "Сначала напиши боту /start"}))
        if access is not None:
            is_owner, _ = await access.check_owner(uid, tg_user.get("username"))
            if not await access.allowed(uid, tg_user.get("username"), is_owner):
                raise web.HTTPForbidden(text=json.dumps({"error": "Нет доступа — попроси владельца бота"}))
        return user

    async def key_auth(key: str) -> User:
        """Вход с экрана «Домой», без Telegram: по ключу из личной ссылки."""
        user = await repo.user_by_web_key(webkey.key_hash(key)) if key.strip() else None
        if user is None:
            raise web.HTTPUnauthorized(
                text=json.dumps({"error": "Ссылка устарела — возьми новую в боте: «Ещё» → «📲 На экран «Домой»»"})
            )
        if user.blocked:
            raise web.HTTPForbidden(text=json.dumps({"error": "Сначала напиши боту /start"}))
        if access is not None:
            is_owner, _ = await access.check_owner(user.id, user.username)
            if not await access.allowed(user.id, user.username, is_owner):
                raise web.HTTPForbidden(text=json.dumps({"error": "Нет доступа — попроси владельца бота"}))
        return user

    async def refresh_panel(user: User) -> None:
        """Оценки поменялись в приложении — обновим и меню в чате."""
        if bot is None or panel is None or not user.panel_msg_id:
            return
        from ..screens import main_screen

        with suppress(Exception):
            await panel._edit(bot, user.id, user.panel_msg_id, await main_screen(repo, user))

    panel_jobs: dict[int, asyncio.Task] = {}

    def refresh_panel_soon(uid: int) -> None:
        """Обновить меню в чате в фоне: ответ приложению не ждёт Telegram,
        а несколько быстрых действий подряд — это одна правка сообщения, а не десять."""
        if bot is None or panel is None or uid in panel_jobs:
            return

        async def run() -> None:
            try:
                await asyncio.sleep(PANEL_DELAY)
            finally:
                panel_jobs.pop(uid, None)  # действие во время правки запланирует ещё одну — со свежими данными
            with suppress(Exception):
                user = await repo.get_user(uid)
                if user is not None:
                    await refresh_panel(user)

        panel_jobs[uid] = asyncio.get_running_loop().create_task(run())

    async def stop_panel_jobs(_app: web.Application) -> None:
        for task in list(panel_jobs.values()):
            task.cancel()

    page_cache: dict[str, Any] = {}

    def page_bytes(icon: str = "bars") -> tuple[bytes, bytes, str]:
        """Страница, она же в gzip (в ~4 раза меньше — бесплатный туннель медленный) и её метка ETag.

        Иконку вписываем прямо в HTML: iPhone берёт её из страницы при «На экран „Домой“»,
        а не из того, что поменял скрипт."""
        mtime = PAGE.stat().st_mtime_ns
        if page_cache.get("mtime") != mtime:
            page_cache.clear()
            page_cache["mtime"] = mtime
        if icon not in page_cache:
            import gzip

            raw = PAGE.read_bytes()
            if icon != "bars":
                raw = raw.replace(b'href="/icons/bars-180.png"', f'href="/icons/{icon}-180.png"'.encode(), 1)
            raw = raw.replace(b'href="/manifest.webmanifest"', f'href="/manifest.webmanifest?icon={icon}"'.encode(), 1)
            page_cache[icon] = (raw, gzip.compress(raw, 9), '"' + hashlib.sha1(raw).hexdigest()[:16] + '"')
        return page_cache[icon]

    async def page_icon(request: web.Request) -> str:
        """Иконка из «Оформления» владельца личной ссылки (?key=…) или из ?icon=…"""
        from ..look import ICONS, load

        key = request.query.get("key", "").strip()
        if key:
            with suppress(Exception):
                user = await repo.user_by_web_key(webkey.key_hash(key))
                if user is not None:
                    name = load(user.look).get("icon")
                    if name in ICONS:
                        return name
        name = request.query.get("icon", "")
        return name if name in ICONS else "bars"

    async def page(request: web.Request) -> web.Response:
        raw, gz, etag = page_bytes(await page_icon(request))
        headers = {"Cache-Control": "no-cache", "ETag": etag, "Vary": "Accept-Encoding"}
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304, headers=headers)  # не менялась — Telegram возьмёт из кэша
        if "gzip" in request.headers.get("Accept-Encoding", ""):
            headers["Content-Encoding"] = "gzip"
            return web.Response(body=gz, content_type="text/html", charset="utf-8", headers=headers)
        return web.Response(body=raw, content_type="text/html", charset="utf-8", headers=headers)

    manifest = {
        "name": "Оценки",
        "short_name": "Оценки",
        # start_url не задаём: телефон запомнит адрес страницы вместе с личным ключом (?key=…)
        "display": "standalone",
        "background_color": "#5856d6",
        "theme_color": "#5856d6",
    }

    from ..look import ICONS

    icons_dir = PAGE.with_name("icons")

    def icon_name(request: web.Request) -> str:
        name = request.query.get("icon", "")
        return name if name in ICONS else ICONS[0]

    async def manifest_view(request: web.Request) -> web.Response:
        name = icon_name(request)  # иконка, выбранная в «Оформлении»
        data = dict(manifest)
        data["icons"] = [
            {"src": f"/icons/{name}-180.png", "sizes": "180x180", "type": "image/png"},
            {"src": f"/icons/{name}-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ]
        return web.json_response(data, content_type="application/manifest+json")

    async def icon_file(request: web.Request) -> web.Response:
        name, size = request.match_info["name"], request.match_info["size"]
        if name not in ICONS or size not in ("180", "512"):
            raise web.HTTPNotFound()
        body = (icons_dir / f"{name}-{size}.png").read_bytes()
        return web.Response(body=body, content_type="image/png", headers={"Cache-Control": "max-age=604800"})

    async def touch_icon(request: web.Request) -> web.Response:
        body = (icons_dir / f"{icon_name(request)}-180.png").read_bytes()
        return web.Response(body=body, content_type="image/png", headers={"Cache-Control": "max-age=86400"})

    # Шрифты оформления («Рукописный», «Широкий», «Пиксельный», круглый для Android) — лежат рядом со страницей,
    # грузятся только когда выбраны. Имя без точек и слешей — выйти из папки нельзя.
    fonts = {p.stem: p for p in PAGE.with_name("fonts").glob("*.woff2")}

    async def font_file(request: web.Request) -> web.Response:
        path = fonts.get(request.match_info["name"])
        if path is None:
            raise web.HTTPNotFound()
        return web.Response(
            body=path.read_bytes(),
            content_type="font/woff2",
            headers={"Cache-Control": "max-age=31536000, immutable"},
        )

    async def state(request: web.Request) -> web.Response:
        user = await auth(request)
        return web.json_response(await build_state(repo, user))

    async def add(request: web.Request) -> web.Response:
        user = await auth(request)
        try:
            body = await request.json()
            sid = int(body["subject"])
            values = [int(x) for x in body["values"]][:MAX_GRADES]
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest(text=json.dumps({"error": "Не понял оценки"})) from None
        if not values or any(not user.grade_min <= x <= user.grade_max for x in values):
            raise web.HTTPBadRequest(text=json.dumps({"error": f"Оценки от {user.grade_min} до {user.grade_max}"}))
        subject = await repo.get_subject(user, sid)
        if subject is None:
            raise web.HTTPNotFound(text=json.dumps({"error": "Предмет не найден"}))
        ids = await repo.add_grades(user, sid, values)
        refresh_panel_soon(user.id)
        return web.json_response({"ids": ids, "state": await build_state(repo, user)})

    async def undo(request: web.Request) -> web.Response:
        user = await auth(request)
        try:
            body = await request.json()
            ids = [int(x) for x in body["ids"]][:MAX_GRADES]
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest(text=json.dumps({"error": "Не понял, что удалить"})) from None
        removed = 0
        for gid in ids:
            removed += (await repo.delete_grade(user, gid)) is not None
        refresh_panel_soon(user.id)
        return web.json_response({"removed": removed, "state": await build_state(repo, user)})

    async def do(request: web.Request) -> web.Response:
        from .api import OPS, ApiError, Req

        user = await auth(request)
        try:
            body = await request.json()
        except ValueError:
            body = None
        name = body.get("op") if isinstance(body, dict) else None
        if not isinstance(name, str) or name not in OPS:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Неизвестное действие"}))
        req = Req(body)
        try:
            notice = await OPS[name](repo, user, req, bot)
        except ApiError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        user = await repo.get_user(user.id) or user
        if name not in QUIET_OPS:
            refresh_panel_soon(user.id)
        state = await build_state(repo, user)
        if name != "look":
            state.pop("look", None)  # оформление приложение берёт только при открытии — с фото это до 120 КБ
        answer: dict[str, Any] = {"notice": notice, "state": state}
        if "_ids" in body:
            answer["ids"] = body["_ids"]
        if "_previous" in body:
            answer["previous"] = body["_previous"]
        if "_data" in body:
            answer["data"] = body["_data"]
        return web.json_response(answer)

    async def where(request: web.Request) -> web.Response:
        return web.json_response({"url": screens.WEBAPP_URL}, headers={"Cache-Control": "no-store"})

    @web.middleware
    async def errors(request: web.Request, handler):
        try:
            response = await handler(request)
            # Данные приложения (JSON) тоже сжимаем: через туннель каждый килобайт заметен.
            if (
                isinstance(response, web.Response)
                and response.content_type == "application/json"
                and response.body is not None
                and len(response.body) > 1024
                and "gzip" in request.headers.get("Accept-Encoding", "")
            ):
                response.enable_compression()
            return response
        except web.HTTPException as exc:
            if exc.text and exc.text.startswith("{"):
                exc.content_type = "application/json"
            raise
        except Exception:
            log.exception("Mini App: ошибка %s %s", request.method, request.path)
            return web.json_response({"error": "Что-то пошло не так"}, status=500)

    async def app_url(request: web.Request, response: web.StreamResponse) -> None:
        # Текущий адрес приложения (в любом ответе, и в ошибках): туннель меняется, страница переезжает сама.
        if screens.WEBAPP_URL:
            response.headers["X-App-Url"] = screens.WEBAPP_URL

    app = web.Application(middlewares=[errors], client_max_size=MAX_BODY)
    app.on_response_prepare.append(app_url)
    app.on_cleanup.append(stop_panel_jobs)
    app.router.add_get("/", page)
    app.router.add_get("/api/where", where)
    app.router.add_get("/manifest.webmanifest", manifest_view)
    app.router.add_get(r"/icons/{name:[a-z]+}-{size:\d+}.png", icon_file)
    app.router.add_get("/apple-touch-icon.png", touch_icon)
    app.router.add_get(r"/fonts/{name:[a-z0-9-]+}.woff2", font_file)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/grades", add)
    app.router.add_post("/api/undo", undo)
    app.router.add_post("/api/do", do)
    return app


async def start_server(app: web.Application, host: str, port: int) -> web.AppRunner:
    from aiohttp import web

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("📱 Mini App слушает http://%s:%s", host, port)
    return runner
