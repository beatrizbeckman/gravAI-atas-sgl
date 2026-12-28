"""
Whisper on the speech only, in short chunks, instead of the whole track at once.

Why (R1, 27/12): on a whole meeting whisper.cpp sometimes jumps over speech. It
closed one 20 s segment on the last sentence and dropped a quieter participant
(4–6 dB below the others) who spoke before it; the same 30 s sent alone came out
right. It also writes subtitle credits on long silences ("Legenda por…").

A skip still leaves a mark: one long segment with very few words (17.5 s and
"Está muito cortada?" in R1). Such a segment is sent again on its own, and its
new text replaces the old one when it has more words.

So the audio is cut where somebody speaks: the diarization turns, joined with an
energy VAD (the diarization misses some speech, mostly in overlaps), merged when
the pause between them is short and packed into chunks of at most max_s seconds,
cut only between regions. Each chunk goes to whisper on its own and its segments
(and words) are moved back to the meeting timeline. Silence longer than the
packing allows is never sent.

numpy comes with the "speakers" extra; it is imported inside the functions.
"""

import os
import tempfile
import wave as wavelib
from collections.abc import Callable, Iterable

from gravai.speakers import audio

Span = tuple[float, float]

# A segment this long with fewer words per second than this is a whisper skip (normal speech: 2–3 words/s).
SKIP_MIN_S = 6.0
SKIP_MAX_WORDS_PER_S = 0.6


def merge_spans(spans: Iterable[Span], join_gap_s: float) -> list[Span]:
    """Sorted spans, joined when the gap between them is at most join_gap_s."""
    merged: list[list[float]] = []
    for start, end in sorted((float(s), float(e)) for s, e in spans if e > s):
        if merged and start - merged[-1][1] <= join_gap_s:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def pack_chunks(regions: list[Span], max_s: float, pad_s: float = 0.0, total_s: float | None = None) -> list[Span]:
    """
    Groups consecutive speech regions into chunks of at most max_s, cutting only
    between regions; a region longer than max_s is split into equal pieces. Each
    chunk is widened by pad_s (clamped to [0, total_s]) so no word is cut at the edge.
    """
    pieces: list[Span] = []
    for start, end in regions:
        n = max(1, int(-(-(end - start) // max_s)))  # ceil
        step = (end - start) / n
        pieces += [(start + i * step, start + (i + 1) * step) for i in range(n)]

    chunks: list[list[float]] = []
    for start, end in pieces:
        if chunks and end - chunks[-1][0] <= max_s:
            chunks[-1][1] = end
        else:
            chunks.append([start, end])
    limit = float("inf") if total_s is None else total_s
    return [(max(0.0, s - pad_s), min(limit, e + pad_s)) for s, e in chunks]


def energy_regions(wave, frame_s: float = 0.03) -> list[Span]:
    """Speech regions by frame energy (the same rule as audio.speech_seconds)."""
    db, size = audio._frame_db(wave, frame_s)
    mask = audio._speech_mask(db)
    step = size / audio.SAMPLE_RATE
    regions: list[Span] = []
    start = None
    for i, speech in enumerate(mask):
        if speech and start is None:
            start = i * step
        elif not speech and start is not None:
            regions.append((start, i * step))
            start = None
    if start is not None:
        regions.append((start, len(mask) * step))
    return regions


def shift_segment(segment: dict, offset: float, chunk_s: float) -> dict | None:
    """The segment (and its words) moved by offset; None when it starts after the chunk (padding)."""
    start = float(segment.get("start", 0.0))
    if start >= chunk_s:
        return None
    moved = dict(segment)
    moved["start"] = round(offset + start, 3)
    moved["end"] = round(offset + min(float(segment.get("end", start)), chunk_s), 3)
    if segment.get("words"):
        moved["words"] = [
            {**w, "start": round(offset + float(w["start"]), 3), "end": round(offset + float(w["end"]), 3)}
            for w in segment["words"]
            if "start" in w and "end" in w
        ]
    return moved


def looks_skipped(segment: dict) -> bool:
    """A long segment with almost no words: whisper jumped over speech (see SKIP_*)."""
    length = float(segment.get("end", 0.0)) - float(segment.get("start", 0.0))
    return length >= SKIP_MIN_S and len(segment.get("text", "").split()) / length < SKIP_MAX_WORDS_PER_S


def _word_count(segments: list[dict]) -> int:
    return sum(len(s.get("text", "").split()) for s in segments)


def _write_wav16k(samples, path: str) -> None:
    import numpy as np

    pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767.0).astype("<i2")
    with wavelib.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(audio.SAMPLE_RATE)
        w.writeframes(pcm.tobytes())


def transcribe_by_turns(
    wav_path: str,
    turns: Iterable,
    language: str | None,
    transcribe: Callable[[str, str | None], list[dict]],
    *,
    max_s: float = 25.0,
    join_gap_s: float = 1.0,
    pad_s: float = 0.3,
    use_energy: bool = True,
    repair: bool = True,
    stats: dict | None = None,
) -> list[dict]:
    """
    Whisper segments of the speech in wav_path, on the meeting timeline. turns:
    anything with .start/.end (diarization turns). transcribe(wav, language) is
    whisper on one file. repair sends a skipped segment (looks_skipped) again on
    its own. stats gets the number of chunks, the seconds sent and the repairs.
    """
    with tempfile.TemporaryDirectory(prefix="gravai_chunks_") as work:
        wave = audio.load_wave(audio.to_wav16k_mono(wav_path, os.path.join(work, "all_16k.wav")))
        total_s = len(wave) / audio.SAMPLE_RATE
        spans = [(float(t.start), float(t.end)) for t in turns]
        if use_energy:
            spans += energy_regions(wave)
        chunks = pack_chunks(merge_spans(spans, join_gap_s), max_s, pad_s, total_s)

        def run(start: float, end: float, name: str) -> list[dict]:
            piece = os.path.join(work, f"{name}.wav")
            _write_wav16k(audio.crop(wave, start, end), piece)
            try:
                found = transcribe(piece, language)
            finally:
                audio.remove_file(piece)
            return [m for m in (shift_segment(x, start, end - start) for x in found) if m is not None]

        segments: list[dict] = []
        repaired = tried = 0
        for i, (start, end) in enumerate(chunks):
            for segment in run(start, end, f"chunk_{i:04d}"):
                if repair and looks_skipped(segment):
                    tried += 1
                    again = run(
                        max(0.0, segment["start"] - pad_s), min(total_s, segment["end"] + pad_s), f"repair_{tried:04d}"
                    )
                    if _word_count(again) > _word_count([segment]):
                        repaired += 1
                        segments += again
                        continue
                segments.append(segment)
    if stats is not None:
        stats.update(
            chunks=len(chunks),
            sent_s=round(sum(e - s for s, e in chunks), 1),
            audio_s=round(total_s, 1),
            repair_tried=tried,
            repaired=repaired,
        )
    for i, segment in enumerate(segments):
        segment["id"] = i
    return segments
