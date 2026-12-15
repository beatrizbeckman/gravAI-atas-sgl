import sqlite3

import pytest

from gravai.speakers.store import (
    FERNET_PREFIX,
    PLAIN_PREFIX,
    SpeakerStore,
    SpeakerStoreUnconfigured,
    TooManySamples,
    blob_to_vector,
    decode_vector,
    encode_vector,
    vector_to_blob,
)
from tests.speakers.fakes import FAKE_MODEL, VOICES

CONSENT = "termo-voz-v1-2026-12-15"
AT = "2026-12-15T10:00:00Z"


@pytest.fixture
def store(tmp_path):
    s = SpeakerStore(str(tmp_path / "speakers.sqlite3"), model=FAKE_MODEL, max_samples=3, allow_plaintext=True)
    yield s
    s.close()


def enroll(store, key: str, name: str, external_id: str | None = None, samples: int = 1, seconds: float = 30.0):
    speaker = store.upsert_speaker(external_id, name, CONSENT, AT)
    for _ in range(samples):
        store.add_sample(speaker.id, VOICES[key], seconds, "misto")
    return store.get(speaker.id)


def test_create_add_and_limit_samples(store):
    speaker = enroll(store, "ana", "Ana Lima", "ext-ana", samples=3)
    assert len(speaker.samples) == 3
    assert speaker.consent_version == CONSENT and not speaker.stale
    with pytest.raises(TooManySamples):
        store.add_sample(speaker.id, VOICES["ana"], 30.0, "lido")
    with pytest.raises(ValueError):
        store.add_sample(speaker.id, VOICES["ana"], 30.0, "cantado")


def test_upsert_by_external_id_updates_the_same_person(store):
    first = store.upsert_speaker("ext-ana", "Ana", CONSENT, AT)
    again = store.upsert_speaker("ext-ana", "Ana Lima", "termo-v2", AT)
    assert again.id == first.id and again.name == "Ana Lima" and again.consent_version == "termo-v2"
    assert store.by_external_id("ext-ana").id == first.id
    log = store.consent_log(first.id)
    assert [e["action"] for e in log] == ["enroll", "renew_consent"]
    assert log[1]["detail"] == {"consent_version": "termo-v2", "previous_version": CONSENT}


def test_replace_removes_the_samples_and_keeps_the_person(store):
    speaker = enroll(store, "ana", "Ana Lima", "ext-ana", samples=3)
    store.replace_samples(speaker.id)
    assert store.get(speaker.id).samples == []
    store.add_sample(speaker.id, VOICES["ana"], 30.0, "lido")
    assert len(store.get(speaker.id).samples) == 1


def test_delete_cascades_and_is_logged(store, tmp_path):
    speaker = enroll(store, "ana", "Ana Lima", "ext-ana", samples=2)
    assert store.delete(speaker.id) is True
    assert store.get(speaker.id) is None
    assert store.delete(speaker.id) is False
    conn = sqlite3.connect(store.path)
    assert conn.execute("SELECT COUNT(*) FROM speaker_samples").fetchone()[0] == 0
    conn.close()
    log = store.consent_log(speaker.id)
    assert [e["action"] for e in log] == ["enroll", "add_sample", "add_sample", "delete"]
    assert log[-1]["external_id"] == "ext-ana"
    assert log[0]["detail"] == {"consent_version": CONSENT}


def test_delete_one_sample(store):
    speaker = enroll(store, "ana", "Ana Lima", samples=2)
    sample_id = speaker.samples[0].id
    assert store.delete_sample(speaker.id, sample_id) is True
    assert store.delete_sample(speaker.id, sample_id) is False
    assert [s.id for s in store.get(speaker.id).samples] == [speaker.samples[1].id]


def test_secure_delete_and_foreign_keys_are_on(store):
    assert store._conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    assert store._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_vector_round_trip_as_float32():
    v = [0.1, -0.25, 0.333333333, 1e-3]
    blob = vector_to_blob(v)
    assert len(blob) == 4 * len(v)
    assert blob_to_vector(blob) == pytest.approx(v, abs=1e-7)


def test_candidates_only_the_participants_and_the_current_model(store):
    enroll(store, "ana", "Ana Lima", "ext-ana", samples=2)
    enroll(store, "bruno", "Bruno Sá", "ext-bruno")
    enroll(store, "carla", "Carla Dias")  # no external_id: matched by name
    old = store.upsert_speaker("ext-davi", "Davi Melo", CONSENT, AT)
    store.add_sample(old.id, VOICES["davi"], 30.0, "misto", model="old/model")

    found = store.candidates(["ext-ana", "ext-davi"], ["Carla Dias", "Bruno Sá"])
    assert [c.name for c in found] == ["Ana Lima", "Carla Dias"]  # Bruno has an external_id that was not asked
    assert found[0].embedding == pytest.approx(VOICES["ana"])
    assert store.get(old.id).stale is True
    assert store.candidates([], []) == []


def test_list_never_returns_vectors(store):
    enroll(store, "ana", "Ana Lima", "ext-ana")
    enroll(store, "bruno", "Bruno Sá", "ext-bruno")
    listed = store.list()
    assert [s.name for s in listed] == ["Ana Lima", "Bruno Sá"]
    assert [s.name for s in store.list(["ext-bruno"])] == ["Bruno Sá"]
    assert "embedding" not in listed[0].model_dump_json()


def test_without_key_samples_are_refused(tmp_path):
    s = SpeakerStore(str(tmp_path / "nokey.sqlite3"), model=FAKE_MODEL)
    speaker = s.upsert_speaker("ext-ana", "Ana Lima", CONSENT, AT)
    with pytest.raises(SpeakerStoreUnconfigured):
        s.add_sample(speaker.id, VOICES["ana"], 30.0, "misto")
    with pytest.raises(SpeakerStoreUnconfigured):
        s.reencrypt_plaintext()
    assert s.get(speaker.id).samples == []
    s.close()


def test_plaintext_blobs_have_the_v0_prefix(store):
    speaker = enroll(store, "ana", "Ana Lima", "ext-ana")
    blob = store._conn.execute("SELECT embedding FROM speaker_samples").fetchone()[0]
    assert blob.startswith(PLAIN_PREFIX)
    assert decode_vector(blob, None) == pytest.approx(VOICES["ana"])
    assert store.candidates(["ext-ana"], [])[0].sample_ids == (speaker.samples[0].id,)
    with pytest.raises(ValueError):
        decode_vector(b"v9:xxxx", None)


def test_enrollment_below_the_minimum_total_is_left_out(store):
    enroll(store, "ana", "Ana Lima", "ext-ana", samples=2, seconds=12.0)  # 24 s
    enroll(store, "bruno", "Bruno Sá", "ext-bruno", samples=3, seconds=10.0)  # 30 s
    found, too_short = store.select_candidates(["ext-ana", "ext-bruno"], [], min_total_s=25.0)
    assert [c.name for c in found] == ["Bruno Sá"]
    assert too_short == ["Ana Lima"]
    assert [c.name for c in store.candidates(["ext-ana", "ext-bruno"], [])] == ["Ana Lima", "Bruno Sá"]


def test_encrypted_vectors_round_trip_and_migration(tmp_path):
    fernet = pytest.importorskip("cryptography.fernet")
    key = fernet.Fernet.generate_key().decode()
    path = str(tmp_path / "enc.sqlite3")

    plain = SpeakerStore(path, model=FAKE_MODEL, allow_plaintext=True)
    old = enroll(plain, "bruno", "Bruno Sá", "ext-bruno")  # written before the key existed
    plain.close()

    s = SpeakerStore(path, model=FAKE_MODEL, encryption_key=key)
    enroll(s, "ana", "Ana Lima", "ext-ana")
    blobs = dict(s._conn.execute("SELECT speaker_id, embedding FROM speaker_samples").fetchall())
    ana_blob = next(b for sid, b in blobs.items() if sid != old.id)
    assert ana_blob.startswith(FERNET_PREFIX) and vector_to_blob(VOICES["ana"]) not in ana_blob
    assert blobs[old.id].startswith(PLAIN_PREFIX)

    assert s.reencrypt_plaintext() == 1
    assert s.reencrypt_plaintext() == 0
    rows = s._conn.execute("SELECT embedding FROM speaker_samples").fetchall()
    assert all(bytes(r[0]).startswith(FERNET_PREFIX) for r in rows)
    found = {c.name: c.embedding for c in s.candidates(["ext-ana", "ext-bruno"], [])}
    assert found["Ana Lima"] == pytest.approx(VOICES["ana"]) and found["Bruno Sá"] == pytest.approx(VOICES["bruno"])
    s.close()

    nokey = SpeakerStore(path, model=FAKE_MODEL)
    with pytest.raises(SpeakerStoreUnconfigured):
        nokey.candidates(["ext-ana"], [])
    nokey.close()
    assert decode_vector(encode_vector([1.0, 0.0], key), key) == pytest.approx([1.0, 0.0])
