"""
Speaker identification of a recording (PARTE2.md, sections 3.2 to 3.4).

  voice  : whisper once on the mixed audio, diarization, embedding per cluster,
           names from the enrolled voices, whisper segments aligned to the turns;
  hybrid : the whole main track (track_mainAudio*.wav) is diarized. Clusters that
           fall mostly inside the VAD windows of an individual (remote) account
           are that person, named by Teams, and their speech comes from their own
           track; the other clusters get names from the enrolled voices, and the
           already transcribed track of the shared account is aligned to them;
  teams  : run_teams() names each track after its account and gives the "who
           spoke" list from the tracks and the VAD (teams_speakers()).

Files, in the recording folder, separated by mode so two modes never mix:
  speaker_segments.<mode>.json                 {name: whisper segments} (segments_path)
  diarization_<track>.<mode>.rttm              turns with overlap
  diarization_<track>.<mode>.exclusive.rttm    one speaker at a time
  speakers_report.json                         the last run, with its fingerprint

The fingerprint is a hash of mode, people (normalized), max_speakers, tau, margin
and model names. A rerun reuses the RTTM files only when the fingerprint of the
report matches (otherwise this mode's files are deleted and redone), and reuses
the whole result when, besides, the report is complete, the enrolled samples
used are the same and the segments file is there. The cluster vectors are never
written (they are biometric too).
"""

import glob
import hashlib
import json
import math
import os
import time
from dataclasses import dataclass, field

from gravai.models import Session
from gravai.speakers import audio, chunks, diarization, embedding, routing, vad
from gravai.speakers.alignment import assign_segments
from gravai.speakers.config import SpeakerSettings
from gravai.speakers.errors import TranscriptionFailed
from gravai.speakers.identification import (
    BLEED,
    NO_TURN,
    REMOTE,
    SOURCE_TEAMS,
    TOO_SHORT,
    Candidate,
    Clusters,
    Match,
    cluster_embeddings,
    identify,
    similarity_matrix,
)
from gravai.speakers.store import SpeakerStore

MAIN_SEGMENTS_FILE = "main_transcription_segments.json"


def room_segments_file(mode: str) -> str:
    """Whisper on the shared account's speech in the main track (hybrid, SPEAKERS_WHISPER_BY_TURNS)."""
    return f"room_transcription_segments.{mode}.json"


REPORT_FILE = "speakers_report.json"
MAIN_TRACK = "main"

# Warnings that end up in result.speaker_warnings
NO_ENROLLED_SPEAKERS = "no_enrolled_speakers"
ENROLLMENT_TOO_SHORT = "enrollment_too_short"
MAIN_TRACK_NOT_FOUND = "main_track_not_found"
VAD_WINDOWS_UNAVAILABLE = "vad_windows_unavailable"

# A cluster is a remote account's voice when more than this share of its speech is inside that account's windows.
REMOTE_SHARE = 0.5


@dataclass
class SpeakerReport:
    mode: str
    speakers: list[Match]  # goes to result.speakers
    warnings: list[str]
    diarization_model: str
    embedding_model: str
    threshold: float
    timings: dict[str, float]  # whisper_s, diarization_s, embedding_s, audio_s
    tracks: dict[str, dict] = field(default_factory=dict)  # per diarized track: clusters, similarities, alignment
    margin: float = 0.0
    max_speakers: int | None = None
    fingerprint: str = ""
    candidates_key: str = ""
    discarded_seconds: dict[str, float] = field(default_factory=dict)  # hybrid: remote, bleed, too_short
    enrollment_too_short: list[str] = field(default_factory=list)
    complete: bool = True
    reused_result: bool = False

    def to_dict(self) -> dict:
        return {
            "mode": self.mode,
            "fingerprint": self.fingerprint,
            "candidates_key": self.candidates_key,
            "complete": self.complete,
            "speakers": [m.to_dict() for m in self.speakers],
            "warnings": self.warnings,
            "diarization_model": self.diarization_model,
            "embedding_model": self.embedding_model,
            "threshold": self.threshold,
            "margin": self.margin,
            "max_speakers": self.max_speakers,
            "timings": {k: round(v, 3) for k, v in self.timings.items()},
            "discarded_seconds": {k: round(v, 2) for k, v in self.discarded_seconds.items()},
            "enrollment_too_short": self.enrollment_too_short,
            "tracks": self.tracks,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "SpeakerReport":
        return cls(
            mode=d["mode"],
            speakers=[Match.from_dict(m) for m in d.get("speakers", [])],
            warnings=list(d.get("warnings", [])),
            diarization_model=d.get("diarization_model", ""),
            embedding_model=d.get("embedding_model", ""),
            threshold=float(d.get("threshold", 0.0)),
            timings=dict(d.get("timings", {})),
            tracks=dict(d.get("tracks", {})),
            margin=float(d.get("margin", 0.0)),
            max_speakers=d.get("max_speakers"),
            fingerprint=d.get("fingerprint", ""),
            candidates_key=d.get("candidates_key", ""),
            discarded_seconds=dict(d.get("discarded_seconds", {})),
            enrollment_too_short=list(d.get("enrollment_too_short", [])),
            complete=bool(d.get("complete", False)),
        )


# ------------------------------------------------------------- dependencies (replaced in the tests)


def transcribe_wav(wav_path: str, language: str | None) -> list[dict]:
    """Whisper once on a whole audio; returns its segments (with "words")."""
    from gravai.config import Settings
    from gravai.transcription.base import transcribe

    settings = Settings()
    return transcribe(wav_path, settings.WHISPER_HOST, settings.WHISPER_PORT, language).get("segments", [])


def transcribe_turns(
    wav_path: str,
    turns: list,
    language: str | None,
    settings: SpeakerSettings,
    stats: dict | None = None,
    use_energy: bool = True,
) -> list[dict]:
    """
    Whisper on the speech only, chunk by chunk (gravai/speakers/chunks.py), on the meeting timeline.
    use_energy adds what an energy VAD hears to the turns (speech the diarization missed).
    """
    return chunks.transcribe_by_turns(
        wav_path,
        turns,
        language,
        transcribe_wav,
        max_s=settings.SPEAKERS_WHISPER_CHUNK_S,
        join_gap_s=settings.SPEAKERS_WHISPER_JOIN_GAP_S,
        pad_s=settings.SPEAKERS_WHISPER_PAD_S,
        use_energy=use_energy,
        stats=stats,
    )


def load_audio(src: str, wav16_path: str):
    """Converts to 16 kHz mono at wav16_path and loads it (float32 samples)."""
    return audio.load_wave(audio.to_wav16k_mono(src, wav16_path))


def get_store(settings: SpeakerSettings | None = None) -> SpeakerStore:
    settings = settings or SpeakerSettings()
    return SpeakerStore(
        settings.db_path(),
        model=settings.SPEAKERS_EMBEDDING_MODEL,
        max_samples=settings.SPEAKERS_MAX_SAMPLES,
        encryption_key=settings.SPEAKERS_ENCRYPTION_KEY or None,
    )


def vad_windows(tracks_dir: str, settings: SpeakerSettings, padded: bool = True) -> dict[str, vad.Windows]:
    if padded:
        return vad.vad_windows(tracks_dir, settings.TRACK_PAD_BEFORE_S, settings.TRACK_PAD_AFTER_S)
    return vad.vad_windows(tracks_dir)


# ------------------------------------------------------------- files and cache


def segments_path(tracks_dir: str, mode: str) -> str:
    """{name: whisper segments} of a mode; what the transcript normalizer reads."""
    return os.path.join(tracks_dir, f"speaker_segments.{mode}.json")


def rttm_paths(tracks_dir: str, track: str, mode: str) -> tuple[str, str]:
    base = os.path.join(tracks_dir, f"diarization_{track}.{mode}")
    return base + ".rttm", base + ".exclusive.rttm"


def read_report(tracks_dir: str) -> dict | None:
    try:
        with open(os.path.join(tracks_dir, REPORT_FILE), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def current_segments_path(tracks_dir: str) -> str | None:
    """The segments file of the last complete run (its mode comes from the report), or None."""
    report = read_report(tracks_dir)
    if not report or not report.get("complete") or not report.get("mode"):
        return None
    path = segments_path(tracks_dir, report["mode"])
    return path if os.path.isfile(path) else None


def write_speaker_segments(tracks_dir: str, mode: str, segments: dict[str, list[dict]]) -> str:
    path = segments_path(tracks_dir, mode)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(segments, f, ensure_ascii=False, indent=2)
    return path


def _write_report(tracks_dir: str, report: SpeakerReport | dict) -> None:
    data = report.to_dict() if isinstance(report, SpeakerReport) else report
    with open(os.path.join(tracks_dir, REPORT_FILE), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _hash(payload) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def fingerprint(mode: str, people: list[dict], max_speakers, settings: SpeakerSettings) -> str:
    """Hash of what decides the diarization and the names: mode, people, max_speakers, tau, margin, models."""
    normalized = sorted(
        [routing.normalize_account(p.get("name") or ""), p.get("external_id") or "", routing.account_key(p)]
        for p in people
    )
    return _hash(
        {
            "mode": mode,
            "people": normalized,
            "max_speakers": max_speakers,
            "tau": settings.SPEAKERS_THRESHOLD,
            "margin": settings.SPEAKERS_MARGIN,
            "diarization_model": settings.SPEAKERS_DIARIZATION_MODEL,
            "embedding_model": settings.SPEAKERS_EMBEDDING_MODEL,
        }
    )


def candidates_key(candidates: list[Candidate]) -> str:
    """Which enrolled samples were used: a new or removed sample makes a stored result stale."""
    return _hash(sorted([c.speaker_id, sorted(c.sample_ids)] for c in candidates))


@dataclass
class _Cache:
    tracks_dir: str
    mode: str
    fingerprint: str
    reuse_rttm: bool
    previous: dict | None

    @classmethod
    def open(cls, tracks_dir: str, mode: str, fp: str) -> "_Cache":
        """Checks the previous report; on a different fingerprint deletes this mode's files."""
        previous = read_report(tracks_dir)
        reuse = bool(previous and previous.get("fingerprint") == fp)
        if not reuse:
            for pattern in (f"diarization_*.{mode}.rttm", f"diarization_*.{mode}.exclusive.rttm"):
                for path in glob.glob(os.path.join(glob.escape(tracks_dir), pattern)):
                    audio.remove_file(path)
            audio.remove_file(segments_path(tracks_dir, mode))
            audio.remove_file(os.path.join(tracks_dir, room_segments_file(mode)))
        return cls(tracks_dir, mode, fp, reuse, previous if reuse else None)

    def stored_result(self, key: str) -> SpeakerReport | None:
        p = self.previous
        if (
            p
            and p.get("complete")
            and p.get("candidates_key") == key
            and os.path.isfile(segments_path(self.tracks_dir, self.mode))
        ):
            report = SpeakerReport.from_dict(p)
            report.reused_result = True
            return report
        return None

    def start(self) -> None:
        """Marks the run as started with this fingerprint, so RTTM files written from here on are reusable."""
        _write_report(self.tracks_dir, {"mode": self.mode, "fingerprint": self.fingerprint, "complete": False})


def _local_path(path: str, tracks_dir: str) -> str:
    """Paths written inside the container (/app/tmp/...) resolved by file name against tracks_dir."""
    return path if os.path.isfile(path) else os.path.join(tracks_dir, os.path.basename(path))


# ------------------------------------------------------------- steps


def _speaker_counts(n_people: int, settings: SpeakerSettings) -> dict:
    """min 1, max people + 1: a bound, since someone may stay silent and someone not listed may speak."""
    if settings.SPEAKERS_USE_PARTICIPANT_COUNT and n_people >= 1:
        return {"min_speakers": 1, "max_speakers": n_people + 1}
    return {}


def _diarize_track(
    cache: _Cache, track: str, wav16_path: str, counts: dict, model: str
) -> diarization.DiarizationResult:
    rttm, exclusive_rttm = rttm_paths(cache.tracks_dir, track, cache.mode)
    if cache.reuse_rttm and os.path.isfile(rttm) and os.path.isfile(exclusive_rttm):
        turns = [t for ts in diarization.read_rttm(rttm).values() for t in ts]
        exclusive = [t for ts in diarization.read_rttm(exclusive_rttm).values() for t in ts]
        return diarization.DiarizationResult(
            turns=turns,
            exclusive=exclusive,
            labels=diarization.labels_in_order(turns),
            model=model,
            extra={"reused_rttm": True},
        )
    result = diarization.diarize(wav16_path, **counts)
    diarization.write_rttm(result, rttm, track)
    diarization.write_rttm(result, exclusive_rttm, track, exclusive=True)
    return result


def _diarize_and_embed(
    cache: _Cache, track: str, wav_path: str, counts: dict, settings: SpeakerSettings, timings: dict[str, float]
) -> tuple[diarization.DiarizationResult, Clusters, str | None]:
    wav16_path = os.path.join(cache.tracks_dir, f"{track}_16k.wav")
    try:
        wave = load_audio(wav_path, wav16_path)
        timings["audio_s"] = timings.get("audio_s", 0.0) + len(wave) / audio.SAMPLE_RATE
        result = _diarize_track(cache, track, wav16_path, counts, settings.SPEAKERS_DIARIZATION_MODEL)
        timings["diarization_s"] = timings.get("diarization_s", 0.0) + result.seconds

        started = time.perf_counter()
        encoder = embedding.get_encoder() if result.labels else None
        clusters = cluster_embeddings(wave, result, encoder) if encoder else {}
        timings["embedding_s"] = timings.get("embedding_s", 0.0) + time.perf_counter() - started
    finally:
        audio.remove_file(wav16_path)
    return result, clusters, encoder.model_id if encoder else None


def _align(
    whisper_segments: list[dict],
    turns: list,
    names: dict[str, str | None],
    settings: SpeakerSettings,
    unknown_n: int,
    stats: dict,
) -> tuple[dict[str, list[dict]], list[Match], int]:
    """
    Aligns the segments; text with no turn nearby goes to its own numbered
    "Não identificado N", which is also returned as a Match (reason no_turn).
    Returns (segments by name, extra matches, next unknown number).
    """
    unknown = f"{settings.UNKNOWN_SPEAKER_LABEL} {unknown_n}"
    segments = assign_segments(
        whisper_segments, turns, names, unknown, word_slack_s=settings.SPEAKERS_WORD_SLACK_S, stats=stats
    )
    if unknown not in segments:
        return segments, [], unknown_n
    seconds = sum(max(0.0, float(s["end"]) - float(s["start"])) for s in segments[unknown])
    return segments, [Match(NO_TURN, unknown, None, None, False, seconds, NO_TURN)], unknown_n + 1


def _next_unknown(matches, start: int) -> int:
    return start + sum(1 for m in matches if not m.identified and m.reason not in (BLEED, REMOTE))


def _details(result, clusters: Clusters, candidates: list[Candidate], matches, stats: dict) -> dict:
    sims = similarity_matrix(clusters, candidates)
    return {
        "clusters": {label: round(seconds, 2) for label, (_, seconds) in clusters.items()},
        "similarities": {
            label: {c.name: round(s, 4) for c, s in zip(candidates, row, strict=True) if not math.isnan(s)}
            for label, row in zip(clusters, sims, strict=True)
        },
        "matches": [m.to_dict() for m in matches],
        "alignment": stats,
        "reused_rttm": bool(result.extra.get("reused_rttm")),
    }


def _people_keys(people: list[dict]) -> tuple[list[str], list[str]]:
    external_ids = [p["external_id"] for p in people if p.get("external_id")]
    names = [p["name"] for p in people if p.get("name")]
    return external_ids, names


def _candidates(store: SpeakerStore, people: list[dict], settings: SpeakerSettings, warnings: list[str]):
    candidates, too_short = store.select_candidates(*_people_keys(people), settings.SPEAKERS_MIN_TOTAL_S)
    if too_short:
        warnings.append(ENROLLMENT_TOO_SHORT)
    return candidates, too_short


def _add_segments(into: dict[str, list[dict]], new: dict[str, list[dict]]) -> None:
    for name, segments in new.items():
        into.setdefault(name, []).extend(segments)
        into[name].sort(key=lambda s: (float(s["start"]), float(s["end"])))


def _read_segments(path: str) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def _track_segments_path(wav_path: str, tracks_dir: str) -> str:
    return _local_path(os.path.splitext(wav_path)[0] + "_transcription_segments.json", tracks_dir)


# ------------------------------------------------------------- teams


def _track_owner(track_id: str, participant, people: list[dict], matched: dict[str, str]) -> tuple[str, str | None]:
    """(name, external_id) of a track: the only person of its account, else the Teams display name."""
    account = matched.get(track_id)
    owners = [p for p in people if account and routing.account_key(p) == account]
    if len(owners) == 1:
        return owners[0]["name"], owners[0].get("external_id")
    return participant.participant_name or track_id, None


def teams_speakers(
    tracks_dir: str,
    session: Session,
    people: list[dict],
    windows: dict[str, vad.Windows] | None = None,
    track_ids: list[str] | None = None,
) -> list[Match]:
    """
    The "who spoke" list of the teams mode: one identified entry per track
    (source "teams"), named after its account, with the seconds of its VAD
    windows (or, without VAD files, of its whisper segments), in order of first
    speech. windows: the unpadded VAD windows; read from the folder when None.
    """
    windows = vad.vad_windows(tracks_dir) if windows is None else windows
    matched = routing.match_tracks(people, {tid: p.participant_name for tid, p in session.tracks.items()})
    found: list[tuple[float, Match]] = []
    for track_id, participant in session.tracks.items():
        if track_ids is not None and track_id not in track_ids:
            continue
        name, external_id = _track_owner(track_id, participant, people, matched)
        spans = windows.get(track_id)
        if not spans:
            segments = _read_segments(
                _track_segments_path(_local_path(participant.track.wav_file_path, tracks_dir), tracks_dir)
            )
            spans = [(float(s["start"]), float(s["end"])) for s in segments]
        first = min((s for s, _ in spans), default=math.inf)
        found.append(
            (first, Match(track_id, name, external_id, None, True, vad.total_seconds(spans), None, SOURCE_TEAMS))
        )
    found.sort(key=lambda x: x[0])
    return [m for _, m in found]


# ------------------------------------------------------------- modes


def run_teams(
    tracks_dir: str, session: Session, people: list[dict], *, warnings: list[str] | None = None
) -> SpeakerReport:
    """
    Teams mode on a recording already sliced and transcribed per track: one
    speaker per Teams account, nothing diarized. Writes speaker_segments.teams.json
    with each track's whisper segments under the name of the only person of its
    account (else its display name, as before Part 2). The report file is left
    alone, so a teams run never spoils the cache of a voice or hybrid run.
    warnings: carried from the routing.
    """
    matched = routing.match_tracks(people, {tid: p.participant_name for tid, p in session.tracks.items()})
    segments: dict[str, list[dict]] = {}
    for track_id, participant in session.tracks.items():
        name, _ = _track_owner(track_id, participant, people, matched)
        # Two tracks can end up with the same name; keep both instead of mixing them.
        key = name if name not in segments else f"{name} ({track_id})"
        wav = _local_path(participant.track.wav_file_path, tracks_dir)
        segments[key] = _read_segments(_track_segments_path(wav, tracks_dir))
    write_speaker_segments(tracks_dir, "teams", segments)
    return SpeakerReport(
        mode="teams",
        speakers=teams_speakers(tracks_dir, session, people),
        warnings=list(warnings or []),
        diarization_model="",
        embedding_model="",
        threshold=0.0,
        timings={},
    )


def run_voice(
    tracks_dir: str,
    wav_path: str,
    people: list[dict],
    language: str | None,
    *,
    store: SpeakerStore | None = None,
    settings: SpeakerSettings | None = None,
    warnings: list[str] | None = None,
) -> SpeakerReport:
    """Voice mode on a single audio (the mixed Teams track or an uploaded file). warnings: carried from the routing."""
    settings = settings or SpeakerSettings()
    store = store or get_store(settings)
    timings: dict[str, float] = {"whisper_s": 0.0}
    warnings = list(warnings or [])

    counts = _speaker_counts(len(people), settings)
    fp = fingerprint("voice", people, counts.get("max_speakers"), settings)
    cache = _Cache.open(tracks_dir, "voice", fp)
    candidates, too_short = _candidates(store, people, settings, warnings)
    key = candidates_key(candidates)
    stored = cache.stored_result(key)
    if stored:
        return stored
    if not candidates:
        warnings.append(NO_ENROLLED_SPEAKERS)
    cache.start()

    # Diarization first: with SPEAKERS_WHISPER_BY_TURNS whisper gets only the speech it found.
    result, clusters, embedding_model = _diarize_and_embed(cache, MAIN_TRACK, wav_path, counts, settings, timings)
    chunk_stats: dict = {}
    whisper_segments = _main_segments(
        tracks_dir, MAIN_SEGMENTS_FILE, wav_path, result.turns, language, settings, timings, chunk_stats
    )
    matches = identify(
        clusters,
        candidates,
        settings.SPEAKERS_THRESHOLD,
        settings.SPEAKERS_MARGIN,
        min_seconds=settings.SPEAKERS_MIN_CLUSTER_S,
        unknown_label=settings.UNKNOWN_SPEAKER_LABEL,
    )
    stats: dict = {}
    names = {label: m.name for label, m in matches.items()}
    segments, extra, _ = _align(
        whisper_segments, result.exclusive, names, settings, _next_unknown(matches.values(), 1), stats
    )
    write_speaker_segments(tracks_dir, "voice", segments)
    speakers = list(matches.values()) + extra
    report = SpeakerReport(
        mode="voice",
        speakers=speakers,
        warnings=warnings,
        diarization_model=result.model,
        embedding_model=embedding_model or settings.SPEAKERS_EMBEDDING_MODEL,
        threshold=settings.SPEAKERS_THRESHOLD,
        timings=timings,
        tracks={MAIN_TRACK: {**_details(result, clusters, candidates, speakers, stats), "whisper_chunks": chunk_stats}},
        margin=settings.SPEAKERS_MARGIN,
        max_speakers=counts.get("max_speakers"),
        fingerprint=fp,
        candidates_key=key,
        enrollment_too_short=too_short,
    )
    _write_report(tracks_dir, report)
    return report


def _main_segments(
    tracks_dir: str,
    filename: str,
    wav_path: str,
    turns: list,
    language: str | None,
    settings: SpeakerSettings,
    timings: dict[str, float],
    chunk_stats: dict,
    use_energy: bool = True,
) -> list[dict]:
    """
    Whisper segments of wav_path, cached in tracks_dir/filename: on the speech
    chunks of the turns (SPEAKERS_WHISPER_BY_TURNS) or on the whole file.
    """
    path = os.path.join(tracks_dir, filename)
    if os.path.isfile(path):
        return _read_segments(path)
    started = time.perf_counter()
    try:
        if settings.SPEAKERS_WHISPER_BY_TURNS:
            segments = transcribe_turns(wav_path, turns, language, settings, chunk_stats, use_energy)
        else:
            segments = transcribe_wav(wav_path, language)
    except Exception as exc:
        raise TranscriptionFailed(f"{exc.__class__.__name__}: {exc}") from exc
    timings["whisper_s"] = timings.get("whisper_s", 0.0) + time.perf_counter() - started
    with open(path, "w", encoding="utf-8") as f:
        json.dump(segments, f, ensure_ascii=False, indent=2)
    return segments


def _classify_clusters(
    result, clusters: Clusters, remote: dict[str, vad.Windows], room: vad.Windows, min_seconds: float
) -> tuple[dict[str, str], set[str]]:
    """
    (label -> remote track id, labels discarded as too short). A cluster is a
    remote account's voice when more than REMOTE_SHARE of its exclusive speech
    is inside that account's VAD windows. A cluster too short to be identified
    that is mostly outside the shared account's windows has no text there and is
    discarded.
    """
    remote_of: dict[str, str] = {}
    discarded: set[str] = set()
    for label, (emb, seconds) in clusters.items():
        spans = [(t.start, t.end) for t in result.exclusive if t.label == label]
        if seconds <= 0:
            continue
        shares = {tid: sum(vad.overlap_seconds(s, e, w) for s, e in spans) / seconds for tid, w in remote.items()}
        best = max(shares, key=shares.get) if shares else None
        if best is not None and shares[best] > REMOTE_SHARE:
            remote_of[label] = best
        elif (emb is None or seconds < min_seconds) and sum(
            vad.overlap_seconds(s, e, room) for s, e in spans
        ) / seconds < REMOTE_SHARE:
            discarded.add(label)
    return remote_of, discarded


def run_hybrid(
    tracks_dir: str,
    session: Session,
    people: list[dict],
    language: str | None = None,
    *,
    store: SpeakerStore | None = None,
    settings: SpeakerSettings | None = None,
) -> SpeakerReport:
    """
    Hybrid mode on a recording already sliced and transcribed per track.

    The whole main track is diarized (more context than the shared account's
    track alone, and the remote voices become clusters of their own instead of
    leaking into the room's). With no main track, each shared account's track
    is diarized instead (warning main_track_not_found). When a declared shared
    account matches no track, the recording falls back to voice mode on the main
    track (warning shared_account_not_found; language is for that whisper run).
    """
    settings = settings or SpeakerSettings()
    store = store or get_store(settings)
    timings: dict[str, float] = {"whisper_s": 0.0}
    warnings: list[str] = []

    display_names = {tid: p.participant_name for tid, p in session.tracks.items()}
    matched = routing.match_tracks(people, display_names)
    shared = routing.shared_accounts(people)
    main_wav = vad.main_track_path(tracks_dir)
    if any(account not in matched.values() for account in shared):
        if main_wav is None:
            raise FileNotFoundError(f"shared account not found among the tracks and no track_mainAudio in {tracks_dir}")
        return run_voice(
            tracks_dir,
            main_wav,
            people,
            language,
            store=store,
            settings=settings,
            warnings=[routing.SHARED_ACCOUNT_NOT_FOUND],
        )

    room_tracks = {tid: account for tid, account in matched.items() if account in shared}
    remote_tracks = [tid for tid in session.tracks if tid not in room_tracks]
    room_people = [p for account in sorted(set(room_tracks.values())) for p in shared[account]]
    windows = vad_windows(tracks_dir, settings) if room_tracks else {}
    if room_tracks and not windows:
        warnings.append(VAD_WINDOWS_UNAVAILABLE)
    if room_tracks and main_wav is None:
        warnings.append(MAIN_TRACK_NOT_FOUND)

    counts = _speaker_counts(len(room_people) + len(remote_tracks), settings)
    fp = fingerprint("hybrid", people, counts.get("max_speakers"), settings)
    cache = _Cache.open(tracks_dir, "hybrid", fp)
    candidates, too_short = _candidates(store, people, settings, warnings) if room_tracks else ([], [])
    key = candidates_key(candidates)
    stored = cache.stored_result(key)
    if stored:
        return stored
    if room_tracks and not candidates:
        warnings.append(NO_ENROLLED_SPEAKERS)
    cache.start()

    out: dict[str, list[dict]] = {}
    speakers: list[Match] = []
    details: dict[str, dict] = {}
    discarded = {REMOTE: 0.0, BLEED: 0.0, TOO_SHORT: 0.0}
    diarization_model, embedding_model = settings.SPEAKERS_DIARIZATION_MODEL, settings.SPEAKERS_EMBEDDING_MODEL
    unknown_n = 1

    # What is diarized: the main track for every shared account, or each shared account's own track.
    units: list[tuple[str, str, list[str]]] = []
    if room_tracks and main_wav:
        units.append((MAIN_TRACK, main_wav, list(room_tracks)))
    else:
        for tid in room_tracks:
            wav = _local_path(session.tracks[tid].track.wav_file_path, tracks_dir)
            units.append((os.path.splitext(os.path.basename(wav))[0], wav, [tid]))

    def spans(tid: str) -> vad.Windows:
        # Without VAD files, the whisper segments of the track (same timeline as the main track) stand in.
        if windows.get(tid):
            return windows[tid]
        wav = _local_path(session.tracks[tid].track.wav_file_path, tracks_dir)
        return [(float(x["start"]), float(x["end"])) for x in _read_segments(_track_segments_path(wav, tracks_dir))]

    remote_windows = {tid: spans(tid) for tid in remote_tracks}
    names_of_track = {tid: _track_owner(tid, session.tracks[tid], people, matched) for tid in remote_tracks}
    for track, wav_path, served in units:
        result, clusters, model = _diarize_and_embed(cache, track, wav_path, counts, settings, timings)
        diarization_model, embedding_model = result.model, model or embedding_model
        room_windows = sorted(w for tid in served for w in spans(tid))
        remote_of, short = _classify_clusters(
            result, clusters, remote_windows, room_windows, settings.SPEAKERS_MIN_CLUSTER_S
        )
        unit_people = [p for tid in served for p in shared[room_tracks[tid]]]
        room_keys = {k for p in unit_people for k in (p.get("name"), p.get("external_id")) if k}
        drop = {k for p in people for k in (p.get("name"), p.get("external_id")) if k and k not in room_keys}
        kept = {label: v for label, v in clusters.items() if label not in remote_of and label not in short}
        matches = identify(
            kept,
            candidates,
            settings.SPEAKERS_THRESHOLD,
            settings.SPEAKERS_MARGIN,
            drop,
            min_seconds=settings.SPEAKERS_MIN_CLUSTER_S,
            unknown_label=settings.UNKNOWN_SPEAKER_LABEL,
            unknown_start=unknown_n,
        )
        unknown_n = _next_unknown(matches.values(), unknown_n)

        all_matches: list[Match] = []
        for label, (_, seconds) in clusters.items():
            if label in remote_of:
                name, external_id = names_of_track[remote_of[label]]
                all_matches.append(Match(label, name, external_id, None, True, seconds, REMOTE, SOURCE_TEAMS))
                discarded[REMOTE] += seconds
            elif label in short:
                all_matches.append(Match(label, "", None, None, False, seconds, TOO_SHORT))  # discarded: no name
                discarded[TOO_SHORT] += seconds
            else:
                all_matches.append(matches[label])
                if matches[label].reason == BLEED:
                    discarded[BLEED] += seconds

        names = {m.label: (None if m.label not in kept or m.reason == BLEED else m.name) for m in all_matches}
        stats: dict = {}
        extra: list[Match] = []
        chunk_stats: dict = {}
        if settings.SPEAKERS_WHISPER_BY_TURNS and track == MAIN_TRACK:
            # Whisper on the room's own turns of the main track, not on the account's track masked by the
            # Teams indicator. No energy VAD here: it would also hear the remote voices.
            room_turns = [t for t in result.turns if names.get(t.label)]
            room_segments = _main_segments(
                tracks_dir,
                room_segments_file("hybrid"),
                wav_path,
                room_turns,
                language,
                settings,
                timings,
                chunk_stats,
                use_energy=False,
            )
            segments, more, unknown_n = _align(room_segments, result.exclusive, names, settings, unknown_n, stats)
            extra += more
            _add_segments(out, segments)
        else:
            for tid in served:
                wav = _local_path(session.tracks[tid].track.wav_file_path, tracks_dir)
                segments, more, unknown_n = _align(
                    _read_segments(_track_segments_path(wav, tracks_dir)),
                    result.exclusive,
                    names,
                    settings,
                    unknown_n,
                    stats,
                )
                extra += more
                _add_segments(out, segments)
        speakers += [m for m in matches.values() if m.reason != BLEED] + extra
        details[track] = _details(result, clusters, candidates, all_matches + extra, stats)
        if chunk_stats:
            details[track]["whisper_chunks"] = chunk_stats

    for tid in remote_tracks:
        wav = _local_path(session.tracks[tid].track.wav_file_path, tracks_dir)
        _add_segments(out, {names_of_track[tid][0]: _read_segments(_track_segments_path(wav, tracks_dir))})
    unpadded = vad_windows(tracks_dir, settings, padded=False) if windows else {}
    speakers += teams_speakers(tracks_dir, session, people, unpadded, track_ids=remote_tracks)

    write_speaker_segments(tracks_dir, "hybrid", out)
    report = SpeakerReport(
        mode="hybrid",
        speakers=speakers,
        warnings=warnings,
        diarization_model=diarization_model,
        embedding_model=embedding_model,
        threshold=settings.SPEAKERS_THRESHOLD,
        timings=timings,
        tracks=details,
        margin=settings.SPEAKERS_MARGIN,
        max_speakers=counts.get("max_speakers"),
        fingerprint=fp,
        candidates_key=key,
        discarded_seconds=discarded,
        enrollment_too_short=too_short,
    )
    _write_report(tracks_dir, report)
    return report
