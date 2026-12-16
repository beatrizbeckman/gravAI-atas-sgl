"""
Voice enrollment with the real ffmpeg and store; the speech detection and the
encoder are replaced (they need numpy and torch): the "voice" of a sample is
whoever the test says is speaking.
"""

import os
import shutil

import pytest

from gravai.speakers import audio, embedding, enrollment
from gravai.speakers.config import SpeakerSettings
from gravai.speakers.enrollment import ENROLLMENT_INCOMPLETE, INCONSISTENT_SAMPLES, EnrollmentError, enroll
from gravai.speakers.store import SpeakerStore, SpeakerStoreUnconfigured
from tests.recordings import write_wav
from tests.speakers.fakes import FAKE_MODEL, VOICES

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")

TERM = "termo-voz-v2-2026-12-15"


class Speaking:
    """Who speaks in the next sample and how much of its audio is speech."""

    who = "ana"
    speech_ratio = 1.0


class NamedEncoder:
    model_id = FAKE_MODEL

    def embed(self, voice: str) -> list[float]:
        return list(VOICES[voice])


@pytest.fixture
def speaking(monkeypatch):
    now = Speaking()
    monkeypatch.setattr(
        enrollment, "speech_and_voice", lambda wav: (audio.wav_seconds(wav) * now.speech_ratio, now.who)
    )
    monkeypatch.setattr(embedding, "get_encoder", NamedEncoder)
    return now


@pytest.fixture
def store(tmp_path):
    s = SpeakerStore(str(tmp_path / "speakers.sqlite3"), model=FAKE_MODEL, max_samples=3, allow_plaintext=True)
    yield s
    s.close()


@pytest.fixture
def settings():
    return SpeakerSettings(SPEAKERS_MIN_SAMPLE_S=10, SPEAKERS_MIN_TOTAL_S=25, SPEAKERS_MAX_SAMPLE_S=120)


def upload(tmp_path, name: str, seconds: float) -> list[str]:
    return [write_wav(tmp_path / name, seconds)]


def test_a_sample_becomes_a_person_and_the_audio_is_deleted(tmp_path, store, speaking, settings):
    files = upload(tmp_path, "ana.wav", 30)

    result = enroll(
        store, files, kind="misto", name="Ana Lima", external_id="u-ana", consent_version=TERM, settings=settings
    )

    assert result.created and result.speaker.name == "Ana Lima" and result.speaker.external_id == "u-ana"
    assert (result.speech_seconds, result.total_speech_seconds) == (30.0, 30.0)
    assert result.warnings == [] and result.self_similarity is None
    assert [s.kind for s in result.speaker.samples] == ["misto"]
    assert not os.path.exists(files[0])  # the audio is never kept


def test_a_short_enrollment_is_stored_but_marked_incomplete(tmp_path, store, speaking, settings):
    first = enroll(
        store,
        upload(tmp_path, "a.wav", 15),
        kind="lido",
        name="Ana",
        external_id="u-ana",
        consent_version=TERM,
        settings=settings,
    )
    assert first.warnings == [ENROLLMENT_INCOMPLETE]  # 15 s < 25 s summed

    second = enroll(
        store,
        upload(tmp_path, "b.wav", 12),
        kind="livre",
        name="Ana",
        external_id="u-ana",
        consent_version=TERM,
        settings=settings,
    )
    assert not second.created and second.total_speech_seconds == 27.0 and second.warnings == []
    assert second.self_similarity == 1.0  # same voice as the first sample


def test_too_little_speech_is_refused_and_nothing_is_stored(tmp_path, store, speaking, settings):
    speaking.speech_ratio = 0.2  # 30 s of audio, 6 s of speech
    files = upload(tmp_path, "quiet.wav", 30)

    with pytest.raises(EnrollmentError) as info:
        enroll(store, files, kind="misto", name="Ana", external_id="u-ana", consent_version=TERM, settings=settings)

    assert info.value.code == "sample_too_short"
    assert info.value.details == {"speech_seconds": 6.0, "min_seconds": 10}
    assert store.by_external_id("u-ana") is None
    assert not os.path.exists(files[0])  # deleted on failure too


def test_several_files_are_joined_into_one_sample(tmp_path, store, speaking, settings):
    files = [write_wav(tmp_path / "read.wav", 15), write_wav(tmp_path / "free.wav", 15, rate=44_100)]

    result = enroll(store, files, kind="misto", name="Ana", consent_version=TERM, settings=settings)

    assert result.speech_seconds == pytest.approx(30.0, abs=0.01)
    assert len(result.speaker.samples) == 1
    assert not any(os.path.exists(f) for f in files)


def test_unreadable_or_too_long_audio(tmp_path, store, speaking, settings):
    broken = tmp_path / "broken.webm"
    broken.write_bytes(b"not audio at all")
    with pytest.raises(EnrollmentError) as info:
        enroll(store, [str(broken)], kind="misto", name="Ana", consent_version=TERM, settings=settings)
    assert info.value.code == "invalid_audio" and not broken.exists()

    with pytest.raises(EnrollmentError) as info:
        enroll(
            store, upload(tmp_path, "long.wav", 130), kind="misto", name="Ana", consent_version=TERM, settings=settings
        )
    assert info.value.code == "sample_too_long"


def test_a_fourth_sample_is_refused_unless_replacing(tmp_path, store, speaking, settings):
    def sample(name, **kwargs):
        return enroll(
            store,
            upload(tmp_path, name, 20),
            kind="misto",
            name="Ana",
            external_id="u-ana",
            consent_version=TERM,
            settings=settings,
            **kwargs,
        )

    for name in ("1.wav", "2.wav", "3.wav"):
        sample(name)
    with pytest.raises(EnrollmentError) as info:
        sample("4.wav")
    assert info.value.code == "too_many_samples"

    again = sample("5.wav", replace=True)
    assert len(again.speaker.samples) == 1 and again.self_similarity is None


def test_a_sample_unlike_the_earlier_ones_warns(tmp_path, store, speaking, settings):
    enroll(
        store,
        upload(tmp_path, "a.wav", 30),
        kind="misto",
        name="Ana",
        external_id="u-ana",
        consent_version=TERM,
        settings=settings,
    )
    speaking.who = "bruno"  # someone else recorded on Ana's account

    result = enroll(
        store,
        upload(tmp_path, "b.wav", 30),
        kind="misto",
        name="Ana",
        external_id="u-ana",
        consent_version=TERM,
        settings=settings,
    )

    assert result.self_similarity == 0.0 and INCONSISTENT_SAMPLES in result.warnings


def test_consent_is_renewed_only_when_the_term_changes(tmp_path, store, speaking, settings):
    def sample(name, version):
        return enroll(
            store,
            upload(tmp_path, name, 20),
            kind="misto",
            name="Ana",
            external_id="u-ana",
            consent_version=version,
            settings=settings,
        )

    first = sample("a.wav", TERM)
    sample("b.wav", TERM)
    sample("c.wav", "termo-voz-v3")

    actions = [entry["action"] for entry in store.consent_log(first.speaker.id)]
    assert actions == ["enroll", "add_sample", "add_sample", "renew_consent", "add_sample"]
    assert store.get(first.speaker.id).consent_version == "termo-voz-v3"


def test_samples_go_to_an_existing_person_by_id(tmp_path, store, speaking, settings):
    ana = enroll(
        store, upload(tmp_path, "a.wav", 20), kind="misto", name="Ana", consent_version=TERM, settings=settings
    )

    more = enroll(store, upload(tmp_path, "b.wav", 20), kind="livre", speaker_id=ana.speaker.id, settings=settings)
    assert not more.created and len(more.speaker.samples) == 2

    with pytest.raises(EnrollmentError) as info:
        enroll(store, upload(tmp_path, "c.wav", 20), kind="livre", speaker_id="nobody", settings=settings)
    assert info.value.code == "speaker_not_found"


def test_without_the_encryption_key_nothing_is_enrolled(tmp_path, speaking, settings):
    store = SpeakerStore(str(tmp_path / "nokey.sqlite3"), model=FAKE_MODEL)
    files = upload(tmp_path, "a.wav", 20)

    with pytest.raises(SpeakerStoreUnconfigured):
        enroll(store, files, kind="misto", name="Ana", consent_version=TERM, settings=settings)

    assert store.list() == [] and not os.path.exists(files[0])
    store.close()
