from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import re
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse
from uuid import uuid4

from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from approval import (
    MANUAL_CONFIGURED_RESUME,
    MANUAL_COVER_LETTER_FIELD,
    MANUAL_EMPLOYER_QUESTIONNAIRE,
    ApplicationPermission,
    ApprovalGuard,
)
from config import Settings
from database import Database, VacancyStatus


logger = logging.getLogger(__name__)


class PageState(str, Enum):
    VACANCY_LOADED = "vacancy_loaded"
    CAPTCHA_DETECTED = "captcha_detected"
    ACCESS_DENIED = "access_denied"
    VACANCY_REMOVED = "vacancy_removed"
    PAGE_STRUCTURE_CHANGED = "page_structure_changed"
    NETWORK_ERROR = "network_error"


VACANCY_DESCRIPTION_SELECTORS = (
    '[data-qa="vacancy-description"]',
    '[data-qa="vacancy-view-description"]',
    '.vacancy-description',
)
CAPTCHA_SELECTORS = ('form[action*="captcha"]', '[data-qa="captcha"]')
ACCESS_DENIED_SELECTORS = ('[data-qa="access-denied"]',)
VACANCY_PAGE_MARKERS = (
    (PageState.CAPTCHA_DETECTED, CAPTCHA_SELECTORS),
    (PageState.ACCESS_DENIED, ACCESS_DENIED_SELECTORS),
    (PageState.VACANCY_REMOVED, (
        '[data-qa="vacancy-removed"]',
        '[data-qa="vacancy-archived"]',
        'h1:has-text("Вакансия в архиве")',
        'h1:has-text("Вакансия закрыта")',
    )),
    (PageState.VACANCY_LOADED, VACANCY_DESCRIPTION_SELECTORS),
)
SESSION_MARKERS = (
    '[data-qa="mainmenu_applicantProfile"]',
    '[data-qa="mainmenu_profile"]',
    '[data-qa*="resume-title"]',
)
SEARCH_RESULT_SELECTOR = 'a[data-qa="serp-item__title"]'
SEARCH_EMPTY_SELECTORS = (
    '[data-qa="vacancy-serp__no-vacancies"]',
    '[data-qa="vacancy-serp__no-results"]',
    'h1:has-text("Ничего не найдено")',
)
SEARCH_STATUS_SELECTORS = (
    *SEARCH_EMPTY_SELECTORS,
    *CAPTCHA_SELECTORS,
    *ACCESS_DENIED_SELECTORS,
)


@dataclass(frozen=True)
class VacancySummary:
    id: str
    title: str
    url: str
    search_query: str
    previously_sent: bool = False


@dataclass(frozen=True)
class VacancySearchResult:
    summaries: list[VacancySummary]
    found_results: int
    duplicates: int
    error_reason: str = ""


@dataclass(frozen=True)
class VacancyDetails:
    summary: VacancySummary
    state: PageState
    company: str = ""
    description: str = ""
    error: str = ""
    employment_form: str = "unknown"
    work_format: str = "unknown"
    location: str = ""
    experience: str = "unknown"
    company_url: str = ""


@dataclass(frozen=True)
class CompanyDetails:
    rating: float | None = None
    reviews_count: int | None = None


CaptchaSolver = Callable[[Path, str, int], Awaitable[str | None]]


async def _visible_text(page: Any, *selectors: str) -> str:
    for selector in selectors:
        locator = page.locator(selector)
        if await locator.is_visible():
            return (await locator.inner_text()).strip()
    return ""


async def _unread_message_markers(card: Any, badge: Any) -> dict[str, str]:
    markers: dict[str, str] = {}
    preview = card.locator(
        '[data-qa="negotiations-item-message-preview"]:visible, '
        '[data-qa="negotiations-item-last-message"]:visible'
    ).first
    latest_id = await card.get_attribute("data-latest-message-id", timeout=1_000)
    if not latest_id:
        latest_id = await card.get_attribute("data-last-message-id", timeout=1_000)
    if await preview.is_visible():
        if not latest_id:
            latest_id = await preview.get_attribute("data-message-id", timeout=1_000)
        text = " ".join((await preview.inner_text()).split())
        if text:
            markers["preview"] = hashlib.sha256(text.encode()).hexdigest()
    if latest_id and latest_id.strip():
        markers["message_id"] = latest_id.strip()
    timestamp = card.locator(
        'time[datetime]:visible, [data-qa="negotiations-item-message-time"]:visible, '
        '[data-qa="negotiations-item-last-message-time"]:visible'
    ).first
    if await timestamp.is_visible():
        value = await timestamp.get_attribute("datetime", timeout=1_000)
        if not value:
            value = await timestamp.get_attribute("data-timestamp", timeout=1_000)
        if not value:
            time_text = (await timestamp.inner_text()).strip()
            if re.fullmatch(r"\d{1,2}:\d{2}", time_text):
                value = time_text
        if value and value.strip():
            markers["timestamp"] = value.strip()
    count = re.fullmatch(r"([0-9]{1,9})\+?", (await badge.inner_text()).strip())
    if count:
        markers["count"] = count[1]
    return markers


def _has_new_unread_message(previous: dict[str, str], current: dict[str, str]) -> bool:
    if "message_id" in previous and "message_id" in current:
        return previous["message_id"] != current["message_id"]
    for marker in ("timestamp", "preview"):
        if marker in previous and marker in current and previous[marker] != current[marker]:
            return True
    return (
        "count" in previous and "count" in current
        and int(current["count"]) > int(previous["count"])
    )


def _employment_form(text: str) -> str:
    normalized = text.lower()
    if "частич" in normalized or "part-time" in normalized:
        return "PART"
    if "полн" in normalized or "full-time" in normalized:
        return "FULL"
    return "unknown"


def _work_format(text: str) -> str:
    normalized = text.lower()
    if "удален" in normalized or "удалён" in normalized or "remote" in normalized:
        return "REMOTE"
    if "гибрид" in normalized or "hybrid" in normalized:
        return "HYBRID"
    if "офис" in normalized or "на месте" in normalized:
        return "OFFICE"
    return "unknown"


def normalize_employment_mode(text: str) -> tuple[str, str]:
    return _employment_form(text), _work_format(text)


def _vacancy_id(url: str) -> str | None:
    match = re.search(r"(?:^|/)vacancy/(\d+)(?:/|$)", urlparse(url).path)
    return match.group(1) if match else None


def _company_url(vacancy_url: str, href: str | None) -> str:
    if not href:
        return ""
    parsed = urlparse(urljoin(vacancy_url, href))
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"hh.ru", "www.hh.ru"}
        or re.fullmatch(r"/employer/\d+/?", parsed.path) is None
    ):
        return ""
    return f"https://hh.ru{parsed.path.rstrip('/')}"


def _is_login_url(url: str) -> bool:
    path = urlparse(url).path.rstrip("/")
    return path in {"/account/login", "/login", "/auth"} or path.startswith(
        ("/account/login/", "/auth/")
    )


async def _wait_for_page_markers(page: Any, selectors: tuple[str, ...]) -> None:
    visible = ", ".join(f"{selector}:visible" for selector in selectors)
    try:
        await page.locator(visible).first.wait_for(state="visible", timeout=2000)
    except PlaywrightTimeoutError:
        pass


async def _vacancy_page_state(page: Any) -> PageState | None:
    for state, selectors in VACANCY_PAGE_MARKERS:
        if state is PageState.ACCESS_DENIED and _is_login_url(page.url):
            return state
        for selector in selectors:
            if await page.locator(selector).first.is_visible():
                return state
    return None


async def classify_page(page: Any) -> PageState:
    try:
        state = await _vacancy_page_state(page)
        if state is None:
            selectors = tuple(
                selector for _, markers in VACANCY_PAGE_MARKERS for selector in markers
            )
            await _wait_for_page_markers(page, selectors)
            state = await _vacancy_page_state(page)
        return state or PageState.PAGE_STRUCTURE_CHANGED
    except Exception:
        return PageState.NETWORK_ERROR


class HHClient:
    def __init__(
        self,
        context: Any,
        settings: Settings,
        database: Database,
        approval_guard: ApprovalGuard,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        now_factory: Callable[[], datetime] | None = None,
    ):
        self.context = context
        self.settings = settings
        self.database = database
        self.approval_guard = approval_guard
        self.sleep = sleep
        self.now_factory = now_factory or (lambda: datetime.now(UTC))

    async def _delay(self) -> None:
        await self.sleep(
            self.settings.min_seconds_between_actions + random.uniform(0.5, 2.5)
        )

    async def ensure_login(self) -> bool:
        page = await self.context.new_page()

        async def has_active_session() -> bool:
            await page.goto(
                "https://hh.ru/applicant/resumes",
                wait_until="domcontentloaded",
                timeout=90_000,
            )
            if _is_login_url(page.url):
                return False
            await _wait_for_page_markers(page, SESSION_MARKERS)
            if _is_login_url(page.url):
                return False
            for selector in SESSION_MARKERS:
                if await page.locator(selector).first.is_visible():
                    return True
            return False

        try:
            for attempt in range(1, 4):
                try:
                    if await has_active_session():
                        return True
                    if self.settings.browser_headless:
                        logger.error("hh_login_required headless=true")
                        return False
                    await asyncio.to_thread(
                        input,
                        "Sign in to HH.ru in the opened browser, then press Enter here: ",
                    )
                    return await has_active_session()
                except Exception as exc:
                    logger.warning(
                        "hh_login_check_failed attempt=%s error=%s", attempt, exc
                    )
                    if attempt < 3:
                        await self.sleep(120)
            return False
        finally:
            await page.close()

    async def _response_confirmed(self, page: Any, url: str) -> bool:
        try:
            await page.goto(url.split("?")[0], wait_until="domcontentloaded", timeout=30_000)
            await page.locator('[data-qa="vacancy-description"]').wait_for(
                state="visible", timeout=20_000
            )
            topic_control = page.locator(
                '[data-qa="vacancy-response-link-view-topic"]'
            ).first
            await topic_control.wait_for(state="visible", timeout=5_000)
            return True
        except Exception as exc:
            logger.warning("application_confirmation_failed error=%s", exc)
            return False

    async def search_vacancies(
        self,
        query: str,
        areas: tuple[str, ...],
        experience_filters: tuple[str, ...],
    ) -> VacancySearchResult:
        results: list[VacancySummary] = []
        found_results = 0
        duplicates = 0
        new_vacancies = 0
        pending_repeats = 0
        seen_ids: set[str] = set()
        page = None
        try:
            page = await self.context.new_page()
            for page_number in range(self.settings.max_pages_per_query):
                params: dict[str, Any] = {
                    "text": query,
                    "order_by": "publication_time",
                    "page": page_number,
                }
                if areas:
                    params["area"] = list(areas)
                if experience_filters:
                    params["experience"] = list(experience_filters)
                params["employment_form"] = list(
                    self.settings.profile.hh.employment_forms
                )
                params["work_format"] = list(self.settings.profile.hh.work_formats)
                await self._delay()
                await page.goto(
                    f"https://hh.ru/search/vacancy?{urlencode(params, doseq=True)}",
                    wait_until="domcontentloaded",
                    timeout=30_000,
                )
                result_locator = page.locator(SEARCH_RESULT_SELECTOR)
                if not await result_locator.first.is_visible():
                    await _wait_for_page_markers(
                        page, (SEARCH_RESULT_SELECTOR, *SEARCH_STATUS_SELECTORS)
                    )
                cards = await result_locator.all()
                if not cards:
                    for selector in SEARCH_EMPTY_SELECTORS:
                        if await page.locator(selector).first.is_visible():
                            return VacancySearchResult(results, found_results, duplicates)
                    return VacancySearchResult(
                        results, found_results, duplicates, "search_results_unavailable"
                    )
                for card in cards:
                    href = await card.get_attribute("href")
                    title = (await card.inner_text()).strip()
                    if not href:
                        continue
                    job_id = _vacancy_id(href)
                    if not job_id:
                        continue
                    found_results += 1
                    if job_id in seen_ids:
                        duplicates += 1
                        continue
                    seen_ids.add(job_id)
                    existing = self.database.get(job_id)
                    if existing is not None:
                        duplicates += 1
                        if (
                            existing.status is VacancyStatus.PENDING_APPROVAL
                            and pending_repeats < self.settings.max_vacancies_per_query
                        ):
                            results.append(
                                VacancySummary(job_id, title, href, query, True)
                            )
                            pending_repeats += 1
                        continue
                    if new_vacancies < self.settings.max_vacancies_per_query:
                        results.append(VacancySummary(job_id, title, href, query))
                        new_vacancies += 1
                if new_vacancies >= self.settings.max_vacancies_per_query:
                    break
                await self._delay()
            return VacancySearchResult(results, found_results, duplicates)
        except Exception as exc:
            logger.error("vacancy_search_failed query=%r error=%s", query, exc)
            return VacancySearchResult(
                results,
                found_results,
                duplicates,
                f"search_error:{type(exc).__name__}",
            )
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception as exc:
                    logger.warning(
                        "vacancy_search_page_close_failed query=%r error=%s",
                        query,
                        exc,
                    )

    async def read_vacancy(
        self,
        summary: VacancySummary,
        captcha_solver: CaptchaSolver | None = None,
    ) -> VacancyDetails:
        page = None
        try:
            page = await self.context.new_page()
            await self._delay()
            await page.goto(summary.url, wait_until="domcontentloaded", timeout=30_000)
            state = await classify_page(page)
            if state is PageState.CAPTCHA_DETECTED and captcha_solver is not None:
                state = await self._solve_captcha(page, summary, captcha_solver)
            if state is not PageState.VACANCY_LOADED:
                if state is PageState.CAPTCHA_DETECTED:
                    logger.warning("captcha_detected job_id=%s", summary.id)
                return VacancyDetails(summary, state)
            description = await _visible_text(page, *VACANCY_DESCRIPTION_SELECTORS)
            if not description:
                return VacancyDetails(
                    summary,
                    PageState.PAGE_STRUCTURE_CHANGED,
                    error="vacancy description is empty",
                )
            company_locator = page.locator('[data-qa="vacancy-company-name"]')
            company = (
                (await company_locator.inner_text()).strip()
                if await company_locator.is_visible()
                else ""
            )
            company_url = _company_url(
                summary.url,
                await company_locator.get_attribute("href") if company else None,
            )
            employment_text = await _visible_text(
                page,
                '[data-qa="common-employment-text"]',
                '[data-qa="vacancy-view-employment-mode"]',
            )
            work_format_text = await _visible_text(
                page,
                '[data-qa="work-formats-text"]',
                '[data-qa="vacancy-view-employment-mode"]',
            )
            experience = await _visible_text(page, '[data-qa="vacancy-experience"]')
            location = await _visible_text(
                page,
                '[data-qa="vacancy-view-location"]',
                '[data-qa="vacancy-view-raw-address"]',
            )
            employment_form = _employment_form(employment_text)
            work_format = _work_format(work_format_text)
            if "unknown" in {employment_form, work_format}:
                logger.warning(
                    "vacancy_metadata_unknown job_id=%s employment=%s work_format=%s",
                    summary.id,
                    employment_form,
                    work_format,
                )
            return VacancyDetails(
                summary,
                state,
                company,
                description,
                employment_form=employment_form,
                work_format=work_format,
                location=location,
                experience=experience or "unknown",
                company_url=company_url,
            )
        except Exception as exc:
            return VacancyDetails(summary, PageState.NETWORK_ERROR, error=str(exc))
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception as exc:
                    logger.warning(
                        "vacancy_page_close_failed job_id=%s error=%s",
                        summary.id,
                        exc,
                    )

    async def read_company_details(self, company_url: str) -> CompanyDetails:
        if not company_url:
            return CompanyDetails()
        page = None
        try:
            page = await self.context.new_page()
            await self._delay()
            await page.goto(company_url, wait_until="domcontentloaded", timeout=30_000)
            rating_text = await _visible_text(
                page, '[data-qa="employer-review-small-widget-total-rating"]'
            )
            reviews_text = await _visible_text(
                page,
                '[data-qa="employer-review-small-widget-review-count-action"]',
            )
            try:
                rating = float(rating_text.replace(",", "."))
                if not 0 <= rating <= 5:
                    rating = None
            except ValueError:
                rating = None
            match = re.search(r"\d[\d\s\u00a0]*", reviews_text)
            reviews_count = (
                int(re.sub(r"\D", "", match.group())) if match else None
            )
            if rating is None and reviews_count is None:
                logger.info("company_details_unavailable")
            return CompanyDetails(rating, reviews_count)
        except Exception as exc:
            logger.warning(
                "company_details_read_failed error_type=%s", type(exc).__name__
            )
            return CompanyDetails()
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception as exc:
                    logger.warning(
                        "company_details_page_close_failed error_type=%s",
                        type(exc).__name__,
                    )

    async def _solve_captcha(
        self, page: Any, summary: VacancySummary, solver: CaptchaSolver
    ) -> PageState:
        for _ in range(self.settings.captcha_max_attempts):
            screenshot = Path(tempfile.gettempdir()) / f"hh-captcha-{uuid4().hex}.png"
            try:
                await page.screenshot(path=screenshot)
                solution = await solver(
                    screenshot, summary.title, self.settings.captcha_timeout_seconds
                )
                if not solution:
                    return PageState.CAPTCHA_DETECTED
                field = page.locator('input[type="text"]').first
                if not await field.is_visible():
                    return PageState.PAGE_STRUCTURE_CHANGED
                await field.fill(solution)
                submit = page.locator(
                    'button[type="submit"]:visible, button:has-text("Отправить"):visible'
                ).first
                if await submit.is_visible():
                    await submit.click()
                else:
                    await field.press("Enter")
                await self.sleep(1)
                state = await classify_page(page)
                if state is not PageState.CAPTCHA_DETECTED:
                    return state
            finally:
                screenshot.unlink(missing_ok=True)
        return PageState.CAPTCHA_DETECTED

    async def submit_application(self, permission: ApplicationPermission) -> bool:
        claim = self.approval_guard.claim(permission)
        if not claim.allowed or claim.vacancy is None:
            logger.warning(
                "application_blocked job_id=%s reason=%s",
                permission.job_id,
                claim.reason,
            )
            return False

        vacancy = claim.vacancy
        page = None
        try:
            page = await self.context.new_page()
            await self._delay()
            await page.goto(vacancy.url, wait_until="domcontentloaded", timeout=30_000)
            response_button = page.locator(
                'a[data-qa="vacancy-response-link-top"], button[data-qa="vacancy-response-link-top"]'
            ).first
            if not await response_button.is_visible():
                raise RuntimeError("application response control was not found")
            await response_button.click()
            await self._delay()

            resume_name = self.settings.profile.hh.resume_name
            resume_selector = page.locator(
                'button[data-qa*="resume-select"]:visible, '
                '[role="combobox"][data-qa*="resume-select"]:visible, '
                '[data-qa*="resume-select"] button[aria-haspopup]:visible'
            )
            if not resume_name:
                raise RuntimeError(MANUAL_CONFIGURED_RESUME)
            try:
                await resume_selector.wait_for(state="visible", timeout=3_000)
                if not await self._configured_resume_selected(resume_selector, resume_name):
                    await resume_selector.click()
                    option = page.get_by_text(resume_name, exact=True)
                    await option.wait_for(state="visible", timeout=3_000)
                    await option.click()
                    if not await self._configured_resume_selected(resume_selector, resume_name):
                        raise RuntimeError(MANUAL_CONFIGURED_RESUME)
            except Exception as exc:
                raise RuntimeError(MANUAL_CONFIGURED_RESUME) from exc

            if await page.locator('textarea[name^="task_"]').count() > 0:
                raise RuntimeError(MANUAL_EMPLOYER_QUESTIONNAIRE)

            letter_toggle = (
                page.locator('[data-qa*="letter-toggle"]')
                .or_(page.get_by_text("Написать сопроводительное", exact=True))
                .or_(page.get_by_text("Добавить сопроводительное", exact=True))
                .first
            )
            if await letter_toggle.is_visible():
                await letter_toggle.click()
            textarea = page.locator('textarea:not([name^="task_"])').first
            try:
                await textarea.wait_for(state="visible", timeout=3_000)
            except Exception as exc:
                raise RuntimeError(MANUAL_COVER_LETTER_FIELD) from exc
            await textarea.fill(vacancy.cover_letter)
            await self._delay()

            submit_button = page.locator(
                'button[data-qa*="vacancy-response-submit"]:visible'
            ).first
            if not await submit_button.is_visible():
                raise RuntimeError("final application button was not found")
            if not await self._configured_resume_selected(resume_selector, resume_name):
                raise RuntimeError(MANUAL_CONFIGURED_RESUME)
            if not self.database.mark_submit_attempt(
                permission.job_id,
                permission.permit,
                now=self.now_factory(),
                daily_limit=self.settings.max_applications_per_day,
            ):
                error = "application permission failed final pre-submit validation"
                self.database.complete_application(
                    permission.job_id,
                    permission.permit,
                    success=False,
                    now=self.now_factory(),
                    error_text=error,
                )
                logger.warning(
                    "application_blocked job_id=%s reason=pre_submit_recheck",
                    permission.job_id,
                )
                return False
            await submit_button.click()
            success_marker = (
                page.locator(
                    '[data-qa="vacancy-response-success"], '
                    '[data-qa="vacancy-response-link-view-topic"]'
                )
                .or_(page.get_by_text("Отклик отправлен", exact=False))
                .first
            )
            await success_marker.wait_for(state="visible", timeout=5_000)
            if not await self._response_confirmed(page, vacancy.url):
                raise RuntimeError("HH.ru did not confirm the application")
            if not self.database.complete_application(
                permission.job_id,
                permission.permit,
                success=True,
                now=self.now_factory(),
            ):
                raise RuntimeError("application status could not be completed")
            logger.info("application_sent job_id=%s", permission.job_id)
            return True
        except Exception as exc:
            self.database.complete_application(
                permission.job_id,
                permission.permit,
                success=False,
                now=self.now_factory(),
                error_text=str(exc),
            )
            logger.error("application_failed job_id=%s error=%s", permission.job_id, exc)
            return False
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception as exc:
                    logger.warning(
                        "application_page_close_failed job_id=%s error=%s",
                        permission.job_id,
                        exc,
                    )

    @staticmethod
    async def _configured_resume_selected(control: Any, resume_name: str) -> bool:
        try:
            if not await control.is_visible():
                return False
            expanded = await control.get_attribute("aria-expanded", timeout=3_000)
            if expanded not in (None, "false"):
                return False
            selected = await control.inner_text(timeout=3_000)
            return " ".join(selected.split()) == " ".join(resume_name.split())
        except Exception:
            return False

    async def check_messages(
        self, notifier: Callable[[str], Awaitable[None]]
    ) -> None:
        page = await self.context.new_page()
        try:
            await self._delay()
            await page.goto(
                "https://hh.ru/applicant/negotiations",
                wait_until="domcontentloaded",
                timeout=30_000,
            )
            cards = await page.locator('div[data-qa="negotiations-item"]').all()
            for card in cards:
                badge = card.locator('span[data-qa="negotiations-item-badge"]')
                link = card.locator('a[data-qa="negotiations-item-vacancy-link"]')
                href = await link.get_attribute("href")
                if not href:
                    continue
                title = (await link.inner_text()).strip()
                legacy_message_id = f"{href}:{title}"
                negotiation_id = await card.get_attribute("data-negotiation-id", timeout=1_000)
                if not negotiation_id:
                    negotiation_id = await card.get_attribute("data-topic-id", timeout=1_000)
                conversation_id = negotiation_id or urlparse(href).path
                if not await badge.is_visible():
                    self.database.clear_processed_message(f"hh-unread:{conversation_id}")
                    self.database.clear_processed_message(legacy_message_id)
                    continue
                markers = await _unread_message_markers(card, badge)
                previous = self.database.unread_message_markers(conversation_id)
                if previous is None:
                    unseen = not self.database.is_message_processed(legacy_message_id)
                else:
                    unseen = _has_new_unread_message(previous, markers)
                if unseen:
                    url = urljoin("https://hh.ru", href)
                    try:
                        await notifier(f"New unread HH message for: {title}\n{url}")
                    except Exception as exc:
                        logger.warning("unread_message_notification_failed error_type=%s", type(exc).__name__)
                        continue
                elif previous is not None:
                    markers = previous | markers
                if markers != previous:
                    self.database.store_unread_message_markers(conversation_id, markers)
        except Exception as exc:
            logger.error("message_check_failed error=%s", exc)
        finally:
            await page.close()
