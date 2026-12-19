"""
The demonstration page: a single HTML file (api/static/demo.html) that talks
to the /minutes/* endpoints. It stands in for the SGL as reference client.
Also serves the dataset meetings (datasets/reunioes/) so the page can load a
real transcript with one click during a live demo.
"""

import os

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

from gravai.minutes.dataset import describe_meeting, list_meetings, load_meeting

router = APIRouter(tags=["demo"])

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


def _page(name: str) -> str:
    with open(os.path.join(STATIC_DIR, name), encoding="utf-8") as f:
        return f.read()


@router.get("/demo", response_class=HTMLResponse, include_in_schema=False)
def demo_page() -> str:
    return _page("demo.html")


@router.get("/demo/sgl", response_class=HTMLResponse, include_in_schema=False)
def sgl_page() -> str:
    """The "Reuniões" tab as it would look inside the SGL (same daisyUI theme), driving the real API."""
    return _page("sgl.html")


@router.get("/demo/voz", response_class=HTMLResponse, include_in_schema=False)
def voice_page() -> str:
    """
    Voice enrollment (POST /speakers) in the browser: for tests, the evaluation meetings and the
    "Minha voz" dialog of /demo/sgl. The page is open; the /speakers routes still need X-API-Key.
    """
    return _page("voz.html")


TERMOS_DIR = os.path.join(STATIC_DIR, "termos")


@router.get("/demo/termos/{name}", include_in_schema=False)
def term_file(name: str) -> FileResponse:
    """
    The consent terms (api/static/termos): the PDF opens in a browser tab from the "Li e concordo" link;
    the .docx is the editable original, printed and signed for the evaluation meetings.
    """
    termos = {f for f in os.listdir(TERMOS_DIR) if f.endswith((".pdf", ".docx"))}
    if name not in termos:  # only the files of the folder: no path in the name
        raise HTTPException(status_code=404, detail=f"unknown term '{name}'")
    pdf = name.endswith(".pdf")
    return FileResponse(
        os.path.join(TERMOS_DIR, name),
        media_type="application/pdf" if pdf else None,
        filename=name,
        content_disposition_type="inline" if pdf else "attachment",
    )


@router.get("/demo/examples")
def list_examples() -> dict:
    examples = [
        {"id": meeting_id, "label": describe_meeting(load_meeting(meeting_id))} for meeting_id in list_meetings()
    ]
    return {"examples": examples}


@router.get("/demo/examples/{meeting_id}")
def get_example(meeting_id: str) -> dict:
    try:
        data = load_meeting(meeting_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"unknown example '{meeting_id}'") from exc
    return {"template": data["template"], "header": data["header"], "utterances": data["utterances"]}
