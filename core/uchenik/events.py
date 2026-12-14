"""Поток событий. Журнал в базе, кадры сокета считает библиотека wsproto.

Повтор с номером after_sequence отдаёт всё, что записано после него.
Дырка в номерах помечается, событие не выбрасывается.
"""

from __future__ import annotations

import json
import select
import threading
from urllib.parse import parse_qs

from uchenik.store import connect

_WAKE = threading.Condition()


def wake() -> None:
    with _WAKE:
        _WAKE.notify_all()


def handle_get(handler, parsed) -> bool:
    if parsed.path != "/v1/events":
        return False
    try:
        from wsproto import ConnectionType, WSConnection
        from wsproto.events import AcceptConnection, Request
    except ImportError:
        handler._send(503, _fail("TOOL_UNAVAILABLE", "Поток обновлений недоступен: не загружена библиотека WebSocket.", "Переустанови Ученик из полного установочного комплекта. Остальные действия доступны."))
        return True
    upgrade = (handler.headers.get("Upgrade") or "").lower()
    key = (handler.headers.get("Sec-WebSocket-Key") or "").strip()
    version = (handler.headers.get("Sec-WebSocket-Version") or "").strip()
    if upgrade != "websocket" or not key or version != "13":
        handler._send(426, _fail("RECONNECT", "Нужен поток событий.", "Открой поток заново."))
        return True
    after = _cursor(parse_qs(parsed.query))
    if after is None:
        handler._send(400, _fail("VALIDATION_REQUIRED", "Номер потока должен быть целым.", "Убери лишнее из адреса."))
        return True
    host = handler.headers.get("Host") or "127.0.0.1"
    raw = (
        f"GET {handler.path} HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    ).encode("ascii", "replace")
    socket = WSConnection(ConnectionType.SERVER)
    socket.receive_data(raw)
    opened = next(socket.events(), None)
    if not isinstance(opened, Request):
        handler._send(400, _fail("RECONNECT", "Поток не открылся.", "Открой поток заново."))
        return True
    handler.connection.sendall(socket.send(AcceptConnection()))
    handler.close_connection = True
    pending = _pending(handler.rfile, handler.connection)
    if pending:
        socket.receive_data(pending)
    _talk(handler.connection, socket, after)
    return True


def _talk(sock, socket: WSConnection, after: int) -> None:
    tail = _max_id()
    if after > tail:
        if not _emit(sock, socket, _fail("RECONNECT", "Курсор впереди журнала.", "Подключись снова с номером из снимка.") | {"sequence": tail}):
            return
        after = tail
    if not _emit(sock, socket, {"type": "snapshot", "schema_version": 1, "sequence": tail}):
        return
    cursor = after
    while True:
        if not _pump(socket, sock):
            return
        rows = _after(cursor)
        previous = cursor
        for row in rows:
            gap = int(row["id"]) > previous + 1
            if not _emit(sock, socket, _envelope(row, gap)):
                return
            previous = int(row["id"])
            cursor = previous
        if rows:
            continue
        ready, _, _ = select.select([sock], [], [], 0.25)
        if not ready:
            continue
        try:
            chunk = sock.recv(65536)
        except OSError:
            return
        if not chunk:
            return
        socket.receive_data(chunk)


def _pump(socket: WSConnection, sock) -> bool:
    from wsproto.events import Ping, CloseConnection
    for event in socket.events():
        if isinstance(event, Ping):
            try:
                sock.sendall(socket.send(event.response()))
            except OSError:
                return False
        elif isinstance(event, CloseConnection):
            try:
                sock.sendall(socket.send(CloseConnection(code=1000)))
            except OSError:
                pass
            return False
    return True


def _emit(sock, socket: WSConnection, payload: dict) -> bool:
    from wsproto.events import TextMessage
    try:
        sock.sendall(socket.send(TextMessage(data=json.dumps(payload, ensure_ascii=False))))
    except OSError:
        return False
    return True


def _envelope(row, gap: bool) -> dict:
    try:
        payload = json.loads(row["body"])
    except (TypeError, json.JSONDecodeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {"value": payload}
    return {
        "event_id": str(row["id"]),
        "schema_version": 1,
        "sequence": int(row["id"]),
        "stream_id": row["stream"],
        "stream_sequence": int(row["seq"]),
        "type": row["kind"],
        "occurred_at_utc": row["created_utc"],
        "payload": payload,
        "gap": gap,
    }


def _after(cursor: int) -> list:
    db = connect()
    try:
        rows = db.execute(
            """
            SELECT id, stream, seq, kind, body, created_utc
            FROM schema_events WHERE id > ? ORDER BY id LIMIT 100
            """,
            (cursor,),
        ).fetchall()
        return list(rows)
    finally:
        db.close()


def _max_id() -> int:
    db = connect()
    try:
        row = db.execute("SELECT COALESCE(MAX(id), 0) FROM schema_events").fetchone()
        return int(row[0])
    finally:
        db.close()


def _cursor(query: dict) -> int | None:
    values = query.get("after_sequence") or ["0"]
    if len(values) != 1:
        return None
    text = str(values[0]).strip()
    if not text:
        return 0
    if not text.isdigit():
        return None
    return int(text)


def _pending(reader, sock) -> bytes:
    # Пустой буфер не должен ждать следующий кадр: иначе снимок и клиент стоят друг друга.
    sock.setblocking(False)
    try:
        found = reader.peek(65536)
    except Exception:
        found = b""
    finally:
        sock.setblocking(True)
    if not found:
        return b""
    return reader.read(len(found))


def _fail(code: str, detail: str, next_action: str) -> dict:
    return {
        "schema_version": 1,
        "status": "failed",
        "type": "error",
        "summary": detail,
        "error": {"code": code, "detail": detail, "next_action": next_action},
        "model_called": False,
    }
