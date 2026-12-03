"""Утренняя сводка: в 7:30 (время настраивается) — пары на сегодня с заменами и аудиториями и что сдать.

Приходит только в дни, когда есть пары. Отдельным сообщением — панель не трогает.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from . import screens
from .logic import Overview, display_name, parse_hhmm, plural, short_list
from .models import User
from .plan_text import now_local
from .schedule import KIND_LABEL, WEEKDAYS, Timetable, fmt_bell, slot_name
from .screens import esc

if TYPE_CHECKING:
    from aiogram import Bot

    from .repo import Repo

log = logging.getLogger(__name__)

DIGEST_OFF = "dg:off"  # кнопка «🔕 Не присылать»
LATE = timedelta(hours=3)  # бот был выключен утром — позже 10:30 уже не шлём


def digest_text(user: User, table: Timetable, views: list, day: date) -> str | None:
    """Текст сводки на день. None — пар нет (выходной, каникулы, практика)."""
    slots = table.day(day, with_cancelled=True)
    if not any(s.status != "cancelled" for s in slots):
        return None
    names = {v.id: display_name(v.label) for v in views}
    by_id = {v.id: v for v in views}
    count = sum(1 for s in slots if s.status != "cancelled")
    lines = [f"☀️ <b>Доброе утро! {WEEKDAYS[day.weekday()]} {day:%d.%m}</b> — {pairs_word(count)}"]
    changed = any(s.status != "plan" for s in slots)
    if changed:
        lines.append("🔁 Сегодня есть замены")
    lines.append("")
    for s in slots:
        name = esc(slot_name(names, s.subject_id, s.title))
        time = fmt_bell(table.bells, s.pair)
        kind = f" · {KIND_LABEL[s.kind]}" + (f" ({s.subgroup} подгр.)" if s.subgroup else "") if s.kind else ""
        room = f" · ауд. {esc(s.room)}" if s.room else ""
        if s.status == "cancelled":
            lines.append(f"✖️ <s>{s.pair}. {name}</s> — отменили")
        elif s.status == "changed":
            lines.append(f"🔁 <b>{s.pair}.</b> {time} <b>{name}</b>{kind}{room} — замена")
        else:
            lines.append(f"<b>{s.pair}.</b> {time} {name}{kind}{room}")
    todo = []
    seen = set()
    for s in slots:
        v = by_id.get(s.subject_id) if s.status != "cancelled" else None
        if v is None or v.id in seen or not v.open_works:
            continue
        seen.add(v.id)
        works = [w for w in v.open_works if not s.kind or w.kind == s.kind] or v.open_works
        todo.append(f"{esc(display_name(v.label))} — {short_list([esc(w.short) for w in works], 4)}")
    if todo:
        lines.append("")
        lines.append("🔬 <b>Можно сдать сегодня:</b> " + "; ".join(todo))
    problems = [v for v in views if v.problems and any(x.subject_id == v.id for x in slots)]
    no_okr = [v for v in problems if any(p.kind == "no_okr" for p in v.problems)]
    if no_okr:
        lines.append("📝 Нет ОКР: " + ", ".join(esc(display_name(v.label)) for v in no_okr[:4]))
    return "\n".join(lines)


def pairs_word(n: int) -> str:
    return plural(n, ("пара", "пары", "пар"))


def keyboard() -> InlineKeyboardMarkup:
    rows = []
    if screens.WEBAPP_URL:
        rows.append([screens.app_button()])
    rows.append([InlineKeyboardButton(text="🔕 Не присылать утром", callback_data=DIGEST_OFF)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def digest_due(user: User, now: datetime) -> bool:
    """Пора ли слать: время настало, сегодня ещё не слали и не слишком поздно."""
    if not user.digest_on or not user.onboarded or user.blocked:
        return False
    today = now.date().isoformat()
    if user.digest_seen == today:
        return False
    at = parse_hhmm(user.digest_time or "07:30")
    if at is None:
        return False
    start = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    return start <= now < start + LATE


async def build_digest(repo: Repo, user: User, day: date) -> str | None:
    table = await repo.timetable(user)
    if table is None:
        return None
    views = await repo.views(user)
    text = digest_text(user, table, views, day)
    if text is None:
        return None
    from .stipend import stipend_line

    line = stipend_line(user, Overview(views))
    if line and day.weekday() == 0:  # по понедельникам — напомнить, как дела со стипендией
        text += "\n" + line
    return text


async def send_digest(bot: Bot, repo: Repo, user: User, day: date) -> bool:
    text = await build_digest(repo, user, day)
    if text is None:
        return False
    await bot.send_message(user.id, text, reply_markup=keyboard())
    return True


async def check_digests(bot: Bot, repo: Repo) -> int:
    """Один проход: кому пора — прислать сводку. Возвращает число отправленных."""
    sent = 0
    for user in await repo.reminder_candidates():
        now = now_local(user)
        if not digest_due(user, now):
            continue
        today = now.date()
        # Сначала отметить: даже если упадёт — второй раз за утро не пришлём.
        await repo.update_user(user.id, digest_seen=today.isoformat())
        try:
            if await send_digest(bot, repo, user, today):
                sent += 1
        except TelegramForbiddenError:
            await repo.update_user(user.id, blocked=True)
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after)
        except TelegramAPIError:
            log.warning("Не отправил утреннюю сводку %s", user.id, exc_info=True)
        except Exception:  # noqa: BLE001 — один пользователь не должен ломать остальных
            log.warning("Не собрал утреннюю сводку %s", user.id, exc_info=True)
        await asyncio.sleep(0.05)
    return sent
