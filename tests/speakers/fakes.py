"""
Stand-ins for the models, so the speaker identification is tested without
torch, pyannote or speechbrain (PARTE2.md, section 9).

A FakeWave is a meeting described as "who speaks when"; slicing it (what
audio.crop does) gives a FakeClip of that time span, and the FakeEncoder
returns the fixed voice vector of whoever speaks the most in the clip.
"""

import math
from dataclasses import dataclass

from gravai.speakers.audio import SAMPLE_RATE
from gravai.speakers.diarization import DiarizationResult, Turn, labels_in_order
from gravai.speakers.embedding import SegmentEmbedder

FAKE_MODEL = "fake/ecapa"

# 5-dimensional voices: the four people are orthogonal; "estranho" (not enrolled) is equally far from all.
VOICES = {
    "ana": [1.0, 0.0, 0.0, 0.0, 0.0],
    "bruno": [0.0, 1.0, 0.0, 0.0, 0.0],
    "carla": [0.0, 0.0, 1.0, 0.0, 0.0],
    "davi": [0.0, 0.0, 0.0, 1.0, 0.0],
    "estranho": [0.3, 0.3, 0.3, 0.3, 0.8],
    "silence": [0.0, 0.0, 0.0, 0.0, 1.0],
}


def vec(**components: float) -> list[float]:
    """A 5-d vector from named axes: vec(ana=0.7, bruno=0.6, rest=...)."""
    axes = ["ana", "bruno", "carla", "davi", "rest"]
    return [components.get(a, 0.0) for a in axes]


def unit_vec(**components: float) -> list[float]:
    """Like vec, with the 'rest' axis filled so that the norm is 1 (cosines equal the given components)."""
    v = vec(**components)
    v[4] = math.sqrt(max(0.0, 1.0 - sum(x * x for x in v[:4])))
    return v


@dataclass(frozen=True)
class FakeClip:
    wave: "FakeWave"
    start: float
    end: float


class FakeWave:
    def __init__(self, timeline: list[tuple[float, float, str]], duration: float | None = None):
        self.timeline = timeline
        self.duration = duration if duration is not None else max(e for _, e, _ in timeline)

    def __len__(self) -> int:
        return round(self.duration * SAMPLE_RATE)

    def __getitem__(self, item: slice) -> FakeClip:
        return FakeClip(self, item.start / SAMPLE_RATE, item.stop / SAMPLE_RATE)


class FakeEncoder(SegmentEmbedder):
    model_id = FAKE_MODEL
    dim = 5

    def __init__(self):
        self.calls = 0

    def embed(self, clip: FakeClip) -> list[float]:
        self.calls += 1
        spoken: dict[str, float] = {}
        for s, e, who in clip.wave.timeline:
            overlap = min(e, clip.end) - max(s, clip.start)
            if overlap > 0:
                spoken[who] = spoken.get(who, 0.0) + overlap
        who = max(spoken, key=spoken.get) if spoken else "silence"
        return list(VOICES[who])


@dataclass(frozen=True)
class FakeSegment:
    start: float
    end: float


class FakeAnnotation:
    """The part of pyannote.core.Annotation the code uses."""

    def __init__(self, turns: list[tuple[float, float, str]]):
        self.turns = turns

    def itertracks(self, yield_label: bool = False):
        for i, (s, e, label) in enumerate(self.turns):
            yield FakeSegment(s, e), i, label


@dataclass
class FakeOutput:
    """pyannote.audio 4.x DiarizeOutput."""

    speaker_diarization: FakeAnnotation
    exclusive_speaker_diarization: FakeAnnotation


class FakePipeline:
    """Returns fixed turns, like Pipeline.__call__ in pyannote.audio 4.x."""

    def __init__(self, turns: list[tuple[float, float, str]], exclusive: list[tuple[float, float, str]] | None = None):
        self.turns, self.exclusive = turns, exclusive if exclusive is not None else turns
        self.calls: list[dict] = []

    def __call__(self, audio, **kwargs) -> FakeOutput:
        assert set(audio) == {"waveform", "sample_rate"}, "pyannote gets the audio in memory"
        self.calls.append(kwargs)
        return FakeOutput(FakeAnnotation(self.turns), FakeAnnotation(self.exclusive))


class FakePipeline3(FakePipeline):
    """pyannote.audio 3.x: the call returns a single Annotation (no exclusive diarization)."""

    def __call__(self, audio, **kwargs) -> FakeAnnotation:
        self.calls.append(kwargs)
        return FakeAnnotation(self.turns)


def fake_result(turns: list[tuple[float, float, str]], model: str = "fake/diarization") -> DiarizationResult:
    """DiarizationResult with no overlap (turns are also the exclusive ones)."""
    t = [Turn(s, e, label) for s, e, label in turns]
    return DiarizationResult(turns=t, exclusive=list(t), labels=labels_in_order(t), model=model, seconds=0.5)
