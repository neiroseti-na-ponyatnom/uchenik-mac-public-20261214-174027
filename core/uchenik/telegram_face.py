"""Окно и бот говорят с одним и тем же Telegram."""

from __future__ import annotations

from datetime import datetime

from uchenik.store import finish_task, new_task
from uchenik.telegram_bot import (
    add_reminder,
    bot_public,
    connect_bot,
    disconnect_bot,
    handle_phrase,
    open_challenge,
    reminders_public,
)
from uchenik.telegram_read import public_status, revoke_source, save_api, set_plan
from uchenik.telegram_use import connect_from_form, desktop_ready
from uchenik.telegram_vault import VaultError


def status() -> dict:
    try:
        base = public_status()
    except ValueError as exc:
        base = {"api_set": False, "read_only": True, "live": False, "note": str(exc), "plan": None}
    try:
        base["bot"] = bot_public()
    except VaultError as exc:
        base["bot"] = {"connected": False, "token_set": False, "pairing": False, "pairing_code": None, "note": str(exc)}
    base["reminders"] = reminders_public()
    ready = desktop_ready()
    base["desktop"] = ready
    # Файл защищённой сессии — не проверка авторизации или чтения источника.
    base["live"] = False
    if ready and not base.get("revoked"):
        base["note"] = "Вход Telegram сохранён. Авторизация и чтение выбранных источников ещё не проверены."
    return base


def post(db, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Не понял запрос.")
    if payload.get("desktop"):
        connect_from_form(
            passcode=str(payload.get("passcode") or ""),
            password=str(payload.get("password") or ""),
        )
        result = status()
        result["summary"] = "Telegram подключён."
        return result
    if payload.get("bot_clear"):
        disconnect_bot()
        return status()
    if payload.get("revoke") or payload.get("clear"):
        revoke_source()
        return status()
    token = payload.get("bot_token")
    if isinstance(token, str) and token.strip():
        connect_bot(token)
        return status()
    if payload.get("api_id") or payload.get("api_hash"):
        save_api(str(payload.get("api_id") or ""), str(payload.get("api_hash") or ""), consent=bool(payload.get("consent")))
        return status()
    if isinstance(payload.get("selection"), dict):
        set_plan(payload["selection"])
        return status()
    if "pull" in payload:
        from uchenik.telegram_read import confirmed_read

        # Reject missing/stale click revisions at the API boundary as well.
        confirmed_read(payload["pull"])
        from uchenik.telegram_adapter import pull_desktop

        result = pull_desktop(db, payload["pull"])
        result["telegram"] = status()
        return result
    reminder = payload.get("reminder")
    if isinstance(reminder, dict):
        due = _due(reminder.get("due_utc"))
        item = add_reminder(text=str(reminder.get("text") or "Практика"), due=due)
        task_id = new_task(db, "reminder", "Напоминание о практике")
        finish_task(db, task_id, "queued", "Напоминание поставлено.", item["due_utc"])
        db.commit()
        result = status()
        result["reminder"] = item
        result["task_id"] = task_id
        return result
    if isinstance(payload.get("phrase"), str):
        result = handle_phrase(db, payload["phrase"], origin="окно", allow_model=True)
        result["telegram"] = status()
        return result
    challenge = payload.get("challenge")
    if isinstance(challenge, dict):
        opened = open_challenge(
            title=str(challenge.get("title") or "Подтверждение"),
            version=str(challenge.get("version") or ""),
            digest=str(challenge.get("digest") or ""),
        )
        result = status()
        result["challenge"] = opened
        return result
    raise ValueError("Не понял, что сделать с Telegram.")


def _due(value) -> datetime | None:
    if not value:
        return None
    try:
        found = datetime.fromisoformat(str(value))
    except ValueError:
        raise ValueError("Дата напоминания записана неверно.") from None
    if found.tzinfo is None:
        found = found.astimezone()
    return found
