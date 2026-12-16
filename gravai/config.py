import os

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

load_dotenv()

RECORDING_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recording")


def _recording_file(*parts: str) -> str:
    return os.path.join(RECORDING_DIR, *parts)


class Settings(BaseSettings):
    """Application configuration from environment variables (.env is loaded too)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    WS_HOST: str = Field("127.0.0.1", min_length=1, description="Required WebSocket host", alias="WS_HOST")
    WS_PORT: int = Field(8765, description="Required WebSocket port", alias="WS_PORT")
    SAVE_DIR: str = Field(
        "/tmp", min_length=1, description="Directory to save recordings and metadata", alias="SAVE_DIR"
    )

    # Browser-side scripts and the audio server, resolved relative to the repository.
    RTC_INTERCEPT_JS_PATH: str = Field(
        default_factory=lambda: _recording_file("common", "rtc_intercept.js"),
        description="Path to the RTC intercept JavaScript file",
    )
    VAD_OBSERVER_TEAMS_JS_PATH: str = Field(
        default_factory=lambda: _recording_file("teams", "vad_observer.js"),
        description="Path to the VAD observer JavaScript file",
    )
    AUDIO_WORKLET_JS_PATH: str = Field(
        default_factory=lambda: _recording_file("common", "audio_worklet_processor.js"),
        description="Path to the Audio Worklet JavaScript file",
    )
    WS_AUDIO_SERVER_PATH: str = Field(
        default_factory=lambda: _recording_file("ws_audio_server.py"),
        description="Path to the WebSocket audio server Python file",
    )

    WHISPER_HOST: str = Field(..., description="Host URL for the Whisper transcription service", alias="WHISPER_HOST")
    WHISPER_PORT: str = Field(..., description="Port for the Whisper transcription service", alias="WHISPER_PORT")
    WHISPER_LANGUAGE: str = Field(
        "pt",
        description="Spoken language sent with every request, so a whisper server started without it does not guess",
        alias="WHISPER_LANGUAGE",
    )
    WHISPER_BEAM_SIZE: int = Field(
        5,
        description="Beam search width; 5 makes fewer word mistakes than greedy decoding (1) and is slower on CPU",
        alias="WHISPER_BEAM_SIZE",
    )
    WHISPER_TIMEOUT_S: int = Field(
        3600,
        ge=60,
        description="Shortest time a whisper request may take before it is given up (the floor of the timeout)",
        alias="WHISPER_TIMEOUT_S",
    )
    WHISPER_TIMEOUT_FACTOR: float = Field(
        3.0,
        gt=0,
        description="Timeout of a whisper request = max(WHISPER_TIMEOUT_S, audio duration x this); long meetings on CPU",
        alias="WHISPER_TIMEOUT_FACTOR",
    )
    TRACK_PAD_BEFORE_S: float = Field(
        0.7,
        ge=0,
        description="Seconds of audio kept before each speaking window when a participant's track is cut; Teams lights the speaking outline late and the first word was lost",
        alias="TRACK_PAD_BEFORE_S",
    )
    TRACK_PAD_AFTER_S: float = Field(
        0.5,
        ge=0,
        description="Seconds of audio kept after each speaking window when a participant's track is cut",
        alias="TRACK_PAD_AFTER_S",
    )

    RECORDING_DEBUG: bool = Field(
        False,
        description="Save periodic screenshots of the Teams pre-join screen to the session folder",
        alias="RECORDING_DEBUG",
    )
    MAX_RECORDING_SECONDS: int = Field(
        7_200,
        description="Stop recording after this many seconds if the meeting end is not detected",
        alias="MAX_RECORDING_SECONDS",
    )
    LEAVE_WHEN_ALONE_SECONDS: int = Field(
        120,
        ge=0,
        description=(
            "The bot leaves the meeting after being alone in it this long, once someone else had been there "
            "(everyone left without ending the meeting). An empty meeting gets at least 15 min for people to "
            "arrive. 0 disables it: the bot then stays until the meeting ends or MAX_RECORDING_SECONDS"
        ),
        alias="LEAVE_WHEN_ALONE_SECONDS",
    )
    LOBBY_TIMEOUT_SECONDS: int = Field(
        600,
        ge=0,
        description=(
            "The bot gives up after waiting this long in the Teams lobby without being let in; the job then "
            "fails with 'not_admitted'. 0 disables it: the bot waits until MAX_RECORDING_SECONDS"
        ),
        alias="LOBBY_TIMEOUT_SECONDS",
    )
    MAX_CONCURRENT_RECORDINGS: int = Field(
        3,
        ge=1,
        description=(
            "Meetings the bot can record at the same time (one headless Chromium each, ~0.5 GB of RAM). "
            "Transcription and minutes still run one at a time after each recording"
        ),
        alias="MAX_CONCURRENT_RECORDINGS",
    )
    TIMEZONE: str = Field(
        "America/Fortaleza",
        description=(
            "IANA timezone of the meetings, used to write the recorded date and time in the minutes header "
            "(the container clock is UTC). America/Fortaleza = Campina Grande, UTC-3 all year"
        ),
        alias="TIMEZONE",
    )
    API_KEY: str = Field(
        "",
        description=(
            "Shared secret the clients (the SGL) send in the X-API-Key header to call /minutes/* and the "
            "recording endpoints. Empty: no key is asked, anyone who reaches the API can use it"
        ),
        alias="API_KEY",
    )

    # Minutes generation
    LLM_PROVIDER: str = Field(
        "openai_compatible",
        description=(
            "Who generates the minutes: 'openai_compatible' (online API in the OpenAI format: DeepInfra, Groq, OpenAI...), "
            "'ollama' (local), 'groq' (legacy), or 'fake' (placeholder text, no LLM; for demos and tests)"
        ),
        alias="LLM_PROVIDER",
    )
    OLLAMA_HOST: str = Field("http://127.0.0.1:11434", description="Base URL of the Ollama server", alias="OLLAMA_HOST")
    OLLAMA_MODEL: str = Field(
        "qwen2.5:7b-instruct", description="Ollama model used for the minutes", alias="OLLAMA_MODEL"
    )
    OLLAMA_NUM_CTX: int = Field(
        16_384,
        description="Context window requested from Ollama; must hold the prompt plus the transcript part",
        alias="OLLAMA_NUM_CTX",
    )
    LLM_BASE_URL: str = Field(
        "https://api.groq.com/openai/v1",
        description=(
            "Base URL of the online provider when LLM_PROVIDER='openai_compatible' "
            "(Groq: https://api.groq.com/openai/v1, OpenRouter: https://openrouter.ai/api/v1, "
            "DeepInfra: https://api.deepinfra.com/v1/openai)"
        ),
        alias="LLM_BASE_URL",
    )
    ADMIN_API_KEY: str = Field(
        "",
        description=(
            "Extra key for the LLM settings (/minutes/settings/llm), sent in the X-Admin-Key header. Empty: those "
            "endpoints are protected only by API_KEY, like the rest of the API"
        ),
        alias="ADMIN_API_KEY",
    )
    LLM_API_KEY: str = Field(
        "", description="API key of the online provider; sent as 'Authorization: Bearer <key>'", alias="LLM_API_KEY"
    )
    LLM_MODEL: str = Field(
        # Only model with 5/5 minutes in the experiments on the Groq free tier (README.md, section 11)
        "openai/gpt-oss-120b",
        description="Model id at the online provider, in the provider's own naming",
        alias="LLM_MODEL",
    )
    LLM_MAX_TOKENS: int = Field(
        8_000,
        description="Reply cap sent to the online provider; reasoning models spend part of it thinking, so keep it generous",
        alias="LLM_MAX_TOKENS",
    )
    LLM_MAX_CHARS: int = Field(
        # 12k fits the Groq free tier (8k input tokens per minute per request); 24k sends a
        # meeting of up to ~30 min in one request, which needs a paid plan.
        12_000,
        gt=0,
        description=(
            "Transcript characters per LLM request; longer meetings are split into parts and merged. "
            "Each request has to fit the provider plan's tokens-per-minute limit"
        ),
        alias="LLM_MAX_CHARS",
    )
    SOFFICE_PATH: str = Field(
        "",
        description=(
            "LibreOffice's soffice, used to convert the minutes to PDF. Empty: looks on the PATH and in the usual "
            "install folders; without LibreOffice the PDF download answers 503 and the .docx still works"
        ),
        alias="SOFFICE_PATH",
    )
    LLM_TIMEOUT_SECONDS: int = Field(
        600, description="Give up on a single LLM request after this many seconds", alias="LLM_TIMEOUT_SECONDS"
    )

    JOBS_DB_PATH: str | None = Field(
        None,
        description="SQLite file for the minutes jobs; default is <SAVE_DIR>/minutes_jobs.sqlite3",
        alias="JOBS_DB_PATH",
    )
    RECORDING_RETENTION_DAYS: int = Field(
        30,
        ge=1,
        description="Days the meeting audio is kept after its minutes are done; then only the transcription stays",
        alias="RECORDING_RETENTION_DAYS",
    )
    RECORDING_RETENTION_FAILED_DAYS: int = Field(
        30,
        ge=1,
        description="Days the audio of a failed job is kept after its last update (for a retry)",
        alias="RECORDING_RETENTION_FAILED_DAYS",
    )
