"""Errors of the speaker identification that the jobs turn into contract error codes."""


class SpeakerModelsUnavailable(RuntimeError):
    """
    A model cannot be used on this server: the "speakers" extra is not installed
    (uv sync --extra speakers), or the model is not in the cache (HF_HOME) and
    cannot be downloaded (no HF_TOKEN, no network, or its terms not accepted).
    """


class TranscriptionFailed(RuntimeError):
    """Whisper failed on the audio of a speaker mode (told apart from a diarization failure)."""
