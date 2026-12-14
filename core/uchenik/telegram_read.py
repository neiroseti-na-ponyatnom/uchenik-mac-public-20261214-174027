"""Чтение учебных каналов по правилам Штирлица, без его файлов и без чужих ключей.

Только явно выбранный канал, только если это broadcast и ID совпал.
Личные чаты и боты не читаются. Учебная группа — только после отдельного разрешения.
Отправки нет. Живой вход здесь не запускается.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from uchenik.paths import data_dir
from uchenik.secret_file import delete_secret, is_private, read_secret, secret_path, write_secret
from uchenik.store import add_document, finish_task, new_task
from uchenik.telegram_borrow import BORROW
from uchenik.telegram_state import fresh, load, update

_HASH = re.compile(r"^[a-fA-F0-9]{32}$")
_APP_ID = re.compile(r"^[0-9]{1,10}$")
_EPOCH = "1970-01-01T00:00:00+00:00"


class FloodWait(Exception):
    def __init__(self, seconds: int) -> None:
        super().__init__("flood")
        self.seconds = max(0, int(seconds))


def _api_path():
    return secret_path("telegram.api")


def _api_ready() -> bool:
    found = _load_api()
    return bool(found and found.get("api_id") and found.get("api_hash"))


def _load_api() -> dict | None:
    raw = read_secret("telegram.api")
    if not raw:
        return None
    try:
        found = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(found, dict):
        return None
    return found


def _drop_stray() -> None:
    """Старый файл из каталога данных, если сессия уже лежит в LOCALAPPDATA."""
    stray = data_dir() / "telegram.api"
    current = _api_path()
    try:
        same = stray.resolve() == current.resolve()
    except OSError:
        same = False
    if same:
        return
    if stray.is_symlink():
        raise ValueError("Старый файл Telegram — ссылка. Он не прочитан и не удалён.")
    if stray.exists():
        stray.unlink()


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Нужно время с часовым поясом.")
    return value.astimezone(timezone.utc).replace(microsecond=0)


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        found = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Дата записана неверно.") from None
    return _utc(found)


def _now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc).replace(microsecond=0)
    return _utc(now)


def _digest(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def public_status() -> dict:
    state = load()
    source = state["source"]
    plan = source.get("plan")
    view = None
    if isinstance(plan, dict):
        view = {
            "version": plan.get("version") or 0,
            "mode": plan.get("mode"),
            "start_utc": plan.get("start_utc"),
            "end_utc": plan.get("end_utc"),
            "sources": [
                {"id": item.get("id"), "title": item.get("title"), "kind": item.get("kind"), "peer_type": item.get("peer_type")}
                for item in plan.get("sources") or []
            ],
            "folders": [
                {"id": item.get("id"), "title": item.get("title"), "channel_ids": list(item.get("channel_ids") or [])}
                for item in plan.get("folders") or []
            ],
            "pending": list(source.get("pending_sources") or []),
        }
    return {
        "api_set": _api_ready(),
        "api_private": is_private(_api_path()) if _api_path().is_file() else False,
        "read_only": True,
        "live": False,
        "live_claim": BORROW["live"],
        "consent": bool(source.get("consent")),
        "generation": source.get("generation", 0),
        "revoked": bool(source.get("revoked")),
        "auth_required": bool(source.get("auth_required")),
        "rights": dict(source.get("rights") or {}),
        "plan": view,
        "gaps": list(source.get("gaps") or []),
        "flood_wait": _flood_active(_now(None)),
        "note": _note(source),
        "shtirlits_modified": False,
    }


def _note(source: dict) -> str:
    if source.get("revoked"):
        return "Доступ к учебным каналам отозван."
    return "Нажми «Подключить Telegram»."


def save_api(api_id: str, api_hash: str, *, consent: bool = False) -> dict:
    if not consent:
        raise ValueError("Нужно твоё согласие на отдельный вход. Чужие ключи Ученик не принимает.")
    ident = str(api_id or "").strip()
    digest = str(api_hash or "").strip()
    if not _APP_ID.fullmatch(ident) or not 0 < int(ident) < 2**31:
        raise ValueError("Номер приложения должен быть числом с официальной страницы.")
    if not _HASH.fullmatch(digest):
        raise ValueError("Ключ приложения — 32 знака с официальной страницы, без пробелов.")
    _drop_stray()
    write_secret("telegram.api", json.dumps({"api_id": ident, "api_hash": digest}).encode("utf-8"))
    update(_mark_consented)
    return public_status()


def _mark_consented(data: dict) -> None:
    data["source"]["consent"] = True
    data["source"]["revoked"] = False
    data["source"]["auth_required"] = False


def clear_api() -> dict:
    """Отозвать данные приложения. Уже сохранённые тексты остаются, если их разрешили хранить."""
    delete_secret("telegram.api")
    _drop_stray()

    def mutate(data: dict) -> None:
        data["source"]["generation"] = int(data["source"].get("generation", 0)) + 1
        data["source"]["consent"] = False
        data["source"]["revoked"] = True
        data["source"]["auth_required"] = False
        data["source"]["session_until"] = None
        data["source"]["flood_until"] = None
        data["source"]["rights"] = fresh()["source"]["rights"]
        data["source"]["plan"] = None
        data["source"]["cursors"] = {}
        data["source"]["pending_sources"] = []

    update(mutate)
    return public_status()


def revoke_source() -> dict:
    return clear_api()


def _peer_type(source: dict) -> str:
    kind, peer_type = source.get("kind"), source.get("peer_type")
    # Broadcast has only one possible Telegram namespace. Legacy group does not.
    if kind == "broadcast" and peer_type in {None, "channel"}:
        return "channel"
    if kind == "group" and peer_type in {"chat", "channel"}:
        return peer_type
    raise ValueError("Старый выбор группы неоднозначен. Выбери точный тип заново.")


def _source_key(source: dict) -> str:
    return f"{source['kind']}:{_peer_type(source)}:{source['id']}"


def model_may_quote(source: str) -> bool:
    """Согласие читать канал не разрешает отдавать его текст модели."""
    text = str(source or "")
    if not (text.startswith("telegram:канал:") or text.startswith("telegram:группа:")):
        return True
    state = load()["source"]
    if state.get("revoked") or not state.get("consent"):
        return False
    parts = text.split(":")
    kind = "broadcast" if parts[1] == "канал" else "group"
    if len(parts) >= 5 and parts[2] in {"chat", "channel"}:
        peer_type, ident, message_id = parts[2:5]
    elif len(parts) >= 4 and kind == "broadcast":
        # Only old broadcast documents are unambiguous; never guess old group.
        peer_type, ident, message_id = "channel", parts[2], parts[3]
    else:
        return False
    if not ident.isdigit() or not message_id.isdigit():
        return False
    plan = state.get("plan") or {}
    try:
        selected = any(item.get("id") == ident and item.get("kind") == kind and _peer_type(item) == peer_type
                       for item in plan.get("sources") or [])
    except ValueError:
        return False
    if not selected:
        return False
    rights = state.get("rights") or {}
    return bool(rights.get("read") and rights.get("infer") and rights.get("external_model"))


def is_chosen_broadcast(entity, expected_id: str) -> bool:
    return bool(getattr(entity, "broadcast", False)) and str(getattr(entity, "id", "")) == str(expected_id)


def texts_from_messages(channel_id: str, messages: list) -> dict:
    """Только непустой текст выбранного канала. Медиа без текста не выдаются за содержание."""
    posts = []
    skipped = 0
    seen = set()
    for message in messages:
        chat = getattr(message, "chat", None)
        if chat is not None and not is_chosen_broadcast(chat, channel_id):
            skipped += 1
            continue
        body = str(getattr(message, "message", None) or getattr(message, "text", None) or "").strip()
        if not body:
            skipped += 1
            continue
        message_id = getattr(message, "id", None)
        if type(message_id) is not int:
            skipped += 1
            continue
        key = (str(channel_id), message_id)
        if key in seen:
            continue
        seen.add(key)
        posts.append({"channel_id": str(channel_id), "message_id": message_id, "text": body})
    return {"posts": posts, "skipped": skipped, "read_only": True}


def channels_from_folder(peers: list, entities: dict) -> dict:
    """Каналы из явно перечисленных элементов. Группы и люди пропускаются."""
    kept = []
    skipped = 0
    for peer in peers:
        kind = getattr(peer, "kind", "")
        ident = str(getattr(peer, "id", ""))
        if kind != "channel":
            skipped += 1
            continue
        entity = entities.get(ident)
        if entity is None or not is_chosen_broadcast(entity, ident):
            skipped += 1
            continue
        kept.append({"id": ident, "title": str(getattr(entity, "title", "") or "Канал")[:160]})
    return {"channels": kept, "skipped": skipped, "read_only": True}


def _peer_key(peer: dict) -> tuple[str, str]:
    kind = str(peer.get("kind") or "")
    ident = str(peer.get("id") or "")
    if kind not in {"channel", "chat", "user", "bot"} or not ident.isdigit() or int(ident) <= 0:
        raise ValueError("Неизвестный элемент. Нужен устойчивый номер, название не заменяет его.")
    return kind, ident


def snapshot_folder(folder: dict) -> dict:
    """Снимок одной папки. Автоматические правила не раскрываются списком всех чатов."""
    if not isinstance(folder, dict):
        raise ValueError("Папка не указана.")
    folder_id = folder.get("id")
    if type(folder_id) is not int or folder_id <= 0:
        raise ValueError("Выбери конкретную папку.")
    if folder.get("automatic"):
        raise ValueError("У папки автоматические правила. Выбери папку, куда каналы добавлены вручную. Личные диалоги не просматриваются.")
    title = str(folder.get("title") or "Папка").strip()[:160] or "Папка"
    excluded = set()
    for peer in folder.get("exclude") or []:
        excluded.add(_peer_key(peer))
    channels = []
    skipped = 0
    seen = set()
    for peer in list(folder.get("include") or []) + list(folder.get("pinned") or []):
        if not isinstance(peer, dict):
            skipped += 1
            continue
        key = _peer_key(peer)
        if key in excluded or key in seen:
            continue
        seen.add(key)
        kind, ident = key
        if kind != "channel" or not peer.get("broadcast"):
            skipped += 1
            continue
        channels.append({"id": ident, "title": str(peer.get("title") or "Канал")[:160], "kind": "broadcast"})
    channels.sort(key=lambda item: item["id"])
    body = {"folder_id": folder_id, "channels": channels}
    return {
        "id": folder_id,
        "title": title,
        "channels": channels,
        "channel_ids": [item["id"] for item in channels],
        "skipped": skipped,
        "snapshot_sha256": _digest(body),
    }


def _qualify_group(group: dict) -> dict:
    if not isinstance(group, dict):
        raise ValueError("Группа не указана.")
    kind = str(group.get("kind") or "chat")
    if kind in {"user", "bot"} or group.get("broadcast"):
        raise ValueError("Личные чаты и боты не читаются.")
    if any(group.get(key) is not True for key in ("qualified", "participants_ok", "content_ok")):
        raise ValueError("Учебную группу нужно отметить отдельно: разрешение участников и право на материал. Иначе она не читается.")
    key_kind, ident = _peer_key({"kind": "chat", "id": group.get("id")})
    if key_kind != "chat":
        raise ValueError("Личные чаты и боты не читаются.")
    return {"id": ident, "title": str(group.get("title") or "Учебная группа")[:160], "kind": "group"}


def _rights(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("Нужно отдельно разрешить чтение.")
    if any(type(value) is not bool for key, value in raw.items()
           if key in {"metadata", "read", "retain", "infer", "external_model", "send"}):
        raise ValueError("Права должны быть отдельными явными галочками.")
    if raw.get("send"):
        raise ValueError("Ученик не отправляет сообщения в каналы и группы.")
    rights = {
        "metadata": True,
        "read": bool(raw.get("read")),
        "retain": bool(raw.get("retain")),
        "infer": bool(raw.get("infer")),
        "external_model": bool(raw.get("external_model")),
        "send": False,
    }
    if rights["external_model"] and not rights["infer"]:
        raise ValueError("Передачу модели нужно разрешить отдельно от чтения, вместе с разбором материала.")
    if not rights["read"]:
        raise ValueError("Сначала разреши чтение выбранных источников. Доступ к аккаунту сам по себе этого не даёт.")
    return rights


def set_plan(spec: dict, *, now: datetime | None = None) -> dict:
    if not isinstance(spec, dict):
        raise ValueError("План чтения не указан.")
    if spec.get("consent_read") is not True:
        raise ValueError("Нужно согласие читать именно эти источники.")
    state = load()["source"]
    generation = state.get("generation", 0)
    if spec.get("connection") == "desktop_vault" and (type(spec.get("expected_generation")) is not int or spec["expected_generation"] != generation):
        raise ValueError("Согласие уже изменилось. Обнови окно и подтверди выбор заново.")
    connection = None
    if spec.get("connection") == "desktop_vault":
        from uchenik.telegram_use import desktop_fingerprint

        connection = {"method": "desktop_vault", "sha256": desktop_fingerprint()}
    elif not state.get("consent") or not _api_ready():
        raise ValueError("Сначала сохрани свои данные приложения и согласие на отдельный вход.")
    current = 0
    if isinstance(state.get("plan"), dict):
        current = int(state["plan"].get("version") or 0)
    expected = spec.get("expected_version")
    if connection is not None and type(expected) is not int:
        raise ValueError("Обнови список перед подтверждением: нужна его точная версия.")
    if expected is not None and int(expected) != current:
        raise ValueError("Список источников уже изменился. Открой его ещё раз, ничего не прочитано.")
    mode = spec.get("mode")
    if mode not in {"once", "regular"}:
        raise ValueError("Выбери разовое чтение или только новые сообщения.")
    rights = _rights(spec.get("rights") or {})
    moment = _now(now)
    start = _parse_time(spec.get("start_utc")) or datetime.fromisoformat(_EPOCH)
    end = _parse_time(spec.get("end_utc"))
    if mode == "once" and end is None:
        end = moment  # A bounded historical selection must not grow between pulls.
    if end is not None and end > moment:
        raise ValueError("Будущий период нельзя выгрузить.")
    if end is not None and start >= end:
        raise ValueError("Начало периода должно быть раньше конца.")
    sources = []
    seen: set[tuple[str, str]] = set()
    for peer in spec.get("peers") or []:
        if not isinstance(peer, dict):
            raise ValueError("Источник указан не полностью.")
        kind = str(peer.get("kind") or "")
        if kind in {"user", "bot"}:
            raise ValueError("Личные чаты и боты не читаются.")
        if kind != "channel" or peer.get("broadcast") is not True:
            raise ValueError("Отдельно можно выбрать только канал. Группа подключается своим разрешением.")
        _, ident = _peer_key({"kind": "channel", "id": peer.get("id")})
        key = ("broadcast", ident)
        if key in seen:
            continue
        seen.add(key)
        item = {"id": ident, "title": str(peer.get("title") or "Канал")[:160], "kind": "broadcast", "peer_type": "channel"}
        if connection is not None:
            from uchenik.telegram_adapter import source_metadata
            item.update(source_metadata(dict(item, peer_type=peer.get("peer_type"), access_hash=peer.get("access_hash"))))
        sources.append(item)
    folders = []
    for folder in spec.get("folders") or []:
        snap = snapshot_folder(folder)
        for channel in snap["channels"]:
            key = ("broadcast", channel["id"])
            if key in seen:
                previous = next(item for item in sources if item["id"] == channel["id"] and item["kind"] == "broadcast")
                if previous["title"] != channel["title"]:
                    raise ValueError("Данные одного канала в папках расходятся. Обнови выбор.")
                continue
            seen.add(key)
            sources.append(channel)
        folders.append(
            {
                "id": snap["id"],
                "title": snap["title"],
                "channel_ids": snap["channel_ids"],
                "snapshot_sha256": snap["snapshot_sha256"],
            }
        )
    for group in spec.get("qualified_groups") or []:
        ready = _qualify_group(group)
        ready["peer_type"] = group.get("peer_type")
        _peer_type(ready)  # Reject ambiguous old group selections, never infer.
        if connection is not None:
            from uchenik.telegram_adapter import source_metadata
            ready.update(source_metadata(dict(ready, access_hash=group.get("access_hash"))))
        key = ("group", ready["peer_type"], ready["id"])
        if key in seen:
            continue
        seen.add(key)
        sources.append(ready)
    if not sources:
        raise ValueError("Выбери хотя бы один учебный канал или разрешённую группу. Все подписки сами не включаются.")
    if connection is not None:
        from uchenik.telegram_adapter import source_metadata

        if len(sources) > 32:
            raise ValueError("За один локальный запуск можно выбрать до 32 источников.")
        for item in sources:
            if "access_hash" not in item and item["kind"] == "broadcast":
                raise ValueError("У снимка папки нет точных metadata. Выбери её источники отдельно.")
            source_metadata(item)

    def mutate(data: dict) -> None:
        if data["source"].get("generation", 0) != generation:
            raise ValueError("Доступ отозван во время выбора. Нужно новое подтверждение.")
        stored_plan = data["source"].get("plan") or {}
        if int(stored_plan.get("version") or 0) != current:
            raise ValueError("Список источников уже изменился. Повтори выбор.")
        if connection is not None:
            if desktop_fingerprint() != connection["sha256"]:
                raise ValueError("Подключение сменилось во время выбора. Ничего не разрешено.")
            # This is source consent, not a side effect of desktop login.
            data["source"].update(consent=True, revoked=False, auth_required=False, session_until=None)
            if (stored_plan.get("connection") or {}).get("sha256") != connection["sha256"]:
                data["source"].update(cursors={}, seen={})
        range_changed = (stored_plan.get("start_utc") != start.isoformat()
                         or stored_plan.get("end_utc") != (None if end is None else end.isoformat())
                         or stored_plan.get("mode") != mode)
        retention_added = rights["retain"] and not (data["source"].get("rights") or {}).get("retain")
        if mode == "once" or range_changed or retention_added or stored_plan.get("identity_version") != 2:
            data["source"]["cursors"] = {}
        if retention_added or stored_plan.get("identity_version") != 2:
            data["source"]["seen"] = {}
        data["source"]["rights"] = rights
        data["source"]["pending_sources"] = []
        data["source"]["plan"] = {
            "version": current + 1,
            "generation": generation,
            "identity_version": 2,
            "mode": mode,
            "start_utc": start.isoformat(),
            "end_utc": None if end is None else end.isoformat(),
            "sources": sources,
            "folders": folders,
            "saved_utc": moment.isoformat(),
        }
        if connection is not None:
            data["source"]["plan"]["connection"] = connection

    update(mutate)
    return public_status()


def rescan_folder(folder: dict) -> dict:
    """Новые каналы в папке не добавляются молча."""
    snap = snapshot_folder(folder)
    plan = load()["source"].get("plan")
    if not isinstance(plan, dict):
        raise ValueError("Сначала сохрани выбор папки.")
    stored = next((item for item in plan.get("folders") or [] if item.get("id") == snap["id"]), None)
    if stored is None:
        raise ValueError("Эта папка не была выбрана. История не читалась.")
    old = set(stored.get("channel_ids") or [])
    new = set(snap["channel_ids"])
    extra = sorted(new - old)
    missing = sorted(old - new)

    def mutate(data: dict) -> None:
        data["source"]["pending_sources"] = extra
        if missing:
            data["source"]["gaps"].append(
                {
                    "folder_id": snap["id"],
                    "missing": missing,
                    "note": "Этих каналов больше нет в папке. Ученик не ищет их в других местах.",
                }
            )
            data["source"]["gaps"] = data["source"]["gaps"][-20:]

    update(mutate)
    return {"added": [], "pending": extra, "missing": missing, "unchanged": sorted(old & new), "read_only": True}


def note_session(until: datetime) -> None:
    """Отметка входа от будущего живого адаптера. Сама по себе сеть не открывается."""
    stamp = _utc(until).isoformat()

    def mutate(data: dict) -> None:
        data["source"]["session_until"] = stamp
        data["source"]["auth_required"] = False

    update(mutate)


def note_flood(seconds: int, now: datetime | None = None) -> None:
    moment = _now(now)
    until = (moment.timestamp() + max(0, int(seconds)))

    def mutate(data: dict) -> None:
        data["source"]["flood_until"] = datetime.fromtimestamp(until, timezone.utc).replace(microsecond=0).isoformat()

    update(mutate)


def _flood_active(now: datetime) -> bool:
    raw = load()["source"].get("flood_until")
    found = _parse_time(raw) if raw else None
    return bool(found and found > now)


def _session_blocked(now: datetime) -> bool:
    source = load()["source"]
    if source.get("auth_required") or source.get("revoked") or not source.get("consent"):
        return True
    until = _parse_time(source.get("session_until")) if source.get("session_until") else None
    if until is not None and until <= now:
        return True
    return False


def confirmed_read(request: dict) -> tuple[dict, dict]:
    """Bind one explicit human click to the full durable consent revision, locally."""
    if not isinstance(request, dict) or request.get("confirm_read") is not True:
        raise ValueError("Нужно отдельно нажать чтение сохранённого списка.")
    current = load()["source"]
    plan = current.get("plan")
    if not isinstance(plan, dict):
        raise ValueError("Сначала сохрани точный список источников и согласие.")
    generation = request.get("expected_generation")
    version = request.get("expected_version")
    if (type(generation) is not int or generation < 0
            or generation != current.get("generation", 0)
            or generation != plan.get("generation")
            or type(version) is not int or version != plan.get("version")):
        raise ValueError("Согласие или список изменились. Открой их ещё раз.")
    return deepcopy(plan), deepcopy(current.get("rights") or {})


def _read_block_reason(plan: dict, rights: dict, now: datetime, *, local_only: bool = False) -> str | None:
    """Повторная проверка того же допуска, не выдача нового права."""
    current = load()["source"]
    active_rights = current.get("rights") or {}
    if current.get("revoked") or not current.get("consent") or not active_rights.get("read") or active_rights.get("send"):
        return "forbidden"
    if (current.get("plan") != plan or active_rights != rights
            or current.get("generation", 0) != plan.get("generation", 0)):
        return "selection_changed"
    try:
        for item in plan.get("sources") or []:
            _peer_type(item)
    except ValueError:
        return "selection_requires_reconfirmation"
    connection = plan.get("connection") or {}
    if connection.get("method") == "desktop_vault":
        from uchenik.telegram_use import desktop_fingerprint

        try:
            if desktop_fingerprint() != connection.get("sha256"):
                return "connection_changed"
        except Exception:
            return "connection_unavailable"
    if _session_blocked(now):
        return "authorization_required"
    if not local_only and _flood_active(now):
        return "flood_wait"
    return None


def _mark_auth_required() -> None:
    def mutate(data: dict) -> None:
        data["source"]["auth_required"] = True

    update(mutate)


def mark_deleted(source_id: str, message_id: int) -> dict:
    key = f"{source_id}:{int(message_id)}"

    def mutate(data: dict) -> None:
        deleted = list(data["source"].get("deleted") or [])
        if key not in deleted:
            deleted.append(key)
        data["source"]["deleted"] = deleted[-500:]
        data["source"]["gaps"].append(
            {"source_id": str(source_id), "message_id": int(message_id), "note": "Сообщение удалено. Восстанавливать его Ученик не будет."}
        )
        data["source"]["gaps"] = data["source"]["gaps"][-20:]

    update(mutate)
    task_note = "Сообщение удалено в Telegram. Восстанавливать его Ученик не будет."
    return {"deleted": True, "restored": False, "note": task_note}


def _record_gap(source_id: str, start: int, end: int) -> None:
    if end < start:
        return

    def mutate(data: dict) -> None:
        data["source"]["gaps"].append(
            {
                "source_id": str(source_id),
                "from_id": start,
                "to_id": end,
                "note": "Этих сообщений нет в полученном ряду. Ученик их не восстанавливает.",
            }
        )
        data["source"]["gaps"] = data["source"]["gaps"][-20:]

    update(mutate)


def ingest_messages(db, messages: list, *, now: datetime | None = None,
                    expected_plan: dict | None = None, expected_rights: dict | None = None,
                    scan_progress: dict | None = None) -> dict:
    """Принять уже полученные сообщения. Сеть не открывает и модель не вызывает."""
    moment = _now(now)
    source = load()["source"]
    if expected_plan is not None and (source.get("plan") != expected_plan or source.get("rights") != expected_rights):
        return {"saved": 0, "skipped": len(messages), "reason": "selection_changed", "model_called": False, "read_only": True}
    if not source.get("rights", {}).get("read") or source["rights"].get("send"):
        return {"saved": 0, "skipped": len(messages), "reason": "forbidden", "model_called": False, "read_only": True}
    if _session_blocked(moment):
        _mark_auth_required()
        reason = "authorization_required"
        return {"saved": 0, "skipped": len(messages), "reason": reason, "model_called": False, "read_only": True}
    plan = source.get("plan")
    if not isinstance(plan, dict):
        return {"saved": 0, "skipped": len(messages), "reason": "no_plan", "model_called": False, "read_only": True}
    catalog = list(plan.get("sources") or [])
    if any(item.get("kind") == "group" and item.get("peer_type") not in {"chat", "channel"} for item in catalog):
        return {"saved": 0, "reason": "selection_requires_reconfirmation", "model_called": False, "read_only": True}
    deleted = set(source.get("deleted") or [])
    grouped: dict[str, list[dict]] = {}
    skipped = 0
    for message in messages:
        if not isinstance(message, dict):
            skipped += 1
            continue
        peer = message.get("peer") if isinstance(message.get("peer"), dict) else {}
        if peer.get("kind") in {"user", "bot"}:
            skipped += 1
            continue
        ident = str(peer.get("id") or message.get("source_id") or "")
        matches = [item for item in catalog if item.get("id") == ident]
        if peer.get("broadcast") is True:
            matches = [item for item in matches if item.get("kind") == "broadcast"]
        elif peer.get("broadcast") is False:
            matches = [item for item in matches if item.get("kind") == "group"]
        matches = [item for item in matches if _peer_type(item) == peer.get("peer_type", "channel" if item.get("kind") == "broadcast" else None)]
        if len(matches) != 1:
            skipped += 1
            continue
        chosen = matches[0]
        message_id = message.get("message_id")
        if type(message_id) is not int or message_id <= 0:
            skipped += 1
            continue
        if f"{ident}:{message_id}" in deleted:
            skipped += 1
            continue
        body = str(message.get("text") or "").strip()
        if not body:
            skipped += 1
            continue
        grouped.setdefault(_source_key(chosen), []).append(
            {
                "message_id": message_id,
                "text": body,
                "title": chosen["title"],
                "kind": chosen["kind"],
                "peer_type": _peer_type(chosen),
                "source_id": ident,
            }
        )
    saved = 0
    edited = 0
    rights = dict(source["rights"])
    retain = bool(rights.get("retain"))
    pending_cursors = {}
    # Empty media messages also count as inspected, but are never invented as
    # text documents. Commit this bounded scan prefix with the same checks.
    allowed_keys = {_source_key(item) for item in catalog}
    for key, value in (scan_progress or {}).items():
        if key not in allowed_keys or type(value) is not int or value <= 0:
            raise ValueError("Прогресс чтения не принадлежит выбранному источнику.")
        previous = int((source.get("cursors") or {}).get(key, {}).get("last_message_id") or 0)
        pending_cursors[key] = {"last_message_id": max(previous, value), "updated_utc": moment.isoformat()}
    seen = dict(source.get("seen") or {})
    task_id = new_task(db, "telegram", "Учебный материал из Telegram")
    for cursor_key, rows in grouped.items():
        rows.sort(key=lambda item: item["message_id"])
        ident = rows[0]["source_id"]
        cursor = int((source.get("cursors") or {}).get(cursor_key, {}).get("last_message_id") or 0)
        ids = [row["message_id"] for row in rows]
        if plan.get("mode") == "regular" and cursor and ids and ids[0] > cursor + 1:
            _record_gap(ident, cursor + 1, ids[0] - 1)
        previous = cursor
        for message_id in ids:
            if previous and message_id > previous + 1:
                _record_gap(ident, previous + 1, message_id - 1)
            previous = message_id
        highest = cursor
        for row in rows:
            blocked = _read_block_reason(plan, rights, _now(None) if now is None else moment, local_only=True)
            if blocked:
                db.rollback()
                finish_task(db, task_id, "failed", "Чтение остановлено: допуск изменился.", blocked)
                return {"task_id": task_id, "status": "failed", "saved": 0, "skipped": len(messages), "reason": blocked, "model_called": False, "read_only": True}
            prefix = "канал" if row["kind"] == "broadcast" else "группа"
            key = f"{prefix}:{row['peer_type']}:{ident}:{row['message_id']}"
            digest = hashlib.sha256(row["text"].encode("utf-8")).hexdigest()
            prior = seen.get(key)
            if plan.get("mode") == "regular" and row["message_id"] <= cursor and prior is None:
                skipped += 1
                continue
            if prior == digest:
                skipped += 1
                highest = max(highest, row["message_id"])
                continue
            source_name = f"telegram:{prefix}:{row['peer_type']}:{ident}:{row['message_id']}"
            if prior:
                source_name += ":правка"
                edited += 1
            if retain:
                marker = add_document(db, source_name, row["title"], row["text"])
                if marker != "duplicate":
                    saved += 1
                else:
                    skipped += 1
            else:
                skipped += 1
            if retain:
                seen[key] = digest
            highest = max(highest, row["message_id"])

        highest = max(highest, int(pending_cursors.get(cursor_key, {}).get("last_message_id") or 0))
        pending_cursors[cursor_key] = {"last_message_id": highest, "updated_utc": moment.isoformat()}
    if saved:
        summary = f"Сохранено учебных сообщений: {saved}."
        status = "completed"
    elif not retain:
        summary = "Чтение разрешено, хранение — нет. Тексты не записаны."
        status = "completed"
    else:
        summary = "Новых учебных сообщений нет."
        status = "completed"
    detail = "Это учебный материал, не разбор чужих каналов. Модель сама не вызывалась."
    if edited:
        detail += f" Правок: {edited}."
    blocked = _read_block_reason(plan, rights, _now(None) if now is None else moment, local_only=True)
    if blocked:
        db.rollback()
        finish_task(db, task_id, "failed", "Чтение остановлено: допуск изменился.", blocked)
        return {"task_id": task_id, "status": "failed", "saved": 0, "skipped": len(messages), "reason": blocked, "model_called": False, "read_only": True}
    # Штатный finish_task фиксирует и изменения документов той же транзакцией.
    finish_task(db, task_id, status, summary, detail)
    blocked_after_commit = _read_block_reason(plan, rights, _now(None) if now is None else moment, local_only=True)

    def acknowledge(data: dict) -> None:
        # Сначала durable document commit, только потом подтверждение cursor/seen.
        # После сбоя между ними штатный add_document снимет повтор по source/SHA.
        current = data["source"]
        if blocked_after_commit or current.get("revoked") or not current.get("consent") or current.get("plan") != plan or current.get("rights") != rights:
            return
        current["seen"].update(seen)
        for key, value in pending_cursors.items():
            previous = int(current["cursors"].get(key, {}).get("last_message_id") or 0)
            if value["last_message_id"] >= previous:
                current["cursors"][key] = value

    update(acknowledge)
    blocked = _read_block_reason(plan, rights, _now(None) if now is None else moment, local_only=True)
    if blocked:
        # A revoke racing the durable commit cannot erase a commit retroactively.
        # Report it honestly and never acknowledge cursor/seen after revocation.
        return {"task_id": task_id, "saved": saved, "reason": "revoked_after_commit",
                "block_reason": blocked, "status": "stopped", "complete": False,
                "durable_before_revoke": bool(saved), "model_called": False, "read_only": True}
    return {
        "task_id": task_id,
        "saved": saved,
        "edited": edited,
        "skipped": skipped,
        "reason": "stored" if retain else "not_retained",
        "model_called": False,
        "read_only": True,
        "status": status,
        "summary": summary,
    }


def collect_allowed(client, *, now: datetime | None = None, max_posts: int = 200, budget_seconds: int = 30,
                    expected_plan: dict | None = None, expected_rights: dict | None = None) -> dict:
    """Только чтение уже разрешённого плана. Клиент передаёт вызывающий. Сеть сами не открываем."""
    import time

    moment = _now(now)
    state = load()["source"]
    # A desktop pull must never adopt a newer selection saved during connect.
    if (expected_plan is None) != (expected_rights is None):
        raise ValueError("Нужен полный подтверждённый план и права вместе.")
    plan = deepcopy(state.get("plan") if expected_plan is None else expected_plan)
    coverage = []
    if not isinstance(plan, dict):
        return {"posts": [], "coverage": coverage, "read_only": True, "complete": False, "reason": "no_plan"}
    rights = deepcopy((state.get("rights") or {}) if expected_rights is None else expected_rights)
    if expected_plan is not None:
        blocked = _read_block_reason(plan, rights, moment)
        if blocked:
            return {"posts": [], "coverage": coverage, "read_only": True, "complete": False,
                    "reason": blocked, "stopped": True}
    if not rights.get("read") or rights.get("send"):
        return {"posts": [], "coverage": coverage, "read_only": True, "complete": False, "reason": "forbidden", "stopped": True}
    if _flood_active(moment):
        return {"posts": [], "coverage": coverage, "read_only": True, "complete": False, "reason": "flood_wait", "stopped": True}
    if _session_blocked(moment):
        _mark_auth_required()
        return {"posts": [], "coverage": coverage, "read_only": True, "complete": False, "reason": "authorization_required", "stopped": True}
    if type(max_posts) is not int or not 1 <= max_posts <= 20000:
        raise ValueError("Лимит сообщений от 1 до 20000.")
    if not 1 <= budget_seconds <= 3600:
        raise ValueError("Некорректный предел времени чтения.")
    deadline = time.monotonic() + budget_seconds
    posts = []
    scan_progress = {}
    seen = set()
    stopped = False
    end = _parse_time(plan.get("end_utc")) or moment
    start = _parse_time(plan.get("start_utc")) or datetime.fromisoformat(_EPOCH)
    for source in plan.get("sources") or []:
        row = {"source_id": source["id"], "kind": source["kind"], "peer_type": source.get("peer_type"), "status": "unavailable", "reason": "not_attempted", "ignored_without_text": 0}
        coverage.append(row)
        if stopped or time.monotonic() >= deadline:
            row["reason"] = "budget_or_previous_stop"
            continue
        try:
            blocked = _read_block_reason(plan, rights, _now(None) if now is None else moment)
            if blocked:
                row["reason"] = blocked
                posts.clear()
                scan_progress.clear()
                stopped = True
                continue
            if not client.is_user_authorized():
                row["reason"] = "authorization_required"
                _mark_auth_required()
                stopped = True
                continue
            blocked = _read_block_reason(plan, rights, _now(None) if now is None else moment)
            if blocked:
                row["reason"] = blocked
                posts.clear()
                scan_progress.clear()
                stopped = True
                continue
            entity = client.resolve_source(source) if callable(getattr(client, "resolve_source", None)) else client.get_entity(source["id"])
            blocked = _read_block_reason(plan, rights, _now(None) if now is None else moment)
            if blocked:
                row["reason"] = blocked
                posts.clear()
                scan_progress.clear()
                stopped = True
                continue
            if str(getattr(entity, "id", "")) != str(source["id"]):
                row["reason"] = "id_mismatch"
                continue
            broadcast = bool(getattr(entity, "broadcast", False))
            if source["kind"] == "broadcast" and not broadcast:
                row["reason"] = "not_confirmed_broadcast_channel"
                continue
            if source["kind"] == "group":
                from telethon.tl.types import Chat

                if broadcast or not (getattr(entity, "megagroup", False) or isinstance(entity, Chat)):
                    row["reason"] = "not_the_qualified_group"
                    continue
            row.update(status="partial", reason="reading")
            cursor_key = _source_key(source)
            cursor = int((load()["source"].get("cursors") or {}).get(cursor_key, {}).get("last_message_id") or 0)
            # Telethon reverse/min_id — штатная пагинация от старых к новым.
            # При лимите подтверждается только непропущенный префикс истории.
            iterator = iter(client.iter_messages(
                entity, offset_date=(start - timedelta(seconds=1) if start > datetime.min.replace(tzinfo=timezone.utc) else None), reverse=True,
                min_id=cursor,
            ))
            exhausted = False
            while True:
                blocked = _read_block_reason(plan, rights, _now(None) if now is None else moment)
                if blocked:
                    row["reason"] = blocked
                    posts.clear()
                    scan_progress.clear()
                    stopped = True
                    break
                if time.monotonic() >= deadline:
                    row["reason"] = "time_budget"
                    stopped = True
                    break
                if len(posts) >= max_posts:
                    row["reason"] = "post_limit"
                    stopped = True
                    break
                try:
                    message = next(iterator)
                except StopIteration:
                    exhausted = True
                    break
                blocked = _read_block_reason(plan, rights, _now(None) if now is None else moment)
                if blocked:
                    row["reason"] = blocked
                    posts.clear()
                    scan_progress.clear()
                    stopped = True
                    break
                created = getattr(message, "date", None)
                if created is None or getattr(created, "tzinfo", None) is None:
                    row["reason"] = "bad_date"
                    stopped = True
                    break
                created = created.astimezone(timezone.utc)
                if created < start:
                    continue
                if created >= end:
                    exhausted = True
                    break
                message_id = getattr(message, "id", None)
                if type(message_id) is not int or message_id <= 0:
                    row["ignored_without_text"] += 1
                    continue
                if plan.get("mode") == "regular" and message_id <= cursor:
                    continue
                scan_progress[cursor_key] = max(scan_progress.get(cursor_key, cursor), message_id)
                body = str(getattr(message, "message", None) or getattr(message, "text", None) or "").strip()
                if not body:
                    row["ignored_without_text"] += 1
                    continue
                key = (_source_key(source), message_id)
                if key in seen:
                    continue
                if len(posts) >= max_posts:
                    row["reason"] = "post_limit"
                    stopped = True
                    break
                seen.add(key)
                posts.append(
                    {
                        "peer": {"id": source["id"], "kind": _peer_type(source), "peer_type": _peer_type(source), "broadcast": broadcast},
                        "source_id": source["id"],
                        "message_id": message_id,
                        "text": body,
                        "published_at": created.isoformat(),
                    }
                )
            if exhausted and row["reason"] == "reading":
                row.update(status="complete", reason="history_boundary_reached")
        except FloodWait as exc:
            note_flood(exc.seconds, moment)
            row["reason"] = "FloodWait"
            row["status"] = "partial"
            stopped = True
        except (TimeoutError, ConnectionError, OSError):
            row["reason"] = "connection"
            stopped = True
        except Exception as exc:
            row["reason"] = type(exc).__name__
            from uchenik.telegram_adapter import LocalReadLimit

            if isinstance(exc, LocalReadLimit):
                row["reason"] = exc.reason
                stopped = True
            elif isinstance(exc, ValueError):
                # Identity/metadata errors fail closed, discarding this pull.
                posts.clear()
                scan_progress.clear()
                stopped = True
            if "FloodWait" in type(exc).__name__:
                seconds = max(1, int(getattr(exc, "seconds", 1) or 1))
                note_flood(seconds, moment)
                stopped = True
    blocked = _read_block_reason(plan, rights, _now(None) if now is None else moment)
    if blocked and blocked != "flood_wait":
        posts.clear()
        scan_progress.clear()
        return {"posts": [], "coverage": coverage, "read_only": True, "stopped": True,
                "complete": False, "reason": blocked, "live": False}
    return {
        "posts": posts,
        "scan_progress": scan_progress,
        "coverage": coverage,
        "read_only": True,
        "stopped": stopped,
        "complete": bool(coverage) and all(row["status"] == "complete" for row in coverage) and not stopped,
        "live": False,
    }


def pull(db, client, *, now: datetime | None = None) -> dict:
    collected = collect_allowed(client, now=now)
    if collected.get("reason") in {"forbidden", "flood_wait", "authorization_required", "no_plan"}:
        task_id = new_task(db, "telegram", "Чтение учебных каналов")
        summary = {
            "forbidden": "Чтение не разрешено.",
            "flood_wait": "Telegram просит подождать. Ученик не обходит эту паузу.",
            "authorization_required": "Вход нужно повторить. Чтение остановлено.",
            "no_plan": "Сначала выбери учебный канал.",
        }[collected["reason"]]
        finish_task(db, task_id, "failed", summary, "Живой вход не подменяется.")
        db.commit()
        collected.update(task_id=task_id, summary=summary, saved=0, model_called=False)
        return collected
    stored = ingest_messages(db, collected.get("posts") or [], now=now,
                             scan_progress=collected.get("scan_progress"))
    stored["coverage"] = collected.get("coverage")
    stored["complete"] = collected.get("complete")
    stored["live"] = False
    return stored


def study_from_phrase(db, phrase: str, *, now: datetime | None = None, origin: str = "окно") -> dict | None:
    low = " ".join((phrase or "").lower().split())
    if "изучи канал" in low:
        return _queue_study(db, "once", origin, "Изучить канал с начала")
    if ("изучи новые" in low) or ("новые материалы" in low and "папк" in low):
        return _queue_study(db, "regular", origin, "Изучить новые материалы папки")
    if "груп" in low and "учебн" in low and any(word in low for word in ("нов", "покаж", "изуч")):
        return _queue_group(db, origin)
    return None


def _stored_titles(db, prefix: str) -> list[str]:
    rows = db.execute(
        "SELECT title, source FROM documents WHERE source LIKE ? ORDER BY id DESC LIMIT 8",
        (prefix + "%",),
    ).fetchall()
    return [f"{row['title']} ({row['source']})" for row in rows]


def _queue_study(db, mode: str, origin: str, title: str) -> dict:
    plan = load()["source"].get("plan")
    sources = []
    if isinstance(plan, dict):
        sources = [item for item in plan.get("sources") or [] if item.get("kind") == "broadcast"]
    task_id = new_task(db, "telegram", title)
    if not sources:
        summary = "Сначала выбери учебный канал в окне. Все подписки сами не включаются."
        finish_task(db, task_id, "failed", summary, f"Откуда: {origin}. Живое чтение не запускалось.")
        db.commit()
        return {"task_id": task_id, "status": "failed", "summary": summary, "model_called": False}
    if plan.get("mode") != mode:
        summary = "Команда не совпала с сохранённым режимом. Измени его в окне. Ничего не прочитано."
        finish_task(db, task_id, "failed", summary, f"Откуда: {origin}.")
        db.commit()
        return {"task_id": task_id, "status": "failed", "summary": summary, "model_called": False}
    titles = _stored_titles(db, "telegram:канал:")
    detail = "Живое чтение не запускалось. Уже сохранённое: " + ("; ".join(titles) if titles else "пока пусто")
    summary = "Команда принята и ждёт разрешённого входа. Сеть не открывалась."
    finish_task(db, task_id, "queued", summary, detail[:2000])
    db.commit()
    return {"task_id": task_id, "status": "queued", "summary": summary, "model_called": False, "known": titles}


def _queue_group(db, origin: str) -> dict:
    plan = load()["source"].get("plan")
    groups = []
    if isinstance(plan, dict):
        groups = [item for item in plan.get("sources") or [] if item.get("kind") == "group"]
    task_id = new_task(db, "telegram", "Что нового в учебной группе")
    if not groups:
        summary = "Учебная группа не выбрана. Личные чаты для этого не подходят."
        finish_task(db, task_id, "failed", summary, f"Откуда: {origin}.")
        db.commit()
        return {"task_id": task_id, "status": "failed", "summary": summary, "model_called": False}
    titles = _stored_titles(db, "telegram:группа:")
    detail = "Живое чтение не запускалось. Уже сохранённое: " + ("; ".join(titles) if titles else "пока пусто")
    summary = "Запрос по учебной группе принят. Сеть не открывалась."
    finish_task(db, task_id, "queued", summary, detail[:2000])
    db.commit()
    return {"task_id": task_id, "status": "queued", "summary": summary, "model_called": False, "known": titles}
