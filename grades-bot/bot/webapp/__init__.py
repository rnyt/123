"""Telegram Mini App: красивая страница с оценками, расписанием и практикой.

Сервер — aiohttp (он уже есть вместе с aiogram), страница — один файл index.html.
Каждый запрос подписан Telegram: проверяем initData по токену бота, чужие данные не отдаём.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl

from .. import clock
from ..dates import fmt_range
from ..logic import Overview, display_name
from ..models import PRACTICE_LABEL, User
from ..plan_text import now_local, practice_phase
from ..schedule import EVEN, KIND_LABEL, ODD, PARITY_LABEL, WEEKDAYS, fmt_bell, progress, slot_name, week_of
from ..screens import phase_line, value_label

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
            "works": {"done": sum(w.passed for w in v.works), "total": len(v.works)},
            "control": v.control_label,
            "final": final.note if final is not None else None,
            "problems": v.reasons()[:3],
            "practice": v.is_practice,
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
            p = progress(table, v.subject, now)
            item["plan"] = {
                "held": p.held,
                "hours": p.hours,
                "done": p.hours_done,
                "lab": [p.lab_held * 2, p.lab_hours] if (p.lab_hours or p.lab_planned) else None,
                "end": p.end.strftime("%d.%m") if p.end and not p.finished else None,
                "finished": p.finished,
            }
        subjects.append(item)

    week = []
    parity = None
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
                        "time": fmt_bell(table.bells, s.pair),
                        "name": slot_name(names, s.subject_id, s.title) if s.subject_id or s.title else "Нет пары",
                        "elective": s.subject_id is None and bool(s.title),
                        "status": s.status,
                        "kind": KIND_LABEL.get(s.kind, ""),
                        "sub": s.subgroup,
                        "past": table.is_past(day, s.pair, now),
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
        init_data = header[4:] if header.lower().startswith("tma ") else request.headers.get("X-Init-Data", "")
        tg_user = check_init_data(init_data, token)
        if tg_user is None:
            raise web.HTTPUnauthorized(text=json.dumps({"error": "Открой приложение из Telegram"}))
        uid = tg_user["id"]
        user = await repo.get_user(uid)
        if user is None or user.blocked:
            raise web.HTTPForbidden(text=json.dumps({"error": "Сначала напиши боту /start"}))
        if access is not None:
            is_owner, _ = await access.check_owner(uid, tg_user.get("username"))
            if not await access.allowed(uid, tg_user.get("username"), is_owner):
                raise web.HTTPForbidden(text=json.dumps({"error": "Нет доступа — попроси владельца бота"}))
        return user

    async def refresh_panel(user: User) -> None:
        """Оценки поменялись в приложении — обновим и меню в чате."""
        if bot is None or panel is None or not user.panel_msg_id:
            return
        from ..screens import main_screen

        with suppress(Exception):
            await panel._edit(bot, user.id, user.panel_msg_id, await main_screen(repo, user))

    async def page(_: web.Request) -> web.Response:
        return web.Response(
            body=PAGE.read_bytes(), content_type="text/html", charset="utf-8", headers={"Cache-Control": "no-cache"}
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
        await refresh_panel(user)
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
        await refresh_panel(user)
        return web.json_response({"removed": removed, "state": await build_state(repo, user)})

    @web.middleware
    async def errors(request: web.Request, handler):
        try:
            return await handler(request)
        except web.HTTPException as exc:
            if exc.text and exc.text.startswith("{"):
                exc.content_type = "application/json"
            raise
        except Exception:
            log.exception("Mini App: ошибка %s %s", request.method, request.path)
            return web.json_response({"error": "Что-то пошло не так"}, status=500)

    app = web.Application(middlewares=[errors], client_max_size=64 * 1024)
    app.router.add_get("/", page)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/grades", add)
    app.router.add_post("/api/undo", undo)
    return app


async def start_server(app: web.Application, host: str, port: int) -> web.AppRunner:
    from aiohttp import web

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("📱 Mini App слушает http://%s:%s", host, port)
    return runner
