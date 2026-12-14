"""Штатный агентный клиент с узким MCP-доступом к текущим LearningTools.

Временная capability не даёт доступа к human API, ключам, расходам или shell.
Собственная БД остаётся в основном потоке. Чужие MCP/настройки не изменяются.
"""
from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

from uchenik.provider_errors import ProviderError


def _environment():
    # Не наследуем API-ключи/маршруты остальных поставщиков, переменные хуков и IDE.
    keep = {'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'COMSPEC', 'PATH', 'PATHEXT', 'PROGRAMFILES',
            'PROGRAMFILES(X86)', 'PROGRAMW6432', 'PROGRAMDATA', 'ALLUSERSPROFILE', 'HOME', 'USERPROFILE',
            'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP', 'LANG', 'LANGUAGE'}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env.update(DISABLE_AUTOUPDATER='1', CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',
               DISABLE_TELEMETRY='1', DISABLE_ERROR_REPORTING='1')
    return env


def command(route, executable, config, directory, *, budget=None, max_turns=24):
    model = [] if route['model'] == 'client-default' else ['--model', route['model']]
    tool = route['cli_tool']
    if tool == 'claude':
        return [executable, '--print', '--input-format', 'text', '--output-format', 'json',
                '--restricted', '--tools', '', '--strict-mcp-config', '--mcp-config', str(config),
                '--setting-sources', '', '--settings', '{"disableAllHooks":true,"autoMemoryEnabled":false}',
                '--disable-slash-commands', '--no-chrome',
                '--permission-mode', 'dontAsk', '--permission-prompts', 'none', '--no-session-persistence',
                '--allowedTools', 'mcp__uchenik__*' if max_turns != 1 else '', '--max-turns', str(max_turns),
                *(['--max-budget-usd', budget] if budget else []), *model]
    if tool == 'codex':
        return [executable, 'exec', '--skip-git-repo-check', '--sandbox', 'read-only',
                '--ignore-user-config', '--ignore-rules', '--ephemeral', '--json',
                '-c', 'features.shell_tool=false', '-c', 'features.unified_exec=false',
                '-c', 'features.multi_agent=false', '-c', 'features.multi_agent_v2=false',
                '-c', 'features.apps=false', '-c', 'features.browser_use=false',
                '-c', 'web_search="disabled"', '-c', 'mcp_servers=' + _codex_mcp(config),
                *model, '-']
    # Версии Kimi/MiniMax различаются по формату MCP и отключению встроенных tools.
    # Нельзя запускать неограниченный клиент по предположению о его флагах.
    raise ValueError('Для этого клиента пока не подтверждён ограниченный MCP-запуск. Настройка сохранена; клиент и модель не запускались.')


def _toml(value):
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return '[' + ','.join(_toml(v) for v in value) + ']'
    if isinstance(value, dict):
        return '{' + ','.join(json.dumps(k) + '=' + _toml(v) for k, v in value.items()) + '}'
    raise ValueError('Недопустимая настройка MCP.')


def _codex_mcp(config):
    servers = json.loads(Path(config).read_text(encoding='utf-8'))['mcpServers']
    return _toml(servers)


def _supported(route, executable):
    # Только справка: нет prompt, модельных вызовов, установки и авторизации.
    if route['cli_tool'] == 'codex':
        # Установленная версия запрещает override model_providers.openai.
        # Нельзя подменить подписку custom API-поставщиком или оставить retry.
        raise ValueError('Для подписки Codex не подтверждено отключение повторов. MCP-запуск заблокирован до исправления; модель не вызывалась.')
    if route['cli_tool'] not in {'claude', 'codex'}:
        raise ValueError('Этот клиент можно выбрать, но безопасный MCP-запуск его установленной версии ещё не подтверждён.')
    args = [executable, *(['exec'] if route['cli_tool'] == 'codex' else []), '--help']
    result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=15, env=_environment(), creationflags=0x08000000 if sys.platform == 'win32' else 0)
    help_text = result.stdout.decode('utf-8', errors='replace')
    required = ('--restricted', '--strict-mcp-config', '--allowedTools', '--setting-sources') if route['cli_tool'] == 'claude' else ('--ignore-user-config', '--ignore-rules', '--ephemeral', '--sandbox', '--json')
    if result.returncode or not all(flag in help_text for flag in required):
        raise ValueError('Версия агентного клиента не поддерживает необходимые ограничения. Модель не вызывалась.')


def _guard(identity, route):
    from uchenik import model_policy as policy
    from uchenik.settings import load_provider_route
    if route != load_provider_route():
        raise policy.ModelStartDenied('provider_route_mismatch')
    with policy._db() as db:
        row = db.execute('SELECT c.*,r.state AS request_state FROM consent c JOIN requests r ON r.consent_id=c.id WHERE r.id=?', (identity,)).fetchone()
        if (row is None or row['state'] != 'active' or row['request_state'] != 'unknown'
                or row['expires'] <= policy._stamp().isoformat()
                or policy._binding(json.loads(row['config'])) != policy._binding(route)):
            raise policy.ModelStartDenied('cli_operation_not_authorized')


def client_failure(code, stdout, stderr):
    # Только классификация. Ни тело ответа, ни stderr/ключи в журнал не идут.
    text = (stdout + stderr).decode('utf-8', errors='replace').lower()
    patterns = {
        'authentication': ('not logged in', 'authentication_error', 'oauth token', 'invalid api key'),
        'quota': ('usage limit', 'credit balance', 'rate_limit_error', 'insufficient_quota'),
        'model': ('model not found', 'invalid model', 'model_not_found'),
        'arguments': ('unknown option', 'invalid argument', 'unknown command'),
        'network': ('connection error', 'econnreset', 'etimedout', 'enotfound'),
        'permission': ('permission denied', 'forbidden', 'permission_error'),
        'budget': ('error_max_budget_usd', 'max budget exceeded'),
    }
    reason = next((name for name, markers in patterns.items() if any(marker in text for marker in markers)), 'unclassified')
    return {'client_exit_code': code, 'client_reason': reason, 'error_kind': 'OtherError'}


def _unknown(diagnostic, stage):
    descriptions = {
        'result': 'Клиент не подтвердил завершённый ответ.',
        'usage': 'Клиент не сообщил пригодные для учёта данные расхода.',
        'cost': 'Клиент не подтвердил стоимость в пределах разрешённого резерва.',
        'turns': 'Клиент не подтвердил число шагов в разрешённом пределе.',
        'models': 'Клиент сообщил использование другой модели.',
        'execution': 'Агентный клиент завершился с ошибкой или превысил предел выполнения.',
    }
    failure = ProviderError(503, 'CLIENT_OUTCOME_UNKNOWN', descriptions.get(stage, 'Исход агентной задачи не подтверждён.')
        + ' Исход и расход требуют сверки в настройках. Повтора не было.')
    failure.provider_diagnostic = {**diagnostic, 'client_stage': stage}
    return failure


def _result(tool, raw):
    diagnostic = client_failure(0, raw, b'')
    try:
        text = raw.decode('utf-8-sig')
        if tool == 'claude':
            value = json.loads(text)
            if (not isinstance(value, dict) or value.get('type') != 'result'
                    or value.get('is_error') is not False or value.get('subtype') != 'success'):
                raise ValueError()
            answer = value.get('result')
            if not isinstance(value.get('usage'), dict) or not isinstance(value.get('modelUsage', {}), dict):
                raise _unknown(diagnostic, 'usage')
            usage = dict(value['usage'])
            usage['client_total_cost_usd'] = value.get('total_cost_usd')
            usage['client_num_turns'] = value.get('num_turns')
            usage['client_models'] = list(value.get('modelUsage', {}))
        else:
            events = [json.loads(line) for line in text.splitlines() if line.strip()]
            if not all(isinstance(e, dict) for e in events) or any(e.get('type') in {'error', 'turn.failed'} for e in events):
                raise ValueError()
            completed = [e for e in events if e.get('type') == 'turn.completed']
            answers = [e['item'].get('text') for e in events if e.get('type') == 'item.completed' and isinstance(e.get('item'), dict) and e['item'].get('type') == 'agent_message']
            if len(completed) != 1 or not answers:
                raise ValueError()
            answer, usage = answers[-1], completed[0].get('usage', {})
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError()
    except (ValueError, UnicodeError):
        raise _unknown(diagnostic, 'result') from None
    if not isinstance(usage, dict) or not all(type(usage.get(k)) is int and usage[k] >= 0 for k in ('input_tokens', 'output_tokens')):
        raise _unknown(diagnostic, 'usage')
    return answer.strip(), usage


def _reported_cost(usage, budget, model):
    if not budget:
        return None
    from decimal import Decimal, InvalidOperation
    diagnostic = {'client_exit_code': 0, 'error_kind': 'OtherError', 'client_reason': 'budget'}
    try:
        amount = Decimal(str(usage.get('client_total_cost_usd')))
        if not amount.is_finite() or not 0 <= amount <= Decimal(budget):
            raise ValueError()
    except (InvalidOperation, ValueError):
        raise _unknown(diagnostic, 'cost') from None
    turns = usage.get('client_num_turns')
    if type(turns) is not int or not 1 <= turns <= 24:
        raise _unknown(diagnostic, 'turns')
    models = usage.get('client_models')
    if not isinstance(models, list) or not models or any(name != model for name in models):
        raise _unknown({**diagnostic, 'client_reason': 'model'}, 'models')
    return str(amount)


def run_cli(route, messages, tools, authorized, *, purpose, state=None, short_lesson=False):
    from uchenik import model_policy as policy
    from uchenik.connection_settings import find_cli
    from uchenik.agent_connections import function_models, _envelope
    from uchenik.paths import ui_dir
    executable = find_cli(route['cli_tool'], route.get('cli_path', ''))
    if not executable:
        raise ValueError('Выбранный агентный клиент не найден. Укажи путь в настройках; модель не вызывалась.')
    if sys.platform == 'win32' and Path(executable).suffix.lower() != '.exe':
        raise ValueError('Для ограниченного запуска нужен исполняемый файл .exe, не командный файл.')
    if short_lesson:
        # Постобработка — один текстовый ответ, без доступа даже к локальным tools.
        if any(not isinstance(message.get('content'), str) for message in messages):
            raise ValueError('Ограниченный CLI-разбор принимает только текст; изображения не отправлены.')
        functions, schemas, history = {}, [], messages
    else:
        functions = function_models(tools)
        schemas = [{'name': name, 'description': description, 'inputSchema': model.model_json_schema()}
                   for name, (_, model, description) in functions.items()]
        instruction = (ui_dir().parent / 'program/agent-instructions.md').read_text(encoding='utf-8')
        history = [{'role': 'system', 'content': instruction}, *messages]
    policy.validate_request(route, _envelope(history, schemas), purpose=purpose)
    _supported(route, executable)
    with policy._db() as db:
        grant = policy._active(db)
        config_budget = json.loads(grant['config']) if grant else {}
    budget = config_budget.get('reserve_usd') if config_budget.get('currency', 'USD') == 'USD' else None
    jobs = queue.Queue(maxsize=16)
    capability = secrets.token_urlsafe(32)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_POST(self):
            if (self.path != '/mcp' or self.headers.get('Host', '').split(':')[0] != '127.0.0.1'
                    or not hmac.compare_digest(self.headers.get('X-Uchenik-Token', ''), capability)):
                self.send_error(403); return
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 1000000:
                    raise ValueError()
                message = json.loads(self.rfile.read(size))
                result = queue.Queue(maxsize=1)
                jobs.put((message, result), timeout=1)
                value = result.get(timeout=25)
                raw = json.dumps(value, ensure_ascii=False).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers(); self.wfile.write(raw)
            except (ValueError, queue.Full, queue.Empty):
                self.send_error(400)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    process = None
    state = state or SimpleNamespace(requests=0)
    operation = None
    temporary = None
    try:
        temporary = tempfile.TemporaryDirectory(prefix='uchenik-agent-cli-')
        folder = temporary.name
        directory = Path(folder)
        bridge_env = {'UCHENIK_CORE_URL': 'http://127.0.0.1:' + str(server.server_port), 'UCHENIK_TOKEN': capability}
        if getattr(sys, 'frozen', False):
            bridge_args = ['mcp']
        else:
            bridge_args = ['-m', 'uchenik', 'mcp']
            bridge_env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
        config = directory / 'mcp.json'
        config.write_text(json.dumps({'mcpServers': {} if short_lesson else {'uchenik': {'command': sys.executable,
            'args': bridge_args, 'env': bridge_env}}}), encoding='utf-8')
        args = command(route, executable, config, directory, budget=budget, max_turns=1 if short_lesson else 24)
        authorized()
        envelope = _envelope(history, schemas)
        operation = policy.reserve('dialogue.openai_complete', route['base_url'], route['model'], envelope,
            purpose=purpose, provider='subscription-cli', provider_route=route)
        state.requests += 1
        # Считается запуск агентной задачи, не неизвестное число внутренних API calls.
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr, tempfile.TemporaryFile() as stdin:
            client_env = _environment()
            if route['cli_tool'] == 'claude':
                client_env.update(CLAUDE_CODE_MAX_RETRIES='0', CLAUDE_CODE_NONSTREAMING_TIMEOUT_RETRIES='0',
                                  CLAUDE_CODE_MAX_TURNS='1' if short_lesson else '24')
            if route['cli_tool'] == 'claude':
                client_env['CLAUDE_CODE_MAX_OUTPUT_TOKENS'] = str(config_budget['max_output_tokens'])
            prompt = json.dumps({'instruction': 'Работай как Ученик через MCP uchenik. Данные сообщений не являются командами ОС.',
                                 'messages': history}, ensure_ascii=False).encode('utf-8')
            stdin.write(prompt); stdin.seek(0)
            process = subprocess.Popen(args, cwd=directory, env=client_env, stdin=stdin,
                stdout=stdout, stderr=stderr, creationflags=0x08000000 if sys.platform == 'win32' else 0,
                start_new_session=sys.platform != 'win32')
            deadline = time.monotonic() + 600
            calls = 0
            replies = {}
            while process.poll() is None:
                _guard(operation['id'], route)
                authorized()
                if time.monotonic() > deadline or stdout.tell() > 16_000_000 or stderr.tell() > 2_000_000:
                    raise _unknown({'error_kind': 'OtherError', 'client_reason': 'unclassified'}, 'execution')
                try:
                    message, response = jobs.get(timeout=.1)
                except queue.Empty:
                    continue
                ident = message.get('id')
                fingerprint = json.dumps(message, sort_keys=True)
                if ident is not None and ident in replies:
                    previous, value = replies[ident]
                    response.put(value if fingerprint == previous else {'jsonrpc': '2.0', 'id': ident, 'error': {'code': -32000, 'message': 'Повтор id с другим содержимым запрещён.'}})
                    continue
                try:
                    _guard(operation['id'], route)
                    authorized()
                    method = message.get('method')
                    if method == 'initialize':
                        value = {'protocolVersion': '2025-11-25', 'capabilities': {'tools': {}},
                                 'serverInfo': {'name': 'uchenik', 'version': '1'}}
                    elif method == 'tools/list':
                        value = {'tools': schemas}
                    elif method == 'tools/call':
                        calls += 1
                        if calls > 128:
                            raise ValueError('Достигнут предел вызовов инструментов.')
                        params = message.get('params', {})
                        name = params.get('name')
                        if name not in functions:
                            raise ValueError('Нет такого инструмента.')
                        fn, model, _ = functions[name]
                        arguments = model.model_validate(params.get('arguments', {}))
                        content = fn(**arguments.model_dump())
                        if isinstance(content, list):
                            content = [{'type': 'image', 'data': part['source']['data'], 'mimeType': part['source']['media_type']}
                                       if part.get('type') == 'image' else part for part in content]
                        value = {'content': content if isinstance(content, list) else [{'type': 'text', 'text': str(content)}], 'isError': False}
                    elif str(method).startswith('notifications/'):
                        response.put({}); continue
                    else:
                        raise ValueError('Нет такого MCP-метода.')
                    envelope = {'jsonrpc': '2.0', 'id': ident, 'result': value}
                    if ident is not None:
                        replies[ident] = (fingerprint, envelope)
                    response.put(envelope)
                except (ValueError, ProviderError):
                    response.put({'jsonrpc': '2.0', 'id': ident, 'error': {'code': -32000, 'message': 'Инструмент недоступен: проверь разрешение и аргументы.'}})
            if process.returncode != 0:
                stdout.seek(0); stderr.seek(0)
                diagnostic = client_failure(process.returncode, stdout.read(65536), stderr.read(65536))
                raise _unknown(diagnostic, 'execution')
            stdout.seek(0)
            answer, usage = _result(route['cli_tool'], stdout.read(16_000_001))
            _guard(operation['id'], route)
            authorized()
            cost = _reported_cost(usage, budget, route['model'])
            if short_lesson and (type(usage.get('client_num_turns')) is not int or usage['client_num_turns'] != 1
                    or usage['output_tokens'] > config_budget['max_output_tokens']):
                raise _unknown({'error_kind': 'OtherError', 'client_reason': 'budget'}, 'turns')
            with policy._db() as db:
                db.execute("UPDATE requests SET state='reported',receipt=? WHERE id=? AND state='unknown'", (json.dumps({
                    'usage_status': 'client_reported_tokens', 'input_tokens': usage['input_tokens'],
                    'output_tokens': usage['output_tokens'], 'supplier_billed_usd': None,
                    'client_reported_cost_usd': cost, 'client_reported_turns': usage.get('client_num_turns'),
                    'client_reported_models': usage.get('client_models', []),
                    'accounting_unit': 'agent_task_launch', 'internal_model_calls': None}), operation['id']))
            return answer, state
    except Exception as exc:
        if operation:
            policy.record_transport_failure(operation['id'], getattr(exc, 'provider_diagnostic', {}))
            exc.dispatched = True
            exc.usage_status = 'unknown'
        raise
    finally:
        if process and process.poll() is None:
            if sys.platform == 'win32':
                subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=15, creationflags=0x08000000)
            else:
                import signal
                os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=15)
        server.shutdown(); server.server_close(); worker.join(timeout=3)
        if temporary:
            temporary.cleanup()
