"""
Orchestrates one minutes generation from start to end:

    template + header + utterances
        -> split transcript into parts that fit the LLM context
        -> one LLM call per part (with retries when the reply is unusable)
        -> merge call when there was more than one part
        -> .docx

This is what the jobs (and the CLI below) call. It knows nothing about HTTP.
Failures are raised as MinutesError with one of the error codes of the API
contract (docs/API_MINUTES.md, section 4.1).
"""

import argparse
import json
import os
import re
import sys
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field

import requests

from gravai.config import Settings
from gravai.minutes import llm
from gravai.minutes.custom_template import CustomSpec, build_custom_template
from gravai.minutes.docx_writer import write_minutes
from gravai.minutes.prompt_builder import (
    DEFAULT_MAX_CHARS,
    ResponseValidationError,
    build_merge_prompt,
    build_system_prompt,
    build_user_prompt,
    merge_parts_text,
    parse_response,
    split_transcript,
)
from gravai.minutes.templates import MinutesTemplate, load_template
from gravai.models import Utterance

ASSETS_DIR = os.path.join(os.path.dirname(__file__), "assets")
LLM_RETRIES = 2  # extra attempts per prompt after the first one

# (system, user) -> reply text, or a reply object with .content and .usage (llm.ChatReply).
LLMCallable = Callable[[str, str], "str | llm.ChatReply"]
ProgressCallback = Callable[[str], None]

# Rough size of a token in Portuguese text, used only when the provider reports no usage.
CHARS_PER_TOKEN = 4


@dataclass
class LLMUsage:
    """
    Tokens one minutes generation spent, summed over all its LLM calls (one per
    transcript part, plus the merge call, plus retries). What a provider plan is
    sized by: total tokens per meeting, and the largest input of a single call,
    which has to fit the per-minute token limit of the plan (Groq compares the
    input of each request with it; the output only uses up the minute's budget).
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    # Part of completion_tokens the model spent thinking (gpt-oss); billed as output.
    reasoning_tokens: int = 0
    largest_call_tokens: int = 0
    largest_prompt_tokens: int = 0
    # True when at least one call had no usage from the provider and was estimated from characters.
    estimated: bool = False
    calls: list[dict] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def add(self, system: str, user: str, reply: "str | llm.ChatReply") -> str:
        """Counts one call and returns its text."""
        content = reply if isinstance(reply, str) else reply.content
        usage = {} if isinstance(reply, str) else (reply.usage or {})
        prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
        estimated = prompt is None or completion is None
        if estimated:
            prompt = (len(system) + len(user)) // CHARS_PER_TOKEN
            completion = len(content) // CHARS_PER_TOKEN
            self.estimated = True
        reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
        self.prompt_tokens += prompt
        self.completion_tokens += completion
        self.reasoning_tokens += reasoning
        self.largest_call_tokens = max(self.largest_call_tokens, prompt + completion)
        self.largest_prompt_tokens = max(self.largest_prompt_tokens, prompt)
        self.calls.append(
            {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "reasoning_tokens": reasoning,
                "seconds": None if isinstance(reply, str) else reply.seconds,
                "estimated": estimated,
            }
        )
        return content

    def summary(self) -> dict:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": self.total_tokens,
            "largest_call_tokens": self.largest_call_tokens,
            "largest_prompt_tokens": self.largest_prompt_tokens,
            "estimated": self.estimated,
            "calls": self.calls,
        }


def meeting_minutes(utterances: list[Utterance]) -> float:
    """How long the transcript lasts, in minutes (first speech to last)."""
    if not utterances:
        return 0.0
    return round((max(u.end for u in utterances) - min(u.start for u in utterances)) / 60, 1)


class MinutesError(Exception):
    """A generation failure with a stable code for the API (see contract 4.1)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class GenerationResult:
    template: MinutesTemplate
    header: dict
    participants: list[str]
    minutes: dict
    docx_path: str
    utterances: int
    parts: int
    llm_model: str
    generation_seconds: float
    llm_calls: int = 0
    retries: int = 0
    partials: list[dict] = field(default_factory=list, repr=False)
    usage: LLMUsage = field(default_factory=LLMUsage)
    # Size of the meeting, to relate tokens to meeting length.
    meeting_minutes: float = 0.0
    transcript_chars: int = 0


# ------------------------------------------------------------- resolution


def resolve_template(template_id: str, custom: CustomSpec | dict | None = None) -> MinutesTemplate:
    """Fixed templates come from the JSON files; 'custom' is built from the request spec."""
    if template_id == "custom":
        if custom is None:
            raise ValueError("template 'custom' needs the 'custom' object (instructions or sections)")
        spec = custom if isinstance(custom, CustomSpec) else CustomSpec.model_validate(custom)
        return build_custom_template(spec)
    if custom is not None:
        raise ValueError(f"'custom' is only accepted with template 'custom', not '{template_id}'")
    return load_template(template_id)


def missing_header_fields(template: MinutesTemplate, header: dict) -> list[str]:
    """Keys of required header fields that are absent or blank."""
    return [f.key for f in template.header if f.required and not str(header.get(f.key) or "").strip()]


def normalize_header(template: MinutesTemplate, header: dict) -> dict:
    """Keeps only the template's header keys, as stripped strings, applying defaults."""
    clean = {}
    for f in template.header:
        value = str(header.get(f.key) or "").strip()
        clean[f.key] = value or (f.default or "")
    return clean


def resolve_logo(template: MinutesTemplate) -> str | None:
    """minutes/assets/<logo>.(png|jpg|jpeg) when the template names a logo and the file exists."""
    if not template.logo:
        return None
    for ext in ("png", "jpg", "jpeg"):
        path = os.path.join(ASSETS_DIR, f"{template.logo}.{ext}")
        if os.path.isfile(path):
            return path
    return None


def suggest_filename(template_id: str, header: dict, when: time.struct_time | None = None) -> str:
    """ata_dell_2026-10-01_portal-de-suporte.docx"""
    date = time.strftime("%Y-%m-%d", when or time.localtime())
    project = _slug(str(header.get("projeto") or ""))
    return f"ata_{template_id}_{date}" + (f"_{project}" if project else "") + ".docx"


def _slug(text: str, max_len: int = 40) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:max_len].rstrip("-")


# ------------------------------------------------------------- generation


def prepare_utterances(utterances: list[Utterance | dict]) -> list[Utterance]:
    """Drops blank or invalid turns and sorts chronologically."""
    clean = []
    for u in utterances:
        u = u if isinstance(u, Utterance) else Utterance(**u)
        text = " ".join(u.text.split())
        if text and u.end > u.start and u.speaker.strip():
            clean.append(Utterance(speaker=u.speaker.strip(), start=u.start, end=u.end, text=text))
    clean.sort(key=lambda u: (u.start, u.end, u.speaker))
    return clean


def _name_words(name: str) -> list[str]:
    plain = unicodedata.normalize("NFD", name).encode("ascii", "ignore").decode().lower()
    return re.findall(r"[a-z]+", plain)


def with_institutions(participants: list[str], institutions: dict[str, str] | None) -> list[str]:
    """ "Ana Lima" -> "Ana Lima (UFCG)" for the participants that have an institution."""
    institutions = {k.strip(): v.strip() for k, v in (institutions or {}).items() if v and v.strip()}
    return [f"{p} ({institutions[p]})" if p in institutions else p for p in participants]


def full_participant_names(template: MinutesTemplate, minutes: dict, participants: list[str]) -> dict:
    """
    A table cell that is only part of one participant's name ("Clara") becomes the full name
    ("Ana Clara Lima"). Models often keep the name as it was spoken, which splits one person
    in two in the minutes. Cells with other text, or matching more than one participant, stay as they are.
    """
    known = [(p, set(_name_words(p))) for p in participants]

    def full(value):
        words = _name_words(value) if isinstance(value, str) else []
        if not words or len(words) > 3 or len(" ".join(words)) < len(value.strip()) - 2:
            return value
        matches = [p for p, parts in known if set(words) <= parts]
        return matches[0] if len(matches) == 1 else value

    for section in template.sections:
        if section.type == "table":
            for row in minutes.get(section.key) or []:
                for key, value in row.items():
                    row[key] = full(value)
    return minutes


def _stems(text: str) -> set[str]:
    """Content words cut to 5 letters, so "acompanhar" and "acompanhamento" match."""
    return {w[:5] for w in _name_words(text) if len(w) >= 4}


def drop_repeated_decisions(minutes: dict) -> dict:
    """
    Removes from "decisoes" a line that only repeats an action of "plano_acao" (almost all of the
    action's words are in it) or the meeting already in "proxima_reuniao". Models put task
    assignments and the follow-up meeting in both places even when told not to.
    """
    decisions = minutes.get("decisoes")
    if not isinstance(decisions, list):
        return minutes
    actions = [_stems(r.get("acao", "")) for r in minutes.get("plano_acao") or [] if isinstance(r, dict)]
    meeting = minutes.get("proxima_reuniao") if isinstance(minutes.get("proxima_reuniao"), dict) else {}
    # The follow-up meeting: a decision that is about a meeting and shares a word with its agenda.
    meeting_words = _stems(meeting.get("pauta", "")) if meeting.get("data") or meeting.get("horario") else set()

    def repeated(row) -> bool:
        words = _stems(row.get("decisao", "")) if isinstance(row, dict) else set()
        if any(a and len(a & words) >= 0.8 * len(a) for a in actions):
            return True
        return "reuni" in words and bool(meeting_words & words)

    kept = [row for row in decisions if not repeated(row)]
    if len(kept) < len(decisions):
        prefix = "".join(c for c in str(decisions[0].get("id", "")) if not c.isdigit()) if decisions else ""
        for i, row in enumerate(kept, 1):
            row["id"] = f"{prefix}{i}"  # D1, D2... without gaps
    minutes["decisoes"] = kept
    return minutes


def generate_minutes(
    template_id: str,
    header: dict,
    utterances: list[Utterance | dict],
    output_path: str,
    participants: list[str] | None = None,
    custom: CustomSpec | dict | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    retries: int = LLM_RETRIES,
    progress: ProgressCallback | None = None,
    call_llm: LLMCallable | None = None,
    institutions: dict[str, str] | None = None,
) -> GenerationResult:
    """
    Runs the whole pipeline and writes the .docx to output_path.

    - participants: when None, the distinct speakers of the transcript, sorted.
    - institutions: participant name -> institution, shown next to the name in the prompt and
      in the participants of the .docx ("Ana Lima (UFCG)").
    - progress: called with "generating" and "rendering" so a job can expose its stage.
    - call_llm: (system, user) -> reply text or llm.ChatReply; defaults to
      minutes.llm.generate_reply, whose token usage ends up in result.usage.
    Raises MinutesError(code) for expected failures and ValueError for bad input.
    """
    call_llm = call_llm or llm.generate_reply
    report = progress or (lambda stage: None)
    started = time.monotonic()

    template = resolve_template(template_id, custom)
    missing = missing_header_fields(template, header)
    if missing:
        raise ValueError(f"missing required header fields for template '{template.id}': {', '.join(missing)}")
    header = normalize_header(template, header)

    utterances = prepare_utterances(utterances)
    if not utterances:
        raise MinutesError("empty_transcript", "the transcript has no usable utterances")
    participants = (
        [p.strip() for p in participants if p.strip()] if participants else sorted({u.speaker for u in utterances})
    )
    listed = with_institutions(participants, institutions)

    report("generating")
    system = build_system_prompt(template)
    parts = split_transcript(utterances, max_chars)
    calls = _CallCounter(call_llm)

    partials = []
    for i, part in enumerate(parts, 1):
        user = build_user_prompt(template, part, header, listed, part=(i, len(parts)) if len(parts) > 1 else None)
        partials.append(_ask(template, system, user, calls, retries))
    if len(partials) > 1:
        minutes = _merge(template, system, partials, header, listed, max_chars, calls, retries)
    else:
        minutes = partials[0]
    minutes = drop_repeated_decisions(full_participant_names(template, minutes, participants))

    report("rendering")
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    try:
        write_minutes(template, header, listed, minutes, output_path, resolve_logo(template))
    except Exception as exc:
        raise MinutesError("internal", f"could not write the .docx: {exc}") from exc

    return GenerationResult(
        template=template,
        header=header,
        participants=participants,
        minutes=minutes,
        docx_path=output_path,
        utterances=len(utterances),
        parts=len(parts),
        llm_model=llm.model_name(),
        generation_seconds=round(time.monotonic() - started, 1),
        llm_calls=calls.count,
        retries=calls.retries,
        partials=partials if len(partials) > 1 else [],
        usage=calls.usage,
        meeting_minutes=meeting_minutes(utterances),
        transcript_chars=sum(len(u.text) for u in utterances),
    )


class _CallCounter:
    def __init__(self, call_llm: LLMCallable):
        self._call = call_llm
        self.count = 0
        self.retries = 0
        self.usage = LLMUsage()

    def __call__(self, system: str, user: str) -> str:
        self.count += 1
        try:
            return self.usage.add(system, user, self._call(system, user))
        except (requests.RequestException, RuntimeError) as exc:
            # llm.py turns connection/404/empty replies into RuntimeError; timeouts arrive as requests exceptions.
            raise MinutesError("llm_unreachable", str(exc)) from exc


def _merge(
    template: MinutesTemplate,
    system: str,
    partials: list[dict],
    header: dict,
    participants: list[str],
    max_chars: int,
    call: _CallCounter,
    retries: int,
) -> dict:
    """
    Merges the partial minutes into one, in steps when they do not fit in one request.

    Sending every partial JSON at once can exceed the provider's tokens-per-minute
    limit (5 parts of a 43 min meeting needed ~9,300 tokens on the Groq free plan,
    which allows 8,000). Each step takes as many consecutive JSONs as fit in
    max_chars (the same budget as a transcript part; at least two), merges them
    and puts the result back at the front, so the chronological order and the
    "later part wins" rule still hold. With everything fitting, it is one call,
    as before.
    """
    items = list(partials)
    labels = [f"Parte {i}" for i in range(1, len(partials) + 1)]
    covered = [(i, i) for i in range(1, len(partials) + 1)]
    while len(items) > 1:
        take = 2
        while take < len(items) and len(merge_parts_text(items[: take + 1], labels[: take + 1])) <= max_chars:
            take += 1
        final = take == len(items)
        prompt = build_merge_prompt(template, items[:take], header, participants, labels[:take], final=final)
        merged = _ask(template, system, prompt, call, retries)
        first, last = covered[0][0], covered[take - 1][1]
        items = [merged, *items[take:]]
        covered = [(first, last), *covered[take:]]
        labels = [f"Partes {first} a {last}", *labels[take:]]
    return items[0]


def _ask(template: MinutesTemplate, system: str, user: str, call: _CallCounter, retries: int) -> dict:
    """
    One prompt -> parsed minutes. When the reply is not usable (bad JSON, empty
    required section) the prompt is sent again with the problems appended, so a
    deterministic model (temperature 0) does not simply repeat the same answer.
    """
    prompt = user
    last: ResponseValidationError | None = None
    for _attempt in range(1 + retries):
        raw = call(system, prompt)
        try:
            return parse_response(template, raw)
        except ResponseValidationError as exc:
            last = exc
            call.retries += 1
            prompt = (
                f"{user}\n\nA resposta anterior foi rejeitada: {exc}. "
                "Responda novamente com um único objeto JSON válido, com todas as chaves do formato, "
                "preenchendo as seções obrigatórias com o que há na transcrição."
            )
    call.retries -= 1  # the last failure is not a retry, it is the final outcome
    raise MinutesError("llm_invalid_response", f"model reply unusable after {1 + retries} attempts: {last}")


# -------------------------------------------------------------------- CLI

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Generate a .docx from a fixture (template, header, utterances) through the configured LLM"
    )
    parser.add_argument(
        "transcript", help="JSON with template, header and utterances, e.g. datasets/reunioes/ES2004a/transcricao.json"
    )
    parser.add_argument("-o", "--output", help="output .docx (default: ata_<template>_<date>_<projeto>.docx)")
    parser.add_argument(
        "--max-chars",
        type=int,
        default=None,
        help=f"transcript characters per LLM request before splitting (default: LLM_MAX_CHARS in .env, {DEFAULT_MAX_CHARS})",
    )
    parser.add_argument("--json", action="store_true", help="also print the minutes JSON")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    with open(args.transcript, encoding="utf-8") as f:
        fixture = json.load(f)
    output = args.output or suggest_filename(fixture["template"], fixture["header"])

    try:
        result = generate_minutes(
            fixture["template"],
            fixture["header"],
            fixture["utterances"],
            output,
            participants=fixture.get("participants"),
            custom=fixture.get("custom"),
            max_chars=args.max_chars or Settings().LLM_MAX_CHARS,
            progress=lambda stage: print(f"[{stage}]", file=sys.stderr),
        )
    except MinutesError as exc:
        print(f"error ({exc.code}): {exc.message}", file=sys.stderr)
        sys.exit(1)

    print(
        f"{result.docx_path}  ({result.utterances} utterances, {result.parts} part(s), {result.llm_calls} LLM call(s), "
        f"{result.retries} retry(ies), {result.generation_seconds}s, model {result.llm_model})"
    )
    from gravai.minutes.usage_log import log_generation  # here: usage_log imports this module

    log_generation(result, kind="cli")
    if args.json:
        print(json.dumps(result.minutes, ensure_ascii=False, indent=2))
