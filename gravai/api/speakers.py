"""
Voice enrollment, the /speakers endpoints (PARTE2.md, section 6.2; README, section 7).

The API is the only owner of the voice data: the SGL forwards the recording from
its server and keeps neither audio nor vector. The uploaded audio is deleted as
soon as the vector is extracted, and no endpoint ever returns a vector.

Errors here come as {"detail": {"code": ..., "message": ..., ...}} so a client
can show its own message per code; the /minutes endpoints keep a plain string.
"""

import os
import shutil
import tempfile
import threading

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile

from gravai.api.security import require_api_key
from gravai.speakers import pipeline
from gravai.speakers.config import SpeakerSettings
from gravai.speakers.enrollment import EnrollmentError, EnrollmentResult, enroll
from gravai.speakers.errors import SpeakerModelsUnavailable
from gravai.speakers.store import Speaker, SpeakerStore, SpeakerStoreUnconfigured

router = APIRouter(prefix="/speakers", tags=["speakers"], dependencies=[Depends(require_api_key)])

_ERROR_STATUS = {
    "invalid_kind": 422,
    "speaker_not_found": 404,
    "too_many_samples": 409,
    "invalid_audio": 400,
    "sample_too_long": 422,
    "sample_too_short": 422,
}
_store_lock = threading.Lock()


def speaker_store(request: Request) -> SpeakerStore:
    """The voice store of the app, opened on first use (SPEAKERS_DB_PATH, default <SAVE_DIR>/speakers.sqlite3)."""
    with _store_lock:
        store = getattr(request.app.state, "speaker_store", None)
        if store is None:
            store = request.app.state.speaker_store = pipeline.get_store()
    return store


def _error(status: int, code: str, message: str, **details) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **details})


def _not_found(speaker_id: str) -> HTTPException:
    return _error(404, "speaker_not_found", f"speaker '{speaker_id}' not found")


def _save_uploads(files: list[UploadFile], folder: str, max_mb: int) -> list[str]:
    """Writes the uploaded files to folder; 413 file_too_large when they pass max_mb together."""
    limit, written, paths = max_mb * 1024 * 1024, 0, []
    for i, upload in enumerate(files):
        path = os.path.join(folder, f"part{i}" + os.path.splitext(upload.filename or "")[1].lower()[:10])
        with open(path, "wb") as out:
            while chunk := upload.file.read(1024 * 1024):
                written += len(chunk)
                if written > limit:
                    raise _error(413, "file_too_large", f"the sample is larger than {max_mb} MB")
                out.write(chunk)
        paths.append(path)
    return paths


def _enroll(store: SpeakerStore, files: list[UploadFile], **kwargs) -> EnrollmentResult:
    """Saves the upload to a temporary folder and enrolls it; the folder is gone when this returns."""
    settings = SpeakerSettings()
    folder = tempfile.mkdtemp(prefix="enroll_")
    try:
        paths = _save_uploads(files, folder, settings.SPEAKERS_MAX_SAMPLE_MB)
        return enroll(store, paths, settings=settings, **kwargs)
    except EnrollmentError as exc:
        raise _error(_ERROR_STATUS.get(exc.code, 422), exc.code, exc.message, **exc.details) from exc
    except SpeakerStoreUnconfigured as exc:
        raise _error(503, "speaker_store_unconfigured", str(exc)) from exc
    except (SpeakerModelsUnavailable, ImportError) as exc:
        raise _error(503, "speaker_models_unavailable", f"{exc.__class__.__name__}: {exc}") from exc
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _enrollment_body(result: EnrollmentResult) -> dict:
    return {
        **result.speaker.model_dump(),
        "created": result.created,
        "speech_seconds": result.speech_seconds,
        "total_speech_seconds": result.total_speech_seconds,
        "self_similarity": result.self_similarity,
        "warnings": result.warnings,
    }


@router.post("")
def enroll_speaker(
    response: Response,
    file: list[UploadFile] = File(...),
    name: str = Form(..., min_length=1, max_length=200),
    external_id: str | None = Form(None, min_length=1, max_length=100),
    kind: str = Form("misto"),
    consent: bool = Form(False),
    consent_version: str = Form(..., min_length=1, max_length=100),
    replace: bool = Form(False),
    store: SpeakerStore = Depends(speaker_store),
) -> dict:
    """
    Enrolls a voice sample (one or more files joined into one). 201 for a new person; 200
    when the sample goes to the person already enrolled with this external_id (replace drops
    their earlier samples first).
    """
    if not consent:
        raise _error(422, "consent_required", "the person must accept the voice enrollment term (consent=true)")
    result = _enroll(
        store, file, kind=kind, name=name, external_id=external_id, consent_version=consent_version, replace=replace
    )
    response.status_code = 201 if result.created else 200
    return _enrollment_body(result)


@router.post("/{speaker_id}/samples", status_code=201)
def add_sample(
    speaker_id: str,
    file: list[UploadFile] = File(...),
    kind: str = Form("misto"),
    store: SpeakerStore = Depends(speaker_store),
) -> dict:
    return _enrollment_body(_enroll(store, file, kind=kind, speaker_id=speaker_id))


@router.get("")
def list_speakers(
    external_id: list[str] | None = Query(None, max_length=100),
    limit: int = Query(100, ge=1, le=500),
    store: SpeakerStore = Depends(speaker_store),
) -> dict:
    """Who is enrolled; with external_id (repeatable), only those people. Never the vectors."""
    return {"speakers": [s.model_dump() for s in store.list(external_id, limit=limit)]}


@router.get("/{speaker_id}")
def get_speaker(speaker_id: str, store: SpeakerStore = Depends(speaker_store)) -> Speaker:
    speaker = store.get(speaker_id)
    if speaker is None:
        raise _not_found(speaker_id)
    return speaker


@router.delete("/{speaker_id}", status_code=204)
def delete_speaker(speaker_id: str, store: SpeakerStore = Depends(speaker_store)) -> Response:
    """Deletes the person, their samples and vectors ("Apagar minha voz"); the removal stays in the consent log."""
    if not store.delete(speaker_id):
        raise _not_found(speaker_id)
    return Response(status_code=204)


@router.delete("/{speaker_id}/samples/{sample_id}", status_code=204)
def delete_sample(speaker_id: str, sample_id: str, store: SpeakerStore = Depends(speaker_store)) -> Response:
    if not store.delete_sample(speaker_id, sample_id):
        raise _error(404, "sample_not_found", f"sample '{sample_id}' of speaker '{speaker_id}' not found")
    return Response(status_code=204)
