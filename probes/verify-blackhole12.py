"""Ручная строгая проверка BlackHole на настоящем macOS 12, без новых разрешений.

Запуск: python3 verify-blackhole12.py /Applications/Ученик.app ru-short.wav evidence-new
Рядом нужен verify-blackhole.py. Разрешение аудиовхода дают заранее средствами macOS.
"""
from pathlib import Path
import importlib.util
import json
import os
import platform
import selectors
import signal
import subprocess
import sys
import tempfile
import time


def load_probe():
    spec = importlib.util.spec_from_file_location('blackhole_probe', Path(__file__).with_name('verify-blackhole.py'))
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


def main(app, fixture, output):
    assert sys.platform == 'darwin' and platform.mac_ver()[0].split('.')[0] == '12', 'Только настоящий macOS 12'
    probe = load_probe()
    output.mkdir(parents=True, exist_ok=False)
    helper = app / 'Contents/MacOS/_internal/macos/uchenik-mac-legacy'
    core = app / 'Contents/MacOS/uchenik-core'
    report = {'status': 'FAIL', 'macos': platform.mac_ver()[0], 'arch': platform.machine(),
              'backend': 'blackhole-output', 'route_restored': False, 'production_vad_asr': 'NOT_RUN'}
    packets = probe.Packets()
    selector = selectors.DefaultSelector()
    child = player = None
    stop = False
    failure = None
    log = (output / 'helper.stderr').open('wb')

    def status():
        done = subprocess.run([str(helper), 'status', '--route-details'], capture_output=True, timeout=10, check=True)
        return json.loads(done.stdout)

    def pump():
        for key, _ in selector.select(.05):
            data = os.read(key.fileobj.fileno(), 65536)
            if data: packets.feed(data)
            else:
                selector.unregister(key.fileobj)
                assert stop, 'EOF до конца WAV'

    before = status()
    report['before'] = before
    try:
        assert before['blackhole_installed'] and before['backend'] == 'blackhole-output'
        assert before['default_output_uid'] != 'BlackHole2ch_UID' and not before['default_output_uid'].startswith('app.uchenik.output.')
        duration, report['fixture'] = probe.padded_fixture(fixture, output / 'padded-fixture.wav')
        child = subprocess.Popen([str(helper), 'audio', '--consent-computer-output'],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log)
        selector.register(child.stdout, selectors.EVENT_READ)
        limit = time.monotonic() + 20
        while time.monotonic() < limit and not packets.count:
            pump()
            assert child.poll() is None, 'Помощник не запустился; см. helper.stderr'
        assert packets.count > 0, 'Нет готовности PCM'
        route = status()['default_output_uid']
        assert route.startswith('app.uchenik.output.')
        count = len(packets.samples)
        start = time.monotonic()
        player = subprocess.Popen(['/usr/bin/afplay', str(output / 'padded-fixture.wav')])
        checked = 0
        while time.monotonic() - start < duration + 1:
            pump()
            assert child.poll() is None, 'Помощник оборвал запись'
            if time.monotonic() - checked > 1:
                assert status()['default_output_uid'] == route, 'Изменился выход во время WAV'
                child.send_signal(signal.SIGUSR1); checked = time.monotonic()
        assert player.wait(timeout=5) == 0
        assert len(packets.samples[count:]) >= duration * 16000, 'PCM короче WAV'
        assert max(map(abs, packets.samples[count:]), default=0) > .01, 'Записана тишина'
        stop = True; child.stdin.close()
        deadline = time.monotonic() + 5
        while selector.get_map() and time.monotonic() < deadline: pump()
        assert not selector.get_map() and child.wait(timeout=2) == 0 and not packets.buffer
        report['route_restored'] = status()['default_output_uid'] == before['default_output_uid']
        assert report['route_restored'], 'Исходный выход не восстановлен'
        report['live_routing'] = probe.verify_live_routing(probe.live_routing_rows(output / 'helper.stderr', child.pid), route)
        captured = output / 'blackhole-captured.wav'; packets.save(captured)
        env = {k:v for k,v in os.environ.items() if not (k.endswith('API_KEY') or k in {'GH_TOKEN','GITHUB_TOKEN','ANTHROPIC_AUTH_TOKEN'})}
        with tempfile.TemporaryDirectory(prefix='blackhole12-profile-') as home:
            env.update(UCHENIK_HOME=home, UCHENIK_VAULT='memory', OPENTELE_NO_FETCH='1')
            with (output / 'production.stdout').open('wb') as out, (output / 'production.stderr').open('wb') as err:
                done = subprocess.run([str(core), '--mac-vad-probe', str(captured), str(output / 'asr.json')],
                                      env=env, stdout=out, stderr=err, timeout=180)
        assert done.returncode == 0
        heard = json.loads((output / 'asr.json').read_text(encoding='utf-8'))
        text = ' '.join(''.join(c if c.isalnum() else ' ' for c in heard['text'].lower()).split())
        assert heard['frozen'] and heard['production_factory'] == 'loopback._default_phrase_transcriber'
        assert heard['ok'] and heard['asr_calls'] > 0 and text == 'я тебя люблю', 'Фраза не распознана через VAD'
        report.update(status='PASS', production_vad_asr='PASS', text=heard['text'], asr_calls=heard['asr_calls'])
    except BaseException as exc:
        failure = exc; report['error'] = type(exc).__name__ + ': ' + str(exc)
    finally:
        stop = True
        if child:
            if not child.stdin.closed: child.stdin.close()
            deadline = time.monotonic() + 5
            try:
                while selector.get_map() and time.monotonic() < deadline: pump()
            except Exception: pass
            try: child.wait(timeout=3)
            except subprocess.TimeoutExpired: child.kill(); child.wait(timeout=3)
        if player and player.poll() is None: player.terminate(); player.wait(timeout=3)
        log.close(); selector.close()
        packets.save(output / 'blackhole-captured.wav')
        report.update(captured_samples=len(packets.samples), helper_returncode=child.returncode if child else None)
        try: report['route_restored'] = status()['default_output_uid'] == before['default_output_uid']
        except Exception: report['route_restored'] = False
        if not report['route_restored']: report['status'] = 'FAIL'
        (output / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if failure or report['status'] != 'PASS' else 0


if __name__ == '__main__':
    raise SystemExit(main(*(Path(p).resolve() for p in sys.argv[1:])))
