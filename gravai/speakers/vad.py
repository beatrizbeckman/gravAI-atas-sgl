"""
The speaking windows of each Teams account (the VAD of the Teams interface) and
the main track of a recording, read from the files the recorder leaves:

  track_mainAudio*.wav   the whole meeting, as the bot hears it;
  vad_timeline.json      the "speaking outline" events of every tile;
  session_sidecar.json   start and end of the main track.

The windows are rebuilt with the slicing's own functions (gravai.slicing.slice)
and widened by the same pads, so they are exactly the stretches kept in each
track_<id>.wav. Times are seconds from the start of the main track.
"""

import json
import os

MAIN_TRACK_PREFIX = "track_mainAudio"
VAD_TIMELINE_FILE = "vad_timeline.json"
SIDECAR_FILE = "session_sidecar.json"

Windows = list[tuple[float, float]]


def main_track_path(tracks_dir: str) -> str | None:
    """track_mainAudio*.wav of the recording (the first by name, as the slicing picks it), or None."""
    if not os.path.isdir(tracks_dir):
        return None
    for name in sorted(os.listdir(tracks_dir)):
        if name.startswith(MAIN_TRACK_PREFIX) and name.endswith(".wav"):
            return os.path.join(tracks_dir, name)
    return None


def vad_windows(tracks_dir: str, pad_before_s: float = 0.0, pad_after_s: float = 0.0) -> dict[str, Windows]:
    """
    participant_id (the track id of the Session) -> speaking windows, widened and
    merged as in the slicing. {} when the recording has no VAD files (an upload,
    or a folder copied without them).
    """
    if not (
        os.path.isfile(os.path.join(tracks_dir, VAD_TIMELINE_FILE))
        and os.path.isfile(os.path.join(tracks_dir, SIDECAR_FILE))
        and main_track_path(tracks_dir)
    ):
        return {}
    try:
        with open(os.path.join(tracks_dir, SIDECAR_FILE), encoding="utf-8") as f:
            tracks = json.load(f).get("tracks", {})
    except (OSError, ValueError):
        return {}
    if not tracks or not all("ended_at" in t for t in tracks.values()):
        return {}  # still being written: the slicing would wait for it, here it is not worth waiting
    from gravai.models import ActionType
    from gravai.slicing import slice as slicing

    session_data = slicing._extract_session_dto(tracks_dir)
    changes = slicing._find_participant_tracks(session_data, slicing._process_participant_data(session_data))
    windows: dict[str, Windows] = {}
    for participant_id, track_changes in changes.items():
        spans, start = [], None
        for action, at in track_changes:
            if action == ActionType.START:
                start = at.total_seconds()
            elif start is not None:
                spans.append((start, at.total_seconds()))
                start = None
        windows[participant_id] = slicing.widen_segments(spans, pad_before_s, pad_after_s)
    return windows


def overlap_seconds(start: float, end: float, windows: Windows) -> float:
    return sum(max(0.0, min(end, e) - max(start, s)) for s, e in windows)


def total_seconds(windows: Windows) -> float:
    return sum(max(0.0, e - s) for s, e in windows)
