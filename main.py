from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from ai_analyzer import VacancyAnalyzer
from approval import ApprovalGuard, ApprovalService
from browser_backend import BrowserLaunchError, create_browser_backend
from config import ConfigError, Settings, load_settings
from database import Database, VacancyStatus
from fit_summary import normalize_fit_summary
from hh_client import HHClient, PageState, VacancySummary
from llm.base import LLMProvider
from llm.errors import LLMError
from llm.factory import create_llm_provider
from llm.mistral_keys import MistralKeyManager
from llm.types import LLMRequest
from logging_setup import configure_logging
from tg_bot import AgentControl, TelegramService
from vacancy_filter import vacancy_rejection_reason


logger = logging.getLogger(__name__)


async def process_vacancy(
    summary: VacancySummary,
    settings: Settings,
    database: Database,
    hh_client: HHClient,
    analyzer: VacancyAnalyzer,
    telegram: TelegramService,
    *,
    now_factory: Callable[[], datetime] | None = None,
) -> None:
    now = (now_factory or (lambda: datetime.now(UTC)))()
    existing = database.get(summary.id)
    if existing is not None and (
        existing.status is not VacancyStatus.DISCOVERED
        or existing.llm_decision is not None
    ):
        return
    details = await hh_client.read_vacancy(summary, telegram.request_captcha)
    description_hash = (
        hashlib.sha256(details.description.encode()).hexdigest()
        if details.description
        else ""
    )
    if existing is None:
        if not database.discover(
            job_id=summary.id,
            title=summary.title,
            company=details.company,
            company_url=details.company_url,
            url=summary.url,
            description_hash=description_hash,
            search_query=summary.search_query,
            employment_form=details.employment_form,
            work_format=details.work_format,
            discovered_at=now,
        ):
            return
        logger.info("vacancy_discovered job_id=%s", summary.id)
    else:
        logger.info("vacancy_resumed job_id=%s", summary.id)
    if details.state is not PageState.VACANCY_LOADED:
        error = details.error or details.state.value
        database.transition(
            summary.id,
            VacancyStatus.DISCOVERED,
            VacancyStatus.APPLY_FAILED,
            error_text=error,
        )
        if details.state is PageState.CAPTCHA_DETECTED:
            await telegram.notify(f"CAPTCHA was not completed for vacancy {summary.id}.")
        logger.error("vacancy_read_failed job_id=%s state=%s", summary.id, details.state.value)
        return

    rejection = vacancy_rejection_reason(
        title=summary.title,
        employment_form=details.employment_form,
        work_format=details.work_format,
        location=details.location,
        hybrid_locations=settings.profile.hh.hybrid_locations,
        excluded_positions=settings.profile.candidate.excluded_positions,
    )
    if rejection:
        database.transition(
            summary.id,
            VacancyStatus.DISCOVERED,
            VacancyStatus.REJECTED_BY_FILTER,
            llm_reason=rejection,
        )
        logger.info("vacancy_rejected job_id=%s source=filter", summary.id)
        return

    suitability = await analyzer.assess(
        summary.title, details.description, details.experience
    )
    if (
        not suitability.suitable
        or not suitability.role_match
        or suitability.seniority not in settings.profile.candidate.target_levels
    ):
        database.transition(
            summary.id,
            VacancyStatus.DISCOVERED,
            VacancyStatus.REJECTED_BY_LLM,
            llm_decision=False,
            llm_reason=suitability.reason,
            confidence=suitability.confidence,
        )
        logger.info("vacancy_rejected job_id=%s source=llm", summary.id)
        return

    fit_summary = normalize_fit_summary(suitability.fit_points)
    company_details = await hh_client.read_company_details(details.company_url)
    database.store_company_details(
        summary.id,
        rating=company_details.rating,
        reviews_count=company_details.reviews_count,
    )

    letter = await analyzer.generate_cover_letter(summary.title, details.description)
    if not letter.strip():
        database.transition(
            summary.id,
            VacancyStatus.DISCOVERED,
            VacancyStatus.APPLY_FAILED,
            error_text="cover letter generation failed",
        )
        return

    if settings.app_mode == "dry_run":
        database.store_analysis(
            summary.id,
            cover_letter=letter,
            llm_decision=True,
            llm_reason=suitability.reason,
            confidence=suitability.confidence,
            fit_summary=fit_summary,
        )
        await telegram.send_preview(database.get(summary.id), include_actions=False)
        return

    if database.request_approval(
        job_id=summary.id,
        cover_letter=letter,
        llm_decision=True,
        llm_reason=suitability.reason,
        confidence=suitability.confidence,
        fit_summary=fit_summary,
        now=now,
        ttl_minutes=settings.approval_ttl_minutes,
    ):
        await telegram.send_preview(database.get(summary.id), include_actions=True)


async def agent_loop(
    settings: Settings,
    database: Database,
    hh_client: HHClient,
    analyzer: VacancyAnalyzer,
    telegram: TelegramService,
    control: AgentControl,
) -> None:
    while not control.stop_event.is_set():
        if not control.paused:
            database.expire_pending(datetime.now(UTC))
            for vacancy in database.unprocessed_discovered():
                if control.stop_event.is_set():
                    break
                await process_vacancy(
                    VacancySummary(
                        vacancy.id,
                        vacancy.title,
                        vacancy.url,
                        vacancy.search_query,
                    ),
                    settings,
                    database,
                    hh_client,
                    analyzer,
                    telegram,
                )
            for query in settings.profile.hh.search_queries:
                if control.paused or control.stop_event.is_set():
                    break
                summaries = await hh_client.search_vacancies(
                    query,
                    settings.profile.hh.areas,
                    settings.profile.hh.experience_filters,
                )
                for summary in summaries:
                    if control.paused or control.stop_event.is_set():
                        break
                    await process_vacancy(
                        summary, settings, database, hh_client, analyzer, telegram
                    )
            if not control.paused and not control.stop_event.is_set():
                await hh_client.check_messages(telegram.notify)
        if control.stop_event.is_set():
            break
        try:
            await asyncio.wait_for(
                control.wake_event.wait(), settings.check_interval_minutes * 60
            )
        except TimeoutError:
            pass
        finally:
            control.wake_event.clear()


async def _run_services(
    polling: Awaitable[None],
    worker: Awaitable[None],
    control: AgentControl,
) -> None:
    polling_task = asyncio.create_task(polling)
    worker_task = asyncio.create_task(worker)
    tasks = (polling_task, worker_task)
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if polling_task in done:
            polling_error = (
                None if polling_task.cancelled() else polling_task.exception()
            )
            logger.info("agent_stopping")
            control.stop_event.set()
            control.wake_event.set()
            if not worker_task.done():
                await worker_task
            else:
                worker_task.result()
            if polling_error is not None:
                raise polling_error
        else:
            worker_task.result()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run(settings: Settings) -> None:
    database = Database(settings.database_path)
    database.init()
    backend = create_browser_backend(settings)
    llm_provider = create_llm_provider(settings, database)
    mistral_keys = (
        llm_provider if isinstance(llm_provider, MistralKeyManager) else None
    )
    telegram: TelegramService | None = None
    try:
        context = await backend.start()
        guard = ApprovalGuard(settings, database)
        hh_client = HHClient(context, settings, database, guard)
        if not await hh_client.ensure_login():
            raise RuntimeError(
                "HH.ru login is required. Run with BROWSER_HEADLESS=false and sign in manually."
            )
        control = AgentControl()
        approval_service = ApprovalService(settings, database, hh_client)
        telegram = TelegramService(
            settings, database, approval_service, control, mistral_keys=mistral_keys
        )
        analyzer = VacancyAnalyzer(settings, llm_provider)
        if mistral_keys is not None:
            mistral_keys.set_notifier(telegram.notify)
        await _run_services(
            telegram.start_polling(),
            agent_loop(settings, database, hh_client, analyzer, telegram, control),
            control,
        )
    finally:
        try:
            if telegram is not None:
                await telegram.stop()
        finally:
            try:
                await llm_provider.close()
            finally:
                await backend.close()


async def check_llm(
    settings: Settings,
    provider_factory: Callable[[Settings, Database], LLMProvider] = create_llm_provider,
) -> None:
    database = Database(settings.database_path)
    database.init()
    provider = provider_factory(settings, database)
    try:
        response = await provider.generate_text(
            LLMRequest(
                system_instructions="Return only the word OK.",
                user_content="Reply OK.",
                model=settings.llm.model,
                temperature=0,
                max_output_tokens=min(settings.llm.max_output_tokens, 8),
                timeout_seconds=settings.llm.timeout_seconds,
                operation="healthcheck",
            )
        )
        print(
            f"LLM check: provider={response.provider} model={response.model} "
            f"latency_ms={response.latency_ms} success=true"
        )
    finally:
        await provider.close()


def cli(
    argv: list[str] | None = None,
    *,
    provider_factory: Callable[[Settings, Database], LLMProvider] = create_llm_provider,
) -> int:
    parser = argparse.ArgumentParser(description="Safe personal HH assistant")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--check-config", action="store_true")
    parser.add_argument("--check-llm", action="store_true")
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.env_file, args.profile)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.check_config:
        print(
            f"Configuration valid: mode={settings.app_mode}, "
            f"browser={settings.browser_backend}"
        )
        return 0
    if args.check_llm:
        try:
            asyncio.run(check_llm(settings, provider_factory))
        except LLMError as exc:
            print(
                f"LLM check failed: provider={settings.llm.provider} "
                f"error_type={exc.category}",
                file=sys.stderr,
            )
            return 1
        return 0
    configure_logging(settings.log_path)
    try:
        asyncio.run(run(settings))
    except (BrowserLaunchError, RuntimeError) as exc:
        logger.error("startup_failed error=%s", exc)
        print(exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        logger.info("agent_stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
