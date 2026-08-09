# План реализации редактирования сопроводительного письма в Telegram

> **Для agentic workers:** ОБЯЗАТЕЛЬНЫЙ SUB-SKILL: выполнять задачи по очереди через `superpowers:subagent-driven-development` (рекомендуется) либо `superpowers:executing-plans` с проверкой после каждой задачи.

**Цель:** дать владельцу бота возможность вручную или через фиксированные инструкции LLM изменить письмо в Telegram до индивидуального подтверждения, не ослабляя fail-closed отправку отклика.

**Архитектура:** SQLite остаётся источником сохранённого письма и статуса вакансии; `TelegramService` хранит одну временную edit-session в памяти; `VacancyAnalyzer` выполняет provider-neutral переписывание и общую проверку текста. Pending-карточка не истекает, а 30-минутный TTL начинается только в атомарной транзакции клика `Откликнуться`.

**Стек:** Python 3.13, asyncio, stdlib `dataclasses`/`secrets`/`sqlite3`, aiogram, текущий LLM provider, pytest.

## Общие ограничения

- Сначала завершить, зафиксировать либо явно отделить текущий незакоммиченный diff диагностики поиска/circuit breaker и получить зелёный baseline тестов. Не смешивать его с редактором письма.
- Не обращаться к реальным HH.ru, Telegram или Mistral; использовать только fake-объекты и временную SQLite.
- Не вызывать реальный отклик и не нажимать кнопки HH.ru.
- Не менять browser backend, `hh_client.py`, селекторы или механику физической отправки.
- Не добавлять зависимости, FSM и новую таблицу сессий.
- Не логировать письмо, LLM-ответ, профиль, Telegram-сообщение или секреты.
- Не создавать commit, push, PR или merge без отдельной команды пользователя.
- Утверждённый дизайн: `docs/superpowers/specs/2026-07-30-telegram-cover-letter-editing-design.md`.

---

### Task 1: Перенести TTL с pending-карточки на одноразовое разрешение

**Files:**
- Modify: `database.py`
- Modify: `approval.py`
- Modify: `main.py`
- Test: `tests/test_database.py`
- Test: `tests/test_approval.py`
- Test: `tests/test_main.py`

**Интерфейсы:**
- `Database.request_approval(..., now: datetime) -> bool` больше не принимает `ttl_minutes` и сохраняет `approval_expires_at = NULL`.
- `Database.approve(..., now: datetime, ttl_minutes: int) -> str | None` создаёт permit и записывает его TTL атомарно.
- `Database.expire_approved(now: datetime) -> int` заменяет вводящее в заблуждение имя `expire_pending` и истекает только `approved`.

- [ ] **Step 1: Написать падающие тесты новой семантики TTL**

```python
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
```

В `tests/test_approval.py` проверить, что `ApprovalService` передаёт `settings.approval_ttl_minutes` и поздний клик по всё ещё pending-карточке доходит до sender-а. В `tests/test_main.py` заменить ожидание фонового `expire_pending()` на `expire_approved()`.

- [ ] **Step 2: Запустить RED**

Run: `.venv/bin/python -m pytest -q tests/test_database.py tests/test_approval.py tests/test_main.py -k "pending_card or approval_click or expired_row or ttl or late_click or expire"`

Expected: FAIL из-за старой сигнатуры и истечения `pending_approval`.

- [ ] **Step 3: Реализовать минимальное атомарное изменение**

В `request_approval()` записывать `approval_expires_at = NULL`. В `approve()` под `BEGIN IMMEDIATE` проверить `pending_approval`, владельца и `row["cover_letter"].strip()`, затем одним условным `UPDATE` записать `status=approved`, `approved_at`, `approval_expires_at=now+ttl`, `approver_id` и `permit_hash`.

Убрать проверку старого `approval_expires_at` из pending-состояния. В `ApprovalService.approve_and_apply()` передать TTL из `Settings`. В `main.py` вызывать `database.expire_approved(now())`; SQL этого метода должен выбирать только `status = 'approved'` и ненулевой истёкший `approval_expires_at`.

Не изменять повторные проверки `claim_application()`, `mark_submit_attempt()` и низкоуровневого sender-а.

- [ ] **Step 4: Запустить GREEN и регрессии безопасности**

Run: `.venv/bin/python -m pytest -q tests/test_database.py tests/test_approval.py tests/test_main.py`

Expected: PASS, включая `dry_run`, feature flag, чужой Telegram ID, дневной лимит, повторный отклик и прямой низкоуровневый вызов.

---

### Task 2: Добавить общую валидацию и четыре режима LLM-правки

**Files:**
- Modify: `ai_analyzer.py`
- Test: `tests/test_ai_analyzer.py`

**Интерфейсы:**
- `VacancyAnalyzer.validate_manual_cover_letter(raw: str) -> str` — строгая проверка ручного текста без Markdown-нормализации.
- `VacancyAnalyzer.rewrite_cover_letter(current_letter: str, vacancy_title: str, company: str, preset: str) -> str`.
- Допустимые preset: `shorter`, `professional`, `simpler`, `concrete`; неизвестное значение отклоняется до вызова provider-а.

- [ ] **Step 1: Написать падающие тесты preset и валидации**

```python
@pytest.mark.parametrize(
    ("preset", "instruction"),
    [
        ("shorter", "approximately 30 percent shorter"),
        ("professional", "calm professional tone"),
        ("simpler", "short natural sentences"),
        ("concrete", "remove generic claims"),
    ],
)
def test_rewrite_uses_fixed_preset_and_current_letter(
    tmp_path: Path, preset: str, instruction: str
) -> None:
    vacancy_analyzer, adapter = analyzer(
        tmp_path, [response("Здравствуйте!\n\nРаботал с Python.")]
    )
    result = asyncio.run(vacancy_analyzer.rewrite_cover_letter(
        "Текущая сохранённая версия.", "Junior Python", "Example", preset
    ))
    payload = json.loads(adapter.requests[0].user_content)
    assert payload["current_letter"] == "Текущая сохранённая версия."
    assert instruction in adapter.requests[0].system_instructions
    assert result == "Здравствуйте!\n\nРаботал с Python."


def test_unknown_rewrite_preset_fails_without_llm_call(tmp_path: Path) -> None:
    vacancy_analyzer, adapter = analyzer(tmp_path, [])
    assert asyncio.run(
        vacancy_analyzer.rewrite_cover_letter("Текст.", "Role", "Co", "freeform")
    ) == ""
    assert adapter.requests == []
```

Добавить параметризованные тесты, что ручной валидатор отклоняет пустой текст, Markdown, превышение `max_length` и непрофильную ссылку, не преобразует введённый текст и возвращает только `raw.strip()`. Отдельно проверить: некорректный первый результат автоматической правки допускает не более одной исправляющей попытки, второй некорректный результат возвращает `""`.

- [ ] **Step 2: Запустить RED**

Run: `.venv/bin/python -m pytest -q tests/test_ai_analyzer.py -k "rewrite or validate_manual_cover_letter"`

Expected: FAIL, методы отсутствуют.

- [ ] **Step 3: Реализовать через существующий provider и `_safe_letter`**

Не создавать новый service. Сохранить существующий `_safe_letter()` для обычной генерации: её подтверждённое поведение нормализует Markdown модели в plain text. Вынести только общий небольшой helper проверки разрешённых ссылок, чтобы не дублировать trust-boundary. Новый `validate_manual_cover_letter()` сначала проверяет исходный `raw` на Markdown, пустоту, длину и ссылки, затем возвращает `raw.strip()` без преобразования содержимого. Автоматическая правка тоже отклоняет Markdown до нормализации и использует существующие проверки инъекций/ссылок/законченности.

В `rewrite_cover_letter()` использовать константный словарь из четырёх инструкций и payload только из текущего локального профиля, названия/компании вакансии и текущего письма. Общая system instruction запрещает Markdown, новые факты/ссылки/имена, подпись и сервисный префикс. На некорректный или незавершённый ответ выполнить ровно одну дополнительную попытку с operation `cover_letter_rewrite_correction`; затем вернуть пустую строку. Исключения `LLMError` логировать только безопасным типом.

- [ ] **Step 4: Запустить GREEN и весь analyzer**

Run: `.venv/bin/python -m pytest -q tests/test_ai_analyzer.py`

Expected: PASS; существующая генерация писем не регрессирует.

---

### Task 3: Сохранять письмо атомарно и реализовать Telegram edit-session

**Files:**
- Modify: `database.py`
- Modify: `tg_bot.py`
- Modify: `main.py`
- Test: `tests/test_database.py`
- Test: `tests/test_tg_bot.py`
- Test: `tests/test_main.py`

**Интерфейсы:**
- `Database.update_pending_cover_letter(job_id: str, cover_letter: str) -> bool`.
- `TelegramService(..., validate_cover_letter=..., rewrite_cover_letter=...)` получает `validate_manual_cover_letter` и `rewrite_cover_letter` из уже созданного `VacancyAnalyzer`.
- Одна `EditSession` в памяти: `job_id`, `mode`, `expires_at`, исходное callback-message, `draft_id`, `draft_text`.

- [ ] **Step 1: Написать падающий тест условного SQLite UPDATE**

```python
def test_cover_letter_updates_only_while_pending(tmp_path: Path) -> None:
    database = make_database(tmp_path)
    discover(database)
    assert database.update_pending_cover_letter("job-1", "Новая версия.")
    assert database.get("job-1").cover_letter == "Новая версия."
    assert database.skip("job-1", 42, 42)
    assert not database.update_pending_cover_letter("job-1", "Поздняя версия.")
    assert database.get("job-1").cover_letter == "Новая версия."
```

- [ ] **Step 2: Написать падающие Telegram-тесты кнопок и авторизации**

Расширить fake-объекты Telegram и проверить:

- в approval основная клавиатура имеет второй ряд `✏️ Изменить письмо`, а в dry-run action-кнопок нет;
- `edit:job-1` показывает ручной ввод, четыре preset и `Назад`;
- чужой ID не открывает меню, не сохраняет ручной текст и draft;
- callback с неизвестным action/job/draft отклоняется;
- `back:job-1` возвращает основную клавиатуру;
- длина каждого `callback_data` не превышает 64 байта.

Использовать короткие формы: `apply:<job>`, `skip:<job>`, `edit:<job>`, `manual:<job>`, `rewrite:<preset>:<job>`, `save:<draft>:<job>`, `cancel:<draft>:<job>`, `back:<job>`.

- [ ] **Step 3: Написать падающие тесты ручной сессии**

Проверить: следующее обычное сообщение полностью заменяет письмо; пустой текст, Markdown, лишняя ссылка и превышение длины не пишутся; команда не считается письмом; session истекает через 15 минут; новая session заменяет старую; изменившийся статус блокирует сохранение; активная CAPTCHA блокирует manual-start; старт CAPTCHA отменяет active manual-session.

- [ ] **Step 4: Написать падающие тесты автоматического черновика**

Fake rewriter должен записывать аргументы и возвращать фиксированный текст. Проверить: rewrite использует последнюю версию SQLite; до `save` SQLite не меняется; preview имеет `Сохранить`/`Отменить`; `save` сверяет vacancy ID, `draft_id`, владельца, timeout и статус; cancel/timeout/ошибка оставляют исходный текст; старый draft не сохраняет новый текст; edit-callback никогда не вызывает `approve_and_apply()`.

- [ ] **Step 5: Запустить RED**

Run: `.venv/bin/python -m pytest -q tests/test_database.py tests/test_tg_bot.py tests/test_main.py -k "cover_letter_updates or edit or rewrite or manual or draft or telegram"`

Expected: FAIL на отсутствующих кнопках, сессии, DI и SQLite-методе.

- [ ] **Step 6: Реализовать минимальную сессию без FSM**

В `Database.update_pending_cover_letter()` выполнить ровно один условный `UPDATE ... WHERE id = ? AND status = 'pending_approval'` и вернуть `rowcount == 1`.

В `tg_bot.py` добавить небольшой `EditSession`, helpers для трёх клавиатур и новые ветки существующего callback-handler. Перед действием проверять `TG_USER_ID`, callback shape, session/draft и `pending_approval`. Manual-session живёт 15 минут и вызывает injected validator. Rewrite создаёт `draft_id = secrets.token_urlsafe(6)`, вызывает injected rewriter, затем повторно проверяет актуальность session. Save сначала делает условный SQLite update, потом обновляет исходную карточку; ошибка Telegram не откатывает БД. `/cancel` отменяет CAPTCHA, иначе edit-session. `request_captcha()` очищает manual-session до создания CAPTCHA future.

В `main.py` создать `VacancyAnalyzer` до `TelegramService` и передать только bound methods `analyzer.validate_manual_cover_letter` и `analyzer.rewrite_cover_letter`. Не давать Telegram-сервису provider, browser context или доступ к низкоуровневой отправке.

- [ ] **Step 7: Запустить GREEN и Telegram/DB/main suite**

Run: `.venv/bin/python -m pytest -q tests/test_database.py tests/test_tg_bot.py tests/test_main.py`

Expected: PASS.

---

### Task 4: Обновить документацию и выполнить полную проверку

**Files:**
- Modify: `README.md`
- Modify: `SETUP_CHECKLIST.md`

- [ ] **Step 1: Обновить фактическое описание Telegram flow**

Добавить в оба документа кнопки и режимы, полную замену письма при ручном вводе, отдельное сохранение LLM-черновика, отсутствие TTL у pending-карточки, новую семантику `APPROVAL_TTL_MINUTES`, исчезновение незавершённой session после перезапуска и запрет автоматического подтверждения при редактировании.

- [ ] **Step 2: Проверить документацию**

Run: `rg -n "Изменить письмо|Изменить вручную|Короче|Профессиональнее|Проще|Конкретнее|APPROVAL_TTL_MINUTES" README.md SETUP_CHECKLIST.md`

Expected: обе инструкции описывают одинаковые кнопки и новую семантику TTL.

- [ ] **Step 3: Выполнить полную локальную проверку без сети**

Run: `.venv/bin/python -m compileall -q .`

Run: `.venv/bin/python -m pytest -q`

Run: `git diff --check`

Run: `git status --short`

Expected: compileall, pytest и diff-check проходят; в diff нет `.env`, `profile.yaml`, SQLite, логов, cookies, `state.json` или `.browser-profile`.

- [ ] **Step 4: Проверить границы реальной отправки**

Run: `.venv/bin/python -m pytest -q tests/test_approval.py -k "dry_run or direct_low_level or feature_flag or foreign or expired or daily_limit or reused"`

Run: `rg -n "submit_application\\(" main.py tg_bot.py approval.py hh_client.py`

Expected: safety-тесты проходят; `main.py` и `tg_bot.py` не вызывают `submit_application`, валидный вызов инициируется только `approval.py`.

После этого остановиться и показать пользователю diff, результаты команд и оставшиеся ограничения. Commit выполнять только по отдельной команде.
