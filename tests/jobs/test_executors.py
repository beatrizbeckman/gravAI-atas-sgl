import json
import os
import time

import pytest

from gravai.jobs import executors
from gravai.jobs.store import JobStore
from gravai.jobs.worker import JobWorker
from gravai.minutes.generate import MinutesError
from gravai.models import Session
from gravai.recording import pipeline
from gravai.recording.utils import JoinFailed, NotAdmitted
from gravai.slicing import slice as slice_module
from gravai.speakers.errors import SpeakerModelsUnavailable, TranscriptionFailed
from gravai.speakers.identification import Match
from gravai.speakers.pipeline import SpeakerReport, write_speaker_segments
from tests.recordings import seg, teams_report, write_recording


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Fake LLM, recordings and minutes under tmp_path."""
    monkeypatch.setenv("LLM_PROVIDER", "fake")
    monkeypatch.setenv("SAVE_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def store():
    s = JobStore(":memory:")
    yield s
    s.close()


@pytest.fixture
def worker(store):
    return JobWorker(store, executors.EXECUTORS)


def test_from_transcript_writes_the_docx_under_save_dir(env, store, worker, meeting, speakers):
    job = store.create("from_transcript", "dell", meeting["header"], {"utterances": meeting["utterances"]})

    done = worker.run(job.id)

    assert done.status == "done", done.error
    assert done.result.llm_model == "fake" and done.result.parts == 2  # ~13k chars, LLM_MAX_CHARS 12k
    assert done.result.llm_calls == 3 and done.result.llm_usage["estimated"] is True  # fake: no usage reported
    assert done.result.participants == speakers
    assert done.result.download_url == f"/minutes/jobs/{job.id}/download"
    assert done.result.filename.startswith("ata_dell_") and done.result.filename.endswith(
        "_controle-remoto-universal.docx"
    )
    assert done.docx_path == os.path.join(str(env), "minutes", job.id, done.result.filename)
    assert os.path.getsize(done.docx_path) > 0
    assert set(done.minutes) == {
        "resumo_topicos",
        "topicos",
        "resumo",
        "finalizado",
        "em_andamento",
        "ideias_propostas",
        "duvidas",
        "pendencias",
        "decisoes",
        "plano_acao",
        "proxima_reuniao",
    }


def test_from_transcript_with_custom_template_and_participants(env, store, worker, short_meeting):
    params = {
        "utterances": short_meeting["utterances"],
        "participants": ["Equipe Dell", "LaCInA"],
        "custom": {"instructions": "Resuma."},
    }
    job = store.create("from_transcript", "custom", {"projeto": "X", "data": "01/10/2026"}, params)
    done = worker.run(job.id)
    assert done.status == "done", done.error
    assert done.participants == ["Equipe Dell", "LaCInA"] and set(done.minutes) == {"conteudo"}


def test_from_recording_normalizes_the_tracks_first(env, store, worker):
    folder = env / "abc_tracks"
    write_recording(
        folder,
        {
            "Ana": [
                seg(0.0, 2.0, "Bom dia, vamos começar a daily."),
                seg(10.0, 12.0, "Legendas pela comunidade Amara.org"),
            ],
            "Bruno": [seg(3.0, 5.0, "Ontem terminei o endpoint de anexos.")],
        },
    )
    stages = []
    store_update = store.update

    def spy(job_id, **fields):
        if fields.get("stage"):
            stages.append(fields["stage"])
        return store_update(job_id, **fields)

    store.update = spy
    job = store.create("from_recording", "daily", {"projeto": "X", "data": "01/10/2026"}, {"tracks_dir": str(folder)})
    done = worker.run(job.id)

    assert done.status == "done", done.error
    assert stages == ["normalizing", "generating", "rendering"]
    assert done.result.utterances == 2 and done.result.participants == ["Ana", "Bruno"]


def test_from_recording_with_bad_folder_is_transcription_failed(env, store, worker):
    job = store.create(
        "from_recording", "daily", {"projeto": "X", "data": "01/10/2026"}, {"tracks_dir": str(env / "missing_tracks")}
    )
    assert worker.run(job.id).error.code == "transcription_failed"

    empty = env / "empty_tracks"
    empty.mkdir()
    job = store.create("from_recording", "daily", {"projeto": "X", "data": "01/10/2026"}, {"tracks_dir": str(empty)})
    failed = worker.run(job.id)
    assert failed.error.code == "empty_transcript"


def test_record_and_generate_runs_record_transcribe_normalize_generate(env, store, worker, monkeypatch):
    folder = env / "rec_tracks"
    calls = []

    class FakeRecorder:
        def record_meeting_with_ws_audio_server(self, url, max_seconds=None, stop_event=None, admitted_event=None):
            calls.append(("record", url, max_seconds))
            write_recording(folder, {"Ana": [seg(0.0, 2.0, "Fala da Ana.")]})
            return str(folder)

    def fake_transcribe(tracks_dir, job):
        calls.append(("transcribe", tracks_dir))
        return teams_report()

    monkeypatch.setattr("gravai.recording.teams.TeamsMeetingRecorder", FakeRecorder)
    monkeypatch.setattr(executors, "_transcribe", fake_transcribe)

    job = store.create(
        "record_and_generate",
        "daily",
        {"projeto": "X", "data": "01/10/2026"},
        {"meeting_url": "https://teams.live.com/meet/1", "max_recording_seconds": 900},
    )
    done = worker.run(job.id)

    assert done.status == "done", done.error
    assert calls == [("record", "https://teams.live.com/meet/1", 900), ("transcribe", str(folder))]
    assert pipeline.active_recordings() == 0


def test_record_and_generate_fills_date_and_time_from_the_recording(env, store, worker, monkeypatch):
    folder = env / "timed_tracks"

    class FakeRecorder:
        def record_meeting_with_ws_audio_server(self, url, max_seconds=None, stop_event=None, admitted_event=None):
            write_recording(folder, {"Ana": [seg(0.0, 2.0, "Fala da Ana.")]})
            # 2026-10-24 13:05 to 14:10 UTC, as the recorder writes it.
            meta = {"page_start_ms": 1792847100000, "page_end_ms": 1792851000000}
            (folder / "vad_timeline.json").write_text(json.dumps({"meta": meta, "events": []}), encoding="utf-8")
            return str(folder)

    monkeypatch.setattr("gravai.recording.teams.TeamsMeetingRecorder", FakeRecorder)
    monkeypatch.setattr(executors, "_transcribe", teams_report)
    monkeypatch.setenv("TIMEZONE", "America/Fortaleza")

    job = store.create(
        "record_and_generate", "dell", {"projeto": "X"}, {"meeting_url": "https://teams.live.com/meet/1"}
    )
    done = worker.run(job.id)

    assert done.status == "done", done.error
    assert done.header["data"] == "24/10/2026" and done.header["horario"] == "10:05 – 11:10"


def test_record_and_generate_failures_are_recording_failed(env, store, worker, monkeypatch):
    class BrokenRecorder:
        def record_meeting_with_ws_audio_server(self, url, max_seconds=None, stop_event=None, admitted_event=None):
            raise RuntimeError("Rejected from joining the meeting")

    monkeypatch.setattr("gravai.recording.teams.TeamsMeetingRecorder", BrokenRecorder)
    job = store.create(
        "record_and_generate",
        "daily",
        {"projeto": "X", "data": "01/10/2026"},
        {"meeting_url": "https://teams.live.com/meet/1"},
    )
    failed = worker.run(job.id)
    assert failed.error.code == "recording_failed" and "Rejected" in failed.error.message
    assert pipeline.active_recordings() == 0

    # Every recorder slot taken (here: the only one, by another meeting).
    monkeypatch.setenv("MAX_CONCURRENT_RECORDINGS", "1")
    monkeypatch.setitem(pipeline._active, "other-meeting", object())
    job = store.create(
        "record_and_generate",
        "daily",
        {"projeto": "X", "data": "01/10/2026"},
        {"meeting_url": "https://teams.live.com/meet/1"},
    )
    failed = worker.run(job.id)
    assert failed.error.code == "recording_failed" and "no recorder available" in failed.error.message


def test_recording_runs_in_the_preparing_lane_and_waits_for_processing(env, store, monkeypatch):
    folder = env / "lane_tracks"

    class FakeRecorder:
        def record_meeting_with_ws_audio_server(self, url, max_seconds=None, stop_event=None, admitted_event=None):
            write_recording(folder, {"Ana": [seg(0.0, 2.0, "Fala da Ana.")]})
            return str(folder)

    monkeypatch.setattr("gravai.recording.teams.TeamsMeetingRecorder", FakeRecorder)
    monkeypatch.setattr(executors, "_transcribe", teams_report)
    worker = JobWorker(store, executors.EXECUTORS, preparers=executors.PREPARERS)
    job = store.create(
        "record_and_generate", "dell", {"projeto": "X"}, {"meeting_url": "https://teams.live.com/meet/1"}
    )

    recorded = worker.prepare(job.id)
    assert recorded.status == "running" and recorded.stage == "waiting"
    assert recorded.params["tracks_dir"] == str(folder) and recorded.header["data"]  # date filled already

    done = worker.run(job.id)
    assert done.status == "done", done.error
    assert (done.header["data"], done.header["horario"]) == (recorded.header["data"], recorded.header["horario"])


def test_llm_failure_in_a_job_keeps_the_contract_code(env, store, worker, monkeypatch, short_meeting):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:1")  # nothing listens here
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "2")
    job = store.create("from_transcript", "dell", short_meeting["header"], {"utterances": short_meeting["utterances"]})
    failed = worker.run(job.id)
    assert failed.status == "failed" and failed.error.code == "llm_unreachable"


def test_jobs_split_the_transcript_by_llm_max_chars(env, store, worker, meeting, monkeypatch):
    # On a paid plan LLM_MAX_CHARS can go up and the same meeting fits in one request.
    monkeypatch.setenv("LLM_MAX_CHARS", "24000")
    job = store.create("from_transcript", "dell", meeting["header"], {"utterances": meeting["utterances"]})
    done = worker.run(job.id)
    assert done.status == "done", done.error
    assert done.result.parts == 1 and done.result.llm_calls == 1
    assert (env / "llm_usage.csv").exists()  # one row per minutes, under SAVE_DIR


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (NotAdmitted("rejected", "denied"), "not_admitted"),
        (NotAdmitted("lobby_timeout", "nobody let the bot in within 600s"), "not_admitted"),
        (NotAdmitted("cancelled", "cancelled in the lobby"), "join_cancelled"),
        (JoinFailed("Microsoft Teams did not show the pre-join screen"), "join_failed"),
    ],
)
def test_each_way_of_not_getting_in_has_its_own_code(env, store, worker, monkeypatch, error, code):
    class Recorder:
        def record_meeting_with_ws_audio_server(self, url, max_seconds=None, stop_event=None, admitted_event=None):
            raise error

    monkeypatch.setattr("gravai.recording.teams.TeamsMeetingRecorder", Recorder)
    job = store.create(
        "record_and_generate", "dell", {"projeto": "X"}, {"meeting_url": "https://teams.live.com/meet/1"}
    )
    failed = worker.run(job.id)
    assert failed.status == "failed" and failed.error.code == code
    assert "tracks_dir" not in failed.params  # nothing recorded: "join again" records from scratch


def test_stage_is_joining_until_the_bot_is_let_in(env, store, worker, monkeypatch):
    folder = env / "admit_tracks"
    stages = []

    class Recorder:
        def record_meeting_with_ws_audio_server(self, url, max_seconds=None, stop_event=None, admitted_event=None):
            stages.append(store.get(job.id).stage)  # in the lobby
            admitted_event.set()
            deadline = time.time() + 5
            while store.get(job.id).stage != "recording" and time.time() < deadline:
                time.sleep(0.05)
            stages.append(store.get(job.id).stage)  # inside the meeting
            write_recording(folder, {"Ana": [seg(0.0, 2.0, "Fala da Ana.")]})
            return str(folder)

    monkeypatch.setattr("gravai.recording.teams.TeamsMeetingRecorder", Recorder)
    monkeypatch.setattr(executors, "_transcribe", teams_report)
    job = store.create(
        "record_and_generate", "dell", {"projeto": "X"}, {"meeting_url": "https://teams.live.com/meet/1"}
    )
    assert worker.run(job.id).status == "done"
    assert stages == ["joining", "recording"]


def _recording_job(store, folder, **params):
    params = {"meeting_url": "https://teams.live.com/meet/1", "tracks_dir": str(folder), **params}
    job = store.create("record_and_generate", "dell", {"projeto": "X", "data": "01/10/2026"}, params)
    store.update(job.id, status="running", stage="waiting")  # recorded already, waiting for its turn
    return job


@pytest.fixture
def recorded(env, monkeypatch):
    """
    A recording with two Teams accounts, "Ana Lima (Convidado)" and "Sala", and
    slicing/whisper replaced: they only count their calls (the files are written already).
    """
    folder = env / "meeting_tracks"
    write_recording(
        folder,
        {
            "Ana Lima (Convidado)": [seg(0.0, 2.0, "Bom dia a todos.")],
            "Sala": [seg(3.0, 5.0, "Bom dia, Ana.")],
        },
    )
    calls = {"slice": 0, "whisper": 0}

    def slice_tracks(tracks_dir):
        calls["slice"] += 1
        with open(os.path.join(tracks_dir, "session_transcription.json"), encoding="utf-8") as f:
            return "meta.json", Session.model_validate(json.load(f))

    def transcribe_tracks(tracks_dir, session, language=None):
        calls["whisper"] += 1

    monkeypatch.setattr(pipeline, "slice_tracks", slice_tracks)
    monkeypatch.setattr(pipeline, "transcribe_tracks", transcribe_tracks)
    return folder, calls


ANA = {"name": "Ana Lima", "external_id": "u-ana", "account": None}
BRUNO = {"name": "Bruno Sá", "external_id": "u-bruno", "account": "Sala"}
CARLA = {"name": "Carla Dias", "external_id": "u-carla", "account": "Sala"}


def _voice_report(mode, folder, names, warnings=()):
    """What run_voice/run_hybrid leave behind: the segments file of the mode and the report."""
    segments = {name: [seg(float(i * 3), float(i * 3 + 2), f"Fala de {name}.")] for i, name in enumerate(names)}
    write_speaker_segments(str(folder), mode, segments)
    matches = [
        Match(f"SPEAKER_0{i}", name, None, 0.8, not name.startswith("Não identificado"), 2.0, None)
        for i, name in enumerate(names)
    ]
    return SpeakerReport(
        mode=mode,
        speakers=matches,
        warnings=list(warnings),
        diarization_model="fake/diarization",
        embedding_model="fake/ecapa",
        threshold=0.5,
        timings={},
    )


def test_no_audio_when_nothing_was_captured_or_nobody_spoke(env, store, monkeypatch):
    empty = env / "empty_tracks"
    empty.mkdir()
    with pytest.raises(MinutesError) as info:
        executors._transcribe(str(empty), _recording_job(store, empty))
    assert info.value.code == "no_audio"

    (empty / "track_mainAudio-1.wav").write_bytes(b"")
    session = type("S", (), {"tracks": {}})()
    monkeypatch.setattr(pipeline, "slice_tracks", lambda tracks_dir: ("meta.json", session))
    with pytest.raises(MinutesError) as info:
        executors._transcribe(str(empty), _recording_job(store, empty))
    assert info.value.code == "no_audio" and "nobody spoke" in info.value.message


def test_teams_mode_names_each_track_after_its_account(store, worker, recorded):
    folder, calls = recorded
    sala_owner = {"name": "Davi Melo", "external_id": "u-davi", "account": "Sala"}
    job = _recording_job(store, folder, participants=["Ana Lima", "Davi Melo"], people=[ANA, sala_owner])

    done = worker.run(job.id)

    assert done.status == "done", done.error
    assert calls == {"slice": 1, "whisper": 1}
    assert done.result.speaker_mode == "teams" and done.result.speaker_warnings == []
    # The Teams display names become the names of the people (no "(Convidado)"), in order of first speech.
    assert [(s["name"], s["external_id"], s["source"]) for s in done.result.speakers] == [
        ("Ana Lima", "u-ana", "teams"),
        ("Davi Melo", "u-davi", "teams"),
    ]
    with open(folder / "speaker_segments.teams.json", encoding="utf-8") as f:
        assert set(json.load(f)) == {"Ana Lima", "Davi Melo"}


def test_clients_that_send_only_names_keep_the_teams_mode(store, worker, recorded):
    folder, _ = recorded
    job = _recording_job(store, folder, participants=["Ana Lima", "Bruno Sá", "Carla Dias"])

    done = worker.run(job.id)

    assert done.status == "done", done.error
    assert done.result.speaker_mode == "teams"
    # Three people listed, two accounts spoke: maybe someone shared an account.
    assert done.result.speaker_warnings == ["possible_shared_account"]
    assert [s["name"] for s in done.result.speakers] == ["Ana Lima", "Sala"]


def test_voice_mode_runs_whisper_once_and_never_slices(store, worker, recorded, monkeypatch):
    folder, calls = recorded
    seen = {}

    def run_voice(tracks_dir, wav_path, people, language, *, warnings=None):
        seen.update(wav=os.path.basename(wav_path), people=people, language=language)
        return _voice_report("voice", folder, ["Bruno Sá", "Não identificado 1"], warnings or [])

    monkeypatch.setattr(executors.speakers, "run_voice", run_voice)
    job = _recording_job(store, folder, people=[BRUNO, CARLA], speaker_mode="voice", language="pt")

    done = worker.run(job.id)

    assert done.status == "done", done.error
    assert calls == {"slice": 0, "whisper": 0}  # whisper runs inside run_voice, on the main track
    assert seen == {"wav": "track_mainAudio-1.wav", "people": [BRUNO, CARLA], "language": "pt"}
    assert done.result.speaker_mode == "voice"
    assert [(s["name"], s["identified"]) for s in done.result.speakers] == [
        ("Bruno Sá", True),
        ("Não identificado 1", False),
    ]


def test_voice_mode_waits_for_the_recorder_to_close_the_tracks_before_whisper(store, worker, recorded, monkeypatch):
    # R1 (27/12): without the slicing nothing waited, and whisper read the raw track at half speed.
    folder, _ = recorded
    order = []
    monkeypatch.setattr(executors, "wait_for_closed_tracks", lambda tracks_dir: order.append("wait"))

    def run_voice(tracks_dir, wav_path, people, language, *, warnings=None):
        order.append("voice")
        return _voice_report("voice", folder, ["Bruno Sá"], [])

    monkeypatch.setattr(executors.speakers, "run_voice", run_voice)
    job = _recording_job(store, folder, people=[BRUNO, CARLA], speaker_mode="voice")

    done = worker.run(job.id)

    assert done.status == "done", done.error
    assert order == ["wait", "voice"]


def test_voice_mode_fails_cleanly_when_the_recorder_never_closed_the_tracks(store, worker, recorded, monkeypatch):
    folder, _ = recorded
    os.remove(os.path.join(folder, "session_sidecar.json"))
    monkeypatch.setattr(
        executors, "wait_for_closed_tracks", lambda tracks_dir: slice_module.wait_for_closed_tracks(tracks_dir, 0)
    )
    monkeypatch.setattr(executors.speakers, "run_voice", lambda *a, **k: pytest.fail("whisper must not run"))
    job = _recording_job(store, folder, people=[BRUNO, CARLA], speaker_mode="voice")

    done = worker.run(job.id)

    assert done.status == "failed"
    assert done.error.code == "transcription_failed"


def test_auto_mode_uses_hybrid_for_a_shared_account_among_individual_ones(store, worker, recorded, monkeypatch):
    folder, calls = recorded
    monkeypatch.setattr(
        executors.speakers,
        "run_hybrid",
        lambda tracks_dir, session, people, language: _voice_report(
            "hybrid", folder, ["Ana Lima", "Bruno Sá", "Carla Dias"], ["enrollment_too_short"]
        ),
    )
    job = _recording_job(store, folder, people=[ANA, BRUNO, CARLA])

    done = worker.run(job.id)

    assert done.status == "done", done.error
    assert calls == {"slice": 1, "whisper": 1}  # the individual accounts are still transcribed per track
    assert done.result.speaker_mode == "hybrid"
    assert done.result.speaker_warnings == ["enrollment_too_short"]
    assert [s["name"] for s in done.result.speakers] == ["Ana Lima", "Bruno Sá", "Carla Dias"]


def test_auto_mode_falls_back_to_voice_when_the_tracks_cannot_be_sliced(store, worker, recorded, monkeypatch):
    folder, _ = recorded

    def broken_slicing(tracks_dir):
        raise RuntimeError("no VAD timeline")

    monkeypatch.setattr(pipeline, "slice_tracks", broken_slicing)
    monkeypatch.setattr(
        executors.speakers,
        "run_voice",
        lambda tracks_dir, wav_path, people, language, *, warnings=None: _voice_report("voice", folder, ["Bruno Sá"]),
    )
    job = _recording_job(store, folder, people=[BRUNO, CARLA])  # everyone in one shared account

    done = worker.run(job.id)

    assert done.status == "done", done.error
    assert done.result.speaker_mode == "voice"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (SpeakerModelsUnavailable("terms not accepted"), "speaker_models_unavailable"),
        (ImportError("No module named 'torch'"), "speaker_models_unavailable"),
        (TranscriptionFailed("Error from whisper server: 500"), "transcription_failed"),
        (RuntimeError("out of memory"), "diarization_failed"),
    ],
)
def test_speaker_identification_failures_have_their_own_codes(store, worker, recorded, monkeypatch, error, code):
    folder, _ = recorded

    def run_voice(*args, **kwargs):
        raise error

    monkeypatch.setattr(executors.speakers, "run_voice", run_voice)
    job = _recording_job(store, folder, people=[BRUNO, CARLA], speaker_mode="voice")

    failed = worker.run(job.id)

    assert failed.status == "failed" and failed.error.code == code


def test_generate_again_reuses_the_transcription(store, worker, recorded):
    folder, calls = recorded
    job = _recording_job(store, folder, participants=["Ana Lima"])
    assert worker.run(job.id).status == "done"
    assert calls == {"slice": 1, "whisper": 1}  # first time: sliced and transcribed

    store.update(job.id, status="running", stage="waiting", params={**job.params, "retry": True})
    again = worker.run(job.id)
    assert again.status == "done", again.error
    assert calls == {"slice": 1, "whisper": 1}  # again: the tracks come from the transcription on disk
    assert again.result.speaker_mode == "teams"


def _spy_participants(monkeypatch) -> dict:
    """Records the participants generate_minutes receives, then lets it run."""
    seen = {}
    real = executors.generate_minutes

    def generate_minutes(*args, participants=None, **kwargs):
        seen["participants"] = participants
        return real(*args, participants=participants, **kwargs)

    monkeypatch.setattr(executors, "generate_minutes", generate_minutes)
    return seen


def test_from_audio_runs_the_voice_mode_on_the_upload(env, store, worker, monkeypatch):
    folder = env / "uploads" / "abc"
    folder.mkdir(parents=True)
    (folder / "track_mainAudio.wav").write_bytes(b"")
    seen = {}

    def run_voice(tracks_dir, wav_path, people, language, *, warnings=None):
        seen.update(wav=os.path.basename(wav_path), language=language)
        return _voice_report("voice", folder, ["Bruno Sá", "Não identificado 1"])

    monkeypatch.setattr(executors.speakers, "run_voice", run_voice)
    spy = _spy_participants(monkeypatch)
    params = {"tracks_dir": str(folder), "language": "pt", "people": [BRUNO], "speaker_mode": "hybrid"}
    job = store.create("from_audio", "dell", {"projeto": "X", "data": "01/10/2026"}, params)

    done = worker.run(job.id)

    assert done.status == "done", done.error
    assert seen == {"wav": "track_mainAudio.wav", "language": "pt"}  # always voice: an upload has no tracks
    assert done.result.speaker_mode == "voice"
    # No participants sent: the identified speakers, without the "Não identificado".
    assert spy["participants"] == ["Bruno Sá"]


def test_participants_sent_by_the_client_are_kept(env, store, worker, recorded, monkeypatch):
    folder, _ = recorded
    monkeypatch.setattr(
        executors.speakers,
        "run_voice",
        lambda tracks_dir, wav_path, people, language, *, warnings=None: _voice_report(
            "voice", folder, ["Não identificado 1"]
        ),
    )
    spy = _spy_participants(monkeypatch)
    job = _recording_job(store, folder, participants=["Bruno Sá", "Carla Dias"], speaker_mode="voice")
    assert worker.run(job.id).status == "done"
    assert spy["participants"] == ["Bruno Sá", "Carla Dias"]

    # Nobody identified and no list: generate_minutes decides (every speaker).
    job = _recording_job(store, folder, speaker_mode="voice")
    assert worker.run(job.id).status == "done"
    assert spy["participants"] is None


def test_from_recording_identifies_voices_reusing_the_transcription(env, store, worker, recorded, monkeypatch):
    folder, calls = recorded
    monkeypatch.setattr(
        executors.speakers,
        "run_hybrid",
        lambda tracks_dir, session, people, language: _voice_report("hybrid", folder, ["Ana Lima", "Bruno Sá"]),
    )
    params = {"tracks_dir": str(folder), "people": [ANA, BRUNO, CARLA]}  # "Sala" is shared: hybrid
    job = store.create("from_recording", "dell", {"projeto": "X", "data": "01/10/2026"}, params)

    done = worker.run(job.id)

    assert done.status == "done", done.error
    assert calls == {"slice": 0, "whisper": 0}  # the tracks and their transcription on disk are reused
    assert done.result.speaker_mode == "hybrid"
