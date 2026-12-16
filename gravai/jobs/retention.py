"""
Retention of the meeting audio (PARTE2.md, section 5.4).

The audio of a meeting (the bot's tracks or an uploaded file) is deleted
RECORDING_RETENTION_DAYS after its minutes are done, and
RECORDING_RETENTION_FAILED_DAYS after the last update of a failed job (kept
that long for a retry). What stays is text: the transcription, the speaker
segments and the minutes. A purged job gets params.recording_purged_at, and
retrying it answers 409 recording_expired.

Only the folders the service itself created are touched (record_and_generate
and from_audio, inside SAVE_DIR): from_recording points at a folder the client
chose, such as an evaluation copy, which is never deleted here.
"""

import glob
import os
import threading
import traceback
from datetime import UTC, datetime, timedelta

from gravai.jobs.models import Job
from gravai.jobs.store import JobStore

RECORDING_KINDS = ("record_and_generate", "from_audio")
PURGED_AT = "recording_purged_at"
DAY_S = 24 * 3600


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _inside(path: str, root: str) -> bool:
    path, root = os.path.realpath(path), os.path.realpath(root)
    return os.path.commonpath([path, root]) == root and path != root


def purge_expired_recordings(
    store: JobStore, save_dir: str, done_days: int, failed_days: int, now: datetime | None = None
) -> list[str]:
    """Deletes the audio (*.wav) of the expired jobs; returns their ids."""
    now = now or datetime.now(UTC)
    expired = store.finished_before(
        RECORDING_KINDS, _iso(now - timedelta(days=done_days)), _iso(now - timedelta(days=failed_days))
    )
    purged = []
    for job in expired:
        tracks_dir = job.params.get("tracks_dir")
        if PURGED_AT in job.params or not tracks_dir or not _inside(tracks_dir, save_dir):
            continue
        for wav in glob.glob(os.path.join(glob.escape(tracks_dir), "*.wav")):
            os.remove(wav)
        store.update_with(job.id, lambda current: {"params": {**current.params, PURGED_AT: _iso(now)}})
        purged.append(job.id)
    return purged


def recording_expired(job: Job) -> bool:
    return PURGED_AT in job.params


class RetentionCleaner:
    """Runs purge_expired_recordings once at start and then every interval_s, in a daemon thread."""

    def __init__(self, store: JobStore, save_dir: str, done_days: int, failed_days: int, interval_s: float = DAY_S):
        self.store = store
        self.save_dir = save_dir
        self.done_days = done_days
        self.failed_days = failed_days
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> list[str]:
        return purge_expired_recordings(self.store, self.save_dir, self.done_days, self.failed_days)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="recording-retention", daemon=True)
        self._thread.start()

    def stop(self, timeout: float | None = None) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def _loop(self) -> None:
        while True:
            try:
                purged = self.run_once()
                if purged:
                    print(f"recording retention: deleted the audio of {len(purged)} job(s)")
            except Exception:  # never let the thread die
                traceback.print_exc()
            if self._stop.wait(self.interval_s):
                return
