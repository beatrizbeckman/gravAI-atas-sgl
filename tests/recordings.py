"""
Recording folders for the job and API tests, in the format the bot and whisper
leave them: the main track, one transcribed track per participant and
session_transcription.json.
"""

import json

from gravai.speakers.pipeline import SpeakerReport


def seg(start, end, text):
    return {"id": 0, "start": start, "end": end, "text": text, "no_speech_prob": 0.0}


def write_recording(folder, speakers: dict[str, list[dict]]) -> None:
    """speakers: {display name: whisper segments}, one Teams account (track) each."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "track_mainAudio-1.wav").write_bytes(b"")  # never read: whisper and the slicing are replaced
    tracks = {}
    for i, (name, segments) in enumerate(speakers.items()):
        pid = f"speaking-element-{i}"
        base = f"track_{pid}"
        (folder / f"{base}_transcription_segments.json").write_text(json.dumps(segments), encoding="utf-8")
        tracks[pid] = {
            "participant_id": pid,
            "participant_name": name,
            # Container paths, as written on the server: the readers resolve them by file name.
            "track": {"wav_file_path": f"/app/tmp/x_tracks/{base}.wav"},
            "transcription": {
                "transcription_text_file_path": f"/app/tmp/x_tracks/{base}_transcription.txt",
                "transcription_segments_file_path": f"/app/tmp/x_tracks/{base}_transcription_segments.json",
            },
        }
    session = {
        "session_id": folder.name,
        "session_start": "2026-10-01T14:00:00",
        "session_end": "2026-10-01T15:00:00",
        "tracks": tracks,
    }
    (folder / "session_transcription.json").write_text(json.dumps(session), encoding="utf-8")


def teams_report(tracks_dir=None, job=None) -> SpeakerReport:
    """What executors._transcribe returns for a recording already transcribed in teams mode."""
    return SpeakerReport(
        mode="teams", speakers=[], warnings=[], diarization_model="", embedding_model="", threshold=0.0, timings={}
    )
