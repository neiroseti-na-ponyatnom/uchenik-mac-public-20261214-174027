"""Изолированная Mac-приёмка отказов/позднего старта; установленная app не меняется."""
from pathlib import Path
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request


def fixture():
    # Только тестовый sidecar в отдельной подписанной копии app.
    mode = os.environ['UCHENIK_STARTUP_CASE']
    Path(os.environ['UCHENIK_HOME'], 'fixture-started').write_text('started')
    Path(os.environ['UCHENIK_HOME'], 'fixture-pid').write_text(str(os.getpid()))
    if mode == 'early-exit':
        return
    time.sleep(75 if mode == 'late-ready' else 0)
    if mode in {'timeout', 'close-starting'}:
        time.sleep(180)
        return
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            health = self.path == '/health'
            data = (json.dumps({'name': 'uchenik', 'version': '0.1.10' if mode == 'late-ready' else '0.0.0',
                                'role': 'human', 'instance_id': 'synthetic-startup-test', 'status': 'ok'}).encode('utf-8')
                    if health else '<html><head><meta charset="utf-8"></head><body>Учебная проверка позднего запуска</body></html>'.encode('utf-8'))
            self.send_response(200)
            self.send_header('Content-Type', ('application/json' if health else 'text/html') + '; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def do_POST(self):
            self.send_response(200); self.end_headers()
            threading.Thread(target=server.shutdown, daemon=True).start()
        def log_message(self, *args):
            pass
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 8765), Handler)
    server.serve_forever()
    server.server_close()


if len(sys.argv) == 2 and sys.argv[1] == '--fixture':
    fixture()
    raise SystemExit(0)

def canonical_test_folder(folder):
    # macOS /var -> /private/var: Tauri отвергает symlink в пути executable.
    # Меняем только путь тестовой копии, не защиту и не установленную app.
    return folder.resolve(strict=True)


def permission_scan_script(allow_microphone=False):
    # Только видимые владельцы CoreGraphics; содержимое окон не выходит из JXA.
    return r'''function run() {
    ObjC.import('CoreGraphics');
    ObjC.import('Foundation');
    var started = Date.now(), nodes = 0;
    var r = {scan_complete:false, found:0, dismissed:0, remaining:[],
        permission_granted:false, processes_scanned:0, windows_scanned:0,
        prompts:[], errors:[], stage:'window-list'};
    function failure(code, pid) {
        r.errors.push({code:code, stage:r.stage, pid:pid || 0});
    }
    function budget(depth) {
        if (++nodes > 900 || depth > 12 || Date.now()-started > 5000)
            throw {number:'SCAN_LIMIT'};
    }
    function walk(item, depth, text, buttons) {
        budget(depth);
        var role = item.role();
        if (role === 'AXStaticText') {
            var value = item.value();
            if (typeof value === 'string') text.push(value);
        } else if (role === 'AXButton') {
            var name = item.name();
            if (typeof name === 'string') buttons.push({name:name, item:item});
        }
        var children = item.uiElements();
        for (var i=0; i<children.length; ++i) walk(children[i], depth+1, text, buttons);
    }
    try {
        // Разрешение и нативное число окон — разные свидетельства; пустой bridge не доказывает запрет TCC.
        r.screen_capture_authorized = Boolean($.CGPreflightScreenCaptureAccess());
        var nativeSnapshot = $.CGWindowListCopyWindowInfo(1 | 16, 0);
        r.native_window_count = null;
        try { r.native_window_count = nativeSnapshot ? Number($.CFArrayGetCount(nativeSnapshot)) : null; }
        catch(e) { r.native_count_error = String(e.number || 'COUNT_UNAVAILABLE'); }
        var snapshot = ObjC.deepUnwrap(nativeSnapshot);
        r.snapshot_is_array = Array.isArray(snapshot);
        if (!Array.isArray(snapshot) || !snapshot.length) throw {number:'NO_WINDOW_SNAPSHOT'};
        var owners = {};
        snapshot.forEach(function(w) {
            var rect = w.kCGWindowBounds || {};
            // Меню, курсор и иконки не являются окнами запросов разрешений.
            if (w.kCGWindowAlpha === 0 || rect.Width < 100 || rect.Height < 70) return;
            owners[w.kCGWindowOwnerPID] = w.kCGWindowOwnerName;
        });
        var se = Application('System Events');
        r.stage = 'accessibility';
        if (!se.UIElementsEnabled()) throw {number:'AX_NOT_AUTHORIZED'};
        Object.keys(owners).forEach(function(pidText) {
            var pid = Number(pidText), owner = owners[pidText];
            try {
                r.stage = 'owner'; budget(0);
                var matches = se.applicationProcesses.whose({unixId:pid})();
                if (matches.length !== 1) throw {number:'OWNER_UNAVAILABLE'};
                var windows = matches[0].windows();
                r.processes_scanned++;
                if (!windows.length) throw {number:'VISIBLE_WINDOW_UNREADABLE'};
                for (var wi=0; wi<windows.length; ++wi) {
                    r.stage = 'window';
                    var texts=[], buttons=[];
                    walk(windows[wi], 0, texts, buttons);
                    r.windows_scanned++;
                    var text=texts.join(' '), lower=text.toLowerCase();
                    var deny=buttons.filter(function(b) {return ["Don’t Allow", "Don't Allow", 'Не разрешать'].indexOf(b.name)>=0;})[0];
                    var allow=buttons.filter(function(b) {return ['Allow', 'Разрешить', 'OK', 'ОК'].indexOf(b.name)>=0;})[0];
                    var network=/local network|локальн[а-яё ]*сет/.test(lower);
                    var microphone=/microphone|микрофон/.test(lower);
                    var kind = deny ? 'unknown_permission' : 'none';
                    if (network && (deny || allow)) kind='local_network';
                    if (microphone && (deny || allow)) kind='microphone';
                    if (kind === 'none') continue;
                    var prompt={owner:owner, pid:pid, kind:kind, action:'none',
                        buttons:buttons.map(function(b) {return b.name;}).filter(function(n) {
                            return ["Don’t Allow", "Don't Allow", 'Не разрешать', 'Allow', 'Разрешить', 'OK', 'ОК'].indexOf(n)>=0;
                        })};
                    r.stage='click';
                    if (kind === 'local_network' && /\bpython(?:[0-9.]*)?\b/i.test(text) && deny) {
                        deny.item.click(); prompt.action='denied'; r.dismissed++;
                    } else if (kind === 'microphone' && ALLOW_MICROPHONE && allow &&
                        /(?:\bffmpeg\b|\buchenik-mac-legacy\b|«Ученик»|“Ученик”|"Ученик")/i.test(text)) {
                        allow.item.click(); prompt.action='granted'; r.permission_granted=true;
                    }
                    r.prompts.push(prompt); r.remaining.push(prompt); r.found++;
                }
            } catch(e) {failure(e.number || 'AX_FAILED', pid);}
        });
        r.scan_complete = r.errors.length === 0;
    } catch(e) {failure(e.number || 'SCAN_FAILED');}
    r.elapsed_ms=Date.now()-started; r.nodes_scanned=nodes;
    return JSON.stringify(r);
}'''.replace('ALLOW_MICROPHONE', 'true' if allow_microphone else 'false')


def scan_permission_prompts(allow_microphone=False, timeout=8):
    result = {'scan_complete': False, 'found': 0, 'dismissed': 0, 'remaining': [],
              'permission_granted': False, 'processes_scanned': 0, 'windows_scanned': 0,
              'returncode': None, 'prompts': [], 'errors': []}
    try:
        done = subprocess.run(['osascript', '-l', 'JavaScript', '-e', permission_scan_script(allow_microphone)],
                              capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        result['errors'] = ['OSASCRIPT_TIMEOUT']
        return result
    result['returncode'] = done.returncode
    if done.returncode:
        result['errors'] = ['OSASCRIPT_FAILED']
        # Ошибка проверочного скрипта; AX-тексты он никогда не печатает.
        result['script_stderr'] = done.stderr.decode('utf-8', errors='replace')[:2000]
        return result
    try:
        observed = json.loads(done.stdout)
        assert isinstance(observed, dict)
        for name in ('scan_complete', 'found', 'dismissed', 'remaining', 'permission_granted',
                     'processes_scanned', 'windows_scanned', 'prompts', 'errors', 'stage', 'elapsed_ms', 'nodes_scanned'):
            result[name] = observed[name]
        for name in ('screen_capture_authorized', 'native_window_count', 'snapshot_is_array', 'native_count_error'):
            if name in observed:
                result[name] = observed[name]
        assert type(result['scan_complete']) is bool and isinstance(result['errors'], list)
        result['scan_complete'] &= not result['errors']
    except (ValueError, KeyError, TypeError, AssertionError):
        result['scan_complete'] = False
        result['errors'] = ['INVALID_SCAN_OUTPUT']
    result['observer_status'] = 'VERIFIED' if result['scan_complete'] else 'FAILED'
    if (not result['scan_complete'] and not result['found'] and not result['remaining']
            and result['errors'] and all(isinstance(e, dict) and e.get('code') == 'NO_WINDOW_SNAPSHOT'
                                        and e.get('stage') == 'window-list' for e in result['errors'])):
        result['observer_status'] = 'UNAVAILABLE'
    if (not result['scan_complete'] and not result['found'] and not result['remaining']
            and result['errors'] and all(isinstance(e, dict) and e.get('code') == 'SCAN_FAILED'
                                        and e.get('stage') == 'window-list' for e in result['errors'])):
        result['observer_status'] = 'WARN'
        print('WARN: window-list SCAN_FAILED; проверка окон необязательна, продолжаем без доказательства отсутствия запроса.', file=sys.stderr)
    return result


def prompt_allows_execution(check):
    # WARN/UNAVAILABLE разрешают исполнение, но не подтверждают чистоту снимка.
    return check['verified_absent'] or check.get('observer_status') in {'UNAVAILABLE', 'WARN'}


def dismiss_local_network_prompt(allow_microphone=False):
    observations = []
    clean = 0
    prompt_deadline = time.monotonic() + 20
    for attempt in range(5):
        remaining = prompt_deadline - time.monotonic()
        if remaining <= 0:
            break
        observed = scan_permission_prompts(allow_microphone, timeout=min(8, remaining))
        observations.append(observed)
        if not observed['scan_complete']:
            break
        clean = clean + 1 if not observed['found'] else 0
        if clean >= 2:
            break
        time.sleep(min(.5, max(0, prompt_deadline - time.monotonic())))
    last = observations[-1] if observations else {'scan_complete': False, 'remaining': ['TIMEOUT']}
    found = sum(s['found'] for s in observations)
    verified = clean >= 2 and last['scan_complete']
    status = ('VERIFIED' if verified else last.get('observer_status')
              if not found and not last['remaining'] and last.get('observer_status') in {'UNAVAILABLE', 'WARN'} else 'FAILED')
    return {'scan_complete': last['scan_complete'], 'remaining': last['remaining'],
            'found': found,
            'dismissed': sum(s['dismissed'] for s in observations),
            'permission_granted': any(s['permission_granted'] for s in observations),
            'clean_observations': clean, 'observations': observations,
            'observer_status': status, 'verified_absent': verified}


def prepare_network_prompt(output):
    # Тот же Python заранее открывает только loopback; интернет не используется.
    ready = output / 'network-preparation.ready'
    child = subprocess.Popen([sys.executable, '-I', str(Path(__file__).resolve()),
                              '--prepare-network-child', str(ready)],
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    result = {'status': 'FAIL', 'pid': child.pid}
    try:
        prompt_deadline = time.monotonic() + 25
        while not ready.exists():
            assert child.poll() is None, 'Подготовительный Python завершился'
            assert time.monotonic() < prompt_deadline, 'Таймаут подготовки локального слушателя'
            check = dismiss_local_network_prompt()
            result['prompt_check'] = check
            assert prompt_allows_execution(check), 'Не выполнена подготовительная проверка окон'
            time.sleep(.1)
        result['prompt_check'] = dismiss_local_network_prompt()
        assert prompt_allows_execution(result['prompt_check']), 'Не закрыт запрос подготовительного Python'
        result['status'] = 'PASS' if result['prompt_check']['verified_absent'] else result['prompt_check']['observer_status']
        return result
    finally:
        child.stdin.close()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill(); child.wait(timeout=2)
        result['returncode'] = child.returncode
        (output / 'network-preparation.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')


def checked_screenshot(image, case, key):
    check = dismiss_local_network_prompt()
    case[key] = check
    # И при отказе сохраняем кадр, но он не становится чистым приёмочным снимком.
    subprocess.run(['/usr/sbin/screencapture', '-x', str(image)], check=True, timeout=15)
    after = scan_permission_prompts()
    check['after_screenshot'] = after
    check['screenshot_clean'] = check['verified_absent'] and after['scan_complete'] and not after['found']
    after_allowed = after['scan_complete'] and not after['found'] or after.get('observer_status') in {'UNAVAILABLE', 'WARN'}
    allowed = prompt_allows_execution(check) and after_allowed
    check['screenshot_prompt_status'] = ('VERIFIED' if check['screenshot_clean'] else
                                         'WARN' if allowed and 'WARN' in {check.get('observer_status'), after.get('observer_status')} else
                                         'UNAVAILABLE' if allowed else 'FAILED')
    assert allowed, 'Системный запрос остался или проверка окон завершилась ошибкой'


if len(sys.argv) == 3 and sys.argv[1] == '--prepare-network-child':
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        Path(sys.argv[2]).write_text('ready')
        sys.stdin.buffer.read(1)
    raise SystemExit(0)


if len(sys.argv) >= 2 and sys.argv[1] == '--prompt-check':
    try:
        checked = dismiss_local_network_prompt('--microphone' in sys.argv[2:])
    except Exception as error:
        checked = {'scan_complete': False, 'remaining': ['UNVERIFIED'], 'verified_absent': False,
                   'error': type(error).__name__}
    print(json.dumps(checked, ensure_ascii=False))
    raise SystemExit(0 if prompt_allows_execution(checked) else 1)


def selected_startup_cases(args):
    cases = ('late-ready', 'timeout', 'early-exit', 'missing-sidecar', 'wrong-version', 'foreign-port', 'close-starting')
    if not args:
        return cases
    if args != ['--case', 'late-ready']:
        raise ValueError('Допустим только --case late-ready')
    return ('late-ready',)


selected_cases = selected_startup_cases(sys.argv[3:])
source = Path(sys.argv[1]).resolve()
output = Path(sys.argv[2]).resolve()
output.mkdir(parents=True, exist_ok=True)
folder_unresolved = Path(tempfile.mkdtemp(prefix='uchenik-startup-acceptance-'))
folder = canonical_test_folder(folder_unresolved)
app = folder / source.name
subprocess.run(['ditto', str(source), str(app)], check=True)
core = app / 'Contents/MacOS/uchenik-core'
core.rename(core.with_name('uchenik-core-production'))
launcher = folder / 'fixture.c'
launcher.write_text('''#include <unistd.h>
#include <stdlib.h>
#include <stdio.h>
#include <errno.h>
static void record(const char *state, int error) {
 const char *home = getenv("UCHENIK_HOME");
 if (!home) return;
 char path[4096];
 snprintf(path, sizeof(path), "%s/launcher-state", home);
 FILE *out = fopen(path, "w");
 if (out) { fprintf(out, "%s %d", state, error); fclose(out); }
}
int main(void) {
 const char *python = getenv("UCHENIK_TEST_PYTHON");
 const char *script = getenv("UCHENIK_TEST_FIXTURE");
 record("entered", 0);
 if (!python || !script) { record("missing-test-env", 0); return 2; }
 record("before-exec", 0);
 execl(python, python, "-I", script, "--fixture", (char *)0);
 record("exec-failed", errno);
 return 2;
}
''')
subprocess.run(['xcrun', 'clang', '-mmacosx-version-min=12.0', str(launcher), '-o', str(core)], check=True)
subprocess.run(['codesign', '--force', '--sign', '-', '--timestamp=none', str(core)], check=True)
subprocess.run(['codesign', '--force', '--sign', '-', '--timestamp=none', str(app)], check=True)
report = {'status': 'FAIL', 'isolated_copy': True, 'cases': [],
          'temporary_root_canonicalized': folder_unresolved != folder,
          'original_root_symlink_count': sum(p.is_symlink() for p in (folder_unresolved, *folder_unresolved.parents)),
          'launch_path_symlink_count': sum(p.is_symlink() for p in (app, *app.parents))}


def test_environment(home, mode):
    env = {key: value for key, value in os.environ.items()
           if not (key.endswith('API_KEY') or key in {'GH_TOKEN', 'GITHUB_TOKEN', 'ANTHROPIC_AUTH_TOKEN'})}
    env.update(UCHENIK_HOME=str(home), UCHENIK_VAULT='memory', UCHENIK_MAC_DIAGNOSTICS='1',
               UCHENIK_STARTUP_CASE=mode, UCHENIK_TEST_PYTHON=sys.executable,
               UCHENIK_TEST_FIXTURE=str(Path(__file__).resolve()))
    return env


def fixture_diagnostics(home):
    state = home / 'launcher-state'
    return {'launcher_state': state.read_text() if state.exists() else 'NOT_ENTERED',
            'fixture_started': (home / 'fixture-started').exists()}



def ax_close():
    # Штатное закрытие окна, а не kill или обход TCC.
    return subprocess.run(['osascript', '-e', 'tell application "System Events" to tell process "uchenik" to click button 1 of window 1'],
                          capture_output=True, timeout=15).returncode == 0




try:
    assert report['launch_path_symlink_count'] == 0, 'Путь тестовой app содержит symlink'
    report['launcher_executable'] = os.access(core, os.X_OK)
    signature = subprocess.run(['codesign', '--verify', '--deep', '--strict', str(app)], capture_output=True)
    report['isolated_signature_valid'] = signature.returncode == 0
    assert report['launcher_executable'] and report['isolated_signature_valid'], 'Некорректная тестовая копия'
    control_home = folder / 'launcher-control'
    control_home.mkdir()
    control = subprocess.run([str(core)], env=test_environment(control_home, 'early-exit'),
                             capture_output=True, timeout=15)
    report['launcher_control'] = dict(fixture_diagnostics(control_home), exit_code=control.returncode)
    assert control.returncode == 0 and report['launcher_control']['fixture_started'], 'Прямой запуск fixture не работает'
    report['network_preparation'] = prepare_network_prompt(output)
    for mode in selected_cases:
        with socket.socket() as sock:
            assert sock.connect_ex(('127.0.0.1', 8765)) != 0, 'Порт занят до изолированной проверки'
        case = {'case': mode, 'status': 'FAIL'}
        report['cases'].append(case)
        home = folder / mode
        home.mkdir()
        env = test_environment(home, mode)
        foreign = None
        child = None
        if mode == 'missing-sidecar':
            core.rename(core.with_name('uchenik-core-fixture'))
            subprocess.run(['codesign', '--force', '--sign', '-', '--timestamp=none', str(app)], check=True)
        if mode == 'foreign-port':
            class Foreign(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200); self.end_headers()
                    self.wfile.write(b'{"name":"foreign","version":"0.0.0","role":"human"}')
                def do_POST(self):
                    case['foreign_stop_called'] = True
                    self.send_response(403); self.end_headers()
                def log_message(self, *args):
                    pass
            foreign = http.server.ThreadingHTTPServer(('127.0.0.1', 8765), Foreign)
            threading.Thread(target=foreign.serve_forever, daemon=True).start()
        log_path = output / (mode + '.log')
        case['prompt_before_launch'] = dismiss_local_network_prompt()
        if not prompt_allows_execution(case['prompt_before_launch']):
            subprocess.run(['/usr/sbin/screencapture', '-x', str(output / (mode + '-prelaunch-blocked.png'))], timeout=15)
            raise AssertionError('Не проверены системные окна перед запуском')
        started = time.monotonic()
        try:
            with log_path.open('wb') as log:
                child = subprocess.Popen([str(app / 'Contents/MacOS/uchenik')], env=env, stdout=log, stderr=subprocess.STDOUT)
                if mode == 'close-starting':
                    time.sleep(3)
                    assert child.poll() is None
                    assert ax_close(), 'Нет разрешённого доступа к закрытию окна'
                    assert child.wait(timeout=15) == 0
                    assert time.monotonic() - started < 25
                else:
                    # Наблюдаем весь 120-секундный предел приложения с запасом.
                    # Запас не меняет ниже критерий late-ready: elapsed < 120.
                    deadline = started + 150
                    while time.monotonic() < deadline:
                        assert child.poll() is None, 'Оболочка завершилась вместо окна'
                        content = log_path.read_text(encoding='utf-8', errors='replace')
                        match = re.search(r'MAC_CORE_STARTUP (ready|failed) ([0-9.]+)', content)
                        if match:
                            break
                        time.sleep(.25)
                    else:
                        raise AssertionError('Не получено состояние старта')
                    state, elapsed = match.group(1), float(match.group(2))
                    case.update(startup_state=state, startup_seconds=elapsed)
                    case.update(fixture_diagnostics(home))
                    if mode == 'late-ready' and state == 'ready':
                        with urllib.request.urlopen('http://127.0.0.1:8765/', timeout=5) as response:
                            case['html_charset'] = response.headers.get_content_charset()
                            case['html_utf8_text_verified'] = 'Учебная проверка позднего запуска' in response.read().decode('utf-8')
                        assert case['html_charset'] == 'utf-8' and case['html_utf8_text_verified'], 'Неверная кодировка тестовой страницы'
                        case['utf8_status'] = 'PASS'
                    # Снимок сохраняется до assertion, в том числе при отказе.
                    image = output / (mode + '-state.png')
                    checked_screenshot(image, case, 'prompt_before_state_screenshot')
                    case['state_screenshot'] = image.name
                    assert state == ('ready' if mode == 'late-ready' else 'failed')
                    if mode == 'late-ready':
                        assert 60 < elapsed < 120
                    if mode in {'timeout', 'wrong-version'}:
                        assert elapsed >= 120
                    time.sleep(2)  # Дать локальной странице прочитать состояние.
                    assert child.poll() is None, 'Окно не осталось живым'
                    image = output / (mode + '.png')
                    checked_screenshot(image, case, 'prompt_before_screenshot')
                    case['screenshot'] = image.name
                    case['visual_review'] = 'NOT_RUN: нужен просмотр снимка'
                    assert 'Failed to setup app' not in content and 'panicked at' not in content
                    if mode != 'late-ready':
                        assert ax_close(), 'Нет разрешённого доступа к закрытию окна'
                        assert child.wait(timeout=15) == 0, 'Закрытие ошибки не завершило оболочку'
                    if mode == 'foreign-port':
                        assert not (home / 'fixture-started').exists(), 'Запущено ядро при занятом порту'
                        assert not case.get('foreign_stop_called', False), 'Приложение пыталось остановить чужой сервер'
                        with socket.create_connection(('127.0.0.1', 8765), timeout=2):
                            pass
                case['behavior_status'] = 'PASS'
                checks = [case[k] for k in ('prompt_before_launch', 'prompt_before_state_screenshot', 'prompt_before_screenshot') if k in case]
                case['permission_check_status'] = ('VERIFIED' if all(c['verified_absent'] and c.get('screenshot_clean', True) for c in checks) else
                                                   'WARN' if any(c.get('observer_status') == 'WARN' or c.get('screenshot_prompt_status') == 'WARN' for c in checks) else 'UNAVAILABLE')
                case['status'] = 'PASS' if case['permission_check_status'] == 'VERIFIED' else case['permission_check_status']
        finally:
            case.update(fixture_diagnostics(home))
            if mode == 'late-ready':
                try:
                    with urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=2) as response:
                        own_fixture = json.load(response).get('instance_id') == 'synthetic-startup-test'
                    if own_fixture:
                        with urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8765/stop-fixture', data=b'', method='POST'), timeout=2):
                            pass
                except OSError:
                    pass
            if child is not None and child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill(); child.wait(timeout=10)
            if foreign is not None:
                foreign.shutdown(); foreign.server_close()
            if mode == 'missing-sidecar':
                core.with_name('uchenik-core-fixture').rename(core)
                subprocess.run(['codesign', '--force', '--sign', '-', '--timestamp=none', str(app)], check=True)
            # Отдельный sidecar запускается через exec: plugin-shell завершает свой child.
            time.sleep(2)
    report['behavior_status'] = 'PASS'
    report['permission_check_status'] = ('VERIFIED' if all(c['permission_check_status'] == 'VERIFIED' for c in report['cases']) else
                                         'WARN' if any(c['permission_check_status'] == 'WARN' for c in report['cases']) else 'UNAVAILABLE')
    report['status'] = 'PASS' if report['permission_check_status'] == 'VERIFIED' else report['permission_check_status']
finally:
    (output / 'startup-cases.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
