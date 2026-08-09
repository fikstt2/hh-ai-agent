import asyncio
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ai_analyzer import SuitabilityResult, VacancyAnalyzer
from config import load_settings
from database import Database, VacancyStatus
from hh_client import CompanyDetails, PageState, VacancyDetails, VacancySummary
from llm.errors import LLMAuthenticationError
from llm.managed import ManagedLLMProvider
from llm.providers.fake import FakeProvider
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
        self.notifications: list[str] = []

    async def send_preview(self, vacancy, include_actions: bool):
        self.previews.append((vacancy.id, include_actions))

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

    class FakeMistralManager:
        def __init__(self):
            self.notifier = None

        def set_notifier(self, notifier):
            self.notifier = notifier

        async def close(self):
            return None

    manager = FakeMistralManager()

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

        async def start_polling(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    async def stop_before_services_start(polling, worker, _control) -> None:
        polling.close()
        worker.close()

    monkeypatch.setattr(main_module, "MistralKeyManager", FakeMistralManager, raising=False)
    monkeypatch.setattr(main_module, "create_browser_backend", lambda _settings: FakeBackend())
    monkeypatch.setattr(main_module, "create_llm_provider", lambda *_args: manager)
    monkeypatch.setattr(main_module, "HHClient", FakeHHClient)
    monkeypatch.setattr(main_module, "VacancyAnalyzer", FakeAnalyzer)
    monkeypatch.setattr(main_module, "TelegramService", FakeTelegramService)
    monkeypatch.setattr(main_module, "_run_services", stop_before_services_start)

    asyncio.run(main_module.run(app_settings))

    telegram = captured["telegram"]
    assert captured["analyzer_provider"] is manager
    assert captured["telegram_manager"] is manager
    assert manager.notifier == telegram.notify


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


def test_browser_read_error_is_persisted_as_apply_failed(tmp_path: Path) -> None:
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
    assert vacancy.status is VacancyStatus.APPLY_FAILED
    assert "navigation failed" in vacancy.error_text


def test_llm_failure_rejects_vacancy_without_requesting_approval(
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
    assert vacancy.status is VacancyStatus.REJECTED_BY_LLM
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
        async def send_preview(self, vacancy, include_actions: bool):
            await super().send_preview(vacancy, include_actions)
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


def test_full_time_is_rejected_before_llm(tmp_path: Path) -> None:
    app_settings = settings(tmp_path, "approval")
    database = Database(app_settings.database_path)
    database.init()
    details = replace(matching_details(), employment_form="FULL")
    analyzer = CountingAnalyzer()
    telegram = FakeTelegram()

    hh_client = FakeHHClient(details)
    asyncio.run(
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
    assert analyzer.assess_calls == 0
    assert hh_client.company_reads == []
    assert telegram.previews == []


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
