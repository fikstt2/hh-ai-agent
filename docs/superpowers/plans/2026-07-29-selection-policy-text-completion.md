# Реализация правил отбора и завершённого текста LLM

> **Для agentic workers:** ОБЯЗАТЕЛЬНЫЙ SUB-SKILL: использовать `superpowers:subagent-driven-development` (рекомендуется) либо `superpowers:executing-plans` и выполнять план по задачам. Для шагов используется синтаксис checkbox (`- [ ]`).

**Цель:** Отбирать только частичные junior/стажёрские вакансии по согласованным направлениям и географии, а также исключить обрыв объяснений и писем посреди текста.

**Архитектура:** Объективные ограничения проверяются в `vacancy_filter.py` по нормализованным метаданным, которые извлекает только `HHClient`. LLM возвращает отдельные признаки соответствия направления и уровня; код повторно проверяет их. Общий помощник завершённого текста используется объяснением и письмом, разрешая не более одного дополнительного запроса на сокращение.

**Технологии:** Python 3.14.5, Playwright-compatible page API, Pydantic 2, SQLite, pytest.

## Общие ограничения

- Не обращаться к реальным HH.ru, Telegram или Mistral в автоматических тестах.
- Не отправлять реальные отклики во время реализации и проверки.
- `approval.py` остаётся единственным компонентом, инициирующим физическую отправку.
- `APP_MODE=approval`, `ENABLE_REAL_APPLY=false` и локальный headless-режим не ослабляются.
- Не создавать commit, push или PR без отдельного разрешения пользователя.
- Спецификации писать на русском в соответствии с `AGENTS.md`.

---

### Задача 1: Явная конфигурация персональных правил

**Файлы:**
- Изменить: `config.py`
- Изменить: `profile.example.yaml`
- Изменить: `tests/test_config.py`

**Интерфейсы:**
- Создаёт: `CandidateProfile.target_levels: tuple[str, ...]`.
- Создаёт: `HHProfile.employment_forms`, `HHProfile.work_formats`, `HHProfile.hybrid_locations` как `tuple[str, ...]`.
- Допустимые значения: уровни `intern|junior`, занятость `PART`, форматы `REMOTE|HYBRID`.

- [ ] **Шаг 1: Написать падающие тесты конфигурации**

Добавить новые поля в `VALID_PROFILE` и проверки:

```python
assert settings.profile.candidate.target_levels == ("intern", "junior")
assert settings.profile.hh.employment_forms == ("PART",)
assert settings.profile.hh.work_formats == ("REMOTE", "HYBRID")
assert settings.profile.hh.hybrid_locations == ("Иннополис", "Казань")
```

Параметризованным тестом доказать понятную `ConfigError` для пустых списков и
неподдерживаемых значений.

- [ ] **Шаг 2: Подтвердить RED**

Команда: `.venv/bin/python3 -m pytest tests/test_config.py -q`

Ожидание: падение из-за отсутствующих полей dataclass и валидации.

- [ ] **Шаг 3: Реализовать минимальную загрузку и валидацию**

Расширить существующие dataclass и `load_settings()`. Нормализовать значения
уровней в lowercase, HH enum — в uppercase. Пустые или неизвестные значения
добавляют конкретную ошибку конфигурации и приводят к завершению без traceback.

В `profile.example.yaml` добавить пустые безопасные ключи:

```yaml
candidate:
  target_levels: []
hh:
  employment_forms: []
  work_formats: []
  hybrid_locations: []
```

- [ ] **Шаг 4: Подтвердить GREEN**

Команда: `.venv/bin/python3 -m pytest tests/test_config.py -q`

Ожидание: все тесты конфигурации проходят.

- [ ] **Шаг 5: Проверить diff без commit**

Команда: `git diff --check -- config.py profile.example.yaml tests/test_config.py`

---

### Задача 2: Нормализованные метаданные HH и поисковые параметры

**Файлы:**
- Изменить: `hh_client.py`
- Изменить: `tests/test_hh_client.py`

**Интерфейсы:**
- Расширяет: `VacancyDetails(..., employment_form="unknown", work_format="unknown", location="", experience="unknown")`.
- Создаёт: `normalize_employment_mode(text: str) -> tuple[str, str]`.
- Поиск читает `settings.profile.hh.employment_forms` и `work_formats` без изменения публичной сигнатуры `search_vacancies()`.

- [ ] **Шаг 1: Написать падающие тесты нормализации и URL**

Табличными тестами проверить:

```python
assert normalize_employment_mode("Частичная занятость, удаленная работа") == ("PART", "REMOTE")
assert normalize_employment_mode("Полная занятость, гибрид") == ("FULL", "HYBRID")
assert normalize_employment_mode("") == ("unknown", "unknown")
```

Fake page должен вернуть видимые значения селекторов. Проверить, что
`read_vacancy()` заполняет занятость, формат, местоположение и опыт. Отдельный
fake search page записывает URL; через `parse_qs` проверить:

```python
assert query["employment_form"] == ["PART"]
assert query["work_format"] == ["REMOTE", "HYBRID"]
```

- [ ] **Шаг 2: Подтвердить RED**

Команда: `.venv/bin/python3 -m pytest tests/test_hh_client.py -q`

Ожидание: отсутствуют функция нормализации, поля `VacancyDetails` и параметры URL.

- [ ] **Шаг 3: Реализовать минимальное извлечение**

Использовать только существующий page API и точные селекторы:

```python
employment_text = await visible_text(page, '[data-qa="common-employment-text"]')
work_format_text = await visible_text(page, '[data-qa="work-formats-text"]')
experience = await visible_text(page, '[data-qa="vacancy-experience"]')
location = await first_visible_text(
    page,
    ('[data-qa="vacancy-view-location"]', '[data-qa="vacancy-view-raw-address"]'),
)
```

Отсутствие метаданных возвращает `unknown` и логирует
`vacancy_metadata_unknown`, не меняя `PageState.VACANCY_LOADED` на CAPTCHA.
Добавить `employment_form` и `work_format` в параметры поиска через
`urlencode(..., doseq=True)`.

- [ ] **Шаг 4: Подтвердить GREEN**

Команда: `.venv/bin/python3 -m pytest tests/test_hh_client.py -q`

- [ ] **Шаг 5: Проверить diff без commit**

Команда: `git diff --check -- hh_client.py tests/test_hh_client.py`

---

### Задача 3: Детерминированная политика до LLM

**Файлы:**
- Изменить: `vacancy_filter.py`
- Изменить: `main.py`
- Изменить: `tests/test_hh_client.py`
- Изменить: `tests/test_main.py`

**Интерфейсы:**
- Сохраняет: `title_rejection_reason(title, excluded_positions) -> str | None`.
- Создаёт: `vacancy_rejection_reason(*, title, employment_form, work_format, location, hybrid_locations, excluded_positions) -> str | None`.
- `process_vacancy()` вызывает новую функцию до `VacancyAnalyzer.assess()`.

- [ ] **Шаг 1: Написать падающие тесты политики**

Проверить матрицу:

```python
assert title_rejection_reason("Backend-разработчик, Middle", ()) == "middle"
assert title_rejection_reason("Python Intern", ()) is None
assert title_rejection_reason("Менеджер по продажам", ()) is None
```

Для `vacancy_rejection_reason()` проверить `FULL`, `unknown`, `ON_SITE`,
`HYBRID` вне разрешённых городов и успешные `PART+REMOTE` и
`PART+HYBRID+Казань`.

В `test_main.py` использовать fake analyzer со счётчиком и доказать, что
несоответствие занятости сохраняет `rejected_by_filter` и не вызывает LLM.

- [ ] **Шаг 2: Подтвердить RED**

Команды:

```bash
.venv/bin/python3 -m pytest tests/test_hh_client.py -k 'title_filter or vacancy_policy' -q
.venv/bin/python3 -m pytest tests/test_main.py -k 'employment or policy' -q
```

- [ ] **Шаг 3: Реализовать минимальную политику**

Удалить из стандартных стоп-слов `стажер`, `intern`, `trainee`, `менеджер`.
Добавить `middle`, `мидл`, `senior`, `сеньор`, `lead`, `head`, `cto`,
`директор`, `руководитель`, `архитектор`. Сначала проверять занятость, затем
формат/город, затем заголовок. Диагностические причины не должны содержать
описание вакансии или персональные данные.

- [ ] **Шаг 4: Подтвердить GREEN**

Команды из шага 2 должны завершиться без ошибок.

- [ ] **Шаг 5: Проверить diff без commit**

Команда: `git diff --check -- vacancy_filter.py main.py tests/test_hh_client.py tests/test_main.py`

---

### Задача 4: Структурированное направление и junior-уровень

**Файлы:**
- Изменить: `ai_analyzer.py`
- Изменить: `main.py`
- Изменить: `tests/test_ai_analyzer.py`
- Изменить: `tests/test_main.py`

**Интерфейсы:**
- Расширяет: `SuitabilityResult` полями `role_match: bool` и `seniority: Literal["intern", "junior", "other", "unknown"]`.
- `VacancyAnalyzer.assess()` передаёт разрешённые роли и уровни из профиля.
- `process_vacancy()` допускает только `suitable and role_match and seniority in target_levels`.

- [ ] **Шаг 1: Написать падающие структурированные тесты**

Валидный JSON:

```json
{"suitable":true,"role_match":true,"seniority":"junior","confidence":0.82,"reason":"Требования соответствуют начальному уровню."}
```

Добавить невалидные/запрещённые случаи: отсутствующий `role_match`, неизвестное
значение enum, `role_match=false`, `seniority=other`. Проверить, что payload
содержит все разрешённые направления и `target_levels`, но не содержит секретов.
В `test_main.py` доказать, что даже `suitable=true` не создаёт preview при
`role_match=false` или `seniority=other`.

- [ ] **Шаг 2: Подтвердить RED**

Команды:

```bash
.venv/bin/python3 -m pytest tests/test_ai_analyzer.py -q
.venv/bin/python3 -m pytest tests/test_main.py -k 'role_match or seniority' -q
```

- [ ] **Шаг 3: Реализовать минимальную схему и повторную проверку**

Использовать `Literal` из stdlib `typing`. В системной инструкции явно указать:

```text
suitable=true разрешён только для role_match=true и seniority=intern|junior.
Неявный junior требует явного признака: без опыта, до одного года или entry level.
Требование 1–3 года без другого признака junior считается unknown.
```

В `main.py` проверять все три поля независимо от уверенности.

- [ ] **Шаг 4: Подтвердить GREEN**

Команды из шага 2 должны пройти.

- [ ] **Шаг 5: Проверить diff без commit**

Команда: `git diff --check -- ai_analyzer.py main.py tests/test_ai_analyzer.py tests/test_main.py`

---

### Задача 5: Завершённые объяснения и письма

**Файлы:**
- Изменить: `ai_analyzer.py`
- Изменить: `tests/test_ai_analyzer.py`

**Интерфейсы:**
- Создаёт: `complete_sentences(text: str, max_length: int) -> str`.
- Использует константу `REASON_MAX_LENGTH = 900` и schema limit 2000.
- `assess()` и `generate_cover_letter()` делают не более одного дополнительного запроса на сокращение.

- [ ] **Шаг 1: Написать падающие тесты границы предложения**

Проверить помощник:

```python
assert complete_sentences("Первое предложение. Второе оборва", 50) == "Первое предложение."
assert complete_sentences("Оборванный текст", 50) == ""
```

Fake provider должен вернуть сначала длинный/незавершённый, затем законченный
ответ; проверить ровно два запроса. Второй слишком длинный ответ должен быть
сокращён до последнего полного предложения. Отсутствие полного предложения
возвращает fail-closed результат и пустое письмо.

- [ ] **Шаг 2: Подтвердить RED**

Команда: `.venv/bin/python3 -m pytest tests/test_ai_analyzer.py -q`

Ожидание: текущий код режет письмо обычным срезом и не повторяет запрос.

- [ ] **Шаг 3: Реализовать общий минимальный помощник**

Использовать stdlib `re` и последнее окончание предложения в пределах лимита:

```python
matches = list(re.finditer(r'[.!?…](?:["»\)\]]*)', text[:max_length]))
return text[:matches[-1].end()].strip() if matches else ""
```

Первый завершённый ответ в пределах лимита возвращается без дополнительного
запроса. Для `finish_reason` со значением `length`/`max_tokens`, превышения
лимита или незавершённого окончания создать один второй запрос с инструкцией
сократить и закончить текст. Небезопасный текст по существующим правилам не
перегенерировать, а отклонять.

- [ ] **Шаг 4: Подтвердить GREEN**

Команда: `.venv/bin/python3 -m pytest tests/test_ai_analyzer.py -q`

- [ ] **Шаг 5: Проверить diff без commit**

Команда: `git diff --check -- ai_analyzer.py tests/test_ai_analyzer.py`

---

### Задача 6: Локальный профиль и документация

**Файлы:**
- Изменить локально, не отслеживать: `profile.yaml`
- Изменить: `README.md`

**Интерфейсы:**
- Локальный профиль содержит согласованные направления, запросы, уровни и HH enum.
- README объясняет жёсткую частичную занятость, junior/intern и безопасное поведение `unknown`.

- [ ] **Шаг 1: Обновить только несекретные поля локального профиля**

Установить:

```yaml
target_levels: ["intern", "junior"]
employment_forms: ["PART"]
work_formats: ["REMOTE", "HYBRID"]
hybrid_locations: ["Иннополис", "Казань"]
```

Расширить `desired_positions` и `search_queries` согласованными направлениями,
не меняя имя, образование, опыт, проекты, токены или название резюме.

Точные значения:

```yaml
candidate:
  desired_positions:
    - "Python Backend Developer"
    - "Менеджер по продажам"
    - "QA Automation Engineer"
    - "DevOps Engineer"
    - "Data Engineer"
    - "ML Engineer"
hh:
  search_queries:
    - "Python Backend Developer"
    - "Python разработчик"
    - "Менеджер по продажам"
    - "QA Automation"
    - "DevOps"
    - "Data Engineer"
    - "ML Engineer"
    - "Machine Learning Engineer"
  experience_filters: ["noExperience", "between1And3"]
```

- [ ] **Шаг 2: Обновить README**

Описать порядок: HH metadata → title guard → LLM role/seniority → complete text.
Указать, что неизвестная занятость/формат отклоняются и существующие записи
автоматически не переклассифицируются.

- [ ] **Шаг 3: Проверить локальную конфигурацию без запуска сервисов**

Команда должна вывести только несекретные поля отбора:

```bash
.venv/bin/python3 - <<'PY'
from config import load_settings
s = load_settings()
print(s.profile.candidate.target_levels)
print(s.profile.hh.employment_forms)
print(s.profile.hh.work_formats)
print(s.profile.hh.hybrid_locations)
PY
```

- [ ] **Шаг 4: Проверить diff и игнорирование**

Команды:

```bash
git diff --check -- README.md profile.example.yaml
git check-ignore -v profile.yaml .env .browser-profile
```

---

### Задача 7: Полная offline-проверка и аудит безопасности

**Файлы:**
- Проверить все изменённые файлы.

**Интерфейсы:**
- Не создаёт новых runtime-интерфейсов.

- [ ] **Шаг 1: Запустить полную проверку**

```bash
.venv/bin/python3 -m compileall -q .
.venv/bin/python3 -m pytest -q
.venv/bin/python3 -m pip check
.venv/bin/python3 main.py --check-config
.venv/bin/python3 -c 'import main, ai_analyzer, hh_client, vacancy_filter; print("imports_ok")'
```

- [ ] **Шаг 2: Проверить единственную точку отправки и секреты**

```bash
rg -n "submit_application\(" --glob '*.py'
git check-ignore -v .env profile.yaml .browser-profile
git ls-files .env profile.yaml state.json '.browser-profile*'
git diff --check
```

Ожидание: физическую отправку вызывает только `approval.py`; остальные
совпадения — определение низкоуровневого метода и тесты. Секретные и сессионные
файлы не отслеживаются.

- [ ] **Шаг 3: Зафиксировать непроверенные части**

В отчёте явно указать, что реальная выдача HH, актуальность селекторов на живой
странице, Telegram и Mistral не проверялись в рамках offline-тестов.
