"""Whisper on the speech only, in chunks (gravai/speakers/chunks.py)."""

import math
import shutil
import wave

import pytest

from gravai.speakers import chunks
from gravai.speakers.diarization import Turn


def test_merge_spans_joins_short_pauses_only():
    assert chunks.merge_spans([(5, 6), (0, 2), (2.5, 4), (9, 10)], join_gap_s=1.0) == [(0, 6), (9, 10)]


def test_pack_chunks_never_passes_max_and_cuts_between_regions():
    regions = [(0, 10), (11, 20), (21, 30), (60, 62)]
    assert chunks.pack_chunks(regions, max_s=25) == [(0, 20), (21, 30), (60, 62)]


def test_pack_chunks_splits_a_long_region_in_equal_pieces_and_pads_within_the_audio():
    assert chunks.pack_chunks([(0, 60)], max_s=25) == [(0, 20), (20, 40), (40, 60)]
    assert chunks.pack_chunks([(0.1, 5), (40, 41)], max_s=25, pad_s=0.3, total_s=41.1) == [
        (0.0, 5.3),
        (39.7, 41.1),
    ]


def test_shift_segment_moves_words_and_drops_what_starts_in_the_padding():
    segment = {"start": 1.0, "end": 9.0, "text": " oi", "words": [{"word": " oi", "start": 1.0, "end": 1.5}]}
    moved = chunks.shift_segment(segment, 100.0, chunk_s=8.0)
    assert (moved["start"], moved["end"]) == (101.0, 108.0)  # the end is clipped to the chunk
    assert moved["words"] == [{"word": " oi", "start": 101.0, "end": 101.5}]
    assert chunks.shift_segment({"start": 8.2, "end": 8.9, "text": " x"}, 100.0, chunk_s=8.0) is None


def _tone_wav(path, speech: list[tuple[float, float]], total_s: float, rate=16000):
    """Silence with 440 Hz tones where somebody 'speaks'."""
    samples = []
    for i in range(int(total_s * rate)):
        t = i / rate
        on = any(s <= t < e for s, e in speech)
        samples.append(int(12000 * math.sin(2 * math.pi * 440 * t)) if on else 0)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(s.to_bytes(2, "little", signed=True) for s in samples))


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_transcribe_by_turns_sends_only_the_speech_and_puts_it_back_on_the_timeline(tmp_path):
    src = tmp_path / "main.wav"
    _tone_wav(src, [(2, 6), (50, 53)], total_s=60)  # 44 s of silence in the middle is never sent
    calls = []

    def whisper(path, language):
        with wave.open(path) as w:
            calls.append(round(w.getnframes() / w.getframerate(), 1))
        return [
            {
                "start": 0.5,
                "end": 1.5,
                "text": f" fala {len(calls)}",
                "words": [{"word": " fala", "start": 0.5, "end": 1.0}],
            }
        ]

    stats = {}
    turns = [Turn(2.0, 6.0, "S0"), Turn(50.0, 53.0, "S1")]
    segments = chunks.transcribe_by_turns(str(src), turns, "pt", whisper, pad_s=0.3, stats=stats)

    # Two chunks, 0.3 s of padding on each side (the energy VAD frames are 30 ms: a few ms of slack).
    assert calls == pytest.approx([4.6, 3.6], abs=0.1)
    assert [s["text"] for s in segments] == [" fala 1", " fala 2"]
    assert [s["start"] for s in segments] == pytest.approx([2.2, 50.2], abs=0.05)
    assert segments[1]["words"][0]["start"] == pytest.approx(50.2, abs=0.05)
    assert stats["chunks"] == 2 and stats["sent_s"] == pytest.approx(8.2, abs=0.2) and stats["audio_s"] == 60.0


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_transcribe_by_turns_also_sends_speech_the_diarization_missed(tmp_path):
    src = tmp_path / "main.wav"
    _tone_wav(src, [(2, 6), (30, 33)], total_s=40)
    calls = []

    def whisper(path, language):
        calls.append(path)
        return []

    chunks.transcribe_by_turns(str(src), [Turn(2.0, 6.0, "S0")], "pt", whisper)  # no turn at 30–33 s
    assert len(calls) == 2
    chunks.transcribe_by_turns(str(src), [Turn(2.0, 6.0, "S0")], "pt", whisper, use_energy=False)
    assert len(calls) == 3


def test_looks_skipped_is_a_long_segment_with_almost_no_words():
    assert chunks.looks_skipped({"start": 213.1, "end": 230.6, "text": " Está muito cortada?"})  # R1
    assert not chunks.looks_skipped({"start": 0.0, "end": 8.0, "text": " " + "palavra " * 16})
    assert not chunks.looks_skipped({"start": 0.0, "end": 3.0, "text": " Sim."})  # short: just a short answer


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_a_skipped_segment_is_sent_again_alone_and_replaced_when_it_has_more_words(tmp_path):
    src = tmp_path / "main.wav"
    _tone_wav(src, [(1, 21)], total_s=22)
    calls = []

    def whisper(path, language):
        with wave.open(path) as w:
            seconds = w.getnframes() / w.getframerate()
        calls.append(round(seconds, 1))
        if len(calls) == 1:  # the chunk: whisper jumps from 2 s to 19 s and keeps only the last words
            return [{"start": 0.5, "end": 2.0, "text": " Começo."}, {"start": 2.0, "end": 19.0, "text": " Tá cortada?"}]
        return [{"start": 0.2, "end": 16.0, "text": " " + "fala do Gustavo " * 12 + "Tá cortada?"}]

    stats = {}
    segments = chunks.transcribe_by_turns(str(src), [Turn(1.0, 21.0, "S0")], "pt", whisper, stats=stats)

    assert len(calls) == 2 and calls[1] == pytest.approx(17.6, abs=0.2)  # only the skipped span, padded
    assert segments[0]["text"] == " Começo." and "Gustavo" in segments[1]["text"]
    assert stats["repair_tried"] == 1 and stats["repaired"] == 1


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_a_repair_with_fewer_words_keeps_the_original(tmp_path):
    src = tmp_path / "main.wav"
    _tone_wav(src, [(1, 21)], total_s=22)

    def whisper(path, language):
        with wave.open(path) as w:
            seconds = w.getnframes() / w.getframerate()
        if seconds > 18:
            return [{"start": 1.0, "end": 19.0, "text": " Só isso aqui mesmo."}]
        return []

    stats = {}
    segments = chunks.transcribe_by_turns(str(src), [Turn(1.0, 21.0, "S0")], "pt", whisper, stats=stats)
    assert [s["text"] for s in segments] == [" Só isso aqui mesmo."]
    assert stats["repair_tried"] == 1 and stats["repaired"] == 0
