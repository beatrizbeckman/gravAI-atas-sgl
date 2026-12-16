"""
Voice embeddings (ECAPA-TDNN from SpeechBrain) and the vector math around them.

The vector math is plain Python over sequences of floats, so it works the same
on numpy arrays (what the encoder returns) and on lists (what the tests and the
store use). speechbrain and torch are imported only when the encoder is loaded.
"""

import math
import os
from collections.abc import Sequence
from functools import lru_cache

from gravai.speakers import audio
from gravai.speakers.config import SpeakerSettings
from gravai.speakers.errors import SpeakerModelsUnavailable

MODEL_ID = "speechbrain/spkrec-ecapa-voxceleb"

Vector = Sequence[float]


def normalize(v: Vector) -> list[float]:
    """L2-normalized copy; a zero vector stays zero."""
    values = [float(x) for x in v]
    norm = math.sqrt(sum(x * x for x in values))
    return [x / norm for x in values] if norm > 0 else values


def cosine(a: Vector, b: Vector) -> float:
    if len(a) != len(b):
        raise ValueError(f"vectors of different size: {len(a)} and {len(b)}")
    dot = sum(float(x) * float(y) for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(float(x) ** 2 for x in a))
    nb = math.sqrt(sum(float(y) ** 2 for y in b))
    return dot / (na * nb) if na > 0 and nb > 0 else 0.0


def weighted_mean(vectors: Sequence[Vector], weights: Sequence[float] | None = None) -> list[float]:
    """Mean of the vectors (each L2-normalized first), weighted, then renormalized."""
    if not vectors:
        raise ValueError("no vectors to average")
    weights = list(weights) if weights is not None else [1.0] * len(vectors)
    dim = len(vectors[0])
    total = [0.0] * dim
    for v, w in zip(vectors, weights, strict=True):
        for i, x in enumerate(normalize(v)):
            total[i] += w * x
    return normalize(total)


def mean_embedding(vectors: Sequence[Vector]) -> list[float]:
    """Reference vector of a person: the mean of the enrollment samples, renormalized."""
    return weighted_mean(vectors)


def pick_segments(
    segments: Sequence[tuple[float, float]], min_s: float = 1.0, max_s: float = 10.0, max_n: int = 40
) -> list[tuple[float, float]]:
    """
    The stretches used for a cluster embedding: only those of at least min_s
    (short turns are mostly noise and cross-talk), each cut to its first max_s
    seconds, the max_n longest, in time order.
    """
    long_enough = [(s, min(e, s + max_s)) for s, e in segments if e - s >= min_s]
    longest = sorted(long_enough, key=lambda seg: seg[1] - seg[0], reverse=True)[:max_n]
    return sorted(longest)


class SegmentEmbedder:
    """Shared part of the real encoder and the test fakes: embed() is the only model call."""

    model_id: str = MODEL_ID
    dim: int = 0

    def embed(self, wave) -> list[float]:
        raise NotImplementedError

    def embed_segments(
        self, wave, segments: Sequence[tuple[float, float]], min_s: float = 1.0, max_s: float = 10.0, max_n: int = 40
    ) -> list[float] | None:
        """Duration-weighted mean of the embeddings of the picked segments; None when none is long enough."""
        picked = pick_segments(segments, min_s, max_s, max_n)
        if not picked:
            return None
        vectors = [self.embed(audio.crop(wave, s, e)) for s, e in picked]
        return weighted_mean(vectors, [e - s for s, e in picked])


class VoiceEncoder(SegmentEmbedder):
    """ECAPA-TDNN on CPU. Built by get_encoder(); loading takes a few seconds and ~100 MB of RAM."""

    def __init__(self, model_id: str = MODEL_ID, savedir: str | None = None, threads: int = 4):
        import torch
        from speechbrain.inference.speaker import EncoderClassifier
        from speechbrain.utils.fetching import LocalStrategy

        torch.set_num_threads(threads)
        self._torch = torch
        self.model_id = model_id
        # COPY instead of speechbrain's default SYMLINK into savedir: Windows refuses symlinks to users
        # without the privilege (WinError 1314); the copy (~80 MB) works on every system.
        self._model = EncoderClassifier.from_hparams(
            source=model_id, savedir=savedir, run_opts={"device": "cpu"}, local_strategy=LocalStrategy.COPY
        )
        self.dim = len(self.embed([0.0] * audio.SAMPLE_RATE))

    def embed(self, wave) -> list[float]:
        torch = self._torch
        signal = torch.as_tensor(wave, dtype=torch.float32).reshape(1, -1)
        with torch.inference_mode():
            emb = self._model.encode_batch(signal)
        return normalize(emb.reshape(-1).tolist())


@lru_cache(maxsize=1)
def get_encoder() -> SegmentEmbedder:
    """The voice encoder, loaded once. SpeakerModelsUnavailable when it cannot be loaded."""
    settings = SpeakerSettings()
    model_id = settings.SPEAKERS_EMBEDDING_MODEL
    savedir = os.path.join(settings.HF_HOME, "speechbrain", model_id.split("/")[-1]) if settings.HF_HOME else None
    try:
        return VoiceEncoder(model_id, savedir=savedir, threads=settings.SPEAKERS_THREADS)
    except ImportError as exc:
        raise SpeakerModelsUnavailable(f"the 'speakers' extra is not installed: {exc}") from exc
    except Exception as exc:  # network, missing cache, broken download
        raise SpeakerModelsUnavailable(f"could not load {model_id}: {exc.__class__.__name__}: {exc}") from exc
