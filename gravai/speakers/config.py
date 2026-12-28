"""
Settings of the speaker identification (PARTE2.md, section 8.4).

Kept apart from gravai.config.Settings for now: that class requires WHISPER_HOST
and WHISPER_PORT, and nothing here needs them. The fields have the same names
as the environment variables, so moving them into Settings later changes no .env.
"""

import os

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv()


class SpeakerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    SAVE_DIR: str = Field("/tmp", min_length=1, alias="SAVE_DIR")
    HF_TOKEN: str = Field("", description="Hugging Face token; only needed for the first download", alias="HF_TOKEN")
    HF_HOME: str = Field("", description="Model cache; empty uses the Hugging Face default", alias="HF_HOME")
    SPEAKERS_DIARIZATION_MODEL: str = Field(
        "pyannote/speaker-diarization-community-1", alias="SPEAKERS_DIARIZATION_MODEL"
    )
    SPEAKERS_EMBEDDING_MODEL: str = Field("speechbrain/spkrec-ecapa-voxceleb", alias="SPEAKERS_EMBEDDING_MODEL")
    SPEAKERS_THRESHOLD: float = Field(
        0.5,
        ge=-1,
        le=1,
        description="Cosine similarity a cluster needs to get a person's name (tau; calibrated on AMI dev)",
        alias="SPEAKERS_THRESHOLD",
    )
    SPEAKERS_MARGIN: float = Field(
        0.05,
        ge=0,
        description="A cluster gets a name only if that person beats the cluster's second best by this much",
        alias="SPEAKERS_MARGIN",
    )
    SPEAKERS_MIN_CLUSTER_S: float = Field(
        3.0, ge=0, description="Clusters with less speech than this stay unidentified", alias="SPEAKERS_MIN_CLUSTER_S"
    )
    SPEAKERS_DB_PATH: str | None = Field(
        None,
        description="SQLite file of the voice enrollments; default <SAVE_DIR>/speakers.sqlite3",
        alias="SPEAKERS_DB_PATH",
    )
    SPEAKERS_MIN_SAMPLE_S: float = Field(
        10.0, ge=0, description="Speech seconds an enrollment sample needs", alias="SPEAKERS_MIN_SAMPLE_S"
    )
    SPEAKERS_MIN_TOTAL_S: float = Field(
        25.0,
        ge=0,
        description="Speech seconds a person needs over all samples; with less, the enrollment is not used",
        alias="SPEAKERS_MIN_TOTAL_S",
    )
    SPEAKERS_MAX_SAMPLES: int = Field(3, ge=1, alias="SPEAKERS_MAX_SAMPLES")
    SPEAKERS_MAX_SAMPLE_S: float = Field(
        120.0, gt=0, description="Longest enrollment sample, in seconds of audio", alias="SPEAKERS_MAX_SAMPLE_S"
    )
    SPEAKERS_MAX_SAMPLE_MB: int = Field(
        20, ge=1, description="Largest enrollment upload (all its files together)", alias="SPEAKERS_MAX_SAMPLE_MB"
    )
    SPEAKERS_INCONSISTENT_BELOW: float = Field(
        0.5,
        ge=-1,
        le=1,
        description="A new sample this far from the person's other samples (cosine) gets the inconsistent_samples warning",
        alias="SPEAKERS_INCONSISTENT_BELOW",
    )
    SPEAKERS_MAX_UPLOAD_MB: int = Field(
        500,
        ge=1,
        description="Largest meeting audio accepted by POST /minutes/from-audio",
        alias="SPEAKERS_MAX_UPLOAD_MB",
    )
    SPEAKERS_THREADS: int = Field(
        4, ge=1, description="torch threads; leaves CPU for the recordings", alias="SPEAKERS_THREADS"
    )
    SPEAKERS_USE_PARTICIPANT_COUNT: bool = Field(
        True,
        description="Tell the diarization at most how many voices to expect (min_speakers=1, max_speakers=people+1)",
        alias="SPEAKERS_USE_PARTICIPANT_COUNT",
    )
    SPEAKERS_WORD_SLACK_S: float = Field(
        0.2,
        ge=0,
        description="A word whose midpoint is in no turn goes to the nearest turn up to this far (whisper.cpp word times are heuristic)",
        alias="SPEAKERS_WORD_SLACK_S",
    )
    SPEAKERS_WHISPER_BY_TURNS: bool = Field(
        True,
        description="Whisper only on the speech (diarization turns + energy VAD) in short chunks, not on the whole track: whisper.cpp skips quieter speech and invents text on silence over a long track",
        alias="SPEAKERS_WHISPER_BY_TURNS",
    )
    SPEAKERS_WHISPER_CHUNK_S: float = Field(
        25.0,
        gt=1,
        le=30,
        description="Longest chunk sent to whisper (its window is 30 s)",
        alias="SPEAKERS_WHISPER_CHUNK_S",
    )
    SPEAKERS_WHISPER_JOIN_GAP_S: float = Field(
        1.0,
        ge=0,
        description="Speech regions closer than this go in the same chunk",
        alias="SPEAKERS_WHISPER_JOIN_GAP_S",
    )
    SPEAKERS_WHISPER_PAD_S: float = Field(
        0.3,
        ge=0,
        description="Audio kept before and after each chunk, so no word is cut",
        alias="SPEAKERS_WHISPER_PAD_S",
    )
    SPEAKERS_ENCRYPTION_KEY: str = Field(
        "",
        description="Fernet key that encrypts the voice vectors at rest; without it no sample can be stored",
        alias="SPEAKERS_ENCRYPTION_KEY",
    )
    # Same names, defaults and meaning as in gravai.config.Settings (the slicing pads), read here
    # without requiring WHISPER_HOST: the hybrid mode rebuilds the same VAD windows.
    TRACK_PAD_BEFORE_S: float = Field(0.7, ge=0, alias="TRACK_PAD_BEFORE_S")
    TRACK_PAD_AFTER_S: float = Field(0.5, ge=0, alias="TRACK_PAD_AFTER_S")
    UNKNOWN_SPEAKER_LABEL: str = Field("Não identificado", min_length=1, alias="UNKNOWN_SPEAKER_LABEL")

    def db_path(self) -> str:
        return self.SPEAKERS_DB_PATH or os.path.join(self.SAVE_DIR, "speakers.sqlite3")
