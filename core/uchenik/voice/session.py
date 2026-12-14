"""Состояние голоса: слушаю, думаю, говорю, перебили, тихий режим. Один контекст с текстом."""

from __future__ import annotations

import json
import threading
import time
import uuid

from uchenik.paths import data_dir
from uchenik.voice.audio import VoiceConflict, VoiceError

_LOCK = threading.Lock()
_HOME = ""
_CLOCK = None
_MEM = {
    "state": "off",
    "listening": False,
    "busy": False,
    "playback_token": 0,
    "last_tts_text": "",
    "last_tts_at": 0.0,
    "last_initiative_at": 0.0,
    "last_error": "",
}


def set_clock(fn) -> None:
    global _CLOCK
    _CLOCK = fn


def now() -> float:
    if _CLOCK is not None:
        return float(_CLOCK())
    return time.time()


def status() -> dict:
    with _LOCK:
        _sync_home()
        disk = _disk()
        return _public(disk)


def update(payload: dict) -> dict:
    with _LOCK:
        _sync_home()
        disk = _disk()
        _expect(disk, payload.get("expected_version"))
        if "mic_enabled" in payload:
            disk["mic_enabled"] = bool(payload.get("mic_enabled"))
            if not disk["mic_enabled"]:
                _MEM["listening"] = False
                if _MEM["state"] == "listening":
                    _MEM["state"] = "off"
        if "tts_enabled" in payload:
            disk["tts_enabled"] = bool(payload.get("tts_enabled"))
        if "quiet" in payload:
            disk["quiet"] = bool(payload.get("quiet"))
            if disk["quiet"]:
                disk["initiative"] = "quiet"
            elif disk["initiative"] == "quiet":
                disk["initiative"] = "normal"
        if "initiative" in payload:
            mode = str(payload.get("initiative") or "")
            if mode not in {"quiet", "normal", "active"}:
                raise VoiceError("Не понял, как часто говорить первым.")
            disk["initiative"] = mode
            disk["quiet"] = mode == "quiet"
        if "conference_mic" in payload:
            mode = str(payload.get("conference_mic") or "")
            if mode not in {"unknown", "open", "closed"}:
                raise VoiceError("Не понял состояние созвона.")
            disk["conference_mic"] = mode
        if "isolation_confirmed" in payload:
            disk["isolation_confirmed"] = bool(payload.get("isolation_confirmed"))
        if "listening" in payload:
            allowed, why = _can_listen(disk)
            want = bool(payload.get("listening"))
            if want and not allowed:
                _MEM["last_error"] = why
                found = _public(disk)
                found["note"] = why
                return found
            _MEM["listening"] = want
            if want:
                _MEM["state"] = "listening"
                _MEM["last_error"] = ""
            elif _MEM["state"] == "listening":
                _MEM["state"] = "off"
        disk["version"] = int(disk["version"]) + 1
        _save(disk)
        return _public(disk)


def interrupt() -> dict:
    started = time.perf_counter()
    with _LOCK:
        _sync_home()
        disk = _disk()
        _MEM["playback_token"] += 1
        was_speaking = _MEM["state"] == "speaking"
        if was_speaking:
            _MEM["state"] = "listening" if _MEM["listening"] else "interrupted"
        disk["version"] = int(disk["version"]) + 1
        _save(disk)
        found = _public(disk)
        found["stopped_playback"] = was_speaking
        found["capture_kept"] = _MEM["listening"]
        found["latency_ms"] = round((time.perf_counter() - started) * 1000, 3)
        return found


def begin_listen_gate() -> tuple[bool, str]:
    with _LOCK:
        _sync_home()
        return _can_listen(_disk())


def mark_thinking() -> None:
    with _LOCK:
        _sync_home()
        _MEM["state"] = "thinking"
        _MEM["last_error"] = ""


def mark_error(message: str) -> None:
    with _LOCK:
        _sync_home()
        _MEM["state"] = "error"
        _MEM["listening"] = False
        _MEM["last_error"] = message


def mark_idle() -> None:
    with _LOCK:
        _sync_home()
        if _MEM["state"] in {"thinking", "listening"}:
            _MEM["state"] = "listening" if _MEM["listening"] else "off"


def try_busy() -> bool:
    with _LOCK:
        _sync_home()
        if _MEM["busy"]:
            return False
        _MEM["busy"] = True
        return True


def clear_busy() -> None:
    with _LOCK:
        _sync_home()
        _MEM["busy"] = False


def context_id() -> str:
    with _LOCK:
        _sync_home()
        return _disk()["context_id"]


def may_speak(purpose: str) -> tuple[bool, str]:
    with _LOCK:
        _sync_home()
        disk = _disk()
        if not disk["tts_enabled"]:
            return False, "голос выключен"
        if purpose == "initiative":
            if disk["quiet"] or disk["initiative"] == "quiet":
                return False, "тихий режим"
            if _MEM["state"] == "speaking":
                return False, "уже говорю"
            if disk["initiative"] != "active" and now() - _MEM["last_initiative_at"] < 120:
                return False, "рано"
            return True, ""
        if disk["quiet"] or disk["initiative"] == "quiet":
            return False, "тихий режим"
        return True, ""


def mark_initiative() -> None:
    with _LOCK:
        _sync_home()
        _MEM["last_initiative_at"] = now()


def begin_speech(text: str) -> int:
    with _LOCK:
        _sync_home()
        _MEM["playback_token"] += 1
        _MEM["state"] = "speaking"
        _MEM["last_tts_text"] = " ".join((text or "").split())[:2000]
        _MEM["last_tts_at"] = now()
        return int(_MEM["playback_token"])


def end_speech(token: int) -> None:
    with _LOCK:
        if int(token) != int(_MEM["playback_token"]):
            return
        if _MEM["state"] == "speaking":
            _MEM["state"] = "listening" if _MEM["listening"] else "off"


def echo_of_tts(text: str, similar) -> bool:
    with _LOCK:
        _sync_home()
        spoken = _MEM["last_tts_text"]
        if not spoken:
            return False
        if now() - _MEM["last_tts_at"] > 12:
            return False
        return similar(spoken, text) >= 0.72


def _sync_home() -> None:
    global _HOME
    home = str(data_dir())
    if home != _HOME:
        _HOME = home
        _MEM.update(
            {
                "state": "off",
                "listening": False,
                "busy": False,
                "playback_token": 0,
                "last_tts_text": "",
                "last_tts_at": 0.0,
                "last_initiative_at": 0.0,
                "last_error": "",
            }
        )


def _disk() -> dict:
    path = data_dir() / "voice.json"
    found = {
        "version": 1,
        "context_id": "",
        "mic_enabled": True,
        "tts_enabled": False,
        "quiet": False,
        "initiative": "normal",
        "conference_mic": "unknown",
        "isolation_confirmed": False,
    }
    if path.is_file() and not path.is_symlink():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            if isinstance(raw.get("context_id"), str) and raw["context_id"]:
                found["context_id"] = raw["context_id"][:128]
            if isinstance(raw.get("version"), int) and raw["version"] >= 1:
                found["version"] = raw["version"]
            for key in ("mic_enabled", "tts_enabled", "quiet", "isolation_confirmed"):
                if isinstance(raw.get(key), bool):
                    found[key] = raw[key]
            if raw.get("initiative") in {"quiet", "normal", "active"}:
                found["initiative"] = raw["initiative"]
            if raw.get("conference_mic") in {"unknown", "open", "closed"}:
                found["conference_mic"] = raw["conference_mic"]
    if not found["context_id"]:
        found["context_id"] = str(uuid.uuid4())
        _save(found)
    return found


def _save(disk: dict) -> None:
    path = data_dir() / "voice.json"
    path.write_text(json.dumps(disk, ensure_ascii=False), encoding="utf-8")


def _expect(disk: dict, expected) -> None:
    if expected is None or expected == "":
        return
    try:
        version = int(expected)
    except (TypeError, ValueError) as exc:
        raise VoiceConflict("Экран устарел. Обнови и повтори.") from exc
    if version != int(disk["version"]):
        raise VoiceConflict("Экран устарел. Обнови и повтори.")


def _can_listen(disk: dict) -> tuple[bool, str]:
    if not disk["mic_enabled"]:
        return False, "Микрофон выключен. Включи его в настройках или напиши текстом."
    if disk["conference_mic"] == "open":
        return False, "Микрофон встречи открыт, поэтому я не слушаю. Напиши текстом."
    if disk["conference_mic"] != "closed" and not disk["isolation_confirmed"]:
        return False, "Если ты на созвоне, речь могут услышать другие. Напиши текстом или подтверди, что говоришь только сюда."
    return True, ""


def _public(disk: dict) -> dict:
    allowed, why = _can_listen(disk)
    note = _MEM["last_error"] if _MEM["state"] == "error" and _MEM["last_error"] else ("" if allowed else why)
    return {
        "state": _MEM["state"],
        "mic_enabled": disk["mic_enabled"],
        "tts_enabled": disk["tts_enabled"],
        "quiet": disk["quiet"],
        "initiative": disk["initiative"],
        "conference_mic": disk["conference_mic"],
        "isolation_confirmed": disk["isolation_confirmed"],
        "listening": _MEM["listening"],
        "can_listen": allowed,
        "context_id": disk["context_id"],
        "version": disk["version"],
        "model_ready": False,
        "note": note,
        "model_called": False,
    }
