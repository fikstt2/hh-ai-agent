import asyncio
import logging
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage

from ai_analyzer import SuitabilityResult, VacancyAnalyzer
from config import load_settings
from database import Database, VacancyStatus
from hh_client import (
    CompanyDetails,
    PageState,
    VacancyDetails,
    VacancySearchResult,
    VacancySummary,
)
from llm.errors import LLMAuthenticationError, LLMDailyLimitError, LLMTimeoutError
from llm.managed import ManagedLLMProvider
from llm.providers.fake import FakeProvider
from llm.types import LLMResponse
import main as main_module
from main import agent_loop, process_vacancy
from tests.test_config import VALID_ENV, write_profile
from tg_bot import AgentControl


NOW = datetime(2026, 7, 26, 9, 0, tzinfo=UTC)
SUMMARY = VacancySummary(
    "job-1", "Python developer", "https://example.com/vacancy/job-1", "Python"
)


class FakeHHClient:
    def __init__(
        self,
        details: VacancyDetails,
        company_details: CompanyDetails = CompanyDetails(),
    ):
        self.details = details
        self.company_details = company_details
        self.company_reads: list[str] = []

    async def read_vacancy(self, summary, captcha_solver=None):
        return self.details

    async def read_company_details(self, company_url: str) -> CompanyDetails:
        self.company_reads.append(company_url)
        return self.company_details


class FakeAnalyzer:
    async def assess(
        self, title: str, description: str, experience: str = "unknown"
    ) -> SuitabilityResult:
        return SuitabilityResult(
            suitable=True,
            role_match=True,
            seniority="junior",
            confidence=0.91,
            reason="Internal filter reason.",
            fit_points=[
                {"category": "Опыт", "text": "backend-сервисы."},
                {"category": "Формат", "text": "частичная удалённая занятость."},
            ],
        )

    async def generate_cover_letter(self, title: str, description: str) -> str:
        return "Safe local-profile letter"


class CountingAnalyzer(FakeAnalyzer):
    def __init__(self):
        self.assess_calls = 0

    async def assess(
        self, title: str, description: str, experience: str = "unknown"
    ) -> SuitabilityResult:
        self.assess_calls += 1
        return await super().assess(title, description, experience)


class DecisionAnalyzer(FakeAnalyzer):
    def __init__(self, *, role_match: bool, seniority: str):
        self.role_match = role_match
        self.seniority = seniority

    async def assess(
        self, title: str, description: str, experience: str = "unknown"
    ) -> SuitabilityResult:
        return SuitabilityResult(
            suitable=True,
            role_match=self.role_match,
            seniority=self.seniority,
            confidence=0.9,
            reason="Проверка завершена.",
            fit_points=[{"category": "Опыт", "text": "backend-сервисы."}],
        )


class FakeTelegram:
    def __init__(self):
        self.previews: list[tuple[str, bool]] = []
        self.previously_sent: list[bool] = []
        self.notifications: list[str] = []

    async def send_preview(
        self, vacancy, include_actions: bool, previously_sent: bool = False
    ):
        self.previews.append((vacancy.id, include_actions))
        self.previously_sent.append(previously_sent)

    async def notify(self, text: str):
        self.notifications.append(text)

    async def request_captcha(self, screenshot, title: str, timeout_seconds: int):
        return None


def settings(tmp_path: Path, mode: str):
    loaded = load_settings(
        profile_path=write_profile(tmp_path),
        environ={**VALID_ENV, "TG_USER_ID": "42", "APP_MODE": mode},
    )
    return replace(loaded, database_path=tmp_path / "agent.db")


def matching_details() -> VacancyDetails:
    return VacancyDetails(
        SUMMARY,
        PageState.VACANCY_LOADED,
        "Example",
        "Build Python services",
        employment_form="PART",
        work_format="REMOTE",
        location="Россия",
        experience="Опыт не требуется",
        company_url="https://hh.ru/employer/123",
    )


@pytest.mark.parametrize("recovers", [True, False])
def test_search_cycle_retries_failed_assessment_after_delay(
    tmp_path: Path, recovers: bool
) -> None:
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()
    delay = timedelta(minutes=app_settings.check_interval_minutes)

    class CycleHHClient(FakeHHClient):
        async def search_vacancies(self, *_args):
            return VacancySearchResult([SUMMARY], 1, 0)

        async def check_messages(self, _notifier):
            pass

    outcomes = [LLMTimeoutError() for _ in range(3)]
    if recovers:
        outcomes = [
            LLMTimeoutError(),
            LLMResponse(
                '{"suitable": true, "role_match": true, "seniority": "junior", '
                '"confidence": 0.91, "reason": "Есть нужный опыт."}', "fake", "model",
            ),
            LLMResponse("У меня есть опыт разработки на Python.", "fake", "model"),
        ]
    adapter = FakeProvider(outcomes)
    provider = ManagedLLMProvider(adapter, database, max_retries=0, max_requests_per_day=100)
    analyzer = VacancyAnalyzer(app_settings, provider)
    telegram = FakeTelegram()
    control = AgentControl()
    hh_client = CycleHHClient(matching_details())

    def cycle(at: datetime):
        return asyncio.run(main_module.run_search_cycle(
            app_settings, Database(app_settings.database_path), hh_client,
            analyzer, telegram, control, now_factory=lambda: at,
        ))

    first = cycle(NOW)
    assert first.rejected_by_llm == 0
    assert first.error_reasons == {"analysis_timeout": 1}
    assert database.get(SUMMARY.id).status is VacancyStatus.DISCOVERED
    database.init()
    cycle(NOW + delay - timedelta(seconds=1))
    assert len(adapter.requests) == 1

    control.paused = True
    cycle(NOW + delay)
    assert len(adapter.requests) == 1
    control.paused = False
    control.llm_ready = False
    cycle(NOW + delay)
    assert len(adapter.requests) == 1
    control.llm_ready = True

    cycle(NOW + delay)
    cycle(NOW + 2 * delay)
    cycle(NOW + 3 * delay)
    vacancy = database.get(SUMMARY.id)
    if recovers:
        assert [request.operation for request in adapter.requests] == [
            "vacancy_analysis", "vacancy_analysis", "cover_letter",
        ]
        assert vacancy.status is VacancyStatus.PENDING_APPROVAL
        assert vacancy.error_text == ""
        assert telegram.previews == [(SUMMARY.id, True)]
    else:
        assert len(adapter.requests) == 3
        assert vacancy.status is VacancyStatus.APPLY_FAILED
        assert vacancy.llm_decision is None
        assert vacancy.analysis_attempts == 3
        assert vacancy.error_text == "analysis_timeout"
        assert telegram.previews == []


def test_daily_limit_defers_assessment_without_spending_retry(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "dry_run")
    database = Database(app_settings.database_path)
    database.init()

    class DailyLimitAnalyzer(FakeAnalyzer):
        async def assess(self, *_args):
            raise LLMDailyLimitError()

    result = asyncio.run(process_vacancy(
        SUMMARY, app_settings, database, FakeHHClient(matching_details()),
        DailyLimitAnalyzer(), FakeTelegram(), now_factory=lambda: NOW,
    ))

    vacancy = database.get(SUMMARY.id)
    assert result.reason == "analysis_daily_limit"
    assert vacancy.status is VacancyStatus.DISCOVERED
    assert vacancy.analysis_attempts == 0
    assert database.unprocessed_discovered(now=NOW) == []


def test_run_shares_mistral_manager_and_assigns_telegram_notifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_settings = settings(tmp_path, "approval")
    captured: dict[str, object] = {}

    class FakeBackend:
        async def start(self):
            return object()

        async def close(self):
            return None

    manager = object()

    class FakeRouter:
        mistral_keys = manager

        def __init__(self):
            self.handlers = None

        def set_telegram_handlers(self, notify, confirm):
            self.handlers = (notify, confirm)

        def set_pause_handler(self, _pause):
            return None

        async def start_session(self):
            return True

        async def close(self):
            return None

    router = FakeRouter()

    class FakeHHClient:
        def __init__(self, *_args):
            pass

        async def ensure_login(self) -> bool:
            return True

    class FakeAnalyzer:
        def __init__(self, _settings, provider):
            captured["analyzer_provider"] = provider

        def validate_manual_cover_letter(self, text):
            return text

        async def rewrite_cover_letter(self, *_args):
            return "rewritten"

    class FakeTelegramService:
        def __init__(
            self,
            _settings,
            _database,
            _approval_service,
            _control,
            *,
            mistral_keys,
            **_kwargs,
        ):
            captured["telegram"] = self
            captured["telegram_manager"] = mistral_keys

        async def notify(self, _text: str) -> None:
            return None

        async def pause_for_llm(self, _error_type: str) -> None:
            return None

        async def request_provider_switch(self, _current, _next, _error) -> bool:
            return True

        async def start_polling(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    async def stop_before_services_start(polling, worker, _control) -> None:
        polling.close()
        worker.close()

    monkeypatch.setattr(main_module, "create_browser_backend", lambda _settings: FakeBackend())
    monkeypatch.setattr(main_module, "SessionLLMRouter", FakeRouter)
    monkeypatch.setattr(main_module, "create_llm_provider", lambda *_args: router)
    monkeypatch.setattr(main_module, "HHClient", FakeHHClient)
    monkeypatch.setattr(main_module, "VacancyAnalyzer", FakeAnalyzer)
    monkeypatch.setattr(main_module, "TelegramService", FakeTelegramService)
    monkeypatch.setattr(main_module, "_run_services", stop_before_services_start)

    asyncio.run(main_module.run(app_settings))

    telegram = captured["telegram"]
    assert captured["analyzer_provider"] is router
    assert captured["telegram_manager"] is manager
    assert router.handlers == (telegram.notify, telegram.request_provider_switch)


def test_run_starts_telegram_before_llm_check_and_search_after_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_settings = settings(tmp_path, "approval")
    events: list[str] = []

    class FakeBackend:
        async def start(self):
            return object()

        async def close(self):
            return None

    class FakeRouter:
        mistral_keys = object()

        def set_telegram_handlers(self, _notify, _confirm):
            events.append("handlers")

        def set_pause_handler(self, _pause):
            return None

        async def start_session(self) -> bool:
            events.append("healthcheck")
            return True

        async def close(self):
            events.append("llm_close")

    class FakeHHClient:
        def __init__(self, *_args):
            pass

        async def ensure_login(self) -> bool:
            return True

    class FakeAnalyzer:
        def __init__(self, *_args):
            pass

        def validate_manual_cover_letter(self, text):
            return text

        async def rewrite_cover_letter(self, *_args):
            return "rewritten"

    class FakeTelegramService:
        def __init__(self, *_args, **_kwargs):
            pass

        async def start_polling(self):
            events.append("polling")
            await asyncio.Event().wait()

        async def request_provider_switch(self, _current, _target, _error):
            return True

        async def notify(self, _text):
            return None

        async def pause_for_llm(self, _error_type):
            return None

        async def stop(self):
            return None

    router = FakeRouter()

    async def fake_agent_loop(*args):
        control = args[-1]
        assert control.llm_ready is True
        events.append("search")
        control.stop_event.set()

    monkeypatch.setattr(main_module, "create_browser_backend", lambda _settings: FakeBackend())
    monkeypatch.setattr(main_module, "SessionLLMRouter", FakeRouter)
    monkeypatch.setattr(main_module, "create_llm_provider", lambda *_args: router)
    monkeypatch.setattr(main_module, "HHClient", FakeHHClient)
    monkeypatch.setattr(main_module, "VacancyAnalyzer", FakeAnalyzer)
    monkeypatch.setattr(main_module, "TelegramService", FakeTelegramService)
    monkeypatch.setattr(main_module, "agent_loop", fake_agent_loop)

    asyncio.run(main_module.run(app_settings))

    assert events.index("polling") < events.index("healthcheck") < events.index("search")


def test_run_keeps_telegram_alive_when_no_llm_is_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_settings = settings(tmp_path, "approval")
    events: list[str] = []

    class FakeBackend:
        async def start(self):
            return object()

        async def close(self):
            return None

    class FakeRouter:
        mistral_keys = object()

        def set_telegram_handlers(self, _notify, _confirm):
            events.append("handlers")

        def set_pause_handler(self, _pause):
            return None

        async def start_session(self) -> bool:
            events.append("healthcheck")
            return False

        async def close(self):
            return None

    class FakeHHClient:
        def __init__(self, *_args):
            pass

        async def ensure_login(self) -> bool:
            return True

    class FakeAnalyzer:
        def __init__(self, *_args):
            pass

        def validate_manual_cover_letter(self, text):
            return text

        async def rewrite_cover_letter(self, *_args):
            return "rewritten"

    class FakeTelegramService:
        def __init__(self, *_args, **_kwargs):
            pass

        async def start_polling(self):
            events.append("polling")
            await asyncio.Event().wait()

        async def request_provider_switch(self, _current, _target, _error):
            return True

        async def notify(self, _text):
            return None

        async def pause_for_llm(self, _error_type):
            return None

        async def stop(self):
            return None

    router = FakeRouter()

    async def fake_agent_loop(*args):
        control = args[-1]
        assert control.paused is True
        assert control.llm_ready is False
        events.append("paused_loop")
        control.stop_event.set()

    monkeypatch.setattr(main_module, "create_browser_backend", lambda _settings: FakeBackend())
    monkeypatch.setattr(main_module, "SessionLLMRouter", FakeRouter)
    monkeypatch.setattr(main_module, "create_llm_provider", lambda *_args: router)
    monkeypatch.setattr(main_module, "HHClient", FakeHHClient)
    monkeypatch.setattr(main_module, "VacancyAnalyzer", FakeAnalyzer)
    monkeypatch.setattr(main_module, "TelegramService", FakeTelegramService)
    monkeypatch.setattr(main_module, "agent_loop", fake_agent_loop)

    asyncio.run(main_module.run(app_settings))

    assert events.index("polling") < events.index("healthcheck") < events.index("paused_loop")
    assert "search" not in events


def test_dry_run_records_and_previews_without_pending_actions(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "dry_run")
    database = Database(app_settings.database_path)
    database.init()
    telegram = FakeTelegram()
    details = matching_details()

    asyncio.run(
        process_vacancy(
            SUMMARY,
            app_settings,
            database,
            FakeHHClient(details),
            FakeAnalyzer(),
            telegram,
            now_factory=lambda: NOW,
        )
    )

    vacancy = database.get("job-1")
    assert vacancy.status is VacancyStatus.DISCOVERED
    assert vacancy.cover_letter == "Safe local-profile letter"
    assert vacancy.llm_reason == "Internal filter reason."
    assert vacancy.fit_summary == (
        "Опыт: backend-сервисы.\nФормат: частичная удалённая занятость."
    )
    assert telegram.previews == [("job-1", False)]


def test_approval_mode_records_pending_and_sends_actions(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()
    telegram = FakeTelegram()
    details = matching_details()

    asyncio.run(
        process_vacancy(
            SUMMARY,
            app_settings,
            database,
            FakeHHClient(details),
            FakeAnalyzer(),
            telegram,
            now_factory=lambda: NOW,
        )
    )

    vacancy = database.get("job-1")
    assert vacancy.status is VacancyStatus.PENDING_APPROVAL
    assert vacancy.llm_reason == "Internal filter reason."
    assert vacancy.fit_summary == (
        "Опыт: backend-сервисы.\nФормат: частичная удалённая занятость."
    )
    assert telegram.previews == [("job-1", True)]


def test_pending_vacancy_is_resent_without_hh_or_llm_calls(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()
    assert database.discover(
        job_id=SUMMARY.id,
        title=SUMMARY.title,
        company="Example",
        url=SUMMARY.url,
        description_hash="hash",
        search_query=SUMMARY.search_query,
        discovered_at=NOW,
    )
    assert database.request_approval(
        job_id=SUMMARY.id,
        cover_letter="Saved letter",
        llm_decision=True,
        llm_reason="Relevant",
        confidence=0.9,
        now=NOW,
    )
    telegram = FakeTelegram()

    class NoReadHHClient(FakeHHClient):
        async def read_vacancy(self, summary, captcha_solver=None):
            raise AssertionError("repeat must use saved vacancy")

    class NoAnalyze(FakeAnalyzer):
        async def assess(self, *args, **kwargs):
            raise AssertionError("repeat must not run LLM")

    result = asyncio.run(
        process_vacancy(
            replace(SUMMARY, previously_sent=True),
            app_settings,
            database,
            NoReadHHClient(matching_details()),
            NoAnalyze(),
            telegram,
            now_factory=lambda: NOW,
        )
    )

    assert result.outcome == "telegram_card"
    assert database.get(SUMMARY.id).status is VacancyStatus.PENDING_APPROVAL
    assert telegram.previews == [(SUMMARY.id, True)]
    assert telegram.previously_sent == [True]


def test_repeat_preview_error_keeps_pending_status(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()
    assert database.discover(
        job_id=SUMMARY.id,
        title=SUMMARY.title,
        company="Example",
        url=SUMMARY.url,
        description_hash="hash",
        search_query=SUMMARY.search_query,
        discovered_at=NOW,
    )
    assert database.request_approval(
        job_id=SUMMARY.id,
        cover_letter="Saved letter",
        llm_decision=True,
        llm_reason="Relevant",
        confidence=0.9,
        now=NOW,
    )

    class FailingTelegram(FakeTelegram):
        async def send_preview(
            self, vacancy, include_actions: bool, previously_sent: bool = False
        ):
            raise TelegramNetworkError(
                method=SendMessage(chat_id=42, text="preview"),
                message="offline",
            )

    result = asyncio.run(
        process_vacancy(
            replace(SUMMARY, previously_sent=True),
            app_settings,
            database,
            FakeHHClient(matching_details()),
            FakeAnalyzer(),
            FailingTelegram(),
            now_factory=lambda: NOW,
        )
    )

    assert result.outcome == "other_error"
    assert result.reason == "telegram_error"
    assert database.get(SUMMARY.id).status is VacancyStatus.PENDING_APPROVAL


def test_pending_vacancy_is_resent_once_per_search_cycle(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "approval")
    app_settings = replace(
        app_settings,
        profile=replace(
            app_settings.profile,
            hh=replace(
                app_settings.profile.hh,
                search_queries=("first", "second"),
            ),
        ),
    )
    database = Database(app_settings.database_path)
    database.init()
    assert database.discover(
        job_id=SUMMARY.id,
        title=SUMMARY.title,
        company="Example",
        url=SUMMARY.url,
        description_hash="hash",
        search_query=SUMMARY.search_query,
        discovered_at=NOW,
    )
    assert database.request_approval(
        job_id=SUMMARY.id,
        cover_letter="Saved letter",
        llm_decision=True,
        llm_reason="Relevant",
        confidence=0.9,
        now=NOW,
    )
    repeated = replace(SUMMARY, previously_sent=True)

    class RepeatedHHClient(FakeHHClient):
        async def search_vacancies(self, *_args):
            return VacancySearchResult([repeated], 1, 1)

        async def check_messages(self, _notifier):
            return None

    telegram = FakeTelegram()
    run = asyncio.run(
        main_module.run_search_cycle(
            app_settings,
            database,
            RepeatedHHClient(matching_details()),
            FakeAnalyzer(),
            telegram,
            AgentControl(),
            now_factory=lambda: NOW,
        )
    )

    assert telegram.previews == [(SUMMARY.id, True)]
    assert run.new_vacancies == 0


def test_search_cycle_expires_only_approved_permissions(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()
    for job_id in ("pending", "approved"):
        assert database.discover(
            job_id=job_id,
            title="Python developer",
            company="Example",
            url=f"https://example.com/vacancy/{job_id}",
            description_hash=job_id,
            search_query="Python",
            discovered_at=NOW - timedelta(hours=2),
        )
        assert database.request_approval(
            job_id=job_id,
            cover_letter="Letter",
            llm_decision=True,
            llm_reason="Relevant",
            confidence=0.9,
            now=NOW - timedelta(hours=2),
        )
    assert database.approve("approved", 42, 42, NOW - timedelta(hours=1), 30)

    class EmptyHHClient(FakeHHClient):
        async def search_vacancies(self, *_args):
            return VacancySearchResult([], 0, 0)

        async def check_messages(self, _notifier):
            return None

    asyncio.run(
        main_module.run_search_cycle(
            app_settings,
            database,
            EmptyHHClient(matching_details()),
            FakeAnalyzer(),
            FakeTelegram(),
            AgentControl(),
            now_factory=lambda: NOW,
        )
    )

    assert database.get("pending").status is VacancyStatus.PENDING_APPROVAL
    assert database.get("approved").status is VacancyStatus.EXPIRED


def test_matching_vacancy_reads_company_once_and_persists_details(
    tmp_path: Path,
) -> None:
    app_settings = settings(tmp_path, "dry_run")
    database = Database(app_settings.database_path)
    database.init()
    hh_client = FakeHHClient(matching_details(), CompanyDetails(4.7, 128))

    asyncio.run(
        process_vacancy(
            SUMMARY,
            app_settings,
            database,
            hh_client,
            FakeAnalyzer(),
            FakeTelegram(),
            now_factory=lambda: NOW,
        )
    )

    vacancy = database.get(SUMMARY.id)
    assert hh_client.company_reads == ["https://hh.ru/employer/123"]
    assert vacancy.company_url == "https://hh.ru/employer/123"
    assert vacancy.company_rating == 4.7
    assert vacancy.company_reviews_count == 128
    assert vacancy.employment_form == "PART"
    assert vacancy.work_format == "REMOTE"


def test_browser_read_error_is_scheduled_for_retry(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "dry_run")
    database = Database(app_settings.database_path)
    database.init()
    telegram = FakeTelegram()
    details = VacancyDetails(
        SUMMARY, PageState.NETWORK_ERROR, error="navigation failed"
    )

    asyncio.run(
        process_vacancy(
            SUMMARY,
            app_settings,
            database,
            FakeHHClient(details),
            FakeAnalyzer(),
            telegram,
            now_factory=lambda: NOW,
        )
    )

    vacancy = database.get("job-1")
    assert vacancy.status is VacancyStatus.DISCOVERED
    assert vacancy.analysis_retry_at is not None
    assert "navigation failed" in vacancy.error_text


def test_llm_authentication_error_records_failure_without_requesting_approval(
    tmp_path: Path,
) -> None:
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()
    provider = ManagedLLMProvider(
        FakeProvider([LLMAuthenticationError()]),
        database,
        max_retries=1,
        max_requests_per_day=100,
    )
    telegram = FakeTelegram()
    details = matching_details()

    asyncio.run(
        process_vacancy(
            SUMMARY,
            app_settings,
            database,
            FakeHHClient(details),
            VacancyAnalyzer(app_settings, provider),
            telegram,
            now_factory=lambda: NOW,
        )
    )

    vacancy = database.get("job-1")
    assert vacancy.status is VacancyStatus.APPLY_FAILED
    assert vacancy.llm_decision is None
    assert vacancy.error_text == "analysis_authentication"
    assert vacancy.analysis_retry_at is None
    assert vacancy.cover_letter == ""
    assert telegram.previews == []


def test_cli_reports_configuration_error_without_traceback(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "main.py",
            "--check-config",
            "--env-file",
            str(tmp_path / "missing.env"),
            "--profile",
            str(tmp_path / "missing.yaml"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert result.stderr.startswith("Configuration error:")
    assert "Traceback" not in result.stderr


def test_run_injects_only_cover_letter_callbacks_into_telegram(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_settings = settings(tmp_path, "approval")
    callbacks: dict[str, object] = {}

    class FakeBackend:
        async def start(self):
            return object()

        async def close(self):
            return None

    class FakeProvider:
        async def close(self):
            return None

    class FakeHHClient:
        def __init__(self, *_args):
            pass

        async def ensure_login(self) -> bool:
            return True

    class FakeTelegramService:
        def __init__(
            self,
            _settings,
            _database,
            _approval_service,
            _control,
            *,
            mistral_keys=None,
            validate_cover_letter,
            rewrite_cover_letter,
        ):
            callbacks["mistral_keys"] = mistral_keys
            callbacks["validate"] = validate_cover_letter
            callbacks["rewrite"] = rewrite_cover_letter

        async def start_polling(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    async def stop_before_services_start(polling, worker, _control) -> None:
        polling.close()
        worker.close()

    monkeypatch.setattr(main_module, "create_browser_backend", lambda _settings: FakeBackend())
    monkeypatch.setattr(main_module, "create_llm_provider", lambda *_args: FakeProvider())
    monkeypatch.setattr(main_module, "HHClient", FakeHHClient)
    monkeypatch.setattr(main_module, "TelegramService", FakeTelegramService)
    monkeypatch.setattr(main_module, "_run_services", stop_before_services_start)

    asyncio.run(main_module.run(app_settings))

    assert callbacks["validate"].__name__ == "validate_manual_cover_letter"
    assert callbacks["rewrite"].__name__ == "rewrite_cover_letter"
    assert callbacks["validate"].__self__ is callbacks["rewrite"].__self__
    assert callbacks["mistral_keys"] is None


def test_service_shutdown_stops_worker_cooperatively() -> None:
    events: list[str] = []

    async def exercise() -> None:
        control = AgentControl()
        worker_started = asyncio.Event()

        async def worker() -> None:
            worker_started.set()
            await control.stop_event.wait()
            events.append("worker_stopped")

        async def polling() -> None:
            await worker_started.wait()
            events.append("polling_stopped")

        await main_module._run_services(polling(), worker(), control)
        events.append("services_returned")

    asyncio.run(exercise())

    assert events == ["polling_stopped", "worker_stopped", "services_returned"]


def test_cancelled_polling_stops_worker_cooperatively() -> None:
    events: list[str] = []

    async def exercise() -> None:
        control = AgentControl()
        worker_started = asyncio.Event()

        async def worker() -> None:
            worker_started.set()
            await control.stop_event.wait()
            events.append("worker_stopped")

        async def polling() -> None:
            await worker_started.wait()
            events.append("polling_cancelled")
            raise asyncio.CancelledError

        await main_module._run_services(polling(), worker(), control)
        events.append("services_returned")

    asyncio.run(exercise())

    assert events == ["polling_cancelled", "worker_stopped", "services_returned"]


def test_polling_failure_stops_worker_before_propagating() -> None:
    events: list[str] = []

    async def exercise() -> None:
        control = AgentControl()
        worker_started = asyncio.Event()

        async def worker() -> None:
            worker_started.set()
            await control.stop_event.wait()
            events.append("worker_stopped")

        async def polling() -> None:
            await worker_started.wait()
            events.append("polling_failed")
            raise RuntimeError("polling failed")

        await main_module._run_services(polling(), worker(), control)

    with pytest.raises(RuntimeError, match="polling failed"):
        asyncio.run(exercise())

    assert events == ["polling_failed", "worker_stopped"]


def test_interrupted_discovered_vacancy_is_resumed(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "dry_run")
    database = Database(app_settings.database_path)
    database.init()
    assert database.discover(
        job_id=SUMMARY.id,
        title=SUMMARY.title,
        company="Example",
        url=SUMMARY.url,
        description_hash="abc123",
        search_query=SUMMARY.search_query,
        discovered_at=NOW,
    )
    telegram = FakeTelegram()
    details = matching_details()

    asyncio.run(
        process_vacancy(
            SUMMARY,
            app_settings,
            database,
            FakeHHClient(details),
            FakeAnalyzer(),
            telegram,
            now_factory=lambda: NOW,
        )
    )

    assert database.get(SUMMARY.id).llm_decision is True
    assert telegram.previews == [(SUMMARY.id, False)]


def test_agent_loop_resumes_interrupted_rows_before_search(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "dry_run")
    database = Database(app_settings.database_path)
    database.init()
    assert database.discover(
        job_id=SUMMARY.id,
        title=SUMMARY.title,
        company="Example",
        url=SUMMARY.url,
        description_hash="abc123",
        search_query=SUMMARY.search_query,
        discovered_at=NOW,
    )
    control = AgentControl()

    class LoopHHClient(FakeHHClient):
        def __init__(self, details: VacancyDetails):
            super().__init__(details)
            self.search_calls = 0

        async def search_vacancies(self, *_args):
            self.search_calls += 1
            control.stop_event.set()
            control.wake_event.set()
            return []

        async def check_messages(self, _notifier):
            return None

    class StopAfterPreviewTelegram(FakeTelegram):
        async def send_preview(
            self, vacancy, include_actions: bool, previously_sent: bool = False
        ):
            await super().send_preview(vacancy, include_actions, previously_sent)
            control.stop_event.set()
            control.wake_event.set()

    details = matching_details()
    hh_client = LoopHHClient(details)
    telegram = StopAfterPreviewTelegram()

    asyncio.run(
        agent_loop(
            app_settings,
            database,
            hh_client,
            FakeAnalyzer(),
            telegram,
            control,
        )
    )

    assert telegram.previews == [(SUMMARY.id, False)]
    assert hh_client.search_calls == 0


def test_agent_loop_schedules_from_saved_cycle_finish_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_settings = settings(tmp_path, "dry_run")
    database = Database(app_settings.database_path)
    database.init()
    control = AgentControl()
    finished_at = NOW + timedelta(seconds=12)
    observed_next_runs: list[datetime | None] = []

    async def fake_run_search_cycle(*_args, **_kwargs):
        database.save_search_run(
            started_at=NOW,
            finished_at=finished_at,
            state="completed",
            query_count=0,
            found_results=0,
            new_vacancies=0,
            duplicates=0,
            rejected_by_filter=0,
            rejected_by_llm=0,
            telegram_cards=0,
            error_count=0,
            rejection_reasons={},
            error_reasons={},
        )

        async def stop_after_scheduling() -> None:
            while control.next_run_at is None:
                await asyncio.sleep(0)
            observed_next_runs.append(control.next_run_at)
            control.stop_event.set()
            control.wake_event.set()

        asyncio.create_task(stop_after_scheduling())
        return database.latest_search_run()

    monkeypatch.setattr(main_module, "run_search_cycle", fake_run_search_cycle)

    asyncio.run(
        agent_loop(
            app_settings,
            database,
            FakeHHClient(matching_details()),
            FakeAnalyzer(),
            FakeTelegram(),
            control,
        )
    )

    assert observed_next_runs == [
        finished_at + timedelta(minutes=app_settings.check_interval_minutes)
    ]


def test_full_time_is_rejected_before_llm(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()
    details = replace(matching_details(), employment_form="FULL")
    analyzer = CountingAnalyzer()
    telegram = FakeTelegram()

    hh_client = FakeHHClient(details)
    result = asyncio.run(
        process_vacancy(
            SUMMARY,
            app_settings,
            database,
            hh_client,
            analyzer,
            telegram,
            now_factory=lambda: NOW,
        )
    )

    vacancy = database.get(SUMMARY.id)
    assert vacancy.status is VacancyStatus.REJECTED_BY_FILTER
    assert vacancy.llm_reason == "employment_form=FULL"
    assert result.outcome == "rejected_by_filter"
    assert result.reason == "employment_form=FULL"
    assert result.page_state is PageState.VACANCY_LOADED
    assert analyzer.assess_calls == 0
    assert hh_client.company_reads == []
    assert telegram.previews == []


def test_unknown_metadata_stays_rejected_and_is_reported(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()
    details = replace(matching_details(), employment_form="unknown")

    result = asyncio.run(
        process_vacancy(
            SUMMARY,
            app_settings,
            database,
            FakeHHClient(details),
            CountingAnalyzer(),
            FakeTelegram(),
            now_factory=lambda: NOW,
        )
    )

    assert database.get(SUMMARY.id).status is VacancyStatus.REJECTED_BY_FILTER
    assert result.outcome == "rejected_by_filter"
    assert result.metadata_unknown is True


@pytest.mark.parametrize("mode", ["dry_run", "approval"])
def test_preview_error_is_safe_and_counted_as_telegram_error(
    tmp_path: Path, mode: str
) -> None:
    app_settings = settings(tmp_path, mode)
    database = Database(app_settings.database_path)
    database.init()

    class FailingPreviewTelegram(FakeTelegram):
        async def send_preview(
            self, vacancy, include_actions: bool, previously_sent: bool = False
        ):
            raise TelegramNetworkError(
                method=SendMessage(chat_id=42, text="preview"),
                message="offline",
            )

    result = asyncio.run(
        process_vacancy(
            SUMMARY,
            app_settings,
            database,
            FakeHHClient(matching_details()),
            FakeAnalyzer(),
            FailingPreviewTelegram(),
            now_factory=lambda: NOW,
        )
    )

    assert result.outcome == "other_error"
    assert result.reason == "telegram_error"
    vacancy = database.get(SUMMARY.id)
    assert vacancy.status is VacancyStatus.DISCOVERED
    assert vacancy.llm_decision is True
    assert vacancy.cover_letter


@pytest.mark.parametrize("mode", ["dry_run", "approval"])
def test_failed_preview_retries_only_delivery_after_reopening_database(
    tmp_path: Path, mode: str
) -> None:
    app_settings = settings(tmp_path, mode)
    database = Database(app_settings.database_path)
    database.init()
    analyzer = CountingAnalyzer()
    hh = FakeHHClient(matching_details())
    failure_at = NOW + timedelta(seconds=20)
    moment = NOW

    class RetryTelegram(FakeTelegram):
        cards = []

        async def send_preview(self, vacancy, include_actions, previously_sent=False):
            nonlocal moment
            self.cards.append(vacancy)
            await super().send_preview(vacancy, include_actions, previously_sent)
            if len(self.cards) == 1:
                moment = failure_at
                raise TelegramNetworkError(
                    method=SendMessage(chat_id=42, text="preview"), message="offline"
                )

    telegram = RetryTelegram()
    first = asyncio.run(process_vacancy(
        SUMMARY, app_settings, database, hh, analyzer, telegram, now_factory=lambda: moment,
    ))
    assert first.reason == "telegram_error"

    class NoVacancyRead(FakeHHClient):
        async def read_vacancy(self, *args):
            raise AssertionError("preview retry must not reread the vacancy")

        async def search_vacancies(self, *args):
            return VacancySearchResult([], 0, 0)

        async def check_messages(self, *args):
            pass

    reopened = Database(app_settings.database_path)
    reopened.init()
    assert not reopened.approve(
        SUMMARY.id, 42, 42, NOW, 30, approval_revision=telegram.cards[0].approval_revision
    )
    delay = timedelta(minutes=app_settings.check_interval_minutes)
    due = failure_at + delay
    retry_hh = NoVacancyRead(matching_details())
    for moment, expected_count in [(NOW + delay, 1), (due, 2), (due, 2)]:
        asyncio.run(main_module.run_search_cycle(
            app_settings, reopened, retry_hh, analyzer, telegram, AgentControl(),
            now_factory=lambda: moment,
        ))
        assert len(telegram.cards) == expected_count

    first_card, second_card = telegram.cards
    assert first_card.cover_letter == second_card.cover_letter
    assert first_card.fit_summary == second_card.fit_summary
    assert first_card.confidence == second_card.confidence
    assert telegram.previews == [(SUMMARY.id, mode == "approval")] * 2
    assert analyzer.assess_calls == 1
    if mode == "approval":
        assert not reopened.approve(
            SUMMARY.id, 42, 42, due, 30, approval_revision=first_card.approval_revision
        )
        assert reopened.approve(
            SUMMARY.id, 42, 42, due, 30, approval_revision=second_card.approval_revision
        )


def test_preview_delivery_stops_after_bounded_attempts(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()
    analyzer = CountingAnalyzer()

    class OfflineTelegram(FakeTelegram):
        async def send_preview(self, vacancy, include_actions, previously_sent=False):
            await super().send_preview(vacancy, include_actions, previously_sent)
            raise TelegramNetworkError(
                method=SendMessage(chat_id=42, text="preview"), message="offline"
            )

    telegram = OfflineTelegram()
    for index in range(main_module.PROCESSING_MAX_ATTEMPTS + 2):
        asyncio.run(process_vacancy(
            SUMMARY, app_settings, database, FakeHHClient(matching_details()), analyzer,
            telegram, now_factory=lambda: NOW + timedelta(
                minutes=index * app_settings.check_interval_minutes
            ),
        ))
        database = Database(app_settings.database_path)
        database.init()

    assert len(telegram.previews) == main_module.PROCESSING_MAX_ATTEMPTS
    assert analyzer.assess_calls == 1
    vacancy = database.get(SUMMARY.id)
    assert vacancy.status is VacancyStatus.APPLY_FAILED
    assert vacancy.llm_decision is True and vacancy.cover_letter
    assert not database.approve(SUMMARY.id, 42, 42, NOW, 30)


def test_search_cycle_without_cards_saves_stats_and_notifies_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="main")
    app_settings = settings(tmp_path, "dry_run")
    database = Database(app_settings.database_path)
    database.init()
    control = AgentControl()
    telegram = FakeTelegram()

    class CycleHHClient(FakeHHClient):
        async def search_vacancies(self, *_args):
            return VacancySearchResult([SUMMARY], 3, 2)

        async def check_messages(self, _notifier):
            return None

    hh_client = CycleHHClient(
        replace(matching_details(), employment_form="FULL")
    )

    asyncio.run(
        main_module.run_search_cycle(
            app_settings,
            database,
            hh_client,
            CountingAnalyzer(),
            telegram,
            control,
            now_factory=lambda: NOW,
        )
    )

    run = database.latest_search_run()
    assert run is not None
    assert run.state == "completed"
    assert run.query_count == 1
    assert run.found_results == 3
    assert run.new_vacancies == 1
    assert run.duplicates == 2
    assert run.rejected_by_filter == 1
    assert run.telegram_cards == 0
    assert len(telegram.notifications) == 1
    assert "карточек: 0" in telegram.notifications[0]
    assert "search_cycle_started queries=1" in caplog.messages
    assert "search_query_started query='Python developer'" in caplog.messages
    assert (
        "search_query_finished query='Python developer' found=3 new=1 duplicates=2"
        in caplog.messages
    )
    assert "search_cycle_finished state=completed cards=0 errors=0" in caplog.messages


def test_zero_card_notification_uses_saved_run_and_reports_search_error(
    tmp_path: Path,
) -> None:
    app_settings = settings(tmp_path, "dry_run")
    database = Database(app_settings.database_path)
    database.init()
    control = AgentControl()

    class SearchErrorHHClient(FakeHHClient):
        async def search_vacancies(self, *_args):
            return VacancySearchResult(
                [SUMMARY], 1, 0, "search_error:TimeoutError"
            )

        async def check_messages(self, _notifier):
            return None

    class InspectingTelegram(FakeTelegram):
        def __init__(self):
            super().__init__()
            self.run_seen_during_notify = None

        async def notify(self, text: str):
            self.run_seen_during_notify = database.latest_search_run()
            await super().notify(text)

    telegram = InspectingTelegram()
    asyncio.run(
        main_module.run_search_cycle(
            app_settings,
            database,
            SearchErrorHHClient(
                replace(matching_details(), employment_form="FULL")
            ),
            CountingAnalyzer(),
            telegram,
            control,
            now_factory=lambda: NOW,
        )
    )

    assert telegram.run_seen_during_notify is not None
    assert "employment_form=1" in telegram.notifications[0]
    assert "search_error:TimeoutError=1" in telegram.notifications[0]


def test_search_errors_open_breaker_after_success_resets_sequence(
    tmp_path: Path,
) -> None:
    app_settings = settings(tmp_path, "dry_run")
    database = Database(app_settings.database_path)
    database.init()
    control = AgentControl()
    control.consecutive_search_errors = 2
    telegram = FakeTelegram()

    class SequencedSearchHHClient(FakeHHClient):
        def __init__(self):
            super().__init__(matching_details())
            self.results = [
                VacancySearchResult([], 0, 0),
                VacancySearchResult([], 0, 0, "search_error:TimeoutError"),
                VacancySearchResult([], 0, 0, "search_error:TimeoutError"),
                VacancySearchResult([], 0, 0, "search_error:TimeoutError"),
            ]

        async def search_vacancies(self, *_args):
            return self.results.pop(0)

        async def check_messages(self, _notifier):
            return None

    hh_client = SequencedSearchHHClient()
    for _ in range(4):
        asyncio.run(
            main_module.run_search_cycle(
                app_settings,
                database,
                hh_client,
                CountingAnalyzer(),
                telegram,
                control,
                now_factory=lambda: NOW,
            )
        )

    run = database.latest_search_run()
    assert control.consecutive_search_errors == 3
    assert control.paused is True
    assert control.circuit_reason == "search_errors"
    assert run is not None
    assert run.state == "paused_by_circuit_breaker"
    assert sum(
        "Поиск приостановлен" in item for item in telegram.notifications
    ) == 1


def test_notification_failure_is_added_to_saved_search_run(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "dry_run")
    database = Database(app_settings.database_path)
    database.init()

    class EmptyHHClient(FakeHHClient):
        async def search_vacancies(self, *_args):
            return VacancySearchResult([], 0, 0)

        async def check_messages(self, _notifier):
            return None

    class FailingNotificationTelegram(FakeTelegram):
        async def notify(self, text: str):
            raise TelegramNetworkError(
                method=SendMessage(chat_id=42, text=text),
                message="offline",
            )

    result = asyncio.run(
        main_module.run_search_cycle(
            app_settings,
            database,
            EmptyHHClient(matching_details()),
            CountingAnalyzer(),
            FailingNotificationTelegram(),
            AgentControl(),
            now_factory=lambda: NOW,
        )
    )

    assert result.error_count == 1
    assert result.error_reasons == {"telegram_error": 1}
    assert result.last_safe_error == "telegram_error"


def test_search_cycle_breaker_stops_remaining_work_and_notifies_once(
    tmp_path: Path,
) -> None:
    app_settings = settings(tmp_path, "dry_run")
    app_settings = replace(
        app_settings,
        profile=replace(
            app_settings.profile,
            hh=replace(
                app_settings.profile.hh,
                search_queries=("first", "second"),
            ),
        ),
    )
    database = Database(app_settings.database_path)
    database.init()
    control = AgentControl()
    telegram = FakeTelegram()
    summaries = [
        VacancySummary(str(index), f"Vacancy {index}", f"https://hh.ru/{index}", "first")
        for index in range(1, 7)
    ]

    class BreakingHHClient(FakeHHClient):
        def __init__(self):
            super().__init__(matching_details())
            self.search_calls: list[str] = []
            self.processed_ids: list[str] = []

        async def search_vacancies(self, query, *_args):
            self.search_calls.append(query)
            return VacancySearchResult(summaries, 6, 0)

        async def read_vacancy(self, summary, captcha_solver=None):
            self.processed_ids.append(summary.id)
            return replace(
                matching_details(),
                summary=summary,
                employment_form="unknown",
            )

        async def check_messages(self, _notifier):
            raise AssertionError("messages must not be checked after breaker")

    hh_client = BreakingHHClient()

    asyncio.run(
        main_module.run_search_cycle(
            app_settings,
            database,
            hh_client,
            CountingAnalyzer(),
            telegram,
            control,
            now_factory=lambda: NOW,
        )
    )

    run = database.latest_search_run()
    assert hh_client.processed_ids == ["1", "2", "3", "4", "5"]
    assert hh_client.search_calls == ["first"]
    assert control.paused is True
    assert control.circuit_reason == "metadata_unknown_ratio"
    assert run is not None
    assert run.state == "paused_by_circuit_breaker"
    assert run.rejected_by_filter == 5
    assert run.telegram_cards == 0
    assert len(telegram.notifications) == 1
    assert "/diagnostics" in telegram.notifications[0]
    assert "/resume" in telegram.notifications[0]


def test_mass_captcha_failure_sends_only_breaker_notification(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "dry_run")
    database = Database(app_settings.database_path)
    database.init()
    control = AgentControl()
    telegram = FakeTelegram()
    summaries = [
        VacancySummary(str(index), f"Vacancy {index}", f"https://hh.ru/{index}", "Python")
        for index in range(1, 7)
    ]

    class CaptchaHHClient(FakeHHClient):
        async def search_vacancies(self, *_args):
            return VacancySearchResult(summaries, 6, 0)

        async def read_vacancy(self, summary, captcha_solver=None):
            return replace(
                matching_details(),
                summary=summary,
                state=PageState.CAPTCHA_DETECTED,
            )

    asyncio.run(
        main_module.run_search_cycle(
            app_settings,
            database,
            CaptchaHHClient(matching_details()),
            CountingAnalyzer(),
            telegram,
            control,
            now_factory=lambda: NOW,
        )
    )

    assert control.circuit_reason == "technical_failure_ratio"
    assert len(telegram.notifications) == 1
    assert "/diagnostics" in telegram.notifications[0]


@pytest.mark.parametrize(
    ("role_match", "seniority"),
    [(False, "junior"), (True, "other"), (True, "unknown")],
)
def test_role_or_seniority_mismatch_is_rejected_without_preview(
    tmp_path: Path, role_match: bool, seniority: str
) -> None:
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()
    telegram = FakeTelegram()

    hh_client = FakeHHClient(matching_details())
    asyncio.run(
        process_vacancy(
            SUMMARY,
            app_settings,
            database,
            hh_client,
            DecisionAnalyzer(role_match=role_match, seniority=seniority),
            telegram,
            now_factory=lambda: NOW,
        )
    )

    vacancy = database.get(SUMMARY.id)
    assert vacancy.status is VacancyStatus.REJECTED_BY_LLM
    assert vacancy.fit_summary == ""
    assert hh_client.company_reads == []
    assert telegram.previews == []


def test_breaker_waits_for_minimum_sample(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "dry_run")
    stats = main_module.SearchRunStats()
    for _ in range(4):
        stats.record(
            main_module.VacancyProcessResult(
                "rejected_by_filter",
                page_state=PageState.VACANCY_LOADED,
                metadata_unknown=True,
            )
        )

    assert stats.circuit_reason(app_settings) == ""


def test_filter_reasons_are_aggregated_by_safe_category() -> None:
    stats = main_module.SearchRunStats()
    stats.record(
        main_module.VacancyProcessResult(
            "rejected_by_filter",
            "hybrid_location=Москва",
            PageState.VACANCY_LOADED,
        )
    )
    stats.record(
        main_module.VacancyProcessResult(
            "rejected_by_filter",
            "hybrid_location=Оренбург",
            PageState.VACANCY_LOADED,
        )
    )
    stats.record(
        main_module.VacancyProcessResult(
            "rejected_by_filter",
            "employment_form=unknown",
            PageState.VACANCY_LOADED,
            metadata_unknown=True,
        )
    )

    assert stats.rejection_reasons == {
        "hybrid_location": 2,
        "metadata_unknown": 1,
    }


def test_breaker_opens_at_eighty_percent_unknown(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "dry_run")
    stats = main_module.SearchRunStats()
    for unknown in (True, True, True, True, False):
        stats.record(
            main_module.VacancyProcessResult(
                "rejected_by_filter",
                page_state=PageState.VACANCY_LOADED,
                metadata_unknown=unknown,
            )
        )

    assert stats.circuit_reason(app_settings) == "metadata_unknown_ratio"


def test_breaker_opens_after_consecutive_structure_errors(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "dry_run")
    stats = main_module.SearchRunStats()
    for _ in range(3):
        stats.record(
            main_module.VacancyProcessResult(
                "other_error", page_state=PageState.PAGE_STRUCTURE_CHANGED
            )
        )

    assert stats.circuit_reason(app_settings) == "page_structure_changed"


def test_breaker_opens_for_mass_technical_failures(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "dry_run")
    stats = main_module.SearchRunStats()
    for state in (
        PageState.ACCESS_DENIED,
        PageState.CAPTCHA_DETECTED,
        PageState.NETWORK_ERROR,
        PageState.NETWORK_ERROR,
        PageState.VACANCY_LOADED,
    ):
        stats.record(main_module.VacancyProcessResult("other_error", page_state=state))

    assert stats.circuit_reason(app_settings) == "technical_failure_ratio"


@pytest.mark.parametrize("error_type", [LLMTimeoutError, LLMDailyLimitError])
def test_cover_letter_llm_error_is_scheduled_for_retry(tmp_path: Path, error_type):
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()

    class FailingAnalyzer(FakeAnalyzer):
        async def generate_cover_letter(self, title, description):
            raise error_type()

    result = asyncio.run(
        process_vacancy(
            SUMMARY,
            app_settings,
            database,
            FakeHHClient(matching_details()),
            FailingAnalyzer(),
            FakeTelegram(),
            now_factory=lambda: NOW,
        )
    )

    vacancy = database.get(SUMMARY.id)
    assert result.reason == f"cover_letter_{error_type.category}"
    assert vacancy.status is VacancyStatus.DISCOVERED
    assert vacancy.analysis_retry_at is not None
    assert vacancy.analysis_attempts == int(error_type.retryable)


def test_vacancy_read_retry_refreshes_on_recovery(tmp_path: Path):
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()
    hh_client = FakeHHClient(VacancyDetails(SUMMARY, PageState.CAPTCHA_DETECTED))
    telegram = FakeTelegram()
    analyzer = FakeAnalyzer()

    async def process(when):
        return await process_vacancy(
            SUMMARY, app_settings, database, hh_client, analyzer, telegram,
            now_factory=lambda: when,
        )

    async def retry():
        assert (await process(NOW)).reason == "captcha_detected"
        hh_client.details = matching_details()
        assert (await process(NOW)).outcome == "ignored"
        retry_at = NOW + timedelta(minutes=app_settings.check_interval_minutes)
        assert (await process(retry_at)).outcome == "telegram_card"

    asyncio.run(retry())

    vacancy = database.get(SUMMARY.id)
    assert vacancy.status is VacancyStatus.PENDING_APPROVAL
    assert vacancy.company == matching_details().company
    assert vacancy.company_url == matching_details().company_url
    assert vacancy.work_format == matching_details().work_format
    assert vacancy.description_hash
    assert telegram.previews == [(SUMMARY.id, True)]
