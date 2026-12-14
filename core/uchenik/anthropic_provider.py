"""Official Anthropic Messages bridge, called only through dialogue's shared seam.

No independent policy, ledger, discovery, retry, fallback, tools or activation.
"""
from __future__ import annotations

import base64
import binascii
import logging
import os
import re
from urllib.parse import urlsplit

from uchenik.provider_errors import ProviderError

API_BASE = 'https://api.anthropic.com'
_STOPS = {'end_turn', 'max_tokens', 'refusal', 'tool_use', 'stop_sequence', 'pause_turn'}


def _input_denied():
    from uchenik.model_policy import ModelStartDenied
    raise ModelStartDenied('anthropic_unrepresentable_input')


def request_fields(messages: list[dict]) -> dict:
    """Convert only the product's text + inline-image shape; never drop a block."""
    if not isinstance(messages, list) or not messages:
        _input_denied()
    system, turns = [], []
    for item in messages:
        if not isinstance(item, dict) or set(item) != {'role', 'content'}:
            _input_denied()
        role, content = item['role'], item['content']
        if role not in {'system', 'user', 'assistant'}:
            _input_denied()
        if role == 'system' and turns:
            # Moving a late system message to the front would change its scope.
            _input_denied()
        if isinstance(content, str):
            parts = [{'type': 'text', 'text': content}]
        elif isinstance(content, list) and content:
            parts = []
            for part in content:
                if not isinstance(part, dict):
                    _input_denied()
                if set(part) == {'type', 'text'} and part['type'] == 'text' and isinstance(part['text'], str):
                    parts.append(dict(part))
                elif set(part) == {'type', 'image_url'} and part['type'] == 'image_url' and role == 'user':
                    image = part['image_url']
                    if not isinstance(image, dict) or not set(image) <= {'url', 'detail'} or image.get('detail', 'auto') not in {'low', 'high', 'auto'}:
                        _input_denied()
                    url = image.get('url')
                    match = re.fullmatch(r'data:(image/(?:jpeg|png|gif|webp));base64,([A-Za-z0-9+/]*={0,2})', url) if isinstance(url, str) else None
                    if not match:
                        # No new server-side fetching of arbitrary external URLs.
                        _input_denied()
                    try:
                        if not base64.b64decode(match[2], validate=True):
                            _input_denied()
                    except (ValueError, binascii.Error):
                        _input_denied()
                    parts.append({'type': 'image', 'source': {'type': 'base64', 'media_type': match[1], 'data': match[2]}})
                else:
                    _input_denied()
        else:
            _input_denied()
        if role == 'system':
            system.extend(parts)
        else:
            turns.append({'role': role, 'content': parts})
    # No assistant prefill, and no invented user turn to repair malformed history.
    if not turns or turns[0]['role'] != 'user' or turns[-1]['role'] != 'user':
        _input_denied()
    result = {'messages': turns, 'thinking': {'type': 'adaptive'}, 'output_config': {'effort': 'high'}}
    if system:
        result['system'] = system
    return result


def cache_fields(fields):
    """Три явные границы: инструменты, system и статический первый вход.

    При исправлении меняется только суффикс после материала; экономию проверяет usage.
    """
    import copy
    value = copy.deepcopy(fields)
    if value.get('tools'):
        value['tools'][-1]['cache_control'] = {'type': 'ephemeral'}
    if value.get('system'):
        value['system'][-1]['cache_control'] = {'type': 'ephemeral'}
    turns = value.get('messages', [])
    if turns and isinstance(turns[0].get('content'), list) and turns[0]['content']:
        # Только текст/картинки, не thinking/tool_result.
        block = turns[0]['content'][-1]
        if block.get('type') in {'text', 'image'}:
            block['cache_control'] = {'type': 'ephemeral'}
    return value


def receipt_fields(response) -> tuple[dict, bool]:
    """Native usage, not OpenAI field guessing. No response/exception body saved."""
    usage = getattr(response, 'usage', None)
    counts = {name: getattr(usage, name, None) for name in ('input_tokens', 'output_tokens',
              'cache_creation_input_tokens', 'cache_read_input_tokens')}
    for name in ('cache_creation_input_tokens', 'cache_read_input_tokens'):
        if counts[name] is None:
            counts[name] = 0
    valid = all(type(n) is int and 0 <= n <= 10**12 for n in counts.values())
    creation = getattr(usage, 'cache_creation', None)
    breakdown = {name: getattr(creation, name, 0) for name in ('ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens')}
    valid = valid and all(type(n) is int and 0 <= n <= 10**12 for n in breakdown.values())
    if valid and sum(breakdown.values()) > counts['cache_creation_input_tokens']:
        valid = False
    stop = getattr(response, 'stop_reason', None)
    stop = stop if isinstance(stop, str) and stop in _STOPS else 'other'
    identity = getattr(response, 'id', None)
    identity = identity if isinstance(identity, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,200}', identity) else ''
    value = {'provider': 'anthropic', 'supplier_response_id': identity,
             'input_tokens': counts['input_tokens'] if valid else None,
             'output_tokens': counts['output_tokens'] if valid else None,
             'cache_creation_input_tokens': counts['cache_creation_input_tokens'] if valid else None,
             'cache_read_input_tokens': counts['cache_read_input_tokens'] if valid else None,
             'cache_creation': breakdown if valid else None,
             # Shared reconciliation requires prompt/completion counters. For native
             # usage, prompt is ALL input categories, not just uncached input.
             'prompt_tokens': sum(counts[n] for n in ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')) if valid else None,
             'completion_tokens': counts['output_tokens'] if valid else None,
             'usage_status': 'reported_tokens' if valid else 'unknown',
             'supplier_billed_usd': None, 'stop_reason': stop, 'finish_reason': stop}
    return value, valid


def completion_text(response, model: str) -> str:
    stop = getattr(response, 'stop_reason', None)
    safe_stop = stop if isinstance(stop, str) and stop in _STOPS else 'other'

    def fail(code, text):
        failure = ProviderError(502, code, text + ' Расход токенов сохранён отдельно. Повтор и запасной маршрут не запускались.')
        failure.dispatched = True
        failure.usage_status = 'reported_tokens'
        failure.provider_diagnostic = {'error_kind': 'native_completion_rejected', 'finish_reason': safe_stop}
        raise failure

    if stop == 'max_tokens':
        fail('MODEL_INCOMPLETE_RESPONSE', 'Достигнут предел ответа; ответ не принят как полный.')
    if stop == 'refusal':
        fail('MODEL_RESPONSE_REFUSED', 'Модель отказалась формировать ответ.')
    if stop == 'tool_use':
        fail('MODEL_UNSUPPORTED_RESPONSE', 'Вместо ответа предложен инструмент; он не запускался.')
    identity = getattr(response, 'id', None)
    if (not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', identity)
            or getattr(response, 'type', None) != 'message' or getattr(response, 'role', None) != 'assistant'
            or getattr(response, 'model', None) != model or stop != 'end_turn'):
        fail('MODEL_INVALID_RESPONSE', 'Поставщик не подтвердил ожидаемый завершённый ответ выбранной модели.')
    content = getattr(response, 'content', None)
    if not isinstance(content, list):
        fail('MODEL_INVALID_RESPONSE', 'Неверная структура ответа модели.')
    texts = []
    for block in content:
        kind = getattr(block, 'type', None)
        if kind == 'text' and isinstance(getattr(block, 'text', None), str):
            texts.append(block.text)
        elif not isinstance(kind, str) or kind not in {'thinking', 'redacted_thinking'}:
            fail('MODEL_INVALID_RESPONSE', 'Получен неподдерживаемый блок вместо обычного текста.')
    answer = ''.join(texts).strip()
    if not answer:
        fail('MODEL_EMPTY_RESPONSE', 'Модель не вернула обычного текста ответа.')
    return answer


def _diagnostic(exc, observed):
    allowed = {'APIConnectionError', 'APITimeoutError', 'AuthenticationError', 'PermissionDeniedError',
               'NotFoundError', 'BadRequestError', 'RateLimitError', 'InternalServerError',
               'APIStatusError', 'TypeError', 'ValueError', 'AttributeError'}
    status = observed.get('http_status', getattr(exc, 'status_code', None))
    return {'error_kind': type(exc).__name__ if type(exc).__name__ in allowed else 'OtherError',
            'http_status': status if type(status) is int and 100 <= status <= 599 else None,
            'response_kind': observed.get('response_kind', 'none'), 'transport_cause_class': 'unknown'}


def complete(route: dict, messages: list[dict], *, purpose: str) -> str:
    from uchenik import model_policy as policy
    from uchenik.settings import load_provider_route, read_provider_key
    policy.require_model_start('dialogue.openai_complete')
    if route != load_provider_route() or route.get('provider') != 'anthropic':
        raise policy.ModelStartDenied('provider_route_mismatch')
    fields = cache_fields(request_fields(messages))  # Отказ до reserve/чтения ключа
    from uchenik.agent_runtime import _adaptive
    if not _adaptive(route):
        fields.pop('thinking', None)
        fields.pop('output_config', None)
    # Exact purpose, image entitlement, input size, conservative budget and
    # provider binding must all pass before import/client setup/credential read.
    # Advisory only: reserve repeats the same shared validator atomically below.
    policy.validate_request(route, messages, purpose=purpose)
    # The SDK merges custom headers from this variable even with explicit api_key.
    # Refuse instead of altering the process environment or inheriting auth/routing.
    if os.environ.get('ANTHROPIC_CUSTOM_HEADERS') or os.environ.get('ANTHROPIC_LOG'):
        raise policy.ModelStartDenied('unsafe_sdk_environment')
    if any(logging.getLogger(name).isEnabledFor(logging.DEBUG) for name in ('anthropic', 'httpx2', 'httpcore2')):
        raise policy.ModelStartDenied('unsafe_sdk_debug_logging')
    from anthropic import Anthropic, DefaultHttpxClient
    key = read_provider_key(route)
    observed = {}

    def observe_response(response):
        observed['http_status'] = response.status_code
        kind = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        observed['response_kind'] = 'json' if kind == 'application/json' else 'html' if kind == 'text/html' else 'other'

    with DefaultHttpxClient(trust_env=False, follow_redirects=False, timeout=300,
                            event_hooks={'response': [observe_response]}) as transport:
        with Anthropic(api_key=key, base_url=route['base_url'], max_retries=0, timeout=300,
                       http_client=transport, open_telemetry=False, middleware=()) as client:
            operation = policy.reserve('dialogue.openai_complete', route['base_url'], route['model'],
                                       messages, purpose=purpose, provider='anthropic', provider_route=route)
            from uchenik.dialogue import MODEL_CALLS
            MODEL_CALLS['count'] += 1
            try:
                response = client.messages.create(model=route['model'],
                    max_tokens=operation['max_output_tokens'], **fields)
                known = policy.receipt(operation['id'], response, provider='anthropic')
            except Exception as exc:
                diagnostic = _diagnostic(exc, observed)
                policy.record_transport_failure(operation['id'], diagnostic)
                failure = ProviderError(503, 'MODEL_OUTCOME_UNKNOWN',
                    'Исход запроса Anthropic не подтверждён. Новые обращения заблокированы до сверки. Повтор не запускался.')
                failure.dispatched = True
                failure.usage_status = 'unknown'
                failure.provider_diagnostic = diagnostic
                raise failure from None
    if not known:
        failure = ProviderError(503, 'MODEL_USAGE_NOT_ACCEPTED',
            'Поставщик не подтвердил расход в разрешённых пределах. Новые запросы запрещены до сверки.')
        failure.dispatched = True
        failure.usage_status = 'requires_reconciliation'
        raise failure
    return completion_text(response, route['model'])
