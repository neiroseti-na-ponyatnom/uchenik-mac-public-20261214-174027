"""Живая приёмка SCK: окно AVAudioPlayer → packaged capture → frozen VAD/ASR.

Никакого микрофона, BlackHole или подмены записи исходным WAV.
"""
from pathlib import Path
import array
import hashlib
import json
import math
import os
import platform
import selectors
import struct
import subprocess
import sys
import tempfile
import time
import wave

FIXTURE_SHA = 'f3ac4f6e5b818ec89bdd884f60637daa32ef0ed19a11981b7e02e3e7799dfd79'
PLAYER = r'''
#import <Cocoa/Cocoa.h>
#import <AVFoundation/AVFoundation.h>
int main(int argc, char **argv) { @autoreleasepool {
    if (argc != 5) return 2;
    NSApplication *app = NSApplication.sharedApplication;
    [app setActivationPolicy:NSApplicationActivationPolicyRegular];
    NSWindow *window = [[NSWindow alloc] initWithContentRect:NSMakeRect(160,160,480,180)
        styleMask:NSWindowStyleMaskTitled backing:NSBackingStoreBuffered defer:NO];
    window.title = @"SCK live WAV acceptance";
    [window makeKeyAndOrderFront:nil]; [app activateIgnoringOtherApps:YES];
    NSError *error = nil;
    AVAudioPlayer *player = [[AVAudioPlayer alloc] initWithContentsOfURL:
        [NSURL fileURLWithPath:@(argv[1])] error:&error];
    if (!player || ![player prepareToPlay]) return 3;
    NSString *start = @(argv[2]), *ready = @(argv[3]), *finished = @(argv[4]);
    [@"ready" writeToFile:ready atomically:YES encoding:NSUTF8StringEncoding error:nil];
    __block BOOL started = NO;
    NSTimer *timer = [NSTimer scheduledTimerWithTimeInterval:0.02 repeats:YES block:^(NSTimer *t) {
        (void)t;
        if (!started && [NSFileManager.defaultManager fileExistsAtPath:start]) {
            started = YES;
            if (![player play]) { fprintf(stderr,"PLAYER_START_FAILED\n"); exit(4); }
        } else if (started && !player.playing) {
            [@"finished" writeToFile:finished atomically:YES encoding:NSUTF8StringEncoding error:nil];
        }
    }];
    (void)timer; [app run]; return 0;
}}
'''


class Packets:
    def __init__(self):
        self.buffer = bytearray()
        self.header = False
        self.samples = array.array('f')
        self.end = None
        self.count = 0
        self.max_gap = 0.

    def feed(self, data):
        self.buffer.extend(data)
        if not self.header and len(self.buffer) >= 8:
            assert self.buffer[:8] == b'UCKPCM1\n', 'Неверный заголовок SCK PCM'
            del self.buffer[:8]
            self.header = True
        while self.header and len(self.buffer) >= 12:
            size, pts = struct.unpack_from('<Id', self.buffer)
            assert 0 < size <= 256000 and size % 4 == 0 and math.isfinite(pts), 'Неверный пакет SCK'
            if len(self.buffer) < 12 + size:
                break
            if self.end is not None:
                gap = pts - self.end
                self.max_gap = max(self.max_gap, abs(gap))
                assert abs(gap) < .05, 'Разрыв или повтор временной шкалы SCK'
            block = array.array('f', self.buffer[12:12 + size])
            assert all(math.isfinite(v) for v in block), 'Некорректные samples SCK'
            self.samples.extend(block)
            self.end = pts + len(block) / 16000
            self.count += 1
            del self.buffer[:12 + size]

    def save(self, path):
        pcm = array.array('h', (max(-32768, min(32767, round(v * 32767))) for v in self.samples))
        with wave.open(str(path), 'wb') as wav:
            wav.setnchannels(1); wav.setsampwidth(2); wav.setframerate(16000)
            wav.writeframes(pcm.tobytes())


def require_asr(heard):
    text = ' '.join(''.join(c if c.isalnum() else ' ' for c in heard.get('text', '').lower()).split())
    assert heard.get('frozen') is True and heard.get('production_factory') == 'loopback._default_phrase_transcriber'
    assert heard.get('ok') is True and heard.get('asr_calls', 0) > 0, 'VAD не передал речь в ASR'
    assert text == 'я тебя люблю', 'Живая запись SCK не распознана целиком'


def main(app, fixture, output):
    output.mkdir(parents=True, exist_ok=False)
    helper = app / 'Contents/MacOS/_internal/macos/uchenik-mac-capture'
    core = app / 'Contents/MacOS/uchenik-core'
    report = {'status': 'FAIL', 'backend': 'screencapturekit-application', 'host': platform.machine(),
              'macos': platform.mac_ver()[0], 'stage': 'prepare', 'timeline': [],
              'production_vad_asr': 'NOT_RUN', 'blackhole_used': False, 'microphone_used': False}
    packets = Packets()
    child = player = None
    logs = []
    selector = selectors.DefaultSelector()
    started = time.monotonic()
    stop_sent = False
    error = None

    def event(name, **data):
        report['timeline'].append({'event': name, 'seconds': round(time.monotonic() - started, 4), **data})
        (output / 'sck-route.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')

    def run(args, tag, timeout=30):
        done = subprocess.run(list(map(str, args)), capture_output=True, timeout=timeout)
        (output / (tag + '.stdout')).write_bytes(done.stdout)
        (output / (tag + '.stderr')).write_bytes(done.stderr)
        event('command', label=tag, returncode=done.returncode)
        assert done.returncode == 0, f'{tag}: код {done.returncode}; см. stderr'
        return done.stdout

    def launch(args, tag, pipe=False):
        err = (output / (tag + '.stderr')).open('wb'); logs.append(err)
        out = subprocess.PIPE if pipe else (output / (tag + '.stdout')).open('wb')
        if not pipe: logs.append(out)
        proc = subprocess.Popen(list(map(str, args)), stdin=subprocess.PIPE, stdout=out, stderr=err)
        event('spawn', label=tag, pid=proc.pid)
        return proc

    def pump(wait=.05):
        for key, _ in selector.select(wait):
            data = os.read(key.fileobj.fileno(), 65536)
            if data:
                packets.feed(data)
            else:
                selector.unregister(key.fileobj)
                assert stop_sent, 'SCK завершился до окончания WAV'

    try:
        assert sys.platform == 'darwin' and int(platform.mac_ver()[0].split('.')[0]) >= 13
        assert helper.is_file() and core.is_file()
        assert hashlib.sha256(fixture.read_bytes()).hexdigest() == FIXTURE_SHA
        with wave.open(str(fixture), 'rb') as wav:
            assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (16000, 1, 2)
            duration = wav.getnframes() / 16000
        report['fixture_sha256'] = FIXTURE_SHA
        report['fixture_duration'] = duration
        source = output / 'player.mm'; source.write_text(PLAYER, encoding='utf-8')
        bundle = output / 'SCKPlayer.app'
        executable = bundle / 'Contents/MacOS/SCKPlayer'; executable.parent.mkdir(parents=True)
        import plistlib
        (bundle / 'Contents/Info.plist').write_bytes(plistlib.dumps({
            'CFBundleExecutable': 'SCKPlayer', 'CFBundleIdentifier': 'org.audioacceptance.sckplayer',
            'CFBundleName': 'SCKPlayer', 'CFBundlePackageType': 'APPL', 'LSMinimumSystemVersion': '13.0'}))
        run(['xcrun', 'clang++', '-fobjc-arc', '-O2', source, '-framework', 'Cocoa', '-framework', 'AVFoundation', '-o', executable], 'compile-player', 60)
        run(['codesign', '--force', '--sign', '-', bundle], 'sign-player')
        ready, play, finished = (output / name for name in ['player.ready', 'player.play', 'player.finished'])
        player = launch([executable, fixture, play, ready, finished], 'player')
        report['stage'] = 'discover-source'
        deadline = time.monotonic() + 20
        native = None
        while time.monotonic() < deadline:
            assert player.poll() is None, 'Проигрыватель завершился до готовности'
            if ready.exists():
                rows = json.loads(run([helper, 'list'], 'source-windows'))
                matches = [r['native'] for r in rows if r.get('native', {}).get('pid') == player.pid
                           and r.get('title') == 'SCK live WAV acceptance']
                if len(matches) == 1:
                    native = matches[0]; break
            time.sleep(.2)
        assert native and native['bundle_id'] == 'org.audioacceptance.sckplayer', 'Нет точного окна проигрывателя'
        identity = json.dumps(native, ensure_ascii=False, sort_keys=True)
        assert json.loads(run([helper, 'identity', identity], 'identity-before')) == native
        report['native'] = native
        report['stage'] = 'capture-ready'
        child = launch([helper, 'audio', identity], 'helper', pipe=True)
        selector.register(child.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not packets.header:
            pump()
            assert child.poll() is None, 'SCK не запустился; см. helper.stderr'
        # Header отправляется только после успешного stream.start_capture().
        # SCK может не выдавать silent packets до начала воспроизведения.
        assert packets.header, 'SCK не подтвердил готовность потока'
        # Отдельный процесс играет WAV; capture-helper никогда не получает путь fixture.
        before = len(packets.samples)
        playback_at = time.monotonic()
        play.write_text('play', encoding='ascii')
        report['stage'] = 'playback'
        event('playback-start', samples=before, packets=packets.count)
        next_identity = playback_at + 2
        while time.monotonic() - playback_at < duration + 3:
            pump()
            assert child.poll() is None and player.poll() is None, 'Источник или SCK завершились во время WAV'
            if time.monotonic() >= next_identity:
                assert json.loads(run([helper, 'identity', identity], 'identity-during')) == native
                next_identity = time.monotonic() + 3
        assert finished.exists(), 'Проигрыватель не подтвердил завершение WAV'
        assert (len(packets.samples) - before) / 16000 >= duration, 'Запись короче исходного WAV'
        report['stage'] = 'stop-and-drain'
        stop_sent = True
        child.stdin.close()
        deadline = time.monotonic() + 5
        while selector.get_map() and time.monotonic() < deadline:
            pump()
        assert not selector.get_map() and child.wait(timeout=2) == 0, 'SCK не завершился штатно'
        assert not packets.buffer, 'Оборван последний PCM-пакет'
        assert json.loads(run([helper, 'identity', identity], 'identity-after')) == native
        post = packets.samples[before:]
        peak = max(map(abs, post), default=0.)
        assert peak > .01, 'После старта WAV записана тишина'
        report.update(playback_samples=len(post), playback_peak=peak, max_pts_gap=packets.max_gap)
        captured = output / 'sck-captured.wav'; packets.save(captured)
        report['stage'] = 'production-vad-asr'
        env = {k: v for k, v in os.environ.items() if not (k.endswith('API_KEY') or k in {'GH_TOKEN', 'GITHUB_TOKEN', 'ANTHROPIC_AUTH_TOKEN'})}
        with tempfile.TemporaryDirectory(prefix='sck-asr-profile-') as home:
            env.update(UCHENIK_HOME=home, UCHENIK_VAULT='memory', OPENTELE_NO_FETCH='1')
            with (output / 'production.stdout').open('wb') as out, (output / 'production.stderr').open('wb') as err:
                done = subprocess.run([str(core), '--mac-vad-probe', str(captured), str(output / 'sck-asr.json')],
                                      env=env, stdout=out, stderr=err, timeout=180)
        assert done.returncode == 0, 'Frozen VAD-ASR вернул ошибку'
        heard = json.loads((output / 'sck-asr.json').read_text(encoding='utf-8'))
        require_asr(heard)
        report.update(status='PASS', production_vad_asr='PASS', text=heard['text'], asr_calls=heard['asr_calls'])
    except BaseException as exc:
        error = exc
        report['error'] = type(exc).__name__ + ': ' + str(exc)
    finally:
        for proc in [child, player]:
            if proc is None: continue
            if proc.stdin and not proc.stdin.closed: proc.stdin.close()
            if proc.poll() is None:
                proc.terminate()
                try: proc.wait(timeout=3)
                except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=3)
        selector.close()
        for handle in logs: handle.close()
        report.update(helper_returncode=child.returncode if child else None, captured_packets=packets.count,
                      captured_samples=len(packets.samples), pending_bytes=len(packets.buffer))
        if packets.samples: packets.save(output / 'sck-captured.wav')
        event('complete')
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if error else 0


if __name__ == '__main__':
    raise SystemExit(main(*(Path(p).resolve() for p in sys.argv[1:])))
