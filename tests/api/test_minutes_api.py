import io
import json
import os
import shutil
import time
import wave

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gravai.api.minutes import DOCX_MEDIA_TYPE, router
from gravai.jobs.runtime import JobsRuntime
from gravai.jobs.store import JobStore
from gravai.minutes import llm
from gravai.speakers.identification import Match
from tests.recordings import seg, teams_report, write_recording, write_wav


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "fake")
    monkeypatch.setenv("SAVE_DIR", str(tmp_path))
    rt = JobsRuntime(JobStore(":memory:"))
    yield rt  # the worker thread is not started: tests run jobs with rt.worker.run(id)
    rt.store.close()


@pytest.fixture
def client(runtime):
    app = FastAPI()
    app.include_router(router)
    app.state.jobs = runtime
    return TestClient(app)


@pytest.fixture
def dell_body(meeting):
    return {"template": "dell", "header": meeting["header"], "utterances": meeting["utterances"]}


# ------------------------------------------------------------- templates


def test_templates_lists_every_template_with_its_header_fields(client):
    data = client.get("/minutes/templates").json()["templates"]
    assert [t["id"] for t in data] == ["custom", "daily", "dell", "professores"]
    dell = next(t for t in data if t["id"] == "dell")
    assert dell["name"] == "Ata Dell" and dell["description"]
    assert [(h["key"], h["required"]) for h in dell["header"]] == [
        ("projeto", True),
        ("data", True),
        ("horario", False),
    ]
    assert dell["header"][1]["format"] == "DD/MM/AAAA"
    assert dell["participants"] == {"source": "transcript", "label": "Participantes"}
    assert {s["key"] for s in dell["sections"]} >= {"topicos", "decisoes", "plano_acao"}
    prof = next(t for t in data if t["id"] == "professores")
    assert not {"professores", "tipo"} & {h["key"] for h in prof["header"]}


# ------------------------------------------------------- from-transcript


def test_from_transcript_full_cycle(client, runtime, dell_body, speakers):
    created = client.post("/minutes/from-transcript", json=dell_body)
    assert created.status_code == 202, created.text
    job = created.json()
    assert job["status"] == "queued" and job["kind"] == "from_transcript" and job["template"] == "dell"
    assert set(job) == {
        "id",
        "kind",
        "status",
        "stage",
        "template",
        "header",
        "project_id",
        "created_at",
        "updated_at",
        "finished_at",
        "result",
        "error",
    }
    assert runtime.worker.pending == 1

    # Not done yet: result and download refuse with 409.
    assert client.get(f"/minutes/jobs/{job['id']}/download").status_code == 409
    assert client.get(f"/minutes/jobs/{job['id']}/result").status_code == 409

    runtime.worker.run(job["id"])

    done = client.get(f"/minutes/jobs/{job['id']}").json()
    assert done["status"] == "done" and done["error"] is None and done["finished_at"]
    assert done["result"]["download_url"] == f"/minutes/jobs/{job['id']}/download"
    assert done["result"]["participants"] == speakers
    assert (
        done["result"]["llm_model"] == "fake" and done["result"]["parts"] == 2
    )  # ES2004a (~13k chars) in parts of LLM_MAX_CHARS=12k
    assert done["result"]["utterances"] == len(dell_body["utterances"])

    result = client.get(f"/minutes/jobs/{job['id']}/result").json()
    assert result["template"] == "dell" and result["participants"] == speakers
    assert result["minutes"]["plano_acao"][0]["id"] == "A1"

    download = client.get(f"/minutes/jobs/{job['id']}/download")
    assert download.status_code == 200
    assert download.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert done["result"]["filename"] in download.headers["content-disposition"]
    assert download.content[:2] == b"PK"  # a .docx is a zip


def test_draft_turns_a_description_into_a_custom_that_generates_minutes(client, runtime, dell_body):
    drafted = client.post(
        "/minutes/templates/draft", json={"description": "Quero o objetivo, as decisões e as tarefas."}
    )
    assert drafted.status_code == 200, drafted.text
    custom = drafted.json()["custom"]
    assert custom["sections"] and drafted.json()["llm_model"] == "fake"

    # The draft is sent back as it is, as the `custom` of a minutes request.
    body = {**dell_body, "template": "custom", "custom": custom, "header": {"projeto": "X", "data": "01/10/2026"}}
    created = client.post("/minutes/from-transcript", json=body)
    assert created.status_code == 202, created.text
    assert runtime.worker.run(created.json()["id"]).status == "done"


def test_draft_validation_and_llm_errors(client, monkeypatch):
    assert client.post("/minutes/templates/draft", json={"description": "curta"}).status_code == 422
    monkeypatch.setattr(
        "gravai.minutes.template_draft.llm.generate",
        lambda system, user, **kw: (_ for _ in ()).throw(RuntimeError("provider down")),
    )
    down = client.post("/minutes/templates/draft", json={"description": "Quero o objetivo e as decisões."})
    assert down.status_code == 503 and "llm_unreachable" in down.json()["detail"]
    monkeypatch.setattr("gravai.minutes.template_draft.llm.generate", lambda system, user, **kw: "não sei")
    bad = client.post("/minutes/templates/draft", json={"description": "Quero o objetivo e as decisões."})
    assert bad.status_code == 502 and "llm_invalid_response" in bad.json()["detail"]


def test_from_transcript_with_custom_template_and_participants(client, runtime, dell_body):
    body = {
        "template": "custom",
        "header": {"projeto": "Retro", "data": "01/10/2026"},
        "participants": ["Time A"],
        "custom": {
            "sections": [{"key": "bom", "title": "Bom", "type": "bullets", "instructions": "Pontos positivos."}]
        },
        "utterances": dell_body["utterances"],
    }
    job = client.post("/minutes/from-transcript", json=body).json()
    runtime.worker.run(job["id"])
    result = client.get(f"/minutes/jobs/{job['id']}/result").json()
    assert set(result["minutes"]) == {"bom"} and result["participants"] == ["Time A"]


@pytest.mark.parametrize(
    "patch, match",
    [
        ({"template": "nope"}, "unknown template"),
        ({"header": {"data": "01/10/2026"}}, "missing required header fields"),
        ({"template": "custom"}, "needs the 'custom' object"),
        ({"custom": {"instructions": "x"}}, "only accepted with template 'custom'"),
        ({"template": "custom", "custom": {}}, "exactly one of"),
        (
            {
                "template": "custom",
                "header": {"projeto": "X", "data": "x"},
                "custom": {"sections": [{"key": "Bad Key", "title": "T", "type": "bullets", "instructions": "x"}]},
            },
            "snake_case",
        ),
        ({"utterances": []}, "at least 1 item"),
        ({"utterances": [{"speaker": "A", "start": 1, "end": 1, "text": "x"}]}, "no usable item"),
        ({"utterances": [{"speaker": "", "start": 0, "end": 1, "text": "x"}]}, "at least 1 character"),
    ],
)
def test_from_transcript_validation_errors_are_422(client, runtime, dell_body, patch, match):
    response = client.post("/minutes/from-transcript", json={**dell_body, **patch})
    assert response.status_code == 422, response.text
    assert match in response.text
    assert runtime.store.list() == []  # nothing was created


# -------------------------------------------------------- from-recording


def test_from_recording_normalizes_and_generates(client, runtime, tmp_path):
    folder = tmp_path / "abc_tracks"
    write_recording(folder, {"Ana": [seg(0.0, 2.0, "Bom dia.")], "Bruno": [seg(3.0, 5.0, "Terminei o endpoint.")]})
    body = {"template": "daily", "header": {"projeto": "X", "data": "01/10/2026"}, "tracks_dir": str(folder)}

    job = client.post("/minutes/from-recording", json=body).json()
    assert job["kind"] == "from_recording"
    runtime.worker.run(job["id"])
    done = client.get(f"/minutes/jobs/{job['id']}").json()
    assert done["status"] == "done", done["error"]
    assert done["result"]["utterances"] == 2 and done["result"]["participants"] == ["Ana", "Bruno"]


def test_from_recording_folder_errors(client, tmp_path):
    body = {"template": "daily", "header": {"projeto": "X", "data": "01/10/2026"}}
    assert (
        client.post("/minutes/from-recording", json={**body, "tracks_dir": str(tmp_path / "missing")}).status_code
        == 404
    )
    empty = tmp_path / "empty_tracks"
    empty.mkdir()
    response = client.post("/minutes/from-recording", json={**body, "tracks_dir": str(empty)})
    assert response.status_code == 422 and "no transcription" in response.text


# --------------------------------------------------- record-and-generate


def test_record_and_generate_validations_and_queueing(client, runtime):
    body = {
        "template": "daily",
        "header": {"projeto": "X", "data": "01/10/2026"},
        "meeting_url": "https://teams.live.com/meet/1",
        "max_recording_seconds": 900,
    }

    assert (
        client.post(
            "/minutes/record-and-generate", json={**body, "meeting_url": "https://meet.google.com/x"}
        ).status_code
        == 400
    )
    assert client.post("/minutes/record-and-generate", json={**body, "max_recording_seconds": 5}).status_code == 422

    created = client.post("/minutes/record-and-generate", json=body)
    assert created.status_code == 202, created.text
    job = runtime.store.get(created.json()["id"])
    assert job.kind == "record_and_generate" and job.params == {
        "meeting_url": "https://teams.live.com/meet/1",
        "max_recording_seconds": 900,
    }


def test_several_meetings_at_once_up_to_the_recorder_limit(client, runtime, monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_RECORDINGS", "2")
    body = {"template": "dell", "header": {"projeto": "X"}, "meeting_url": "https://teams.live.com/meet/1"}

    # Two meetings of different projects at the same time are accepted...
    assert client.post("/minutes/record-and-generate", json={**body, "project_id": "a"}).status_code == 202
    assert client.post("/minutes/record-and-generate", json={**body, "project_id": "b"}).status_code == 202
    # ...the third finds every recorder taken (queued jobs count, they will record).
    busy = client.post("/minutes/record-and-generate", json={**body, "project_id": "c"})
    assert busy.status_code == 409 and "All 2 recorders" in busy.json()["detail"]

    # Recordings from the legacy endpoints count too.
    monkeypatch.setenv("MAX_CONCURRENT_RECORDINGS", "3")
    monkeypatch.setattr("gravai.recording.pipeline.active_recordings", lambda: 1)
    assert client.post("/minutes/record-and-generate", json=body).status_code == 409


def test_callback_url_is_kept_in_the_job_and_must_be_http(client, runtime, dell_body):
    created = client.post(
        "/minutes/from-transcript", json={**dell_body, "callback_url": "https://sgl.lab/atas/webhook"}
    )
    assert created.status_code == 202
    assert runtime.store.get(created.json()["id"]).params["callback_url"] == "https://sgl.lab/atas/webhook"
    assert client.post("/minutes/from-transcript", json={**dell_body, "callback_url": "ftp://x"}).status_code == 422


def test_record_and_generate_may_leave_date_and_time_to_the_recording(client, runtime, dell_body):
    body = {"template": "dell", "header": {"projeto": "X"}, "meeting_url": "https://teams.live.com/meet/1"}
    assert client.post("/minutes/record-and-generate", json=body).status_code == 202
    # Without a recording there is nothing to take the date from.
    no_date = {**dell_body, "header": {"projeto": "X"}}
    assert client.post("/minutes/from-transcript", json=no_date).status_code == 422
    # The project is never filled by the API.
    assert client.post("/minutes/record-and-generate", json={**body, "header": {}}).status_code == 422


def test_stop_ends_the_recording_of_a_running_job(client, runtime, monkeypatch):
    body = {
        "template": "daily",
        "header": {"projeto": "X", "data": "01/10/2026"},
        "meeting_url": "https://teams.live.com/meet/1",
    }
    job_id = client.post("/minutes/record-and-generate", json=body).json()["id"]
    calls = []
    monkeypatch.setattr("gravai.recording.pipeline.request_stop", lambda key: calls.append(key) or True)

    # Still queued: nothing to stop yet.
    assert client.post(f"/minutes/jobs/{job_id}/stop").status_code == 409
    runtime.store.update(job_id, status="running", stage="recording")
    stopped = client.post(f"/minutes/jobs/{job_id}/stop")
    assert stopped.status_code == 202 and stopped.json()["id"] == job_id
    assert calls == [job_id]  # only this meeting is stopped

    # Already past the recording, or a job that never records.
    runtime.store.update(job_id, stage="transcribing")
    assert client.post(f"/minutes/jobs/{job_id}/stop").status_code == 409
    other = runtime.store.create("from_transcript", "dell", {}, {})
    runtime.store.update(other.id, status="running", stage="recording")
    assert client.post(f"/minutes/jobs/{other.id}/stop").status_code == 409
    assert client.post("/minutes/jobs/does-not-exist/stop").status_code == 404


def test_stop_while_the_bot_is_still_starting_asks_to_retry(client, runtime, monkeypatch):
    job = runtime.store.create("record_and_generate", "daily", {}, {"meeting_url": "https://teams.live.com/meet/1"})
    runtime.store.update(job.id, status="running", stage="recording")
    monkeypatch.setattr("gravai.recording.pipeline.request_stop", lambda key: False)
    response = client.post(f"/minutes/jobs/{job.id}/stop")
    assert response.status_code == 409 and "try again" in response.json()["detail"]


# ----------------------------------------------------------------- jobs


def test_jobs_listing_and_404(client, runtime, dell_body):
    ids = [client.post("/minutes/from-transcript", json=dell_body).json()["id"] for _ in range(3)]
    runtime.worker.run(ids[0])

    listed = client.get("/minutes/jobs").json()["jobs"]
    assert [j["id"] for j in listed] == ids[::-1]
    assert [j["id"] for j in client.get("/minutes/jobs?limit=1").json()["jobs"]] == [ids[2]]
    assert [j["id"] for j in client.get("/minutes/jobs?status=done").json()["jobs"]] == [ids[0]]
    assert client.get("/minutes/jobs?status=bogus").status_code == 422
    assert client.get("/minutes/jobs/does-not-exist").status_code == 404
    assert client.get("/minutes/jobs/does-not-exist/download").status_code == 404


def test_jobs_are_listed_per_project(client, runtime, dell_body):
    first = client.post("/minutes/from-transcript", json={**dell_body, "project_id": "sgl-7"}).json()
    client.post("/minutes/from-transcript", json={**dell_body, "project_id": "sgl-8"})
    client.post("/minutes/from-transcript", json=dell_body)  # clients that do not send it keep working

    assert first["project_id"] == "sgl-7"
    runtime.worker.run(first["id"])
    assert client.get(f"/minutes/jobs/{first['id']}").json()["project_id"] == "sgl-7"
    listed = client.get("/minutes/jobs?project_id=sgl-7").json()["jobs"]
    assert [j["id"] for j in listed] == [first["id"]]
    assert client.get("/minutes/jobs?project_id=sgl-7&status=queued").json()["jobs"] == []
    assert len(client.get("/minutes/jobs").json()["jobs"]) == 3
    assert client.post("/minutes/from-transcript", json={**dell_body, "project_id": ""}).status_code == 422


def test_failed_job_is_reported_with_its_code(client, runtime, dell_body, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:1")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "2")
    job = client.post("/minutes/from-transcript", json=dell_body).json()
    runtime.worker.run(job["id"])

    failed = client.get(f"/minutes/jobs/{job['id']}").json()
    assert failed["status"] == "failed" and failed["error"]["code"] == "llm_unreachable" and failed["result"] is None
    download = client.get(f"/minutes/jobs/{job['id']}/download")
    assert download.status_code == 409 and "llm_unreachable" in download.json()["detail"]


def test_end_to_end_with_the_worker_thread_and_polling(client, runtime, dell_body):
    runtime.start()
    try:
        job = client.post("/minutes/from-transcript", json=dell_body).json()
        deadline = time.time() + 15
        while time.time() < deadline:
            job = client.get(f"/minutes/jobs/{job['id']}").json()
            if job["status"] in ("done", "failed"):
                break
            time.sleep(0.1)
        assert job["status"] == "done", job
        assert client.get(job["result"]["download_url"]).status_code == 200
    finally:
        runtime.worker.stop(timeout=5)


# --------------------------------------------------- own Word file (3.8) and PDF (4.3)


def _lab_docx() -> bytes:
    from tests.minutes.test_docx_base import lab_minutes

    return lab_minutes()


def test_own_word_file_upload_preview_and_minutes_written_into_it(client, runtime, short_meeting):
    from docx import Document

    up = client.post("/minutes/templates/docx", files={"file": ("Ata Semanal Lab.docx", _lab_docx())})
    assert up.status_code == 201, up.text
    data = up.json()
    assert data["mode"] == "automatic" and data["custom"]["name"] == "Ata Semanal Lab"
    assert [s["key"] for s in data["custom"]["sections"]] == ["pauta", "discussao", "tarefas", "proxima_reuniao"]
    base_id = data["base_docx"]

    preview = client.get(f"/minutes/templates/docx/{base_id}/preview?sections=pauta")
    assert preview.status_code == 200 and preview.headers["content-type"] == DOCX_MEDIA_TYPE
    assert client.get(f"/minutes/templates/docx/{'0' * 32}/preview").status_code == 404

    body = {**short_meeting, "template": "custom", "custom": data["custom"]}
    job = client.post("/minutes/from-transcript", json=body).json()
    assert runtime.worker.run(job["id"]).status == "done"
    doc = Document(io.BytesIO(client.get(f"/minutes/jobs/{job['id']}/download").content))
    assert doc.sections[0].header.paragraphs[0].text == "LABORATÓRIO X · UFCG"
    assert doc.paragraphs[-1].text.startswith("____")
    assert "Item antigo" not in "\n".join(p.text for p in doc.paragraphs)


def test_own_word_file_errors(client, short_meeting):
    assert client.post("/minutes/templates/docx", files={"file": ("ata.pdf", b"%PDF-1.4")}).status_code == 422
    custom = {
        "base_docx": "f" * 32,
        "sections": [{"key": "pauta", "title": "Pauta", "type": "bullets", "instructions": "x"}],
    }
    r = client.post("/minutes/from-transcript", json={**short_meeting, "template": "custom", "custom": custom})
    assert r.status_code == 422 and "was not found" in r.text


def test_pdf_download(client, runtime, short_meeting, monkeypatch, dell_body):
    job = client.post("/minutes/from-transcript", json={**dell_body, "utterances": short_meeting["utterances"]}).json()
    runtime.worker.run(job["id"])

    monkeypatch.setattr("gravai.minutes.pdf.soffice_path", lambda: None)
    r = client.get(f"/minutes/jobs/{job['id']}/download?format=pdf")
    assert r.status_code == 503 and "LibreOffice" in r.json()["detail"]

    def fake_convert(docx_path, timeout=120):
        path = docx_path[:-5] + ".pdf"
        with open(path, "wb") as f:
            f.write(b"%PDF-1.4 fake")
        return path

    monkeypatch.setattr("gravai.minutes.pdf.docx_to_pdf", fake_convert)
    r = client.get(f"/minutes/jobs/{job['id']}/download?format=pdf")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"].endswith('.pdf"') and r.content.startswith(b"%PDF")
    assert client.get(f"/minutes/jobs/{job['id']}/download?format=odt").status_code == 422


def test_record_and_generate_takes_the_spoken_language(client, runtime):
    body = {"template": "daily", "header": {"projeto": "X"}, "meeting_url": "https://teams.live.com/meet/1"}
    assert client.post("/minutes/record-and-generate", json={**body, "language": "fr"}).status_code == 422
    created = client.post("/minutes/record-and-generate", json={**body, "language": "en"})
    assert runtime.store.get(created.json()["id"]).params["language"] == "en"


def test_translate_titles_typed_by_hand(client, monkeypatch):
    # The glossary answers the common ones without the LLM; the fake provider leaves the rest as they are.
    r = client.post("/minutes/templates/translate", json={"texts": ["Decisões", "Riscos do cliente"]})
    assert r.status_code == 200 and r.json()["translations"] == ["Decisions", "Riscos do cliente"]
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setattr(
        "gravai.minutes.template_draft.llm.generate",
        lambda system, user, rate_limit_waits=None: '{"translations": ["Customer risks"]}',
    )
    r = client.post("/minutes/templates/translate", json={"texts": ["PLANO DE AÇÃO", "Riscos do cliente"]})
    assert r.json()["translations"] == ["ACTION PLAN", "Customer risks"]
    assert client.post("/minutes/templates/translate", json={"texts": [""]}).status_code == 422


def test_custom_sections_show_their_english_in_the_word_file(client, runtime, short_meeting):
    from docx import Document

    custom = {
        "sections": [
            {
                "key": "riscos",
                "title": "Riscos do cliente",
                "title_en": "Customer risks",
                "type": "bullets",
                "instructions": "x",
            },
            {"key": "decisoes", "title": "Decisões", "type": "bullets", "instructions": "x"},
        ]
    }
    job = client.post("/minutes/from-transcript", json={**short_meeting, "template": "custom", "custom": custom}).json()
    runtime.worker.run(job["id"])
    texts = [p.text for p in Document(io.BytesIO(client.get(f"/minutes/jobs/{job['id']}/download").content)).paragraphs]
    assert "Riscos do cliente / Customer risks" in texts and "Decisões / Decisions" in texts


def test_stop_in_the_lobby_cancels_the_join(client, runtime, monkeypatch):
    job = runtime.store.create("record_and_generate", "daily", {}, {"meeting_url": "https://teams.live.com/meet/1"})
    runtime.store.update(job.id, status="running", stage="joining")
    calls = []
    monkeypatch.setattr("gravai.recording.pipeline.request_stop", lambda key: calls.append(key) or True)
    assert client.post(f"/minutes/jobs/{job.id}/stop").status_code == 202 and calls == [job.id]


def _failed(runtime, kind, params, code):
    job = runtime.store.create(kind, "dell", {"projeto": "X", "data": "01/10/2026"}, params)
    return runtime.store.update(job.id, status="failed", error={"code": code, "message": "x"})


@pytest.mark.parametrize("code", ["not_admitted", "join_cancelled", "join_failed", "recording_failed", "internal"])
def test_retry_without_a_recording_sends_the_bot_again(client, runtime, code):
    job = _failed(runtime, "record_and_generate", {"meeting_url": "https://teams.live.com/meet/1"}, code)
    response = client.post(f"/minutes/jobs/{job.id}/retry")
    assert response.status_code == 202
    body = response.json()
    assert body["id"] == job.id and body["status"] == "queued" and body["error"] is None
    assert body["finished_at"] is None


# internal: the server restarted mid-process; sgl.html tells the two cases apart by this answer.
@pytest.mark.parametrize("code", ["llm_unreachable", "internal"])
def test_retry_with_a_recording_generates_again_without_recording(client, runtime, tmp_path, code):
    folder = tmp_path / "rec_tracks"
    write_recording(folder, {"Ana": [seg(0.0, 2.0, "Fala da Ana.")]})
    params = {"meeting_url": "https://teams.live.com/meet/1", "tracks_dir": str(folder)}
    job = _failed(runtime, "record_and_generate", params, code)

    response = client.post(f"/minutes/jobs/{job.id}/retry")
    assert response.status_code == 202
    assert (response.json()["status"], response.json()["stage"]) == ("running", "waiting")
    assert runtime.store.get(job.id).params["retry"] is True
    done = runtime.worker.run(job.id)  # whisper is skipped: the transcription is on disk
    assert done.status == "done", done.error


def test_the_job_shows_who_spoke(client, runtime, tmp_path, monkeypatch):
    folder = tmp_path / "rec_tracks"
    write_recording(folder, {"Sala": [seg(0.0, 2.0, "Bom dia.")]})
    report = teams_report()
    report.mode, report.warnings = "voice", ["enrollment_too_short"]
    report.speakers = [Match("SPEAKER_00", "Não identificado 1", None, 0.31, False, 2.0, "below_threshold")]
    monkeypatch.setattr("gravai.jobs.executors._transcribe", lambda tracks_dir, job: report)
    job = runtime.store.create(
        "record_and_generate",
        "dell",
        {"projeto": "X", "data": "01/10/2026"},
        {"meeting_url": "https://teams.live.com/meet/1", "tracks_dir": str(folder), "participants": ["Ana"]},
    )
    runtime.store.update(job.id, status="running", stage="waiting")  # recorded already
    assert runtime.worker.run(job.id).status == "done"

    result = client.get(f"/minutes/jobs/{job.id}").json()["result"]

    assert result["speaker_mode"] == "voice" and result["speaker_warnings"] == ["enrollment_too_short"]
    assert result["speakers"] == [
        {
            "label": "SPEAKER_00",
            "name": "Não identificado 1",
            "external_id": None,
            "similarity": 0.31,
            "identified": False,
            "seconds": 2.0,
            "reason": "below_threshold",
            "source": "voice",
        }
    ]


def test_retry_refuses_what_cannot_help(client, runtime, tmp_path, dell_body):
    no_audio = _failed(runtime, "record_and_generate", {"meeting_url": "https://teams.live.com/meet/1"}, "no_audio")
    assert client.post(f"/minutes/jobs/{no_audio.id}/retry").status_code == 409
    gone = _failed(
        runtime,
        "record_and_generate",
        {"meeting_url": "https://teams.live.com/meet/1", "tracks_dir": str(tmp_path / "deleted")},
        "transcription_failed",
    )
    assert "no longer on the server" in client.post(f"/minutes/jobs/{gone.id}/retry").json()["detail"]
    queued = client.post("/minutes/from-transcript", json=dell_body).json()["id"]
    assert client.post(f"/minutes/jobs/{queued}/retry").status_code == 409
    assert client.post("/minutes/jobs/nope/retry").status_code == 404


def test_retry_of_a_transcript_job_runs_it_again(client, runtime, dell_body):
    job_id = client.post("/minutes/from-transcript", json=dell_body).json()["id"]
    runtime.store.update(job_id, status="failed", error={"code": "llm_unreachable", "message": "x"})
    assert client.post(f"/minutes/jobs/{job_id}/retry").json()["status"] == "queued"
    assert runtime.worker.run(job_id).status == "done"


def test_participants_can_carry_their_institution(client, runtime, dell_body):
    people = [{"name": "Maxwell Silva", "institution": "UFCG"}, "Beatriz", {"name": "Joana", "institution": " "}]
    job_id = client.post("/minutes/from-transcript", json={**dell_body, "participants": people}).json()["id"]
    job = runtime.store.get(job_id)
    assert job.params["participants"] == ["Maxwell Silva", "Beatriz", "Joana"]
    assert job.params["institutions"] == {"Maxwell Silva": "UFCG"}
    done = runtime.worker.run(job_id)
    assert done.status == "done", done.error
    assert done.result.participants == ["Maxwell Silva", "Beatriz", "Joana"]  # plain names in the result

    from docx import Document

    text = "\n".join(
        [p.text for p in Document(done.docx_path).paragraphs]
        + [c.text for t in Document(done.docx_path).tables for r in t.rows for c in r.cells]
    )
    assert "Maxwell Silva (UFCG)" in text and "Beatriz (" not in text


def test_llm_settings_screen(client, tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setenv("LLM_API_KEY", "")
    assert client.get("/minutes/settings/llm").json()["source"] == "env"
    body = {
        "provider": "groq",
        "model": "openai/gpt-oss-20b",
        "api_key": "gsk-new-key-7777",
        "price_input_per_mtok": 0.1,
        "price_output_per_mtok": 0.5,
    }
    saved = client.put("/minutes/settings/llm", json=body)
    assert saved.status_code == 200
    assert saved.json()["model"] == "openai/gpt-oss-20b" and saved.json()["api_key_hint"] == "…7777"
    assert "gsk-new-key-7777" not in saved.text
    assert client.put("/minutes/settings/llm", json={**body, "provider": "nope"}).status_code == 422
    assert client.delete("/minutes/settings/llm").json()["source"] == "env"


def test_llm_settings_test_call_uses_the_given_choice(client, monkeypatch):
    seen = {}

    def fake_reply(system, user, rate_limit_waits=None, settings=None):
        seen["model"] = settings.LLM_MODEL
        return llm.ChatReply(content="ok", model=settings.LLM_MODEL, seconds=0.1)

    monkeypatch.setattr(llm, "generate_reply", fake_reply)
    response = client.post(
        "/minutes/settings/llm/test", json={"provider": "openai", "model": "gpt-5-mini", "api_key": "k"}
    )
    assert response.status_code == 200 and response.json()["ok"] and seen["model"] == "gpt-5-mini"

    def broken(*args, **kwargs):
        raise RuntimeError("401 invalid key")

    monkeypatch.setattr(llm, "generate_reply", broken)
    failed = client.post("/minutes/settings/llm/test", json={"provider": "openai", "model": "x", "api_key": "k"})
    assert failed.status_code == 502 and "invalid key" in failed.json()["detail"]


def test_llm_settings_need_the_admin_key_when_set(client, monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "admin-secret")
    assert client.get("/minutes/settings/llm").status_code == 403
    assert client.get("/minutes/settings/llm", headers={"X-Admin-Key": "admin-secret"}).status_code == 200


def test_minutes_report_their_cost_when_a_price_is_set(client, runtime, dell_body, monkeypatch):
    job_id = client.post("/minutes/from-transcript", json=dell_body).json()["id"]
    assert "cost_usd" not in runtime.worker.run(job_id).result.llm_usage  # no price saved: no cost

    monkeypatch.setattr("gravai.minutes.usage_log.llm_settings.cost_usd", lambda prompt, completion: 0.012)
    job_id = client.post("/minutes/from-transcript", json=dell_body).json()["id"]
    usage = runtime.worker.run(job_id).result.llm_usage
    assert usage["cost_usd"] == 0.012 and usage["cost_per_meeting_hour_usd"] > 0


# ------------------------------------------------------ participants edit


def _recording_job(runtime, stage="recording"):
    job = runtime.store.create(
        "record_and_generate", "daily", {"projeto": "X"}, {"meeting_url": "https://teams.live.com/meet/1"}
    )
    return runtime.store.update(job.id, status="running", stage=stage)


def test_participants_change_while_the_meeting_is_recorded(client, runtime):
    job = _recording_job(runtime)
    people = [{"name": "Maxwell Guimarães", "institution": "UFCG"}, "Ariel"]

    response = client.put(f"/minutes/jobs/{job.id}/participants", json={"participants": people})

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["id"], body["status"], body["stage"]) == (job.id, "running", "recording")
    assert body["participants"] == [
        {"name": "Maxwell Guimarães", "institution": "UFCG", "external_id": None, "account": None},
        {"name": "Ariel", "institution": None, "external_id": None, "account": None},
    ]
    params = runtime.store.get(job.id).params
    assert params["meeting_url"] == "https://teams.live.com/meet/1"  # the rest of the params is kept
    assert params["participants"] == ["Maxwell Guimarães", "Ariel"]
    assert params["institutions"] == {"Maxwell Guimarães": "UFCG"}


def test_participants_edit_replaces_the_whole_list_and_empty_means_the_speakers(client, runtime):
    job = _recording_job(runtime, stage="joining")
    url = f"/minutes/jobs/{job.id}/participants"
    client.put(url, json={"participants": [{"name": "Ana", "institution": "UFCG"}, "Bia"]})

    client.put(url, json={"participants": ["Carla"]})
    params = runtime.store.get(job.id).params
    assert params["participants"] == ["Carla"] and "institutions" not in params

    assert client.put(url, json={"participants": []}).json()["participants"] == []
    assert "participants" not in runtime.store.get(job.id).params


@pytest.mark.parametrize(
    ("status", "stage", "editable"),
    [
        ("queued", None, True),
        ("running", "joining", True),
        ("running", "recording", True),
        ("running", "waiting", True),
        ("failed", None, True),
        ("running", "transcribing", False),
        ("running", "generating", False),
        ("running", "rendering", False),
        ("done", None, False),
    ],
)
def test_participants_can_change_until_the_minutes_start_being_generated(client, runtime, status, stage, editable):
    job = runtime.store.create(
        "record_and_generate", "daily", {"projeto": "X"}, {"meeting_url": "https://teams.live.com/meet/1"}
    )
    runtime.store.update(job.id, status=status, stage=stage)
    response = client.put(f"/minutes/jobs/{job.id}/participants", json={"participants": ["Ana"]})
    assert response.status_code == (200 if editable else 409), response.text
    if not editable:
        assert "participants" not in runtime.store.get(job.id).params


def test_participants_edit_refused_once_the_recorded_job_is_being_processed(client, runtime, tmp_path):
    # running with no stage: the instant the bot starts joining (editable) or the processing lane
    # starting the transcription of what was recorded (not editable).
    joining = _recording_job(runtime, stage=None)
    assert client.put(f"/minutes/jobs/{joining.id}/participants", json={"participants": ["Ana"]}).status_code == 200

    recorded = runtime.store.create(
        "record_and_generate", "daily", {"projeto": "X"}, {"meeting_url": "u", "tracks_dir": str(tmp_path)}
    )
    runtime.store.update(recorded.id, status="running", stage=None)
    assert client.put(f"/minutes/jobs/{recorded.id}/participants", json={"participants": ["Ana"]}).status_code == 409


def test_participants_edit_errors(client, runtime):
    assert client.put("/minutes/jobs/nope/participants", json={"participants": ["Ana"]}).status_code == 404
    job = _recording_job(runtime)
    url = f"/minutes/jobs/{job.id}/participants"
    assert client.put(url, json={}).status_code == 422
    assert client.put(url, json={"participants": [{"name": ""}]}).status_code == 422
    assert client.put(url, json={"participants": ["x"] * 101}).status_code == 422


def test_participants_edited_during_the_recording_reach_the_minutes(client, runtime, tmp_path, monkeypatch):
    """The recording ends after the edit: the worker must not write back the params it read when it began."""
    folder = tmp_path / "rec_tracks"
    write_recording(folder, {"Ana": [seg(0.0, 2.0, "Fala da Ana.")], "Bia": [seg(2.0, 4.0, "Fala da Bia.")]})

    def record(job, progress):
        progress("recording")
        edited = client.put(
            f"/minutes/jobs/{job.id}/participants",
            json={"participants": [{"name": "Ana Lima", "institution": "UFCG"}, "Bia", "Carla"]},
        )
        assert edited.status_code == 200, edited.text
        from gravai.jobs.worker import Prepared

        return Prepared(params={"tracks_dir": str(folder)}, header={"projeto": "X", "data": "01/10/2026"})

    monkeypatch.setitem(runtime.worker.preparers, "record_and_generate", record)
    monkeypatch.setattr("gravai.jobs.executors._transcribe", teams_report)
    job = client.post(
        "/minutes/record-and-generate",
        json={
            "template": "daily",
            "header": {"projeto": "X"},
            "meeting_url": "https://teams.live.com/meet/1",
            "participants": ["Ana"],
        },
    ).json()

    done = runtime.worker.run(job["id"])

    assert done.status == "done", done.error
    assert done.params["tracks_dir"] == str(folder)
    assert done.result.participants == ["Ana Lima", "Bia", "Carla"]


# ------------------------------------------------------- speakers (PARTE 2)

ROOM = {"name": "Bruno Sá", "external_id": "u-bruno", "account": "Sala LaCInA"}


def test_participants_carry_the_voice_enrollment_and_the_account(client, runtime):
    body = {
        "template": "daily",
        "header": {"projeto": "X"},
        "meeting_url": "https://teams.live.com/meet/1",
        "participants": [{"name": "Ana Lima", "institution": "UFCG", "external_id": "u-ana"}, ROOM, "Carla"],
        "speaker_mode": "hybrid",
    }
    job = client.post("/minutes/record-and-generate", json=body)
    assert job.status_code == 202, job.text

    params = runtime.store.get(job.json()["id"]).params
    assert params["participants"] == ["Ana Lima", "Bruno Sá", "Carla"]  # the names, as before
    assert params["institutions"] == {"Ana Lima": "UFCG"}
    assert params["people"] == [
        {"name": "Ana Lima", "external_id": "u-ana", "account": None},
        ROOM,
        {"name": "Carla", "external_id": None, "account": None},
    ]
    assert params["speaker_mode"] == "hybrid"

    wrong = client.post("/minutes/record-and-generate", json={**body, "speaker_mode": "magic"})
    assert wrong.status_code == 422


def test_speaker_mode_auto_is_not_stored(client, runtime):
    body = {"template": "daily", "header": {"projeto": "X"}, "meeting_url": "https://teams.live.com/meet/1"}
    job = client.post("/minutes/record-and-generate", json=body).json()
    assert "speaker_mode" not in runtime.store.get(job["id"]).params


def test_participants_edit_can_change_the_speaker_mode(client, runtime):
    job = _recording_job(runtime)
    edited = client.put(
        f"/minutes/jobs/{job.id}/participants",
        json={"participants": [ROOM, {"name": "Carla Dias", "account": "Sala LaCInA"}], "speaker_mode": "voice"},
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["participants"][0] == {
        "name": "Bruno Sá",
        "institution": None,
        "external_id": "u-bruno",
        "account": "Sala LaCInA",
    }
    params = runtime.store.get(job.id).params
    assert params["speaker_mode"] == "voice" and [p["name"] for p in params["people"]] == ["Bruno Sá", "Carla Dias"]

    # Without speaker_mode the job keeps its own; "auto" removes it.
    client.put(f"/minutes/jobs/{job.id}/participants", json={"participants": ["Ana"]})
    assert runtime.store.get(job.id).params["speaker_mode"] == "voice"
    client.put(f"/minutes/jobs/{job.id}/participants", json={"participants": ["Ana"], "speaker_mode": "auto"})
    assert "speaker_mode" not in runtime.store.get(job.id).params


def test_from_recording_with_a_shared_account_needs_the_main_track(client, runtime, tmp_path):
    folder = tmp_path / "copy_tracks"
    write_recording(folder, {"Sala LaCInA": [seg(0.0, 2.0, "Bom dia.")]})
    (folder / "track_mainAudio-1.wav").unlink()
    body = {
        "template": "dell",
        "header": {"projeto": "X", "data": "01/10/2026"},
        "tracks_dir": str(folder),
        "participants": [ROOM, {"name": "Carla Dias", "account": "Sala LaCInA"}],
    }
    refused = client.post("/minutes/from-recording", json=body)
    assert refused.status_code == 422 and "track_mainAudio" in refused.json()["detail"]

    (folder / "track_mainAudio-1.wav").write_bytes(b"")
    assert client.post("/minutes/from-recording", json=body).status_code == 202


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
AUDIO_REQUEST = {"template": "dell", "header": {"projeto": "X", "data": "01/10/2026"}, "participants": [ROOM]}


@needs_ffmpeg
def test_from_audio_keeps_the_audio_as_a_16k_wav_and_queues_a_job(client, runtime, tmp_path):
    source = write_wav(tmp_path / "reuniao.wav", 2, rate=44_100)
    with open(source, "rb") as f:
        response = client.post(
            "/minutes/from-audio",
            data={"request": json.dumps({**AUDIO_REQUEST, "language": "pt"})},
            files={"file": ("reuniao.wav", f, "audio/wav")},
        )
    assert response.status_code == 202, response.text
    job = runtime.store.get(response.json()["id"])
    assert job.kind == "from_audio" and job.params["language"] == "pt" and job.params["people"] == [ROOM]
    folder = job.params["tracks_dir"]
    assert os.listdir(folder) == ["track_mainAudio.wav"]  # the upload itself is not kept
    with wave.open(os.path.join(folder, "track_mainAudio.wav")) as w:
        assert (w.getframerate(), w.getnchannels()) == (16_000, 1)


@needs_ffmpeg
def test_from_audio_refusals(client, runtime, tmp_path, monkeypatch):
    def post(request: dict, content: bytes = b"", name: str = "a.webm"):
        return client.post(
            "/minutes/from-audio", data={"request": json.dumps(request)}, files={"file": (name, content, "audio/webm")}
        )

    assert post(AUDIO_REQUEST, b"not audio").status_code == 400
    assert "invalid_audio" in post(AUDIO_REQUEST, b"not audio").json()["detail"]
    assert post({**AUDIO_REQUEST, "speaker_mode": "hybrid"}).status_code == 422  # no Teams tracks in an upload
    assert post({"template": "dell", "header": {}}).status_code == 422
    monkeypatch.setenv("SPEAKERS_MAX_UPLOAD_MB", "1")
    assert post(AUDIO_REQUEST, b"0" * (1024 * 1024 + 1)).status_code == 413
    assert os.listdir(tmp_path / "uploads") == []  # nothing left behind by the refused uploads


def test_retry_after_the_audio_expired(client, runtime, tmp_path):
    folder = tmp_path / "old_tracks"
    write_recording(folder, {"Ana": [seg(0.0, 2.0, "Fala da Ana.")]})
    params = {"meeting_url": "https://teams.live.com/meet/1", "tracks_dir": str(folder), "recording_purged_at": "x"}
    job = _failed(runtime, "record_and_generate", params, "llm_unreachable")

    response = client.post(f"/minutes/jobs/{job.id}/retry")

    assert response.status_code == 409 and "recording_expired" in response.json()["detail"]
