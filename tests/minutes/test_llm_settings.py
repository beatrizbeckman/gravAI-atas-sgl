import json

import pytest

from gravai.minutes import llm, llm_settings
from gravai.minutes.llm_settings import LLMChoice


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SAVE_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setenv("LLM_API_KEY", "env-groq-key-1234")
    return tmp_path


def test_nothing_saved_means_env(env):
    view = llm_settings.public_view()
    assert view["source"] == "env" and view["provider"] == "groq" and view["model"] == "openai/gpt-oss-120b"
    assert view["api_key_set"] and view["api_key_hint"] == "…1234"
    assert "env-groq-key-1234" not in json.dumps(view)


def test_screen_choice_overrides_env_and_never_shows_the_key(env):
    llm_settings.save(LLMChoice(provider="openai", model="gpt-5-mini", api_key="sk-secret-abcd"))
    s = llm_settings.effective()
    assert (s.LLM_PROVIDER, s.LLM_BASE_URL, s.LLM_MODEL, s.LLM_API_KEY) == (
        "openai_compatible",
        "https://api.openai.com/v1",
        "gpt-5-mini",
        "sk-secret-abcd",
    )
    view = llm_settings.public_view()
    assert view["source"] == "screen" and view["api_key_hint"] == "…abcd"
    assert "sk-secret-abcd" not in json.dumps(view)
    assert llm.model_name() == "gpt-5-mini"


def test_a_key_is_never_sent_to_another_provider(env):
    # Groq chosen on screen without a key: the .env key is for Groq, so it is used.
    llm_settings.save(LLMChoice(provider="groq", model="qwen/qwen3.8-27b"))
    assert llm_settings.effective().LLM_API_KEY == "env-groq-key-1234"
    # OpenAI without a key: neither the .env Groq key nor the saved one goes to OpenAI.
    llm_settings.save(LLMChoice(provider="openai", model="gpt-5-mini"))
    assert llm_settings.effective().LLM_API_KEY == ""


def test_saving_again_without_a_key_keeps_the_saved_one(env):
    llm_settings.save(LLMChoice(provider="deepinfra", model="a", api_key="di-key-9999"))
    llm_settings.save(LLMChoice(provider="deepinfra", model="b"))
    assert llm_settings.effective().LLM_API_KEY == "di-key-9999" and llm_settings.effective().LLM_MODEL == "b"


def test_ollama_and_custom(env):
    llm_settings.save(LLMChoice(provider="ollama", model="qwen2.5:7b"))
    assert (llm_settings.effective().LLM_PROVIDER, llm_settings.effective().OLLAMA_MODEL) == ("ollama", "qwen2.5:7b")
    with pytest.raises(ValueError, match="base_url"):
        llm_settings.save(LLMChoice(provider="custom", model="x"))
    llm_settings.clear()
    assert llm_settings.public_view()["source"] == "env"


def test_cost_with_and_without_price(env):
    assert llm_settings.cost_usd(1_000_000, 1_000_000) is None
    llm_settings.save(LLMChoice(provider="groq", model="m", price_input_per_mtok=0.15, price_output_per_mtok=0.60))
    assert llm_settings.cost_usd(10_000, 2_000) == pytest.approx(0.0027)
