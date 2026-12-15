"""Проверка packaged production VAD на обезличенном файле, без устройств и сети."""
from pathlib import Path
import json
import sys
import time


def vad_file(wav: str, output: str) -> int:
    from uchenik.voice.audio import decode_wav
    from uchenik.loopback import _default_phrase_transcriber
    import numpy as np
    started = time.monotonic()
    samples, rate = decode_wav(Path(wav).read_bytes())
    transcriber = _default_phrase_transcriber()
    phrases = []
    chunks = []
    input_raw = np.asarray(samples, dtype=np.float32).tobytes()
    supplied = []
    native = transcriber.recognizer

    class ObservedStream:
        def __init__(self):
            self.inner = native.create_stream()

        def accept_waveform(self, rate, audio):
            assert rate == 16000
            supplied.append(audio.tobytes())
            self.inner.accept_waveform(rate, audio)

        @property
        def result(self):
            return self.inner.result

    class ObservedRecognizer:
        def create_stream(self):
            return ObservedStream()

        def decode_stream(self, stream):
            return native.decode_stream(stream.inner)

    transcriber.recognizer = ObservedRecognizer()

    def decode(phrase):
        start, end = phrase['start_sample'], phrase['end_sample']
        assert start == (chunks[-1]['end_sample'] if chunks else 0)
        assert 0 < end - start <= 28 * 16000
        raw = phrase['samples'].tobytes()
        assert raw == input_raw[start * 4:end * 4]
        overlaps = any(a < end and b > start for a, b in phrase['vad_segments'])
        before = len(supplied)
        text = transcriber.decode(phrase)
        assert len(supplied) == before + int(overlaps)
        if overlaps:
            assert supplied[-1] == raw
        else:
            assert text == ''
        chunks.append({'start_sample': start, 'end_sample': end,
                       'vad_segments': phrase['vad_segments'], 'asr_called': overlaps})
        phrases.append(text)

    live = 0
    for pos in range(0, len(samples), 1600):
        for phrase in transcriber.push(np.asarray(samples[pos:pos + 1600], dtype=np.float32)):
            decode(phrase)
            live += 1
    for phrase in transcriber.finish():
        decode(phrase)
    assert chunks and chunks[-1]['end_sample'] == len(samples)
    text = ' '.join(phrases).strip()
    # Только preflight: не запрашивает TCC и не читает окна/звук runner.
    preflight = {'status': 'NOT_APPLICABLE'}
    if sys.platform == 'darwin':
        import subprocess
        from uchenik.mac_capture import helper_path
        try:
            checked = subprocess.run([str(helper_path()), 'check'], capture_output=True, timeout=15)
            preflight = {'returncode': checked.returncode,
                         'stdout': json.loads(checked.stdout) if checked.returncode == 0 else None,
                         'stderr': checked.stderr.decode('utf-8', errors='replace')[:1000]}
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            preflight = {'error': type(exc).__name__ + ': ' + str(exc)[:1000]}
    import hashlib
    layout = {'executable': sys.executable,
              'meipass': str(getattr(sys, '_MEIPASS', '')),
              'loaded_python': []}
    if sys.platform == 'darwin':
        import ctypes
        dyld = ctypes.CDLL(None)
        dyld._dyld_image_count.restype = ctypes.c_uint32
        dyld._dyld_get_image_name.argtypes = [ctypes.c_uint32]
        dyld._dyld_get_image_name.restype = ctypes.c_char_p
        for index in range(dyld._dyld_image_count()):
            name = dyld._dyld_get_image_name(index)
            if name and Path(name.decode()).name.lower() in {'python', 'libpython3.12.dylib'}:
                layout['loaded_python'].append(name.decode())
    result = {'ok': True, 'runtime_layout': layout, 'text': text, 'rate': rate, 'phrases_before_finish': live,
              'chunks': chunks, 'input_samples': len(samples), 'asr_calls': len(supplied),
              'asr_samples': sum(map(len, supplied)) // 4,
              'fixture_sha256': hashlib.sha256(Path(wav).read_bytes()).hexdigest(),
              'input_float32_sha256': hashlib.sha256(input_raw).hexdigest(),
              'asr_float32_sha256': hashlib.sha256(b''.join(supplied)).hexdigest(),
              'phrases': len(phrases), 'seconds': round(time.monotonic() - started, 3),
              'production_factory': 'loopback._default_phrase_transcriber',
              'frozen': bool(getattr(sys, 'frozen', False)),
              'capture_verified': False, 'capture_preflight': preflight, 'external_calls': 0}
    Path(output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    return 0
