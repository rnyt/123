"""Приложение без Telegram: личная ссылка с ключом → вход с экрана «Домой» на телефоне.

В базе хранится только хэш ключа. Новая ссылка отменяет старую.
"""

from __future__ import annotations

import hashlib
import secrets

PREFIX = "key "
TEMPORARY = ("lhr.life", "lhr.pro", "trycloudflare.com")  # адрес туннеля меняется — ссылка бы протухла


def new_key() -> str:
    return secrets.token_urlsafe(24)


def key_hash(key: str) -> str:
    return hashlib.sha256(key.strip().encode()).hexdigest()


def stable(url: str | None) -> bool:
    return bool(url) and not any(host in url for host in TEMPORARY)


def phone_text(link: str) -> str:
    return (
        "📲 <b>Приложение на экран «Домой»</b>\n\n"
        f"Твоя личная ссылка (никому не пересылай — по ней видны твои оценки):\n{link}\n\n"
        "<b>iPhone:</b>\n"
        "1. Нажми и удерживай ссылку → «Скопировать».\n"
        "2. Открой <b>Safari</b>, вставь ссылку в адресную строку.\n"
        "3. Внизу «Поделиться» (квадрат со стрелкой) → «На экран „Домой“» → «Добавить».\n\n"
        "<b>Android:</b> открой ссылку в Chrome → меню ⋮ → «Добавить на главный экран».\n\n"
        "Готово: иконка «Оценки» откроет приложение сразу, без Telegram. Напоминания и сводка "
        "по-прежнему приходят сюда, в чат. Если ссылка попала к кому-то — сделай новую, старая перестанет работать."
    )
