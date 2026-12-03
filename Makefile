COMPOSE = docker compose --env-file .env -f docker/docker-compose-whisper.yaml

.PHONY: install browser run-api test lint format check up rebuild restart logs down

# --- local development ---

install:            ## venv + dependencies from uv.lock (dev tools included)
	uv sync

browser:            ## Chromium for the recording bot (install-deps is Linux only)
	uv run playwright install chromium
	-uv run playwright install-deps chromium

run-api:            ## API with auto reload on http://localhost:8000
	uv run fastapi dev gravai/api/app.py

test:
	uv run pytest -q

lint:
	uv run ruff check .

format:
	uv run ruff format .

check: lint test    ## what has to pass before a merge
	uv run ruff format --check .

# --- Docker (server) ---

up:                 ## start app + whisper
	$(COMPOSE) up -d

rebuild:            ## after a code change
	$(COMPOSE) up -d --build app

restart:            ## after a .env change
	$(COMPOSE) restart app

logs:
	docker logs -f --tail 50 gravai-app

down:
	$(COMPOSE) down
