# Approval Readiness Fixes Design

## Goal

Remove the shutdown warning seen after `SIGINT`, resume vacancies interrupted
while still `discovered`, and reduce avoidable Mistral `429` failures without
weakening any application approval guard.

## Design

`AgentControl` gains a stop event. When Telegram polling ends normally, the
search worker is asked to stop cooperatively and is awaited before the browser
backend closes. It finishes the current bounded operation, then exits before
starting another vacancy. Forced task cancellation remains the fallback when a
service raises or the parent task itself is cancelled.

SQLite rows in `discovered` with no LLM decision are treated as interrupted
work. The agent resumes those rows before starting a new search. Successfully
previewed dry-run rows are not resumed because they already contain an LLM
decision. All other terminal and approval statuses remain excluded.

A rate-limit response without a valid `Retry-After` waits 15 seconds before the
single configured retry. Valid server hints remain bounded to 15–300 seconds.
Timeout and malformed-response retry behavior is unchanged.

## Safety Boundaries

- `APP_MODE` remains `dry_run` during implementation and verification.
- `approval.py` remains the only component that initiates a real application.
- No browser backend receives approval authority.
- No live HH.ru application, Telegram message, or Mistral request is used by tests.
- Existing SQLite application claims and daily limits are unchanged.

## Verification

Regression tests cover cooperative shutdown ordering, resuming only incomplete
`discovered` rows, avoiding repeat dry-run previews, and the 15-second rate-limit
fallback. The full unit suite, `compileall`, dependency check, and config check
must pass before approval-mode instructions are given.
