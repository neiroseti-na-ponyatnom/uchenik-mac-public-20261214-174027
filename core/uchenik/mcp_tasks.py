"""Задачи MCP внутри уже запущенного ядра. Отдельный процесс моста сюда не ходит."""

from __future__ import annotations

import hashlib
import json
import re
import threading
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from uchenik.kb.errors import KbError
from uchenik.store import connect, now

_KEY = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_CONTEXT = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_TASK_PATH = re.compile(r"^/v1/tasks/([A-Za-z0-9_-]{8,80})(/result|/cancel|/resume)?$")
_PATH_KEYS = {"directory", "path", "command", "file", "folder", "cwd", "root"}
_QUERY_LOCK = threading.RLock()
_QUERY_WAKE = threading.Event()
_QUERY_HALT = threading.Event()
_QUERY_THREAD: threading.Thread | None = None
_QUERY_ACTIVE: tuple[str, threading.Event] | None = None
_LOCAL_EXECUTORS = {"learn": "local_import", "skill": "local_skill", "apply": "local_practice"}
_EXECUTORS = {"local_query", *_LOCAL_EXECUTORS.values()}


def start_query_worker() -> None:
    """Один локальный SQLite/FTS-исполнитель, не новый агентный фреймворк.

    Только query, приём текста learn, чтение skill и подготовка apply.
    Ни моделей, ни команд, ни подтверждения практики от имени человека.
    """
    global _QUERY_THREAD
    with _QUERY_LOCK:
        # После runtime stop новые submit/resume не должны оживить работника.
        if _QUERY_HALT.is_set():
            return
        if _QUERY_THREAD is None or not _QUERY_THREAD.is_alive():
            _QUERY_THREAD = threading.Thread(target=_query_loop, name="uchenik-local-query", daemon=True)
            _QUERY_THREAD.start()
        _QUERY_WAKE.set()


def stop_query_worker(timeout: float | None = 5.0) -> bool:
    with _QUERY_LOCK:
        _QUERY_HALT.set()
        _QUERY_WAKE.set()
        worker = _QUERY_THREAD
        if _QUERY_ACTIVE:
            _QUERY_ACTIVE[1].set()
    if worker is not None and worker is not threading.current_thread():
        worker.join(timeout=None if timeout is None else max(0.0, timeout))
    return worker is None or not worker.is_alive()


def _query_loop() -> None:
    while not _QUERY_HALT.is_set():
        _QUERY_WAKE.clear()
        db = connect()
        try:
            rows = db.execute("SELECT id,detail FROM tasks WHERE status='queued' AND (lease_owner IS NULL OR lease_owner='' OR lease_until<=?) ORDER BY created_utc,id", (now(),)).fetchall()
            task = next((r['id'] for r in rows if _extra(r['detail']).get('executor') in _EXECUTORS
                         and _extra(r['detail']).get('usage_status') == 'none'
                         and _extra(r['detail']).get('effect_status') == 'none'
                         and not _extra(r['detail']).get('unknown_outcome')
                         and not _extra(r['detail']).get('cancel_requested')), None)
        finally:
            db.close()
        if task is None:
            _QUERY_WAKE.wait(1.0)
            continue
        try:
            state = _row(task)
            if state and _extra(state['detail']).get('executor') == 'local_query':
                _run_query(task)
            else:
                _run_local_handler(task)
        except (OSError, sqlite3.Error, ValueError):
            # Незавершённая running-запись остаётся для штатного recovery.
            # Не маскировать ошибку хранилища успешным ответом или бесконечным retry.
            return


def _run_query(task_id: str) -> None:
    global _QUERY_ACTIVE
    from uchenik.lifecycle import append_event
    from uchenik.store import search, add_turn
    from uchenik.dialogue import _without_model, _source_refs
    from uchenik.coursebook import source_allowed
    owner = str(uuid.uuid4())
    cancel = threading.Event()
    db = connect()
    with _QUERY_LOCK:
        _QUERY_ACTIVE = (task_id, cancel)
        if _QUERY_HALT.is_set():
            cancel.set()
    try:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        extra = _extra(row['detail']) if row else {}
        if (not row or row['status'] != 'queued' or extra.get('executor') != 'local_query'
                or extra.get('cancel_requested') or cancel.is_set() or extra.get('unknown_outcome')
                or (row['lease_owner'] and row['lease_until'] and row['lease_until'] > now())
                or extra.get('usage_status') != 'none' or extra.get('effect_status') != 'none'):
            db.rollback()
            return
        extra['version'] = _task_version(row['detail']) + 1
        extra['worker_cleanup'] = False
        lease = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
        db.execute("UPDATE tasks SET status='running',summary=?,detail=?,lease_owner=?,lease_until=?,updated_utc=? WHERE id=?",
                   ('Ищу в разрешённых локальных материалах. Модель не вызывается.', json.dumps(extra,ensure_ascii=False), owner, lease, now(),task_id))
        append_event(db,'tasks','task.running',{'task_id':task_id,'executor':'local_query'},commit=False)
        db.commit()
        query, context = extra['query'], extra['context_id']
        hits = []
        failed = False
        selected = extra.get('input_source_refs') or []
        forbidden = any(not source_allowed(db, source) for source in selected)
        try:
            # SQLite умеет прерывать вычисление; Event — только запрос, не ack.
            db.set_progress_handler(lambda: int(cancel.is_set() or _QUERY_HALT.is_set()), 100)
            if not forbidden:
                hits = search(db, query, strict=True, sources=selected)
        except sqlite3.OperationalError:
            failed = not cancel.is_set() and not _QUERY_HALT.is_set()
        finally:
            db.set_progress_handler(None, 0)
        # К этому моменту read-operation уже вернулась и SQLite handler снят.
        # Только теперь можно подтвердить cancel; состояние и результат атомарны.
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        latest = _extra(current['detail'])
        if current['lease_owner'] != owner or current['status'] not in {'running','cancelling'}:
            db.rollback()
            return
        cancelled = bool(cancel.is_set() or _QUERY_HALT.is_set() or latest.get('cancel_requested') or current['status']=='cancelling')
        if cancelled:
            state, summary = 'cancelled', 'Локальный поиск остановлен. Результат и сообщения не сохранены.'
            latest.update(result=None, worker_cleanup=True)
        elif failed:
            state, summary = 'failed', 'Локальный поиск не завершился. Модель не вызывалась.'
            latest.update(result=None, worker_cleanup=True)
        elif forbidden or any(not source_allowed(db, source) for source in selected) or any(
                not source_allowed(db, str(hit.get('source') or '')) for hit in hits):
            state, summary = 'blocked', 'Разрешение источника отозвано или истекло. Результат и сообщения не сохранены.'
            latest.update(result=None, source_refs=[], worker_cleanup=True)
        else:
            # BEGIN IMMEDIATE не даёт отзыву прав обогнать commit результата.
            # Тот же context-bound источник поправок, что у обычного dialogue.
            # Читаем в commit-транзакции: отзыв не может обогнать сохранение.
            from uchenik.voice.save import context_corrections
            corrections = context_corrections(db, context)
            refs, answer = _source_refs(hits), _without_model(hits, corrections)
            for correction in corrections:
                for ref in correction['sources']:
                    if ref not in refs:
                        refs.append(ref)
            state, summary = 'completed', 'Поиск в локальных материалах выполнен. Это цитаты, не вывод модели.'
            latest.update(source_refs=refs, result={'answer':answer,'hits':hits,'sources':refs,'answer_mode':'local_excerpts','model_called':False},
                          effect_status='local_history',worker_cleanup=True)
            add_turn(db,'user',query,False,context_id=context)
            add_turn(db,'uchenik',answer,False,context_id=context,source_refs=refs)
        latest['version'] = _task_version(current['detail']) + 1
        db.execute('UPDATE tasks SET status=?,summary=?,detail=?,lease_owner=\'\',lease_until=\'\',updated_utc=? WHERE id=?',
                   (state,summary,json.dumps(latest,ensure_ascii=False),now(),task_id))
        append_event(db,'tasks','task.'+state,{'task_id':task_id,'executor':'local_query','worker_cleanup':True},commit=False)
        db.commit()
    except Exception as failure:
        db.rollback()
        db.set_progress_handler(None, 0)
        try:
            # Операция уже вернулась. Если хранилище снова доступно, не оставлять
            # умерший running до следующего запуска и не повторять запрос молча.
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
            if current and current['lease_owner'] == owner and current['status'] in {'running', 'cancelling'}:
                latest = _extra(current['detail'])
                unknown = latest.get('unknown_outcome') or latest.get('usage_status') == 'unknown' or latest.get('effect_status') == 'unknown'
                state = 'reconcile' if unknown else ('cancelled' if cancel.is_set() or _QUERY_HALT.is_set() or latest.get('cancel_requested') else 'failed')
                latest.update(result=None, worker_cleanup=True, version=_task_version(current['detail']) + 1)
                db.execute("UPDATE tasks SET status=?,summary=?,detail=?,lease_owner='',lease_until='',updated_utc=? WHERE id=?",
                    (state, 'Локальный поиск прервался. Результат и сообщения не сохранены.', json.dumps(latest, ensure_ascii=False), now(), task_id))
                append_event(db, 'tasks', 'task.' + state, {'task_id': task_id, 'executor': 'local_query', 'worker_cleanup': True}, commit=False)
                db.commit()
            else:
                db.rollback()
                raise failure
        except Exception:
            db.rollback()
            raise failure from None
    finally:
        db.set_progress_handler(None,0)
        db.close()
        with _QUERY_LOCK:
            if _QUERY_ACTIVE and _QUERY_ACTIVE[0] == task_id:
                _QUERY_ACTIVE = None


def _handler_input(intent: str, arguments: dict) -> dict:
    """Три явных вида входа, не диспетчер произвольных функций/команд."""
    fields = set(arguments) & {'files', 'competency_id', 'cards'}
    allowed = {'learn': {'files'}, 'skill': {'competency_id'}, 'apply': {'competency_id', 'cards'}}.get(intent, set())
    if fields - allowed:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Поля не соответствуют выбранной локальной операции.')
    if intent == 'learn':
        files = arguments.get('files')
        if not isinstance(files, list) or not 1 <= len(files) <= 20:
            raise KbError(400, 'VALIDATION_REQUIRED', 'Передай от одного до двадцати текстов, не путь к папке.')
        for item in files:
            if (not isinstance(item, dict) or set(item) != {'name', 'text'}
                    or not isinstance(item['name'], str) or not 1 <= len(item['name']) <= 180
                    or item['name'] in {'.', '..'} or any(ch in item['name'] for ch in ('/', chr(92), ':'))
                    or not isinstance(item['text'], str) or not item['text'].strip()):
                raise KbError(400, 'VALIDATION_REQUIRED', 'Нужны простое имя и непустой текст; пути и команды не принимаются.')
        if sum(len(item['text'].encode('utf-8')) for item in files) > 800000:
            raise KbError(400, 'VALIDATION_REQUIRED', 'Общий текст превышает 800 КБ.')
        return {'files': files}
    if intent in {'skill', 'apply'}:
        identity = arguments.get('competency_id')
        if not isinstance(identity, str) or not re.fullmatch(r'[0-9a-fA-F-]{36}', identity):
            raise KbError(400, 'VALIDATION_REQUIRED', 'Нужен номер существующего навыка.')
        result = {'competency_id': identity}
        if intent == 'apply':
            cards = arguments.get('cards')
            if not isinstance(cards, list) or not 1 <= len(cards) <= 30:
                raise KbError(400, 'VALIDATION_REQUIRED', 'Нужны карточки для подготовки локальной практики.')
            if any(not isinstance(card, dict) or set(card) & _PATH_KEYS for card in cards):
                raise KbError(400, 'FORBIDDEN', 'Карточки — данные, не команды или пути.')
            if len(json.dumps(cards, ensure_ascii=False).encode('utf-8')) > 100000:
                raise KbError(400, 'VALIDATION_REQUIRED', 'Карточки превышают 100 КБ.')
            result['cards'] = cards
        return result
    return {}


def _run_local_handler(task_id: str) -> None:
    """Короткие локальные обработчики. Эффект + task/event в одной SQLite-транзакции."""
    global _QUERY_ACTIVE
    from uchenik.lifecycle import append_event
    from uchenik.coursebook import source_allowed
    owner, cancel = str(uuid.uuid4()), threading.Event()
    db = connect()
    with _QUERY_LOCK:
        _QUERY_ACTIVE = (task_id, cancel)
        if _QUERY_HALT.is_set():
            cancel.set()
    try:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        extra = _extra(row['detail']) if row else {}
        if (not row or row['status'] != 'queued' or extra.get('executor') not in _LOCAL_EXECUTORS.values()
                or extra.get('executor') != _LOCAL_EXECUTORS.get(row['intent'])
                or extra.get('cancel_requested') or cancel.is_set() or extra.get('unknown_outcome')
                or extra.get('usage_status') != 'none' or extra.get('effect_status') != 'none'
                or (row['lease_owner'] and row['lease_until'] and row['lease_until'] > now())):
            db.rollback()
            return
        extra.update(version=_task_version(row['detail']) + 1, worker_cleanup=False, safe_to_retry=False)
        db.execute("UPDATE tasks SET status='running',detail=?,lease_owner=?,lease_until=?,updated_utc=? WHERE id=?",
                   (json.dumps(extra, ensure_ascii=False), owner,
                    (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(), now(), task_id))
        append_event(db, 'tasks', 'task.running', {'task_id': task_id, 'executor': extra['executor']}, commit=False)
        db.commit()
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        extra = _extra(row['detail'])
        if row['lease_owner'] != owner or row['status'] not in {'running', 'cancelling'}:
            db.rollback()
            return
        if cancel.is_set() or _QUERY_HALT.is_set() or extra.get('cancel_requested'):
            raise KbError(409, 'CANCELLED', 'Локальная операция отменена до сохранения.')
        selected = extra.get('input_source_refs') or []
        if any(not source_allowed(db, ref) for ref in selected):
            raise KbError(403, 'SOURCE_FORBIDDEN', 'Разрешение источника отозвано.')
        inp = extra['handler_input']
        # Повторная валидация сохранённого входа при восстановлении.
        _handler_input(row['intent'], inp)
        refs = []
        if row['intent'] == 'learn':
            from uchenik.learn import import_files
            result = import_files(db, inp['files'], task_id=task_id, within_transaction=True)
            result.update(model_called=False, understanding_verified=False)
            state, summary = result['status'], result['summary'] + ' Это приём текста, не подтверждение понимания.'
        else:
            from uchenik.kb.skills import read_competency
            skill = read_competency(db, inp['competency_id'], refresh_index=False)
            document = db.execute('SELECT d.id,d.source,d.title,d.sha256 FROM documents d JOIN kb_competencies c ON c.document_id=d.id WHERE c.public_id=?', (inp['competency_id'],)).fetchone()
            refs = [{'document_id': document['id'], 'source': document['source'], 'title': document['title'], 'sha256': document['sha256']}]
            if selected and document['source'] not in selected:
                raise KbError(403, 'SOURCE_FORBIDDEN', 'Навык вне выбранных источников.')
            if row['intent'] == 'skill':
                from uchenik.mcp_tools import method_transfer
                result = method_transfer(db, inp['competency_id'], extra['context_id'], source_scope=selected)
                refs = result['source_refs']
                state, summary = 'completed', 'Прочитан существующий метод. Новый навык не объявлен освоенным и никуда не установлен.'
            else:
                from uchenik.kb.practice import queue_practice
                result = queue_practice(db, {**inp, 'context_id': extra['context_id'], 'scope_id': 'local', 'budget_id': '0'},
                                        task_id, 'machine', task_id=task_id, within_transaction=True)
                state, summary = 'waiting_user', result['summary']
                extra['practice_id'] = result['data']['id']
        if cancel.is_set() or _QUERY_HALT.is_set():
            raise KbError(409, 'CANCELLED', 'Остановка запрошена; локальные изменения откачены.')
        extra.update(version=_task_version(row['detail']) + 1, result=result, source_refs=refs,
                     worker_cleanup=True, effect_status='local_record')
        db.execute("UPDATE tasks SET status=?,summary=?,detail=?,lease_owner='',lease_until='',updated_utc=? WHERE id=?",
                   (state, summary, json.dumps(extra, ensure_ascii=False), now(), task_id))
        append_event(db, 'tasks', 'task.' + state, {'task_id': task_id, 'executor': extra['executor'], 'worker_cleanup': True}, commit=False)
        db.commit()
    except Exception as exc:
        db.rollback()
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        if current and current['lease_owner'] == owner and current['status'] in {'running', 'cancelling'}:
            extra = _extra(current['detail'])
            state = ('cancelled' if cancel.is_set() or _QUERY_HALT.is_set() or extra.get('cancel_requested')
                     else 'blocked' if isinstance(exc, KbError) and exc.status in {403, 422} else 'failed')
            summary = exc.detail if isinstance(exc, KbError) else 'Локальная операция не завершена. Изменения не сохранены; автоматического повтора нет.'
            extra.update(result=None, worker_cleanup=True, effect_status='none', version=_task_version(current['detail']) + 1)
            db.execute("UPDATE tasks SET status=?,summary=?,detail=?,lease_owner='',lease_until='',updated_utc=? WHERE id=?",
                       (state, summary, json.dumps(extra, ensure_ascii=False), now(), task_id))
            append_event(db, 'tasks', 'task.' + state, {'task_id': task_id, 'worker_cleanup': True}, commit=False)
            db.commit()
        else:
            db.rollback()
            raise
    finally:
        db.close()
        with _QUERY_LOCK:
            if _QUERY_ACTIVE and _QUERY_ACTIVE[0] == task_id:
                _QUERY_ACTIVE = None


def submit_task(arguments: dict) -> dict:
    _reject_paths(arguments)
    if set(arguments) - {'intent', 'query', 'source_refs', 'context_id', 'idempotency_key', 'files', 'competency_id', 'cards'}:
        raise KbError(400, 'VALIDATION_REQUIRED', 'В задаче есть неподдерживаемые поля.')
    if _QUERY_HALT.is_set():
        raise KbError(409, 'CONFLICT', 'Ядро останавливается. Новая задача не принята.')
    intent = " ".join(str(arguments.get("intent") or "").split())
    if not intent:
        raise KbError(400, "VALIDATION_REQUIRED", "Напиши, что сделать.", "Коротко сформулируй задачу.")
    if len(intent) > 2000:
        raise KbError(400, "VALIDATION_REQUIRED", "Задача слишком длинная.", "Сократи формулировку.")
    query = arguments.get('query')
    local_query = intent == 'query'
    if local_query:
        if not isinstance(query, str) or not query.strip() or len(query) > 4000:
            raise KbError(400, 'VALIDATION_REQUIRED', 'Для локального поиска нужен непустой вопрос до 4000 знаков.')
        query = query.strip()
    elif query is not None:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Поле query используется только с intent=query. Другие задачи не подменяются поиском.')
    handler_input = _handler_input(intent, arguments)
    available = local_query or intent in _LOCAL_EXECUTORS
    refs = _refs(arguments.get("source_refs"))
    if intent == 'learn' and refs:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Переданный текст не переобозначает уже зарегистрированный источник.')
    context_id = _context(arguments.get("context_id"))
    key = _idempotency(arguments.get("idempotency_key"))
    # query/skill/apply из MCP используют тот же выбор источников именованного
    # разговора, что dialogue.reply, а не расширяют его до всей базы.
    scope_db = connect()
    try:
        context = scope_db.execute('SELECT source_refs FROM contexts WHERE id=?', (context_id,)).fetchone()
        bound = _refs(json.loads(context['source_refs'])) if context else []
    finally:
        scope_db.close()
    if bound and intent != 'learn':
        if refs and not set(refs) <= set(bound):
            raise KbError(403, 'SOURCE_FORBIDDEN', 'Источники задачи вне выбранного разговора.')
        refs = refs or bound
    payload = {"intent": intent, "source_refs": refs, "context_id": context_id}
    if local_query:
        payload['query'] = query
    if handler_input:
        payload['handler_input'] = handler_input
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    db = connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        if key:
            row = db.execute(
                "SELECT payload_sha, response_json FROM kb_idempotency WHERE operation=? AND key=?",
                ("mcp_submit", key),
            ).fetchone()
            if row:
                if row["payload_sha"] != digest:
                    db.rollback()
                    raise KbError(409, "CONFLICT", "Этот повтор уже относится к другой задаче.", "Начни задачу заново.")
                db.rollback()
                if available:
                    start_query_worker()
                return json.loads(row["response_json"])
        task_id = str(uuid.uuid4())
        stamp = now()
        extra = {"context_id": context_id, "source_refs": refs, "result": None, "version": 1}
        if local_query:
            extra.update(executor='local_query', query=query, input_source_refs=refs,
                         safe_to_retry=True, usage_status='none', effect_status='none')
        elif available:
            extra.update(executor=_LOCAL_EXECUTORS[intent], handler_input=handler_input, input_source_refs=refs,
                         safe_to_retry=False, usage_status='none', effect_status='none')
        summary = "Локальный поиск принят в очередь. Результат ещё не получен." if local_query else "Исполнитель этого вида поручения пока недоступен. Сохранена только заявка; выполнение не начато."
        if available and not local_query:
            summary = 'Локальная операция принята в очередь; модель и внешние действия не запускаются.'
        extra['executor_available'] = available
        detail = json.dumps(extra, ensure_ascii=False)
        db.execute(
            "INSERT INTO tasks(id, intent, status, summary, detail, created_utc, updated_utc) VALUES (?,?,?,?,?,?,?)",
            (task_id, intent[:500], "queued", summary, detail, stamp, stamp),
        )
        body = {
            "task_id": task_id,
            "status": "queued",
            "executor_available": available,
            "context_id": context_id,
            "summary": summary,
            "done": False,
            "error": None,
            "model_called": False,
        }
        if key:
            db.execute(
                "INSERT INTO kb_idempotency(operation, key, payload_sha, response_json, created_utc) VALUES (?,?,?,?,?)",
                ("mcp_submit", key, digest, json.dumps(body, ensure_ascii=False), stamp),
            )
        db.commit()
        if available:
            start_query_worker()
        return body
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise
    finally:
        db.close()


def record_local_query(db, message: str, context_id: str, result: dict, *, within_transaction: bool = False) -> str:
    """Зафиксировать фактически законченный локальный поиск одним task ID во всех интерфейсах.

    Это не исполнитель произвольного learn/apply и не подмена очереди готовым ответом.
    Вызывается после завершения reply(use_model=False); сеть/модель здесь не запускаются.
    """
    if result.get("model_called") or result.get("answer_mode") != "local_excerpts":
        raise ValueError("Нужен результат реально выполненного локального поиска.")
    task_id = str(uuid.uuid4())
    stamp = now()
    detail = {"context_id": _context(context_id), "source_refs": result.get("sources") or [],
              "result": {"answer": result.get("answer") or "", "hits": result.get("hits") or [],
                         "answer_mode": "local_excerpts", "model_called": False},
              "version": 1, "attempt": 1, "usage_status": "none", "effect_status": "local_history"}
    if within_transaction:
        if not db.in_transaction:
            raise ValueError("Нужна общая транзакция диалога и результата.")
    else:
        if db.in_transaction:
            raise ValueError("Результат поиска должен быть сохранён до записи карточки задачи.")
        db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("INSERT INTO tasks(id,intent,status,summary,detail,created_utc,updated_utc) VALUES (?,?,?,?,?,?,?)",
                   (task_id, message[:500], "completed", "Поиск в локальных материалах выполнен. Модель не вызывалась.", json.dumps(detail, ensure_ascii=False), stamp, stamp))
        from uchenik.lifecycle import append_event
        append_event(db, "tasks", "task.completed", {"task_id": task_id, "context_id": detail["context_id"],
                                                     "result_kind": "local_excerpts", "model_called": False}, commit=False)
        if not within_transaction:
            db.commit()
    except Exception:
        db.rollback()
        raise
    return task_id


def task_status(task_id: str) -> dict:
    row = _row(task_id)
    if row is None:
        return {"task_id": task_id, "status": "missing", "error": "NOT_FOUND", "summary": "Такой задачи нет.", "model_called": False}
    return _view(row)


def get_result(task_id: str) -> dict:
    row = _row(task_id)
    if row is None:
        return {"task_id": task_id, "status": "missing", "error": "NOT_FOUND", "summary": "Такой задачи нет.", "result": None, "model_called": False}
    view = _view(row)
    if row["status"] not in {"completed", "failed", "cancelled", "waiting_user"}:
        view["error"] = "NOT_READY"
        view["summary"] = "Результата ещё нет."
        view["result"] = None
        return view
    extra = _extra(row["detail"])
    from uchenik.coursebook import source_allowed
    db = connect()
    try:
        refs = list(extra.get("source_refs") or [])
        if extra.get('executor') == 'local_skill':
            from uchenik.mcp_tools import method_transfer
            try:
                # Re-authorize, do not replace cached body or claim recompilation.
                current_transfer = method_transfer(db, extra['handler_input']['competency_id'], extra['context_id'],
                                                  source_scope=extra.get('input_source_refs') or [])
            except KbError as exc:
                view.update(error='SOURCE_FORBIDDEN', result=None, summary=exc.detail)
                return view
            stored_refs = (extra.get('result') or {}).get('source_refs') or []
            refs.extend(ref for ref in stored_refs if ref not in refs)
            context = db.execute('SELECT source_refs FROM contexts WHERE id=?', (extra['context_id'],)).fetchone()
            bound = _refs(json.loads(context['source_refs'])) if context else []
            selected = extra.get('input_source_refs') or []
            local_marks = {'saved-correction:' + item['id'] for item in current_transfer['corrections']}
            if any(scope and any(not isinstance(ref, dict) or
                                 (ref.get('source') not in scope and ref.get('source') not in local_marks) for ref in refs)
                   for scope in (bound, selected)):
                view.update(error='SOURCE_FORBIDDEN', result=None, summary='Сохранённый метод вне выбранных источников.')
                return view
        # Метод/подготовка практики требуют derived, не только сохранённого raw read.
        effects = {'derived'} if extra.get('executor') in {'local_skill', 'local_practice'} else set()
        if any(isinstance(ref, dict) and not source_allowed(db, str(ref.get("source") or ""), effects) for ref in refs):
            view.update({"error": "SOURCE_FORBIDDEN", "result": None, "summary": "Результат использует источник с отозванным или истёкшим разрешением."})
            return view
    finally:
        db.close()
    view["result"] = extra.get("result") if "result" in extra else row["summary"]
    view["error"] = None
    return view


def cancel_task(task_id: str, expected_version: int | None = None) -> dict:
    db = connect()
    changed = False
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT id, intent, status, summary, detail, created_utc, updated_utc FROM tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            db.rollback()
            return {"task_id": task_id, "status": "missing", "error": "NOT_FOUND", "summary": "Такой задачи нет.", "model_called": False}
        version = _task_version(row["detail"])
        if expected_version is not None and expected_version != version:
            db.rollback()
            view = _view(row)
            view["error"] = "CONFLICT"
            view["summary"] = "Задача уже изменилась. Открой её ещё раз."
            return view
        if row["status"] in {"completed", "failed"}:
            db.rollback()
            view = _view(row)
            view["error"] = "ALREADY_FINISHED"
            view["summary"] = "Задача уже закончилась. Отменять нечего."
            return view
        if row["status"] not in {"cancelled", "cancelling", "reconcile"}:
            extra = _extra(row["detail"])
            unknown = extra.get("unknown_outcome") is True or extra.get("usage_status") == "unknown" or extra.get("effect_status") == "unknown"
            if unknown:
                next_status, summary = "reconcile", "Исход действия неизвестен. Нужна сверка; отмена и повтор не подтверждены."
            elif row["status"] in {"queued", "accepted"} or (
                    row["status"] == "waiting_user" and extra.get("executor") == "local_practice") or (
                    row["status"] == "blocked" and extra.get("executor") in _EXECUTORS
                    and extra.get("worker_cleanup") is True):
                next_status, summary = "cancelled", "Задача отменена."
            else:
                next_status, summary = "cancelling", "Отмена запрошена. Фактическая остановка работника ещё не подтверждена."
            if extra.get('executor') == 'local_practice' and row['status'] == 'waiting_user':
                db.execute("UPDATE kb_practice SET status='cancelled',nonce_hash=NULL,version=version+1,summary=?,updated_utc=? WHERE task_id=? AND status='waiting_user'",
                           ('Практика отменена через задачу до запуска.', now(), task_id))
            detail = _with_version(row["detail"], version + 1, cancel_requested=True,
                                   **({'result': None} if next_status == 'cancelled' else {}))
            db.execute(
                "UPDATE tasks SET status=?, summary=?, detail=?, updated_utc=? WHERE id=?",
                (next_status, summary, detail, now(), task_id),
            )
            from uchenik.lifecycle import append_event
            append_event(db, "tasks", "task.cancel_requested", {"task_id": task_id, "status": next_status}, commit=False)
            db.commit()
            with _QUERY_LOCK:
                if _QUERY_ACTIVE and _QUERY_ACTIVE[0] == task_id:
                    _QUERY_ACTIVE[1].set()
            changed = True
            row = db.execute(
                "SELECT id, intent, status, summary, detail, created_utc, updated_utc FROM tasks WHERE id=?",
                (task_id,),
            ).fetchone()
        else:
            db.rollback()
        return _view(row)
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise
    finally:
        db.close()


def _row(task_id: str):
    db = connect()
    try:
        row = db.execute(
            "SELECT id, intent, status, summary, detail, created_utc, updated_utc FROM tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        return None if row is None else dict(row)
    finally:
        db.close()


def resume_task(task_id: str, expected_version: int) -> dict:
    if _QUERY_HALT.is_set():
        raise KbError(409, 'CONFLICT', 'Ядро останавливается. Повтор не начат.')
    db = connect()
    changed = False
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT id, intent, status, summary, detail, created_utc, updated_utc FROM tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        if row is None:
            db.rollback()
            return {"task_id": task_id, "status": "missing", "error": "NOT_FOUND", "summary": "Такой задачи нет.", "model_called": False}
        version = _task_version(row["detail"])
        if expected_version != version:
            db.rollback()
            view = _view(row)
            view["error"] = "CONFLICT"
            view["summary"] = "Задача уже изменилась. Открой её ещё раз."
            return view
        extra = _extra(row["detail"])
        unknown = extra.get("unknown_outcome") is True or extra.get("usage_status") == "unknown" or extra.get("effect_status") == "unknown"
        if row["status"] in {"running", "cancelling", "reconcile"} or unknown:
            db.rollback()
            view = _view(row)
            view["error"] = "CONFLICT"
            view["summary"] = "Предыдущая попытка ещё выполняется, останавливается или требует сверки исхода."
            return view
        if row['status'] == 'waiting_user' and extra.get('executor') == 'local_practice':
            db.rollback()
            view = _view(row)
            view.update(error='CONFLICT', summary='Практика ждёт подтверждения человека в окне, не повторного запуска задачи.')
            return view
        if row["status"] != "queued":
            if row["status"] in {"completed", "failed", "cancelled"}:
                parent_id = task_id
                task_id = str(uuid.uuid4())
                attempt = extra.get("attempt", 1)
                attempt = attempt + 1 if type(attempt) is int and attempt >= 1 else 2
                fresh = {"context_id": extra.get("context_id"), "source_refs": extra.get("source_refs", []),
                         "result": None, "version": 1, "parent_task_id": parent_id, "attempt": attempt}
                if extra.get('executor') == 'local_query':
                    fresh.update(executor='local_query', query=extra['query'],
                                 input_source_refs=extra.get('input_source_refs', []),
                                 safe_to_retry=True, usage_status='none', effect_status='none')
                elif extra.get('executor') in _LOCAL_EXECUTORS.values():
                    fresh.update(executor=extra['executor'], handler_input=extra['handler_input'],
                                 input_source_refs=extra.get('input_source_refs', []), executor_available=True,
                                 safe_to_retry=False, usage_status='none', effect_status='none')
                stamp = now()
                db.execute("INSERT INTO tasks(id,intent,status,summary,detail,created_utc,updated_utc) VALUES (?,?,?,?,?,?,?)",
                           (task_id, row["intent"], "queued", "Задача снова в очереди.", json.dumps(fresh, ensure_ascii=False), stamp, stamp))
                # Исходный результат/статус остаются; версия защищает от второго retry.
                db.execute("UPDATE tasks SET detail=?, updated_utc=? WHERE id=?",
                           (_with_version(row["detail"], version + 1, retry_task_id=task_id), stamp, parent_id))
            else:
                detail = _with_version(row["detail"], version + 1)
                db.execute(
                    "UPDATE tasks SET status=?, summary=?, detail=?, lease_owner='', lease_until='', updated_utc=? WHERE id=?",
                    ("queued", "Задача снова в очереди.", detail, now(), task_id),
                )
            from uchenik.lifecycle import append_event
            append_event(db, "tasks", "task.queued", {"task_id": task_id}, commit=False)
            db.commit()
            changed = True
            row = db.execute(
                "SELECT id, intent, status, summary, detail, created_utc, updated_utc FROM tasks WHERE id=?",
                (task_id,),
            ).fetchone()
        else:
            db.rollback()
        if _extra(row['detail']).get('executor') in _EXECUTORS:
            start_query_worker()
        return _view(row)
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise
    finally:
        db.close()


def http_task(method: str, path: str, payload: dict | None) -> tuple[int, dict] | None:
    found = _TASK_PATH.fullmatch(path)
    if not found:
        return None
    task_id, suffix = found.group(1), found.group(2) or ""
    if method == "GET" and suffix == "":
        return _http_status(task_status(task_id))
    if method == "GET" and suffix == "/result":
        view = get_result(task_id)
        if view.get("error") == "NOT_READY":
            return 409, _fail("NOT_READY", view["summary"])
        return _http_status(view)
    if method == "POST" and suffix == "/cancel":
        version = _expected(payload or {})
        if version is None:
            return 400, _fail("VALIDATION_REQUIRED", "Нужна версия задачи.")
        return _http_status(cancel_task(task_id, version))
    if method == "POST" and suffix == "/resume":
        version = _expected(payload or {})
        if version is None:
            return 400, _fail("VALIDATION_REQUIRED", "Нужна версия задачи.")
        return _http_status(resume_task(task_id, version))
    return None


def _http_status(view: dict) -> tuple[int, dict]:
    code = view.get("error")
    if code == "NOT_FOUND":
        return 404, _fail("NOT_FOUND", view["summary"])
    if code == "SOURCE_FORBIDDEN":
        return 403, _fail("SOURCE_FORBIDDEN", view["summary"])
    if code in {"CONFLICT", "ALREADY_FINISHED", "NOT_READY"}:
        return 409, _fail("CONFLICT" if code != "NOT_READY" else "NOT_READY", view["summary"])
    return 200, view


def _fail(code: str, summary: str) -> dict:
    return {
        "schema_version": 1,
        "status": "failed",
        "summary": summary,
        "error": {"code": code, "detail": summary, "next_action": "Открой задачу ещё раз."},
        "model_called": False,
    }


def _expected(payload: dict) -> int | None:
    value = payload.get("expected_version")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _view(row) -> dict:
    extra = _extra(row["detail"])
    status = row["status"]
    return {
        "task_id": row["id"],
        "id": row["id"],
        "status": status,
        "intent": row["intent"],
        "executor_available": extra.get('executor_available', extra.get('executor') in _EXECUTORS),
        "context_id": extra.get("context_id"),
        "parent_task_id": extra.get("parent_task_id"),
        "retry_task_id": extra.get("retry_task_id"),
        "attempt": extra.get("attempt", 1),
        "summary": row["summary"],
        "detail": row["summary"],
        "version": _task_version(row["detail"]),
        "done": status in {"completed", "failed", "cancelled"},
        "error": None,
        "model_called": False,
    }


def _task_version(detail: str) -> int:
    value = _extra(detail).get("version")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return 1


def _with_version(detail: str, version: int, **updates) -> str:
    extra = _extra(detail)
    if not extra and detail and not str(detail).startswith("{"):
        extra = {"note": str(detail)[:500]}
    extra.update(updates)
    extra["version"] = version
    return json.dumps(extra, ensure_ascii=False)


def _event(stream: str, kind: str, body: dict) -> None:
    from uchenik.lifecycle import append_event

    db = connect()
    try:
        append_event(db, stream, kind, body)
    finally:
        db.close()


def _extra(detail: str) -> dict:
    if not detail or not str(detail).startswith("{"):
        return {}
    try:
        found = json.loads(detail)
    except json.JSONDecodeError:
        return {}
    return found if isinstance(found, dict) else {}


def _context(value) -> str:
    if value is None or value == "":
        return "default"
    if isinstance(value, str) and _CONTEXT.fullmatch(value.strip()):
        return value.strip()
    raise KbError(400, "VALIDATION_REQUIRED", "Номер разговора не подходит. Передай исходный context_id без путей и команд.")


def _idempotency(value) -> str:
    if value is None or value == "":
        return ""
    text = str(value).strip()
    if not _KEY.fullmatch(text):
        raise KbError(400, "VALIDATION_REQUIRED", "Ключ повтора задачи не подходит.", "Оставь поле пустым или передай короткий латинский ключ.")
    return text


def _refs(value) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise KbError(400, "VALIDATION_REQUIRED", "Ссылки на источники должны быть списком.", "Убери лишнее и повтори.")
    if len(value) > 20:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Можно выбрать до 20 источников.')
    clean = []
    for item in value:
        if not isinstance(item, str):
            raise KbError(400, 'VALIDATION_REQUIRED', 'Ссылка на источник должна быть строкой.')
        text = item.strip()
        if len(text) > 200:
            raise KbError(400, 'VALIDATION_REQUIRED', 'Ссылка на источник слишком длинная.')
        if _looks_like_path(text):
            # Разрешён только уже импортированный course-source, не новый путь/URL.
            registered = False
            if text.startswith('course:'):
                db = connect()
                try:
                    registered = db.execute('SELECT 1 FROM documents WHERE source=? LIMIT 1', (text,)).fetchone() is not None
                finally:
                    db.close()
            if not registered:
                raise KbError(400, "FORBIDDEN", "Произвольный путь, папка или команда не принимается: так передать нельзя.", "Папку выбирают в окне Ученика.")
        if text:
            clean.append(text)
    return clean


def _reject_paths(arguments: dict) -> None:
    for key in _PATH_KEYS:
        if key in arguments:
            raise KbError(400, "FORBIDDEN", "Произвольный путь, папка или команда не принимается: так передать нельзя.", "Папку выбирают в окне Ученика.")


def _looks_like_path(text: str) -> bool:
    if not text:
        return False
    if text.startswith(("/", "\\", ".", "~")) or ":\\" in text or text.startswith("\\\\"):
        return True
    return "/" in text or "\\" in text
