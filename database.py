from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from enum import Enum
from pathlib import Path
from typing import Iterable


class VacancyStatus(str, Enum):
    DISCOVERED = "discovered"
    REJECTED_BY_FILTER = "rejected_by_filter"
    REJECTED_BY_LLM = "rejected_by_llm"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    APPLYING = "applying"
    SKIPPED = "skipped"
    APPLIED = "applied"
    APPLY_FAILED = "apply_failed"
    SUBMISSION_UNKNOWN = "submission_unknown"
    EXPIRED = "expired"


@dataclass(frozen=True)
class Vacancy:
    id: str
    title: str
    company: str
    company_url: str
    company_rating: float | None
    company_reviews_count: int | None
    url: str
    description_hash: str
    search_query: str
    employment_form: str
    work_format: str
    llm_decision: bool | None
    llm_reason: str
    fit_summary: str
    confidence: float | None
    cover_letter: str
    status: VacancyStatus
    discovered_at: str
    approval_revision: int
    approval_requested_at: str | None
    approval_expires_at: str | None
    approved_at: str | None
    applying_at: str | None
    submit_attempted_at: str | None
    applied_at: str | None
    approver_id: int | None
    error_text: str
    analysis_attempts: int
    analysis_retry_at: str | None
    preview_with_actions: bool | None
    preview_attempts: int


@dataclass(frozen=True)
class MistralKeyRow:
    id: int
    encrypted_key: str = field(repr=False)
    key_hmac: str = field(repr=False)
    suffix: str
    status: str
    cooldown_until: str | None
    last_checked_at: str | None
    last_error_type: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class SearchRun:
    id: int
    started_at: str
    finished_at: str
    state: str
    query_count: int
    found_results: int
    new_vacancies: int
    duplicates: int
    rejected_by_filter: int
    rejected_by_llm: int
    telegram_cards: int
    error_count: int
    rejection_reasons: dict[str, int]
    error_reasons: dict[str, int]
    last_safe_error: str
    circuit_reason: str


@dataclass(frozen=True)
class ClaimResult:
    allowed: bool
    reason: str
    vacancy: Vacancy | None = None


ALLOWED_TRANSITIONS = {
    VacancyStatus.DISCOVERED: {
        VacancyStatus.REJECTED_BY_FILTER,
        VacancyStatus.REJECTED_BY_LLM,
        VacancyStatus.PENDING_APPROVAL,
        VacancyStatus.APPLY_FAILED,
    },
    VacancyStatus.PENDING_APPROVAL: {
        VacancyStatus.APPROVED,
        VacancyStatus.SKIPPED,
        VacancyStatus.EXPIRED,
        VacancyStatus.APPLY_FAILED,
    },
    VacancyStatus.APPROVED: {
        VacancyStatus.APPLYING,
        VacancyStatus.EXPIRED,
        VacancyStatus.APPLY_FAILED,
    },
    VacancyStatus.APPLYING: {
        VacancyStatus.APPLIED,
        VacancyStatus.APPLY_FAILED,
    },
}


def _as_utc(value: datetime) -> datetime:
    return (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone(UTC)


def _iso(value: datetime) -> str:
    return _as_utc(value).isoformat()


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        statuses = ", ".join(f"'{status.value}'" for status in VacancyStatus)
        vacancy_schema = f"""
        CREATE TABLE IF NOT EXISTS vacancies (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            company TEXT NOT NULL DEFAULT '',
            company_url TEXT NOT NULL DEFAULT '',
            company_rating REAL,
            company_reviews_count INTEGER,
            url TEXT NOT NULL,
            description_hash TEXT NOT NULL DEFAULT '',
            search_query TEXT NOT NULL DEFAULT '',
            employment_form TEXT NOT NULL DEFAULT 'unknown',
            work_format TEXT NOT NULL DEFAULT 'unknown',
            llm_decision INTEGER,
            llm_reason TEXT NOT NULL DEFAULT '',
            fit_summary TEXT NOT NULL DEFAULT '',
            confidence REAL,
            cover_letter TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL CHECK (status IN ({statuses})),
            discovered_at TEXT NOT NULL,
            approval_revision INTEGER NOT NULL DEFAULT 0,
            approval_requested_at TEXT,
            approval_expires_at TEXT,
            approved_at TEXT,
            applying_at TEXT,
            submit_attempted_at TEXT,
            applied_at TEXT,
            approver_id INTEGER,
            permit_hash TEXT,
            error_text TEXT NOT NULL DEFAULT '',
            analysis_attempts INTEGER NOT NULL DEFAULT 0,
            analysis_retry_at TEXT,
            preview_with_actions INTEGER,
            preview_attempts INTEGER NOT NULL DEFAULT 0,
            preview_retry_at TEXT
        )
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS applied_jobs (
                    id TEXT PRIMARY KEY,
                    title TEXT,
                    url TEXT,
                    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS chat_messages (
                    msg_id TEXT PRIMARY KEY,
                    chat_id TEXT,
                    text TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            connection.execute(vacancy_schema)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS llm_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    success INTEGER CHECK (success IN (0, 1)),
                    input_tokens INTEGER,
                    output_tokens INTEGER,
                    latency_ms INTEGER,
                    provider_request_id TEXT,
                    error_type TEXT NOT NULL DEFAULT ''
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS llm_requests_started_at_idx ON llm_requests(started_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS llm_requests_provider_idx ON llm_requests(provider)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS mistral_api_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    encrypted_key TEXT NOT NULL,
                    key_hmac TEXT NOT NULL UNIQUE,
                    suffix TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('ready', 'cooldown', 'disabled')),
                    cooldown_until TEXT,
                    last_checked_at TEXT,
                    last_error_type TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS mistral_key_store_meta (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    legacy_import_completed INTEGER NOT NULL CHECK (legacy_import_completed IN (0, 1))
                )
                """
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO mistral_key_store_meta(singleton, legacy_import_completed)
                VALUES (1, 0)
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS search_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (
                        state IN ('completed', 'failed', 'paused_by_circuit_breaker')
                    ),
                    query_count INTEGER NOT NULL DEFAULT 0,
                    found_results INTEGER NOT NULL DEFAULT 0,
                    new_vacancies INTEGER NOT NULL DEFAULT 0,
                    duplicates INTEGER NOT NULL DEFAULT 0,
                    rejected_by_filter INTEGER NOT NULL DEFAULT 0,
                    rejected_by_llm INTEGER NOT NULL DEFAULT 0,
                    telegram_cards INTEGER NOT NULL DEFAULT 0,
                    error_count INTEGER NOT NULL DEFAULT 0,
                    rejection_reasons_json TEXT NOT NULL DEFAULT '{}',
                    error_reasons_json TEXT NOT NULL DEFAULT '{}',
                    last_safe_error TEXT NOT NULL DEFAULT '',
                    circuit_reason TEXT NOT NULL DEFAULT ''
                )
                """
            )
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(vacancies)")
            }
            migrations = {
                "applying_at": "TEXT",
                "submit_attempted_at": "TEXT",
                "company_url": "TEXT NOT NULL DEFAULT ''",
                "company_rating": "REAL",
                "company_reviews_count": "INTEGER",
                "employment_form": "TEXT NOT NULL DEFAULT 'unknown'",
                "work_format": "TEXT NOT NULL DEFAULT 'unknown'",
                "fit_summary": "TEXT NOT NULL DEFAULT ''",
                "analysis_attempts": "INTEGER NOT NULL DEFAULT 0",
                "analysis_retry_at": "TEXT",
                "approval_revision": "INTEGER NOT NULL DEFAULT 0",
                "preview_with_actions": "INTEGER",
                "preview_attempts": "INTEGER NOT NULL DEFAULT 0",
                "preview_retry_at": "TEXT",
            }
            for name, definition in migrations.items():
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE vacancies ADD COLUMN {name} {definition}"
                    )

            schema = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'vacancies'"
            ).fetchone()[0]
            if "CHECK" in schema.upper() and "'submission_unknown'" not in schema:
                # SQLite cannot alter a CHECK constraint in place.
                connection.execute("ALTER TABLE vacancies RENAME TO vacancies_before_unknown")
                connection.execute(vacancy_schema)
                shared_columns = ", ".join(
                    row["name"] for row in connection.execute("PRAGMA table_info(vacancies)")
                    if row["name"] in columns or row["name"] in migrations
                )
                connection.execute(
                    f"INSERT INTO vacancies ({shared_columns}) "
                    f"SELECT {shared_columns} FROM vacancies_before_unknown"
                )
                connection.execute("DROP TABLE vacancies_before_unknown")

            if "preview_with_actions" not in columns:
                connection.execute(
                    """
                    UPDATE vacancies
                    SET llm_decision = 1, preview_with_actions = approval_requested_at IS NOT NULL,
                        preview_attempts = MAX(1, analysis_attempts),
                        preview_retry_at = analysis_retry_at, analysis_retry_at = NULL
                    WHERE status = ? AND error_text = 'telegram_error' AND trim(cover_letter) <> ''
                    """,
                    (VacancyStatus.DISCOVERED.value,),
                )

            connection.execute(
                "CREATE INDEX IF NOT EXISTS vacancies_status_idx ON vacancies(status)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS vacancies_applied_at_idx ON vacancies(applied_at)"
            )

    @staticmethod
    def _vacancy(row: sqlite3.Row | None) -> Vacancy | None:
        if row is None:
            return None
        return Vacancy(
            id=row["id"],
            title=row["title"],
            company=row["company"],
            company_url=row["company_url"],
            company_rating=row["company_rating"],
            company_reviews_count=row["company_reviews_count"],
            url=row["url"],
            description_hash=row["description_hash"],
            search_query=row["search_query"],
            employment_form=row["employment_form"],
            work_format=row["work_format"],
            llm_decision=None if row["llm_decision"] is None else bool(row["llm_decision"]),
            llm_reason=row["llm_reason"],
            fit_summary=row["fit_summary"],
            confidence=row["confidence"],
            cover_letter=row["cover_letter"],
            status=VacancyStatus(row["status"]),
            discovered_at=row["discovered_at"],
            approval_revision=row["approval_revision"],
            approval_requested_at=row["approval_requested_at"],
            approval_expires_at=row["approval_expires_at"],
            approved_at=row["approved_at"],
            applying_at=row["applying_at"],
            submit_attempted_at=row["submit_attempted_at"],
            applied_at=row["applied_at"],
            approver_id=row["approver_id"],
            error_text=row["error_text"],
            analysis_attempts=row["analysis_attempts"],
            analysis_retry_at=row["analysis_retry_at"],
            preview_with_actions=(
                bool(row["preview_with_actions"]) if row["preview_with_actions"] is not None else None
            ),
            preview_attempts=row["preview_attempts"],
        )

    def discover(
        self,
        *,
        job_id: str,
        title: str,
        company: str,
        url: str,
        description_hash: str,
        search_query: str,
        discovered_at: datetime,
        company_url: str = "",
        employment_form: str = "unknown",
        work_format: str = "unknown",
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO vacancies (
                    id, title, company, company_url, url, description_hash,
                    search_query, employment_form, work_format, status, discovered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    title,
                    company,
                    company_url,
                    url,
                    description_hash,
                    search_query,
                    employment_form,
                    work_format,
                    VacancyStatus.DISCOVERED.value,
                    _iso(discovered_at),
                ),
            )
            return cursor.rowcount == 1

    def refresh_discovered_details(
        self,
        job_id: str,
        *,
        company: str,
        company_url: str,
        description_hash: str,
        employment_form: str,
        work_format: str,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE vacancies
                SET company = ?, company_url = ?, description_hash = ?,
                    employment_form = ?, work_format = ?
                WHERE id = ? AND status = ? AND preview_with_actions IS NULL
                """,
                (company, company_url, description_hash, employment_form, work_format,
                 job_id, VacancyStatus.DISCOVERED.value),
            )
            return cursor.rowcount == 1

    def store_company_details(
        self,
        job_id: str,
        *,
        rating: float | None,
        reviews_count: int | None,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE vacancies
                SET company_rating = ?, company_reviews_count = ?
                WHERE id = ?
                """,
                (rating, reviews_count, job_id),
            )
            return cursor.rowcount == 1

    def get(self, job_id: str) -> Vacancy | None:
        with self._connect() as connection:
            return self._vacancy(
                connection.execute("SELECT * FROM vacancies WHERE id = ?", (job_id,)).fetchone()
            )

    def unprocessed_discovered(self, *, now: datetime | None = None) -> list[Vacancy]:
        due_at = _iso(now or datetime.now(UTC))
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM vacancies
                WHERE status = ? AND (
                    (llm_decision IS NULL AND (analysis_retry_at IS NULL OR analysis_retry_at <= ?))
                    OR (preview_with_actions IS NOT NULL AND (preview_retry_at IS NULL OR preview_retry_at <= ?))
                )
                ORDER BY discovered_at
                """,
                (VacancyStatus.DISCOVERED.value, due_at, due_at),
            ).fetchall()
            return [self._vacancy(row) for row in rows]

    def record_processing_failure(
        self, job_id: str, *, reason: str, retry_at: datetime | None, attempts: int
    ) -> bool:
        status = VacancyStatus.DISCOVERED if retry_at is not None else VacancyStatus.APPLY_FAILED
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE vacancies SET status = ?, error_text = ?, analysis_retry_at = ?,
                    analysis_attempts = ?, llm_decision = NULL
                WHERE id = ? AND status IN (?, ?) AND preview_with_actions IS NULL
                """,
                (
                    status.value, reason, _iso(retry_at) if retry_at is not None else None,
                    attempts, job_id, VacancyStatus.DISCOVERED.value,
                    VacancyStatus.PENDING_APPROVAL.value,
                ),
            )
            return cursor.rowcount == 1

    def transition(
        self,
        job_id: str,
        expected: VacancyStatus | Iterable[VacancyStatus],
        target: VacancyStatus,
        **fields: object,
    ) -> bool:
        expected_statuses = (
            (expected,) if isinstance(expected, VacancyStatus) else tuple(expected)
        )
        if not expected_statuses or any(
            target not in ALLOWED_TRANSITIONS.get(status, set()) for status in expected_statuses
        ):
            return False
        allowed_fields = {"llm_decision", "llm_reason", "confidence", "cover_letter", "error_text"}
        if unknown := set(fields) - allowed_fields:
            raise ValueError(f"Unsupported transition fields: {', '.join(sorted(unknown))}")
        assignments = [
            "status = ?", "analysis_retry_at = NULL", *(f"{name} = ?" for name in fields)
        ]
        values = [target.value, *fields.values(), job_id, *(status.value for status in expected_statuses)]
        placeholders = ", ".join("?" for _ in expected_statuses)
        with self._connect() as connection:
            cursor = connection.execute(
                f"UPDATE vacancies SET {', '.join(assignments)} "
                f"WHERE id = ? AND status IN ({placeholders}) AND preview_with_actions IS NULL",
                values,
            )
            return cursor.rowcount == 1

    def request_approval(
        self,
        *,
        job_id: str,
        cover_letter: str,
        llm_decision: bool,
        llm_reason: str,
        confidence: float,
        now: datetime,
        fit_summary: str = "",
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE vacancies SET
                    status = ?, cover_letter = ?, llm_decision = ?,
                    llm_reason = ?, fit_summary = ?, confidence = ?, approval_requested_at = ?,
                    approval_revision = approval_revision + 1,
                    approval_expires_at = NULL, error_text = '', analysis_retry_at = NULL
                WHERE id = ? AND status = ? AND preview_with_actions IS NULL
                """,
                (
                    VacancyStatus.PENDING_APPROVAL.value,
                    cover_letter,
                    int(llm_decision),
                    llm_reason,
                    fit_summary,
                    confidence,
                    _iso(now),
                    job_id,
                    VacancyStatus.DISCOVERED.value,
                ),
            )
            return cursor.rowcount == 1

    def update_pending_cover_letter(self, job_id: str, cover_letter: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE vacancies SET cover_letter = ?, approval_revision = approval_revision + 1
                WHERE id = ? AND status = ?
                """,
                (cover_letter, job_id, VacancyStatus.PENDING_APPROVAL.value),
            )
            return cursor.rowcount == 1

    def store_analysis(
        self,
        job_id: str,
        *,
        cover_letter: str,
        llm_decision: bool,
        llm_reason: str,
        confidence: float,
        fit_summary: str = "",
        preview_with_actions: bool | None = None,
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE vacancies SET cover_letter = ?, llm_decision = ?,
                    llm_reason = ?, fit_summary = ?, confidence = ?, error_text = '',
                    analysis_retry_at = NULL, preview_with_actions = ?
                WHERE id = ? AND status = ? AND preview_with_actions IS NULL
                """,
                (
                    cover_letter,
                    int(llm_decision),
                    llm_reason,
                    fit_summary,
                    confidence,
                    preview_with_actions,
                    job_id,
                    VacancyStatus.DISCOVERED.value,
                ),
            )
            return cursor.rowcount == 1

    def begin_preview_attempt(
        self, job_id: str, *, now: datetime, retry_at: datetime, max_attempts: int
    ) -> Vacancy | None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            due = (job_id, VacancyStatus.DISCOVERED.value, _iso(now), max_attempts)
            connection.execute(
                """
                UPDATE vacancies SET status = ?, preview_with_actions = NULL,
                    preview_retry_at = NULL, error_text = 'telegram_error'
                WHERE id = ? AND status = ? AND preview_with_actions IS NOT NULL
                    AND (preview_retry_at IS NULL OR preview_retry_at <= ?)
                    AND preview_attempts >= ?
                """,
                (VacancyStatus.APPLY_FAILED.value, *due),
            )
            row = connection.execute(
                """
                UPDATE vacancies SET preview_attempts = preview_attempts + 1,
                    preview_retry_at = ?, approval_revision = approval_revision + 1
                WHERE id = ? AND status = ? AND preview_with_actions IS NOT NULL
                    AND (preview_retry_at IS NULL OR preview_retry_at <= ?)
                    AND preview_attempts < ?
                RETURNING *
                """,
                (_iso(retry_at), *due),
            ).fetchone()
            return self._vacancy(row)

    def finish_preview_attempt(
        self,
        vacancy: Vacancy,
        *,
        succeeded: bool,
        include_actions: bool,
        now: datetime,
        retry_at: datetime,
        max_attempts: int,
    ) -> bool:
        status = VacancyStatus.DISCOVERED
        retry = not succeeded and vacancy.preview_attempts < max_attempts
        if succeeded and include_actions:
            status = VacancyStatus.PENDING_APPROVAL
        elif not succeeded and not retry:
            status = VacancyStatus.APPLY_FAILED
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE vacancies SET status = ?, approval_requested_at = ?, error_text = ?,
                    preview_with_actions = CASE WHEN ? THEN preview_with_actions END,
                    preview_retry_at = ?
                WHERE id = ? AND status = ? AND preview_with_actions IS NOT NULL
                    AND approval_revision = ?
                """,
                (
                    status.value,
                    _iso(now) if status is VacancyStatus.PENDING_APPROVAL else None,
                    "" if succeeded else "telegram_error", retry, _iso(retry_at) if retry else None,
                    vacancy.id, VacancyStatus.DISCOVERED.value, vacancy.approval_revision,
                ),
            )
            return cursor.rowcount == 1

    def approve(
        self,
        job_id: str,
        telegram_user_id: int,
        expected_user_id: int,
        now: datetime,
        ttl_minutes: int,
        *,
        approval_revision: int | None = None,
    ) -> str | None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM vacancies WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None or row["status"] != VacancyStatus.PENDING_APPROVAL.value:
                return None
            if telegram_user_id != expected_user_id:
                return None
            if approval_revision is not None and row["approval_revision"] != approval_revision:
                return None
            if not row["cover_letter"].strip():
                return None
            permit = secrets.token_urlsafe(32)
            permit_hash = hashlib.sha256(permit.encode()).hexdigest()
            cursor = connection.execute(
                """
                UPDATE vacancies SET
                    status = ?, approved_at = ?, approval_expires_at = ?,
                    approver_id = ?, permit_hash = ?, error_text = ''
                WHERE id = ? AND status = ?
                """,
                (
                    VacancyStatus.APPROVED.value,
                    _iso(now),
                    _iso(now + timedelta(minutes=ttl_minutes)),
                    telegram_user_id,
                    permit_hash,
                    job_id,
                    VacancyStatus.PENDING_APPROVAL.value,
                ),
            )
            return permit if cursor.rowcount == 1 else None

    def skip(self, job_id: str, telegram_user_id: int, expected_user_id: int) -> bool:
        if telegram_user_id != expected_user_id:
            return False
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE vacancies SET status = ?, approver_id = ? WHERE id = ? AND status = ?",
                (
                    VacancyStatus.SKIPPED.value,
                    telegram_user_id,
                    job_id,
                    VacancyStatus.PENDING_APPROVAL.value,
                ),
            )
            return cursor.rowcount == 1

    def claim_application(
        self,
        *,
        job_id: str,
        permit: str,
        telegram_user_id: int,
        expected_user_id: int,
        app_mode: str,
        enable_real_apply: bool,
        daily_limit: int,
        now: datetime,
    ) -> ClaimResult:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM vacancies WHERE id = ?", (job_id,)
            ).fetchone()
            vacancy = self._vacancy(row)
            if app_mode != "approval":
                return ClaimResult(False, "app_mode", vacancy)
            if not enable_real_apply:
                return ClaimResult(False, "real_apply_disabled", vacancy)
            if row is None or row["status"] != VacancyStatus.APPROVED.value:
                return ClaimResult(False, "invalid_status", vacancy)
            if not row["approval_requested_at"] or not row["approved_at"]:
                return ClaimResult(False, "missing_approval", vacancy)
            if telegram_user_id != expected_user_id or row["approver_id"] != expected_user_id:
                return ClaimResult(False, "wrong_user", vacancy)
            if not row["approval_expires_at"] or row["approval_expires_at"] <= _iso(now):
                connection.execute(
                    "UPDATE vacancies SET status = ?, permit_hash = NULL WHERE id = ? AND status = ?",
                    (VacancyStatus.EXPIRED.value, job_id, VacancyStatus.APPROVED.value),
                )
                return ClaimResult(False, "expired", vacancy)
            if not row["cover_letter"].strip():
                return ClaimResult(False, "empty_letter", vacancy)
            supplied_hash = hashlib.sha256(permit.encode()).hexdigest()
            if not secrets.compare_digest(row["permit_hash"] or "", supplied_hash):
                return ClaimResult(False, "invalid_permit", vacancy)
            if self._reserved_today(connection, now) >= daily_limit:
                self._return_to_pending(connection, job_id, "daily_limit")
                return ClaimResult(False, "daily_limit", vacancy)
            cursor = connection.execute(
                "UPDATE vacancies SET status = ?, applying_at = ? WHERE id = ? AND status = ? AND permit_hash = ?",
                (
                    VacancyStatus.APPLYING.value,
                    _iso(now),
                    job_id,
                    VacancyStatus.APPROVED.value,
                    row["permit_hash"],
                ),
            )
            claimed = cursor.rowcount == 1
            return ClaimResult(
                claimed,
                "allowed" if claimed else "concurrent_claim",
                vacancy,
            )

    def complete_application(
        self,
        job_id: str,
        permit: str,
        *,
        success: bool,
        now: datetime,
        error_text: str = "",
    ) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            supplied_hash = hashlib.sha256(permit.encode()).hexdigest()
            cursor = connection.execute(
                """
                UPDATE vacancies
                SET status = CASE WHEN ? THEN ?
                                  WHEN submit_attempted_at IS NOT NULL THEN ?
                                  ELSE ? END,
                    applied_at = ?, error_text = ?, permit_hash = NULL
                WHERE id = ? AND status = ? AND permit_hash = ?
                """,
                (
                    success,
                    VacancyStatus.APPLIED.value,
                    VacancyStatus.SUBMISSION_UNKNOWN.value,
                    VacancyStatus.APPLY_FAILED.value,
                    _iso(now) if success else None,
                    "" if success else error_text,
                    job_id,
                    VacancyStatus.APPLYING.value,
                    supplied_hash,
                ),
            )
            return cursor.rowcount == 1

    def mark_submit_attempt(
        self,
        job_id: str,
        permit: str,
        *,
        now: datetime,
        daily_limit: int,
    ) -> bool:
        supplied_hash = hashlib.sha256(permit.encode()).hexdigest()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM vacancies WHERE id = ?", (job_id,)
            ).fetchone()
            if (
                row is None
                or row["status"] != VacancyStatus.APPLYING.value
                or row["submit_attempted_at"] is not None
                or not secrets.compare_digest(row["permit_hash"] or "", supplied_hash)
            ):
                return False
            if not row["approval_expires_at"] or row["approval_expires_at"] <= _iso(now):
                connection.execute(
                    "UPDATE vacancies SET status = ?, permit_hash = NULL WHERE id = ? AND status = ? AND permit_hash = ?",
                    (
                        VacancyStatus.EXPIRED.value,
                        job_id,
                        VacancyStatus.APPLYING.value,
                        row["permit_hash"],
                    ),
                )
                return False
            start, end = self._day_bounds(now)
            applying_at = row["applying_at"]
            this_row_reserved = applying_at is not None and start <= applying_at < end
            if self._reserved_today(connection, now) - int(this_row_reserved) >= daily_limit:
                self._return_to_pending(connection, job_id, "daily_limit")
                return False
            cursor = connection.execute(
                """
                UPDATE vacancies SET submit_attempted_at = ?
                WHERE id = ? AND status = ? AND permit_hash = ?
                    AND submit_attempted_at IS NULL
                """,
                (
                    _iso(now),
                    job_id,
                    VacancyStatus.APPLYING.value,
                    row["permit_hash"],
                ),
            )
            return cursor.rowcount == 1

    @staticmethod
    def _return_to_pending(
        connection: sqlite3.Connection, job_id: str, reason: str, *,
        invalidate_revision: bool = False,
    ) -> None:
        connection.execute(
            """
            UPDATE vacancies
            SET status = ?, approved_at = NULL, applying_at = NULL,
                approval_expires_at = NULL, approver_id = NULL, permit_hash = NULL,
                error_text = ?, approval_revision = approval_revision + ?
            WHERE id = ? AND submit_attempted_at IS NULL
            """,
            (VacancyStatus.PENDING_APPROVAL.value, reason, int(invalidate_revision), job_id),
        )

    def recover_interrupted_applications(self) -> list[Vacancy]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            approved = VacancyStatus.APPROVED.value
            applying = VacancyStatus.APPLYING.value
            rows = connection.execute(
                """
                SELECT id FROM vacancies
                WHERE status IN (?, ?) AND submit_attempted_at IS NULL
                """,
                (approved, applying),
            ).fetchall()
            for row in rows:
                self._return_to_pending(
                    connection, row["id"], "interrupted_before_submit", invalidate_revision=True
                )

            unknown = connection.execute(
                """
                UPDATE vacancies
                SET status = ?, permit_hash = NULL,
                    error_text = CASE WHEN error_text = '' THEN ? ELSE error_text END
                WHERE status IN (?, ?, ?) AND submit_attempted_at IS NOT NULL
                RETURNING *
                """,
                (
                    VacancyStatus.SUBMISSION_UNKNOWN.value,
                    "interrupted_after_submit_attempt",
                    approved,
                    applying,
                    VacancyStatus.APPLY_FAILED.value,
                ),
            ).fetchall()
            return [self._vacancy(row) for row in unknown]

    @staticmethod
    def _day_bounds(now: datetime) -> tuple[str, str]:
        aware = now.replace(tzinfo=UTC) if now.tzinfo is None else now
        start = datetime.combine(aware.date(), time.min, tzinfo=aware.tzinfo)
        return _iso(start), _iso(start + timedelta(days=1))

    def _applied_today(self, connection: sqlite3.Connection, now: datetime) -> int:
        start, end = self._day_bounds(now)
        return int(
            connection.execute(
                "SELECT COUNT(*) FROM vacancies WHERE status = ? AND applied_at >= ? AND applied_at < ?",
                (VacancyStatus.APPLIED.value, start, end),
            ).fetchone()[0]
        )

    def _reserved_today(self, connection: sqlite3.Connection, now: datetime) -> int:
        start, end = self._day_bounds(now)
        return int(
            connection.execute(
                """
                SELECT COUNT(*) FROM vacancies
                WHERE (status = ? AND applied_at >= ? AND applied_at < ?)
                   OR (status = ? AND applying_at >= ? AND applying_at < ?)
                   OR (status IN (?, ?, ?) AND submit_attempted_at >= ? AND submit_attempted_at < ?)
                """,
                (
                    VacancyStatus.APPLIED.value,
                    start,
                    end,
                    VacancyStatus.APPLYING.value,
                    start,
                    end,
                    VacancyStatus.APPLYING.value,
                    VacancyStatus.SUBMISSION_UNKNOWN.value,
                    VacancyStatus.APPLY_FAILED.value,
                    start,
                    end,
                ),
            ).fetchone()[0]
        )

    def applied_today(self, now: datetime) -> int:
        with self._connect() as connection:
            return self._applied_today(connection, now)

    def reserve_llm_request(
        self,
        *,
        provider: str,
        model: str,
        operation: str,
        now: datetime,
        daily_limit: int,
    ) -> int | None:
        start, end = self._day_bounds(now)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            count = connection.execute(
                "SELECT COUNT(*) FROM llm_requests WHERE started_at >= ? AND started_at < ?",
                (start, end),
            ).fetchone()[0]
            if count >= daily_limit:
                return None
            cursor = connection.execute(
                """
                INSERT INTO llm_requests (provider, model, operation, started_at)
                VALUES (?, ?, ?, ?)
                """,
                (provider, model, operation, _iso(now)),
            )
            return int(cursor.lastrowid)

    def complete_llm_request(
        self,
        request_row_id: int,
        *,
        success: bool,
        finished_at: datetime,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        latency_ms: int | None = None,
        provider_request_id: str | None = None,
        error_type: str = "",
    ) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE llm_requests SET
                    finished_at = ?, success = ?, input_tokens = ?,
                    output_tokens = ?, latency_ms = ?, provider_request_id = ?,
                    error_type = ?
                WHERE id = ? AND success IS NULL
                """,
                (
                    _iso(finished_at),
                    int(success),
                    input_tokens,
                    output_tokens,
                    latency_ms,
                    provider_request_id,
                    error_type,
                    request_row_id,
                ),
            )
            return cursor.rowcount == 1

    def llm_requests_today(self, now: datetime) -> int:
        start, end = self._day_bounds(now)
        with self._connect() as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM llm_requests WHERE started_at >= ? AND started_at < ?",
                    (start, end),
                ).fetchone()[0]
            )

    def llm_usage_stats(self) -> dict[str, int]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT
                    COUNT(*) AS total_requests,
                    COALESCE(SUM(success = 1), 0) AS successful_requests,
                    COALESCE(SUM(success = 0), 0) AS failed_requests,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens
                FROM llm_requests
                """
            ).fetchone()
            return {key: int(row[key]) for key in row.keys()}

    def expire_approved(self, now: datetime) -> int:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE vacancies SET status = ?, permit_hash = NULL
                WHERE status = ?
                    AND approval_expires_at IS NOT NULL
                    AND approval_expires_at <= ?
                """,
                (
                    VacancyStatus.EXPIRED.value,
                    VacancyStatus.APPROVED.value,
                    _iso(now),
                ),
            )
            return cursor.rowcount

    def pending(self) -> list[Vacancy]:
        with self._connect() as connection:
            return [
                self._vacancy(row)
                for row in connection.execute(
                    "SELECT * FROM vacancies WHERE status = ? ORDER BY discovered_at",
                    (VacancyStatus.PENDING_APPROVAL.value,),
                ).fetchall()
            ]

    def stats(self) -> dict[str, int]:
        counts = {status.value: 0 for status in VacancyStatus}
        with self._connect() as connection:
            for row in connection.execute(
                "SELECT status, COUNT(*) AS count FROM vacancies GROUP BY status"
            ):
                counts[row["status"]] = row["count"]
        return counts

    def save_search_run(
        self,
        *,
        started_at: datetime,
        finished_at: datetime,
        state: str,
        query_count: int,
        found_results: int,
        new_vacancies: int,
        duplicates: int,
        rejected_by_filter: int,
        rejected_by_llm: int,
        telegram_cards: int,
        error_count: int,
        rejection_reasons: dict[str, int],
        error_reasons: dict[str, int],
        last_safe_error: str = "",
        circuit_reason: str = "",
    ) -> int:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO search_runs (
                    started_at, finished_at, state, query_count, found_results,
                    new_vacancies, duplicates, rejected_by_filter, rejected_by_llm,
                    telegram_cards, error_count, rejection_reasons_json,
                    error_reasons_json, last_safe_error, circuit_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _iso(started_at),
                    _iso(finished_at),
                    state,
                    query_count,
                    found_results,
                    new_vacancies,
                    duplicates,
                    rejected_by_filter,
                    rejected_by_llm,
                    telegram_cards,
                    error_count,
                    json.dumps(rejection_reasons, ensure_ascii=False, sort_keys=True),
                    json.dumps(error_reasons, ensure_ascii=False, sort_keys=True),
                    last_safe_error,
                    circuit_reason,
                ),
            )
            return int(cursor.lastrowid)

    def latest_search_run(self) -> SearchRun | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM search_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return SearchRun(
            id=row["id"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            state=row["state"],
            query_count=row["query_count"],
            found_results=row["found_results"],
            new_vacancies=row["new_vacancies"],
            duplicates=row["duplicates"],
            rejected_by_filter=row["rejected_by_filter"],
            rejected_by_llm=row["rejected_by_llm"],
            telegram_cards=row["telegram_cards"],
            error_count=row["error_count"],
            rejection_reasons=json.loads(row["rejection_reasons_json"]),
            error_reasons=json.loads(row["error_reasons_json"]),
            last_safe_error=row["last_safe_error"],
            circuit_reason=row["circuit_reason"],
        )

    def record_search_run_error(self, run_id: int, reason: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT error_reasons_json FROM search_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if row is None:
                return False
            reasons = json.loads(row["error_reasons_json"])
            reasons[reason] = reasons.get(reason, 0) + 1
            cursor = connection.execute(
                """
                UPDATE search_runs
                SET error_count = error_count + 1,
                    error_reasons_json = ?, last_safe_error = ?
                WHERE id = ?
                """,
                (json.dumps(reasons, ensure_ascii=False, sort_keys=True), reason, run_id),
            )
            return cursor.rowcount == 1

    def is_message_processed(self, message_id: str) -> bool:
        with self._connect() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM chat_messages WHERE msg_id = ?", (message_id,)
                ).fetchone()
                is not None
            )

    def add_processed_message(self, message_id: str, chat_id: str, text_value: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO chat_messages (msg_id, chat_id, text) VALUES (?, ?, ?)",
                (message_id, chat_id, text_value),
            )
            return cursor.rowcount == 1

    def clear_processed_message(self, message_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute("DELETE FROM chat_messages WHERE msg_id = ?", (message_id,))
            return cursor.rowcount == 1

    def unread_message_markers(self, conversation_id: str) -> dict[str, str] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT text FROM chat_messages WHERE msg_id = ?",
                (f"hh-unread:{conversation_id}",),
            ).fetchone()
            return json.loads(row["text"]) if row is not None else None

    def store_unread_message_markers(
        self, conversation_id: str, markers: dict[str, str]
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO chat_messages (msg_id, chat_id, text) VALUES (?, ?, ?)
                ON CONFLICT(msg_id) DO UPDATE SET text = excluded.text
                """,
                (f"hh-unread:{conversation_id}", conversation_id, json.dumps(markers)),
            )

    @staticmethod
    def _mistral_key_row(row: sqlite3.Row) -> MistralKeyRow:
        return MistralKeyRow(
            id=row["id"],
            encrypted_key=row["encrypted_key"],
            key_hmac=row["key_hmac"],
            suffix=row["suffix"],
            status=row["status"],
            cooldown_until=row["cooldown_until"],
            last_checked_at=row["last_checked_at"],
            last_error_type=row["last_error_type"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _release_expired_mistral_keys(
        connection: sqlite3.Connection, now: datetime
    ) -> None:
        connection.execute(
            """
            UPDATE mistral_api_keys
            SET status = 'ready', cooldown_until = NULL,
                last_error_type = '', updated_at = ?
            WHERE status = 'cooldown' AND cooldown_until <= ?
            """,
            (_iso(now), _iso(now)),
        )

    def import_legacy_mistral_key(
        self,
        *,
        encrypted_key: str | None,
        key_hmac: str | None,
        suffix: str | None,
        now: datetime,
    ) -> int | None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            completed = connection.execute(
                """
                SELECT legacy_import_completed
                FROM mistral_key_store_meta
                WHERE singleton = 1
                """
            ).fetchone()[0]
            if completed:
                return None
            key_id = None
            if encrypted_key is not None and key_hmac is not None and suffix is not None:
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO mistral_api_keys (
                        encrypted_key, key_hmac, suffix, status, created_at, updated_at
                    ) VALUES (?, ?, ?, 'ready', ?, ?)
                    """,
                    (encrypted_key, key_hmac, suffix, _iso(now), _iso(now)),
                )
                if cursor.rowcount == 1:
                    key_id = int(cursor.lastrowid)
            connection.execute(
                """
                UPDATE mistral_key_store_meta
                SET legacy_import_completed = 1
                WHERE singleton = 1
                """
            )
            return key_id

    def add_mistral_key(
        self,
        *,
        encrypted_key: str,
        key_hmac: str,
        suffix: str,
        now: datetime,
    ) -> int | None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO mistral_api_keys (
                    encrypted_key, key_hmac, suffix, status, created_at, updated_at
                ) VALUES (?, ?, ?, 'ready', ?, ?)
                """,
                (encrypted_key, key_hmac, suffix, _iso(now), _iso(now)),
            )
            return int(cursor.lastrowid) if cursor.rowcount == 1 else None

    def mistral_encrypted_keys(self) -> tuple[str, ...]:
        with self._connect() as connection:
            return tuple(
                row["encrypted_key"]
                for row in connection.execute(
                    "SELECT encrypted_key FROM mistral_api_keys ORDER BY id"
                )
            )

    def mistral_key(self, key_id: int, now: datetime) -> MistralKeyRow | None:
        with self._connect() as connection:
            self._release_expired_mistral_keys(connection, now)
            row = connection.execute(
                "SELECT * FROM mistral_api_keys WHERE id = ?", (key_id,)
            ).fetchone()
            return None if row is None else self._mistral_key_row(row)

    def mistral_key_by_hmac(
        self, key_hmac: str, now: datetime
    ) -> MistralKeyRow | None:
        with self._connect() as connection:
            self._release_expired_mistral_keys(connection, now)
            row = connection.execute(
                "SELECT * FROM mistral_api_keys WHERE key_hmac = ?", (key_hmac,)
            ).fetchone()
            return None if row is None else self._mistral_key_row(row)

    def mistral_keys(self, now: datetime) -> list[MistralKeyRow]:
        with self._connect() as connection:
            self._release_expired_mistral_keys(connection, now)
            rows = connection.execute(
                "SELECT * FROM mistral_api_keys ORDER BY id"
            ).fetchall()
            return [self._mistral_key_row(row) for row in rows]

    def update_mistral_key_state(
        self,
        key_id: int,
        *,
        status: str,
        cooldown_until: datetime | None,
        last_checked_at: datetime | None,
        last_error_type: str,
        now: datetime,
    ) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE mistral_api_keys
                SET status = ?, cooldown_until = ?, last_checked_at = ?,
                    last_error_type = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    None if cooldown_until is None else _iso(cooldown_until),
                    None if last_checked_at is None else _iso(last_checked_at),
                    last_error_type,
                    _iso(now),
                    key_id,
                ),
            )
            return cursor.rowcount == 1

    def delete_mistral_key(self, key_id: int) -> bool:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "DELETE FROM mistral_api_keys WHERE id = ?", (key_id,)
            )
            return cursor.rowcount == 1
