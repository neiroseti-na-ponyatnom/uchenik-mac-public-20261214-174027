"""Контракт экрана после обучения и прав курса. Экраны рисует другая ветка."""

from __future__ import annotations

import re
from urllib.parse import parse_qs

from uchenik.brain_link import brain_status, recall_context
from uchenik.coursebook import create_plan, create_source, grant_rights, lesson_coverage, preflight_session, revoke_rights, rights_for
from uchenik.kb.changes import apply_change, dismiss, outcome, prepare_add, prepare_create, revoke_change, rollback_change
from uchenik.ledger import close, note, resume
from uchenik.webinar_plan import add_lesson, cancel_lesson, change_lesson, claim, lessons, rules, tick
from uchenik.kb.errors import KbError, fail_body, ok_body
from uchenik.kb.http import _actor
from uchenik.store import connect

_ID = r"[0-9a-fA-F-]{16,80}"


def try_get(handler, parsed) -> bool:
    path = parsed.path
    found = re.fullmatch(rf"/v1/lessons/({_ID}|[^/]{{1,200}})/coverage", path)
    if path not in {"/v1/learning/outcome", "/v1/courses", "/v1/webinar/plan", "/v1/brain", "/v1/ledger", "/v1/rights"} and not found:
        return False
    db = connect()
    try:
        if path == "/v1/learning/outcome":
            data = outcome(db)
            summary = "Есть, чему научились." if data["studied"] else "Изученного пока нет."
            handler._send(200, ok_body(summary, data))
        elif path == "/v1/courses":
            rows = db.execute("SELECT id, origin, title, state, version FROM learning_sources ORDER BY created_utc").fetchall()
            courses = [dict(row) for row in rows]
            for source in courses:
                from uchenik.coursebook import _within_origin
                source['lessons'] = [dict(lesson) for lesson in db.execute('SELECT id,title,url,state FROM learning_lessons ORDER BY position')
                                     if _within_origin(lesson['url'], source['origin']) and lesson['state'] not in {'locked', 'unknown'}]
            handler._send(200, ok_body("Школы.", {"courses": courses}))
        elif path == "/v1/webinar/plan":
            from uchenik.webinar_plan import schedule_runtime_status
            handler._send(200, ok_body("Расписание.", {"lessons": lessons(), "rules": rules(), "runtime": schedule_runtime_status()}))
        elif path == "/v1/brain":
            handler._send(200, ok_body("Мозг.", brain_status()))
        elif path == "/v1/rights":
            from uchenik.kb.ops import human_only
            human_only(_actor(handler))
            query = parse_qs(parsed.query)
            origin = query.get("origin", [""])[0]
            source_id = query.get("source_id", [None])[0]
            lesson_id = query.get("lesson_id", [None])[0]
            handler._send(200, ok_body("Разрешение источника.", {"rights": rights_for(db, origin, source_id=source_id, lesson_id=lesson_id)}))
        elif path == "/v1/ledger":
            handler._send(200, ok_body("Журнал.", resume()))
        else:
            data = lesson_coverage(db, found.group(1))
            handler._send(200, ok_body(data.get("title") or "Урок", data, entity_id=data.get("id")))
    except KbError as exc:
        handler._send(exc.status, fail_body(exc))
    except ValueError as exc:
        handler._send(400, fail_body(KbError(400, 'VALIDATION_REQUIRED', str(exc))))
    finally:
        db.close()
    return True


def try_post(handler, parsed, payload: dict) -> bool:
    path = parsed.path
    action = None
    found_apply = re.fullmatch(rf"/v1/changes/({_ID})/apply", path)
    found_rollback = re.fullmatch(rf"/v1/change-executions/({_ID})/rollback", path)
    found_revoke = re.fullmatch(rf"/v1/change-approvals/({_ID})/revoke", path)
    found_cancel = re.fullmatch(rf"/v1/schedules/({_ID})/cancel", path)
    found_authorize = re.fullmatch(rf"/v1/schedules/({_ID})/authorize", path)
    found_rights_revoke = re.fullmatch(rf"/v1/rights/({_ID})/revoke", path)
    found_preflight = re.fullmatch(rf"/v1/sessions/({_ID})/preflight", path)
    if path == "/v1/learning/dismiss":
        action = "dismiss"
    elif path == "/v1/learning/add":
        action = "add"
    elif path == "/v1/learning/create":
        action = "create"
    elif path == "/v1/brain/search":
        action = "brain_search"
    elif path == "/v1/rights":
        action = "rights"
    elif found_rights_revoke:
        action = "revoke_rights"
    elif path == "/v1/sources":
        action = "source"
    elif path == "/v1/learning-plans":
        action = "plan"
    elif found_apply:
        action = "apply"
    elif found_rollback:
        action = "rollback"
    elif found_revoke:
        action = "revoke"
    elif path == "/v1/webinar/plan":
        action = "plan_webinar"
    elif path == "/v1/ledger":
        action = "ledger"
    elif path == "/v1/schedules":
        action = "schedule"
    elif found_authorize:
        action = 'authorize_schedule'
    elif found_cancel:
        action = "cancel_schedule"
    elif path == '/v1/sessions/start':
        action = 'start_session'
    elif found_preflight:
        action = "preflight"
    else:
        return False
    db = connect()
    try:
        actor = _actor(handler)
        key = handler.headers.get("Idempotency-Key") or ""
        if action == "dismiss":
            body = dismiss(db, payload, key, actor)
        elif action == "add":
            body = prepare_add(db, payload, key, actor)
        elif action == "create":
            body = prepare_create(db, payload, key, actor)
        elif action == "brain_search":
            data = recall_context(payload.get("query"), payload.get("limit", 3))
            body = ok_body("Контекст из Мозга." if data.get("connected") else data["reason"], data)
        elif action == "rights":
            body = grant_rights(db, payload, key, actor)
        elif action == "revoke_rights":
            body = revoke_rights(db, found_rights_revoke.group(1), payload, key, actor)
        elif action == "source":
            body = create_source(db, payload, key, actor)
        elif action == "plan":
            body = create_plan(db, payload, key, actor)
        elif action == "apply":
            body = apply_change(db, found_apply.group(1), payload, key, actor)
        elif action == "revoke":
            body = revoke_change(db, found_revoke.group(1), payload, key, actor)
        elif action == "plan_webinar":
            body = _webinar_action(payload)
        elif action == "schedule":
            body = _schedule_add(db, payload)
        elif action == 'authorize_schedule':
            from uchenik.webinar_plan import authorize_execution
            body = authorize_execution(db, found_authorize.group(1), payload, actor)
        elif action == "cancel_schedule":
            body = _schedule_cancel(found_cancel.group(1), payload)
        elif action == 'start_session':
            from uchenik.coursebook import start_session
            body = start_session(db, payload, actor)
        elif action == "preflight":
            body = preflight_session(db, found_preflight.group(1))
        else:
            body = _ledger_action(payload) if action == "ledger" else rollback_change(db, found_rollback.group(1), payload, key, actor)
        handler._send(200, body)
    except KbError as exc:
        handler._send(exc.status, fail_body(exc))
    except ValueError as exc:
        handler._send(400, fail_body(KbError(400, "VALIDATION_REQUIRED", str(exc))))
    except Exception:
        handler._send(500, fail_body(KbError(500, "CONFLICT", "Не получилось выполнить действие.", "Повтори.")))
    finally:
        db.close()
    return True


def learning_patch(handler, parsed, payload: dict) -> bool:
    found = re.fullmatch(rf"/v1/schedules/({_ID})", parsed.path)
    if not found:
        return False
    try:
        handler._send(200, _schedule_change(found.group(1), payload))
    except ValueError as exc:
        handler._send(400, fail_body(KbError(400, "VALIDATION_REQUIRED", str(exc))))
    except KbError as exc:
        handler._send(exc.status, fail_body(exc))
    return True


def _schedule_add(db, payload: dict) -> dict:
    source = db.execute("SELECT id FROM learning_sources WHERE id=?", (str(payload.get("source_id") or ""),)).fetchone()
    if source is None:
        raise KbError(403, "SOURCE_FORBIDDEN", "Сначала запиши школу. Чужой адрес не ставлю.")
    if str(payload.get("budget_id") or "0") not in {"0", "local"}:
        raise KbError(400, "VALIDATION_REQUIRED", "Платный вызов не включаю.")
    item = add_lesson(
        {
            "local": payload.get("start_local"),
            "tz": payload.get("timezone"),
            "minutes": int(payload.get("minutes", 60)),
            "join_before": int(payload.get("join_before", 10)),
            "join_after": int(payload.get("join_after", 15)),
            "fold": payload.get("fold"),
            "source_id": source["id"],
            "end_condition": payload.get("end_condition") or "once",
            "recurrence": payload.get("recurrence"),
            "scope_id": payload.get("scope_id") or "course",
            "budget_id": "0",
        }
    )
    return ok_body("Занятие поставлено.", {"lesson": item}, entity_id=item["id"], version=item["version"])


def _schedule_change(plan_id: str, payload: dict) -> dict:
    spec = {"expected_version": payload.get("expected_version")}
    for source, target in (("start_local", "local"), ("timezone", "tz"), ("minutes", "minutes"), ("end_condition", "end_condition"), ("fold", "fold"), ("recurrence", "recurrence"), ("join_before", "join_before"), ("join_after", "join_after")):
        if source in payload:
            spec[target] = payload[source]
    item = change_lesson(plan_id, spec)
    return ok_body("Расписание изменено.", {"lesson": item}, entity_id=item["id"], version=item["version"])


def _schedule_cancel(plan_id: str, payload: dict) -> dict:
    item = cancel_lesson(plan_id, int(payload.get("expected_version") or 0))
    summary = "Новые входы отменены. Занятие уже идёт; для прекращения восприятия нажми «Стоп»." if item.get("stop_required") else "Занятие отменено."
    return ok_body(summary, {"lesson": item}, entity_id=item["id"], version=item["version"])


def _webinar_action(payload: dict) -> dict:
    kind = str(payload.get("action") or "add")
    if kind == "add":
        return ok_body("Занятие поставлено.", {"lesson": add_lesson(payload)})
    if kind == "claim":
        item = claim(str(payload.get("id") or ""), str(payload.get("decision") or ""), payload.get("now"))
        return ok_body("Допуск записан.", {"lesson": item})
    if kind == "tick":
        return ok_body("Расписание.", {"lessons": tick(payload.get("now"))})
    raise ValueError("Не понял действие с занятием.")


def _ledger_action(payload: dict) -> dict:
    kind = str(payload.get("action") or "resume")
    if kind == "note":
        item = note(
            str(payload.get("id") or ""),
            str(payload.get("text") or ""),
            str(payload.get("reason") or ""),
            str(payload.get("doc_hash") or ""),
        )
        return ok_body("Шаг записан.", {"item": item})
    if kind == "close":
        item = close(str(payload.get("id") or ""), str(payload.get("evidence") or ""))
        return ok_body("Пункт закрыт доказательством.", {"item": item})
    return ok_body("Журнал.", resume())
