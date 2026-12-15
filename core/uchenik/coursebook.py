"""Курс: права до чтения, опись уроков, плеер без скачивания.

Решение владелицы: школа открывается в уже установленном Chrome или Edge.
Видео плеера не скачивается. Закрытый урок не обходится.
"""

from __future__ import annotations

import json
import math
import re
import uuid
import hashlib
import threading
from types import MappingProxyType
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit, unquote, parse_qsl

from uchenik.kb.errors import KbError, ok_body
from uchenik.kb.ops import human_only, mutate, only, need_version
from uchenik.store import now

EFFECTS = {"metadata", "read", "capture", "retain", "infer", "external_model", "derived", "share"}
_LOCKED = re.compile(r"закрыт|стоп-урок|стоп урок|недоступ|откроется", re.IGNORECASE)
_LESSON = re.compile(r"(lesson|lecture|module|lektion|/step/|урок|занят|лекци|модул)", re.IGNORECASE)
_SAFETY = 500



_SESSION_LOCK = threading.RLock()
_ACTIVE_SESSION = None  # Непередаваемая через JSON capability текущего процесса.


def session_record(db, session_id: str) -> dict | None:
    row = db.execute("SELECT body FROM schema_events WHERE stream=? AND kind='lesson.bound' ORDER BY seq LIMIT 1",
                     ('lesson.session:' + session_id,)).fetchone()
    return json.loads(row['body']) if row else None


def session_for_context(db, context_id: str) -> dict | None:
    # Контекст занятия создаётся самим запуском и совпадает с session UUID.
    record = session_record(db, context_id)
    return record if record and record.get('context_id') == context_id else None


def session_allowed(db, record, effects=()) -> bool:
    if not record:
        return False
    rights = rights_for(db, record['origin'], source_id=record['source_id'], lesson_id=record['lesson_id'])
    return bool(rights and rights['id'] == record['rights_id'] and set(effects) <= set(rights['effects']))


def moment_context(db, record, *, through_id=None, selected_event_ids=None) -> dict:
    """Снимок ближайшего контекста и явно выбранных событий, без нового захвата."""
    if not session_allowed(db, record, {'read', 'retain'}):
        raise KbError(403, 'SOURCE_FORBIDDEN', 'Источник момента больше не разрешён.')
    if through_id is not None and (type(through_id) is not int or through_id < 1):
        raise ValueError('Некорректная граница момента.')
    streams = ('lesson.session:' + record['session_id'], 'capture.session:' + record['session_id'])
    kinds = ('lesson.audio.segment','lesson.audio.gap','lesson.page.segment','capture.frame','capture.gap')
    query = 'SELECT id,kind,body FROM schema_events WHERE stream IN (?,?) AND kind IN (' + ','.join('?' for _ in kinds) + ')'
    parameters = (*streams,*kinds)
    if through_id is not None:
        query += ' AND id<=?'
        parameters += (through_id,)
    rows = db.execute(query + ' ORDER BY id DESC LIMIT 13',parameters).fetchall()
    earlier_events_omitted = len(rows) > 12
    selected_event_ids = [] if selected_event_ids is None else selected_event_ids
    if (not isinstance(selected_event_ids, list) or len(selected_event_ids) > 12 or
            any(type(identity) is not int or identity < 1 or
                (through_id is not None and identity > through_id) for identity in selected_event_ids) or
            len(set(selected_event_ids)) != len(selected_event_ids)):
        raise ValueError('Нужны до двенадцати разных событий не позже границы момента.')
    selected_rows = []
    if selected_event_ids:
        selected_rows = db.execute(
            'SELECT id,kind,body FROM schema_events WHERE stream IN (?,?) AND id IN (' +
            ','.join('?' for _ in selected_event_ids) + ')', (*streams, *selected_event_ids)).fetchall()
        if len(selected_rows) != len(selected_event_ids):
            raise ValueError('Выбранное событие отсутствует или относится к другому занятию.')
    pinned = {row['id']: row for row in [*rows[:12], *selected_rows]}
    events = []
    for row in sorted(pinned.values(), key=lambda item: item['id']):
        value = json.loads(row['body'])
        # Один длинный текст страницы может превысить лимит сохранённой отметки.
        # Обрезание явно отмечается; хэш относится к полному durable событию.
        text = value.get('text')
        if isinstance(text,str) and len(text)>1800:
            value = {**value,'text':text[:1800],'text_truncated':True,'total_chars':len(text)}
        events.append({'event_id':row['id'],'kind':row['kind'],
            'event_sha256':hashlib.sha256(row['body'].encode()).hexdigest(),'data':value})
    return {'session_id':record['session_id'],'context_id':record['context_id'],
        'title':record['title'],'events':events,'earlier_events_omitted':earlier_events_omitted,
        'selected_event_ids':list(selected_event_ids),
        'source_refs':[{'source':'session:' + record['session_id'],'title':record['title']}],
        'meaning_verified':False,'note':'Ближайший контекст и явно выбранные события, не точная граница мысли. '
        'ASR не является проверенной цитатой; кадры перечислены, но не распознаны этим действием.'}


def trusted_session(binding, *, check_window: bool = True) -> bool:
    # ID из HTTP/MCP сам по себе не capability. После restart автопривязки нет.
    if binding is None or binding is not _ACTIVE_SESSION:
        return False
    if binding.get('schedule_id'):
        from uchenik.webinar_plan import execution_allowed
        if not execution_allowed(binding):
            return False
    from uchenik.store import connect
    from uchenik.capture import selected_identity
    db = connect()
    try:
        if not session_allowed(db, binding, {'capture', 'retain'}):
            return False
    finally:
        db.close()
    selected, native = selected_identity()
    if selected != binding['window_id'] or hashlib.sha256(json.dumps(native, sort_keys=True).encode()).hexdigest() != binding['native_sha256']:
        return False
    if check_window:
        try:
            from uchenik.capture import native_identity
            if native_identity(native) != native:
                return False
        except (OSError, KeyError, ValueError):
            return False
    return True


def start_session(db, payload: dict, actor: str) -> dict:
    human_only(actor)
    only(payload, {'source_id', 'lesson_id', 'window_id', 'system_audio_consent', 'computer_output_consent'})
    return _start_session(db, payload)


def _start_session(db, payload: dict, *, schedule=None) -> dict:
    """Общий запуск; расписание входит только через проверенный локальный dispatcher."""
    from uchenik import capture, loopback
    from uchenik.lifecycle import append_event
    global _ACTIVE_SESSION
    with _SESSION_LOCK:
        if capture.status()['running'] or (loopback._thread is not None and loopback._thread.is_alive()):
            raise KbError(409, 'CONFLICT', 'Сначала останови предыдущее занятие.')
        source = db.execute('SELECT * FROM learning_sources WHERE id=?', (str(payload.get('source_id') or ''),)).fetchone()
        lesson_id = str(payload.get('lesson_id') or '')
        lesson = db.execute('SELECT * FROM learning_lessons WHERE id=?', (lesson_id,)).fetchone()
        if not source or not lesson or lesson['state'] in {'locked', 'unknown'} or not _within_origin(lesson['url'] or lesson['origin'], source['origin']):
            raise KbError(403, 'SOURCE_FORBIDDEN', 'Выбери урок из описи этого источника.')
        rights = rights_for(db, source['origin'], source_id=source['id'], lesson_id=lesson_id)
        if not rights or not {'capture', 'retain'} <= set(rights['effects']):
            raise KbError(403, 'PERMISSION_REQUIRED', 'Для записи этого урока нужны разрешения на захват и локальное хранение.')
        capture.select_source(str(payload.get('window_id') or ''))
        selected, native = capture.selected_identity()
        if schedule is not None:
            from uchenik.webinar_plan import execution_allowed
            if (native != schedule['native'] or rights['id'] != schedule['rights_id']
                    or not execution_allowed(schedule)):
                raise KbError(403, 'PERMISSION_REQUIRED', 'Условия самостоятельного занятия изменились.')
        session_id = str(uuid.uuid4())
        record = {'session_id': session_id, 'source_id': source['id'], 'lesson_id': lesson_id,
                  'context_id': session_id, 'origin': source['origin'], 'rights_id': rights['id'],
                  'window_id': selected, 'native_sha256': hashlib.sha256(json.dumps(native, sort_keys=True).encode()).hexdigest(),
                  'title': lesson['title'], 'started_utc': now(),
                  'system_audio_consent': payload.get('system_audio_consent') is True,
                  'computer_output_consent': payload.get('computer_output_consent') is True}
        if schedule is not None:
            record.update(schedule_id=schedule['schedule_id'], authorization_id=schedule['authorization_id'],
                          understanding_consent=schedule['understanding_consent'])
        db.execute('BEGIN IMMEDIATE')
        try:
            if not session_allowed(db, record, {'capture', 'retain'}):
                raise KbError(403, 'PERMISSION_REQUIRED', 'Разрешение занятия изменилось. Запись не начата.')
            db.execute('INSERT INTO contexts(id,title,source_refs,version,created_utc) VALUES (?,?,?,1,?)',
                       (session_id, lesson['title'], json.dumps(['session:' + session_id]), now()))
            append_event(db, 'lesson.session:' + session_id, 'lesson.bound', record, commit=False)
            db.commit()
        except Exception:
            db.rollback()
            raise
        _ACTIVE_SESSION = MappingProxyType(record)
        from uchenik.store import connect
        loopback.bind_lesson(_ACTIVE_SESSION)
        if schedule is not None and schedule.get('browser_target'):
            from uchenik.webinar_plan import capture_scheduled_page
            video = capture.start_recording(connect, grab=lambda: capture_scheduled_page(schedule), binding=_ACTIVE_SESSION)
        else:
            video = capture.start_recording(connect, binding=_ACTIVE_SESSION)
        # Кадры и звук — независимые каналы. start_listen повторно проверяет
        # capability, выбранный процесс и отдельное согласие на звук.
        if video.get('status') == 'blocked' and video.get('running') is False:
            append_event(db, 'capture.session:' + session_id, 'capture.gap',
                         {'session_id': session_id, 'state': 'blocked',
                          'reason': 'frame_start_unavailable', 'resumed': False})
        audio = loopback.start_listen(binding=_ACTIVE_SESSION) if record['system_audio_consent'] else {'status': 'idle', 'hear': False}
        return ok_body('Занятие связано с выбранным окном. Запуск потоков проверяется отдельно.',
                       {**record, 'capture': video, 'audio': audio}, entity_id=session_id, version=1)


def grant_rights(db, payload: dict, key: str, actor: str) -> dict:
    human_only(actor)
    only(payload, {"source_scope", "effects", "purpose", "evidence_refs", "expires_at"})
    scope = payload.get("source_scope")
    if not isinstance(scope, dict):
        raise KbError(400, "VALIDATION_REQUIRED", "Нужно указать, к какой школе относится разрешение.")
    only(scope, {"origin", "source_ids", "lesson_ids"})
    origin = _origin(str(scope.get("origin") or ""))
    effects = payload.get("effects")
    if not isinstance(effects, list) or not effects or any(not isinstance(item, str) or item not in EFFECTS for item in effects):
        raise KbError(400, "VALIDATION_REQUIRED", "Разрешение записано непонятно.", "Отметь, что именно можно делать с материалом.")
    purpose = str(payload.get("purpose") or "").strip()
    if not purpose:
        raise KbError(400, "VALIDATION_REQUIRED", "Напиши, зачем нужно это разрешение.")

    clean_scope = {"origin": origin}
    for name in ("source_ids", "lesson_ids"):
        values = scope.get(name, [])
        if not isinstance(values, list) or len(values) > _SAFETY or any(not isinstance(v, str) or not v.strip() or len(v) > 200 for v in values):
            raise KbError(400, "VALIDATION_REQUIRED", "Область разрешения записана непонятно.")
        clean_scope[name] = list(dict.fromkeys(values))
    evidence = payload.get("evidence_refs", [])
    if not isinstance(evidence, list) or len(evidence) > 100 or any(not isinstance(v, str) or not v.strip() or len(v) > 300 for v in evidence):
        raise KbError(400, "VALIDATION_REQUIRED", "Нужны ссылки на основание разрешения.")
    expiry = payload.get("expires_at")
    if expiry is not None:
        expiry = _expiry(expiry)
        if datetime.fromisoformat(expiry) <= datetime.now(timezone.utc):
            raise KbError(400, "VALIDATION_REQUIRED", "Срок разрешения уже истёк.")

    def work():
        for source_id in clean_scope["source_ids"]:
            source = db.execute("SELECT origin FROM learning_sources WHERE id=?", (source_id,)).fetchone()
            if source is None or source["origin"] != origin:
                raise KbError(403, "SOURCE_FORBIDDEN", "Источник не относится к области разрешения.")
        public_id = str(uuid.uuid4())
        db.execute(
            "INSERT INTO learning_rights(id,origin,effects_json,purpose,revoked,version,created_utc,scope_json,evidence_json,expires_utc) VALUES (?,?,?,?,0,1,?,?,?,?)",
            (public_id, origin, json.dumps(effects, ensure_ascii=False), purpose[:1000], now(),
             json.dumps(clean_scope, ensure_ascii=False), json.dumps(evidence, ensure_ascii=False), expiry),
        )
        data = {"id": public_id, "origin": origin, "effects": effects, "revoked": False, "version": 1,
                "source_scope": clean_scope, "evidence_refs": evidence, "expires_at": expiry,
                "usable": bool(evidence)}
        summary = "Разрешение записано. Уроки ещё не читались." if evidence else "Основание разрешения не приложено. Запись сохранена, чтение пока не разрешено."
        return ok_body(summary, data, entity_id=public_id, version=1)

    return mutate(db, "rights.grant:" + origin, key, payload, work)


def create_source(db, payload: dict, key: str, actor: str) -> dict:
    human_only(actor)
    only(payload, {"type", "origin", "title", "lesson_url"})
    origin = _origin(str(payload.get("origin") or ""))
    kind = str(payload.get("type") or "")
    if kind not in {"browser", "file", "meeting"}:
        raise KbError(400, "VALIDATION_REQUIRED", "Такой тип источника не понимаю.")
    title = str(payload.get("title") or "Школа").strip()[:300] or "Школа"
    lesson_url = payload.get('lesson_url')
    if lesson_url is not None:
        if not isinstance(lesson_url, str) or not lesson_url.strip() or kind not in {'browser', 'meeting'}:
            raise KbError(400, 'VALIDATION_REQUIRED', 'Укажи HTTPS-ссылку на отдельное занятие в браузере.')
        lesson_url = lesson_url.strip()
        _origin(lesson_url)  # Та же проверка HTTPS, пароля, длины и управляющих символов.
        parts = urlsplit(lesson_url)
        if (not _within_origin(lesson_url, origin) or parts.fragment or
                any(re.search(r'token|password|secret|cookie|authorization|signature|api.?key|^code$', name, re.I)
                    for name, _value in parse_qsl(parts.query))):
            raise KbError(400, 'VALIDATION_REQUIRED', 'Нужна ссылка на занятие внутри этого источника, без параметров входа и секретов.')

    def work():
        public_id = str(uuid.uuid4())
        db.execute(
            """
            INSERT INTO learning_sources(id, origin, title, type, state, version, created_utc)
            VALUES (?,?,?,?, 'draft', 1, ?)
            """,
            (public_id, origin, title, kind, now()),
        )
        data = {"id": public_id, "origin": origin, "title": title, "state": "draft", "version": 1}
        if lesson_url is not None:
            # Только явная опись ссылки. Ни страница, ни звук, ни модель не запускаются.
            # Доступность плеера и полнота восприятия проверяются при самом занятии.
            lesson = {'id': str(uuid.uuid4()), 'url': lesson_url, 'title': title,
                      'state': 'available', 'metadata_only': True, 'downloaded': False,
                      'parts': [], 'reason': 'Ссылка добавлена человеком; содержимое и доступность не проверены.'}
            save_lessons(db, origin, [lesson])
            data['lesson'] = lesson
        return ok_body(
            "Занятие добавлено. Запись, чтение и модель ещё не разрешены." if lesson_url is not None else "Источник записан. Содержимое не читалось.",
            data,
            entity_id=public_id,
            version=1,
        )

    return mutate(db, "source.create:" + origin, key, payload, work)


def create_plan(db, payload: dict, key: str, actor: str) -> dict:
    human_only(actor)
    only(payload, {"source_id", "lesson_ids", "scope_id", "context_id"})
    lesson_ids = payload.get("lesson_ids")
    if not isinstance(lesson_ids, list) or not lesson_ids or len(lesson_ids) > _SAFETY:
        raise KbError(400, "VALIDATION_REQUIRED", "Выбери уроки списком.")
    if any(not isinstance(item, str) or len(item) > 200 for item in lesson_ids):
        raise KbError(400, "VALIDATION_REQUIRED", "Номер урока записан непонятно.")

    def work():
        source = db.execute("SELECT * FROM learning_sources WHERE id=?", (str(payload.get("source_id") or ""),)).fetchone()
        if source is None:
            raise KbError(404, "NOT_FOUND", "Такой школы нет.")
        public_id = str(uuid.uuid4())
        db.execute(
            """
            INSERT INTO learning_plans(id, source_id, lesson_ids_json, version, created_utc)
            VALUES (?,?,?,1,?)
            """,
            (public_id, source["id"], json.dumps(lesson_ids, ensure_ascii=False), now()),
        )
        return ok_body(
            "Уроки выбраны. Остальные не открываю.",
            {"id": public_id, "source_id": source["id"], "lesson_ids": lesson_ids, "version": 1},
            entity_id=public_id,
            version=1,
        )

    return mutate(db, "plan.create:" + str(payload.get("source_id") or ""), key, payload, work)


def judge_streams(session_id: str, *, allowed: bool, hearing: bool, seeing: bool) -> dict:
    if not allowed:
        raise KbError(403, "PERMISSION_REQUIRED", "Нет разрешения снимать занятие.")
    if not hearing and not seeing:
        raise KbError(409, "CAPTURE_GAP", "Потоки ещё не идут. Занятие не считаю начатым.")
    return {'session_id': session_id, 'hear': hearing, 'see': seeing, 'model_called': False,
            'complete_streams': hearing and seeing,
            'coverage_mode': 'audio_and_frames' if hearing and seeing else 'audio_only' if hearing else 'frames_only'}


def preflight_session(db, session_id: str) -> dict:
    binding = session_record(db, session_id)
    source = db.execute("SELECT * FROM learning_sources WHERE id=?", (binding['source_id'] if binding else session_id,)).fetchone()
    if source is None:
        raise KbError(404, "NOT_FOUND", "Такого занятия нет.")
    rights = rights_for(db, source["origin"], source_id=source["id"], lesson_id=binding['lesson_id'] if binding else None)
    allowed = bool(rights and {'capture', 'retain'} <= set(rights.get('effects') or []) and (not binding or rights['id'] == binding['rights_id']))
    from uchenik.capture import status as capture_status
    from uchenik.loopback import sound_status

    # Глобально работающий поток не доказывает восприятие именно этого занятия.
    # ID из старого API не подменяет принадлежность конкретного worker.
    audio = sound_status()
    hearing = bool(audio.get("hear") and audio.get("source_id") == source["id"] and (not binding or audio.get("session_id") == session_id))
    try:
        video = capture_status()
        seeing = bool(video.get("running") and video.get("source_id") == source["id"]
                      and (not binding or video.get("session_id") == session_id)
                      and not video.get("paused") and not video.get("pausing")
                      and not video.get("stopping") and not video.get("blocked")
                      and video.get("cursor", 0) > 0)
    except Exception:
        seeing = False
    data = judge_streams(session_id, allowed=allowed, hearing=hearing, seeing=seeing)
    return ok_body('Кадры и звук идут.' if data['complete_streams'] else 'Идёт только один поток: полное восприятие занятия не подтверждено.', data, entity_id=session_id, version=1)


def _expiry(value) -> str:
    if not isinstance(value, str):
        raise KbError(400, "VALIDATION_REQUIRED", "Срок разрешения должен быть датой со временем и часовым поясом.")
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError()
        return stamp.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError):
        raise KbError(400, "VALIDATION_REQUIRED", "Срок разрешения записан непонятно.") from None


def rights_for(db, origin: str, *, source_id: str | None = None, lesson_id: str | None = None) -> dict | None:
    try:
        key = _origin(origin)
    except KbError:
        return None
    rows = db.execute("SELECT * FROM learning_rights WHERE origin=? ORDER BY created_utc DESC, rowid DESC", (key,)).fetchall()
    # Последняя запись задаёт текущую область; не возрождать старое широкое право.
    if not rows:
        return None
    row = rows[0]
    if row["revoked"]:
        return None
    try:
        evidence = json.loads(row["evidence_json"])
        scope = json.loads(row["scope_json"])
        effects = json.loads(row["effects_json"])
        if not isinstance(evidence, list) or not evidence or not all(isinstance(v, str) and v.strip() for v in evidence):
            return None
        if not isinstance(scope, dict) or scope.get("origin") != key:
            return None
        if not isinstance(effects, list) or any(not isinstance(v, str) or v not in EFFECTS for v in effects):
            return None
        if row["expires_utc"] and datetime.fromisoformat(_expiry(row["expires_utc"])) <= datetime.now(timezone.utc):
            return None
        for field, selected in (("source_ids", source_id), ("lesson_ids", lesson_id)):
            allowed = scope.get(field, [])
            if not isinstance(allowed, list) or (allowed and selected not in allowed):
                return None
    except (ValueError, TypeError, KbError):
        return None
    return {"id": row["id"], "origin": row["origin"], "effects": effects, "revoked": False,
            "source_scope": scope, "evidence_refs": evidence, "expires_at": row["expires_utc"], "version": row["version"]}


def revoke_rights(db, rights_id: str, payload: dict, key: str, actor: str) -> dict:
    human_only(actor)
    only(payload, {"expected_version"})
    def work():
        row = db.execute("SELECT * FROM learning_rights WHERE id=?", (rights_id,)).fetchone()
        if row is None:
            raise KbError(404, "NOT_FOUND", "Такого разрешения нет.")
        need_version(row["version"], payload.get("expected_version"))
        version = row["version"] + (0 if row["revoked"] else 1)
        db.execute("UPDATE learning_rights SET revoked=1, version=? WHERE id=?", (version, rights_id))
        from uchenik.lifecycle import append_event
        append_event(db, "rights", "rights.revoked", {"rights_id": rights_id, "version": version}, commit=False)
        return ok_body("Разрешение отозвано. Новое чтение по нему запрещено.", {"id": rights_id, "revoked": True}, entity_id=rights_id, version=version)
    return mutate(db, "rights.revoke:" + rights_id, key, payload, work)


def retained_source(db, origin: str, url: str) -> str | None:
    """Происхождение привязано к конкретному праву, а не к названию файла."""
    rights = rights_for(db, origin)
    if not rights or not {"read", "retain"} <= set(rights["effects"]) or not _within_origin(url, origin):
        return None
    return "course:" + rights["id"] + ":" + _origin(url)


def source_allowed(db, source: str, effects=None) -> bool:
    if source.startswith('session:'):
        record = session_record(db, source.removeprefix('session:'))
        return session_allowed(db, record, {'read', 'retain'} | set(effects or []))
    if not source.startswith("course:"):
        return True  # Материал, непосредственно переданный владельцем, не чужой курс.
    parts = source.split(":", 2)
    if len(parts) != 3:
        return False
    row = db.execute("SELECT origin FROM learning_rights WHERE id=?", (parts[1],)).fetchone()
    if row is None:
        return False
    rights = rights_for(db, row["origin"])
    needed = {"read", "retain"} | set(effects or [])
    return bool(rights and rights["id"] == parts[1] and needed <= set(rights["effects"]) and _within_origin(parts[2], row["origin"]))


def references_allowed(db, refs, effects=None) -> bool:
    if not isinstance(refs, list):
        return False
    for ref in refs:
        if not isinstance(ref, dict) or not source_allowed(db, str(ref.get('source') or ''), effects):
            return False
        if ref.get('document_id') is not None:
            if type(ref['document_id']) is not int or not document_allowed(db, ref['document_id'], effects):
                return False
            row = db.execute('SELECT source,sha256 FROM documents WHERE id=?', (ref['document_id'],)).fetchone()
            if row['source'] != ref.get('source'):
                return False
    return True


def document_origins(db, document_id: int) -> list[dict]:
    """Все источники производного документа в прежнем журнале, без новой БД.

    Цикл, подмена хэша и разорванная ссылка дают отказ. Старые документы без
    квитанции остаются со своим прежним источником, не получают выдуманную историю.
    """
    output, seen = [], set()
    def visit(identity, stack):
        if type(identity) is not int or identity < 1 or identity in stack or len(stack) >= 32:
            raise ValueError('Повреждена цепочка происхождения материала.')
        row = db.execute('SELECT id,source,title,body,sha256 FROM documents WHERE id=?', (identity,)).fetchone()
        if not row:
            raise ValueError('Исходник производного материала недоступен.')
        ref = {'document_id': row['id'], 'source': row['source'], 'title': row['title'], 'sha256': row['sha256']}
        if identity in seen:
            return
        seen.add(identity)
        output.append(ref)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_events'").fetchone():
            return  # Старые материалы до появления журнала не получают новой истории.
        event = db.execute("SELECT body FROM schema_events WHERE stream=? AND kind='agent.derived.saved' ORDER BY seq LIMIT 1",
                           ('agent.derived:' + str(identity),)).fetchone()
        if not event:
            return
        record = json.loads(event['body'])
        if (record.get('document_sha256') != row['sha256']
                or hashlib.sha256(row['body'].encode()).hexdigest() != row['sha256']
                or not isinstance(record.get('source_refs'), list) or not record['source_refs']):
            raise ValueError('Квитанция производного материала не совпадает с содержимым.')
        for original in record['source_refs']:
            if not isinstance(original, dict) or not isinstance(original.get('source'), str):
                raise ValueError('Некорректный источник производного материала.')
            parent_id = original.get('document_id')
            if parent_id is not None:
                parent = db.execute('SELECT source,body,sha256 FROM documents WHERE id=?', (parent_id,)).fetchone()
                if (not parent or parent['source'] != original['source'] or parent['sha256'] != original.get('sha256')
                        or hashlib.sha256(parent['body'].encode()).hexdigest() != parent['sha256']):
                    raise ValueError('Исходник изменился после синтеза.')
                visit(parent_id, stack | {identity})
            elif original.get('event_id') is not None:
                event_id = original['event_id']
                if type(event_id) is not int or not original['source'].startswith('session:'):
                    raise ValueError('Некорректная ссылка на событие занятия.')
                event_row = db.execute('SELECT stream,body FROM schema_events WHERE id=?',(event_id,)).fetchone()
                session_id = original['source'].removeprefix('session:')
                if (not event_row or event_row['stream'] not in {'lesson.session:'+session_id,'capture.session:'+session_id}
                        or hashlib.sha256(event_row['body'].encode()).hexdigest() != original.get('event_sha256')):
                    raise ValueError('Событие занятия изменилось после синтеза.')
                if original not in output:
                    output.append(original)
            elif original not in output:
                output.append(original)
    visit(document_id, set())
    return output


def document_allowed(db, document_id: int, effects=None) -> bool:
    try:
        origins = document_origins(db, document_id)
        return all(source_allowed(db, ref['source'], effects) for ref in origins)
    except (ValueError, TypeError, KeyError, RecursionError):
        return False


def lesson_coverage(db, lesson_id: str) -> dict:
    row = db.execute("SELECT * FROM learning_lessons WHERE id=?", (lesson_id,)).fetchone()
    if row is None:
        raise KbError(404, "NOT_FOUND", "Такого урока в описи нет.")
    coverage = json.loads(row["coverage_json"])
    coverage["id"] = row["id"]
    coverage["title"] = row["title"]
    coverage["state"] = row["state"]
    return coverage


def discover(origin: str, anchors: list) -> dict:
    """Все уроки со страницы. Предел 12 снят. Сверх безопасного предела остаются неизвестными."""
    found = []
    seen = set()
    locked = []
    for anchor in anchors or []:
        if not isinstance(anchor, dict):
            continue
        href = str(anchor.get("href") or "").split("#", 1)[0]
        text = " ".join(str(anchor.get("text") or "").split())
        if not href or href in seen:
            continue
        if not (_LESSON.search(href) or _LESSON.search(text)):
            continue
        seen.add(href)
        # URL, а не место в списке: ID не меняется при перестановке уроков
        # и не сталкивается с «1» другой школы. Без origin оставлен legacy API.
        lesson_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'uchenik:lesson:' + origin + ':' + href)) if origin else str(len(found) + 1)
        item = {"id": lesson_id, "url": href, "title": text[:180] or f"Урок {len(found) + 1}", "locked": bool(_LOCKED.search(text))}
        if len(found) >= _SAFETY:
            locked.append({**item, "state": "unknown", "reason": "Список длиннее безопасного предела. Это не конец курса."})
            continue
        found.append(item)
    return {"origin": origin, "lessons": found, "unknown": locked}


def walk(session, rights: dict | None, anchors: list, *, selected: list[str] | None = None, previous: list[dict] | None = None, rights_reader=None) -> dict:
    """Собрать урок. Без права read страницы уроков не открываются и видео не скачивается."""
    if not _can_read(rights):
        inventory = discover("", anchors)
        lessons = [_shell(item, "not_collected", "Нет разрешения читать уроки.") for item in inventory["lessons"]]
        lessons.extend(inventory["unknown"])
        return _result("blocked", "Сначала нужно разрешение на чтение. Уроки не открываю и видео не скачиваю.", lessons, session)
    done = {item.get("url"): item for item in (previous or []) if item.get("state") == "covered"}
    inventory = discover(str(rights.get('origin') or ''), anchors)
    lessons = []
    try:
        for item in inventory["lessons"]:
            if selected is not None and item["id"] not in selected and item["url"] not in selected:
                lessons.append(_shell(item, "not_collected", "Урок не выбран."))
                continue
            current_rights = rights_reader(item["id"]) if rights_reader is not None else rights
            if not _can_read(current_rights):
                lessons.append(_shell(item, "not_collected", "Разрешение отсутствует, истекло или отозвано."))
                continue
            scope_origin = str(current_rights.get("origin") or "")
            if scope_origin and not _within_origin(item["url"], scope_origin):
                lessons.append(_shell(item, "not_collected", "Адрес урока вне разрешённой школы."))
                continue
            if item["url"] in done:
                # Покрытие берём прежнее, но ID — текущей scoped-описи.
                # Иначе resume старого JSON снова заносил бы числовую коллизию.
                lessons.append({**done[item["url"]], 'id': item['id']})
                continue
            if item["locked"]:
                lessons.append(_shell(item, "locked", "Урок закрыт. Не обхожу ограничение школы."))
                continue
            session.goto(item["url"])
            current_rights = rights_reader(item["id"]) if rights_reader is not None else rights
            if not _can_read(current_rights):
                lessons.append(_shell(item, "not_collected", "Разрешение изменилось. Содержимое урока не читается."))
                continue
            if scope_origin:
                # Проверяем реальную страницу после redirect, до извлечения содержимого.
                metadata_reader = getattr(session, "metadata", None)
                metadata = metadata_reader() if callable(metadata_reader) else None
                if not isinstance(metadata, dict) or not _within_origin(str(metadata.get("url") or ""), scope_origin):
                    lessons.append(_shell(item, "not_collected", "После перехода открылась страница вне разрешённого источника. Содержимое не читалось."))
                    continue
                if metadata.get("locked"):
                    lessons.append(_shell(item, "locked", "На странице вход. Пароль и содержимое не читаются."))
                    continue
            snap = session.snap() or {}
            current_rights = rights_reader(item["id"]) if rights_reader is not None else rights
            if not _can_read(current_rights) or (scope_origin and not _within_origin(str(snap.get("url") or ""), scope_origin)):
                lessons.append(_shell(item, "not_collected", "Источник или разрешение изменились. Прочитанное не сохраняется."))
                continue
            if snap.get("locked") or _LOCKED.search(str(snap.get("text") or "")):
                lessons.append(_shell(item, "locked", "На странице урок закрыт или просит вход. Дальше не иду."))
                continue
            player = _player(session.player())
            current_rights = rights_reader(item["id"]) if rights_reader is not None else rights
            if not _can_read(current_rights):
                lessons.append(_shell(item, "not_collected", "Разрешение изменилось. Результат последнего чтения не сохраняется."))
                continue
            title = str(snap.get("title") or item["title"])[:180]
            lesson = {
                "id": item["id"],
                "url": item["url"],
                "title": title,
                "state": "covered" if player["state"] == "covered" or player["state"] == "absent" else "partial",
                "minute": player["minute"],
                "downloaded": False,
                "parts": [
                    {"type": "page", "state": "covered"},
                    player,
                ],
                "reason": "",
            }
            if player["state"] not in {"covered", "absent"}:
                lesson["state"] = "partial"
                lesson["reason"] = "Плеер открыт, но запись целиком не покрыта. Видео не скачиваю."
            lessons.append(lesson)
        lessons.extend(inventory["unknown"])
    except Exception as exc:
        return _result("failed", stop_reason(exc), lessons, session)
    status, summary = _status(lessons)
    return _result(status, summary, lessons, session)


def _can_read(rights) -> bool:
    if not isinstance(rights, dict) or rights.get("revoked") or "read" not in rights.get("effects", []):
        return False
    if rights.get("expires_at"):
        try:
            if datetime.fromisoformat(_expiry(rights["expires_at"])) <= datetime.now(timezone.utc):
                return False
        except KbError:
            return False
    return True


def _within_origin(target: str, origin: str) -> bool:
    try:
        base, found = urlsplit(_origin(origin)), urlsplit(_origin(target))
    except KbError:
        return False
    decoded = unquote(found.path)
    if any(segment in {".", ".."} for segment in decoded.split("/")) or chr(92) in decoded:
        return False
    prefix = base.path.rstrip("/")
    return base.netloc == found.netloc and (not prefix or found.path == prefix or found.path.startswith(prefix + "/"))


def stop_reason(exc: BaseException) -> str:
    text = " ".join(str(exc).split()) or type(exc).__name__
    text = re.sub(r"(?i)\b(token|password|secret|cookie|authorization)\b\s*[:=]\s*\S+", r"\1: ***", text)
    return "Остановился: " + text[:300]


def save_lessons(db, origin: str, lessons: list[dict]) -> None:
    # Вся партия проверяется до первой записи: старый числовой ID или ошибочный
    # вызов не должен удалить урок другого источника/URL даже частично.
    pending = {}
    for lesson in lessons:
        lesson_id = str(lesson.get('id') or '')
        identity = (origin, str(lesson.get('url') or ''))
        existing = db.execute('SELECT origin, url FROM learning_lessons WHERE id=?', (lesson_id,)).fetchone()
        if ((existing and (existing['origin'], existing['url']) != identity)
                or (lesson_id and lesson_id in pending and pending[lesson_id] != identity)):
            raise KbError(409, 'CONFLICT', 'Номер урока уже относится к другому источнику или адресу. Опись не сохранена.')
        pending[lesson_id] = identity
    for position, lesson in enumerate(lessons):
        db.execute("DELETE FROM learning_lessons WHERE id=?", (str(lesson.get("id") or ""),))
        db.execute(
            """
            INSERT INTO learning_lessons(id, origin, title, url, state, coverage_json, position)
            VALUES (?,?,?,?,?,?,?)
            """,
            (
                str(lesson.get("id") or uuid.uuid4()),
                origin,
                str(lesson.get("title") or "")[:180],
                str(lesson.get("url") or ""),
                str(lesson.get("state") or "unknown"),
                json.dumps(lesson, ensure_ascii=False),
                int(lesson.get("id") or 0) if str(lesson.get("id") or "").isdigit() else position,
            ),
        )


def _player(raw: dict | None) -> dict:
    data = raw if isinstance(raw, dict) else {}
    if not data.get("present"):
        return {"type": "player", "state": "absent", "minute": "", "downloaded": False, "ranges": []}
    duration = data.get("duration")
    valid_duration = type(duration) in {int, float} and math.isfinite(duration) and duration > 0
    current = data.get("current", 0)
    current = float(current) if type(current) in {int, float} and math.isfinite(current) and current >= 0 else 0
    ranges = data.get("ranges") if isinstance(data.get("ranges"), list) else []
    normalized = []
    invalid = False
    for pair in ranges:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            invalid = True
            continue
        begin, end = pair
        if any(type(value) not in {int, float} or not math.isfinite(value) for value in pair) or begin < 0 or begin >= end:
            invalid = True
            continue
        if valid_duration and end > duration:
            invalid = True
            continue
        normalized.append([float(begin), float(end)])
    merged = []
    for begin, end in sorted(normalized):
        if merged and begin <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([begin, end])
    played_complete = bool(valid_duration and not invalid and len(merged) == 1 and merged[0][0] == 0 and merged[0][1] >= duration)
    # HTMLMediaElement.played — наблюдение плеера, не receipt обработки аудио/видео.
    return {"type": "player", "state": "partial", "minute": _minute(current),
            "downloaded": False, "ranges": merged, "played_complete": played_complete,
            "processed": False, "coverage_evidence": [], "invalid_ranges": invalid,
            "reason": "Воспроизведение не доказывает получение и обработку материала."}


def _minute(seconds: float) -> str:
    whole = max(0, int(seconds))
    return f"{whole // 60}:{whole % 60:02d}"


def _shell(item: dict, state: str, reason: str) -> dict:
    return {
        "id": item["id"],
        "url": item.get("url") or "",
        "title": item.get("title") or "",
        "state": state,
        "minute": "",
        "downloaded": False,
        "parts": [],
        "reason": item.get("reason") or reason,
    }


def _status(lessons: list[dict]) -> tuple[str, str]:
    if not lessons:
        return "blocked", "Уроки на странице не нашлись."
    states = [item.get("state") for item in lessons]
    if any(item in {"unknown", "locked", "not_collected", "partial"} for item in states):
        names = [item.get("title") or item.get("id") for item in lessons if item.get("state") != "covered"]
        return "partial", "Курс не завершён: " + "; ".join(str(name) for name in names[:8])
    return "completed", f"Покрыты все найденные уроки: {len(lessons)}. Видео не скачивалось."


def _result(status: str, summary: str, lessons: list[dict], session) -> dict:
    return {
        "status": status,
        "summary": summary,
        "lessons": lessons,
        "coverage": {"status": status, "known": len(lessons), "unknown": sum(1 for item in lessons if item.get("state") == "unknown")},
        "goto_count": len(getattr(session, "gotos", []) or []),
        "downloaded": False,
    }


def _origin(value: str) -> str:
    text = value.strip()
    try:
        parts = urlsplit(text)
        valid = parts.scheme == "https" and bool(parts.hostname) and parts.username is None and parts.password is None
        port = parts.port
    except ValueError:
        valid = False
    if not valid or len(text) > 300 or any(c.isspace() or ord(c) < 32 for c in text) or "\\" in text:
        raise KbError(400, "VALIDATION_REQUIRED", "Нужна обычная HTTPS-ссылка на школу без пароля и параметров входа.")
    host = parts.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    authority = host + (":" + str(port) if port and port != 443 else "")
    return urlunsplit(("https", authority, parts.path or "", "", ""))
