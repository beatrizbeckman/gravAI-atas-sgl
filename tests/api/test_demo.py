from fastapi import FastAPI
from fastapi.testclient import TestClient

from gravai.api.demo import router
from gravai.minutes.dataset import list_meetings


def client() -> TestClient:
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_demo_page_is_served_and_talks_to_the_minutes_api():
    response = client().get("/demo")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    assert "GravAI" in html
    for path in (
        "/minutes/templates",
        "/minutes/from-transcript",
        "/minutes/from-recording",
        "/minutes/record-and-generate",
        "/minutes/jobs",
    ):
        assert path in html


def test_examples_are_the_dataset_meetings_in_the_from_transcript_format():
    c = client()
    listed = c.get("/demo/examples").json()["examples"]
    assert [e["id"] for e in listed] == list_meetings()
    assert "ES2004a" in [e["id"] for e in listed]
    assert all("falas" in e["label"] for e in listed)

    example = c.get("/demo/examples/ES2004a").json()
    assert example["template"] == "dell" and example["header"]["projeto"] and len(example["utterances"]) > 10
    assert set(example["utterances"][0]) == {"speaker", "start", "end", "text"}
    assert c.get("/demo/examples/nope").status_code == 404


def test_sgl_tab_page_is_served_and_uses_the_integration_routes():
    response = client().get("/demo/sgl")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    html = response.text
    assert 'data-theme="business"' in html  # the SGL dark theme
    for path in (
        "/minutes/templates",
        "/minutes/templates/draft",
        "/minutes/record-and-generate",
        "/minutes/jobs?project_id=",
        "/stop",
        "/download",  # "Ver ata" and "Word" both use the .docx; the page no longer reads /result
        "X-API-Key",
    ):
        assert path in html


def test_sgl_tab_page_has_the_speaker_identification_flow():
    html = client().get("/demo/sgl").text
    for piece in (
        "/minutes/from-audio",  # "Enviar gravação"
        "/speakers?",  # voice badges and the "Cadastrar minha voz" banner
        "/demo/voz?embed=1",  # "Minha voz" dialog
        "speaker_mode",
        "external_id",
        'value="voice"',
        'value="hybrid"',
        "recording_expired",
    ):
        assert piece in html


def test_voice_enrollment_page_records_one_session_and_posts_to_speakers():
    response = client().get("/demo/voz")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    html = response.text
    for piece in ("MediaRecorder", "pause()", "resume()", '"/speakers"', "consent_version", "X-API-Key", "DELETE"):
        assert piece in html


def test_consent_terms_open_as_pdf_and_download_as_word():
    c = client()
    html = c.get("/demo/voz").text
    assert "/demo/termos/termo-consentimento-voz-v3.pdf" in html and "termo-voz-v3-2026-12-18" in html

    pdf = c.get("/demo/termos/termo-consentimento-voz-v3.pdf")
    assert pdf.status_code == 200
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["content-disposition"].startswith("inline")  # opens in the tab, not a download
    assert pdf.content.startswith(b"%PDF")

    docx = c.get("/demo/termos/termo-participacao-v2.docx")
    assert docx.status_code == 200 and docx.headers["content-disposition"].startswith("attachment")

    # Only the files of the folder: anything else (or a path) is 404.
    for name in ("nao-existe.pdf", "..%2Fsgl.html", "sgl.html"):
        assert c.get(f"/demo/termos/{name}").status_code == 404
