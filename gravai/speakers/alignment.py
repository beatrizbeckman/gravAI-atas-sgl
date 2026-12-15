"""
Puts the whisper segments on the diarization turns: who said each piece of text.

With word timestamps (whisper-server verbose_json has "words" per segment),
every word goes to its speaker and a segment is cut where the speaker changes.
whisper.cpp word times are heuristic (t_dtw = -1: no DTW alignment, the times
are spread over the segment by token length), so a word is placed by its
midpoint, with a small slack around the turns, never by its edges.

The word path is used only when the words are consistent with the segment:
times inside the segment and in order, and the words spelling the segment's
text. Otherwise the whole segment goes to the speaker who overlaps it the most.

The "words" are tokens, and a token can be a piece of a UTF-8 character. When a
token carries its raw bytes ("bytes": list of ints or a hex string) the pieces
are concatenated as bytes and decoded once. The whisper-server JSON usually has
only the decoded text, where a broken piece is already U+FFFD and the original
bytes are lost; then the word is checked against the segment's "text" (which
whisper.cpp builds from the whole byte string, so it is correct) with each U+FFFD
run as a wildcard, and the segment's spelling is what goes out.

The output is what transcript_normalizer already reads: {name: [segments]}.
"""

import copy
import math
import re
from collections.abc import Iterable

from gravai.speakers.diarization import Turn

WORD_SLACK_S = 0.2  # a word whose midpoint is in no turn goes to the nearest one up to this far
SEGMENT_SNAP_S = 1.0  # a whole segment with no overlap goes to the nearest turn up to this far; else unknown
WORD_TIME_TOLERANCE_S = 0.05  # rounding allowed when checking word times against the segment
REPLACEMENT = "\ufffd"


def _overlaps(start: float, end: float, turns: Iterable[Turn]) -> dict[str, float]:
    """label -> seconds of [start, end] covered by its turns."""
    covered: dict[str, float] = {}
    for t in turns:
        overlap = min(end, t.end) - max(start, t.start)
        if overlap > 0:
            covered[t.label] = covered.get(t.label, 0.0) + overlap
    return covered


def _distance(start: float, end: float, t: Turn) -> float:
    if t.end < start:
        return start - t.end
    if t.start > end:
        return t.start - end
    return 0.0


def speaker_at(start: float, end: float, turns: list[Turn], snap_s: float) -> str | None:
    """
    Label with the most overlap with [start, end]. A tie goes to the label that
    speaks first inside the span. With no overlap, the nearest turn up to snap_s
    away (a zero-length span is treated the same way); None when there is none.
    """
    covered = _overlaps(start, end, turns)
    if covered:
        most = max(covered.values())
        tied = {label for label, seconds in covered.items() if most - seconds < 1e-9}
        first = min(
            (t for t in turns if t.label in tied and min(end, t.end) > max(start, t.start)), key=lambda t: t.start
        )
        return first.label
    near = [(d, t.start, t.label) for t in turns if (d := _distance(start, end, t)) <= snap_s]
    return min(near)[2] if near else None


def speaker_at_point(t: float, turns: list[Turn], slack_s: float) -> str | None:
    """Label of the turn containing instant t (the later one on a boundary), else the nearest up to slack_s away."""
    containing = [turn for turn in turns if turn.start <= t <= turn.end]
    if containing:
        return max(containing, key=lambda turn: turn.start).label
    near = [(_distance(t, t, turn), turn.start, turn.label) for turn in turns]
    near = [n for n in near if n[0] <= slack_s]
    return min(near)[2] if near else None


def _token_bytes(token: dict, text: str) -> bytes:
    raw = token.get("bytes")
    if isinstance(raw, list):
        return bytes(int(b) & 0xFF for b in raw)
    if isinstance(raw, str):
        try:
            return bytes.fromhex(raw)
        except ValueError:
            pass
    return text.encode("utf-8")


def _group_words(tokens: list[dict]) -> list[dict]:
    """
    whisper.cpp "words" are tokens: a token starting with a space opens a word,
    the others continue it ("pro" + "jeto"). Special tokens ([_BEG_], [_TT_...]) are
    skipped. The bytes of a word's tokens are concatenated before decoding.
    """
    words: list[dict] = []
    for token in tokens:
        text = str(token.get("word", token.get("text", "")))
        if not text.strip() or text.strip().startswith("[_"):
            continue
        start, end = float(token["start"]), float(token["end"])
        data = _token_bytes(token, text)
        if text.startswith(" ") or not words:
            words.append({"start": start, "end": end, "bytes": data})
        else:
            words[-1]["end"] = max(words[-1]["end"], end)
            words[-1]["bytes"] += data
    for w in words:
        w["text"] = w.pop("bytes").decode("utf-8", errors="replace").strip()
    return words


def _same_word(decoded: str, spelled: str) -> bool:
    """decoded (from the tokens) spells the segment word; each U+FFFD run stands for the lost characters."""
    if REPLACEMENT not in decoded:
        return decoded == spelled
    pattern = "".join(
        ".+" if part.startswith(REPLACEMENT) else re.escape(part)
        for part in re.split(f"({REPLACEMENT}+)", decoded)
        if part
    )
    return re.fullmatch(pattern, spelled, flags=re.DOTALL) is not None


def consistent_words(segment: dict) -> list[dict] | None:
    """
    The words of a segment ({start, end, text}, text spelled as in the segment),
    or None when they cannot be trusted: no words, a time outside the segment,
    times going back, or words that do not spell the segment's text.
    """
    words = _group_words(segment.get("words") or [])
    if not words:
        return None
    seg_start, seg_end, tol = float(segment["start"]), float(segment["end"]), WORD_TIME_TOLERANCE_S
    previous = -math.inf
    for w in words:
        if w["end"] < w["start"] or w["start"] < seg_start - tol or w["end"] > seg_end + tol:
            return None
        if w["start"] < previous - tol:
            return None
        previous = w["start"]
    spelled = str(segment.get("text", "")).split()
    if len(spelled) != len(words) or not all(_same_word(w["text"], t) for w, t in zip(words, spelled, strict=True)):
        return None
    for w, t in zip(words, spelled, strict=True):
        w["text"] = t
    return words


def _split_by_words(
    segment: dict, turns: list[Turn], slack_s: float = WORD_SLACK_S
) -> list[tuple[str | None, dict]] | None:
    """Pieces of the segment per speaker, or None when the word path does not apply."""
    words = consistent_words(segment)
    if words is None:
        return None

    owners = [speaker_at_point((w["start"] + w["end"]) / 2, turns, slack_s) for w in words]
    if all(o is None for o in owners):
        return None
    # A word with no turn nearby stays with the speaker before it (or after it, at the start).
    for i in range(len(owners)):
        if owners[i] is None:
            owners[i] = owners[i - 1] if i > 0 else next(o for o in owners if o is not None)

    pieces: list[tuple[str | None, dict]] = []
    begin = 0
    for i in range(1, len(owners) + 1):
        if i < len(owners) and owners[i] == owners[begin]:
            continue
        piece = {k: copy.deepcopy(v) for k, v in segment.items() if k not in ("words", "tokens")}
        piece["start"] = float(segment["start"]) if begin == 0 else words[begin]["start"]
        piece["end"] = float(segment["end"]) if i == len(owners) else words[i - 1]["end"]
        piece["text"] = " " + " ".join(w["text"] for w in words[begin:i])
        pieces.append((owners[begin], piece))
        begin = i
    return pieces


def assign_segments(
    whisper_segments: list[dict],
    turns: list[Turn],
    names: dict[str, str | None],
    unknown_label: str,
    *,
    word_slack_s: float = WORD_SLACK_S,
    stats: dict | None = None,
) -> dict[str, list[dict]]:
    """
    {name: [segments]} from the whisper segments of one audio and its exclusive turns.

    names maps a cluster label to the name it gets; a label mapped to None is
    dropped (hybrid "bleed"), a label missing from names keeps the label itself.
    A segment with no turn within SEGMENT_SNAP_S goes to unknown_label (the
    pipeline passes a numbered "Não identificado N", never the bare label).
    stats, when given, counts the segments by path: by_word, by_segment, word_fallback
    (had words, but they were inconsistent).
    """
    turns = sorted(turns, key=lambda t: (t.start, t.end, t.label))
    by_name: dict[str, list[dict]] = {}

    def add(label: str | None, segment: dict) -> None:
        if label is None:
            name = unknown_label
        elif label in names:
            name = names[label]
            if name is None:
                return
        else:
            name = label
        by_name.setdefault(name, []).append(segment)

    counts = stats if stats is not None else {}
    for key in ("by_word", "by_segment", "word_fallback"):
        counts.setdefault(key, 0)
    for segment in whisper_segments:
        pieces = _split_by_words(segment, turns, word_slack_s) if segment.get("words") else None
        if pieces is not None:
            counts["by_word"] += 1
        else:
            counts["by_segment"] += 1
            if segment.get("words"):
                counts["word_fallback"] += 1
            start, end = float(segment["start"]), float(segment["end"])
            pieces = [(speaker_at(start, end, turns, SEGMENT_SNAP_S), segment)]
        for label, piece in pieces:
            add(label, piece)

    for segments in by_name.values():
        segments.sort(key=lambda s: (float(s["start"]), float(s["end"])))
    return by_name
