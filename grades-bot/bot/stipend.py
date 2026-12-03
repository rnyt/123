"""Калькулятор стипендии: от среднего балла — уровень, коэффициент и сумма.

Правила в колледжах разные, поэтому всё настраивается: базовая стипендия (руб) и пороги
«средний балл → коэффициент». По умолчанию — примерные пороги для 10-балльной шкалы
(5 → базовая, 6 → ×1,2, 8 → ×1,4, 9 → ×1,6); их стоит сверить со своим колледжем.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .logic import Overview, display_name, fmt_num

DEFAULT_RULES: dict[int, list[tuple[float, float]]] = {
    10: [(5.0, 1.0), (6.0, 1.2), (8.0, 1.4), (9.0, 1.6)],
    5: [(4.0, 1.0), (4.5, 1.25), (5.0, 1.5)],
}
MAX_RULES = 8
MAX_BASE = 10_000_000


def default_rules(scale: int) -> list[tuple[float, float]]:
    return list(DEFAULT_RULES.get(scale, DEFAULT_RULES[10]))


def parse_rules(text: str | None) -> list[tuple[float, float]] | None:
    """«5:1;6:1.2;8:1.4» → [(5.0, 1.0), …]. None — пусто или не разобрать."""
    if not text:
        return None
    rules = []
    for part in text.split(";"):
        if not part.strip():
            continue
        try:
            avg, coef = (float(x.strip().replace(",", ".")) for x in part.split(":"))
        except ValueError:
            return None
        rules.append((avg, coef))
    return sorted(rules) or None


def format_rules(rules: list[tuple[float, float]]) -> str:
    return ";".join(f"{fmt(a)}:{fmt(c)}" for a, c in sorted(rules))


def fmt(value: float) -> str:
    return f"{value:g}"


def nice(value: float) -> str:
    """1.2 → «1,2», 156.0 → «156», 187.25 → «187,25»."""
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def check_rules(raw: object, scale: int) -> list[tuple[float, float]]:
    """Пороги из приложения: [[средний, коэффициент], …]. ValueError с понятным текстом."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("Добавь хотя бы один порог")
    if len(raw) > MAX_RULES:
        raise ValueError(f"Не больше {MAX_RULES} порогов")
    rules: dict[float, float] = {}
    for item in raw:
        try:
            avg, coef = (float(str(x).replace(",", ".")) for x in item)
        except (TypeError, ValueError):
            raise ValueError("Средний и коэффициент — числа, например 8 и 1,4") from None
        if not 1 <= avg <= scale:
            raise ValueError(f"Средний балл в пороге — от 1 до {scale}")
        if not 0 < coef <= 10:
            raise ValueError("Коэффициент — больше 0 и не больше 10")
        rules[round(avg, 2)] = round(coef, 3)
    return sorted(rules.items())


def rules_of(user) -> list[tuple[float, float]]:
    return parse_rules(user.stip_rules) or default_rules(user.scale)


@dataclass
class Level:
    avg: float  # с какого среднего
    coef: float
    amount: float | None  # сумма, если указана базовая

    def as_dict(self) -> dict:
        return {"avg": self.avg, "coef": self.coef, "amount": self.amount}


@dataclass
class Stipend:
    avg: float | None
    base: float | None
    rules: list[tuple[float, float]]
    custom: bool
    level: Level | None = None  # текущий уровень; None — стипендии нет
    next: Level | None = None  # следующий порог
    need: int | None = None  # сколько баллов отметок добрать до следующего порога
    hints: list[str] = field(default_factory=list)  # где проще добрать
    blocked: str | None = None  # почему не будет совсем (долги, отметки ниже проходной)

    def as_dict(self) -> dict:
        return {
            "avg": self.avg,
            "base": self.base,
            "rules": [[a, c] for a, c in self.rules],
            "custom": self.custom,
            "level": self.level.as_dict() if self.level else None,
            "next": self.next.as_dict() if self.next else None,
            "need": self.need,
            "hints": self.hints,
            "blocked": self.blocked,
        }


def _amount(base: float | None, coef: float) -> float | None:
    return round(base * coef, 2) if base else None


def compute(user, ov: Overview) -> Stipend:
    rules = rules_of(user)
    result = Stipend(avg=ov.avg, base=user.stip_base, rules=rules, custom=bool(parse_rules(user.stip_rules)))
    marks = ov.marks
    if not marks or ov.avg is None:
        return result
    low = [v for v in ov.views if v.mark is not None and v.mark < user.pass_mark]
    if ov.debts or low:
        names = [display_name(v.label) for v in (ov.debts or low)[:3]]
        result.blocked = "Есть долги или отметки ниже проходной: " + ", ".join(names)
    avg = ov.avg + 1e-9
    reached = [(a, c) for a, c in rules if avg >= a]
    if reached and not result.blocked:
        a, c = reached[-1]
        result.level = Level(a, c, _amount(user.stip_base, c))
    upcoming = [(a, c) for a, c in rules if avg < a]
    if upcoming:
        a, c = upcoming[0]
        result.next = Level(a, c, _amount(user.stip_base, c))
        result.need = max(1, math.ceil(a * len(marks) - sum(marks) - 1e-9))
        result.hints = _hints(ov, user.scale)
    return result


def _hints(ov: Overview, scale: int, limit: int = 3) -> list[str]:
    """Предметы, где отметку поднять проще всего: ещё не закрыты и ближе всего к следующей отметке."""
    options = []
    for v in ov.views:
        if v.mark is None or v.mark >= scale or v.is_practice:
            continue
        if v.has_session and v.final is not None and v.final.done:
            continue  # экзамен или зачёт уже сдан — отметку не поднять
        exact = v.semester_exact
        goal = v.goal
        text = display_name(v.label)
        count = 99
        if goal is not None and goal.options:
            grade, count = goal.options[0]
            text += f" — {count} × {grade} до {goal.target}"
        else:
            text += f" — сейчас {v.mark}"
            if exact is not None and exact % 1:
                text += f" ({fmt_num(exact)})"
        # Сначала — где хватит меньше оценок, при равенстве — где отметка ниже (хорошую получить проще).
        options.append(((count, v.mark), text))
    return [text for _, text in sorted(options)[:limit]]


def stipend_line(user, ov: Overview) -> str | None:
    """Короткая строка для чата: «🎓 Стипендия: ×1,2 · 156 руб»."""
    s = compute(user, ov)
    if s.avg is None:
        return None
    if s.blocked:
        return "🎓 Стипендия: пока нет — " + s.blocked[0].lower() + s.blocked[1:]
    if s.level is None:
        return None
    text = f"🎓 Стипендия: ×{nice(s.level.coef)}"
    if s.level.amount:
        text += f" · {nice(s.level.amount)} руб"
    return text
