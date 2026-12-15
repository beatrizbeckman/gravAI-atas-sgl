import pytest

from gravai.speakers.identification import (
    AMBIGUOUS,
    BELOW_THRESHOLD,
    BLEED,
    MERGED,
    NO_CANDIDATES,
    TOO_SHORT,
    Candidate,
    assign_max,
    cluster_embeddings,
    identify,
    similarity_matrix,
)
from tests.speakers.fakes import VOICES, FakeEncoder, FakeWave, fake_result, unit_vec

TAU = 0.6


def candidate(key: str, name: str) -> Candidate:
    return Candidate(speaker_id=f"id-{key}", name=name, external_id=f"ext-{key}", embedding=VOICES[key])


ANA = candidate("ana", "Ana Lima")
BRUNO = candidate("bruno", "Bruno Sá")
DAVI = candidate("davi", "Davi Melo")


def test_assign_max_is_one_to_one_and_maximizes_the_total():
    weights = [[0.7, 0.65], [0.68, 0.0]]
    # Greedy would give row 0 the 0.7 and leave row 1 with nothing.
    assert assign_max(weights) == [(0, 1), (1, 0)]


@pytest.mark.parametrize(
    ("weights", "expected"),
    [
        ([[0.1, 0.9, 0.2]], [(0, 1)]),
        ([[0.1], [0.9], [0.2]], [(1, 0)]),
        ([], []),
    ],
)
def test_assign_max_rectangular(weights, expected):
    assert assign_max(weights) == expected


def test_mutual_best_pairs_are_named():
    clusters = {
        "SPEAKER_00": (unit_vec(ana=0.2, bruno=0.8), 30.0),
        "SPEAKER_01": (unit_vec(ana=0.9, bruno=0.1), 30.0),
    }
    matches = identify(clusters, [ANA, BRUNO], TAU)
    assert matches["SPEAKER_00"].name == "Bruno Sá"
    assert matches["SPEAKER_01"].name == "Ana Lima"
    assert all(m.identified and m.reason is None for m in matches.values())
    assert matches["SPEAKER_01"].similarity == pytest.approx(0.9)
    assert matches["SPEAKER_01"].external_id == "ext-ana"


def test_hungarian_pair_that_is_not_mutual_is_refused():
    # The sum is largest with 00 -> Bruno and 01 -> Ana, but 00 is closer to Ana than to Bruno,
    # and 00 (not 01) is Ana's best cluster: neither pair is a mutual best, so nobody is named.
    clusters = {
        "SPEAKER_00": (unit_vec(ana=0.7, bruno=0.65), 30.0),
        "SPEAKER_01": (unit_vec(ana=0.68, bruno=0.1), 30.0),
    }
    matches = identify(clusters, [ANA, BRUNO], TAU)
    assert [m.name for m in matches.values()] == ["Não identificado 1", "Não identificado 2"]
    assert {m.reason for m in matches.values()} == {AMBIGUOUS}


def test_split_speaker_never_takes_the_name_of_a_silent_participant():
    # Two pieces of Ana's voice; Carla is listed but never speaks. The Hungarian algorithm alone
    # would give the second piece to Carla (0.62 >= tau adds to the sum).
    carla = candidate("carla", "Carla Dias")
    clusters = {
        "SPEAKER_00": (unit_vec(ana=0.9, carla=0.3), 40.0),
        "SPEAKER_01": (unit_vec(ana=0.75, carla=0.62), 15.0),
    }
    assert assign_max([[0.9, 0.0], [0.75, 0.62]]) == [(0, 0), (1, 1)]
    matches = identify(clusters, [ANA, carla], TAU)
    assert matches["SPEAKER_00"].name == "Ana Lima" and matches["SPEAKER_00"].reason is None
    assert matches["SPEAKER_01"].name == "Ana Lima" and matches["SPEAKER_01"].reason == MERGED
    assert "Carla Dias" not in {m.name for m in matches.values()}


def test_margin_over_the_second_best_is_required():
    clusters = {"SPEAKER_00": (unit_vec(ana=0.7, bruno=0.67), 30.0)}
    assert identify(clusters, [ANA, BRUNO], TAU, margin=0.05)["SPEAKER_00"].reason == AMBIGUOUS
    assert identify(clusters, [ANA, BRUNO], TAU, margin=0.02)["SPEAKER_00"].name == "Ana Lima"


def test_below_threshold_is_unknown_numbered_by_first_speech():
    clusters = {
        "SPEAKER_02": (unit_vec(ana=0.2), 12.0),  # speaks first
        "SPEAKER_00": (unit_vec(ana=0.9), 40.0),
        "SPEAKER_01": (unit_vec(bruno=0.3), 8.0),
    }
    matches = identify(clusters, [ANA, BRUNO], TAU)
    assert matches["SPEAKER_00"].name == "Ana Lima"
    assert matches["SPEAKER_02"].name == "Não identificado 1"
    assert matches["SPEAKER_01"].name == "Não identificado 2"
    assert matches["SPEAKER_02"].reason == BELOW_THRESHOLD
    assert not matches["SPEAKER_02"].identified
    assert matches["SPEAKER_01"].similarity == pytest.approx(0.3)


def test_unknown_label_and_start_are_configurable():
    matches = identify({"A": (unit_vec(ana=0.1), 10.0)}, [ANA], TAU, unknown_label="Unknown", unknown_start=3)
    assert matches["A"].name == "Unknown 3"


def test_split_cluster_merges_into_the_same_person_at_tau():
    clusters = {
        "SPEAKER_00": (unit_vec(ana=0.95), 40.0),
        "SPEAKER_01": (unit_vec(ana=0.75), 10.0),
        "SPEAKER_02": (unit_vec(ana=0.62), 10.0),  # >= tau: still the same voice
        "SPEAKER_03": (unit_vec(ana=0.5), 10.0),  # below tau
    }
    matches = identify(clusters, [ANA], TAU)
    assert matches["SPEAKER_00"].name == "Ana Lima" and matches["SPEAKER_00"].reason is None
    for label in ("SPEAKER_01", "SPEAKER_02"):
        assert matches[label].name == "Ana Lima"
        assert matches[label].identified and matches[label].reason == MERGED
    assert matches["SPEAKER_03"].name == "Não identificado 1"
    assert matches["SPEAKER_03"].reason == BELOW_THRESHOLD


def test_short_clusters_stay_unidentified():
    clusters = {
        "SPEAKER_00": (unit_vec(ana=0.99), 2.0),  # under 3 s of speech
        "SPEAKER_01": (None, 5.0),  # no turn of 1 s or more
        "SPEAKER_02": (unit_vec(bruno=0.9), 20.0),
    }
    matches = identify(clusters, [ANA, BRUNO], TAU)
    assert matches["SPEAKER_00"].reason == TOO_SHORT and matches["SPEAKER_00"].name == "Não identificado 1"
    assert matches["SPEAKER_01"].reason == TOO_SHORT and matches["SPEAKER_01"].similarity is None
    assert matches["SPEAKER_02"].name == "Bruno Sá"


def test_only_the_given_candidates_are_considered():
    # The voice is Davi's, but he is not a participant of this meeting.
    matches = identify({"SPEAKER_00": (VOICES["davi"], 30.0)}, [ANA, BRUNO], TAU)
    assert matches["SPEAKER_00"].name == "Não identificado 1"


def test_bleed_from_another_account_is_marked():
    clusters = {"SPEAKER_00": (VOICES["ana"], 30.0), "SPEAKER_01": (VOICES["davi"], 6.0)}
    matches = identify(clusters, [ANA, BRUNO, DAVI], TAU, drop_labels_of={"ext-davi"})
    assert matches["SPEAKER_00"].name == "Ana Lima" and matches["SPEAKER_00"].identified
    bleed = matches["SPEAKER_01"]
    assert bleed.reason == BLEED and bleed.name == "Davi Melo" and not bleed.identified


def test_without_candidates_everyone_is_unknown():
    clusters = {"A": (VOICES["ana"], 30.0), "B": (VOICES["bruno"], 30.0)}
    matches = identify(clusters, [], TAU)
    assert [m.name for m in matches.values()] == ["Não identificado 1", "Não identificado 2"]
    assert {m.reason for m in matches.values()} == {NO_CANDIDATES}
    assert all(m.similarity is None for m in matches.values())


def test_cluster_embeddings_uses_exclusive_turns_in_first_speech_order():
    wave = FakeWave([(0, 10, "bruno"), (10, 20, "ana"), (20, 20.5, "carla")])
    result = fake_result([(0, 10, "SPEAKER_01"), (10, 20, "SPEAKER_00"), (20, 20.5, "SPEAKER_02")])
    clusters = cluster_embeddings(wave, result, FakeEncoder())
    assert list(clusters) == ["SPEAKER_01", "SPEAKER_00", "SPEAKER_02"]
    assert clusters["SPEAKER_01"] == (pytest.approx(VOICES["bruno"]), pytest.approx(10.0))
    assert clusters["SPEAKER_02"][0] is None  # only half a second: no embedding


def test_similarity_matrix_has_nan_rows_for_clusters_without_vector():
    sims = similarity_matrix({"A": (VOICES["ana"], 10.0), "B": (None, 1.0)}, [ANA, BRUNO])
    assert sims[0] == pytest.approx([1.0, 0.0])
    assert all(s != s for s in sims[1])
