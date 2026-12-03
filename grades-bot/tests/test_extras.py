"""Утренняя сводка, калькулятор стипендии и постоянный адрес приложения."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.digest import DIGEST_OFF, check_digests
from bot.logic import Overview
from bot.proxy import last_url, publish, remember_url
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


# ---------------------------------------------------------------- постоянный адрес


async def test_publish_tunnel_address_to_worker(tmp_path: Path) -> None:
    got = []

    async def handler(request: web.Request) -> web.Response:
        if request.headers.get("X-Secret") != "s3cret":
            return web.Response(status=403)
        got.append((await request.json())["url"])
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_post("/__set", handler)
    async with TestServer(app) as server:
        base = str(server.make_url("")).rstrip("/")
        assert await publish(base, "s3cret", "https://a-b.trycloudflare.com")
        assert got == ["https://a-b.trycloudflare.com"]
        assert not await publish(base, "wrong", "https://x.trycloudflare.com")

    assert last_url(tmp_path) is None
    remember_url(tmp_path, "https://grades.me.workers.dev")
    assert last_url(tmp_path) == "https://grades.me.workers.dev"


def test_app_responses_are_marked(env) -> None:
    app = make_app(env.repo, TOKEN)
    assert app.on_response_prepare  # X-Grades-Bot: worker отличает ответ бота от мёртвого туннеля


WORKER_TEST = r"""
import worker from "%s";
const store = new Map();
const env = { SECRET: "k", URLS: { get: async (k) => store.get(k) ?? null, put: async (k, v) => store.set(k, v) } };
const seen = [];
let mode = "ok";
globalThis.fetch = async (url, init) => {
  seen.push([url, init.method, init.headers.get("x-test")]);
  if (mode === "dead") return new Response("1033", { status: 530 });
  return new Response("hi", { status: 200, headers: { "x-grades-bot": "1" } });
};
const call = (path, init) => worker.fetch(new Request("https://grades.me.workers.dev" + path, init), env);
const out = {};
out.empty = (await call("/")).status;
out.emptyApi = await (await call("/api/state")).json();
out.forbidden = (await call("/__set", { method: "POST", body: JSON.stringify({ url: "https://a.trycloudflare.com" }) })).status;
out.bad = (await call("/__set", { method: "POST", headers: { "x-secret": "k" }, body: JSON.stringify({ url: "javascript:1" }) })).status;
out.set = (await call("/__set", { method: "POST", headers: { "x-secret": "k" }, body: JSON.stringify({ url: "https://a.trycloudflare.com/" }) })).status;
const r = await call("/api/do?x=1", { method: "POST", headers: { "x-test": "yes" }, body: "{}" });
out.proxied = [r.status, await r.text()];
mode = "dead";
out.dead = (await call("/")).status;
out.seen = seen;
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")
def test_cloudflare_worker(tmp_path: Path) -> None:
    worker = Path(__file__).parent.parent / "cloudflare" / "worker.js"
    script = tmp_path / "t.mjs"
    script.write_text(WORKER_TEST % worker.as_uri(), encoding="utf-8")
    out = json.loads(subprocess.run(["node", str(script)], capture_output=True, text=True, check=True).stdout)
    assert out["empty"] == 503 and "перезапускается" in out["emptyApi"]["error"]
    assert out["forbidden"] == 403 and out["bad"] == 400 and out["set"] == 200
    assert out["proxied"] == [200, "hi"]
    assert out["seen"][0] == ["https://a.trycloudflare.com/api/do?x=1", "POST", "yes"]
    assert out["dead"] == 503
