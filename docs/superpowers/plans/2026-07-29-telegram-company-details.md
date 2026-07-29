# Реализация блока компании и рейтинга в Telegram

> **Для agentic workers:** ОБЯЗАТЕЛЬНЫЙ SUB-SKILL: использовать `superpowers:subagent-driven-development` (рекомендуется) либо `superpowers:executing-plans` и выполнять план по задачам. Шаги используют checkbox (`- [ ]`).

**Цель:** Показывать в Telegram Rich Message раскрываемый блок с компанией, рейтингом HH, числом отзывов, форматом и занятостью без влияния этих справочных данных на фильтрацию и approval.

**Архитектура:** `HHClient.read_vacancy()` сохраняет ссылку работодателя и нормализованные условия. Только после положительного решения фильтра и LLM `process_vacancy()` вызывает одно необязательное чтение страницы работодателя. SQLite хранит данные для повторного показа карточки, а `TelegramService` строит одинаковую структуру Rich Message и HTML fallback.

**Технологии:** Python 3.14.5, Playwright-compatible async API через CloakBrowser backend, SQLite, aiogram Rich Messages, pytest.

## Общие ограничения

- Не выполнять реальный отклик и не нажимать кнопки HH во время разработки.
- Не обращаться к Telegram или Mistral в автоматических тестах.
- Рейтинг не участвует в фильтре, LLM-решении, дневном лимите или approval.
- Не открывать страницу работодателя для отклонённой вакансии.
- Не логировать HTML, описание вакансии, cookies, токены или полный URL с параметрами.
- Спецификации и планы писать на русском.

---

### Задача 1: Сохранение необязательных данных компании и условий

**Файлы:**
- Изменить: `database.py`
- Изменить: `tests/test_database.py`

**Интерфейсы:**
- Расширяет `Vacancy` полями `company_url: str`, `company_rating: float | None`, `company_reviews_count: int | None`, `employment_form: str`, `work_format: str`.
- Расширяет `Database.discover(...)` необязательными аргументами условий и URL компании.
- Создаёт `Database.store_company_details(job_id: str, rating: float | None, reviews_count: int | None) -> bool`.

- [x] Написать тест безопасной миграции существующей таблицы и сохранения новых полей.
- [x] Запустить `.venv/bin/python3 -m pytest -q tests/test_database.py` и увидеть падение из-за отсутствующих столбцов/интерфейса.
- [x] Добавить столбцы через существующую идемпотентную миграцию `ALTER TABLE ADD COLUMN`, не изменяя legacy-таблицу.
- [x] Реализовать сохранение и чтение новых полей.
- [x] Повторно запустить тесты базы до GREEN.

### Задача 2: Необязательное чтение рейтинга работодателя

**Файлы:**
- Изменить: `hh_client.py`
- Изменить: `tests/test_hh_client.py`

**Интерфейсы:**
- Расширяет `VacancyDetails.company_url: str`.
- Создаёт `CompanyDetails(rating: float | None, reviews_count: int | None)`.
- Создаёт `HHClient.read_company_details(company_url: str) -> CompanyDetails`.

- [x] Написать fake-page тесты для значений `3,4` и `14 отзывов`, отсутствующих данных и относительного URL работодателя.
- [x] Запустить `.venv/bin/python3 -m pytest -q tests/test_hh_client.py -k company` и увидеть RED.
- [x] Реализовать `urljoin`, безопасный разбор decimal comma и первого целого числа отзывов.
- [x] При ошибке возвращать пустой `CompanyDetails`, логируя только тип события.
- [x] Запустить весь `tests/test_hh_client.py` до GREEN.

### Задача 3: Поток обработки и Telegram Rich Message

**Файлы:**
- Изменить: `main.py`
- Изменить: `tg_bot.py`
- Изменить: `tests/test_main.py`
- Изменить: `tests/test_tg_bot.py`
- Изменить: `README.md`

**Интерфейсы:**
- `process_vacancy()` читает рейтинг только после положительного `suitable`, `role_match` и `seniority`.
- `TelegramService._rich_card()` использует один `InputRichBlockDetails(summary="Компания и условия", ...)`.
- `_html_card()` повторяет поля в том же порядке.

- [x] Написать тест, что LLM/filter reject не вызывает чтение компании, а подходящая вакансия вызывает его один раз и сохраняет результат.
- [x] Написать тесты Rich Message/HTML для полного и отсутствующего рейтинга, экранирования и сохранения кнопок.
- [x] Запустить целевые тесты и увидеть RED.
- [x] Реализовать минимальную оркестрацию и карточку варианта B.
- [x] Обновить README фактическим отображением и необязательностью рейтинга.
- [x] Запустить целевые тесты до GREEN.

### Задача 4: Полная безопасная проверка

**Файлы:**
- Проверить все изменённые файлы.

- [x] Выполнить `.venv/bin/python3 -m compileall -q .`.
- [x] Выполнить `.venv/bin/python3 -m pytest -q`.
- [x] Выполнить `.venv/bin/python3 -m pip check`.
- [x] Выполнить `.venv/bin/python3 main.py --check-config`.
- [x] Выполнить `git diff --check` и аудит `submit_application(`.
- [x] Зафиксировать, что live-проверка только читала одну вакансию и работодателя через CloakBrowser, без Telegram, LLM и отклика.
