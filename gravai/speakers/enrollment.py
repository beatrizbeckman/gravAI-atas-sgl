"""
Voice enrollment (PARTE2.md, sections 4.1 and 10.1): a sample of someone's
voice becomes one stored vector.

A sample is one upload, usually a single file (read text, pause, free speech,
recorded in one MediaRecorder session); several files in the same upload are
decoded and joined into one sample. The sample needs SPEAKERS_MIN_SAMPLE_S
seconds of detected speech; a person is used by the identification only once
the speech of their samples adds up to SPEAKERS_MIN_TOTAL_S (until then the
answer carries the warning enrollment_incomplete).

The audio is never kept: the uploaded files and every WAV made from them are
deleted before enroll() returns, also when it fails.
"""

import os
import tempfile
from dataclasses import dataclass, field

from gravai.jobs.models import utcnow
from gravai.speakers import audio, embedding
from gravai.speakers.config import SpeakerSettings
from gravai.speakers.store import KINDS, SampleInfo, Speaker, SpeakerStore, TooManySamples

# Warnings of a successful enrollment
ENROLLMENT_INCOMPLETE = "enrollment_incomplete"
INCONSISTENT_SAMPLES = "inconsistent_samples"


class EnrollmentError(ValueError):
    """An enrollment refused for a reason the client can act on; code is the contract's error code."""

    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


@dataclass
class EnrollmentResult:
    speaker: Speaker
    created: bool  # a new person, not a sample added to someone already enrolled
    sample: SampleInfo
    speech_seconds: float  # of this sample
    total_speech_seconds: float  # of all the person's samples (current model)
    self_similarity: float | None  # cosine between this sample and the person's earlier ones
    warnings: list[str] = field(default_factory=list)


def speech_and_voice(wav_path: str):
    """(seconds of speech, the speech frames only) of a 16 kHz mono WAV. Replaced in the tests."""
    wave = audio.load_wave(wav_path)
    return audio.speech_seconds(wave), audio.trim_silence(wave)


def enroll(
    store: SpeakerStore,
    upload_paths: list[str],
    *,
    kind: str,
    name: str | None = None,
    external_id: str | None = None,
    consent_version: str | None = None,
    speaker_id: str | None = None,
    replace: bool = False,
    settings: SpeakerSettings | None = None,
) -> EnrollmentResult:
    """
    Enrolls one sample. Without speaker_id the person is found by external_id
    (or created: name and consent_version are then required); with speaker_id
    the sample goes to that person (POST /speakers/{id}/samples). replace drops
    the person's earlier samples first (re-recording).

    Raises EnrollmentError (speaker_not_found, too_many_samples, invalid_audio,
    sample_too_long, sample_too_short), SpeakerStoreUnconfigured (no encryption
    key) or SpeakerModelsUnavailable. Every file in upload_paths is deleted.
    """
    settings = settings or SpeakerSettings()
    try:
        if kind not in KINDS:
            raise EnrollmentError("invalid_kind", f"kind must be one of {', '.join(KINDS)}")
        store.check_writable()
        existing = _find(store, speaker_id, external_id)
        if existing and not replace and len(existing.samples) >= settings.SPEAKERS_MAX_SAMPLES:
            raise EnrollmentError(
                "too_many_samples",
                f"{existing.name} already has {len(existing.samples)} samples (max {settings.SPEAKERS_MAX_SAMPLES}); "
                "delete one or record again with replace",
            )
        speech_s, voice = _measure(upload_paths, settings)
        encoder = embedding.get_encoder()
        vector = embedding.normalize(encoder.embed(voice))
    finally:
        for path in upload_paths:
            audio.remove_file(path)

    previous = None if (existing is None or replace) else store.mean_vector(existing.id)
    if existing is None:
        speaker = store.upsert_speaker(external_id, name or "", consent_version or "", utcnow())
    elif speaker_id is None and (
        (consent_version and consent_version != existing.consent_version) or (name and name != existing.name)
    ):
        # Enrolling again under a new version of the term (or a new name): logged as renew_consent.
        speaker = store.upsert_speaker(
            external_id, name or existing.name, consent_version or existing.consent_version, utcnow()
        )
    else:
        speaker = existing
    if replace and existing is not None:
        store.replace_samples(speaker.id)
    try:
        sample = store.add_sample(speaker.id, vector, speech_s, kind, encoder.model_id)
    except TooManySamples as exc:  # another upload of the same person got there first
        raise EnrollmentError("too_many_samples", str(exc)) from exc

    speaker = store.get(speaker.id)
    current = [s for s in speaker.samples if s.model == encoder.model_id]
    total = sum(s.speech_seconds for s in current)
    similarity = embedding.cosine(vector, previous) if previous else None
    warnings = []
    if total < settings.SPEAKERS_MIN_TOTAL_S:
        warnings.append(ENROLLMENT_INCOMPLETE)
    if similarity is not None and similarity < settings.SPEAKERS_INCONSISTENT_BELOW:
        warnings.append(INCONSISTENT_SAMPLES)
    return EnrollmentResult(
        speaker=speaker,
        created=existing is None,
        sample=sample,
        speech_seconds=round(speech_s, 2),
        total_speech_seconds=round(total, 2),
        self_similarity=None if similarity is None else round(similarity, 4),
        warnings=warnings,
    )


def _find(store: SpeakerStore, speaker_id: str | None, external_id: str | None) -> Speaker | None:
    if speaker_id:
        speaker = store.get(speaker_id)
        if speaker is None:
            raise EnrollmentError("speaker_not_found", f"speaker '{speaker_id}' not found")
        return speaker
    return store.by_external_id(external_id) if external_id else None


def _measure(upload_paths: list[str], settings: SpeakerSettings):
    """Joins the uploaded files into one 16 kHz WAV and checks its length and speech; the WAV is deleted."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            wav = audio.concat_audio(upload_paths, os.path.join(tmp, "sample.wav"))
        except audio.InvalidAudio as exc:
            raise EnrollmentError("invalid_audio", str(exc)) from exc
        seconds = audio.wav_seconds(wav)
        if seconds > settings.SPEAKERS_MAX_SAMPLE_S:
            raise EnrollmentError(
                "sample_too_long",
                f"the sample has {seconds:.0f} s of audio; the most is {settings.SPEAKERS_MAX_SAMPLE_S:.0f} s",
                seconds=round(seconds, 2),
                max_seconds=settings.SPEAKERS_MAX_SAMPLE_S,
            )
        speech_s, voice = speech_and_voice(wav)
    if speech_s < settings.SPEAKERS_MIN_SAMPLE_S:
        raise EnrollmentError(
            "sample_too_short",
            f"only {speech_s:.0f} s of speech were detected; speak for at least {settings.SPEAKERS_MIN_SAMPLE_S:.0f} s",
            speech_seconds=round(speech_s, 2),
            min_seconds=settings.SPEAKERS_MIN_SAMPLE_S,
        )
    return speech_s, voice
