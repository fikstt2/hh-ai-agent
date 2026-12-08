from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TypeVar

from pydantic import BaseModel

from llm.base import LLMProvider
from llm.errors import (
    LLMDailyLimitError,
    LLMError,
    LLMAuthenticationError,
    LLMInvalidResponseError,
    LLMModelUnavailableError,
    LLMNoAvailableKeysError,
    LLMPermissionError,
    LLMRateLimitError,
    LLMTimeoutError,
    LLMTransientError,
)
from llm.mistral_keys import MistralKeyManager
from llm.types import LLMRequest, LLMResponse


StructuredResult = TypeVar("StructuredResult", bound=BaseModel)
SwitchableError = (
    LLMAuthenticationError,
    LLMPermissionError,
    LLMRateLimitError,
    LLMTimeoutError,
    LLMTransientError,
    LLMInvalidResponseError,
    LLMModelUnavailableError,
    LLMNoAvailableKeysError,
)


class SessionLLMRouter:
    def __init__(
        self,
        mistral: MistralKeyManager,
        primary_model: str,
        fallbacks: tuple[tuple[str, str, LLMProvider], ...],
    ) -> None:
        self.mistral_keys = mistral
        self._providers = (("mistral", primary_model, mistral), *fallbacks)
        self._active_index = 0
        self._unavailable: set[int] = set()
        self._notify: Callable[[str], Awaitable[None]] | None = None
        self._confirm: Callable[[str, str, str], Awaitable[bool]] | None = None
        self._pause: Callable[[str], Awaitable[None]] | None = None
        self._closed = False

    @property
    def name(self) -> str:
        return self._providers[self._active_index][0]

    def set_telegram_handlers(
        self,
        notify: Callable[[str], Awaitable[None]],
        confirm: Callable[[str, str, str], Awaitable[bool]],
    ) -> None:
        self._notify = notify
        self._confirm = confirm

    def set_pause_handler(self, pause: Callable[[str], Awaitable[None]]) -> None:
        self._pause = pause

    async def _pause_session(self, error_type: str) -> None:
        if self._pause is not None:
            await self._pause(error_type)

    async def start_session(self) -> bool:
        self._active_index = 0
        self._unavailable.clear()
        checks = await self.mistral_keys.check_all()
        if any(result.error_type == "daily_limit" for result in checks):
            await self._pause_session(LLMDailyLimitError.category)
            return False
        if any(result.success for result in checks):
            if self._notify is not None:
                await self._notify("✅ Mistral работает. Сессия запущена.")
            return True
        error_type = next(
            (result.error_type for result in checks if result.error_type),
            LLMNoAvailableKeysError.category,
        )
        return await self._activate_next("mistral", error_type)

    async def generate_text(self, request: LLMRequest) -> LLMResponse:
        while True:
            _, model, provider = self._providers[self._active_index]
            try:
                return await provider.generate_text(replace(request, model=model))
            except LLMDailyLimitError as error:
                await self._pause_session(error.category)
                raise
            except SwitchableError as error:
                if not await self._activate_next(self.name, error.category):
                    raise

    async def generate_structured(
        self,
        request: LLMRequest,
        response_model: type[StructuredResult],
    ) -> tuple[LLMResponse, StructuredResult]:
        while True:
            _, model, provider = self._providers[self._active_index]
            try:
                return await provider.generate_structured(
                    replace(request, model=model), response_model
                )
            except LLMDailyLimitError as error:
                await self._pause_session(error.category)
                raise
            except SwitchableError as error:
                if not await self._activate_next(self.name, error.category):
                    raise

    async def _activate_next(self, current_provider: str, error_type: str) -> bool:
        current_index = self._active_index
        self._unavailable.add(current_index)
        return await self._offer_next(current_index, current_provider, error_type)

    async def _offer_next(
        self, current_index: int, current_provider: str, error_type: str
    ) -> bool:
        next_index = current_index + 1
        while next_index < len(self._providers) and next_index in self._unavailable:
            next_index += 1
        if next_index == len(self._providers) or self._confirm is None:
            await self._pause_session(error_type)
            return False

        next_name, next_model, provider = self._providers[next_index]
        if not await self._confirm(current_provider, next_name, error_type):
            return False
        try:
            await provider.generate_text(self._healthcheck_request(next_model))
        except SwitchableError as error:
            self._unavailable.add(next_index)
            return await self._offer_next(next_index, next_name, error.category)
        except LLMError as error:
            await self._pause_session(error.category)
            raise
        self._active_index = next_index
        return True

    @staticmethod
    def _healthcheck_request(model: str) -> LLMRequest:
        return LLMRequest(
            "Return only OK.", "Reply OK.", model, 0, 64, 30, "healthcheck"
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for _, _, provider in self._providers:
            await provider.close()
