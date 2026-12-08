from pathlib import Path

import pytest
import yaml
from cryptography.fernet import Fernet

from config import ConfigError, load_settings


VALID_ENV = {
    "TG_BOT_TOKEN": "test-token",
    "TG_USER_ID": "123456",
    "LLM_PROVIDER": "mistral",
    "LLM_MODEL": "mistral-small-latest",
    "MISTRAL_KEYS_MASTER_KEY": Fernet.generate_key().decode(),
    "ENABLE_REAL_APPLY": "false",
    "BROWSER_HEADLESS": "false",
    "CHECK_INTERVAL_MINUTES": "30",
    "MAX_APPLICATIONS_PER_DAY": "5",
    "MAX_VACANCIES_PER_QUERY": "20",
    "MAX_PAGES_PER_QUERY": "2",
    "MIN_SECONDS_BETWEEN_ACTIONS": "5",
}

VALID_PROFILE = {
    "candidate": {
        "name": "Test Candidate",
        "location": "Moscow",
        "desired_positions": ["Python developer"],
        "target_levels": ["intern", "junior"],
        "experience_summary": "Built internal Python services.",
        "education": "",
        "technologies": ["Python", "SQLite"],
        "projects": [],
        "github_url": "",
        "salary_expectation": "",
        "work_format": ["remote"],
        "excluded_positions": ["sales"],
        "additional_information": "",
    },
    "hh": {
        "resume_name": "Python developer",
        "search_queries": ["Python developer"],
        "areas": ["1"],
        "experience_filters": ["between1And3"],
        "employment_forms": ["PART"],
        "work_formats": ["REMOTE", "HYBRID"],
        "hybrid_locations": ["Moscow"],
    },
    "cover_letter": {
        "language": "ru",
        "max_length": 1800,
        "style": "professional",
    },
}


def write_profile(tmp_path: Path, data: dict | None = None) -> Path:
    path = tmp_path / "profile.yaml"
    path.write_text(
        yaml.safe_dump(data or VALID_PROFILE, allow_unicode=True), encoding="utf-8"
    )
    return path


def test_load_settings_uses_safe_defaults(tmp_path: Path) -> None:
    settings = load_settings(
        profile_path=write_profile(tmp_path), environ=VALID_ENV
    )

    assert settings.app_mode == "dry_run"
    assert settings.enable_real_apply is False
    assert settings.browser_backend == "cloakbrowser"
    assert settings.browser_headless is False
    assert settings.browser_profile_dir.name == ".browser-profile"
    assert settings.tg_user_id == 123456
    assert settings.profile.candidate.name == "Test Candidate"
    assert settings.profile.candidate.target_levels == ("intern", "junior")
    assert settings.profile.hh.search_queries == ("Python developer",)
    assert settings.profile.hh.employment_forms == ("PART",)
    assert settings.profile.hh.work_formats == ("REMOTE", "HYBRID")
    assert settings.circuit_breaker_min_sample == 5
    assert settings.circuit_breaker_unknown_ratio == 0.8
    assert settings.circuit_breaker_page_errors == 3


def test_explicit_environment_does_not_inherit_local_dotenv(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(
        "LLM_PROVIDER=mistral\nMISTRAL_API_KEY=local-secret\n",
        encoding="utf-8",
    )

    settings = load_settings(
        env_path=env_path,
        profile_path=write_profile(tmp_path),
        environ=VALID_ENV,
    )

    assert settings.llm.provider == "mistral"
    assert settings.llm.mistral_api_key == ""


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("APP_MODE", "automatic", "APP_MODE must be dry_run or approval"),
        (
            "BROWSER_BACKEND",
            "unknown",
            "BROWSER_BACKEND must be cloakbrowser or playwright",
        ),
        (
            "ENABLE_REAL_APPLY",
            "yes",
            "ENABLE_REAL_APPLY must be true or false",
        ),
        ("TG_USER_ID", "abc", "TG_USER_ID must be an integer"),
        (
            "MAX_APPLICATIONS_PER_DAY",
            "0",
            "MAX_APPLICATIONS_PER_DAY must be a positive integer",
        ),
    ],
)
def test_load_settings_rejects_invalid_environment(
    tmp_path: Path, key: str, value: str, message: str
) -> None:
    environ = {**VALID_ENV, key: value}

    with pytest.raises(ConfigError, match=message):
        load_settings(profile_path=write_profile(tmp_path), environ=environ)


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        (
            "CIRCUIT_BREAKER_MIN_SAMPLE",
            "0",
            "CIRCUIT_BREAKER_MIN_SAMPLE must be a positive integer",
        ),
        (
            "CIRCUIT_BREAKER_UNKNOWN_RATIO",
            "0",
            "CIRCUIT_BREAKER_UNKNOWN_RATIO must be greater than 0 and at most 1",
        ),
        (
            "CIRCUIT_BREAKER_UNKNOWN_RATIO",
            "1.1",
            "CIRCUIT_BREAKER_UNKNOWN_RATIO must be greater than 0 and at most 1",
        ),
        (
            "CIRCUIT_BREAKER_PAGE_ERRORS",
            "no",
            "CIRCUIT_BREAKER_PAGE_ERRORS must be an integer",
        ),
    ],
)
def test_load_settings_rejects_invalid_circuit_breaker_values(
    tmp_path: Path, key: str, value: str, message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        load_settings(
            profile_path=write_profile(tmp_path),
            environ={**VALID_ENV, key: value},
        )


def test_load_settings_reports_missing_secret_without_traceback_text(
    tmp_path: Path,
) -> None:
    environ = {**VALID_ENV, "TG_BOT_TOKEN": ""}

    with pytest.raises(ConfigError) as raised:
        load_settings(profile_path=write_profile(tmp_path), environ=environ)

    assert str(raised.value).startswith("Configuration error:")
    assert "TG_BOT_TOKEN is required" in str(raised.value)
    assert "Traceback" not in str(raised.value)


def test_load_settings_aggregates_required_profile_errors(tmp_path: Path) -> None:
    profile = {
        **VALID_PROFILE,
        "candidate": {
            **VALID_PROFILE["candidate"],
            "name": "",
            "desired_positions": [],
            "experience_summary": "",
        },
        "hh": {**VALID_PROFILE["hh"], "resume_name": "", "search_queries": []},
    }

    with pytest.raises(ConfigError) as raised:
        load_settings(profile_path=write_profile(tmp_path, profile), environ=VALID_ENV)

    message = str(raised.value)
    assert "candidate.name is required" in message
    assert "candidate.desired_positions must not be empty" in message
    assert "candidate.experience_summary is required" in message
    assert "hh.resume_name is required" in message
    assert "hh.search_queries must not be empty" in message


def test_load_settings_rejects_missing_profile_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="profile file not found"):
        load_settings(profile_path=tmp_path / "missing.yaml", environ=VALID_ENV)


@pytest.mark.parametrize(
    ("section", "key", "value", "message"),
    [
        (
            "candidate",
            "target_levels",
            [],
            "candidate.target_levels must not be empty",
        ),
        (
            "candidate",
            "target_levels",
            ["middle"],
            "candidate.target_levels supports only intern and junior",
        ),
        (
            "hh",
            "employment_forms",
            ["FULL"],
            "hh.employment_forms supports only PART",
        ),
        (
            "hh",
            "work_formats",
            ["OFFICE"],
            "hh.work_formats supports only REMOTE and HYBRID",
        ),
        (
            "hh",
            "hybrid_locations",
            [],
            "hh.hybrid_locations must not be empty when HYBRID is enabled",
        ),
    ],
)
def test_load_settings_rejects_invalid_selection_policy(
    tmp_path: Path,
    section: str,
    key: str,
    value: list[str],
    message: str,
) -> None:
    profile = {
        **VALID_PROFILE,
        section: {**VALID_PROFILE[section], key: value},
    }

    with pytest.raises(ConfigError, match=message):
        load_settings(profile_path=write_profile(tmp_path, profile), environ=VALID_ENV)
