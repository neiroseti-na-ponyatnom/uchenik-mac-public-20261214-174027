"""«Вот это сохрани»: выделение, последний ответ или текущая страница. С тегами и датой."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone

from uchenik.store import add_turn, finish_task, fts_query, new_task, now
from uchenik.voice.audio import VoiceError
from uchenik.voice.session import context_id
from uchenik.voice.streams import BLOCKED_STREAMS, is_user_stream
from uchenik.voice.text import preview, relate

FRESH_SECONDS = 300
KIND_TAG = {
    "selection": "выделение",
    "answer": "ответ",
    "course_page": "страница",
}
KIND_SAVED = {
    "selection": "выделение",
    "answer": "ответ",
    "course_page": "страницу курса",
}
KIND_NAMED = {
    "selection": "выделение",
    "answer": "ответ",
    "course_page": "страница курса",
}


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS voice_knowledge (
          id TEXT PRIMARY KEY,
          context_id TEXT NOT NULL,
          kind TEXT NOT NULL,
          title TEXT NOT NULL,
          body TEXT NOT NULL,
          tags TEXT NOT NULL,
          created_utc TEXT NOT NULL,
          sha256 TEXT NOT NULL,
          relation TEXT NOT NULL,
          parent_id TEXT,
          status TEXT NOT NULL,
          stream TEXT NOT NULL,
          candidates TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS voice_knowledge_created ON voice_knowledge(created_utc);
        CREATE VIRTUAL TABLE IF NOT EXISTS voice_knowledge_fts USING fts5(
          knowledge_id UNINDEXED,
          title,
          body,
          tags
        );
        CREATE TABLE IF NOT EXISTS voice_intake (
          id TEXT PRIMARY KEY,
          sha256 TEXT NOT NULL,
          name TEXT NOT NULL,
          role TEXT NOT NULL,
          text TEXT NOT NULL,
          source_json TEXT NOT NULL,
          created_utc TEXT NOT NULL,
          status TEXT NOT NULL
        );
        """
    )


def save_this(
    db: sqlite3.Connection,
    *,
    stream: str,
    selection: str = "",
    answer: dict | None = None,
    course_page: dict | None = None,
    phrase: str = "",
    conversation: str = "default",
    selection_refs: list[dict] | None = None,
    moment: dict | None = None,
) -> dict:
    ensure_schema(db)
    if stream in BLOCKED_STREAMS or not is_user_stream(stream):
        return _ignored()
    chosen, alternatives, ambiguous = _resolve(selection, answer, course_page)
    if chosen is not None and selection.strip() and selection_refs:
        chosen = {**chosen, 'sources': list(selection_refs)}
    if chosen is None:
        summary = "Нечего сохранять: нет ответа, выделения или открытой страницы."
        _turns(db, phrase or "вот это сохрани", summary, conversation=conversation)
        task_id = new_task(db, "highlight", "Сохранение")
        finish_task(db, task_id, "failed", summary, "")
        return {
            "status": "failed",
            "model_called": False,
            "answer": summary,
            "summary": summary,
            "needs_choice": False,
            "saved_id": None,
            "preview": "",
            "alternatives": [],
            "context_id": context_id(),
            "command": True,
        }
    candidates = [chosen, *alternatives]
    if moment:
        context_text = str(moment.get('text') or '')
        for item in candidates:
            if context_text and context_text not in item['text']:
                combined = item['text'] + '\n\nКонтекст выбранного момента (граница смысла не подтверждена):\n' + context_text
                if len(combined) > 32000:
                    raise VoiceError('Смысл и контекст момента не помещаются в отметку. Выдели более короткую мысль; ничего не обрезано и не сохранено.')
                item['text'] = combined
            item['sources'] = list(item.get('sources') or [])
            for ref in moment.get('sources') or []:
                if ref not in item['sources']:
                    item['sources'].append(ref)
    if not _candidates_allowed(db, json.dumps(candidates, ensure_ascii=False)):
        raise VoiceError("Источник больше не разрешён для сохранения. Обнови материал или выбери другой.")
    source_refs = [ref for item in candidates for ref in item.get("sources", [])]
    body = chosen["text"][:32000]
    digest = hashlib.sha256(" ".join(body.split()).encode("utf-8")).hexdigest()
    relation, previous = _match(db, body, digest)
    if relation == "duplicate" and previous is not None:
        summary = "Такое уже сохранено."
        _turns(db, phrase or "вот это сохрани", summary, conversation=conversation)
        task_id = new_task(db, "highlight", "Сохранение")
        finish_task(db, task_id, "completed", summary, previous["id"])
        return _done(summary, previous["id"], body, needs_choice=False, alternatives=[], relation="duplicate")
    if relation == "repeat" and previous is not None:
        summary = "Это повтор уже сохранённого. Связал с ним и вторую копию не стал делать."
        _link_note(db, previous["id"])
        _turns(db, phrase or "вот это сохрани", summary, conversation=conversation)
        task_id = new_task(db, "highlight", "Сохранение")
        finish_task(db, task_id, "completed", summary, previous["id"])
        return _done(summary, previous["id"], previous["body"], needs_choice=False, alternatives=[], relation="repeat")
    kind = chosen["kind"]
    title = _title(kind, chosen)
    tags = _tags(kind, title)
    parent = previous["id"] if previous is not None and relation in {"revision", "alongside"} else None
    status = "needs_choice" if ambiguous else "saved"
    saved_id = _insert(
        db,
        kind=kind,
        title=title,
        body=body,
        tags=tags,
        digest=digest,
        relation=relation if relation in {"revision", "alongside"} else "original",
        parent_id=parent,
        status=status,
        stream=stream,
        candidates=[chosen, *alternatives],
        conversation=conversation,
    )
    summary = _summary(kind, body, tags, ambiguous, relation)
    _turns(db, phrase or "вот это сохрани", summary, conversation=conversation, source_refs=source_refs)
    task_id = new_task(db, "highlight", "Сохранение")
    finish_task(db, task_id, "completed", "Отметка сохранена.", saved_id)
    alts = [_public_alternative(item) for item in alternatives]
    return _done(summary, saved_id, body, needs_choice=ambiguous, alternatives=alts, relation=relation if relation != "separate" else "original")


def correct(db: sqlite3.Connection, saved_id: str, *, body: str = "", confirm: bool = False, conversation: str = "default") -> dict:
    ensure_schema(db)
    row = _row(db, saved_id)
    if row is None:
        raise VoiceError("Не нашёл, что поправлять.")
    if confirm and not body.strip():
        db.execute("UPDATE voice_knowledge SET status=? WHERE id=?", ("saved", row["id"]))
        summary = "Оставил как есть."
        _turns(db, "Да, это", summary, conversation=conversation)
        db.commit()
        return _done(summary, row["id"], row["body"], needs_choice=False, alternatives=[], relation=row["relation"])
    text = " ".join(body.split())
    if not text:
        raise VoiceError("Напиши, что сохранить.")
    text = text[:32000]
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    tags = _tags("selection", "Поправка")
    tags = ["личное", "поправка", tags[-1]]
    source_refs = [ref for candidate in json.loads(row["candidates"]) for ref in candidate.get("sources", [])]
    new_id = _insert(
        db,
        kind="selection",
        title="Поправка",
        body=text,
        tags=tags,
        digest=digest,
        relation="correction",
        parent_id=row["id"],
        status="saved",
        stream=row["stream"],
        conversation=conversation,
        candidates=[{"kind": "correction", "text": text, "chosen": True, "sources": source_refs}, {"kind": row["kind"], "text": row["body"], "chosen": False, "sources": source_refs}],
    )
    summary = "Сохранил поправку и оставил прежнюю запись."
    _turns(db, "Поправка", summary, conversation=conversation)
    task_id = new_task(db, "highlight", "Поправка")
    finish_task(db, task_id, "completed", summary, new_id)
    return _done(summary, new_id, text, needs_choice=False, alternatives=[], relation="correction")


def latest_pending(db: sqlite3.Connection, *, conversation: str = "default") -> dict | None:
    ensure_schema(db)
    row = db.execute(
        "SELECT id, body, candidates, created_utc FROM voice_knowledge WHERE status=? AND context_id=? ORDER BY created_utc DESC LIMIT 1",
        ("needs_choice", conversation),
    ).fetchone()
    if row is None or not _candidates_allowed(db, row["candidates"]):
        return None
    return {
        "saved_id": row["id"],
        "preview": row["body"][:4000],
        "summary": "Я сохранил отметку. Если имелось в виду другое — поправь.",
        "alternatives": _alts_from_json(row["candidates"], row["body"]),
        "created_utc": row["created_utc"],
    }


def search_saved(db: sqlite3.Connection, text: str, limit: int = 8) -> list[dict]:
    ensure_schema(db)
    query = (text or "").strip()
    if not query:
        rows = db.execute(
            "SELECT id, title, body, tags, created_utc, candidates FROM voice_knowledge ORDER BY created_utc DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [_hit(row["title"], row["body"], row["tags"], row["created_utc"]) for row in rows if _candidates_allowed(db, row["candidates"])]
    match = fts_query(query)
    if not match:
        return []
    try:
        found = db.execute(
            """
            SELECT knowledge_id AS id,
                   snippet(voice_knowledge_fts, 2, '', '', ' … ', 24) AS snippet
            FROM voice_knowledge_fts
            WHERE voice_knowledge_fts MATCH ?
            LIMIT ?
            """,
            (match, limit),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    hits = []
    for item in found:
        row = _row(db, item["id"])
        if row is None:
            continue
        hits.append(_hit(row["title"], item["snippet"] or row["body"], row["tags"], row["created_utc"]))
    return hits


def context_corrections(db: sqlite3.Connection, conversation: str, limit: int | None = None) -> list[dict]:
    """Действующие поправки этого разговора, без тихой потери девятого правила.

    Полный набор ограничивается прежним model input-limit до отправки.
    Явный limit остаётся для ограниченного просмотра, не умолчание контекста.
    """
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError('Лимит поправок должен быть положительным целым числом.')
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='voice_knowledge'").fetchone():
        return []
    rows = db.execute(
        "SELECT id, parent_id, body, candidates FROM voice_knowledge "
        "WHERE context_id=? AND relation='correction' AND status='saved' ORDER BY rowid DESC",
        (conversation,),
    ).fetchall()
    by_id = {row["id"]: row for row in rows}
    parents = set()
    result = []
    for row in rows:
        ancestor = row
        visited = set()
        while ancestor["parent_id"] in by_id and ancestor["id"] not in visited:
            visited.add(ancestor["id"])
            ancestor = by_id[ancestor["parent_id"]]
        root = ancestor["parent_id"] or ancestor["id"]
        if root in parents or ancestor["id"] in visited:
            continue
        # Новая версия не должна незаметно откатиться к предыдущей после отзыва.
        parents.add(root)
        if not _candidates_allowed(db, row["candidates"]):
            continue
        refs = []
        for candidate in json.loads(row["candidates"]):
            for ref in candidate.get("sources", []):
                if ref not in refs:
                    refs.append(ref)
        # Локальная поправка тоже имеет происхождение: иначе её текст из
        # истории обошёл бы запрет external-model для локальных материалов.
        refs.append({"source": "saved-correction:" + row["id"], "title": "Поправка пользователя"})
        result.append({"id": row["id"], "body": row["body"], "sources": refs})
        if limit is not None and len(result) >= limit:
            break
    return result


def last_answer(db: sqlite3.Connection, *, conversation: str = "default") -> dict | None:
    from uchenik.store import dialogue_context
    rows = db.execute(
        "SELECT role, body, created_utc, sources_json FROM turns WHERE context_id=? ORDER BY id DESC LIMIT 30",
        (dialogue_context(conversation),),
    ).fetchall()
    for row in rows:
        if row["role"] != "uchenik":
            continue
        body = (row["body"] or "").strip()
        if not body or body.startswith(("Сохранил", "Я сохранил", "Такое уже", "Это повтор", "Это дополнение", "Нечего сохранять", "Оставил как", "Рядом уже")):
            continue
        from uchenik.coursebook import references_allowed
        refs = json.loads(row["sources_json"])
        if not references_allowed(db, refs):
            continue
        return {"text": body, "at": row["created_utc"], "sources": refs}
    return None


def _resolve(selection: str, answer: dict | None, course_page: dict | None):
    selected = " ".join((selection or "").split())
    page = _page(course_page)
    reply = _answer(answer)
    if selected:
        chosen = {"kind": "selection", "text": selected[:8000], "title": "Выделение", "chosen": True}
        alts = []
        if reply:
            alts.append({**reply, "chosen": False})
        if page:
            alts.append({**page, "chosen": False})
        return chosen, alts, False
    fresh_reply = reply is not None and _fresh(reply.get("at"))
    if page and reply and fresh_reply:
        # Страница только что прочитана, ответ тоже свежий — не гадаем молча.
        chosen = {**reply, "chosen": True}
        return chosen, [{**page, "chosen": False}], True
    if page and reply and not fresh_reply:
        return {**page, "chosen": True}, [{**reply, "chosen": False}], False
    if page:
        return {**page, "chosen": True}, [], False
    if reply:
        return {**reply, "chosen": True}, [], False
    return None, [], False


def _page(raw: dict | None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    text = " ".join(str(raw.get("text") or "").split())
    if not text:
        return None
    title = " ".join(str(raw.get("title") or "Страница").split())[:180] or "Страница"
    return {"kind": "course_page", "text": text[:32000], "title": title, "at": raw.get("at"), "sources": raw.get("sources") or []}


def _answer(raw: dict | None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    text = " ".join(str(raw.get("text") or "").split())
    if not text:
        return None
    return {"kind": "answer", "text": text[:32000], "title": "Ответ", "at": raw.get("at"), "sources": raw.get("sources") or []}


def _fresh(stamp) -> bool:
    if not isinstance(stamp, str) or not stamp:
        return True
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return True
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - moment).total_seconds()
    return age <= FRESH_SECONDS


def _match(db: sqlite3.Connection, body: str, digest: str):
    rows = db.execute(
        "SELECT id, body, sha256, candidates FROM voice_knowledge ORDER BY created_utc DESC LIMIT 30"
    ).fetchall()
    alongside = None
    for row in rows:
        if not _candidates_allowed(db, row["candidates"]):
            continue
        if row["sha256"] == digest:
            return "duplicate", row
        kind = relate(body, row["body"])
        if kind == "duplicate":
            return "duplicate", row
        if kind in {"repeat", "revision"}:
            return kind, row
        if kind == "alongside" and alongside is None:
            alongside = row
    if alongside is not None:
        return "alongside", alongside
    return "separate", None


def _insert(db, *, kind, title, body, tags, digest, relation, parent_id, status, stream, candidates, conversation: str = "default") -> str:
    saved_id = str(uuid.uuid4())
    stamp = now()
    db.execute(
        """
        INSERT INTO voice_knowledge(
          id, context_id, kind, title, body, tags, created_utc, sha256, relation, parent_id, status, stream, candidates
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            saved_id,
            conversation,
            kind,
            title,
            body,
            json.dumps(tags, ensure_ascii=False),
            stamp,
            digest,
            relation,
            parent_id,
            status,
            stream,
            json.dumps(candidates, ensure_ascii=False),
        ),
    )
    db.execute(
        "INSERT INTO voice_knowledge_fts(knowledge_id, title, body, tags) VALUES (?,?,?,?)",
        (saved_id, title, body, " ".join(tags)),
    )
    db.commit()
    return saved_id


def _tags(kind: str, title: str) -> list[str]:
    tags = ["личное", KIND_TAG.get(kind, "отметка"), now()[:10]]
    extra = " ".join(title.split())[:40]
    if extra and extra.lower() not in {"выделение", "ответ", "страница", "отметка", "поправка"}:
        tags.append(extra)
    return tags[:8]


def _title(kind: str, chosen: dict) -> str:
    if kind == "course_page":
        return str(chosen.get("title") or "Страница")[:180]
    if kind == "selection":
        return "Выделение"
    if kind == "answer":
        return "Ответ"
    return "Отметка"


def _summary(kind: str, body: str, tags: list[str], ambiguous: bool, relation: str) -> str:
    shown = " ".join(tags)
    if ambiguous:
        name = KIND_NAMED.get(kind, "запись")
        return f"Я сохранил отметку. Похоже, это {name}: «{preview(body)}». Если имелось в виду другое — поправь."
    if relation == "revision":
        return f"Это дополнение. Сохранил новой записью и оставил прежнюю. Теги: {shown}."
    if relation == "alongside":
        return f"Рядом уже есть другая запись. Обе оставил. Теги: {shown}."
    label = KIND_SAVED.get(kind, "запись")
    return f"Сохранил {label} в знания. Теги: {shown}."


def _turns(db, user: str, answer: str, *, conversation: str = "default", source_refs: list | None = None) -> None:
    if user:
        add_turn(db, "user", user[:2000], False, context_id=conversation)
    add_turn(db, "uchenik", answer[:2000], False, context_id=conversation, source_refs=source_refs)
    db.commit()


def _link_note(db, saved_id: str) -> None:
    db.execute(
        "UPDATE voice_knowledge SET relation=? WHERE id=? AND relation=?",
        ("repeat", saved_id, "original"),
    )


def _candidates_allowed(db, raw: str) -> bool:
    from uchenik.coursebook import references_allowed
    try:
        candidates = json.loads(raw)
        return isinstance(candidates, list) and all(isinstance(candidate, dict) and references_allowed(db, candidate.get("sources", [])) for candidate in candidates)
    except (ValueError, TypeError):
        return False


def _row(db, saved_id: str):
    if not saved_id:
        return None
    row = db.execute("SELECT * FROM voice_knowledge WHERE id=?", (saved_id,)).fetchone()
    if row is not None and not _candidates_allowed(db, row["candidates"]):
        return None
    return row


def _hit(title: str, body: str, tags_raw: str, created: str) -> dict:
    try:
        tags = json.loads(tags_raw or "[]")
    except ValueError:
        tags = []
    if not isinstance(tags, list):
        tags = []
    return {
        "source": "Сохранено",
        "title": title,
        "snippet": preview(body, 180),
        "tags": [str(tag) for tag in tags[:8]],
        "created_utc": created,
    }


def _public_alternative(item: dict) -> dict:
    return {
        "kind": item.get("kind"),
        "label": KIND_NAMED.get(item.get("kind"), "запись"),
        "text": str(item.get("text") or "")[:4000],
    }


def _alts_from_json(raw: str, body: str) -> list[dict]:
    try:
        found = json.loads(raw or "[]")
    except ValueError:
        return []
    if not isinstance(found, list):
        return []
    alts = []
    for item in found:
        if not isinstance(item, dict) or item.get("chosen"):
            continue
        text = str(item.get("text") or "")
        if text.strip() == body.strip():
            continue
        alts.append(_public_alternative(item))
    return alts


def _done(summary: str, saved_id: str, body: str, *, needs_choice: bool, alternatives: list, relation: str) -> dict:
    return {
        "status": "completed",
        "model_called": False,
        "answer": summary,
        "summary": summary,
        "needs_choice": needs_choice,
        "saved_id": saved_id,
        "preview": body[:4000],
        "alternatives": alternatives,
        "relation": relation,
        "context_id": context_id(),
        "command": True,
        "hits": [],
        "error": None,
    }


def _ignored() -> dict:
    summary = "Это не твоя просьба, я её не выполняю."
    return {
        "status": "ignored",
        "model_called": False,
        "answer": summary,
        "summary": summary,
        "needs_choice": False,
        "saved_id": None,
        "preview": "",
        "alternatives": [],
        "command": False,
        "hits": [],
        "error": None,
        "context_id": context_id(),
    }
