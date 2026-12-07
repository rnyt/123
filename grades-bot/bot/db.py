"""Подключение к SQLite и миграции схемы (через PRAGMA user_version)."""

from __future__ import annotations

import logging
from pathlib import Path

import aiosqlite

log = logging.getLogger(__name__)

# Каждая миграция — отдельный SQL-скрипт. Новые добавляются только в конец списка.
MIGRATIONS: list[str] = [
    # v1 — исходная схема
    """
    CREATE TABLE users (
        id                INTEGER PRIMARY KEY,           -- Telegram user id
        name              TEXT    NOT NULL DEFAULT '',
        created_at        INTEGER NOT NULL,
        onboarded         INTEGER NOT NULL DEFAULT 0,
        scale             INTEGER NOT NULL DEFAULT 10,   -- 5 или 10
        pass_mark         INTEGER NOT NULL DEFAULT 4,    -- с какой оценки ОКР сдана
        semester_id       INTEGER,                       -- текущий семестр
        remind_every      INTEGER NOT NULL DEFAULT 2,    -- дней; 0 = не напоминать
        remind_time       TEXT    NOT NULL DEFAULT '20:00',
        skip_sunday       INTEGER NOT NULL DEFAULT 1,
        tz                TEXT    NOT NULL DEFAULT 'Europe/Minsk',
        clean_chat        INTEGER NOT NULL DEFAULT 1,
        panel_msg_id      INTEGER,
        last_data_at      INTEGER,
        last_reminded_at  INTEGER,
        snooze_until      INTEGER,
        blocked           INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE semesters (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        title        TEXT    NOT NULL,
        created_at   INTEGER NOT NULL,
        archived_at  INTEGER
    );
    CREATE INDEX ix_semesters_user ON semesters(user_id);

    CREATE TABLE subjects (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        semester_id  INTEGER NOT NULL REFERENCES semesters(id) ON DELETE CASCADE,
        name         TEXT    NOT NULL,
        okr_count    INTEGER NOT NULL DEFAULT 1,         -- сколько ОКР в предмете (0 = нет)
        position     INTEGER NOT NULL DEFAULT 0,
        created_at   INTEGER NOT NULL
    );
    CREATE INDEX ix_subjects_semester ON subjects(semester_id, position);

    CREATE TABLE works (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        subject_id   INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
        kind         TEXT    NOT NULL CHECK (kind IN ('lab', 'prac')),
        num          INTEGER NOT NULL,
        title        TEXT,
        defended_at  INTEGER,                            -- NULL = не защищена
        created_at   INTEGER NOT NULL
    );
    CREATE INDEX ix_works_subject ON works(subject_id);

    CREATE TABLE grades (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        subject_id   INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
        value        INTEGER NOT NULL,
        okr_no       INTEGER,                            -- NULL = обычная оценка, 1..N = ОКР №
        created_at   INTEGER NOT NULL
    );
    CREATE INDEX ix_grades_subject ON grades(subject_id);

    CREATE TABLE fsm (
        key    TEXT PRIMARY KEY,
        state  TEXT,
        data   TEXT NOT NULL DEFAULT '{}'
    );
    """,
    # v2 — колледж (ССО): курс/семестр и даты сессии, экзамены и зачёты, курсовые,
    # «не зачтено» у работ, оценка за работу, доступ по приглашению и админ-панель.
    """
    ALTER TABLE users ADD COLUMN username TEXT;
    ALTER TABLE users ADD COLUMN works_reminders INTEGER NOT NULL DEFAULT 1;
    ALTER TABLE users ADD COLUMN final_mode TEXT NOT NULL DEFAULT 'avg';
    ALTER TABLE users ADD COLUMN calc_mode TEXT NOT NULL DEFAULT 'sso';
    CREATE INDEX ix_users_username ON users(username);

    ALTER TABLE semesters ADD COLUMN course INTEGER;
    ALTER TABLE semesters ADD COLUMN term INTEGER;
    ALTER TABLE semesters ADD COLUMN session_start TEXT;
    ALTER TABLE semesters ADD COLUMN session_end TEXT;
    ALTER TABLE semesters ADD COLUMN holidays_start TEXT;
    ALTER TABLE semesters ADD COLUMN holidays_end TEXT;
    ALTER TABLE semesters ADD COLUMN archive_asked_at INTEGER;
    ALTER TABLE semesters ADD COLUMN archive_ask INTEGER NOT NULL DEFAULT 1;

    ALTER TABLE subjects ADD COLUMN short TEXT;
    ALTER TABLE subjects ADD COLUMN control TEXT NOT NULL DEFAULT 'none';
    ALTER TABLE subjects ADD COLUMN exam_grade INTEGER;
    ALTER TABLE subjects ADD COLUMN credit INTEGER;
    ALTER TABLE subjects ADD COLUMN project INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE subjects ADD COLUMN project_grade INTEGER;
    ALTER TABLE subjects ADD COLUMN general INTEGER NOT NULL DEFAULT 0;

    ALTER TABLE works ADD COLUMN failed INTEGER NOT NULL DEFAULT 0;

    ALTER TABLE grades ADD COLUMN work_id INTEGER REFERENCES works(id) ON DELETE CASCADE;
    CREATE INDEX ix_grades_work ON grades(work_id);

    CREATE TABLE access (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id    INTEGER UNIQUE,
        username   TEXT UNIQUE,                         -- без @, в нижнем регистре
        added_at   INTEGER NOT NULL
    );

    CREATE TABLE access_requests (
        user_id       INTEGER PRIMARY KEY,
        username      TEXT,
        name          TEXT NOT NULL DEFAULT '',
        requested_at  INTEGER NOT NULL
    );

    CREATE TABLE meta (
        key    TEXT PRIMARY KEY,
        value  TEXT
    );

    -- Порог сдачи в ССО — 3 (п. 4 Правил № 282), а не 4.
    UPDATE users SET pass_mark = 3 WHERE scale = 10 AND pass_mark = 4;
    """,
    # v3: предмет, который идёт несколько семестров (п. 24 Правил), — отметки за прошлые семестры.
    """
    ALTER TABLE subjects ADD COLUMN prev_marks TEXT;  -- «7» или «7 8»; NULL — первый семестр
    """,
    # v4: расписание — часы предметов, пары по дням недели, замены, своё время пар.
    """
    ALTER TABLE users ADD COLUMN bells TEXT;                         -- «08:30-10:00,10:10-11:40»; NULL — стандартное
    ALTER TABLE semesters ADD COLUMN study_start TEXT;               -- начало занятий; NULL — угадываем
    ALTER TABLE semesters ADD COLUMN week_flip INTEGER NOT NULL DEFAULT 0;  -- 1 — первая неделя «знаменатель»
    -- 1 — семестр начат уже с расписанием: при добавлении предметов спрашиваем часы и пары.
    -- У семестров, начатых до обновления, 0: у них всё по-старому, расписание — по желанию.
    ALTER TABLE semesters ADD COLUMN plan INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE subjects ADD COLUMN hours INTEGER;                   -- часов по учебному плану; NULL — не знаем

    CREATE TABLE lessons (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        semester_id  INTEGER NOT NULL REFERENCES semesters(id) ON DELETE CASCADE,
        subject_id   INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
        weekday      INTEGER NOT NULL,                   -- 0 = понедельник
        pair         INTEGER NOT NULL,                   -- номер пары, с 1
        parity       INTEGER NOT NULL DEFAULT 0          -- 0 — каждую неделю, 1 — числитель, 2 — знаменатель
    );
    CREATE INDEX ix_lessons_semester ON lessons(semester_id, weekday, pair);

    -- Замены на конкретный день. Если у дня есть строки, его пары берутся только отсюда:
    -- строка pair = 0 — метка «день изменён», subject_id NULL — пары нет.
    CREATE TABLE lesson_changes (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        semester_id  INTEGER NOT NULL REFERENCES semesters(id) ON DELETE CASCADE,
        day          TEXT    NOT NULL,
        pair         INTEGER NOT NULL,
        subject_id   INTEGER REFERENCES subjects(id) ON DELETE CASCADE
    );
    CREATE INDEX ix_changes_semester ON lesson_changes(semester_id, day);
    """,
    # v5: практика (учебная, технологическая, преддипломная) — отдельный предмет со своими датами;
    # в дни практики пар по расписанию нет. Отметку ставит руководитель практики (пост. Совмина № 572).
    """
    ALTER TABLE subjects ADD COLUMN practice TEXT;                   -- study | tech | pre | other; NULL — не практика
    ALTER TABLE subjects ADD COLUMN practice_start TEXT;
    ALTER TABLE subjects ADD COLUMN practice_end TEXT;
    ALTER TABLE subjects ADD COLUMN practice_grade INTEGER;          -- отметка за практику
    ALTER TABLE subjects ADD COLUMN practice_mode TEXT NOT NULL DEFAULT 'mark';  -- mark — отметкой, credit — «зачтено»
    """,
    # v6: лабораторные и практические занятия — отдельной строкой учебного плана, часто по подгруппам
    # (пост. Минобразования № 272: группу можно делить на подгруппы от 8 человек). Одна ЛР — 2 часа.
    """
    ALTER TABLE subjects ADD COLUMN lab_hours INTEGER;                 -- из них часов на ЛР и ПР
    ALTER TABLE lessons ADD COLUMN kind TEXT NOT NULL DEFAULT '';      -- '' — обычная пара, lab — ЛР, prac — ПР
    ALTER TABLE lessons ADD COLUMN subgroup INTEGER NOT NULL DEFAULT 0;  -- 0 — вся группа, 1/2 — подгруппа
    ALTER TABLE users ADD COLUMN subgroup INTEGER NOT NULL DEFAULT 0;    -- моя подгруппа; 0 — не делимся
    """,
    # v7: факультативы — занятия только в расписании: без оценок и не предмет (subject_id NULL, title — название).
    """
    CREATE TABLE lessons_v7 (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        semester_id  INTEGER NOT NULL REFERENCES semesters(id) ON DELETE CASCADE,
        subject_id   INTEGER REFERENCES subjects(id) ON DELETE CASCADE,  -- NULL — факультатив
        weekday      INTEGER NOT NULL,
        pair         INTEGER NOT NULL,
        parity       INTEGER NOT NULL DEFAULT 0,
        kind         TEXT NOT NULL DEFAULT '',
        subgroup     INTEGER NOT NULL DEFAULT 0,
        title        TEXT NOT NULL DEFAULT ''                              -- название факультатива
    );
    INSERT INTO lessons_v7 (id, user_id, semester_id, subject_id, weekday, pair, parity, kind, subgroup)
        SELECT id, user_id, semester_id, subject_id, weekday, pair, parity, kind, subgroup FROM lessons;
    DROP TABLE lessons;
    ALTER TABLE lessons_v7 RENAME TO lessons;
    CREATE INDEX ix_lessons_semester ON lessons(semester_id, weekday, pair);
    """,
    # v8: расписание и замены с сайта колледжа. Замена может быть предметом не из списка (title),
    # ЛР/ПР у подгруппы (kind, subgroup); source = 'site' — поставлена ботом по файлу замен.
    """
    ALTER TABLE lesson_changes ADD COLUMN title TEXT NOT NULL DEFAULT '';
    ALTER TABLE lesson_changes ADD COLUMN kind TEXT NOT NULL DEFAULT '';
    ALTER TABLE lesson_changes ADD COLUMN subgroup INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE lesson_changes ADD COLUMN source TEXT NOT NULL DEFAULT '';
    ALTER TABLE users ADD COLUMN src_url TEXT;        -- откуда взято расписание на семестр
    ALTER TABLE users ADD COLUMN src_group TEXT;      -- моя группа в нём («А-206б»)
    ALTER TABLE users ADD COLUMN src_hash TEXT;       -- какой версии файла расписание поставлено
    ALTER TABLE users ADD COLUMN src_seen TEXT;       -- о какой новой версии уже сказали
    ALTER TABLE users ADD COLUMN chg_url TEXT;        -- файл замен
    ALTER TABLE users ADD COLUMN chg_auto INTEGER NOT NULL DEFAULT 1;  -- ставить замены самому
    ALTER TABLE users ADD COLUMN chg_seen TEXT;       -- «дата:версия» последних поставленных замен
    """,
    # v9: ручная поправка прошедших часов — когда пары были до того, как их внесли в расписание,
    # или расписание неточное. В часах, может быть отрицательной.
    """
    ALTER TABLE subjects ADD COLUMN hours_adj INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE subjects ADD COLUMN lab_adj INTEGER NOT NULL DEFAULT 0;
    """,
    # v10: утренняя сводка, калькулятор стипендии и аудитории в заменах с сайта.
    """
    ALTER TABLE users ADD COLUMN digest_on INTEGER NOT NULL DEFAULT 1;     -- присылать утром пары на день
    ALTER TABLE users ADD COLUMN digest_time TEXT NOT NULL DEFAULT '07:30';
    ALTER TABLE users ADD COLUMN digest_seen TEXT;                          -- за какой день уже прислали
    ALTER TABLE users ADD COLUMN stip_base REAL;                            -- базовая стипендия, руб
    ALTER TABLE users ADD COLUMN stip_rules TEXT;                           -- «5:1,6:1.2,8:1.4,9:1.6»; NULL — как есть
    ALTER TABLE lesson_changes ADD COLUMN room TEXT NOT NULL DEFAULT '';
    """,
    # v11: приложение на экране «Домой» без Telegram — вход по личной ссылке (храним только хэш ключа).
    """
    ALTER TABLE users ADD COLUMN web_key TEXT;
    CREATE UNIQUE INDEX ix_users_web_key ON users(web_key) WHERE web_key IS NOT NULL;
    """,
    # v12: оформление приложения (JSON: тема, цвет, фон…) — одинаковое в Telegram и на экране «Домой».
    """
    ALTER TABLE users ADD COLUMN look TEXT;
    """,
    # v13: трекер работ — «сделал» отдельно от «зачтено» (сделал, но ещё не сдал).
    """
    ALTER TABLE works ADD COLUMN done_at INTEGER;
    """,
    # v14: «Физика лр1 / Химия лр2» раньше считалось числителем/знаменателем — это подгруппы, каждую неделю.
    """
    CREATE TEMP TABLE fix_sub AS
        SELECT l.id FROM lessons l WHERE l.parity IN (1, 2) AND l.subgroup > 0 AND EXISTS (
            SELECT 1 FROM lessons o WHERE o.user_id = l.user_id AND o.semester_id = l.semester_id
            AND o.weekday = l.weekday AND o.pair = l.pair AND o.parity IN (1, 2) AND o.parity != l.parity
            AND o.subgroup > 0 AND o.subgroup != l.subgroup
            AND COALESCE(o.subject_id, -1) != COALESCE(l.subject_id, -1));
    UPDATE lessons SET parity = 0 WHERE id IN (SELECT id FROM fix_sub);
    DROP TABLE fix_sub;
    """,
    # v15: аудитория у пары по расписанию (из файла расписания колледжа).
    """
    ALTER TABLE lessons ADD COLUMN room TEXT NOT NULL DEFAULT '';
    """,
    # v16: факультативы «полпары» (классный / информационный час идут один урок, а не всю пару).
    """
    ALTER TABLE users ADD COLUMN half_titles TEXT;  -- JSON {название: true/false}; нет — по умолчанию
    """,
]


async def connect(path: str) -> aiosqlite.Connection:
    """Открывает базу, включает WAL и внешние ключи, применяет миграции."""
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = await aiosqlite.connect(path)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA foreign_keys = ON")
    await db.execute("PRAGMA busy_timeout = 5000")
    if path != ":memory:":
        await db.execute("PRAGMA journal_mode = WAL")
        await db.execute("PRAGMA synchronous = NORMAL")
    await migrate(db)
    return db


async def migrate(db: aiosqlite.Connection) -> None:
    async with db.execute("PRAGMA user_version") as cur:
        row = await cur.fetchone()
    version = int(row[0]) if row else 0
    for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
        log.info("Применяю миграцию базы данных v%s", number)
        await db.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")
