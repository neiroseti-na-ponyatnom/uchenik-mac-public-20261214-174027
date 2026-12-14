"""MCP ядра. Тот же процесс, что слушает 127.0.0.1. Мост сюда только пересылает вызов.

Имена инструментов — латиница. Одобрить проект отсюда нельзя. Модель сама не вызывается.
"""

from __future__ import annotations

import json
import re

from uchenik import __version__
from uchenik.kb.articles import list_articles, read_article
from uchenik.kb.errors import KbError
from uchenik.kb.proposals import list_proposals, read_proposal
from uchenik.mcp_tasks import _context, cancel_task, get_result, submit_task, task_status
from uchenik.mcp_tools import (
    вебинар_закончить,
    вебинар_начать,
    выжимки,
    опись,
    пройти_курс,
    предложения_агентам,
    поиск_в_знаниях,
    уроки_каталога,
)
from uchenik.settings import load_public
from uchenik.store import connect, list_tasks

_NAME = re.compile(r"^[A-Za-z0-9_-]+$")

CONTRACT_TOOLS = (
    "uchenik_status",
    "uchenik_search",
    "uchenik_read",
    "uchenik_submit_task",
    "uchenik_task_status",
    "uchenik_get_result",
    "uchenik_dialog",
    "uchenik_list_proposals",
    "uchenik_get_proposal",
    "uchenik_cancel_task",
)


def handle(message: dict) -> dict:
    if not isinstance(message, dict):
        return _error(None, "Нужен объект JSON-RPC.")
    method = str(message.get("method") or "")
    ident = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if method == "initialize":
        requested = str(params.get("protocolVersion") or "")
        version = requested if re.fullmatch(r"\d{4}-\d{2}-\d{2}", requested) else "2025-11-25"
        return _result(
            ident,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "uchenik", "version": __version__},
            },
        )
    if method == "tools/list":
        tools = _tools()
        for item in tools:
            if not _NAME.fullmatch(item["name"]):
                return _error(ident, "Имя инструмента не латинское.")
        return _result(ident, {"tools": tools})
    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if not _NAME.fullmatch(name):
            return _error(ident, "Нет такого инструмента.")
        try:
            payload = _call(name, arguments)
        except KbError as exc:
            return _result(ident, {"content": [{"type": "text", "text": _text({"error": exc.code, "summary": exc.detail})}], "isError": True})
        except (OSError, ValueError):
            return _error(ident, "Не получилось выполнить инструмент.")
        return _result(ident, {"content": [{"type": "text", "text": _text(payload)}], "isError": False})
    if method.startswith("notifications/"):
        return {}
    return _error(ident, "Нет такого метода.")


def _tools() -> list[dict]:
    return [
        {"name": "uchenik_status", "description": "Состояние ядра без секретов.", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "uchenik_search", "description": "Найти изученные фрагменты. Модель не вызывается.", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "filters": {"type": "object"}, "limit": {"type": "integer"}, "cursor": {"type": "string"}}, "required": ["query"]}},
        {"name": "uchenik_read", "description": "Открыть запись с источником и версией; для метода — все сохранённые шаги/критерии/условия/ограничения. context_id добавляет действующие поправки только этого разговора; без него поправки не передаются.", "inputSchema": {"type": "object", "properties": {"knowledge_id": {"type": "string"}, "version": {"type": "integer"}, "context_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,80}$"}}, "required": ["knowledge_id"]}},
        {"name": "uchenik_submit_task", "description": "query — локальный поиск; learn + files — приём текста (не модельное понимание); skill + competency_id — чтение существующего навыка без установки; apply + competency_id/cards — подготовка практики, waiting_user до отдельного human-подтверждения. Иные intent недоступны. Платных запросов нет. Возвращает номер и статус, не готовый результат. Папку и команду передать нельзя: папку человек выбирает в окне, сюда приходит только её grant.", "inputSchema": {"type": "object", "properties": {"intent": {"type": "string"}, "query": {"type": "string", "minLength": 1, "maxLength": 4000}, "files": {"type": "array", "minItems": 1, "maxItems": 20, "items": {"type": "object", "properties": {"name": {"type": "string", "maxLength": 180}, "text": {"type": "string"}}, "required": ["name", "text"], "additionalProperties": False}}, "competency_id": {"type": "string"}, "cards": {"type": "array", "maxItems": 30, "items": {"type": "object"}}, "grant": {"type": "string"}, "source_refs": {"type": "array", "items": {"type": "string"}}, "context_id": {"type": "string"}, "idempotency_key": {"type": "string"}}, "required": ["intent"], "additionalProperties": False}},
        {"name": "uchenik_task_status", "description": "Статус задачи.", "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
        {"name": "uchenik_get_result", "description": "Результат задачи. Если его ещё нет, так и скажет.", "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
        {"name": "uchenik_dialog", "description": "Сказать Ученику. Ответ по материалам, без платного вызова.", "inputSchema": {"type": "object", "properties": {"message": {"type": "string"}, "context_id": {"type": "string"}}, "required": ["message"]}},
        {"name": "uchenik_list_proposals", "description": "Список проектов. Одобрить отсюда нельзя.", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "uchenik_get_proposal", "description": "Один проект без права одобрять.", "inputSchema": {"type": "object", "properties": {"proposal_id": {"type": "string"}}, "required": ["proposal_id"]}},
        {"name": "uchenik_cancel_task", "description": "Отменить задачу с текущей версией из uchenik_task_status.", "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "expected_version": {"type": "integer", "minimum": 1}}, "required": ["task_id", "expected_version"], "additionalProperties": False}},
        {"name": "uchenik_brain_search", "description": "Получить до трёх релевантных записей существующего Мозга. Только чтение, отдельный профиль Ученика, без копирования памяти и платного API.", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 3}}, "required": ["query"], "additionalProperties": False}},
        {"name": "uchenik_course_catalog", "description": "Карточки уроков, которые уже лежат в учёбе.", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "uchenik_course_inventory", "description": "Опись кабинета: уроки и материалы.", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "uchenik_course_excerpts", "description": "Выжимки пройденных уроков и вебинара.", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "uchenik_course_offers", "description": "Черновик, что из курса можно отдать агентам. Само ничего не записывает.", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "uchenik_open_course", "description": "Открыть кабинет по адресу. Пароль человек вводит сам.", "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
        {"name": "uchenik_webinar_start", "description": "Проверить возможность начала вебинара. Включить системный звук может только человек в окне после отдельного подтверждения.", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "uchenik_webinar_stop", "description": "Закончить вебинар и положить конспект в знания.", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "uchenik_telegram", "description": "Та же команда, что в окне и в Telegram. Модель не вызывается.", "inputSchema": {"type": "object", "properties": {"phrase": {"type": "string"}}, "required": ["phrase"]}},
    ]


def _call(name: str, arguments: dict) -> dict:
    if name == "uchenik_status":
        return _status()
    if name == "uchenik_search":
        return _search(arguments)
    if name == "uchenik_read":
        return _read(arguments)
    if name == "uchenik_submit_task":
        if set(arguments) - {'intent', 'query', 'grant', 'source_refs', 'context_id', 'idempotency_key', 'files', 'competency_id', 'cards'}:
            raise KbError(400, 'VALIDATION_REQUIRED', 'В задаче есть неподдерживаемые поля: так передать нельзя.')
        if arguments.get('grant') and (set(arguments) & {'query', 'files', 'competency_id', 'cards'} or arguments.get('intent') == 'query'):
            raise KbError(400, 'VALIDATION_REQUIRED', 'Импорт папки и локальный поиск — разные действия.')
        if arguments.get("grant") and not any(key in arguments for key in ("directory", "path", "folder")):
            from uchenik.grants import import_grant

            db = connect()
            try:
                result = import_grant(db, str(arguments.get("grant") or ""))
            finally:
                db.close()
            return {"task_id": result["task_id"], "status": result["status"], "summary": result["summary"]}
        return submit_task(arguments)
    if name == "uchenik_task_status":
        return task_status(str(arguments.get("task_id") or ""))
    if name == "uchenik_get_result":
        return get_result(str(arguments.get("task_id") or ""))
    if name == "uchenik_dialog":
        return _dialog(arguments)
    if name == "uchenik_list_proposals":
        return _proposals()
    if name == "uchenik_get_proposal":
        return _proposal(str(arguments.get("proposal_id") or ""))
    if name == "uchenik_cancel_task":
        version = arguments.get('expected_version')
        if type(version) is not int or version < 1:
            raise KbError(400, 'VALIDATION_REQUIRED', 'Нужна текущая версия задачи из uchenik_task_status.')
        return cancel_task(str(arguments.get("task_id") or ""), version)
    if name == "uchenik_brain_search":
        from uchenik.brain_link import recall_context
        return recall_context(arguments.get("query"), arguments.get("limit", 3))
    if name == "uchenik_course_catalog":
        return уроки_каталога()
    if name == "uchenik_course_inventory":
        return опись()
    if name == "uchenik_course_excerpts":
        return выжимки()
    if name == "uchenik_course_offers":
        return предложения_агентам()
    if name == "uchenik_open_course":
        return пройти_курс(str(arguments.get("url") or ""))
    if name == "uchenik_webinar_start":
        return вебинар_начать()
    if name == "uchenik_webinar_stop":
        return вебинар_закончить()
    if name == "uchenik_telegram":
        from uchenik.telegram_bot import handle_phrase

        db = connect()
        try:
            result = handle_phrase(db, str(arguments.get("phrase") or ""), origin="окно", allow_model=False)
        finally:
            db.close()
        return {"task_id": result.get("task_id"), "summary": " ".join(result.get("replies") or []), "model_called": False}
    raise ValueError("tool")


def _status() -> dict:
    public = load_public()
    db = connect()
    try:
        tasks = list_tasks(db, limit=5)
    finally:
        db.close()
    return {
        "core": "running",
        "version": __version__,
        "key_set": public["key_set"],
        "model": public["model"],
        "balance": public["balance"]["status"],
        "tasks": tasks,
        "model_called": False,
        "model_calls_in_this_process": 0,
    }


def _access(arguments: dict) -> str | None:
    profile = arguments.get("profile")
    if profile is None:
        return None
    if not isinstance(profile, dict):
        raise KbError(403, "SOURCE_FORBIDDEN", "Профиль доступа записан непонятно.")
    effects = set(profile.get("effects") or [])
    if "raw" in effects or "read" in effects:
        return "raw"
    if "derived" in effects:
        return "derived"
    raise KbError(403, "SOURCE_FORBIDDEN", "Нет права читать это знание.")


def _search(arguments: dict) -> dict:
    access = _access(arguments)
    query = str(arguments.get("query") or "")
    kind, origin = _filters(arguments.get("filters"))
    limit = arguments.get("limit") if isinstance(arguments.get("limit"), int) and not isinstance(arguments.get("limit"), bool) else 8
    limit = max(1, min(limit, 20))
    cursor = arguments.get("cursor") if isinstance(arguments.get("cursor"), str) else None
    db = connect()
    try:
        hits = [] if access == "derived" else поиск_в_знаниях(query)["hits"][:limit]
        found = list_articles(db, query, kind, origin, limit, cursor)
    finally:
        db.close()
    compact = []
    for item in found["articles"]:
        row = {"id": item["id"], "title": item["title"], "kind": item["kind_label"], "source": item["source_label"], "version": item["version"]}
        if access == "raw":
            row["body"] = item.get("lead") or ""
        compact.append(row)
    return {
        "model_called": False,
        "hits": hits,
        "articles": compact,
        "next_cursor": found.get("next_cursor"),
        "uncertainties": [],
    }


def _read(arguments: dict) -> dict:
    access = _access(arguments)
    context_id = _context(arguments.get("context_id"))
    explicit_context = arguments.get("context_id") not in (None, "")
    version = arguments.get("version") or None
    db = connect()
    transfer = None
    try:
        article = read_article(
            db,
            str(arguments.get("knowledge_id") or ""),
            version if isinstance(version, int) and not isinstance(version, bool) and version else None,
        )
        competency = article["levels"].get("competency")
        if competency and access != "derived":
            from uchenik.mcp_tools import method_transfer
            transfer = method_transfer(db, competency["id"], context_id if explicit_context else "")
    finally:
        db.close()
    result = {
        "model_called": False,
        "id": article["id"],
        "version": article["version"],
        "title": article["title"],
        "source": article["source_label"],
        "source_refs": article["source_refs"],
        "body": "" if access == "derived" else article["body"],
        "uncertainty": article["uncertainty"],
        "links": [{"id": item["id"], "title": item["title"], "kind": item["kind_label"]} for item in article["links"]],
    }
    if transfer is not None:
        result.update(method=transfer["competency"], corrections=transfer["corrections"],
                      context_id=context_id if explicit_context else None,
                      representation=transfer["representation"])
        for ref in transfer["source_refs"]:
            if ref not in result["source_refs"]:
                result["source_refs"].append(ref)
    if access == "derived":
        result["derived"] = True
    elif access == "raw":
        result["raw"] = True
    return result


def _dialog(arguments: dict) -> dict:
    from uchenik.dialogue import reply

    message = str(arguments.get("message") or "")
    context_id = _context(arguments.get("context_id"))
    db = connect()
    try:
        db.execute('BEGIN IMMEDIATE')
        found = reply(db, message, use_model=False, context_id=context_id, commit=False)
        from uchenik.mcp_tasks import record_local_query
        task_id = record_local_query(db, message, context_id, found, within_transaction=True) if found.get("status") == "completed" else None
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    hits = [
        {"title": item.get("title"), "source": item.get("source"), "snippet": item.get("snippet"),
         "document_id": item.get("document_id"), "sha256": item.get("sha256")}
        for item in found.get("hits") or []
    ]
    return {
        "status": found.get("status"),
        "task_id": task_id,
        "context_id": context_id,
        "summary": found.get("answer") or "",
        "answer_mode": found.get("answer_mode"),
        "sources": found.get("sources") or [],
        "hits": hits,
        "model_called": False,
        "uncertainties": [],
    }


def _proposals() -> dict:
    db = connect()
    try:
        found = list_proposals(db, "", 20, 0)
    finally:
        db.close()
    return {"model_called": False, "proposals": found["proposals"], "can_approve": False}


def _proposal(proposal_id: str) -> dict:
    db = connect()
    try:
        proposal = read_proposal(db, proposal_id)
    finally:
        db.close()
    proposal.pop("messages", None)
    proposal["model_called"] = False
    proposal["can_approve"] = False
    return proposal


def _filters(value) -> tuple[str, str]:
    if not isinstance(value, dict):
        return "", ""
    kind = str(value.get("kind") or "")
    origin = str(value.get("origin") or "")
    return kind, origin


def _text(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _result(ident, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def _error(ident, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32600, "message": message}}
