"""Один процесс ядра на папку данных. Окно его не забирает с собой.

На Windows имя Job Object держит единственный экземпляр и не включает
KILL_ON_JOB_CLOSE: закрытие окна не гасит ядро и чужие процессы клиентов.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone

from uchenik.auth import runtime_dir
from uchenik.migrate import current_version
from uchenik.paths import data_dir

_LOCK = None
_JOB = None
_INSTANCE = ""
_SERVER = None


def instance_id() -> str:
    global _INSTANCE
    if not _INSTANCE:
        _INSTANCE = str(uuid.uuid4())
    return _INSTANCE


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _stamp(moment: datetime | None = None) -> str:
    return (moment or _now()).isoformat()


def _lock_file(handle) -> None:
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _windows_job_is_ours() -> bool:
    """True, если это первый ядро в сессии. False, если имя уже занято."""
    global _JOB
    if sys.platform != "win32":
        return True
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.SetLastError.argtypes = [ctypes.c_ulong]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    # Имя Job Object без флага, который убивает процессы при закрытии ручки.
    kernel32.SetLastError(0)
    handle = kernel32.CreateJobObjectW(None, "Local\\UchenikKernel")
    if not handle:
        return True
    if ctypes.get_last_error() == 183:
        kernel32.CloseHandle(handle)
        return False
    _JOB = handle
    return True


def _release_job() -> None:
    global _JOB
    if not _JOB or sys.platform != "win32":
        _JOB = None
        return
    import ctypes

    ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(_JOB)
    _JOB = None


def release_instance() -> None:
    global _LOCK
    handle = _LOCK
    _LOCK = None
    if handle is not None:
        handle.close()
    _release_job()


def acquire_instance() -> str:
    """'owner' или 'already'. Владелец держит замок, пока ядро слушает."""
    global _LOCK
    if not _windows_job_is_ours():
        return "already"
    path = runtime_dir() / "instance.lock"
    handle = open(path, "a+", encoding="utf-8")
    try:
        if handle.tell() == 0:
            handle.write("1")
            handle.flush()
        _lock_file(handle)
    except (OSError, BlockingIOError):
        handle.close()
        _release_job()
        return "already"
    _LOCK = handle
    return "owner"


def publish_instance(port: int) -> None:
    import stat
    import tempfile
    from pathlib import Path

    from uchenik.auth import token_for

    payload = {
        "instance_id": instance_id(),
        "version": _version(),
        "pid": os.getpid(),
        "port": port,
        "schema": _schema_version(),
    }
    path = runtime_dir() / "instance.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    # Порт без секрета. Секрет моста — машинный, не человеческий.
    temp = Path(tempfile.gettempdir())
    (temp / "uchenik-port.txt").write_text(str(port), encoding="utf-8")
    token_path = temp / "uchenik-token.txt"
    token_path.write_text(token_for("machine"), encoding="utf-8")
    try:
        os.chmod(token_path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def read_instance() -> dict:
    path = runtime_dir() / "instance.json"
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def bind_server(server) -> None:
    global _SERVER
    _SERVER = server


def request_stop() -> dict:
    # Вызывается HTTP-контуром только после подтверждённого cleanup workers.
    # Атомарная квитанция переживает закрытие сокета; старая instance_id не подходит.
    from uchenik.settings import _write_private

    receipt = {"schema_version": 1, "status": "stopping", "cleanup_confirmed": True,
               "instance_id": instance_id(), "version": _version(),
               "port": read_instance().get("port"), "pid": os.getpid()}
    _write_private(runtime_dir() / "stop-receipt.json",
                   json.dumps(receipt, ensure_ascii=False).encode("utf-8"))
    server = _SERVER
    if server is not None:
        import threading
        import time

        def halt() -> None:
            time.sleep(0.05)
            server.shutdown()

        threading.Thread(target=halt, name="uchenik-stop", daemon=True).start()
    return {"schema_version": 1, "status": "stopping", "summary": "Ученик завершает работу."}


def append_event(db: sqlite3.Connection, stream: str, kind: str, body: dict, commit: bool = True) -> int:
    row = db.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 FROM schema_events WHERE stream=?",
        (stream,),
    ).fetchone()
    seq = int(row[0])
    db.execute(
        "INSERT INTO schema_events(stream, seq, kind, body, created_utc) VALUES (?,?,?,?,?)",
        (stream, seq, kind, json.dumps(body, ensure_ascii=False), _stamp()),
    )
    if commit:
        db.commit()
        from uchenik.events import wake

        wake()
    return seq


def recover_tasks(db: sqlite3.Connection) -> dict:
    """После перезапуска не повторять неизвестный внешний эффект и не принимать строку за результат.

    Только явно помеченная локальная идемпотентная работа без начатого эффекта
    возвращается в очередь. Старый checkpoint: сам по себе не доказательство.
    """
    if db.in_transaction:
        raise ValueError("Восстановление требует отдельной транзакции.")
    finished, requeued, reconcile = [], [], []
    db.execute("BEGIN IMMEDIATE")
    try:
        rows = db.execute("SELECT id, status, detail FROM tasks WHERE status IN ('running','cancelling') ORDER BY created_utc").fetchall()
        for row in rows:
            raw = row["detail"] or ""
            try:
                detail = json.loads(raw)
                if not isinstance(detail, dict):
                    detail = {}
            except (TypeError, ValueError):
                detail = {}
            unknown = (detail.get("unknown_outcome") is True or
                       detail.get("usage_status") == "unknown" or
                       detail.get("effect_status") == "unknown")
            safe = (row["status"] == "running" and not unknown and
                    detail.get("safe_to_retry") is True and detail.get("effect_status") == "none" and
                    detail.get("usage_status") == "none" and not detail.get("cancel_requested"))
            status = "queued" if safe else "reconcile"
            summary = "Ждёт продолжения после остановки; перед выполнением нужна повторная проверка прав." if safe else "Работа прервалась. До сверки результата и расходов повтор запрещён."
            detail.update({"version": int(detail.get("version") or 1) + 1,
                           "recovery_required": not safe, "restart_observed": True})
            if raw and not raw.lstrip().startswith("{"):
                detail["legacy_detail"] = raw
            db.execute("UPDATE tasks SET status=?, summary=?, detail=?, lease_owner='', lease_until='', updated_utc=? WHERE id=?",
                       (status, summary, json.dumps(detail, ensure_ascii=False), _stamp(), row["id"]))
            (requeued if safe else reconcile).append(row["id"])
        sessions = db.execute(
            """SELECT e.stream,e.kind,e.body FROM schema_events e
               JOIN (SELECT stream,MAX(seq) AS tail FROM schema_events
                     WHERE stream LIKE 'capture.session:%' GROUP BY stream) s
               ON e.stream=s.stream AND e.seq=s.tail"""
        ).fetchall()
        for session in sessions:
            if session["kind"] in {"capture.stopped", "capture.recovered"}:
                continue
            checkpoint = json.loads(session["body"])
            append_event(db, session["stream"], "capture.gap",
                         {"session_id": checkpoint["session_id"], "cursor": checkpoint.get("cursor", 0),
                          "selected": checkpoint.get("selected", ""), "reason": "restart",
                          "resumed": False, "state": "blocked"}, commit=False)
            append_event(db, session["stream"], "capture.recovered",
                         {"session_id": checkpoint["session_id"], "cursor": checkpoint.get("cursor", 0),
                          "selected": checkpoint.get("selected", ""), "reason": "restart",
                          "resumed": False, "state": "blocked", "worker_cleanup": "process_ended"}, commit=False)
        append_event(db, "capture", "capture.gap", {"reason": "restart", "resumed": False}, commit=False)
        if rows:
            append_event(db, "tasks", "tasks.recovered", {"finished": finished, "requeued": requeued, "reconcile": reconcile}, commit=False)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"finished": finished, "requeued": requeued, "reconcile": reconcile}


def claim_lease(db: sqlite3.Connection, task_id: str, owner: str, seconds: int = 30, now: datetime | None = None) -> bool:
    """Одна атомарная выдача аренды, без read-then-write гонки и запуска terminal задач."""
    if not isinstance(owner, str) or not owner.strip() or type(seconds) is not int or not 1 <= seconds <= 3600:
        raise ValueError("Неверный владелец или срок аренды.")
    moment = now or _now()
    expiry = _stamp(moment + timedelta(seconds=seconds))
    cursor = db.execute(
        """UPDATE tasks SET lease_owner=?, lease_until=?, updated_utc=?
           WHERE id=? AND status IN ('queued','running') AND
           (lease_owner IS NULL OR lease_owner='' OR lease_owner=? OR lease_until IS NULL OR lease_until<=?)""",
        (owner, expiry, _stamp(moment), task_id, owner, _stamp(moment)),
    )
    db.commit()
    return cursor.rowcount == 1


def _version() -> str:
    from uchenik import __version__

    return __version__


def _schema_version() -> int:
    from uchenik.store import connect

    db = connect()
    try:
        return current_version(db)
    finally:
        db.close()
