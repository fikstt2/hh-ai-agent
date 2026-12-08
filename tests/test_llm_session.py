import asyncio
from dataclasses import dataclass, replace

import pytest
from pydantic import BaseModel

from llm.errors import (
    LLMDailyLimitError,
    LLMInvalidResponseError,
    LLMConfigurationError,
    LLMModelUnavailableError,
    LLMNoAvailableKeysError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from llm.session import SessionLLMRouter
from llm.types import LLMRequest, LLMResponse


@dataclass(frozen=True)
class CheckResult:
    success: bool
    error_type: str = ""


class FakeLLM:
    def __init__(self, name: str, outcomes=(), checks=()):
        self.name = name
        self.outcomes = iter(outcomes)
        self.checks = tuple(checks)
        self.check_all_calls = 0
        self.requests = []
        self.response_models = []
        self.close_calls = 0

    async def check_all(self):
        self.check_all_calls += 1
        return self.checks

    async def generate_text(self, request):
        self.requests.append(request)
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def generate_structured(self, request, response_model):
        self.requests.append(request)
        self.response_models.append(response_model)
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def close(self):
        self.close_calls += 1


class AsyncRecorder:
    def __init__(self, decisions=()):
        self.values = []
        self.decisions = iter(decisions)

    async def notify(self, value):
        self.values.append(value)

    async def confirm(self, current_provider, next_provider, error_type):
        self.values.append((current_provider, next_provider, error_type))
        return next(self.decisions)


def request(model="mistral-large-latest", operation="healthcheck"):
    return LLMRequest("Return only OK.", "Reply OK.", model, 0, 8, 30, operation)


def response(provider, model, text="OK"):
    return LLMResponse(text=text, provider=provider, model=model)


def test_healthcheck_allows_reasoning_model_to_reach_visible_content() -> None:
    healthcheck = SessionLLMRouter._healthcheck_request("openai/gpt-oss-120b")

    assert healthcheck.max_output_tokens == 64


def test_start_rechecks_disabled_mistral_and_uses_recovered_key() -> None:
    mistral = FakeLLM(
        "mistral",
        checks=(CheckResult(success=True),),
    )
    router = SessionLLMRouter(mistral, "mistral-large-latest", ())
    telegram = AsyncRecorder()
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    assert asyncio.run(router.start_session()) is True
    assert mistral.check_all_calls == 1
    assert telegram.values == ["✅ Mistral работает. Сессия запущена."]


def test_confirmed_fallback_retries_the_same_request_with_fallback_model() -> None:
    original = request(model="mistral-large-latest", operation="vacancy_analysis")
    mistral = FakeLLM("mistral", outcomes=(LLMNoAvailableKeysError(),))
    groq = FakeLLM(
        "groq",
        outcomes=(
            response("groq", "openai/gpt-oss-120b"),
            response("groq", "openai/gpt-oss-120b", "answer"),
        ),
    )
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (("groq", "openai/gpt-oss-120b", groq),),
    )
    telegram = AsyncRecorder(decisions=(True,))
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    result = asyncio.run(router.generate_text(original))

    assert result.provider == "groq"
    assert groq.requests[-1] == replace(original, model="openai/gpt-oss-120b")
    assert telegram.values == [("mistral", "groq", "no_available_keys")]


def test_daily_limit_never_requests_fallback_confirmation() -> None:
    mistral = FakeLLM("mistral", outcomes=(LLMDailyLimitError(),))
    groq = FakeLLM("groq")
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (("groq", "openai/gpt-oss-120b", groq),),
    )
    telegram = AsyncRecorder(decisions=(True,))
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    with pytest.raises(LLMDailyLimitError):
        asyncio.run(router.generate_text(request()))

    assert telegram.values == []


def test_daily_limit_pauses_through_handler_without_fallback_confirmation() -> None:
    mistral = FakeLLM("mistral", outcomes=(LLMDailyLimitError(),))
    groq = FakeLLM("groq")
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (("groq", "openai/gpt-oss-120b", groq),),
    )
    telegram = AsyncRecorder(decisions=(True,))
    paused: list[str] = []

    async def pause(error_type: str) -> None:
        paused.append(error_type)

    router.set_telegram_handlers(telegram.notify, telegram.confirm)
    router.set_pause_handler(pause)

    with pytest.raises(LLMDailyLimitError):
        asyncio.run(router.generate_text(request()))

    assert paused == ["daily_limit"]
    assert telegram.values == []


def test_exhausted_chain_pauses_through_handler() -> None:
    mistral = FakeLLM("mistral", outcomes=(LLMNoAvailableKeysError(),))
    router = SessionLLMRouter(mistral, "mistral-large-latest", ())
    paused: list[str] = []

    async def pause(error_type: str) -> None:
        paused.append(error_type)

    router.set_pause_handler(pause)

    with pytest.raises(LLMNoAvailableKeysError):
        asyncio.run(router.generate_text(request()))

    assert paused == ["no_available_keys"]


def test_start_daily_limit_pauses_without_fallback_confirmation() -> None:
    mistral = FakeLLM(
        "mistral",
        checks=(CheckResult(False, "daily_limit"),),
    )
    groq = FakeLLM("groq")
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (("groq", "openai/gpt-oss-120b", groq),),
    )
    telegram = AsyncRecorder(decisions=(True,))
    paused: list[str] = []

    async def pause(error_type: str) -> None:
        paused.append(error_type)

    router.set_telegram_handlers(telegram.notify, telegram.confirm)
    router.set_pause_handler(pause)

    assert asyncio.run(router.start_session()) is False
    assert paused == ["daily_limit"]
    assert telegram.values == []
    assert groq.requests == []


def test_start_daily_limit_takes_precedence_over_success() -> None:
    mistral = FakeLLM(
        "mistral",
        checks=(
            CheckResult(True),
            CheckResult(False, "daily_limit"),
        ),
    )
    groq = FakeLLM("groq")
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (("groq", "openai/gpt-oss-120b", groq),),
    )
    telegram = AsyncRecorder(decisions=(True,))
    paused: list[str] = []

    async def pause(error_type: str) -> None:
        paused.append(error_type)

    router.set_telegram_handlers(telegram.notify, telegram.confirm)
    router.set_pause_handler(pause)

    assert asyncio.run(router.start_session()) is False
    assert paused == ["daily_limit"]
    assert telegram.values == []
    assert groq.requests == []


@pytest.mark.parametrize("health_error", [LLMDailyLimitError(), LLMConfigurationError()])
def test_non_switchable_healthcheck_error_does_not_request_next_provider(
    health_error,
) -> None:
    mistral = FakeLLM("mistral", outcomes=(LLMNoAvailableKeysError(),))
    groq = FakeLLM("groq", outcomes=(health_error,))
    openrouter = FakeLLM("openrouter")
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (
            ("groq", "openai/gpt-oss-120b", groq),
            ("openrouter", "openrouter/free", openrouter),
        ),
    )
    telegram = AsyncRecorder(decisions=(True, True))
    paused: list[str] = []

    async def pause(error_type: str) -> None:
        paused.append(error_type)

    router.set_telegram_handlers(telegram.notify, telegram.confirm)
    router.set_pause_handler(pause)

    with pytest.raises(type(health_error)):
        asyncio.run(router.generate_text(request()))

    assert len(groq.requests) == 1
    assert openrouter.requests == []
    assert telegram.values == [("mistral", "groq", "no_available_keys")]
    assert paused == [health_error.category]


def test_failed_healthcheck_decline_keeps_previous_provider_active() -> None:
    mistral_error = LLMTimeoutError()
    mistral = FakeLLM("mistral", outcomes=(mistral_error,))
    groq = FakeLLM("groq", outcomes=(LLMRateLimitError(),))
    openrouter = FakeLLM("openrouter")
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (
            ("groq", "openai/gpt-oss-120b", groq),
            ("openrouter", "openrouter/free", openrouter),
        ),
    )
    telegram = AsyncRecorder(decisions=(True, False))
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    with pytest.raises(LLMTimeoutError) as raised:
        asyncio.run(router.generate_text(request()))

    assert raised.value is mistral_error
    assert router.name == "mistral"
    assert openrouter.requests == []
    assert telegram.values == [
        ("mistral", "groq", "timeout"),
        ("groq", "openrouter", "rate_limit"),
    ]


def test_repeated_start_clears_unavailable_fallbacks() -> None:
    mistral = FakeLLM(
        "mistral",
        checks=(CheckResult(False, "permission"),),
    )
    groq = FakeLLM(
        "groq",
        outcomes=(
            response("groq", "openai/gpt-oss-120b"),
            response("groq", "openai/gpt-oss-120b"),
        ),
    )
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (("groq", "openai/gpt-oss-120b", groq),),
    )
    telegram = AsyncRecorder(decisions=(True, True))
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    assert asyncio.run(router.start_session()) is True
    mistral.checks = (CheckResult(True),)
    assert asyncio.run(router.start_session()) is True
    mistral.checks = (CheckResult(False, "permission"),)
    assert asyncio.run(router.start_session()) is True
    assert router.name == "groq"


def test_failed_healthcheck_requires_confirmation_for_the_next_provider() -> None:
    mistral = FakeLLM("mistral", outcomes=(LLMTimeoutError(),))
    groq = FakeLLM("groq", outcomes=(LLMRateLimitError(),))
    openrouter = FakeLLM(
        "openrouter",
        outcomes=(
            response("openrouter", "openrouter/free"),
            response("openrouter", "openrouter/free", "answer"),
        ),
    )
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (
            ("groq", "openai/gpt-oss-120b", groq),
            ("openrouter", "openrouter/free", openrouter),
        ),
    )
    telegram = AsyncRecorder(decisions=(True, True))
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    result = asyncio.run(router.generate_text(request()))

    assert result.provider == "openrouter"
    assert telegram.values == [
        ("mistral", "groq", "timeout"),
        ("groq", "openrouter", "rate_limit"),
    ]


def test_decline_keeps_original_error_and_close_is_idempotent() -> None:
    error = LLMModelUnavailableError()
    mistral = FakeLLM("mistral", outcomes=(error,))
    groq = FakeLLM("groq")
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (("groq", "openai/gpt-oss-120b", groq),),
    )
    telegram = AsyncRecorder(decisions=(False,))
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    with pytest.raises(LLMModelUnavailableError) as raised:
        asyncio.run(router.generate_text(request()))
    asyncio.run(router.close())
    asyncio.run(router.close())

    assert raised.value is error
    assert mistral.close_calls == 1
    assert groq.close_calls == 1


class StructuredValue(BaseModel):
    ok: bool


def test_structured_retry_preserves_schema_type_and_replaces_only_model() -> None:
    original = request(operation="vacancy_analysis")
    mistral = FakeLLM("mistral", outcomes=(LLMInvalidResponseError(),))
    parsed = StructuredValue(ok=True)
    groq = FakeLLM(
        "groq",
        outcomes=(
            response("groq", "openai/gpt-oss-120b"),
            (response("groq", "openai/gpt-oss-120b", '{"ok":true}'), parsed),
        ),
    )
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (("groq", "openai/gpt-oss-120b", groq),),
    )
    telegram = AsyncRecorder(decisions=(True,))
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    _, result = asyncio.run(router.generate_structured(original, StructuredValue))

    assert result == parsed
    assert groq.response_models == [StructuredValue]
    assert groq.requests[-1] == replace(original, model="openai/gpt-oss-120b")


def test_start_failure_checks_fallback_and_daily_limit_does_not() -> None:
    async def scenario(check):
        mistral = FakeLLM("mistral", checks=(check,))
        groq = FakeLLM(
            "groq", outcomes=(response("groq", "openai/gpt-oss-120b"),)
        )
        router = SessionLLMRouter(
            mistral,
            "mistral-large-latest",
            (("groq", "openai/gpt-oss-120b", groq),),
        )
        telegram = AsyncRecorder(decisions=(True,))
        router.set_telegram_handlers(telegram.notify, telegram.confirm)
        return await router.start_session(), router, telegram

    ready, router, telegram = asyncio.run(
        scenario(CheckResult(False, "permission"))
    )
    assert ready is True
    assert router.name == "groq"
    assert telegram.values == [("mistral", "groq", "permission")]

    ready, _, telegram = asyncio.run(
        scenario(CheckResult(False, "daily_limit"))
    )
    assert ready is False
    assert telegram.values == []
