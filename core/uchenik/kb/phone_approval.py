"""Кнопка «Разрешить» в привязанном Telegram.

Код кнопки живёт только в памяти процесса, пока бот отправляет его в чат.
В базу попадает хеш. HTTP, MCP и другая оболочка код не получают.
"""

from __future__ import annotations

import hashlib
import secrets
import threading

from uchenik.kb.trust import grant_phone
from uchenik.store import connect, now

_lock = threading.Lock()
_outbox: list[dict] = []


def offer_button(db, challenge_id: str, nonce: str, digest: str, version: int, title: str, target: str) -> None:
    pair = _pair()
    if pair is None:
        return
    chat_id, _user_id = pair
    token = secrets.token_hex(16)
    db.execute(
        """
        INSERT INTO kb_phone_buttons(token_hash, challenge_id, nonce, digest, version, used, created_utc)
        VALUES (?,?,?,?,?,0,?)
        """,
        (hashlib.sha256(token.encode()).hexdigest(), challenge_id, nonce, digest, int(version), now()),
    )
    text = (
        f"Разрешить запись в «{title}»?\n"
        f"Файл: {target}\n"
        f"Отпечаток sha256: {digest}\n"
        f"Код: {nonce}\n"
        "Кнопка действует один раз. Глобальные инструкции не меняются."
    )
    with _lock:
        _outbox.append({"chat_id": chat_id, "text": text, "inline": "y:" + token})


def pending() -> list[dict]:
    with _lock:
        return list(_outbox)


def flush_outbox(transport, token: str) -> None:
    with _lock:
        rows = list(_outbox)
        _outbox.clear()
    for row in rows:
        transport.send_message(token, int(row["chat_id"]), row["text"], keyboard=False, inline=row["inline"])


def accept_callback(update: dict) -> dict:
    query = update.get("callback_query") if isinstance(update, dict) else None
    if not isinstance(query, dict):
        return {"ok": False, "reason": "not_callback", "replies": [], "model_called": False}
    sender = query.get("from") if isinstance(query.get("from"), dict) else {}
    user_id = sender.get("id")
    data = str(query.get("data") or "")
    message = query.get("message") if isinstance(query.get("message"), dict) else {}
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    chat_id = chat.get("id") if type(chat.get("id")) is int else None
    pair = _pair()
    token = data[2:] if data.startswith("y:") else ""
    if pair is None or type(user_id) is not int or user_id != pair[1] or len(token) != 32:
        return {"ok": False, "reason": "foreign", "chat_id": chat_id, "replies": [], "model_called": False, "dropped": True}
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    db = connect()
    try:
        row = db.execute("SELECT * FROM kb_phone_buttons WHERE token_hash=? AND used=0", (token_hash,)).fetchone()
        if row is None:
            return {"ok": False, "reason": "bad_button", "chat_id": chat_id, "replies": ["Кнопка уже не действует."], "model_called": False}
        db.execute("UPDATE kb_phone_buttons SET used=1 WHERE token_hash=?", (token_hash,))
        db.commit()
        nonce = row["nonce"]
        digest = row["digest"]
        version = int(row["version"])
        challenge_id = row["challenge_id"]
    finally:
        db.close()
    grant_phone(challenge_id, nonce, digest, version, token)
    return {
        "ok": True,
        "reason": "allowed",
        "chat_id": chat_id,
        "replies": ["Разрешение принято. В окне можно применить эту редакцию."],
        "model_called": False,
    }


def _pair() -> tuple[int, int] | None:
    from uchenik.telegram_bot import load

    bot = load().get("bot") or {}
    chat_id = bot.get("bound_chat_id")
    user_id = bot.get("bound_user_id")
    if type(chat_id) is not int or type(user_id) is not int:
        return None
    return chat_id, user_id
