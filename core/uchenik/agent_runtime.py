"""Официальный SDK ToolRunner за UI; каждый запрос проходит прежний financial seam."""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from types import SimpleNamespace

from uchenik.paths import data_dir
from uchenik.provider_errors import ProviderError

_LOCK = threading.Lock()
_CANCEL = threading.Event()


def enabled():
    path = data_dir() / 'agent-settings.json'
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return json.loads(path.read_text(encoding='utf-8')).get('enabled') is True
    except (OSError, ValueError, AttributeError):
        return False


def configure(payload):
    from uchenik.settings import _write_private
    if set(payload) != {'enabled'} or type(payload['enabled']) is not bool:
        raise ValueError('Нужно явное включение или отключение исполнителя.')
    _write_private(data_dir() / 'agent-settings.json', json.dumps(payload).encode())
    return {'enabled': enabled(), 'model_called': False,
            'summary': 'Настройка сохранена. Расходы разрешаются отдельно.'}


def stop():
    _CANCEL.set()
    return {'status': 'stopping' if _LOCK.locked() else 'stopped', 'model_called': False,
            'summary': 'Новые шаги остановлены. Если запрос уже отправлен, ждём его исход; повтор не запускается.'}


def check_cancel():
    if _CANCEL.is_set():
        raise ProviderError(409, 'AGENT_CANCELLED', 'Выполнение остановлено. Уже отправленный запрос не повторяется.')


def _native(payload):
    """Локальные инструменты и встроенные кадры; без server tools и URL-медиа."""
    clean = dict(payload)
    headers = clean.pop('extra_headers', None)
    if headers is not None and headers != {'x-stainless-helper': 'BetaToolRunner'}:
        raise ValueError('Произвольные заголовки исполнителя запрещены.')
    allowed = {'model', 'max_tokens', 'system', 'messages', 'tools', 'thinking', 'output_config', 'stream', 'tool_choice'}
    if not set(clean) <= allowed or clean.get('stream', False) is not False:
        raise ValueError('Неподдерживаемый режим запроса исполнителя.')
    clean.pop('stream', None)
    from pydantic import BaseModel
    def convert(value):
        if isinstance(value, BaseModel) and type(value).__module__.startswith('anthropic.types.'):
            return convert(value.model_dump(mode='json', exclude_unset=True))
        if isinstance(value, dict):
            if any(not isinstance(key, str) for key in value):
                raise ValueError('Ключи запроса должны быть строками.')
            return {key: convert(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [convert(item) for item in value]
        if value is None or type(value) in (str, int, bool, float):
            return value
        raise ValueError('Неизвестный объект SDK; запрос не отправлен.')
    clean = json.loads(json.dumps(convert(clean), ensure_ascii=False, allow_nan=False))
    if 'tool_choice' in clean and clean['tool_choice'] != {'type': 'none'}:
        raise ValueError('Допускается только запрет инструментов на последнем шаге.')
    def cache_check(value):
        count = 0
        if isinstance(value, dict):
            for key, item in value.items():
                if key == 'cache_control':
                    if item != {'type': 'ephemeral'}:
                        raise ValueError('Неизвестные параметры кэширования.')
                    count += 1
                else:
                    count += cache_check(item)
        elif isinstance(value, list):
            count += sum(cache_check(item) for item in value)
        return count
    if cache_check(clean) > 4:
        raise ValueError('Слишком много границ кэширования.')
    if not isinstance(clean.get('messages'), list) or not clean['messages']:
        raise ValueError('Нет сообщений исполнителя.')
    def image_block(block):
        import base64
        source = block.get('source')
        if (set(block) - {'cache_control'} != {'type', 'source'} or not isinstance(source, dict)
                or set(source) != {'type', 'media_type', 'data'} or source['type'] != 'base64'
                or source['media_type'] not in {'image/jpeg', 'image/png'} or not isinstance(source['data'], str)
                or len(source['data']) > 800000):
            raise ValueError('Разрешены только ограниченные встроенные кадры занятия.')
        try:
            if not base64.b64decode(source['data'], validate=True):
                raise ValueError('Пустой кадр.')
        except (ValueError, TypeError):
            raise ValueError('Неверные данные кадра.') from None
    for message in clean['messages']:
        if not isinstance(message, dict) or set(message) != {'role', 'content'} or message['role'] not in {'user', 'assistant'}:
            raise ValueError('Неподдерживаемое сообщение.')
        blocks = message['content']
        if isinstance(blocks, str):
            continue
        if not isinstance(blocks, list):
            raise ValueError('Неподдерживаемые данные сообщения.')
        for block in blocks:
            if not isinstance(block, dict) or block.get('type') not in {'text', 'image', 'tool_use', 'tool_result', 'thinking', 'redacted_thinking'}:
                raise ValueError('Серверные инструменты и неизвестные данные не разрешены.')
            if block['type'] == 'image':
                if message['role'] != 'user':
                    raise ValueError('Кадр не может быть ответом модели.')
                image_block(block)
            if block['type'] == 'tool_result' and not isinstance(block.get('content'), str):
                value = block.get('content')
                if not isinstance(value, list):
                    raise ValueError('Неверный результат инструмента.')
                for part in value:
                    if not isinstance(part, dict):
                        raise ValueError('Неверный результат инструмента.')
                    if part.get('type') == 'image' and message['role'] == 'user':
                        image_block(part)
                    elif part.get('type') != 'text' or set(part) - {'type', 'text'} or not isinstance(part.get('text'), str):
                        raise ValueError('Допустимы текст и разрешённые кадры занятия.')
    if any(not isinstance(t, dict) or t.get('type', 'custom') != 'custom' or set(t) - {'name', 'description', 'input_schema', 'type', 'strict', 'cache_control'} for t in clean.get('tools', [])):
        raise ValueError('Разрешены только локальные function tools.')
    return clean


def _policy_envelope(payload):
    """Не прятать вложенный кадр в JSON от существующей проверки vision.

    Тело сохраняется целиком, поэтому размер оценивается консервативно, с
    повторным учётом изображений. Резерв и unknown по-прежнему только в model_policy.
    """
    images = []
    for message in payload.get('messages', []):
        content = message.get('content', [])
        for block in content if isinstance(content, list) else []:
            parts = block.get('content', []) if block.get('type') == 'tool_result' else [block]
            for part in parts if isinstance(parts, list) else []:
                if part.get('type') == 'image':
                    source = part['source']
                    images.append({'type': 'image_url', 'image_url': {
                        'url': 'data:' + source['media_type'] + ';base64,' + source['data'], 'detail': 'low'}})
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return [{'role': 'user', 'content': [{'type': 'text', 'text': text}, *images] if images else text}]


def _adaptive(route):
    # Не навязывать Anthropic-specific thinking произвольной совместимой модели.
    return not route.get('connection_id') or route['model'].startswith(('claude-opus-5', 'claude-sonnet-5', 'claude-fable-5', 'claude-opus-4-6', 'claude-sonnet-4-6'))


class PolicyClient:
    """Локальный фасад только для непотокового SDK runner, не свой агентный цикл."""
    _tracer = None
    _supports_message_threads = False

    def __init__(self, route, tools, authorize_sources, cancel=check_cancel, *, purpose='dialogue', short_lesson=False, call_limit=None):
        self.short_lesson = short_lesson
        self.call_limit = call_limit
        self.route = route
        self.purpose = purpose
        self.expected_tools = tools
        self.authorize_sources = authorize_sources
        self.cancel = cancel
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))
        self.requests = 0

    def create(self, **kwargs):
        self.cancel()
        from uchenik import model_policy as policy
        from uchenik.settings import load_provider_route, read_provider_key
        from uchenik.anthropic_provider import API_BASE, _diagnostic
        policy.require_model_start('dialogue.openai_complete')
        if self.route != load_provider_route() or self.route.get('provider') != 'anthropic':
            raise policy.ModelStartDenied('provider_route_mismatch')
        payload = _native(kwargs)
        remaining = policy.status()['remaining_calls']
        steps = self.call_limit - self.requests if self.call_limit is not None else remaining
        if min(remaining, steps) <= 0:
            raise policy.ModelStartDenied('call_limit_exhausted')
        calls_left = min(remaining, steps)
        last_step = calls_left == 1
        payload['messages'] = [*payload['messages'], {'role': 'user', 'content':
            f'Осталось разрешённых обращений в этой задаче: {calls_left}. '
            + ('Верни финальный ответ без инструментов; назови незавершённое.' if last_step else
               'Учитывай остаток при выборе следующего шага.')}]
        if self.expected_tools and last_step:
            payload['tool_choice'] = {'type': 'none'}
        if payload.get('tools') != self.expected_tools or payload.get('model') != self.route['model']:
            raise policy.ModelStartDenied('agent_request_drift')
        expected_thinking = {'type': 'adaptive'} if _adaptive(self.route) else None
        if payload.get('thinking') != expected_thinking or payload.get('output_config') != ({'effort': 'low' if self.short_lesson else 'high'} if expected_thinking else None):
            raise policy.ModelStartDenied('agent_request_drift')
        self.authorize_sources()
        envelope = _policy_envelope(payload)
        policy.validate_request(self.route, envelope, purpose=self.purpose, max_output_tokens=payload.get('max_tokens'))
        if os.environ.get('ANTHROPIC_CUSTOM_HEADERS') or os.environ.get('ANTHROPIC_LOG') or any(
                logging.getLogger(n).isEnabledFor(logging.DEBUG) for n in ('anthropic', 'httpx2', 'httpcore2')):
            raise policy.ModelStartDenied('unsafe_sdk_environment')
        from anthropic import Anthropic, DefaultHttpxClient
        key = read_provider_key(self.route)
        observed = {}
        def observe(response):
            observed['http_status'] = response.status_code
            kind = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
            observed['response_kind'] = 'json' if kind == 'application/json' else 'other'
        with DefaultHttpxClient(trust_env=False, follow_redirects=False, timeout=300,
                event_hooks={'response': [observe]}) as transport:
            with Anthropic(api_key=key, base_url=self.route['base_url'], max_retries=0, timeout=300,
                    http_client=transport, open_telemetry=False, middleware=()) as client:
                self.cancel()
                self.authorize_sources()
                operation = policy.reserve('dialogue.openai_complete', self.route['base_url'], self.route['model'],
                    envelope, purpose=self.purpose, provider='anthropic', provider_route=self.route,
                    max_output_tokens=payload['max_tokens'])
                self.requests += 1
                from uchenik.dialogue import MODEL_CALLS
                MODEL_CALLS['count'] += 1
                try:
                    response = client.beta.messages.create(**payload)
                    known = policy.receipt(operation['id'], response, provider='anthropic')
                except Exception as exc:
                    diagnostic = _diagnostic(exc, observed)
                    policy.record_transport_failure(operation['id'], diagnostic)
                    failure = ProviderError(503, 'MODEL_OUTCOME_UNKNOWN', 'Исход запроса не подтверждён. Новые обращения заблокированы до сверки. Повтор не запускался.')
                    failure.dispatched = True
                    failure.usage_status = 'unknown'
                    raise failure from None
        if not known:
            failure = ProviderError(503, 'MODEL_USAGE_NOT_ACCEPTED', 'Расход не подтверждён в разрешённых пределах. Новые запросы запрещены до сверки.')
            failure.dispatched = True
            failure.usage_status = 'requires_reconciliation'
            raise failure
        # Не даём runner выполнить инструменты по неполному/чужому ответу.
        if response.model != self.route['model'] or response.role != 'assistant' or response.type != 'message' or response.stop_reason not in {'end_turn', 'tool_use'}:
            failure = ProviderError(502, 'AGENT_INCOMPLETE_RESPONSE', 'Ответ исполнителя неполный или неподдерживаемый. Инструменты по нему не запускались.')
            failure.dispatched = True
            failure.usage_status = 'reported_tokens'
            raise failure
        if (last_step or self.short_lesson) and (response.stop_reason == 'tool_use' or any(
                getattr(block, 'type', None) == 'tool_use' for block in response.content)):
            failure = ProviderError(502, 'AGENT_FINAL_TOOLS_FORBIDDEN', 'В последнем ответе предложены инструменты; они не запускались.')
            failure.dispatched = True
            failure.usage_status = 'reported_tokens'
            raise failure
        self.cancel()
        return response


def run(db, messages, route, *, sources=None, initial_refs=None, context_id=None,
        purpose='dialogue', source_guard=None, cancel=None, supplied_documents=None):
    from uchenik import model_policy as policy
    policy.require_model_start('dialogue.openai_complete')
    if not enabled() or route != __import__('uchenik.settings', fromlist=['load_provider_route']).load_provider_route() or route.get('provider') not in {'anthropic', 'openai-compatible', 'subscription-cli'}:
        raise policy.ModelStartDenied('agent_not_enabled')
    if not _LOCK.acquire(blocking=False):
        raise ProviderError(409, 'AGENT_BUSY', 'Ученик ещё выполняет предыдущую задачу. Дождись результата или останови её.')
    _CANCEL.clear()
    task = None
    tools = None
    client = None
    try:
        from uchenik.store import new_task, finish_task
        task = new_task(db, 'agent', 'Интеллектуальный исполнитель работает')
        from uchenik.agent_tools import LearningTools
        from uchenik.anthropic_provider import request_fields, completion_text
        from uchenik.coursebook import references_allowed
        tools = LearningTools(db, sources, context_id=context_id)
        tools.refs.extend(initial_refs or [])
        # Засчитываем только тела, действительно находящиеся в исходном prompt.
        prompt_texts = [m['content'] for m in messages if isinstance(m.get('content'), str)]
        prompt_texts += [b['text'] for m in messages if isinstance(m.get('content'), list)
                        for b in m['content'] if b.get('type') == 'text']
        for document_id, text in (supplied_documents or {}).items():
            if not isinstance(text, str) or not any(text in part for part in prompt_texts):
                raise ValueError('Тело документа не включено в prompt.')
            tools.register_supplied(document_id, text)
        def authorized():
            check_cancel()
            policy.require_agent_access(route)
            if cancel is not None and cancel.is_set():
                raise policy.ModelStartDenied('agent_cancelled')
            if source_guard is not None and not source_guard():
                raise policy.ModelStartDenied('agent_source_revoked')
            if not enabled():
                raise policy.ModelStartDenied('agent_disabled')
            tools.authorize()
            if not references_allowed(db, tools.refs, {'read', 'retain', 'infer', 'external_model'}):
                raise policy.ModelStartDenied('agent_source_revoked')
            from uchenik.dialogue import _model_may_see
            if not all(_model_may_see(ref) for ref in tools.refs):
                raise policy.ModelStartDenied('agent_source_revoked')
        if route.get('provider') != 'anthropic':
            from uchenik.agent_connections import run_connected
            client = SimpleNamespace(requests=0)
            answer, client = run_connected(route, messages, tools, authorized, purpose=purpose, state=client)
            authorized()
            finish_task(db, task, 'completed', 'Ответ исполнителя сохранён; освоение не утверждается',
                json.dumps({'engine': route['provider'], 'requests': client.requests,
                    'trace': tools.trace, 'saved': tools.saved, 'source_refs': tools.refs}, ensure_ascii=False))
            return answer, tools.refs
        from anthropic.lib.tools import BetaToolRunner
        functions = tools.sdk_tools()
        schemas = [tool.to_dict() for tool in functions]
        native = request_fields(messages)
        if not _adaptive(route):
            native.pop('thinking', None)
            native.pop('output_config', None)
        from uchenik.paths import ui_dir
        instruction = (ui_dir().parent / 'program' / 'agent-instructions.md').read_text(encoding='utf-8')
        native.setdefault('system', []).append({'type': 'text', 'text': instruction})
        from uchenik.anthropic_provider import cache_fields
        native = cache_fields({**native, 'tools': schemas})
        schemas = native.pop('tools')
        remaining = min(24, policy.status()['remaining_calls'])
        if remaining <= 0:
            raise policy.ModelStartDenied('call_limit_exhausted')
        estimate = policy.validate_request(route, _policy_envelope({**native, 'tools': schemas}), purpose=purpose)
        client = PolicyClient(route, schemas, authorized, purpose=purpose, call_limit=remaining)
        runner = BetaToolRunner(client=client, params={**native, 'model': route['model'],
            'max_tokens': estimate['max_output_tokens'], 'thread': False, 'tools': schemas},
            options={}, tools=functions, max_iterations=remaining)
        response = runner.until_done()
        authorized()
        answer = completion_text(response, route['model'])
        finish_task(db, task, 'completed', 'Ответ исполнителя сохранён; освоение не утверждается',
            json.dumps({'engine': 'anthropic-sdk-tool-runner', 'requests': client.requests,
                'trace': tools.trace, 'saved': tools.saved, 'source_refs': tools.refs}, ensure_ascii=False))
        return answer, tools.refs
    except Exception as exc:
        if task is not None:
            try:
                finish_task(db, task, 'blocked', 'Выполнение остановлено; повтора не было',
                    json.dumps({'engine': 'anthropic-sdk-tool-runner' if route.get('provider') == 'anthropic' else route.get('provider'), 'trace': tools.trace if tools else [],
                        'requests': client.requests if client else 0,
                        'saved': tools.saved if tools else [], 'source_refs': tools.refs if tools else []}, ensure_ascii=False))
            except Exception:
                pass  # Ошибка журнала не скрывает исходную причину и не удерживает lock.
        if client and client.requests:
            exc.dispatched = True
            if not getattr(exc, 'usage_status', None) or getattr(exc, 'usage_status') == 'none':
                exc.usage_status = 'reported_tokens'
        raise
    finally:
        _LOCK.release()
