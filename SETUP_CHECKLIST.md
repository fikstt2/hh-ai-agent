# Checklist безопасного запуска на macOS ARM64

Выполняйте пункты сверху вниз. Не включайте реальные отклики, пока dry-run не
проработал без ошибок.

## Подготовка

- [ ] Откройте Terminal.
- [ ] Перейдите в папку проекта через `cd`.
- [ ] Установите Homebrew, если команда `brew --version` не работает.
- [ ] Установите Python 3.13:

```bash
brew install python@3.13
```

- [ ] Создайте отдельное Python-окружение:

```bash
"$(brew --prefix python@3.13)/bin/python3.13" -m venv .venv
source .venv/bin/activate
```

- [ ] Убедитесь, что используется локальный Python:

```bash
python3 --version
python3 -m pip --version
```

- [ ] Установите закреплённые зависимости:

```bash
python3 -m pip install --upgrade pip
python3 -m pip install -r requirements.txt
python3 -m pip install -r requirements-dev.txt
```

## CloakBrowser и резервный Playwright

- [ ] Скачайте free binary CloakBrowser:

```bash
python3 -m cloakbrowser install
```

- [ ] Если macOS заблокировал Chromium, найдите `Chromium.app` в
  `~/.cloakbrowser`, откройте через правый клик → **Open** и подтвердите запуск.
  Не отключайте Gatekeeper глобально.
- [ ] Запустите только нейтральный ручной smoke-test:

```bash
python3 -m scripts.browser_smoke --backend cloakbrowser --no-headless --profile-dir .browser-smoke-profile
```

- [ ] Проверьте строки `status=200` и `title=Example Domain`.
- [ ] Если нужен резервный Playwright, установите его Chromium:

```bash
python3 -m playwright install chromium
```

- [ ] Для Playwright меняйте `BROWSER_BACKEND` вручную. Автоматического fallback
  нет.

## Выбор LLM

- [ ] Основным provider-ом остаётся Mistral: при каждом новом запуске процесса
  он проверяется первым.
- [ ] Локальные LLM запрещены конфигурацией проекта. Используйте только
  внешний API по HTTPS.
- [ ] Установите Ollama с официальной страницы для macOS.
- [ ] Откройте приложение Ollama.
- [ ] Загрузите модель из `.env.example`:

```bash
ollama pull llama3
```

- [ ] Проверьте локальный API:

```bash
curl http://localhost:11434/api/tags
```

- [ ] Для Ollama оставьте:

```ini
LLM_PROVIDER=ollama
LLM_MODEL=llama3
OLLAMA_URL=http://localhost:11434/api/generate
```

- [ ] Либо для Mistral сгенерируйте master key:

```bash
python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

- [ ] Сохраните его в `.env` и не меняйте при ротации API-ключей:

```ini
LLM_PROVIDER=mistral
LLM_MODEL=mistral-small-latest
MISTRAL_KEYS_MASTER_KEY=
MISTRAL_API_KEY=
```

- [ ] При первом обновлении оставьте старый `MISTRAL_API_KEY` только на
  первый запуск. После импорта удалите его из `.env`.
- [ ] Храните backup `MISTRAL_KEYS_MASTER_KEY`: без него сохранённые ключи
  нельзя расшифровать.

- [ ] При необходимости добавьте резервные ключи в `.env` в порядке
  `Groq` → `OpenRouter` → `OpenCode Zen`:

```ini
GROQ_API_KEY=
GROQ_MODEL=openai/gpt-oss-120b

OPENROUTER_API_KEY=
OPENROUTER_MODEL=openrouter/free

OPENCODE_API_KEY=
OPENCODE_MODEL=mimo-v2.5-free
```

- [ ] Провайдеры без ключа пропускаются. Перед каждым переходом в fallback-цепочке
  бот просит подтверждение в Telegram, включая переход после сбоя уже выбранного
  резервного провайдера.
- [ ] Отказ, ошибка подтверждения или исчерпание цепочки оставляют поиск на
  паузе. Принятый резервный provider действует только до завершения процесса;
  после перезапуска снова используется проверка Mistral.
- [ ] `LLM_MAX_REQUESTS_PER_DAY` — общий локальный суточный лимит. При его
  достижении поиск ставится на паузу, а fallback не запускается.
- [ ] Базовые URL Groq, OpenRouter и OpenCode Zen зафиксированы в коде и не
  настраиваются через `.env`.
- [ ] Free-модели и лимиты внешних сервисов могут измениться. `openrouter/free`
  маршрутизирует запрос на доступную модель, а `mimo-v2.5-free` может исчезнуть.
- [ ] Профиль кандидата и текст вакансии отправляются выбранному удалённому
  провайдеру; проверьте его privacy policy.

- [ ] Либо для проверенного вами `/chat/completions` endpoint задайте:

```ini
LLM_PROVIDER=openai_compatible
LLM_MODEL=your-model
OPENAI_COMPATIBLE_BASE_URL=https://provider.example/v1
OPENAI_COMPATIBLE_API_KEY=replace_me
OPENAI_COMPATIBLE_JSON_MODE=true
```

- [ ] Помните: Mistral и удалённый custom API получают минимальный профиль и
  текст вакансии. Не выбирайте их, если это неприемлемо.

## Telegram

- [ ] Откройте официальный `@BotFather`.
- [ ] Выполните `/newbot`.
- [ ] Сохраните токен приватно; не вставляйте его в Git, issue или сообщения.
- [ ] Получите свой числовой Telegram user ID.
- [ ] Откройте созданного бота и нажмите **Start**.

## Локальная конфигурация

- [ ] Создайте файлы из шаблонов:

```bash
cp .env.example .env
cp profile.example.yaml profile.yaml
```

- [ ] Откройте `.env` в текстовом редакторе и заполните:

  - `TG_BOT_TOKEN`;
  - `TG_USER_ID`;
  - `LLM_PROVIDER` и `LLM_MODEL` основного режима;
  - `MISTRAL_*` для режима `mistral` либо `OPENAI_COMPATIBLE_*` для прямого
    custom API;
  - при необходимости один или несколько наборов `GROQ_*`, `OPENROUTER_*` и
    `OPENCODE_*` для fallback-провайдеров;
  - `LLM_MAX_REQUESTS_PER_DAY`;
  - `CIRCUIT_BREAKER_MIN_SAMPLE=5`;
  - `CIRCUIT_BREAKER_UNKNOWN_RATIO=0.8`;
  - `CIRCUIT_BREAKER_PAGE_ERRORS=3`;
  - при необходимости интервалы и лимиты.

- [ ] Для первого запуска оставьте:

```ini
APP_MODE=dry_run
ENABLE_REAL_APPLY=false
BROWSER_BACKEND=cloakbrowser
BROWSER_HEADLESS=false
BROWSER_PROFILE_DIR=.browser-profile
```

- [ ] Откройте `profile.yaml` и обязательно заполните:

  - `candidate.name`;
  - хотя бы один элемент `candidate.desired_positions`;
  - `candidate.target_levels` со значениями `intern` и/или `junior`;
  - `candidate.experience_summary`;
  - `hh.resume_name` точно как на HH.ru;
  - хотя бы один элемент `hh.search_queries`;
  - `hh.employment_forms: ["PART"]`;
  - `hh.work_formats` со значениями `REMOTE`, `HYBRID` либо обоими;
  - непустой `hh.hybrid_locations`, если выбран `HYBRID`.

- [ ] Заполните только правдивыми данными остальные поля:
  `candidate.location`, `education`, `technologies`, `projects`, `github_url`,
  `salary_expectation`, `work_format`, `excluded_positions`,
  `additional_information`, а также `hh.areas`, `experience_filters` и
  `cover_letter`.

- [ ] Убедитесь, что все направления рассчитаны только на стажировку/junior и
  частичную занятость. Неизвестная занятость/формат будут отклонены; удалённые
  вакансии разрешены по стране, гибрид — только в `hh.hybrid_locations`.

- [ ] Проверьте, что локальные файлы игнорируются Git:

```bash
git check-ignore .env profile.yaml .browser-profile state.json agent.db
```

## Безопасная проверка

- [ ] Проверьте конфигурацию без сети:

```bash
python3 main.py --check-config
```

- [ ] Если выбран Mistral, после первого запуска откройте `/mistral_keys`:
  импортированный ключ должен быть показан только как `····xxxx`.
- [ ] Выполните проверку импортированного ключа. Она делает один
  минимальный реальный запрос и расходует одну локальную дневную квоту.
- [ ] После подтверждённого импорта удалите `MISTRAL_API_KEY` из `.env`, но не
  меняйте `MISTRAL_KEYS_MASTER_KEY`.
- [ ] Новые ключи добавляйте, проверяйте и удаляйте только через
  private-меню `/mistral_keys`; удаление требует подтверждения.

- [ ] Выполните один минимальный запрос к выбранному LLM. Он не запускает
  браузер/Telegram, но учитывается в дневной SQLite-квоте:

```bash
python3 main.py --check-llm
```

- [ ] Убедитесь, что строка содержит ожидаемые `provider`, `model` и
  `success=true`, но не API key.

- [ ] Запустите unit-тесты:

```bash
pytest -q
```

- [ ] Проверьте синтаксис:

```bash
python3 -m compileall .
```

## Первый вход и dry-run

- [ ] Запустите приложение:

```bash
python3 main.py
```

- [ ] В открытом CloakBrowser вручную войдите в HH.ru.
- [ ] Вернитесь в Terminal и нажмите Enter.
- [ ] В Telegram выполните `/status`; режим должен быть `dry_run`.
- [ ] Дождитесь хотя бы одного превью. У него не должно быть кнопки
  `Откликнуться`.
- [ ] Проверьте `/stats`, `/pause`, затем `/resume`.
- [ ] Выполните `/diagnostics` и проверьте время цикла, найденные вакансии,
  дубли, причины отказов, карточки, ошибки и следующий запуск.
- [ ] Если карточек нет, убедитесь, что бот прислал ровно одну итоговую сводку.
- [ ] Остановите приложение через Ctrl+C.

## Резервная копия

- [ ] Создайте backup SQLite:

```bash
mkdir -p backups
sqlite3 agent.db ".backup 'backups/agent-backup.db'"
sqlite3 backups/agent-backup.db "PRAGMA integrity_check;"
```

- [ ] Убедитесь, что результат — `ok`.
- [ ] Не добавляйте backup в Git и храните его как персональные данные.

## Переход к индивидуальному подтверждению

- [ ] Прочитайте ограничения в README.
- [ ] Убедитесь, что dry-run не вызывал `application_failed` из-за селекторов.
- [ ] Уменьшите `MAX_APPLICATIONS_PER_DAY`, если пяти откликов много.
- [ ] Измените только:

```ini
APP_MODE=approval
ENABLE_REAL_APPLY=true
```

- [ ] Снова проверьте конфигурацию:

```bash
python3 main.py --check-config
```

- [ ] Запустите `python3 main.py`.
- [ ] Для каждой карточки отдельно проверьте ссылку, компанию, тезисы
      `Почему мне подходит`, confidence и сопроводительное письмо.
- [ ] При необходимости нажмите `✏️ Изменить письмо`: меню содержит
      `✍️ Изменить вручную`, `✂️ Короче`, `💼 Профессиональнее`, `🗣 Проще`,
      `🎯 Конкретнее` и `↩️ Назад`.
      В ручном режиме следующее обычное сообщение полностью заменяет письмо после
      проверки. Для ручного ввода выберите `✍️ Изменить вручную`. Режимы LLM
      отправляют отдельное сообщение с черновиком: сохраните его только через
      `✅ Сохранить` или отбросьте через `↩️ Отменить`.
- [ ] Помните: редактирование не подтверждает и не отправляет отклик. Незавершённая
      сессия редактора исчезает после перезапуска, но `pending_approval`-карточка
      и сохранённое письмо остаются в SQLite.
- [ ] Нажимайте `Откликнуться` только осознанно; `Пропустить` безопасно завершает
  обработку карточки. У ожидающей карточки нет TTL. `APPROVAL_TTL_MINUTES`
  (по умолчанию 30 минут) ограничивает только одноразовое разрешение, созданное
  явным нажатием `Откликнуться` и повторно проверяемое перед физической отправкой;
  оно не может быть принято от другого Telegram ID.

## Если что-то пошло не так

- [ ] Выполните `/pause`.
- [ ] Посмотрите `agent.log`, не публикуя его целиком.
- [ ] Проверьте `/pending`, `/stats` и `/diagnostics`.
- [ ] Если circuit breaker поставил агент на паузу, сначала устраните указанную
  причину и только затем выполните `/resume`.
- [ ] Если статус остался `applying`, сначала вручную проверьте HH.ru. Не
  запускайте повторный отклик автоматически.
- [ ] Для нового входа остановите приложение и сохраните старый профиль:

```bash
mv .browser-profile .browser-profile.backup
```

- [ ] Запустите снова с `BROWSER_HEADLESS=false`.
