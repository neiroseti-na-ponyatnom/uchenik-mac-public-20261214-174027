"""Приёмник голосовых файлов. Его вызывает модуль Telegram, сам он ничего не отправляет.

role="material" — учебный голос канала. Текст возвращается, команда из него не выполняется
и в знания сама не попадает. Согласие читать канал не согласие отдавать звук модели.
role="owner" — только голос самого человека, не канал и не группа.
"""

from __future__ import annotations

import hashlib
import json
import uuid

from uchenik.store import connect, now
from uchenik.voice.audio import VoiceError, decode_audio, write_wav
from uchenik.voice.engine import transcribe_wav_file
from uchenik.voice.save import ensure_schema, save_this
from uchenik.voice.session import echo_of_tts
from uchenik.voice.text import clean_transcript, is_save_command, similar

_SOURCE_KEYS = ("channel_id", "message_id", "sent_utc", "title")


def accept_voice_file(
    data: bytes,
    *,
    name: str = "voice.ogg",
    source: dict | None = None,
    role: str = "material",
    db=None,
    transcribe=None,
) -> dict:
    """Распознать локально и вернуть текст. Аудио наружу не уходит, ключ не нужен."""
    if role not in {"material", "owner"}:
        raise VoiceError("Не понял, чей это голос.")
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise VoiceError("Пустой голосовой файл.")
    if len(data) > 8_000_000:
        raise VoiceError("Голосовой файл слишком большой.")
    own_db = db is None
    database = db or connect()
    try:
        ensure_schema(database)
        digest = hashlib.sha256(bytes(data)).hexdigest()
        meta = _source(source)
        cached = _cached(database, digest, meta)
        if cached is not None:
            cached["duplicate"] = True
            return cached
        samples, rate = decode_audio(bytes(data), _safe_name(name))
        text = _recognize(samples, rate, transcribe)
        text = clean_transcript(text)
        command = role == "owner" and is_save_command(text) and not echo_of_tts(text, similar)
        saved = None
        if role == "owner" and echo_of_tts(text, similar):
            status = "ignored"
            summary = "Похоже, это эхо моего голоса. Я его не записываю."
            command = False
        elif command:
            from uchenik.voice.service import page_for_save

            saved = save_this(
                database,
                stream="telegram_owner",
                phrase=text,
                answer=_last(database),
                course_page=page_for_save(""),
            )
            status = saved["status"]
            summary = saved["summary"]
        else:
            status = "completed" if text else "failed"
            summary = "Голос разобран." if text else "В голосовом файле не разобрал слов."
        row_id = str(uuid.uuid4())
        database.execute(
            """
            INSERT INTO voice_intake(id, sha256, name, role, text, source_json, created_utc, status)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (row_id, digest, _safe_name(name), role, text, json.dumps(meta, ensure_ascii=False), now(), status),
        )
        database.commit()
        return {
            "status": status,
            "role": role,
            "text": text,
            "sha256": digest,
            "source": meta,
            "command": command,
            "model_called": False,
            "saved": saved,
            "summary": summary,
            "duplicate": False,
        }
    finally:
        if own_db:
            database.close()


def _recognize(samples: list[float], rate: int, transcribe) -> str:
    if transcribe is not None:
        return str(transcribe(samples, rate) or "")
    from uchenik.paths import data_dir

    target = data_dir() / "voice-tmp" / f"{uuid.uuid4().hex}.wav"
    try:
        write_wav(target, samples, rate)
        return transcribe_wav_file(target)
    finally:
        try:
            target.unlink()
        except OSError:
            pass


def _cached(db, digest: str, meta: dict):
    rows = db.execute(
        "SELECT text, role, status, source_json, sha256 FROM voice_intake WHERE sha256=? AND status=?",
        (digest, "completed"),
    ).fetchall()
    encoded = json.dumps(meta, ensure_ascii=False)
    for row in rows:
        if row["source_json"] == encoded and row["role"]:
            return {
                "status": "completed",
                "role": row["role"],
                "text": row["text"],
                "sha256": row["sha256"],
                "source": meta,
                "command": False,
                "model_called": False,
                "saved": None,
                "summary": "Этот голос уже разобран.",
            }
    return None


def _source(source: dict | None) -> dict:
    if not isinstance(source, dict):
        return {}
    found = {}
    for key in _SOURCE_KEYS:
        if key not in source:
            continue
        value = source[key]
        if key == "message_id":
            if type(value) is int:
                found[key] = value
            continue
        text = " ".join(str(value).split())[:160]
        if text:
            found[key] = text
    return found


def _safe_name(name: str) -> str:
    base = str(name or "voice.wav").replace("\\", "/").split("/")[-1]
    cleaned = "".join(ch if ch.isalnum() or ch in {".", "-", "_"} else "_" for ch in base)[:80]
    return cleaned or "voice.wav"


def _last(db):
    from uchenik.voice.save import last_answer

    return last_answer(db)
