"""Текст ошибки нейросети. Ключ в него не попадает, повторный платный вызов не делается."""

from __future__ import annotations


class ProviderError(Exception):
    def __init__(self, status: int, code: str, text: str):
        super().__init__(text)
        self.status = status
        self.code = code
        self.text = text


def _transport_cause_class(exc: BaseException) -> str:
    """Bounded SDK/HTTPX cause types only; never exception text or requests.

    A cause class does not prove dispatch, billing or the remote outcome.
    Hidden contexts are not evidence; missing/unrecognised causes stay unknown.
    """
    import socket
    import ssl
    import httpx

    seen = set()
    for _ in range(12):
        if not isinstance(exc, BaseException) or id(exc) in seen:
            break
        seen.add(id(exc))
        if isinstance(exc, socket.gaierror):
            return "dns"
        if isinstance(exc, ssl.SSLError):
            return "tls"
        if isinstance(exc, httpx.ConnectTimeout):
            return "connect_timeout"
        if isinstance(exc, httpx.ReadTimeout):
            return "read_timeout"
        exc = exc.__cause__ if exc.__cause__ is not None else (
            None if exc.__suppress_context__ else exc.__context__)
    return "unknown"


def safe_transport_diagnostic(exc: BaseException, observed: dict) -> dict:
    """Только тип/HTTP-статус/вид ответа: без тела, URL и заголовков авторизации."""
    allowed = {"APIConnectionError", "APITimeoutError", "AuthenticationError", "PermissionDeniedError",
               "NotFoundError", "BadRequestError", "RateLimitError", "InternalServerError",
               "APIStatusError", "TypeError", "ValueError", "AttributeError"}
    kind = type(exc).__name__
    status = observed.get("http_status")
    if type(status) is not int or not 100 <= status <= 599:
        status = getattr(exc, "status_code", None)
    response_kind = observed.get("response_kind")
    return {"error_kind": kind if kind in allowed else "OtherError",
            "http_status": status if type(status) is int and 100 <= status <= 599 else None,
            "response_kind": response_kind if response_kind in {"json", "html", "other"} else "none",
            "transport_cause_class": _transport_cause_class(exc)}


def completion_text(response) -> str:
    """Только законченный Chat Completions text после принятия usage.

    SDK 1.109.1 не проверяет строго ответ совместимого провайдера. Непустой
    content сам по себе не доказывает завершение: length/filter/tools/refusal
    нельзя превращать в completed или результат обучения. Reasoning не ответ.
    """
    choices = getattr(response, 'choices', None)
    choice = choices[0] if isinstance(choices, list) and len(choices) == 1 else None
    message = getattr(choice, 'message', None)
    content = getattr(message, 'content', None)
    finish = getattr(choice, 'finish_reason', None)
    safe_finish = finish if finish in ('stop', 'length', 'tool_calls', 'content_filter', 'function_call') else 'other'

    def fail(code, kind, text):
        failure = ProviderError(502, code, text +
            ' Поставщик сообщил расход токенов; это не подтверждение списания и не результат обучения. Повтор не запускался.')
        failure.dispatched = True
        failure.usage_status = 'reported_tokens'
        failure.provider_diagnostic = {'error_kind': kind, 'finish_reason': safe_finish}
        raise failure

    if (choice is None or getattr(response, 'object', None) != 'chat.completion'
            or getattr(choice, 'index', None) != 0 or getattr(message, 'role', None) != 'assistant'
            or not (content is None or isinstance(content, str))):
        fail('MODEL_INVALID_RESPONSE', 'invalid_response',
             'Поставщик вернул ответ не в ожидаемом текстовом формате Chat Completions.')
    if getattr(message, 'refusal', None):
        fail('MODEL_RESPONSE_REFUSED', 'refused_response', 'Модель отказалась формировать ответ.')
    if (finish in ('tool_calls', 'function_call') or getattr(message, 'tool_calls', None)
            or getattr(message, 'function_call', None)):
        fail('MODEL_UNSUPPORTED_RESPONSE', 'unsupported_response',
             'Модель вернула вызов инструмента вместо текстового ответа. Инструмент не запускался.')
    if finish == 'content_filter':
        fail('MODEL_RESPONSE_FILTERED', 'filtered_response',
             'Поставщик остановил ответ из-за фильтра содержимого. Ответ не принят как полный.')
    answer = (content or '').strip()
    if not answer:
        limit_note = ' Достигнут предел длины ответа.' if finish == 'length' else ''
        fail('MODEL_EMPTY_RESPONSE', 'empty_response',
             'Поставщик завершил запрос, но не вернул текст ответа.' + limit_note)
    if finish == 'length':
        fail('MODEL_INCOMPLETE_RESPONSE', 'incomplete_response',
             'Достигнут предел длины: получен незавершённый ответ. Он не принят как полный.')
    if finish != 'stop':
        fail('MODEL_INVALID_RESPONSE', 'invalid_response',
             'Поставщик не подтвердил штатное завершение текстового ответа.')
    return answer


def explain(exc: BaseException) -> ProviderError:
    if isinstance(exc, ProviderError):
        return exc
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    if isinstance(exc, (TimeoutError, ConnectionError)) or "Timeout" in name:
        return ProviderError(503, "TIMEOUT", "Нейросеть не ответила вовремя. Повтори чуть позже.")
    if status == 401 or name == "AuthenticationError":
        return ProviderError(401, "AUTH_REQUIRED", "Ключ не подошёл. Проверь его в настройках. Он остался на компьютере.")
    if status == 429 or name == "RateLimitError":
        return ProviderError(429, "RATE_LIMIT", "Слишком часто. Подожди и повтори. Сам повторно не вызываю.")
    if status in {500, 502, 503} or name in {"InternalServerError", "APIConnectionError"}:
        return ProviderError(503, "PROVIDER_UNAVAILABLE", "Нейросеть сейчас недоступна. Повтори позже.")
    return ProviderError(503, "PROVIDER_UNAVAILABLE", "Не получилось спросить. Ключ остался у тебя на компьютере.")
