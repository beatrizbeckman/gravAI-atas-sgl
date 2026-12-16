"""
Speaker diarization with pyannote ("who spoke when", without names) and RTTM files.

Production supports pyannote.audio 4.x (speaker-diarization-community-1). Its
output has both speaker_diarization (overlapping turns, for the DER) and
exclusive_speaker_diarization (one speaker at a time, for the alignment with
the transcript). The 3.x pipelines return a single Annotation; for them the
exclusive turns are derived here (exclusive_turns).

pyannote and torch are imported only inside get_pipeline() and diarize().
"""

import os
import tempfile
import time
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import pairwise

from gravai.speakers import audio
from gravai.speakers.config import SpeakerSettings
from gravai.speakers.errors import SpeakerModelsUnavailable


@dataclass(frozen=True)
class Turn:
    start: float
    end: float
    label: str


@dataclass
class DiarizationResult:
    turns: list[Turn]  # with overlap (speaker_diarization)
    exclusive: list[Turn]  # one speaker at a time (exclusive_speaker_diarization, or derived)
    labels: list[str]  # in order of first speech
    model: str
    seconds: float = 0.0  # processing time
    audio_seconds: float = 0.0
    extra: dict = field(default_factory=dict)


def labels_in_order(turns: list[Turn]) -> list[str]:
    labels: list[str] = []
    for t in sorted(turns, key=lambda t: (t.start, t.end, t.label)):
        if t.label not in labels:
            labels.append(t.label)
    return labels


def exclusive_turns(turns: list[Turn]) -> list[Turn]:
    """
    One speaker per instant: where turns overlap, the instant goes to the turn
    that started last (the one interrupting). Adjacent pieces of the same label
    are joined back.
    """
    bounds = sorted({t.start for t in turns} | {t.end for t in turns})
    pieces: list[Turn] = []
    for a, b in pairwise(bounds):
        active = [t for t in turns if t.start <= a and t.end >= b and t.end > t.start]
        if not active:
            continue
        winner = max(active, key=lambda t: (t.start, t.label))
        last = pieces[-1] if pieces else None
        if last and last.label == winner.label and abs(last.end - a) < 1e-9:
            pieces[-1] = Turn(last.start, b, last.label)
        else:
            pieces.append(Turn(a, b, winner.label))
    return pieces


def _annotation_turns(annotation) -> list[Turn]:
    turns = [
        Turn(round(float(segment.start), 3), round(float(segment.end), 3), str(label))
        for segment, _, label in annotation.itertracks(yield_label=True)
    ]
    return sorted(turns, key=lambda t: (t.start, t.end, t.label))


def result_from_output(output, model: str, seconds: float = 0.0, audio_seconds: float = 0.0) -> DiarizationResult:
    """Builds the result from a pyannote 4.x DiarizeOutput or a 3.x Annotation."""
    if hasattr(output, "speaker_diarization"):
        turns = _annotation_turns(output.speaker_diarization)
        exclusive_annotation = getattr(output, "exclusive_speaker_diarization", None)
        exclusive = _annotation_turns(exclusive_annotation) if exclusive_annotation is not None else None
    else:
        turns = _annotation_turns(output)
        exclusive = None
    if exclusive is None:
        exclusive = exclusive_turns(turns)
    return DiarizationResult(
        turns=turns,
        exclusive=exclusive,
        labels=labels_in_order(turns),
        model=model,
        seconds=round(seconds, 3),
        audio_seconds=round(audio_seconds, 3),
    )


@lru_cache(maxsize=1)
def get_pipeline():
    """The diarization pipeline, loaded once. SpeakerModelsUnavailable when it cannot be loaded."""
    try:
        import torch
        from pyannote.audio import Pipeline
    except ImportError as exc:
        raise SpeakerModelsUnavailable(f"the 'speakers' extra is not installed: {exc}") from exc

    settings = SpeakerSettings()
    model = settings.SPEAKERS_DIARIZATION_MODEL
    torch.set_num_threads(settings.SPEAKERS_THREADS)
    try:
        pipeline = Pipeline.from_pretrained(model, token=settings.HF_TOKEN or None)
    except Exception as exc:  # network, gated repository, missing cache: all mean "not available here"
        raise SpeakerModelsUnavailable(f"could not load {model}: {exc.__class__.__name__}: {exc}") from exc
    if pipeline is None:
        raise SpeakerModelsUnavailable(f"could not load {model}: accept its terms on Hugging Face and set HF_TOKEN")
    pipeline.model_id = model
    return pipeline


def _pipeline_input(wave) -> dict:
    """The in-memory audio pyannote takes: a (channel, time) tensor and its sample rate."""
    import torch

    return {"waveform": torch.from_numpy(wave).reshape(1, -1), "sample_rate": audio.SAMPLE_RATE}


def diarize(
    wav_path: str,
    num_speakers: int | None = None,
    min_speakers: int | None = None,
    max_speakers: int | None = None,
) -> DiarizationResult:
    """
    Diarizes a WAV file. The audio goes to pyannote in memory ({"waveform", "sample_rate"}),
    so pyannote's own decoder (torchcodec) is not involved. Files that are not 16 kHz mono
    are converted first.

    The pipeline gets the speaker counts as keyword arguments; the speaker
    identification passes min_speakers=1 and max_speakers=people + 1 (a bound, not
    an exact count: someone may stay silent and someone not listed may speak).
    """
    try:
        wave = audio.load_wave(wav_path)
    except audio.InvalidAudio:
        with tempfile.TemporaryDirectory() as tmp:
            wave = audio.load_wave(audio.to_wav16k_mono(wav_path, os.path.join(tmp, "audio16k.wav")))

    pipeline = get_pipeline()
    kwargs = {"num_speakers": num_speakers, "min_speakers": min_speakers, "max_speakers": max_speakers}
    kwargs = {k: v for k, v in kwargs.items() if v is not None}
    started = time.perf_counter()
    output = pipeline(_pipeline_input(wave), **kwargs)
    model = getattr(pipeline, "model_id", SpeakerSettings().SPEAKERS_DIARIZATION_MODEL)
    result = result_from_output(output, model, time.perf_counter() - started, len(wave) / audio.SAMPLE_RATE)
    result.extra["kwargs"] = kwargs
    return result


# ----------------------------------------------------------------- RTTM


def write_rttm(result: DiarizationResult, path: str, uri: str, exclusive: bool = False) -> None:
    """One SPEAKER line per turn. Spaces are not allowed in RTTM fields, so they become '_'."""
    uri = uri.replace(" ", "_")
    lines = [
        f"SPEAKER {uri} 1 {t.start:.3f} {t.end - t.start:.3f} <NA> <NA> {t.label.replace(' ', '_')} <NA> <NA>\n"
        for t in (result.exclusive if exclusive else result.turns)
    ]
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(lines)


def read_rttm(path: str) -> dict[str, list[Turn]]:
    """uri -> turns (sorted), from the SPEAKER lines of an RTTM file."""
    by_uri: dict[str, list[Turn]] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            fields = line.split()
            if len(fields) < 8 or fields[0] != "SPEAKER":
                continue
            start, duration = float(fields[3]), float(fields[4])
            by_uri.setdefault(fields[1], []).append(Turn(start, round(start + duration, 3), fields[7]))
    return {uri: sorted(turns, key=lambda t: (t.start, t.end, t.label)) for uri, turns in by_uri.items()}
