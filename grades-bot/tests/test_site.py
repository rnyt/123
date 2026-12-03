"""Расписание и замены с сайта колледжа: разбор файлов, импорт с созданием предметов, замены по подгруппам."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import date
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot import source
from bot.source import Fetched
from bot.source.changes import parse_changes, parse_pairs
from bot.source.grid import clean_name, is_teacher, parse_schedule, squash
from bot.source.tables import docx_tables, html_tables, xlsx_tables
from bot.source.tablesched import schedule_from_grids
from bot.webapp import make_app
from tests.test_webapp import TOKEN, init_data

DATA = Path(__file__).parent / "fixtures"
GRID = (DATA / "schedule_grid.pdf").read_bytes()  # две страницы настоящего расписания БГУТ (Брест)
CHANGES = (DATA / "changes.pdf").read_bytes()  # настоящий файл замен на 3 декабря
GRID_URL = "https://college.example/raspis/raspisanie.pdf"
CHANGES_URL = "https://college.example/raspis/zamena.pdf"

A206 = (
    "Пн: 1. Астрономия, 2. ф Осн экон зна/ф Психол личн, 3. ТОЭ, 4. ОКЖД/-\n"
    "Вт: 1. Охрана труда, 2. Материал и ТМ, 3. ФКиЗ, 4. Основы ИГ, 5. ф Информационный час\n"
    "Ср: 1. ОКЖД, 2. Материал и ТМ, 3. Эл приборы, 4. Основы ТМ\n"
    "Чт: 1. Англ язык/Нем язык, 2. Лин сооружения, 3. Эл приборы, 4. ф Кураторский час\n"
    "Пт: 1. Англ язык, 2. Лин сооружения, 3. ФКиЗ/ТОЭ, 4. Нем язык\n"
    "Сб: 1. Эл приборы, 2. Охрана труда"
)


# ---------------------------------------------------------------- разбор файлов


def test_pdf_grid_schedule() -> None:
    weeks = {w.group: w for w in parse_schedule(GRID)}
    assert list(weeks) == ["А-108б", "П-104б", "Д-106б", "Д-107б", "С-103б", "А-206б"]
    assert weeks["А-206б"].text() == A206
    # Первый курс: «1ч» убрано, «Инф час» — классный час без оценок, внизу ячейки — знаменатель.
    a108 = weeks["А-108б"].text().split("\n")
    assert a108[0] == "Пн: 1. ф ВОВ/ФКиЗ, 2. Химия/Биология, 3. Ист Бел в конт"
    assert a108[2].startswith("Ср: 1. Обществоведен/-")
    assert "Пт: 2. География, 3. Обществоведен, 4. Математика" in a108  # «Математи ка» склеено
    assert source.find_week(list(weeks.values()), "а206б").group == "А-206б"


def test_cell_text_helpers() -> None:
    assert is_teacher("Колесникова Е.") and is_teacher("Замушинская Т. Шинкаревич А.В")
    assert is_teacher("Байрашевский А") and is_teacher("Ма рч ук Л .Г")
    assert not is_teacher("Основы ИГ") and not is_teacher("Бел язык ПЛ") and not is_teacher("Ист Бел в конт")
    assert clean_name("ФКиЗ (1ч)") == "ФКиЗ" and clean_name("ф ВОВ 1ч") == "ф ВОВ"
    assert clean_name("Кураторск. час") == "ф Кураторский час"
    assert clean_name("Ин язык ПЛ 2 11") == "Ин язык ПЛ"
    assert squash("С РД") == "СРД" and squash("УП п о УД") == "УП по УД" and squash("ЗН и Т от ЧС") == "ЗН и Т от ЧС"


def test_pdf_changes() -> None:
    doc = parse_changes(CHANGES, date(2026, 12, 2))
    assert doc.day == date(2026, 12, 3) and doc.parity == 2 and doc.hours_mode
    rows = doc.for_group("А-206б")
    assert [(doc.pairs(r.pairs_text), r.old, r.options()) for r in rows] == [
        ([1], "Нем.яз", [(1, "Нем.яз"), (2, "Эл.приборы")]),
        ([3], "Эл. приборы", [(1, "Эл. приборы"), (2, "ТОЭ")]),
        ([4], "", [(0, "Нем.яз")]),
    ]
    assert [r.options() for r in doc.for_group("М-202б")] == [[(2, "Материалы")]]
    assert len(doc.groups()) == 16
    # Часы → пары: 1-2 → 1, 3-4 → 2, 5-6 → 3, 8-9 → 4 (после большого перерыва); иначе — номера пар.
    assert [parse_pairs(t, True) for t in ("1-2", "3-4", "5-6", "8-9", "10-11")] == [[1], [2], [3], [4], [5]]
    assert parse_pairs("2-3", False) == [2, 3] and parse_pairs("4", False) == [4]


HTML = """<html><head><meta charset="utf-8"></head><body>
<a href="\\raspis\\zamena.pdf">Замены занятий</a> <a href="/files/plan.docx">План</a> <a href="/about">О нас</a>
<table border=1>
<tr><th>День</th><th>Пара</th><th>ИС-21</th><th>ПО-22</th></tr>
<tr><td rowspan=4>Понедельник</td><td rowspan=2>1</td><td rowspan=2>Математика<br>Иванов И.И.<br>ауд. 210</td>
<td>Физика 301</td></tr>
<tr><td>Химия 105</td></tr>
<tr><td rowspan=2>2</td><td>История</td><td rowspan=2>Программирование лр<br>Петров П.П.</td></tr>
<tr><td></td></tr>
<tr><td rowspan=2>Вторник</td><td>8.30-10.00</td><td>Физкультура</td><td>Английский язык</td></tr>
<tr><td>10.10-11.40</td><td>Информатика Сидоров С.С. 204</td><td>-</td></tr>
</table></body></html>"""


def test_html_table_schedule_and_links() -> None:
    weeks = {w.group: w.text() for w in schedule_from_grids(html_tables(HTML)[0])}
    assert weeks == {
        "ИС-21": "Пн: 1. Математика, 2. История/-\nВт: 1. Физкультура, 2. Информатика",
        "ПО-22": "Пн: 1. Физика/Химия, 2. Программирование лр\nВт: 1. Английский язык",
    }
    page = Fetched("https://college.example/student.html", HTML.encode(), "text/html; charset=utf-8")
    result = source.read_schedule(page)
    assert result.links == [
        ("Замены занятий", "https://college.example/raspis/zamena.pdf"),
        ("План", "https://college.example/files/plan.docx"),
    ]


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()


W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _tc(text: str, extra: str = "") -> str:
    paras = "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in text.split("\n"))
    return f"<w:tc><w:tcPr>{extra}</w:tcPr>{paras}</w:tc>"


def test_docx_changes_and_schedule() -> None:
    rows = [
        [_tc("Группа"), _tc("Пара"), _tc("По расписанию"), _tc("Замена"), _tc("Ауд.")],
        [_tc("ИС-21"), _tc("2"), _tc("История"), _tc("Физика"), _tc("301")],
        [_tc(""), _tc("3"), _tc("-----"), _tc("Химия (1)/Математика (2)"), _tc("105/210")],
        [_tc("ПО-22"), _tc("1"), _tc("Право"), _tc("нет"), _tc("")],
    ]
    body = "".join("<w:tr>" + "".join(r) + "</w:tr>" for r in rows)
    doc = f"<w:document {W}><w:body><w:p><w:r><w:t>Замена занятий на 15 декабря (числитель)</w:t></w:r></w:p>"
    doc += f"<w:tbl>{body}</w:tbl></w:body></w:document>"
    data = _zip({"[Content_Types].xml": "<Types/>", "word/document.xml": doc})
    parsed, _ = source.read_changes(Fetched("https://x.example/z.docx", data), date(2026, 12, 10))
    assert parsed.day == date(2026, 12, 15) and parsed.parity == 1 and not parsed.hours_mode
    assert [(r.group, r.pairs_text, r.old, r.options()) for r in parsed.rows] == [
        ("ИС-21", "2", "История", [(0, "Физика")]),
        ("ИС-21", "3", "", [(1, "Химия"), (2, "Математика")]),
        ("ПО-22", "1", "Право", []),
    ]
    # Объединённая по вертикали ячейка Word — одна пара на всю неделю.
    merged = [
        [_tc("День"), _tc("№"), _tc("ИС-21")],
        [_tc("Понедельник", '<w:vMerge w:val="restart"/>'), _tc("1"), _tc("Физика", '<w:vMerge w:val="restart"/>')],
        [_tc("", "<w:vMerge/>"), _tc("1"), _tc("", "<w:vMerge/>")],
        [_tc("", "<w:vMerge/>"), _tc("2"), _tc("Химия")],
        [_tc("", "<w:vMerge/>"), _tc("2"), _tc("Биология")],
        [_tc("", "<w:vMerge/>"), _tc("3"), _tc("История")],
    ]
    body = "".join("<w:tr>" + "".join(r) + "</w:tr>" for r in merged)
    data = _zip({"word/document.xml": f"<w:document {W}><w:body><w:tbl>{body}</w:tbl></w:body></w:document>"})
    weeks = schedule_from_grids(docx_tables(data)[0])
    assert [w.text() for w in weeks] == ["Пн: 1. Физика, 2. Химия/Биология, 3. История"]


def test_xlsx_schedule_with_merged_cells() -> None:
    S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    strings = ["День", "Пара", "ИС-21", "Понедельник", "Физика", "Химия", "Биология", "Вторник", "Экономика"]
    shared = f"<sst {S}>" + "".join(f"<si><t>{s}</t></si>" for s in strings) + "</sst>"

    def c(ref: str, idx: int | None = None, num: int | None = None) -> str:
        if idx is not None:
            return f'<c r="{ref}" t="s"><v>{idx}</v></c>'
        return f'<c r="{ref}"><v>{num}</v></c>'

    rows = [
        [c("A1", 0), c("B1", 1), c("C1", 2)],
        [c("A2", 3), c("B2", num=1), c("C2", 4)],
        [c("B3", num=1)],
        [c("B4", num=2), c("C4", 5)],
        [c("B5", num=2), c("C5", 6)],
        [c("A6", 7), c("B6", num=1), c("C6", 8)],
        [c("B7", num=1)],
        [c("A8", 7), c("B8", num=2)],
    ]
    sheet = f"<worksheet {S}><sheetData>"
    sheet += "".join(f'<row r="{i + 1}">{"".join(r)}</row>' for i, r in enumerate(rows))
    sheet += '</sheetData><mergeCells><mergeCell ref="A2:A5"/><mergeCell ref="C2:C3"/>'
    sheet += '<mergeCell ref="A6:A7"/><mergeCell ref="C6:C7"/></mergeCells></worksheet>'
    data = _zip({"xl/sharedStrings.xml": shared, "xl/worksheets/sheet1.xml": sheet})
    weeks = schedule_from_grids(xlsx_tables(data))
    assert [w.text() for w in weeks] == ["Пн: 1. Физика, 2. Химия/Биология\nВт: 1. Экономика"]


def test_bad_files_explain_themselves() -> None:
    with pytest.raises(source.SourceError, match="старый формат Excel"):
        source.read_schedule(Fetched("https://x.example/r.xls", b"\xd0\xcf\x11\xe0" + b"\0" * 100))
    with pytest.raises(source.SourceError, match="PDF не открылся"):
        source.read_schedule(Fetched("https://x.example/r.pdf", b"%PDF-1.4 garbage"))
    assert source.normalize_url("docs.google.com/spreadsheets/d/AbC-1/edit#gid=0").startswith("https://")
    assert source.normalize_url("https://docs.google.com/spreadsheets/d/AbC-1/edit") == (
        "https://docs.google.com/spreadsheets/d/AbC-1/export?format=xlsx"
    )


async def test_fetch_refuses_local_addresses() -> None:
    for url in ("http://127.0.0.1:8080/x.pdf", "localhost/x.pdf", "http://192.168.1.1/a"):
        with pytest.raises(source.SourceError, match="обычная ссылка"):
            await source.fetch(url)


# ---------------------------------------------------------------- приложение: импорт и замены


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """Фейковый сайт колледжа: адрес → содержимое файла."""
    from bot.source import sync

    files = {GRID_URL: GRID, CHANGES_URL: CHANGES}

    async def fake_fetch(url: str, session=None) -> Fetched:
        url = source.normalize_url(url)
        if url not in files:
            raise source.SourceError("По ссылке ничего нет (404) — файл могли переименовать")
        return Fetched(url, files[url], "application/pdf")

    monkeypatch.setattr(source, "fetch", fake_fetch)
    sync.CACHE.fetched.clear()
    return files


async def test_import_creates_subjects_and_changes_follow_subgroups(env, site) -> None:
    from bot.source import sync

    await env.repo.ensure_user(777, "Аня", "anya")
    env.clock.set_local(2026, 12, 2, 14, 0)  # среда: замены на четверг уже вывесили
    app = make_app(env.repo, TOKEN, bot=env.bot)
    auth = {"Authorization": "tma " + init_data()}
    async with TestClient(TestServer(app)) as http:

        async def do(op: str, expect: int = 200, **body):
            resp = await http.post("/api/do", headers=auth, json={"op": op, **body})
            data = await resp.json()
            assert resp.status == expect, data
            return data

        await do("semester", course=2, term=1)
        await do("subjects_add", text="Электронные приборы (ЭП), Немецкий язык")
        assert "404" in (await do("site_scan", 400, url="https://college.example/nope.pdf"))["error"]
        res = await do("site_scan", url="college.example/raspis/raspisanie.pdf")
        assert [g["name"] for g in res["data"]["groups"]][-1] == "А-206б"

        res = await do("site_preview", url=GRID_URL, group="а-206б")
        data = res["data"]
        assert data["group"] == "А-206б" and data["pairs"] == 26
        # «Эл приборы» и «Нем язык» — уже есть, остальные создадим; факультативы — без оценок.
        assert {"from": "Эл приборы", "to": "Электронные приборы"} in data["matched"]
        assert {"from": "Нем язык", "to": "Немецкий язык"} in data["matched"]
        assert "Эл приборы" not in data["create"] and "Охрана труда" in data["create"]
        assert "Информационный час" in data["electives"]
        assert "3. Электронные приборы" in data["text"]

        changes = site.pop(CHANGES_URL)  # файла замен рядом нет — сам не найдёт, спросит ссылку
        res = await do("site_apply", url=GRID_URL, group="А-206б")
        site[CHANGES_URL] = changes
        assert "Расписание А-206б поставлено" in res["notice"] and "Новые предметы" in res["notice"]
        assert "файл замен" not in res["notice"]
        names = [s["name"] for s in res["state"]["subjects"]]
        assert names[:2] == ["Электронные приборы", "Немецкий язык"] and "Охрана труда" in names
        assert res["state"]["site"] == {
            "url": GRID_URL,
            "group": "А-206б",
            "changes_url": "",
            "changes_auto": True,
            "update": False,
        }

        # Переименовали предмет — в расписании новое имя: пары привязаны к предмету, не к тексту.
        toe = next(s for s in res["state"]["subjects"] if s["name"] == "ТОЭ")
        res = await do("subject_set", id=toe["id"], name="Теоретические основы электротехники")
        monday = res["state"]["plan"]["days"][0]
        assert "Теоретические основы электротехники" in monday["text"]

        # Замены: группу делят на подгруппы, а моя ещё не выбрана — спросим.
        res = await do("site_changes", url=CHANGES_URL)
        assert "Замены подключены" in res["notice"] and res["data"]["day"] == "2026-12-03"
        chat = env.tg.chat(777)
        msg = list(chat.values())[-1]
        assert "Замены на Чт 03.12" in msg.text and "В какой ты?" in msg.text
        assert [label for label, _ in msg.buttons()][:2] == ["1-я подгруппа", "2-я подгруппа"]

    # Выбрала 2-ю подгруппу в чате — замены пересобраны под неё и бот спрашивает, ЛР это или ПР.
    c = env.client
    await c.press_data(next(d for label, d in msg.buttons() if label == "2-я подгруппа"), msg.id)
    user = await env.repo.get_user(777)
    assert user.subgroup == 2
    msg = env.tg.chat(777)[msg.id]
    assert "1-я пара: Электронные приборы вместо Немецкий язык" in msg.text
    assert "3-я пара: ТОЭ" not in msg.text and "Теоретические основы электротехники" in msg.text
    assert "4-я пара: Немецкий язык (добавили)" in msg.text
    assert "лабораторная или практическая" in msg.text
    lab = next(d for label, d in msg.buttons() if label.startswith("🔬 ЛР · Электронные"))
    await c.press_data(lab, msg.id)
    msg = env.tg.chat(777)[msg.id]
    assert "1-я пара: лр добавлена в предмет" in msg.text
    table = await env.repo.timetable(user)
    thursday = table.day(date(2026, 12, 3))
    assert [(s.pair, s.kind, s.status) for s in thursday][0] == (1, "lab", "changed")
    views = {v.subject.name: v for v in await env.repo.views(user)}
    assert len(views["Электронные приборы"].labs) == 1
    assert table.week_parity(date(2026, 12, 3)) == 2  # знаменатель — как в файле замен

    # Тот же файл ещё раз — второй раз не ставим и не пишем.
    sync.CACHE.fetched.clear()
    assert await sync.sync_changes(env.repo, await env.repo.get_user(777)) is None

    # Новое полугодие: файл расписания поменялся — бот скажет один раз.
    site[GRID_URL] = GRID + b"\n%new"
    sync.CACHE.fetched.clear()
    sent = await sync.check_site(env.bot, env.repo)
    assert sent == 1 and "новое расписание" in list(env.tg.chat(777).values())[-1].text
    sync.CACHE.fetched.clear()
    assert await sync.check_site(env.bot, env.repo) == 0


async def test_site_check_is_quiet_at_night_and_survives_errors(env, site) -> None:
    from bot.source import sync

    user = await env.repo.ensure_user(777, "Аня", "anya")
    await env.repo.update_user(user.id, src_group="А-206б", chg_url="https://college.example/gone.pdf")
    env.clock.set_local(2026, 12, 2, 3, 0)
    assert await sync.check_site(env.bot, env.repo) == 0  # ночь — не трогаем
    env.clock.set_local(2026, 12, 2, 14, 0)
    assert await sync.check_site(env.bot, env.repo) == 0  # 404 — молча, проверим позже
    assert json.dumps(env.tg.chat(777)) == "{}"


def test_changes_candidates_next_to_schedule() -> None:
    got = source.changes_candidates("https://college.by/raspis/raspisanie.pdf")
    assert got[0] == "https://college.by/raspis/zamena.pdf" and len(got) <= 12
    assert "https://college.by/raspis/raspisanie.pdf" not in got
    links = [("Замены на завтра", "https://college.by/files/z.docx"), ("Расписание", "https://college.by/r.pdf")]
    assert source.changes_candidates("https://college.by/page", links) == ["https://college.by/files/z.docx"]


async def test_changes_found_by_themselves(env, site) -> None:
    """Расписание поставлено прямой ссылкой на файл — замены рядом бот находит и подключает сам."""
    from bot.source import sync

    sync._searched.clear()
    await env.repo.ensure_user(777, "Аня", "anya")
    env.clock.set_local(2026, 12, 2, 14, 0)
    app = make_app(env.repo, TOKEN, bot=env.bot)
    auth = {"Authorization": "tma " + init_data()}
    async with TestClient(TestServer(app)) as http:
        resp = await http.post("/api/do", headers=auth, json={"op": "semester", "course": 2, "term": 1})
        assert resp.status == 200
        body = {"op": "site_apply", "url": GRID_URL, "group": "А-206б"}
        res = await (await http.post("/api/do", headers=auth, json=body)).json()
    assert "Нашёл на сайте файл замен" in res["notice"]
    assert res["state"]["site"]["changes_url"] == CHANGES_URL
    msg = list(env.tg.chat(777).values())[-1]
    assert "Замены на Чт 03.12" in msg.text


async def test_site_loop_connects_changes_for_old_setup(env, site) -> None:
    """Расписание взяли с сайта, когда замен рядом не было, — фоновая проверка подключит их сама, один раз."""
    from bot.source import sync

    sync._searched.clear()
    await env.repo.ensure_user(777, "Аня", "anya")
    env.clock.set_local(2026, 12, 2, 8, 0)
    changes = site.pop(CHANGES_URL)
    app = make_app(env.repo, TOKEN, bot=env.bot)
    auth = {"Authorization": "tma " + init_data()}
    async with TestClient(TestServer(app)) as http:
        for body in (
            {"op": "semester", "course": 2, "term": 1},
            {"op": "site_apply", "url": GRID_URL, "group": "А-206б"},
        ):
            assert (await http.post("/api/do", headers=auth, json=body)).status == 200
    assert (await env.repo.get_user(777)).chg_url is None
    site[CHANGES_URL] = changes

    assert await sync.check_site(env.bot, env.repo) == 0  # искали недавно — сайт не дёргаем
    env.clock.advance(hours=13)  # через 12 часов поищем снова — замены уже выложили
    assert await sync.check_site(env.bot, env.repo) == 1
    assert (await env.repo.get_user(777)).chg_url == CHANGES_URL
    assert "Замены на Чт 03.12" in list(env.tg.chat(777).values())[-1].text
    sync.CACHE.fetched.clear()
    assert await sync.check_site(env.bot, env.repo) == 0  # второй раз то же не пишем

    # Выключил замены сам — больше не ищем.
    await env.repo.update_user(777, chg_url=None, chg_auto=False)
    sync._searched.clear()
    assert await sync.check_site(env.bot, env.repo) == 0
    assert (await env.repo.get_user(777)).chg_url is None


def test_subgroup_room_and_same_subject() -> None:
    """«ТОЭ → ТОЭ (1)/Материалы (2), ауд. 202/325»: у 1-й подгруппы та же ТОЭ, но это замена со своей аудиторией."""
    from types import SimpleNamespace

    from bot.source.changes import Row
    from bot.source.sync import _option_for, _room_for

    row = Row("А-207б", "7-8", "ТОЭ", "ТОЭ (1)/Материалы (2)", "202/325", True)
    first, second, unknown = (SimpleNamespace(subgroup=n) for n in (1, 2, 0))
    assert _option_for(first, row) == ("ТОЭ", True, False) and _room_for(first, row) == "202"
    assert _option_for(second, row) == ("Материалы", True, False) and _room_for(second, row) == "325"
    assert _room_for(unknown, row) == "202/325"
    assert _room_for(first, Row("А-207б", "1-2", "", "Физика", "129", True)) == "129"
