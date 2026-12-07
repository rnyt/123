"""Связка сайта колледжа с ботом: предметы и расписание из файла, замены — каждый день сами.

* Импорт расписания: находим группу, сопоставляем названия с предметами пользователя
  («Бел язык» = «Белорусский язык»), недостающие предметы создаём. Переименовать можно потом —
  пары привязаны к предмету, а не к тексту, так что расписание обновится само.
* Замены: файл проверяется по расписанию (после обеда его обычно и выкладывают). Для группы
  пользователя пары дня пересобираются; деление «Эл. приборы (1)/ТОЭ (2)» — по подгруппам.
  Пара у подгруппы — почти всегда ЛР или ПР, поэтому бот спрашивает и добавляет работу в предмет.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot import clock, source
from bot.callbacks import Site
from bot.logic import match_subjects, norm
from bot.models import LAB, PRAC, User
from bot.schedule import EVEN, EVERY, ODD, PARITY_LABEL, WEEKDAYS, split_elective, split_kind
from bot.source.changes import ChangesDoc, Row
from bot.source.grid import Week

if TYPE_CHECKING:
    from aiogram import Bot

    from bot.models import Subject
    from bot.repo import Repo

log = logging.getLogger(__name__)

CHECK_EVERY = 20 * 60  # замены — каждые 20 минут
HOT_EVERY = 5 * 60  # а когда колледж обычно выкладывает замены — каждые 5 минут
HOT_HOURS = (12, 19)
LOOP_EVERY = HOT_EVERY
SCHEDULE_EVERY = 12 * 3600  # расписание на семестр — дважды в день
QUIET = (7, 22)  # ночью сайт не дёргаем и не пишем


def _local_now(user: User) -> datetime:
    from bot.plan_text import now_local

    return now_local(user)


# ---------------------------------------------------------------- сопоставление названий


# Одно и то же, а по буквам не похоже: «Физ-ра» в заменах = «ФКиЗ» в расписании.
_SAME = (
    {"фкиз", "физ ра", "физра", "физкультура", "физ культура", "физическая культура", "физическая культура и здоровье"},
)


def _same_group(name: str) -> set[str]:
    q = norm(name)
    return next((g for g in _SAME if q in g), set())


def find_subject(name: str, subjects: list[Subject]) -> Subject | None:
    """Предмет пользователя для названия из файла: «Бел.лит» → «Белорусская литература»."""
    if not name.strip():
        return None
    same = _same_group(name)
    if same:
        hits = [s for s in subjects if norm(s.name) in same or (s.short and norm(s.short) in same)]
        if len(hits) == 1:
            return hits[0]
    found = match_subjects(name, subjects)
    if len(found) == 1:
        return found[0]
    q = norm(name)
    exact = [s for s in found if norm(s.name) == q or (s.short and norm(s.short) == q)]
    return exact[0] if len(exact) == 1 else None


@dataclass(slots=True)
class Preview:
    group: str
    text: str  # неделя в формате бота, названия — как у пользователя
    create: list[str] = field(default_factory=list)  # таких предметов нет — создадим
    matched: list[tuple[str, str]] = field(default_factory=list)  # (как в файле, мой предмет)
    electives: list[str] = field(default_factory=list)
    pairs: int = 0


def week_rooms(week: Week) -> dict[int, dict[tuple[int, int], str]]:
    """Аудитории из файла расписания: {день: {(пара, неделя): «325»}} — для repo.set_lessons."""
    return {wd: {(it.pair, it.parity): it.room for it in items if it.room} for wd, items in week.days.items()}


def preview(week: Week, subjects: list[Subject]) -> Preview:
    out = Preview(week.group, "")
    rename: dict[str, str] = {}
    for items in week.days.values():
        for it in items:
            if it.name in rename:
                continue
            title = split_elective(it.name)
            if title is not None:
                rename[it.name] = it.name
                if title not in out.electives:
                    out.electives.append(title)
                continue
            base, _, _ = split_kind(it.name)
            subject = find_subject(base, subjects)
            if subject is None:
                rename[it.name] = it.name
                if base not in out.create:
                    out.create.append(base)
            else:
                rename[it.name] = it.name.replace(base, subject.name, 1)
                if (base, subject.name) not in out.matched and norm(base) != norm(subject.name):
                    out.matched.append((base, subject.name))
    renamed = Week(week.group, header=week.header)
    for wd, items in week.days.items():
        renamed.days[wd] = [type(it)(it.pair, it.parity, rename[it.name], it.room) for it in items]
    out.text = renamed.text()
    out.pairs = week.count
    return out


# ---------------------------------------------------------------- замены


@dataclass(slots=True)
class Ask:
    pair: int
    subject_id: int
    name: str


@dataclass(slots=True)
class Applied:
    day: date
    lines: list[str] = field(default_factory=list)
    ask_subgroup: bool = False
    ask_kind: list[Ask] = field(default_factory=list)
    parity_note: str = ""


def _room_for(user: User, row: Row) -> str:
    """Аудитория: «202/325» при делении на подгруппы — первая у 1-й, вторая у 2-й."""
    rooms = [r.strip() for r in row.room.split("/") if r.strip()]
    if len(rooms) <= 1:
        return rooms[0] if rooms else ""
    subs = [sg for sg, _ in row.options()]
    if user.subgroup and user.subgroup in subs:
        i = subs.index(user.subgroup)
        return rooms[i] if i < len(rooms) else ""
    return "/".join(rooms) if not user.subgroup else ""


def _option_for(user: User, row: Row) -> tuple[str | None, bool, bool]:
    """(что будет у меня или None — пары нет, поделено ли по подгруппам, надо ли спросить подгруппу)."""
    opts = row.options()
    if not opts:
        return None, False, False
    groups = {sg for sg, _ in opts}
    if groups == {0}:
        return opts[0][1], False, False
    if user.subgroup in groups:
        return next(n for sg, n in opts if sg == user.subgroup), True, False
    if user.subgroup == 0:
        return " / ".join(f"{n} ({sg})" if sg else n for sg, n in opts), True, True
    return None, True, False  # у моей подгруппы этой пары нет


async def apply_changes(repo: Repo, user: User, doc: ChangesDoc) -> Applied | None:
    """Ставит замены из файла на день doc.day. None — для группы замен нет или день не подходит."""
    if doc.day is None or not user.src_group:
        return None
    rows = doc.for_group(user.src_group)
    if not rows:
        return None
    table = await repo.timetable(user)
    if table is None:
        return None
    result = Applied(doc.day)
    if doc.parity in (ODD, EVEN) and table.lessons and table.week_parity(doc.day) != doc.parity:
        flip = table.flip_for(doc.day, doc.parity)
        await repo.update_semester(user.id, user.semester_id, week_flip=flip)
        table = await repo.timetable(user)
        assert table is not None
        result.parity_note = f"Неделя по заменам — {PARITY_LABEL[doc.parity].split(' ')[0]}, поправил чередование"
    subjects = [s for s in await repo.list_subjects(user.id, user.semester_id) if not s.practice]
    names = {s.id: s.name for s in subjects}
    current = {s.pair: (s.subject_id, s.title, s.kind, s.subgroup, "") for s in table.planned(doc.day)}
    for row in rows:
        pairs = doc.pairs(row.pairs_text)
        if not pairs:
            continue
        name, split, ask = _option_for(user, row)
        result.ask_subgroup |= ask
        for pair in pairs:
            before = current.get(pair)
            was = (names.get(before[0]) or before[1]) if before and (before[0] or before[1]) else ""
            label = f"{pair}-я пара"
            if name is None:
                current.pop(pair, None)
                if was or row.old:
                    result.lines.append(f"{label}: ✖️ не будет ({was or row.old})")
                continue
            title = split_elective(name)
            subject = None if title is not None or ask else find_subject(name, subjects)
            sid = subject.id if subject else None
            shown = subject.name if subject else (title or name)
            place = _room_for(user, row)
            current[pair] = (sid, "" if sid else (title or name), "", user.subgroup if split else 0, place)
            if split and sid:
                result.ask_kind.append(Ask(pair, sid, subject.name))
            if not row.old and row.old_given:
                change = " (добавили)"  # в файле «-----»: пары не было, а классный час сдвинется
            else:
                change = f" вместо {was}" if was and was != shown else (" (добавили)" if not was else "")
            if split and not ask:
                change += f" — только у {user.subgroup}-й подгруппы"
            room = f" · ауд. {place}" if place else ""
            result.lines.append(f"{label}: {shown}{change}{room}")
    entries = [(p, *v) for p, v in sorted(current.items())]
    await repo.set_change(user, doc.day.isoformat(), entries, source="site")
    return result


def changes_message(applied: Applied) -> str:
    d = applied.day
    lines = [f"🔁 <b>Замены на {WEEKDAYS[d.weekday()]} {d:%d.%m}</b> — уже в расписании"]
    lines += [f"• {line}" for line in applied.lines] or ["• Пары как по расписанию"]
    if applied.parity_note:
        lines.append(f"\n🔄 {applied.parity_note}")
    if applied.ask_subgroup:
        lines.append("\n👥 Группу делят на подгруппы. В какой ты? Запомню и поставлю твои пары.")
    elif applied.ask_kind:
        lines.append("\n🔬 Пара у подгруппы — это лабораторная или практическая? Добавлю её в предмет.")
    return "\n".join(lines)


def changes_keyboard(applied: Applied, app: InlineKeyboardButton | None) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []
    d = int(applied.day.strftime("%Y%m%d"))
    if applied.ask_subgroup:
        rows.append(
            [
                InlineKeyboardButton(text="1-я подгруппа", callback_data=Site(a="g", v=1, d=d).pack()),
                InlineKeyboardButton(text="2-я подгруппа", callback_data=Site(a="g", v=2, d=d).pack()),
            ]
        )
    else:
        for ask in applied.ask_kind[:4]:
            short = ask.name if len(ask.name) <= 18 else ask.name[:17] + "…"
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🔬 ЛР · {short}",
                        callback_data=Site(a="k", v=1, d=d, p=ask.pair, s=ask.subject_id).pack(),
                    ),
                    InlineKeyboardButton(
                        text="🛠 ПР", callback_data=Site(a="k", v=2, d=d, p=ask.pair, s=ask.subject_id).pack()
                    ),
                    InlineKeyboardButton(
                        text="Обычная", callback_data=Site(a="k", v=0, d=d, p=ask.pair, s=ask.subject_id).pack()
                    ),
                ]
            )
    if app is not None:
        rows.append([app])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def set_pair_kind(repo: Repo, user: User, day: date, pair: int, sid: int, kind: str) -> bool:
    """Ответ «ЛР / ПР» на вопрос о паре подгруппы: отметить пару и добавить работу в предмет."""
    changes = [c for c in await repo.list_changes(user.id, user.semester_id) if c.day == day.isoformat()]
    target = next((c for c in changes if c.pair == pair and c.subject_id == sid), None)
    if target is None:
        return False
    if target.kind == kind:
        return True
    entries = [
        (c.pair, c.subject_id, c.title, kind if c is target else c.kind, c.subgroup, c.room)
        for c in changes
        if c.pair > 0
    ]
    await repo.set_change(user, day.isoformat(), entries, source=target.source)
    if kind in (LAB, PRAC) and not target.kind:
        await repo.add_works(user, sid, kind, [None])
    return True


# ---------------------------------------------------------------- проверка сайта


@dataclass
class _Cache:
    fetched: dict[str, tuple[float, source.Fetched]] = field(default_factory=dict)

    async def get(self, url: str, ttl: float) -> source.Fetched:
        now = clock.now()
        hit = self.fetched.get(url)
        if hit and now - hit[0] < ttl:
            return hit[1]
        f = await source.fetch(url)
        self.fetched[url] = (now, f)
        if len(self.fetched) > 50:
            self.fetched.pop(next(iter(self.fetched)))
        return f


CACHE = _Cache()


def changes_ttl(user: User) -> int:
    """Как часто перекачивать файл замен: днём, когда их выкладывают, — чаще."""
    hour = _local_now(user).hour
    return HOT_EVERY - 30 if HOT_HOURS[0] <= hour < HOT_HOURS[1] else CHECK_EVERY - 60


def upcoming(doc: ChangesDoc, today: date) -> list[ChangesDoc]:
    """Дни файла, которые ещё впереди (сегодня и до 10 дней): в одном файле бывает несколько дней."""
    return [d for d in doc.days() if d.day is not None and today <= d.day <= today + timedelta(days=10)]


async def sync_changes(repo: Repo, user: User, force: bool = False) -> list[Applied]:
    """Скачивает замены и ставит их (все дни из файла), если файл новый. Ошибки сайта — молча."""
    if not user.chg_url or not user.src_group or (not user.chg_auto and not force):
        return []
    f = await CACHE.get(user.chg_url, 60 if force else changes_ttl(user))
    today = _local_now(user).date()
    doc, _ = await source.load_changes(f, today)
    days = upcoming(doc, today)
    if not days:
        return []
    key = f"{days[0].day.isoformat()}:{f.digest}:{user.subgroup}"  # type: ignore[union-attr]
    if key == user.chg_seen and not force:
        return []
    out = [a for d in days if (a := await apply_changes(repo, user, d)) is not None]
    await repo.update_user(user.id, chg_seen=key)
    return out


@dataclass(slots=True)
class Connected:
    notice: str
    data: dict
    user: User


async def connect_changes(
    repo: Repo, user: User, f: source.Fetched, doc: ChangesDoc, group: str, auto: bool, bot: Bot | None
) -> Connected:
    """Запомнить файл замен и сразу поставить свежие замены (и написать о них в чат)."""
    CACHE.fetched[f.url] = (clock.now(), f)
    user = await repo.update_user(user.id, chg_url=f.url, chg_auto=auto, src_group=group)
    today = _local_now(user).date()
    rows = doc.for_group(group)
    day = ", ".join(f"{WEEKDAYS[d.day.weekday()]} {d.day:%d.%m}" for d in doc.days() if d.day) or "дата не найдена"
    data: dict = {"day": doc.day.isoformat() if doc.day else None, "groups": doc.groups(), "rows": []}
    for row in rows:
        data["rows"].append({"pairs": row.pairs_text, "old": row.old, "new": row.new, "room": row.room})
    notice = f"✅ Замены подключены. В файле — {day}, групп: {len(doc.groups())}"
    days = upcoming(doc, today)
    if not any(d.for_group(group) for d in doc.days()):
        return Connected(notice + f"\nДля {group} замен в этом файле нет", data, user)
    if not days:
        return Connected(notice + "\nФайл старый — новые замены поставлю, как только появятся", data, user)
    if not auto:
        return Connected(notice, data, user)
    done = [a for d in days if (a := await apply_changes(repo, user, d)) is not None]
    if not done:
        return Connected(notice, data, user)
    user = await repo.update_user(user.id, chg_seen=f"{days[0].day.isoformat()}:{f.digest}:{user.subgroup}")  # type: ignore[union-attr]
    if bot is not None:
        for applied in done:
            try:
                await notify(bot, user, changes_message(applied), changes_keyboard(applied, _app()))
            except Exception:  # noqa: BLE001 — сообщение в чат не главное
                log.warning("Не отправил замены %s", user.id, exc_info=True)
    return Connected(notice + "\n" + "\n".join(line for a in done for line in a.lines[:6]), data, user)


_searched: dict[int, float] = {}  # кому и когда искали файл замен рядом с расписанием


async def discover_changes(repo: Repo, user: User, bot: Bot | None, force: bool = False) -> Connected | None:
    """Расписание взято с сайта, а замены не подключены — поищем файл замен рядом и подключим сами."""
    if user.chg_url or not user.src_url or not user.src_group or not user.chg_auto:
        return None
    now = clock.now()
    if not force and now - _searched.get(user.id, -SCHEDULE_EVERY) < SCHEDULE_EVERY:
        return None
    _searched[user.id] = now
    found = await source.find_changes(user.src_url, _local_now(user).date())
    if found is None:
        return None
    f, doc = found
    log.info("Нашёл замены для %s: %s", user.id, f.url)
    return await connect_changes(repo, user, f, doc, user.src_group, True, bot)


_ROOMS_TRIED: set[tuple[int, str]] = set()


async def check_schedule(repo: Repo, user: User) -> bool:
    """Файл расписания на сайте поменялся (новое полугодие)? True — надо сказать пользователю."""
    if not user.src_url:
        return False
    f = await CACHE.get(user.src_url, SCHEDULE_EVERY - 60)
    tried = (user.id, f.digest)
    if f.digest == user.src_hash and tried not in _ROOMS_TRIED:
        _ROOMS_TRIED.add(tried)  # PDF разбираем один раз за запуск, а не каждые 20 минут
        if not any(x.room for x in await repo.list_lessons(user.id, user.semester_id)):
            week = source.find_week((await source.load_schedule(f)).weeks, user.src_group or "")
            if week is not None:  # расписание ставили до того, как бот научился брать кабинеты — допишем
                await repo.fill_rooms(user, week_rooms(week))
    if f.digest in (user.src_hash, user.src_seen):
        return False
    weeks = (await source.load_schedule(f)).weeks
    if source.find_week(weeks, user.src_group or "") is None:
        return False
    await repo.update_user(user.id, src_seen=f.digest)
    return True


async def notify(bot: Bot, user: User, text: str, markup: InlineKeyboardMarkup | None) -> None:
    await bot.send_message(user.id, text, reply_markup=markup)


def _app() -> InlineKeyboardButton | None:
    from bot import screens

    return screens.app_button() if screens.WEBAPP_URL else None


async def check_site(bot: Bot, repo: Repo) -> int:
    sent = 0
    for user in await repo.site_users():
        hour = _local_now(user).hour
        if not QUIET[0] <= hour < QUIET[1]:
            continue
        try:
            if await discover_changes(repo, user, bot) is not None:
                sent += 1
                user = await repo.get_user(user.id) or user
            for applied in await sync_changes(repo, user):
                await notify(bot, user, changes_message(applied), changes_keyboard(applied, _app()))
                sent += 1
            if await check_schedule(repo, user):
                app = _app()
                text = (
                    "🗓 <b>На сайте колледжа новое расписание</b>\n"
                    f"Для группы {user.src_group} оно отличается от того, что стоит в боте. "
                    "Открой приложение → Расписание → «С сайта», посмотри и поставь."
                )
                await notify(bot, user, text, InlineKeyboardMarkup(inline_keyboard=[[app]]) if app else None)
                sent += 1
        except source.SourceError as exc:
            log.info("Сайт для %s: %s", user.id, exc)
        except TelegramForbiddenError:
            await repo.update_user(user.id, blocked=True)
        except TelegramAPIError:
            log.warning("Не отправил замены %s", user.id, exc_info=True)
        except Exception:  # noqa: BLE001 — один странный файл не должен ломать проверку остальных
            log.exception("Ошибка проверки сайта для %s", user.id)
        await asyncio.sleep(0.05)
    return sent


async def site_loop(bot: Bot, repo: Repo, interval: int = LOOP_EVERY) -> None:
    log.info("Расписание и замены с сайта: проверка каждые %s мин", interval // 60)
    await asyncio.sleep(30)
    while True:
        try:
            await check_site(bot, repo)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Ошибка в проверке сайта")
        await asyncio.sleep(interval)


__all__ = [
    "EVERY",
    "Applied",
    "Preview",
    "apply_changes",
    "changes_keyboard",
    "changes_message",
    "check_site",
    "connect_changes",
    "discover_changes",
    "find_subject",
    "preview",
    "set_pair_kind",
    "site_loop",
    "sync_changes",
]
