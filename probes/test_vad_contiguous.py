"""Новый контракт: VAD размечает разрезы, но не отбирает звук для ASR."""
from types import SimpleNamespace
import numpy as np
import pytest
from test_vad_phrases import subject, events_seconds
from uchenik.voice.audio import VoiceError


def collect(transcriber, samples, packet=1600):
    chunks = []
    for pos in range(0, len(samples), packet):
        chunks.extend(transcriber.push(samples[pos:pos + packet]))
        assert transcriber.buffered_samples <= transcriber.max_buffer_samples
    chunks.extend(transcriber.finish())
    assert transcriber.finish() == []
    return chunks


def assert_partition(chunks, samples):
    assert chunks
    assert chunks[0]['start_sample'] == 0
    assert chunks[-1]['end_sample'] == len(samples)
    assert chunks[-1]['final']
    for index, chunk in enumerate(chunks):
        assert 0 < len(chunk['samples']) <= 28 * 16000
        assert chunk['end_sample'] - chunk['start_sample'] == len(chunk['samples'])
        if index:
            assert chunk['start_sample'] == chunks[index - 1]['end_sample']
        assert chunk['samples'].tobytes() == samples[chunk['start_sample']:chunk['end_sample']].tobytes()
    assert np.concatenate([chunk['samples'] for chunk in chunks]).tobytes() == samples.tobytes()


@pytest.mark.parametrize('spans', [[(7.484, 7.74)], [], [(1, 2), (2.75, 4)]])
def test_short_input_keeps_unmarked_start_gaps_and_tail(spans):
    transcriber, _, decoder = subject(events_seconds(spans))
    samples = np.arange(9 * 16000 + 123, dtype=np.float32)
    chunks = collect(transcriber, samples, packet=273)
    assert_partition(chunks, samples)
    decoder.decode_stream.assert_not_called()
    for chunk in chunks:
        transcriber.decode(chunk)
    assert decoder.decode_stream.call_count == sum(bool(c['vad_segments']) for c in chunks)


@pytest.mark.parametrize('seconds', [30, 75, 200])
def test_vad_negative_audio_never_reaches_asr(seconds):
    transcriber, _, decoder = subject()
    samples = np.zeros(seconds * 16000 + 117, dtype=np.float32)
    chunks = collect(transcriber, samples)
    assert_partition(chunks, samples)
    assert all(chunk['vad_segments'] == [] for chunk in chunks)
    for chunk in chunks:
        assert transcriber.decode(chunk) == ''
    decoder.create_stream.assert_not_called()
    decoder.decode_stream.assert_not_called()


def test_pause_midpoint_does_not_delete_next_piece_or_leading_audio():
    transcriber, _, _ = subject(events_seconds([(1, 2), (3, 4)]))
    samples = np.arange(5 * 16000, dtype=np.float32)
    chunks = collect(transcriber, samples)
    assert_partition(chunks, samples)
    assert chunks[0]['end_sample'] == int(2.5 * 16000)
    assert chunks[1]['start_sample'] == int(2.5 * 16000)
    pause = chunks[0]['cut_pause']
    assert chunks[0]['end_sample'] - pause['start_sample'] >= transcriber._pad
    assert pause['end_sample'] - chunks[0]['end_sample'] >= transcriber._pad


def test_late_vad_event_may_start_before_already_emitted_cut():
    transcriber, _, _ = subject(events_seconds([(2, 65)]))
    samples = np.ones(70 * 16000 + 3, dtype=np.float32)
    samples[20 * 16000:20 * 16000 + 640] = .001
    chunks = collect(transcriber, samples)
    assert_partition(chunks, samples)


def test_long_initial_and_final_silence_are_not_trimmed():
    transcriber, _, _ = subject(events_seconds([(70, 71)]))
    samples = np.arange(100 * 16000 + 301, dtype=np.float32)
    assert_partition(collect(transcriber, samples), samples)


def test_continuous_speech_retains_quiet_window_cut_and_all_audio():
    transcriber, _, _ = subject(active=0)
    samples = np.ones(65 * 16000, dtype=np.float32)
    samples[20 * 16000:20 * 16000 + 640] = .001
    chunks = collect(transcriber, samples)
    assert_partition(chunks, samples)
    assert chunks[0]['cut_kind'] == 'quiet_speech'
    assert 20 * 16000 <= chunks[0]['end_sample'] <= 20 * 16000 + 640


def test_unfinished_interval_includes_every_unemitted_sample():
    transcriber, _, _ = subject()
    transcriber.push(np.zeros(16003, dtype=np.float32))
    assert transcriber.unfinished_interval == (0, 16003)
    transcriber.finish()
    assert transcriber.unfinished_interval is None


def test_flush_once_and_no_padded_samples_reach_asr():
    transcriber, vad, _ = subject(active=0)
    sizes = []
    original = vad.accept_waveform
    def accept(samples):
        sizes.append(len(samples))
        original(samples)
    vad.accept_waveform = accept
    samples = np.arange(17003, dtype=np.float32)
    assert_partition(collect(transcriber, samples, packet=273), samples)
    assert set(sizes) == {512}
    assert vad.flushes == 1


def test_reset_discards_only_explicitly_cancelled_audio():
    transcriber, vad, decoder = subject()
    transcriber.push(np.ones(16003, dtype=np.float32))
    transcriber.reset()
    assert vad.flushes == 0
    decoder.decode_stream.assert_not_called()
    samples = np.full(3200, .5, dtype=np.float32)
    assert_partition(collect(transcriber, samples), samples)


def test_invalid_or_overlapping_vad_indices_still_fail_closed():
    for events in ([(-1, 100, 512)], events_seconds([(0, 1), (.9, 2)])):
        transcriber, _, decoder = subject(events)
        with pytest.raises(VoiceError):
            transcriber.push(np.ones(3 * 16000, dtype=np.float32))
        decoder.decode_stream.assert_not_called()


def test_nonfinite_input_and_explicit_tiny_buffer_still_rejected():
    transcriber, _, _ = subject()
    with pytest.raises(VoiceError):
        transcriber.push([float('nan')])
    transcriber, _, decoder = subject(active=0, max_buffer_samples=32000)
    transcriber.push(np.ones(32000, dtype=np.float32))
    with pytest.raises(VoiceError, match='Длинная непрерывная речь'):
        transcriber.push(np.ones(1, dtype=np.float32))
    decoder.decode_stream.assert_not_called()


def test_only_completed_segments_allow_decode_and_full_chunk_is_kept():
    transcriber, vad, decoder = subject(events_seconds([(2, 40)]))
    samples = np.arange(41 * 16000, dtype=np.float32)
    chunks = transcriber.push(samples[:30 * 16000])
    # До закрытия длинного сегмента могут выдаваться тихие куски.
    for chunk in chunks:
        assert not chunk['vad_segments']
        assert transcriber.decode(chunk) == ''
    decoder.create_stream.assert_not_called()
    chunks += transcriber.push(samples[30 * 16000:]) + transcriber.finish()
    assert_partition(chunks, samples)
    expected_decodes = 0
    for chunk in chunks:
        calls = decoder.decode_stream.call_count
        result = transcriber.decode(chunk)
        overlaps = chunk['start_sample'] < 40 * 16000 and chunk['end_sample'] > 2 * 16000
        assert bool(chunk['vad_segments']) == overlaps
        if overlaps:
            expected_decodes += 1
            assert decoder.decode_stream.call_count == calls + 1
            supplied = decoder.create_stream.return_value.accept_waveform.call_args.args[1]
            assert supplied.tobytes() == chunk['samples'].tobytes()
        else:
            assert result == ''
            assert decoder.decode_stream.call_count == calls
    assert expected_decodes > 0
    assert decoder.decode_stream.call_count == expected_decodes


def test_completed_segment_touching_boundary_is_not_an_overlap():
    transcriber, _, decoder = subject()
    phrase = {'start_sample': 100, 'end_sample': 200,
              'samples': np.ones(100, dtype=np.float32),
              'vad_segments': [(0, 100), (200, 300)]}
    assert transcriber.decode(phrase) == ''
    decoder.create_stream.assert_not_called()


def test_reset_also_drops_chunks_waiting_for_completed_vad():
    transcriber, _, decoder = subject(active=0)
    assert transcriber.push(np.ones(30 * 16000, dtype=np.float32)) == []
    assert transcriber._awaiting_vad
    transcriber.reset()
    assert transcriber._awaiting_vad == []
    assert transcriber._completed == []
    assert transcriber.finish() == []
    decoder.decode_stream.assert_not_called()
