"""Подключения существующего исполнителя: SDK function calling и штатные CLI.

Модель сама выбирает инструменты и завершение; фиксированной цепочки задач нет.
"""
from __future__ import annotations

import inspect
import json
from types import SimpleNamespace
from typing import get_type_hints

from uchenik.provider_errors import ProviderError


def function_models(tools):
    """Аргументы тех же LearningTools проверяются Pydantic, не eval/exec модели."""
    from pydantic import ConfigDict, create_model
    result = {}
    for tool in tools.sdk_tools():
        schema = tool.to_dict()
        name = schema['name']
        fn = getattr(tools, name)
        hints = get_type_hints(fn)
        fields = {key: (hints[key], parameter.default if parameter.default is not inspect.Parameter.empty else ...)
                  for key, parameter in inspect.signature(fn).parameters.items()}
        model = create_model(name + '_arguments', __config__=ConfigDict(extra='forbid', strict=True), **fields)
        result[name] = (fn, model, schema.get('description', ''))
    return result


def _envelope(messages, schemas):
    # В финансовый validator входят ВСЕ инструменты/аргументы и вложенные кадры.
    # Результаты instrument calls с изображениями остаются в допустимом data URL.
    images = []
    for message in messages:
        content = message.get('content')
        for part in content if isinstance(content, list) else []:
            if part.get('type') == 'image_url':
                images.append(part)
    text = json.dumps({'messages': messages, 'tools': schemas}, ensure_ascii=False)
    return [{'role': 'user', 'content': [{'type': 'text', 'text': text}, *images] if images else text}]


def run_connected(route, messages, tools, authorized, *, purpose, state=None):
    if route['provider'] == 'subscription-cli':
        from uchenik.agent_cli import run_cli
        return run_cli(route, messages, tools, authorized, purpose=purpose, state=state)
    from uchenik import model_policy as policy
    from uchenik.settings import load_provider_route, read_provider_key
    from uchenik.provider_errors import safe_transport_diagnostic
    from openai import OpenAI, pydantic_function_tool
    import httpx
    import logging
    import os
    if os.environ.get('OPENAI_LOG') or any(logging.getLogger(n).isEnabledFor(logging.DEBUG) for n in ('openai', 'httpx', 'httpcore')):
        raise policy.ModelStartDenied('unsafe_sdk_environment')
    functions = function_models(tools)
    schemas = [pydantic_function_tool(model, name=name, description=description)
               for name, (_, model, description) in functions.items()]
    from uchenik.paths import ui_dir
    instruction = (ui_dir().parent / 'program/agent-instructions.md').read_text(encoding='utf-8')
    history = [{'role': 'system', 'content': instruction}, *messages]
    if route != load_provider_route():
        raise policy.ModelStartDenied('provider_route_mismatch')
    policy.validate_request(route, _envelope(history, schemas), purpose=purpose)
    authorized()
    key = read_provider_key(route)
    observed = {}
    def observe(response):
        observed['http_status'] = response.status_code
        kind = response.headers.get('content-type', '').split(';')[0]
        observed['response_kind'] = 'json' if kind == 'application/json' else 'other'
    state = state or SimpleNamespace(requests=0)
    seen = set()
    remaining = min(24, policy.status()['remaining_calls'])
    if remaining <= 0:
        raise policy.ModelStartDenied('call_limit_exhausted')
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=300, event_hooks={'response': [observe]}) as transport:
        with OpenAI(api_key=key, base_url=route['effective_base_url'], max_retries=0, timeout=300, http_client=transport) as client:
            for step in range(remaining):
                authorized()
                if route != load_provider_route():
                    raise policy.ModelStartDenied('provider_route_mismatch')
                calls_left = min(remaining - step, policy.status()['remaining_calls'])
                if calls_left <= 0:
                    raise policy.ModelStartDenied('call_limit_exhausted')
                final = calls_left == 1
                history.append({'role': 'user', 'content': f'Осталось разрешённых обращений: {calls_left}. '
                    + ('Верни итог без инструментов и назови незавершённое.' if final else 'Учитывай остаток при выборе шага.')})
                envelope = _envelope(history, schemas)
                operation = policy.reserve('dialogue.openai_complete', route['base_url'], route['model'],
                    envelope, purpose=purpose, provider_route=route)
                state.requests += 1
                from uchenik.dialogue import MODEL_CALLS
                MODEL_CALLS['count'] += 1
                try:
                    # SDK разбирает wire tool_calls; receipt сохраняется до проверки аргументов.
                    response = client.chat.completions.create(model=route['model'], messages=history,
                        tools=schemas, max_tokens=operation['max_output_tokens'], parallel_tool_calls=False,
                        **({'tool_choice': 'none'} if final else {}))
                    known = policy.receipt(operation['id'], response)
                except Exception as exc:
                    policy.record_transport_failure(operation['id'], safe_transport_diagnostic(exc, observed))
                    failure = ProviderError(503, 'MODEL_OUTCOME_UNKNOWN', 'Исход запроса этого подключения неизвестен. Повтор не запускался. Можно выбрать независимое подключение.')
                    failure.dispatched = True
                    failure.usage_status = 'unknown'
                    raise failure from None
                if not known:
                    raise ProviderError(503, 'MODEL_USAGE_NOT_ACCEPTED', 'Расход этого подключения не подтверждён. Повтор не запускался.')
                authorized()
                if len(response.choices) != 1:
                    raise ValueError('Ожидался один ответ исполнителя.')
                choice = response.choices[0]
                message = choice.message
                if message.role != 'assistant' or getattr(message, 'refusal', None):
                    raise ValueError('Ответ исполнителя не принят; инструменты не запускались.')
                calls = message.tool_calls or []
                if choice.finish_reason == 'stop' and not calls:
                    from uchenik.provider_errors import completion_text
                    return completion_text(response), state
                if choice.finish_reason != 'tool_calls' or not calls or len(calls) > 16:
                    raise ValueError('Неполный ответ исполнителя; инструменты не запускались.')
                if final:
                    raise ValueError('Инструменты на последнем шаге не запускаются.')
                prepared = []
                for call in calls:
                    if call.type != 'function' or call.id in seen or call.function.name not in functions:
                        raise ValueError('Неизвестный инструмент или повтор его вызова.')
                    seen.add(call.id)
                    fn, model, _ = functions[call.function.name]
                    arguments = model.model_validate_json(call.function.arguments)
                    prepared.append((call, fn, arguments))
                history.append({'role': 'assistant', 'content': message.content,
                    'tool_calls': [call.model_dump(include={'id', 'type', 'function'}, exclude_none=True) for call in calls]})
                for call, fn, arguments in prepared:
                    authorized()
                    result = fn(**arguments.model_dump())
                    if isinstance(result, list):
                        # read_lesson_frame возвращает текст и встроенный кадр.
                        parts = []
                        for block in result:
                            if block.get('type') == 'image':
                                source = block['source']
                                parts.append({'type': 'image_url', 'image_url': {'url': 'data:' + source['media_type'] + ';base64,' + source['data'], 'detail': 'low'}})
                            elif block.get('type') == 'text':
                                parts.append(block)
                            else:
                                raise ValueError('Неподдерживаемые данные инструмента.')
                        # Chat Completions принимает изображение в user, не в tool.
                        history.append({'role': 'tool', 'tool_call_id': call.id, 'content': 'Кадр занятия приложен следующим сообщением.'})
                        history.append({'role': 'user', 'content': parts})
                    else:
                        history.append({'role': 'tool', 'tool_call_id': call.id, 'content': str(result)})
    raise ProviderError(409, 'AGENT_STEP_LIMIT', 'Достигнут разрешённый предел запросов за задачу. Автоматического продолжения нет.')
