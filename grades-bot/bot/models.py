"""Модели данных (простые dataclass-ы поверх строк SQLite)."""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any

LAB = "lab"
PRAC = "prac"
WORK_KINDS = (LAB, PRAC)

WORK_SHORT = {LAB: "ЛР", PRAC: "ПР"}
WORK_FULL = {LAB: "Лабораторная", PRAC: "Практическая"}
WORK_ICON = {LAB: "🔬", PRAC: "🛠"}

# Формы аттестации предмета в конце семестра.
NONE, EXAM, DIFF, CREDIT = "none", "exam", "diff", "credit"
CONTROLS = (NONE, EXAM, DIFF, CREDIT)
CONTROL_LABEL = {NONE: "без экзамена", EXAM: "экзамен", DIFF: "диф. зачёт", CREDIT: "зачёт"}
CONTROL_ICON = {NONE: "▫️", EXAM: "🎓", DIFF: "📝", CREDIT: "✔️"}

# Как считать итог предмета с экзаменом / диф. зачётом.
FINAL_AVG = "avg"  # (семестровая + экзамен) / 2 — так считают во многих колледжах
FINAL_EXAM = "exam"  # отметка за экзамен окончательная (п. 20 Правил № 282)
# Как считать отметку за семестр.
CALC_SSO = "sso"  # п. 22 Правил: ОКР, курсовой и среднее текущих — отдельными слагаемыми
CALC_MEAN = "mean"  # простое среднее всех отметок

# Практика (Положение о практике учащихся ССО, пост. Совмина № 572): учебная и производственная —
# технологическая и преддипломная. В дни практики учебных занятий по расписанию нет.
PRACTICE_KINDS = ("study", "tech", "pre", "other")
PRACTICE_LABEL = {
    "study": "Учебная практика",
    "tech": "Технологическая практика",
    "pre": "Преддипломная практика",
    "other": "Практика",
}
PRACTICE_ICON = "🏭"
PRACTICE_MARK, PRACTICE_CREDIT = "mark", "credit"


class Row:
    """Сборка dataclass из строки SQLite: поля берутся по имени, флаги — в bool."""

    BOOL: frozenset[str] = frozenset()

    @classmethod
    def from_row(cls, row: Any) -> Any:
        keys = set(row.keys())
        values = {}
        for f in fields(cls):  # type: ignore[arg-type]
            value = row[f.name] if f.name in keys else None
            if f.name in cls.BOOL:
                value = None if value is None and f.name in getattr(cls, "NULLABLE_BOOL", ()) else bool(value)
            values[f.name] = value
        return cls(**values)


@dataclass(slots=True)
class User(Row):
    id: int
    name: str
    username: str | None
    created_at: int
    onboarded: bool
    scale: int
    pass_mark: int
    semester_id: int | None
    remind_every: int
    remind_time: str
    skip_sunday: bool
    works_reminders: bool
    tz: str
    clean_chat: bool
    panel_msg_id: int | None
    last_data_at: int | None
    last_reminded_at: int | None
    snooze_until: int | None
    blocked: bool
    final_mode: str
    calc_mode: str
    bells: str | None = None  # своё время пар: «08:30-10:00,10:10-11:40»; None — стандартное
    subgroup: int = 0  # моя подгруппа на ЛР и ПР; 0 — группу не делят
    src_url: str | None = None  # расписание с сайта колледжа
    src_group: str | None = None
    src_hash: str | None = None
    src_seen: str | None = None
    chg_url: str | None = None  # замены с сайта
    chg_auto: bool = True
    chg_seen: str | None = None
    digest_on: bool = True  # утренняя сводка: пары на сегодня, замены, аудитории, что сдать
    digest_time: str = "07:30"
    digest_seen: str | None = None
    stip_base: float | None = None  # базовая стипендия, руб; None — не указана
    stip_rules: str | None = None  # пороги «средний:коэффициент»; None — по умолчанию
    look: str | None = None  # оформление приложения, JSON (см. look.py)
    web_key: str | None = None  # sha256 ключа личной ссылки на приложение вне Telegram
    half_titles: str | None = None  # факультативы «полпары»: JSON {название: true/false}

    BOOL = frozenset({"onboarded", "skip_sunday", "works_reminders", "clean_chat", "blocked", "chg_auto", "digest_on"})

    @property
    def grade_min(self) -> int:
        return 1

    @property
    def grade_max(self) -> int:
        return self.scale


@dataclass(slots=True)
class Semester(Row):
    id: int
    user_id: int
    title: str
    created_at: int
    archived_at: int | None
    course: int | None
    term: int | None
    session_start: str | None
    session_end: str | None
    holidays_start: str | None
    holidays_end: str | None
    archive_asked_at: int | None
    archive_ask: bool
    study_start: str | None = None  # начало занятий; None — угадываем по семестру
    week_flip: bool = False  # первая неделя — знаменатель
    plan: bool = False  # семестр начат с расписанием: при добавлении предметов спрашиваем часы и пары

    BOOL = frozenset({"archive_ask", "week_flip", "plan"})

    @property
    def label(self) -> str:
        if self.course and self.term:
            return f"{self.course} курс · {self.term} семестр"
        return self.title


@dataclass(slots=True)
class Subject(Row):
    id: int
    user_id: int
    semester_id: int
    name: str
    short: str | None
    okr_count: int
    position: int
    created_at: int
    control: str
    exam_grade: int | None
    credit: bool | None
    project: bool
    project_grade: int | None
    general: bool
    prev_marks: str | None = None  # отметки за прошлые семестры: «7» или «7 8»
    hours: int | None = None  # часов по учебному плану за семестр
    practice: str | None = None  # вид практики (PRACTICE_KINDS); None — обычный предмет
    practice_start: str | None = None
    practice_end: str | None = None
    practice_grade: int | None = None  # отметка за практику от руководителя практики
    practice_mode: str = PRACTICE_MARK  # mark — отметкой, credit — «зачтено / не зачтено»
    lab_hours: int | None = None  # из часов предмета — на лабораторные и практические занятия
    hours_adj: int = 0  # поправка прошедших часов (±), если расписание считает не так
    lab_adj: int = 0  # то же для часов ЛР и ПР

    BOOL = frozenset({"credit", "project", "general"})
    NULLABLE_BOOL = frozenset({"credit"})


@dataclass(slots=True)
class Grade(Row):
    id: int
    subject_id: int
    value: int
    okr_no: int | None
    work_id: int | None
    created_at: int

    @property
    def is_okr(self) -> bool:
        return self.okr_no is not None

    @property
    def is_work(self) -> bool:
        return self.work_id is not None


@dataclass(slots=True)
class Work(Row):
    id: int
    subject_id: int
    kind: str
    num: int
    title: str | None
    defended_at: int | None
    failed: bool
    created_at: int
    done_at: int | None = None  # сделал (выполнил), но сдавать может быть ещё рано

    BOOL = frozenset({"failed"})

    @property
    def passed(self) -> bool:
        """Зачтено."""
        return self.defended_at is not None

    @property
    def done(self) -> bool:
        """Сделана: отмечена «сделал» или уже зачтена."""
        return self.done_at is not None or self.passed

    @property
    def status_icon(self) -> str:
        return "✅" if self.passed else "❌" if self.failed else "📝" if self.done else "⏳"

    @property
    def icon(self) -> str:
        return WORK_ICON.get(self.kind, "📄")

    @property
    def short(self) -> str:
        """Короткое имя для кнопок и списков: «ЛР 3» или своё название."""
        if self.title:
            return self.title if len(self.title) <= 18 else self.title[:17] + "…"
        return f"{WORK_SHORT.get(self.kind, 'Р')} {self.num}"

    @property
    def full(self) -> str:
        """Полное имя для заголовков: «Лабораторная №3» или своё название."""
        if self.title:
            return self.title
        return f"{WORK_FULL.get(self.kind, 'Работа')} №{self.num}"


@dataclass(slots=True)
class Lesson(Row):
    """Пара в расписании: день недели (0 — пн), номер пары и неделя (0 — каждая, 1 — числ., 2 — знам.)."""

    id: int
    subject_id: int | None  # None — факультатив (не предмет, без оценок)
    weekday: int
    pair: int
    parity: int
    kind: str = ""  # "" — обычная пара, lab — лабораторная, prac — практическая
    subgroup: int = 0  # 0 — вся группа, 1/2 — подгруппа
    title: str = ""  # название факультатива
    room: str = ""  # аудитория (из файла расписания колледжа)


@dataclass(slots=True)
class Change(Row):
    """Замена на конкретный день: pair 0 — метка «день изменён», subject_id None — пары нет."""

    id: int
    day: str
    pair: int
    subject_id: int | None
    title: str = ""  # предмет не из списка («Физ-ра» по замене) — показываем название
    kind: str = ""  # lab / prac — замена на ЛР или ПР
    subgroup: int = 0
    source: str = ""  # site — поставил бот по замене с сайта
    room: str = ""  # аудитория из файла замен
