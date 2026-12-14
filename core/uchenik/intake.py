"""Общий приёмник файлов. Голос сохраняется как файл, без распознавания."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from uchenik.paths import data_dir
from uchenik.store import add_document, finish_task, new_task

_NAME = re.compile(r"[^\w.Ёё-]+", re.UNICODE)
_TEXT = {".txt", ".md", ".markdown", ".csv"}
_LIMIT = 8_000_000


def accept_file(db, *, kind: str, filename: str, data: bytes, source: str) -> dict:
    if kind not in {"voice", "file"}:
        raise ValueError("Неизвестный вид файла.")
    if not isinstance(data, (bytes, bytearray)) or not bytes(data):
        raise ValueError("Файл пустой и не сохранён.")
    payload = bytes(data)
    if len(payload) > _LIMIT:
        raise ValueError("Файл больше 8 МБ и не сохранён.")
    folder = "voice" if kind == "voice" else "files"
    root = data_dir() / "intake" / folder
    root.mkdir(parents=True, exist_ok=True)
    name = _safe(filename, ".ogg" if kind == "voice" else "")
    path = root / name
    if path.exists():
        path = root / f"{path.stem}-{hashlib.sha256(payload).hexdigest()[:8]}{path.suffix}"
    path.write_bytes(payload)
    if kind == "voice":
        title = "Голосовое"
        body = "Голосовое сохранено файлом. Распознавание речи ещё не выполнялось."
        summary = "Голосовое сохранено."
    else:
        title = path.stem[:180] or "Файл"
        body = f"Файл «{path.name}» сохранён. Текст из него здесь не извлекался."
        summary = "Файл сохранён."
        if path.suffix.lower() in _TEXT:
            try:
                decoded = payload.decode("utf-8").strip()
            except UnicodeError:
                decoded = ""
            if decoded:
                body = decoded[:200_000]
                summary = "Файл сохранён, текст записан."
    task_id = new_task(db, "save", "Сохранение файла")
    marker = add_document(db, source, title, body)
    if marker == "duplicate":
        summary = "Такой файл уже сохранён."
    finish_task(db, task_id, "completed", summary, "")
    db.commit()
    return {"saved": marker != "duplicate", "name": path.name, "folder": folder, "summary": summary, "task_id": task_id}


def _safe(name: str, default_suffix: str) -> str:
    base = str(name or "файл").replace("\\", "/").split("/")[-1]
    base = _NAME.sub("_", base).strip("._")[:120]
    if not base:
        base = "файл"
    if default_suffix and not Path(base).suffix:
        base += default_suffix
    return base
