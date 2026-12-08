import asyncio
import ssl
from typing import Any

import aiohttp
import pytest

from llm.errors import (
    LLMAuthenticationError,
    LLMInvalidResponseError,
    LLMModelUnavailableError,
    LLMPermissionError,
    LLMRateLimitError,
    LLMTransientError,
    error_for_http_status,
)
from llm.providers.openai_compatible import OpenAICompatibleProvider
from llm.types import LLMRequest


class FakeResponse:
    def __init__(self, *, status: int = 200, data: Any = None, headers: dict | None = None):
        self.status = status
        self.data = data
        self.headers = headers or {}

    async def json(self) -> Any:
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


class ResponseContext:
    def __init__(self, response: FakeResponse):
        self.response = response

    async def __aenter__(self) -> FakeResponse:
        return self.response

    async def __aexit__(self, *_: object) -> None:
        return None


class FakeSession:
    def __init__(self, responses: list[FakeResponse]):
        self.responses = iter(responses)
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def post(self, url: str, **kwargs: object) -> ResponseContext:
        self.calls.append((url, kwargs))
        return ResponseContext(next(self.responses))

    async def close(self) -> None:
        self.closed = True


def request(*, structured: bool = False) -> LLMRequest:
    return LLMRequest(
        system_instructions="System boundary",
        user_content="User JSON",
        model="chosen-model",
        temperature=0.2,
        max_output_tokens=321,
        timeout_seconds=7,
        operation="vacancy_analysis",
        json_schema={"type": "object", "required": ["suitable"]} if structured else None,
    )


def test_openai_compatible_posts_only_to_chat_completions() -> None:
    session = FakeSession(
        [
            FakeResponse(
                data={
                    "id": "chat-1",
                    "model": "actual-model",
                    "choices": [
                        {"message": {"content": '{"suitable": true}'}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 3},
                }
            )
        ]
    )
    provider = OpenAICompatibleProvider(
        "https://provider.example/v1/", "dedicated-key", json_mode=True, session=session
    )

    result = asyncio.run(provider.complete(request(structured=True)))

    url, call = session.calls[0]
    assert url == "https://provider.example/v1/chat/completions"
    assert call["headers"] == {
        "Authorization": "Bearer dedicated-key",
        "Content-Type": "application/json",
    }
    assert call["json"] == {
        "model": "chosen-model",
        "messages": [
            {"role": "system", "content": "System boundary"},
            {"role": "user", "content": "User JSON"},
        ],
        "temperature": 0.2,
        "max_tokens": 321,
        "response_format": {"type": "json_object"},
    }
    assert result.request_id == "chat-1"
    assert result.model == "actual-model"
    assert result.input_tokens == 8
    assert result.output_tokens == 3


def test_openai_compatible_can_disable_best_effort_json_mode() -> None:
    session = FakeSession(
        [FakeResponse(data={"choices": [{"message": {"content": "{}"}}]})]
    )
    provider = OpenAICompatibleProvider(
        "https://provider.example/v1", "key", json_mode=False, session=session
    )

    asyncio.run(provider.complete(request(structured=True)))

    assert "response_format" not in session.calls[0][1]["json"]


def test_openai_compatible_adapter_reports_concrete_provider_name() -> None:
    session = FakeSession(
        [FakeResponse(data={"choices": [{"message": {"content": "OK"}}]})]
    )
    provider = OpenAICompatibleProvider(
        "https://api.groq.com/openai/v1",
        "secret",
        json_mode=False,
        name="groq",
        session=session,
    )

    result = asyncio.run(provider.complete(request()))

    assert result.provider == "groq"


def test_http_400_means_model_unavailable() -> None:
    assert isinstance(error_for_http_status(400), LLMModelUnavailableError)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, LLMAuthenticationError),
        (403, LLMPermissionError),
        (429, LLMRateLimitError),
        (500, LLMTransientError),
    ],
)
def test_http_statuses_are_normalized_without_response_content_or_key(
    status: int, expected: type[Exception]
) -> None:
    secret = "secret-response-or-key"
    session = FakeSession([FakeResponse(status=status, data={"error": secret})])
    provider = OpenAICompatibleProvider(
        "https://provider.example/v1", secret, json_mode=True, session=session
    )

    with pytest.raises(expected) as raised:
        asyncio.run(provider.complete(request()))

    assert secret not in str(raised.value)


def test_malformed_envelopes_are_rejected() -> None:
    session = FakeSession([FakeResponse(data={"unexpected": "secret-body"})])
    provider = OpenAICompatibleProvider(
        "https://provider.example/v1", "key", json_mode=True, session=session
    )

    with pytest.raises(LLMInvalidResponseError) as raised:
        asyncio.run(provider.complete(request()))

    assert "secret-body" not in str(raised.value)


def test_injected_sessions_are_not_closed() -> None:
    session = FakeSession([])
    provider = OpenAICompatibleProvider(
        "https://provider.example/v1", "key", json_mode=True, session=session
    )

    asyncio.run(provider.close())

    assert session.closed is False


def test_default_session_uses_verified_tls_connector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class StubSession:
        async def close(self) -> None:
            return None

    def make_session(**kwargs: object) -> StubSession:
        captured.update(kwargs)
        return StubSession()

    monkeypatch.setattr(aiohttp, "ClientSession", make_session)
    provider = OpenAICompatibleProvider(
        "https://provider.example/v1", "key", json_mode=True
    )

    async def create_session() -> None:
        provider._get_session()

    asyncio.run(create_session())

    connector = captured["connector"]
    assert isinstance(connector, aiohttp.TCPConnector)
    assert connector._ssl.verify_mode is ssl.CERT_REQUIRED
