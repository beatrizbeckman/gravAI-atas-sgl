from datetime import UTC, datetime, timedelta

import pytest

from gravai.jobs.retention import PURGED_AT, RetentionCleaner, purge_expired_recordings
from gravai.jobs.store import JobStore

NOW = datetime(2027, 2, 1, 12, tzinfo=UTC)


def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def store():
    s = JobStore(":memory:")
    yield s
    s.close()


def _job(store, tmp_path, name, kind="record_and_generate", status="done", days_ago=40, folder=None):
    """A finished job whose meeting folder has audio and a transcription."""
    tracks = folder or tmp_path / "save" / f"{name}_tracks"
    tracks.mkdir(parents=True, exist_ok=True)
    (tracks / "track_mainAudio-1.wav").write_bytes(b"RIFF")
    (tracks / "track_p1.wav").write_bytes(b"RIFF")
    (tracks / "session_transcription.json").write_text("{}", encoding="utf-8")
    job = store.create(kind, "dell", {"projeto": "X"}, {"tracks_dir": str(tracks)})
    when = _iso(NOW - timedelta(days=days_ago))
    store.update(job.id, status=status)
    store._conn.execute("UPDATE jobs SET finished_at = ?, updated_at = ? WHERE id = ?", [when, when, job.id])
    store._conn.commit()
    return job.id, tracks


def test_only_the_expired_audio_is_deleted_and_the_text_stays(store, tmp_path):
    save = tmp_path / "save"
    old_done, old_done_dir = _job(store, tmp_path, "old_done")
    old_failed, old_failed_dir = _job(store, tmp_path, "old_failed", status="failed")
    upload, upload_dir = _job(store, tmp_path, "upload", kind="from_audio")
    recent, recent_dir = _job(store, tmp_path, "recent", days_ago=5)
    # A folder the client pointed at (e.g. an evaluation copy) and one outside SAVE_DIR are never touched.
    _copy, copy_dir = _job(store, tmp_path, "copy", kind="from_recording")
    _outside, outside_dir = _job(store, tmp_path, "outside", folder=tmp_path / "elsewhere")

    purged = purge_expired_recordings(store, str(save), done_days=30, failed_days=30, now=NOW)

    assert sorted(purged) == sorted([old_done, old_failed, upload])
    for folder in (old_done_dir, old_failed_dir, upload_dir):
        assert not list(folder.glob("*.wav"))
        assert (folder / "session_transcription.json").exists()  # only the audio goes
    for folder in (recent_dir, copy_dir, outside_dir):
        assert len(list(folder.glob("*.wav"))) == 2
    assert store.get(old_done).params[PURGED_AT] == _iso(NOW)
    assert PURGED_AT not in store.get(recent).params

    # Once purged, a job is not purged again.
    assert purge_expired_recordings(store, str(save), done_days=30, failed_days=30, now=NOW) == []


def test_failed_jobs_have_their_own_period(store, tmp_path):
    failed, _ = _job(store, tmp_path, "failed", status="failed", days_ago=10)
    assert purge_expired_recordings(store, str(tmp_path / "save"), 30, 7, now=NOW) == [failed]


def test_the_cleaner_runs_at_start_and_stops(store, tmp_path):
    job_id, folder = _job(store, tmp_path, "old", days_ago=400)
    cleaner = RetentionCleaner(store, str(tmp_path / "save"), 30, 30, interval_s=3600)
    cleaner.start()
    cleaner.stop(timeout=5)
    assert not list(folder.glob("*.wav")) and PURGED_AT in store.get(job_id).params
