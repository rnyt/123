"""Mini App: подпись Telegram, данные для страницы, оценки из приложения."""

from __future__ import annotations

import json

from aiohttp.test_utils import TestClient, TestServer

from bot import clock
from bot.webapp import PAGE, check_init_data, make_app, sign_init_data
from tests.conftest import onboard
from tests.harness import Client

TOKEN = "123456:TEST-token"


def init_data(uid: int = 777, token: str = TOKEN, age: int = 0) -> str:
    user = json.dumps({"id": uid, "first_name": "Аня"}, ensure_ascii=False, separators=(",", ":"))
    return sign_init_data({"auth_date": str(clock.now() - age), "query_id": "AA", "user": user}, token)


def test_init_data_signature(fake_clock) -> None:
    good = init_data()
    assert check_init_data(good, TOKEN) == {"id": 777, "first_name": "Аня"}
    assert check_init_data(good, "123456:other") is None  # подписано другим ботом
    assert check_init_data(good.replace("777", "778"), TOKEN) is None  # подменили пользователя
    assert check_init_data(init_data(age=2 * 86400), TOKEN) is None  # устарело
    assert check_init_data("", TOKEN) is None
    assert check_init_data("user=%7B%7D&hash=zz", TOKEN) is None


def test_page_uses_telegram_theme() -> None:
    html = PAGE.read_text(encoding="utf-8")
    assert "telegram-web-app.js" in html and "--tg-theme-secondary-bg-color" in html and "button_color" in html
    assert "/api/state" in html and "Authorization" in html


async def test_api_state_and_grades(env) -> None:
    c: Client = env.client
    await onboard(c, hours="72 54/16 - 36", schedule="Пн: матан, физ лр1\nСр: -, матан, англ\nЧт: физ")
    app = make_app(env.repo, TOKEN)
    async with TestClient(TestServer(app)) as http:
        page = await http.get("/")
        assert page.status == 200 and "<title>Оценки</title>" in await page.text()

        assert (await http.get("/api/state")).status == 401
        bad = await http.get("/api/state", headers={"Authorization": "tma " + init_data(token="1:x")})
        assert bad.status == 401 and "Telegram" in (await bad.json())["error"]
        stranger = await http.get("/api/state", headers={"Authorization": "tma " + init_data(uid=555)})
        assert stranger.status == 403  # не писал боту

        auth = {"Authorization": "tma " + init_data()}
        state = await (await http.get("/api/state", headers=auth)).json()
        assert [s["name"] for s in state["subjects"]][:2] == ["Высшая математика", "Физика"]
        assert state["avg"] is None and state["user"]["max"] == 10
        today = next(d for d in state["week"] if d["today"])
        assert today["label"] == "Ср 11.11" and [s["name"] for s in today["slots"]] == [
            "Высшая математика",
            "Английский язык",
        ]
        assert all(s["past"] for s in today["slots"][:1])
        monday = state["week"][0]
        assert monday["slots"][1]["kind"] == "ЛР" and monday["slots"][1]["sub"] == 1
        physics = state["subjects"][1]
        assert physics["plan"]["hours"] == 54 and physics["plan"]["lab"][1] == 16

        added = await http.post("/api/grades", headers=auth, json={"subject": physics["id"], "values": [9, 8]})
        body = await added.json()
        assert added.status == 200 and len(body["ids"]) == 2
        physics = body["state"]["subjects"][1]
        assert [g["v"] for g in physics["grades"]] == [9, 8] and physics["avg"] == 8.5

        wrong = await http.post("/api/grades", headers=auth, json={"subject": physics["id"], "values": [11]})
        assert wrong.status == 400 and "от 1 до 10" in (await wrong.json())["error"]
        missing = await http.post("/api/grades", headers=auth, json={"subject": 9999, "values": [5]})
        assert missing.status == 404

        undo = await http.post("/api/undo", headers=auth, json={"ids": body["ids"][:1]})
        assert (await undo.json())["removed"] == 1
        assert [g["v"] for g in (await undo.json())["state"]["subjects"][1]["grades"]] == [8]

    # Оценка из приложения видна и в боте.
    await c.send("физ")
    assert "Средний: <b>8" in c.text or "<b>8</b>" in c.text


async def test_main_menu_has_app_button_only_with_url(env) -> None:
    from bot import screens

    c: Client = env.client
    await onboard(c)
    assert "📱 Открыть приложение" not in c.labels
    screens.set_webapp_url("https://grades.example.org")
    try:
        await c.send("/menu")
        assert "📱 Открыть приложение" in c.labels
    finally:
        screens.set_webapp_url(None)


# ---------------------------------------------------------------- всё управление в приложении


async def test_app_does_everything_from_registration(env) -> None:
    await env.repo.ensure_user(777, "Аня", "anya")
    app = make_app(env.repo, TOKEN)
    auth = {"Authorization": "tma " + init_data()}
    async with TestClient(TestServer(app)) as http:

        async def do(op: str, expect: int = 200, **body):
            resp = await http.post("/api/do", headers=auth, json={"op": op, **body})
            data = await resp.json()
            assert resp.status == expect, data
            return data

        state = (await do("semester", course=2, term=1))["state"]
        assert state["onboarded"] is False and state["semester"] == "2 курс · 1 семестр"
        assert "Сначала" in (await do("onboard_done", 400))["error"]
        res = await do("subjects_add", text="Высшая математика (Матан), Физика, Английский язык", control="exam", okr=1)
        math, physics, english = (s["id"] for s in res["state"]["subjects"])
        assert res["state"]["subjects"][1]["control_code"] == "exam"
        await do("subject_set", id=english, okr_count=0, control="none", hours=36)
        await do("subject_set", id=physics, project=True, hours=54, lab_hours=16)
        res = await do("week", text="Пн: матан, физ лр\nСр: -, матан, англ, ф Шахматы")
        assert (
            "Пн, Ср" in res["notice"]
            and res["state"]["plan"]["days"][2]["text"] == "2. Матан, 3. Английский язык, 4. ф Шахматы"
        )
        await do("dates", which="session", text="22.12–14.01")
        res = await do("onboard_done")
        assert res["state"]["onboarded"] is True

        res = await do("grades_add", id=physics, values=[9, 8])
        assert len(res["ids"]) == 2
        await do("okr", id=physics, slot=1, value=7)
        await do("exam", id=physics, value=8)
        await do("project", id=physics, value=9)
        await do("works_add", id=physics, kind="lab", count=3)
        res = await do("works_add", id=physics, kind="prac", count=1)
        phys = next(s for s in res["state"]["subjects"] if s["id"] == physics)
        assert [w["kind"] for w in phys["work_list"]] == ["lab", "lab", "lab", "prac"]
        wid = phys["work_list"][0]["id"]
        await do("work_status", wid=wid, status="passed")
        res = await do("work_grade", wid=wid, value=10)
        phys = next(s for s in res["state"]["subjects"] if s["id"] == physics)
        assert phys["works"]["done"] == 1 and phys["work_list"][0]["grade"] == 10
        assert phys["okr"] == [{"slot": 1, "v": 7}] and phys["exam_grade"] == 8 and phys["project_grade"] == 9
        assert "от 1 до 10" in (await do("grades_add", 400, id=physics, values=[11]))["error"]

        res = await do("change", date="2026-11-12", text="1. физ, 2. англ")
        thursday = next(d for d in res["state"]["week"] if d["date"] == "2026-11-12")
        assert [s["name"] for s in thursday["slots"]] == ["Физика", "Английский язык"]
        await do("change", date="2026-11-12", mode="clear")
        await do("parity", parity=2)
        await do("subgroup", value=1)
        await do("bells", text="8:00-9:30, 9:40-11:10")
        res = await do("settings", remind_every=3, remind_time="19:30", tz="Europe/Moscow", calc_mode="mean")
        st = res["state"]["settings"]
        assert (st["remind_every"], st["remind_time"], st["tz"], st["calc_mode"]) == (
            3,
            "19:30",
            "Europe/Moscow",
            "mean",
        )
        assert "выше 5" in (await do("settings", 400, scale=5))["error"]

        res = await do("practice_add", kind="tech", text="Технологическая практика 15.12–28.12")
        practice = next(s for s in res["state"]["subjects"] if s["practice"])
        await do("practice_set", id=practice["id"], mark=8)

        await do("subject_delete", id=math)
        res = await do("archive")
        assert res["state"]["subjects"] == [] and res["state"]["archive"][0]["count"] == 3
        res = await do("copy_subjects", **{"from": res["state"]["archive"][0]["id"]})
        assert [s["name"] for s in res["state"]["subjects"]] == ["Физика", "Английский язык"]
        assert (await do("nope", 400))["error"] == "Неизвестное действие"


async def test_chat_is_only_a_door_to_the_app(env) -> None:
    from bot import screens

    c: Client = env.client
    await onboard(c)
    screens.set_webapp_url("https://grades.example.org")
    try:
        await c.send("/start")
        assert c.labels == ["📱 Открыть приложение"] and "в приложении" in c.text
        await c.send("физ 9 9")  # раньше это были оценки — теперь просто кнопка приложения
        assert c.labels == ["📱 Открыть приложение"]
        views = await env.repo.views(await env.repo.get_user(777))
        assert not any(v.grades for v in views)
    finally:
        screens.set_webapp_url(None)


async def test_hours_count_works_and_manual_fix(env) -> None:
    """Работы, записанные до меток ЛР в расписании, идут в часы ЛР/ПР; прошедшие часы можно поправить и убрать."""
    await env.repo.ensure_user(777, "Аня", "anya")
    app = make_app(env.repo, TOKEN)
    auth = {"Authorization": "tma " + init_data()}
    async with TestClient(TestServer(app)) as http:

        async def do(op: str, expect: int = 200, **body):
            resp = await http.post("/api/do", headers=auth, json={"op": op, **body})
            data = await resp.json()
            assert resp.status == expect, data
            return data

        def tm(res):
            return next(s for s in res["state"]["subjects"] if s["name"] == "Основы ТМ")

        await do("semester", course=2, term=1)
        sid = (await do("subjects_add", text="Основы ТМ"))["state"]["subjects"][0]["id"]
        await do("week", text="Пн: Основы ТМ\nСр: Основы ТМ")  # без меток лр/пр
        res = await do("subject_set", id=sid, hours=32, lab_hours=8)
        before = tm(res)["plan"]
        assert before["lab"] == [0, 8] and before["adj"] == 0

        await do("works_add", id=sid, kind="lab", count=1)
        res = await do("works_add", id=sid, kind="prac", count=1)
        assert tm(res)["plan"]["lab"] == [4, 8]  # ЛР 1 и ПР 1 — по 2 часа

        res = await do("subject_set", id=sid, hours_adj=2, lab_adj=-2)
        plan = tm(res)["plan"]
        assert plan["done"] == before["done"] + 2 and plan["lab"] == [2, 8]
        assert (plan["adj"], plan["lab_adj"]) == (2, -2)
        assert "от -400 до 400" in (await do("subject_set", 400, id=sid, hours_adj=-999))["error"]

        res = await do("subject_set", id=sid, hours=None, lab_hours=None, hours_adj=0, lab_adj=0)
        s = tm(res)
        assert s["hours"] is None and s["lab_hours"] is None
        assert s["plan"]["hours"] is None and s["plan"]["lab"] == [4, None] and s["plan"]["adj"] == 0


async def test_new_tunnel_address_updates_buttons_in_chats(env) -> None:
    """После перезапуска у туннеля новый адрес — меню в чате и кнопка у поля ввода сами ведут на него."""
    from aiogram.methods import SetChatMenuButton

    from bot import screens

    c: Client = env.client
    await onboard(c)
    screens.set_webapp_url("https://old.trycloudflare.com")
    try:
        await c.send("/start")
        user = await env.repo.get_user(777)
        msg = env.tg.chat(777)[user.panel_msg_id]
        assert msg.kb.inline_keyboard[0][0].web_app.url == "https://old.trycloudflare.com"

        screens.set_webapp_url("https://new.trycloudflare.com")
        env.tg.calls.clear()
        assert await env.dp["panel"].refresh_app_buttons(env.bot, "https://new.trycloudflare.com") == 1
        msg = env.tg.chat(777)[user.panel_msg_id]
        assert msg.kb.inline_keyboard[0][0].web_app.url == "https://new.trycloudflare.com"
        menu = [m for m in env.tg.calls if isinstance(m, SetChatMenuButton)]
        assert menu and menu[0].chat_id == 777 and menu[0].menu_button.web_app.url == "https://new.trycloudflare.com"
    finally:
        screens.set_webapp_url(None)
