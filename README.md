# Безопасный персональный HH Assistant

## 1. Назначение проекта

Проект ищет вакансии на HH.ru, фильтрует их, просит выбранный LLM provider
оценить соответствие профилю, генерирует сопроводительное письмо и отправляет
превью в Telegram. Поддерживаются локальная Ollama, официальный Mistral API и
ограниченный OpenAI-compatible `/chat/completions` endpoint.

По умолчанию используется `APP_MODE=dry_run`: финальная кнопка отклика
технически недоступна. Реальный отклик возможен только при одновременном
выполнении трёх условий:

1. `APP_MODE=approval`;
2. `ENABLE_REAL_APPLY=true`;
3. владелец с ID `TG_USER_ID` нажал `Откликнуться` именно у этой вакансии, пока
   30-минутное подтверждение не устарело.

Массового автоматического режима нет.

## 2. Архитектура

| Компонент | Ответственность |
| --- | --- |
| `config.py` | Проверка `.env` и локального `profile.yaml` |
| `browser_backend.py` | Экспериментальный CloakBrowser или резервный Playwright |
| `hh_client.py` | Поиск, чтение страниц, сообщения HH и физическая отправка |
| `llm/` | Единый контракт, Ollama/Mistral/OpenAI-compatible adapters, retry и usage |
| `ai_analyzer.py` | Provider-neutral prompts, Pydantic-анализ и проверка письма |
| `database.py` | SQLite-статусы, TTL, application/LLM-лимиты и атомарные переходы |
| `approval.py` | Единственный разрешённый инициатор реального отклика |
| `tg_bot.py` | Команды, превью и индивидуальные inline-кнопки |
| `main.py` | Безопасная координация цикла |

Перед физическим нажатием отправки `hh_client.py` повторно вызывает approval
guard. Тот в одной SQLite-транзакции проверяет режим, feature flag, Telegram ID,
TTL, письмо, статус, одноразовый permit и дневной лимит, затем переводит
`approved` в `applying`. Поэтому прямой вызов низкоуровневого метода без
валидного разрешения блокируется до создания страницы браузера.
Завершить такую попытку может только тот же permit. После финального клика
статус `applied` записывается только после явного success-сигнала HH; иначе
вакансия остаётся терминальной ошибкой без автоповтора.
Непосредственно перед этим кликом SQLite ещё раз проверяет TTL и дневную ёмкость.

Browser adapter не знает о подтверждениях. `CloakBrowserBackend` использует один
persistent profile; `PlaywrightBrowserBackend` оставлен как явно выбираемый
резерв. Автоматического переключения между ними нет.

`VacancyAnalyzer` не знает URL или ключей provider-а. Единственная фабрика в
`llm/factory.py` создаёт ровно один adapter. Общий managed-слой выполняет
ограниченные retry, локальную Pydantic-проверку, SQLite-квоту и сохраняет только
metadata usage. Автоматического LLM fallback нет: ошибка одного provider-а не
передаёт профиль другому сервису.

Один ответ модели содержит решение фильтра и необязательные информационные
тезисы. Решение проверяется отдельно. Тезисы нормализуются локально, хранятся в
`fit_summary` и показываются в блоке `Почему мне подходит`; их отсутствие или
ошибка не меняют результат фильтрации. Сопроводительное письмо содержит
приветствие и обычные абзацы; Markdown локально преобразуется в plain text до
проверок ссылок, длины и безопасности.

Порядок отбора новых вакансий фиксирован: HH сначала получает параметры
`PART` и `REMOTE`/`HYBRID`, затем приложение повторно проверяет видимые
метаданные занятости и города, отбрасывает запрещённый уровень в заголовке и
только после этого просит LLM отдельно подтвердить направление и уровень
`intern`/`junior`. Неизвестная занятость или формат отклоняются безопасно.
Незавершённое внутреннее объяснение (`llm_reason`) или письмо получает не более
одной попытки сокращения;
остаток после последнего целого предложения не используется.

Только для прошедшей оба фильтра вакансии `hh_client.py` один раз читает
страницу работодателя. Если HH показывает рейтинг и число отзывов, они
сохраняются как справочные поля SQLite и отображаются в Telegram; на решение
LLM и право отклика эти значения не влияют. Отсутствующий или изменившийся
виджет рейтинга не блокирует карточку и не подменяется догадкой.

## 3. Установка на macOS ARM64

Поддерживаемая база — Python 3.13.14. На macOS ARM64 полный набор закреплённых
зависимостей и полный unit-test suite проверены также с Python 3.14.5. Для наиболее
предсказуемой установки используйте 3.13, поскольку метаданные CloakBrowser
0.5.2 пока не заявляют Python 3.14.

```bash
brew install python@3.13
"$(brew --prefix python@3.13)/bin/python3.13" -m venv .venv
source .venv/bin/activate
python3 -m pip install --upgrade pip
python3 -m pip install -r requirements.txt
python3 -m pip install -r requirements-dev.txt
```

Для резервного Playwright backend установите Chromium:

```bash
python3 -m playwright install chromium
```

CloakBrowser закреплён как `cloakbrowser==0.5.2`. Первый запуск скачивает
бинарник в `~/.cloakbrowser`, а не в репозиторий. Предварительная установка:

```bash
python3 -m cloakbrowser install
```

На некоторых Mac Gatekeeper блокирует первый запуск ad-hoc signed Chromium. В
Finder откройте скачанный `Chromium.app` через правый клик → **Open** → **Open**,
после чего повторите команду. Не отключайте Gatekeeper целиком.

Проверить backend на нейтральной странице, не открывая HH.ru:

```bash
python3 -m scripts.browser_smoke --backend cloakbrowser --no-headless --profile-dir .browser-smoke-profile
```

Ожидаются `status=200` и `title=Example Domain`. Smoke-test ручной и не входит в
`pytest`.

## 4. Настройка LLM provider

Общие настройки в `.env`:

```ini
LLM_PROVIDER=ollama
LLM_MODEL=llama3
LLM_TIMEOUT_SECONDS=30
LLM_MAX_RETRIES=1
LLM_TEMPERATURE=0
LLM_MAX_OUTPUT_TOKENS=1200
LLM_MAX_REQUESTS_PER_DAY=100
```

### Ollama

Установите официальное приложение Ollama для macOS, запустите его и загрузите
модель, совпадающую с `LLM_MODEL`:

```bash
ollama pull llama3
```

Если приложение не запустило локальный сервер автоматически, выполните
`ollama serve`. Конфигурация:

```ini
LLM_PROVIDER=ollama
LLM_MODEL=llama3
OLLAMA_URL=http://localhost:11434/api/generate
```

Проверка локального API: `curl http://localhost:11434/api/tags`. Официальные
инструкции: [Ollama for macOS](https://docs.ollama.com/macos) и
[CLI reference](https://docs.ollama.com/cli).

### Mistral

Используется официальный SDK `mistralai==2.7.0`. Ключи хранятся в SQLite
только в зашифрованном виде. Сначала сгенерируйте master key:

```bash
python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

Сохраните выведенное значение как `MISTRAL_KEYS_MASTER_KEY`. Не меняйте его при
ротации API-ключей: потеря master key сделает сохранённые ключи
нерасшифровываемыми.

Для первого обновления оставьте старый `MISTRAL_API_KEY` на один запуск:

```ini
LLM_PROVIDER=mistral
LLM_MODEL=mistral-small-latest
MISTRAL_KEYS_MASTER_KEY=
MISTRAL_API_KEY=
MISTRAL_BASE_URL=
```

Проверьте конфигурацию и запустите агента:

```bash
python3 main.py --check-config
python3 main.py
```

Затем откройте в private Telegram-боте `/mistral_keys`, убедитесь, что
импортированный ключ показан только как `····xxxx`, и выполните его
проверку. После подтверждённого импорта удалите `MISTRAL_API_KEY` из `.env`,
не меняя `MISTRAL_KEYS_MASTER_KEY`. Дальше добавляйте, проверяйте и удаляйте
ключи только через это меню. Удаление требует отдельного подтверждения.

Ручная проверка делает минимальный реальный запрос к Mistral и расходует одну
локальную дневную SQLite-квоту.

Пустой `MISTRAL_BASE_URL` использует официальный endpoint SDK. Нестандартный URL
разрешён только по HTTPS. При Mistral локальный профиль и текст вакансии уходят
во внешний API; оцените это до включения.

### OpenAI-compatible custom API

Adapter поддерживает только `<base>/chat/completions`, строковый
`message.content` и необязательный `json_object` mode:

```ini
LLM_PROVIDER=openai_compatible
LLM_MODEL=your-model
OPENAI_COMPATIBLE_BASE_URL=https://provider.example/v1
OPENAI_COMPATIBLE_API_KEY=replace_me
OPENAI_COMPATIBLE_JSON_MODE=true
```

Это не обещание совместимости с OpenAI Responses API, Anthropic Messages API
или любым сервером, называющим себя OpenAI-compatible. Удалённый URL обязан быть
HTTPS; HTTP допускается только для loopback `localhost`, `127.0.0.1` или `::1`.

После `--check-config` можно выполнить один безопасный минимальный LLM-запрос:

```bash
python3 main.py --check-llm
```

Команда выводит provider, model, latency и success, не запускает HH.ru, браузер
или Telegram. Она всё же обращается к выбранному LLM и расходует одну
SQLite-квоту. Эквивалентный ручной smoke с явным provider-ом:

```bash
python3 -m scripts.llm_smoke --provider mistral
```

Без обязательного ключа команда завершается понятной configuration error.
Реальные Mistral/custom smoke-запросы при разработке проекта не выполнялись.

## 5. Создание Telegram-бота

1. Откройте официальный `@BotFather`.
2. Выполните `/newbot` и сохраните выданный токен как пароль.
3. Узнайте свой числовой Telegram user ID. Если используете стороннего бота для
   этого, учитывайте его политику приватности.
4. Откройте созданного бота и нажмите **Start**: Telegram-бот не может первым
   начать диалог с пользователем.

Токен хранится только в `.env`. Не вставляйте его в issue, commit, лог или
скриншот. Официальное руководство: [Telegram BotFather tutorial](https://core.telegram.org/bots/tutorial).

## 6. Заполнение профиля

Создайте локальные файлы:

```bash
cp .env.example .env
cp profile.example.yaml profile.yaml
```

`profile.yaml` уже исключён из Git. Обязательные поля:

- `candidate.name` — ваше имя для письма;
- `candidate.desired_positions` — непустой список желаемых ролей;
- `candidate.target_levels` — только `intern` и/или `junior`;
- `candidate.experience_summary` — только подтверждаемый опыт;
- `hh.resume_name` — точное название резюме на HH.ru;
- `hh.search_queries` — непустой список запросов.
- `hh.employment_forms` — для текущей строгой политики только `PART`;
- `hh.work_formats` — `REMOTE`, `HYBRID` либо оба значения;
- `hh.hybrid_locations` — допустимые города, если включён `HYBRID`.

Остальные поля кандидата заполняйте только реальными фактами:
`location`, `education`, `technologies`, `projects`, `github_url`,
`salary_expectation`, `work_format`, `excluded_positions` и
`additional_information`.

В секции `hh` доступны `areas` с ID регионов и `experience_filters` со значениями
фильтра HH. Удалённые вакансии разрешены по всей стране; гибрид проходит только
при совпадении с `hybrid_locations`. В `cover_letter` задаются `language`,
`max_length` и `style`.

Проверка без браузера и внешних запросов:

```bash
python3 main.py --check-config
```

При ошибке программа выводит одно сообщение `Configuration error:` без
traceback.

## 7. Первый вход на HH.ru

Оставьте в `.env`:

```ini
APP_MODE=dry_run
ENABLE_REAL_APPLY=false
BROWSER_BACKEND=cloakbrowser
BROWSER_HEADLESS=false
BROWSER_PROFILE_DIR=.browser-profile
```

Запустите:

```bash
python3 main.py
```

В открытом окне вручную войдите в HH.ru, вернитесь в терминал и нажмите Enter.
Cookies, local storage и кэш сохраняются в `.browser-profile`. Не копируйте этот
каталог в Git или облачную папку. При `BROWSER_HEADLESS=true` первичный вход
невозможен и запуск завершится понятной ошибкой. После успешного ручного входа
можно включить `BROWSER_HEADLESS=true`, чтобы следующие циклы работали без окна.

## 8. Dry-run

Безопасная конфигурация:

```ini
APP_MODE=dry_run
ENABLE_REAL_APPLY=false
```

Запуск:

```bash
python3 main.py --check-config
python3 main.py
```

Бот ищет, читает, фильтрует, вызывает выбранный LLM provider и сохраняет
результаты. Telegram-превью без кнопок реального действия отправляется только
для вакансии, которую фильтр и LLM признали подходящей. Если `/status` работает,
но все вакансии отклонены, отсутствие превью нормально. Даже сформированный
вручную прямой вызов sender будет отклонён approval guard.

Старые строки SQLite, включая `pending_approval`, `skipped` и `applied`,
автоматически не переклассифицируются после изменения правил. Новая политика
применяется к новым и возобновляемым строкам `discovered`.

При `Ctrl+C` Telegram polling останавливается сразу, а текущая ограниченная по
тайм-аутам операция с вакансией завершается перед закрытием браузера. Поэтому
возврат к командной строке может занять несколько секунд. Строка `discovered`,
прерванная аварийным завершением, будет продолжена при следующем запуске.

## 9. Режим подтверждения

Сначала остановите процесс через Ctrl+C. После успешного dry-run измените ровно
две строки:

```ini
APP_MODE=approval
ENABLE_REAL_APPLY=true
```

Затем снова выполните:

```bash
python3 main.py --check-config
python3 main.py
```

Подходящая вакансия получит статус `pending_approval` и кнопки
`✅ Откликнуться`/`⏭ Пропустить`. Первая использует нативный стиль Telegram
`success`, вторая — `danger`; старый клиент может показать стандартный стиль,
не меняя работу callback. Каждая кнопка привязана к ID вакансии. Подтверждение
одноразовое и действует `APPROVAL_TTL_MINUTES` (по умолчанию 30 минут). Карточка
использует Telegram Rich Messages: раскрытый блок `Компания и условия` содержит
компанию, доступный рейтинг HH, формат и занятость, а сопроводительное письмо
находится в отдельном сворачиваемом блоке. Если Rich Messages явно не
поддерживаются API, бот отправляет экранированный HTML-вариант с теми же полями.

## 10. Проверка перед реальным откликом

Перед включением approval убедитесь, что:

- `/status` показывает ожидаемый режим и user ID принадлежит только вам;
- профиль не содержит чужих или неподтверждённых сведений;
- название резюме совпадает с HH.ru;
- дневной лимит `MAX_APPLICATIONS_PER_DAY` подходит вам;
- письмо в Telegram прочитано полностью;
- ссылка, компания, тезисы `Почему мне подходит` и confidence относятся к
  нужной вакансии;
- в базе нет застрявшего `applying` для этой вакансии.

Нажатие `Пропустить` переводит вакансию в `skipped`. Просроченная карточка
становится `expired`. Автоматического повтора отклика нет.

## 11. Команды Telegram

- `/start` — краткая справка;
- `/status` — режим, состояние, обработанные вакансии и отклики сегодня;
- `/pause` — остановить новый поиск, сохранив процесс и Telegram polling;
- `/resume` — продолжить поиск;
- `/pending` — показать ожидающие решения;
- `/stats` — статистика SQLite по статусам;
- `/cancel` — отменить текущий ручной ввод CAPTCHA.

Команды и callback-кнопки доступны только `TG_USER_ID`. Остальные пользователи
получают нейтральный отказ без ID, токена и конфигурации.

## 12. Резервное копирование базы

Полностью остановите приложение (`Ctrl+C`), затем используйте штатный
SQLite. `/pause` недостаточно: Telegram-callback и отклик могут ещё записывать данные.

```bash
mkdir -p backups
sqlite3 agent.db ".backup 'backups/agent-backup.db'"
sqlite3 backups/agent-backup.db "PRAGMA integrity_check;"
```

Ожидаемый результат второй команды — `ok`. Храните backup как персональные
данные и не добавляйте его в Git.

Старая таблица `applied_jobs` сохраняется без изменений. Она не импортируется в
новую статистику: прежняя версия записывала туда реальные отклики, отклонения и
пропуски без различия.

## 13. Сброс авторизованной сессии

Остановите приложение и переместите профиль в резервную папку:

```bash
mv .browser-profile .browser-profile.backup
```

При следующем запуске с `BROWSER_HEADLESS=false` будет создан чистый профиль и
потребуется новый ручной вход. Старую папку удаляйте только после проверки новой
сессии; она содержит cookies и должна храниться приватно.

## 14. Типичные ошибки

- `Configuration error` — заполните перечисленные поля `.env`/`profile.yaml`.
- `CloakBrowser failed to start` — проверьте Gatekeeper и
  `python3 -m cloakbrowser info`; для резервного backend явно установите
  `BROWSER_BACKEND=playwright` и Chromium.
- `HH.ru login is required` — включите headed mode и войдите вручную.
- `Invalid model response` — проверьте выбранный provider и модель; вакансия
  безопасно отклоняется, а не считается подходящей.
- `LLM check failed` — проверьте endpoint, ключ, модель и дневную LLM-квоту по
  `error_type`; prompt и полный ответ намеренно не логируются.
- `rate_limit`/HTTP `429` — провайдер временно ограничил частоту запросов;
  приложение ждёт не менее 15 секунд и делает не более одного повтора.
- `page_structure_changed` — изменились селекторы HH; вакансия помечается
  ошибкой, цикл продолжает работу.
- `captcha_detected` — решите CAPTCHA вручную до тайм-аута или отмените; число
  попыток ограничено.
- `application_blocked` — проверьте режим, flag, TTL, владельца, статус, письмо
  и дневной лимит.
- `applying` после аварийного завершения — не повторяйте отклик автоматически;
  проверьте его наличие вручную на HH.ru и исправьте статус только после этого.

Логи ротируются в `agent.log`. Токены, cookies, profile/storage state и полный
`.env` туда не записываются.

## 15. Ограничения проекта

- Автоматизация может нарушать правила HH.ru; ответственность за использование
  и состояние аккаунта несёт пользователь.
- CloakBrowser — экспериментальный backend, уменьшающий некоторые сигналы
  автоматизации. Он не гарантирует отсутствие обнаружения или CAPTCHA.
- Проект не использует proxy, GeoIP, ротацию IP, внешние CAPTCHA-сервисы или
  автоматический fallback.
- Селекторы и сценарий формы HH.ru могут измениться. Реальный отклик в тестах не
  выполняется, поэтому live selector success не подтверждён.
- Редактирование письма в Telegram пока не реализовано.
- После process crash статус `applying` намеренно остаётся fail-closed.
- Сервис рассчитан на одного владельца и одну локальную SQLite-базу.
- Каждый фактический LLM-вызов, включая retry и незавершённую попытку после
  crash, атомарно занимает строку `llm_requests`. Лимит считается по SQLite за
  локальный календарный день и переживает перезапуск. Денежная оценка не
  вычисляется: цены моделей меняются.
- Prompt ограничивает модель фактами профиля. Markdown в письме преобразуется в
  plain text, после чего письмо отбрасывается при остаточной разметке, служебном
  префиксе, повторе известных injection-команд или неизвестной ссылке.
  Полностью доказать отсутствие смысловой галлюцинации
  автоматически невозможно — письмо всегда нужно прочитать в Telegram.
- Пользователь или локальный процесс с правом записи в SQLite может изменить её
  состояние; модель угроз защищает от случайного submit, а не от скомпрометированной
  машины.

## Разработка

Unit-тесты не обращаются к HH.ru, Telegram или внешним LLM API:

```bash
python3 -m compileall .
pytest -q
```

Чтобы добавить новый API, реализуйте `ProviderAdapter.complete()` и `close()`,
нормализуйте ошибки без response body/ключа, зарегистрируйте adapter только в
`llm/factory.py` и покройте payload, schema, retry и fake-тестами. OpenAI
Responses и Anthropic Messages требуют отдельных adapters; production-заглушек
для них нет.

Пошаговая установка для начинающего пользователя находится в
[`SETUP_CHECKLIST.md`](SETUP_CHECKLIST.md).
