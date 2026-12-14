"""Вопросы по странице, «это» в занятии и версии одного знания.

Модель не вызывается. Число, которого нет на странице, в вопрос не попадает.
"""

from __future__ import annotations

import json
import re
import uuid

from uchenik.paths import data_dir

_NUMBER = re.compile(r"(\d+(?:[.,]\d+)?)")
_EXCEPT = re.compile(r"кроме\s+([^.]{1,80})", re.IGNORECASE)


def questions_for_page(page: dict) -> dict:
    number = page.get("number")
    if page.get("damaged"):
        return {"page": number, "status": "gap", "questions": [], "reason": "Страница повреждена."}
    if not page.get("read", True):
        return {"page": number, "status": "gap", "questions": [], "reason": "Страница не прочитана."}
    text = str(page.get("text") or "")
    questions = []
    for match in _NUMBER.finditer(text):
        questions.append(
            {
                "page": number,
                "ask": f"Какое число стоит в тексте страницы {number}?",
                "value": match.group(1),
                "from_page": True,
            }
        )
    for match in _EXCEPT.finditer(text):
        questions.append(
            {
                "page": number,
                "ask": f"Какое исключение на странице {number}?",
                "value": match.group(1).strip(),
                "from_page": True,
            }
        )
    return {"page": number, "status": "ready", "questions": questions, "reason": ""}


class Sitting:
    """Одно занятие: фраза, экран и длинная мысль не сливаются. Пометка ученика остаётся."""

    def __init__(self) -> None:
        self.note = ""
        self.last_phrase = ""
        self.bindings: list[dict] = []

    def mark(self, note: str) -> None:
        self.note = note.strip()

    def point(self, utterance: str, *, screen: str = "") -> dict:
        text = " ".join(utterance.split())
        correction = text.lower().startswith("нет,") or text.lower().startswith("поправка")
        long_thought = len(text) > 80 or text.count(".") > 1
        if long_thought and not correction:
            kind, target = "thought", text
        elif "это" in text.lower() and screen:
            kind, target = "screen", screen.strip()
        elif "это" in text.lower() and self.last_phrase:
            kind, target = "phrase", self.last_phrase
        else:
            kind, target = "phrase", text
            self.last_phrase = text
        self.bindings.append({"kind": kind, "target": target, "utterance": text, "note": self.note, "correction": correction})
        return self.bindings[-1]


def _book_path():
    return data_dir() / "knowledge-positions.json"


def _load() -> list[dict]:
    path = _book_path()
    if not path.is_file():
        return []
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return found if isinstance(found, list) else []


def _save(items: list[dict]) -> None:
    path = _book_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


def add_position(title: str, text: str, source: str) -> dict:
    items = _load()
    same = [item for item in items if item["title"] == title]
    if any(item["text"] == text and item["source"] == source for item in same):
        kept = next(item for item in same if item["text"] == text and item["source"] == source)
        kept["duplicate"] = True
        _save(items)
        return kept
    version = 1 + max((item["version"] for item in same), default=0)
    conflict = any(item["text"] != text for item in same)
    row = {
        "id": str(uuid.uuid4()),
        "title": title[:180],
        "text": text,
        "source": source[:300],
        "version": version,
        "conflict": conflict,
        "duplicate": False,
    }
    for item in same:
        item["conflict"] = item["text"] != text
    items.append(row)
    _save(items)
    return row


def read_position(title: str, version: int) -> dict | None:
    for item in _load():
        if item["title"] == title and item["version"] == version:
            return {"title": item["title"], "text": item["text"], "source": item["source"], "version": item["version"]}
    return None
