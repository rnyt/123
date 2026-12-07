"""Экраны расписания: день, неделя, правка, замены, время пар, часы предметов, начало занятий."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta

from .callbacks import Nav, Onb, Plan, Prc, Subj
from .dates import fmt_day
from .logic import display_name
from .models import PRACTICE_KINDS, PRACTICE_LABEL, Subject, User
from .plan_text import (
    _names,
    _short_names,
    day_title,
    label,
    now_local,
    practice_phase,
    typed,
    uses_parity,
    week_example,
    week_title,
)
from .repo import Repo
from .schedule import (
    DEFAULT_BELLS,
    EVEN,
    EVERY,
    KIND_ICON,
    KIND_LABEL,
    ODD,
    PAIR_HOURS,
    PARITY_LABEL,
    STUDY_DAYS,
    WEEKDAYS,
    WEEKDAYS_ACC,
    WEEKDAYS_FULL,
    Bell,
    Slot,
    Timetable,
    fmt_bell,
    slot_name,
    week_of,
)
from .screens import Row, Screen, btn, chunks, esc, mark, markup, with_notice

FORMAT_HELP = [
    "• пары по порядку через запятую: первая, вторая, …",
    "• <code>-</code> — пары нет (окно);",
    "• <code>Физика/ТОЭ</code> — числитель (верх) Физика, знаменатель (низ) ТОЭ; "
    "<code>-/ТОЭ</code> — только по знаменателю;",
    "• можно с номером: <code>3 Физика</code>;",
    "• <code>Физика лр</code> — лабораторная, <code>Физика пр</code> — практическая; "
    "<code>Физика лр2</code> — ЛР только у 2-й подгруппы (если вас делят);",
    "• <code>ф Робототехника</code> — факультатив: он есть в расписании, но это не предмет и оценок нет;",
    "• названия можно сокращать, как при вводе оценок.",
]


def kind_tag(kind: str, subgroup: int = 0) -> str:
    """« 🔬 ЛР (2 подгр.)» — для лабораторных и практических."""
    if not kind:
        return f" ({subgroup} подгр.)" if subgroup else ""
    tag = f" {KIND_ICON[kind]} {KIND_LABEL[kind]}"
    return tag + (f" ({subgroup} подгр.)" if subgroup else "")


def _slot_line(table: Timetable, names: dict[int, str], s: Slot) -> str:
    pair, status = s.pair, s.status
    name = esc(slot_name(names, s.subject_id, s.title)) + kind_tag(s.kind, s.subgroup)
    if s.room and status != "cancelled":
        name += f" · ауд. {esc(s.room)}"
    when = fmt_bell(table.bells, pair)
    if status == "changed":
        return f"{pair}. {when} · 🔁 <b>{name}</b> <i>(замена)</i>"
    if status == "cancelled":
        return f"{pair}. {when} · <s>{name}</s> <i>(отменена)</i>"
    return f"{pair}. {when} · {name}"


def day_lines(table: Timetable, names: dict[int, str], day: date) -> list[str]:
    slots = table.day(day, with_cancelled=True)
    practice = table.practice_on(day)
    if practice is not None and day not in table.changes:
        return [f"🏭 <b>{esc(names.get(practice[2], 'Практика'))}</b> до {fmt_day(practice[1])} — пар нет"]
    if not slots:
        if not table.is_study_day(day) and table.session and day >= table.session[0]:
            return ["<i>Занятия закончились — сессия или каникулы.</i>"]
        if day < table.start:
            return [f"<i>Занятия начнутся {fmt_day(table.start)}.</i>"]
        return ["Пар нет 🎉"]
    return [_slot_line(table, names, s) for s in slots]


def week_offset(day: date, today: date) -> int:
    return (week_of(day)[0] - week_of(today)[0]).days // 7


# ---------------------------------------------------------------- экран «Расписание»


async def plan_screen(repo: Repo, user: User, offset: int = 0, notice: str | None = None) -> Screen:
    table = await repo.timetable(user)
    subjects = await repo.list_subjects(user.id, user.semester_id)
    today = now_local(user).date()
    day = today + timedelta(days=offset)
    lines = ["🗓 <b>Расписание</b>"]
    rows: list[Row] = []
    if table is not None and not table.lessons and table.practice_on(day) is not None:
        lines += ["", f"<b>{day_title(day, today)}</b>", *day_lines(table, _names(subjects), day)]
    if table is None or not table.lessons:
        lines += [
            "",
            "Расписания пока нет. Заполни его один раз — и я буду:",
            "• показывать пары на сегодня в главном меню;",
            "• примерно считать, сколько пар и часов по предмету прошло и когда была последняя;",
            "• подсказывать, когда предмет закончится (если указать часы).",
            "",
            "Нажми «✏️ Заполнить расписание» 👇",
        ]
        rows.append([btn("✏️ Заполнить расписание", Plan(a="edit"))])
    else:
        lines.append(week_title(table, day))
        lines += ["", f"<b>{day_title(day, today)}</b>"]
        lines += day_lines(table, _names(subjects), day)
        if day in table.changes:
            lines.append("<i>🔁 На этот день есть замены.</i>")
        rows.append(
            [
                btn("◀️", Plan(a="day", v=offset - 1)),
                btn("Сегодня" if offset else "· Сегодня ·", Plan(a="day", v=0)),
                btn("▶️", Plan(a="day", v=offset + 1)),
            ]
        )
        rows.append(
            [btn("📅 Вся неделя", Plan(a="week", v=week_offset(day, today))), btn("🔁 Замены", Plan(a="chg", v=offset))]
        )
        rows.append([btn("✏️ Изменить расписание", Plan(a="edit"))])
    rows.append([btn("➕ Предмет", Nav(to="add_subj")), btn("🔔 Время пар", Plan(a="bells"))])
    rows.append([btn("⏱ Часы предметов", Plan(a="hours")), btn("📅 Начало занятий", Plan(a="start"))])
    sub = f"{user.subgroup}-я" if user.subgroup else "не делимся"
    rows.append([btn("🏭 Практика", Prc(a="list")), btn(f"👥 Подгруппа: {sub}", Plan(a="subgr", v=offset))])
    rows.append([btn("⬅️ Меню", Nav(to="main"))])
    return Screen(with_notice(notice, lines), markup(rows))


def week_lines(table: Timetable, subjects: Sequence[Subject]) -> list[str]:
    names = _short_names(subjects)
    lines = []
    for wd in range(7):
        items = [x for x in table.lessons if x.weekday == wd]
        if not items and wd >= STUDY_DAYS:
            continue
        pairs: dict[int, dict[int, str]] = {}
        for x in items:
            suffix = (
                f" {KIND_LABEL[x.kind].lower()}{x.subgroup or ''}"
                if x.kind
                else f"({x.subgroup})"
                if x.subgroup
                else ""
            )
            label = f"ф {x.title}" if x.subject_id is None else names.get(x.subject_id, "?")
            by = pairs.setdefault(x.pair, {})
            # две пары в одной ячейке каждую неделю — у разных подгрупп
            by[x.parity] = (
                f"{by[x.parity]} / {esc(label) + suffix}"
                if x.parity == EVERY and x.parity in by
                else esc(label) + suffix
            )
        parts = []
        for pair in sorted(pairs):
            by = pairs[pair]
            if EVERY in by:
                parts.append(f"{pair}. {by[EVERY]}")
            else:
                parts.append(f"{pair}. {by.get(ODD, '-')} / {by.get(EVEN, '-')}")
        lines.append(f"<b>{WEEKDAYS[wd]}</b>: " + (" · ".join(parts) if parts else "—"))
    return lines


def _dated_week(table: Timetable, subjects: Sequence[Subject], monday: date, today: date) -> list[str]:
    """Пары по настоящим датам недели: числитель/знаменатель, замены и практика уже учтены."""
    names = _short_names(subjects)
    lines = []
    for shift in range(7):
        day = monday + timedelta(days=shift)
        slots = table.day(day)
        if shift >= STUDY_DAYS and not slots:
            continue
        head = f"{WEEKDAYS[day.weekday()]} {day:%d.%m}"
        head = f"<b>{head}</b>" + (" 👈" if day == today else "")
        practice = table.practice_on(day)
        if practice is not None and day not in table.changes:
            body = f"🏭 {esc(names.get(practice[2], 'практика'))}"
        elif slots:
            body = " · ".join(
                f"{x.pair}. {esc(slot_name(names, x.subject_id, x.title))}"
                + (f" {KIND_ICON[x.kind]}" if x.kind else "")
                + (" 🔁" if x.status == "changed" else "")
                for x in slots
            )
        elif table.session and day >= table.session[0]:
            body = "сессия / каникулы"
        else:
            body = "—"
        lines.append(f"{head}: {body}")
    return lines


async def week_screen(repo: Repo, user: User, offset: int = 0, notice: str | None = None) -> Screen:
    """Неделя по датам. offset — сколько недель от текущей."""
    table = await repo.timetable(user)
    subjects = await repo.list_subjects(user.id, user.semester_id)
    today = now_local(user).date()
    offset = max(-60, min(60, offset))
    monday = week_of(today)[0] + timedelta(weeks=offset)
    when = {0: " · эта неделя", 1: " · следующая", -1: " · прошлая"}.get(offset, "")
    lines = []
    rows: list[Row] = []
    if table is None or not table.lessons:
        lines += ["📅 <b>Расписание на неделю</b>", "", "Пока пусто."]
    else:
        lines += [f"📅 {week_title(table, monday)}{when}", ""]
        lines += _dated_week(table, subjects, monday, today)
        if uses_parity(table):
            following = monday + timedelta(weeks=1)
            lines += [
                "",
                f"➡️ Следующая неделя ({following:%d.%m}–{following + timedelta(days=6):%d.%m}) — "
                f"{PARITY_LABEL[table.week_parity(following)]}.",
                "<i>Числитель (верх) и знаменатель (низ) чередуются сами каждую неделю. "
                "Если у вас эта неделя другая — нажми нужную кнопку, дальше всё пойдёт само.</i>",
            ]
        rows.append(
            [
                btn("◀️ Неделя", Plan(a="week", v=offset - 1)),
                btn("Эта неделя" if offset else "· Эта ·", Plan(a="week", v=0)),
                btn("Неделя ▶️", Plan(a="week", v=offset + 1)),
            ]
        )
        if uses_parity(table):
            current = table.week_parity(monday)
            rows.append(
                [
                    btn(mark(current == ODD, "Числитель (верх)"), Plan(a="par1", v=offset)),
                    btn(mark(current == EVEN, "Знаменатель (низ)"), Plan(a="par2", v=offset)),
                ]
            )
    rows.append([btn("✏️ Изменить", Plan(a="edit")), btn("⬅️ Назад", Plan(a="day"))])
    return Screen(with_notice(notice, lines), markup(rows))


def _week_prompt(subjects: Sequence[Subject]) -> list[str]:
    return [
        "Отправь расписание на неделю — каждый день с новой строки:",
        f"<code>{esc(week_example(subjects))}</code>",
        "",
        *FORMAT_HELP,
    ]


async def edit_screen(repo: Repo, user: User, notice: str | None = None) -> Screen:
    table = await repo.timetable(user)
    subjects = await repo.list_subjects(user.id, user.semester_id)
    lines = ["✏️ <b>Изменить расписание</b>", ""]
    if table is not None and table.lessons:
        lines += week_lines(table, subjects) + [""]
    lines += _week_prompt(subjects)
    lines += ["", "Дни, которых нет в сообщении, не меняются. Один день — кнопкой ниже."]
    rows = chunks([btn(WEEKDAYS[wd], Plan(a="wd", v=wd)) for wd in range(STUDY_DAYS)], 6)
    if table is not None and table.lessons:
        rows.append([btn("🗑 Очистить всё расписание", Plan(a="clear"))])
    rows.append([btn("⬅️ Назад", Plan(a="day"))])
    return Screen(with_notice(notice, lines), markup(rows))


async def weekday_screen(repo: Repo, user: User, wd: int, notice: str | None = None) -> Screen:
    table = await repo.timetable(user)
    subjects = await repo.list_subjects(user.id, user.semester_id)
    names = _short_names(subjects)
    items = sorted((x for x in (table.lessons if table else []) if x.weekday == wd), key=lambda x: (x.pair, x.parity))
    lines = [f"✏️ <b>{WEEKDAYS_FULL[wd]}</b>", ""]
    if items:
        for x in items:
            suffix = {ODD: " <i>(числ.)</i>", EVEN: " <i>(знам.)</i>"}.get(x.parity, "")
            lines.append(f"{x.pair}. {esc(slot_name(names, x.subject_id, x.title))}{suffix}")
    else:
        lines.append("Пар нет.")
    example = ", ".join(typed(s) for s in subjects[:3]) or "Матан, Физика"
    lines += [
        "",
        f"Отправь пары на {WEEKDAYS_ACC[wd]} по порядку, например:",
        f"<code>{esc(example)}</code>",
        "",
        *FORMAT_HELP,
    ]
    rows: list[Row] = []
    if items:
        rows.append([btn("🗑 Очистить день", Plan(a="wdclr", v=wd))])
    rows.append([btn("⬅️ Назад", Plan(a="edit"))])
    return Screen(with_notice(notice, lines), markup(rows))


def clear_confirm_screen() -> Screen:
    lines = ["🗑 <b>Очистить всё расписание?</b>", "", "Пары по всем дням удалятся. Оценки и предметы останутся."]
    rows = [[btn("🗑 Да, очистить", Plan(a="clear_yes"))], [btn("⬅️ Нет", Plan(a="edit"))]]
    return Screen("\n".join(lines), markup(rows))


async def change_screen(repo: Repo, user: User, offset: int, notice: str | None = None) -> Screen:
    table = await repo.timetable(user)
    subjects = await repo.list_subjects(user.id, user.semester_id)
    today = now_local(user).date()
    day = today + timedelta(days=offset)
    names = _names(subjects)
    lines = [f"🔁 <b>Замены · {day_title(day, today)}</b>", ""]
    changed = table is not None and day in table.changes
    if table is not None:
        planned = table.planned(day)
        lines.append("<b>По расписанию:</b>")
        lines += [f"{s.pair}. {esc(slot_name(names, s.subject_id, s.title))}" for s in planned] or ["Пар нет"]
        if changed:
            lines += ["", "<b>С заменами:</b>"]
            lines += [
                f"{s.pair}. {esc(slot_name(names, s.subject_id, s.title))}" + (" 🔁" if s.status == "changed" else "")
                for s in table.day(day)
            ] or ["Пар нет"]
    example = ", ".join(typed(s) for s in subjects[:2]) or "Матан, Физика"
    lines += [
        "",
        "Отправь, какие пары будут в этот день, — по порядку, как в расписании:",
        f"<code>{esc(example)}</code> или <code>-, {esc(typed(subjects[0])) if subjects else 'Физика'}</code>",
        "Другая дата — отправь её, например <code>15.11</code>, или листай стрелками.",
    ]
    rows: list[Row] = [
        [
            btn("◀️", Plan(a="chg", v=offset - 1)),
            btn(f"{WEEKDAYS[day.weekday()]} {day:%d.%m}", Nav(to="noop")),
            btn("▶️", Plan(a="chg", v=offset + 1)),
        ],
        [btn("✖️ Пар не будет", Plan(a="chgnone", v=offset))],
    ]
    if changed:
        rows.append([btn("↩️ Как по расписанию", Plan(a="chgclr", v=offset))])
    rows.append([btn("⬅️ Назад", Plan(a="day", v=offset))])
    return Screen(with_notice(notice, lines), markup(rows))


def bells_screen(user: User, bells: Sequence[Bell], notice: str | None = None) -> Screen:
    custom = bool(user.bells)
    lines = ["🔔 <b>Время пар</b>" + (" <i>(своё)</i>" if custom else " <i>(стандартное)</i>"), ""]
    for n, b in enumerate(bells, start=1):
        brk = f"  <i>☕ {b.brk[0]:%H:%M}–{b.brk[1]:%H:%M}</i>" if b.brk else ""
        lines.append(f"{n}. {b.start:%H:%M}–{b.end:%H:%M}{brk}")
    lines += [
        "",
        "Чтобы поменять — отправь время всех пар по порядку:",
        "<code>8:00-9:30, 9:40-11:10, 11:40-13:10</code>",
        "Если внутри пары перемена — два часа через «/»:",
        "<code>8:30-9:15/9:20-10:05, 10:15-11:00/11:05-11:50</code>",
        "Можно и как в колледже пишут — с номером пары:",
        "<code>I пара: начало 8:30, конец 9:15, начало 9:20, конец 10:05</code>",
        "Удобнее всего — в приложении: «Расписание» → «🔔 Звонки».",
    ]
    rows: list[Row] = []
    if custom:
        rows.append([btn("↩️ Стандартное время", Plan(a="bellsdef"))])
    rows.append([btn("⬅️ Назад", Plan(a="day"))])
    return Screen(with_notice(notice, lines), markup(rows))


def default_bells_text() -> str:
    return ", ".join(fmt_bell(DEFAULT_BELLS, n) for n in range(1, len(DEFAULT_BELLS) + 1))


async def hours_screen(repo: Repo, user: User, notice: str | None = None, onboarding: bool = False) -> Screen:
    subjects = [s for s in await repo.list_subjects(user.id, user.semester_id) if not s.practice]
    step = "<b>Шаг 4 из 6.</b> " if onboarding and not user.onboarded else ""
    lines = [
        f"{step}⏱ <b>Часы по предметам</b>",
        "",
        "Сколько часов на каждый предмет в этом семестре (по учебному плану, спроси у куратора или "
        f"в учебной части)? Одна пара — {PAIR_HOURS} часа. Зная часы и расписание, я прикину, "
        "когда предмет закончится.",
        "",
    ]
    for n, s in enumerate(subjects, start=1):
        value = f"<b>{s.hours} ч</b>" if s.hours else "<i>не указано</i>"
        if s.hours and s.lab_hours:
            value += f", из них ЛР и ПР {s.lab_hours} ч"
        lines.append(f"{n}. {esc(label(s, 30))} — {value}")
    first = typed(subjects[0]) if subjects else "Матан"
    lines += [
        "",
        "Отправь часы по порядку списка: <code>72 54 - 36</code> (<code>-</code> — пропустить)",
        "Если в плане отдельно часы на лабораторные и практические — через «/»: <code>72/16</code>.",
        f"или по названиям: <code>{esc(first)} 72</code> — каждый с новой строки. <code>0</code> — стереть.",
    ]
    if onboarding:
        lines.append("<i>Не знаешь — пропусти, часы можно указать потом в 🗓 Расписании.</i>")
    rows: list[Row] = []
    if onboarding:
        has_any = any(s.hours for s in subjects)
        rows.append([btn("Дальше ➡️" if has_any else "Пропустить ➡️", Onb(a="sched"))])
        rows.append([btn("⬅️ Назад", Onb(a="tab", v=0))])
    else:
        rows.append([btn("⬅️ Назад", Plan(a="day"))])
    return Screen(with_notice(notice, lines), markup(rows))


async def onboarding_sched_screen(repo: Repo, user: User, notice: str | None = None, finish: str = "dates") -> Screen:
    subjects = await repo.list_subjects(user.id, user.semester_id)
    table = await repo.timetable(user)
    step = "<b>Шаг 5 из 6.</b> " if not user.onboarded else ""
    lines = [f"{step}🗓 <b>Расписание</b>", ""]
    if table is not None and table.lessons:
        lines += week_lines(table, subjects)
        if uses_parity(table):
            today = now_local(user).date()
            lines += ["", f"📅 Сейчас: {week_title(table, today)}. Так? Если нет — нажми нужную кнопку."]
        lines += ["", "Можно отправить ещё дни или поправить — или жми «Дальше»."]
    else:
        lines += _week_prompt(subjects)
        lines += ["", "<i>Можно пропустить и заполнить потом: кнопка 🗓 Расписание в главном меню.</i>"]
    has = table is not None and bool(table.lessons)
    rows: list[Row] = []
    if table is not None and uses_parity(table):
        current = table.week_parity(now_local(user).date())
        rows.append(
            [
                btn(mark(current == ODD, "Сейчас числитель (верх)"), Onb(a="par", v=ODD)),
                btn(mark(current == EVEN, "Сейчас знаменатель (низ)"), Onb(a="par", v=EVEN)),
            ]
        )
    if finish == "main":
        rows.append([btn("✅ Готово" if has else "Пропустить ➡️", Onb(a="done"))])
    else:
        rows.append([btn("Дальше ➡️" if has else "Пропустить ➡️", Onb(a="dates"))])
    rows.append([btn("⬅️ Назад", Onb(a="hours"))])
    return Screen(with_notice(notice, lines), markup(rows))


async def start_screen(repo: Repo, user: User, notice: str | None = None) -> Screen:
    semester = await repo.get_semester(user.id, user.semester_id)
    start = await repo.study_start(user, semester) if semester else None
    given = bool(semester and semester.study_start)
    lines = [
        "📅 <b>Начало занятий</b>",
        "",
        f"Сейчас: <b>{fmt_day(start, with_year=True) if start else '—'}</b>"
        + ("" if given else " <i>(угадал сам)</i>"),
        "",
        "С этого дня я считаю прошедшие пары и недели (первая неделя — числитель).",
        "Отправь дату, например <code>01.09</code> или <code>9 февраля</code>.",
    ]
    rows: list[Row] = []
    if given:
        rows.append([btn("↩️ Угадать автоматически", Plan(a="startdef"))])
    rows.append([btn("⬅️ Назад", Plan(a="day"))])
    return Screen(with_notice(notice, lines), markup(rows))


def subject_hours_prompt(subject: Subject) -> Screen:
    current = f"{subject.hours} ч" if subject.hours else "не указано"
    lines = [
        f"⏱ <b>Часы: {esc(display_name(subject.name))}</b>",
        "",
        f"Сейчас: <b>{current}</b>",
        f"Отправь число часов по учебному плану за семестр (пара — {PAIR_HOURS} часа). <code>0</code> — стереть.",
        "Если в плане отдельно часы на лабораторные и практические — через «/»: <code>72/16</code>.",
    ]
    return Screen("\n".join(lines), markup([[btn("⬅️ Отмена", Subj(a="cfg", id=subject.id))]]))


# ---------------------------------------------------------------- практика

PRACTICE_RULES = [
    "<i>ℹ️ По Положению о практике учащихся ССО (пост. Совмина № 572):</i>",
    "<i>• отметку ставит руководитель практики от колледжа — за выполнение программы практики, "
    "защиту отчётности (дневник, отчёт) и при положительной характеристике от организации;</i>",
    "<i>• отметка за практику учитывается в общей успеваемости и при назначении стипендии — "
    "поэтому она входит в средний балл;</i>",
    "<i>• по преддипломной практике для допуска к итоговой аттестации нужна отметка не ниже 3.</i>",
]


async def practice_list_screen(repo: Repo, user: User, notice: str | None = None) -> Screen:
    subjects = [s for s in await repo.list_subjects(user.id, user.semester_id) if s.practice]
    today = now_local(user).date()
    views = {v.id: v for v in await repo.views(user)}
    lines = ["🏭 <b>Практика</b>", ""]
    if subjects:
        for s in subjects:
            v = views.get(s.id)
            status = v.final.note if v is not None and v.final is not None else "отметки пока нет"
            lines.append(f"• <b>{esc(display_name(s.name))}</b> — {practice_phase(s, today)} · {esc(status)}")
        lines.append("")
    else:
        lines += [
            "Практика — учебная или производственная (технологическая, преддипломная). На время практики "
            "пар нет: я уберу их из расписания и сдвину подсчёт часов по предметам.",
            "",
            "Практика появится среди предметов: туда можно ставить оценки, а в конце — отметку за практику.",
            "",
        ]
    lines += PRACTICE_RULES
    rows: list[Row] = [[btn(f"🏭 {label(s, 26)}", Subj(a="v", id=s.id))] for s in subjects]
    rows.append([btn("➕ Указать дни практики", Prc(a="new"))])
    rows.append([btn("⬅️ Назад", Plan(a="day"))])
    return Screen(with_notice(notice, lines), markup(rows))


def practice_kind_screen() -> Screen:
    lines = ["🏭 <b>Какая практика?</b>", "", "Выбери вид — потом пришлю, как указать даты."]
    rows = [[btn(PRACTICE_LABEL[k], Prc(a="kind", v=i))] for i, k in enumerate(PRACTICE_KINDS)]
    rows.append([btn("⬅️ Назад", Prc(a="list"))])
    return Screen("\n".join(lines), markup(rows))


def practice_dates_prompt(title: str, back: Prc | Subj, notice: str | None = None, new: bool = True) -> Screen:
    lines = [
        f"🏭 <b>{esc(title)}</b>",
        "",
        "Отправь даты практики, например <code>02.03–28.03</code> или <code>2 марта – 28 марта</code>.",
    ]
    if new:
        lines.append("Можно со своим названием: <code>Практика по программированию 02.03–28.03</code>.")
    lines += ["", "В эти дни пар по расписанию не будет."]
    return Screen(with_notice(notice, lines), markup([[btn("⬅️ Отмена", back)]]))
