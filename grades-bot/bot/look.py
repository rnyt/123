"""Оформление приложения: тема, цвет, фон, шапка, скругления, шрифт, анимации.

Хранится у пользователя одной строкой JSON — одно и то же оформление в Telegram и на экране «Домой».
Неизвестные ключи и значения отбрасываются: страница подставит свои по умолчанию.
"""

from __future__ import annotations

import json
import re

# Иконки приложения на экране «Домой» (bot/webapp/icons/<имя>-180.png и -512.png).
ICONS = (
    "bars",
    "ring",
    "star",
    "book",
    "cap",
    "neon",
    "check",
    "sakura",
    "bolt",
    "planet",
    "mono",
    "orb",
    "paper",
    "sunset",
)
MAX_SAVED = 6  # своих стилей

OPTIONS: dict[str, tuple[str, ...]] = {
    "mode": ("tg", "auto", "light", "dark", "black", "cream", "navy", "mocha", "tint", "tintdark"),
    "accent": (
        "tg", "blue", "violet", "pink", "red", "orange", "amber", "green", "teal", "mint", "graphite",
        "indigo", "cyan", "lime", "coral", "rose", "gold", "custom",
    ),
    "bg": (
        "glow", "aurora", "mesh", "dots", "stars", "bubbles", "waves", "grid", "plain",
        "notebook", "grain", "rings",
        "particles", "fireflies", "snow", "liquid", "matrix", "rain", "petals", "warp", "synth", "photo",
    ),
    "hero": ("gradient", "glass", "minimal", "holo", "mesh", "neon", "brutal", "paper"),
    "card": ("flat", "glass", "outline", "raised", "neon", "clay", "soft", "brutal", "paper", "holo", "pixel"),
    "radius": ("round", "normal", "sharp"),
    "font": ("s", "m", "l"),
    "family": ("system", "rounded", "serif", "mono", "hand", "wide", "pixel"),
    "motion": ("full", "less", "off"),
    "anim": ("slide", "fade", "zoom", "bounce", "flip", "blur", "rise"),
    "density": ("normal", "compact"),
    "nav": ("float", "bar", "icons", "island"),
    "haptic": ("on", "off"),
    "celebrate": ("on", "off"),
    "tilt": ("on", "off"),
    "icon": ICONS,
}  # fmt: skip
COLORS = ("c1", "c2")  # свой цвет: два оттенка перелива
HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
# Фото на фон — крошечная JPEG-картинка (страница сама её размывает), поэтому хранится прямо в оформлении.
PHOTO = re.compile(r"^data:image/jpeg;base64,[A-Za-z0-9+/]+=*$")
MAX_PHOTO = 16000


# Виджеты главной: какие показывать и в каком порядке.
WIDGETS = (
    "next", "rooms", "today", "tomorrow", "week", "countdown", "stipend", "marks", "tracker", "works", "attention", "best",
)  # fmt: skip
MAX_WIDGETS = len(WIDGETS)


def clean(raw: object) -> dict:
    """Только известные ключи с допустимыми значениями."""
    if not isinstance(raw, dict):
        return {}
    look: dict = {k: v for k, v in raw.items() if k in OPTIONS and isinstance(v, str) and v in OPTIONS[k]}
    for key in COLORS:
        value = raw.get(key)
        if isinstance(value, str) and HEX.match(value):
            look[key] = value.lower()
    photo = raw.get("photo")
    if isinstance(photo, str) and len(photo) <= MAX_PHOTO and PHOTO.match(photo):
        look["photo"] = photo
    saved = raw.get("saved")
    if isinstance(saved, list):  # свои стили: [{"n": название, "l": {оформление}}]
        good = [x for x in saved if isinstance(x, dict) and isinstance(x.get("n"), str) and x["n"].strip()]
        look["saved"] = [{"n": x["n"].strip()[:24], "l": _style(x.get("l"))} for x in good[:MAX_SAVED]]
    widgets = raw.get("widgets")
    if isinstance(widgets, list):
        seen = list(dict.fromkeys(w for w in widgets if isinstance(w, str) and w in WIDGETS))
        look["widgets"] = seen[:MAX_WIDGETS]
    return look


def _style(raw: object) -> dict:
    """Сохранённый стиль — только оформление (без виджетов и других стилей)."""
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in clean({k: v for k, v in raw.items() if k not in ("saved", "widgets")}).items()}


def load(text: str | None) -> dict:
    try:
        return clean(json.loads(text)) if text else {}
    except ValueError:
        return {}


def dump(look: dict) -> str | None:
    return json.dumps(look, separators=(",", ":"), sort_keys=True) if look else None
