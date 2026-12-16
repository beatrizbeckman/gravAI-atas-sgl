import requests

from gravai.transcription.base import transcribe, whisper_timeout
from tests.recordings import write_wav


class Answer:
    status_code = 200

    def json(self):
        return {"text": "oi", "segments": []}


def test_whisper_is_asked_not_to_carry_text_between_windows(tmp_path, monkeypatch):
    wav = tmp_path / "track.wav"
    wav.write_bytes(b"RIFF")
    sent = {}

    def fake_post(url, files, data, timeout):
        sent.update(url=url, data=data)
        return Answer()

    monkeypatch.setattr(requests, "post", fake_post)
    assert transcribe(str(wav), "whisper", 8080) == {"text": "oi", "segments": []}
    assert sent["url"] == "http://whisper:8080/inference"
    # Without it, silence at the start makes whisper repeat an invented subtitle credit over the speech.
    assert sent["data"]["max_context"] == "0"


def test_whisper_gets_the_language_and_beam_search(tmp_path, monkeypatch):
    wav = tmp_path / "track.wav"
    wav.write_bytes(b"RIFF")
    sent = {}
    monkeypatch.setattr(requests, "post", lambda url, files, data, timeout: sent.update(data) or Answer())
    monkeypatch.setenv("WHISPER_LANGUAGE", "pt")
    monkeypatch.setenv("WHISPER_BEAM_SIZE", "5")

    transcribe(str(wav), "whisper", 8080)

    assert sent["language"] == "pt" and sent["beam_size"] == "5"


def test_the_meeting_language_overrides_the_default(tmp_path, monkeypatch):
    """A meeting held in English (record-and-generate with language "en") is transcribed as English."""
    wav = tmp_path / "track.wav"
    wav.write_bytes(b"RIFF")
    sent = {}
    monkeypatch.setattr(requests, "post", lambda url, files, data, timeout: sent.update(data) or Answer())
    monkeypatch.setenv("WHISPER_LANGUAGE", "pt")

    transcribe(str(wav), "whisper", 8080, "en")

    assert sent["language"] == "en"


def test_the_whisper_timeout_grows_with_the_audio(tmp_path):
    long_audio = write_wav(tmp_path / "long.wav", 10, rate=8000)
    assert whisper_timeout(long_audio, floor_s=5, factor=3) == 30.0  # 10 s of audio x 3
    assert whisper_timeout(long_audio, floor_s=60, factor=3) == 60.0  # never below the floor
    broken = tmp_path / "broken.wav"
    broken.write_bytes(b"not a wav")
    assert whisper_timeout(str(broken), floor_s=60, factor=3) == 60.0
