# Повтор незамеченных вакансий — план реализации

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Повторно показывать только вакансии без решения пользователя и помечать их как уже присылавшиеся.

**Architecture:** Использовать существующий `PENDING_APPROVAL` без миграции базы. Передать признак повтора из поиска в обработчик, а затем в отображение Telegram; повторную карточку строить из сохранённой вакансии.

**Tech Stack:** Python 3, SQLite, aiogram, pytest.

## Global Constraints

- Реальная отправка отклика остаётся возможной только через существующий approval flow.
- `SKIPPED` и `APPLIED` повторно не показываются.
- Новые и обновляемые спецификации пишутся на русском языке.
- Новые зависимости не добавляются.

---

### Task 1: Отбор повторных вакансий

**Files:**
- Modify: `hh_client.py`
- Test: `tests/test_hh_client.py`

**Interfaces:**
- Produces: `VacancySummary.previously_sent: bool`

- [ ] Добавить тест: существующая `PENDING_APPROVAL` возвращается с `previously_sent=True`, а `SKIPPED` и `APPLIED` не возвращаются.
- [ ] Запустить тест и подтвердить ожидаемое падение.
- [ ] Добавить минимальную ветку отбора в `search_vacancies()`.
- [ ] Запустить тест и подтвердить прохождение.

### Task 2: Повторная отправка без анализа

**Files:**
- Modify: `main.py`
- Modify: `tg_bot.py`
- Test: `tests/test_main.py`
- Test: `tests/test_tg_bot.py`

**Interfaces:**
- Consumes: `VacancySummary.previously_sent`
- Produces: `TelegramService.send_preview(..., previously_sent: bool = False)`

- [ ] Добавить тесты: повторная карточка не вызывает HH/LLM, содержит пометку и не меняет статус при ошибке Telegram.
- [ ] Запустить тесты и подтвердить ожидаемое падение.
- [ ] Реализовать короткую ветку повтора и пометку Rich/HTML.
- [ ] Добавить защиту от повторной обработки одного ID в поисковом цикле.
- [ ] Запустить целевые и полные тесты.

Коммит, push и PR в эту задачу не входят.
