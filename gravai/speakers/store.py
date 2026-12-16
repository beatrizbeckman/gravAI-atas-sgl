"""
SQLite store of the voice enrollments (PARTE2.md, section 5.1).

Kept in its own file, apart from the jobs database: a voice embedding is
biometric data (LGPD art. 5, II), so it is easier to back up, audit and erase
on its own. secure_delete makes SQLite overwrite the pages of deleted rows, so
a removed vector does not stay in the file. consent_log keeps the proof of
consent and of removal, without any biometric data.

Vectors go in and out of this module only through add_sample() and
candidates(); Speaker and SampleInfo (what the API returns) never carry them.

At rest a vector is a BLOB with a version prefix:
  b"v1:" + Fernet token of the float32 bytes (key from SPEAKERS_ENCRYPTION_KEY);
  b"v0:" + the float32 bytes in clear, only for tests and for data written
         before the key existed (reencrypt_plaintext() turns them into v1).
Without a key add_sample() refuses to store (SpeakerStoreUnconfigured), unless
the store was opened with allow_plaintext=True, which only the tests do.
cryptography is imported only when a key is used.
"""

import json
import os
import sqlite3
import sys
import threading
import uuid
from array import array

from pydantic import BaseModel

from gravai.jobs.models import utcnow
from gravai.speakers.embedding import MODEL_ID, Vector, mean_embedding, normalize
from gravai.speakers.identification import Candidate

KINDS = ("lido", "livre", "misto")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS speakers (
    id              TEXT PRIMARY KEY,
    external_id     TEXT UNIQUE,
    name            TEXT NOT NULL,
    consent_version TEXT NOT NULL,
    consent_at      TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS speaker_samples (
    id              TEXT PRIMARY KEY,
    speaker_id      TEXT NOT NULL REFERENCES speakers(id) ON DELETE CASCADE,
    kind            TEXT NOT NULL CHECK (kind IN ('lido', 'livre', 'misto')),
    embedding       BLOB NOT NULL,
    dim             INTEGER NOT NULL,
    model           TEXT NOT NULL,
    speech_seconds  REAL NOT NULL,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS speaker_samples_speaker ON speaker_samples (speaker_id);
CREATE TABLE IF NOT EXISTS consent_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    action      TEXT NOT NULL,
    speaker_id  TEXT NOT NULL,
    external_id TEXT,
    detail      TEXT
);
"""


PLAIN_PREFIX = b"v0:"
FERNET_PREFIX = b"v1:"


class SpeakerStoreUnconfigured(RuntimeError):
    """No encryption key (SPEAKERS_ENCRYPTION_KEY), or the cryptography package is missing."""


class TooManySamples(ValueError):
    """The person already has the maximum number of samples (SPEAKERS_MAX_SAMPLES)."""


class SampleInfo(BaseModel):
    id: str
    kind: str
    speech_seconds: float
    model: str
    created_at: str


class Speaker(BaseModel):
    id: str
    external_id: str | None
    name: str
    samples: list[SampleInfo]
    consent_version: str
    consent_at: str
    created_at: str
    updated_at: str
    # No sample made with the current embedding model: the enrollment is not used until redone.
    stale: bool = False


def vector_to_blob(v: Vector) -> bytes:
    """float32 little-endian."""
    values = array("f", (float(x) for x in v))
    if sys.byteorder != "little":
        values.byteswap()
    return values.tobytes()


def blob_to_vector(blob: bytes) -> list[float]:
    values = array("f")
    values.frombytes(blob)
    if sys.byteorder != "little":
        values.byteswap()
    return values.tolist()


def _fernet(key: str):
    try:
        from cryptography.fernet import Fernet
    except ImportError as e:
        raise SpeakerStoreUnconfigured("SPEAKERS_ENCRYPTION_KEY is set but 'cryptography' is not installed") from e
    try:
        return Fernet(key.encode() if isinstance(key, str) else key)
    except (ValueError, TypeError) as e:
        raise SpeakerStoreUnconfigured("SPEAKERS_ENCRYPTION_KEY is not a valid Fernet key") from e


def encode_vector(v: Vector, key: str | None) -> bytes:
    """The stored BLOB: v1 (encrypted) with a key, v0 (clear) without."""
    raw = vector_to_blob(v)
    if key:
        return FERNET_PREFIX + _fernet(key).encrypt(raw)
    return PLAIN_PREFIX + raw


def decode_vector(blob: bytes, key: str | None) -> list[float]:
    blob = bytes(blob)
    if blob.startswith(PLAIN_PREFIX):
        return blob_to_vector(blob[len(PLAIN_PREFIX) :])
    if blob.startswith(FERNET_PREFIX):
        if not key:
            raise SpeakerStoreUnconfigured("an encrypted voice vector needs SPEAKERS_ENCRYPTION_KEY")
        return blob_to_vector(_fernet(key).decrypt(blob[len(FERNET_PREFIX) :]))
    raise ValueError("unknown voice vector format")


class SpeakerStore:
    def __init__(
        self,
        path: str,
        model: str = MODEL_ID,
        max_samples: int = 3,
        *,
        encryption_key: str | None = None,
        allow_plaintext: bool = False,
    ):
        """
        model: current embedding model (samples of other models are stale); max_samples: per person.
        encryption_key: Fernet key of the vectors (SPEAKERS_ENCRYPTION_KEY). allow_plaintext: store v0
        vectors when there is no key; for the tests only.
        """
        self.path = path
        self.model = model
        self.max_samples = max_samples
        self._key = encryption_key or None
        self.allow_plaintext = allow_plaintext
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA secure_delete = ON")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    # ------------------------------------------------------------ writes

    def upsert_speaker(self, external_id: str | None, name: str, consent_version: str, consent_at: str) -> Speaker:
        """
        Creates the person, or updates name and consent of the one with this
        external_id. Without external_id a new person is always created.
        """
        now = utcnow()
        with self._lock:
            row = self._row_by_external_id(external_id) if external_id else None
            if row:
                speaker_id = row["id"]
                self._conn.execute(
                    "UPDATE speakers SET name = ?, consent_version = ?, consent_at = ?, updated_at = ? WHERE id = ?",
                    [name, consent_version, consent_at, now, speaker_id],
                )
                self._log(
                    "renew_consent",
                    speaker_id,
                    external_id,
                    {"consent_version": consent_version, "previous_version": row["consent_version"]},
                )
            else:
                speaker_id = uuid.uuid4().hex
                self._conn.execute(
                    "INSERT INTO speakers (id, external_id, name, consent_version, consent_at, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [speaker_id, external_id, name, consent_version, consent_at, now, now],
                )
                self._log("enroll", speaker_id, external_id, {"consent_version": consent_version})
            self._conn.commit()
            return self.get(speaker_id)

    def add_sample(
        self, speaker_id: str, embedding: Vector, speech_seconds: float, kind: str, model: str | None = None
    ) -> SampleInfo:
        if kind not in KINDS:
            raise ValueError(f"unknown sample kind '{kind}'")
        self.check_writable()
        model = model or self.model
        vector = normalize(embedding)
        if not vector:
            raise ValueError("empty embedding")
        blob = encode_vector(vector, self._key)
        now = utcnow()
        sample_id = uuid.uuid4().hex
        with self._lock:
            row = self._conn.execute("SELECT external_id FROM speakers WHERE id = ?", [speaker_id]).fetchone()
            if row is None:
                raise KeyError(speaker_id)
            count = self._conn.execute(
                "SELECT COUNT(*) FROM speaker_samples WHERE speaker_id = ?", [speaker_id]
            ).fetchone()[0]
            if count >= self.max_samples:
                raise TooManySamples(f"speaker already has {count} samples (max {self.max_samples})")
            self._conn.execute(
                "INSERT INTO speaker_samples (id, speaker_id, kind, embedding, dim, model, speech_seconds, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [sample_id, speaker_id, kind, blob, len(vector), model, float(speech_seconds), now],
            )
            self._conn.execute("UPDATE speakers SET updated_at = ? WHERE id = ?", [now, speaker_id])
            self._log("add_sample", speaker_id, row["external_id"], {"sample_id": sample_id, "kind": kind})
            self._conn.commit()
        return SampleInfo(id=sample_id, kind=kind, speech_seconds=float(speech_seconds), model=model, created_at=now)

    def check_writable(self) -> None:
        """SpeakerStoreUnconfigured when samples cannot be stored: no key (and plaintext not allowed)."""
        if not self._key and not self.allow_plaintext:
            raise SpeakerStoreUnconfigured("set SPEAKERS_ENCRYPTION_KEY before storing voice samples")

    def reencrypt_plaintext(self) -> int:
        """Migration: rewrites every v0 (clear) vector as v1 with the store's key. Returns how many changed."""
        if not self._key:
            raise SpeakerStoreUnconfigured("set SPEAKERS_ENCRYPTION_KEY to encrypt the stored vectors")
        changed = 0
        with self._lock:
            rows = self._conn.execute("SELECT id, embedding FROM speaker_samples").fetchall()
            for r in rows:
                blob = bytes(r["embedding"])
                if not blob.startswith(PLAIN_PREFIX):
                    continue
                vector = blob_to_vector(blob[len(PLAIN_PREFIX) :])
                self._conn.execute(
                    "UPDATE speaker_samples SET embedding = ? WHERE id = ?", [encode_vector(vector, self._key), r["id"]]
                )
                changed += 1
            self._conn.commit()
        return changed

    def replace_samples(self, speaker_id: str) -> None:
        """Deletes every sample of the person (re-enrollment); the person stays."""
        with self._lock:
            row = self._conn.execute("SELECT external_id FROM speakers WHERE id = ?", [speaker_id]).fetchone()
            if row is None:
                raise KeyError(speaker_id)
            self._conn.execute("DELETE FROM speaker_samples WHERE speaker_id = ?", [speaker_id])
            self._conn.execute("UPDATE speakers SET updated_at = ? WHERE id = ?", [utcnow(), speaker_id])
            self._log("replace", speaker_id, row["external_id"], {})
            self._conn.commit()

    def delete(self, speaker_id: str) -> bool:
        """Deletes the person and, by cascade, the samples. The removal is kept in consent_log."""
        with self._lock:
            row = self._conn.execute("SELECT external_id FROM speakers WHERE id = ?", [speaker_id]).fetchone()
            if row is None:
                return False
            self._conn.execute("DELETE FROM speakers WHERE id = ?", [speaker_id])
            self._log("delete", speaker_id, row["external_id"], {})
            self._conn.commit()
        return True

    def delete_sample(self, speaker_id: str, sample_id: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT external_id FROM speakers WHERE id = ?", [speaker_id]).fetchone()
            cursor = self._conn.execute(
                "DELETE FROM speaker_samples WHERE id = ? AND speaker_id = ?", [sample_id, speaker_id]
            )
            if cursor.rowcount == 0:
                self._conn.rollback()
                return False
            self._log("delete_sample", speaker_id, row["external_id"] if row else None, {"sample_id": sample_id})
            self._conn.commit()
        return True

    def log(self, action: str, speaker_id: str, external_id: str | None, detail: dict) -> None:
        with self._lock:
            self._log(action, speaker_id, external_id, detail)
            self._conn.commit()

    def _log(self, action: str, speaker_id: str, external_id: str | None, detail: dict) -> None:
        self._conn.execute(
            "INSERT INTO consent_log (at, action, speaker_id, external_id, detail) VALUES (?, ?, ?, ?, ?)",
            [utcnow(), action, speaker_id, external_id, json.dumps(detail, ensure_ascii=False)],
        )

    # ------------------------------------------------------------- reads

    def _row_by_external_id(self, external_id: str):
        return self._conn.execute("SELECT * FROM speakers WHERE external_id = ?", [external_id]).fetchone()

    def _speaker(self, row: sqlite3.Row) -> Speaker:
        samples = [
            SampleInfo(**dict(s))
            for s in self._conn.execute(
                "SELECT id, kind, speech_seconds, model, created_at FROM speaker_samples "
                "WHERE speaker_id = ? ORDER BY created_at, rowid",
                [row["id"]],
            )
        ]
        return Speaker(
            **dict(row), samples=samples, stale=bool(samples) and all(s.model != self.model for s in samples)
        )

    def get(self, speaker_id: str) -> Speaker | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM speakers WHERE id = ?", [speaker_id]).fetchone()
            return self._speaker(row) if row else None

    def by_external_id(self, external_id: str) -> Speaker | None:
        with self._lock:
            row = self._row_by_external_id(external_id)
            return self._speaker(row) if row else None

    def mean_vector(self, speaker_id: str) -> list[float] | None:
        """Mean of the person's samples of the current model (what the identification compares with), or None."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT embedding FROM speaker_samples WHERE speaker_id = ? AND model = ?", [speaker_id, self.model]
            ).fetchall()
        if not rows:
            return None
        return mean_embedding([decode_vector(r["embedding"], self._key) for r in rows])

    def candidates(self, external_ids: list[str], names: list[str]) -> list[Candidate]:
        """
        Enrolled voices of a meeting's participants: the people with one of the
        external_ids, plus the people without external_id whose name is in names
        (demo and test enrollments). Reference vector = mean of the samples of
        the current model; samples of another model are ignored.
        """
        return self.select_candidates(external_ids, names)[0]

    def select_candidates(
        self, external_ids: list[str], names: list[str], min_total_s: float = 0.0
    ) -> tuple[list[Candidate], list[str]]:
        """
        (candidates, too_short): like candidates(), leaving out the people whose
        samples of the current model add up to less than min_total_s seconds of
        speech (SPEAKERS_MIN_TOTAL_S); their names come back in too_short.
        """
        ids = [e for e in external_ids if e]
        conditions, args = [], []
        if ids:
            conditions.append(f"s.external_id IN ({', '.join('?' for _ in ids)})")
            args += ids
        if names:
            conditions.append(f"(s.external_id IS NULL AND s.name IN ({', '.join('?' for _ in names)}))")
            args += list(names)
        if not conditions:
            return [], []
        query = (
            "SELECT s.id, s.name, s.external_id, p.id AS sample_id, p.embedding, p.speech_seconds "
            "FROM speakers s JOIN speaker_samples p ON p.speaker_id = s.id "
            f"WHERE p.model = ? AND ({' OR '.join(conditions)}) ORDER BY s.created_at, s.rowid, p.created_at, p.rowid"
        )
        with self._lock:
            rows = self._conn.execute(query, [self.model, *args]).fetchall()
        grouped: dict[str, tuple[sqlite3.Row, list[sqlite3.Row]]] = {}
        for r in rows:
            grouped.setdefault(r["id"], (r, []))[1].append(r)
        found, too_short = [], []
        for r, samples in grouped.values():
            if sum(float(s["speech_seconds"]) for s in samples) < min_total_s:
                too_short.append(r["name"])
                continue
            found.append(
                Candidate(
                    speaker_id=r["id"],
                    name=r["name"],
                    external_id=r["external_id"],
                    embedding=mean_embedding([decode_vector(s["embedding"], self._key) for s in samples]),
                    sample_ids=tuple(s["sample_id"] for s in samples),
                )
            )
        return found, too_short

    def consent_log(self, speaker_id: str | None = None) -> list[dict]:
        query, args = "SELECT * FROM consent_log", []
        if speaker_id:
            query, args = query + " WHERE speaker_id = ?", [speaker_id]
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY id", args).fetchall()
        return [{**dict(r), "detail": json.loads(r["detail"]) if r["detail"] else {}} for r in rows]

    # Defined last: inside the class body the name 'list' is this method from here on.
    def list(self, external_ids: list[str] | None = None, limit: int = 100) -> list[Speaker]:
        query, args = "SELECT * FROM speakers", []
        if external_ids is not None:
            query += f" WHERE external_id IN ({', '.join('?' for _ in external_ids)})"
            args += list(external_ids)
        query += " ORDER BY created_at, rowid LIMIT ?"
        args.append(limit)
        with self._lock:
            return [self._speaker(r) for r in self._conn.execute(query, args).fetchall()]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
