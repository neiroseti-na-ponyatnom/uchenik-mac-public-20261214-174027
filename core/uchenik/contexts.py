"""Отдельный контекст диалога. Повтор того же ключа не создаёт второй."""

from __future__ import annotations

import hashlib
import json
import uuid

from uchenik.kb.errors import KbError
from uchenik.lifecycle import append_event
from uchenik.mcp_tasks import _refs
from uchenik.store import connect, now

_ALLOWED = {"title", "source_refs"}


def list_contexts(db) -> list[dict]:
    """Именованные разговоры и истории, созданные MCP; без текста сообщений."""
    rows = db.execute("""
        WITH ids AS (
            SELECT 'default' AS id UNION SELECT id FROM contexts UNION SELECT context_id FROM turns
        ), history AS (
            SELECT context_id, COUNT(*) AS turn_count, MIN(created_utc) AS first_utc,
                   MAX(created_utc) AS updated_utc FROM turns GROUP BY context_id
        )
        SELECT ids.id, CASE WHEN ids.id='default' THEN 'Основной разговор'
                    ELSE COALESCE(NULLIF(c.title,''), 'Разговор') END AS title,
               COALESCE(h.turn_count,0) AS turn_count,
               COALESCE(c.created_utc,h.first_utc,'') AS created_utc,
               COALESCE(h.updated_utc,c.created_utc,'') AS updated_utc
        FROM ids LEFT JOIN contexts c ON c.id=ids.id LEFT JOIN history h ON h.context_id=ids.id
        ORDER BY CASE WHEN ids.id='default' THEN 0 ELSE 1 END, created_utc, ids.id
    """).fetchall()
    return [dict(row) for row in rows]


def create_context(payload: dict, key: str) -> tuple[int, dict]:
    extra = set(payload) - _ALLOWED
    if extra:
        raise KbError(400, "VALIDATION_REQUIRED", "В запросе лишнее поле.", "Оставь название и ссылки.")
    title = payload.get("title")
    if title is None:
        title = ""
    if not isinstance(title, str):
        raise KbError(400, "VALIDATION_REQUIRED", "Название должно быть текстом.", "Напиши короткое название.")
    title = " ".join(title.split())[:200]
    try:
        refs = _refs(payload.get("source_refs"))
    except KbError as exc:
        if exc.code == "FORBIDDEN":
            raise KbError(403, "SOURCE_FORBIDDEN", exc.detail, exc.next_action) from exc
        raise
    token = str(key or "").strip()
    try:
        token = str(uuid.UUID(token))
    except ValueError as exc:
        raise KbError(400, "VALIDATION_REQUIRED", "Нужен ключ повтора.", "Повтори запрос с новым ключом.") from exc
    body = {
        "title": title,
        "source_refs": refs,
    }
    digest = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    db = connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT payload_sha, response_json FROM kb_idempotency WHERE operation=? AND key=?",
            ("context.create", token),
        ).fetchone()
        if row:
            db.rollback()
            if row["payload_sha"] != digest:
                raise KbError(409, "CONFLICT", "Этот повтор уже относится к другому контексту.", "Начни контекст заново.")
            saved = json.loads(row["response_json"])
            return 200, saved
        context_id = str(uuid.uuid4())
        stamp = now()
        db.execute(
            "INSERT INTO contexts(id, title, source_refs, version, created_utc) VALUES (?,?,?,?,?)",
            (context_id, title, json.dumps(refs, ensure_ascii=False), 1, stamp),
        )
        saved = {
            "schema_version": 1,
            "status": "ok",
            "entity_id": context_id,
            "context_id": context_id,
            "version": 1,
            "summary": "Контекст создан.",
            "data": body,
            "error": None,
            "model_called": False,
        }
        db.execute(
            "INSERT INTO kb_idempotency(operation, key, payload_sha, response_json, created_utc) VALUES (?,?,?,?,?)",
            ("context.create", token, digest, json.dumps(saved, ensure_ascii=False), stamp),
        )
        append_event(db, "contexts", "context.created", {"context_id": context_id, "title": title}, commit=False)
        db.commit()
        from uchenik.events import wake

        wake()
        return 201, saved
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise
    finally:
        db.close()
