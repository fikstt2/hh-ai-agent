# Mistral API Key Rotation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Добавить зашифрованный пул API-ключей Mistral, автоматическое переключение при `401/403/429` и безопасное управление ключами через личный Telegram-бот.

**Architecture:** Существующий `LLMProvider` сохраняется. Новый `MistralKeyManager` владеет шифрованием, текущим управляемым Mistral-провайдером, ротацией и административными операциями; SQLite остаётся единственным постоянным хранилищем, а `TelegramService` получает тот же экземпляр менеджера.

**Tech Stack:** Python 3.13+, SQLite, `mistralai==2.7.0`, `cryptography==49.0.0`, aiogram 3.30.0, pytest 9.1.1.

## Global Constraints

- Изменение действует только при `LLM_PROVIDER=mistral`; Ollama и OpenAI-compatible сохраняют текущее поведение.
- Полный API-ключ, шифротекст, HMAC, prompt и ответ модели не попадают в Telegram, исключения и логи.
- `MISTRAL_KEYS_MASTER_KEY` обязателен для Mistral; `MISTRAL_API_KEY` используется только для однократного импорта.
- `401/403` отключают текущий ключ без повтора; `429` получает не более одного повтора и затем ставит ключ на паузу.
- Таймауты, `5xx`, invalid response, configuration, unsupported capability и дневной лимит не меняют ключ.
- Каждый фактический сетевой вызов резервирует отдельную строку `llm_requests` и расходует `LLM_MAX_REQUESTS_PER_DAY`.
- При полном отказе нет fallback на другой LLM-провайдер; владельцу отправляется одно уведомление до восстановления пула.
- Управление доступно только `TG_USER_ID`; Telegram всегда показывает не более последних четырёх символов.
- Тесты и CI не используют реальный Mistral API, HH.ru или Telegram.
- Не менять браузерную автоматизацию, поиск вакансий, approval flow и физическую отправку откликов.
- В рабочем дереве уже есть пользовательские изменения в `config.py`, `database.py`, `main.py`, `tg_bot.py`, документации и тестах. Не применять blanket `git add`; для изменённых файлов использовать `git add -p`, затем проверять полный `git diff --cached`.

## File Map

- Create: `llm/mistral_keys.py` — шифрование, безопасные представления ключей, health check, ротация и административные операции.
- Create: `tests/test_mistral_key_database.py` — схема, транзакции, состояния и однократный импорт.
- Create: `tests/test_mistral_key_manager.py` — шифрование, ротация, квота, health check и latch уведомления.
- Create: `tests/test_mistral_key_telegram.py` — авторизация, маскирование, ввод, проверка и подтверждение удаления.
- Modify: `requirements.txt` — прямой pin `cryptography==49.0.0`.
- Modify: `config.py` — `mistral_keys_master_key`, проверка Fernet key и необязательный legacy key.
- Modify: `database.py` — таблицы и узкие CRUD-методы для Mistral-ключей.
- Modify: `llm/errors.py` — безопасная ошибка отсутствия доступных ключей.
- Modify: `llm/managed.py` — максимум один retry только для `LLMRateLimitError`.
- Modify: `llm/factory.py` — создание `MistralKeyManager` вместо одного `MistralProvider`.
- Modify: `main.py` — передача менеджера в Telegram и подключение notifier.
- Modify: `tg_bot.py` — команда `/mistral_keys`, inline callbacks и сессия безопасного ввода.
- Modify: `tests/test_llm_config.py`, `tests/test_llm_cli.py`, `tests/test_llm_factory.py`, `tests/test_llm_managed.py`, `tests/test_main.py` — обновление существующих контрактов.
- Modify: `.env.example`, `README.md`, `SETUP_CHECKLIST.md` — настройка мастер-ключа и работа меню.

---

### Task 1: Конфигурация Fernet и необязательный legacy key

**Files:**
- Modify: `requirements.txt:1-9`
- Modify: `config.py:64-78,236-258,370-389`
- Modify: `tests/test_llm_config.py:25-145`
- Modify: `tests/test_llm_cli.py:78-104`

**Interfaces:**
- Produces: `LLMSettings.mistral_keys_master_key: str`.
- Preserves: `LLMSettings.mistral_api_key: str` как необязательное legacy-значение.
- Validation: Mistral требует корректный URL-safe Base64 Fernet key, декодирующийся ровно в 32 байта.

- [ ] **Step 1: Write failing configuration tests**

Добавить в `tests/test_llm_config.py` проверки:

```python
from cryptography.fernet import Fernet


def mistral_env(**overrides: str) -> dict[str, str]:
    return {
        "LLM_PROVIDER": "mistral",
        "LLM_MODEL": "mistral-small-latest",
        "MISTRAL_KEYS_MASTER_KEY": Fernet.generate_key().decode(),
        **overrides,
    }


def test_mistral_accepts_master_key_without_legacy_api_key(tmp_path: Path) -> None:
    settings = load(tmp_path, **mistral_env())

    assert settings.llm.mistral_keys_master_key
    assert settings.llm.mistral_api_key == ""


@pytest.mark.parametrize("master_key", ["", "not-base64", "c2hvcnQ="])
def test_mistral_rejects_missing_or_invalid_master_key(
    tmp_path: Path, master_key: str
) -> None:
    with pytest.raises(ConfigError, match="MISTRAL_KEYS_MASTER_KEY"):
        load(tmp_path, **mistral_env(MISTRAL_KEYS_MASTER_KEY=master_key))
```

В `tests/test_llm_cli.py` заменить старую проверку обязательности
`MISTRAL_API_KEY` проверкой обязательности `MISTRAL_KEYS_MASTER_KEY`; убедиться,
что значение invalid master key не появляется в stderr.

- [ ] **Step 2: Run tests and confirm the contract fails**

Run:

```bash
pytest -q tests/test_llm_config.py tests/test_llm_cli.py
```

Expected: FAIL, потому что `cryptography` ещё не установлен, поля
`mistral_keys_master_key` нет, а конфигурация всё ещё требует
`MISTRAL_API_KEY`.

- [ ] **Step 3: Add the dependency and minimal validation**

Добавить в `requirements.txt`:

```text
cryptography==49.0.0
```

В `config.py` импортировать `base64` и `binascii`, добавить поле:

```python
@dataclass(frozen=True)
class LLMSettings:
    provider: str
    model: str
    timeout_seconds: int
    max_retries: int
    temperature: float
    max_output_tokens: int
    max_requests_per_day: int
    ollama_url: str
    mistral_api_key: str
    mistral_keys_master_key: str
    mistral_base_url: str
    openai_compatible_base_url: str
    openai_compatible_api_key: str
    openai_compatible_json_mode: bool
```

Добавить локальную проверку в `load_settings()`:

```python
def valid_fernet_key(value: str) -> bool:
    try:
        return len(base64.urlsafe_b64decode(value.encode())) == 32
    except (ValueError, binascii.Error):
        return False

mistral_api_key = values.get("MISTRAL_API_KEY", "").strip()
mistral_keys_master_key = values.get("MISTRAL_KEYS_MASTER_KEY", "").strip()
if llm_provider == "mistral":
    if not mistral_keys_master_key:
        errors.append("MISTRAL_KEYS_MASTER_KEY is required")
    elif not valid_fernet_key(mistral_keys_master_key):
        errors.append("MISTRAL_KEYS_MASTER_KEY must be a valid Fernet key")
```

Передать `mistral_keys_master_key` в `LLMSettings`. Не требовать
`MISTRAL_API_KEY`.

- [ ] **Step 4: Install the pinned dependency in the active test environment**

Run:

```bash
python3 -m pip install -r requirements.txt
```

Expected: установка `cryptography==49.0.0` и остальных pinned dependencies без
resolver conflicts.

- [ ] **Step 5: Run focused tests**

Run:

```bash
pytest -q tests/test_llm_config.py tests/test_llm_cli.py
```

Expected: PASS.

- [ ] **Step 6: Commit only feature hunks**

```bash
git add requirements.txt tests/test_llm_config.py tests/test_llm_cli.py
git add -p config.py
git diff --cached --check
git diff --cached
git commit -m "Add Mistral key store configuration"
```

---

### Task 2: SQLite schema and transactional key state

**Files:**
- Create: `tests/test_mistral_key_database.py`
- Modify: `database.py:1-75,127-240,690-790`

**Interfaces:**
- Produces: immutable `MistralKeyRow`.
- Produces: `Database.import_legacy_mistral_key(*, encrypted_key: str | None, key_hmac: str | None, suffix: str | None, now: datetime) -> int | None`.
- Produces: `Database.add_mistral_key(*, encrypted_key: str, key_hmac: str, suffix: str, now: datetime) -> int | None`.
- Produces: `Database.mistral_key(key_id: int, now: datetime) -> MistralKeyRow | None`, `mistral_key_by_hmac(key_hmac: str, now: datetime) -> MistralKeyRow | None` and `mistral_keys(now: datetime) -> list[MistralKeyRow]`.
- Produces: `Database.update_mistral_key_state(key_id: int, *, status: str, cooldown_until: datetime | None, last_checked_at: datetime | None, last_error_type: str, now: datetime) -> bool` and `delete_mistral_key(key_id: int) -> bool`.

- [ ] **Step 1: Write failing database tests**

Создать `tests/test_mistral_key_database.py` с временной SQLite и следующими
основными проверками:

```python
from datetime import UTC, datetime, timedelta

from database import Database


NOW = datetime(2026, 8, 9, 12, 0, tzinfo=UTC)


def make_database(tmp_path):
    database = Database(tmp_path / "agent.db")
    database.init()
    return database


def add_key(database: Database, token: str = "cipher-one") -> int:
    key_id = database.add_mistral_key(
        encrypted_key=token,
        key_hmac=f"hmac-{token}",
        suffix="aB7x",
        now=NOW,
    )
    assert key_id is not None
    return key_id


def test_key_crud_stores_only_protected_fields(tmp_path) -> None:
    database = make_database(tmp_path)
    key_id = add_key(database)

    row = database.mistral_key(key_id, NOW)

    assert row is not None
    assert row.encrypted_key == "cipher-one"
    assert row.suffix == "aB7x"
    assert row.status == "ready"
    assert "api_key" not in row.__dict__


def test_expired_cooldown_returns_to_ready_atomically(tmp_path) -> None:
    database = make_database(tmp_path)
    key_id = add_key(database)
    database.update_mistral_key_state(
        key_id,
        status="cooldown",
        cooldown_until=NOW + timedelta(minutes=10),
        last_checked_at=NOW,
        last_error_type="rate_limit",
        now=NOW,
    )

    assert database.mistral_key(key_id, NOW).status == "cooldown"
    assert database.mistral_key(key_id, NOW + timedelta(minutes=11)).status == "ready"


def test_legacy_import_runs_once_even_after_delete(tmp_path) -> None:
    database = make_database(tmp_path)
    key_id = database.import_legacy_mistral_key(
        encrypted_key="cipher-legacy",
        key_hmac="hmac-legacy",
        suffix="old1",
        now=NOW,
    )
    assert key_id is not None
    assert database.delete_mistral_key(key_id)

    assert database.import_legacy_mistral_key(
        encrypted_key="cipher-legacy",
        key_hmac="hmac-legacy",
        suffix="old1",
        now=NOW,
    ) is None
    assert database.mistral_keys(NOW) == []
```

Добавить отдельные проверки UNIQUE HMAC, `disabled`, `cooldown_until`,
`last_checked_at`, `last_error_type` и физического удаления строки.

- [ ] **Step 2: Run the new test file**

Run:

```bash
pytest -q tests/test_mistral_key_database.py
```

Expected: FAIL с отсутствующими таблицами, dataclass и методами.

- [ ] **Step 3: Add the additive schema**

Добавить `MistralKeyRow` с `field(repr=False)` для секретных полей и следующие
таблицы в `Database.init()`:

```sql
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
);

CREATE TABLE IF NOT EXISTS mistral_key_store_meta (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    legacy_import_completed INTEGER NOT NULL CHECK (legacy_import_completed IN (0, 1))
);

INSERT OR IGNORE INTO mistral_key_store_meta(singleton, legacy_import_completed)
VALUES (1, 0);
```

- [ ] **Step 4: Implement narrow transactional methods**

Методы должны использовать `BEGIN IMMEDIATE` для import/add/state transition и
один общий mapper `_mistral_key_row(row)`. Перед чтением выполнять:

```python
connection.execute(
    """
    UPDATE mistral_api_keys
    SET status = 'ready', cooldown_until = NULL,
        last_error_type = '', updated_at = ?
    WHERE status = 'cooldown' AND cooldown_until <= ?
    """,
    (_iso(now), _iso(now)),
)
```

`import_legacy_mistral_key()` в одной транзакции проверяет marker, выполняет
`INSERT OR IGNORE`, затем безусловно устанавливает `legacy_import_completed=1`.
Для отсутствующего legacy key метод принимает три `None`, не вставляет строку,
но всё равно закрывает миграцию.

- [ ] **Step 5: Run database regression tests**

Run:

```bash
pytest -q tests/test_mistral_key_database.py tests/test_database.py tests/test_llm_database.py
```

Expected: PASS.

- [ ] **Step 6: Commit the isolated database change**

```bash
git add tests/test_mistral_key_database.py
git add -p database.py
git diff --cached --check
git diff --cached
git commit -m "Store encrypted Mistral API keys"
```

---

### Task 3: Cipher, migration and safe key views

**Files:**
- Create: `llm/mistral_keys.py`
- Create: `tests/test_mistral_key_manager.py`
- Modify: `llm/errors.py:1-65`

**Interfaces:**
- Produces: `MistralKeyView(id, suffix, status, cooldown_until, last_checked_at, last_error_type, is_current)` without secret fields.
- Produces: `MistralKeyCheckResult(key, success, error_type)`.
- Produces: `LLMNoAvailableKeysError` with category `no_available_keys`.
- Produces: safe `MistralKeyInputError` and `MistralKeyDuplicateError`, both derived from `LLMError`.
- Internal: `MistralKeyCipher.protect(api_key) -> ProtectedMistralKey` and `reveal(encrypted_key) -> str`.

- [ ] **Step 1: Write failing cipher and migration tests**

Начать `tests/test_mistral_key_manager.py`:

```python
import sqlite3
from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet

from config import load_settings
from database import Database
from llm.errors import LLMConfigurationError
from llm.mistral_keys import MistralKeyCipher, MistralKeyManager
from tests.test_config import VALID_ENV, write_profile


NOW = datetime(2026, 8, 9, 12, 0, tzinfo=UTC)


def test_cipher_round_trip_never_stores_plaintext(tmp_path) -> None:
    raw = "mistral-super-secret-key"
    cipher = MistralKeyCipher(Fernet.generate_key().decode())
    protected = cipher.protect(raw)

    assert cipher.reveal(protected.encrypted_key) == raw
    assert raw not in repr(protected)
    assert raw not in protected.encrypted_key
    assert protected.suffix == "-key"


def test_wrong_master_key_fails_without_exposing_ciphertext() -> None:
    first = MistralKeyCipher(Fernet.generate_key().decode())
    second = MistralKeyCipher(Fernet.generate_key().decode())
    encrypted = first.protect("mistral-super-secret-key").encrypted_key

    with pytest.raises(LLMConfigurationError) as raised:
        second.reveal(encrypted)

    assert encrypted not in str(raised.value)
    assert "MISTRAL_KEYS_MASTER_KEY" in str(raised.value)
```

Добавить тест создания `MistralKeyManager` с legacy key: открытый ключ не
обнаруживается через `SELECT * FROM mistral_api_keys`, а повторное создание
менеджера не добавляет вторую строку.

- [ ] **Step 2: Run the focused tests**

Run:

```bash
pytest -q tests/test_mistral_key_manager.py
```

Expected: FAIL, потому что модуль и классы отсутствуют.

- [ ] **Step 3: Implement protected values and safe errors**

Добавить в `llm/errors.py`:

```python
class LLMNoAvailableKeysError(LLMError):
    category = "no_available_keys"


class MistralKeyInputError(LLMError):
    category = "invalid_key"


class MistralKeyDuplicateError(LLMError):
    category = "duplicate_key"
```

В новом модуле определить immutable dataclasses. Секретные поля исключить из
`repr`:

```python
@dataclass(frozen=True)
class ProtectedMistralKey:
    encrypted_key: str = field(repr=False)
    key_hmac: str = field(repr=False)
    suffix: str


@dataclass(frozen=True)
class MistralKeyView:
    id: int
    suffix: str
    status: str
    cooldown_until: datetime | None
    last_checked_at: datetime | None
    last_error_type: str
    is_current: bool


@dataclass(frozen=True)
class MistralKeyCheckResult:
    key: MistralKeyView
    success: bool
    error_type: str
```

`MistralKeyCipher` использует `Fernet` для ciphertext и HMAC-SHA256 с
доменным префиксом `b"mistral-key-fingerprint\0"`. Invalid Fernet token
преобразуется в `LLMConfigurationError("MISTRAL_KEYS_MASTER_KEY cannot decrypt stored keys")`.

- [ ] **Step 4: Add constructor-time one-shot migration**

Конструктор `MistralKeyManager` принимает:

```python
def __init__(
    self,
    settings: LLMSettings,
    database: Database,
    *,
    adapter_factory: Callable[[str], ProviderAdapter] | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    now_factory: Callable[[], datetime] = lambda: datetime.now().astimezone(),
    notifier: Callable[[str], Awaitable[None]] | None = None,
) -> None:
```

Он создаёт cipher, защищает непустой `settings.mistral_api_key` и вызывает
`database.import_legacy_mistral_key(encrypted_key=protected.encrypted_key,
key_hmac=protected.key_hmac, suffix=protected.suffix, now=self._now())`. Для
пустого legacy key все три protected arguments равны `None`. Сеть при импорте
не используется.
Для пустого legacy key передаются `None`, чтобы marker всё равно закрылся.

- [ ] **Step 5: Run focused tests**

Run:

```bash
pytest -q tests/test_mistral_key_manager.py tests/test_mistral_key_database.py
```

Expected: PASS для cipher и migration tests.

- [ ] **Step 6: Commit new module foundation**

```bash
git add llm/mistral_keys.py tests/test_mistral_key_manager.py llm/errors.py
git diff --cached --check
git diff --cached
git commit -m "Add encrypted Mistral key vault"
```

---

### Task 4: Bound `429` retry without changing other errors

**Files:**
- Modify: `llm/managed.py:45-145`
- Modify: `tests/test_llm_managed.py:50-125`

**Interfaces:**
- Preserves: `ManagedLLMProvider` public API.
- Changes: retry limit for `LLMRateLimitError` is `min(max_retries, 1)`; other retryable errors keep `max_retries`.

- [ ] **Step 1: Write the failing retry-cap tests**

Добавить:

```python
def test_rate_limit_never_retries_more_than_once(tmp_path: Path) -> None:
    provider, adapter, _ = managed(
        tmp_path,
        [LLMRateLimitError(), LLMRateLimitError(), response("must not run")],
        max_retries=5,
    )

    with pytest.raises(LLMRateLimitError):
        asyncio.run(provider.generate_text(request()))

    assert len(adapter.requests) == 2


def test_zero_retries_disables_rate_limit_retry(tmp_path: Path) -> None:
    provider, adapter, _ = managed(
        tmp_path, [LLMRateLimitError(), response("must not run")], max_retries=0
    )

    with pytest.raises(LLMRateLimitError):
        asyncio.run(provider.generate_text(request()))

    assert len(adapter.requests) == 1
```

- [ ] **Step 2: Verify the first test fails**

Run:

```bash
pytest -q tests/test_llm_managed.py -k "rate_limit"
```

Expected: FAIL because `max_retries=5` currently permits more than one retry.

- [ ] **Step 3: Implement the per-error retry bound**

В error branch вычислять:

```python
retry_limit = (
    min(self.max_retries, 1)
    if isinstance(exc, LLMRateLimitError)
    else self.max_retries
)
if not exc.retryable or attempt >= retry_limit or invalid_responses > 1:
    raise
```

Оставить существующие задержки и reservation logic без изменений.

- [ ] **Step 4: Run managed-provider tests**

Run:

```bash
pytest -q tests/test_llm_managed.py
```

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add llm/managed.py tests/test_llm_managed.py
git diff --cached --check
git diff --cached
git commit -m "Bound Mistral rate limit retries"
```

---

### Task 5: Runtime rotation, health checks and notification latch

**Files:**
- Modify: `llm/mistral_keys.py`
- Modify: `tests/test_mistral_key_manager.py`

**Interfaces:**
- Produces: full `LLMProvider` methods `generate_text`, `generate_structured`, `close`.
- Produces: `list_keys() -> tuple[MistralKeyView, ...]`.
- Produces: async `add_key(raw: str) -> MistralKeyView`.
- Produces: async `check_key(id: int) -> MistralKeyCheckResult | None` and `check_all() -> tuple[MistralKeyCheckResult, ...]`.
- Produces: async `delete_key(id: int) -> bool`.
- Produces: `set_notifier(notifier)`.

- [ ] **Step 1: Add a deterministic adapter harness**

В test file добавить factory, которая сохраняет все созданные `FakeProvider` и
выдаёт очередь результатов по открытому ключу:

```python
class AdapterFactory:
    def __init__(self, outcomes: dict[str, list[LLMResponse | Exception]]):
        self.outcomes = {key: iter(values) for key, values in outcomes.items()}
        self.adapters: dict[str, list[FakeProvider]] = {}

    def __call__(self, api_key: str) -> FakeProvider:
        adapter = FakeProvider(self.outcomes[api_key])
        self.adapters.setdefault(api_key, []).append(adapter)
        return adapter
```

Test helper создаёт settings с generated master key, temporary database и
protected rows через public cipher/database APIs. Все sleeps записываются в
список и не ожидают реальное время:

```python
def request() -> LLMRequest:
    return LLMRequest(
        system_instructions="Return a short answer.",
        user_content="Test request.",
        model="mistral-small-latest",
        temperature=0,
        max_output_tokens=8,
        timeout_seconds=10,
        operation="vacancy_analysis",
    )


def response(text: str) -> LLMResponse:
    return LLMResponse(text=text, provider="mistral", model="mistral-small-latest")


def make_manager(tmp_path, outcomes, *, keys):
    master_key = Fernet.generate_key().decode()
    settings = load_settings(
        profile_path=write_profile(tmp_path),
        environ={
            **VALID_ENV,
            "LLM_PROVIDER": "mistral",
            "LLM_MODEL": "mistral-small-latest",
            "MISTRAL_KEYS_MASTER_KEY": master_key,
        },
    )
    database = Database(tmp_path / "agent.db")
    database.init()
    cipher = MistralKeyCipher(master_key)
    for raw_key in keys:
        protected = cipher.protect(raw_key)
        assert database.add_mistral_key(
            encrypted_key=protected.encrypted_key,
            key_hmac=protected.key_hmac,
            suffix=protected.suffix,
            now=NOW,
        ) is not None
    factory = AdapterFactory(outcomes)

    async def no_sleep(_seconds: float) -> None:
        return None

    manager = MistralKeyManager(
        settings.llm,
        database,
        adapter_factory=factory,
        sleep=no_sleep,
        now_factory=lambda: NOW,
    )
    return manager, factory, database
```

- [ ] **Step 2: Write failing rotation tests**

Проверить отдельными тестами:

```python
def test_auth_error_disables_key_and_replays_on_next_key(tmp_path) -> None:
    manager, factory, database = make_manager(
        tmp_path,
        {
            "first-mistral-key": [LLMAuthenticationError()],
            "second-mistral-key": [response("ok")],
        },
        keys=("first-mistral-key", "second-mistral-key"),
    )

    result = asyncio.run(manager.generate_text(request()))

    assert result.text == "ok"
    assert database.mistral_keys(NOW)[0].status == "disabled"
    assert manager.list_keys()[1].is_current is True
    assert database.llm_requests_today(NOW) == 2


def test_second_rate_limit_cools_key_and_rotates(tmp_path) -> None:
    manager, _, database = make_manager(
        tmp_path,
        {
            "first-mistral-key": [LLMRateLimitError(), LLMRateLimitError()],
            "second-mistral-key": [response("ok")],
        },
        keys=("first-mistral-key", "second-mistral-key"),
    )

    assert asyncio.run(manager.generate_text(request())).text == "ok"
    first = database.mistral_keys(NOW)[0]
    assert first.status == "cooldown"
    assert datetime.fromisoformat(first.cooldown_until) == NOW + timedelta(hours=1)
    assert database.llm_requests_today(NOW) == 3
```

Также проверить: `403`, valid `Retry-After`, expired cooldown, timeout/`5xx`/invalid
без ротации, local daily limit без ротации, structured request replay и закрытие
заменённого adapter. Отдельный второй запрос после успешного переключения должен
снова использовать тот же current key, а не возвращаться к минимальному `id`.

- [ ] **Step 3: Write failing admin and notification tests**

Добавить проверки:

- `add_key()` отклоняет длину вне `16..512`, whitespace и дубликат до сети;
- успешный add выполняет health request `operation="mistral_key_healthcheck"` с
  `max_output_tokens <= 8`, затем сохраняет ключ;
- failed add не сохраняет ключ;
- successful manual check возвращает disabled/cooldown key в `ready`;
- `401/403` check оставляет `disabled`, `429` задаёт cooldown, transient error не
  отключает ранее ready key;
- `check_all()` идёт последовательно;
- delete current closes it and clears current id;
- delete current во время delayed request ждёт общий lock и закрывает provider
  только после завершения сетевого вызова;
- ошибка `close()` логируется без ключа и не возвращает уже отключённую строку в
  `ready`;
- empty pool raises `LLMNoAvailableKeysError` and notifier вызывается один раз;
- successful add/check и истёкший cooldown сбрасывают latch.
- caplog и raw SQLite dump не содержат ни одного открытого test key, ciphertext
  или HMAC.

- [ ] **Step 4: Run manager tests and confirm failures**

Run:

```bash
pytest -q tests/test_mistral_key_manager.py
```

Expected: FAIL на отсутствующих public methods и rotation behavior.

- [ ] **Step 5: Implement one locked execution path**

`MistralKeyManager` хранит один `asyncio.Lock`, `_current_id`,
`_current_provider` и `_unavailable_notified`. Оба generate methods вызывают
один generic `_execute(operation)`.

Алгоритм `_execute`:

```python
async with self._lock:
    attempted: set[int] = set()
    while True:
        key = self._select_key(excluding=attempted)
        if key is None:
            await self._notify_unavailable_once()
            raise LLMNoAvailableKeysError()
        attempted.add(key.id)
        provider = await self._activate(key)
        try:
            result = await operation(provider)
        except (LLMAuthenticationError, LLMPermissionError) as exc:
            await self._disable_current(key, exc.category)
            continue
        except LLMRateLimitError as exc:
            await self._cooldown_current(key, exc)
            continue
        self._unavailable_notified = False
        return result
```

Не ловить другие `LLMError`: они выходят наружу без смены ключа.
`_select_key()` сначала возвращает сохранённый `_current_id`, если он всё ещё
`ready`, и только затем минимальный `id` из остальных ready rows. Это сохраняет
один рабочий ключ между запросами.

- [ ] **Step 6: Implement health check and admin methods**

Health request должен быть одним общим helper:

```python
return LLMRequest(
    system_instructions="Return only OK.",
    user_content="Reply OK.",
    model=self.settings.model,
    temperature=0,
    max_output_tokens=min(self.settings.max_output_tokens, 8),
    timeout_seconds=self.settings.timeout_seconds,
    operation="mistral_key_healthcheck",
)
```

Для проверки создавать временный `ManagedLLMProvider` с `max_retries=0`, чтобы
ручная проверка была ровно одним сетевым вызовом. Всегда закрывать temporary
provider в `finally`. Только успешный add вызывает `database.add_mistral_key`.

Cooldown вычислять из положительного конечного `retry_after_seconds`; иначе
`now + timedelta(hours=1)`. Notifier errors логировать безопасно и не заменять
`LLMNoAvailableKeysError`.

- [ ] **Step 7: Run focused manager and quota tests**

Run:

```bash
pytest -q tests/test_mistral_key_manager.py tests/test_llm_managed.py tests/test_llm_database.py
```

Expected: PASS.

- [ ] **Step 8: Commit**

```bash
git add llm/mistral_keys.py tests/test_mistral_key_manager.py
git diff --cached --check
git diff --cached
git commit -m "Rotate failing Mistral API keys"
```

---

### Task 6: Factory, CLI and application wiring

**Files:**
- Modify: `llm/factory.py:1-29`
- Modify: `main.py:23-28,505-545`
- Modify: `tg_bot.py:72-100`
- Modify: `tests/test_llm_factory.py:1-70`
- Modify: `tests/test_main.py`
- Modify: `tests/test_llm_cli.py`

**Interfaces:**
- `create_llm_provider(settings, database) -> LLMProvider`.
- For Mistral returns `MistralKeyManager`; for other providers returns existing `ManagedLLMProvider`.
- `TelegramService(..., mistral_keys: MistralKeyManager | None = None)` is consumed in Task 7.

- [ ] **Step 1: Update factory tests first**

Заменить Mistral expectation:

```python
def test_factory_builds_mistral_key_manager(tmp_path: Path) -> None:
    settings = configured(
        tmp_path,
        LLM_PROVIDER="mistral",
        LLM_MODEL="mistral-small-latest",
        MISTRAL_KEYS_MASTER_KEY=Fernet.generate_key().decode(),
    )
    database = Database(tmp_path / "agent.db")
    database.init()

    provider = create_llm_provider(settings, database)

    assert isinstance(provider, MistralKeyManager)
    assert provider.list_keys() == ()
```

Сохранить существующие проверки, что Ollama и OpenAI-compatible получают ровно
один adapter и не имеют fallback list.

- [ ] **Step 2: Add application wiring tests**

В `tests/test_main.py` через fake factory вернуть fake Mistral manager и
проверить, что один экземпляр передан анализатору и Telegram service, а notifier
назначен на `telegram.notify`. Browser и HH fakes не должны выполнять реальные
действия.

В `tests/test_llm_cli.py` проверить два случая:

- valid master key + empty pool: exit `1`, `error_type=no_available_keys`, без traceback;
- legacy `MISTRAL_API_KEY` + valid master key + fake adapter: `--check-llm` использует импортированный ключ.

- [ ] **Step 3: Run tests and confirm factory mismatch**

Run:

```bash
pytest -q tests/test_llm_factory.py tests/test_llm_cli.py tests/test_main.py
```

Expected: FAIL, потому что factory ещё создаёт один `MistralProvider` и main не
передаёт manager.

- [ ] **Step 4: Implement minimal wiring**

В `llm/factory.py`:

```python
if config.provider == "mistral":
    return MistralKeyManager(config, database)
```

Остальные branches продолжают создавать adapter и один `ManagedLLMProvider`.
Return annotation изменить на `LLMProvider`.

В `main.run()` определить manager без нового bundle type:

```python
llm_provider = create_llm_provider(settings, database)
mistral_keys = (
    llm_provider if isinstance(llm_provider, MistralKeyManager) else None
)
```

Передать `mistral_keys` в `TelegramService`, затем вызвать
`mistral_keys.set_notifier(telegram.notify)`. Порядок shutdown оставить прежним:
Telegram останавливается перед `llm_provider.close()`.

На этом же шаге добавить в `TelegramService.__init__` только совместимый
optional parameter и поле; UI появится в Task 7:

```python
def __init__(
    self,
    settings: Settings,
    database: Database,
    approval_service: ApprovalService,
    control: AgentControl,
    *,
    mistral_keys: MistralKeyManager | None = None,
    bot: Any | None = None,
    dispatcher: Dispatcher | None = None,
    now_factory: Callable[[], datetime] | None = None,
    validate_cover_letter: Callable[[str], str],
    rewrite_cover_letter: Callable[[str, str, str, str], Awaitable[str]],
):
    self.mistral_keys = mistral_keys
```

- [ ] **Step 5: Run wiring tests**

Run:

```bash
pytest -q tests/test_llm_factory.py tests/test_llm_cli.py tests/test_main.py
```

Expected: PASS.

- [ ] **Step 6: Commit only new hunks**

```bash
git add llm/factory.py tests/test_llm_factory.py tests/test_llm_cli.py
git add -p main.py tg_bot.py tests/test_main.py
git diff --cached --check
git diff --cached
git commit -m "Wire Mistral key rotation into the app"
```

---

### Task 7: Private Telegram key-management menu

**Files:**
- Modify: `tg_bot.py:1-110,190-235,225-475,540-590,785-815`
- Create: `tests/test_mistral_key_telegram.py`

**Interfaces:**
- Consumes: `MistralKeyManager` admin methods from Task 5.
- Adds: `/mistral_keys` and callbacks `mk:add`, `mk:list`, `mk:check:<id>`, `mk:delete:<id>`, `mk:confirm:<id>`.
- Adds: one expiring `MistralKeyInputSession` mutually exclusive with CAPTCHA and cover-letter edit sessions.

- [ ] **Step 1: Build Telegram-specific fakes and authorization tests**

Создать standalone test file с `FakeMistralKeys`, `FakeMessage`, `FakeCallback`
и `FakeBot`. Fake manager хранит calls, возвращает only `MistralKeyView` и
никогда не содержит реального ключа в repr.

Добавить проверки:

```python
def test_foreign_user_cannot_open_or_mutate_mistral_keys(tmp_path) -> None:
    telegram, keys = service(tmp_path)
    message = FakeMessage("/mistral_keys", user_id=99)

    asyncio.run(telegram._command_handler(message))

    assert message.answers == [{"text": "This bot is private."}]
    assert keys.calls == []


def test_list_masks_keys_and_uses_only_numeric_callback_ids(tmp_path) -> None:
    telegram, _ = service(tmp_path, views=(key_view(1, "aB7x", current=True),))
    message = FakeMessage("/mistral_keys")

    asyncio.run(telegram._command_handler(message))

    rendered = repr(message.answers)
    assert "····aB7x" in rendered
    assert "mk:check:1" in rendered
    assert "mk:delete:1" in rendered
    assert "mistral-super-secret" not in rendered
```

- [ ] **Step 2: Write failing add-session tests**

Проверить:

- `mk:add` отклоняется при active CAPTCHA или edit session;
- после `mk:add` следующий text message сначала вызывает `message.delete()`;
- delete success вызывает `manager.add_key(raw)` и очищает session;
- `TelegramAPIError` при delete не вызывает `add_key` и даёт безопасный ответ;
- `/cancel` очищает key session;
- key session expiry не использует отправленный текст;
- request CAPTCHA отменяет активную key-input session;
- ни один ответ, callback, log record и fake call repr не содержит raw key.

- [ ] **Step 3: Write failing check/delete callback tests**

Проверить per-key check, sequential check-all, safe error category, delete preview,
confirm delete, missing numeric id, callback length `>64`, unavailable manager и
ошибку Telegram edit после успешной DB mutation.

- [ ] **Step 4: Run the new Telegram tests**

Run:

```bash
pytest -q tests/test_mistral_key_telegram.py
```

Expected: FAIL, потому что command, callbacks и input session отсутствуют.

- [ ] **Step 5: Add the command and safe rendering**

Зарегистрировать `mistral_keys`. Поскольку список и keyboard асинхронны,
обрабатывать эту команду отдельно в `_command_handler`, после authorization и
до вызова sync `command()`.

Формат строки:

```python
marker = "✅ текущий" if key.is_current else {
    "ready": "✅ рабочий",
    "cooldown": f"⏸ до {key.cooldown_until.astimezone():%H:%M}",
    "disabled": "❌ отключён",
}[key.status]
line = f"{key.id}. {marker} ····{key.suffix}"
```

В callback data передавать только fixed prefix, action и decimal id.

- [ ] **Step 6: Route `mk` callbacks before vacancy callbacks**

Сохранить общий 64-byte guard. После него направлять `parts[0] == "mk"` в
`_mistral_key_callback`; все существующие vacancy actions остаются в прежнем
parser. Delete всегда двухшаговый: `mk:delete:<id>` показывает подтверждение,
`mk:confirm:<id>` вызывает manager.

- [ ] **Step 7: Implement secret input deletion-first**

Добавить `MistralKeyInputSession(expires_at)` и хранить только время, не raw key.
В `_text_handler` порядок остаётся безопасным: CAPTCHA, key-input, manual edit.
Для key-input:

```python
raw_key = text.strip()
try:
    await message.delete()
except TelegramAPIError:
    self._mistral_key_input = None
    await message.answer(
        "Не удалось удалить сообщение. Удалите его вручную и повторите добавление."
    )
    return

self._mistral_key_input = None
try:
    result = await self.mistral_keys.add_key(raw_key)
except LLMError as exc:
    await message.answer(f"Ключ не добавлен: {exc.category}.")
    return
await message.answer(f"Ключ {result.id} ····{result.suffix} добавлен.")
```

Не логировать exception text. Локальную переменную не сохранять в session или
объекте Telegram service.

- [ ] **Step 8: Run Telegram and existing bot tests**

Run:

```bash
pytest -q tests/test_mistral_key_telegram.py tests/test_tg_bot.py
```

Expected: PASS.

- [ ] **Step 9: Commit only menu hunks**

```bash
git add tests/test_mistral_key_telegram.py
git add -p tg_bot.py
git diff --cached --check
git diff --cached
git commit -m "Manage Mistral keys in Telegram"
```

---

### Task 8: Documentation, security regression and full verification

**Files:**
- Modify: `.env.example`
- Modify: `README.md:150-210`
- Modify: `SETUP_CHECKLIST.md:85-110,185-205`
- Verify: all project files and tests

**Interfaces:**
- Documents: master-key generation, one-time import, `/mistral_keys`, masked list, health-check cost and legacy-key removal.
- Preserves: `APP_MODE=dry_run` default and all real-apply safeguards.

- [ ] **Step 1: Update safe configuration examples**

В `.env.example` оставить пустые placeholders:

```ini
LLM_PROVIDER=mistral
LLM_MODEL=mistral-small-latest
MISTRAL_KEYS_MASTER_KEY=
MISTRAL_API_KEY=
```

Пояснить рядом, что `MISTRAL_API_KEY` нужен только при первом обновлении и после
подтверждённого импорта удаляется.

- [ ] **Step 2: Document setup and operator flow in Russian**

Добавить команды:

```bash
python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
python3 main.py --check-config
```

Описать порядок:

1. сохранить generated value как `MISTRAL_KEYS_MASTER_KEY`;
2. для обновления оставить старый `MISTRAL_API_KEY` на первый запуск;
3. открыть `/mistral_keys`, увидеть masked imported key и выполнить проверку;
4. удалить `MISTRAL_API_KEY` из `.env`, не меняя master key;
5. добавлять, проверять и удалять остальные ключи только через private bot.

Отдельно предупредить: ручная проверка делает минимальный реальный запрос и
расходует одну локальную дневную квоту; потеря master key делает сохранённые
ключи нерасшифровываемыми.

- [ ] **Step 3: Run secret-leak regression searches**

Run:

```bash
rg -n "mistral-super-secret|secret-user-content-sentinel|secret-response-sentinel" agent.db agent.log . 2>/dev/null
```

Expected: test sentinels встречаются только в test source/assertions; реальных
ключей, database dump или log output нет.

- [ ] **Step 4: Run focused security and provider suite**

Run:

```bash
pytest -q tests/test_mistral_key_database.py tests/test_mistral_key_manager.py tests/test_mistral_key_telegram.py tests/test_llm_mistral.py tests/test_llm_managed.py tests/test_llm_factory.py tests/test_llm_config.py tests/test_llm_cli.py
```

Expected: PASS.

- [ ] **Step 5: Run the full suite**

Run:

```bash
pytest -q
```

Expected: all tests PASS, no real network call.

- [ ] **Step 6: Run configuration and syntax checks**

Сгенерировать только временный test master key, использовать test profile и
локальную temporary SQLite; не подставлять реальные API keys.

Run:

```bash
python3 -m compileall -q .
env TG_BOT_TOKEN=test-token TG_USER_ID=42 LLM_PROVIDER=mistral LLM_MODEL=mistral-small-latest MISTRAL_KEYS_MASTER_KEY=dGVzdC1tYXN0ZXIta2V5LW1hdGVyaWFsLTMyYnl0ZXM= python3 main.py --check-config --profile profile.example.yaml
git diff --check
```

Expected: compile and diff checks PASS; `--check-config` PASS при заполненных
обязательных test environment variables и не запускает browser, Telegram или
Mistral.

- [ ] **Step 7: Review final scope and staged content**

Run:

```bash
git status --short
git diff --stat
git diff -- . ':!docs/superpowers/specs/2026-08-09-mistral-api-key-rotation-design.md'
```

Проверить, что feature diff не меняет browser backends, HH selectors,
`approval.py` или physical-send guards и не поглощает пользовательские
незакоммиченные изменения.

- [ ] **Step 8: Commit documentation hunks**

```bash
git add -p .env.example README.md SETUP_CHECKLIST.md
git diff --cached --check
git diff --cached
git commit -m "Document Mistral key rotation"
```

---

## Completion Criteria

- Несколько ключей добавляются, показываются masked, проверяются и удаляются
  только владельцем Telegram-бота.
- SQLite не содержит открытых API-ключей; неверный master key не повреждает
  данные и не раскрывает секреты.
- Один текущий ключ сохраняется до `401/403` или повторного `429`.
- Исходный LLM-запрос продолжается на следующем ключе и каждый сетевой вызов
  учитывается в дневной квоте.
- Полный отказ пула не включает другой провайдер и создаёт одно уведомление.
- Existing Ollama, OpenAI-compatible, vacancy, approval and browser tests pass.
- Full `pytest -q`, `compileall` и `git diff --check` pass.
