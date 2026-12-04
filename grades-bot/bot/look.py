"""Оформление приложения: тема, цвет, фон, шапка, скругления, шрифт, анимации.

Хранится у пользователя одной строкой JSON — одно и то же оформление в Telegram и на экране «Домой».
Неизвестные ключи и значения отбрасываются: страница подставит свои по умолчанию.
"""

from __future__ import annotations

import json

OPTIONS: dict[str, tuple[str, ...]] = {
    "mode": ("tg", "auto", "light", "dark", "black"),
    "accent": ("tg", "blue", "violet", "pink", "red", "orange", "amber", "green", "teal", "mint", "graphite"),
    "bg": ("glow", "aurora", "mesh", "dots", "plain"),
    "hero": ("gradient", "glass", "minimal"),
    "radius": ("round", "normal", "sharp"),
    "font": ("s", "m", "l"),
    "motion": ("full", "less", "off"),
    "density": ("normal", "compact"),
}


def clean(raw: object) -> dict[str, str]:
    """Только известные ключи с допустимыми значениями."""
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if k in OPTIONS and isinstance(v, str) and v in OPTIONS[k]}


def load(text: str | None) -> dict[str, str]:
    try:
        return clean(json.loads(text)) if text else {}
    except ValueError:
        return {}


def dump(look: dict[str, str]) -> str | None:
    return json.dumps(look, separators=(",", ":"), sort_keys=True) if look else None
