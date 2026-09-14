# Переключение удалённых LLM-провайдеров — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Добавить подтверждаемое через Telegram переключение текущей сессии с Mistral на Groq, OpenRouter или OpenCode Zen с повтором исходного запроса.

**Architecture:** Новый `SessionLLMRouter` реализует существующий `LLMProvider`, хранит активный провайдер только в памяти и переиспользует `MistralKeyManager`, `ManagedLLMProvider` и `OpenAICompatibleProvider`. Telegram владеет единственным ожидающим подтверждением, а `main.py` запускает polling до начальной проверки Mistral и не начинает поиск без готового провайдера.

**Tech Stack:** Python 3.13+, asyncio, aiohttp, aiogram 3.30.0, Pydantic, SQLite, pytest.

**Spec:** `docs/superpowers/specs/2026-09-13-llm-provider-fallback-design.md`

## Global Constraints

- Каждая новая сессия процесса сначала проверяет все Mistral-ключи, включая `disabled`.
- Порядок fallback фиксирован: Mistral → Groq → OpenRouter → OpenCode Zen.
- Пустой API-ключ исключает резервный провайдер из сессии.
- Каждое переключение требует отдельного подтверждения владельца `TG_USER_ID`.
- Подтверждённый провайдер сначала проходит health check, затем получает тот же исходный запрос.
- `LLM_MAX_REQUESTS_PER_DAY` общий для всех провайдеров и никогда не запускает fallback.
- API-ключи читаются только из `.env`, не сохраняются в SQLite и не попадают в Telegram или логи.
- Base URL резервных провайдеров фиксированы в коде и используют HTTPS.
- Не добавлять зависимости, миграцию БД, локальные LLM, браузерные изменения или автоматический fallback.
- Сохранять прямой режим `LLM_PROVIDER=openai_compatible`; сессионный роутер создаётся только для `LLM_PROVIDER=mistral`.
- В рабочем дереве уже есть пользовательские изменения. Не использовать blanket `git add`; перед каждым коммитом проверять `git diff --cached`.

## File Map

- Create: `llm/session.py` — состояние текущей сессии, начальная проверка, подтверждаемое переключение и повтор запроса.
- Create: `tests/test_llm_session.py` — изолированные сценарии роутера без сети.
- Modify: `config.py` — шесть переменных ключей и моделей резервных провайдеров.
- Modify: `llm/errors.py` — отдельная безопасная категория ответа `400` для недоступной модели.
- Modify: `llm/providers/openai_compatible.py` — имя конкретного удалённого провайдера.
- Modify: `llm/factory.py` — фиксированная цепочка настроенных провайдеров.
- Modify: `tg_bot.py` — одна ожидающая сессия подтверждения и callback `llm:*`.
- Modify: `main.py` — подключение Telegram callback к роутеру и startup gate перед поиском.
- Modify: `tests/test_llm_config.py`, `tests/test_llm_http_providers.py`, `tests/test_llm_factory.py`, `tests/test_tg_bot.py`, `tests/test_main.py` — обновление контрактов.
- Modify: `.env.example`, `README.md`, `SETUP_CHECKLIST.md` — настройка и эксплуатационные ограничения.

---

### Task 1: Конфигурация и безопасные имена провайдеров

**Files:**
- Modify: `config.py:64-81,238-275,376-396`
- Modify: `llm/errors.py:39-84`
- Modify: `llm/providers/openai_compatible.py:19-35`
- Modify: `tests/test_llm_config.py`
- Modify: `tests/test_llm_http_providers.py`

**Interfaces:**
- Produces: `LLMSettings.groq_api_key`, `groq_model`, `openrouter_api_key`, `openrouter_model`, `opencode_api_key`, `opencode_model`.
- Produces: `LLMModelUnavailableError(category="model_unavailable")` для HTTP `400`.
- Produces: `OpenAICompatibleProvider(..., name: str = "openai_compatible")`.

- [ ] **Step 1: Write failing configuration and adapter tests**

Добавить проверки:

```python
def test_optional_fallbacks_have_documented_default_models(tmp_path: Path) -> None:
    settings = load(tmp_path, **mistral_env())

    assert settings.llm.groq_api_key == ""
    assert settings.llm.groq_model == "openai/gpt-oss-120b"
    assert settings.llm.openrouter_model == "openrouter/free"
    assert settings.llm.opencode_model == "mimo-v2.5-free"


@pytest.mark.parametrize(
    ("key_name", "model_name"),
    [
        ("GROQ_API_KEY", "GROQ_MODEL"),
        ("OPENROUTER_API_KEY", "OPENROUTER_MODEL"),
        ("OPENCODE_API_KEY", "OPENCODE_MODEL"),
    ],
)
def test_configured_fallback_requires_model(
    tmp_path: Path, key_name: str, model_name: str
) -> None:
    with pytest.raises(ConfigError, match=model_name):
        load(tmp_path, **mistral_env(**{key_name: "secret", model_name: ""}))


def test_openai_compatible_adapter_reports_concrete_provider_name() -> None:
    session = FakeSession(
        [FakeResponse(data={"choices": [{"message": {"content": "OK"}}]})]
    )
    provider = OpenAICompatibleProvider(
        "https://api.groq.com/openai/v1",
        "secret",
        json_mode=False,
        name="groq",
        session=session,
    )

    result = asyncio.run(provider.complete(request()))

    assert result.provider == "groq"


def test_http_400_means_model_unavailable() -> None:
    assert isinstance(error_for_http_status(400), LLMModelUnavailableError)
```

- [ ] **Step 2: Run focused tests and verify failure**

Run:

```bash
pytest -q tests/test_llm_config.py tests/test_llm_http_providers.py
```

Expected: FAIL because the six settings, named adapter and model error do not exist.

- [ ] **Step 3: Implement the minimal configuration and error mapping**

Добавить поля в `LLMSettings`, читать значения с этими defaults и проверять
непустую модель только при непустом соответствующем ключе:

```python
groq_api_key = values.get("GROQ_API_KEY", "").strip()
groq_model = values.get("GROQ_MODEL", "openai/gpt-oss-120b").strip()
openrouter_api_key = values.get("OPENROUTER_API_KEY", "").strip()
openrouter_model = values.get("OPENROUTER_MODEL", "openrouter/free").strip()
opencode_api_key = values.get("OPENCODE_API_KEY", "").strip()
opencode_model = values.get("OPENCODE_MODEL", "mimo-v2.5-free").strip()

for key, model, model_name in (
    (groq_api_key, groq_model, "GROQ_MODEL"),
    (openrouter_api_key, openrouter_model, "OPENROUTER_MODEL"),
    (opencode_api_key, opencode_model, "OPENCODE_MODEL"),
):
    if key and not model:
        errors.append(f"{model_name} is required when its API key is configured")
```

Добавить отдельную ошибку и mapping:

```python
class LLMModelUnavailableError(LLMError):
    category = "model_unavailable"


if status == 400:
    return LLMModelUnavailableError()
```

Сделать имя адаптера экземплярным:

```python
def __init__(self, base_url: str, api_key: str, *, json_mode: bool, name: str = "openai_compatible", session: Any = None):
    self.name = name
```

- [ ] **Step 4: Run focused tests**

Run:

```bash
pytest -q tests/test_llm_config.py tests/test_llm_http_providers.py tests/test_llm_mistral.py tests/test_llm_types.py
```

Expected: PASS.

- [ ] **Step 5: Commit only Task 1 hunks**

```bash
git add -p config.py llm/errors.py llm/providers/openai_compatible.py tests/test_llm_config.py tests/test_llm_http_providers.py tests/test_llm_mistral.py tests/test_llm_types.py
git diff --cached --check
git commit -m "feat: configure remote LLM fallbacks"
```

---

### Task 2: Сессионный роутер и фабрика фиксированной цепочки

**Files:**
- Create: `llm/session.py`
- Create: `tests/test_llm_session.py`
- Modify: `llm/factory.py:1-35`
- Modify: `tests/test_llm_factory.py`

**Interfaces:**
- Consumes: существующие `LLMProvider`, `LLMRequest`, `MistralKeyManager.check_all()` и `ManagedLLMProvider`.
- Produces: `SessionLLMRouter(mistral, primary_model, fallbacks)`.
- Produces: `set_telegram_handlers(notify, confirm)` где `confirm(current_provider, next_provider, error_type) -> Awaitable[bool]`.
- Produces: `start_session() -> Awaitable[bool]`, `mistral_keys`, `name`, `generate_text`, `generate_structured`, `close`.
- Factory fallback item: `(provider_name: str, model: str, provider: LLMProvider)`.

- [ ] **Step 1: Write failing router tests with fake providers**

Создать `tests/test_llm_session.py` с самодостаточными fakes:

```python
from dataclasses import dataclass, replace

from pydantic import BaseModel


@dataclass(frozen=True)
class CheckResult:
    success: bool
    error_type: str = ""


class FakeLLM:
    def __init__(self, name: str, outcomes=(), checks=()):
        self.name = name
        self.outcomes = iter(outcomes)
        self.checks = tuple(checks)
        self.check_all_calls = 0
        self.requests = []
        self.response_models = []
        self.close_calls = 0

    async def check_all(self):
        self.check_all_calls += 1
        return self.checks

    async def generate_text(self, request):
        self.requests.append(request)
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def generate_structured(self, request, response_model):
        self.requests.append(request)
        self.response_models.append(response_model)
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def close(self):
        self.close_calls += 1


class AsyncRecorder:
    def __init__(self, decisions=()):
        self.values = []
        self.decisions = iter(decisions)

    async def notify(self, value):
        self.values.append(value)

    async def confirm(self, current_provider, next_provider, error_type):
        self.values.append((current_provider, next_provider, error_type))
        return next(self.decisions)


def request(model="mistral-large-latest", operation="healthcheck"):
    return LLMRequest("Return only OK.", "Reply OK.", model, 0, 8, 30, operation)


def response(provider, model, text="OK"):
    return LLMResponse(text=text, provider=provider, model=model)


def test_start_rechecks_disabled_mistral_and_uses_recovered_key() -> None:
    mistral = FakeLLM(
        "mistral",
        checks=(CheckResult(success=True),),
    )
    router = SessionLLMRouter(mistral, "mistral-large-latest", ())
    telegram = AsyncRecorder()
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    assert asyncio.run(router.start_session()) is True
    assert mistral.check_all_calls == 1
    assert telegram.values == ["✅ Mistral работает. Сессия запущена."]


def test_confirmed_fallback_retries_the_same_request_with_fallback_model() -> None:
    original = request(model="mistral-large-latest", operation="vacancy_analysis")
    mistral = FakeLLM("mistral", outcomes=(LLMNoAvailableKeysError(),))
    groq = FakeLLM(
        "groq",
        outcomes=(
            response("groq", "openai/gpt-oss-120b"),
            response("groq", "openai/gpt-oss-120b", "answer"),
        ),
    )
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (("groq", "openai/gpt-oss-120b", groq),),
    )
    telegram = AsyncRecorder(decisions=(True,))
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    result = asyncio.run(router.generate_text(original))

    assert result.provider == "groq"
    assert groq.requests[-1] == replace(original, model="openai/gpt-oss-120b")
    assert telegram.values == [("mistral", "groq", "no_available_keys")]


def test_daily_limit_never_requests_fallback_confirmation() -> None:
    mistral = FakeLLM("mistral", outcomes=(LLMDailyLimitError(),))
    groq = FakeLLM("groq")
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (("groq", "openai/gpt-oss-120b", groq),),
    )
    telegram = AsyncRecorder(decisions=(True,))
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    with pytest.raises(LLMDailyLimitError):
        asyncio.run(router.generate_text(request()))

    assert telegram.values == []


def test_failed_healthcheck_requires_confirmation_for_the_next_provider() -> None:
    mistral = FakeLLM("mistral", outcomes=(LLMTimeoutError(),))
    groq = FakeLLM("groq", outcomes=(LLMRateLimitError(),))
    openrouter = FakeLLM(
        "openrouter",
        outcomes=(
            response("openrouter", "openrouter/free"),
            response("openrouter", "openrouter/free", "answer"),
        ),
    )
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (
            ("groq", "openai/gpt-oss-120b", groq),
            ("openrouter", "openrouter/free", openrouter),
        ),
    )
    telegram = AsyncRecorder(decisions=(True, True))
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    result = asyncio.run(router.generate_text(request()))

    assert result.provider == "openrouter"
    assert telegram.values == [
        ("mistral", "groq", "timeout"),
        ("groq", "openrouter", "rate_limit"),
    ]


def test_decline_keeps_original_error_and_close_is_idempotent() -> None:
    error = LLMModelUnavailableError()
    mistral = FakeLLM("mistral", outcomes=(error,))
    groq = FakeLLM("groq")
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (("groq", "openai/gpt-oss-120b", groq),),
    )
    telegram = AsyncRecorder(decisions=(False,))
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    with pytest.raises(LLMModelUnavailableError) as raised:
        asyncio.run(router.generate_text(request()))
    asyncio.run(router.close())
    asyncio.run(router.close())

    assert raised.value is error
    assert mistral.close_calls == 1
    assert groq.close_calls == 1


class StructuredValue(BaseModel):
    ok: bool


def test_structured_retry_preserves_schema_type_and_replaces_only_model() -> None:
    original = request(operation="vacancy_analysis")
    mistral = FakeLLM("mistral", outcomes=(LLMInvalidResponseError(),))
    parsed = StructuredValue(ok=True)
    groq = FakeLLM(
        "groq",
        outcomes=(
            response("groq", "openai/gpt-oss-120b"),
            (response("groq", "openai/gpt-oss-120b", '{"ok":true}'), parsed),
        ),
    )
    router = SessionLLMRouter(
        mistral,
        "mistral-large-latest",
        (("groq", "openai/gpt-oss-120b", groq),),
    )
    telegram = AsyncRecorder(decisions=(True,))
    router.set_telegram_handlers(telegram.notify, telegram.confirm)

    _, result = asyncio.run(router.generate_structured(original, StructuredValue))

    assert result == parsed
    assert groq.response_models == [StructuredValue]
    assert groq.requests[-1] == replace(original, model="openai/gpt-oss-120b")


def test_start_failure_checks_fallback_and_daily_limit_does_not() -> None:
    async def scenario(check):
        mistral = FakeLLM("mistral", checks=(check,))
        groq = FakeLLM(
            "groq", outcomes=(response("groq", "openai/gpt-oss-120b"),)
        )
        router = SessionLLMRouter(
            mistral,
            "mistral-large-latest",
            (("groq", "openai/gpt-oss-120b", groq),),
        )
        telegram = AsyncRecorder(decisions=(True,))
        router.set_telegram_handlers(telegram.notify, telegram.confirm)
        return await router.start_session(), router, telegram

    ready, router, telegram = asyncio.run(
        scenario(CheckResult(False, "permission"))
    )
    assert ready is True
    assert router.name == "groq"
    assert telegram.values == [("mistral", "groq", "permission")]

    ready, _, telegram = asyncio.run(
        scenario(CheckResult(False, "daily_limit"))
    )
    assert ready is False
    assert telegram.values == []
```

В `tests/test_llm_factory.py` отдельным тестом передать ключ только OpenRouter и
отклонить предложение до сетевого health check. Наблюдаемое имя предложения
доказывает, что ненастроенные Groq и OpenCode пропущены:

```python
provider = create_llm_provider(settings, database)
confirmations = []

async def notify(_text):
    return None

async def decline(current, target, error_type):
    confirmations.append((current, target, error_type))
    return False

provider.set_telegram_handlers(notify, decline)

assert isinstance(provider, SessionLLMRouter)
with pytest.raises(LLMNoAvailableKeysError):
    asyncio.run(provider.generate_text(request()))
assert confirmations == [
    ("mistral", "openrouter", "no_available_keys")
]
```

- [ ] **Step 2: Run router tests and verify failure**

Run:

```bash
pytest -q tests/test_llm_session.py tests/test_llm_factory.py
```

Expected: FAIL because `llm.session` and fallback construction do not exist.

- [ ] **Step 3: Implement the router as one in-memory state machine**

Использовать `dataclasses.replace(request, model=active_model)` перед каждым
вызовом. Исключить `LLMDailyLimitError` из switchable errors:

```python
SwitchableError = (
    LLMAuthenticationError,
    LLMPermissionError,
    LLMRateLimitError,
    LLMTimeoutError,
    LLMTransientError,
    LLMInvalidResponseError,
    LLMModelUnavailableError,
    LLMNoAvailableKeysError,
)


class SessionLLMRouter:
    def __init__(
        self,
        mistral: MistralKeyManager,
        primary_model: str,
        fallbacks: tuple[tuple[str, str, LLMProvider], ...],
    ) -> None:
        self.mistral_keys = mistral
        self._providers = (("mistral", primary_model, mistral), *fallbacks)
        self._active_index = 0
        self._unavailable: set[int] = set()
        self._notify = None
        self._confirm = None
        self._closed = False
```

`start_session()` вызывает `check_all()`. Любой успешный результат активирует
Mistral и отправляет сообщение об успехе. `daily_limit` приостанавливает запуск
без предложения fallback. При остальных результатах вызывается тот же закрытый
метод `_activate_next(current_provider, error_type)`, который:

1. находит следующий не исключённый provider;
2. ждёт подтверждение;
3. при отказе возвращает `False`;
4. при согласии делает минимальный `healthcheck` через provider с его моделью;
5. при успехе меняет `_active_index`;
6. при ошибке отмечает индекс недоступным и использует имя неуспешно
   проверенного провайдера как `current_provider` следующего предложения.

`generate_text()` и `generate_structured()` сохраняют исходный request, ловят
только `SwitchableError`, вызывают `_activate_next()` и повторяют исходную
операцию. `LLMDailyLimitError` и `LLMConfigurationError` проходят наружу без
переключения. `close()` проверяет `_closed`, затем ровно один раз закрывает все
элементы `_providers`.

- [ ] **Step 4: Build only configured fallbacks in the factory**

В `llm/factory.py` использовать фиксированные адреса и существующий managed
wrapper:

```python
fallback_configs = (
    ("groq", "https://api.groq.com/openai/v1", config.groq_api_key, config.groq_model),
    ("openrouter", "https://openrouter.ai/api/v1", config.openrouter_api_key, config.openrouter_model),
    ("opencode", "https://opencode.ai/zen/v1", config.opencode_api_key, config.opencode_model),
)

fallbacks = tuple(
    (
        name,
        model,
        ManagedLLMProvider(
            OpenAICompatibleProvider(url, key, json_mode=False, name=name),
            database,
            max_retries=config.max_retries,
            max_requests_per_day=config.max_requests_per_day,
        ),
    )
    for name, url, key, model in fallback_configs
    if key
)
return SessionLLMRouter(MistralKeyManager(config, database), config.model, fallbacks)
```

Не добавлять endpoint-переменные или отдельные provider-классы.

- [ ] **Step 5: Run router and factory tests**

Run:

```bash
pytest -q tests/test_llm_session.py tests/test_llm_factory.py tests/test_llm_managed.py tests/test_mistral_key_manager.py
```

Expected: PASS.

- [ ] **Step 6: Commit Task 2**

```bash
git add llm/session.py tests/test_llm_session.py
git add -p llm/factory.py tests/test_llm_factory.py
git diff --cached --check
git commit -m "feat: route LLM failures per session"
```

---

### Task 3: Единственное подтверждение переключения в Telegram

**Files:**
- Modify: `tg_bot.py:60-110,208-282`
- Modify: `tests/test_tg_bot.py`

**Interfaces:**
- Produces: `ProviderSwitchSession(token: str, provider_name: str, future: asyncio.Future[bool])`.
- Produces: `TelegramService.request_provider_switch(current_provider: str, next_provider: str, error_type: str) -> bool`.
- Callback format: `llm:<token>:<provider_name>:yes` или `llm:<token>:<provider_name>:no`.

- [ ] **Step 1: Write failing Telegram tests**

Расширить существующий `FakeBot`, не создавая второй test-double:

```python
class FakeBot:
    def __init__(self) -> None:
        self.photo_sent = asyncio.Event()
        self.message_sent = asyncio.Event()
        self.messages: list[dict] = []

    async def send_message(self, **kwargs) -> None:
        self.messages.append(kwargs)
        self.message_sent.set()
```

Добавить async-сценарии с существующими `service()` и `FakeCallback`:

```python
def test_provider_switch_confirmation_is_single_and_owner_only(tmp_path: Path) -> None:
    telegram, _, bot = service(tmp_path)

    async def scenario() -> bool:
        pending = asyncio.create_task(
            telegram.request_provider_switch("mistral", "groq", "rate_limit")
        )
        await bot.message_sent.wait()
        callback_data = bot.messages[-1]["reply_markup"].inline_keyboard[0][0].callback_data
        assert len(callback_data.encode()) <= 64
        assert await telegram.request_provider_switch(
            "mistral", "openrouter", "timeout"
        ) is False
        await telegram._callback_handler(FakeCallback(callback_data, user_id=7))
        assert not pending.done()
        await telegram._callback_handler(FakeCallback(callback_data, user_id=42))
        return await pending

    assert asyncio.run(scenario()) is True


def test_stale_provider_switch_button_does_not_change_state(tmp_path: Path) -> None:
    telegram, _, _ = service(tmp_path)
    callback = FakeCallback("llm:stale:groq:yes", user_id=42)

    asyncio.run(telegram._callback_handler(callback))

    assert callback.answers[-1]["show_alert"] is True
    assert "устарело" in callback.answers[-1]["text"].lower()


def test_declined_provider_switch_keeps_agent_paused(tmp_path: Path) -> None:
    telegram, _, bot = service(tmp_path)

    async def scenario() -> bool:
        pending = asyncio.create_task(
            telegram.request_provider_switch("mistral", "groq", "timeout")
        )
        await bot.message_sent.wait()
        callback_data = bot.messages[-1]["reply_markup"].inline_keyboard[0][1].callback_data
        await telegram._callback_handler(FakeCallback(callback_data, user_id=42))
        return await pending

    assert asyncio.run(scenario()) is False
    assert telegram.control.paused is True
```

Первый сценарий одновременно фиксирует единственный active future, лимит
Telegram callback data и запрет чужого пользователя.

- [ ] **Step 2: Run Telegram tests and verify failure**

Run:

```bash
pytest -q tests/test_tg_bot.py
```

Expected: FAIL because `request_provider_switch` and `llm:*` callbacks do not exist.

- [ ] **Step 3: Implement one pending future and two buttons**

Добавить `PROVIDER_LABELS = {"mistral": "Mistral", "groq": "Groq",
"openrouter": "OpenRouter", "opencode": "OpenCode Zen"}`, dataclass и поле
`_provider_switch` в `TelegramService`. Метод создаёт
короткий `secrets.token_urlsafe(6)`, ставит `control.paused = True`, отправляет
безопасный текст и ждёт future:

```python
async def request_provider_switch(
    self,
    current_provider: str,
    next_provider: str,
    error_type: str,
) -> bool:
    if self._provider_switch is not None:
        return False
    token = secrets.token_urlsafe(6)
    self.control.paused = True
    session = ProviderSwitchSession(
        token=token,
        provider_name=next_provider,
        future=asyncio.get_running_loop().create_future(),
    )
    self._provider_switch = session
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text="Да", callback_data=f"llm:{token}:{next_provider}:yes"
            ),
            InlineKeyboardButton(
                text="Нет", callback_data=f"llm:{token}:{next_provider}:no"
            ),
        ]]
    )
    try:
        await self.bot.send_message(
            chat_id=self.settings.tg_user_id,
            text=(
                f"⚠️ {PROVIDER_LABELS[current_provider]} недоступен: "
                f"{error_type}. Перейти на {PROVIDER_LABELS[next_provider]}?"
            ),
            reply_markup=keyboard,
        )
        return await session.future
    finally:
        if self._provider_switch is session:
            self._provider_switch = None
```

В начале `_callback_handler()` направлять `parts[0] == "llm"` в отдельный
обработчик. Он сверяет четыре части, token, provider name и владельца. Для `yes`
устанавливает future в `True`, снимает `control.paused` и будит `wake_event`; для
`no` возвращает `False` и оставляет паузу. В `finally` метода ожидания очищать
поле только если оно всё ещё указывает на ту же сессию.

- [ ] **Step 4: Run focused Telegram tests**

Run:

```bash
pytest -q tests/test_tg_bot.py tests/test_mistral_key_telegram.py
```

Expected: PASS.

- [ ] **Step 5: Commit Task 3**

```bash
git add -p tg_bot.py tests/test_tg_bot.py
git diff --cached --check
git commit -m "feat: confirm LLM switches in Telegram"
```

---

### Task 4: Startup gate и остановка поиска без готового LLM

**Files:**
- Modify: `main.py:484-560`
- Modify: `tests/test_main.py`

**Interfaces:**
- Consumes: `SessionLLMRouter.set_telegram_handlers()` и `start_session()`.
- Preserves: один и тот же `MistralKeyManager` доступен меню `/mistral_keys` через `router.mistral_keys`.
- Produces: `_run_agent_after_llm_ready(...) -> None`, запускаемый параллельно только с Telegram polling.

- [ ] **Step 1: Write failing startup-order tests**

Обновить существующий `test_run_shares_mistral_manager_and_assigns_telegram_notifier`
так, чтобы factory возвращала `FakeRouter`, а `mistral_keys` брался из него.
Для проверки порядка использовать настоящий scheduling contract `_run_services`:

```python
def test_run_starts_telegram_before_llm_check_and_search_after_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class FakeRouter:
        mistral_keys = object()
        def set_telegram_handlers(self, notify, confirm):
            events.append("handlers")
        async def start_session(self) -> bool:
            events.append("healthcheck")
            return True
        async def close(self):
            events.append("llm_close")

    class FakeTelegramService:
        def __init__(self, *_args, **_kwargs):
            pass
        async def start_polling(self):
            events.append("polling")
            await asyncio.Event().wait()
        async def request_provider_switch(self, current, target, error):
            return True
        async def notify(self, text):
            return None
        async def stop(self):
            return None

    async def fake_agent_loop(*args):
        control = args[-1]
        events.append("search")
        control.stop_event.set()

    router = FakeRouter()
    monkeypatch.setattr(main_module, "SessionLLMRouter", FakeRouter)
    monkeypatch.setattr(main_module, "create_llm_provider", lambda *_args: router)
    monkeypatch.setattr(main_module, "TelegramService", FakeTelegramService)
    monkeypatch.setattr(main_module, "agent_loop", fake_agent_loop)

    asyncio.run(main_module.run(app_settings))

    assert events.index("polling") < events.index("healthcheck") < events.index("search")
```

Во втором сценарии вернуть `False` из `start_session()`. `fake_agent_loop`
проверяет `control.paused is True`, записывает `"paused_loop"` и завершает
`control.stop_event`; события не должны содержать `"search"`.

- [ ] **Step 2: Run main tests and verify failure**

Run:

```bash
pytest -q tests/test_main.py::test_run_starts_telegram_before_llm_check_and_search_after_success tests/test_main.py::test_run_keeps_telegram_alive_when_no_llm_is_confirmed
```

Expected: FAIL because startup health check is not part of `_run_services`.

- [ ] **Step 3: Wire the router without duplicating Mistral notifications**

В `run()` получить Mistral manager из роутера, создать Telegram как сейчас и
подключить callbacks:

```python
router = llm_provider if isinstance(llm_provider, SessionLLMRouter) else None
mistral_keys = router.mistral_keys if router is not None else None

if router is not None:
    router.set_telegram_handlers(
        telegram.notify,
        telegram.request_provider_switch,
    )
```

Не назначать старый `mistral_keys.set_notifier(telegram.notify)` при наличии
роутера, иначе отказ ключей даст два сообщения.

Запустить startup gate внутри worker, который работает параллельно polling:

```python
async def worker() -> None:
    if router is not None and not await router.start_session():
        control.paused = True
    await agent_loop(settings, database, hh_client, analyzer, telegram, control)

await _run_services(telegram.start_polling(), worker(), control)
```

Поскольку `agent_loop()` уже проверяет `control.paused` до каждого поиска и
ожидает `wake_event`, не добавлять новый scheduler или event-loop abstraction.

- [ ] **Step 4: Run integration-focused tests**

Run:

```bash
pytest -q tests/test_main.py tests/test_llm_factory.py tests/test_tg_bot.py tests/test_llm_session.py
```

Expected: PASS.

- [ ] **Step 5: Commit Task 4**

```bash
git add -p main.py tests/test_main.py
git diff --cached --check
git commit -m "feat: gate search on LLM readiness"
```

---

### Task 5: Настройка, документация и полная проверка

**Files:**
- Modify: `.env.example`
- Modify: `README.md:123-215`
- Modify: `SETUP_CHECKLIST.md:66-103,120-190`
- Modify: связанные тесты конфигурации/CLI только если документационные defaults обнаружат несовпадение.

**Interfaces:**
- Documents: только ключи и модели из утверждённой спецификации; base URLs пользователем не настраиваются.
- Documents: бесплатность и конкретные free-модели могут измениться; подтверждение не отменяет внешние лимиты и privacy policy.

- [ ] **Step 1: Add exact environment examples**

После Mistral-переменных в `.env.example` добавить:

```ini
GROQ_API_KEY=
GROQ_MODEL=openai/gpt-oss-120b

OPENROUTER_API_KEY=
OPENROUTER_MODEL=openrouter/free

OPENCODE_API_KEY=
OPENCODE_MODEL=mimo-v2.5-free
```

- [ ] **Step 2: Update the operator documentation**

В `README.md` и `SETUP_CHECKLIST.md` заменить утверждение «автоматического
fallback нет» точным поведением: Mistral проверяется на каждом старте,
ненастроенные сервисы пропускаются, Telegram спрашивает перед каждым переходом,
отказ оставляет поиск на паузе, выбранный provider действует только до
завершения процесса, а суточный лимит не обходится.

Отдельно предупредить, что `openrouter/free` маршрутизирует на доступную модель,
`mimo-v2.5-free` может исчезнуть, внешние free-tier лимиты меняются, а профиль и
текст вакансии отправляются выбранному внешнему сервису.

- [ ] **Step 3: Run all automated checks**

Run:

```bash
pytest -q
python3 main.py --check-config
git diff --check
```

Expected: весь pytest PASS, конфигурация валидна с локальным `.env`, whitespace
errors отсутствуют. Реальные LLM-запросы не выполнять без отдельного разрешения
и тестовых ключей пользователя.

- [ ] **Step 4: Review security and scope manually**

Run:

```bash
rg -n "GROQ_API_KEY|OPENROUTER_API_KEY|OPENCODE_API_KEY" --glob '*.py' --glob '*.md' --glob '.env.example'
git diff --stat
git status --short
```

Проверить, что ключи читаются только в `config.py`, передаются фабрикой в память,
не записываются в `database.py`, callback data не содержит секретов, новые
dependencies и DB migrations отсутствуют, а существующие пользовательские
изменения не попали в staged diff.

- [ ] **Step 5: Commit only documentation and final feature hunks**

```bash
git add -p .env.example README.md SETUP_CHECKLIST.md
git diff --cached --check
git commit -m "docs: explain confirmed LLM fallbacks"
```

- [ ] **Step 6: Record final evidence**

Сохранить в итоговом сообщении точные результаты `pytest -q`,
`python3 main.py --check-config`, список созданных коммитов и явно отметить, что
реальные API/Telegram/HH.ru smoke-tests не выполнялись.
