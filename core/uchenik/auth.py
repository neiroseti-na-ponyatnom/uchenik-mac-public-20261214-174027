"""Секреты запуска ядра. Страница их не получает сама: окно читает файл через Tauri.

Человеческий секрет, секрет программ и секрет диалога выбора папки — разные.
Заголовок с именем роли не даёт прав.
"""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path

from uchenik.paths import data_dir

ROLES = ("human", "machine", "picker")


def runtime_dir() -> Path:
    path = data_dir() / "runtime"
    path.mkdir(parents=True, exist_ok=True)
    return path


def token_path(role: str) -> Path:
    if role not in ROLES:
        raise ValueError("role")
    return runtime_dir() / f"{role}.token"


def _write_private(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ValueError("Файл секрета — ссылка.")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def _read_private(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def ensure_tokens() -> dict[str, str]:
    found: dict[str, str] = {}
    for role in ROLES:
        path = token_path(role)
        current = _read_private(path)
        if not current:
            current = secrets.token_hex(32)
            _write_private(path, current)
        found[role] = current
    return found


def token_for(role: str) -> str:
    return ensure_tokens()[role]


def role_for(token: str) -> str:
    if not token or any(char.isspace() for char in token):
        return ""
    tokens = ensure_tokens()
    for role, value in tokens.items():
        try:
            same = secrets.compare_digest(value, token)
        except (TypeError, ValueError):
            same = False
        if same:
            return role
    return ""


def token_from_header(headers) -> str:
    raw = headers.get("Authorization") or ""
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    # Мост MCP передаёт свой секрет этим заголовком. Это не роль человека.
    return (headers.get("X-Uchenik-Token") or "").strip()
