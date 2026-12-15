import math

import pytest

from gravai.speakers.embedding import cosine, mean_embedding, normalize, pick_segments, weighted_mean
from tests.speakers.fakes import VOICES, FakeEncoder, FakeWave


def test_cosine_and_normalize():
    assert cosine([1, 0], [0, 1]) == 0.0
    assert cosine([1, 1], [2, 2]) == pytest.approx(1.0)
    assert cosine([0, 0], [1, 0]) == 0.0
    assert math.hypot(*normalize([3, 4])) == pytest.approx(1.0)
    with pytest.raises(ValueError):
        cosine([1, 0], [1, 0, 0])


def test_mean_embedding_is_renormalized():
    mean = mean_embedding([[1, 0], [0, 1]])
    assert mean == pytest.approx([math.sqrt(0.5), math.sqrt(0.5)])
    assert weighted_mean([[1, 0], [0, 1]], [3, 1])[0] > 0.9


def test_pick_segments_keeps_long_ones_capped():
    segments = [(0, 0.5), (1, 3), (5, 30), (40, 41)]
    assert pick_segments(segments, min_s=1.0, max_s=10.0, max_n=2) == [(1, 3), (5, 15)]


def test_embed_segments_weights_by_duration():
    wave = FakeWave([(0, 8, "ana"), (8, 10, "bruno")])
    emb = FakeEncoder().embed_segments(wave, [(0, 8), (8, 10), (9.5, 9.9)])
    assert cosine(emb, VOICES["ana"]) > cosine(emb, VOICES["bruno"]) > 0
    assert FakeEncoder().embed_segments(wave, [(0, 0.5)]) is None
