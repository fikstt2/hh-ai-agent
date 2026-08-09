# Search Diagnostics and Circuit Breaker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Сохранять итог каждого поискового цикла, объяснять отсутствие карточек через Telegram и fail-closed останавливать цикл при массовых технических сбоях.

**Architecture:** `run_search_cycle()` координирует один конечный цикл и заполняет `SearchRunStats`; бесконечный `agent_loop()` только запускает цикл и ждёт следующий интервал. `HHClient` возвращает результаты поиска со счётчиками, `process_vacancy()` — наблюдаемый итог обработки, а SQLite хранит одну итоговую строку `search_runs` на цикл.

**Tech Stack:** Python 3.13+, asyncio, dataclasses, stdlib `json`/`sqlite3`, aiogram, pytest.

## Global Constraints

- Не обращаться к реальным HH.ru, Telegram, Mistral или другим внешним сервисам в тестах.
- Не запускать реальный отклик и не нажимать кнопки HH.
- Не изменять `approval.py`, `browser_backend.py`, browser backend или физическую отправку.
- Не ослаблять фильтры и не добавлять fallback/retry.
- Не добавлять библиотеки.
- Не создавать commit, push, PR или merge.
- Не добавлять `.env`, `profile.yaml`, SQLite, логи, cookies или `.browser-profile` в Git.
- Спецификация: `docs/superpowers/specs/2026-07-30-search-diagnostics-circuit-breaker-design.md`.

---

### Task 1: SQLite-модель итогов цикла

**Files:**
- Modify: `database.py`
- Test: `tests/test_database.py`

**Interfaces:**
- Produces: `SearchRun`, `Database.save_search_run(*, started_at, finished_at, state, query_count, found_results, new_vacancies, duplicates, rejected_by_filter, rejected_by_llm, telegram_cards, error_count, rejection_reasons, error_reasons, last_safe_error="", circuit_reason="") -> int`, `Database.latest_search_run() -> SearchRun | None`.
- JSON-поля принимают и возвращают `dict[str, int]`; сериализация использует `json.dumps(reasons, ensure_ascii=False, sort_keys=True)`.

- [ ] **Step 1: Написать падающие тесты сохранения и повторного открытия**

```python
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

    assert run.state == "completed"
    assert run.found_results == 9
    assert run.rejection_reasons == {"metadata_unknown": 2}
    assert run.error_reasons == {"network_error": 1}
```

- [ ] **Step 2: Запустить RED**

Run: `.venv/bin/python -m pytest -q tests/test_database.py::test_search_run_survives_reopen_with_aggregated_reasons`

Expected: FAIL, потому что `save_search_run`/`latest_search_run` отсутствуют.

- [ ] **Step 3: Добавить минимальную схему и методы**

```python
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
```

В `Database.init()` добавить `CREATE TABLE IF NOT EXISTS search_runs` со всеми полями из `SearchRun`, двумя JSON TEXT-полями и `CHECK (state IN ('completed', 'failed', 'paused_by_circuit_breaker'))`. `save_search_run()` выполняет один `INSERT`; `latest_search_run()` делает `ORDER BY id DESC LIMIT 1` и декодирует JSON. Точные SQL-имена и defaults берутся из таблицы спецификации без дополнительных колонок.

- [ ] **Step 4: Запустить GREEN и весь файл БД**

Run: `.venv/bin/python -m pytest -q tests/test_database.py`

Expected: PASS.

---

### Task 2: Валидация circuit breaker

**Files:**
- Modify: `config.py`
- Modify: `.env.example`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `Settings.circuit_breaker_min_sample: int`, `Settings.circuit_breaker_unknown_ratio: float`, `Settings.circuit_breaker_page_errors: int`.

- [ ] **Step 1: Написать падающие тесты defaults и invalid values**

```python
def test_load_settings_uses_circuit_breaker_defaults(tmp_path: Path) -> None:
    settings = load_settings(profile_path=write_profile(tmp_path), environ=VALID_ENV)
    assert settings.circuit_breaker_min_sample == 5
    assert settings.circuit_breaker_unknown_ratio == 0.8
    assert settings.circuit_breaker_page_errors == 3


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("CIRCUIT_BREAKER_MIN_SAMPLE", "0", "must be a positive integer"),
        ("CIRCUIT_BREAKER_UNKNOWN_RATIO", "0", "must be greater than 0 and at most 1"),
        ("CIRCUIT_BREAKER_UNKNOWN_RATIO", "1.1", "must be greater than 0 and at most 1"),
        ("CIRCUIT_BREAKER_PAGE_ERRORS", "no", "must be an integer"),
    ],
)
def test_load_settings_rejects_invalid_circuit_breaker_values(
    tmp_path: Path, key: str, value: str, message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        load_settings(
            profile_path=write_profile(tmp_path),
            environ={**VALID_ENV, key: value},
        )
```

- [ ] **Step 2: Запустить RED**

Run: `.venv/bin/python -m pytest -q tests/test_config.py -k circuit_breaker`

Expected: FAIL на отсутствующих полях/валидации.

- [ ] **Step 3: Реализовать минимальную валидацию**

Добавить локальный helper `ratio(key, default)` рядом с `positive_integer()`: `float`, `math.isfinite`, условие `0 < value <= 1`. Добавить три поля в `Settings` и чтение defaults `5`, `0.8`, `3`.

В `.env.example` добавить ровно:

```ini
CIRCUIT_BREAKER_MIN_SAMPLE=5
CIRCUIT_BREAKER_UNKNOWN_RATIO=0.8
CIRCUIT_BREAKER_PAGE_ERRORS=3
```

- [ ] **Step 4: Запустить GREEN**

Run: `.venv/bin/python -m pytest -q tests/test_config.py`

Expected: PASS.

---

### Task 3: Точные счётчики поисковой выдачи и дублей

**Files:**
- Modify: `hh_client.py`
- Test: `tests/test_hh_client.py`

**Interfaces:**
- Produces: `VacancySearchResult(summaries: list[VacancySummary], found_results: int, duplicates: int, error_reason: str = "")`.
- `HHClient.search_vacancies(query: str, areas: tuple[str, ...], experience_filters: tuple[str, ...]) -> VacancySearchResult`.

- [ ] **Step 1: Написать падающий тест реальных счётчиков**

```python
def test_search_counts_found_new_and_existing_without_starving_new_results(tmp_path: Path) -> None:
    database = Database(tmp_path / "agent.db")
    database.init()
    assert database.discover(
        job_id="1",
        title="Existing",
        company="Example",
        url="https://hh.ru/vacancy/1",
        description_hash="hash",
        search_query="Python",
        discovered_at=NOW,
    )
    page = SearchPage([
        SearchCard("https://hh.ru/vacancy/1", "Existing"),
        SearchCard("https://hh.ru/vacancy/2", "New"),
        SearchCard("https://example.com/ad", "Ad"),
    ])

    result = asyncio.run(client.search_vacancies("Python", (), ()))

    assert result.found_results == 2
    assert result.duplicates == 1
    assert [item.id for item in result.summaries] == ["2"]
```

- [ ] **Step 2: Запустить RED**

Run: `.venv/bin/python -m pytest -q tests/test_hh_client.py -k 'search_counts or search_page_creation_failure or search_uses_configured'`

Expected: FAIL, старый метод возвращает `list`.

- [ ] **Step 3: Реализовать `VacancySearchResult` и обновить существующие тесты контракта**

Использовать локальный `seen_ids: set[str]`. `found_results` увеличивать только для URL с валидным numeric vacancy ID. Уже известные в SQLite и повторные ID текущей выдачи увеличивают `duplicates`; новые добавляются до `MAX_VACANCIES_PER_QUERY`. Ошибка поиска возвращает накопленные значения и безопасный `error_reason=f"search_error:{type(exc).__name__}"` без URL/response body.

- [ ] **Step 4: Запустить GREEN**

Run: `.venv/bin/python -m pytest -q tests/test_hh_client.py`

Expected: PASS.

---

### Task 4: Наблюдаемый итог вакансии и чистая логика breaker

**Files:**
- Modify: `main.py`
- Test: `tests/test_main.py`

**Interfaces:**
- Produces: `VacancyProcessResult(outcome: str, reason: str = "", page_state: PageState | None = None, metadata_unknown: bool = False)`.
- Produces: `SearchRunStats.record(result)`, `SearchRunStats.circuit_reason(settings) -> str`.
- `process_vacancy(summary, settings, database, hh_client, analyzer, telegram, *, now_factory=None) -> VacancyProcessResult`.

- [ ] **Step 1: Написать RED для причин обработки**

Расширить текущие тесты, не дублируя setup:

```python
result = asyncio.run(
    process_vacancy(
        SUMMARY,
        app_settings,
        database,
        FakeHHClient(details),
        FakeAnalyzer(),
        telegram,
        now_factory=lambda: NOW,
    )
)
assert result.outcome == "rejected_by_filter"
assert result.reason == "employment_form=FULL"
assert result.page_state is PageState.VACANCY_LOADED
```

Для unknown metadata:

```python
assert result.outcome == "rejected_by_filter"
assert result.metadata_unknown is True
assert database.get("job-1").status is VacancyStatus.REJECTED_BY_FILTER
```

- [ ] **Step 2: Запустить RED причин**

Run: `.venv/bin/python -m pytest -q tests/test_main.py -k 'full_time or metadata_unknown or browser_read_error or dry_run_records'`

Expected: FAIL, `process_vacancy()` возвращает `None`.

- [ ] **Step 3: Вернуть минимальный `VacancyProcessResult` из каждого существующего terminal path**

Не менять решения или переходы БД. Для Telegram-карточки возвращать `telegram_card` только после успешного `await telegram.send_preview(database.get(summary.id), include_actions=False)` или approval-варианта с `include_actions=True`. Для page failure использовать безопасную причину `details.state.value`, не `details.error`.

- [ ] **Step 4: Написать RED для breaker thresholds**

```python
def test_breaker_waits_for_minimum_sample(settings):
    stats = SearchRunStats()
    for _ in range(4):
        stats.record(VacancyProcessResult("rejected_by_filter", page_state=PageState.VACANCY_LOADED, metadata_unknown=True))
    assert stats.circuit_reason(settings) == ""


def test_breaker_opens_at_eighty_percent_unknown(settings):
    stats = SearchRunStats()
    for unknown in (True, True, True, True, False):
        stats.record(VacancyProcessResult("rejected_by_filter", page_state=PageState.VACANCY_LOADED, metadata_unknown=unknown))
    assert stats.circuit_reason(settings) == "metadata_unknown_ratio"


def test_breaker_opens_after_consecutive_structure_errors(settings):
    stats = SearchRunStats()
    for _ in range(3):
        stats.record(VacancyProcessResult("other_error", page_state=PageState.PAGE_STRUCTURE_CHANGED))
    assert stats.circuit_reason(settings) == "page_structure_changed"
```

Добавить отдельный test для совокупных `ACCESS_DENIED`, `CAPTCHA_DETECTED`, `NETWORK_ERROR` на 80% после sample 5.

- [ ] **Step 5: Запустить RED breaker**

Run: `.venv/bin/python -m pytest -q tests/test_main.py -k breaker`

Expected: FAIL, `SearchRunStats` отсутствует.

- [ ] **Step 6: Реализовать счётчики и breaker без новой зависимости**

`SearchRunStats` хранит итоговые counters, `Counter[str]` причин, число loaded reads, metadata unknown, всех read attempts, массовых technical failures и consecutive structure errors. `record()` сбрасывает последовательность structure errors на любой другой результат чтения. `circuit_reason()` проверяет ровно три одобренных условия.

- [ ] **Step 7: Запустить GREEN**

Run: `.venv/bin/python -m pytest -q tests/test_main.py`

Expected: PASS.

---

### Task 5: Один конечный поисковый цикл, пауза и уведомления

**Files:**
- Modify: `main.py`
- Modify: `tg_bot.py`
- Test: `tests/test_main.py`
- Test: `tests/test_tg_bot.py`

**Interfaces:**
- Produces: `run_search_cycle(settings, database, hh_client, analyzer, telegram, control, *, now_factory=None) -> SearchRun`.
- Extends: `AgentControl.circuit_reason: str`, `AgentControl.next_run_at: datetime | None`.

- [ ] **Step 1: Написать RED нулевого цикла**

Создать fake HH client, который возвращает один `VacancySearchResult` и наблюдаемые `VacancyDetails`; fake Telegram уже собирает `notifications`.

```python
asyncio.run(
    run_search_cycle(
        app_settings,
        database,
        hh_client,
        analyzer,
        telegram,
        control,
        now_factory=lambda: NOW,
    )
)
run = database.latest_search_run()
assert run.state == "completed"
assert run.query_count == 1
assert run.new_vacancies == 1
assert run.rejected_by_filter == 1
assert run.telegram_cards == 0
assert len(telegram.notifications) == 1
assert "карточек: 0" in telegram.notifications[0]
```

- [ ] **Step 2: Запустить RED нулевого цикла**

Run: `.venv/bin/python -m pytest -q tests/test_main.py -k 'search_cycle and zero_cards'`

Expected: FAIL, `run_search_cycle()` отсутствует.

- [ ] **Step 3: Извлечь текущую внутренность цикла в `run_search_cycle()`**

Порядок не менять: expire → resume `discovered` → configured search queries → messages. На каждый вызов `search_vacancies` увеличить `query_count`, добавить `found_results`/`duplicates`, затем обработать только `summaries`. После цикла один раз отправить zero-card summary и сохранить итог.

- [ ] **Step 4: Написать RED остановки после breaker**

```python
assert processed_ids == ["1", "2", "3", "4", "5"]
assert control.paused is True
assert control.circuit_reason == "metadata_unknown_ratio"
assert database.latest_search_run().state == "paused_by_circuit_breaker"
assert len(telegram.notifications) == 1
assert "/diagnostics" in telegram.notifications[0]
assert "/resume" in telegram.notifications[0]
```

Fake должен содержать шестую вакансию и второй поисковый запрос; ни один из них не обрабатывается после срабатывания.

- [ ] **Step 5: Запустить RED остановки**

Run: `.venv/bin/python -m pytest -q tests/test_main.py -k 'stops_remaining or pauses_after_breaker or single_breaker_notification'`

Expected: FAIL на продолжении обработки/отсутствующих runtime fields.

- [ ] **Step 6: Реализовать остановку и ровно одно breaker-уведомление**

После каждого `stats.record(result)` вызвать `stats.circuit_reason(settings)`. При непустой причине установить pause/reason и выйти из обоих циклов. Breaker-уведомление заменяет zero-card summary. Никаких retry или backend changes.

`agent_loop()` после успешного `run_search_cycle()` устанавливает `control.next_run_at = finished_at + timedelta(minutes=settings.check_interval_minutes)`; при pause оставляет `None`.

- [ ] **Step 7: Запустить GREEN интеграции цикла**

Run: `.venv/bin/python -m pytest -q tests/test_main.py`

Expected: PASS.

---

### Task 6: `/diagnostics` и `/resume`

**Files:**
- Modify: `tg_bot.py`
- Test: `tests/test_tg_bot.py`

**Interfaces:**
- `/diagnostics` читает `Database.latest_search_run()` и runtime `AgentControl`.
- `/resume` очищает `control.circuit_reason`, `control.next_run_at`, снимает pause и устанавливает `wake_event`.

- [ ] **Step 1: Написать RED diagnostics и авторизации**

```python
def test_diagnostics_shows_last_search_run(tmp_path: Path) -> None:
    telegram, database, control, _ = service(tmp_path)
    add_search_run(database)
    control.circuit_reason = "metadata_unknown_ratio"

    reply = telegram.command("diagnostics", user_id=42)

    assert "найдено: 9" in reply
    assert "новые: 4" in reply
    assert "дубли: 5" in reply
    assert "карточки: 0" in reply
    assert "metadata_unknown_ratio" in reply


def test_foreign_user_cannot_read_diagnostics(tmp_path: Path) -> None:
    telegram, database, _, _ = service(tmp_path)
    add_search_run(database)
    assert telegram.command("diagnostics", user_id=99) == "This bot is private."
```

Добавить test helper с литеральными значениями:

```python
def add_search_run(database: Database) -> None:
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
        circuit_reason="page_structure_changed",
    )
```

- [ ] **Step 2: Запустить RED diagnostics**

Run: `.venv/bin/python -m pytest -q tests/test_tg_bot.py -k diagnostics`

Expected: FAIL, команда не зарегистрирована и возвращает `Unknown command.`.

- [ ] **Step 3: Реализовать компактный formatter**

Добавить `diagnostics` в `_register_handlers()`. В `command()` использовать локальное время через `datetime.fromisoformat(run.started_at).astimezone()`, duration через разность `finished_at - started_at`, отсортированные `reason=count`, runtime breaker и `next_run_at`. Если строк нет — `No search diagnostics recorded.`.

- [ ] **Step 4: Написать RED `/resume` после breaker**

```python
control.paused = True
control.circuit_reason = "page_structure_changed"
assert telegram.command("resume", 42) == "Agent resumed."
assert not control.paused
assert control.circuit_reason == ""
assert control.wake_event.is_set()
assert database.latest_search_run().circuit_reason == "page_structure_changed"
```

- [ ] **Step 5: Реализовать reset только runtime state и запустить GREEN**

Run: `.venv/bin/python -m pytest -q tests/test_tg_bot.py`

Expected: PASS.

---

### Task 7: Документация и safety-регрессии

**Files:**
- Modify: `README.md`
- Modify: `SETUP_CHECKLIST.md`
- Test: `tests/test_approval.py`
- Test: `tests/test_main.py`

**Interfaces:**
- README описывает `search_runs`, `/diagnostics`, zero-card summary, breaker triggers и `/resume`.
- SETUP_CHECKLIST содержит три значения конфигурации и ручную проверку diagnostics.

- [ ] **Step 1: Запустить существующие safety-тесты до документации**

Run: `.venv/bin/python -m pytest -q tests/test_approval.py tests/test_main.py -k 'dry_run or approval_service_is_the_valid_path'`

Expected: PASS; это baseline запрета реального отклика.

- [ ] **Step 2: Обновить пользовательскую документацию без секретов**

Добавить три env-переменные, `/diagnostics`, нулевую сводку, три trigger-а и правило «исправить причину → `/resume`». Не добавлять реальные IDs, токены, cookies или содержимое профиля.

- [ ] **Step 3: Проверить, что safety-тесты остались зелёными**

Run: `.venv/bin/python -m pytest -q tests/test_approval.py tests/test_main.py -k 'dry_run or approval_service_is_the_valid_path'`

Expected: PASS.

---

### Task 8: Полная верификация и независимое ревью

**Files:**
- Review all changed files only.
- Must remain unchanged: `approval.py`, `browser_backend.py`.

- [ ] **Step 1: Выполнить обязательные проверки**

```bash
.venv/bin/python -m compileall -q .
.venv/bin/python -m pytest -q
git diff --check
git status --short
git diff --exit-code -- approval.py browser_backend.py
```

Expected: все команды exit 0; status содержит только ожидаемые source/test/docs/config файлы и не содержит secrets/SQLite/log/profile/browser data.

- [ ] **Step 2: Провести независимое read-only ревью сабагентом**

Передать reviewer-у исходное пользовательское задание, спецификацию, этот план, `git diff` от `ffb57b1` и запрет любых изменений. Проверить Critical/Important замечания самостоятельно по коду и тестам.

- [ ] **Step 3: Для валидных Critical/Important замечаний выполнить отдельный RED → GREEN**

Каждое исправление начинает с воспроизводящего падающего теста. После исправлений повторить полный набор Step 1.

- [ ] **Step 4: Подготовить итог без commit/push/PR**

Отчёт включает первопричину отсутствия карточек, GitHub identity/repo, изменённые файлы, схему, `/diagnostics`, breaker, тесты, ручные проверки, ограничения и следующее действие.

---

### Task 9: Breaker для последовательных ошибок самого поиска

**Files:**
- Modify: `main.py`
- Modify: `tg_bot.py`
- Modify: `README.md`
- Test: `tests/test_main.py`
- Test: `tests/test_tg_bot.py`

**Interfaces:**
- Extends: `AgentControl.consecutive_search_errors: int = 0`.
- Consumes: `VacancySearchResult.error_reason` и существующий
  `Settings.circuit_breaker_page_errors`.
- Produces: `circuit_reason="search_errors"` после достижения порога.

- [ ] **Step 1: Написать RED для последовательности между циклами и сброса после успеха**

В `tests/test_main.py` создать fake HH client с последовательностью результатов
`success, error, error, error`. Перед первым циклом установить runtime-счётчик в
`2`; успешный запрос обязан сбросить его. Три следующие ошибки в трёх циклах
обязаны открыть breaker только на последней:

```python
control = AgentControl()
control.consecutive_search_errors = 2
results = [
    VacancySearchResult([], 0, 0),
    VacancySearchResult([], 0, 0, "search_error:TimeoutError"),
    VacancySearchResult([], 0, 0, "search_error:TimeoutError"),
    VacancySearchResult([], 0, 0, "search_error:TimeoutError"),
]

for _ in results.copy():
    asyncio.run(
        main_module.run_search_cycle(
            app_settings,
            database,
            hh_client,
            CountingAnalyzer(),
            telegram,
            control,
            now_factory=lambda: NOW,
        )
    )

assert control.consecutive_search_errors == 3
assert control.paused is True
assert control.circuit_reason == "search_errors"
assert database.latest_search_run().state == "paused_by_circuit_breaker"
assert sum("Поиск приостановлен" in item for item in telegram.notifications) == 1
```

- [ ] **Step 2: Запустить RED**

Run: `.venv/bin/python -m pytest -q tests/test_main.py -k search_errors_open_breaker`

Expected: FAIL, потому что `AgentControl` не хранит счётчик и ошибки поиска
только записываются в `SearchRunStats`.

- [ ] **Step 3: Реализовать минимальный runtime-счётчик**

Добавить одно поле в `AgentControl`. В `run_search_cycle()` после получения
`VacancySearchResult`:

```python
if search.error_reason:
    stats.record_error(search.error_reason)
    control.consecutive_search_errors += 1
else:
    control.consecutive_search_errors = 0
if control.consecutive_search_errors >= settings.circuit_breaker_page_errors:
    circuit_reason = "search_errors"
    state = "paused_by_circuit_breaker"
    control.paused = True
    control.circuit_reason = circuit_reason
```

Не обрабатывать частичные `summaries` после открытия breaker. Не добавлять
новую настройку, retry, таблицу или production helper.

- [ ] **Step 4: Написать RED сброса через `/resume`**

В `tests/test_tg_bot.py` расширить проверку `/resume`:

```python
control.paused = True
control.circuit_reason = "search_errors"
control.consecutive_search_errors = 3

assert telegram.command("resume", 42) == "Agent resumed."
assert control.consecutive_search_errors == 0
```

- [ ] **Step 5: Реализовать сброс и обновить README**

В ветке `/resume` присвоить `control.consecutive_search_errors = 0`. В разделе
README про circuit breaker добавить четвёртое условие: три последовательные
ошибки поисковых запросов; успешный запрос и `/resume` сбрасывают
последовательность.

- [ ] **Step 6: Запустить GREEN и полную проверку**

```bash
.venv/bin/python -m pytest -q tests/test_main.py -k search_errors_open_breaker
.venv/bin/python -m pytest -q tests/test_tg_bot.py -k resume
.venv/bin/python -m compileall -q .
.venv/bin/python -m pytest -q
git diff --check
git status --short
```

Expected: все команды exit 0; real HH.ru, Telegram, LLM и физический отклик не
запускаются. Commit, push и PR не создаются.
