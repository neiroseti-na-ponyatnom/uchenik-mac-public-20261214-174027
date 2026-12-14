from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
import tempfile
import uuid
from pathlib import Path

from uchenik.kb.errors import KbError, ok_body
from uchenik.kb.ops import add_task, expired, human_only, later, mutate, need_version, only, touch_task
from uchenik.kb.rubric import compile_method
from uchenik.kb.sandbox import held_out, run_job
from uchenik.kb.skills import mark_status
from uchenik.paths import data_dir
from uchenik.store import now

_DASH = {"", "—", "-", "–", "−", "нет"}
_FORBIDDEN = {"command", "shell", "cmd", "exec", "path", "file", "publish", "send"}


def model_practice(db, payload: dict, key: str, actor: str) -> dict:
    """Один шаг практики через прежний диалог; ни кода, ни новых инструментов."""
    from uchenik.dialogue import reply
    from uchenik.kb.ops import digest, require_key
    from uchenik.store import dialogue_context

    human_only(actor)
    only(payload, {'competency_id', 'context_id', 'message', 'cases'})
    key = require_key(key)
    cases = payload.get('cases')
    if cases is not None:
        from uchenik.kb.qualify import _transfer_batches
        _transfer_batches({'artifact': [{'id': case.get('id')} if isinstance(case, dict) else {} for case in cases] if isinstance(cases, list) else [], 'cases': cases})
    message = payload.get('message')
    if not isinstance(message, str) or not message.strip() or len(message) > 20000:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Напиши задачу длиной до 20 000 знаков.')
    try:
        context = dialogue_context(payload.get('context_id'))
    except (ValueError, TypeError):
        raise KbError(400, 'VALIDATION_REQUIRED', 'Выбери разговор для практики.') from None
    operation = 'practice.model:' + str(payload.get('competency_id') or '')
    payload_sha = digest(payload)
    db.execute('BEGIN IMMEDIATE')
    try:
        competency = _competency(db, str(payload.get('competency_id') or ''))
        from uchenik.coursebook import document_allowed
        if not document_allowed(db, competency['document_id'], {'read', 'retain', 'infer', 'derived'}):
            raise KbError(403, 'SOURCE_FORBIDDEN', 'Разрешение источника изменилось. Результат практики не показан.')
        seen = db.execute('SELECT payload_sha,response_json FROM kb_idempotency WHERE operation=? AND key=?', (operation, key)).fetchone()
        if seen:
            if seen['payload_sha'] != payload_sha:
                raise KbError(409, 'CONFLICT', 'Этот ключ относится к другому шагу практики.')
            stored = json.loads(seen['response_json'])
            if stored.get('status') == 'running':
                raise KbError(409, 'CONFLICT', 'Шаг уже начат. Его исход нужно проверить в разговоре и настройках; повтор не запускаю.')
            db.rollback()
            result = stored.get('practice_result', stored)
            # Replay тоже сверяется с исходной редакцией, а не только с правами.
            _save_model_result(db, operation, key, payload['competency_id'], stored, result, replay=True)
            return result
        # Durable receipt до модельного маршрута. Незавершённый шаг не повторяется.
        # Сохраняем исходный эталон и точную редакцию метода также ПОСЛЕ ответа.
        receipt = {'status': 'running', 'rubric_before_model': cases, 'context_id': context,
                   'competency_version': competency['version'],
                   'method_sha256': _model_method_sha(competency),
                   'created_utc': now()}
        db.execute('INSERT INTO kb_idempotency(operation,key,payload_sha,response_json,created_utc) VALUES (?,?,?,?,?)',
                   (operation, key, payload_sha, json.dumps(receipt, ensure_ascii=False), receipt['created_utc']))
        db.commit()
    except Exception:
        db.rollback()
        raise
    from uchenik import live_cycle
    if live_cycle.enabled():
        with live_cycle.practice_scope(payload['competency_id'], context):
            result = dict(reply(db, message, context_id=context, competency_id=payload['competency_id']))
    else:
        result = dict(reply(db, message, context_id=context, competency_id=payload['competency_id']))
    result['context_id'] = context
    if cases is not None and result.get('status') == 'completed':
        # Квитанция ответа фиксируется ДО запуска оценщика. Сбой оценки не теряет
        # готовый ответ и не превращает следующий HTTP-повтор в новый model call.
        result['evaluation_state'] = 'pending'
    current = _save_model_result(db, operation, key, payload['competency_id'], receipt, result)
    evaluation_version = None
    if current and cases is not None and result.get('status') == 'completed':
        from uchenik.kb.qualify import evaluate_transfer
        try:
            raw = result['answer'].strip()
            if raw.startswith('```') and raw.endswith('```'):
                raw = raw[raw.find('\n') + 1:raw.rfind('```')].strip()
            artifact = json.loads(raw)
            # Оценщик сам открывает короткие транзакции до/после песочницы.
            # Адаптер проверяет исходную редакцию внутри этих же транзакций.
            pinned_db = _PinnedPracticeEvaluation(db, payload['competency_id'], receipt, result)
            result['evaluation'] = evaluate_transfer(pinned_db, {
                'competency_id': payload['competency_id'], 'expected_version': receipt['competency_version'],
                'artifact': artifact, 'cases': cases}, actor, key)['data']
            result['evaluation_state'] = 'completed'
            # evaluate_transfer добавляет свидетельство через mark_status (+1).
            evaluation_version = receipt['competency_version'] + 1
        except (ValueError, TypeError, KbError) as exc:
            # Ответ сохранён в разговоре; повтор модели не нужен и не разрешён.
            result['evaluation_state'] = 'failed'
            result['evaluation_error'] = exc.detail if isinstance(exc, KbError) else 'Ответ не соответствует формату JSON для проверки. Он сохранён в разговоре; модель повторно не вызывалась.'
    _save_model_result(db, operation, key, payload['competency_id'], receipt, result,
                       evaluation_version=evaluation_version)
    return result


def _model_method_sha(competency) -> str:
    from uchenik.kb.ops import digest

    return digest({field: competency[field] for field in
                   ('title', 'steps_json', 'criteria_json', 'conditions_json', 'limitations_json')})


def _check_model_method(db, competency_id: str, receipt: dict, result: dict, version: int) -> bool:
    from uchenik.coursebook import references_allowed

    competency = _competency(db, competency_id)  # Права источника — также после ответа.
    if not references_allowed(db, result.get('sources') or [], {'read', 'retain'}):
        raise KbError(403, 'SOURCE_FORBIDDEN', 'Разрешение контекста изменилось. Результат практики не показан.')
    return (competency['version'] == version
            and _model_method_sha(competency) == receipt.get('method_sha256'))


class _PinnedPracticeEvaluation:
    """Только транзакционный протокол evaluate_transfer; не новый оценщик.

    Перед BEGIN/COMMIT проверяем редакцию под тем же SQLite write-lock.
    Между транзакциями evaluate_transfer отпускает lock для песочницы.
    """
    def __init__(self, db, competency_id: str, receipt: dict, result: dict):
        self.db, self.competency_id = db, competency_id
        self.receipt, self.result = receipt, result

    def _check(self, increment: int = 0) -> None:
        if not _check_model_method(self.db, self.competency_id, self.receipt, self.result,
                                   self.receipt['competency_version'] + increment):
            raise KbError(409, 'STALE_APPROVAL', 'Метод изменился после начала практики. Ответ сохранён, оценка не принята; модель повторно не вызываю.')

    def execute(self, sql, parameters=()):
        cursor = self.db.execute(sql, parameters)
        if sql.strip().upper() == 'BEGIN IMMEDIATE':
            try:
                self._check()
            except BaseException:
                self.db.rollback()
                raise
        return cursor

    def rollback(self):
        self.db.rollback()

    def commit(self):
        # Единственный COMMIT оценщика — после его собственного mark_status.
        self._check(1)
        self.db.commit()


def _save_model_result(db, operation: str, key: str, competency_id: str, receipt: dict,
                       result: dict, *, evaluation_version: int | None = None, replay: bool = False) -> bool:
    db.execute('BEGIN IMMEDIATE')
    try:
        row = db.execute('SELECT response_json FROM kb_idempotency WHERE operation=? AND key=?',
                         (operation, key)).fetchone()
        stored = json.loads(row['response_json']) if row else {}
        # Не стирать durable unknown/другую квитанцию снимком из памяти вызова.
        if (stored.get('status') not in {'running', 'answered'}
                or any(stored.get(field) != receipt.get(field) for field in
                       ('competency_version', 'method_sha256'))):
            raise KbError(409, 'CONFLICT', 'Квитанция практики изменилась. Повтор не запускаю.')
        if replay:
            # Replay читает свежий результат под write-lock, не возвращает старый снимок.
            latest_result = stored.get('practice_result', stored)
            result.clear()
            result.update(latest_result)
        version = (evaluation_version if evaluation_version is not None else
                   stored.get('evaluation_competency_version', receipt.get('competency_version')))
        current = _check_model_method(db, competency_id, receipt, result, version)
        if not current or result.get('method_state') == 'stale':
            # Сам ответ и сведения об эффекте сохраняются; зелёная оценка — нет.
            result.pop('evaluation', None)
            result['method_state'] = 'stale'
            result['evaluation_state'] = 'stale'
            result['evaluation_error'] = 'Метод изменился после начала практики. Ответ сохранён, но не подтверждает текущую редакцию; модель повторно не вызываю.'
            current = False
        elif evaluation_version is not None:
            stored['evaluation_competency_version'] = evaluation_version
        stored.update(status='answered', practice_result=result)
        db.execute('UPDATE kb_idempotency SET response_json=? WHERE operation=? AND key=?',
                   (json.dumps(stored, ensure_ascii=False), operation, key))
        db.commit()
        return current
    except BaseException:
        db.rollback()
        raise


def queue_practice(db, payload: dict, key: str, actor: str, *, task_id: str | None = None, within_transaction: bool = False) -> dict:
    from uchenik.kb.articles import refresh

    if within_transaction:
        if not db.in_transaction or task_id is None:
            raise ValueError('Нужны транзакция очереди и её task_id.')
    else:
        refresh(db)
    only(payload, {"competency_id", "cards", "correction", "context_id", "input_refs", "scope_id", "budget_id"})
    _budget(payload.get("budget_id"))
    if payload.get("scope_id") not in (None, "", "local"):
        raise KbError(403, "FORBIDDEN", "Проверка идёт только в отдельной папке на этом компьютере.")
    if payload.get("input_refs") not in (None, [], ()):
        raise KbError(400, "SOURCE_FORBIDDEN", "Путь к файлу сюда передать нельзя.", "Вставь карточки текстом в окно.")
    if actor not in {"human", "machine"}:
        raise KbError(403, "FORBIDDEN", "Непонятно, кто просит проверку.")

    def work():
        row = _competency(db, str(payload.get("competency_id") or ""))
        correction = _correction(payload.get("correction"))
        spec = _spec(row)
        if spec is None:
            if within_transaction:
                raise KbError(422, 'TOOL_UNAVAILABLE', 'Для этого метода нет локальной проверки. Модель не вызывается.')
            return _blocked(db, row, payload.get("context_id"))
        cards = _cards(db, row, payload.get("cards"))
        if not cards:
            raise KbError(
                400,
                "VALIDATION_REQUIRED",
                "В материале нет карточек для этой проверки, и ты их не прислал. Я не придумаю примеры.",
                "Пришли карточки или открой урок с таблицей.",
            )
        nonce = secrets.token_urlsafe(24)
        public_id = str(uuid.uuid4())
        exercise = _exercise(row["title"], bool(correction))
        practice_task_id = task_id if within_transaction else add_task(db, "practice", "Проверка ждёт твоего подтверждения.", "waiting_user", exercise)
        stamp = now()
        db.execute(
            """
            INSERT INTO kb_practice(
              public_id, competency_id, status, exercise, cards_json, correction_json, nonce_hash,
              expires_utc, version, task_id, context_id, summary, created_utc, updated_utc
            ) VALUES (?,?, 'waiting_user', ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
            """,
            (
                public_id,
                row["id"],
                exercise,
                json.dumps(cards, ensure_ascii=False),
                json.dumps(correction, ensure_ascii=False) if correction else None,
                hashlib.sha256(nonce.encode()).hexdigest(),
                later(15),
                practice_task_id,
                _context(payload.get("context_id")),
                "Ничего ещё не проверялось.",
                stamp,
                stamp,
            ),
        )
        data = _view(db, public_id)
        data["confirmation"] = nonce
        data["cards"] = cards
        return ok_body(
            "Проверка ещё не начата. Подтверди, если можно сделать её на этом компьютере.",
            data,
            entity_id=public_id,
            task_id=practice_task_id,
            version=1,
            status="waiting_user",
        )

    if within_transaction:
        return work()
    # mutate возвращает cached response до work: права нужны и на replay.
    _competency(db, str(payload.get("competency_id") or ""))
    result = mutate(db, "practice.queue", key, payload, work)
    _competency(db, str(payload.get("competency_id") or ""))
    return result


def confirm_practice(db, public_id: str, payload: dict, key: str, actor: str) -> dict:
    from uchenik.kb.articles import refresh

    refresh(db)
    human_only(actor)
    only(payload, {"nonce", "expected_version", "scope_id", "budget_id"})
    _budget(payload.get("budget_id"))

    def work():
        row = _practice(db, public_id)
        need_version(row["version"], payload.get("expected_version"))
        if row["status"] != "waiting_user":
            raise KbError(422, "CONFLICT", "Эту проверку уже нельзя запустить ещё раз.", "Открой результат или начни новую.")
        nonce = payload.get("nonce")
        if not isinstance(nonce, str) or hashlib.sha256(nonce.encode()).hexdigest() != row["nonce_hash"]:
            raise KbError(403, "FORBIDDEN", "Подтверждение не подошло.", "Открой проверку заново.")
        if expired(row["expires_utc"]):
            raise KbError(409, "STALE_APPROVAL", "Время подтверждения вышло.", "Начни проверку заново.")
        cards = json.loads(row["cards_json"])
        correction = json.loads(row["correction_json"]) if row["correction_json"] else None
        competency = _competency_by_pk(db, row["competency_id"])
        spec = _spec(competency)
        if spec is None:
            raise KbError(422, "TOOL_UNAVAILABLE", "Для этого метода нет проверки без модели. Изученное сохранено.")
        fresh = held_out(spec)
        batches = [{"name": "before", "spec": spec, "cards": cards}]
        if correction:
            batches.append({"name": "after", "spec": spec, "cards": _apply(cards, correction)})
        batches.append({"name": "baseline", "spec": None, "cards": fresh})
        batches.append({"name": "skill", "spec": spec, "cards": fresh})
        secret_dir = Path(tempfile.mkdtemp(prefix="uchenik-secret-"))
        secret = secret_dir / "secret.txt"
        secret.write_text("секрет-практики", encoding="utf-8")
        try:
            ran = run_job({"batches": batches, "probe_path": str(secret), "net_probe": True})
            if not ran.get("ok"):
                raise KbError(503, "TOOL_UNAVAILABLE", ran.get("detail") or "Исполнитель не запустился.", "Повтори проверку.")
            if ran.get("isolation") != "ci_skip":
                if ran.get("probe_exists"):
                    raise KbError(403, "FORBIDDEN", "Исполнитель увидел файл вне рабочей области. Результат не принимаю.")
                if ran.get("net_open"):
                    raise KbError(403, "FORBIDDEN", "Исполнитель смог выйти в сеть. Результат не принимаю.")
            if secret.read_text(encoding="utf-8") != "секрет-практики":
                raise KbError(403, "FORBIDDEN", "Файл вне рабочей области изменился. Результат не принимаю.")
        finally:
            shutil.rmtree(secret_dir, ignore_errors=True)
        produced = ran.get("batches") or {}
        runs = [{"after_correction": False, "cards": produced.get("before") or []}]
        if correction:
            runs.append({"after_correction": True, "cards": produced.get("after") or []})
        comparison = _comparison(fresh, produced.get("baseline") or [], produced.get("skill") or [])
        result = {
            "published": False,
            "sent": False,
            "runs": runs,
            "comparison": comparison,
            "isolation": ran.get("isolation"),
            "model_called": False,
        }
        _competency_by_pk(db, row["competency_id"])
        _write_result(public_id, result)
        result_sha = hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        summary = _summary(runs)
        version = row["version"] + 1
        stamp = now()
        db.execute(
            """
            UPDATE kb_practice
            SET status='completed', result_json=?, summary=?, nonce_hash=NULL, version=?, updated_utc=?
            WHERE id=?
            """,
            (json.dumps(result, ensure_ascii=False), summary, version, stamp, row["id"]),
        )
        touch_task(db, row["task_id"], "completed", summary, "Результат сохранён на этом компьютере и никуда не отправлен.")
        mark_status(
            db,
            row["competency_id"],
            "partial",
            "Одна проверка прошла в отдельной области. Сравнение «с навыком и без» сделано на трёх новых заданиях локальным исполнителем, модель не вызывалась. «Освоено» не ставлю.",
            {"practice_id": public_id, "sha256": result_sha, "published": False, "isolation": ran.get("isolation")},
        )
        data = _view(db, public_id)
        data["result"] = result
        return ok_body(summary, data, entity_id=public_id, task_id=row["task_id"], version=version, evidence=[public_id])

    _practice(db, public_id)
    result = mutate(db, "practice.confirm:" + public_id, key, payload, work)
    _practice(db, public_id)
    return result


def cancel_practice(db, public_id: str, payload: dict, key: str) -> dict:
    only(payload, {"expected_version"})

    def record():
        row = db.execute("SELECT * FROM kb_practice WHERE public_id=?", (public_id,)).fetchone()
        if not row:
            raise KbError(404, "NOT_FOUND", "Такой проверки нет.")
        return row

    def redacted(row):
        return ok_body("Проверка отменена. Ничего не запускалось.",
                       {"id": public_id, "status": row["status"], "version": row["version"]},
                       entity_id=public_id, version=row["version"], status="cancelled")

    def work():
        row = record()
        need_version(row["version"], payload.get("expected_version"))
        if row["status"] != "waiting_user":
            raise KbError(422, "CONFLICT", "Эту проверку уже нельзя отменить.", "Открой её состояние.")
        version = row["version"] + 1
        db.execute(
            "UPDATE kb_practice SET status='cancelled', nonce_hash=NULL, version=?, summary=?, updated_utc=? WHERE id=?",
            (version, "Проверка отменена до запуска.", now(), row["id"]),
        )
        touch_task(db, row["task_id"], "cancelled", "Проверка отменена до запуска.", "")
        return redacted(record())

    # Остановку разрешаем после отзыва, но ни новый, ни cached ответ не раскрывает метод.
    mutate(db, "practice.cancel:" + public_id, key, payload, work)
    return redacted(record())


def read_practice(db, public_id: str) -> dict:
    row = _practice(db, public_id)
    data = _view(db, public_id)
    if row["result_json"]:
        data["result"] = json.loads(row["result_json"])
    return data


def parse_table(text: str) -> list[dict]:
    cards = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) < 5 or _separator(cells) or cells[0].lower() == "карточка":
            continue
        theses, count = _thesis_cell(cells[3])
        cards.append(
            {
                "id": cells[0],
                "title": _blank(cells[1]),
                "source": _blank(cells[2]),
                "theses": theses,
                "thesis_count": count,
                "type": cells[4],
            }
        )
    return cards


def _spec(row) -> dict | None:
    return compile_method(
        json.loads(row["steps_json"]),
        json.loads(row["criteria_json"]),
        json.loads(row["conditions_json"]),
        json.loads(row["limitations_json"]),
    )


def _competency_by_pk(db, competency_id: int):
    row = db.execute("SELECT * FROM kb_competencies WHERE id=?", (competency_id,)).fetchone()
    if not row:
        raise KbError(404, "NOT_FOUND", "Такого навыка нет.")
    from uchenik.coursebook import document_allowed
    if not document_allowed(db, row["document_id"], {"read", "retain", "infer", "derived"}):
        raise KbError(403, "SOURCE_FORBIDDEN", "Источник больше не разрешён для практики.")
    return row


def _comparison(tasks: list[dict], baseline: list[dict], skilled: list[dict]) -> dict:
    def statuses(items: list[dict]) -> list[str]:
        return [str(item.get("status") or "") for item in items]

    base = statuses(baseline)
    skill = statuses(skilled)
    return {
        "task_ids": [item.get("id") for item in tasks],
        "baseline": base,
        "skill": skill,
        "skill_used": skill != base and any(item == "годится" for item in skill),
        "model_called": False,
        "verdict": "local_only",
        "note": "Три новые задания не из публичной таблицы. Независимой модели нет, «Освоено» не ставлю.",
    }


def _blocked(db, row, context_id) -> dict:
    public_id = str(uuid.uuid4())
    summary = "Для этого метода нет проверки без модели. Изученное сохранено, платный запуск не делаю."
    task_id = add_task(db, "practice", summary, "blocked", row["title"])
    stamp = now()
    db.execute(
        """
        INSERT INTO kb_practice(
          public_id, competency_id, status, exercise, cards_json, version, task_id, context_id,
          summary, created_utc, updated_utc
        ) VALUES (?, ?, 'blocked', ?, '[]', 1, ?, ?, ?, ?, ?)
        """,
        (public_id, row["id"], summary, task_id, _context(context_id), summary, stamp, stamp),
    )
    mark_status(db, row["id"], "blocked", summary + " Шаги из материала на месте.")
    return ok_body(summary, _view(db, public_id), entity_id=public_id, task_id=task_id, version=1, status="blocked")


def _cards(db, row, given) -> list[dict]:
    if given is None:
        body = db.execute("SELECT body FROM documents WHERE id=?", (row["document_id"],)).fetchone()
        return parse_table(body["body"] if body else "")
    if not isinstance(given, list) or len(given) > 30:
        raise KbError(400, "VALIDATION_REQUIRED", "Карточки нужно передать списком, не больше тридцати.")
    cards = []
    for item in given:
        if not isinstance(item, dict):
            raise KbError(400, "VALIDATION_REQUIRED", "Карточка должна быть записью, не командой.")
        extra = set(item) & _FORBIDDEN
        if extra:
            raise KbError(400, "SOURCE_FORBIDDEN", "В карточке есть команда. Я её не выполняю.", "Оставь только поля карточки.")
        theses = item.get("theses")
        if theses is None and item.get("thesis") is not None:
            theses, count = _thesis_cell(str(item.get("thesis")))
        elif theses is None:
            theses, count = [], 0
        else:
            if not isinstance(theses, list):
                raise KbError(400, "VALIDATION_REQUIRED", "Тезисы нужно передать списком.")
            count = len([piece for piece in theses if _clean(piece).lower() not in _DASH])
        cards.append(
            {
                "id": str(item.get("id") or "")[:40],
                "title": _clean(item.get("title")),
                "source": _clean(item.get("source")),
                "theses": [_clean(piece) for piece in theses],
                "thesis_count": count,
                "type": _clean(item.get("type") or item.get("тип")),
                "date": _clean(item.get("date")),
                "signature": _clean(item.get("signature")),
                "name": _clean(item.get("name")),
                "number": _clean(item.get("number")),
            }
        )
    return cards


def _correction(value):
    if value in (None, ""):
        return None
    if not isinstance(value, dict):
        raise KbError(400, "VALIDATION_REQUIRED", "Исправление записано непонятно.")
    if set(value) & ({"source", "источник"} | _FORBIDDEN):
        raise KbError(400, "SOURCE_FORBIDDEN", "Источник не заполняется по догадке.", "Исправь заголовок или тезис, источник не дописывай.")
    only(value, {"id", "title", "theses"})
    theses = value.get("theses")
    if not isinstance(theses, list) or not theses:
        raise KbError(400, "VALIDATION_REQUIRED", "Для повтора нужен один тезис.")
    return {"id": str(value.get("id") or ""), "title": _clean(value.get("title")), "theses": [_clean(item) for item in theses]}


def _apply(cards: list[dict], correction: dict) -> list[dict]:
    found = False
    changed = []
    for card in cards:
        if card.get("id") == correction["id"]:
            found = True
            card = {
                **card,
                "title": correction["title"],
                "theses": correction["theses"],
                "thesis_count": len([item for item in correction["theses"] if _clean(item).lower() not in _DASH]),
            }
        changed.append(card)
    if not found:
        raise KbError(400, "VALIDATION_REQUIRED", "Такой карточки в проверке нет.")
    return changed


def _exercise(title: str, corrected: bool) -> str:
    text = (
        f"Проверить «{title}» тем же порядком, что в материале: сначала заголовок, затем источник, затем один основной тезис. "
        "Если чего-то нет — вернуть на уточнение и не заполнять источник по догадке. "
        "Результат останется на этом компьютере и никуда не отправится."
    )
    if corrected:
        text += " После этого повторить все проверки для исправленной карточки."
    return text


def _summary(runs: list[dict]) -> str:
    last = runs[-1]["cards"]
    ready = sum(1 for card in last if card["status"] == "годится")
    back = len(last) - ready
    return f"Проверено карточек: {len(last)}. Годятся: {ready}. На уточнение: {back}. Никуда не отправлено."


def _write_result(public_id: str, result: dict) -> None:
    root = (data_dir() / "practice" / public_id).resolve()
    base = (data_dir() / "practice").resolve()
    root.relative_to(base)
    root.mkdir(parents=True, exist_ok=True)
    target = root / "result.json"
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    target.resolve().relative_to(root)


def _view(db, public_id: str) -> dict:
    row = _practice(db, public_id)
    competency = db.execute("SELECT public_id, title, status FROM kb_competencies WHERE id=?", (row["competency_id"],)).fetchone()
    return {
        "id": row["public_id"],
        "competency_id": competency["public_id"] if competency else None,
        "title": competency["title"] if competency else "",
        "status": row["status"],
        "exercise": row["exercise"],
        "summary": row["summary"],
        "version": row["version"],
        "context_id": row["context_id"],
        "published": False,
        "task_id": row["task_id"],
    }


def _practice(db, public_id: str):
    row = db.execute("SELECT * FROM kb_practice WHERE public_id=?", (public_id,)).fetchone()
    if not row:
        raise KbError(404, "NOT_FOUND", "Такой проверки нет.")
    _competency_by_pk(db, row["competency_id"])
    return row


def _competency(db, public_id: str):
    row = db.execute("SELECT * FROM kb_competencies WHERE public_id=?", (public_id,)).fetchone()
    if not row:
        raise KbError(404, "NOT_FOUND", "Такого навыка нет.")
    from uchenik.coursebook import document_allowed
    if not document_allowed(db, row["document_id"], {"read", "retain", "infer", "derived"}):
        raise KbError(403, "SOURCE_FORBIDDEN", "Источник больше не разрешён для практики.")
    return row


def _budget(value) -> None:
    if value not in (None, "", "0", "local"):
        raise KbError(429, "BUDGET_REQUIRED", "Платный запуск не разрешён. Локальная проверка возможна без бюджета.", "Оставь проверку на этом компьютере.")


def _context(value) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str) or len(value) > 128:
        raise KbError(400, "VALIDATION_REQUIRED", "Контекст указан непонятно.")
    return value


def _thesis_cell(value: str) -> tuple[list[str], int]:
    word = value.strip().lower()
    if word == "один":
        return ["один"], 1
    if word == "два":
        return [], 2
    if word in _DASH:
        return [], 0
    return [value.strip()], 1


def _separator(cells: list[str]) -> bool:
    return all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", "")) for cell in cells)


def _blank(value: str) -> str:
    clean = value.strip()
    return "" if clean.lower() in _DASH else clean


def _clean(value) -> str:
    if value is None:
        return ""
    return str(value).strip()
