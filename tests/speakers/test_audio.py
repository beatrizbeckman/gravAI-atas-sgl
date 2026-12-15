import shutil
import subprocess
import wave

import pytest

from gravai.speakers import audio

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")


def make_tone(path, seconds: float, codec_args: list[str], rate: int = 44_100) -> str:
    """A sine tone with ffmpeg's own generator, in whatever format codec_args choose."""
    command = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi"]
    command += ["-i", f"sine=frequency=440:sample_rate={rate}:duration={seconds}", "-ac", "2", *codec_args, str(path)]
    completed = subprocess.run(command, capture_output=True, text=True)
    if completed.returncode != 0:
        pytest.skip(f"this ffmpeg cannot write {path.suffix}: {completed.stderr[-200:]}")
    return str(path)


@needs_ffmpeg
@pytest.mark.parametrize(("suffix", "codec"), [(".webm", ["-c:a", "libopus"]), (".mp3", ["-c:a", "libmp3lame"])])
def test_converts_to_16k_mono_wav(tmp_path, suffix, codec):
    src = make_tone(tmp_path / f"tone{suffix}", 2.0, codec, rate=48_000)
    dst = audio.to_wav16k_mono(src, str(tmp_path / "out" / "tone.wav"))
    with wave.open(dst, "rb") as w:
        assert (w.getnchannels(), w.getframerate(), w.getsampwidth()) == (1, 16_000, 2)
    assert audio.wav_seconds(dst) == pytest.approx(2.0, abs=0.1)


@needs_ffmpeg
def test_corrupted_file_is_invalid_audio(tmp_path):
    bad = tmp_path / "bad.webm"
    bad.write_bytes(b"this is not audio at all" * 100)
    out = tmp_path / "bad.wav"
    with pytest.raises(audio.InvalidAudio):
        audio.to_wav16k_mono(str(bad), str(out))
    assert not out.exists()


def test_missing_file_is_invalid_audio(tmp_path):
    with pytest.raises(audio.InvalidAudio):
        audio.to_wav16k_mono(str(tmp_path / "nope.wav"), str(tmp_path / "out.wav"))


def test_crop_clamps_to_the_audio():
    samples = list(range(3 * audio.SAMPLE_RATE))
    assert len(audio.crop(samples, 1.0, 2.0)) == audio.SAMPLE_RATE
    assert len(audio.crop(samples, 2.5, 10.0)) == audio.SAMPLE_RATE // 2
    assert audio.crop(samples, 5.0, 6.0) == []


# numpy comes with torch (the "speakers" extra); without it the VAD tests are skipped.


def test_speech_seconds_of_silence_and_tone():
    np = pytest.importorskip("numpy")
    rate = audio.SAMPLE_RATE
    silence = np.zeros(3 * rate, dtype=np.float32)
    t = np.arange(3 * rate) / rate
    tone = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    assert audio.speech_seconds(silence) == pytest.approx(0.0)
    assert audio.speech_seconds(tone) == pytest.approx(3.0, abs=0.05)

    mixed = np.concatenate([silence, tone, silence])
    assert audio.speech_seconds(mixed) == pytest.approx(3.0, abs=0.1)
    assert len(audio.trim_silence(mixed)) == pytest.approx(3 * rate, abs=0.1 * rate)


@needs_ffmpeg
def test_load_wave_reads_float_samples(tmp_path):
    pytest.importorskip("numpy")
    dst = audio.to_wav16k_mono(make_tone(tmp_path / "tone.wav", 1.0, []), str(tmp_path / "16k.wav"))
    wave_ = audio.load_wave(dst)
    assert wave_.dtype.name == "float32" and abs(len(wave_) - audio.SAMPLE_RATE) < 200
    assert 0.0 < float(abs(wave_).max()) <= 1.0


def write_wav(path, seconds: float, rate: int, channels: int) -> str:
    """A WAV written with the wave module (a square wave), so the test needs nothing but ffmpeg to decode."""
    frames = round(seconds * rate)
    one = b"".join((8000 if (i // 40) % 2 else -8000).to_bytes(2, "little", signed=True) for i in range(frames))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(one if channels == 1 else b"".join(one[i : i + 2] * channels for i in range(0, len(one), 2)))
    return str(path)


@needs_ffmpeg
def test_concat_audio_joins_files_of_different_formats(tmp_path):
    first = write_wav(tmp_path / "a.wav", 1.5, 8_000, 2)
    second = write_wav(tmp_path / "b.wav", 2.0, 44_100, 1)
    third = make_tone(tmp_path / "c.mp3", 1.0, ["-c:a", "libmp3lame"], rate=48_000)
    out = audio.concat_audio([first, second, third], str(tmp_path / "out" / "all.wav"))
    with wave.open(out, "rb") as w:
        assert (w.getnchannels(), w.getframerate(), w.getsampwidth()) == (1, 16_000, 2)
    assert audio.wav_seconds(out) == pytest.approx(4.5, abs=0.1)


@needs_ffmpeg
def test_concat_audio_with_a_bad_file_leaves_nothing(tmp_path):
    good = write_wav(tmp_path / "a.wav", 1.0, 16_000, 1)
    bad = tmp_path / "bad.ogg"
    bad.write_bytes(b"not audio" * 100)
    out = tmp_path / "all.wav"
    with pytest.raises(audio.InvalidAudio):
        audio.concat_audio([good, str(bad)], str(out))
    assert not out.exists()
    with pytest.raises(audio.InvalidAudio):
        audio.concat_audio([], str(out))
