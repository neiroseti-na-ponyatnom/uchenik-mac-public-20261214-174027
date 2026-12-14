"""Расписание вебинара: пояс IANA, правило и независимые вхождения.

Готовое — zoneinfo из стандартной библиотеки. Второе занятие в то же время не ставится.
"""

from __future__ import annotations

import json
import os
import threading
from functools import wraps
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from uchenik.paths import data_dir

_FILE = "webinar-plan.json"
_LOCK = threading.RLock()


def _serialized(function):
    # Один writer ядра; вложенный claim -> tick использует тот же RLock.
    @wraps(function)
    def run(*args, **kwargs):
        with _LOCK:
            return function(*args, **kwargs)
    return run


def _path():
    return data_dir() / _FILE


def _aware(local: str, tz_name: str, fold: int | None) -> datetime:
    try:
        zone = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("Такого часового пояса нет.") from exc
    try:
        naive = datetime.fromisoformat(local)
    except ValueError as exc:
        raise ValueError("Время занятия указано не полностью.") from exc
    if naive.tzinfo is not None:
        raise ValueError("Время занятия укажи местным, без сдвига. Пояс передаётся отдельно.")
    first = naive.replace(tzinfo=zone, fold=0)
    second = naive.replace(tzinfo=zone, fold=1)
    back = first.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
    if back != naive:
        raise ValueError("Этого местного времени нет: часы переведены.")
    if first.astimezone(timezone.utc) != second.astimezone(timezone.utc):
        if fold not in (0, 1):
            raise ValueError("Это время бывает дважды. Укажи, какое из двух.")
        return second if fold == 1 else first
    return first


def _load() -> list[dict]:
    path = _path()
    if not path.is_file():
        return []
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("Расписание не читается. Новые входы заблокированы; исходный файл сохранён.") from exc
    if not isinstance(found, list) or any(not isinstance(item, dict) for item in found):
        raise ValueError("Расписание повреждено. Новые входы заблокированы.")
    # Старые одноразовые записи представляем теми же occurrences, не меняя
    # joined/version/id. Нормализация только в памяти; GET не пишет файл.
    # Первое явное изменение сохранит пару rule + occurrence атомарно.
    records = []
    for item in found:
        if 'kind' in item:
            records.append(item)
            continue
        rule_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'uchenik:legacy-schedule:' + item['id']))
        minutes = int((_parse(item['end_utc']) - _parse(item['start_utc'])).total_seconds() // 60)
        rule = {**item, 'id': rule_id, 'kind': 'rule', 'minutes': minutes,
                'recurrence': {'frequency': 'once', 'interval': 1, 'count': 1},
                'joined': False, 'admission': 'waiting', 'version': 1}
        occurrence = {**item, 'kind': 'occurrence', 'rule_id': rule_id,
                      'occurrence_id': item['id'], 'occurrence_index': 0}
        records.extend([rule, occurrence])
    return records


def _save(items: list[dict]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(items, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _when(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("Момент проверки нужен со сдвигом UTC.")
    return moment.astimezone(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _parse(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp)


def _recurrence(spec: dict) -> dict:
    value = spec.get('recurrence')
    if value is None:
        return {'frequency': 'once', 'interval': 1, 'count': 1}
    if not isinstance(value, dict) or set(value) - {'frequency', 'interval', 'count'}:
        raise ValueError('Повторение: frequency, interval и конечное count.')
    frequency = value.get('frequency')
    interval, count = value.get('interval', 1), value.get('count')
    if frequency == 'once' and type(interval) is int and interval == 1 and type(count) is int and count == 1:
        return {'frequency': 'once', 'interval': 1, 'count': 1}
    if (frequency not in {'daily', 'weekly'} or type(interval) is not int or not 1 <= interval <= 52
            or type(count) is not int or not 1 <= count <= 366):
        raise ValueError('Нужны daily/weekly, интервал 1–52 и число занятий 1–366.')
    return {'frequency': frequency, 'interval': interval, 'count': count}


def _offset(recurrence: dict, index: int) -> timedelta:
    days = 7 if recurrence['frequency'] == 'weekly' else 1
    return timedelta(days=days * recurrence['interval'] * index)


def _is_rule(item: dict) -> bool:
    return item.get('kind') == 'rule'


@_serialized
def add_lesson(spec: dict) -> dict:
    if not isinstance(spec, dict):
        raise ValueError("Занятие не указано.")
    recurrence = _recurrence(spec)
    start = _aware(str(spec.get("local") or ""), str(spec.get("tz") or ""), spec.get("fold"))
    minutes = int(spec.get("minutes") or 0)
    before = int(spec.get("join_before") or 0)
    after = int(spec.get("join_after") or 0)
    if minutes < 1 or minutes > 24 * 60:
        raise ValueError("Длительность занятия не указана.")
    if before < 0 or after < 0:
        raise ValueError("Окно входа не может быть отрицательным.")
    start_utc = start.astimezone(timezone.utc)
    end = start_utc + timedelta(minutes=minutes)
    join_open = start_utc - timedelta(minutes=before)
    join_close = min(start_utc + timedelta(minutes=after), end)
    items = _load()
    for other in items:
        if _is_rule(other) or other.get("state") == "cancelled":
            continue
        if _parse(other["start_utc"]) < end and start < _parse(other["end_utc"]):
            raise ValueError("Занятия пересекаются. Второе не ставлю.")
    item = {
        "id": str(uuid.uuid4()),
        "tz": str(spec.get("tz")),
        "local": str(spec.get("local")),
        "start_utc": _stamp(start),
        "end_utc": _stamp(end),
        "join_open_utc": _stamp(join_open),
        "join_close_utc": _stamp(join_close),
        "join_before": before,
        "join_after": after,
        "cancel_requested": False,
        "state": "planned",
        "joined": False,
        "admission": "waiting",
        "version": 1,
        "source_id": str(spec.get("source_id") or ""),
        "end_condition": str(spec.get("end_condition") or "once"),
        "scope_id": str(spec.get("scope_id") or ""),
        "budget_id": str(spec.get("budget_id") or "0"),
    }
    rule_id = str(uuid.uuid4())
    rule = {**item, 'id': rule_id, 'kind': 'rule', 'recurrence': recurrence,
            'state': 'planned', 'minutes': minutes}
    occurrences = []
    naive = datetime.fromisoformat(str(spec['local']))
    for index in range(recurrence['count']):
        local = (naive + _offset(recurrence, index)).isoformat()
        at = _aware(local, item['tz'], spec.get('fold')).astimezone(timezone.utc)
        finish = at + timedelta(minutes=minutes)
        occurrence = {**item, 'id': item['id'] if index == 0 else str(uuid.uuid4()),
                      'kind': 'occurrence', 'rule_id': rule_id, 'occurrence_index': index,
                      'local': local, 'start_utc': _stamp(at), 'end_utc': _stamp(finish),
                      'join_open_utc': _stamp(at - timedelta(minutes=before)),
                      'join_close_utc': _stamp(min(at + timedelta(minutes=after), finish))}
        occurrence['occurrence_id'] = occurrence['id']
        for other in items + occurrences:
            if _is_rule(other) or other.get('state') == 'cancelled':
                continue
            if _parse(other['start_utc']) < finish and at < _parse(other['end_utc']):
                raise ValueError('Занятия пересекаются. Правило не сохранено.')
        occurrences.append(occurrence)
    _save(items + [rule] + occurrences)
    return occurrences[0]


@_serialized
def tick(now: str | None = None) -> list[dict]:
    moment = _when(now)
    items = _load()
    for item in items:
        if _is_rule(item) or item.get("cancel_requested") or item.get("state") == "cancelled" or item["joined"] or item["admission"] == "denied":
            continue
        previous_state = item["state"]
        if moment > _parse(item["end_utc"]):
            item["state"] = "missed"
        elif moment < _parse(item["join_open_utc"]):
            item["state"] = "waiting"
        elif moment <= _parse(item["join_close_utc"]):
            item["state"] = "waiting_room" if previous_state == "waiting_room" else "open"
        else:
            item["state"] = "missed"
        if item["state"] != previous_state:
            item["version"] = int(item.get("version") or 1) + 1
    _save(items)
    return [item for item in items if not _is_rule(item)]


@_serialized
def claim(plan_id: str, decision: str, now: str | None = None) -> dict:
    if decision not in {"admit", "wait", "deny"}:
        raise ValueError("Допуск бывает: пустить, подождать или отказать.")
    moment = _when(now)
    tick(moment.isoformat())
    items = _load()
    found = next((item for item in items if item["id"] == plan_id and not _is_rule(item)), None)
    if found is None:
        raise ValueError("Такого занятия нет.")
    if found.get("cancel_requested") or found.get("state") == "cancelled":
        raise ValueError("Занятие отменено. Новые входы запрещены.")
    if found.get("admission") == "denied":
        raise ValueError("Организатор отказал во входе. Новый допуск не подтверждён.")
    if found["joined"]:
        raise ValueError("Уже зашли на это занятие. Второй вход не открываю.")
    if found["state"] == "missed" or moment > _parse(found["end_utc"]):
        found["state"] = "missed"
        _save(items)
        raise ValueError("Окно входа закрыто. Занятие пропущено.")
    if moment < _parse(found["join_open_utc"]):
        raise ValueError("Вход ещё не открыт.")
    found["version"] = int(found.get("version") or 1) + 1
    if decision == "deny":
        found["admission"] = "denied"
        found["state"] = "denied"
        found["joined"] = False
        _save(items)
        return found
    if decision == "wait":
        found["admission"] = "waiting"
        found["state"] = "waiting_room"
        found["joined"] = False
        _save(items)
        return found
    if decision != "admit":
        raise ValueError("Допуск бывает: пустить, подождать или отказать.")
    if moment < _parse(found["join_open_utc"]):
        raise ValueError("Вход ещё не открыт.")
    if moment > _parse(found["join_close_utc"]):
        found["state"] = "missed"
        _save(items)
        raise ValueError("Окно входа закрыто. Занятие пропущено.")
    found["admission"] = "admitted"
    found["state"] = "admitted"
    found["joined"] = True
    _save(items)
    return found


def _one(plan_id: str) -> tuple[list[dict], dict]:
    items = _load()
    found = next((item for item in items if item["id"] == plan_id), None)
    if found is None:
        raise ValueError("Такого занятия нет.")
    return items, found


def _change_rule(items: list[dict], rule: dict, spec: dict) -> dict:
    if rule.get('cancel_requested') or rule.get('state') == 'cancelled':
        raise ValueError('Правило уже отменено.')
    if int(spec.get('expected_version') or 0) != rule['version']:
        raise ValueError('Расписание уже изменилось.')
    if 'recurrence' in spec and _recurrence(spec) != rule['recurrence']:
        raise ValueError('Для другой частоты или числа занятий отмени правило и создай новое.')
    local = str(spec.get('local', rule['local']))
    tz = str(spec.get('tz', rule['tz']))
    _aware(local, tz, spec.get('fold'))
    minutes = int(spec.get('minutes', rule['minutes']))
    before = int(spec.get('join_before', rule['join_before']))
    after = int(spec.get('join_after', rule['join_after']))
    if not 1 <= minutes <= 1440 or before < 0 or after < 0:
        raise ValueError('Длительность или окно входа некорректны.')
    moment = _when(None)
    pending = [item for item in items if item.get('rule_id') == rule['id']
               and not item.get('joined') and not item.get('cancel_requested')
               and _parse(item['start_utc']) > moment
               and item.get('state') not in {'missed', 'denied', 'completed'}]
    if not pending:
        raise ValueError('У правила не осталось будущих вхождений.')
    for item in pending:
        naive = datetime.fromisoformat(local) + _offset(rule['recurrence'], item['occurrence_index'])
        at = _aware(naive.isoformat(), tz, spec.get('fold')).astimezone(timezone.utc)
        finish = at + timedelta(minutes=minutes)
        item.update(local=naive.isoformat(), tz=tz, start_utc=_stamp(at), end_utc=_stamp(finish),
                    join_before=before, join_after=after,
                    join_open_utc=_stamp(at - timedelta(minutes=before)),
                    join_close_utc=_stamp(min(at + timedelta(minutes=after), finish)),
                    state='planned', admission='waiting', version=item['version'] + 1,
                    end_condition=spec.get('end_condition', item['end_condition']))
    active = [item for item in items if not _is_rule(item) and item.get('state') != 'cancelled']
    for index, item in enumerate(active):
        for other in active[index + 1:]:
            if (_parse(item['start_utc']) < _parse(other['end_utc'])
                    and _parse(other['start_utc']) < _parse(item['end_utc'])):
                raise ValueError('Занятия пересекаются. Правило не изменено.')
    rule.update(local=local, tz=tz, minutes=minutes, join_before=before, join_after=after,
                version=rule['version'] + 1, end_condition=spec.get('end_condition', rule['end_condition']))
    _save(items)
    return rule


@_serialized
def change_lesson(plan_id: str, spec: dict) -> dict:
    items, found = _one(plan_id)
    if _is_rule(found):
        return _change_rule(items, found, spec)
    if 'recurrence' in spec:
        raise ValueError('Повторение меняется у правила, не у отдельного вхождения.')
    if found.get("cancel_requested") or found.get("state") == "cancelled":
        raise ValueError("Занятие уже отменено.")
    if (found.get("joined") or found.get("admission") == "denied"
            or found.get("state") in {"missed", "completed"}
            or _parse(found["start_utc"]) <= _when(None)):
        raise ValueError("Это вхождение уже началось или завершено. Для другого времени создай новое занятие.")
    if int(spec.get("expected_version") or 0) != int(found.get("version") or 1):
        raise ValueError("Расписание уже изменилось.")
    start = _aware(str(spec.get("local") or found["local"]), str(spec.get("tz") or found["tz"]), spec.get("fold"))
    old_minutes = int((_parse(found["end_utc"]) - _parse(found["start_utc"])).total_seconds() // 60)
    minutes = int(spec.get("minutes", old_minutes))
    if minutes < 1 or minutes > 24 * 60:
        raise ValueError("Длительность занятия не указана.")
    end = start.astimezone(timezone.utc) + timedelta(minutes=minutes)
    for other in items:
        if _is_rule(other) or other["id"] == found["id"] or other.get("state") == "cancelled":
            continue
        if _parse(other["start_utc"]) < end and start.astimezone(timezone.utc) < _parse(other["end_utc"]):
            raise ValueError("Занятия пересекаются. Второе не ставлю.")
    before = int(found.get("join_before") or 0) if "join_before" not in spec else int(spec.get("join_before") or 0)
    after = int(spec.get("join_after", found.get("join_after", 15)))
    if before < 0 or after < 0:
        raise ValueError("Окно входа не может быть отрицательным.")
    start_utc = start.astimezone(timezone.utc)
    found["join_before"] = before
    found["join_after"] = after
    found["state"] = "planned"
    found["admission"] = "waiting"
    found["local"] = str(spec.get("local") or found["local"])
    found["tz"] = str(spec.get("tz") or found["tz"])
    found["start_utc"] = _stamp(start_utc)
    found["end_utc"] = _stamp(end)
    found["join_open_utc"] = _stamp(start_utc - timedelta(minutes=before))
    found["join_close_utc"] = _stamp(min(start_utc + timedelta(minutes=after), end))
    if spec.get("end_condition"):
        found["end_condition"] = str(spec["end_condition"])
    found["version"] = int(found.get("version") or 1) + 1
    _save(items)
    return found


def _requires_stop(item):
    execution = item.get('execution')
    if execution:
        return execution.get('state') in {'dispatching', 'running', 'finishing', 'unknown'}
    return bool(item.get('joined'))


@_serialized
def cancel_lesson(plan_id: str, expected_version: int) -> dict:
    items, found = _one(plan_id)
    if _is_rule(found):
        if found.get('cancel_requested'):
            return found
        if int(expected_version) != int(found.get('version') or 1):
            raise ValueError('Расписание уже изменилось.')
        found.update(cancel_requested=True, state='cancelled', version=found['version'] + 1)
        stop_required = False
        for item in items:
            if item.get('rule_id') != plan_id or item.get('cancel_requested') or item.get('state') in {'missed', 'denied', 'completed'}:
                continue
            item['cancel_requested'] = True
            item['stop_required'] = _requires_stop(item)
            if not item.get('joined'):
                item['state'] = 'cancelled'
            item['version'] = int(item.get('version') or 1) + 1
            stop_required = stop_required or item['stop_required']
        found['stop_required'] = stop_required
        _save(items)
        return found
    # Повтор отмены безопасен, включая устаревшую версию; auth проверяется API.
    if found.get("cancel_requested") or found.get("state") == "cancelled":
        return found
    if int(expected_version) != int(found.get("version") or 1):
        raise ValueError("Расписание уже изменилось.")
    found["cancel_requested"] = True
    if not found.get("joined"):
        found["state"] = "cancelled"
    # Исторический joined не стираем. Работающее занятие требует отдельного stop.
    found["stop_required"] = _requires_stop(found)
    found["version"] = int(found.get("version") or 1) + 1
    _save(items)
    return found


@_serialized
def lessons() -> list[dict]:
    """Снимок с совместимыми ID; без tick и сохранения нормализованных записей."""
    return [item for item in _load() if not _is_rule(item)]


@_serialized
def rules() -> list[dict]:
    return [item for item in _load() if _is_rule(item)]


# Тонкий исполнитель существующих занятий. Переиспользованы приёмы Штирлица:
# scheduled_runs._claim/_consent_value: закреплённые условия, durable захват ДО
# эффекта, повторная проверка, неизвестный исход без автоповтора. Его worker,
# ClaudeLabeler, Telegram и dispatch_report сюда не подключаются. Единственный
# процесс уже защищён lifecycle.acquire_instance; внутри него — один worker.
_RUNTIME_LOCK = threading.Lock()
_RUNTIME_HALT = threading.Event()
_RUNTIME_THREAD = None
_RUNTIME_ERROR = ''
_RUNTIME_OWNER = uuid.uuid4().hex
_PIN_FIELDS = ('id', 'source_id', 'start_utc', 'end_utc', 'join_open_utc', 'join_close_utc', 'scope_id', 'budget_id')


def _plan_pin(item):
    import hashlib
    return hashlib.sha256(json.dumps({k: item.get(k) for k in _PIN_FIELDS}, sort_keys=True).encode()).hexdigest()


def _authorization_valid(item, authorization, moment):
    return bool(authorization and authorization.get('plan_sha256') == _plan_pin(item)
                and not item.get('cancel_requested')
                and item.get('state') in {'planned', 'waiting', 'open', 'recording'}
                and (not item.get('joined') or item.get('admission') == 'source_bound')
                and item.get('admission') not in {'denied', 'admitted'}
                and moment < _parse(authorization['expires_at']))


def authorize_execution(db, plan_id: str, payload: dict, actor: str) -> dict:
    """Только human HTTP: право на точный урок/окно не следует из расписания."""
    from uchenik.kb.ops import human_only, only, need_version
    from uchenik.kb.errors import KbError, ok_body
    from uchenik import capture, coursebook
    human_only(actor)
    only(payload, {'expected_version', 'lesson_id', 'window_id', 'system_audio_consent',
                   'understanding_consent', 'confirmation'})
    if payload.get('confirmation') is not True:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Подтверди самостоятельный запуск этого занятия.')
    for flag in ('system_audio_consent', 'understanding_consent'):
        if type(payload.get(flag)) is not bool:
            raise KbError(400, 'VALIDATION_REQUIRED', 'Для звука и разбора нужен отдельный выбор.')
    with _LOCK:
        items, item = _one(plan_id)
        need_version(item['version'], payload.get('expected_version'))
        moment = _when(None)
        if (_is_rule(item) or item.get('cancel_requested') or item.get('joined')
                or item.get('execution') or _parse(item['start_utc']) <= moment):
            raise ValueError('Разрешение выдаётся только будущему отдельному занятию без прежнего запуска.')
        source = db.execute('SELECT * FROM learning_sources WHERE id=?', (item['source_id'],)).fetchone()
        lesson = db.execute('SELECT * FROM learning_lessons WHERE id=?', (str(payload.get('lesson_id') or ''),)).fetchone()
        if (not source or not lesson or lesson['state'] in {'locked', 'unknown'}
                or not coursebook._within_origin(lesson['url'], source['origin'])):
            raise KbError(403, 'SOURCE_FORBIDDEN', 'Выбери доступный урок этого источника.')
        rights = coursebook.rights_for(db, source['origin'], source_id=source['id'], lesson_id=lesson['id'])
        needed = {'read', 'capture', 'retain'}
        if payload['understanding_consent']:
            needed |= {'infer', 'external_model'}
        if not rights or not needed <= set(rights['effects']):
            raise KbError(403, 'PERMISSION_REQUIRED', 'Действующее разрешение не покрывает выбранные действия.')
        capture.select_source(str(payload.get('window_id') or ''))
        selected, native = capture.selected_identity()
        from uchenik.capture import native_identity
        if not native or native_identity(native) != native:
            raise ValueError('Выбранное окно изменилось. Обнови список окон.')
        # Конечный срок включает 15 минут на сохранение и разрешённый разбор.
        expiry = _parse(item['end_utc']) + timedelta(minutes=15)
        if rights.get('expires_at'):
            expiry = min(expiry, _parse(rights['expires_at']))
        if expiry <= _parse(item['start_utc']):
            raise ValueError('Разрешение истечёт раньше начала занятия.')
        auth = {'authorization_id': uuid.uuid4().hex, 'schedule_id': item['id'],
                'plan_sha256': _plan_pin(item), 'source_id': source['id'], 'lesson_id': lesson['id'],
                'lesson_url': lesson['url'], 'rights_id': rights['id'], 'window_id': selected,
                'native': native, 'system_audio_consent': payload['system_audio_consent'],
                'understanding_consent': payload['understanding_consent'],
                'expires_at': _stamp(expiry), 'created_utc': _stamp(moment)}
        if source['type'] == 'browser':
            from uchenik import browser
            matches = [p for p in browser._page_list(browser.PORT) if p.get('url') == lesson['url']]
            if len(matches) != 1:
                raise ValueError('Открой один выбранный урок в управляемом браузере. Другая вкладка не выбирается автоматически.')
            auth['browser_target'] = matches[0]['id']
        item['authorization'] = auth
        item['version'] += 1
        _save(items)
        return ok_body('Самостоятельный запуск разрешён для этого занятия, урока и окна. Приложение должно оставаться открытым; после смены окна или прав запуск блокируется.',
                       {'lesson': item}, entity_id=item['id'], version=item['version'])


@_serialized
def capture_deadline_reached(binding):
    _, item = _one(binding['schedule_id'])
    return _when(None) >= _parse(item['end_utc'])


def execution_allowed(binding, *, understanding=False) -> bool:
    try:
        with _LOCK:
            _, item = _one(binding['schedule_id'])
            auth, run = item.get('authorization'), item.get('execution') or {}
            moment = _when(None)
            allowed = bool(not _RUNTIME_HALT.is_set() and _authorization_valid(item, auth, moment)
                           and auth['authorization_id'] == binding['authorization_id']
                           and run.get('owner') == _RUNTIME_OWNER
                           and (run.get('state') == 'finishing' and auth['understanding_consent'] if understanding
                                else run.get('state') in {'dispatching', 'running'}
                                and moment < _parse(item['end_utc'])))
        if allowed and not understanding and auth.get('browser_target'):
            from uchenik import browser
            allowed = any(p.get('id') == auth['browser_target'] and p.get('url') == auth['lesson_url']
                          for p in browser._page_list(browser.PORT))
        return allowed
    except (KeyError, TypeError, ValueError, OSError):
        return False



def audio_gap_finalization_allowed(db, binding) -> bool:
    """Только metadata хвоста после deadline; НЕ capability захвата/разбора."""
    from uchenik import coursebook, capture
    from uchenik.capture import native_identity
    import hashlib
    try:
        with _LOCK:
            _, item = _one(binding['schedule_id'])
            auth, run = item.get('authorization'), item.get('execution') or {}
            moment = _when(None)
            if (binding is not coursebook._ACTIVE_SESSION or _RUNTIME_HALT.is_set()
                    or not _authorization_valid(item, auth, moment)
                    or not _parse(item['end_utc']) <= moment
                    or auth['authorization_id'] != binding['authorization_id']
                    or run.get('owner') != _RUNTIME_OWNER
                    or run.get('state') not in {'running', 'finishing'}
                    or run.get('session_id') != binding['session_id']
                    or not binding['system_audio_consent'] or not auth['system_audio_consent']
                    or any(auth[k] != binding[k] for k in ('schedule_id', 'source_id', 'lesson_id', 'rights_id', 'window_id'))
                    or not coursebook.session_allowed(db, binding, {'capture', 'retain'})):
                return False
            selected, native = capture.selected_identity()
            return (selected == binding['window_id'] and native == auth['native']
                    and hashlib.sha256(json.dumps(native, sort_keys=True).encode()).hexdigest() == binding['native_sha256']
                    and native_identity(native) == native)
    except (KeyError, TypeError, ValueError, OSError):
        return False


def audio_tail_finalization_allowed(db, binding, started, start, end) -> bool:
    """Только уже захваченный интервал до конца расписания; не разрешает новый захват."""
    import math
    try:
        if (any(type(x) not in (int, float) or not math.isfinite(x) for x in (start, end))
                or start < 0 or end < start or not audio_gap_finalization_allowed(db, binding)):
            return False
        with _LOCK:
            _, item = _one(binding['schedule_id'])
            auth = item['authorization']
            if _parse(started) + timedelta(seconds=end) > _parse(item['end_utc']):
                return False
            if auth.get('browser_target'):
                from uchenik import browser
                if not any(p.get('id') == auth['browser_target'] and p.get('url') == auth['lesson_url']
                           for p in browser._page_list(browser.PORT)):
                    return False
        return True
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return False


def _check_execution(db, item):
    from uchenik import coursebook
    from uchenik.capture import native_identity
    auth = item['authorization']
    if not _authorization_valid(item, auth, _when(None)):
        raise ValueError('Условия занятия изменились или срок истёк.')
    source = db.execute('SELECT * FROM learning_sources WHERE id=?', (auth['source_id'],)).fetchone()
    lesson = db.execute('SELECT * FROM learning_lessons WHERE id=?', (auth['lesson_id'],)).fetchone()
    needed = {'read', 'capture', 'retain'} | ({'infer', 'external_model'} if auth['understanding_consent'] else set())
    rights = coursebook.rights_for(db, source['origin'], source_id=source['id'], lesson_id=auth['lesson_id']) if source else None
    if (not lesson or lesson['url'] != auth['lesson_url'] or lesson['state'] in {'locked', 'unknown'}
            or not source or not coursebook._within_origin(lesson['url'], source['origin'])
            or not rights or rights['id'] != auth['rights_id'] or not needed <= set(rights['effects'])
            or native_identity(auth['native']) != auth['native']):
        raise ValueError('Источник, права или выбранное окно изменились.')
    return auth


def _connect_execution_source(auth):
    """Подключиться только к закреплённой вкладке, без входа/перехода/плеера."""
    if 'browser_target' not in auth:
        return None
    from uchenik import browser
    pages = browser._page_list(browser.PORT)
    target = next((p for p in pages if p.get('id') == auth['browser_target']), None)
    if target is None or target.get('url') != auth['lesson_url']:
        raise ValueError('Разрешённая вкладка потеряна или перешла на другую страницу.')
    session = browser.Cdp(target['webSocketDebuggerUrl'])
    try:
        meta = session.evaluate(browser._METADATA)
        if not meta or meta.get('url') != auth['lesson_url'] or meta.get('locked'):
            raise ValueError('Урок недоступен. Самостоятельный вход в аккаунт запрещён.')
        page = session.evaluate(browser._EXTRACT)
        if not page or page.get('url') != auth['lesson_url'] or page.get('locked'):
            raise ValueError('Страница изменилась во время чтения.')
        return {'url': page['url'], 'text': str(page.get('text') or '')[:200000],
                'captured_utc': _stamp(_when(None)), 'source': 'rendered_page'}
    finally:
        session.close()


def _execution_update(plan_id, **fields):
    with _LOCK:
        items, item = _one(plan_id)
        run = item['execution']
        if run.get('owner') != _RUNTIME_OWNER:
            raise ValueError('Этот процесс не владеет запуском.')
        run.update(fields, updated_utc=_stamp(_when(None)))
        if fields.get('state') == 'running':
            # Одна durable-квитанция связи и запуска, без промежуточного
            # running с ещё не подтверждённым источником.
            item.update(joined=True, admission='source_bound', state='recording')
        elif fields.get('state') == 'completed':
            item['state'] = 'completed'
        item['version'] += 1
        _save(items)


def dispatch_due() -> list[dict]:
    """Один проход. Фактическое время, нет now из HTTP и догоняющих повторов."""
    from uchenik import coursebook, capture, program
    from uchenik.store import connect
    from uchenik.lifecycle import append_event
    import hashlib
    if _RUNTIME_HALT.is_set() or not _RUNTIME_LOCK.acquire(blocking=False):
        return []
    results = []
    try:
        for snapshot in lessons():
            run = snapshot.get('execution') or {}
            if run.get('state') == 'running' and run.get('owner') == _RUNTIME_OWNER:
                binding = coursebook._ACTIVE_SESSION
                if not binding or binding.get('schedule_id') != snapshot['id']:
                    _execution_update(snapshot['id'], state='unknown', reason='session_lost')
                    continue
                end = _when(None) >= _parse(snapshot['end_utc'])
                valid = execution_allowed(binding)
                video = capture.status()
                stopped = video.get('session_id') == binding['session_id'] and (video.get('blocked') or
                    video.get('last_event') in {'capture.stopped', 'capture.recovered'} and video.get('stop_reason') != 'scheduled_end')
                if end or not valid or stopped or not coursebook.trusted_session(binding):
                    # Отмена/expiry/lost никогда не запускают новый модельный запрос.
                    normal_end = end and not stopped and _authorization_valid(snapshot, snapshot.get('authorization'), _when(None))
                    if normal_end:
                        db = connect()
                        try:
                            _check_execution(db, snapshot)
                        except Exception:
                            normal_end = False
                        finally:
                            db.close()
                    _execution_update(snapshot['id'], state='finishing')
                    db = connect()
                    try:
                        with coursebook._SESSION_LOCK:
                            if coursebook._ACTIVE_SESSION is not binding:
                                raise ValueError('Занятие сменилось до сохранения.')
                            result = program.finish_webinar(db, '', allow_understanding=normal_end)
                    finally:
                        db.close()
                    terminal = ('unknown' if result.get('status') == 'stopping' else
                                'completed' if normal_end and result.get('saved') else 'stopped')
                    _execution_update(snapshot['id'], state=terminal, result=result)
                    results.append(result)
                continue
            if run or not snapshot.get('authorization'):
                continue  # crash/unknown/completed — не перехватываем и не повторяем.
            moment = _when(None)
            if moment < _parse(snapshot['start_utc']):
                continue
            with _LOCK:
                items, item = _one(snapshot['id'])
                if item.get('execution'):
                    continue
                # fsync+replace ДО подключения, захвата или модели.
                item['execution'] = {'state': 'dispatching', 'owner': _RUNTIME_OWNER,
                                     'started_utc': _stamp(moment)}
                item['version'] += 1
                _save(items)
            db = connect()
            session_id = None
            try:
                if _RUNTIME_HALT.is_set() or moment > _parse(item['join_close_utc']) or moment >= _parse(item['end_utc']):
                    raise ValueError('Окно запуска закрыто.')
                auth = _check_execution(db, item)
                page = _connect_execution_source(auth)
                with _LOCK:
                    _, current = _one(item['id'])
                    _check_execution(db, current)
                    if _RUNTIME_HALT.is_set():
                        raise ValueError('Ядро останавливается.')
                    # Не выдаём machine за human. Вход в общий внутренний запуск
                    # только здесь, после закреплённого human-разрешения.
                    response = coursebook._start_session(db, auth, schedule=auth)
                    session_id = response['data']['session_id']
                    if (response['data']['capture'].get('status') != 'starting'
                            or auth['system_audio_consent'] and response['data']['audio'].get('status') != 'starting'):
                        raise ValueError('Не все разрешённые потоки запустились.')
                if page:
                    db.execute('BEGIN IMMEDIATE')
                    if not coursebook.session_allowed(db, coursebook._ACTIVE_SESSION, {'read', 'capture', 'retain'}) or not execution_allowed(auth):
                        raise ValueError('Разрешение изменилось до сохранения страницы.')
                    append_event(db, 'lesson.session:' + session_id, 'lesson.page.segment',
                                 {**page, 'sha256': hashlib.sha256(page['text'].encode()).hexdigest()}, commit=False)
                    db.commit()
                _execution_update(item['id'], state='running', session_id=session_id)
                results.append(response['data'])
            except Exception as exc:
                db.rollback()
                if session_id or (coursebook._ACTIVE_SESSION and coursebook._ACTIVE_SESSION.get('schedule_id') == item['id']):
                    capture.stop_recording()
                    from uchenik.loopback import stop_capture
                    stop_capture()
                _execution_update(item['id'], state='unknown' if session_id else 'blocked', reason=type(exc).__name__)
            finally:
                db.close()
    finally:
        _RUNTIME_LOCK.release()
    return results


def recover_schedule_runs():
    """После restart старые эффекты не повторяются; running не выдаётся за живой."""
    with _LOCK:
        items = _load()
        changed = False
        for item in items:
            run = item.get('execution') or {}
            if run.get('state') in {'dispatching', 'running', 'finishing'} and run.get('owner') != _RUNTIME_OWNER:
                run.update(state='unknown', reason='previous_process_stopped', updated_utc=_stamp(_when(None)))
                item['version'] += 1
                changed = True
        if changed:
            _save(items)


def start_schedule_worker():
    global _RUNTIME_THREAD, _RUNTIME_ERROR
    if _RUNTIME_HALT.is_set() or (_RUNTIME_THREAD is not None and _RUNTIME_THREAD.is_alive()):
        return
    try:
        recover_schedule_runs()
    except Exception as exc:
        _RUNTIME_ERROR = type(exc).__name__
        return  # Повреждённое расписание не лишает доступа к остальным данным.
    def work():
        global _RUNTIME_ERROR
        while not _RUNTIME_HALT.is_set():
            try:
                dispatch_due()
            except Exception as exc:
                _RUNTIME_ERROR = type(exc).__name__
                # Ошибка durable состояния прекращает этот worker, не запускает
                # слепой повтор эффекта. Квитанция dispatching остаётся на диске.
                return
            _RUNTIME_HALT.wait(0.5)
    _RUNTIME_THREAD = threading.Thread(target=work, name='uchenik-schedule', daemon=True)
    _RUNTIME_THREAD.start()


def stop_schedule_worker(timeout=5.0):
    _RUNTIME_HALT.set()
    if _RUNTIME_THREAD is not None and _RUNTIME_THREAD is not threading.current_thread():
        _RUNTIME_THREAD.join(timeout)
    return _RUNTIME_THREAD is None or not _RUNTIME_THREAD.is_alive()


def capture_scheduled_page(auth):
    """Штатный CDP снимает только закреплённую страницу, не соседнюю вкладку окна.

    Нативная identity по-прежнему проверяется trusted_session до/после кадра.
    Новый backend не устанавливается; Page.captureScreenshot — тот же Cdp SDK.
    """
    import base64
    from uchenik import browser
    if not execution_allowed(auth):
        raise OSError('schedule permission lost')
    target = next((p for p in browser._page_list(browser.PORT)
                   if p.get('id') == auth['browser_target'] and p.get('url') == auth['lesson_url']), None)
    if not target:
        raise OSError('scheduled browser page lost')
    session = browser.Cdp(target['webSocketDebuggerUrl'])
    try:
        before = session.evaluate(browser._METADATA)
        if not before or before.get('url') != auth['lesson_url'] or before.get('locked'):
            raise OSError('scheduled browser page forbidden')
        reply = session.call('Page.captureScreenshot', {'format': 'png', 'captureBeyondViewport': False})
        after = session.evaluate(browser._METADATA)
        if before != after or not execution_allowed(auth):
            raise OSError('scheduled browser page changed during capture')
        return base64.b64decode(reply['result']['data'], validate=True)
    finally:
        session.close()


def schedule_runtime_status():
    return {'running': _RUNTIME_THREAD is not None and _RUNTIME_THREAD.is_alive(),
            'stop_requested': _RUNTIME_HALT.is_set(), 'error': _RUNTIME_ERROR,
            'requires_open_application': True, 'windows_task_registered': False}
