from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone

from uchenik.paths import data_dir

_WORD = re.compile(r"[\wЁё-]{2,}", re.UNICODE)


def connect() -> sqlite3.Connection:
    path = data_dir() / "uchenik.sqlite"
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=5000")
    from uchenik.kb.schema import ensure

    ensure(db)
    return db


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def new_task(db: sqlite3.Connection, intent: str, summary: str) -> str:
    task_id = str(uuid.uuid4())
    stamp = now()
    db.execute(
        "INSERT INTO tasks(id, intent, status, summary, detail, created_utc, updated_utc) VALUES (?,?,?,?,?,?,?)",
        (task_id, intent, "running", summary, "", stamp, stamp),
    )
    db.commit()
    return task_id


def finish_task(db: sqlite3.Connection, task_id: str, status: str, summary: str, detail: str) -> None:
    db.execute(
        "UPDATE tasks SET status=?, summary=?, detail=?, updated_utc=? WHERE id=?",
        (status, summary, detail, now(), task_id),
    )
    db.commit()


def list_documents(db: sqlite3.Connection, limit: int = 100) -> list[dict]:
    rows = db.execute(
        "SELECT id, source, title, created_utc FROM documents ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    from uchenik.coursebook import document_allowed
    return [{key:row[key] for key in ('source','title','created_utc')} for row in rows if document_allowed(db,row['id'])]


def list_tasks(db: sqlite3.Connection, limit: int = 20) -> list[dict]:
    rows = db.execute(
        "SELECT id, intent, status, summary, detail, created_utc, updated_utc FROM tasks ORDER BY created_utc DESC LIMIT ?",
        (limit,),
    ).fetchall()
    from uchenik.coursebook import references_allowed
    visible = []
    for row in rows:
        item = dict(row)
        try:
            detail = json.loads(item["detail"])
        except (ValueError, TypeError):
            detail = {}
        refs = detail.get("source_refs", []) if isinstance(detail, dict) else []
        # Старые задачи без происхождения не переобозначаем задним числом.
        if not references_allowed(db, refs):
            item["summary"] = "Материал результата недоступен: разрешение источника отозвано или истекло."
            item["detail"] = ""
            item["source_blocked"] = True
        visible.append(item)
    return visible


def add_document(db: sqlite3.Connection, source: str, title: str, body: str) -> str:
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    existing = db.execute("SELECT id FROM documents WHERE sha256=? AND source=?", (digest, source)).fetchone()
    if existing:
        return "duplicate"
    stamp = now()
    cursor = db.execute(
        "INSERT INTO documents(source, title, body, sha256, created_utc) VALUES (?,?,?,?,?)",
        (source, title, body, digest, stamp),
    )
    row_id = cursor.lastrowid
    db.execute(
        "INSERT INTO documents_fts(rowid, title, body, source) VALUES (?,?,?,?)",
        (row_id, title, body, source),
    )
    return digest


def fts_query(text: str) -> str | None:
    words = _WORD.findall(text or "")
    if not words:
        return None
    parts = []
    for word in words[:12]:
        clean = word.replace('"', "")
        if len(clean) >= 6:
            parts.append('"' + clean[:5] + '"*')
        else:
            parts.append('"' + clean + '"')
    return " OR ".join(parts)


def search(db: sqlite3.Connection, text: str, limit: int = 8, *, strict: bool = False, sources: list[str] | None = None) -> list[dict]:
    query = fts_query(text)
    if not query:
        return []
    scope = " AND d.source IN (" + ",".join("?" for _ in sources) + ")" if sources else ""
    try:
        rows = db.execute(
            """
            SELECT d.id AS document_id, d.sha256, d.source, d.title,
                   snippet(documents_fts, 1, '', '', ' … ', 28) AS snippet
            FROM documents_fts JOIN documents d ON d.id=documents_fts.rowid
            WHERE documents_fts MATCH ?
            """ + scope + """
            ORDER BY bm25(documents_fts), d.id DESC
            LIMIT ?
            """,
            (query, *(sources or []), limit),
        ).fetchall()
    except sqlite3.OperationalError:
        if strict:
            raise
        return []
    from uchenik.coursebook import document_allowed
    return [{"document_id": row["document_id"], "sha256": row["sha256"],
             "source": row["source"], "title": row["title"], "snippet": row["snippet"]}
            for row in rows if document_allowed(db, row['document_id'])]


def dialogue_context(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        raise ValueError("Неверный номер разговора.")
    return value


def add_turn(db: sqlite3.Connection, role: str, body: str, model_called: bool, *, context_id: str = "default", source_refs: list | None = None) -> None:
    db.execute(
        "INSERT INTO turns(role, body, model_called, created_utc, context_id, sources_json) VALUES (?,?,?,?,?,?)",
        (role, body, 1 if model_called else 0, now(), dialogue_context(context_id), json.dumps(source_refs or [], ensure_ascii=False)),
    )


def list_turns(db: sqlite3.Connection, limit: int = 40, *, context_id: str = "default") -> list[dict]:
    rows = db.execute(
        "SELECT role, body, model_called, created_utc, context_id, sources_json FROM turns WHERE context_id=? ORDER BY id DESC LIMIT ?",
        (dialogue_context(context_id), limit),
    ).fetchall()
    from uchenik.coursebook import references_allowed
    visible = []
    for row in reversed(rows):
        item = dict(row)
        refs = json.loads(item.pop("sources_json"))
        if not references_allowed(db, refs):
            item["body"] = "Материал этого ответа недоступен: разрешение источника истекло или отозвано."
            item["source_blocked"] = True
        elif refs:
            item["sources"] = refs
        visible.append(item)
    return visible
