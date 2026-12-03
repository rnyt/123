// Постоянный адрес для Mini App бота с оценками (Cloudflare Workers, бесплатно).
//
// Бот на хостинге поднимает туннель trycloudflare.com, и его адрес меняется при каждом перезапуске.
// Этот Worker живёт на постоянном адресе вида https://grades.<имя>.workers.dev и пересылает
// запросы на текущий адрес туннеля. Новый адрес бот сам присылает сюда после каждого запуска.
//
// Нужно (см. README → «Постоянный адрес приложения»):
//   * KV-хранилище, привязанное к Worker под именем URLS;
//   * секрет SECRET — любая длинная строка, та же, что APP_PROXY_SECRET в .env бота.

const WAIT_HTML = `<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="6">
<title>Оценки</title><style>
:root{color-scheme:light dark}body{margin:0;min-height:100vh;display:grid;place-items:center;
font:16px/1.5 -apple-system,system-ui,sans-serif;background:var(--tg-theme-bg-color,#fff);color:var(--tg-theme-text-color,#222);text-align:center}
@media (prefers-color-scheme:dark){body{background:#17212b;color:#f5f5f5}}
.s{width:42px;height:42px;margin:0 auto 18px;border-radius:50%;border:4px solid #3e6fd833;border-top-color:#3e6fd8;animation:r 1s linear infinite}
@keyframes r{to{transform:rotate(360deg)}}p{opacity:.65;margin:6px 24px}</style></head>
<body><div><div class="s"></div><b>Бот перезапускается</b><p>Приложение откроется само через минуту</p></div></body></html>`;

const ADDRESS = /^https:\/\/[a-z0-9.-]+(:\d+)?$/i;

function wait(path) {
  if (path.startsWith("/api/")) {
    return new Response(JSON.stringify({ error: "Бот перезапускается — попробуй через минуту" }), {
      status: 503,
      headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
    });
  }
  return new Response(WAIT_HTML, {
    status: 503,
    headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store", "retry-after": "6" },
  });
}

async function setTarget(request, env) {
  if (!env.SECRET || request.headers.get("x-secret") !== env.SECRET) {
    return new Response("forbidden", { status: 403 });
  }
  let body = {};
  try {
    body = await request.json();
  } catch (e) {}
  const target = String(body.url || "").replace(/\/+$/, "");
  if (!ADDRESS.test(target)) return new Response("bad url", { status: 400 });
  await env.URLS.put("target", target);
  return new Response(JSON.stringify({ ok: true }), { headers: { "content-type": "application/json" } });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/__set") {
      return request.method === "POST" ? setTarget(request, env) : new Response("method", { status: 405 });
    }
    const target = await env.URLS.get("target");
    if (!target) return wait(url.pathname);
    const headers = new Headers(request.headers);
    headers.delete("host");
    const init = { method: request.method, headers, redirect: "manual" };
    if (!["GET", "HEAD"].includes(request.method)) init.body = request.body;
    let response;
    try {
      response = await fetch(target + url.pathname + url.search, init);
    } catch (e) {
      return wait(url.pathname);
    }
    // 530/502/1033 — туннель уже не тот (бот перезапустился, а новый адрес ещё не дошёл).
    if ([502, 503, 504, 530].includes(response.status) && !response.headers.get("x-grades-bot")) {
      return wait(url.pathname);
    }
    return response;
  },
};
