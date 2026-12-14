"""Команда «вот это сохрани» и сравнение фраз. Без модели."""

from __future__ import annotations

import re
from difflib import SequenceMatcher

_SPACE = re.compile(r"[^\w]+", re.UNICODE)
_FILLERS = {"пожалуйста", "ученик", "сейчас", "ну", "а", "слушай"}
_COMMANDS = {
    ("вот", "это", "сохрани"),
    ("сохрани", "вот", "это"),
    ("сохрани", "это"),
}


def normalize(text: str) -> str:
    cleaned = (text or "").lower().replace("ё", "е")
    return " ".join(_SPACE.sub(" ", cleaned).split())


def words(text: str) -> set[str]:
    return {word for word in normalize(text).split() if len(word) >= 2}


def is_save_command(text: str) -> bool:
    tokens = [token for token in normalize(text).split() if token not in _FILLERS]
    return tuple(tokens) in _COMMANDS


def similar(left: str, right: str) -> float:
    a = normalize(left)
    b = normalize(right)
    if not a or not b:
        return 0.0
    if a == b or a in b or b in a:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def relate(new_text: str, old_text: str) -> str:
    """duplicate / repeat / revision / alongside / separate. Противоречие без чтения смысла не ставим."""
    if normalize(new_text) == normalize(old_text):
        return "duplicate"
    new_words = words(new_text)
    old_words = words(old_text)
    if not new_words or not old_words:
        return "separate"
    if new_words == old_words or new_words <= old_words:
        return "repeat"
    extra_words = len(new_words) >= len(old_words) + 2
    extra_text = len(new_text.strip()) >= len(old_text.strip()) + 20
    if old_words <= new_words and (extra_words or extra_text):
        return "revision"
    union = len(new_words | old_words)
    overlap = len(new_words & old_words) / union if union else 0.0
    if overlap >= 0.85:
        return "repeat"
    if overlap >= 0.35:
        return "alongside"
    return "separate"


def preview(text: str, limit: int = 140) -> str:
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


def clean_transcript(text: str) -> str:
    return " ".join((text or "").replace("▁", " ").split())
