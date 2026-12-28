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
from gravai.speakers import audio, diarization, embedding, pipeline, vad
from gravai.speakers.config import SpeakerSettings
from gravai.speakers.identification import BLEED, NO_TURN, REMOTE, TOO_SHORT
from gravai.speakers.routing import SHARED_ACCOUNT_NOT_FOUND
from gravai.speakers.store import SpeakerStore
from tests.speakers.fakes import FAKE_MODEL, VOICES, FakeEncoder, FakePipeline, FakeWave, fake_result

ROOM = "Sala LaCInA"
ANA = {"name": "Ana Lima", "external_id": "ext-ana", "account": ROOM}
BRUNO = {"name": "Bruno Sá", "external_id": "ext-bruno", "account": ROOM}
DAVI = {"name": "Davi Melo", "external_id": "ext-davi", "account": None}
ELISA = {"name": "Elisa Rocha", "external_id": "ext-elisa", "account": None}  # remote, never enrolled


def seg(start: float, end: float, text: str) -> dict:
    return {"start": start, "end": end, "text": text, "no_speech_prob": 0.01}


@pytest.fixture
def settings():
    return SpeakerSettings(
        SPEAKERS_THRESHOLD=0.6,
        SPEAKERS_MARGIN=0.05,
        SPEAKERS_MIN_TOTAL_S=25.0,
        SPEAKERS_MIN_CLUSTER_S=3.0,
        SPEAKERS_USE_PARTICIPANT_COUNT=True,
        SPEAKERS_WHISPER_BY_TURNS=False,  # whole-track whisper here; the chunked path has its own tests
        SPEAKERS_EMBEDDING_MODEL=FAKE_MODEL,
        SPEAKERS_DIARIZATION_MODEL="fake/diarization",
        UNKNOWN_SPEAKER_LABEL="Não identificado",
    )


@pytest.fixture
def store(tmp_path):
    s = SpeakerStore(str(tmp_path / "speakers.sqlite3"), model=FAKE_MODEL, allow_plaintext=True)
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


def words_of(text: str, start: float, end: float) -> list[dict]:
    """whisper.cpp-like tokens: the segment's words spread evenly over it."""
    parts = text.split()
    step = (end - start) / len(parts)
    return [
        {"word": " " + w, "start": round(start + i * step, 2), "end": round(start + (i + 1) * step, 2), "t_dtw": -1}
        for i, w in enumerate(parts)
    ]


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def test_run_voice_names_the_clusters_and_writes_the_files(tmp_path, monkeypatch, store, settings):
    timeline = [(0, 10, "ana"), (10, 20, "bruno"), (20, 30, "estranho")]
    turns = [(0, 10, "SPEAKER_01"), (10, 20, "SPEAKER_00"), (20, 30, "SPEAKER_02")]
    fakes = Fakes(monkeypatch, {"main": (FakeWave(timeline), turns)})
    crossing = " Bom dia, vamos começar? Eu fico com o relatório."  # Ana's question, Bruno's answer
    fakes.whisper_segments = [
        {**seg(6.0, 14.0, crossing), "words": words_of(crossing, 6.0, 14.0)},
        seg(21.0, 29.0, " Posso dar uma opinião?"),
        seg(45.0, 47.0, " Alguém aí?"),  # no turn anywhere near
    ]
    tracks_dir = str(tmp_path)

    report = pipeline.run_voice(
        tracks_dir, str(tmp_path / "audio.wav"), [ANA, BRUNO], "pt", store=store, settings=settings
    )

    assert report.mode == "voice" and report.warnings == []
    assert [(m.name, m.identified, m.reason) for m in report.speakers] == [
        ("Ana Lima", True, None),
        ("Bruno Sá", True, None),
        ("Não identificado 1", False, "below_threshold"),
        ("Não identificado 2", False, NO_TURN),  # numbered, never the bare label
    ]
    assert fakes.diarize_calls == [("main", {"min_speakers": 1, "max_speakers": 3})]
    assert report.embedding_model == FAKE_MODEL and report.threshold == 0.6 and report.max_speakers == 3

    by_name = read_json(pipeline.segments_path(tracks_dir, "voice"))
    assert {name: [s["text"] for s in segs] for name, segs in by_name.items()} == {
        "Ana Lima": [" Bom dia, vamos começar?"],  # the word path cut the segment at the turn change
        "Bruno Sá": [" Eu fico com o relatório."],
        "Não identificado 1": [" Posso dar uma opinião?"],
        "Não identificado 2": [" Alguém aí?"],
    }
    assert "words" not in by_name["Ana Lima"][0]
    # What the normalizer already reads.
    assert [u.speaker for u in normalize_segments(by_name)][:2] == ["Ana Lima", "Bruno Sá"]

    assert (tmp_path / "diarization_main.voice.rttm").is_file()
    assert (tmp_path / "diarization_main.voice.exclusive.rttm").is_file()
    assert (tmp_path / pipeline.MAIN_SEGMENTS_FILE).is_file()
    assert not (tmp_path / "main_16k.wav").exists()
    saved = read_json(tmp_path / pipeline.REPORT_FILE)
    assert saved["complete"] is True and len(saved["fingerprint"]) == 64
    assert saved["speakers"][0]["name"] == "Ana Lima" and saved["speakers"][0]["source"] == "voice"
    assert saved["tracks"]["main"]["similarities"]["SPEAKER_01"]["Ana Lima"] == 1.0
    assert saved["tracks"]["main"]["alignment"] == {"by_word": 1, "by_segment": 2, "word_fallback": 0}
    assert '"embedding"' not in json.dumps(saved)  # the key, not embedding_model
    assert pipeline.current_segments_path(tracks_dir) == pipeline.segments_path(tracks_dir, "voice")


def test_run_voice_with_the_real_diarize_sends_the_counts_to_the_pipeline(tmp_path, monkeypatch, store, settings):
    wave = FakeWave([(0, 10, "ana"), (10, 20, "bruno")])
    fake = FakePipeline([(0.0, 10.0, "SPEAKER_00"), (10.0, 20.0, "SPEAKER_01")])
    fake.model_id = "fake/diarization"
    monkeypatch.setattr(pipeline, "load_audio", lambda src, dst: wave)
    monkeypatch.setattr(pipeline, "transcribe_wav", lambda wav, language: [seg(1, 9, " oi"), seg(11, 19, " olá")])
    monkeypatch.setattr(audio, "load_wave", lambda path: wave)
    monkeypatch.setattr(diarization, "get_pipeline", lambda: fake)
    monkeypatch.setattr(diarization, "_pipeline_input", lambda w: {"waveform": w, "sample_rate": audio.SAMPLE_RATE})
    monkeypatch.setattr(embedding, "get_encoder", FakeEncoder)

    report = pipeline.run_voice(str(tmp_path), "a.wav", [ANA, BRUNO], "pt", store=store, settings=settings)

    assert fake.calls == [{"min_speakers": 1, "max_speakers": 3}]
    assert [m.name for m in report.speakers] == ["Ana Lima", "Bruno Sá"]


def test_without_participant_count_no_bound_is_sent(tmp_path, monkeypatch, store, settings):
    settings.SPEAKERS_USE_PARTICIPANT_COUNT = False
    fakes = Fakes(monkeypatch, {"main": (FakeWave([(0, 10, "ana")]), [(0, 10, "SPEAKER_00")])})
    pipeline.run_voice(str(tmp_path), "a.wav", [ANA], None, store=store, settings=settings)
    assert fakes.diarize_calls == [("main", {})]


def test_run_voice_retry_reuses_whisper_and_rttm(tmp_path, monkeypatch, store, settings):
    turns = [(0, 10, "SPEAKER_00"), (10, 20, "SPEAKER_01")]
    fakes = Fakes(monkeypatch, {"main": (FakeWave([(0, 10, "ana"), (10, 20, "bruno")]), turns)})
    fakes.whisper_segments = [seg(1, 9, " primeira"), seg(11, 19, " segunda")]
    args = (str(tmp_path), str(tmp_path / "audio.wav"), [ANA, BRUNO], "pt")

    pipeline.run_voice(*args, store=store, settings=settings)
    os.remove(pipeline.segments_path(str(tmp_path), "voice"))
    report = pipeline.run_voice(*args, store=store, settings=settings)

    assert fakes.whisper_calls == 1
    assert len(fakes.diarize_calls) == 1
    assert report.tracks["main"]["reused_rttm"] is True and not report.reused_result
    assert [m.name for m in report.speakers] == ["Ana Lima", "Bruno Sá"]
    assert os.path.isfile(pipeline.segments_path(str(tmp_path), "voice"))


def test_same_fingerprint_reuses_the_result(tmp_path, monkeypatch, store, settings):
    fakes = Fakes(monkeypatch, {"main": (FakeWave([(0, 10, "ana"), (10, 20, "bruno")]), [(0, 10, "A"), (10, 20, "B")])})
    args = (str(tmp_path), "a.wav", [ANA, BRUNO], "pt")
    first = pipeline.run_voice(*args, store=store, settings=settings)
    embeds = fakes.encoder.calls

    again = pipeline.run_voice(*args, store=store, settings=settings)

    assert again.reused_result and again.fingerprint == first.fingerprint
    assert len(fakes.diarize_calls) == 1 and fakes.encoder.calls == embeds
    assert [m.to_dict() for m in again.speakers] == [m.to_dict() for m in first.speakers]

    # A new enrollment sample changes the candidates: the names are worked out again (the RTTM is kept).
    bruno = store.by_external_id("ext-bruno")
    store.add_sample(bruno.id, VOICES["bruno"], 30.0, "lido")
    third = pipeline.run_voice(*args, store=store, settings=settings)
    assert not third.reused_result and third.tracks["main"]["reused_rttm"] is True
    assert len(fakes.diarize_calls) == 1


def test_changing_the_people_or_tau_redoes_the_diarization(tmp_path, monkeypatch, store, settings):
    wave = FakeWave([(0, 10, "ana"), (10, 20, "bruno")])
    fakes = Fakes(monkeypatch, {"main": (wave, [(0, 10, "A"), (10, 20, "B")])})
    first = pipeline.run_voice(str(tmp_path), "a.wav", [ANA], "pt", store=store, settings=settings)
    assert fakes.diarize_calls == [("main", {"min_speakers": 1, "max_speakers": 2})]
    assert [m.name for m in first.speakers] == ["Ana Lima", "Não identificado 1"]

    second = pipeline.run_voice(str(tmp_path), "a.wav", [ANA, BRUNO], "pt", store=store, settings=settings)
    assert fakes.diarize_calls[1] == ("main", {"min_speakers": 1, "max_speakers": 3})
    assert second.fingerprint != first.fingerprint and second.tracks["main"]["reused_rttm"] is False
    assert [m.name for m in second.speakers] == ["Ana Lima", "Bruno Sá"]

    settings.SPEAKERS_THRESHOLD = 0.7
    pipeline.run_voice(str(tmp_path), "a.wav", [ANA, BRUNO], "pt", store=store, settings=settings)
    assert len(fakes.diarize_calls) == 3


def test_run_voice_without_enrollments_warns(tmp_path, monkeypatch, settings):
    empty = SpeakerStore(str(tmp_path / "empty.sqlite3"), model=FAKE_MODEL, allow_plaintext=True)
    fakes = Fakes(monkeypatch, {"main": (FakeWave([(0, 10, "ana")]), [(0, 10, "SPEAKER_00")])})
    fakes.whisper_segments = [seg(1, 9, " oi")]
    report = pipeline.run_voice(str(tmp_path), "a.wav", [ANA, BRUNO], None, store=empty, settings=settings)
    assert report.warnings == [pipeline.NO_ENROLLED_SPEAKERS]
    assert [m.name for m in report.speakers] == ["Não identificado 1"]
    empty.close()


def test_enrollment_too_short_leaves_the_person_out(tmp_path, monkeypatch, store, settings):
    carla = store.upsert_speaker("ext-carla", "Carla Dias", "v1", "2026-12-15T10:00:00Z")
    store.add_sample(carla.id, VOICES["carla"], 12.0, "lido")  # 12 s < SPEAKERS_MIN_TOTAL_S
    people = [ANA, {"name": "Carla Dias", "external_id": "ext-carla", "account": ROOM}]
    Fakes(monkeypatch, {"main": (FakeWave([(0, 10, "ana"), (10, 20, "carla")]), [(0, 10, "A"), (10, 20, "C")])})
    report = pipeline.run_voice(str(tmp_path), "a.wav", people, None, store=store, settings=settings)
    assert report.warnings == [pipeline.ENROLLMENT_TOO_SHORT]
    assert report.enrollment_too_short == ["Carla Dias"]
    assert [m.name for m in report.speakers] == ["Ana Lima", "Não identificado 1"]


def write_track(tracks_dir, track_id: str, segments: list[dict]) -> str:
    """The files the teams pipeline leaves for a track; the wav path is a container path, as on the server."""
    with open(os.path.join(tracks_dir, f"track_{track_id}_transcription_segments.json"), "w", encoding="utf-8") as f:
        json.dump(segments, f, ensure_ascii=False)
    return f"/app/tmp/session_tracks/track_{track_id}.wav"


def make_session(tracks_dir, tracks: dict[str, tuple[str, list[dict]]]) -> Session:
    return Session(
        session_id="s1",
        session_start=datetime(2026, 12, 15, 10),
        session_end=datetime(2026, 12, 15, 11),
        tracks={
            tid: ParticipantData(
                participant_id=tid,
                participant_name=display,
                track=Track(wav_file_path=write_track(tracks_dir, tid, segments)),
            )
            for tid, (display, segments) in tracks.items()
        },
    )


def test_run_hybrid_diarizes_the_main_track_and_excludes_remote_clusters(tmp_path, monkeypatch, store, settings):
    tracks_dir = str(tmp_path)
    (tmp_path / "track_mainAudio-abc.wav").write_bytes(b"RIFF")
    room_segments = [
        seg(0.5, 9.5, " Aqui é a Ana."),
        seg(10.5, 19.5, " E aqui o Bruno."),
        seg(21.0, 24.0, " Eu sou o Davi."),  # Davi's voice inside the room's window
        seg(41.0, 44.0, " Davi de novo."),  # Davi's voice where Teams did not light his tile
    ]
    session = make_session(
        tracks_dir,
        {
            "room": ("Sala LaCInA (Convidado)", room_segments),
            "davi": ("Davi Melo", [seg(21.0, 24.0, " Eu sou o Davi.")]),
            "elisa": ("Elisa Rocha (Convidado)", [seg(25.5, 29.5, " Sou a Elisa, sem cadastro.")]),
        },
    )
    windows = {"room": [(0.0, 24.0), (40.0, 45.0)], "davi": [(20.0, 25.0)], "elisa": [(25.0, 30.0)]}
    monkeypatch.setattr(vad, "vad_windows", lambda tracks_dir, *pads: windows)
    main_wave = FakeWave(
        [(0, 10, "ana"), (10, 20, "bruno"), (20, 25, "davi"), (25, 30, "estranho"), (30, 31, "carla"), (40, 45, "davi")]
    )
    main_turns = [(0, 10, "S0"), (10, 20, "S1"), (20, 25, "S2"), (25, 30, "S3"), (30, 31, "S4"), (40, 45, "S5")]
    fakes = Fakes(monkeypatch, {"main": (main_wave, main_turns)})

    report = pipeline.run_hybrid(tracks_dir, session, [ANA, BRUNO, DAVI, ELISA], store=store, settings=settings)

    assert report.mode == "hybrid" and report.warnings == []
    # The whole main track, bounded by the 2 room people + 2 remote accounts + 1.
    assert fakes.diarize_calls == [("main", {"min_speakers": 1, "max_speakers": 5})]
    details = {m["label"]: m for m in report.tracks["main"]["matches"]}
    assert details["S2"]["reason"] == REMOTE and details["S2"]["name"] == "Davi Melo"
    assert details["S3"]["reason"] == REMOTE and details["S3"]["name"] == "Elisa Rocha"  # by VAD, not by voice
    assert details["S4"]["reason"] == TOO_SHORT and details["S5"]["reason"] == BLEED
    assert report.discarded_seconds == {"remote": 10.0, "bleed": 5.0, "too_short": 1.0}

    assert [(m.name, m.identified, m.source) for m in report.speakers] == [
        ("Ana Lima", True, "voice"),
        ("Bruno Sá", True, "voice"),
        ("Davi Melo", True, "teams"),
        ("Elisa Rocha", True, "teams"),
    ]
    by_name = read_json(pipeline.segments_path(tracks_dir, "hybrid"))
    assert {name: [s["text"] for s in segs] for name, segs in by_name.items()} == {
        "Ana Lima": [" Aqui é a Ana."],
        "Bruno Sá": [" E aqui o Bruno."],
        "Davi Melo": [" Eu sou o Davi."],  # once, from his own track
        "Elisa Rocha": [" Sou a Elisa, sem cadastro."],
    }
    assert (tmp_path / "diarization_main.hybrid.rttm").is_file()


def test_run_hybrid_without_main_track_or_vad_uses_the_room_track(tmp_path, monkeypatch, store, settings):
    tracks_dir = str(tmp_path)
    session = make_session(
        tracks_dir,
        {
            "room": ("Sala LaCInA", [seg(0.5, 9.5, " Ana."), seg(10.5, 19.5, " Bruno."), seg(21.0, 24.0, " Davi.")]),
            "davi": ("Davi Melo", [seg(21.0, 24.0, " Davi.")]),
        },
    )
    room_wave = FakeWave([(0, 10, "ana"), (10, 20, "bruno"), (20.5, 24.5, "davi")])
    fakes = Fakes(
        monkeypatch, {"track_room": (room_wave, [(0, 10, "SPEAKER_00"), (10, 20, "SPEAKER_01"), (20.5, 24.5, "X")])}
    )
    report = pipeline.run_hybrid(tracks_dir, session, [ANA, BRUNO, DAVI], store=store, settings=settings)
    assert report.warnings == [pipeline.VAD_WINDOWS_UNAVAILABLE, pipeline.MAIN_TRACK_NOT_FOUND]
    assert fakes.diarize_calls == [("track_room", {"min_speakers": 1, "max_speakers": 4})]
    # Davi's whisper segments stand in for his VAD windows: 3 of the 4 s of cluster X are his.
    assert report.discarded_seconds["remote"] == 4.0
    by_name = read_json(pipeline.segments_path(tracks_dir, "hybrid"))
    assert by_name["Davi Melo"] == [seg(21.0, 24.0, " Davi.")]
    assert [m.name for m in report.speakers] == ["Ana Lima", "Bruno Sá", "Davi Melo"]


def test_shared_account_not_found_falls_back_to_voice_on_the_main_track(tmp_path, monkeypatch, store, settings):
    tracks_dir = str(tmp_path)
    (tmp_path / "track_mainAudio-abc.wav").write_bytes(b"RIFF")
    session = make_session(tracks_dir, {"davi": ("Davi Melo", [seg(21, 24, " oi")])})
    wave = FakeWave([(0, 10, "ana"), (10, 20, "bruno"), (20, 25, "davi")])
    fakes = Fakes(monkeypatch, {"main": (wave, [(0, 10, "A"), (10, 20, "B"), (20, 25, "D")])})
    fakes.whisper_segments = [seg(1, 9, " Ana."), seg(11, 19, " Bruno."), seg(21, 24, " Davi.")]

    report = pipeline.run_hybrid(tracks_dir, session, [ANA, BRUNO, DAVI], "pt", store=store, settings=settings)

    assert report.mode == "voice" and report.warnings == [SHARED_ACCOUNT_NOT_FOUND]
    assert fakes.whisper_calls == 1 and fakes.diarize_calls == [("main", {"min_speakers": 1, "max_speakers": 4})]
    assert [m.name for m in report.speakers] == ["Ana Lima", "Bruno Sá", "Davi Melo"]
    assert os.path.isfile(pipeline.segments_path(tracks_dir, "voice"))
    assert pipeline.current_segments_path(tracks_dir) == pipeline.segments_path(tracks_dir, "voice")


def test_modes_do_not_mix_their_files(tmp_path, monkeypatch, store, settings):
    tracks_dir = str(tmp_path)
    (tmp_path / "track_mainAudio-abc.wav").write_bytes(b"RIFF")
    session = make_session(
        tracks_dir,
        {"room": ("Sala LaCInA", [seg(0.5, 9.5, " Ana."), seg(10.5, 19.5, " Bruno.")]), "davi": ("Davi Melo", [])},
    )
    monkeypatch.setattr(vad, "vad_windows", lambda tracks_dir, *pads: {"room": [(0.0, 20.0)], "davi": []})
    wave = FakeWave([(0, 10, "ana"), (10, 20, "bruno")])
    fakes = Fakes(monkeypatch, {"main": (wave, [(0, 10, "A"), (10, 20, "B")])})
    fakes.whisper_segments = [seg(1, 9, " Ana (voz)."), seg(11, 19, " Bruno (voz).")]
    people = [ANA, BRUNO, DAVI]

    pipeline.run_voice(
        tracks_dir, str(tmp_path / "track_mainAudio-abc.wav"), people, "pt", store=store, settings=settings
    )
    pipeline.run_hybrid(tracks_dir, session, people, store=store, settings=settings)

    assert [t for t, _ in fakes.diarize_calls] == ["main", "main"]  # hybrid did not take the voice RTTM
    for mode in ("voice", "hybrid"):
        assert (tmp_path / f"diarization_main.{mode}.rttm").is_file()
    voice = read_json(pipeline.segments_path(tracks_dir, "voice"))
    hybrid = read_json(pipeline.segments_path(tracks_dir, "hybrid"))
    assert voice["Ana Lima"][0]["text"] == " Ana (voz)." and hybrid["Ana Lima"][0]["text"] == " Ana."
    assert read_json(tmp_path / pipeline.REPORT_FILE)["mode"] == "hybrid"
    assert pipeline.current_segments_path(tracks_dir) == pipeline.segments_path(tracks_dir, "hybrid")


def test_teams_speakers_from_vad_or_from_the_segments(tmp_path, monkeypatch):
    tracks_dir = str(tmp_path)
    session = make_session(
        tracks_dir,
        {
            "t2": ("Davi Melo", [seg(30, 32, " tchau")]),
            "t1": ("Sala LaCInA (Convidado)", [seg(1, 4, " oi"), seg(5, 6, " tudo")]),
            "t3": ("Fulano", []),
        },
    )
    room_only = [{"name": "Ana Lima", "external_id": "ext-ana", "account": ROOM}]
    speakers = pipeline.teams_speakers(tracks_dir, session, [*room_only, DAVI], windows={})
    assert [m.to_dict() for m in speakers] == [
        {
            "label": "t1",
            "name": "Ana Lima",  # the only person of that account
            "external_id": "ext-ana",
            "similarity": None,
            "identified": True,
            "seconds": 4.0,
            "reason": None,
            "source": "teams",
        },
        {
            "label": "t2",
            "name": "Davi Melo",
            "external_id": "ext-davi",
            "similarity": None,
            "identified": True,
            "seconds": 2.0,
            "reason": None,
            "source": "teams",
        },
        {
            "label": "t3",
            "name": "Fulano",  # not listed: the Teams display name
            "external_id": None,
            "similarity": None,
            "identified": True,
            "seconds": 0.0,
            "reason": None,
            "source": "teams",
        },
    ]
    monkeypatch.setattr(vad, "vad_windows", lambda tracks_dir, *pads: {"t1": [(0.0, 10.0)], "t2": [(29.0, 33.5)]})
    by_vad = pipeline.teams_speakers(tracks_dir, session, [DAVI], track_ids=["t1", "t2"])
    assert [(m.name, m.seconds) for m in by_vad] == [("Sala LaCInA (Convidado)", 10.0), ("Davi Melo", 4.5)]


def test_run_teams_names_the_tracks_and_keeps_two_with_the_same_name_apart(tmp_path):
    tracks_dir = str(tmp_path)
    session = make_session(
        tracks_dir,
        {
            "t1": ("Davi Melo (Convidado)", [seg(1, 2, " oi")]),
            "t2": ("Fulano", [seg(3, 4, " tudo bem")]),
            "t3": ("Fulano", [seg(5, 6, " tchau")]),
        },
    )

    report = pipeline.run_teams(tracks_dir, session, [DAVI], warnings=["possible_shared_account"])

    assert report.mode == "teams" and report.warnings == ["possible_shared_account"]
    assert [m.name for m in report.speakers] == ["Davi Melo", "Fulano", "Fulano"]
    assert read_json(pipeline.segments_path(tracks_dir, "teams")) == {
        "Davi Melo": [seg(1, 2, " oi")],  # the name of the person, without "(Convidado)"
        "Fulano": [seg(3, 4, " tudo bem")],
        "Fulano (t3)": [seg(5, 6, " tchau")],  # same display name: kept apart, as before Part 2
    }
    assert not os.path.exists(os.path.join(tracks_dir, pipeline.REPORT_FILE))  # the voice/hybrid cache is untouched


def test_vad_windows_are_the_slicing_windows(tmp_path):
    start = datetime.fromisoformat("2026-09-29T18:07:38.784062+00:00")
    ms = round(start.timestamp() * 1000)
    sidecar = {
        "session_id": "s",
        "tracks": {"mainAudio-abc": {"started_at": start.isoformat(), "ended_at": "2026-09-29T18:07:48.784062+00:00"}},
    }
    events = [
        ("aaa", "Ana", 0, 3),
        ("aaa", "Ana", 500, 5),
        ("aaa", "Ana", 3500, 3),
        ("bbb", "Bruno", 0, 3),
        ("bbb", "Bruno", 4500, 5),  # still speaking at the end
        ("ccc", "Carla", 0, 3),  # never spoke
    ]
    timeline = {
        "events": [
            {"type": "voice-level", "timestamp": ms + t, "data": {"id": i, "participantName": n, "classCount": c}}
            for i, n, t, c in events
        ]
    }
    (tmp_path / "session_sidecar.json").write_text(json.dumps(sidecar), encoding="utf-8")
    (tmp_path / "vad_timeline.json").write_text(json.dumps(timeline), encoding="utf-8")
    assert vad.vad_windows(str(tmp_path)) == {}  # no main track
    (tmp_path / "track_mainAudio-abc.wav").write_bytes(b"RIFF")

    windows = vad.vad_windows(str(tmp_path), 0.5, 0.5)
    assert list(windows) == ["aaa", "bbb"]
    assert windows["aaa"] == [(pytest.approx(0.0, abs=1e-3), pytest.approx(4.0, abs=1e-3))]
    assert windows["bbb"] == [(pytest.approx(4.0, abs=1e-3), pytest.approx(10.5, abs=1e-3))]
    assert vad.main_track_path(str(tmp_path)).endswith("track_mainAudio-abc.wav")


def test_run_voice_by_turns_diarizes_first_and_sends_the_turns_to_whisper(tmp_path, monkeypatch, store, settings):
    settings = settings.model_copy(update={"SPEAKERS_WHISPER_BY_TURNS": True})
    timeline = [(0, 10, "ana"), (10, 20, "bruno")]
    turns = [(0, 10, "SPEAKER_01"), (10, 20, "SPEAKER_00")]
    fakes = Fakes(monkeypatch, {"main": (FakeWave(timeline), turns)})
    sent = {}

    def transcribe_turns(wav_path, turns, language, settings, stats=None, use_energy=True):
        sent.update(turns=[(t.start, t.end) for t in turns], language=language, use_energy=use_energy)
        stats.update(chunks=1, sent_s=20.0, audio_s=20.0)
        return [seg(1.0, 9.0, " Bom dia."), seg(11.0, 19.0, " Eu fico com o relatório.")]

    monkeypatch.setattr(pipeline, "transcribe_turns", transcribe_turns)

    report = pipeline.run_voice(
        str(tmp_path), str(tmp_path / "a.wav"), [ANA, BRUNO], "pt", store=store, settings=settings
    )

    assert fakes.whisper_calls == 0  # never the whole track
    assert sent == {"turns": [(0, 10), (10, 20)], "language": "pt", "use_energy": True}
    by_name = read_json(pipeline.segments_path(str(tmp_path), "voice"))
    assert {n: [s["text"] for s in v] for n, v in by_name.items()} == {
        "Ana Lima": [" Bom dia."],
        "Bruno Sá": [" Eu fico com o relatório."],
    }
    assert report.tracks["main"]["whisper_chunks"] == {"chunks": 1, "sent_s": 20.0, "audio_s": 20.0}
    assert (tmp_path / pipeline.MAIN_SEGMENTS_FILE).is_file()  # cached: a retry does not run whisper again


def test_run_hybrid_by_turns_transcribes_only_the_room_turns_of_the_main_track(tmp_path, monkeypatch, store, settings):
    settings = settings.model_copy(update={"SPEAKERS_WHISPER_BY_TURNS": True})
    tracks_dir = str(tmp_path)
    (tmp_path / "track_mainAudio-abc.wav").write_bytes(b"RIFF")
    session = make_session(
        tracks_dir,
        {
            "room": ("Sala LaCInA (Convidado)", [seg(0.5, 9.5, " texto da faixa mascarada")]),
            "davi": ("Davi Melo", [seg(21.0, 24.0, " Eu sou o Davi.")]),
        },
    )
    monkeypatch.setattr(vad, "vad_windows", lambda tracks_dir, *pads: {"room": [(0.0, 20.0)], "davi": [(20.0, 25.0)]})
    main_wave = FakeWave([(0, 10, "ana"), (10, 20, "bruno"), (20, 25, "davi")])
    Fakes(monkeypatch, {"main": (main_wave, [(0, 10, "S0"), (10, 20, "S1"), (20, 25, "S2")])})
    sent = {}

    def transcribe_turns(wav_path, turns, language, settings, stats=None, use_energy=True):
        sent.update(turns=sorted((t.start, t.end, t.label) for t in turns), use_energy=use_energy)
        return [seg(1.0, 9.0, " Aqui é a Ana."), seg(11.0, 19.0, " E aqui o Bruno.")]

    monkeypatch.setattr(pipeline, "transcribe_turns", transcribe_turns)

    pipeline.run_hybrid(tracks_dir, session, [ANA, BRUNO, DAVI], "pt", store=store, settings=settings)

    assert sent == {"turns": [(0, 10, "S0"), (10, 20, "S1")], "use_energy": False}  # Davi's remote turn is not sent
    by_name = read_json(pipeline.segments_path(tracks_dir, "hybrid"))
    assert {n: [s["text"] for s in v] for n, v in by_name.items()} == {
        "Ana Lima": [" Aqui é a Ana."],
        "Bruno Sá": [" E aqui o Bruno."],
        "Davi Melo": [" Eu sou o Davi."],
    }
    assert (tmp_path / pipeline.room_segments_file("hybrid")).is_file()
