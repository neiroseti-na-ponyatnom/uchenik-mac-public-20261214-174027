"""Критерии практики из текста метода, без ответов публичной фикстуры.

Сюда не кладутся номера карточек, ожидаемые статусы и золотые ответы.
Исполнитель получает только этот список проверок.
"""

from __future__ import annotations

import re

# Слово в шаге → поле записи. Не список карточек.
_FIELDS = (
    ("заголов", "title", "заголовок"),
    ("источ", "source", "источник"),
    ("тезис", "thesis", "тезис"),
    ("дат", "date", "дата"),
    ("подпис", "signature", "подпись"),
    ("имя", "name", "имя"),
    ("номер", "number", "номер"),
)

_MARK = re.compile(r"«([^»]{2,80})»")


def compile_method(steps: list[str], criteria: list[str], conditions: list[str], limitations: list[str]) -> dict | None:
    """Собрать исполнимые проверки. Если метод не про записи — None, практика блокируется."""
    criteria_blob = " ".join(criteria).lower()
    condition_blob = " ".join(conditions).lower()
    limit_blob = " ".join(limitations).lower()
    checks: list[dict] = []
    seen: set[str] = set()
    for step in steps:
        low = step.lower()
        found = None
        for needle, field, label in _FIELDS:
            if needle in low:
                found = (field, label)
                break
        if not found:
            continue
        field, label = found
        if field in seen:
            continue
        seen.add(field)
        if field == "thesis" and ("один" in low or "один основн" in criteria_blob):
            checks.append({"field": field, "op": "count_eq", "value": 1, "label": label})
        elif field == "source":
            checks.append({"field": field, "op": "source", "label": label})
        else:
            checks.append({"field": field, "op": "nonempty", "label": label})
    if len(checks) < 2:
        return None
    marks = []
    for mark in _MARK.findall(" ".join(conditions)):
        if any(word in mark.lower() for word in ("ключ", "парол", "секрет", "cookie")):
            continue
        marks.append(mark.strip())
    hypothesis = "гипотез" in condition_blob
    return {
        "checks": checks,
        "hypothesis_mark": marks[0] if marks else "",
        "hypothesis_types": ["гипотеза", "hypothesis"] if hypothesis else [],
        "forbid_publish": True,
        "do_not_invent": ["source", "signature"] if ("догадк" in criteria_blob or "выдум" in criteria_blob or "не заполн" in criteria_blob or "выдум" in limit_blob) else ["source"],
    }
