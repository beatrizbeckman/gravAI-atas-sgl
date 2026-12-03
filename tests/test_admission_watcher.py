from gravai.recording.utils import AdmissionWatcher, page_says_lobby


def test_lobby_texts_in_english_and_portuguese():
    assert page_says_lobby("Hi, GravAI Bot\nSomeone in the meeting should let you in soon")
    assert page_says_lobby("Alguém na reunião deve permitir sua entrada em breve")
    assert page_says_lobby("When the meeting starts, we’ll let people know you’re waiting")
    assert not page_says_lobby("Waiting for others to join\nPeople 1")


def test_admitted_as_soon_as_the_meeting_stage_shows_up():
    w = AdmissionWatcher(lobby_timeout_seconds=600)
    assert w.update(in_lobby=True, on_stage=False, now=0) is None
    assert w.update(in_lobby=True, on_stage=False, now=120) is None
    assert w.update(in_lobby=False, on_stage=True, now=125) == "admitted"


def test_the_lobby_text_wins_over_a_leave_button_in_the_lobby():
    w = AdmissionWatcher(lobby_timeout_seconds=600)
    assert w.update(in_lobby=True, on_stage=True, now=0) is None


def test_without_the_stage_the_lobby_text_must_stay_away_for_a_while():
    # "Connecting..." screens right after "Join now" are neither the lobby nor the meeting.
    w = AdmissionWatcher(lobby_timeout_seconds=600, without_stage_seconds=30)
    assert w.update(in_lobby=False, on_stage=False, now=0) is None
    assert w.update(in_lobby=True, on_stage=False, now=10) is None  # lobby again: count restarts
    assert w.update(in_lobby=False, on_stage=False, now=20) is None
    assert w.update(in_lobby=False, on_stage=False, now=49) is None
    assert w.update(in_lobby=False, on_stage=False, now=50) == "admitted"


def test_gives_up_after_the_lobby_timeout():
    w = AdmissionWatcher(lobby_timeout_seconds=600)
    assert w.update(in_lobby=True, on_stage=False, now=1000) is None
    assert w.update(in_lobby=True, on_stage=False, now=1599) is None
    assert w.update(in_lobby=True, on_stage=False, now=1600) == "lobby_timeout"


def test_zero_timeout_waits_forever():
    w = AdmissionWatcher(lobby_timeout_seconds=0)
    assert w.update(in_lobby=True, on_stage=False, now=0) is None
    assert w.update(in_lobby=True, on_stage=False, now=100_000) is None
