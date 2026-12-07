"""Утренняя сводка, калькулятор стипендии и постоянный адрес приложения."""

from __future__ import annotations

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.digest import DIGEST_OFF, check_digests
from bot.logic import Overview
from bot.stipend import check_rules, compute, parse_rules
from bot.webapp import make_app
from tests.conftest import onboard
from tests.test_webapp import TOKEN, init_data

SCHEDULE = "Пн: матан, физ лр1\nСр: -, матан, англ\nЧт: физ, прог"


async def _ready(env, grades: dict[str, list[int]] | None = None):
    await onboard(env.client, no_okr=("Высшая", "Физика", "Программирование", "Английский"), schedule=SCHEDULE)
    user = await env.repo.get_user(777)
    subjects = {s.name: s for s in await env.repo.list_subjects(user.id, user.semester_id)}
    for name, values in (grades or {}).items():
        await env.repo.add_grades(user, subjects[name].id, values)
    return await env.repo.get_user(777), subjects


# ---------------------------------------------------------------- стипендия


async def test_stipend_levels_and_what_is_needed(env) -> None:
    grades = {"Высшая математика": [8, 8], "Физика": [6, 6], "Программирование": [7], "Английский язык": [9]}
    user, _ = await _ready(env, grades)
    st = compute(user, Overview(await env.repo.views(user)))
    assert st.avg == 7.5 and st.blocked is None
    assert (st.level.avg, st.level.coef, st.level.amount) == (6.0, 1.2, None)  # базовая не указана
    assert (st.next.avg, st.next.coef) == (8.0, 1.4)
    assert st.need == 2  # 4 предмета × 8 − 30 баллов
    assert st.hints[0].startswith("Физика — 1 × 8")  # 6, 6 → 6,67 округлится до 7

    user = await env.repo.update_user(777, stip_base=100.0)
    st = compute(user, Overview(await env.repo.views(user)))
    assert st.level.amount == 120.0 and st.next.amount == 140.0


async def test_stipend_blocked_by_low_mark(env) -> None:
    user, _ = await _ready(env, {"Высшая математика": [9], "Физика": [1, 2]})
    st = compute(user, Overview(await env.repo.views(user)))
    assert st.level is None and "Физика" in st.blocked


def test_stipend_rules_parsing() -> None:
    assert parse_rules("5:1;8:1.4;6:1,2") == [(5.0, 1.0), (6.0, 1.2), (8.0, 1.4)]
    assert parse_rules("мусор") is None and parse_rules(None) is None
    assert check_rules([["8", "1,4"], [5, 1]], 10) == [(5.0, 1.0), (8.0, 1.4)]
    for bad in ([], [[11, 1]], [[5, 0]], [["а", 1]], "5:1"):
        with pytest.raises(ValueError):
            check_rules(bad, 10)


async def test_stipend_settings_from_app(env) -> None:
    await _ready(env, {"Высшая математика": [8], "Физика": [7]})
    app = make_app(env.repo, TOKEN)
    auth = {"Authorization": "tma " + init_data()}
    async with TestClient(TestServer(app)) as http:

        async def do(op: str, expect: int = 200, **body):
            resp = await http.post("/api/do", headers=auth, json={"op": op, **body})
            data = await resp.json()
            assert resp.status == expect, data
            return data

        st = (await do("settings", stip_base="150,5", stip_rules=[[5, 1], [7, "1,5"]]))["state"]["stipend"]
        assert st["base"] == 150.5 and st["custom"] is True
        assert st["level"] == {"avg": 7.0, "coef": 1.5, "amount": 225.75} and st["next"] is None
        assert "больше нуля" in (await do("settings", 400, stip_base="-3"))["error"]
        assert "от 1 до 10" in (await do("settings", 400, stip_rules=[[12, 1]]))["error"]
        st = (await do("settings", stip_rules=None, stip_base=""))["state"]["stipend"]
        assert st["base"] is None and st["custom"] is False and st["rules"][0] == [5.0, 1.0]


# ---------------------------------------------------------------- утренняя сводка


async def test_morning_digest(env) -> None:
    user, subjects = await _ready(env)
    await env.repo.add_works(user, subjects["Физика"].id, "lab", [None, None])
    # Замена на четверг с аудиторией: вместо программирования — английский в 305.
    await env.repo.set_change(
        user, "2026-11-12", [(1, subjects["Физика"].id), (2, subjects["Английский язык"].id, "", "", 0, "305")]
    )
    env.clock.set_local(2026, 11, 12, 7, 10)
    assert await check_digests(env.bot, env.repo) == 0  # ещё рано
    env.clock.set_local(2026, 11, 12, 7, 31)
    assert await check_digests(env.bot, env.repo) == 1
    text = env.client.panel.text
    assert "Доброе утро! Чт 12.11" in text and "2 пары" in text
    assert "Английский язык" in text and "ауд. 305" in text and "замена" in text
    assert "Можно сдать сегодня" in text and "ЛР 1" in text
    assert await check_digests(env.bot, env.repo) == 0  # второй раз за утро — нет

    env.clock.set_local(2026, 11, 14, 8, 0)  # суббота — пар нет, ничего не шлём
    assert await check_digests(env.bot, env.repo) == 0

    env.clock.set_local(2026, 11, 16, 7, 45)
    assert await check_digests(env.bot, env.repo) == 1
    assert ("🔕 Не присылать утром", DIGEST_OFF) in env.client.panel.buttons()
    await env.client.press("Не присылать")
    assert (await env.repo.get_user(777)).digest_on is False
    env.clock.set_local(2026, 11, 18, 7, 45)
    assert await check_digests(env.bot, env.repo) == 0


async def test_digest_time_and_late_start(env) -> None:
    await _ready(env)
    await env.repo.update_user(777, digest_time="09:00")
    env.clock.set_local(2026, 11, 12, 8, 30)
    assert await check_digests(env.bot, env.repo) == 0
    env.clock.set_local(2026, 11, 16, 13, 0)  # бот был выключен всё утро — днём сводка уже не нужна
    assert await check_digests(env.bot, env.repo) == 0


async def test_digest_settings_and_preview_from_app(env) -> None:
    await _ready(env)
    app = make_app(env.repo, TOKEN, bot=env.bot)
    auth = {"Authorization": "tma " + init_data()}
    async with TestClient(TestServer(app)) as http:
        resp = await http.post("/api/do", headers=auth, json={"op": "settings", "digest_time": "6:45"})
        state = (await resp.json())["state"]
        assert state["settings"]["digest_time"] == "06:45" and state["settings"]["digest_on"] is True
        resp = await http.post("/api/do", headers=auth, json={"op": "digest_test"})
        assert resp.status == 200 and "Прислал" in (await resp.json())["notice"]
        assert "Доброе утро" in env.client.panel.text
        resp = await http.post("/api/do", headers=auth, json={"op": "settings", "digest_time": "утром"})
        assert resp.status == 400


async def test_room_from_changes_in_app(env) -> None:
    user, subjects = await _ready(env)
    await env.repo.set_change(user, "2026-11-11", [(2, subjects["Физика"].id, "", "", 0, "А-12")])
    app = make_app(env.repo, TOKEN)
    async with TestClient(TestServer(app)) as http:
        state = await (await http.get("/api/state", headers={"Authorization": "tma " + init_data()})).json()
        today = next(d for d in state["week"] if d["today"])
        assert [(s["name"], s["room"]) for s in today["slots"] if s["status"] == "changed"] == [("Физика", "А-12")]


async def test_page_is_compressed_and_cached(env) -> None:
    await _ready(env)
    app = make_app(env.repo, TOKEN)
    async with TestClient(TestServer(app)) as http:
        page = await http.get("/", headers={"Accept-Encoding": "gzip"})
        assert page.headers["Content-Encoding"] == "gzip" and "telegram-web-app.js" in await page.text()
        again = await http.get("/", headers={"If-None-Match": page.headers["ETag"]})
        assert again.status == 304
        auth = {"Authorization": "tma " + init_data(), "Accept-Encoding": "gzip"}
        state = await http.get("/api/state", headers=auth)
        assert state.headers.get("Content-Encoding") == "gzip" and (await state.json())["subjects"]


async def test_page_learns_new_tunnel_address(env, monkeypatch) -> None:
    from bot import screens

    await _ready(env)
    monkeypatch.setattr(screens, "WEBAPP_URL", "https://new123.app.lhr.life")
    app = make_app(env.repo, TOKEN)
    async with TestClient(TestServer(app)) as http:
        resp = await http.get("/api/where")
        assert resp.headers["X-App-Url"] == "https://new123.app.lhr.life"
        assert (await resp.json())["url"] == "https://new123.app.lhr.life"
        state = await http.get("/api/state", headers={"Authorization": "tma " + init_data()})
        assert state.headers["X-App-Url"] == "https://new123.app.lhr.life"


async def test_phone_app_without_telegram(env, monkeypatch) -> None:
    """Приложение с экрана «Домой»: личная ссылка с ключом, вход без Telegram, новая ссылка отменяет старую."""
    from bot import screens

    await _ready(env, {"Физика": [8]})
    monkeypatch.setattr(screens, "WEBAPP_URL", "https://steep-heron.example.com")
    app = make_app(env.repo, TOKEN, bot=env.bot)
    tma = {"Authorization": "tma " + init_data()}
    async with TestClient(TestServer(app)) as http:
        resp = await http.post("/api/do", headers=tma, json={"op": "phone_link"})
        assert resp.status == 200, await resp.text()
        text = env.client.panel.text
        assert "Safari" in text and "https://steep-heron.example.com/?key=" in text
        key = text.split("?key=")[1].split()[0]
        assert (await env.repo.get_user(777)).web_key != key  # в базе только хэш

        state = await http.get("/api/state", headers={"Authorization": "key " + key})
        assert state.status == 200 and (await state.json())["subjects"]
        bad = await http.get("/api/state", headers={"Authorization": "key nope"})
        assert bad.status == 401 and "устарела" in (await bad.json())["error"]

        await http.post("/api/do", headers=tma, json={"op": "phone_link"})  # новая ссылка — старая не работает
        assert (await http.get("/api/state", headers={"Authorization": "key " + key})).status == 401

        manifest = await (await http.get("/manifest.webmanifest")).json()
        assert manifest["display"] == "standalone" and "start_url" not in manifest
        icon = await http.get("/apple-touch-icon.png")
        assert (
            icon.status == 200
            and (await http.get("/icons/orb-512.png")).status == 200
            and (await icon.read()).startswith(b"\x89PNG")
        )


async def test_page_carries_chosen_icon(env, monkeypatch) -> None:
    """iPhone берёт значок из HTML при «На экран „Домой“» — страница по личной ссылке уже с выбранной иконкой."""
    from bot import screens

    await _ready(env)
    monkeypatch.setattr(screens, "WEBAPP_URL", "https://steep-heron.example.com")
    app = make_app(env.repo, TOKEN, bot=env.bot)
    tma = {"Authorization": "tma " + init_data()}
    async with TestClient(TestServer(app)) as http:
        await http.post("/api/do", headers=tma, json={"op": "phone_link"})
        key = env.client.panel.text.split("?key=")[1].split()[0]
        await http.post("/api/do", headers=tma, json={"op": "look", "look": {"icon": "sakura"}})
        html = await (await http.get("/?key=" + key)).text()
        assert 'href="/icons/sakura-180.png"' in html and "manifest.webmanifest?icon=sakura" in html
        plain = await (await http.get("/")).text()
        assert 'href="/icons/bars-180.png"' in plain
        assert 'href="/icons/star-180.png"' in await (await http.get("/?icon=star")).text()
        assert 'href="/icons/bars-180.png"' in await (await http.get("/?key=nope")).text()


async def test_phone_link_needs_stable_address(env, monkeypatch) -> None:
    from bot import screens

    await _ready(env)
    monkeypatch.setattr(screens, "WEBAPP_URL", "https://abc.app.lhr.life")
    app = make_app(env.repo, TOKEN, bot=env.bot)
    async with TestClient(TestServer(app)) as http:
        resp = await http.post("/api/do", headers={"Authorization": "tma " + init_data()}, json={"op": "phone_link"})
        assert resp.status == 400 and "постоянный адрес" in (await resp.json())["error"]


async def test_look_is_saved_and_cleaned(env) -> None:
    await _ready(env)
    app = make_app(env.repo, TOKEN)
    auth = {"Authorization": "tma " + init_data()}
    async with TestClient(TestServer(app)) as http:
        state = await (await http.get("/api/state", headers=auth)).json()
        assert state["look"] == {}
        look = {"mode": "black", "accent": "violet", "bg": "aurora", "hero": "glass", "font": "xxl", "evil": "<script>"}
        resp = await http.post("/api/do", headers=auth, json={"op": "look", "look": look})
        assert resp.status == 200
        state = (await resp.json())["state"]
        assert state["look"] == {"mode": "black", "accent": "violet", "bg": "aurora", "hero": "glass"}
        resp = await http.post("/api/do", headers=auth, json={"op": "look", "look": None})
        assert (await resp.json())["state"]["look"] == {}


async def test_hours_for_many_subjects_at_once(env) -> None:
    """Баг: часы сохранялись только у первого предмета — теперь все одним запросом."""
    user, subjects = await _ready(env)
    ids = [s.id for s in subjects.values()]
    app = make_app(env.repo, TOKEN)
    auth = {"Authorization": "tma " + init_data()}
    async with TestClient(TestServer(app)) as http:
        items = [{"id": sid, "hours": 40 + i * 10, "lab_hours": 8 if i == 1 else None} for i, sid in enumerate(ids)]
        resp = await http.post("/api/do", headers=auth, json={"op": "hours_many", "items": items})
        assert resp.status == 200, await resp.text()
        saved = {s["id"]: (s["hours"], s["lab_hours"]) for s in (await resp.json())["state"]["subjects"]}
        assert [saved[sid] for sid in ids] == [(40 + i * 10, 8 if i == 1 else None) for i in range(len(ids))]
        bad = await http.post("/api/do", headers=auth, json={"op": "hours_many", "items": [{"id": 99999, "hours": 5}]})
        assert bad.status == 400


def test_look_widgets_cleaned() -> None:
    from bot.look import clean

    assert clean({"widgets": ["next", "evil", "rooms", "next", 5]}) == {"widgets": ["next", "rooms"]}
    assert clean({"widgets": "next"}) == {}


def test_look_new_options_and_custom_colors() -> None:
    from bot.look import clean

    look = {"accent": "custom", "c1": "#FF00AA", "c2": "red", "bg": "stars", "card": "neon", "family": "rounded",
            "anim": "flip", "nav": "icons", "haptic": "off", "celebrate": "on", "card2": "x"}  # fmt: skip
    assert clean(look) == {"accent": "custom", "c1": "#ff00aa", "bg": "stars", "card": "neon", "family": "rounded",
                           "anim": "flip", "nav": "icons", "haptic": "off", "celebrate": "on"}  # fmt: skip


def test_look_saved_styles_and_icon() -> None:
    from bot.look import clean

    raw = {"icon": "orb", "saved": [{"n": "  Мой вайб ", "l": {"accent": "pink", "saved": [1], "widgets": ["next"], "evil": 1}},
                                    {"n": ""}, "мусор"] + [{"n": f"s{i}", "l": {}} for i in range(10)]}  # fmt: skip
    look = clean(raw)
    assert look["icon"] == "orb" and len(look["saved"]) == 6
    assert look["saved"][0] == {"n": "Мой вайб", "l": {"accent": "pink"}}
    assert clean({"icon": "../../etc"}) == {}


def test_look_live_backgrounds_and_photo() -> None:
    from bot.look import MAX_PHOTO, clean

    photo = "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQ=="
    look = clean(
        {"bg": "snow", "tilt": "off", "photo": photo, "saved": [{"n": "Фото", "l": {"bg": "photo", "photo": photo}}]}
    )
    assert look == {
        "bg": "snow",
        "tilt": "off",
        "photo": photo,
        "saved": [{"n": "Фото", "l": {"bg": "photo", "photo": photo}}],
    }
    for bad in (
        "data:image/png;base64,AAAA",
        "javascript:alert(1)",
        'data:image/jpeg;base64,AA")',
        photo + "A" * MAX_PHOTO,
        5,
    ):
        assert "photo" not in clean({"photo": bad})
    assert clean({"bg": "video"}) == {}


async def test_works_tracker_done(env) -> None:
    """Трекер: «сделал» отдельно от «зачтено»; зачёт сам ставит «сделал», снятие «сделал» снимает и зачёт."""
    user, subjects = await _ready(env)
    phys = subjects["Физика"]
    app = make_app(env.repo, TOKEN)
    tma = {"Authorization": "tma " + init_data()}

    def works(state):
        s = next(x for x in state["subjects"] if x["id"] == phys.id)
        return s["works"], {w["num"]: w for w in s["work_list"]}

    async with TestClient(TestServer(app)) as http:
        await http.post("/api/do", headers=tma, json={"op": "works_add", "id": phys.id, "kind": "prac", "count": 3})
        state = await (await http.get("/api/state", headers=tma)).json()
        total, ws = works(state)
        assert total == {"done": 0, "made": 0, "total": 3} and not ws[1]["done"]

        res = await (
            await http.post("/api/do", headers=tma, json={"op": "work_done", "wid": ws[1]["id"], "done": True})
        ).json()
        total, ws = works(res["state"])
        assert total["made"] == 1 and ws[1]["done"] and not ws[1]["passed"]

        res = await (
            await http.post("/api/do", headers=tma, json={"op": "work_status", "wid": ws[2]["id"], "status": "passed"})
        ).json()
        total, ws = works(res["state"])
        assert total == {"done": 1, "made": 2, "total": 3} and ws[2]["done"]

        await http.post("/api/do", headers=tma, json={"op": "work_status", "wid": ws[2]["id"], "status": "pending"})
        res = await (
            await http.post("/api/do", headers=tma, json={"op": "work_done", "wid": ws[1]["id"], "done": False})
        ).json()
        total, ws = works(res["state"])
        assert total == {"done": 0, "made": 1, "total": 3} and ws[2]["done"] and not ws[1]["done"]  # сделал, но не сдал

    work = await env.repo.get_work(user, ws[2]["id"])
    assert work.status_icon == "📝"
    await env.repo.set_work_status(user, work.id, "passed")
    await env.repo.set_work_done(user, work.id, False)
    work = await env.repo.get_work(user, work.id)
    assert not work.passed and not work.done and work.status_icon == "⏳"


async def test_bells_parse_without_saving(env) -> None:
    """«Вставить текстом» в звонках: сервер разбирает текст и ничего не сохраняет, пока не нажмёшь «Сохранить»."""
    await _ready(env)
    app = make_app(env.repo, TOKEN)
    tma = {"Authorization": "tma " + init_data()}
    async with TestClient(TestServer(app)) as http:
        res = await http.post(
            "/api/do",
            headers=tma,
            json={"op": "bells_parse", "text": "I пара 8:30-9:15, 9:20-10:05\nII пара 10:15-11:50"},
        )
        body = await res.json()
        assert body["data"]["bell_list"] == [
            {"a": "08:30", "b": "10:05", "x": "09:15", "y": "09:20"},
            {"a": "10:15", "b": "11:50", "x": None, "y": None},
        ]
        assert body["state"]["plan"]["custom_bells"] is False
        res = await http.post("/api/do", headers=tma, json={"op": "bells_parse", "text": "что-то непонятное"})
        assert res.status == 400 and "Не понял" in (await res.json())["error"]


def test_look_more_styles() -> None:
    """Новые палитры, шапки, карточки, фоны, шрифты, переходы и меню «Остров» сохраняются; выдуманное — нет."""
    from bot.look import clean

    look = {"mode": "tintdark", "bg": "synth", "hero": "brutal", "card": "pixel", "family": "pixel", "anim": "rise",
            "nav": "island"}  # fmt: skip
    assert clean(look) == look
    assert (
        clean({"mode": "cream", "bg": "notebook", "hero": "holo", "card": "clay", "family": "hand"})["bg"] == "notebook"
    )
    assert clean({"mode": "neon", "bg": "topo", "card": "glassy", "family": "comic", "nav": "dock"}) == {}


async def test_fonts_are_served(env) -> None:
    """Шрифты оформления отдаются со страницы и кэшируются надолго; все, что упомянуты на странице, — на месте."""
    import re

    from bot.webapp import PAGE

    names = set(re.findall(r"url\(/fonts/([a-z0-9-]+)\.woff2\)", PAGE.read_text(encoding="utf-8")))
    assert len(names) >= 8
    app = make_app(env.repo, TOKEN)
    async with TestClient(TestServer(app)) as http:
        for name in names:
            font = await http.get(f"/fonts/{name}.woff2")
            assert font.status == 200 and font.content_type == "font/woff2", name
            assert (await font.read()).startswith(b"wOF2") and "immutable" in font.headers["Cache-Control"]
        assert (await http.get("/fonts/nope.woff2")).status == 404
        assert (await http.get("/fonts/OFL.txt")).status == 404
