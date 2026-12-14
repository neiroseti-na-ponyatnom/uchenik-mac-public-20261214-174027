from __future__ import annotations

import json
import re
import mimetypes
import socket
import socketserver
import tempfile
import threading
import time
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from uchenik import __version__
from uchenik.backup import create_backup, list_backups, restore_backup
from uchenik.browser import open_course, read_course, read_open_page
from uchenik.capture import ask_screen, capture_once, list_sources, remember_moment, start_recording, status as capture_status, stop_media
from uchenik.connect import handle_request, list_apps, snippet
from uchenik.mcp_http import handle as mcp_http
from uchenik.mcp_tasks import http_task
from uchenik.notify import test_channel
from uchenik.dialogue import MODEL_CALLS
from uchenik.kurs import adopt, drop, entered, open_cabinet, set_pause, view as kurs_view
from uchenik.learn import import_course, import_files
from uchenik.paths import ui_dir
from uchenik.loopback import append_audio, mark_moment, sound_status, start_listen
from uchenik.program import add_from_folder, catalog, finish_webinar, mark_done, remove_card
from uchenik.settings import load_public, save_settings
from uchenik.contexts import create_context, list_contexts
from uchenik.events import handle_get as events_get
from uchenik.kb.errors import KbError, fail_body
from uchenik.kb.http import handle_get, handle_post
from uchenik.learning_http import try_get as learning_get
from uchenik.learning_http import learning_patch
from uchenik.learning_http import try_post as learning_post
from uchenik.store import connect, list_documents, list_tasks, list_turns
from uchenik.telegram_face import post as telegram_post
from uchenik.telegram_face import status as telegram_status
from uchenik.update_source import check_update, download_update
from uchenik.voice.audio import VoiceConflict, VoiceError
from uchenik.voice.service import (
    handle_dialogue,
    handle_save,
    handle_utterance,
    interrupt_voice,
    pending,
    update_voice,
    voice_status,
)

HOST = "127.0.0.1"
PORT = 8765
STARTED = time.perf_counter()


class LoopbackServer(ThreadingHTTPServer):
    """Слушает только 127.0.0.1 и не делает обратный DNS.

    Обычный HTTPServer.server_bind вызывает socket.getfqdn. На macOS это
    уходит в mDNS и система показывает запрос на поиск устройств в локальной сети.
    """

    address_family = socket.AF_INET
    allow_reuse_address = 1

    def server_bind(self) -> None:
        host, port = self.server_address[:2]
        # Пустой адрес и 0.0.0.0 на macOS — это входящая локальная сеть и системный запрос.
        if host in {"", "0.0.0.0", "::", "::0"}:
            host = "127.0.0.1"
            self.server_address = (host, port)
        socketserver.TCPServer.server_bind(self)
        host = self.server_address[0]
        if host != "127.0.0.1":
            raise OSError("Ядро слушает только 127.0.0.1.")
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        return

    def _send(self, code: int, payload: dict | None = None, body: bytes | None = None, content_type: str = "application/json; charset=utf-8") -> None:
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        data = body or b""
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        # Клиент Windows после паузы повторяет запрос в старый канал и считает обрыв ошибкой.
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _limit(self) -> int:
        path = urlparse(self.path).path
        if path in {"/v1/imports", "/v1/voice/utterance", "/v1/webinar"}:
            return 8_000_000
        return 1_048_576

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length < 0 or length > self._limit():
            raise ValueError("too large")
        raw = self.rfile.read(length) if length else b"{}"
        found = json.loads(raw.decode("utf-8"))
        if not isinstance(found, dict):
            raise ValueError("object required")
        return found

    def _origin_ok(self) -> bool:
        site = (self.headers.get("Sec-Fetch-Site") or "").lower()
        if site in {"cross-site", "same-site"}:
            return False
        origin = (self.headers.get("Origin") or "").rstrip("/")
        if not origin:
            return True
        port = self.server.server_address[1]
        return origin in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

    def _allowed(self, path: str, role: str) -> bool:
        if path == "/health":
            return True
        if self.command == "GET" and not path.startswith("/v1") and path != "/mcp":
            return True
        if path == "/v1/grants":
            if role != "picker":
                self._send(403 if role else 401, {"error": "Папку выбирает только окно Ученика."})
                return False
            return True
        human_only = (
            path in {"/v1/settings", "/v1/settings/native", "/v1/settings/agent", "/v1/agent/stop", "/v1/connect", "/v1/backup", "/v1/notifications/test", "/v1/contexts", "/v1/telegram"}
            or path.startswith("/v1/materials")
            or path in {"/v1/capture", "/v1/capture/sources", "/v1/webinar"}
            or path.startswith("/v1/model-budget")
            or path.startswith("/v1/human-approval")
            or path.startswith("/v1/runtime")
            or path in {"/v1/webinar/plan", "/v1/ledger", "/v1/schedules"}
            or path.startswith("/v1/schedules/")
            or "/preflight" in path
            or "/revoke" in path
        )
        if human_only:
            if role != "human":
                self._send(403 if role else 401, {"error": "Это действие доступно только из окна Ученика."})
                return False
            return True
        if path.startswith("/v1") or path == "/mcp":
            if role not in {"human", "machine"}:
                self._send(401, {"error": "Нужен вход из окна Ученика."})
                return False
        return True

    def _guard(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in {"127.0.0.1", "localhost"}:
            self._send(403, {"error": "Открой Ученика на этом компьютере."})
            return False
        path = urlparse(self.path).path
        if self.command in {"POST", "PUT", "PATCH"}:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._send(415, {"error": "Нужен запрос в формате JSON."})
                return False
        if not self._origin_ok():
            self._send(403, {"error": "Запрос с другого сайта не принимается."})
            return False
        from uchenik.auth import role_for, token_from_header

        role = role_for(token_from_header(self.headers))
        self.uchenik_role = role
        return self._allowed(path, role)

    def _course_route(self, parsed, payload=None) -> bool:
        """Тонкая human-граница над существующим разбором курса и idempotency."""
        found = re.fullmatch(r'/v1/courses/([0-9a-fA-F-]{16,80})/(scope|summary)', parsed.path)
        if not found:
            return False
        from uchenik.kb.errors import ok_body
        from uchenik.kb.ops import human_only, only, require_key, digest
        from uchenik.kb.articles import course_scope
        from uchenik.program import summarize_course, read_course_summary
        from uchenik.store import now
        source_id, action = found.groups()
        db = connect()
        def checked_scope(lesson_ids, *, external_model=False):
            from uchenik.coursebook import rights_for
            scope = course_scope(db, source_id, lesson_ids, external_model=external_model)
            source = db.execute('SELECT origin FROM learning_sources WHERE id=?', (source_id,)).fetchone()
            required = {'read', 'retain'} | ({'infer', 'derived', 'external_model'} if external_model else set())
            # HTTP не раскрывает даже пустую опись после отзыва; внутренний helper
            # сохраняет прежний контракт безопасного пустого scope для локального учёта.
            for lesson_id in scope['lesson_ids'] or [None]:
                rights = rights_for(db, source['origin'], source_id=source_id, lesson_id=lesson_id)
                if not rights or not required <= set(rights['effects']):
                    raise KbError(403, 'SOURCE_FORBIDDEN', 'Материалы курса больше не разрешены для этого действия.')
            return scope
        try:
            if payload is None:
                query = parse_qs(parsed.query)
                lesson_ids = query.get('lesson_ids')
                if lesson_ids is not None:
                    lesson_ids = [part for value in lesson_ids for part in value.split(',') if part]
                scope = checked_scope(lesson_ids)
                if action == 'scope':
                    data = scope
                    data.pop('material', None)  # GET не передаёт исходный корпус и не вызывает модель.
                else:
                    data = read_course_summary(db, source_id, lesson_ids)
                self._send(200, ok_body('Состояние разбора курса.', data))
                return True
            human_only(getattr(self, 'uchenik_role', ''))
            if action != 'summary':
                raise KbError(405, 'METHOD_NOT_ALLOWED', 'Состояние курса доступно только для чтения.')
            only(payload, {'lesson_ids'})
            lesson_ids = payload.get('lesson_ids')
            scope = checked_scope(lesson_ids, external_model=True)
            key = require_key(self.headers.get('Idempotency-Key') or '')
            operation = 'course_summary:' + source_id
            sha = digest({'source_id': source_id, **payload})
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT payload_sha,response_json FROM kb_idempotency WHERE operation=? AND key=?', (operation, key)).fetchone()
            if row:
                db.rollback()
                if row['payload_sha'] != sha:
                    raise KbError(409, 'CONFLICT', 'Ключ относится к другому запросу.')
                cached = json.loads(row['response_json'])
                # Даже cached результат нельзя показать после смены scope/прав.
                if cached.get('data', {}).get('scope_sha256') != scope['sha256']:
                    raise KbError(403, 'SOURCE_FORBIDDEN', 'Материалы или разрешения курса изменились.')
                from uchenik.lifecycle import instance_id
                if (cached.get('data', {}).get('status') == 'running'
                        and cached['data'].get('instance_id') != instance_id()):
                    cached['data'].update(status='unknown', model_called=None,
                                          reason='Прежний разбор прервался. Исход не подтверждён; новая отправка не запускалась.')
                    cached['model_called'] = None
                self._send(200, cached)
                return True
            from uchenik.lifecycle import instance_id
            pending = ok_body('Разбор курса начат; повтор не запускает новую отправку.',
                              {'status': 'running', 'scope_sha256': scope['sha256'],
                               'model_called': None, 'instance_id': instance_id()})
            pending['model_called'] = None
            db.execute('INSERT INTO kb_idempotency(operation,key,payload_sha,response_json,created_utc) VALUES (?,?,?,?,?)',
                       (operation, key, sha, json.dumps(pending, ensure_ascii=False), now()))
            db.commit()  # Квитанция до внешнего эффекта; транзакция не держится во время SDK.
            data = summarize_course(db, source_id, lesson_ids)
            body = ok_body('Результат разбора курса. Полное освоение не подтверждается этим действием.', data)
            body['model_called'] = data.get('model_called')
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE kb_idempotency SET response_json=? WHERE operation=? AND key=?',
                       (json.dumps(body, ensure_ascii=False), operation, key))
            db.commit()
            self._send(200, body)
        except KbError as exc:
            if db.in_transaction:
                db.rollback()
            self._send(exc.status, fail_body(exc))
        except (ValueError, TypeError):
            if db.in_transaction:
                db.rollback()
            self._send(400, {'error': 'Неверный список уроков курса.'})
        except Exception:
            if db.in_transaction:
                db.rollback()
            self._send(503, {'error': 'Разбор курса не завершён. Повторная отправка автоматически не выполнялась.'})
        finally:
            db.close()
        return True

    def do_GET(self) -> None:  # noqa: N802
        if not self._guard():
            return
        parsed = urlparse(self.path)
        if self._course_route(parsed):
            return
        if events_get(self, parsed):
            return
        if parsed.path == "/health":
            self._send(200, health(getattr(self, "uchenik_role", "")))
            return
        if parsed.path == "/v1/model-budget":
            from uchenik.model_policy import status
            self._send(200, status())
            return
        if parsed.path == "/v1/settings":
            self._send(200, load_public())
            return
        if parsed.path == "/v1/activity":
            db = connect()
            try:
                self._send(200, {"tasks": list_tasks(db), "model_calls": MODEL_CALLS["count"]})
            finally:
                db.close()
            return
        if parsed.path == "/v1/contexts":
            db = connect()
            try:
                self._send(200, {"contexts": list_contexts(db), "model_called": False})
            finally:
                db.close()
            return
        if parsed.path == "/v1/dialogue":
            db = connect()
            try:
                selected = parse_qs(parsed.query).get("context_id", ["default"])[0]
                try:
                    turns = list_turns(db, context_id=selected)
                except ValueError:
                    self._send(400, {"error": "Неверный номер разговора."})
                    return
                self._send(200, {"turns": turns, "pending": pending(db, conversation=selected), "context_id": selected})
            finally:
                db.close()
            return
        if parsed.path == "/v1/voice":
            self._send(200, voice_status())
            return
        if parsed.path == "/v1/integrations":
            self._send(200, {"apps": list_apps()})
            return
        if parsed.path == "/v1/connect":
            self._send(200, {"apps": list_apps(), "snippet": snippet()})
            return
        if parsed.path == "/v1/telegram":
            self._send(200, telegram_status())
            return
        if parsed.path == "/v1/program":
            self._send(200, catalog())
            return
        if parsed.path == "/v1/kurs":
            self._send(200, kurs_view())
            return
        if parsed.path == "/v1/webinar":
            self._send(200, sound_status())
            return
        if parsed.path == "/v1/capture/sources":
            self._send(200, list_sources())
            return
        if parsed.path == "/v1/capture":
            self._send(200, capture_status())
            return
        if parsed.path == "/v1/materials" or parsed.path.startswith("/v1/materials/"):
            from uchenik.learn import list_materials, material_bytes
            from uchenik.kb.errors import KbError, fail_body
            from urllib.parse import quote
            db = connect()
            try:
                if parsed.path == "/v1/materials":
                    self._send(200, list_materials(db))
                else:
                    db.execute("BEGIN IMMEDIATE")
                    name, raw = material_bytes(db, parsed.path.removeprefix("/v1/materials/"))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name, safe=""))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    self.wfile.write(raw)
                    db.rollback()
            except KbError as exc:
                self._send(exc.status, fail_body(exc))
            finally:
                db.close()
            return
        if parsed.path == "/v1/backup":
            self._send(200, list_backups())
            return
        if parsed.path == "/v1/documents":
            db = connect()
            try:
                self._send(200, {"documents": list_documents(db)})
            finally:
                db.close()
            return
        if handle_get(self, parsed):
            return
        if learning_get(self, parsed):
            return
        if parsed.path == "/v1/tasks":
            db = connect()
            try:
                self._send(200, {"tasks": list_tasks(db)})
            finally:
                db.close()
            return
        task = http_task("GET", parsed.path, None)
        if task is not None:
            self._send(task[0], task[1])
            return
        self._static(parsed.path)

    def do_PATCH(self) -> None:  # noqa: N802
        if not self._guard():
            return
        parsed = urlparse(self.path)
        try:
            payload = self._read_json()
        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
            code = 413 if str(exc) == "too large" else 400
            text = "Запрос слишком большой." if code == 413 else "Не понял запрос."
            self._send(code, {"error": text})
            return
        if learning_patch(self, parsed, payload):
            return
        self._send(404, {"error": "Нет такой команды."})

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard():
            return
        parsed = urlparse(self.path)
        try:
            payload = self._read_json()
        except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
            code = 413 if str(exc) == "too large" else 400
            text = "Запрос слишком большой." if code == 413 else "Не понял запрос."
            self._send(code, {"error": text})
            return
        if self._course_route(parsed, payload):
            return
        if learning_post(self, parsed, payload):
            return
        if handle_post(self, parsed, payload):
            return
        if parsed.path.startswith("/v1/model-budget/"):
            from uchenik.model_policy import prepare, confirm, revoke, reconcile
            action = parsed.path.rsplit("/", 1)[-1]
            try:
                if action in {'live-cycle-preview', 'live-cycle-confirm'}:
                    from uchenik import live_cycle
                    actor = getattr(self, 'uchenik_role', '')
                    result = (live_cycle.prepare(payload, actor) if action == 'live-cycle-preview'
                              else live_cycle.confirm(payload, actor))
                elif action == "preview":
                    result = prepare(payload)
                elif action == "confirm":
                    result = confirm(payload)
                elif action == "revoke":
                    result = revoke()
                elif action == "reconcile":
                    result = reconcile(payload)
                else:
                    self._send(404, {"error": "Нет такого действия с расходами."})
                    return
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
                return
            self._send(200, result)
            return
        if parsed.path in {'/v1/settings/native', '/v1/settings/agent', '/v1/agent/stop'}:
            try:
                if parsed.path == '/v1/settings/native':
                    from uchenik.distribution_settings import native_settings
                    result = native_settings(payload)
                elif parsed.path == '/v1/settings/agent':
                    from uchenik.agent_runtime import configure
                    result = configure(payload)
                else:
                    from uchenik.agent_runtime import stop
                    result = stop()
            except ValueError as exc:
                self._send(400, {'error': str(exc)})
                return
            self._send(200, result)
            return
        if parsed.path == "/v1/settings":
            try:
                if payload.get("check_mind"):
                    from uchenik.mind import check_route

                    self._send(200, check_route())
                    return
                if 'connection' in payload or 'connection_id' in payload:
                    from uchenik.connection_settings import save
                    self._send(200, save(payload))
                    return
                saved = save_settings(
                    base_url=payload.get("base_url"),
                    model=payload.get("model"),
                    api_key=payload.get("api_key") if "api_key" in payload else None,
                    clear_key=bool(payload.get("clear_key")),
                    seller=payload.get("seller") if "seller" in payload else None,
                    provider=payload.get('provider'),
                    credential_service=payload.get('credential_service'),
                    credential_account=payload.get('credential_account'),
                )
                if "autostart" in payload:
                    from uchenik.autostart import apply_autostart

                    started = apply_autostart(bool(payload.get("autostart")))
                    saved["autostart"] = started["autostart"]
                    saved["summary"] = started["summary"]
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
                return
            self._send(200, saved)
            return
        if parsed.path == "/v1/grants":
            from uchenik.grants import grant_path

            self._send(200, grant_path(str(payload.get("path") or "")))
            return
        if parsed.path == "/v1/runtime/stop":
            if payload.get("confirmation") is not True:
                self._send(400, {"error": "Выход нужно подтвердить."})
                return
            from uchenik.lifecycle import append_event, request_stop

            from uchenik.mcp_tasks import stop_query_worker
            from uchenik.webinar_plan import stop_schedule_worker
            schedule_stopped = stop_schedule_worker()
            queries_stopped = stop_query_worker()
            media = stop_media()
            if not schedule_stopped:
                self._send(202, {"status": "stopping", "summary": "Самостоятельное занятие ещё останавливается. Выход не подтверждён."})
                return
            if not queries_stopped:
                self._send(202, {"status": "stopping", "summary": "Локальный поиск ещё останавливается. Выход не подтверждён."})
                return
            if media.get("status") != "completed":
                # Не завершать ядро, бросив ещё работающий дочерний TTS.
                self._send(202, media)
                return
            db = connect()
            try:
                append_event(db, "runtime", "runtime.stopping", {})
                result = request_stop()
            finally:
                db.close()
            self._send(200, result)
            return
        if parsed.path == "/v1/imports":
            if any(key in payload for key in ("directory", "path", "folder")):
                self._send(400, {"error": "Папку выбирают в окне Ученика. Произвольный путь не принимается."})
                return
            db = connect()
            try:
                if isinstance(payload.get("grant"), str):
                    from uchenik.grants import import_grant

                    result = import_grant(db, payload["grant"])
                elif isinstance(payload.get("files"), list):
                    result = import_files(db, payload["files"])
                else:
                    self._send(400, {"error": "Нужны файлы или папка, выбранная в окне."})
                    return
            finally:
                db.close()
            self._send(200, result)
            return
        if parsed.path == "/v1/highlights":
            from uchenik.store import add_document

            text = " ".join(str(payload.get("text") or "").split())
            db = connect()
            try:
                if not text:
                    self._send(400, {"error": "Напиши мысль, потом сохрани."})
                    return
                add_document(db, "мысль", "Мысль", text[:4000])
                db.commit()
            finally:
                db.close()
            self._send(200, {"status": "completed", "summary": "Мысль сохранена."})
            return
        if parsed.path == "/v1/dialogue":
            db = connect()
            try:
                try:
                    result = handle_dialogue(db, payload)
                except VoiceConflict as exc:
                    self._send(409, {"error": str(exc)})
                    return
                except VoiceError as exc:
                    self._send(400, {"error": str(exc)})
                    return
            finally:
                db.close()
            self._send(200, result)
            return
        if parsed.path == "/v1/voice":
            self._voice(lambda: update_voice(payload))
            return
        if parsed.path == "/v1/voice/interrupt":
            self._voice(interrupt_voice)
            return
        if parsed.path == "/v1/voice/utterance":
            db = connect()
            try:
                try:
                    result = handle_utterance(db, payload)
                except VoiceConflict as exc:
                    self._send(409, {"error": str(exc)})
                    return
                except VoiceError as exc:
                    self._send(400, {"error": str(exc)})
                    return
            finally:
                db.close()
            self._send(200, result)
            return
        if parsed.path == "/v1/knowledge/save":
            db = connect()
            try:
                try:
                    result = handle_save(db, payload)
                except VoiceConflict as exc:
                    self._send(409, {"error": str(exc)})
                    return
                except VoiceError as exc:
                    self._send(400, {"error": str(exc)})
                    return
            finally:
                db.close()
            self._send(200, result)
            return
        if parsed.path == "/v1/browser/open":
            try:
                result = open_course(str(payload.get("url") or ""))
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
                return
            self._send(200, result)
            return
        if parsed.path == "/v1/browser/read":
            found = read_open_page()
            if found["status"] != "completed":
                self._send(200, found)
                return
            db = connect()
            try:
                imported = import_course(db, [found])
            finally:
                db.close()
            found["task_id"] = imported["task_id"]
            found["status"] = imported["status"]
            found["summary"] = imported["summary"]
            found.pop("text", None)
            self._send(200, found)
            return
        if parsed.path == "/mcp":
            self._send(200, mcp_http(payload))
            return
        if parsed.path == "/v1/connect":
            self._send(200, handle_request(payload))
            return
        if parsed.path.startswith("/v1/integrations/") and parsed.path.endswith("/prepare"):
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) == 4:
                self._send(200, handle_request({"id": parts[2]}))
                return
        if parsed.path == "/v1/telegram":
            db = connect()
            try:
                result = telegram_post(db, payload)
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
                return
            finally:
                db.close()
            self._send(200, result)
            return
        if parsed.path == "/v1/backup":
            if "select_instance" in payload:
                from uchenik.backup import select_instance
                self._send(200, select_instance(payload["select_instance"], payload.get("confirmation")))
                return
            if payload.get("restore"):
                self._send(200, restore_backup(str(payload.get("name") or "")))
                return
            if payload.get("check"):
                self._send(200, check_update())
                return
            if payload.get("download"):
                self._send(200, download_update())
                return
            self._send(200, create_backup())
            return
        if parsed.path == "/v1/kurs":
            try:
                if payload.get("url"):
                    result = open_cabinet(str(payload.get("url") or ""))
                elif payload.get("entered"):
                    result = entered()
                elif "pause" in payload:
                    result = set_pause(bool(payload.get("pause")))
                elif payload.get("adopt"):
                    result = adopt(str(payload.get("adopt")))
                elif payload.get("drop"):
                    result = drop(str(payload.get("drop")))
                else:
                    raise ValueError("Не понял шаг курса.")
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
                return
            self._send(200, result)
            return
        if parsed.path == "/v1/program":
            try:
                if payload.get("folder"):
                    self._send(200, add_from_folder(str(payload.get("folder"))))
                elif payload.get("remove"):
                    self._send(200, remove_card(str(payload.get("remove"))))
                elif payload.get("done"):
                    self._send(200, mark_done(str(payload.get("done"))))
                else:
                    raise ValueError("Не понял урок.")
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
            return
        if parsed.path == "/v1/webinar":
            if payload.get("start"):
                if payload.get("system_audio_consent") is not True:
                    self._send(403, {"error": "Для звука приложения нужно отдельное подтверждение в связанном занятии. Личный микрофон не заменяет его."})
                    return
                from uchenik.loopback import resume_listen
                self._send(200, resume_listen())
                return
            if payload.get("pause"):
                from uchenik.loopback import pause_listen
                from uchenik.capture import pause_recording
                frames, audio = pause_recording(), pause_listen()
                paused = frames.get("paused") is True and audio.get("stopped") is True
                self._send(200, {"status": "completed" if paused else "pausing",
                                 "paused": paused, "capture": frames, "audio": audio,
                                 "summary": "Запись кадров и получение звука на паузе." if paused else "Пауза запрошена; медиапотоки ещё завершаются."})
                return
            if payload.get("audio_base64"):
                import base64

                try:
                    raw = base64.b64decode(str(payload.get("audio_base64")), validate=False)
                except Exception:
                    self._send(400, {"error": "Запись не разобрана."})
                    return
                self._send(200, append_audio(raw))
                return
            if payload.get("mark"):
                self._send(200, mark_moment(str(payload.get("mark"))))
                return
            if payload.get("keep"):
                db = connect()
                try:
                    self._send(200, remember_moment(db))
                finally:
                    db.close()
                return
            if payload.get("ask"):
                db = connect()
                try:
                    self._send(200, ask_screen(db))
                finally:
                    db.close()
                return
            db = connect()
            try:
                result = finish_webinar(db, str(payload.get("text") or ""))
            finally:
                db.close()
            self._send(200, result)
            return
        if parsed.path == "/v1/capture":
            if payload.get("stop"):
                self._send(200, stop_media(finalize=True))
                return
            if payload.get("pause"):
                from uchenik.capture import pause_recording

                self._send(200, pause_recording())
                return
            if payload.get("resume"):
                from uchenik.capture import resume_recording

                self._send(200, resume_recording())
                return
            if payload.get("select"):
                from uchenik.capture import select_source

                try:
                    self._send(200, select_source(str(payload.get("select") or "")))
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
                return
            if payload.get("start"):
                self._send(200, start_recording(connect))
                return
            db = connect()
            try:
                result = capture_once(db)
            finally:
                db.close()
            self._send(200, result)
            return
        task = http_task("POST", parsed.path, payload)
        if task is not None:
            self._send(task[0], task[1])
            return
        if parsed.path == "/v1/contexts":
            try:
                code, body = create_context(payload, self.headers.get("Idempotency-Key") or "")
                self._send(code, body)
            except KbError as exc:
                self._send(exc.status, fail_body(exc))
            return
        if parsed.path == "/v1/notifications/test":
            try:
                self._send(200, test_channel(str(payload.get("channel") or "")))
            except KbError as exc:
                self._send(exc.status, fail_body(exc))
            return
        if parsed.path == "/v1/browser/course":
            found = read_course()
            if found["status"] != "completed":
                self._send(200, found)
                return
            db = connect()
            try:
                imported = import_course(db, found.get("pages") or [], note=str(found.get("note") or ""))
            finally:
                db.close()
            self._send(200, {"status": imported["status"], "summary": imported["summary"], "task_id": imported["task_id"]})
            return
        self._send(404, {"error": "Нет такого действия."})

    def _voice(self, fn) -> None:
        try:
            self._send(200, fn())
        except VoiceConflict as exc:
            self._send(409, {"error": str(exc)})
        except VoiceError as exc:
            self._send(400, {"error": str(exc)})

    def _static(self, path: str) -> None:
        root = ui_dir().resolve()
        relative = "index.html" if path in {"", "/"} else path.lstrip("/")
        target = (root / relative).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            self._send(404, {"error": "Нет страницы."})
            return
        if not target.is_file():
            self._send(404, {"error": "Нет страницы."})
            return
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if mime.startswith("text/") or mime in {"application/javascript", "application/json"}:
            mime += "; charset=utf-8"
        self._send(200, body=target.read_bytes(), content_type=mime)


def health(role: str = "") -> dict:
    from uchenik.lifecycle import instance_id
    from uchenik.migrate import current_version

    db_state = "ok"
    schema = 0
    try:
        db = connect()
        try:
            db.execute("select 1").fetchone()
            schema = current_version(db)
        finally:
            db.close()
    except Exception:
        db_state = "blocked"
    payload = {
        "schema_version": 1,
        "status": "ok" if db_state == "ok" else "blocked",
        "name": "uchenik",
        "core": "running",
        "version": __version__,
        "instance_id": instance_id(),
        "db": db_state,
        "schema": schema,
        "model_calls": MODEL_CALLS["count"],
        "uptime_s": round(time.perf_counter() - STARTED, 3),
    }
    if role in {"human", "machine", "picker"}:
        payload["role"] = role
    return payload


def serve(port: int | None = None) -> None:
    import os

    from uchenik.auth import ensure_tokens
    from uchenik.lifecycle import acquire_instance, bind_server, publish_instance, release_instance

    chosen = PORT if port is None else port
    if port is None:
        raw = os.environ.get("UCHENIK_PORT", "").strip()
        if raw.isdigit():
            chosen = int(raw)
    if acquire_instance() == "already":
        print("ALREADY", flush=True)
        return
    ensure_tokens()
    from uchenik.lifecycle import recover_tasks
    from uchenik.store import connect as open_db

    db = open_db()
    try:
        recover_tasks(db)
    finally:
        db.close()
    server = LoopbackServer((HOST, chosen), Handler)
    actual = server.server_address[1]
    publish_instance(actual)
    bind_server(server)
    from uchenik.mcp_tasks import start_query_worker, stop_query_worker
    from uchenik.webinar_plan import start_schedule_worker, stop_schedule_worker
    start_query_worker()
    start_schedule_worker()
    print(f"PORT={actual}", flush=True)
    try:
        server.serve_forever()
    finally:
        stop_schedule_worker(timeout=None)
        from uchenik.capture import stop_media
        stop_media()
        stop_query_worker(timeout=None)
        server.server_close()
        release_instance()
