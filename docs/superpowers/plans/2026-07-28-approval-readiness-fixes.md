# Approval Readiness Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make shutdown clean, resume interrupted vacancy analysis, and reduce repeated Mistral rate-limit failures before enabling approval mode.

**Architecture:** Reuse `AgentControl`, the existing SQLite vacancy record, and `ManagedLLMProvider`. Add no dependency, status, or automatic submission path.

**Tech Stack:** Python 3, asyncio, SQLite, pytest.

## Global Constraints

- Keep `APP_MODE=dry_run` and `ENABLE_REAL_APPLY=false` during verification.
- Do not contact real HH.ru, Telegram, or Mistral from tests.
- Do not modify the approval permit, daily limit, or physical-submit checks.
- Do not commit or push without separate user authorization.

---

### Task 1: Cooperative shutdown

**Files:**
- Modify: `tg_bot.py`
- Modify: `main.py`
- Test: `tests/test_main.py`

**Interfaces:**
- Produces: `AgentControl.stop_event: asyncio.Event`
- Produces: `_run_services(polling, worker, control) -> None`

- [x] Write a test where polling ends after the worker starts and assert the worker observes `stop_event`, finishes, and returns before service cleanup.
- [x] Run `pytest -q tests/test_main.py::test_service_shutdown_stops_worker_cooperatively` and verify it fails against hard cancellation.
- [x] Add the stop event, wake the sleeping loop on shutdown, and await cooperative worker completion before cancelling remaining tasks.
- [x] Run `pytest -q tests/test_main.py` and verify it passes.

### Task 2: Resume interrupted discovered rows

**Files:**
- Modify: `database.py`
- Modify: `main.py`
- Test: `tests/test_database.py`
- Test: `tests/test_main.py`

**Interfaces:**
- Produces: `Database.unprocessed_discovered() -> list[Vacancy]`
- Changes: `process_vacancy(...)` may continue an existing `discovered` row only when `llm_decision is None`.

- [x] Write database tests proving only incomplete `discovered` rows are returned.
- [x] Write a processing test proving an interrupted row is analyzed without inserting a duplicate and a completed dry-run row is not previewed again.
- [x] Run the new tests and verify they fail with the current early return.
- [x] Query incomplete rows before new searches and resume them through `process_vacancy`.
- [x] Run `pytest -q tests/test_database.py tests/test_main.py` and verify it passes.

### Task 3: Conservative rate-limit retry and final verification

**Files:**
- Modify: `llm/managed.py`
- Test: `tests/test_llm_managed.py`
- Modify: `README.md`

**Interfaces:**
- Changes: `_retry_delay(LLMRateLimitError, attempt)` returns at least 15 seconds and at most 300 seconds.

- [x] Change rate-limit expectations to 15 seconds without a valid hint and run the tests to verify they fail.
- [x] Implement the bounded 15–300 second rate-limit delay and rerun `tests/test_llm_managed.py`.
- [x] Document that dry-run previews are sent only for suitable vacancies and that shutdown may wait for the current bounded operation.
- [x] Run `.venv/bin/python3 -m compileall -q .`, `.venv/bin/python3 -m pytest -q`, `.venv/bin/python3 -m pip check`, and `.venv/bin/python3 main.py --check-config`.
