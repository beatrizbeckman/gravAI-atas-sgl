"""
The recording steps shared by the legacy endpoints in api/app.py and the
minutes jobs in jobs/executors.py: record a Teams meeting, slice the main audio
track per participant and transcribe the slices with whisper. Each step writes
the same files to the recording folder whoever calls it.
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import threading
import uuid
from collections.abc import Callable

from gravai.config import Settings
from gravai.models import Session, TranscriptedSession

SESSION_METADATA_FILE = "session_metadata.json"
SESSION_TRANSCRIPTION_FILE = "session_transcription.json"

# Recordings in progress, by key (the job id for minutes jobs), each with the event that
# makes its recorder process leave the meeting. Several meetings can be recorded at once:
# each one has its own Chromium process and its own session folder in the WS audio server.
_ACTIVE_LOCK = threading.Lock()
_active: dict[str, object] = {}


class RecordingBusy(RuntimeError):
    """Every recorder slot (MAX_CONCURRENT_RECORDINGS) is in use right now."""


def max_recordings() -> int:
    return Settings().MAX_CONCURRENT_RECORDINGS


def active_recordings() -> int:
    with _ACTIVE_LOCK:
        return len(_active)


def record_meeting(
    meeting_url: str,
    max_seconds: int | None = None,
    key: str | None = None,
    on_admitted: Callable[[], None] | None = None,
) -> str:
    """
    Joins the meeting with the bot and records it until it ends or request_stop(key) is
    called. Returns the tracks folder. Raises RecordingBusy when all slots are taken,
    JoinFailed when the meeting could not be opened and NotAdmitted when the bot was not
    let in (request_stop while it waits in the lobby cancels the join). on_admitted is
    called once, from another thread, when the bot gets inside the meeting.
    """
    # Imported here: Playwright and the WS server are heavy and only needed for this step.
    from gravai.recording.teams import TeamsMeetingRecorder

    key = key or uuid.uuid4().hex
    # The recorder runs in a spawned process, so the event must come from the same start method.
    context = mp.get_context("spawn")
    stop_event = context.Event()
    admitted_event = context.Event()
    with _ACTIVE_LOCK:
        limit = max_recordings()
        if len(_active) >= limit:
            raise RecordingBusy(f"All {limit} recorders are busy. Try again when a meeting finishes.")
        if key in _active:
            raise RecordingBusy(f"Recording '{key}' is already running.")
        _active[key] = stop_event
    done = threading.Event()
    if on_admitted is not None:

        def watch_admission() -> None:
            while not done.is_set():
                if admitted_event.wait(1):
                    on_admitted()
                    return

        threading.Thread(target=watch_admission, name=f"admission-{key}", daemon=True).start()
    try:
        return TeamsMeetingRecorder().record_meeting_with_ws_audio_server(
            meeting_url, max_seconds=max_seconds, stop_event=stop_event, admitted_event=admitted_event
        )
    finally:
        done.set()
        with _ACTIVE_LOCK:
            _active.pop(key, None)


def request_stop(key: str) -> bool:
    """
    Asks the recording with this key to leave the meeting now; what was recorded is kept
    and the next steps (slicing, whisper, minutes) run as usual. While the bot still waits
    in the lobby, the join is cancelled instead (NotAdmitted "cancelled"). The recorder
    checks the request about once a second. False when that recording is not running.
    """
    with _ACTIVE_LOCK:
        event = _active.get(key)
    if event is None:
        return False
    event.set()
    return True


def slice_tracks(tracks_dir: str) -> tuple[str, Session]:
    """Cuts the main audio track into one WAV per participant and writes session_metadata.json."""
    from gravai.slicing.slice import Slicer

    session = Slicer.slice_teams_audio_track(tracks_dir)
    metadata_path = os.path.join(tracks_dir, SESSION_METADATA_FILE)
    Slicer.save_session_data(session, metadata_path)
    return metadata_path, session


def transcribe_tracks(tracks_dir: str, session: Session, language: str | None = None) -> TranscriptedSession:
    """Runs whisper on every participant track and writes session_transcription.json."""
    from gravai.transcription.base import transcribe_meeting_tracks

    transcribed = transcribe_meeting_tracks(session, language=language)
    with open(os.path.join(tracks_dir, SESSION_TRANSCRIPTION_FILE), "w", encoding="utf-8") as f:
        json.dump(transcribed.model_dump(), f, default=str, ensure_ascii=False, indent=2)
    return transcribed


def slice_and_transcribe(tracks_dir: str, language: str | None = None) -> tuple[str, TranscriptedSession]:
    """language: spoken language for whisper ("pt", "en"); None uses WHISPER_LANGUAGE."""
    metadata_path, session = slice_tracks(tracks_dir)
    return metadata_path, transcribe_tracks(tracks_dir, session, language)
