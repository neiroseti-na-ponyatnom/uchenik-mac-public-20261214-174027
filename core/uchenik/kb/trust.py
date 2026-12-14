"""Доверенный канал одобрения.

Заголовок запроса не даёт права. Окно Ученика (или тест) соединяется с локальным
сокетом и передаёт одноразовый код. Пока канал в том же пользователе системы,
запись в настоящие программы запрещена: применяется только тестовый агент.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import threading
from pathlib import Path

from uchenik.kb.errors import KbError
from uchenik.paths import data_dir
from uchenik.store import connect, now

_lock = threading.Lock()
_listeners: dict[str, dict] = {}
_secrets: dict[str, str] = {}


def submit(challenge_id: str, nonce: str, digest: str, version: int) -> dict:
    """Сокет окна. Это не право писать в настоящего агента."""
    return _grant(challenge_id, nonce, digest, version, "socket")


def grant_phone(challenge_id: str, nonce: str, digest: str, version: int, token: str) -> dict:
    """Только вместе с одноразовым кодом кнопки. Код в базу не пишется."""
    import hashlib

    if not isinstance(token, str) or len(token) != 32:
        raise KbError(403, "FORBIDDEN", "Кнопка в Telegram не нажата.")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    db = connect()
    try:
        row = db.execute(
            "SELECT challenge_id, used FROM kb_phone_buttons WHERE token_hash=?",
            (token_hash,),
        ).fetchone()
    finally:
        db.close()
    if row is None or row["challenge_id"] != challenge_id or not row["used"]:
        raise KbError(403, "FORBIDDEN", "Кнопка в Telegram не нажата.")
    return _grant(challenge_id, nonce, digest, version, "telegram")


def grant_os(challenge_id: str, nonce: str, digest: str, version: int) -> dict:
    """Только после системного подтверждения владельца."""
    return _grant(challenge_id, nonce, digest, version, "os")


def _grant(challenge_id: str, nonce: str, digest: str, version: int, channel: str) -> dict:
    if channel not in {"socket", "telegram", "os"}:
        raise KbError(403, "FORBIDDEN", "Такого подтверждения нет.")
    if not isinstance(challenge_id, str) or not isinstance(nonce, str) or not isinstance(digest, str):
        raise KbError(403, "FORBIDDEN", "Подтверждение не из окна Ученика.")
    if not isinstance(version, int) or isinstance(version, bool):
        raise KbError(403, "FORBIDDEN", "Подтверждение не из окна Ученика.")
    import hashlib

    nonce_hash = hashlib.sha256(nonce.encode()).hexdigest()
    db = connect()
    try:
        approval = _approval(db, challenge_id)
        if approval is None or approval["nonce_hash"] != nonce_hash or approval["digest"] != digest or approval["version"] != version:
            raise KbError(403, "FORBIDDEN", "Подтверждение не совпало с запрошенной редакцией.")
        if approval["status"] != "open":
            raise KbError(409, "STALE_APPROVAL", "Это подтверждение уже использовано.")
        current = db.execute("SELECT channel, consumed FROM kb_approval_grants WHERE challenge_id=?", (challenge_id,)).fetchone()
        if current and current["channel"] in {"telegram", "os"} and channel == "socket":
            return {"ok": True, "challenge_id": challenge_id, "channel": current["channel"]}
        db.execute(
            """
            INSERT INTO kb_approval_grants(challenge_id, nonce_hash, digest, version, consumed, channel, created_utc)
            VALUES (?,?,?,?,0,?,?)
            ON CONFLICT(challenge_id) DO UPDATE SET
              nonce_hash=excluded.nonce_hash, digest=excluded.digest, version=excluded.version,
              consumed=0, channel=excluded.channel
            """,
            (challenge_id, nonce_hash, digest, version, channel, now()),
        )
        db.commit()
    finally:
        db.close()
    return {"ok": True, "challenge_id": challenge_id, "channel": channel}


def consume(db, challenge_id: str, nonce: str, digest: str, version: int) -> None:
    import hashlib

    if not isinstance(nonce, str) or not isinstance(digest, str) or not isinstance(version, int) or isinstance(version, bool):
        raise KbError(403, "FORBIDDEN", "Подтверждение принимается только из окна Ученика.")
    nonce_hash = hashlib.sha256(nonce.encode()).hexdigest()
    row = db.execute("SELECT * FROM kb_approval_grants WHERE challenge_id=?", (challenge_id,)).fetchone()
    if row is None or row["consumed"] or row["nonce_hash"] != nonce_hash or row["digest"] != digest or row["version"] != version:
        raise KbError(403, "FORBIDDEN", "Подтверждение принимается только из окна Ученика.", "Открой окно и подтверди ещё раз.")
    db.execute("UPDATE kb_approval_grants SET consumed=1 WHERE challenge_id=?", (challenge_id,))


def ensure_listener() -> dict:
    """Поднять сокет для текущей папки данных. Адрес не отдаётся по HTTP."""
    home = str(data_dir())
    with _lock:
        if home in _listeners:
            return _address()
        secret = secrets.token_urlsafe(24)
        _secrets[home] = secret
        path = data_dir() / "approval.sock"
        try:
            if not hasattr(socket, "AF_UNIX"):
                raise AttributeError("AF_UNIX")
            if path.exists() or path.is_symlink():
                path.unlink()
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(path))
            os.chmod(path, 0o600)
            sock.listen(8)
            kind = {"kind": "unix", "path": str(path), "secret": secret}
        except (OSError, AttributeError):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.listen(8)
            kind = {"kind": "tcp", "host": "127.0.0.1", "port": sock.getsockname()[1], "secret": secret}
        sock.settimeout(1.0)
        (data_dir() / "approval.json").write_text(json.dumps(kind), encoding="utf-8")
        os.chmod(data_dir() / "approval.json", 0o600)
        thread = threading.Thread(target=_serve, args=(sock, secret), name="uchenik-approval", daemon=True)
        thread.start()
        _listeners[home] = kind
        return kind


def address_file() -> Path:
    return data_dir() / "approval.json"


def _address() -> dict:
    try:
        return json.loads(address_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _serve(sock: socket.socket, secret: str) -> None:
    while True:
        try:
            conn, _peer = sock.accept()
        except TimeoutError:
            continue
        except OSError:
            return
        try:
            conn.settimeout(5)
            raw = b""
            while b"\n" not in raw and len(raw) < 8000:
                chunk = conn.recv(1024)
                if not chunk:
                    break
                raw += chunk
            try:
                payload = json.loads(raw.decode("utf-8").strip() or "{}")
                if payload.get("secret") != secret:
                    raise KbError(403, "FORBIDDEN", "Подтверждение не из окна Ученика.")
                submit(
                    str(payload.get("challenge_id") or ""),
                    str(payload.get("nonce") or ""),
                    str(payload.get("digest") or ""),
                    int(payload.get("version") or 0),
                )
                reply = {"ok": True}
            except (KbError, TypeError, ValueError) as exc:
                reply = {"ok": False, "detail": str(exc)}
            conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
        except OSError:
            pass
        finally:
            conn.close()


def _approval(db, challenge_id: str):
    row = db.execute("SELECT digest, nonce_hash, proposal_version AS version, status FROM kb_approvals WHERE public_id=?", (challenge_id,)).fetchone()
    if row:
        return row
    return db.execute(
        "SELECT digest, nonce_hash, change_version AS version, status FROM kb_change_approvals WHERE public_id=?",
        (challenge_id,),
    ).fetchone()
