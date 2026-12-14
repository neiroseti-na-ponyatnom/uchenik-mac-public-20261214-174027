"""Локальные маршруты энциклопедии, навыков и проектов."""

from __future__ import annotations

import re
from urllib.parse import parse_qs

from uchenik.kb.articles import list_articles, prepare_delete, read_article, revise, search_view
from uchenik.kb.errors import KbError, fail_body, ok_body
from uchenik.kb.practice import cancel_practice, confirm_practice, queue_practice, read_practice
from uchenik.kb.qualify import confirm_qualification, evaluate_transfer, queue_qualification
from uchenik.kb.proposals import (
    challenge,
    confirm,
    defer,
    discuss,
    list_proposals,
    read_execution,
    read_proposal,
    reject,
    revoke,
    rollback,
)
from uchenik.kb.skills import list_competencies, read_competency
from uchenik.store import connect

_ID = r"[0-9a-fA-F-]{16,80}"


def handle_get(handler, parsed) -> bool:
    path = parsed.path
    if not _known(path):
        return False
    db = connect()
    try:
        query = parse_qs(parsed.query)
        if path == "/v1/knowledge":
            handler._send(
                200,
                search_view(
                    db,
                    _first(query, "q"),
                    _first(query, "kind"),
                    _first(query, "origin"),
                    _int(query, "limit", 20),
                    _first(query, "cursor") or None,
                ),
            )
            return True
        found = re.fullmatch(rf"/v1/knowledge/({_ID})", path)
        if found:
            version = _optional_int(query, "version")
            data = read_article(db, found.group(1), version)
            section = _first(query, "section")
            if section:
                data = _section(data, section)
            handler._send(200, ok_body(data["title"], data, entity_id=data["id"], version=data["version"]))
            return True
        if path == "/v1/competencies":
            data = list_competencies(db, _first(query, "status"), _int(query, "limit", 20), _offset(query))
            summary = "Навыки из уроков." if data["competencies"] else "Навыков пока нет."
            handler._send(200, ok_body(summary, data))
            return True
        found = re.fullmatch(rf"/v1/competencies/({_ID})", path)
        if found:
            data = read_competency(db, found.group(1))
            handler._send(200, ok_body(data["title"], data, entity_id=data["id"], version=data["version"]))
            return True
        if path == "/v1/proposals":
            data = list_proposals(db, _first(query, "status"), _int(query, "limit", 20), _offset(query))
            summary = "Проекты ждут твоего решения." if data["proposals"] else "Проектов пока нет."
            handler._send(200, ok_body(summary, data))
            return True
        found = re.fullmatch(rf"/v1/proposals/({_ID})", path)
        if found:
            data = read_proposal(db, found.group(1), _optional_int(query, "version"))
            handler._send(200, ok_body(data["title"], data, entity_id=data["id"], version=data["version"]))
            return True
        found = re.fullmatch(rf"/v1/practice/({_ID})", path)
        if found:
            data = read_practice(db, found.group(1))
            handler._send(200, ok_body(data["summary"], data, entity_id=data["id"], version=data["version"]))
            return True
        found = re.fullmatch(rf"/v1/executions/({_ID})", path)
        if found:
            data = read_execution(db, found.group(1))
            handler._send(200, ok_body(data["summary"], data, entity_id=data["id"], version=data["version"]))
            return True
        handler._send(404, fail_body(KbError(404, "NOT_FOUND", "Нет такой записи.")))
    except KbError as exc:
        handler._send(exc.status, fail_body(exc))
    except Exception:
        handler._send(500, fail_body(KbError(500, "CONFLICT", "Не получилось прочитать записи.", "Повтори.")))
    finally:
        db.close()
    return True


def handle_post(handler, parsed, payload: dict) -> bool:
    path = parsed.path
    if not _known(path) and path not in {"/v1/practice", "/v1/practice/model", "/v1/qualifications", "/v1/qualifications/transfer", "/v1/human-approval/challenge", "/v1/human-approval/confirm"} and not re.fullmatch(rf"/v1/qualifications/{_ID}/confirm", path):
        return False
    actor = _actor(handler)
    key = handler.headers.get("Idempotency-Key") or ""
    db = connect()
    try:
        found = re.fullmatch(rf"/v1/knowledge/({_ID})/revisions", path)
        if found:
            if actor != "human":
                raise KbError(403, "FORBIDDEN", "Уточнить запись может только человек в окне Ученика.")
            handler._send(200, revise(db, found.group(1), payload, key))
            return True
        found = re.fullmatch(rf"/v1/knowledge/({_ID})/delete", path)
        if found:
            if actor != "human":
                raise KbError(403, "FORBIDDEN", "Убрать запись может только человек в окне Ученика.")
            handler._send(200, prepare_delete(db, found.group(1), payload, key))
            return True
        if path == "/v1/practice/model":
            from uchenik.kb.practice import model_practice
            handler._send(200, model_practice(db, payload, key, actor))
            return True
        if path == "/v1/practice":
            handler._send(200, queue_practice(db, payload, key, actor))
            return True
        found = re.fullmatch(rf"/v1/practice/({_ID})/confirm", path)
        if found:
            handler._send(200, confirm_practice(db, found.group(1), payload, key, actor))
            return True
        found = re.fullmatch(rf"/v1/practice/({_ID})/cancel", path)
        if found:
            handler._send(200, cancel_practice(db, found.group(1), payload, key))
            return True
        if path == "/v1/qualifications/transfer":
            handler._send(200, evaluate_transfer(db, payload, actor, key))
            return True
        if path == "/v1/qualifications":
            handler._send(200, queue_qualification(db, str(payload.get("competency_id") or ""), key, actor, payload))
            return True
        found = re.fullmatch(rf"/v1/qualifications/({_ID})/confirm", path)
        if found:
            handler._send(200, confirm_qualification(db, found.group(1), payload, key, actor))
            return True
        found = re.fullmatch(rf"/v1/proposals/({_ID})/discuss", path)
        if found:
            handler._send(200, discuss(db, found.group(1), payload, key, actor))
            return True
        found = re.fullmatch(rf"/v1/proposals/({_ID})/defer", path)
        if found:
            handler._send(200, defer(db, found.group(1), payload, key, actor))
            return True
        found = re.fullmatch(rf"/v1/proposals/({_ID})/reject", path)
        if found:
            handler._send(200, reject(db, found.group(1), payload, key, actor))
            return True
        if path == "/v1/human-approval/challenge":
            handler._send(200, challenge(db, payload, key, actor))
            return True
        if path == "/v1/human-approval/confirm":
            handler._send(200, confirm(db, payload, key, actor))
            return True
        found = re.fullmatch(rf"/v1/human-approval/({_ID})/revoke", path)
        if found:
            handler._send(200, revoke(db, found.group(1), payload, key, actor))
            return True
        found = re.fullmatch(rf"/v1/executions/({_ID})/rollback", path)
        if found:
            handler._send(200, rollback(db, found.group(1), payload, key, actor))
            return True
        if _known(path):
            handler._send(404, fail_body(KbError(404, "NOT_FOUND", "Нет такого действия.")))
            return True
        return False
    except KbError as exc:
        handler._send(exc.status, fail_body(exc))
        return True
    except Exception:
        handler._send(500, fail_body(KbError(500, "CONFLICT", "Не получилось выполнить действие.", "Повтори.")))
        return True
    finally:
        db.close()


def _known(path: str) -> bool:
    if path in {"/v1/knowledge", "/v1/competencies", "/v1/proposals"}:
        return True
    return bool(
        re.fullmatch(
            rf"/v1/(knowledge|competencies|proposals|practice|executions)/{_ID}(/.*)?",
            path,
        )
    )


def _actor(handler) -> str:
    # Право человека даёт только секрет окна. Заголовок роли не читается.
    return "human" if getattr(handler, "uchenik_role", "") == "human" else "machine"


def _first(query: dict, name: str) -> str:
    return (query.get(name) or [""])[0]


def _int(query: dict, name: str, default: int) -> int:
    raw = _first(query, name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise KbError(400, "VALIDATION_REQUIRED", "Непонятный размер списка.") from exc


def _offset(query: dict) -> int:
    raw = _first(query, "cursor")
    if not raw:
        return 0
    try:
        number = int(raw)
    except ValueError as exc:
        raise KbError(400, "VALIDATION_REQUIRED", "Страница списка устарела.") from exc
    if number < 0:
        raise KbError(400, "VALIDATION_REQUIRED", "Страница списка устарела.")
    return number


def _optional_int(query: dict, name: str) -> int | None:
    raw = _first(query, name)
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise KbError(400, "VALIDATION_REQUIRED", "Непонятный номер версии.") from exc


def _section(data: dict, section: str) -> dict:
    allowed = {
        "body": {"id": data["id"], "version": data["version"], "body": data["body"], "body_from": data["body_from"]},
        "links": {"id": data["id"], "version": data["version"], "links": data["links"]},
        "versions": {"id": data["id"], "version": data["version"], "versions": data["versions"]},
    }
    if section not in allowed:
        raise KbError(400, "VALIDATION_REQUIRED", "Такой части записи нет.")
    picked = allowed[section]
    picked["title"] = data["title"]
    return picked
