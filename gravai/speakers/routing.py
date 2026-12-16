"""
Decides how the speakers of a meeting are labeled (PARTE2.md, section 3.5).

  teams  : one track per Teams account (VAD slicing), labeled with the account's name;
  voice  : one mixed track, diarization + voice enrollment (shared account or uploaded audio);
  hybrid : teams for the individual accounts, voice inside the tracks of shared accounts.

The client declares who shares an account (people[].account); nothing tries to
guess it from the audio. people are dicts {"name", "external_id", "account"};
account None means the person has their own account, matched by name.
"""

import re
import unicodedata
from typing import Literal

SpeakerMode = Literal["auto", "teams", "voice", "hybrid"]
MODES = ("teams", "voice", "hybrid")

# Warnings that end up in result.speaker_warnings
POSSIBLE_SHARED_ACCOUNT = "possible_shared_account"
SHARED_ACCOUNT_NOT_FOUND = "shared_account_not_found"

# Suffixes Teams adds to display names
_SUFFIX = re.compile(r"\s*\((convidad[oa]|guest|extern[oa]|external|unverified|não verificad[oa])\)\s*$", re.IGNORECASE)


def normalize_account(name: str) -> str:
    """Lowercase, no accents, no "(Convidado)"/"(Guest)"/"(Externo)" suffix, single spaces."""
    text = " ".join(str(name or "").split())
    while True:
        stripped = _SUFFIX.sub("", text)
        if stripped == text:
            break
        text = stripped
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return " ".join(text.lower().split())


def account_key(person: dict) -> str:
    """The account a person speaks from: the declared one, else their own (by name)."""
    return normalize_account(person.get("account") or person.get("name") or "")


def shared_accounts(people: list[dict]) -> dict[str, list[dict]]:
    """Normalized account -> people, only for accounts declared by two or more people."""
    groups: dict[str, list[dict]] = {}
    for person in people:
        if person.get("account"):
            groups.setdefault(normalize_account(person["account"]), []).append(person)
    return {account: members for account, members in groups.items() if len(members) >= 2}


def identifies_voices(requested: str | None, people: list[dict]) -> bool:
    """
    Whether an already transcribed recording needs the voices told apart:
    voice or hybrid asked, or (auto) someone declared a shared account.
    """
    requested = requested or "auto"
    if requested in ("voice", "hybrid"):
        return True
    return requested == "auto" and bool(shared_accounts(people))


def resolve_mode(
    requested: SpeakerMode, kind: str, people: list[dict], track_names: list[str]
) -> tuple[str, list[str]]:
    """
    (mode, warnings). requested other than "auto" wins. In "auto": uploaded audio
    (kind "from_audio") is voice; no shared account is teams; everyone in a
    single shared account is voice; shared and individual accounts mixed is
    hybrid. A declared shared account that matches no track falls back to voice
    on the mixed track. track_names: display names of the tracks that spoke.
    """
    warnings: list[str] = []
    shared = shared_accounts(people)
    if requested in MODES:
        mode = requested
    elif kind == "from_audio":
        mode = "voice"
    elif not shared:
        mode = "teams"
    elif len(shared) == 1 and len(next(iter(shared.values()))) == len(people):
        mode = "voice"
    else:
        mode = "hybrid"

    if mode == "hybrid":
        tracks = {normalize_account(n) for n in track_names}
        if not tracks or any(account not in tracks for account in shared):
            mode = "voice"
            warnings.append(SHARED_ACCOUNT_NOT_FOUND)
    if mode == "teams" and track_names and len(people) > len(track_names):
        warnings.append(POSSIBLE_SHARED_ACCOUNT)
    return mode, warnings


def match_tracks(people: list[dict], session_tracks: dict[str, str]) -> dict[str, str]:
    """track_id -> normalized account, for the tracks whose display name matches someone's account."""
    accounts = {account_key(p) for p in people}
    matched = {}
    for track_id, display_name in session_tracks.items():
        key = normalize_account(display_name)
        if key in accounts:
            matched[track_id] = key
    return matched
