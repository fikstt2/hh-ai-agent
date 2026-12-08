import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from approval import ApprovalGuard
from config import load_settings
from database import Database
from hh_client import (
    HHClient,
    PageState,
    VacancySummary,
    classify_page,
    normalize_employment_mode,
)
from tests.test_config import VALID_ENV, write_profile
from vacancy_filter import title_rejection_reason, vacancy_rejection_reason


@pytest.mark.parametrize(
    ("title", "rejection"),
    [
        ("Junior Headless CMS Developer", None),
        ("Middleware Developer", None),
        ("Ahead", None),
        ("Factory", None),
        ("Contractor", None),
        ("JUNIOR / Middle Developer", "middle"),
        ("Head-of-Engineering", "head"),
        ("CFO / CTO", "cto"),
        ("Senior разработчик", "senior"),
        ("Ассистент директора — Риелтор", "риелтор"),
        ("Lead UX   Researcher", "lead"),
        ("Junior UX   Researcher", "UX Researcher"),
        ("Junior UX Researchership", None),
    ],
)
def test_title_filter_matches_whole_words_and_phrases(title, rejection):
    assert title_rejection_reason(title, ("Actor", "UX Researcher")) == rejection


class FakeLocator:
    def __init__(self, visible: bool):
        self.visible = visible
        self.first = self

    async def is_visible(self) -> bool:
        return self.visible

    async def wait_for(self, *, state: str, timeout: int) -> None:
        if not self.visible:
            raise PlaywrightTimeoutError("locator did not become visible")

    async def inner_text(self) -> str:
        return ""


class FakePage:
    def __init__(self, visible_selector: str = "", broken: bool = False):
        self.visible_selector = visible_selector
        self.broken = broken
        self.url = ""

    def locator(self, selector: str) -> FakeLocator:
        if self.broken:
            raise RuntimeError("page closed")
        return FakeLocator(selector == self.visible_selector)

    async def goto(self, url: str, **kwargs) -> None:
        return None

    async def close(self) -> None:
        return None


class FakeContext:
    def __init__(self, page: FakePage):
        self.page = page

    async def new_page(self) -> FakePage:
        return self.page


class SearchCard:
    def __init__(self, href: str, title: str):
        self.href = href
        self.title = title

    async def get_attribute(self, name: str) -> str | None:
        return self.href if name == "href" else None

    async def inner_text(self) -> str:
        return self.title


class SearchLocator(FakeLocator):
    def __init__(self, cards: list[SearchCard]):
        super().__init__(bool(cards))
        self.cards = cards

    async def all(self) -> list:
        return self.cards


class SearchPage(FakePage):
    def __init__(self, cards: list[SearchCard] | None = None):
        super().__init__()
        self.visited_url = ""
        self.cards = cards or []

    async def goto(self, url: str, **kwargs) -> None:
        self.visited_url = url

    def locator(self, selector: str) -> SearchLocator:
        return SearchLocator(self.cards)


class TextLocator(FakeLocator):
    def __init__(self, text: str = "", href: str | None = None):
        super().__init__(bool(text))
        self.text = text
        self.href = href

    async def inner_text(self) -> str:
        return self.text

    async def get_attribute(self, name: str, **kwargs) -> str | None:
        return self.href if name == "href" else None


class VacancyPage(FakePage):
    values = {
        '[data-qa="vacancy-description"]': "Описание вакансии.",
        '[data-qa="vacancy-company-name"]': "Компания",
        '[data-qa="common-employment-text"]': "Частичная занятость Стажировка",
        '[data-qa="work-formats-text"]': (
            "Формат работы: на месте работодателя, удалённо или гибрид"
        ),
        '[data-qa="vacancy-experience"]': "Опыт не требуется",
        '[data-qa="vacancy-view-location"]': "Казань",
    }

    def locator(self, selector: str) -> TextLocator:
        return TextLocator(
            self.values.get(selector, ""),
            "/employer/123?hhtmFrom=vacancy"
            if selector == '[data-qa="vacancy-company-name"]'
            else None,
        )


class EmployerPage(FakePage):
    def __init__(self, rating: str = "", reviews: str = ""):
        super().__init__()
        self.values = {
            '[data-qa="employer-review-small-widget-total-rating"]': rating,
            '[data-qa="employer-review-small-widget-review-count-action"]': reviews,
        }
        self.visited_url = ""
        self.closed = False

    async def goto(self, url: str, **kwargs) -> None:
        self.visited_url = url

    async def close(self) -> None:
        self.closed = True

    def locator(self, selector: str) -> TextLocator:
        return TextLocator(self.values.get(selector, ""))


class FailingContext:
    async def new_page(self):
        raise RuntimeError("page creation failed")


class RetryLoginPage(FakePage):
    def __init__(self):
        super().__init__('[data-qa="mainmenu_applicantProfile"]')
        self.attempts = 0

    async def goto(self, url: str, **kwargs) -> None:
        self.attempts += 1
        if self.attempts < 3:
            raise RuntimeError("temporary navigation failure")


class CaptchaLocator:
    def __init__(self, page: "CaptchaPage"):
        self.page = page
        self.first = self

    async def is_visible(self) -> bool:
        return True

    async def fill(self, value: str) -> None:
        self.page.solution = value

    async def press(self, key: str) -> None:
        self.page.actions.append(f"press:{key}")

    async def click(self) -> None:
        self.page.actions.append("click:submit")
        self.page.solved = True


class CaptchaPage:
    url = "https://hh.ru/vacancy/1"

    def __init__(self):
        self.actions: list[str] = []
        self.solution = ""
        self.solved = False

    def locator(self, selector: str):
        if selector == 'input[type="text"]' or "button" in selector:
            return CaptchaLocator(self)
        return FakeLocator(
            (self.solved and selector == '[data-qa="vacancy-description"]')
            or (not self.solved and selector == 'form[action*="captcha"]')
        )

    async def screenshot(self, *, path: Path) -> None:
        path.touch()


@pytest.mark.parametrize(
    ("selector", "expected"),
    [
        ('[data-qa="vacancy-description"]', PageState.VACANCY_LOADED),
        ('form[action*="captcha"]', PageState.CAPTCHA_DETECTED),
        ('[data-qa="access-denied"]', PageState.ACCESS_DENIED),
        ('[data-qa="vacancy-removed"]', PageState.VACANCY_REMOVED),
        ('[data-qa="vacancy-archived"]', PageState.VACANCY_REMOVED),
        ("", PageState.PAGE_STRUCTURE_CHANGED),
    ],
)
def test_page_state_uses_explicit_signals(selector: str, expected: PageState) -> None:
    assert asyncio.run(classify_page(FakePage(selector))) is expected


def test_page_state_reports_network_error() -> None:
    assert asyncio.run(classify_page(FakePage(broken=True))) is PageState.NETWORK_ERROR


def test_login_redirect_is_recognized_from_path() -> None:
    page = FakePage()
    page.url = "https://hh.ru/account/login?backurl=%2Fvacancy%2F1"
    assert asyncio.run(classify_page(page)) is PageState.ACCESS_DENIED


def test_loading_vacancy_is_read_after_description_appears(tmp_path: Path) -> None:
    class LoadingPage(VacancyPage):
        loaded = False

        def locator(self, selector: str):
            if self.loaded:
                return super().locator(selector)

            page = self

            class LoadingLocator(FakeLocator):
                async def wait_for(self, *, state: str, timeout: int) -> None:
                    if '[data-qa="vacancy-description"]' in selector:
                        page.loaded = True
                    else:
                        await super().wait_for(state=state, timeout=timeout)

            return LoadingLocator(False)

    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
    )
    database = Database(settings.database_path)
    client = HHClient(
        FakeContext(LoadingPage()), settings, database, ApprovalGuard(settings, database),
        sleep=lambda _seconds: asyncio.sleep(0),
    )
    summary = VacancySummary("job-1", "Developer", "https://hh.ru/vacancy/1", "Python")

    result = asyncio.run(client.read_vacancy(summary))

    assert result.state is PageState.VACANCY_LOADED
    assert result.description == "Описание вакансии."


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Частичная занятость, удаленная работа", ("PART", "REMOTE")),
        ("Полная занятость, гибрид", ("FULL", "HYBRID")),
        ("", ("unknown", "unknown")),
    ],
)
def test_employment_mode_normalization(
    raw: str, expected: tuple[str, str]
) -> None:
    assert normalize_employment_mode(raw) == expected


def test_visible_but_empty_description_reports_structure_change(tmp_path: Path) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        min_seconds_between_actions=0,
    )
    database = Database(settings.database_path)
    database.init()
    client = HHClient(
        FakeContext(FakePage('[data-qa="vacancy-description"]')),
        settings,
        database,
        ApprovalGuard(settings, database),
    )
    summary = VacancySummary(
        "job-1", "Developer", "https://example.com/vacancy/job-1", "Python"
    )

    result = asyncio.run(client.read_vacancy(summary))

    assert result.state is PageState.PAGE_STRUCTURE_CHANGED


def test_page_creation_failure_reports_network_error(tmp_path: Path) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
    )
    database = Database(settings.database_path)
    database.init()
    client = HHClient(
        FailingContext(), settings, database, ApprovalGuard(settings, database)
    )
    summary = VacancySummary(
        "job-1", "Developer", "https://example.com/vacancy/job-1", "Python"
    )

    result = asyncio.run(client.read_vacancy(summary))

    assert result.state is PageState.NETWORK_ERROR
    assert "page creation failed" in result.error


def test_search_page_creation_failure_returns_no_results(tmp_path: Path) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
    )
    database = Database(settings.database_path)
    database.init()
    client = HHClient(
        FailingContext(), settings, database, ApprovalGuard(settings, database)
    )

    result = asyncio.run(client.search_vacancies("Python", (), ()))

    assert result.summaries == []
    assert result.error_reason == "search_error:RuntimeError"


def test_search_uses_configured_employment_and_work_format(tmp_path: Path) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        min_seconds_between_actions=0,
    )
    database = Database(settings.database_path)
    database.init()
    page = SearchPage()

    async def no_sleep(_seconds: float) -> None:
        return None

    client = HHClient(
        FakeContext(page),
        settings,
        database,
        ApprovalGuard(settings, database),
        sleep=no_sleep,
    )

    asyncio.run(client.search_vacancies("Python", (), ()))

    params = parse_qs(urlparse(page.visited_url).query)
    assert params["employment_form"] == ["PART"]
    assert params["work_format"] == ["REMOTE", "HYBRID"]


def test_search_ignores_ad_redirects_without_numeric_vacancy_id(
    tmp_path: Path,
) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        min_seconds_between_actions=0,
        max_pages_per_query=1,
    )
    database = Database(settings.database_path)
    database.init()
    page = SearchPage(
        [
            SearchCard(
                "https://adsrv.hh.ru/click?clickType=link_to_vacancy",
                "Рекламная карточка",
            ),
            SearchCard(
                "https://hh.ru/vacancy/135006927?from=search",
                "Стажёр DevOps",
            ),
        ]
    )

    async def no_sleep(_seconds: float) -> None:
        return None

    client = HHClient(
        FakeContext(page),
        settings,
        database,
        ApprovalGuard(settings, database),
        sleep=no_sleep,
    )

    result = asyncio.run(client.search_vacancies("DevOps", (), ()))

    assert [(item.id, item.title) for item in result.summaries] == [
        ("135006927", "Стажёр DevOps")
    ]


def test_search_counts_found_new_and_existing_results(tmp_path: Path) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        min_seconds_between_actions=0,
        max_pages_per_query=1,
    )
    database = Database(settings.database_path)
    database.init()
    assert database.discover(
        job_id="135006927",
        title="Existing",
        company="Example",
        url="https://hh.ru/vacancy/135006927",
        description_hash="hash",
        search_query="DevOps",
        discovered_at=datetime(2026, 7, 29, tzinfo=UTC),
    )
    page = SearchPage(
        [
            SearchCard("https://hh.ru/vacancy/135006927", "Existing"),
            SearchCard("https://hh.ru/vacancy/135006928", "New"),
            SearchCard("https://example.com/ad", "Ad"),
        ]
    )

    async def no_sleep(_seconds: float) -> None:
        return None

    client = HHClient(
        FakeContext(page),
        settings,
        database,
        ApprovalGuard(settings, database),
        sleep=no_sleep,
    )

    result = asyncio.run(client.search_vacancies("DevOps", (), ()))

    assert result.found_results == 2
    assert result.duplicates == 1
    assert [item.id for item in result.summaries] == ["135006928"]


def test_search_returns_only_pending_existing_vacancies_as_repeats(
    tmp_path: Path,
) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        min_seconds_between_actions=0,
        max_pages_per_query=1,
        max_vacancies_per_query=1,
    )
    database = Database(settings.database_path)
    database.init()
    now = datetime(2026, 7, 30, tzinfo=UTC)
    for job_id in ("135006927", "135006928", "135006929"):
        assert database.discover(
            job_id=job_id,
            title="Existing",
            company="Example",
            url=f"https://hh.ru/vacancy/{job_id}",
            description_hash="hash",
            search_query="DevOps",
            discovered_at=now,
        )
        assert database.request_approval(
            job_id=job_id,
            cover_letter="Letter",
            llm_decision=True,
            llm_reason="Relevant",
            confidence=0.9,
            now=now,
        )
    assert database.skip("135006928", 42, 42)
    permit = database.approve("135006929", 42, 42, now, 30)
    assert permit
    claim = database.claim_application(
        job_id="135006929",
        permit=permit,
        telegram_user_id=42,
        expected_user_id=42,
        app_mode="approval",
        enable_real_apply=True,
        daily_limit=10,
        now=now,
    )
    assert claim.allowed
    assert database.complete_application(
        "135006929", permit, success=True, now=now
    )
    page = SearchPage(
        [
            SearchCard("https://hh.ru/vacancy/135006927", "Pending"),
            SearchCard("https://hh.ru/vacancy/135006928", "Skipped"),
            SearchCard("https://hh.ru/vacancy/135006929", "Applied"),
            SearchCard("https://hh.ru/vacancy/135006930", "New"),
        ]
    )

    async def no_sleep(_seconds: float) -> None:
        return None

    client = HHClient(
        FakeContext(page),
        settings,
        database,
        ApprovalGuard(settings, database),
        sleep=no_sleep,
    )

    result = asyncio.run(client.search_vacancies("DevOps", (), ()))

    assert [(item.id, item.previously_sent) for item in result.summaries] == [
        ("135006927", True),
        ("135006930", False),
    ]
    assert result.duplicates == 3


def test_read_vacancy_collects_selection_metadata(tmp_path: Path) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        min_seconds_between_actions=0,
    )
    database = Database(settings.database_path)
    database.init()

    async def no_sleep(_seconds: float) -> None:
        return None

    client = HHClient(
        FakeContext(VacancyPage()),
        settings,
        database,
        ApprovalGuard(settings, database),
        sleep=no_sleep,
    )
    summary = VacancySummary(
        "job-1", "Junior Python Developer", "https://hh.ru/vacancy/1", "Python"
    )

    result = asyncio.run(client.read_vacancy(summary))

    assert result.state is PageState.VACANCY_LOADED
    assert result.employment_form == "PART"
    assert result.work_format == "REMOTE"
    assert result.location == "Казань"
    assert result.experience == "Опыт не требуется"
    assert result.company_url == "https://hh.ru/employer/123"


def test_read_company_details_parses_decimal_comma_and_review_count(
    tmp_path: Path,
) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
    )
    database = Database(settings.database_path)
    database.init()
    page = EmployerPage("3,4", "14 отзывов")

    async def no_sleep(_seconds: float) -> None:
        return None

    client = HHClient(
        FakeContext(page),
        settings,
        database,
        ApprovalGuard(settings, database),
        sleep=no_sleep,
    )

    result = asyncio.run(client.read_company_details("https://hh.ru/employer/123"))

    assert result.rating == 3.4
    assert result.reviews_count == 14
    assert page.visited_url == "https://hh.ru/employer/123"
    assert page.closed


def test_read_company_details_returns_empty_values_when_widget_is_absent(
    tmp_path: Path,
) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
    )
    database = Database(settings.database_path)
    database.init()

    async def no_sleep(_seconds: float) -> None:
        return None

    client = HHClient(
        FakeContext(EmployerPage()),
        settings,
        database,
        ApprovalGuard(settings, database),
        sleep=no_sleep,
    )

    result = asyncio.run(client.read_company_details("https://hh.ru/employer/123"))

    assert result.rating is None
    assert result.reviews_count is None


def test_login_check_retries_temporary_navigation_errors(tmp_path: Path) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        min_seconds_between_actions=0,
    )
    database = Database(settings.database_path)
    database.init()
    page = RetryLoginPage()

    async def no_sleep(_seconds: float) -> None:
        return None

    client = HHClient(
        FakeContext(page),
        settings,
        database,
        ApprovalGuard(settings, database),
        sleep=no_sleep,
    )

    assert asyncio.run(client.ensure_login())
    assert page.attempts == 3


@pytest.mark.parametrize("redirect", [False, True])
def test_headless_login_requires_positive_session_marker(tmp_path: Path, redirect: bool) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        browser_headless=True,
    )
    database = Database(settings.database_path)
    page = FakePage('[data-qa="mainmenu_applicantProfile"]' if redirect else "")
    if redirect:
        page.url = "https://hh.ru/auth/login"
    client = HHClient(FakeContext(page), settings, database, ApprovalGuard(settings, database))

    assert not asyncio.run(client.ensure_login())


@pytest.mark.parametrize("signed_in", [False, True])
def test_interactive_login_rechecks_session_after_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signed_in: bool
) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        browser_headless=False,
    )

    class LoginPage(FakePage):
        completed_prompt = False

        async def goto(self, url: str, **kwargs) -> None:
            if self.completed_prompt:
                self.url = url
                if signed_in:
                    self.visible_selector = '[data-qa="mainmenu_applicantProfile"]'
            else:
                self.url = "https://hh.ru/account/login"

    page = LoginPage()

    def confirm(_prompt: str) -> None:
        page.completed_prompt = True

    monkeypatch.setattr("builtins.input", confirm)
    database = Database(settings.database_path)
    client = HHClient(FakeContext(page), settings, database, ApprovalGuard(settings, database))

    assert asyncio.run(client.ensure_login()) is signed_in


def test_captcha_solution_uses_submit_button(tmp_path: Path) -> None:
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        min_seconds_between_actions=0,
    )
    database = Database(settings.database_path)
    database.init()
    page = CaptchaPage()
    client = HHClient(
        FakeContext(page), settings, database, ApprovalGuard(settings, database)
    )
    summary = VacancySummary(
        "job-1", "Developer", "https://example.com/vacancy/job-1", "Python"
    )

    async def solve(*_args):
        return "abcd"

    result = asyncio.run(client._solve_captcha(page, summary, solve))

    assert result is PageState.VACANCY_LOADED
    assert page.solution == "abcd"
    assert page.actions == ["click:submit"]


@pytest.mark.parametrize(
    ("title", "excluded", "expected"),
    [
        ("Senior Python developer", (), "senior"),
        ("Backend-разработчик, Middle", (), "middle"),
        ("Python Intern", (), None),
        ("Стажёр Python", (), None),
        ("Менеджер по продажам", (), None),
        ("Python sales engineer", ("sales",), "sales"),
        ("Python developer", (), None),
        ("Python developer at Factory", (), None),
        ("Junior Contractor", (), None),
        ("CTO / Python developer", (), "cto"),
    ],
)
def test_title_filter_returns_the_matched_reason(
    title: str, excluded: tuple[str, ...], expected: str | None
) -> None:
    assert title_rejection_reason(title, excluded) == expected


@pytest.mark.parametrize(
    ("employment", "work_format", "location", "expected"),
    [
        ("PART", "REMOTE", "Россия", None),
        ("PART", "HYBRID", "Казань", None),
        ("PART", "HYBRID", "Иннополис", None),
        ("FULL", "REMOTE", "Россия", "employment_form=FULL"),
        ("unknown", "REMOTE", "Россия", "employment_form=unknown"),
        ("PART", "OFFICE", "Казань", "work_format=OFFICE"),
        ("PART", "HYBRID", "Москва", "hybrid_location=Москва"),
    ],
)
def test_vacancy_policy_is_strict_before_llm(
    employment: str,
    work_format: str,
    location: str,
    expected: str | None,
) -> None:
    assert vacancy_rejection_reason(
        title="Junior Python developer",
        employment_form=employment,
        work_format=work_format,
        location=location,
        hybrid_locations=("Иннополис", "Казань"),
        excluded_positions=(),
    ) == expected

def test_vacancy_policy_honors_enabled_work_formats() -> None:
    assert vacancy_rejection_reason(
        title="Junior Python developer",
        employment_form="PART",
        work_format="HYBRID",
        location="Иннополис",
        hybrid_locations=("Иннополис",),
        excluded_positions=(),
        work_formats=("REMOTE",),
    ) == "work_format=HYBRID"


@pytest.mark.parametrize("outcome", ["result", "empty", "unavailable"])
def test_search_waits_for_result_or_explicit_empty_state(tmp_path: Path, outcome: str):
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        min_seconds_between_actions=0,
        max_pages_per_query=1,
    )
    database = Database(settings.database_path)
    database.init()

    class LoadingSearchPage(SearchPage):
        waited = False

        def locator(self, selector):
            if ", " in selector:
                class LoadingLocator(FakeLocator):
                    async def wait_for(self, *, state, timeout):
                        page.waited = True
                        if outcome == "unavailable":
                            raise PlaywrightTimeoutError("no result marker")
                        if outcome == "result":
                            page.cards = [SearchCard("https://hh.ru/vacancy/123", "Junior")]
                            results.cards = page.cards

                return LoadingLocator(False)
            if "serp-item__title" in selector:
                return results
            return FakeLocator(self.waited and outcome == "empty" and "no-vacancies" in selector)

    page = LoadingSearchPage()
    results = SearchLocator([])
    client = HHClient(FakeContext(page), settings, database, ApprovalGuard(settings, database))

    result = asyncio.run(client.search_vacancies("Python", (), ()))

    assert page.waited
    assert result.found_results == int(outcome == "result")
    assert result.error_reason == (
        "search_results_unavailable" if outcome == "unavailable" else ""
    )


def test_message_delivery_retries_and_notifies_on_new_unread_transition(tmp_path: Path):
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        min_seconds_between_actions=0,
    )
    database = Database(settings.database_path)
    database.init()

    class Negotiation:
        unread = True

        async def get_attribute(self, attribute, **kwargs):
            return None

        def locator(self, selector):
            if "badge" in selector:
                return FakeLocator(self.unread)
            if "vacancy-link" in selector:
                return TextLocator("Junior", "/vacancy/123")
            return FakeLocator(False)

    card = Negotiation()

    class NegotiationsPage(FakePage):
        def locator(self, selector):
            return SearchLocator([card])

    client = HHClient(
        FakeContext(NegotiationsPage()), settings, database, ApprovalGuard(settings, database)
    )
    attempts = []

    async def notify(message):
        attempts.append(message)
        if len(attempts) == 1:
            raise RuntimeError("Telegram unavailable")

    async def poll():
        await client.check_messages(notify)
        await client.check_messages(notify)
        await client.check_messages(notify)
        card.unread = False
        await client.check_messages(notify)
        card.unread = True
        await client.check_messages(notify)

    asyncio.run(poll())

    assert len(attempts) == 3
    assert all("https://hh.ru/vacancy/123" in message for message in attempts)


@pytest.mark.parametrize("marker", ["message_id", "preview", "count", "timestamp"])
def test_new_message_is_delivered_even_if_conversation_stays_unread(
    tmp_path: Path, marker: str
):
    settings = replace(
        load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV),
        database_path=tmp_path / "agent.db",
        min_seconds_between_actions=0,
    )
    database = Database(settings.database_path)
    database.init()

    class Negotiation:
        latest = "1"
        unread = True

        async def get_attribute(self, attribute, **kwargs):
            return self.latest if attribute == "data-latest-message-id" and marker == "message_id" else None

        def locator(self, selector):
            if "badge" in selector:
                badge = TextLocator(self.latest if marker == "count" else "Новое")
                badge.visible = self.unread
                return badge
            if "vacancy-link" in selector:
                return TextLocator("Junior", "/vacancy/123")
            if "preview" in selector and marker == "preview":
                return TextLocator(self.latest)
            if "time" in selector and marker == "timestamp":
                class Timestamp(TextLocator):
                    async def get_attribute(self, attribute, **kwargs):
                        return f"2026-07-26T09:00:0{card.latest}Z" if attribute == "datetime" else None

                return Timestamp(self.latest)
            return FakeLocator(False)

    card = Negotiation()

    class NegotiationsPage(FakePage):
        def locator(self, selector):
            return SearchLocator([card])

    def client():
        reopened = Database(settings.database_path)
        return HHClient(
            FakeContext(NegotiationsPage()), settings, reopened,
            ApprovalGuard(settings, reopened), sleep=lambda _: asyncio.sleep(0),
        )

    attempts = []

    async def notify(message):
        attempts.append(message)
        if len(attempts) == 2:
            raise RuntimeError("Telegram unavailable")

    async def poll():
        await client().check_messages(notify)
        await client().check_messages(notify)
        assert len(attempts) == 1
        card.latest = "2"
        await client().check_messages(notify)
        await client().check_messages(notify)
        await client().check_messages(notify)
        assert len(attempts) == 3
        card.unread = False
        await client().check_messages(notify)
        card.unread = True
        await client().check_messages(notify)
        assert len(attempts) == 4

    asyncio.run(poll())
