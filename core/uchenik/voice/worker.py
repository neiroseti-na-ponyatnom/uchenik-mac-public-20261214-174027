"""Короткий процесс: скачать модель при необходимости и вернуть текст. Сам выходит."""

from __future__ import annotations

import json
import re
import sys
import threading
import wave
from pathlib import Path

import numpy as np

from uchenik.voice.audio import VoiceError
from uchenik.voice.model import MODEL_FILES, ensure_model
from uchenik.voice.text import clean_transcript


def transcribe_cli(wav_path: str, out_path: str) -> int:
    try:
        text = recognize_wav(Path(wav_path))
        payload = {"ok": True, "text": text}
        code = 0
    except Exception as exc:  # noqa: BLE001 — наружу только короткая фраза
        payload = {"ok": False, "error": _public(exc)}
        code = 1
    Path(out_path).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return code


def recognize_wav(path: Path, factory=None) -> str:
    # WAV читает Python; Sherpa получает массив, а не путь к личной записи.
    samples, rate = _read_wav(path)
    return recognize_samples(samples, rate, factory=factory)


_recognizer = None
_load_lock = threading.Lock()
_decode_lock = threading.Lock()
_warmup_thread = None


def warmup_recognizer():
    """Только локальный ASR; не скачивает модель и не открывает устройства."""
    global _warmup_thread
    def warm():
        from uchenik.voice.model import model_ready
        try:
            if model_ready():
                _load_recognizer(local_only=True)
        except Exception:
            pass  # Неудача прогрева не запрещает последующую явную загрузку.
    with _load_lock:
        if _recognizer is None and (_warmup_thread is None or not _warmup_thread.is_alive()):
            _warmup_thread = threading.Thread(target=warm, name='uchenik-asr-warmup', daemon=True)
            _warmup_thread.start()


def recognize_samples(samples, rate: int, factory=None) -> str:
    recognizer = _load_recognizer() if factory is None else factory()
    # Sherpa recognizer общий, но stream каждой записи отдельный.
    with _decode_lock:
        stream = recognizer.create_stream()
        stream.accept_waveform(rate, samples)
        tail = np.zeros(int(0.66 * rate), dtype=np.float32)
        stream.accept_waveform(rate, tail)
        stream.input_finished()
        while recognizer.is_ready(stream):
            recognizer.decode_stream(stream)
        result = recognizer.get_result(stream)
        text = result if isinstance(result, str) else getattr(result, "text", "")
        return clean_transcript(text)


class StreamingTranscriber:
    """Один stream на прослушивание; блокировка только вокруг операций Sherpa."""

    def __init__(self, recognizer):
        self.recognizer = recognizer
        self.finished = False
        with _decode_lock:
            self.stream = recognizer.create_stream()

    def _decode(self):
        while self.recognizer.is_ready(self.stream):
            self.recognizer.decode_stream(self.stream)

    def _text(self):
        result = self.recognizer.get_result(self.stream)
        return clean_transcript(result if isinstance(result, str) else getattr(result, 'text', ''))

    def push(self, samples):
        with _decode_lock:
            if self.finished:
                raise VoiceError('Поток распознавания уже завершён.')
            self.stream.accept_waveform(16000, samples)
            self._decode()
            endpoint = self.recognizer.is_endpoint(self.stream)
            return endpoint, self._text() if endpoint else ''

    def text(self):
        with _decode_lock:
            return self._text()

    def reset(self):
        with _decode_lock:
            self.recognizer.reset(self.stream)

    def finish(self):
        with _decode_lock:
            if not self.finished:
                # Только для декодера. Это не записанный звук и не часть WAV.
                self.stream.accept_waveform(16000, np.zeros(int(.66 * 16000), dtype=np.float32))
                self.stream.input_finished()
                self.finished = True
                self._decode()
            return self._text()


def _space_cyrillic_words(text):
    """Разделить слитные слова по регистру, не меняя чистые аббревиатуры."""
    def split_word(match):
        word = match.group()
        if word.isupper():
            return word
        result = [word[0]]
        for index, letter in enumerate(word[1:], 1):
            if ('А' <= letter <= 'Я' or letter == 'Ё') and (
                    word[index - 1].islower() or index == 1):
                result.append(' ')
            result.append(letter)
        return ''.join(result)
    return re.sub(r'[^\W\d_]+', split_word, text)


class VadPhraseTranscriber:
    """Проверяемый кандидат; не выбирается программой до эталонной приёмки.

    Sherpa определяет границы, Python хранит только реальные samples. Индексы
    относятся к интервалу, сообщённому VAD, не к ручной разметке начала фонемы.
    Декодирование отделено от push: вызывающий проверяет права до и после него.
    """

    def __init__(self, vad, recognizer, *, max_buffer_samples=32 * 16000):
        self.vad = vad
        self.recognizer = recognizer
        self.max_buffer_samples = max_buffer_samples
        self._chunk_limit = 28 * 16000
        self._pad = int(.2 * 16000)
        self._merge_gap = int(.7 * 16000)
        self.reset()

    def reset(self):
        self.vad.reset()
        self._audio = np.empty(0, dtype=np.float32)
        self._head = self._received = self._previous_end = self._speech_floor = 0
        self._last_vad_end = 0
        self._vad_tail = np.empty(0, dtype=np.float32)
        self._continuation_start = None
        self._last_speech_end = 0
        self._pending = []
        self._completed = []
        self._awaiting_vad = []
        self.finished = False

    @property
    def unfinished_interval(self):
        if self.finished:
            return None
        start = (self._awaiting_vad[0]['start_sample']
                 if self._awaiting_vad else self._previous_end)
        if self._received > start:
            return start, self._received
        return None

    @property
    def buffered_samples(self):
        return len(self._audio)

    def _collect(self):
        while not self.vad.empty():
            segment = self.vad.front
            raw_start = int(segment.start)
            raw_end = raw_start + len(segment.samples)
            if not 0 <= raw_start < raw_end or (not self.finished and raw_end > self._received):
                raise VoiceError('VAD вернул неверный интервал samples.')
            if raw_start < self._last_vad_end:
                raise VoiceError('Речевые интервалы VAD пересекаются.')
            self._last_vad_end = raw_end
            self._completed.append((raw_start, min(raw_end, self._received)))
            start, end = max(raw_start, self._speech_floor), min(raw_end, self._received)
            if end > start:
                if self._pending and start < self._pending[-1][1]:
                    raise VoiceError('Речевые интервалы VAD пересекаются.')
                if start < self._previous_end:
                    raise VoiceError('Речь VAD пересекает уже принятый интервал.')
                self._pending.append((start, end))
            self.vad.pop()

    def _quiet_cut(self, start, end):
        # GigaAM _min_prob_cuts выбирает минимум вероятности речи.
        # Sherpa не отдаёт вероятности: по поручению владельца здесь минимум
        # энергии 20 мс в допустимом окне, а не новый VAD и не отдельный ноль.
        margin = int(.1 * self._chunk_limit)
        left, right = start + margin, min(start + self._chunk_limit, end - margin)
        if left >= right or left < self._head:
            raise VoiceError('Не хватает звука для тихого разреза длинной речи.')
        audio = self._audio[left - self._head:right - self._head]
        width = min(320, len(audio))
        power = np.concatenate(([0.0], np.cumsum(audio.astype(np.float64) ** 2)))
        energy = power[width:] - power[:-width]
        return left + int(np.flatnonzero(energy == energy.min())[-1]) + width // 2

    def _ready(self, *, final=False):
        """VAD выбирает разрезы; речевой кусок поступает в ASR целиком.

        Соседние куски смежны. Запас 0,2 с ограничивает положение разреза
        внутри паузы, но не удаляет начало, хвост или неотмеченный звук.
        Допуск к ASR определяется только готовыми сегментами Sherpa.
        """
        phrases = []
        while self._received > self._previous_end:
            start = self._phrase_start(0)
            intervals = list(self._pending)
            active = (max(int(self.vad.current_segment.start), self._speech_floor)
                      if not final and self.vad.is_speech_detected() else None)
            if active is not None and self._received > active:
                if intervals and active < intervals[-1][1]:
                    raise VoiceError('Речевые интервалы VAD пересекаются.')
                intervals.append((active, self._received))
            limit = start + self._chunk_limit
            available = self._received - start
            pause, end, kind = None, None, 'group_end'
            # Не выпускать короткий финальный хвост до finish. Закрытая
            # межфразовая пауза позволяет отдать готовый кусок раньше.
            if final and available <= self._chunk_limit:
                end = self._received
            else:
                for left_seg, right_seg in zip(intervals, intervals[1:]):
                    left, right = left_seg[1], right_seg[0]
                    if right - left <= self._merge_gap:
                        continue
                    cut = (left + right) // 2
                    if start < cut <= limit:
                        end = cut
                        pause = {'start_sample': left, 'end_sample': right,
                                 'duration_samples': right - left}
                        break
                if end is None and (final or available >= self._chunk_limit + 512):
                    # В длинном окне учитываются и начальная/конечная
                    # тишина. Речь, которую VAD пропустил, НЕ выбрасывается.
                    gaps, cursor = [], start
                    for left, right in intervals:
                        if left > cursor:
                            gaps.append((cursor, left))
                        cursor = max(cursor, right)
                    if cursor < self._received:
                        gaps.append((cursor, self._received))
                    candidates = []
                    for left, right in gaps:
                        low = left + self._pad
                        high = min(right - self._pad, limit)
                        if low <= high and high > start:
                            cut = min(max((left + right) // 2, low), high)
                            candidates.append((right - left, cut, left, right))
                    if candidates:
                        gap, end, left, right = max(candidates)
                        pause = {'start_sample': left, 'end_sample': right,
                                 'duration_samples': gap}
                        if right == self._received and active is None:
                            pause['open_silence'] = True
                        kind = 'longest_pause'
                    else:
                        end = self._quiet_cut(start, self._received)
                        kind = 'quiet_speech'
                elif end is None:
                    break
            if start < self._head:
                raise VoiceError('Исходные samples куска уже недоступны.')
            samples = self._audio[start - self._head:end - self._head].copy()
            if len(samples) != end - start or not 0 < len(samples) <= self._chunk_limit:
                raise VoiceError('Неполный или слишком длинный аудиокусок.')
            included = [(max(a, start), min(b, end))
                        for a, b in intervals if a < end and b > start]
            phrases.append({'start_sample': start, 'end_sample': end,
                            'vad_start_sample': included[0][0] if included else None,
                            'vad_end_sample': included[-1][1] if included else None,
                            'vad_segments': included, 'cut_pause': pause,
                            'cut_kind': kind, 'samples': samples,
                            'final': final and end == self._received})
            self._previous_end = self._speech_floor = end
            if included:
                self._last_speech_end = included[-1][1]
            self._pending = [(max(a, end), b) for a, b in self._pending if b > end]
        self._awaiting_vad.extend(phrases)
        return self._resolve_vad(final=final)

    def _resolve_vad(self, *, final=False):
        # Активная речь помогает выбрать разрез, но НЕ заменяет готовый
        # сегмент. Длинный речевой кусок ждёт закрытия сегмента Sherpa.
        ready = []
        active = (int(self.vad.current_segment.start)
                  if not final and self.vad.is_speech_detected() else None)
        config = getattr(self.vad, 'config', None)
        min_speech = (config.silero_vad.min_speech_duration if config else .1)
        guard = int(min_speech * 16000) + 2 * 512
        while self._awaiting_vad:
            phrase = self._awaiting_vad[0]
            start, end = phrase['start_sample'], phrase['end_sample']
            included = [(max(a, start), min(b, end))
                        for a, b in self._completed if a < end and b > start]
            settled = (final or (self._received >= end + guard
                       and (active is None or active >= end)))
            if not included and not settled:
                break
            phrase['vad_segments'] = included
            phrase['vad_start_sample'] = included[0][0] if included else None
            phrase['vad_end_sample'] = included[-1][1] if included else None
            ready.append(phrase)
            self._awaiting_vad.pop(0)
        floor = (self._awaiting_vad[0]['start_sample']
                 if self._awaiting_vad else self._previous_end)
        self._completed = [(a, b) for a, b in self._completed if b > floor]
        # Заводской VAD закрывает длинный сегмент на 60 с. Незакрытая
        # очередь тоже ограничена: ошибка вместо бесконечного роста памяти.
        if sum(len(p['samples']) for p in self._awaiting_vad) > 60 * 16000 + self.max_buffer_samples:
            raise VoiceError('VAD не завершил сегмент в пределах защитного буфера.')
        return ready

    def _phrase_start(self, speech_start):
        # Не отрезать samples до обнаруженной речи и между VAD-группами.
        return self._previous_end

    def _trim(self):
        # Можно освободить только звук, уже выданный вызывающему для ASR.
        keep = self._previous_end
        if keep > self._head:
            self._audio = self._audio[keep - self._head:].copy()
            self._head = keep

    def push(self, samples):
        if self.finished:
            raise VoiceError('Поток распознавания уже завершён.')
        samples = np.asarray(samples, dtype=np.float32)
        if samples.ndim != 1 or not len(samples) or not np.isfinite(samples).all():
            raise VoiceError('Неверные samples аудиопотока.')
        phrases = []
        # Даже большой аппаратный пакет проходит VAD малыми блоками.
        for position in range(0, len(samples), 512):
            part = samples[position:position + 512]
            if len(self._audio) + len(part) > self.max_buffer_samples:
                # Это защитный лимит памяти кандидата, НЕ граница слова и НЕ
                # заявленный предел GigaAM. Незавершённую речь не разрезаем.
                raise VoiceError('Длинная непрерывная речь превышает проверенный буфер кандидата. Переключение ASR заблокировано.')
            self._audio = np.concatenate((self._audio, part))
            self._received += len(part)
            self._vad_tail = np.concatenate((self._vad_tail, part))
            if len(self._vad_tail) >= 512:
                self.vad.accept_waveform(self._vad_tail[:512])
                self._vad_tail = self._vad_tail[512:].copy()
            self._collect()
            phrases.extend(self._ready())
            self._trim()
        return phrases

    def finish(self):
        if self.finished:
            return []
        self.finished = True
        if len(self._vad_tail):
            # Только вход детектора дополняется до 512; ASR/WAV получают
            # исключительно исходные samples до self._received.
            self.vad.accept_waveform(np.pad(self._vad_tail, (0, 512 - len(self._vad_tail))))
            self._vad_tail = np.empty(0, dtype=np.float32)
        self.vad.flush()
        self._collect()
        return self._ready(final=True)

    def decode(self, phrase):
        # Тихий кусок учтён в разметке, но ни один его sample не идёт в ASR.
        if not any(a < phrase['end_sample'] and b > phrase['start_sample']
                   for a, b in phrase['vad_segments']):
            return ''
        with _decode_lock:
            stream = self.recognizer.create_stream()
            stream.accept_waveform(16000, phrase['samples'])
            self.recognizer.decode_stream(stream)
            return _space_cyrillic_words(clean_transcript(stream.result.text))


def create_vad_phrase_transcriber(models: Path):
    """Только явный локальный кандидат с проверкой всех трёх ресурсов; без загрузок."""
    import hashlib
    files = {
        'vad': (models / 'silero/silero_vad.onnx',
                '9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6'),
        'model': (models / 'gigaam-official-verified/model.int8.onnx',
                  '0f61ec8ca69517cb68e24531c5000053b80ab84cf7071cc294571edfae493462'),
        'tokens': (models / 'gigaam-v4-ctc-e2e/tokens.txt',
                   'c6a37fab667d53c37e66835c90083808daa116c3993c5e93ce518b5a3896de6e'),
    }
    for path, digest in files.values():
        if not path.is_file() or path.is_symlink():
            raise VoiceError('Локальный ресурс речевого кандидата не готов.')
        with path.open('rb') as handle:
            if hashlib.file_digest(handle, 'sha256').hexdigest() != digest:
                raise VoiceError('Контрольная сумма речевого кандидата не совпала.')
    import sherpa_onnx
    config = sherpa_onnx.VadModelConfig()
    config.sample_rate = 16000
    config.silero_vad.model = str(files['vad'][0])
    config.silero_vad.threshold = .5
    config.silero_vad.min_speech_duration = .1
    config.silero_vad.min_silence_duration = .1
    # Выше рабочего окна 28 с и защитного буфера: штатный VAD не меняет
    # критерий тишины прежде нашего выбора паузы/тихой точки.
    config.silero_vad.max_speech_duration = 60
    vad = sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=40)
    recognizer = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(
        model=str(files['model'][0]), tokens=str(files['tokens'][0]),
        num_threads=2, sample_rate=16000, feature_dim=64,
        decoding_method='greedy_search', provider='cpu')
    return VadPhraseTranscriber(vad, recognizer)


def _load_recognizer(*, local_only=False):
    global _recognizer
    with _load_lock:
        if _recognizer is None:
            _recognizer = _create_recognizer(local_only=local_only)
        return _recognizer


def _create_recognizer(*, local_only=False):
    import sherpa_onnx
    if local_only:
        from uchenik.voice.model import model_dir, model_ready
        if not model_ready():
            raise VoiceError('Локальная модель ещё не готова.')
        folder = model_dir()
    else:
        folder = ensure_model()
    files = {name: str(folder / name) for name in MODEL_FILES}
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=files["tokens.txt"],
        encoder=files["encoder.int8.onnx"],
        decoder=files["decoder.onnx"],
        joiner=files["joiner.int8.onnx"],
        num_threads=2,
        provider="cpu",
        sample_rate=16000,
        feature_dim=80,
        decoding_method="greedy_search",
        enable_endpoint_detection=True,
        rule1_min_trailing_silence=2.4,
        rule2_min_trailing_silence=1.2,
        rule3_min_utterance_length=20.0,
        modeling_unit="bpe",
        bpe_vocab=files["bpe.model"],
    )


def _read_wav(path: Path):
    with wave.open(str(path), "rb") as handle:
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())
    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    return samples, rate


def _public(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    if not text or "/" in text or "\\" in text or len(text) > 180:
        text = exc.__class__.__name__
    return f"Не удалось распознать речь: {text}"[:220]


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    if len(args) != 2:
        raise SystemExit(2)
    raise SystemExit(transcribe_cli(args[0], args[1]))


if __name__ == "__main__":
    main()
