"""
run_voice and run_hybrid end to end with the fakes: whisper, ffmpeg, the
diarization and the encoder are replaced; alignment, identification, the store
and the files written are the real ones.
"""

import json
import os
from datetime import datetime

import pytest

from gravai.minutes.transcript_normalizer import normalize_segments
from gravai.models import ParticipantData, Session, Track
from gravai.speakers import diarization, embedding, pipeline
from gravai.speakers.config import SpeakerSettings
from gravai.speakers.identification import BLEED
from gravai.speakers.store import SpeakerStore
from tests.speakers.fakes import FAKE_MODEL, VOICES, FakeEncoder, FakeWave, fake_result

ROOM = "Sala LaCInA"
ANA = {"name": "Ana Lima", "external_id": "ext-ana", "account": ROOM}
BRUNO = {"name": "Bruno Sá", "external_id": "ext-bruno", "account": ROOM}
DAVI = {"name": "Davi Melo", "external_id": "ext-davi", "account": None}


def seg(start: float, end: float, text: str) -> dict:
    return {"start": start, "end": end, "text": text, "no_speech_prob": 0.01}


@pytest.fixture
def settings():
    return SpeakerSettings(
        SPEAKERS_THRESHOLD=0.6,
        SPEAKERS_MERGE_MARGIN=0.1,
        SPEAKERS_MIN_CLUSTER_S=3.0,
        SPEAKERS_USE_PARTICIPANT_COUNT=True,
        SPEAKERS_EMBEDDING_MODEL=FAKE_MODEL,
        SPEAKERS_DIARIZATION_MODEL="fake/diarization",
        UNKNOWN_SPEAKER_LABEL="Não identificado",
    )


@pytest.fixture
def store(tmp_path):
    s = SpeakerStore(str(tmp_path / "speakers.sqlite3"), model=FAKE_MODEL)
    for key, person in (("ana", ANA), ("bruno", BRUNO), ("davi", DAVI)):
        speaker = s.upsert_speaker(person["external_id"], person["name"], "v1", "2026-12-15T10:00:00Z")
        s.add_sample(speaker.id, VOICES[key], 30.0, "misto")
    yield s
    s.close()


class Fakes:
    """Per-track fake audio and diarization, keyed by the track name in the 16 kHz file name."""

    def __init__(self, monkeypatch, tracks: dict[str, tuple[FakeWave, list[tuple[float, float, str]]]]):
        self.tracks = tracks
        self.diarize_calls: list[tuple[str, dict]] = []
        self.whisper_calls = 0
        self.whisper_segments: list[dict] = []
        self.encoder = FakeEncoder()
        monkeypatch.setattr(pipeline, "load_audio", self.load_audio)
        monkeypatch.setattr(diarization, "diarize", self.diarize)
        monkeypatch.setattr(embedding, "get_encoder", lambda: self.encoder)
        monkeypatch.setattr(pipeline, "transcribe_wav", self.transcribe)

    @staticmethod
    def _track(wav16_path: str) -> str:
        return os.path.basename(wav16_path).removesuffix("_16k.wav")

    def load_audio(self, src, wav16_path):
        with open(wav16_path, "wb") as f:  # the real one writes it; the pipeline must delete it
            f.write(b"RIFF")
        return self.tracks[self._track(wav16_path)][0]

    def diarize(self, wav16_path, **counts):
        track = self._track(wav16_path)
        self.diarize_calls.append((track, counts))
        return fake_result(self.tracks[track][1])

    def transcribe(self, wav_path, language):
        self.whisper_calls += 1
        return self.whisper_segments


def test_run_voice_names_the_clusters_and_writes_the_files(tmp_path, monkeypatch, store, settings):
    timeline = [(0, 10, "ana"), (10, 20, "bruno"), (20, 30, "estranho")]
    turns = [(0, 10, "SPEAKER_01"), (10, 20, "SPEAKER_00"), (20, 30, "SPEAKER_02")]
    fakes = Fakes(monkeypatch, {"main": (FakeWave(timeline), turns)})
    fakes.whisper_segments = [
        seg(0.5, 9.0, " Bom dia, vamos começar."),
        seg(10.5, 19.0, " Eu fico com o relatório."),
        seg(21.0, 29.0, " Posso dar uma opinião?"),
    ]
    tracks_dir = str(tmp_path)

    report = pipeline.run_voice(
        tracks_dir, str(tmp_path / "audio.wav"), [ANA, BRUNO], "pt", store=store, settings=settings
    )

    assert report.mode == "voice" and report.warnings == []
    assert [(m.name, m.identified) for m in report.speakers] == [
        ("Ana Lima", True),
        ("Bruno Sá", True),
        ("Não identificado 1", False),
    ]
    assert fakes.diarize_calls == [("main", {"num_speakers": 2})]
    assert report.embedding_model == FAKE_MODEL and report.threshold == 0.6

    with open(tmp_path / pipeline.SPEAKER_SEGMENTS_FILE, encoding="utf-8") as f:
        by_name = json.load(f)
    assert {name: [s["text"] for s in segs] for name, segs in by_name.items()} == {
        "Ana Lima": [" Bom dia, vamos começar."],
        "Bruno Sá": [" Eu fico com o relatório."],
        "Não identificado 1": [" Posso dar uma opinião?"],
    }
    # What the normalizer already reads.
    assert [u.speaker for u in normalize_segments(by_name)] == ["Ana Lima", "Bruno Sá", "Não identificado 1"]

    assert (tmp_path / "diarization_main.rttm").is_file()
    assert (tmp_path / "diarization_main.exclusive.rttm").is_file()
    assert (tmp_path / pipeline.MAIN_SEGMENTS_FILE).is_file()
    assert not (tmp_path / "main_16k.wav").exists()
    with open(tmp_path / pipeline.REPORT_FILE, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["speakers"][0]["name"] == "Ana Lima"
    assert saved["tracks"]["main"]["similarities"]["SPEAKER_01"]["Ana Lima"] == 1.0
    assert '"embedding"' not in json.dumps(saved)  # the key, not embedding_model


def test_run_voice_retry_reuses_whisper_and_rttm(tmp_path, monkeypatch, store, settings):
    turns = [(0, 10, "SPEAKER_00"), (10, 20, "SPEAKER_01")]
    fakes = Fakes(monkeypatch, {"main": (FakeWave([(0, 10, "ana"), (10, 20, "bruno")]), turns)})
    fakes.whisper_segments = [seg(1, 9, " primeira"), seg(11, 19, " segunda")]
    args = (str(tmp_path), str(tmp_path / "audio.wav"), [ANA, BRUNO], "pt")

    pipeline.run_voice(*args, store=store, settings=settings)
    os.remove(tmp_path / pipeline.SPEAKER_SEGMENTS_FILE)
    report = pipeline.run_voice(*args, store=store, settings=settings)

    assert fakes.whisper_calls == 1
    assert len(fakes.diarize_calls) == 1
    assert report.tracks["main"]["reused_rttm"] is True
    assert [m.name for m in report.speakers] == ["Ana Lima", "Bruno Sá"]
    assert (tmp_path / pipeline.SPEAKER_SEGMENTS_FILE).is_file()


def test_run_voice_without_enrollments_warns(tmp_path, monkeypatch, settings):
    empty = SpeakerStore(str(tmp_path / "empty.sqlite3"), model=FAKE_MODEL)
    fakes = Fakes(monkeypatch, {"main": (FakeWave([(0, 10, "ana")]), [(0, 10, "SPEAKER_00")])})
    fakes.whisper_segments = [seg(1, 9, " oi")]
    report = pipeline.run_voice(str(tmp_path), "a.wav", [ANA, BRUNO], None, store=empty, settings=settings)
    assert report.warnings == [pipeline.NO_ENROLLED_SPEAKERS]
    assert [m.name for m in report.speakers] == ["Não identificado 1"]
    empty.close()


def write_track(tracks_dir, track_id: str, segments: list[dict]) -> str:
    """The files the teams pipeline leaves for a track; the wav path is a container path, as on the server."""
    with open(os.path.join(tracks_dir, f"track_{track_id}_transcription_segments.json"), "w", encoding="utf-8") as f:
        json.dump(segments, f, ensure_ascii=False)
    return f"/app/tmp/session_tracks/track_{track_id}.wav"


def test_run_hybrid_names_room_voices_and_drops_bleed(tmp_path, monkeypatch, store, settings):
    tracks_dir = str(tmp_path)
    room_segments = [
        seg(0.5, 9.5, " Aqui é a Ana."),
        seg(10.5, 19.5, " E aqui o Bruno."),
        seg(21.0, 24.0, " Eu sou o Davi."),  # Davi's voice caught by the room's microphone
    ]
    davi_segments = [seg(21.0, 24.0, " Eu sou o Davi.")]
    session = Session(
        session_id="s1",
        session_start=datetime(2026, 12, 15, 10),
        session_end=datetime(2026, 12, 15, 11),
        tracks={
            "room": ParticipantData(
                participant_id="room",
                participant_name="Sala LaCInA (Convidado)",
                track=Track(wav_file_path=write_track(tracks_dir, "room", room_segments)),
            ),
            "davi": ParticipantData(
                participant_id="davi",
                participant_name="Davi Melo",
                track=Track(wav_file_path=write_track(tracks_dir, "davi", davi_segments)),
            ),
        },
    )
    room_wave = FakeWave([(0, 10, "ana"), (10, 20, "bruno"), (20.5, 24.5, "davi")])
    room_turns = [(0, 10, "SPEAKER_00"), (10, 20, "SPEAKER_01"), (20.5, 24.5, "SPEAKER_02")]
    fakes = Fakes(monkeypatch, {"track_room": (room_wave, room_turns)})

    report = pipeline.run_hybrid(tracks_dir, session, [ANA, BRUNO, DAVI], store=store, settings=settings)

    assert report.mode == "hybrid" and report.warnings == []
    assert fakes.diarize_calls == [("track_room", {"num_speakers": 2})]  # only the shared account's track
    by_label = {m.label: m for m in report.speakers}
    assert by_label["SPEAKER_02"].reason == BLEED and by_label["SPEAKER_02"].name == "Davi Melo"

    with open(tmp_path / pipeline.SPEAKER_SEGMENTS_FILE, encoding="utf-8") as f:
        by_name = json.load(f)
    assert {name: [s["text"] for s in segs] for name, segs in by_name.items()} == {
        "Ana Lima": [" Aqui é a Ana."],
        "Bruno Sá": [" E aqui o Bruno."],
        "Davi Melo": [" Eu sou o Davi."],  # once, from his own track
    }
    assert (tmp_path / "diarization_track_room.rttm").is_file()


def test_run_hybrid_warns_when_the_shared_account_has_no_track(tmp_path, monkeypatch, store, settings):
    tracks_dir = str(tmp_path)
    session = Session(
        session_id="s2",
        session_start=datetime(2026, 12, 15, 10),
        session_end=datetime(2026, 12, 15, 11),
        tracks={
            "davi": ParticipantData(
                participant_id="davi",
                participant_name="Davi Melo",
                track=Track(wav_file_path=write_track(tracks_dir, "davi", [seg(1, 2, " oi")])),
            )
        },
    )
    fakes = Fakes(monkeypatch, {})
    report = pipeline.run_hybrid(tracks_dir, session, [ANA, BRUNO, DAVI], store=store, settings=settings)
    assert report.warnings == ["shared_account_not_found"]
    assert fakes.diarize_calls == []
    with open(tmp_path / pipeline.SPEAKER_SEGMENTS_FILE, encoding="utf-8") as f:
        assert list(json.load(f)) == ["Davi Melo"]
