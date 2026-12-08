from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from config import ConfigError, load_settings
from tests.test_config import VALID_ENV, write_profile


def load(tmp_path: Path, **overrides: str):
    return load_settings(
        profile_path=write_profile(tmp_path),
        environ={**VALID_ENV, **overrides},
    )


def mistral_env(**overrides: str) -> dict[str, str]:
    return {
        "LLM_PROVIDER": "mistral",
        "LLM_MODEL": "mistral-small-latest",
        "MISTRAL_KEYS_MASTER_KEY": Fernet.generate_key().decode(),
        **overrides,
    }


def test_ollama_provider_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="local LLM providers are disabled"):
        load(tmp_path, LLM_PROVIDER="ollama", LLM_MODEL="llama3")


@pytest.mark.parametrize(
    "base_url",
    [
        "http://localhost:8000/v1",
        "http://127.0.0.1:8000/v1",
        "http://[::1]:8000/v1",
        "https://192.168.1.10/v1",
        "https://10.0.0.10/v1",
        "https://provider.local/v1",
    ],
)
def test_openai_compatible_rejects_local_endpoints(
    tmp_path: Path, base_url: str
) -> None:
    with pytest.raises(ConfigError, match="must not use a local address"):
        load(
            tmp_path,
            LLM_PROVIDER="openai_compatible",
            LLM_MODEL="custom-model",
            OPENAI_COMPATIBLE_BASE_URL=base_url,
            OPENAI_COMPATIBLE_API_KEY="custom-secret",
        )


def test_mistral_accepts_master_key_without_legacy_api_key(tmp_path: Path) -> None:
    settings = load(tmp_path, **mistral_env())

    assert settings.llm.mistral_keys_master_key
    assert settings.llm.mistral_api_key == ""


def test_optional_fallbacks_have_documented_default_models(tmp_path: Path) -> None:
    settings = load(tmp_path, **mistral_env())

    assert settings.llm.groq_api_key == ""
    assert settings.llm.groq_model == "openai/gpt-oss-120b"
    assert settings.llm.openrouter_model == "openrouter/free"
    assert settings.llm.opencode_model == "mimo-v2.5-free"


@pytest.mark.parametrize(
    ("key_name", "model_name"),
    [
        ("GROQ_API_KEY", "GROQ_MODEL"),
        ("OPENROUTER_API_KEY", "OPENROUTER_MODEL"),
        ("OPENCODE_API_KEY", "OPENCODE_MODEL"),
    ],
)
def test_configured_fallback_requires_model(
    tmp_path: Path, key_name: str, model_name: str
) -> None:
    with pytest.raises(ConfigError, match=model_name):
        load(tmp_path, **mistral_env(**{key_name: "secret", model_name: ""}))


@pytest.mark.parametrize("master_key", ["", "not-base64", "c2hvcnQ="])
def test_mistral_rejects_missing_or_invalid_master_key(
    tmp_path: Path, master_key: str
) -> None:
    with pytest.raises(ConfigError, match="MISTRAL_KEYS_MASTER_KEY"):
        load(tmp_path, **mistral_env(MISTRAL_KEYS_MASTER_KEY=master_key))


def test_llm_settings_use_remote_mistral_configuration(tmp_path: Path) -> None:
    settings = load(tmp_path)

    assert settings.llm.provider == "mistral"
    assert settings.llm.model == "mistral-small-latest"
    assert settings.llm.timeout_seconds == 30
    assert settings.llm.max_retries == 1
    assert settings.llm.temperature == 0
    assert settings.llm.max_output_tokens == 1200
    assert settings.llm.max_requests_per_day == 100


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"LLM_PROVIDER": "unknown"}, "LLM_PROVIDER must be"),
        (
            mistral_env(MISTRAL_KEYS_MASTER_KEY=""),
            "MISTRAL_KEYS_MASTER_KEY is required",
        ),
        (
            mistral_env(LLM_MODEL="", MISTRAL_API_KEY="secret"),
            "LLM_MODEL is required",
        ),
        (
            mistral_env(
                MISTRAL_API_KEY="secret",
                MISTRAL_BASE_URL="http://localhost:9000",
            ),
            "MISTRAL_BASE_URL must use HTTPS",
        ),
        (
            {
                "LLM_PROVIDER": "openai_compatible",
                "LLM_MODEL": "custom",
                "OPENAI_COMPATIBLE_API_KEY": "secret",
                "OPENAI_COMPATIBLE_BASE_URL": "http://remote.example.test/v1",
            },
            "OPENAI_COMPATIBLE_BASE_URL must use HTTPS",
        ),
        (
            {
                "LLM_PROVIDER": "openai_compatible",
                "LLM_MODEL": "custom",
                "OPENAI_COMPATIBLE_BASE_URL": "https://provider.example.test/v1",
            },
            "OPENAI_COMPATIBLE_API_KEY is required",
        ),
        ({"LLM_MAX_RETRIES": "-1"}, "LLM_MAX_RETRIES must be zero or greater"),
        ({"LLM_TEMPERATURE": "nan"}, "LLM_TEMPERATURE must be between 0 and 2"),
        ({"LLM_TEMPERATURE": "2.1"}, "LLM_TEMPERATURE must be between 0 and 2"),
        (
            {"LLM_MODEL": ""},
            "LLM_MODEL is required",
        ),
    ],
)
def test_invalid_provider_configuration_is_rejected(
    tmp_path: Path, overrides: dict[str, str], message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        load(tmp_path, **overrides)


def test_openai_compatible_accepts_remote_https_endpoint(tmp_path: Path) -> None:
    base_url = "https://provider.example.test/v1"
    settings = load(
        tmp_path,
        LLM_PROVIDER="openai_compatible",
        LLM_MODEL="custom-model",
        OPENAI_COMPATIBLE_BASE_URL=base_url,
        OPENAI_COMPATIBLE_API_KEY="custom-secret",
    )

    assert settings.llm.openai_compatible_base_url == base_url


def test_mistral_uses_its_own_key_and_never_exposes_it_in_errors(
    tmp_path: Path,
) -> None:
    key = "mistral-super-secret"
    settings = load(
        tmp_path,
        **mistral_env(MISTRAL_API_KEY=key),
    )
    assert settings.llm.mistral_api_key == key
    assert settings.llm.openai_compatible_api_key == ""

    with pytest.raises(ConfigError) as raised:
        load(
            tmp_path,
            **mistral_env(
                MISTRAL_API_KEY=key,
                MISTRAL_BASE_URL=f"http://remote.example.test/{key}",
            ),
        )

    assert key not in str(raised.value)


def test_llm_numeric_settings_are_parsed(tmp_path: Path) -> None:
    settings = load(
        tmp_path,
        LLM_TIMEOUT_SECONDS="45",
        LLM_MAX_RETRIES="0",
        LLM_TEMPERATURE="0.25",
        LLM_MAX_OUTPUT_TOKENS="900",
        LLM_MAX_REQUESTS_PER_DAY="7",
        OPENAI_COMPATIBLE_JSON_MODE="false",
    )

    assert settings.llm.timeout_seconds == 45
    assert settings.llm.max_retries == 0
    assert settings.llm.temperature == 0.25
    assert settings.llm.max_output_tokens == 900
    assert settings.llm.max_requests_per_day == 7
    assert settings.llm.openai_compatible_json_mode is False
