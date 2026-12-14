"""Явный допуск перед единственным SDK-маршрутом, без собственного шлюза.

SQLite — штатный транзакционный механизм. Подтверждение доступно только через
существующую human capability HTTP-сервера. Ключ/переменная/машинный токен не
разрешают расходы. В supplier_managed владелец контролирует расходы у поставщика;
денежный резерв необязателен. Во всех режимах обращения конечны, без автоповтора.
Финансовый файл не входит в переносимую копию знаний: восстановление не возрождает
старое разрешение. Неизвестный исход блокирует соответствующее подключение до сверки человеком.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
import hashlib
import json
import sqlite3
import uuid
from urllib.parse import urlsplit

from uchenik.paths import data_dir
from uchenik.provider_errors import ProviderError

_ROUTES = {"dialogue.reply", "dialogue.openai_complete", "mind.complete_user", "capture.ask_screen"}
_WARNING = ("Это локальный расчётный резерв, не ограничение списания у поставщика. "
            "Баланс и окончательное списание поставщика неизвестны. "
            "Повторов и запасных поставщиков нет. При неизвестном исходе требуется сверка.")


class ModelStartDenied(ProviderError):
    def __init__(self, route: str):
        super().__init__(403, "MODEL_BUDGET_REQUIRED",
                         "Запуск модели запрещён: нет действующего разрешения, исчерпано число обращений "
                         "или расчётный резерв, либо требуется сверка предыдущего запроса. Открой расходы в настройках. "
                         "Ключ или подписка сами по себе не разрешают запуск. Повтор и запасной маршрут не запускались.")
        self.route = route
        self.dispatched = False
        self.usage_status = "none"


def _stamp():
    return datetime.now(timezone.utc)


@contextmanager
def _db():
    path = data_dir() / "model-budget.sqlite"
    if path.is_symlink():
        raise ModelStartDenied("unsafe_budget_file")
    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("CREATE TABLE IF NOT EXISTS consent (id TEXT PRIMARY KEY, digest TEXT, config TEXT, state TEXT, expires TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, consent_id TEXT, route TEXT, digest TEXT, state TEXT, receipt TEXT, created TEXT)")
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException as exc:
        db.rollback()
        # A denial must not roll back the permanent scoped revocation with it.
        # Roll back the attempted operation first; commit ONLY this exact scope.
        if isinstance(exc, ModelStartDenied):
            from uchenik.live_cycle import CONSENT_ID
            if getattr(exc, 'revoke_live_cycle', None) == CONSENT_ID:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE consent SET state='revoked' WHERE id=? AND state IN ('live_cycle_active','live_cycle_preview')", (CONSENT_ID,))
                db.commit()
        raise
    finally:
        db.close()


def _connection_scope(route):
    # Ключ и модель меняются ежедневно, но не превращают тот же счёт в независимый.
    parts = urlsplit(route.get('base_url', ''))
    host = (parts.hostname or '').encode('idna').decode('ascii').lower()
    port = parts.port or (443 if parts.scheme.lower() == 'https' else 80)
    # /v1, /v2 и другой формат на том же счёте — не независимый поставщик.
    path = parts.path.rstrip('/') if host == 'subscription.local' else ''
    return (parts.scheme.lower(), host, port, path)


def _pending_ids(db, route=None):
    if route is None:
        from uchenik.settings import load_provider_route
        route = load_provider_route()
    scope = _connection_scope(route)
    result = []
    for row in db.execute("SELECT r.id,c.config FROM requests r LEFT JOIN consent c ON c.id=r.consent_id WHERE r.state IN ('unknown','awaiting_charge') ORDER BY r.rowid"):
        try:
            config = json.loads(row['config'])
            matches = _connection_scope(config) == scope
        except (ValueError, TypeError, AttributeError):
            matches = True  # История без установленного адреса не считается безопасной.
        if matches:
            result.append(row['id'])
    return result


def _pending(db, route=None):
    return bool(_pending_ids(db, route))


def _token_holds(db, consent_id):
    # Полный расчётный резерв сохраняется и после сверки: не тратим запас повторно.
    return sum(json.loads(row[0]).get('reserved_balance_tokens', 0) for row in db.execute(
        'SELECT receipt FROM requests WHERE consent_id=?', (consent_id,)))


def _token_config(payload):
    cap = payload.get('budget_tokens')
    rates = payload.get('token_multipliers')
    if type(cap) is not int or not 0 < cap <= 10**12 or not isinstance(rates, dict) or set(rates) != {'input', 'output', 'cache_write', 'cache_read'}:
        raise ValueError('Нужны целый бюджет балансовых токенов и четыре подтверждённых множителя.')
    clean = {}
    for name, value in rates.items():
        try:
            rate = Decimal(str(value))
            if not rate.is_finite() or not 0 <= rate <= 1000 or (name in {'input', 'output'} and rate == 0):
                raise ValueError()
            clean[name] = str(rate)
        except (InvalidOperation, ValueError):
            raise ValueError('Множители должны быть конечными неотрицательными числами; вход и выход — положительными.') from None
    return {'currency': 'balance_tokens', 'budget_tokens': cap, 'token_multipliers': clean}


def _binding(route):
    provider = route.get('provider', 'openai-compatible')
    return (provider, route['base_url'].rstrip('/'), route['model'],
            route.get('anthropic_credential_service', '') if provider == 'anthropic' else '',
            route.get('anthropic_credential_account', '') if provider == 'anthropic' else '',
            route.get('connection_id', ''), route.get('credential_revision', ''),
            route.get('cli_tool', '') if provider == 'subscription-cli' else '',
            route.get('cli_path', '') if provider == 'subscription-cli' else '')


def _active(db):
    if _pending(db):
        return None
    row = db.execute("SELECT * FROM consent WHERE state='active' AND expires>? ORDER BY rowid DESC LIMIT 1",
                     (_stamp().isoformat(),)).fetchone()
    if row:
        from uchenik.settings import load_provider_route
        try:
            matches = _binding(json.loads(row['config'])) == _binding(load_provider_route())
        except ValueError:
            matches = False
        if not matches:
            db.execute("UPDATE consent SET state='revoked' WHERE id=?", (row['id'],))
            return None
    return row


def _available(db, row):
    if row is None:
        return False
    config = json.loads(row["config"])
    used = db.execute("SELECT COUNT(*) FROM requests WHERE consent_id=?", (row["id"],)).fetchone()[0]
    return used < config["max_calls"] and (config.get('currency') != 'balance_tokens'
        or _token_holds(db, row['id']) < config['budget_tokens'])


def require_model_start(route: str) -> None:
    from uchenik import live_cycle
    if live_cycle.scoped():
        live_cycle.require(route)
        return
    # Только предварительная проверка. Разрешение повторно проверяется и резерв
    # атомарно фиксируется непосредственно перед SDK, а не в вызывающем коде.
    if route not in _ROUTES:
        raise ModelStartDenied(route)
    with _db() as db:
        allowed = _available(db, _active(db))
    # Commit route-drift revocation before raising (raising inside rolls it back).
    if not allowed:
        raise ModelStartDenied(route)


def require_agent_access(route: dict) -> None:
    """Проверка отзыва/истечения между ответом модели и локальным инструментом.

    Не резервирует новый запрос и не продлевает допуск. Последний разрешённый
    ответ может выполнить локальный инструмент, но не вызвать следующую модель.
    """
    from uchenik import live_cycle
    if live_cycle.scoped():
        live_cycle.require('dialogue.openai_complete')
        return
    from uchenik.settings import load_provider_route
    if route != load_provider_route():
        raise ModelStartDenied('provider_route_mismatch')
    with _db() as db:
        row = db.execute("SELECT config FROM consent WHERE state='active' AND expires>? ORDER BY rowid DESC LIMIT 1", (_stamp().isoformat(),)).fetchone()
        if row is None or _binding(json.loads(row['config'])) != _binding(route):
            raise ModelStartDenied('agent_grant_revoked')


def _positive_money(value):
    try:
        number = Decimal(str(value))
        if not number.is_finite() or not Decimal("0") < number <= Decimal("10000"):
            raise ValueError()
        if number != number.quantize(Decimal("0.000001")):
            raise ValueError()
        return str(number)
    except (InvalidOperation, ValueError):
        raise ValueError("Укажи положительный резерв в USD, не более шести знаков после точки.") from None


def prepare(payload: dict) -> dict:
    from uchenik.settings import load_provider_route
    public = load_provider_route()
    base = str(public.get("base_url") or "").rstrip("/")
    model = str(public.get("model") or "").strip()
    parts = urlsplit(base)
    if not model or parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Сначала сохрани точную модель и HTTPS-адрес поставщика без пароля и параметров.")
    maximum = payload.get("max_calls")
    hours = payload.get("hours")
    if type(maximum) is not int or not 1 <= maximum <= 1000 or type(hours) is not int or not 1 <= hours <= 24:
        raise ValueError("Разреши от 1 до 1000 запросов на срок от 1 до 24 часов.")
    token_budget = payload.get('currency') == 'balance_tokens'
    supplier_managed = payload.get('currency') == 'supplier_managed'
    if payload.get('currency', 'USD') not in {'USD', 'balance_tokens', 'supplier_managed'}:
        raise ValueError('Неизвестная единица бюджета.')
    reserve = None if token_budget or supplier_managed else _positive_money(payload.get("reserve_usd"))
    output_limit = payload.get('max_output_tokens', 700)
    if type(output_limit) is not int or not 128 <= output_limit <= 16384:
        raise ValueError('Допустимый размер ответа: от 128 до 16384 токенов.')
    config = {"base_url": base, "model": model, "max_calls": maximum,
              "reserve_usd": reserve, "total_reserved_usd": None if token_budget or supplier_managed else str(Decimal(reserve) * maximum),
              "max_output_tokens": output_limit, "max_input_bytes": 1000000,
              "vision": payload.get("vision") is True,
              "lesson_summary": payload.get("lesson_summary") is True,
              # Старое согласие описывало один запрос и один кадр, не серию.
              "lesson_processing_version": 2 if type(payload.get("lesson_processing_version")) is int and payload["lesson_processing_version"] == 2 else 1,
              "qualification": payload.get("qualification") is True,
              "local_materials": payload.get("local_materials") is True,
              "expires_at": (_stamp() + timedelta(hours=hours)).isoformat(), "warning": _WARNING}
    config.update(provider=public.get('provider', 'openai-compatible'))
    for field in ('connection_id', 'credential_revision', 'cli_tool', 'cli_path', 'mode'):
        if field in public:
            config[field] = public[field]
    if config['provider'] == 'subscription-cli':
        if token_budget:
            raise ValueError('Расчёт API-токенов не применяется к подписочному клиенту.')
        config['accounting_unit'] = 'agent_task_launch'
        config['cli_max_turns'] = 24
        if not supplier_managed and public.get('cli_tool') != 'claude':
            raise ValueError('Денежный предел клиента подтверждён только для Claude Code. Для остальных контроль — в кабинете поставщика.')
    if config['provider'] == 'anthropic' and not public.get('connection_id'):
        service, account = public.get('anthropic_credential_service'), public.get('anthropic_credential_account')
        if base != 'https://api.anthropic.com' or not service or not account:
            raise ValueError('Сначала задай отдельный указатель ключа Anthropic.')
        config.update(anthropic_credential_service=service, anthropic_credential_account=account)
    if supplier_managed:
        config.update(currency='supplier_managed', warning='Расходы контролируешь в кабинете поставщика. Ученик не устанавливает денежный потолок. Разрешение ограничено числом обращений и сроком; автоматического повтора и запасного маршрута нет.')
    if token_budget:
        if config['vision']:
            raise ValueError('Балансовый резерв пока разрешён только для текстовых запросов.')
        config.update(_token_config(payload))
        config['warning'] = ('Резерв в балансовых токенах, не USD. Перед запросом учитывается худший множитель входа/кэша; '
            'после ответа нужна отдельная сверка списания поставщика. Неизвестность блокирует продолжение.')
    if config['provider'] == 'subscription-cli':
        config['warning'] = ('Лимит обращений здесь означает запуски агентных задач, не внутренние запросы клиента. '
            'История и неизвестные исходы сохраняются. Автоматического повтора задачи нет. '
            + ('Для Claude Code передаётся --max-budget-usd на каждый запуск; фактический счёт поставщика проверяется отдельно.' if not supplier_managed else 'Денежный предел не задан; расходы контролируешь у поставщика.'))
    encoded = json.dumps(config, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    identity = str(uuid.uuid4())
    with _db() as db:
        if _pending(db):
            raise ValueError("У этого подключения есть неизвестный исход. Свёрка обязательна; можно явно выбрать независимое подключение.")
        db.execute("INSERT INTO consent VALUES (?,?,?,?,?)", (identity, digest, encoded, "preview", config["expires_at"]))
    return {"preview_id": identity, "digest": digest, **config, "model_called": False}


def confirm(payload: dict) -> dict:
    from uchenik.settings import load_provider_route
    public = load_provider_route()
    with _db() as db:
        row = db.execute("SELECT * FROM consent WHERE id=?", (str(payload.get("preview_id") or ""),)).fetchone()
        if (row is None or row["state"] != "preview" or row["digest"] != payload.get("digest")
                or row["expires"] <= _stamp().isoformat() or _pending(db, public)):
            raise ValueError("Подтверждение устарело или предыдущий запрос не завершён.")
        config = json.loads(row["config"])
        consent_field = 'accept_supplier_managed_costs' if config.get('currency') == 'supplier_managed' else 'accept_estimated_not_supplier_cap'
        if payload.get(consent_field) is not True:
            raise ValueError('Подтверди выбранный способ контроля расходов.')
        if _binding(config) != _binding(public):
            raise ValueError("Поставщик или модель изменились. Подготовь разрешение заново.")
        db.execute("UPDATE consent SET state='revoked' WHERE state='active'")
        db.execute("UPDATE consent SET state='active' WHERE id=?", (row["id"],))
    return status()


def revoke() -> dict:
    with _db() as db:
        db.execute("UPDATE consent SET state='revoked' WHERE state IN ('active','preview','live_cycle_active','live_cycle_preview')")
    return status()


def _request_bytes(route, messages):
    if route != "dialogue.openai_complete":
        raise ModelStartDenied(route)
    if not isinstance(messages, list) or not messages or any(not isinstance(m, dict) for m in messages):
        raise ModelStartDenied('unsupported_request')
    for message in messages:
        if isinstance(message.get('content'), list) and any(not isinstance(p, dict) for p in message['content']):
            raise ModelStartDenied('unsupported_request')
    try:
        return json.dumps(messages, ensure_ascii=False, sort_keys=True).encode()
    except (TypeError, ValueError, UnicodeError):
        raise ModelStartDenied('unsupported_request') from None


def _validate_reservation(db, route, base, model, messages, encoded, *, purpose,
                          provider, provider_route, has_images=None, max_output_tokens=None):
    """Single exact policy for advisory preflight AND atomic dispatch reservation."""
    row = _active(db)
    if not _available(db, row):
        raise ModelStartDenied(route)
    config = json.loads(row["config"])
    permitted = {"dialogue"}
    if config["vision"]:
        permitted.add("screen")
    if config.get("lesson_summary") and config.get("lesson_processing_version", 1) == 2:
        permitted.add("lesson_summary")
    if config.get("qualification") and config.get("local_materials"):
        permitted.add("qualification")
    if purpose not in permitted:
        raise ModelStartDenied("purpose_not_authorized")
    detected_images = any(isinstance(m.get("content"), list) and
                     any(part.get("type") == "image_url" for part in m["content"]) for m in messages)
    if has_images is not None and (type(has_images) is not bool or has_images != detected_images):
        raise ModelStartDenied('image_declaration_mismatch')
    has_images = detected_images
    output_limit = config['max_output_tokens'] if max_output_tokens is None else max_output_tokens
    if type(output_limit) is not int or output_limit != config['max_output_tokens']:
        raise ModelStartDenied('output_limit_not_authorized')
    if ((provider_route is not None and _binding(provider_route) != _binding(config))
            or provider != config.get('provider', 'openai-compatible')
            or (base.rstrip("/"), model) != (config["base_url"], config["model"])
            or len(encoded) > config["max_input_bytes"] or has_images and not config["vision"]):
        raise ModelStartDenied(route)
    hold = {}
    if config.get('currency') == 'balance_tokens':
        if has_images or any(not isinstance(m.get('content'), (str, list)) for m in messages):
            raise ModelStartDenied('unsupported_token_estimate')
        for message in messages:
            if isinstance(message['content'], list) and any(not isinstance(part, dict) or part.get('type') != 'text' or not isinstance(part.get('text'), str) for part in message['content']):
                raise ModelStartDenied('unsupported_token_estimate')
        rates = {k: Decimal(v) for k, v in config['token_multipliers'].items()}
        # Байтовая верхняя оценка для текстового byte-tokenizer + запас протокола.
        # Для кэша консервативно резервируем вход И запись/чтение одновременно.
        input_upper = len(encoded) + 4096 + 256 * len(messages)
        charge = input_upper * (rates['input'] + rates['cache_write'] + rates['cache_read']) + config['max_output_tokens'] * rates['output']
        upper = int(charge.to_integral_value(rounding=ROUND_CEILING))
        if _token_holds(db, row['id']) + upper > config['budget_tokens']:
            raise ModelStartDenied('balance_token_budget_exhausted')
        hold = {'reserved_balance_tokens': upper, 'input_tokens_upper': input_upper,
                'supplier_billed_balance_tokens': None, 'usage_status': 'unknown'}
    return row, config, hold


def validate_request(route: dict, messages: list[dict], *, purpose: str,
                     has_images: bool | None = None, max_output_tokens: int | None = None) -> dict:
    """Non-reserving exact preflight. Never grants authority to bypass reserve.

    route is the public provider binding, not a key. Optional image declaration
    must match the actual messages; an output declaration must match the grant.
    This preflight asserts the exact request; it never modifies the grant.
    No request row is inserted and no key, SDK or network is accessed.
    """
    if not isinstance(route, dict) or not isinstance(route.get('base_url'), str) or not isinstance(route.get('model'), str):
        raise ModelStartDenied('provider_route_mismatch')
    seam = 'dialogue.openai_complete'
    encoded = _request_bytes(seam, messages)
    from uchenik import live_cycle
    if live_cycle.scoped():
        live_cycle.require(seam, purpose=purpose)
        estimate = live_cycle.validate_request(messages, purpose=purpose)
        detected_images = any(isinstance(m.get('content'), list) and
                              any(p.get('type') == 'image_url' for p in m['content']) for m in messages)
        if has_images is not None and (type(has_images) is not bool or has_images != detected_images):
            raise ModelStartDenied('image_declaration_mismatch')
        with _db() as db:
            row = live_cycle._row(db)
            config = json.loads(row['config'])
            if _binding(route) != _binding(config):
                raise ModelStartDenied('provider_route_mismatch')
            if max_output_tokens is not None and (type(max_output_tokens) is not int or max_output_tokens != config['max_output_tokens']):
                raise ModelStartDenied('output_limit_not_authorized')
            if db.execute('SELECT id FROM requests WHERE consent_id=? AND digest=?',
                          (row['id'], estimate['digest'])).fetchone():
                raise ModelStartDenied('live_cycle_replay')
        return {'max_output_tokens': config['max_output_tokens'], **estimate}
    with _db() as db:
        _, config, hold = _validate_reservation(db, seam, route['base_url'], route['model'], messages,
            encoded, purpose=purpose, provider=route.get('provider', 'openai-compatible'),
            provider_route=route, has_images=has_images, max_output_tokens=max_output_tokens)
    return {'max_output_tokens': config['max_output_tokens'], **hold}


def reserve(route: str, base: str, model: str, messages: list[dict], *, purpose: str = "unscoped", provider: str = "openai-compatible", provider_route: dict | None = None, has_images: bool | None = None, max_output_tokens: int | None = None) -> dict:
    # Содержимое/секреты в финансовом журнале не сохраняются, только отпечаток.
    encoded = _request_bytes(route, messages)
    with _db() as db:
        from uchenik import live_cycle
        if live_cycle.scoped():
            if has_images is not None or max_output_tokens is not None:
                raise ModelStartDenied('scoped_explicit_override_not_supported')
            return live_cycle.reserve(db, route, base, model, messages, purpose=purpose,
                                      provider=provider, provider_route=provider_route)
        row, config, hold = _validate_reservation(db, route, base, model, messages, encoded,
            purpose=purpose, provider=provider, provider_route=provider_route,
            has_images=has_images, max_output_tokens=max_output_tokens)
        identity = str(uuid.uuid4())
        # unknown пишется ДО отправки. Падение процесса не превращает запрос в бесплатный.
        db.execute("INSERT INTO requests VALUES (?,?,?,?,?,?,?)",
                   (identity, row["id"], route, hashlib.sha256(encoded).hexdigest(), "unknown", json.dumps(hold), _stamp().isoformat()))
    return {"id": identity, "max_output_tokens": config["max_output_tokens"], **hold}


def receipt(identity: str, response, *, provider: str = "openai-compatible") -> bool:
    if provider == 'openai-compatible':
        usage = getattr(response, "usage", None)
        prompt = getattr(usage, "prompt_tokens", None)
        completion = getattr(usage, "completion_tokens", None)
        valid = all(type(x) is int and x >= 0 for x in (prompt, completion))
        # Usage — не счёт поставщика. Полный резерв остаётся занятым до конца допуска.
        # Только фиксированные метаданные: ни текст ответа, ни reasoning, ни headers.
        choices = getattr(response, 'choices', None) or []
        choice = choices[0] if choices else None
        finish = getattr(choice, 'finish_reason', None)
        if finish not in {'stop', 'length', 'tool_calls', 'content_filter', 'function_call'}:
            finish = 'other' if finish is not None else None
        content = getattr(getattr(choice, 'message', None), 'content', None)
        details = getattr(usage, 'completion_tokens_details', None)
        reasoning = getattr(details, 'reasoning_tokens', None)
        value = {"prompt_tokens": prompt if valid else None, "completion_tokens": completion if valid else None,
                 "supplier_billed_usd": None, "usage_status": "reported_tokens" if valid else "unknown",
                 "finish_reason": finish, "answer_chars": len(content.strip()) if isinstance(content, str) else 0,
                 "reasoning_tokens": reasoning if type(reasoning) is int and reasoning >= 0 else None,
                 "supplier_response_id": str(getattr(response, 'id', '') or '')[:200]}
    if provider == 'anthropic':
        from uchenik.anthropic_provider import receipt_fields
        value, valid = receipt_fields(response)
        prompt, completion = value['prompt_tokens'], value['completion_tokens']
    elif provider != 'openai-compatible':
        raise ValueError('Unknown receipt protocol')
    with _db() as db:
        row = db.execute('SELECT receipt FROM requests WHERE id=?', (identity,)).fetchone()
        previous = json.loads(row['receipt']) if row else {}
        token_mode = 'reserved_balance_tokens' in previous
        limit = db.execute('SELECT config FROM consent WHERE id=(SELECT consent_id FROM requests WHERE id=?)', (identity,)).fetchone()
        config = json.loads(limit[0]) if limit else {}
        limit_violation = valid and completion > config.get('max_output_tokens', 700)
        if config.get('authorization_id') == '8f6b76f5-ddce-451a-b7d8-9e70a3a6b110':
            limit_violation = limit_violation or valid and prompt > previous.get('input_tokens_upper', 0)
        value = {**previous, **value, 'output_limit_violation': limit_violation}
        if token_mode:
            value['usage_status'] = 'awaiting_supplier_charge' if valid else 'unknown'
        db.execute("UPDATE requests SET state=?, receipt=? WHERE id=? AND state='unknown'",
                   ('awaiting_charge' if valid and token_mode else 'reported' if valid and not limit_violation else 'unknown', json.dumps(value), identity))
        from uchenik.live_cycle import CONSENT_ID
        scoped_unknown = (not valid and db.execute(
            'SELECT 1 FROM requests WHERE id=? AND consent_id=?', (identity, CONSENT_ID)).fetchone())
        if limit_violation or scoped_unknown:
            db.execute("UPDATE consent SET state='revoked' WHERE id=(SELECT consent_id FROM requests WHERE id=?)", (identity,))
    return valid and not limit_violation


def record_transport_failure(identity: str, diagnostic: dict) -> None:
    """Bounded diagnostics only, durable even when outcome remains unknown."""
    allowed_errors = {'APIConnectionError', 'APITimeoutError', 'AuthenticationError',
                      'PermissionDeniedError', 'NotFoundError', 'BadRequestError',
                      'RateLimitError', 'InternalServerError', 'APIStatusError',
                      'TypeError', 'ValueError', 'AttributeError', 'OtherError'}
    safe = {'error_kind': diagnostic.get('error_kind') if diagnostic.get('error_kind') in allowed_errors else 'OtherError',
            'http_status': diagnostic.get('http_status') if type(diagnostic.get('http_status')) is int and 100 <= diagnostic['http_status'] <= 599 else None,
            'response_kind': diagnostic.get('response_kind') if diagnostic.get('response_kind') in {'json', 'html', 'other', 'none'} else 'none',
            'transport_cause_class': diagnostic.get('transport_cause_class') if diagnostic.get('transport_cause_class') in {'dns', 'tls', 'connect_timeout', 'read_timeout', 'unknown'} else 'unknown'}
    if type(diagnostic.get('client_exit_code')) is int and -(2**31) <= diagnostic['client_exit_code'] < 2**31:
        safe['client_exit_code'] = diagnostic['client_exit_code']
    if diagnostic.get('client_reason') in {'authentication', 'quota', 'model', 'arguments', 'network', 'permission', 'budget', 'unclassified'}:
        safe['client_reason'] = diagnostic['client_reason']
    if diagnostic.get('client_stage') in {'execution', 'result', 'usage', 'cost', 'turns', 'models'}:
        safe['client_stage'] = diagnostic['client_stage']
    with _db() as db:
        row = db.execute("SELECT receipt FROM requests WHERE id=? AND state='unknown'", (identity,)).fetchone()
        if row:
            value = json.loads(row['receipt'])
            value['provider_diagnostic'] = safe
            db.execute('UPDATE requests SET receipt=? WHERE id=?', (json.dumps(value), identity))
            from uchenik.live_cycle import CONSENT_ID
            # Unknown terminal outcome stops this particular grant, not all grants.
            db.execute("UPDATE consent SET state='revoked' WHERE id=? AND id=(SELECT consent_id FROM requests WHERE id=?) AND state='live_cycle_active'", (CONSENT_ID, identity))


def attest_balance_charge(payload: dict) -> dict:
    """Сверка отдельного списания через прежний human-only маршрут reconcile.

    Это свидетельство оператора по read-only записи поставщика, не вера usage SDK.
    """
    identity = str(payload.get('request_id') or '')
    reference = str(payload.get('supplier_reference') or '').strip()
    try:
        amount = Decimal(str(payload.get('actual_balance_tokens')))
    except InvalidOperation:
        raise ValueError('Нужно списание в балансовых токенах.') from None
    if not amount.is_finite() or amount < 0 or not 4 <= len(reference) <= 200:
        raise ValueError('Нужны неотрицательное списание и точная ссылка на запись поставщика.')
    exceeded = False
    with _db() as db:
        row = db.execute("SELECT * FROM requests WHERE id=? AND state IN ('awaiting_charge','unknown')", (identity,)).fetchone()
        if row is None:
            raise ValueError('Запрос не ожидает сверки списания.')
        value = json.loads(row['receipt'])
        if 'reserved_balance_tokens' not in value:
            raise ValueError('Запрос не относится к балансовому бюджету.')
        if not all(type(value.get(name)) is int and value[name] >= 0 for name in ('prompt_tokens', 'completion_tokens')):
            raise ValueError('Исход запроса неизвестен: обычная сверка usage недоступна.')
        config = json.loads(db.execute('SELECT config FROM consent WHERE id=?', (row['consent_id'],)).fetchone()[0])
        # Старые квитанции тоже проверяются: сверка суммы не снимает нарушение лимита.
        violation = value.get('output_limit_violation', False) or value['completion_tokens'] > config['max_output_tokens']
        exceeded = value.get('charge_limit_violation', False) or amount > value['reserved_balance_tokens']
        if value.get('charge_limit_violation'):
            raise ValueError('Списание выше резерва уже зафиксировано; уменьшение суммы не снимает блокировку.')
        value.update(supplier_billed_balance_tokens=str(amount), supplier_reference=reference,
                     usage_status='supplier_charge_attested', attestation='human_reported_supplier_record',
                     output_limit_violation=violation, charge_limit_violation=exceeded)
        db.execute("UPDATE requests SET state=?, receipt=? WHERE id=?", ('unknown' if exceeded else 'reported', json.dumps(value), identity))
        if exceeded or violation or row['state'] == 'unknown':
            db.execute("UPDATE consent SET state='revoked' WHERE id=?", (row['consent_id'],))
    if exceeded:
        raise ValueError('Списание выше резерва: новые запросы запрещены.')
    return status()


def reconcile(payload: dict) -> dict:
    if 'actual_balance_tokens' in payload:
        return attest_balance_charge(payload)
    identity = str(payload.get("request_id") or "")
    reference = str(payload.get("supplier_reference") or "").strip()
    try:
        amount = Decimal(str(payload.get("actual_usd")))
    except InvalidOperation:
        raise ValueError("Нужна сумма из кабинета поставщика.") from None
    if not amount.is_finite() or amount < 0 or not 4 <= len(reference) <= 200:
        raise ValueError("Нужны неотрицательная сумма и ссылка или номер сверки поставщика.")
    with _db() as db:
        row = db.execute("SELECT * FROM requests WHERE id=? AND state='unknown'", (identity,)).fetchone()
        if row is None:
            raise ValueError("Запрос не ожидает сверки.")
        if 'reserved_balance_tokens' in json.loads(row['receipt']):
            raise ValueError('Этот запрос нужно сверять в балансовых токенах, не в USD.')
        value = {**json.loads(row['receipt']), "supplier_billed_usd": str(amount), "supplier_reference": reference,
                 "attestation": "human_reported_not_provider_verified"}
        db.execute("UPDATE requests SET state='reconciled', receipt=? WHERE id=?", (json.dumps(value), identity))
        # После неизвестного исхода старый допуск не возобновляется автоматически.
        from uchenik.live_cycle import CONSENT_ID
        db.execute("UPDATE consent SET state='revoked' WHERE id=? AND state IN ('active','live_cycle_active')", (row['consent_id'],))
    return status()


def status() -> dict:
    with _db() as db:
        row = _active(db)
        allowed = _available(db, row)
        if row is None:
            # Показываем единицу незавершённого запроса даже после отзыва допуска.
            # Контекст для отображения НИКОГДА не возвращает allowed=True.
            pending_here = _pending_ids(db)
            row = db.execute("SELECT c.* FROM consent c JOIN requests r ON r.consent_id=c.id WHERE r.id=?",
                             (pending_here[0],)).fetchone() if pending_here else None
            if row is None:
                from uchenik.settings import load_provider_route
                selected_scope = _connection_scope(load_provider_route())
                row = next((candidate for candidate in db.execute("SELECT * FROM consent WHERE state IN ('active','revoked') ORDER BY rowid DESC")
                            if _connection_scope(json.loads(candidate['config'])) == selected_scope), None)
        config = json.loads(row["config"]) if row else {}
        used = db.execute("SELECT COUNT(*) FROM requests WHERE consent_id=?", (row["id"],)).fetchone()[0] if row else 0
        pending = _pending_ids(db)
        all_pending = [r[0] for r in db.execute("SELECT id FROM requests WHERE state IN ('unknown','awaiting_charge')")]
        holds = _token_holds(db, row['id']) if row else 0
    token_mode = config.get('currency') == 'balance_tokens'
    supplier_managed = config.get('currency') == 'supplier_managed'
    result = {"model_starts_allowed": allowed, "cap": None if supplier_managed else config.get('budget_tokens', 0) if token_mode else config.get("total_reserved_usd", 0), "currency": 'supplier_managed' if supplier_managed else 'balance_tokens' if token_mode else "USD",
            'reserved_balance_tokens': holds, 'remaining_balance_tokens': max(0, config.get('budget_tokens', 0) - holds),
            "reason": "AUTHORIZED_ESTIMATED_RESERVATION" if allowed else "NO_AVAILABLE_FINANCIAL_GRANT",
            "reservation_adapter": "sqlite_durable_before_sdk", "remaining_calls": max(0, config.get("max_calls", 0) - used),
            "provider_balance": "unknown", "provider_hard_cap": False, "unknown_requests": pending,
            "other_connection_unknown_requests": [identity for identity in all_pending if identity not in pending],
            "warning": config.get('warning', _WARNING), "vision_allowed": config.get("vision", False),
            "local_materials_allowed": config.get("local_materials", False),
            "lesson_summary_allowed": config.get("lesson_summary", False) and config.get("lesson_processing_version", 1) == 2,
            "qualification_allowed": config.get("qualification", False) and config.get("local_materials", False)}
    from uchenik.live_cycle import scoped_status
    return scoped_status(result)
