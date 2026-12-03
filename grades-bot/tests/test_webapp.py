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
    assert "telegram-web-app.js" in html and "--tg-theme-button-color" in html
    assert "/api/state" in html and "Authorization" in html


async def test_api_state_and_grades(env) -> None:
    c: Client = env.client
    await onboard(c, hours="72 54/16 - 36", schedule="Пн: матан, физ лр1\nСр: -, матан, англ\nЧт: физ")
    app = make_app(env.repo, TOKEN)
    async with TestClient(TestServer(app)) as http:
        page = await http.get("/")
        assert page.status == 200 and "Мой семестр" in await page.text()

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
