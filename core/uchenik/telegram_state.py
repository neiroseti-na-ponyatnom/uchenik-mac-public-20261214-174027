"""Настройки Telegram без секретов. Секреты лежат только в связке ключей."""

from __future__ import annotations

import json
import os
import stat
import threading
from copy import deepcopy
from pathlib import Path

from uchenik.paths import data_dir

_LOCK = threading.Lock()


def fresh() -> dict:
    return {
        "version": 1,
        "source": {
            "consent": False,
            "generation": 0,
            "revoked": False,
            "rights": {
                "metadata": False,
                "read": False,
                "retain": False,
                "infer": False,
                "external_model": False,
                "send": False,
            },
            "plan": None,
            "cursors": {},
            "seen": {},
            "deleted": [],
            "auth_required": False,
            "session_until": None,
            "flood_until": None,
            "gaps": [],
            "pending_sources": [],
        },
        "bot": {
            "bound_user_id": None,
            "bound_chat_id": None,
            "offset": 0,
            "seen_updates": [],
            "gaps": [],
            "worker": "stopped",
            "last_error": "",
            "pairing_hash": None,
            "pairing_expires": None,
            "token_fingerprint": None,
        },
        "reminders": [],
        "challenges": [],
    }


def _path() -> Path:
    return data_dir() / "telegram-state.json"


def _write(path: Path, payload: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("Telegram state write incomplete")
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def _merge(found: dict) -> dict:
    base = fresh()
    if not isinstance(found, dict):
        raise ValueError("Настройка Telegram повреждена. Файл не заменён.")
    source = found.get("source") if isinstance(found.get("source"), dict) else {}
    bot = found.get("bot") if isinstance(found.get("bot"), dict) else {}
    base["source"].update({key: source[key] for key in base["source"] if key in source})
    if type(base["source"]["generation"]) is not int or base["source"]["generation"] < 0:
        raise ValueError("Поколение согласия повреждено. Повтори подтверждение.")
    rights = source.get("rights") if isinstance(source.get("rights"), dict) else {}
    for key in base["source"]["rights"]:
        if key == "send":
            continue
        if key in rights:
            base["source"]["rights"][key] = bool(rights[key])
    base["source"]["rights"]["send"] = False
    base["bot"].update({key: bot[key] for key in base["bot"] if key in bot})
    if isinstance(found.get("reminders"), list):
        base["reminders"] = found["reminders"]
    if isinstance(found.get("challenges"), list):
        base["challenges"] = found["challenges"]
    return base


def load() -> dict:
    path = _path()
    if not path.exists():
        return fresh()
    if path.is_symlink() or not path.is_file():
        raise ValueError("Настройка Telegram повреждена. Файл не заменён.")
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("Настройка Telegram повреждена. Файл не заменён.") from None
    return _merge(found)


def save(data: dict) -> None:
    path = _path()
    if path.is_symlink():
        raise ValueError("Настройка Telegram повреждена. Файл не заменён.")
    _write(path, json.dumps(data, ensure_ascii=False).encode("utf-8"))


def update(mutator) -> dict:
    with _LOCK:
        data = load()
        mutator(data)
        data["source"]["rights"]["send"] = False
        save(data)
        return deepcopy(data)
