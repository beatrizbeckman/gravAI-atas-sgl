"""
HTTP layer of the minutes generation: the /minutes/* endpoints of
the README (section 7, API). Validates the request, creates the job and returns; the
work itself happens in the jobs worker (jobs/).
"""

import os
import shutil
import uuid
from typing import Any, Literal

import requests
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import AnyHttpUrl, BaseModel, Field, ValidationError, model_validator

from gravai.api.security import require_admin_key, require_api_key
from gravai.config import Settings
from gravai.jobs.retention import recording_expired
from gravai.jobs.runtime import JobsRuntime
from gravai.minutes import docx_base, llm, llm_settings, pdf
from gravai.minutes.custom_template import CustomSpec
from gravai.minutes.generate import MinutesError, missing_header_fields, prepare_utterances, resolve_template
from gravai.minutes.meeting_time import fillable_fields
from gravai.minutes.template_draft import draft_custom_template, translate_labels
from gravai.minutes.templates import available_templates, load_template
from gravai.minutes.transcript_normalizer import SESSION_TRANSCRIPTION_FILE
from gravai.recording import pipeline as recording_pipeline
from gravai.recording.utils import is_teams_meeting_url
from gravai.speakers import audio, routing, vad
from gravai.speakers.config import SpeakerSettings

router = APIRouter(prefix="/minutes", tags=["minutes"], dependencies=[Depends(require_api_key)])

DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PDF_MEDIA_TYPE = "application/pdf"


# ---------------------------------------------------------------- schemas


class UtteranceIn(BaseModel):
    speaker: str = Field(min_length=1)
    start: float = Field(ge=0)
    end: float = Field(ge=0)
    text: str


SpeakerMode = Literal["auto", "teams", "voice", "hybrid"]


class Participant(BaseModel):
    """
    A participant: the name in the minutes, the institution shown next to it ("Ana Lima (UFCG)"),
    and, for the speaker identification (PARTE 2), the link to their voice enrollment (external_id,
    the user id in the SGL) and the Teams account they speak from (account; two or more people
    with the same account share it, e.g. a meeting room).
    """

    name: str = Field(min_length=1, max_length=200)
    institution: str | None = Field(default=None, max_length=120)
    external_id: str | None = Field(default=None, min_length=1, max_length=100)
    account: str | None = Field(default=None, min_length=1, max_length=200)


def participant_params(participants: list[str | Participant] | None) -> dict:
    """
    The job params for a participant list: `participants` (names), `institutions`
    (name -> institution, only who has one) and `people` ({name, external_id, account},
    what the speaker identification reads). Empty dict for no participants, so the
    minutes fall back to the speakers of the transcript.
    """
    if not participants:
        return {}
    people = [p if isinstance(p, Participant) else Participant(name=p) for p in participants]
    params: dict = {
        "participants": [p.name for p in people],
        "people": [{"name": p.name, "external_id": p.external_id, "account": p.account} for p in people],
    }
    institutions = {p.name: p.institution.strip() for p in people if p.institution and p.institution.strip()}
    if institutions:
        params["institutions"] = institutions
    return params


class MinutesRequest(BaseModel):
    """The block shared by the three POST endpoints (contract section 3)."""

    template: str
    header: dict[str, Any]
    project_id: str | None = Field(default=None, min_length=1, max_length=100)
    # Plain names, or {name, institution}; both can be mixed in the same list.
    participants: list[str | Participant] | None = None
    custom: CustomSpec | None = None
    # Webhook: where to POST the job when it finishes (done or failed). See jobs/callback.py.
    callback_url: AnyHttpUrl | None = None
    # How the speakers are told apart (PARTE 2): "auto" decides from participants[].account;
    # teams = one speaker per Teams account; voice = by the enrolled voices; hybrid = both.
    speaker_mode: SpeakerMode = "auto"

    @model_validator(mode="after")
    def check_template_and_header(self):
        if self.template not in available_templates():
            raise ValueError(f"unknown template '{self.template}'; available: {', '.join(available_templates())}")
        try:
            template = resolve_template(self.template, self.custom)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        missing = [k for k in missing_header_fields(template, self.header) if k not in self.filled_by_server(template)]
        if missing:
            raise ValueError(f"missing required header fields for template '{self.template}': {', '.join(missing)}")
        return self

    def filled_by_server(self, template) -> set[str]:
        """Header fields the client may leave out because the API fills them itself."""
        return set()

    def job_params(self) -> dict:
        params: dict = participant_params(self.participants)
        if self.custom is not None:
            params["custom"] = self.custom.model_dump(exclude_none=True)
        if self.callback_url is not None:
            params["callback_url"] = str(self.callback_url)
        if self.speaker_mode != "auto":
            params["speaker_mode"] = self.speaker_mode
        return params


class TemplateDraftRequest(BaseModel):
    """A plain-language description of the minutes the user wants (contract section 3.7)."""

    description: str = Field(min_length=10, max_length=3000)
    name: str | None = Field(default=None, max_length=100)
    tone: str | None = Field(default=None, max_length=300)


class FromTranscriptRequest(MinutesRequest):
    """speaker_mode is accepted and ignored: the speakers come in the utterances."""

    utterances: list[UtteranceIn] = Field(min_length=1)

    @model_validator(mode="after")
    def check_usable_utterances(self):
        if not prepare_utterances([u.model_dump() for u in self.utterances]):
            raise ValueError("utterances has no usable item (non-empty text, end > start)")
        return self


class FromRecordingRequest(MinutesRequest):
    tracks_dir: str = Field(min_length=1)


class RecordAndGenerateRequest(MinutesRequest):
    meeting_url: str = Field(min_length=1)
    max_recording_seconds: int | None = Field(default=None, ge=60)
    # Spoken language of the meeting, sent to whisper ("pt" or "en"); default: WHISPER_LANGUAGE.
    # The minutes are written in it; titles and labels show in Portuguese and English either way.
    language: Literal["pt", "en"] | None = None

    def filled_by_server(self, template) -> set[str]:
        # Date and time come from the recording (minutes/meeting_time.py) when not sent.
        return fillable_fields(template)


class FromAudioRequest(MinutesRequest):
    """The JSON part of POST /minutes/from-audio. An uploaded audio has no Teams tracks: voice mode only."""

    language: Literal["pt", "en"] | None = None

    @model_validator(mode="after")
    def check_speaker_mode(self):
        if self.speaker_mode not in ("auto", "voice"):
            raise ValueError("an uploaded audio has no Teams tracks: speaker_mode must be 'auto' or 'voice'")
        return self


# -------------------------------------------------------------- helpers


def _jobs(request: Request) -> JobsRuntime:
    return request.app.state.jobs


def _get_job(request: Request, job_id: str):
    job = _jobs(request).store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"job '{job_id}' not found")
    return job


def _finished_job(request: Request, job_id: str):
    job = _get_job(request, job_id)
    if job.status != "done":
        detail = f"job is {job.status}" + (f": {job.error.code}: {job.error.message}" if job.error else "")
        raise HTTPException(status_code=409, detail=detail)
    return job


def _has_transcription(tracks_dir: str) -> bool:
    if os.path.isfile(os.path.join(tracks_dir, SESSION_TRANSCRIPTION_FILE)):
        return True
    has_tracks = any(f.endswith("_transcription_segments.json") for f in os.listdir(tracks_dir))
    return has_tracks and os.path.isfile(os.path.join(tracks_dir, "vad_timeline.json"))


def _recorders_full(runtime: JobsRuntime) -> bool:
    """
    True when a new meeting would find no recorder: the ones recording now (jobs and the
    legacy endpoints) plus the recording jobs still in the queue fill MAX_CONCURRENT_RECORDINGS.
    """
    waiting = sum(j.kind == "record_and_generate" for j in runtime.store.list(limit=100, status="queued"))
    return recording_pipeline.active_recordings() + waiting >= recording_pipeline.max_recordings()


# ------------------------------------------------------------- endpoints


@router.get("/templates")
def list_templates() -> dict:
    return {"templates": [load_template(t).summary() for t in available_templates()]}


@router.post("/templates/draft")
def draft_template(body: TemplateDraftRequest) -> dict:
    """
    "Describe how you want the minutes": the LLM proposes sections from the description and
    the client shows them for review. The `custom` returned can be sent as is in any POST.
    Synchronous: one LLM call, usually a few seconds (longer when the provider rate-limits).
    """
    try:
        custom = draft_custom_template(body.description, body.name, body.tone)
    except MinutesError as exc:
        status = 503 if exc.code == "llm_unreachable" else 502
        raise HTTPException(status_code=status, detail=f"{exc.code}: {exc.message}") from exc
    return {"custom": custom, "llm_model": llm.model_name()}


class TranslateRequest(BaseModel):
    """Section titles and column names typed in the editor, to show them in English too (contract 3.7)."""

    texts: list[str] = Field(min_length=1, max_length=60)

    @model_validator(mode="after")
    def check_texts(self):
        if any(not t.strip() or len(t) > 200 for t in self.texts):
            raise ValueError("each text must be 1 to 200 characters")
        return self


@router.post("/templates/translate")
def translate_template_labels(body: TranslateRequest) -> dict:
    try:
        translations = translate_labels(body.texts)
    except MinutesError as exc:
        status = 503 if exc.code == "llm_unreachable" else 502
        raise HTTPException(status_code=status, detail=f"{exc.code}: {exc.message}") from exc
    return {"translations": translations}


@router.post("/templates/docx", status_code=201)
async def upload_base_docx(file: UploadFile = File(...)) -> dict:
    """
    "Word próprio" (contract 3.8): the client's own minutes .docx becomes the base of the minutes.
    Keeps the file, finds its sections and returns a `custom` ready to be reviewed and sent in any POST.
    """
    data = await file.read(docx_base.MAX_BYTES + 1)
    if len(data) > docx_base.MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"the file is larger than {docx_base.MAX_BYTES // 1048576} MB")
    try:
        base_id, analysis = docx_base.save_base(data)
    except docx_base.BaseDocxError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    name = os.path.splitext(os.path.basename(file.filename or ""))[0].strip() or "Ata do meu Word"
    sections = []
    for b in analysis.sections:
        s = {
            "key": b.key,
            "title": b.title,
            "type": b.type,
            "instructions": f"O que foi dito na reunião sobre {b.title.lower()}.",
        }
        if b.columns:
            s["columns"] = b.columns
        sections.append(s)
    return {
        "base_docx": base_id,
        **analysis.summary(),
        "custom": {"name": name, "base_docx": base_id, "sections": sections},
    }


@router.get("/templates/docx/{base_id}/preview")
def preview_base_docx(base_id: str, sections: str | None = Query(None)) -> Response:
    """The uploaded Word with «placeholders» where the minutes will go; `sections` (comma-separated keys) limits which."""
    if not docx_base.base_exists(base_id):
        raise HTTPException(status_code=404, detail="this Word file is not on the server; upload it again")
    keys = [k for k in sections.split(",") if k] if sections is not None else None
    return Response(docx_base.preview_bytes(base_id, keys), media_type=DOCX_MEDIA_TYPE)


@router.post("/from-transcript", status_code=202)
def from_transcript(body: FromTranscriptRequest, request: Request) -> dict:
    params = {**body.job_params(), "utterances": [u.model_dump() for u in body.utterances]}
    job = _jobs(request).enqueue("from_transcript", body.template, body.header, params, body.project_id)
    return job.public()


@router.post("/from-recording", status_code=202)
def from_recording(body: FromRecordingRequest, request: Request) -> dict:
    tracks_dir = os.path.abspath(body.tracks_dir)
    if not os.path.isdir(tracks_dir):
        raise HTTPException(status_code=404, detail=f"recording folder not found: {body.tracks_dir}")
    params = {**body.job_params(), "tracks_dir": tracks_dir}
    if routing.identifies_voices(params.get("speaker_mode"), params.get("people") or []):
        # The voices are told apart on the main track; the per-track transcription is made if missing.
        if vad.main_track_path(tracks_dir) is None:
            raise HTTPException(
                status_code=422,
                detail=f"speaker identification needs the main track (track_mainAudio*.wav) in {body.tracks_dir}",
            )
    elif not _has_transcription(tracks_dir):
        raise HTTPException(
            status_code=422,
            detail=f"no transcription in {body.tracks_dir}: expected {SESSION_TRANSCRIPTION_FILE} or track_*_transcription_segments.json + vad_timeline.json",
        )
    job = _jobs(request).enqueue("from_recording", body.template, body.header, params, body.project_id)
    return job.public()


@router.post("/from-audio", status_code=202)
def from_audio(request: Request, file: UploadFile = File(...), body: str = Form(..., alias="request")) -> dict:
    """
    Minutes of a meeting recorded outside the bot: one audio file (wav, mp3, m4a, ogg, webm),
    with the speakers told apart by their enrolled voices. `request` is the JSON of the other
    POST bodies (template, header, participants...). The audio is kept like the bot's
    recordings (RECORDING_RETENTION_DAYS), as a 16 kHz WAV.
    """
    try:
        payload = FromAudioRequest.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_url=False, include_context=False)) from exc
    limit_mb = SpeakerSettings().SPEAKERS_MAX_UPLOAD_MB
    folder = os.path.join(Settings().SAVE_DIR, "uploads", uuid.uuid4().hex)
    os.makedirs(folder)
    upload = os.path.join(folder, "upload" + os.path.splitext(file.filename or "")[1].lower()[:10])
    try:
        if not _save_upload(file, upload, limit_mb * 1024 * 1024):
            raise HTTPException(status_code=413, detail=f"the audio is larger than {limit_mb} MB")
        try:
            audio.to_wav16k_mono(upload, os.path.join(folder, f"{vad.MAIN_TRACK_PREFIX}.wav"))
        except audio.InvalidAudio as exc:
            raise HTTPException(status_code=400, detail=f"invalid_audio: {exc}") from exc
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    finally:
        audio.remove_file(upload)
    params = {**payload.job_params(), "tracks_dir": folder}
    if payload.language:
        params["language"] = payload.language
    job = _jobs(request).enqueue("from_audio", payload.template, payload.header, params, payload.project_id)
    return job.public()


def _save_upload(file: UploadFile, path: str, max_bytes: int) -> bool:
    """Copies the upload to path in chunks; False (and nothing kept) when it passes max_bytes."""
    written = 0
    with open(path, "wb") as out:
        while chunk := file.file.read(1024 * 1024):
            written += len(chunk)
            if written > max_bytes:
                return False
            out.write(chunk)
    return True


@router.post("/record-and-generate", status_code=202)
def record_and_generate(body: RecordAndGenerateRequest, request: Request) -> dict:
    if not is_teams_meeting_url(body.meeting_url):
        raise HTTPException(
            status_code=400,
            detail="Only Teams meetings are supported: the url must contain 'teams.live.com' or 'teams.microsoft.com'.",
        )
    runtime = _jobs(request)
    if _recorders_full(runtime):
        raise HTTPException(
            status_code=409,
            detail=(
                f"All {recording_pipeline.max_recordings()} recorders are busy with other meetings. "
                "Try again when one of them finishes."
            ),
        )
    params = {**body.job_params(), "meeting_url": body.meeting_url}
    if body.max_recording_seconds:
        params["max_recording_seconds"] = body.max_recording_seconds
    if body.language:
        params["language"] = body.language
    job = runtime.enqueue("record_and_generate", body.template, body.header, params, body.project_id)
    return job.public()


@router.get("/jobs")
def list_jobs(
    request: Request,
    limit: int = Query(20, ge=1, le=100),
    status: str | None = Query(None, pattern="^(queued|running|done|failed)$"),
    project_id: str | None = Query(None, min_length=1, max_length=100),
) -> dict:
    jobs = _jobs(request).store.list(limit=limit, status=status, project_id=project_id)
    return {"jobs": [j.public() for j in jobs]}


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request) -> dict:
    return _get_job(request, job_id).public()


@router.post("/jobs/{job_id}/stop", status_code=202)
def stop_recording(job_id: str, request: Request) -> dict:
    """
    The "end meeting" button: the bot leaves, then the job transcribes and generates as usual.
    While the bot still waits in the lobby (stage "joining") it cancels the join instead: the
    job fails with "join_cancelled".
    """
    job = _get_job(request, job_id)
    if job.kind != "record_and_generate" or job.status != "running" or job.stage not in ("joining", "recording"):
        raise HTTPException(
            status_code=409,
            detail=f"job is not recording a meeting (kind {job.kind}, status {job.status}, stage {job.stage})",
        )
    if not recording_pipeline.request_stop(job.id):
        raise HTTPException(
            status_code=409, detail="the bot is still starting the recording; try again in a few seconds"
        )
    return job.public()


class ParticipantsRequest(BaseModel):
    """
    Who is in the meeting, as in the POST bodies. An empty list = the speakers of the transcript.
    speaker_mode, when sent, replaces the job's; left out, the job keeps its own.
    """

    participants: list[str | Participant] = Field(max_length=100)
    speaker_mode: SpeakerMode | None = None


def _participants_editable(job) -> bool:
    """
    The participants are read when the minutes start being generated, so they can change
    until then: while the job waits, the bot joins or records, the recording waits for
    whisper, and on a failed job (they apply when it is retried).
    """
    if job.status in ("queued", "failed"):
        return True
    if job.status != "running":
        return False
    if job.stage in ("joining", "recording", "waiting"):
        return True
    # The instant between "running" and the first stage of the recording; once recorded, a
    # running job with no stage is the processing lane starting the transcription.
    return job.stage is None and job.kind == "record_and_generate" and "tracks_dir" not in job.params


@router.put("/jobs/{job_id}/participants")
def update_participants(job_id: str, body: ParticipantsRequest, request: Request) -> dict:
    """
    Changes who is in the meeting while it happens (someone joined late, someone left the
    list by mistake). Replaces the whole list; the minutes use it when they are generated.
    """
    store = _jobs(request).store
    _get_job(request, job_id)

    def replace(job) -> dict:
        if not _participants_editable(job):
            raise HTTPException(
                status_code=409,
                detail=f"the minutes are already being generated (status {job.status}, stage {job.stage}); "
                "the participants can no longer change",
            )
        replaced = ("participants", "institutions", "people") + (("speaker_mode",) if body.speaker_mode else ())
        kept = {k: v for k, v in job.params.items() if k not in replaced}
        if body.speaker_mode and body.speaker_mode != "auto":
            kept["speaker_mode"] = body.speaker_mode
        # New people or mode change the fingerprint of the speaker identification: it is redone on the next run.
        return {"params": {**kept, **participant_params(body.participants)}}

    job = store.update_with(job_id, replace)
    return {**job.public(), "participants": _participants_of(job)}


def _participants_of(job) -> list[dict]:
    institutions = job.params.get("institutions") or {}
    people = {p["name"]: p for p in job.params.get("people") or []}
    return [
        {
            "name": n,
            "institution": institutions.get(n),
            "external_id": people.get(n, {}).get("external_id"),
            "account": people.get(n, {}).get("account"),
        }
        for n in job.params.get("participants") or []
    ]


# Failures where running the job again cannot help: nothing was recorded to process.
_NOT_RETRYABLE = ("no_audio",)


@router.post("/jobs/{job_id}/retry", status_code=202)
def retry_job(job_id: str, request: Request) -> dict:
    """
    Runs a failed job again, keeping its id, template, header and participants.

    - record_and_generate that never recorded (not_admitted, join_cancelled, join_failed,
      recording_failed): the bot joins the meeting again ("join again").
    - record_and_generate with a recording on disk (transcription_failed, empty_transcript,
      llm_*, internal): transcribes again, or reuses the transcription when whisper had
      finished, and generates the minutes again. The meeting is not recorded again.
    - from_audio: the speakers and the minutes again from the uploaded audio (whisper and the
      diarization are reused when they had finished).
    - from_transcript and from_recording: generated again from the same input.

    Once the audio is past its retention (RECORDING_RETENTION_DAYS) a job that needs it answers
    409 recording_expired.
    """
    runtime = _jobs(request)
    job = _get_job(request, job_id)
    if job.status != "failed":
        raise HTTPException(status_code=409, detail=f"only failed jobs can be retried (job is {job.status})")
    code = job.error.code if job.error else None
    if code in _NOT_RETRYABLE:
        raise HTTPException(status_code=409, detail=f"nothing to process again ({code}): no audio was recorded")
    reset = {"error": None, "finished_at": None, "result": None, "stage": None}
    if job.kind == "record_and_generate" and "tracks_dir" not in job.params:
        if _recorders_full(runtime):
            raise HTTPException(
                status_code=409,
                detail=f"All {recording_pipeline.max_recordings()} recorders are busy. Try again in a while.",
            )
        runtime.store.update(job.id, status="queued", **reset)
    elif job.kind in ("record_and_generate", "from_audio"):
        if not os.path.isdir(job.params["tracks_dir"]):
            raise HTTPException(status_code=409, detail="the recording of this meeting is no longer on the server")
        if recording_expired(job):
            raise HTTPException(
                status_code=409,
                detail="recording_expired: the audio of this meeting was deleted after the retention period",
            )
        status = (
            {"status": "running", "stage": "waiting"} if job.kind == "record_and_generate" else {"status": "queued"}
        )
        runtime.store.update(job.id, **{**reset, **status}, params={**job.params, "retry": True})
    else:
        runtime.store.update(job.id, status="queued", **reset)
    runtime.worker.submit(job.id)
    return runtime.store.get(job.id).public()


@router.get("/jobs/{job_id}/result")
def get_result(job_id: str, request: Request) -> dict:
    job = _finished_job(request, job_id)
    return {
        "template": job.template,
        "header": job.header,
        "participants": job.participants or [],
        "minutes": job.minutes or {},
    }


@router.get("/jobs/{job_id}/download")
def download(job_id: str, request: Request, format: Literal["docx", "pdf"] = Query("docx")):
    job = _finished_job(request, job_id)
    if not job.docx_path or not os.path.isfile(job.docx_path):
        raise HTTPException(status_code=404, detail="the .docx of this job no longer exists on disk")
    filename = job.result.filename if job.result else os.path.basename(job.docx_path)
    if format == "docx":
        return FileResponse(job.docx_path, media_type=DOCX_MEDIA_TYPE, filename=filename)
    try:
        pdf_file = pdf.docx_to_pdf(job.docx_path)
    except pdf.PdfUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except pdf.PdfFailed as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return FileResponse(pdf_file, media_type=PDF_MEDIA_TYPE, filename=os.path.splitext(filename)[0] + ".pdf")


# ------------------------------------------------------- LLM settings (admin)
# The LLM is chosen on screen instead of in .env (contract 3.9). The key is stored on the
# server and never returned; with ADMIN_API_KEY set, only who has it reaches these endpoints.

_admin = [Depends(require_admin_key)]


class LLMSettingsRequest(BaseModel):
    provider: str
    model: str = Field(min_length=1, max_length=200)
    base_url: str | None = Field(default=None, max_length=300)
    # Omitted or empty: keeps the key saved before for the same provider (or the .env one for its address).
    api_key: str | None = Field(default=None, max_length=500)
    price_input_per_mtok: float | None = Field(default=None, ge=0)
    price_output_per_mtok: float | None = Field(default=None, ge=0)

    def choice(self) -> llm_settings.LLMChoice:
        if self.provider not in llm_settings.PROVIDERS:
            raise HTTPException(status_code=422, detail=f"unknown provider '{self.provider}'")
        return llm_settings.LLMChoice(**{**self.model_dump(), "api_key": (self.api_key or "").strip() or None})


@router.get("/settings/llm", dependencies=_admin)
def get_llm_settings() -> dict:
    return llm_settings.public_view()


@router.put("/settings/llm", dependencies=_admin)
def put_llm_settings(body: LLMSettingsRequest) -> dict:
    try:
        llm_settings.save(body.choice())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return llm_settings.public_view()


@router.delete("/settings/llm", dependencies=_admin)
def delete_llm_settings() -> dict:
    """Back to the LLM of .env."""
    llm_settings.clear()
    return llm_settings.public_view()


@router.post("/settings/llm/test", dependencies=_admin)
def test_llm_settings(body: LLMSettingsRequest) -> dict:
    """Sends one tiny request with this choice (not saved) and says if the provider answered."""
    choice = body.choice()
    if choice.provider == "custom" and not choice.base_url:
        raise HTTPException(status_code=422, detail="base_url is required for a custom provider")
    settings = llm_settings.for_trying(choice)
    try:
        reply = llm.generate_reply(
            "Você testa a conexão com um modelo de linguagem.",
            "Responda só com a palavra: ok",
            rate_limit_waits=(),
            settings=settings,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"{exc.__class__.__name__}: {exc}") from exc
    return {"ok": True, "model": reply.model, "seconds": reply.seconds, "reply": (reply.content or "")[:200]}


@router.get("/settings/llm/models", dependencies=_admin)
def list_llm_models(provider: str = Query(...), base_url: str | None = Query(None, max_length=300)) -> dict:
    """The provider's model catalog (GET {base_url}/models), to pick the model from a list."""
    if provider not in llm_settings.PROVIDERS:
        raise HTTPException(status_code=422, detail=f"unknown provider '{provider}'")
    settings = llm_settings.for_trying(llm_settings.LLMChoice(provider=provider, model="-", base_url=base_url))
    try:
        if settings.LLM_PROVIDER == "ollama":
            response = requests.get(f"{settings.OLLAMA_HOST.rstrip('/')}/api/tags", timeout=10)
            response.raise_for_status()
            ids = [m["name"] for m in response.json().get("models", [])]
        else:
            headers = {"Authorization": f"Bearer {settings.LLM_API_KEY}"} if settings.LLM_API_KEY else {}
            response = requests.get(f"{settings.LLM_BASE_URL.rstrip('/')}/models", headers=headers, timeout=10)
            response.raise_for_status()
            ids = [m["id"] for m in response.json().get("data", []) if m.get("id")]
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"could not list the models: {exc.__class__.__name__}: {exc}"
        ) from exc
    return {"models": sorted(set(ids))}
