"""Доступ к данным. Каждый метод проверяет, что данные принадлежат пользователю."""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

import aiosqlite

from . import clock
from .dates import next_term, term_for, to_date
from .logic import (
    MAX_SUBJECTS,
    MAX_WORKS_PER_SUBJECT,
    SCALES,
    SubjectView,
    display_name,
    local_dt,
    norm,
    parse_subject_entry,
)
from .models import WORK_KINDS, Change, Grade, Lesson, Semester, Subject, User, Work
from .schedule import Timetable, default_start, load_bell_list, load_bells, load_halves

_USER_FIELDS = {
    "name", "username", "onboarded", "scale", "pass_mark", "semester_id", "remind_every", "remind_time",
    "skip_sunday", "works_reminders", "tz", "clean_chat", "panel_msg_id", "last_data_at",
    "last_reminded_at", "snooze_until", "blocked", "final_mode", "calc_mode", "bells", "subgroup",
    "src_url", "src_group", "src_hash", "src_seen", "chg_url", "chg_auto", "chg_seen",
    "digest_on", "digest_time", "digest_seen", "stip_base", "stip_rules", "web_key", "look",
    "half_titles",
}  # fmt: skip
_SEMESTER_FIELDS = {
    "title", "course", "term", "session_start", "session_end", "holidays_start", "holidays_end",
    "archive_asked_at", "archive_ask", "study_start", "week_flip", "plan",
}  # fmt: skip
_SUBJECT_FIELDS = {
    "name", "short", "okr_count", "control", "exam_grade", "credit", "project", "project_grade", "general",
    "prev_marks", "hours", "lab_hours", "practice", "practice_start", "practice_end", "practice_grade", "practice_mode",
    "hours_adj", "lab_adj",
}  # fmt: skip
HAS_LETTERS = re.compile(r"[^\W\d_]")


def _range(start: str | None, end: str | None) -> tuple[date, date] | None:
    a, b = to_date(start), to_date(end)
    return (a, b) if a and b else None


def semester_label(course: int | None, term: int | None) -> str:
    return f"{course} курс · {term} семестр" if course and term else "Семестр"


def _clean(value: Any) -> Any:
    return int(value) if isinstance(value, bool) else value


class Repo:
    def __init__(self, db: aiosqlite.Connection, default_tz: str = "Europe/Minsk") -> None:
        self.db = db
        self.default_tz = default_tz
        # Одно соединение на всё приложение: запись идёт строго по очереди.
        self.lock = asyncio.Lock()

    # ------------------------------------------------------------ helpers

    async def _one(self, sql: str, params: Sequence[Any] = ()) -> aiosqlite.Row | None:
        async with self.db.execute(sql, params) as cur:
            return await cur.fetchone()

    async def _all(self, sql: str, params: Sequence[Any] = ()) -> list[aiosqlite.Row]:
        async with self.db.execute(sql, params) as cur:
            return list(await cur.fetchall())

    @asynccontextmanager
    async def tx(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self.lock:
            try:
                yield self.db
            except BaseException:
                await self.db.rollback()
                raise
            else:
                await self.db.commit()

    @staticmethod
    def _marks(items: Sequence[Any]) -> str:
        return ",".join("?" * len(items))

    async def _update(self, table: str, allowed: set[str], where: str, params: Sequence[Any], **fields: Any) -> int:
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"Неизвестные поля {table}: {unknown}")
        if not fields:
            return 0
        columns = ", ".join(f"{key} = ?" for key in fields)
        async with self.tx() as db:
            cur = await db.execute(
                f"UPDATE {table} SET {columns} WHERE {where}", (*map(_clean, fields.values()), *params)
            )
        return cur.rowcount

    # ------------------------------------------------------------ users

    async def get_user(self, uid: int) -> User | None:
        row = await self._one("SELECT * FROM users WHERE id = ?", (uid,))
        return User.from_row(row) if row else None

    async def user_by_web_key(self, key_hash: str) -> User | None:
        row = await self._one("SELECT * FROM users WHERE web_key = ?", (key_hash,))
        return User.from_row(row) if row else None

    async def ensure_user(self, uid: int, name: str = "", username: str | None = None) -> User:
        username = username.lower() if username else None
        user = await self.get_user(uid)
        if user is None:
            async with self.tx() as db:
                await db.execute(
                    "INSERT OR IGNORE INTO users (id, name, username, created_at, tz, pass_mark)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (uid, name or "", username, clock.now(), self.default_tz, SCALES[10]),
                )
            user = await self.get_user(uid)
            assert user is not None
        elif (name and user.name != name) or user.username != username:
            user = await self.update_user(uid, name=name or user.name, username=username)
        return user

    async def update_user(self, uid: int, **fields: Any) -> User:
        await self._update("users", _USER_FIELDS, "id = ?", (uid,), **fields)
        user = await self.get_user(uid)
        assert user is not None
        return user

    async def set_panel(self, uid: int, message_id: int | None) -> None:
        async with self.tx() as db:
            await db.execute("UPDATE users SET panel_msg_id = ? WHERE id = ?", (message_id, uid))

    async def site_users(self) -> list[User]:
        """Кто взял расписание или замены с сайта колледжа."""
        rows = await self._all(
            "SELECT * FROM users WHERE blocked = 0 AND src_group IS NOT NULL AND (src_url IS NOT NULL OR chg_url IS NOT NULL)"
        )
        return [User.from_row(r) for r in rows]

    async def reminder_candidates(self) -> list[User]:
        rows = await self._all("SELECT * FROM users WHERE onboarded = 1 AND blocked = 0")
        return [User.from_row(r) for r in rows]

    async def all_users(self) -> list[User]:
        rows = await self._all("SELECT * FROM users ORDER BY COALESCE(last_data_at, created_at) DESC")
        return [User.from_row(r) for r in rows]

    async def find_user_by_username(self, username: str) -> User | None:
        row = await self._one("SELECT * FROM users WHERE username = ?", (username.lower().lstrip("@"),))
        return User.from_row(row) if row else None

    async def delete_user(self, uid: int) -> None:
        async with self.tx() as db:
            await db.execute("DELETE FROM users WHERE id = ?", (uid,))

    async def _touch(self, db: aiosqlite.Connection, uid: int, ts: int) -> None:
        await db.execute("UPDATE users SET last_data_at = ? WHERE id = ?", (ts, uid))

    # ------------------------------------------------------------ semesters

    async def ensure_semester(self, user: User) -> User:
        if user.semester_id and await self.get_semester(user.id, user.semester_id):
            return user
        today = local_dt(clock.now(), user.tz).date()
        await self._create_semester(user.id, 1, term_for(today), archive_id=None)
        return await self.update_user(user.id)

    async def _create_semester(self, uid: int, course: int, term: int, archive_id: int | None) -> Semester:
        ts = clock.now()
        title = semester_label(course, term)
        async with self.tx() as db:
            if archive_id:
                await db.execute(
                    "UPDATE semesters SET archived_at = ? WHERE id = ? AND user_id = ?", (ts, archive_id, uid)
                )
            cur = await db.execute(
                "INSERT INTO semesters (user_id, title, created_at, course, term, plan) VALUES (?, ?, ?, ?, ?, 1)",
                (uid, title, ts, course, term),
            )
            sem_id = cur.lastrowid
            await db.execute("UPDATE users SET semester_id = ? WHERE id = ?", (sem_id, uid))
        semester = await self.get_semester(uid, sem_id)
        assert semester is not None
        return semester

    async def update_semester(self, uid: int, sem_id: int | None, **fields: Any) -> Semester | None:
        if "course" in fields or "term" in fields:
            current = await self.get_semester(uid, sem_id)
            if current is not None:
                course = fields.get("course", current.course)
                term = fields.get("term", current.term)
                fields["title"] = semester_label(course, term)
        await self._update("semesters", _SEMESTER_FIELDS, "id = ? AND user_id = ?", (sem_id, uid), **fields)
        return await self.get_semester(uid, sem_id)

    async def start_new_semester(self, user: User) -> Semester:
        """Текущий семестр уходит в архив, создаётся следующий (2-й того же курса или 1-й следующего)."""
        current = await self.get_semester(user.id, user.semester_id)
        course, term = next_term(current.course if current else 1, current.term if current else 1)
        return await self._create_semester(user.id, course, term, archive_id=user.semester_id)

    async def get_semester(self, uid: int, sem_id: int | None) -> Semester | None:
        if not sem_id:
            return None
        row = await self._one("SELECT * FROM semesters WHERE id = ? AND user_id = ?", (sem_id, uid))
        return Semester.from_row(row) if row else None

    async def list_semesters(self, uid: int) -> list[Semester]:
        rows = await self._all("SELECT * FROM semesters WHERE user_id = ? ORDER BY created_at DESC, id DESC", (uid,))
        return [Semester.from_row(r) for r in rows]

    async def last_archived(self, uid: int) -> Semester | None:
        row = await self._one(
            "SELECT * FROM semesters WHERE user_id = ? AND archived_at IS NOT NULL"
            " ORDER BY archived_at DESC, id DESC LIMIT 1",
            (uid,),
        )
        return Semester.from_row(row) if row else None

    async def copy_subjects(self, user: User, from_sem: int, to_sem: int) -> int:
        """Перенести список предметов в новый семестр. Оценки начинаются заново, а отметка за прошлый
        семестр сохраняется у предмета (prev_marks) и войдёт в итог, если предмет идёт несколько семестров."""
        views = await self.views(user, from_sem)
        if not views or not await self.get_semester(user.id, to_sem):
            return 0
        ts = clock.now()
        views = [v for v in views if not v.subject.practice]  # практика — своя в каждом семестре
        async with self.tx() as db:
            for pos, v in enumerate(views):
                s = v.subject
                await db.execute(
                    "INSERT INTO subjects (user_id, semester_id, name, short, okr_count, position, created_at,"
                    " control, project, general, prev_marks) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        user.id, to_sem, s.name, s.short, s.okr_count, pos, ts,
                        s.control, int(s.project), int(s.general), v.carry,
                    ),
                )  # fmt: skip
        return len(views)

    async def carried_marks(self, user: User) -> dict[str, str]:
        """Отметки предметов прошлого (архивного) семестра по названию и сокращению — для продолжения предмета."""
        previous = await self.last_archived(user.id)
        if previous is None or previous.id == user.semester_id:
            return {}
        result: dict[str, str] = {}
        for v in await self.views(user, previous.id):
            if v.subject.practice:
                continue
            carry = v.carry
            if not carry:
                continue
            result.setdefault(norm(display_name(v.subject.name)), carry)
            if v.subject.short:
                result.setdefault(norm(v.subject.short), carry)
        return result

    # ------------------------------------------------------------ расписание

    async def list_lessons(self, uid: int, sem_id: int | None) -> list[Lesson]:
        rows = await self._all(
            "SELECT * FROM lessons WHERE user_id = ? AND semester_id = ? ORDER BY weekday, pair, parity",
            (uid, sem_id),
        )
        return [Lesson.from_row(r) for r in rows]

    async def _own_subject_ids(self, user: User) -> set[int]:
        return {s.id for s in await self.list_subjects(user.id, user.semester_id)}

    async def set_lessons(
        self,
        user: User,
        days: dict[int, Sequence[tuple[int, int, int]]],
        kinds: dict[int, dict[tuple[int, ...], tuple[str, int]]] | None = None,
        titles: dict[int, dict[tuple[int, int], str]] | None = None,
        rooms: dict[int, dict[tuple[int, int], str]] | None = None,
    ) -> int:
        """Заменить пары в указанных днях недели: {день: [(пара, неделя, предмет)]}. Возвращает число пар.

        kinds: {день: {(пара, неделя): (ЛР/ПР, подгруппа)}} — для лабораторных и практических по подгруппам.
        """
        own = await self._own_subject_ids(user)
        count = 0
        async with self.tx() as db:
            for weekday, entries in days.items():
                await db.execute(
                    "DELETE FROM lessons WHERE user_id = ? AND semester_id = ? AND weekday = ?",
                    (user.id, user.semester_id, weekday),
                )
                extra = (kinds or {}).get(weekday, {})
                named = (titles or {}).get(weekday, {})
                where = (rooms or {}).get(weekday, {})
                for pair, parity, sid in entries:
                    title = named.get((pair, parity), "") if sid == 0 else ""
                    if sid not in own and not title:
                        continue
                    kind, subgroup = extra.get((pair, parity, sid)) or extra.get((pair, parity), ("", 0))
                    # «ТОЭ(1)/Эл.приборы(2)» стоят как «каждую неделю» с подгруппой, а в файле — половинки
                    room = where.get((pair, parity)) or (where.get((pair, subgroup), "") if subgroup else "")
                    if not room and parity == 0:
                        room = where.get((pair, 1)) or where.get((pair, 2), "")
                    await db.execute(
                        "INSERT INTO lessons"
                        " (user_id, semester_id, subject_id, weekday, pair, parity, kind, subgroup, title, room)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (user.id, user.semester_id, sid or None, weekday, pair, parity, kind, subgroup, title, room),
                    )
                    count += 1
        return count

    async def fill_rooms(self, user: User, rooms: dict[int, dict[tuple[int, int], str]]) -> int:
        """Дописать аудитории к уже стоящим парам (расписание ставили, когда бот кабинеты ещё не брал)."""
        changed = 0
        lessons = await self.list_lessons(user.id, user.semester_id)
        async with self.tx() as db:
            for x in lessons:
                where = rooms.get(x.weekday, {})
                room = where.get((x.pair, x.parity)) or (where.get((x.pair, x.subgroup), "") if x.subgroup else "")
                if not room and x.parity == 0:
                    room = where.get((x.pair, 1)) or where.get((x.pair, 2), "")
                if room and not x.room:
                    await db.execute("UPDATE lessons SET room = ? WHERE id = ?", (room, x.id))
                    changed += 1
        return changed

    async def list_changes(self, uid: int, sem_id: int | None) -> list[Change]:
        rows = await self._all(
            "SELECT * FROM lesson_changes WHERE user_id = ? AND semester_id = ? ORDER BY day, pair",
            (uid, sem_id),
        )
        return [Change.from_row(r) for r in rows]

    async def set_change(self, user: User, day: str, entries: Sequence[tuple[Any, ...]], source: str = "") -> None:
        """Пары на конкретный день вместо расписания.

        entries: (пара, предмет или None) или (пара, предмет, название, вид, подгруппа[, аудитория]) —
        название — для пары не из списка предметов (факультатив, «Физ-ра» по замене).
        """
        own = await self._own_subject_ids(user)
        rows: list[tuple[int, int | None, str, str, int, str]] = [(0, None, "", "", 0, "")]
        for entry in entries:
            pair, sid, title, kind, subgroup, room = (*entry, "", "", 0, "")[:6]
            if sid is not None and sid not in own:
                sid = None
            if sid is None and not title:
                continue
            rows.append((pair, sid, title or "", kind or "", subgroup or 0, room or ""))
        async with self.tx() as db:
            await db.execute(
                "DELETE FROM lesson_changes WHERE user_id = ? AND semester_id = ? AND day = ?",
                (user.id, user.semester_id, day),
            )
            for pair, sid, title, kind, subgroup, room in rows:
                await db.execute(
                    "INSERT INTO lesson_changes (user_id, semester_id, day, pair, subject_id, title, kind, subgroup,"
                    " source, room) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (user.id, user.semester_id, day, pair, sid, title, kind, subgroup, source, room),
                )

    async def clear_change(self, user: User, day: str) -> int:
        async with self.tx() as db:
            cur = await db.execute(
                "DELETE FROM lesson_changes WHERE user_id = ? AND semester_id = ? AND day = ?",
                (user.id, user.semester_id, day),
            )
        return cur.rowcount

    async def add_practice(self, user: User, name: str, kind: str, start: date, end: date) -> Subject | None:
        """Практика — отдельный предмет: без ОКР, со своими датами. None — такое название уже есть."""
        added, _ = await self.add_subjects(user, [name], okr_count=0)
        if not added:
            return None
        return await self.update_subject(
            user, added[0].id, practice=kind, practice_start=start.isoformat(), practice_end=end.isoformat()
        )

    async def set_hours(
        self, user: User, hours: dict[int, int | None], labs: dict[int, int | None] | None = None
    ) -> int:
        """Часы по учебному плану; labs — из них на ЛР и ПР (только для указанных предметов)."""
        own = await self._own_subject_ids(user)
        async with self.tx() as db:
            for sid, value in hours.items():
                if sid in own:
                    await db.execute(
                        "UPDATE subjects SET hours = ? WHERE id = ? AND user_id = ?", (value, sid, user.id)
                    )
                    if labs is not None and sid in labs:
                        await db.execute(
                            "UPDATE subjects SET lab_hours = ? WHERE id = ? AND user_id = ?", (labs[sid], sid, user.id)
                        )
        return sum(1 for sid in hours if sid in own)

    async def timetable(self, user: User) -> Timetable | None:
        """Расписание текущего семестра со всеми заменами (None — семестра нет)."""
        semester = await self.get_semester(user.id, user.semester_id)
        if semester is None:
            return None
        lessons = await self.list_lessons(user.id, semester.id)
        changes = await self.list_changes(user.id, semester.id)
        practices = []
        for s in await self.list_subjects(user.id, semester.id):
            if s.practice:
                span = _range(s.practice_start, s.practice_end)
                if span:
                    practices.append((span[0], span[1], s.id))
        return Timetable(
            practices=practices,
            lessons=lessons,
            changes=Timetable.group_changes(changes),
            start=await self.study_start(user, semester),
            bells=load_bells(user.bells),
            bell_list=load_bell_list(user.bells),
            halves=load_halves(user.half_titles),
            flip=semester.week_flip,
            subgroup=user.subgroup,
            session=_range(semester.session_start, semester.session_end),
            holidays=_range(semester.holidays_start, semester.holidays_end),
        )

    async def study_start(self, user: User, semester: Semester) -> date:
        given = to_date(semester.study_start)
        if given is not None:
            return given
        previous = await self.last_archived(user.id)
        prev_end = to_date(previous.holidays_end) if previous and previous.id != semester.id else None
        return default_start(semester.term, local_dt(semester.created_at, user.tz).date(), prev_end)

    # ------------------------------------------------------------ subjects

    async def list_subjects(self, uid: int, sem_id: int | None) -> list[Subject]:
        rows = await self._all(
            "SELECT * FROM subjects WHERE user_id = ? AND semester_id = ? ORDER BY position, id", (uid, sem_id)
        )
        return [Subject.from_row(r) for r in rows]

    async def get_subject(self, user: User, sid: int) -> Subject | None:
        """Предмет текущего семестра пользователя (чужие и архивные — None)."""
        row = await self._one(
            "SELECT * FROM subjects WHERE id = ? AND user_id = ? AND semester_id = ?",
            (sid, user.id, user.semester_id),
        )
        return Subject.from_row(row) if row else None

    async def add_subjects(
        self, user: User, entries: Iterable[str], okr_count: int = 1
    ) -> tuple[list[Subject], list[str]]:
        """Добавляет предметы («Название (СОКР)»), пропуская дубликаты. Возвращает (добавленные, пропущенные)."""
        existing = await self.list_subjects(user.id, user.semester_id)
        seen = {norm(display_name(s.name)) for s in existing} | {norm(s.short) for s in existing if s.short}
        fresh: list[tuple[str, str | None]] = []
        skipped: list[str] = []
        for entry in entries:
            name, short = parse_subject_entry(entry)
            key = norm(display_name(name))
            short_key = norm(short) if short else None
            if (
                not HAS_LETTERS.search(key)
                or key in seen
                or (short_key and short_key in seen)
                or len(existing) + len(fresh) >= MAX_SUBJECTS
            ):
                skipped.append(entry)
                continue
            seen.add(key)
            if short_key:
                seen.add(short_key)
            fresh.append((name, short))
        if not fresh:
            return [], skipped
        ts = clock.now()
        start = max((s.position for s in existing), default=-1) + 1
        carried = await self.carried_marks(user)  # предмет был и в прошлом семестре — он продолжается
        ids = []
        async with self.tx() as db:
            for offset, (name, short) in enumerate(fresh):
                prev = carried.get(norm(display_name(name))) or (carried.get(norm(short)) if short else None)
                cur = await db.execute(
                    "INSERT INTO subjects (user_id, semester_id, name, short, okr_count, position, created_at,"
                    " prev_marks) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (user.id, user.semester_id, name, short, okr_count, start + offset, ts, prev),
                )
                ids.append(cur.lastrowid)
        added = [s for s in await self.list_subjects(user.id, user.semester_id) if s.id in set(ids)]
        return added, skipped

    async def update_subject(self, user: User, sid: int, **fields: Any) -> Subject | None:
        await self._update("subjects", _SUBJECT_FIELDS, "id = ? AND user_id = ?", (sid, user.id), **fields)
        return await self.get_subject(user, sid)

    async def rename_subject(self, user: User, sid: int, name: str) -> None:
        await self.update_subject(user, sid, name=name)

    async def delete_subject(self, user: User, sid: int) -> None:
        async with self.tx() as db:
            await db.execute("DELETE FROM subjects WHERE id = ? AND user_id = ?", (sid, user.id))

    async def delete_semester_subjects(self, user: User) -> None:
        async with self.tx() as db:
            await db.execute("DELETE FROM subjects WHERE user_id = ? AND semester_id = ?", (user.id, user.semester_id))

    async def set_okr_count(self, user: User, sid: int, count: int) -> int:
        """Меняет число ОКР. Оценки за «лишние» ОКР становятся обычными. Возвращает их число."""
        async with self.tx() as db:
            cur = await db.execute(
                "UPDATE grades SET okr_no = NULL WHERE subject_id = ? AND okr_no > ?"
                " AND subject_id IN (SELECT id FROM subjects WHERE user_id = ?)",
                (sid, count, user.id),
            )
            moved = cur.rowcount
            await db.execute("UPDATE subjects SET okr_count = ? WHERE id = ? AND user_id = ?", (count, sid, user.id))
        return moved

    async def move_subject(self, user: User, sid: int, delta: int) -> bool:
        subjects = await self.list_subjects(user.id, user.semester_id)
        index = next((i for i, s in enumerate(subjects) if s.id == sid), None)
        if index is None:
            return False
        target = index + delta
        if not 0 <= target < len(subjects):
            return False
        subjects[index], subjects[target] = subjects[target], subjects[index]
        async with self.tx() as db:
            for pos, subject in enumerate(subjects):
                await db.execute("UPDATE subjects SET position = ? WHERE id = ?", (pos, subject.id))
        return True

    async def set_session_result(self, user: User, sid: int, **fields: Any) -> Subject | None:
        """Экзамен / зачёт / курсовой: отметка — это тоже «внёс данные» для напоминаний."""
        subject = await self.update_subject(user, sid, **fields)
        async with self.tx() as db:
            await self._touch(db, user.id, clock.now())
        return subject

    # ------------------------------------------------------------ grades

    async def grades_for(self, subject_ids: Sequence[int]) -> dict[int, list[Grade]]:
        result: dict[int, list[Grade]] = defaultdict(list)
        if not subject_ids:
            return result
        rows = await self._all(
            f"SELECT * FROM grades WHERE subject_id IN ({self._marks(subject_ids)}) ORDER BY created_at, id",
            tuple(subject_ids),
        )
        for row in rows:
            result[row["subject_id"]].append(Grade.from_row(row))
        return result

    async def add_grades(self, user: User, sid: int, values: Sequence[int]) -> list[int]:
        return await self.add_grades_multi(user, [(sid, values)])

    async def add_grades_multi(self, user: User, batches: Sequence[tuple[int, Sequence[int]]]) -> list[int]:
        """Оценки сразу в несколько предметов одной транзакцией (id идут подряд — удобно отменять)."""
        ts = clock.now()
        ids: list[int] = []
        async with self.tx() as db:
            for sid, values in batches:
                for value in values:
                    cur = await db.execute(
                        "INSERT INTO grades (subject_id, value, created_at) VALUES (?, ?, ?)", (sid, value, ts)
                    )
                    ids.append(cur.lastrowid)  # type: ignore[arg-type]
            if ids:
                await self._touch(db, user.id, ts)
        return ids

    async def set_okr(self, user: User, sid: int, slot: int, value: int | None) -> int | None:
        """Ставит (или убирает при value=None) оценку за ОКР №slot. Возвращает прежнюю."""
        ts = clock.now()
        async with self.tx() as db:
            async with db.execute("SELECT value FROM grades WHERE subject_id = ? AND okr_no = ?", (sid, slot)) as cur:
                row = await cur.fetchone()
            previous = row["value"] if row else None
            await db.execute("DELETE FROM grades WHERE subject_id = ? AND okr_no = ?", (sid, slot))
            if value is not None:
                await db.execute(
                    "INSERT INTO grades (subject_id, value, okr_no, created_at) VALUES (?, ?, ?, ?)",
                    (sid, value, slot, ts),
                )
            await self._touch(db, user.id, ts)
        return previous

    async def delete_grade(self, user: User, gid: int) -> Grade | None:
        row = await self._one(
            "SELECT g.* FROM grades g JOIN subjects s ON s.id = g.subject_id"
            " WHERE g.id = ? AND s.user_id = ? AND s.semester_id = ?",
            (gid, user.id, user.semester_id),
        )
        if row is None:
            return None
        async with self.tx() as db:
            await db.execute("DELETE FROM grades WHERE id = ?", (gid,))
        return Grade.from_row(row)

    async def delete_grades(self, user: User, sid: int | None, ids: Sequence[int]) -> int:
        """Удаляет обычные оценки по id (для отмены). sid=None — в любом предмете пользователя."""
        if not ids:
            return 0
        subject_filter = "" if sid is None else " AND subject_id = ?"
        params = (*ids, *([] if sid is None else [sid]), user.id)
        async with self.tx() as db:
            cur = await db.execute(
                f"DELETE FROM grades WHERE id IN ({self._marks(ids)}){subject_filter}"
                " AND okr_no IS NULL AND work_id IS NULL"
                " AND subject_id IN (SELECT id FROM subjects WHERE user_id = ?)",
                params,
            )
        return cur.rowcount

    async def restore_grade(
        self, user: User, sid: int, value: int, okr_no: int | None, created_at: int, work_id: int | None = None
    ) -> None:
        async with self.tx() as db:
            if okr_no:
                await db.execute("DELETE FROM grades WHERE subject_id = ? AND okr_no = ?", (sid, okr_no))
            if work_id:
                async with db.execute("SELECT 1 FROM works WHERE id = ? AND subject_id = ?", (work_id, sid)) as cur:
                    if await cur.fetchone() is None:
                        work_id = None
                    else:
                        await db.execute("DELETE FROM grades WHERE work_id = ?", (work_id,))
            await db.execute(
                "INSERT INTO grades (subject_id, value, okr_no, work_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (sid, value, okr_no, work_id, created_at),
            )
            await self._touch(db, user.id, clock.now())

    # ------------------------------------------------------------ works

    async def works_for(self, subject_ids: Sequence[int]) -> dict[int, list[Work]]:
        result: dict[int, list[Work]] = defaultdict(list)
        if not subject_ids:
            return result
        rows = await self._all(
            f"SELECT * FROM works WHERE subject_id IN ({self._marks(subject_ids)}) ORDER BY kind, num, id",
            tuple(subject_ids),
        )
        for row in rows:
            result[row["subject_id"]].append(Work.from_row(row))
        return result

    async def add_works(self, user: User, sid: int, kind: str, titles: Sequence[str | None]) -> list[Work]:
        if kind not in WORK_KINDS:
            raise ValueError(kind)
        row = await self._one("SELECT COUNT(*) AS n FROM works WHERE subject_id = ?", (sid,))
        room = MAX_WORKS_PER_SUBJECT - (row["n"] if row else 0)
        titles = list(titles)[: max(room, 0)]
        if not titles:
            return []
        ts = clock.now()
        ids: list[int] = []
        async with self.tx() as db:
            async with db.execute(
                "SELECT COALESCE(MAX(num), 0) AS n FROM works WHERE subject_id = ? AND kind = ?", (sid, kind)
            ) as cur:
                last = (await cur.fetchone())["n"]  # type: ignore[index]
            for offset, title in enumerate(titles, start=1):
                cur = await db.execute(
                    "INSERT INTO works (subject_id, kind, num, title, created_at) VALUES (?, ?, ?, ?, ?)",
                    (sid, kind, last + offset, title, ts),
                )
                ids.append(cur.lastrowid)  # type: ignore[arg-type]
            await self._touch(db, user.id, ts)
        works = await self.works_for([sid])
        return [w for w in works.get(sid, []) if w.id in set(ids)]

    async def get_work(self, user: User, wid: int) -> Work | None:
        row = await self._one(
            "SELECT w.* FROM works w JOIN subjects s ON s.id = w.subject_id"
            " WHERE w.id = ? AND s.user_id = ? AND s.semester_id = ?",
            (wid, user.id, user.semester_id),
        )
        return Work.from_row(row) if row else None

    async def set_work_status(self, user: User, wid: int, status: str) -> None:
        """status: passed (зачтено) | failed (не зачтено) | pending (ещё не сдавал)."""
        ts = clock.now()
        defended_at = ts if status == "passed" else None
        failed = 1 if status == "failed" else 0
        async with self.tx() as db:
            await db.execute(
                "UPDATE works SET defended_at = ?, failed = ?,"
                " done_at = CASE WHEN ? THEN COALESCE(done_at, ?) ELSE done_at END WHERE id = ?"
                " AND subject_id IN (SELECT id FROM subjects WHERE user_id = ?)",
                (defended_at, failed, status != "pending", ts, wid, user.id),
            )
            await self._touch(db, user.id, ts)

    async def set_work_done(self, user: User, wid: int, done: bool) -> None:
        """Трекер: «сделал» / «ещё не сделал». Снять «сделал» с зачтённой работы — значит снять и зачёт."""
        ts = clock.now()
        async with self.tx() as db:
            if done:
                await db.execute(
                    "UPDATE works SET done_at = COALESCE(done_at, ?) WHERE id = ?"
                    " AND subject_id IN (SELECT id FROM subjects WHERE user_id = ?)",
                    (ts, wid, user.id),
                )
            else:
                await db.execute(
                    "UPDATE works SET done_at = NULL, defended_at = NULL, failed = 0 WHERE id = ?"
                    " AND subject_id IN (SELECT id FROM subjects WHERE user_id = ?)",
                    (wid, user.id),
                )
            await self._touch(db, user.id, ts)

    async def set_defended(self, user: User, wid: int, defended: bool) -> None:
        await self.set_work_status(user, wid, "passed" if defended else "pending")

    async def set_work_grade(self, user: User, wid: int, value: int | None) -> int | None:
        """Оценка за работу (идёт в средний). value=None — убрать. Возвращает прежнюю."""
        work = await self.get_work(user, wid)
        if work is None:
            return None
        ts = clock.now()
        async with self.tx() as db:
            async with db.execute("SELECT value FROM grades WHERE work_id = ?", (wid,)) as cur:
                row = await cur.fetchone()
            previous = row["value"] if row else None
            await db.execute("DELETE FROM grades WHERE work_id = ?", (wid,))
            if value is not None:
                await db.execute(
                    "INSERT INTO grades (subject_id, value, work_id, created_at) VALUES (?, ?, ?, ?)",
                    (work.subject_id, value, wid, ts),
                )
            await self._touch(db, user.id, ts)
        return previous

    async def rename_work(self, user: User, wid: int, title: str | None) -> None:
        async with self.tx() as db:
            await db.execute(
                "UPDATE works SET title = ? WHERE id = ? AND subject_id IN (SELECT id FROM subjects WHERE user_id = ?)",
                (title, wid, user.id),
            )

    async def delete_works(self, user: User, sid: int, ids: Sequence[int]) -> int:
        if not ids:
            return 0
        async with self.tx() as db:
            cur = await db.execute(
                f"DELETE FROM works WHERE id IN ({self._marks(ids)}) AND subject_id = ?"
                " AND subject_id IN (SELECT id FROM subjects WHERE user_id = ?)",
                (*ids, sid, user.id),
            )
        return cur.rowcount

    # ------------------------------------------------------------ сводки

    async def views(self, user: User, sem_id: int | None = None) -> list[SubjectView]:
        subjects = await self.list_subjects(user.id, sem_id or user.semester_id)
        ids = [s.id for s in subjects]
        grades = await self.grades_for(ids)
        works = await self.works_for(ids)
        return [
            SubjectView(
                s,
                grades.get(s.id, []),
                works.get(s.id, []),
                user.pass_mark,
                user.scale,
                user.calc_mode,
                user.final_mode,
            )
            for s in subjects
        ]

    async def view(self, user: User, sid: int) -> SubjectView | None:
        subject = await self.get_subject(user, sid)
        if subject is None:
            return None
        grades = await self.grades_for([sid])
        works = await self.works_for([sid])
        return SubjectView(
            subject,
            grades.get(sid, []),
            works.get(sid, []),
            user.pass_mark,
            user.scale,
            user.calc_mode,
            user.final_mode,
        )

    async def max_grade(self, user: User) -> int:
        row = await self._one(
            "SELECT MAX(m) AS m FROM ("
            " SELECT MAX(g.value) AS m FROM grades g JOIN subjects s ON s.id = g.subject_id WHERE s.user_id = ?"
            " UNION ALL SELECT MAX(exam_grade) FROM subjects WHERE user_id = ?"
            " UNION ALL SELECT MAX(project_grade) FROM subjects WHERE user_id = ?)",
            (user.id, user.id, user.id),
        )
        return (row["m"] if row else 0) or 0

    # ------------------------------------------------------------ доступ и админка

    async def meta(self, key: str) -> str | None:
        row = await self._one("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else None

    async def set_meta(self, key: str, value: str | None) -> None:
        async with self.tx() as db:
            await db.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    async def access_list(self) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM access ORDER BY added_at DESC")

    async def has_access(self, uid: int, username: str | None) -> bool:
        if username:
            row = await self._one(
                "SELECT id, user_id FROM access WHERE user_id = ? OR username = ?", (uid, username.lower())
            )
        else:
            row = await self._one("SELECT id, user_id FROM access WHERE user_id = ?", (uid,))
        if row is None:
            return False
        if row["user_id"] is None:  # добавили по юзернейму — запоминаем id
            async with self.tx() as db:
                await db.execute("UPDATE access SET user_id = ? WHERE id = ?", (uid, row["id"]))
        return True

    async def grant(self, user_id: int | None = None, username: str | None = None) -> bool:
        """Открыть доступ. Возвращает False, если он уже был."""
        username = username.lower().lstrip("@") if username else None
        if user_id is None and username:
            known = await self.find_user_by_username(username)
            user_id = known.id if known else None
        existing = await self._one(
            "SELECT id FROM access WHERE (user_id IS NOT NULL AND user_id = ?) OR (username IS NOT NULL AND username = ?)",
            (user_id, username),
        )
        if existing:
            return False
        async with self.tx() as db:
            await db.execute(
                "INSERT INTO access (user_id, username, added_at) VALUES (?, ?, ?)", (user_id, username, clock.now())
            )
            if user_id is not None:
                await db.execute("DELETE FROM access_requests WHERE user_id = ?", (user_id,))
        return True

    async def revoke(self, user_id: int | None = None, username: str | None = None) -> int:
        async with self.tx() as db:
            cur = await db.execute(
                "DELETE FROM access WHERE (user_id IS NOT NULL AND user_id = ?) OR (username IS NOT NULL AND username = ?)",
                (user_id, username.lower() if username else None),
            )
        return cur.rowcount

    async def add_request(self, user_id: int, username: str | None, name: str) -> bool:
        """Заявка на доступ. False — такая уже есть."""
        if await self._one("SELECT 1 FROM access_requests WHERE user_id = ?", (user_id,)):
            return False
        async with self.tx() as db:
            await db.execute(
                "INSERT INTO access_requests (user_id, username, name, requested_at) VALUES (?, ?, ?, ?)",
                (user_id, username.lower() if username else None, name, clock.now()),
            )
        return True

    async def requests(self) -> list[aiosqlite.Row]:
        return await self._all("SELECT * FROM access_requests ORDER BY requested_at")

    async def drop_request(self, user_id: int) -> None:
        async with self.tx() as db:
            await db.execute("DELETE FROM access_requests WHERE user_id = ?", (user_id,))
