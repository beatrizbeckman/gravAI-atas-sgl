# GravAI · Automatically generated meeting minutes

GravAI joins a Microsoft Teams meeting as a participant, records each person's audio, transcribes it with Whisper and uses a large language model (LLM) to write the **meeting minutes** as a Word (`.docx`) or PDF document, following the chosen minutes template.

This repository is **Part 1 of an undergraduate thesis (TCC)** (Computer Science, UFCG, LaCInA Laboratory): minutes generation on top of GravAI and integration with **SGL**, the laboratory's project management system. In SGL, each project's **Reuniões** (Meetings) tab sends the bot to the meeting and shows the minutes once they are ready.

---

## Contents

1. [The problem](#1-the-problem)
2. [What the system does](#2-what-the-system-does)
3. [How it works](#3-how-it-works)
4. [Repository layout](#4-repository-layout)
5. [Running it](#5-running-it)
6. [Configuration](#6-configuration)
7. [API](#7-api)
8. [Minutes templates](#8-minutes-templates)
9. [SGL integration](#9-sgl-integration)
10. [Tests and code quality](#10-tests-and-code-quality)
11. [Experiments and evaluation](#11-experiments-and-evaluation)
12. [Known limitations](#12-known-limitations)
13. [Future work](#13-future-work)
14. [Authorship and license](#14-authorship-and-license)

---

## 1. The problem

Writing minutes is a manual, time-consuming and often postponed task: someone has to take notes during the meeting or listen to the recording afterwards. In the lab, project meetings (with partner companies, with professors, and dailies) follow different minutes templates, and each one has to record decisions, tasks with an owner and a deadline, and the next meeting.

The goal is to automate that path, from the meeting link to a document ready for review, while keeping the recording and the transcript on the lab's own server.

## 2. What the system does

- **Recording bot for Teams.** Joins through the meeting link, waits to be admitted from the lobby and records audio separated by participant. Leaves on its own when the meeting ends, when it is left alone in the call, or when someone asks it to stop.
- **Transcription** of each participant with Whisper (`whisper.cpp`), already labeled with the speaker's name.
- **LLM-written minutes**, in three lab templates (company, professors, daily) or in a **custom template**:
  - described in free text ("I want the decisions and the tasks with owner and deadline");
  - built section by section;
  - or from the person's **own Word file**, which is filled in while keeping its original formatting.
- **Final document** in `.docx` and PDF, with headings in Portuguese and English.
- **Long meetings.** The transcript is split into chunks, each chunk becomes partial minutes, and the partials are consolidated.
- **Several meetings at once**: up to `MAX_CONCURRENT_RECORDINGS` recordings in parallel, with transcription and generation one at a time.
- **Asynchronous HTTP API.** The client creates a *job*, follows its stage and downloads the result, with an optional completion *webhook*.
- **Switching the LLM without restarting.** An administrator chooses provider, model, key and price through a protected route. Each set of minutes records the tokens used and the estimated cost.
- **Demo pages** served by the API itself: `/demo` (generate minutes from a transcript), `/demo/sgl` (SGL's Reuniões tab, with the participation step, voice badges, "Enviar gravação" and "Quem falou") and `/demo/voz` (voice enrollment in the browser).

## 3. How it works

```
 Teams link
      │
      ▼
 gravai/recording/        bot (headless Chromium) joins the meeting and records
      │                   the call audio + a timeline of who is speaking
      ▼
 gravai/slicing/          cuts one .wav per participant
      │
      ▼
 gravai/transcription/    Whisper transcribes each participant
      │
      ▼
 gravai/minutes/          merges the utterances in order → prompt → LLM → validates the JSON
      │                   → consolidates the chunks → .docx / PDF
      ▼
 ata_<template>_<date>_<project>.docx

 gravai/jobs/   runs all of this in the background (SQLite queue)
 gravai/api/    exposes the queue over HTTP: POST creates the job, GET follows and downloads it
```

Key design points:

- **Three entry points.** Whoever already has the transcript does not need to record (`from-transcript`). Whoever already recorded does not need to record again (`from-recording`). The SGL tab uses the full flow (`record-and-generate`).
- **A minutes template is a JSON file, not code.** The same JSON defines the prompt sent to the LLM and the Word layout. Creating or adjusting a template requires no Python changes.
- **The LLM only writes the content.** Date, time, project and participants come from the request and the recording, never from the model, so it cannot make them up. Numbering of decisions and actions (D1, A1…) is also done by the code.
- **Validated output.** The LLM answers in JSON and the system checks the format and the required sections. When the answer is invalid, it asks again, explaining the error. The code also fixes recurring mistakes, such as incomplete names and decisions repeated in the action plan.
- **Interchangeable LLM provider.** Any OpenAI-compatible API (Groq, OpenAI, Gemini, DeepInfra, OpenRouter), local Ollama, or `fake`, which produces sample text so everything runs without an LLM.
- **Asynchronous, persistent work.** Recording takes the whole meeting, so no request stays open waiting. Jobs are stored in SQLite and survive API restarts.

Stages a job goes through: `recording` → `waiting` → `transcribing` → `normalizing` → `generating` → `rendering` → `done` (or `failed`, with an error code).

## 4. Repository layout

| Path | Contents |
|---|---|
| `gravai/recording/` | Teams bot (Playwright), WebSocket audio capture and active-speaker detection |
| `gravai/slicing/` | Per-participant audio slicing |
| `gravai/transcription/` | Whisper server client |
| `gravai/minutes/` | Minutes generation: templates, prompt, LLM, validation, Word and PDF |
| `gravai/minutes/templates/` | Minutes templates in JSON (`dell`, `professores`, `daily`, `custom`) |
| `gravai/jobs/` | SQLite job queue, *worker* and executors for each job type |
| `gravai/api/` | FastAPI application, `/minutes/*` routes, access key and demo pages (`static/`) |
| `gravai/legacy/` | Code from the original GravAI that is not part of the minutes (debate analysis) |
| `gravai/config.py` | Environment variable loading |
| `datasets/` | Meetings used in tests and experiments (AMI meetings translated to pt-BR and real lab meetings) |
| `experiments/` | LLM comparison script and price table |
| `tests/` | Automated tests (pytest) |
| `docker/` | Docker images and Compose files (API + Whisper) |

## 5. Running it

### 5.1 Requirements

- [Git](https://git-scm.com/downloads) and [uv](https://docs.astral.sh/uv/). uv installs Python 3.12 by itself.
- To record meetings: [Docker](https://www.docker.com/) (for Whisper) and Playwright's Chromium.
- For real minutes: an API key from an LLM provider. The free [Groq](https://console.groq.com/keys) key works with the default configuration.

```bash
winget install astral-sh.uv                        # Windows
curl -LsSf https://astral.sh/uv/install.sh | sh    # Linux / macOS
```

### 5.2 Installation

```bash
git clone https://github.com/beatrizbeckman/gravAI-atas-sgl.git
cd gravAI-atas-sgl
cp .env.example .env          # PowerShell: Copy-Item .env.example .env
uv sync                       # creates .venv from uv.lock
```

In `.env`, choose the LLM:

- `LLM_PROVIDER=fake` uses no LLM; the minutes come out with sample text. Enough to see the whole flow.
- `LLM_PROVIDER=openai_compatible` with `LLM_API_KEY` set generates real minutes.

### 5.3 Minutes from a transcript (no Teams, no Whisper)

```bash
uv run fastapi dev gravai/api/app.py       # or: make run-api
```

Open <http://localhost:8000/demo>:

1. Choose the minutes template.
2. Fill in the header.
3. Click one of the dataset examples or paste a transcript (`[00:12] Ana: Bom dia, vamos começar.`).
4. Click **Gerar ata** (Generate minutes) and follow the progress.
5. Download the Word file or the PDF.

Interactive route documentation is at <http://localhost:8000/docs>.

> On Windows, if you see `UnicodeEncodeError: 'charmap'`, run `$env:PYTHONUTF8 = "1"` in the same terminal and start again.

### 5.4 Recording a Teams meeting

1. Install the bot's Chromium (once):
   ```bash
   uv run playwright install chromium
   uv run playwright install-deps chromium     # Linux only
   ```
2. Start Whisper in Docker. The first build downloads the model and takes a while.
   ```bash
   docker compose --env-file .env -f docker/docker-compose-whisper.yaml up -d --build whisper
   ```
   On a laptop, use `WHISPER_MODEL=large-v3-turbo`, which uses about half the memory of `large-v3`, and give Docker at least 5 GB of RAM.
3. Start the API (section 5.3) and open <http://localhost:8000/demo/sgl>.
4. Click **Registrar reunião** (Register meeting), choose the template, paste the Teams link and select the participants.
5. Admit **GravAI Bot** from the Teams lobby. It takes about 40 s to ask to join.
6. At the end, click **Encerrar** (End), or end the meeting in Teams. The row goes through *transcribing → writing the minutes → building the Word file* and reaches **Pronta** (Ready).

### 5.5 Server (everything in Docker)

With `WHISPER_HOST=whisper` in `.env`:

```bash
make up          # starts the API (port 8000) and Whisper
make logs        # wait for "Application startup complete"
make rebuild     # after updating the code (git pull)
make restart     # after changing .env (it is only read at startup)
```

The containers use `restart: unless-stopped` and come back on their own when Docker restarts. Recordings, transcripts, minutes and the job database live in `tmp/`, which is mounted on the host.

## 6. Configuration

All variables are documented in [.env.example](.env.example). The main ones:

| Variable | Purpose |
|---|---|
| `LLM_PROVIDER` | `openai_compatible`, `ollama`, `groq` or `fake` |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | LLM provider and model (default: Groq, `openai/gpt-oss-120b`) |
| `LLM_MAX_CHARS` | Transcript characters per LLM request. 12000 fits Groq's free tier |
| `API_KEY` | Key clients send in the `X-API-Key` header. **Required on a network-reachable server** |
| `ADMIN_API_KEY` | Key for the LLM-switching routes (`X-Admin-Key` header) |
| `WHISPER_HOST`, `WHISPER_PORT`, `WHISPER_MODEL`, `WHISPER_LANGUAGE` | Whisper server and model |
| `MAX_CONCURRENT_RECORDINGS` | Simultaneous recordings (about 0.5 GB of RAM each) |
| `LEAVE_WHEN_ALONE_SECONDS`, `LOBBY_TIMEOUT_SECONDS`, `MAX_RECORDING_SECONDS` | When the bot gives up or leaves the meeting |
| `TIMEZONE` | Time zone for the date and time written in the minutes (the container runs in UTC) |
| `WHISPER_TIMEOUT_S`, `WHISPER_TIMEOUT_FACTOR` | Whisper waits max(floor, audio duration × factor) |
| `RECORDING_RETENTION_DAYS`, `RECORDING_RETENTION_FAILED_DAYS` | Days before the audio of a recorded or uploaded meeting is deleted (the minutes stay) |
| `SPEAKERS_THRESHOLD`, `SPEAKERS_MARGIN`, `SPEAKERS_ENCRYPTION_KEY` | Speaker identification: similarity needed for a name, and the key of the stored voices |

To generate a key: `python -c "import secrets; print(secrets.token_urlsafe(32))"`.

## 7. API

All routes require `X-API-Key` when `API_KEY` is set. Full schemas are at `/docs` (Swagger).

| Method and route | Purpose |
|---|---|
| `GET /minutes/templates` | Minutes templates and header fields |
| `POST /minutes/templates/draft` | Turns a text description into a custom template |
| `POST /minutes/templates/translate` | Translates a custom template's headings into English |
| `POST /minutes/templates/docx` | Uploads your own Word file to use as a template |
| `GET /minutes/templates/docx/{id}/preview` | Sections recognized in the uploaded Word file |
| `POST /minutes/from-transcript` | Creates a job from a ready transcript |
| `POST /minutes/from-recording` | Creates a job from an already transcribed recording |
| `POST /minutes/record-and-generate` | Sends the bot to the meeting, records and generates the minutes |
| `POST /minutes/from-audio` | Uploads a meeting audio (multipart: `file` + `request` JSON); voices identified by enrollment |
| `GET /minutes/jobs` | Lists jobs (filters `project_id` and `status`) |
| `GET /minutes/jobs/{id}` | Status and stage of a job |
| `POST /minutes/jobs/{id}/stop` | Makes the bot leave and moves on to the minutes |
| `POST /minutes/jobs/{id}/retry` | Retries a failed job |
| `PUT /minutes/jobs/{id}/participants` | Replaces the participant list until minutes generation starts |
| `GET /minutes/jobs/{id}/result` | Minutes as JSON, token usage and cost |
| `GET /minutes/jobs/{id}/download` | Minutes as `.docx` (or PDF with `?format=pdf`) |
| `POST /speakers` | Enrolls a person's voice (multipart: `file`, `name`, `external_id`, `consent=true`, `consent_version`) |
| `POST /speakers/{id}/samples` | Adds another voice sample (at most 3; `replace=true` starts over) |
| `GET /speakers`, `GET /speakers/{id}` | Enrolled people (filter `external_id`), without the voice vectors |
| `DELETE /speakers/{id}` | Deletes the person and every voice vector (consent withdrawn) |
| `DELETE /speakers/{id}/samples/{sample_id}` | Deletes one voice sample |
| `GET/PUT/DELETE /minutes/settings/llm` | LLM chosen on screen (requires `X-Admin-Key`) |
| `POST /minutes/settings/llm/test` | Tries an LLM choice with one tiny request, without saving it (requires `X-Admin-Key`) |
| `GET /minutes/settings/llm/models` | Model catalog of a provider, to pick the model from a list (requires `X-Admin-Key`) |

Example with a dataset meeting:

```bash
curl -X POST http://localhost:8000/minutes/from-transcript \
     -H "Content-Type: application/json" \
     -d @datasets/reunioes/ES2004a/transcricao.json          # → 202 {"id": "...", "status": "queued"}
curl http://localhost:8000/minutes/jobs/<id>                 # repeat until "status": "done"
curl -OJ http://localhost:8000/minutes/jobs/<id>/download    # downloads the .docx
```

Participants may be plain names or objects `{"name", "institution", "external_id", "account"}`: `external_id` links the person to an enrolled voice and `account` is the Teams account they speak from. `speaker_mode` (`auto`, `teams`, `voice`, `hybrid`) says how the speakers are told apart; `auto` decides from the accounts (a shared account turns on voice identification). The audio of a recorded or uploaded meeting is deleted after `RECORDING_RETENTION_DAYS`; retrying such a job then answers `409 recording_expired`.

Errors of `/speakers` come as `{"detail": {"code", "message"}}`, with codes such as `consent_required`, `speaker_not_found`, `too_many_samples`, `invalid_audio`, `sample_too_short`, `sample_too_long`, `file_too_large`, `speaker_store_unconfigured` and `speaker_models_unavailable`.

With a `callback_url` when creating the job, the API sends a `POST` to that address when the job finishes, so the client does not need to keep polling.

## 8. Minutes templates

| Template | Use | Sections |
|---|---|---|
| `dell` | Meetings with a partner company | Bullet summary, topics discussed, finished, in progress, ideas, questions, pending items, decisions, action plan, next meeting |
| `professores` | Meetings with professors | Same structure, with *professors' feedback* and an academic tone |
| `daily` | Short daily meeting | Done, in progress, ideas, questions, blockers, agreements |
| `custom` | Custom | Defined in the request: free text, a list of sections, or your own Word file |

Each section has a type (`paragraph`, `bullets`, `topics`, `table` or `record`), instructions for the LLM, and rules such as "required" and "may be empty". A required section with no content appears as "Nenhum item registrado." (No items recorded.), and the LLM is instructed not to make up content to fill it.

## 9. SGL integration

SGL (Laravel + React) calls this API **from its server**, never from the browser, so the access key is not exposed. The Reuniões tab flow is:

1. SGL fetches the templates (`GET /minutes/templates`) and shows the gallery.
2. When the meeting is registered, it calls `POST /minutes/record-and-generate` with the `project_id`, the template, the Teams link, the participants and a `callback_url`. It stores the job id.
3. The bot asks to join in Teams. SGL shows the stage, received through the *webhook* or through a sync every minute.
4. To end, it calls `POST /minutes/jobs/{id}/stop`.
5. When the job finishes, SGL downloads the minutes (JSON and Word) and stores them in its own storage.

On the SGL side, `GRAVAI_URL` and `GRAVAI_API_KEY` are needed in its `.env`, plus network access between the two servers. The same flow can be simulated without SGL at `/demo/sgl`.

## 10. Tests and code quality

```bash
make check       # ruff (lint and formatting) + pytest
uv run pytest    # tests only
```

There are **258 automated tests** that run without an LLM, without Whisper and without Teams. The `fake` LLM and dataset meetings stand in for the external dependencies. They cover:

- transcript normalization;
- prompt building and response parsing;
- splitting and consolidating long meetings;
- Word, own-Word and PDF generation;
- the job queue and recovery after a restart;
- API routes and the access key;
- detection of admission and of the bot being alone in the call.

The code follows `ruff`, with the rules in `pyproject.toml`. Dependencies are locked in `uv.lock`, and `requirements.txt` is exported from it for those who do not use uv.

## 11. Experiments and evaluation

- **Dataset.** Five real meetings from the AMI corpus (ES2004a–d and TS3003d), with transcripts and QMSum reference summaries translated into Portuguese, plus real lab meetings (`datasets/reais/`).
- **Model comparison.** The script [experiments/run_experiments.py](experiments/run_experiments.py) generates the minutes of each meeting with each model and stores the prompt, the raw response, the Word file, the time, the tokens and the estimated cost ([experiments/precos.json](experiments/precos.json)):
  ```bash
  uv run python experiments/run_experiments.py --max-chars 12000
  ```
- **Human evaluation.** Done through a form: respondents read excerpts of a meeting and compared minutes from different LLMs without knowing which model produced each one (ranking, faithfulness and usefulness).

The results and discussion are in the thesis article.

## 12. Known limitations

- Only Microsoft Teams is supported. Speaker identification relies on Teams' visual highlight, so overlapping or very short utterances may be attributed to the wrong person.
- Whisper on CPU is slow: the cost grows with the meeting length and the number of participants.
- On Groq's free tier, long meetings are subject to the tokens-per-minute limit. Generation waits and retries, which makes the minutes take longer.
- The minutes are a draft for human review: the LLM may omit points or misunderstand passages with transcription errors.
- Transcription and generation process one meeting at a time. Simultaneous recordings wait in the queue.

## 13. Future work

- **Part 2 of the thesis:** speaker diarization and identification from voice samples, so as not to depend on the Teams interface.
- Support for Google Meet and Zoom.
- A local LLM (Ollama) on a GPU server, without sending the transcript outside.
- Features over the minutes history, such as cross-meeting summaries and task tracking.

## 14. Authorship and license

**Part 1 of the thesis (minutes generation and SGL integration):** Ana Beatriz Beckman, Computer Science, Federal University of Campina Grande (UFCG), LaCInA.

The recording, slicing and transcription module comes from the **original GravAI**, developed at LaCInA (see the git history for the other contributors).

Distributed under the **GNU GPL v3** license. See [LICENSE](LICENSE).
