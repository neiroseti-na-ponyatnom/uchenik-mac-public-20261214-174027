"""Приёмка скачанного Mac-пакета на отдельном чистом runner."""
from pathlib import Path
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

artifact, target = Path(sys.argv[1]).resolve(), sys.argv[2]
evidence = Path('mac-evidence'); evidence.mkdir(exist_ok=True)
report = {'target': target, 'host': platform.machine(), 'artifact': artifact.name,
          'bytes': artifact.stat().st_size, 'sha256': hashlib.file_digest(artifact.open('rb'),'sha256').hexdigest(),
          'signature': 'ad-hoc; Developer ID и notarization не предоставлены',
          'gatekeeper_download_first_launch': 'НЕ ПРОВЕРЕНО', 'system_audio': 'НЕ ПРОВЕРЕНО',
          'microphone': 'НЕ ПРОВЕРЕНО', 'gui_interaction': 'НЕ ПРОВЕРЕНО', 'capture_tcc': 'НЕ ПРОВЕРЕНО'}
child = None
mount = None
monitor = None
monitor_stop = threading.Event()
monitor_errors = []
monitor_samples = []
late_shots = None
shot_errors = []


def capture_late():
    # Отдельный поток: медленный ASR и его ошибки не сдвигают кадры.
    for delay in (10, 30, 65):
        try:
            while time.monotonic() - core_ready_at < delay:
                assert child.poll() is None, 'Приложение завершилось до позднего снимка'
                time.sleep(.25)
            image = evidence / f'app-window-{delay}s.png'
            shot = subprocess.run(['/usr/sbin/screencapture', '-x', str(image)],
                                  capture_output=True, timeout=15)
            elapsed = round(time.monotonic() - core_ready_at, 2)
            created = shot.returncode == 0 and image.is_file()
            report['late_screenshots'].append({'file': image.name, 'created': created,
                'at_seconds': elapsed, 'scheduled_seconds': delay})
            assert created, f'Не создан снимок {delay} с'
            assert delay <= elapsed <= delay + 5, f'Снимок {delay} с опоздал: {elapsed}'
        except Exception as exc:
            shot_errors.append(type(exc).__name__ + ': ' + str(exc))


def watch_app(scratch=None):
    # Проверка идёт также во время блокирующего production file-ASR.
    while not monitor_stop.is_set():
        try:
            assert child.poll() is None, 'Оболочка завершилась во время проверки'
            if scratch is not None:
                assert not list(scratch.glob('_MEI*')), 'Найдена временная onefile-распаковка'
            with urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3) as response:
                current = json.load(response)
            assert current['instance_id'] == health['instance_id'], 'Процесс ядра сменился'
            assert current['status'] == 'ok', 'Ядро перестало быть готовым'
            monitor_samples.append(current['uptime_s'])
        except Exception as exc:
            monitor_errors.append(type(exc).__name__ + ': ' + str(exc))
            return
        monitor_stop.wait(1)


def run(args, **kw):
    return subprocess.run(args, check=True, capture_output=True, **kw)

try:
    wanted = 'arm64' if target.startswith('aarch64') else 'x86_64'
    assert platform.machine() == wanted, (platform.machine(), wanted)
    mount = Path(tempfile.mkdtemp(prefix='uchenik-dmg-'))
    if artifact.suffix == '.dmg':
        run(['hdiutil', 'attach', '-readonly', '-nobrowse', '-mountpoint', str(mount), str(artifact)])
    else:
        run(['ditto', '-x', '-k', str(artifact), str(mount)])
    source = next(mount.glob('*.app'))
    installed = Path('/Applications') / source.name
    assert not installed.exists(), 'Не перезаписывать существующее приложение'
    run(['ditto', str(source), str(installed)])
    binary = installed/'Contents/MacOS/uchenik'
    core = installed/'Contents/MacOS/uchenik-core'
    for path in (binary, core):
        arch = run(['lipo', '-archs', str(path)], text=True).stdout.strip()
        assert wanted in arch.split(), (path.name, arch)
    report['installation'] = 'PASS'
    report['architectures'] = 'PASS'
    report['codesign'] = run(['codesign', '--verify', '--deep', '--strict', str(installed)]).returncode == 0
    run([sys.executable, 'probes/verify-mac-layout.py', str(installed), wanted, str(evidence), str(source)], timeout=180)
    report['package_layout'] = 'PASS'
    env = {k:v for k,v in os.environ.items() if not (k.endswith('API_KEY') or k in {'GH_TOKEN','GITHUB_TOKEN','ANTHROPIC_AUTH_TOKEN'})}
    home = tempfile.mkdtemp(prefix='uchenik-clean-profile-')
    scratch = Path(home) / 'tmp'
    scratch.mkdir()
    env.update(TMPDIR=str(scratch) + '/', UCHENIK_HOME=home, UCHENIK_VAULT='memory', UCHENIK_START_PAGE='home',
               UCHENIK_MAC_DIAGNOSTICS='1', OPENTELE_NO_FETCH='1')
    log = (evidence/'app.log').open('wb')
    child = subprocess.Popen([str(binary)], env=env, stdout=log, stderr=subprocess.STDOUT)
    alive = time.monotonic()
    health = None
    while time.monotonic() - alive < 150:
        assert not list(scratch.glob('_MEI*')), 'Ядро распаковывается во временную папку'
        assert child.poll() is None, 'Оболочка завершилась до готовности'
        try:
            with urllib.request.urlopen('http://127.0.0.1:8765/health',timeout=2) as response:
                health = json.load(response)
            break
        except Exception:
            time.sleep(1)
    assert health and health.get('status') == 'ok', 'Ядро не ответило готовностью'
    core_ready_at = time.monotonic()
    report['core_ready_after_launch_seconds'] = round(core_ready_at - alive, 2)
    report['late_screenshots'] = []
    late_shots = threading.Thread(target=capture_late, name='mac-late-screenshots', daemon=True)
    late_shots.start()
    report['launch'] = 'PASS'
    with urllib.request.urlopen('http://127.0.0.1:8765/',timeout=10) as response:
        html = response.read().decode('utf-8')
    assert 'Ученик' in html
    report['local_ui_http'] = 'PASS'
    report['health'] = health
    monitor = threading.Thread(target=watch_app, kwargs={'scratch': scratch}, name='mac-app-health', daemon=True)
    monitor.start()
    # Нативное безопасное действие: меню «Правка»; никаких курсов, API или записи.
    script = 'tell application "System Events" to tell process "uchenik" to click menu bar item "Правка" of menu bar 1'
    action = subprocess.run(['osascript', '-e', script],capture_output=True,timeout=15)
    report['gui_interaction'] = 'PASS' if action.returncode == 0 else 'НЕ ПРОВЕРЕНО'
    if action.returncode:
        report['gui_interaction_note'] = action.stderr.decode('utf-8',errors='replace')[:700]
    subprocess.run(['osascript','-e','tell application "System Events" to key code 53'],capture_output=True,timeout=10)
    screen = subprocess.run(['/usr/sbin/screencapture','-x',str(evidence/'app-window.png')],capture_output=True,timeout=15)
    report['screenshot_created'] = screen.returncode == 0 and (evidence/'app-window.png').is_file()
    report['screenshot_visual_review'] = 'НЕ ПРОВЕРЕНО: требуется просмотр изображения'
    # Три неизменённых WAV через production factory установленного frozen-ядра.
    fixtures = (
        ('speech', 'ru-short.wav', 'f3ac4f6e5b818ec89bdd884f60637daa32ef0ed19a11981b7e02e3e7799dfd79'),
        ('silence', 'vad-silence-30s.wav', '40abc924dc63f75aafb2400bb99fd66741e22eb9ff2450973a18db53a06286ac'),
        ('background', 'vad-background-30s.wav', 'b2e149f1f1710cdd28365e191a55a4f436af599d250cf8c22f254edb5cf6de54'))
    report['file_asr_cases'] = []
    for name, filename, expected_sha in fixtures:
        case = {'fixture': name, 'status': 'FAIL'}
        report['file_asr_cases'].append(case)
        try:
            wav = Path('core/tests/fixtures', filename).resolve()
            assert hashlib.sha256(wav.read_bytes()).hexdigest() == expected_sha, 'Изменён WAV'
            probe = evidence / f'heard-{name}.json'
            run([str(core), '--mac-vad-probe', str(wav), str(probe.resolve())], env=env, timeout=180)
            heard = json.loads(probe.read_text(encoding='utf-8'))
            case['details'] = heard
            assert heard.get('ok') and heard.get('frozen'), 'Проба не завершилась в frozen-ядре'
            layout = heard['runtime_layout']
            internal = (core.parent / '_internal').resolve()
            assert Path(layout['executable']).resolve() == core.resolve()
            assert Path(layout['meipass']).resolve() == internal, 'Python извлечён не в установленный onedir'
            assert layout['loaded_python'], 'Не найдена загруженная библиотека Python'
            assert all(Path(path).resolve().is_relative_to(internal) for path in layout['loaded_python'])
            if scratch is not None:
                assert not list(scratch.glob('_MEI*')), 'Найдена временная onefile-распаковка'
            report['runtime_onedir'] = 'PASS'
            assert heard.get('fixture_sha256') == expected_sha, 'Проба читала другой WAV'
            assert heard.get('production_factory') == 'loopback._default_phrase_transcriber'
            normalized = ' '.join(''.join(c if c.isalnum() else ' ' for c in heard.get('text', '').lower()).split())
            assert normalized == ('я тебя люблю' if name == 'speech' else ''), 'Неверный текст'
            if name == 'speech':
                assert heard['asr_samples'] == heard['input_samples']
                assert heard['asr_float32_sha256'] == heard['input_float32_sha256']
                report['file_asr_details'] = heard
                report['capture_preflight'] = heard.get('capture_preflight', {})
            else:
                assert heard['asr_calls'] == 0 and heard['asr_samples'] == 0, 'Тишина попала в ASR'
            case['status'] = 'PASS'
        except Exception as exc:
            case['error'] = type(exc).__name__ + ': ' + str(exc)[:1000]
    asr_ok = all(case['status'] == 'PASS' for case in report['file_asr_cases'])
    report['file_asr'] = 'PASS' if asr_ok else 'FAIL'
    late_shots.join(timeout=85)
    assert not late_shots.is_alive(), 'Поток поздних снимков не завершился'
    assert not shot_errors, shot_errors
    assert child.poll() is None, 'Приложение завершилось во время file-ASR'
    with urllib.request.urlopen('http://127.0.0.1:8765/health',timeout=3) as response:
        final_health = json.load(response)
    assert final_health['instance_id'] == health['instance_id'], 'Ядро было заменено другим процессом'
    assert final_health['uptime_s'] >= 60, 'Ядро работало меньше 60 секунд'
    monitor_stop.set()
    monitor.join(timeout=5)
    assert not monitor.is_alive(), 'Монитор не завершился'
    assert not monitor_errors, monitor_errors
    assert time.monotonic() - core_ready_at >= 65, 'Меньше 65 секунд после готовности'
    assert len(monitor_samples) >= 55, 'Недостаточно периодических health-замеров'
    assert all(b >= a for a, b in zip(monitor_samples, monitor_samples[1:])), 'Uptime сбросился'
    report['parallel_health_samples'] = len(monitor_samples)
    report['lives_60_seconds'] = 'PASS'
    report['health_after_probe'] = final_health
    report['actual_uptime_seconds'] = round(time.monotonic() - alive,2)
    report['runtime_exit'] = 'НЕ ПРОВЕРЕНО: процесс теста завершается после замера'
    # TCC не изменяем и запросы разрешений не подтверждаем вместо человека.
    report.setdefault('system_audio_note', ('Hosted runner: реальная запись выбранного приложения, изоляция чужого звука '
                                   'и выдача разрешения пользователем этим прогоном не проверены.'))
    assert asr_ok, report['file_asr_cases']
    report['status'] = 'PARTIAL: установка/запуск/file-ASR проверены; реальный захват и Gatekeeper отдельно'
except Exception as exc:
    report['status'] = 'FAIL'
    report['error'] = type(exc).__name__ + ': ' + str(exc)[:2000]
    raise
finally:
    if late_shots is not None:
        late_shots.join(timeout=85)
    report['screenshot_errors'] = shot_errors
    monitor_stop.set()
    if monitor is not None:
        monitor.join(timeout=5)
    report['monitor_errors'] = monitor_errors
    (evidence/'acceptance.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    if child is not None and child.poll() is None:
        # Освобождаем только экземпляр тестового профиля, а не любой занятый порт.
        try:
            with urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3) as response:
                current = json.load(response)
            if health and current.get('instance_id') == health.get('instance_id'):
                token = (Path(home) / 'runtime/human.token').read_text().strip()
                request = urllib.request.Request('http://127.0.0.1:8765/v1/runtime/stop',
                    data=b'{"confirmation":true}', method='POST',
                    headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
                with urllib.request.urlopen(request, timeout=120):
                    pass
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    try:
                        with urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=1):
                            pass
                    except OSError:
                        break
                    time.sleep(.25)
        except (OSError, ValueError):
            pass
        child.terminate()
        try: child.wait(timeout=15)
        except subprocess.TimeoutExpired: child.kill(); child.wait()
    if mount is not None and artifact.suffix == '.dmg':
        subprocess.run(['hdiutil','detach',str(mount)],capture_output=True,timeout=30)
