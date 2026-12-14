"""Папка попадает в ядро только после системного диалога.

Произвольный путь из страницы или из MCP не принимается.
Диалог передаёт отдельный секрет, которого нет у страницы и у модели.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from uchenik.learn import import_directory
from uchenik.store import connect, now


def grant_path(raw_path: str) -> dict:
    path = Path(raw_path).expanduser()
    if path.is_symlink() or not path.is_dir():
        return {"status": "failed", "summary": "Выбери существующую папку в диалоге."}
    try:
        resolved = path.resolve()
    except OSError:
        return {"status": "failed", "summary": "Выбери существующую папку в диалоге."}
    if resolved.is_symlink() or not resolved.is_dir():
        return {"status": "failed", "summary": "Выбери существующую папку в диалоге."}
    grant_id = str(uuid.uuid4())
    db = connect()
    try:
        db.execute(
            "INSERT INTO path_grants(id, path, created_utc) VALUES (?,?,?)",
            (grant_id, str(resolved), now()),
        )
        db.commit()
    finally:
        db.close()
    return {"status": "completed", "grant": grant_id, "summary": "Папка выбрана."}


def import_grant(db, grant_id: str) -> dict:
    if not grant_id or "/" in grant_id or "\\" in grant_id:
        return {"task_id": None, "status": "failed", "summary": "Эта папка не выбрана в окне Ученика.", "saved": 0, "skipped": []}
    row = db.execute("SELECT path FROM path_grants WHERE id=?", (grant_id,)).fetchone()
    if row is None:
        return {"task_id": None, "status": "failed", "summary": "Эта папка не выбрана в окне Ученика.", "saved": 0, "skipped": []}
    return import_directory(db, row["path"])
