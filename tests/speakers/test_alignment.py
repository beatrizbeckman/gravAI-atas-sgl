import pytest

from gravai.speakers.alignment import _group_words, assign_segments, consistent_words, speaker_at, speaker_at_point
from gravai.speakers.diarization import Turn

UNKNOWN = "Não identificado"
NAMES = {"A": "Ana Lima", "B": "Bruno Sá"}
TURNS = [Turn(0.0, 1.5, "A"), Turn(1.5, 3.0, "B")]


def token(text: str, start: float, end: float) -> dict:
    return {"word": text, "start": start, "end": end, "probability": 0.9}


def test_segment_is_cut_where_the_speaker_changes():
    segment = {
        "id": 0,
        "start": 0.0,
        "end": 3.0,
        "text": " Oi tudo bem? Tudo ótimo",
        "no_speech_prob": 0.01,
        "words": [
            token(" Oi", 0.0, 0.4),
            token(" tudo", 0.4, 0.8),
            token(" bem?", 0.8, 1.3),
            token(" Tu", 1.6, 1.9),
            token("do", 1.9, 2.1),
            token(" ótimo", 2.1, 2.9),
        ],
    }
    out = assign_segments([segment], TURNS, NAMES, UNKNOWN)
    assert [s["text"] for s in out["Ana Lima"]] == [" Oi tudo bem?"]
    assert [s["text"] for s in out["Bruno Sá"]] == [" Tudo ótimo"]
    ana, bruno = out["Ana Lima"][0], out["Bruno Sá"][0]
    assert (ana["start"], ana["end"]) == (0.0, 1.3)
    assert (bruno["start"], bruno["end"]) == (1.6, 3.0)
    # The other whisper fields go along; the word list does not.
    assert ana["no_speech_prob"] == 0.01 and "words" not in ana


def test_broken_utf8_tokens_are_cut_by_the_segment_text():
    segment = {
        "start": 0.0,
        "end": 3.0,
        "text": " A reunião começou",
        "words": [
            token(" A", 0.0, 0.2),
            token(" reuni", 0.2, 0.6),
            token("�", 0.6, 0.8),  # the byte pieces of "ã"
            token("�o", 0.8, 1.2),
            token(" começ", 1.7, 2.3),
            token("ou", 2.3, 2.6),
        ],
    }
    out = assign_segments([segment], TURNS, NAMES, UNKNOWN)
    assert out["Ana Lima"][0]["text"] == " A reunião"
    assert out["Bruno Sá"][0]["text"] == " começou"


def test_word_count_mismatch_falls_back_to_the_whole_segment():
    segment = {
        "start": 0.0,
        "end": 2.0,
        "text": " uma frase com quatro",
        "words": [token(" uma", 0.0, 0.5), token(" frase", 1.6, 2.0)],
    }
    out = assign_segments([segment], TURNS, NAMES, UNKNOWN)
    assert list(out) == ["Ana Lima"]  # 1.5 s with A, 0.5 s with B
    assert out["Ana Lima"][0]["text"] == " uma frase com quatro"


def test_segment_far_from_every_turn_is_unknown():
    segments = [{"start": 10.0, "end": 12.0, "text": " longe"}, {"start": 3.5, "end": 4.0, "text": " perto"}]
    out = assign_segments(segments, TURNS, NAMES, UNKNOWN)
    assert [s["text"] for s in out[UNKNOWN]] == [" longe"]
    assert [s["text"] for s in out["Bruno Sá"]] == [" perto"]  # 0.5 s after B's turn: snapped


def test_tied_segment_goes_to_who_speaks_first_in_it():
    assert speaker_at(1.0, 2.0, TURNS, 1.0) == "A"
    out = assign_segments([{"start": 1.0, "end": 2.0, "text": " empate"}], TURNS, NAMES, UNKNOWN)
    assert list(out) == ["Ana Lima"]


def test_dropped_and_unnamed_labels():
    turns = [Turn(0.0, 1.0, "A"), Turn(1.0, 2.0, "X"), Turn(2.0, 3.0, "C")]
    segments = [
        {"start": 0.0, "end": 1.0, "text": " um"},
        {"start": 1.0, "end": 2.0, "text": " dois"},
        {"start": 2.0, "end": 3.0, "text": " três"},
    ]
    out = assign_segments(segments, turns, {"A": "Ana Lima", "X": None}, UNKNOWN)
    assert out == {"Ana Lima": [segments[0]], "C": [segments[2]]}


def test_words_outside_turns_stay_with_the_previous_speaker():
    segment = {
        "start": 0.0,
        "end": 6.0,
        "text": " antes depois",
        "words": [token(" antes", 0.5, 1.0), token(" depois", 5.0, 6.0)],
    }
    out = assign_segments([segment], [Turn(0.0, 1.2, "A")], NAMES, UNKNOWN)
    assert [s["text"] for s in out["Ana Lima"]] == [" antes depois"]


def test_word_goes_by_its_midpoint_with_slack():
    turns = [Turn(0.0, 1.0, "A"), Turn(2.0, 3.0, "B")]
    assert speaker_at_point(1.15, turns, 0.2) == "A"  # 0.15 s after A's turn
    assert speaker_at_point(1.5, turns, 0.2) is None  # in the gap, far from both
    assert speaker_at_point(1.0, [Turn(0.0, 1.0, "A"), Turn(1.0, 2.0, "B")], 0.2) == "B"  # boundary: the later turn

    # " longa" starts in A's turn, but its midpoint (1.6) is in B's: it is B's word.
    segment = {
        "start": 0.0,
        "end": 3.0,
        "text": " Oi longa fala",
        "words": [token(" Oi", 0.0, 0.5), token(" longa", 1.2, 2.0), token(" fala", 2.0, 2.8)],
    }
    out = assign_segments([segment], TURNS, NAMES, UNKNOWN)
    assert [s["text"] for s in out["Ana Lima"]] == [" Oi"]
    assert [s["text"] for s in out["Bruno Sá"]] == [" longa fala"]


def test_slack_decides_a_word_between_turns():
    turns = [Turn(0.0, 1.0, "A"), Turn(2.0, 3.0, "B")]
    segment = {
        "start": 0.0,
        "end": 3.0,
        "text": " um dois três",
        "words": [token(" um", 0.2, 0.8), token(" dois", 1.85, 1.95), token(" três", 2.2, 2.9)],
    }
    # " dois" (midpoint 1.9) is 0.1 s before B: inside the default slack it is B's.
    out = assign_segments([segment], turns, NAMES, UNKNOWN)
    assert [s["text"] for s in out["Bruno Sá"]] == [" dois três"]
    # With no slack it is in no turn and stays with the speaker before it.
    out = assign_segments([segment], turns, NAMES, UNKNOWN, word_slack_s=0.0)
    assert [s["text"] for s in out["Ana Lima"]] == [" um dois"]


def test_token_bytes_are_joined_before_decoding():
    tokens = [
        {"word": " reuni", "start": 0.0, "end": 0.4, "bytes": list(b" reuni")},
        {"word": "\ufffd", "start": 0.4, "end": 0.5, "bytes": [0xC3]},
        {"word": "\ufffdo", "start": 0.5, "end": 0.7, "bytes": "a36f"},  # hex also accepted
    ]
    assert _group_words(tokens) == [{"start": 0.0, "end": 0.7, "text": "reunião"}]
    # Without the bytes the lost character stays U+FFFD; the segment's text is checked and used instead.
    words = consistent_words(
        {
            "start": 0.0,
            "end": 1.0,
            "text": " reunião",
            "words": [{k: v for k, v in t.items() if k != "bytes"} for t in tokens],
        }
    )
    assert words == [{"start": 0.0, "end": 0.7, "text": "reunião"}]


@pytest.mark.parametrize(
    ("case", "words", "text"),
    [
        ("time outside the segment", [token(" um", 0.0, 0.5), token(" dois", 2.0, 3.5)], " um dois"),
        ("times going back", [token(" um", 1.6, 2.0), token(" dois", 0.0, 0.5)], " um dois"),
        ("end before start", [token(" um", 0.5, 0.2), token(" dois", 1.6, 2.0)], " um dois"),
        ("text that does not match", [token(" um", 0.0, 0.5), token(" tres", 1.6, 2.0)], " um dois"),
    ],
)
def test_inconsistent_words_fall_back_to_the_whole_segment(case, words, text):
    segment = {"start": 0.0, "end": 2.0, "text": text, "words": words}
    assert consistent_words(segment) is None, case
    stats: dict = {}
    out = assign_segments([segment], TURNS, NAMES, UNKNOWN, stats=stats)
    assert list(out) == ["Ana Lima"] and out["Ana Lima"][0] is segment  # 1.5 s with A, 0.5 s with B
    assert stats == {"by_word": 0, "by_segment": 1, "word_fallback": 1}


def test_real_whisper_cpp_words_are_used():
    # As in tmp/fake-session_tracks: t_dtw = -1, words spread over the segment.
    segment = {
        "id": 0,
        "text": " E aí",
        "start": 0.0,
        "end": 2.0,
        "words": [
            {"word": " E", "start": 0.0, "end": 0.5, "t_dtw": -1, "probability": 0.86},
            {"word": " aí", "start": 1.02, "end": 2.0, "t_dtw": -1, "probability": 1.0},
        ],
    }
    stats: dict = {}
    out = assign_segments([segment], [Turn(0.0, 1.0, "A"), Turn(1.0, 2.0, "B")], NAMES, UNKNOWN, stats=stats)
    assert [s["text"] for s in out["Ana Lima"]] == [" E"]
    assert [s["text"] for s in out["Bruno Sá"]] == [" aí"]
    assert stats["by_word"] == 1
