"""The /speakers endpoints over a real store and ffmpeg; speech detection and encoder replaced (see test_enrollment)."""

import shutil

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gravai.api.speakers import router, speaker_store
from gravai.speakers import audio, embedding, enrollment
from gravai.speakers.errors import SpeakerModelsUnavailable
from gravai.speakers.store import SpeakerStore
from tests.recordings import write_wav
from tests.speakers.fakes import FAKE_MODEL, VOICES

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")

TERM = "termo-voz-v2-2026-12-15"


class NamedEncoder:
    model_id = FAKE_MODEL

    def embed(self, voice: str) -> list[float]:
        return list(VOICES[voice])


@pytest.fixture
def store(tmp_path):
    s = SpeakerStore(str(tmp_path / "speakers.sqlite3"), model=FAKE_MODEL, max_samples=3, allow_plaintext=True)
    yield s
    s.close()


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(enrollment, "speech_and_voice", lambda wav: (audio.wav_seconds(wav), "ana"))
    monkeypatch.setattr(embedding, "get_encoder", NamedEncoder)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[speaker_store] = lambda: store
    return TestClient(app)


@pytest.fixture
def wav(tmp_path):
    def make(seconds: float = 30, name: str = "ana.wav"):
        return open(write_wav(tmp_path / name, seconds), "rb")

    return make


def form(**extra):
    return {
        "name": "Ana Lima",
        "external_id": "u-ana",
        "kind": "misto",
        "consent": "true",
        "consent_version": TERM,
        **extra,
    }


def test_enroll_then_add_to_the_same_person(client, wav):
    created = client.post("/speakers", data=form(), files={"file": wav()})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["created"] is True and body["name"] == "Ana Lima" and body["external_id"] == "u-ana"
    assert body["speech_seconds"] == 30.0 and body["total_speech_seconds"] == 30.0 and body["warnings"] == []
    assert [s["kind"] for s in body["samples"]] == ["misto"]

    again = client.post("/speakers", data=form(), files={"file": wav(15)})
    assert again.status_code == 200 and again.json()["created"] is False
    assert again.json()["id"] == body["id"] and len(again.json()["samples"]) == 2


def test_several_files_in_one_post_are_one_sample(client, wav):
    files = [("file", wav(15, "read.wav")), ("file", wav(15, "free.wav"))]
    response = client.post("/speakers", data=form(), files=files)
    assert response.status_code == 201, response.text
    assert len(response.json()["samples"]) == 1 and response.json()["speech_seconds"] == pytest.approx(30.0)


def test_refusals_come_with_a_code(client, wav, monkeypatch):
    def refused(response, status, code):
        assert response.status_code == status, response.text
        assert response.json()["detail"]["code"] == code
        return response.json()["detail"]

    refused(client.post("/speakers", data=form(consent="false"), files={"file": wav()}), 422, "consent_required")
    short = refused(client.post("/speakers", data=form(), files={"file": wav(5)}), 422, "sample_too_short")
    assert short["speech_seconds"] == 5.0 and short["min_seconds"] == 10
    broken = ("x.webm", b"not audio", "audio/webm")
    refused(client.post("/speakers", data=form(), files={"file": broken}), 400, "invalid_audio")

    for _ in range(3):
        assert client.post("/speakers", data=form(), files={"file": wav()}).status_code in (200, 201)
    refused(client.post("/speakers", data=form(), files={"file": wav()}), 409, "too_many_samples")

    monkeypatch.setenv("SPEAKERS_MAX_SAMPLE_MB", "1")
    refused(client.post("/speakers", data=form(external_id="u-big"), files={"file": wav(40)}), 413, "file_too_large")

    def unavailable():
        raise SpeakerModelsUnavailable("terms not accepted")

    monkeypatch.setattr(embedding, "get_encoder", unavailable)
    refused(
        client.post("/speakers", data=form(external_id="u-bia"), files={"file": wav()}),
        503,
        "speaker_models_unavailable",
    )


def test_no_encryption_key_refuses_to_enroll(tmp_path, client, wav):
    client.app.dependency_overrides[speaker_store] = lambda: SpeakerStore(str(tmp_path / "nokey.sqlite3"))
    response = client.post("/speakers", data=form(), files={"file": wav()})
    assert response.status_code == 503 and response.json()["detail"]["code"] == "speaker_store_unconfigured"


def test_list_get_and_delete_never_show_the_vector(client, wav):
    ana = client.post("/speakers", data=form(), files={"file": wav()}).json()
    client.post("/speakers", data=form(name="Bruno Sá", external_id="u-bruno"), files={"file": wav()})

    listed = client.get("/speakers").json()["speakers"]
    assert [s["name"] for s in listed] == ["Ana Lima", "Bruno Sá"]
    assert "embedding" not in str(listed)
    assert [s["name"] for s in client.get("/speakers", params={"external_id": "u-bruno"}).json()["speakers"]] == [
        "Bruno Sá"
    ]
    assert client.get(f"/speakers/{ana['id']}").json()["name"] == "Ana Lima"

    more = client.post(f"/speakers/{ana['id']}/samples", data={"kind": "livre"}, files={"file": wav()})
    assert more.status_code == 201 and len(more.json()["samples"]) == 2
    sample_id = more.json()["samples"][1]["id"]
    assert client.delete(f"/speakers/{ana['id']}/samples/{sample_id}").status_code == 204
    assert client.delete(f"/speakers/{ana['id']}/samples/{sample_id}").json()["detail"]["code"] == "sample_not_found"

    assert client.delete(f"/speakers/{ana['id']}").status_code == 204
    assert client.get(f"/speakers/{ana['id']}").status_code == 404
    assert client.delete(f"/speakers/{ana['id']}").json()["detail"]["code"] == "speaker_not_found"
    missing = client.post("/speakers/nobody/samples", data={"kind": "livre"}, files={"file": wav()})
    assert missing.status_code == 404


def test_the_api_key_is_required(client, wav, monkeypatch):
    monkeypatch.setenv("API_KEY", "segredo")
    assert client.get("/speakers").status_code == 401
    assert client.get("/speakers", headers={"X-API-Key": "segredo"}).status_code == 200
