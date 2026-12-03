import json
import os
import time

import pytest

from gravai.jobs import executors
from gravai.jobs.store import JobStore
from gravai.jobs.worker import JobWorker
from gravai.minutes.generate import MinutesError
from gravai.recording import pipeline
from gravai.recording.utils import JoinFailed, NotAdmitted


def seg(start, end, text):
    return {"id": 0, "start": start, "end": end, "text": text, "no_speech_prob": 0.0}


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


def _write_recording(folder, speakers: dict[str, list[dict]]):
    folder.mkdir(parents=True, exist_ok=True)
    tracks = {}
    for i, (name, segments) in enumerate(speakers.items()):
        pid = f"speaking-element-{i}"
        path = folder / f"track_{pid}_transcription_segments.json"
        path.write_text(json.dumps(segments), encoding="utf-8")
        tracks[pid] = {
            "participant_name": name,
            "transcription": {"transcription_segments_file_path": f"/app/tmp/x_tracks/{path.name}"},
        }
    (folder / "session_transcription.json").write_text(json.dumps({"tracks": tracks}), encoding="utf-8")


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
    _write_recording(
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
            _write_recording(folder, {"Ana": [seg(0.0, 2.0, "Fala da Ana.")]})
            return str(folder)

    def fake_transcribe(tracks_dir, language=None):
        calls.append(("transcribe", tracks_dir))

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
            _write_recording(folder, {"Ana": [seg(0.0, 2.0, "Fala da Ana.")]})
            # 2026-10-24 13:05 to 14:10 UTC, as the recorder writes it.
            meta = {"page_start_ms": 1792847100000, "page_end_ms": 1792851000000}
            (folder / "vad_timeline.json").write_text(json.dumps({"meta": meta, "events": []}), encoding="utf-8")
            return str(folder)

    monkeypatch.setattr("gravai.recording.teams.TeamsMeetingRecorder", FakeRecorder)
    monkeypatch.setattr(executors, "_transcribe", lambda tracks_dir, language=None: None)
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
            _write_recording(folder, {"Ana": [seg(0.0, 2.0, "Fala da Ana.")]})
            return str(folder)

    monkeypatch.setattr("gravai.recording.teams.TeamsMeetingRecorder", FakeRecorder)
    monkeypatch.setattr(executors, "_transcribe", lambda tracks_dir, language=None: None)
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
            _write_recording(folder, {"Ana": [seg(0.0, 2.0, "Fala da Ana.")]})
            return str(folder)

    monkeypatch.setattr("gravai.recording.teams.TeamsMeetingRecorder", Recorder)
    monkeypatch.setattr(executors, "_transcribe", lambda tracks_dir, language=None: None)
    job = store.create(
        "record_and_generate", "dell", {"projeto": "X"}, {"meeting_url": "https://teams.live.com/meet/1"}
    )
    assert worker.run(job.id).status == "done"
    assert stages == ["joining", "recording"]


def test_no_audio_when_nothing_was_captured_or_nobody_spoke(env, monkeypatch):
    empty = env / "empty_tracks"
    empty.mkdir()
    with pytest.raises(MinutesError) as info:
        executors._transcribe(str(empty))
    assert info.value.code == "no_audio"

    (empty / "track_mainAudio-1.wav").write_bytes(b"")
    session = type("S", (), {"tracks": {}})()
    monkeypatch.setattr(pipeline, "slice_tracks", lambda tracks_dir: ("meta.json", session))
    with pytest.raises(MinutesError) as info:
        executors._transcribe(str(empty))
    assert info.value.code == "no_audio" and "nobody spoke" in info.value.message


def test_generate_again_reuses_the_transcription(env, store, worker, monkeypatch):
    folder = env / "retry_tracks"
    _write_recording(folder, {"Ana": [seg(0.0, 2.0, "Fala da Ana.")]})
    calls = []
    monkeypatch.setattr(executors, "_transcribe", lambda tracks_dir, language=None: calls.append(tracks_dir))
    params = {"meeting_url": "https://teams.live.com/meet/1", "tracks_dir": str(folder)}
    job = store.create("record_and_generate", "dell", {"projeto": "X", "data": "01/10/2026"}, params)
    store.update(job.id, status="running", stage="waiting")
    assert worker.run(job.id).status == "done" and calls == [str(folder)]  # first time: whisper runs

    store.update(job.id, status="running", stage="waiting", params={**params, "retry": True})
    assert worker.run(job.id).status == "done" and calls == [str(folder)]  # again: whisper is skipped
