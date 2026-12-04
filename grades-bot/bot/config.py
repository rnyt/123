"""Настройки бота: переменные окружения и (необязательно) файл .env."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent

TOKEN_HELP = (
    "Не задан BOT_TOKEN.\n"
    "1) Создай бота у @BotFather в Telegram (команда /newbot) и скопируй токен.\n"
    "2) Впиши его в файл .env рядом с app.py строкой BOT_TOKEN=1234567890:AAH...\n"
    "   (на хостинге: Files → .env; на компьютере можно просто запустить start.bat или ./start.sh —\n"
    "   бот сам спросит токен и создаст .env).\n"
    "3) Запусти бота снова."
)


def load_dotenv(path: str | os.PathLike[str]) -> None:
    """Мини-загрузчик .env: строки KEY=VALUE, комментарии через #.

    Уже заданные переменные окружения не перезаписываются.
    """
    file = Path(path)
    if not file.is_file():
        return
    for raw in file.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if key:
            os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Config:
    bot_token: str
    db_path: str = str(PROJECT_DIR / "data" / "grades.db")
    default_tz: str = "Europe/Minsk"
    allowed_users: frozenset[int] = frozenset()
    owner: str = "ztpst"
    proxy: str | None = None
    api_url: str | None = None
    log_level: str = "INFO"
    reminder_check_seconds: int = 60
    webapp_url: str | None = None  # https://… — адрес Mini App; "auto" — бесплатный туннель Cloudflare
    webapp_host: str = "0.0.0.0"
    webapp_port: int | None = None  # где слушает встроенный веб-сервер; None — не запускать
    tunnel: str = "lhr"  # для WEBAPP_URL=auto: lhr — localhost.run (работает в Беларуси), cloudflare — trycloudflare


TOKEN_RE = re.compile(r"\d+:[A-Za-z0-9_-]+")


def ask_token(env_file: Path = PROJECT_DIR / ".env") -> str:
    """Первый запуск без .env: спросить токен и сохранить его (только на этом компьютере)."""
    print("Токен бота ещё не задан. Его выдаёт @BotFather в Telegram (команда /newbot).")
    try:
        token = input("Вставь токен и нажми Enter: ").strip()
    except (EOFError, KeyboardInterrupt):
        return ""
    if not TOKEN_RE.fullmatch(token):
        print("Это не похоже на токен (нужно вида 1234567890:AAH...).")
        return ""
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.is_file() else []
    lines = [line for line in lines if not line.strip().startswith("BOT_TOKEN=")]
    lines.insert(0, f"BOT_TOKEN={token}")
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Сохранил в {env_file} — в следующий раз спрашивать не буду.")
    os.environ["BOT_TOKEN"] = token
    return token


def _resolve_path(value: str) -> str:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = PROJECT_DIR / path
    return str(path)


def load_config() -> Config:
    load_dotenv(Path.cwd() / ".env")
    load_dotenv(PROJECT_DIR / ".env")

    token = os.getenv("BOT_TOKEN", "").strip()
    if not token and sys.stdin.isatty():
        token = ask_token()
    if not token:
        raise SystemExit(TOKEN_HELP)
    if not TOKEN_RE.fullmatch(token):
        raise SystemExit(
            "BOT_TOKEN выглядит неправильно: он должен быть вида 1234567890:AAH... (его выдаёт @BotFather)."
        )

    allowed = frozenset(int(part) for part in re.split(r"[,;\s]+", os.getenv("ALLOWED_USERS", "")) if part.isdigit())
    try:
        check_every = max(15, int(os.getenv("REMINDER_CHECK_SECONDS", "60")))
    except ValueError:
        check_every = 60

    webapp_url = os.getenv("WEBAPP_URL", "").strip().rstrip("/") or None
    if webapp_url and webapp_url.lower() == "auto":
        webapp_url = "auto"
    elif webapp_url and "://" not in webapp_url and "." in webapp_url:
        webapp_url = "https://" + webapp_url  # вставили адрес без https:// — допишем сами
    if webapp_url and webapp_url != "auto" and not webapp_url.startswith("https://"):
        raise SystemExit(
            "WEBAPP_URL должен начинаться с https:// (Telegram открывает Mini App только по HTTPS) "
            "или быть auto — тогда бот сам сделает бесплатный адрес через Cloudflare."
        )
    # Свой адрес хостинга (например, Public URL на fps.ms) ведёт на порт сервера — SERVER_PORT в Pterodactyl.
    hosting_port = os.getenv("PORT") or (os.getenv("SERVER_PORT") if webapp_url != "auto" else None)
    own_port = os.getenv("WEBAPP_PORT", "").strip()
    if own_port == "8080" and webapp_url != "auto" and os.getenv("SERVER_PORT"):
        own_port = ""  # 8080 из шаблона .env, а Public URL хостинга ведёт на порт сервера
    port_text = (own_port or (hosting_port if webapp_url else "") or "").strip()
    webapp_port = (int(port_text) if port_text.isdigit() else 8080) if webapp_url else None

    return Config(
        bot_token=token,
        db_path=_resolve_path(os.getenv("DB_PATH", "data/grades.db")),
        default_tz=os.getenv("DEFAULT_TZ", "Europe/Minsk").strip() or "Europe/Minsk",
        allowed_users=allowed,
        owner=os.getenv("OWNER", "ztpst").strip().lstrip("@") or "ztpst",
        proxy=os.getenv("PROXY_URL", "").strip() or None,
        api_url=os.getenv("TELEGRAM_API_URL", "").strip().rstrip("/") or None,
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        reminder_check_seconds=check_every,
        webapp_url=webapp_url,
        webapp_host=os.getenv("WEBAPP_HOST", "").strip() or ("127.0.0.1" if webapp_url == "auto" else "0.0.0.0"),
        webapp_port=webapp_port,
        tunnel="cloudflare" if os.getenv("TUNNEL", "").strip().lower() in ("cloudflare", "cf") else "lhr",
    )
