import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

from database import Database, VacancyStatus


NOW = datetime(2026, 7, 26, 9, 0, tzinfo=UTC)


def make_database(tmp_path: Path) -> Database:
    database = Database(tmp_path / "agent.db")
    database.init()
    return database


def discover(database: Database, job_id: str = "job-1", letter: str = "Letter") -> None:
    assert database.discover(
        job_id=job_id,
        title="Python developer",
        company="Example",
        url=f"https://example.com/vacancy/{job_id}",
        description_hash="abc123",
        search_query="Python",
        discovered_at=NOW,
    )
    if letter:
        assert database.request_approval(
            job_id=job_id,
            cover_letter=letter,
            llm_decision=True,
            llm_reason="Profile matches",
            confidence=0.8,
            now=NOW,
        )


def approve(database: Database, job_id: str = "job-1", letter: str = "Letter") -> str:
    discover(database, job_id, letter)
    token = database.approve(
        job_id=job_id,
        telegram_user_id=42,
        expected_user_id=42,
        now=NOW + timedelta(minutes=1),
        ttl_minutes=30,
    )
    assert token
    return token


def claim(database: Database, job_id: str, token: str, **overrides: object):
    arguments = {
        "job_id": job_id,
        "permit": token,
        "telegram_user_id": 42,
        "expected_user_id": 42,
        "app_mode": "approval",
        "enable_real_apply": True,
        "daily_limit": 5,
        "now": NOW + timedelta(minutes=2),
    }
    arguments.update(overrides)
    return database.claim_application(**arguments)


def test_status_transitions_are_conditional_and_terminal(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    discover(database, letter="")

    assert database.get("job-1").status is VacancyStatus.DISCOVERED
    assert database.transition(
        "job-1", VacancyStatus.DISCOVERED, VacancyStatus.REJECTED_BY_FILTER
    )
    assert not database.transition(
        "job-1", VacancyStatus.DISCOVERED, VacancyStatus.PENDING_APPROVAL
    )
    assert database.get("job-1").status is VacancyStatus.REJECTED_BY_FILTER


def test_cover_letter_updates_only_while_pending(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    discover(database)

    assert database.update_pending_cover_letter("job-1", "Новая версия.")
    assert database.get("job-1").cover_letter == "Новая версия."
    assert database.skip("job-1", 42, 42)
    assert not database.update_pending_cover_letter("job-1", "Поздняя версия.")
    assert database.get("job-1").cover_letter == "Новая версия."


def test_duplicate_discovery_is_rejected(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    discover(database, letter="")

    assert not database.discover(
        job_id="job-1",
        title="Duplicate",
        company="Other",
        url="https://example.com/duplicate",
        description_hash="different",
        search_query="Other",
        discovered_at=NOW,
    )
    assert database.get("job-1").title == "Python developer"


def test_company_details_and_conditions_survive_reopen(tmp_path: Path) -> None:
    path = tmp_path / "agent.db"
    database = Database(path)
    database.init()

    assert database.discover(
        job_id="job-company",
        title="Junior Python developer",
        company="Example & Co",
        company_url="https://hh.ru/employer/123",
        url="https://hh.ru/vacancy/456",
        description_hash="abc123",
        search_query="Python junior",
        employment_form="part",
        work_format="remote",
        discovered_at=NOW,
    )
    assert database.store_company_details("job-company", rating=4.7, reviews_count=128)

    vacancy = Database(path).get("job-company")

    assert vacancy is not None
    assert vacancy.company_url == "https://hh.ru/employer/123"
    assert vacancy.company_rating == 4.7
    assert vacancy.company_reviews_count == 128
    assert vacancy.employment_form == "part"
    assert vacancy.work_format == "remote"


def test_fit_summary_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "agent.db"
    database = Database(path)
    database.init()
    discover(database, letter="")

    assert database.store_analysis(
        "job-1",
        cover_letter="Letter",
        llm_decision=True,
        llm_reason="Internal filter reason.",
        confidence=0.8,
        fit_summary="Опыт: backend-сервисы.\nФормат: удалённо.",
    )

    vacancy = Database(path).get("job-1")

    assert vacancy is not None
    assert vacancy.llm_reason == "Internal filter reason."
    assert vacancy.fit_summary == "Опыт: backend-сервисы.\nФормат: удалённо."


def test_search_run_survives_reopen_with_aggregated_reasons(tmp_path: Path) -> None:
    path = tmp_path / "agent.db"
    database = Database(path)
    database.init()

    database.save_search_run(
        started_at=NOW,
        finished_at=NOW + timedelta(seconds=12),
        state="completed",
        query_count=2,
        found_results=9,
        new_vacancies=4,
        duplicates=5,
        rejected_by_filter=2,
        rejected_by_llm=2,
        telegram_cards=0,
        error_count=1,
        rejection_reasons={"metadata_unknown": 2},
        error_reasons={"network_error": 1},
        last_safe_error="network_error",
    )

    run = Database(path).latest_search_run()

    assert run is not None
    assert run.state == "completed"
    assert run.found_results == 9
    assert run.rejection_reasons == {"metadata_unknown": 2}
    assert run.error_reasons == {"network_error": 1}


def test_search_run_can_record_notification_error(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    run_id = database.save_search_run(
        started_at=NOW,
        finished_at=NOW,
        state="completed",
        query_count=1,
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

    assert database.record_search_run_error(run_id, "telegram_error")
    run = database.latest_search_run()
    assert run is not None
    assert run.error_count == 1
    assert run.error_reasons == {"telegram_error": 1}
    assert run.last_safe_error == "telegram_error"


def test_init_adds_company_columns_without_losing_existing_vacancy(tmp_path: Path) -> None:
    path = tmp_path / "agent.db"
    database = Database(path)
    database.init()
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE vacancies RENAME TO vacancies_before_company_fields")
        connection.execute(
            """
            CREATE TABLE vacancies AS
            SELECT id, title, company, url, description_hash, search_query,
                   llm_decision, llm_reason, confidence, cover_letter, status,
                   discovered_at, approval_requested_at, approval_expires_at,
                   approved_at, applying_at, submit_attempted_at, applied_at,
                   approver_id, permit_hash, error_text
            FROM vacancies_before_company_fields
            """
        )
        connection.execute("DROP TABLE vacancies_before_company_fields")
        connection.execute(
            """
            INSERT INTO vacancies (
                id, title, company, url, description_hash, search_query,
                cover_letter, status, discovered_at, error_text
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "existing",
                "Existing vacancy",
                "Existing company",
                "https://hh.ru/vacancy/1",
                "hash",
                "Python",
                "",
                VacancyStatus.DISCOVERED.value,
                NOW.isoformat(),
                "",
            ),
        )

    database.init()
    vacancy = database.get("existing")

    assert vacancy is not None
    assert vacancy.company == "Existing company"
    assert vacancy.company_url == ""
    assert vacancy.company_rating is None
    assert vacancy.company_reviews_count is None
    assert vacancy.analysis_attempts == 0
    assert vacancy.analysis_retry_at is None
    assert vacancy.employment_form == "unknown"
    assert vacancy.work_format == "unknown"
    assert vacancy.fit_summary == ""


def test_unprocessed_discovered_returns_only_interrupted_rows(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    discover(database, "interrupted", letter="")
    discover(database, "previewed", letter="")
    assert database.store_analysis(
        "previewed",
        cover_letter="Letter",
        llm_decision=True,
        llm_reason="Profile matches",
        confidence=0.8,
    )
    discover(database, "rejected", letter="")
    assert database.transition(
        "rejected", VacancyStatus.DISCOVERED, VacancyStatus.REJECTED_BY_FILTER
    )

    assert [row.id for row in database.unprocessed_discovered()] == ["interrupted"]


def test_pending_card_does_not_expire_before_user_click(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    discover(database)

    assert database.get("job-1").approval_expires_at is None
    assert database.expire_approved(NOW + timedelta(days=1)) == 0
    assert database.get("job-1").status is VacancyStatus.PENDING_APPROVAL


def test_approval_click_starts_permission_ttl(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    discover(database)

    permit = database.approve("job-1", 42, 42, NOW + timedelta(hours=8), 30)

    assert permit
    vacancy = database.get("job-1")
    assert vacancy.status is VacancyStatus.APPROVED
    assert vacancy.approval_expires_at == (NOW + timedelta(hours=8, minutes=30)).isoformat()


def test_expired_row_is_not_resurrected(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    discover(database)

    assert database.transition("job-1", VacancyStatus.PENDING_APPROVAL, VacancyStatus.EXPIRED)
    assert database.approve("job-1", 42, 42, NOW, 30) is None
    assert database.get("job-1").status is VacancyStatus.EXPIRED

def test_foreign_user_cannot_approve_or_skip(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    discover(database)

    assert (
        database.approve(
            job_id="job-1",
            telegram_user_id=99,
            expected_user_id=42,
            now=NOW + timedelta(minutes=1),
            ttl_minutes=30,
        )
        is None
    )
    assert not database.skip("job-1", telegram_user_id=99, expected_user_id=42)
    assert database.get("job-1").status is VacancyStatus.PENDING_APPROVAL


def test_claim_rechecks_mode_feature_flag_and_user(tmp_path: Path) -> None:
    for name, override in (
        ("dry", {"app_mode": "dry_run"}),
        ("disabled", {"enable_real_apply": False}),
        ("foreign", {"telegram_user_id": 99}),
    ):
        database = Database(tmp_path / f"{name}.db")
        database.init()
        token = approve(database)

        result = claim(database, "job-1", token, **override)

        assert not result.allowed
        assert database.get("job-1").status is VacancyStatus.APPROVED


def test_invalid_or_reused_permit_cannot_claim_twice(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    token = approve(database)

    assert not claim(database, "job-1", "forged").allowed
    assert claim(database, "job-1", token).allowed
    assert not claim(database, "job-1", token).allowed
    assert database.get("job-1").status is VacancyStatus.APPLYING


def test_empty_letter_and_expired_permission_are_blocked(tmp_path: Path) -> None:
    empty_database = Database(tmp_path / "empty.db")
    empty_database.init()
    discover(empty_database, letter="")
    assert empty_database.request_approval(
        job_id="job-1",
        cover_letter="   ",
        llm_decision=True,
        llm_reason="Profile matches",
        confidence=0.8,
        now=NOW,
    )
    assert empty_database.approve("job-1", 42, 42, NOW + timedelta(minutes=1), 30) is None
    assert empty_database.get("job-1").status is VacancyStatus.PENDING_APPROVAL

    expired_database = Database(tmp_path / "expired.db")
    expired_database.init()
    token = approve(expired_database)
    result = claim(
        expired_database,
        "job-1",
        token,
        now=NOW + timedelta(minutes=31),
    )
    assert not result.allowed
    assert expired_database.get("job-1").status is VacancyStatus.EXPIRED


def test_daily_limit_uses_persisted_applied_rows(tmp_path: Path) -> None:
    path = tmp_path / "agent.db"
    database = Database(path)
    database.init()
    first_token = approve(database, "job-1")
    assert claim(database, "job-1", first_token, daily_limit=1).allowed
    assert database.complete_application(
        "job-1", first_token, success=True, now=NOW + timedelta(minutes=3)
    )

    reopened = Database(path)
    second_token = approve(reopened, "job-2")
    second_claim = claim(reopened, "job-2", second_token, daily_limit=1)

    assert reopened.applied_today(NOW + timedelta(minutes=4)) == 1
    assert not second_claim.allowed
    assert reopened.get("job-2").status is VacancyStatus.PENDING_APPROVAL


def test_daily_limit_atomically_counts_in_progress_claims(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    first_token = approve(database, "job-1")
    second_token = approve(database, "job-2")

    assert claim(database, "job-1", first_token, daily_limit=1).allowed
    second_claim = claim(database, "job-2", second_token, daily_limit=1)

    assert not second_claim.allowed
    assert second_claim.reason == "daily_limit"
    assert database.get("job-2").status is VacancyStatus.PENDING_APPROVAL


def test_only_the_claimant_permit_can_complete_application(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    token = approve(database)
    assert claim(database, "job-1", token).allowed

    assert not database.complete_application(
        "job-1", "forged", success=True, now=NOW + timedelta(minutes=3)
    )
    assert database.get("job-1").status is VacancyStatus.APPLYING
    assert database.complete_application(
        "job-1", token, success=True, now=NOW + timedelta(minutes=3)
    )


def test_failed_final_submit_attempt_keeps_daily_reservation(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    first_token = approve(database, "job-1")
    second_token = approve(database, "job-2")
    assert claim(database, "job-1", first_token, daily_limit=1).allowed
    assert database.mark_submit_attempt(
        "job-1", first_token, now=NOW + timedelta(minutes=3), daily_limit=1
    )
    assert database.complete_application(
        "job-1",
        first_token,
        success=False,
        now=NOW + timedelta(minutes=3),
        error_text="success signal missing",
    )

    assert database.get("job-1").status.value == "submission_unknown"
    assert not claim(database, "job-2", second_token, daily_limit=1).allowed


def test_concurrent_claim_has_one_winner(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    token = approve(database)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: claim(database, "job-1", token), range(2)))

    assert [result.allowed for result in results].count(True) == 1
    assert database.get("job-1").status is VacancyStatus.APPLYING


def test_legacy_applied_jobs_is_preserved_and_not_imported(tmp_path: Path) -> None:
    path = tmp_path / "agent.db"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE applied_jobs (id TEXT PRIMARY KEY, title TEXT, url TEXT, applied_at TEXT)"
        )
        connection.execute(
            "INSERT INTO applied_jobs VALUES (?, ?, ?, ?)",
            ("legacy", "Rejected in old version", "https://example.com/legacy", "2026-07-20"),
        )

    database = Database(path)
    database.init()

    assert database.get("legacy") is None
    assert database.applied_today(NOW) == 0
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT title FROM applied_jobs").fetchone()[0] == "Rejected in old version"


def test_stale_approval_revision_is_rejected_atomically(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    discover(database)
    old_revision = database.get("job-1").approval_revision
    assert database.update_pending_cover_letter("job-1", "New letter")

    assert database.approve("job-1", 42, 42, NOW, 30, approval_revision=old_revision) is None
    current = database.get("job-1")
    assert current.status is VacancyStatus.PENDING_APPROVAL
    assert database.approve("job-1", 42, 42, NOW, 30, approval_revision=current.approval_revision)


def test_startup_recovers_interrupted_application_by_submit_attempt(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    unclaimed = approve(database, "unclaimed")
    unclaimed_revision = database.get("unclaimed").approval_revision
    before = approve(database, "before")
    after = approve(database, "after")
    assert claim(database, "before", before).allowed
    assert claim(database, "after", after).allowed
    assert database.mark_submit_attempt("after", after, now=NOW, daily_limit=5)

    reopened = make_database(tmp_path)
    assert [row.id for row in reopened.recover_interrupted_applications()] == ["after"]
    assert reopened.get("before").status is VacancyStatus.PENDING_APPROVAL
    recovered = reopened.get("unclaimed")
    assert recovered.status is VacancyStatus.PENDING_APPROVAL
    assert recovered.approved_at is None and recovered.approver_id is None
    assert recovered.approval_expires_at is None
    assert not claim(reopened, "unclaimed", unclaimed).allowed
    assert reopened.approve(
        "unclaimed", 42, 42, NOW, 30, approval_revision=unclaimed_revision
    ) is None
    assert reopened.get("after").status.value == "submission_unknown"
    assert not claim(reopened, "before", before).allowed
    assert reopened.approve("after", 42, 42, NOW, 30) is None
    assert reopened.recover_interrupted_applications() == []


def test_processing_failure_requeues_pending_card_then_stops_at_limit(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    discover(database)
    retry_at = NOW + timedelta(minutes=5)

    assert database.record_processing_failure("job-1", reason="transport", retry_at=retry_at, attempts=1)
    assert database.unprocessed_discovered(now=NOW) == []
    retry = database.unprocessed_discovered(now=retry_at)[0]
    assert retry.analysis_attempts == 1
    assert retry.llm_decision is None
    assert retry.status is VacancyStatus.DISCOVERED
    assert database.record_processing_failure("job-1", reason="transport", retry_at=None, attempts=2)
    assert database.get("job-1").status is VacancyStatus.APPLY_FAILED
    assert not database.record_processing_failure("job-1", reason="transport", retry_at=retry_at, attempts=3)


def test_refresh_updates_only_discovered_vacancy_details(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    discover(database, "pending")
    discover(database, "retry", letter="")
    details = dict(company="Updated", company_url="https://example.com/company",
                   description_hash="new", employment_form="PART", work_format="REMOTE")

    assert database.refresh_discovered_details("retry", **details)
    assert not database.refresh_discovered_details("pending", **details)
    assert database.get("retry").work_format == "REMOTE"
    assert database.get("pending").company == "Example"


def test_clearing_processed_message_releases_only_requested_marker(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    assert database.add_processed_message("one", "chat", "text")
    assert database.add_processed_message("two", "chat", "text")

    assert database.clear_processed_message("one")
    assert not database.is_message_processed("one")
    assert database.is_message_processed("two")


def test_old_status_constraint_migrates_without_losing_inflight_attempt(tmp_path: Path) -> None:
    path = tmp_path / "agent.db"
    database = make_database(tmp_path)
    token = approve(database)
    assert claim(database, "job-1", token).allowed
    assert database.mark_submit_attempt("job-1", token, now=NOW, daily_limit=5)
    with sqlite3.connect(path) as connection:
        schema = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'vacancies'"
        ).fetchone()[0]
        connection.execute("ALTER TABLE vacancies RENAME TO current_vacancies")
        connection.execute(schema.replace(", 'submission_unknown'", ""))
        connection.execute("INSERT INTO vacancies SELECT * FROM current_vacancies")
        connection.execute("DROP TABLE current_vacancies")
        connection.execute("ALTER TABLE vacancies DROP COLUMN approval_revision")

    database.init()
    recovered, = database.recover_interrupted_applications()

    assert recovered.status is VacancyStatus.SUBMISSION_UNKNOWN
    assert recovered.id == "job-1"
    assert recovered.cover_letter == "Letter"
    assert recovered.submit_attempted_at == NOW.isoformat()
    assert recovered.approval_revision == 0
    database.init()


def test_quota_at_submit_recheck_releases_old_day_claim(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    first_token = approve(database, "job-1")
    second_token = approve(database, "job-2")
    tonight = NOW.replace(hour=23, minute=55)
    tomorrow = tonight + timedelta(minutes=6)
    with sqlite3.connect(database.path) as connection:
        connection.execute(
            "UPDATE vacancies SET approval_expires_at = ?",
            ((tomorrow + timedelta(minutes=15)).isoformat(),),
        )
    assert claim(database, "job-1", first_token, now=tonight, daily_limit=1).allowed
    assert claim(database, "job-2", second_token, now=tomorrow, daily_limit=1).allowed
    assert database.mark_submit_attempt("job-2", second_token, now=tomorrow, daily_limit=1)

    assert not database.mark_submit_attempt("job-1", first_token, now=tomorrow, daily_limit=1)
    assert database.get("job-1").status is VacancyStatus.PENDING_APPROVAL
    assert database.get("job-1").submit_attempted_at is None
    assert not claim(database, "job-1", first_token, now=tomorrow, daily_limit=1).allowed
