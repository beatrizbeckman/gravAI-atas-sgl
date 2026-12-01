"""Small helpers shared by the recorder, the API and the jobs."""

import json
from urllib.parse import urlparse

TEAMS_DOMAINS = ("teams.live.com", "teams.microsoft.com")


def is_teams_meeting_url(url: str) -> bool:
    return any(domain in url for domain in TEAMS_DOMAINS)


def _meeting_origin(meeting_url: str) -> str:
    parsed = urlparse(meeting_url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _load_text(path: str) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def _write_vad_timeline(path: str, meta: dict, events: list[dict]) -> None:
    payload = {"meta": meta, "events": events}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


# Texts Teams shows when nobody else is in the call (English UI of the headless browser, Portuguese too).
ALONE_TEXTS = (
    "waiting for others to join",
    "you're the only one here",
    "you are the only one here",
    "aguardando outras pessoas",
    "você é o único",
    "você é a única",
)
EMPTY_MEETING_GRACE_SECONDS = 900


class AloneWatcher:
    """
    Decides when the bot should leave because it is alone in the call. People
    often just leave instead of ending the meeting for everyone; without this the
    bot would record silence (which whisper fills with invented text) until
    MAX_RECORDING_SECONDS. Before anyone else has been seen, the bot waits at
    least EMPTY_MEETING_GRACE_SECONDS, so it does not leave a meeting that has
    not started yet.
    """

    def __init__(self, alone_seconds: int, empty_grace_seconds: int = EMPTY_MEETING_GRACE_SECONDS):
        self.alone_seconds = alone_seconds
        self.empty_grace_seconds = empty_grace_seconds
        self.seen_others = False
        self.alone_since: float | None = None

    def update(self, alone: bool, now: float) -> bool:
        """Feeds one observation; True when it is time to leave."""
        if self.alone_seconds <= 0:
            return False
        if not alone:
            self.seen_others = True
            self.alone_since = None
            return False
        if self.alone_since is None:
            self.alone_since = now
        limit = self.alone_seconds if self.seen_others else max(self.alone_seconds, self.empty_grace_seconds)
        return now - self.alone_since >= limit


def page_says_alone(page_text: str) -> bool:
    text = page_text.lower().replace("’", "'")
    return any(phrase in text for phrase in ALONE_TEXTS)


# Texts Teams shows while the bot waits in the lobby (English UI of the headless browser, Portuguese too).
LOBBY_TEXTS = (
    "let you in",
    "know you're waiting",
    "permitir sua entrada",
    "permitirá sua entrada",
    "aguardando para ser admitido",
)
# Without a sign of the meeting stage (participant tiles, leave button), the lobby text must stay
# away this long before the bot counts as admitted: right after "Join now" Teams shows
# "Connecting..." screens that are neither the lobby nor the meeting.
ADMITTED_WITHOUT_STAGE_SECONDS = 30


def page_says_lobby(page_text: str) -> bool:
    text = page_text.lower().replace("’", "'")
    return any(phrase in text for phrase in LOBBY_TEXTS)


class NotAdmitted(Exception):
    """
    The bot never got inside the meeting. reason: "rejected" (someone denied it or the
    meeting ended while it waited), "lobby_timeout" (nobody let it in within
    LOBBY_TIMEOUT_SECONDS) or "cancelled" (the API asked it to leave while in the lobby).
    """

    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


class JoinFailed(Exception):
    """The bot could not open the meeting page or the join form (bad link, Teams down)."""


class AdmissionWatcher:
    """
    Decides when the bot, after clicking "Join now", is inside the meeting, and when it has
    waited too long in the lobby. Fed every few seconds with what the page shows.
    """

    def __init__(self, lobby_timeout_seconds: int, without_stage_seconds: int = ADMITTED_WITHOUT_STAGE_SECONDS):
        self.lobby_timeout_seconds = lobby_timeout_seconds
        self.without_stage_seconds = without_stage_seconds
        self.started: float | None = None
        self.out_of_lobby_since: float | None = None

    def update(self, in_lobby: bool, on_stage: bool, now: float) -> str | None:
        """'admitted', 'lobby_timeout' or None (keep waiting)."""
        if self.started is None:
            self.started = now
        if in_lobby:
            self.out_of_lobby_since = None
            if self.lobby_timeout_seconds > 0 and now - self.started >= self.lobby_timeout_seconds:
                return "lobby_timeout"
            return None
        if on_stage:
            return "admitted"
        if self.out_of_lobby_since is None:
            self.out_of_lobby_since = now
        if now - self.out_of_lobby_since >= self.without_stage_seconds:
            return "admitted"
        if self.lobby_timeout_seconds > 0 and now - self.started >= self.lobby_timeout_seconds:
            return "lobby_timeout"
        return None
