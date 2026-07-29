# Telegram Rich Cards and Headless Reliability Design

## Goal

Make Telegram approval cards visibly react to user actions, use Telegram Rich
Messages for a compact readable layout, and allow routine parsing without a
visible browser window. Preserve every existing real-application safeguard.

## Confirmed Root Causes

The observed `Пропустить` attempt never reached the callback handler: the
vacancy rows remained `pending_approval`, no approver was recorded, and the
log contained no handled callback after the cards were sent. Telegram polling
had disconnected shortly before the process was stopped. The existing handler
would also provide weak feedback on success because it only removes the
keyboard and shows a short-lived callback notification.

The shutdown error has a separate cause. When aiogram cancels its polling task
on `SIGINT`, `_run_services` reads the cancelled task result before signalling
the search worker. Cleanup then closes the browser context while vacancy work
is still active, producing `Target page, context or browser has been closed`.

## Selected Approach

Use Telegram Rich Messages as the primary format and the existing HTML message
format as a compatibility fallback. Fall back only when Telegram explicitly
rejects or does not support the rich-message method. Do not fall back after a
transport error because the original send may have succeeded and a retry could
create a duplicate card.

This is preferred over rich-only messages, which make a Telegram API rollout
problem fatal, and HTML-only messages, which cannot provide the requested
collapsible letter block.

## Telegram Card

`TelegramService` owns one small renderer for both the rich card and its HTML
fallback. The rich card contains:

- vacancy title and company;
- vacancy link;
- short suitability reason and confidence;
- a collapsed `Сопроводительное письмо` details block;
- inline buttons `Откликнуться` and `Пропустить` when approval is allowed.

All candidate, vacancy, and LLM text remains untrusted input. Rich-message text
is passed as plain rich-text values; HTML fallback values are escaped.

After a successful skip, the same card loses its buttons and gains a visible
`⏭ Пропущено` status. After a successful application, it gains an equivalent
final status. An invalid, expired, foreign-user, or otherwise blocked action
shows neutral feedback and does not change the vacancy state.

## Callback Flow

The handler first validates the Telegram user and callback data. It acknowledges
an accepted callback promptly so a potentially slow HH action cannot exceed
Telegram's callback-answer window. The existing `ApprovalService` remains the
only route to skip or approve/apply operations.

SQLite remains authoritative. A successful database transition is never rolled
back because Telegram could not edit the message. If the edit fails, the bot
logs `telegram_card_update_failed` without secrets and sends a short status
message when possible. A successful skip logs `vacancy_skipped`.

A callback that Telegram never delivered cannot be reconstructed safely. The
bot relies on aiogram polling recovery; no action is inferred from a button
press absent a received callback.

## Shutdown

`_run_services` treats normal completion and cancellation of Telegram polling
as a stop signal. It sets the shared stop and wake events, then awaits the search
worker so the current bounded vacancy operation can finish before the browser
backend is closed. A genuine exception is still propagated after coordinated
cleanup. Forced cancellation remains the final fallback for an externally
cancelled parent task.

## Headless Browser

The local untracked `.env` is changed to `BROWSER_HEADLESS=true`. The committed
`.env.example` remains `false` because the first HH login must use a visible
window. Both CloakBrowser and Playwright continue receiving the same setting
through the existing browser adapter and persistent profile. There is no
automatic backend switch and no change to approval authority.

CloakBrowser remains experimental. Headless mode may change automation signals
and does not guarantee avoidance of CAPTCHA or detection.

## Safety Boundaries

- `approval.py` remains the only component allowed to initiate submission.
- The low-level physical sender keeps its independent transactional permission
  checks for mode, feature flag, Telegram user, TTL, status, letter, duplicate
  prevention, and SQLite-backed daily limit.
- Browser backends do not receive approval decisions.
- No test contacts HH.ru, Telegram, or an LLM provider.
- No real application is sent during implementation or verification.

## Tests

Add focused tests that prove:

- rich messages are used for new cards;
- an explicit rich-method rejection uses escaped HTML fallback;
- a transport failure does not trigger duplicate fallback sending;
- an authorized skip updates SQLite, removes buttons, and displays
  `⏭ Пропущено`;
- a failed card edit does not undo the database transition;
- malformed callbacks and foreign users remain blocked;
- polling cancellation signals and awaits the worker before browser cleanup;
- `BROWSER_HEADLESS=true` is passed through the existing backend configuration.

Run the full offline unit suite and compilation checks after the focused tests.

## Out of Scope

Telegram letter editing remains optional and is not added in this change.
Automatic replay of callbacks that were never delivered is impossible and is
not emulated. No browser, proxy, CAPTCHA, fingerprint-rotation, or approval
architecture changes are introduced.
