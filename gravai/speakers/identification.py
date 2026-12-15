"""
Gives names to the diarization clusters by comparing their voice embedding
with the enrolled voices of the meeting's participants.

Pairing is one to one (a person is at most one cluster) and maximizes the total
cosine similarity (Hungarian algorithm). Maximizing the sum is not enough on its
own: when the diarization splits one voice in two, the sum is larger if the
second piece takes the name of someone who never spoke. So a pair the Hungarian
algorithm proposes is accepted only when it is mutual: the person is the best of
the cluster's row by at least `margin` over the row's second best, the cluster is
the best of the person's column, and the similarity is at least tau.

A cluster left over whose best match (>= tau) is a person already accepted is
that same voice split by the diarization: it is merged into that person (same
name, reason "merged") and never gets another name. Everything else becomes
"Não identificado N", numbered by first speech: admitting it is unknown is better
than giving it the wrong name.

Pure Python: no numpy or scipy needed (the matrices are a handful of rows).
"""

import math
from dataclasses import dataclass

from gravai.speakers.diarization import DiarizationResult
from gravai.speakers.embedding import SegmentEmbedder, Vector, cosine

DEFAULT_UNKNOWN_LABEL = "Não identificado"

# Match.reason values
BELOW_THRESHOLD = "below_threshold"
TOO_SHORT = "too_short"
NO_CANDIDATES = "no_candidates"
BLEED = "bleed"
MERGED = "merged"
AMBIGUOUS = "ambiguous"  # >= tau, but not a mutual best by the margin
NO_TURN = "no_turn"  # transcript with no diarization turn nearby (pipeline)
REMOTE = "remote"  # hybrid: a cluster inside the VAD windows of a remote account (pipeline)

# Match.source values
SOURCE_VOICE = "voice"
SOURCE_TEAMS = "teams"


@dataclass
class Candidate:
    speaker_id: str
    name: str
    external_id: str | None
    embedding: Vector
    sample_ids: tuple[str, ...] = ()  # the samples averaged into embedding (cache key of a result)


@dataclass
class Match:
    label: str  # cluster label ("SPEAKER_00")
    name: str  # enrolled name or "Não identificado N"
    external_id: str | None
    similarity: float | None  # best cosine against the candidates
    identified: bool
    seconds: float  # speech of the cluster
    reason: str | None  # below_threshold | too_short | no_candidates | bleed | merged | ambiguous | no_turn | remote
    source: str = SOURCE_VOICE  # voice (enrolled voice) | teams (the Teams account of a track)

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "name": self.name,
            "external_id": self.external_id,
            "similarity": None if self.similarity is None else round(self.similarity, 4),
            "identified": self.identified,
            "seconds": round(self.seconds, 2),
            "reason": self.reason,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Match":
        return cls(
            label=d["label"],
            name=d["name"],
            external_id=d.get("external_id"),
            similarity=d.get("similarity"),
            identified=bool(d.get("identified")),
            seconds=float(d.get("seconds", 0.0)),
            reason=d.get("reason"),
            source=d.get("source", SOURCE_VOICE),
        )


Clusters = dict[str, tuple[Vector | None, float]]


def cluster_embeddings(wave, result: DiarizationResult, encoder: SegmentEmbedder, min_s: float = 1.0) -> Clusters:
    """
    label -> (embedding or None, seconds of speech), in order of first speech.
    Uses the exclusive turns, so overlapped speech does not mix two voices in one
    vector; the embedding is None when the cluster has no turn of at least min_s.
    """
    clusters: Clusters = {}
    for label in result.labels:
        segments = [(t.start, t.end) for t in result.exclusive if t.label == label]
        seconds = sum(e - s for s, e in segments)
        clusters[label] = (encoder.embed_segments(wave, segments, min_s=min_s), seconds)
    return clusters


def similarity_matrix(clusters: Clusters, candidates: list[Candidate]) -> list[list[float]]:
    """Cosine of every cluster (rows, in the clusters' order) with every candidate; NaN rows for clusters without a vector."""
    return [
        [math.nan] * len(candidates) if emb is None else [cosine(emb, c.embedding) for c in candidates]
        for emb, _ in clusters.values()
    ]


def assign_max(weights: list[list[float]]) -> list[tuple[int, int]]:
    """
    One-to-one assignment of rows to columns with the largest total weight
    (Hungarian algorithm, O(n^2 m)). Works for any rectangular matrix; returns
    min(rows, columns) (row, column) pairs.
    """
    if not weights or not weights[0]:
        return []
    transposed = len(weights) > len(weights[0])
    if transposed:
        weights = [list(col) for col in zip(*weights, strict=True)]
    n, m = len(weights), len(weights[0])
    cost = [[-w for w in row] for row in weights]
    inf = math.inf
    u, v = [0.0] * (n + 1), [0.0] * (m + 1)
    p, way = [0] * (m + 1), [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [inf] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0, delta, j1 = p[j0], inf, 0
            for j in range(1, m + 1):
                if used[j]:
                    continue
                cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                if cur < minv[j]:
                    minv[j], way[j] = cur, j0
                if minv[j] < delta:
                    delta, j1 = minv[j], j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    pairs = [(p[j] - 1, j - 1) for j in range(1, m + 1) if p[j]]
    if transposed:
        pairs = [(col, row) for row, col in pairs]
    return sorted(pairs)


def _in(candidate: Candidate, keys: set[str]) -> bool:
    return bool({candidate.speaker_id, candidate.name, candidate.external_id} & keys)


def _argmax(values: list[float]) -> int:
    return max(range(len(values)), key=lambda j: values[j])


def mutual_pairs(
    sims: list[list[float]], rows: list[int], pairs: list[tuple[int, int]], threshold: float, margin: float
) -> dict[int, int]:
    """
    The pairs (matrix row, column) the Hungarian algorithm proposed that are
    accepted: similarity >= threshold, the column is the best of the row by at
    least margin over the row's second best, and the row is the best of the
    column among the given rows.
    """
    accepted: dict[int, int] = {}
    for i, j in pairs:
        row = sims[i]
        if row[j] < threshold or _argmax(row) != j:
            continue
        second = max((s for k, s in enumerate(row) if k != j), default=-math.inf)
        if row[j] - second < margin:
            continue
        if max(rows, key=lambda r: sims[r][j]) != i:
            continue
        accepted[i] = j
    return accepted


def identify(
    clusters: Clusters,
    candidates: list[Candidate],
    threshold: float,
    margin: float = 0.05,
    drop_labels_of: set[str] | None = None,
    *,
    min_seconds: float = 3.0,
    unknown_label: str = DEFAULT_UNKNOWN_LABEL,
    unknown_start: int = 1,
) -> dict[str, Match]:
    """
    label -> Match, in the clusters' order (which must be the order of first
    speech, as cluster_embeddings returns it: unknowns are numbered in it).

    margin: how much the accepted person must beat the cluster's second best.
    drop_labels_of: speaker ids, external ids or names of people who are not in
    the room (hybrid mode). A cluster matched to one of them is their voice
    leaking into the room's audio; it gets reason "bleed" and is not a speaker.
    unknown_start: first number of "Não identificado N" (hybrid mode numbers
    across tracks).
    """
    drop = {k for k in (drop_labels_of or set()) if k}
    labels = list(clusters)
    sims = similarity_matrix(clusters, candidates)
    eligible = [i for i, (emb, seconds) in enumerate(clusters.values()) if emb is not None and seconds >= min_seconds]

    paired: dict[int, int] = {}  # cluster row -> candidate column
    if candidates and eligible:
        # Pairs below tau weigh nothing, so they never push a good pair out of the assignment.
        weights = [[s if s >= threshold else 0.0 for s in sims[i]] for i in eligible]
        proposed = [(eligible[row], col) for row, col in assign_max(weights)]
        paired = mutual_pairs(sims, eligible, proposed, threshold, margin)

    matches: dict[str, Match] = {}
    unknown_n = unknown_start
    taken = set(paired.values())
    for i, label in enumerate(labels):
        emb, seconds = clusters[label]
        row = sims[i]
        best_col = _argmax(row) if candidates and emb is not None else None
        best = row[best_col] if best_col is not None else None

        col, reason = None, None
        if i in paired:
            col = paired[i]
        elif emb is None or seconds < min_seconds:
            reason = TOO_SHORT
        elif not candidates:
            reason = NO_CANDIDATES
        elif best >= threshold and best_col in taken:
            col, reason = best_col, MERGED
        elif best >= threshold:
            reason = AMBIGUOUS
        else:
            reason = BELOW_THRESHOLD

        if col is not None:
            candidate = candidates[col]
            if _in(candidate, drop):
                matches[label] = Match(
                    label, candidate.name, candidate.external_id, sims[i][col], False, seconds, BLEED
                )
            else:
                matches[label] = Match(
                    label, candidate.name, candidate.external_id, sims[i][col], True, seconds, reason
                )
        else:
            matches[label] = Match(label, f"{unknown_label} {unknown_n}", None, best, False, seconds, reason)
            unknown_n += 1
    return matches
