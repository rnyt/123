"""Регрессии: баги, найденные при проверке приложения и бота."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from bot import webapp
from bot.schedule import change_entries, parse_day
from bot.webapp import make_app
from tests.test_extras import _ready
from tests.test_webapp import TOKEN, init_data

AUTH = {"Authorization": "tma " + init_data()}


async def _do(http: TestClient, **body):
    resp = await http.post("/api/do", headers=AUTH, json=body)
    return resp.status, await resp.json()


def _slots(state: dict, day: str) -> dict[int, dict]:
    return {s["pair"]: s for s in next(x for x in state["week"] if x["date"] == day)["slots"]}


async def test_bad_numbers_are_400_not_500(env) -> None:
    """«Что-то пошло не так» вместо понятной ошибки, если пришло не число."""
    _, subjects = await _ready(env)
    sid = subjects["Физика"].id
    async with TestClient(TestServer(make_app(env.repo, TOKEN))) as http:
        assert await _do(http, op="grades_add", id=sid, values=["девять"]) == (400, {"error": "Оценки — это числа"})
        assert (await _do(http, op="grades_add", id=sid, values=[{"x": 1}]))[0] == 400
        assert (await _do(http, op="grades_delete", ids=["abc"]))[0] == 400
        assert (await _do(http, op=["grades_add"]))[0] == 400  # op не строкой
        status, answer = await _do(http, op="grades_add", id=sid, values=["9", 8])
        assert status == 200 and answer["ids"]


async def test_okr_needs_okr_slots(env) -> None:
    """У предмета без ОКР нельзя поставить «ОКР 1» — раньше она сохранялась и нигде не показывалась."""
    user, subjects = await _ready(env)
    subject = subjects["Физика"]
    assert subject.okr_count == 0
    async with TestClient(TestServer(make_app(env.repo, TOKEN))) as http:
        status, answer = await _do(http, op="okr", id=subject.id, slot=1, value=9)
        assert status == 400 and "нет ОКР" in answer["error"]
        assert (await env.repo.grades_for([subject.id])).get(subject.id, []) == []
        await _do(http, op="subject_set", id=subject.id, okr_count=1)
        assert (await _do(http, op="okr", id=subject.id, slot=1, value=9))[0] == 200
        assert (await _do(http, op="okr", id=subject.id, slot=2, value=9))[0] == 400


async def test_rename_checks_duplicates(env) -> None:
    """В приложении можно было назвать предмет так же, как другой (в чате — нельзя)."""
    _, subjects = await _ready(env)
    sid = subjects["Физика"].id
    async with TestClient(TestServer(make_app(env.repo, TOKEN))) as http:
        status, answer = await _do(http, op="subject_set", id=sid, name="  программирование ")
        assert status == 400 and answer["error"] == "Такой предмет уже есть"
        assert (await _do(http, op="subject_set", id=sid, name="   "))[0] == 400
        status, _ = await _do(http, op="subject_set", id=sid, name="  Физика   и  астрономия ")
        assert status == 200
        assert (await env.repo.get_subject(await env.repo.get_user(777), sid)).name == "Физика и астрономия"
        await _do(http, op="subject_set", id=sid, short=" (физ) ")
        assert (await env.repo.get_subject(await env.repo.get_user(777), sid)).short == "физ"
        await _do(http, op="subject_set", id=sid, short="-")  # «-» — убрать сокращение, как в чате
        assert (await env.repo.get_subject(await env.repo.get_user(777), sid)).short is None


def test_change_entries_keep_lab_and_elective() -> None:
    subjects = [
        SimpleNamespace(id=1, name="Физика", short="физ"),
        SimpleNamespace(id=2, name="Высшая математика", short=None),
    ]
    parsed = parse_day("1 физ лр2, 2 ф Робототехника, 3 высшая", subjects, allow_parity=False)  # type: ignore[arg-type]
    assert change_entries(parsed) == [(1, 1, "", "lab", 2), (2, None, "Робототехника", "", 0), (3, 2, "", "", 0)]


async def test_changes_keep_lab_kind_and_electives(env) -> None:
    """Замена «физ лр» сохранялась обычной парой (часы ЛР не шли), факультатив по замене пропадал."""
    user, _ = await _ready(env)
    async with TestClient(TestServer(make_app(env.repo, TOKEN))) as http:
        state = await (await http.get("/api/state", headers=AUTH)).json()
        day = state["today"]
        status, answer = await _do(http, op="change", date=day, text="1 физ лр, 2 ф Робототехника")
        assert status == 200, answer
        slots = _slots(answer["state"], day)
        assert slots[1]["name"].startswith("Физика") and slots[1]["kind"] == "ЛР"
        assert "Робототехника" in slots[2]["name"]


async def test_chat_changes_keep_lab_kind_and_electives(env) -> None:
    user, _ = await _ready(env)
    c = env.client
    await c.press("🗓 Расписание")
    await c.press("🔁 Замены")
    await c.send("1 физ лр, 2 ф Робототехника")
    assert "сохранены" in c.text
    changes = await env.repo.list_changes(user.id, user.semester_id)
    assert {(x.pair, x.subject_id is not None, x.kind, x.title) for x in changes if x.pair} == {
        (1, True, "lab", ""),
        (2, False, "", "Робототехника"),
    }


async def test_expired_login_says_reopen(env, fake_clock) -> None:
    """Приложение висело открытым больше суток — подсказываем перезапустить его, а не «открой из Telegram»."""
    await _ready(env)
    async with TestClient(TestServer(make_app(env.repo, TOKEN))) as http:
        old = {"Authorization": "tma " + init_data(age=2 * 86400)}
        resp = await http.get("/api/state", headers=old)
        assert resp.status == 401 and "закрой его и открой заново" in (await resp.json())["error"]
        resp = await http.get("/api/state", headers={"Authorization": "tma user=1&hash=00"})
        assert resp.status == 401 and "Открой приложение из Telegram" in (await resp.json())["error"]


async def test_look_with_photo_styles_fits(env) -> None:
    """Оформление с фото и шестью своими стилями (у каждого своё фото) — больше 64 КБ, раньше не сохранялось."""
    await _ready(env)
    photo = "data:image/jpeg;base64," + "A" * 15900
    style = {"mode": "dark", "accent": "custom", "c1": "#123456", "c2": "#654321", "bg": "photo", "photo": photo}
    look = dict(style, saved=[{"n": f"Стиль {i}", "l": style} for i in range(6)])
    async with TestClient(TestServer(make_app(env.repo, TOKEN))) as http:
        status, answer = await _do(http, op="look", look=look)
        assert status == 200 and len(answer["state"]["look"]["saved"]) == 6
        # остальные действия оформление обратно не шлют — ответ лёгкий
        status, answer = await _do(http, op="parity", parity=1, date=answer["state"]["today"])
        assert status == 200 and "look" not in answer["state"]
        state = await (await http.get("/api/state", headers=AUTH)).json()
        assert state["look"]["saved"][5]["l"]["photo"] == photo


async def test_chat_menu_refresh_is_background_and_merged(env, monkeypatch) -> None:
    """Ответ приложению не ждёт правки меню в чате, а несколько действий подряд — одна правка."""
    monkeypatch.setattr(webapp, "PANEL_DELAY", 0.05)
    user, subjects = await _ready(env)
    await env.client.send("/start")
    user = await env.repo.get_user(777)
    edits: list[int] = []
    panel = env.dp["panel"]

    async def edit(bot, chat_id, message_id, screen):
        edits.append(message_id)
        return True

    monkeypatch.setattr(panel, "_edit", edit)
    sid = subjects["Физика"].id
    async with TestClient(TestServer(make_app(env.repo, TOKEN, bot=env.bot, panel=panel))) as http:
        for value in (7, 8, 9):
            assert (await _do(http, op="grades_add", id=sid, values=[value]))[0] == 200
        assert edits == []  # ответы пришли раньше правки
        await asyncio.sleep(0.2)
        assert edits == [user.panel_msg_id]
        await _do(http, op="look", look={"mode": "dark"})  # оформление меню в чате не меняет
        await asyncio.sleep(0.2)
        assert edits == [user.panel_msg_id]


async def test_site_falls_back_to_http(monkeypatch) -> None:
    """Сайт колледжа открывается в браузере, а бот не может (сертификат) — берём тот же файл по http."""
    import aiohttp

    from bot import source

    tried: list[str] = []

    async def fake_get(session, url):
        tried.append(url)
        if url.startswith("https://"):
            raise aiohttp.ClientConnectionError("certificate verify failed")
        return source.Fetched(url, b"%PDF", "application/pdf")

    monkeypatch.setattr(source, "_get", fake_get)
    f = await source.fetch("https://brest.bsut.by/raspis/zamena.pdf")
    assert f.url == "http://brest.bsut.by/raspis/zamena.pdf" and f.data == b"%PDF"
    assert tried == ["https://brest.bsut.by/raspis/zamena.pdf", "http://brest.bsut.by/raspis/zamena.pdf"]


def test_grid_reads_rooms() -> None:
    """В PDF колледжа справа от пары — аудитория; раньше бот её выбрасывал."""
    from bot.source.grid import EVEN, EVERY, ODD, _cell
    from bot.source.pdf import Chunk

    one = [Chunk(10, 100, 9, "Эл приборы"), Chunk(80, 92, 9, "325"), Chunk(10, 85, 8, "Левченко А.В.")]
    assert _cell(one, 102, 24) == [(EVERY, "Эл приборы", "325")]
    two = [
        Chunk(10, 100, 9, "ф Осн экон зна"),
        Chunk(80, 100, 9, "304"),
        Chunk(10, 88, 9, "ТЭМР"),
        Chunk(80, 88, 9, "323"),
    ]
    assert _cell(two, 102, 24) == [(ODD, "ф Осн экон зна", "304"), (EVEN, "ТЭМР", "323")]
    gym = [Chunk(10, 100, 9, "ФКиЗ"), Chunk(80, 100, 9, "с/з"), Chunk(10, 86, 8, "Гомончук В.Ф.")]
    assert _cell(gym, 102, 24) == [(EVERY, "ФКиЗ", "с/з")]


async def test_site_rooms_are_saved_and_shown(env) -> None:
    from bot.source.grid import Item, Week
    from bot.source.sync import week_rooms

    user, subjects = await _ready(env)
    sid = subjects["Физика"].id
    week = Week("А-207б", {0: [Item(1, 0, "Физика", "325"), Item(2, 1, "Физика", "212")]})
    await env.repo.set_lessons(user, {0: [(1, 0, sid), (2, 1, sid)]}, rooms=week_rooms(week))
    lessons = {
        (x.pair, x.parity): x.room for x in await env.repo.list_lessons(user.id, user.semester_id) if x.weekday == 0
    }
    assert lessons == {(1, 0): "325", (2, 1): "212"}
    # расписание стояло без кабинетов — дописываются, пары не меняются
    await env.repo.set_lessons(user, {0: [(1, 0, sid), (2, 1, sid)]})
    assert await env.repo.fill_rooms(user, week_rooms(week)) == 2
    async with TestClient(TestServer(make_app(env.repo, TOKEN))) as http:
        state = await (await http.get("/api/state", headers=AUTH)).json()
    mon = next(x for x in state["week"] if x["label"].startswith("Пн"))
    assert mon["slots"][0]["room"] == "325"


async def test_class_hour_is_half_a_pair(env) -> None:
    """Классный / информационный час идёт один урок — время пары в расписании короче; можно переключить."""
    from bot.schedule import Bell, half_span, is_half_title

    assert is_half_title("Информационный час", {}) and is_half_title("Кураторский час", {})
    assert not is_half_title("Робототехника", {}) and not is_half_title("Часовое дело", {})
    assert is_half_title("Робототехника", {"робототехника": True})
    from datetime import time

    assert half_span(Bell(time(16, 5), time(17, 35))) == (time(16, 5), time(16, 50))
    assert half_span(Bell(time(8, 30), time(10, 5), (time(9, 15), time(9, 20)))) == (time(8, 30), time(9, 15))

    user, _ = await _ready(env)
    async with TestClient(TestServer(make_app(env.repo, TOKEN))) as http:
        await _do(http, op="bells", text="8:30-9:15/9:20-10:05, 10:15-11:00/11:05-11:50")
        status, answer = await _do(http, op="day", weekday=0, text="матан, ф Информационный час")
        assert status == 200, answer
        state = await (await http.get("/api/state", headers=AUTH)).json()
        mon = next(x for x in state["week"] if x["label"].startswith("Пн"))
        hour = next(s for s in mon["slots"] if s["pair"] == 2)
        assert hour["time"] == "10:15–11:00" and hour["half"] and hour["brk"] == ""
        assert state["plan"]["electives"] == [{"title": "Информационный час", "half": True}]
        status, answer = await _do(http, op="half", title="Информационный час", on=False)
        mon = next(x for x in answer["state"]["week"] if x["label"].startswith("Пн"))
        hour = next(s for s in mon["slots"] if s["pair"] == 2)
        assert hour["time"] == "10:15–11:50" and not hour["half"]


def _two_days() -> bytes:
    import io
    from pathlib import Path

    from pypdf import PdfReader, PdfWriter

    fixtures = Path(__file__).parent / "fixtures"
    w = PdfWriter()
    for name in ("changes.pdf", "changes_dec8.pdf"):  # настоящие файлы замен БГУТ на 3 и на 8 декабря
        for page in PdfReader(fixtures / name).pages:
            w.add_page(page)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_changes_file_with_several_days() -> None:
    """В одном файле замены на два дня — раньше читался только первый."""
    from datetime import date

    from bot.source.changes import parse_changes
    from bot.source.sync import upcoming

    doc = parse_changes(_two_days(), date(2026, 12, 2))
    assert [(d.day, d.parity) for d in doc.days()] == [(date(2026, 12, 3), 2), (date(2026, 12, 8), 1)]
    assert [(r.pairs_text, r.new) for r in doc.more[0].for_group("А-207б")] == [("1-2", "Физ-ра")]
    assert [d.day for d in upcoming(doc, date(2026, 12, 5))] == [date(2026, 12, 8)]  # прошедший день не ставим
    # обычный файл на один день — как раньше
    one = parse_changes((Path(__file__).parent / "fixtures" / "changes_dec8.pdf").read_bytes(), date(2026, 12, 7))
    assert one.day == date(2026, 12, 8) and one.more == []


def test_changes_checked_often_in_the_afternoon(env, monkeypatch) -> None:
    from datetime import datetime

    from bot.source import sync

    user = SimpleNamespace(tz="Europe/Minsk")
    monkeypatch.setattr(sync, "_local_now", lambda u: datetime(2026, 12, 7, 14, 0))
    assert sync.changes_ttl(user) < 5 * 60  # днём, когда выкладывают замены, — каждые 5 минут
    monkeypatch.setattr(sync, "_local_now", lambda u: datetime(2026, 12, 7, 9, 0))
    assert sync.changes_ttl(user) > 15 * 60


async def test_hours_show_what_changes_did(env) -> None:
    """В карточке предмета видно, сколько прошедших часов добавили и убрали замены."""
    from datetime import date, timedelta

    await _ready(env)
    async with TestClient(TestServer(make_app(env.repo, TOKEN))) as http:
        state = await (await http.get("/api/state", headers=AUTH)).json()
        today = date.fromisoformat(state["today"])
        monday = today - timedelta(days=today.weekday() + 7)  # прошлый понедельник: матан, физ лр
        await _do(http, op="change", date=monday.isoformat(), text="1 англ, 2 англ")
        _, answer = await _do(http, op="change", date=(monday + timedelta(days=1)).isoformat(), text="1 англ")
        subj = {s["name"]: s for s in answer["state"]["subjects"]}
        assert subj["Высшая математика"]["plan"]["chg"] == [0, 2]  # 1-ю пару матана заменили
        assert subj["Английский язык"]["plan"]["chg"] == [6, 0]  # три пары англа добавили


async def test_site_found_via_dns_over_https(monkeypatch) -> None:
    """DNS хостинга не знает сайт колледжа («No address associated with hostname») — адрес берём через DoH."""
    from aiohttp import web

    from bot import source

    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    app = web.Application()
    async def pdf(request: web.Request) -> web.Response:
        return web.Response(body=b"%PDF-1.4 test")

    app.router.add_get("/raspis/zamena.pdf", pdf)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    asked: list[str] = []

    async def fake_doh(host: str) -> list[str]:
        asked.append(host)
        return ["127.0.0.1"]

    monkeypatch.setattr(source, "doh_lookup", fake_doh)
    try:
        f = await source.fetch(f"http://college-site.invalid:{server.port}/raspis/zamena.pdf")
        assert f.data == b"%PDF-1.4 test" and asked == ["college-site.invalid"]
    finally:
        await server.close()
