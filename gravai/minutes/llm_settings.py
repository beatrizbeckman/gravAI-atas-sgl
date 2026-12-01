"""
The LLM chosen on screen: provider, model, API key and price, set by an administrator
through /minutes/settings/llm instead of editing .env and restarting.

What is saved here overrides LLM_PROVIDER / LLM_BASE_URL / LLM_MODEL / LLM_API_KEY of
.env for every new LLM call (llm.py reads it on each call, so no restart is needed).
Nothing saved means .env, as before. The file lives on the server
(<SAVE_DIR>/llm_settings.json) and the API key is never sent back: reads only say
whether a key is set and its last four characters.

The price (US$ per million input and output tokens) is optional; with it each
minutes reports its cost in result.llm_usage and in llm_usage.csv.
"""

import contextlib
import json
import os
import threading
from datetime import UTC, datetime

from pydantic import BaseModel, Field

from gravai.config import Settings

FILE_NAME = "llm_settings.json"
_LOCK = threading.Lock()

# Online providers speak the OpenAI chat format at these addresses; "custom" takes any other.
PROVIDERS: dict[str, dict] = {
    "groq": {"label": "Groq", "base_url": "https://api.groq.com/openai/v1"},
    "openai": {"label": "OpenAI", "base_url": "https://api.openai.com/v1"},
    "gemini": {"label": "Google Gemini", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai"},
    "deepinfra": {"label": "DeepInfra", "base_url": "https://api.deepinfra.com/v1/openai"},
    "openrouter": {"label": "OpenRouter", "base_url": "https://openrouter.ai/api/v1"},
    "ollama": {"label": "Ollama (servidor local)", "base_url": None},
    "custom": {"label": "Outro (compatível com a API da OpenAI)", "base_url": None},
}


class LLMChoice(BaseModel):
    provider: str
    model: str = Field(min_length=1, max_length=200)
    base_url: str | None = Field(default=None, max_length=300)
    api_key: str | None = Field(default=None, max_length=500)
    price_input_per_mtok: float | None = Field(default=None, ge=0)
    price_output_per_mtok: float | None = Field(default=None, ge=0)
    updated_at: str | None = None

    def resolved_base_url(self) -> str | None:
        return PROVIDERS.get(self.provider, {}).get("base_url") or self.base_url


def path() -> str:
    return os.path.join(Settings().SAVE_DIR, FILE_NAME)


def load() -> LLMChoice | None:
    """What was saved on screen, or None (then .env decides)."""
    try:
        with open(path(), encoding="utf-8") as f:
            return LLMChoice.model_validate(json.load(f))
    except (FileNotFoundError, ValueError):
        return None


def save(choice: LLMChoice, keep_key: bool = True) -> LLMChoice:
    """
    Saves the choice. With keep_key and no api_key in it, the key saved before stays, but
    only for the same provider and address (a Groq key must not go to OpenAI).
    """
    if choice.provider not in PROVIDERS:
        raise ValueError(f"unknown provider '{choice.provider}'; available: {', '.join(PROVIDERS)}")
    if choice.provider == "custom" and not choice.base_url:
        raise ValueError("base_url is required for a custom provider")
    if keep_key and not choice.api_key:
        choice = choice.model_copy(update={"api_key": saved_key_for(choice)})
    choice = choice.model_copy(
        update={
            "base_url": choice.resolved_base_url(),
            "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )
    target = path()
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    with _LOCK:
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(choice.model_dump(exclude_none=True), f, ensure_ascii=False, indent=2)
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)  # only the API's user reads the key
        os.replace(tmp, target)
    return choice


def saved_key_for(choice: LLMChoice) -> str | None:
    """The key saved before, when it belongs to the same provider and address as choice."""
    previous = load()
    same = previous is not None and (previous.provider, previous.resolved_base_url()) == (
        choice.provider,
        choice.resolved_base_url(),
    )
    return previous.api_key if same and previous.api_key else None


def for_trying(choice: LLMChoice) -> Settings:
    """Settings to test a choice before saving it: its key, or the one already saved/in .env for that address."""
    if not choice.api_key:
        choice = choice.model_copy(update={"api_key": saved_key_for(choice)})
    return apply(Settings(), choice)


def clear() -> None:
    """Back to .env."""
    with _LOCK, contextlib.suppress(FileNotFoundError):
        os.remove(path())


def apply(settings: Settings, choice: LLMChoice | None) -> Settings:
    """The settings an LLM call should use: .env with the screen choice on top."""
    if choice is None:
        return settings
    if choice.provider == "ollama":
        update = {"LLM_PROVIDER": "ollama", "OLLAMA_MODEL": choice.model}
        if choice.base_url:
            update["OLLAMA_HOST"] = choice.base_url
        return settings.model_copy(update=update)
    base_url = choice.resolved_base_url() or settings.LLM_BASE_URL
    # Without a key of its own, the .env key is used only when it is for the same address.
    same_address = base_url.rstrip("/") == settings.LLM_BASE_URL.rstrip("/")
    key = choice.api_key or (settings.LLM_API_KEY if same_address else "")
    return settings.model_copy(
        update={
            "LLM_PROVIDER": "openai_compatible",
            "LLM_BASE_URL": base_url,
            "LLM_MODEL": choice.model,
            "LLM_API_KEY": key,
        }
    )


def effective() -> Settings:
    return apply(Settings(), load())


def _provider_of(base_url: str) -> str:
    for pid, p in PROVIDERS.items():
        if p["base_url"] and p["base_url"].rstrip("/") == (base_url or "").rstrip("/"):
            return pid
    return "custom"


def _hint(key: str) -> str | None:
    return f"…{key[-4:]}" if key and len(key) >= 8 else ("definida" if key else None)


def public_view() -> dict:
    """What the settings screen shows. Never contains the key itself."""
    choice = load()
    s = effective()
    if choice is not None:
        provider, model = choice.provider, choice.model
        prices = (choice.price_input_per_mtok, choice.price_output_per_mtok)
    elif s.LLM_PROVIDER == "ollama":
        provider, model, prices = "ollama", s.OLLAMA_MODEL, (None, None)
    else:
        provider, model, prices = _provider_of(s.LLM_BASE_URL), s.LLM_MODEL, (None, None)
    return {
        "source": "screen" if choice is not None else "env",
        "provider": provider,
        "provider_label": PROVIDERS.get(provider, {}).get("label", s.LLM_PROVIDER),
        "base_url": s.OLLAMA_HOST if provider == "ollama" else s.LLM_BASE_URL,
        "model": model,
        "api_key_set": bool(s.LLM_API_KEY) if provider != "ollama" else False,
        "api_key_hint": _hint(s.LLM_API_KEY) if provider != "ollama" else None,
        "price_input_per_mtok": prices[0],
        "price_output_per_mtok": prices[1],
        "updated_at": choice.updated_at if choice else None,
        "active_provider": s.LLM_PROVIDER,  # "fake" in tests and demos without an LLM
        "providers": [{"id": k, "label": v["label"], "base_url": v["base_url"]} for k, v in PROVIDERS.items()],
    }


def cost_usd(prompt_tokens: int, completion_tokens: int, choice: LLMChoice | None = None) -> float | None:
    """Cost of these tokens at the saved price; None when no price is set."""
    choice = choice if choice is not None else load()
    if choice is None or choice.price_input_per_mtok is None or choice.price_output_per_mtok is None:
        return None
    return round(
        (prompt_tokens * choice.price_input_per_mtok + completion_tokens * choice.price_output_per_mtok) / 1_000_000, 6
    )
