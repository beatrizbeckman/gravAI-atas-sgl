import json
import threading
import time

from gravai.slicing.slice import wait_for_closed_tracks


def _sidecar(folder, ended: bool):
    track = {"started_at": "2026-12-27T21:32:45+00:00"}
    if ended:
        track["ended_at"] = "2026-12-27T21:39:02+00:00"
    (folder / "session_sidecar.json").write_text(json.dumps({"tracks": {"mainAudio-1": track}}), encoding="utf-8")


def test_returns_only_after_every_track_is_closed(tmp_path):
    # While the track is open the WAV is the raw stream at half speed; the recorder adds ended_at after fixing it.
    _sidecar(tmp_path, ended=False)
    threading.Timer(1.2, _sidecar, args=(tmp_path, True)).start()

    started = time.monotonic()
    info = wait_for_closed_tracks(str(tmp_path), timeout_s=10)

    assert time.monotonic() - started >= 1.0
    assert "ended_at" in info["tracks"]["mainAudio-1"]


def test_returns_at_once_for_a_recording_already_closed(tmp_path):
    _sidecar(tmp_path, ended=True)

    started = time.monotonic()
    wait_for_closed_tracks(str(tmp_path), timeout_s=10)

    assert time.monotonic() - started < 0.5
