from __future__ import annotations


class KbError(Exception):
    def __init__(self, status: int, code: str, detail: str, next_action: str = "", data: dict | None = None):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.next_action = next_action
        self.data = data or {}


def fail_body(exc: KbError) -> dict:
    return {
        "schema_version": 1,
        "status": "failed",
        "entity_id": None,
        "task_id": None,
        "context_id": None,
        "version": None,
        "summary": exc.detail,
        "data": exc.data,
        "evidence_refs": [],
        "next_cursor": None,
        "error": {"code": exc.code, "detail": exc.detail, "next_action": exc.next_action},
        "model_called": getattr(exc, "model_called", getattr(exc, "dispatched", False)),
        "hits": [],
    }


def ok_body(
    summary: str,
    data: dict,
    *,
    entity_id: str | None = None,
    task_id: str | None = None,
    version: int | None = None,
    evidence: list | None = None,
    status: str = "ok",
    hits: list | None = None,
) -> dict:
    return {
        "schema_version": 1,
        "status": status,
        "entity_id": entity_id,
        "task_id": task_id,
        "context_id": data.get("context_id") if isinstance(data, dict) else None,
        "version": version,
        "summary": summary,
        "data": data,
        "evidence_refs": evidence or [],
        "next_cursor": data.get("next_cursor") if isinstance(data, dict) else None,
        "error": None,
        "model_called": False,
        "hits": hits if hits is not None else [],
    }
