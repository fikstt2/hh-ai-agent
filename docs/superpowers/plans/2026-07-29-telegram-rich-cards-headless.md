# Telegram Rich Cards and Headless Reliability Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make Telegram vacancy cards visibly reflect decisions, prefer Rich Messages with a non-duplicating HTML fallback, stop cleanly after aiogram polling cancellation, and run the existing persistent browser profile headlessly.

**Architecture:** Keep the change inside the existing `TelegramService`, browser configuration, and service coordinator. Reuse `ApprovalService` and SQLite as the sole decision authority; card rendering and editing only display the resulting state. Treat only `TelegramBadRequest` as proof that a rich request was rejected and may safely fall back to HTML.

**Tech Stack:** Python 3.14.5 local runtime, aiogram 3.30.0 Rich Messages API, asyncio, SQLite, pytest.

## Global Constraints

- Never contact real HH.ru, Telegram, Ollama, or Mistral during automated tests.
- Never send a real HH.ru application during implementation or verification.
- `approval.py` remains the only component allowed to initiate submission.
- Browser backends receive no approval decision or permission.
- Keep `.env.example` at `BROWSER_HEADLESS=false`; change only ignored local `.env` to `true`.
- Do not create commits until the user explicitly authorizes committing.

---

### Task 1: Rich vacancy cards with safe HTML fallback

**Files:**
- Modify: `tg_bot.py:12-175`
- Modify: `tests/test_tg_bot.py:1-100`

**Interfaces:**
- Consumes: `Vacancy`, `Bot.send_rich_message()`, and the existing inline keyboard.
- Produces: `TelegramService._rich_card(vacancy, status=None) -> InputRichMessage`, `TelegramService._html_card(vacancy, status=None) -> str`, and `TelegramService._send_card(vacancy, keyboard) -> None`.

- [ ] **Step 1: Write failing Rich Message tests**

Extend `FakeBot` with `rich_messages`, `send_rich_message()`, and an optional rich exception. Add tests asserting that a normal preview calls `send_rich_message`, includes an `InputRichBlockDetails` block for the letter, and does not call `send_message`.

Add a test where `send_rich_message` raises `TelegramBadRequest`; assert one escaped HTML fallback is sent. Add a test where it raises `TelegramNetworkError`; assert the exception propagates and no HTML message is sent.

- [ ] **Step 2: Run the focused tests and confirm RED**

Run: `.venv/bin/python3 -m pytest tests/test_tg_bot.py -q`

Expected: failures because `send_preview()` still calls only `send_message()`.

- [ ] **Step 3: Implement the minimal renderer and fallback**

Import aiogram's `InputRichMessage`, paragraph, heading, divider, details, bold,
and URL rich-text types plus `TelegramBadRequest`. Build compact Russian blocks:

```python
InputRichMessage(
    skip_entity_detection=True,
    blocks=[
        InputRichBlockSectionHeading(text=vacancy.title, size=2),
        InputRichBlockParagraph(text=[RichTextBold(text="Компания: "), company]),
        InputRichBlockParagraph(
            text=RichTextUrl(text="Открыть вакансию", url=vacancy.url)
        ),
        InputRichBlockDivider(),
        InputRichBlockParagraph(text=[RichTextBold(text="Почему подходит: "), reason]),
        InputRichBlockParagraph(text=[RichTextBold(text="Уверенность: "), confidence]),
        InputRichBlockDetails(
            summary="Сопроводительное письмо",
            blocks=[InputRichBlockParagraph(text=vacancy.cover_letter)],
            is_open=False,
        ),
    ],
)
```

Keep HTML escaping in `_html_card()`. In `_send_card()`, catch only
`TelegramBadRequest`, log `telegram_rich_message_fallback`, and call
`send_message()`. Let transport exceptions propagate so an uncertain rich send
cannot be duplicated.

- [ ] **Step 4: Run the focused tests and confirm GREEN**

Run: `.venv/bin/python3 -m pytest tests/test_tg_bot.py -q`

Expected: all Telegram tests pass.

- [ ] **Step 5: Review the task diff without committing**

Run: `git diff --check -- tg_bot.py tests/test_tg_bot.py`

Expected: no whitespace errors. Commit remains deferred by user permission.

---

### Task 2: Visible and durable callback results

**Files:**
- Modify: `tg_bot.py:117-175`
- Modify: `tests/test_tg_bot.py`

**Interfaces:**
- Consumes: `ApprovalService.skip()`, `ApprovalService.approve_and_apply()`, and `Database.get()`.
- Produces: `TelegramService._edit_card(message, vacancy, status) -> None`; SQLite stays authoritative.

- [ ] **Step 1: Write failing callback tests**

Use small fake callback/message objects. For `skip:job-1`, assert:

```python
assert database.get("job-1").status is VacancyStatus.SKIPPED
assert callback.answers[-1]["show_alert"] is False
assert edited_kwargs["reply_markup"] is None
assert "Пропущено" in repr(edited_kwargs["rich_message"])
```

Add tests that malformed callback data is rejected without calling the service,
a foreign Telegram ID remains blocked, and a `TelegramNetworkError` during card
editing does not undo the `SKIPPED` SQLite status.

- [ ] **Step 2: Run callback tests and confirm RED**

Run: `.venv/bin/python3 -m pytest tests/test_tg_bot.py -q`

Expected: failures because successful callbacks only remove the keyboard and
malformed callback data currently raises `ValueError`.

- [ ] **Step 3: Implement callback validation and visible status**

Parse callback data with `partition(":")`, accept only `apply`/`skip` and a
non-empty job ID, and answer malformed input with a neutral alert. Keep skip
synchronous and answer its result immediately. Acknowledge apply before awaiting
the physical browser operation, then send a follow-up failure message if needed.

On success, fetch the authoritative vacancy and edit the same card with no
keyboard and status `⏭ Пропущено` or `✅ Отклик отправлен`. Rich edit falls back
to escaped HTML only after `TelegramBadRequest`. Any remaining Telegram API
failure logs `telegram_card_update_failed`; it must not change SQLite. Log
`vacancy_skipped` after a successful skip.

- [ ] **Step 4: Run callback tests and confirm GREEN**

Run: `.venv/bin/python3 -m pytest tests/test_tg_bot.py -q`

Expected: all callback and card tests pass.

- [ ] **Step 5: Review the task diff without committing**

Run: `git diff --check -- tg_bot.py tests/test_tg_bot.py`

Expected: no whitespace errors. Commit remains deferred by user permission.

---

### Task 3: Cooperative shutdown after polling cancellation

**Files:**
- Modify: `main.py:194-215`
- Modify: `tests/test_main.py:200-235`

**Interfaces:**
- Consumes: `AgentControl.stop_event` and `AgentControl.wake_event`.
- Produces: `_run_services()` that treats a cancelled polling task as a normal stop signal but still propagates genuine service exceptions.

- [ ] **Step 1: Write a failing aiogram-cancellation regression test**

Add a polling coroutine that waits for the worker to start and raises
`asyncio.CancelledError`. The worker waits for `stop_event`, records its stop,
and returns. Assert `_run_services()` returns normally and the worker records
completion before the function returns.

Add a second test where polling raises `RuntimeError("polling failed")`; assert
the worker is stopped first and the runtime error is then propagated.

- [ ] **Step 2: Run focused shutdown tests and confirm RED**

Run: `.venv/bin/python3 -m pytest tests/test_main.py -k 'service_shutdown or polling' -q`

Expected: the cancellation test raises `CancelledError` with the current
`task.result()` ordering.

- [ ] **Step 3: Implement coordinated result handling**

When polling completes or is cancelled, set both control events and await the
worker before inspecting/raising a genuine polling exception. Do not call
`polling_task.result()` when `polling_task.cancelled()` is true. Keep the final
task cancellation/gather block for parent cancellation and worker-first exits.

- [ ] **Step 4: Run focused shutdown tests and confirm GREEN**

Run: `.venv/bin/python3 -m pytest tests/test_main.py -k 'service_shutdown or polling' -q`

Expected: all selected tests pass.

- [ ] **Step 5: Review the task diff without committing**

Run: `git diff --check -- main.py tests/test_main.py`

Expected: no whitespace errors. Commit remains deferred by user permission.

---

### Task 4: Enable local headless mode and run offline verification

**Files:**
- Modify locally but never track: `.env`
- Verify unchanged: `.env.example`
- Modify: `.gitignore` only if `.superpowers/` is not already ignored

**Interfaces:**
- Consumes: existing `load_settings()` and both existing browser adapters.
- Produces: local `settings.browser_headless is True`; no application-code interface change.

- [ ] **Step 1: Confirm the local setting and template state**

Run: `rg '^BROWSER_HEADLESS=' .env .env.example`

Expected before change: local `.env` may be `false`; `.env.example` is `false`.

- [ ] **Step 2: Change only the ignored local setting**

Use a narrow patch changing the `.env` line to:

```ini
BROWSER_HEADLESS=true
```

Do not display or modify any token, API key, or other `.env` content.

- [ ] **Step 3: Verify configuration without starting services**

Run a small Python command that calls `load_settings()` and prints only
`browser_headless`, `app_mode`, and `enable_real_apply`.

Expected: `browser_headless=True`. This command must not start the browser,
Telegram polling, an LLM request, or HH.ru access.

- [ ] **Step 4: Run complete offline verification**

Run:

```bash
.venv/bin/python3 -m compileall -q .
.venv/bin/python3 -m pytest -q
.venv/bin/python3 -m pip check
.venv/bin/python3 main.py --check-config
```

Expected: compilation, all tests, dependency check, and configuration check
pass. `--check-config` must not contact external services.

- [ ] **Step 5: Audit tracked files and safety boundaries**

Run:

```bash
git status --short
git check-ignore -v .env profile.yaml .browser-profile
rg -n "submit_application\(" --glob '*.py'
```

Expected: secrets/profile/browser data are ignored; tests and
`approval.py` remain the only direct submission callers; no commit is created.
