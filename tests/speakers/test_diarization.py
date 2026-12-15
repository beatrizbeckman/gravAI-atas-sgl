import pytest

from gravai.speakers import audio, diarization
from gravai.speakers.diarization import Turn, exclusive_turns, read_rttm, result_from_output, write_rttm
from tests.speakers.fakes import FakeAnnotation, FakePipeline, FakePipeline3, FakeWave, fake_result


def test_exclusive_turns_give_the_overlap_to_who_started_last():
    turns = [Turn(0.0, 5.0, "A"), Turn(3.0, 4.0, "B"), Turn(6.0, 7.0, "A")]
    assert exclusive_turns(turns) == [
        Turn(0.0, 3.0, "A"),
        Turn(3.0, 4.0, "B"),
        Turn(4.0, 5.0, "A"),
        Turn(6.0, 7.0, "A"),
    ]


def test_result_from_pyannote4_output():
    pipeline = FakePipeline(
        turns=[(0.0, 5.0, "SPEAKER_01"), (4.0, 8.0, "SPEAKER_00")],
        exclusive=[(0.0, 4.5, "SPEAKER_01"), (4.5, 8.0, "SPEAKER_00")],
    )
    result = result_from_output(
        pipeline({"waveform": None, "sample_rate": 16_000}, num_speakers=2),
        "community-1",
        seconds=1.23456,
        audio_seconds=8,
    )
    assert pipeline.calls == [{"num_speakers": 2}]
    assert result.labels == ["SPEAKER_01", "SPEAKER_00"]
    assert result.exclusive == [Turn(0.0, 4.5, "SPEAKER_01"), Turn(4.5, 8.0, "SPEAKER_00")]
    assert len(result.turns) == 2 and result.seconds == 1.235 and result.model == "community-1"


def test_result_from_pyannote3_annotation_derives_exclusive():
    result = result_from_output(FakeAnnotation([(0.0, 5.0, "A"), (4.0, 8.0, "B")]), "3.1")
    assert result.exclusive == [Turn(0.0, 4.0, "A"), Turn(4.0, 8.0, "B")]


def test_rttm_round_trip(tmp_path):
    result = fake_result([(0.0, 1.5, "SPEAKER_00"), (1.5, 4.25, "SPEAKER 01")])
    path = tmp_path / "x.rttm"
    write_rttm(result, str(path), "reuniao teste")
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "SPEAKER reuniao_teste 1 0.000 1.500 <NA> <NA> SPEAKER_00 <NA> <NA>"
    assert read_rttm(str(path)) == {
        "reuniao_teste": [Turn(0.0, 1.5, "SPEAKER_00"), Turn(1.5, 4.25, "SPEAKER_01")],
    }


@pytest.fixture
def fake_backend(monkeypatch):
    """diarize() runs for real; only the model, the torch tensor and the WAV reading are replaced."""
    loaded: list[str] = []

    def load_wave(path):
        loaded.append(path)
        if path.endswith(".webm"):
            raise audio.InvalidAudio("not a 16 kHz WAV")
        return FakeWave([(0, 8, "ana")])

    def install(pipeline):
        pipeline.model_id = "fake/community-1"
        monkeypatch.setattr(diarization, "get_pipeline", lambda: pipeline)
        return pipeline

    monkeypatch.setattr(audio, "load_wave", load_wave)
    monkeypatch.setattr(audio, "to_wav16k_mono", lambda src, dst: dst)
    monkeypatch.setattr(diarization, "_pipeline_input", lambda wave: {"waveform": wave, "sample_rate": 16_000})
    install.loaded = loaded
    return install


def test_diarize_with_a_pyannote4_pipeline(fake_backend):
    pipeline = fake_backend(
        FakePipeline(
            turns=[(0.0, 5.0, "SPEAKER_01"), (4.0, 8.0, "SPEAKER_00")],
            exclusive=[(0.0, 4.5, "SPEAKER_01"), (4.5, 8.0, "SPEAKER_00")],
        )
    )
    result = diarization.diarize("meeting_16k.wav", min_speakers=1, max_speakers=3)
    assert pipeline.calls == [{"min_speakers": 1, "max_speakers": 3}]  # None counts are not sent
    assert result.model == "fake/community-1" and result.audio_seconds == 8.0
    assert result.labels == ["SPEAKER_01", "SPEAKER_00"]
    assert result.turns == [Turn(0.0, 5.0, "SPEAKER_01"), Turn(4.0, 8.0, "SPEAKER_00")]
    assert result.exclusive == [Turn(0.0, 4.5, "SPEAKER_01"), Turn(4.5, 8.0, "SPEAKER_00")]
    assert result.extra["kwargs"] == {"min_speakers": 1, "max_speakers": 3}


def test_diarize_with_a_pyannote3_pipeline_converts_other_formats(fake_backend):
    pipeline = fake_backend(FakePipeline3(turns=[(0.0, 5.0, "A"), (4.0, 8.0, "B")]))
    result = diarization.diarize("upload.webm")
    assert pipeline.calls == [{}]
    assert fake_backend.loaded[0] == "upload.webm" and fake_backend.loaded[1].endswith("audio16k.wav")
    assert result.exclusive == [Turn(0.0, 4.0, "A"), Turn(4.0, 8.0, "B")]  # derived: 3.x has no exclusive output
