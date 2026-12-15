"""
Audio helpers for the speaker identification: conversion to 16 kHz mono with
ffmpeg, loading a WAV into memory and a simple energy VAD.

numpy is imported inside the functions that need it: it comes with torch (the
"speakers" extra), and the rest of the package has to import without it.
"""

import contextlib
import os
import subprocess
import tempfile
import wave as wavelib

SAMPLE_RATE = 16_000

# A frame is speech when it is this much louder than the noise floor (10th percentile of the frame energies).
SPEECH_ABOVE_FLOOR_DB = 15.0
# Audio with no loud and quiet parts (a single tone, a phone line with no pause) has no usable floor:
# then every frame louder than this absolute level counts as speech.
ABSOLUTE_SPEECH_DB = -45.0


class InvalidAudio(ValueError):
    """The file is not audio ffmpeg can decode, or it has no samples."""


def to_wav16k_mono(src: str, dst: str) -> str:
    """Converts any audio ffmpeg reads (webm, mp3, wav...) to 16 kHz mono 16-bit PCM WAV at dst."""
    if not os.path.isfile(src):
        raise InvalidAudio(f"audio file not found: {src}")
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-vn"]
    command += ["-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", dst]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=3_600)
    except FileNotFoundError as e:
        raise RuntimeError("ffmpeg is not installed") from e
    if completed.returncode != 0 or not os.path.isfile(dst):
        remove_file(dst)
        raise InvalidAudio(f"ffmpeg could not read the audio: {completed.stderr.strip()[-500:]}")
    if wav_seconds(dst) <= 0:
        remove_file(dst)
        raise InvalidAudio("the audio has no samples")
    return dst


def concat_audio(paths: list[str], dst: str) -> str:
    """
    Decodes each file with ffmpeg (webm, ogg, wav, mp3, m4a..., possibly from
    different sessions, rates and channel counts) to 16 kHz mono and writes them
    one after the other as a single 16 kHz mono 16-bit WAV at dst. The joining
    is done on PCM frames with the wave module, so it needs no numpy.
    """
    if not paths:
        raise InvalidAudio("no audio to concatenate")
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    try:
        with tempfile.TemporaryDirectory() as tmp, wavelib.open(dst, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(SAMPLE_RATE)
            for i, src in enumerate(paths):
                part = to_wav16k_mono(src, os.path.join(tmp, f"part{i}.wav"))
                with wavelib.open(part, "rb") as w:
                    out.writeframes(w.readframes(w.getnframes()))
    except BaseException:
        remove_file(dst)
        raise
    return dst


def wav_seconds(path: str) -> float:
    """Duration of a PCM WAV file, from its header."""
    try:
        with wavelib.open(path, "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except (wavelib.Error, EOFError) as e:
        raise InvalidAudio(f"not a PCM WAV file: {path}") from e


def load_wave(path: str):
    """
    Reads a 16 kHz mono 16-bit WAV (the output of to_wav16k_mono) as float32 in [-1, 1].
    Uses the wave module instead of torchaudio/torchcodec, so nothing depends on their decoders.
    """
    import numpy as np

    try:
        with wavelib.open(path, "rb") as w:
            channels, width, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
            frames = w.readframes(w.getnframes())
    except (wavelib.Error, EOFError) as e:
        raise InvalidAudio(f"not a PCM WAV file: {path}") from e
    if channels != 1 or width != 2 or rate != SAMPLE_RATE:
        raise InvalidAudio(f"expected 16 kHz mono 16-bit, got {rate} Hz, {channels} channel(s), {8 * width} bit")
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0


def _frame_db(wave, frame_s: float):
    import numpy as np

    size = max(1, round(frame_s * SAMPLE_RATE))
    n = len(wave) // size
    if n == 0:
        return np.zeros(0, dtype=np.float32), size
    frames = np.asarray(wave[: n * size], dtype=np.float32).reshape(n, size)
    return 10.0 * np.log10(np.mean(frames**2, axis=1) + 1e-10), size


def _speech_mask(db):
    import numpy as np

    if len(db) == 0:
        return db > 0
    floor = float(np.percentile(db, 10))
    threshold = floor + SPEECH_ABOVE_FLOOR_DB
    if float(np.max(db)) < threshold:
        # No frame stands out from the floor: the audio is all silence or all sound.
        threshold = ABSOLUTE_SPEECH_DB
    return db > threshold


def speech_seconds(wave, frame_s: float = 0.03) -> float:
    """Seconds of speech by frame energy: frames 15 dB above the noise floor (10th percentile)."""
    db, size = _frame_db(wave, frame_s)
    return float(_speech_mask(db).sum()) * size / SAMPLE_RATE


def trim_silence(wave, frame_s: float = 0.03):
    """Keeps only the speech frames (for the enrollment embedding)."""
    import numpy as np

    db, size = _frame_db(wave, frame_s)
    mask = _speech_mask(db)
    if not mask.any():
        return np.zeros(0, dtype=np.float32)
    frames = np.asarray(wave[: len(db) * size], dtype=np.float32).reshape(len(db), size)
    return frames[mask].reshape(-1)


def crop(wave, start: float, end: float):
    """Samples between start and end seconds (clamped to the audio)."""
    first = max(0, round(start * SAMPLE_RATE))
    last = max(first, min(len(wave), round(end * SAMPLE_RATE)))
    return wave[first:last]


def remove_file(path: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.remove(path)
