"""
The job object of the API (README.md, section 7) plus the
internal fields the worker needs (request parameters, paths, the minutes JSON).
"""

from datetime import UTC, datetime
from typing import ClassVar, Literal

from pydantic import BaseModel, Field

JobKind = Literal["from_transcript", "from_recording", "record_and_generate", "from_audio"]
JobStatus = Literal["queued", "running", "done", "failed"]
# "joining": the bot is opening the meeting or waiting in the lobby to be let in.
# "waiting": recorded, waiting for its turn to be transcribed (transcription and generation run one job at a time).
JobStage = Literal["joining", "recording", "waiting", "transcribing", "normalizing", "generating", "rendering"]

STATUSES: tuple[str, ...] = ("queued", "running", "done", "failed")


def utcnow() -> str:
    """ISO 8601 in UTC with a Z suffix, second precision: 2026-10-01T14:03:12Z."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class JobError(BaseModel):
    code: str
    message: str


class JobResult(BaseModel):
    download_url: str
    filename: str
    participants: list[str]
    utterances: int
    parts: int
    llm_model: str
    generation_seconds: float
    # Requests sent to the LLM (parts + merge + retries) and the tokens they used; absent on jobs from before 1.5.
    llm_calls: int | None = None
    llm_usage: dict | None = None
    # Who spoke (PARTE 2), on jobs that transcribe a recording: the mode used (teams, voice or hybrid),
    # one entry per speaker ({label, name, external_id, similarity, identified, seconds, reason, source})
    # and the warnings of the identification. Declared so the GET of the job does not drop them.
    speaker_mode: str | None = None
    speakers: list[dict] | None = None
    speaker_warnings: list[str] | None = None


class Job(BaseModel):
    id: str
    kind: JobKind
    status: JobStatus = "queued"
    stage: JobStage | None = None
    template: str
    header: dict
    # Set by the client (the SGL) to list the minutes of one project; the API only stores and filters it.
    project_id: str | None = None
    created_at: str
    updated_at: str
    finished_at: str | None = None
    result: JobResult | None = None
    error: JobError | None = None
    # Internal, not part of the public object: what the executor needs and what it produced.
    params: dict = Field(default_factory=dict)
    docx_path: str | None = None
    minutes: dict | None = None
    participants: list[str] | None = None

    PUBLIC_FIELDS: ClassVar[tuple[str, ...]] = (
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
    )

    def public(self) -> dict:
        """The object returned by the API."""
        return self.model_dump(include=set(self.PUBLIC_FIELDS))
