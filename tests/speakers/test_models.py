"""
Loads the real models. Skipped without HF_TOKEN or without the "speakers"
extra (torch, speechbrain, pyannote.audio); run it in the container after
`uv sync --extra speakers`. Not marked with a custom marker because pyproject
does not register one yet (PARTE2.md, section 8.2).
"""

import os
import subprocess

import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("HF_TOKEN"), reason="needs HF_TOKEN and the real models")


def test_ecapa_encoder_loads_and_has_192_dimensions():
    pytest.importorskip("torch")
    pytest.importorskip("speechbrain")
    from gravai.speakers import embedding

    encoder = embedding.get_encoder()
    assert encoder.dim == 192
    vector = encoder.embed([0.01] * 16_000)
    assert sum(x * x for x in vector) == pytest.approx(1.0, abs=1e-3)


def test_diarization_on_an_ami_excerpt_finds_several_speakers(tmp_path):
    pytest.importorskip("torch")
    pytest.importorskip("pyannote.audio")
    from gravai.speakers import audio, diarization

    ami_dir = os.path.join("tmp", "ami")
    wavs = sorted(f for f in os.listdir(ami_dir) if f.endswith(".wav")) if os.path.isdir(ami_dir) else []
    if not wavs:
        pytest.skip("no AMI audio in tmp/ami/")
    excerpt = tmp_path / "excerpt.wav"
    subprocess.run(
        [
            *("ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", os.path.join(ami_dir, wavs[0]), "-t", "60"),
            *("-ac", "1", "-ar", str(audio.SAMPLE_RATE), str(excerpt)),
        ],
        check=True,
    )
    result = diarization.diarize(str(excerpt))
    assert len(result.labels) >= 2
