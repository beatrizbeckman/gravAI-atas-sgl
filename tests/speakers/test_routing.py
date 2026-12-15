import pytest

from gravai.speakers.routing import (
    POSSIBLE_SHARED_ACCOUNT,
    SHARED_ACCOUNT_NOT_FOUND,
    match_tracks,
    normalize_account,
    resolve_mode,
    shared_accounts,
)

ROOM = "Sala LaCInA"
ANA = {"name": "Ana Lima", "external_id": "a", "account": ROOM}
BRUNO = {"name": "Bruno Sá", "external_id": "b", "account": "sala lacina"}
CARLA = {"name": "Carla Dias", "external_id": "c", "account": ROOM}
DAVI = {"name": "Davi Melo", "external_id": "d", "account": None}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Sala  LaCInA", "sala lacina"),
        ("José Araújo (Convidado)", "jose araujo"),
        ("Guest User (Guest)", "guest user"),
        ("Maria (Externo) ", "maria"),
        ("Ana (UFCG)", "ana (ufcg)"),
    ],
)
def test_normalize_account(raw, expected):
    assert normalize_account(raw) == expected


def test_shared_accounts_groups_normalized_accounts():
    assert shared_accounts([ANA, BRUNO, CARLA, DAVI]) == {"sala lacina": [ANA, BRUNO, CARLA]}
    assert shared_accounts([ANA, DAVI]) == {}


def test_auto_without_shared_accounts_is_teams():
    assert resolve_mode("auto", "record_and_generate", [DAVI], ["Davi Melo"]) == ("teams", [])


def test_auto_everyone_in_one_account_is_voice():
    assert resolve_mode("auto", "record_and_generate", [ANA, BRUNO, CARLA], ["Sala LaCInA"]) == ("voice", [])


def test_auto_mixed_accounts_is_hybrid():
    mode, warnings = resolve_mode("auto", "record_and_generate", [ANA, BRUNO, DAVI], ["SALA LACINA", "Davi Melo"])
    assert (mode, warnings) == ("hybrid", [])


def test_from_audio_is_voice():
    assert resolve_mode("auto", "from_audio", [DAVI], []) == ("voice", [])


def test_explicit_mode_wins():
    assert resolve_mode("teams", "record_and_generate", [ANA, BRUNO], ["Sala LaCInA"])[0] == "teams"
    assert resolve_mode("voice", "record_and_generate", [DAVI], ["Davi Melo"])[0] == "voice"


def test_shared_account_without_track_falls_back_to_voice():
    mode, warnings = resolve_mode("auto", "record_and_generate", [ANA, BRUNO, DAVI], ["Notebook da sala", "Davi Melo"])
    assert mode == "voice"
    assert warnings == [SHARED_ACCOUNT_NOT_FOUND]


def test_more_people_than_tracks_warns_about_a_possible_shared_account():
    people = [{"name": n} for n in ("Ana", "Bruno", "Carla")]
    assert resolve_mode("auto", "record_and_generate", people, ["Ana", "Bruno"]) == (
        "teams",
        [POSSIBLE_SHARED_ACCOUNT],
    )


def test_match_tracks_by_account_or_own_name():
    tracks = {"t1": "Sala LaCInA (Convidado)", "t2": "Davi Melo", "t3": "Desconhecido"}
    assert match_tracks([ANA, BRUNO, DAVI], tracks) == {"t1": "sala lacina", "t2": "davi melo"}
