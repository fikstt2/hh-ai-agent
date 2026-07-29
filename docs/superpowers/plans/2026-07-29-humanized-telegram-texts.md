# Естественные тексты и цветные кнопки Telegram: план реализации

> **Для agentic workers:** ОБЯЗАТЕЛЬНЫЙ SUB-SKILL: использовать `superpowers:subagent-driven-development` либо `superpowers:executing-plans` и выполнять план по задачам. Шаги используют checkbox (`- [ ]`).

**Цель:** Передавать Mistral компактную политику Humanizer, показывать объяснение от первого лица, преобразовывать сопроводительное письмо в plain text и применять согласованные цвета и эмодзи к Telegram-кнопкам.

**Архитектура:** `VacancyAnalyzer` остаётся единственной границей генерации и локально нормализует оба LLM-текста до записи в SQLite. `TelegramService` только отображает уже проверенные значения и задаёт нативные стили `InlineKeyboardButton`. Approval, HH-клиент и база разрешений не меняются.

**Технологии:** Python 3.14.5, Pydantic, aiogram, pytest, fake LLM provider и fake Telegram bot.

## Общие ограничения

- Не выполнять реальные запросы к Mistral, Telegram или HH.ru.
- Не инициировать реальный отклик.
- Не добавлять зависимости для обработки текста.
- Не передавать модели полный `SKILL.md`; использовать компактную политику Humanizer 2.9.1.
- Не менять `approval.py`, `hh_client.py`, TTL, лимиты или SQLite-переходы.
- Не создавать commit без отдельного разрешения пользователя.

---

### Задача 1: Humanizer и первое лицо в объяснении

**Файлы:**
- Изменить: `ai_analyzer.py`
- Изменить: `tests/test_ai_analyzer.py`

**Интерфейсы:**
- Создать константу `HUMANIZER_POLICY: str`.
- Создать `normalize_first_person(text: str, candidate_name: str) -> str`.
- `VacancyAnalyzer.assess(...)` возвращает `SuitabilityResult` с нормализованным `reason` либо существующий fail-closed результат.

- [ ] **Шаг 1: написать падающие тесты системной политики**

Проверить, что `system_instructions` запросов `vacancy_analysis` и
`cover_letter` содержат требования Humanizer: естественный конкретный текст,
только исходные факты, отсутствие рекламной лексики, Markdown и длинного тире.

```python
assert "Write natural, specific text" in request.system_instructions
assert "Do not invent facts" in request.system_instructions
assert "Do not use Markdown" in request.system_instructions
```

- [ ] **Шаг 2: написать падающий тест преобразования третьего лица**

Fake LLM возвращает:

```json
{
  "suitable": true,
  "role_match": true,
  "seniority": "junior",
  "confidence": 0.82,
  "reason": "Test Candidate соответствует требованиям. Его опыт подходит для задач вакансии."
}
```

Ожидание:

```python
assert result.reason == (
    "Я соответствую требованиям. Мой опыт подходит для задач вакансии."
)
```

Добавить отдельный тест, что необрабатываемая ссылка на кандидата без формы
первого лица возвращает `suitable=False` и `reason="Invalid model response."`.

- [ ] **Шаг 3: запустить RED**

```bash
.venv/bin/python3 -m pytest -q tests/test_ai_analyzer.py -k "humanizer or first_person"
```

Ожидание: тесты падают из-за отсутствия политики и нормализатора.

- [ ] **Шаг 4: реализовать минимальную политику и нормализатор**

Добавить одну общую строковую политику к обоим системным промптам. В
`normalize_first_person` использовать `re.sub` для подтверждённых шаблонов:

```python
replacements = (
    (rf"\b{re.escape(candidate_name)} соответствует\b", "Я соответствую"),
    (r"\b(?:Кандидат|Соискатель) соответствует\b", "Я соответствую"),
    (r"\bЕго опыт\b", "Мой опыт"),
    (r"\bУ него\b", "У меня"),
    (r"\bОн может\b", "Я могу"),
)
```

После замен потребовать хотя бы одну форму первого лица и заблокировать
оставшееся имя, `кандидат`, `соискатель`, `его опыт` или `у него`. Не пытаться
создавать универсальный морфологический движок.

- [ ] **Шаг 5: применить нормализатор до проверки длины reason**

Нормализовать результат первого и, если он выполняется, сокращающего запроса.
При пустом или остаточно третьеличном тексте вернуть `_invalid_result()`.

- [ ] **Шаг 6: запустить GREEN**

```bash
.venv/bin/python3 -m pytest -q tests/test_ai_analyzer.py
```

Ожидание: все тесты анализатора проходят.

### Задача 2: Plain-text нормализация сопроводительного письма

**Файлы:**
- Изменить: `ai_analyzer.py`
- Изменить: `tests/test_ai_analyzer.py`

**Интерфейсы:**
- Создать `plain_text(text: str) -> str`.
- Создать `_contains_markdown(text: str) -> bool` либо эквивалентную приватную проверку.
- `VacancyAnalyzer._safe_letter(raw: str) -> str` сначала нормализует текст, затем выполняет существующие проверки безопасности.

- [ ] **Шаг 1: заменить устаревшее ожидание для fenced Markdown**

Удалить fenced code из параметров теста, где он ожидался как полностью
отклонённый, и добавить отдельный падающий тест:

```python
raw = """```markdown
# Здравствуйте!

**Мне интересна** вакансия.
- Я работал с Python.
Подробнее: [GitHub](https://allowed.example/profile)
```"""
assert letter == (
    "Здравствуйте!\n\nМне интересна вакансия.\n"
    "Я работал с Python.\nПодробнее: GitHub (https://allowed.example/profile)"
)
```

В тестовом профиле явно задать этот URL как `candidate.github_url`.

- [ ] **Шаг 2: написать падающие тесты сохранения абзацев и безопасности**

Проверить замену `—` и `–`, снятие inline backticks и отсутствие Markdown-
маркеров в результате. Отдельно проверить, что `[сайт](https://evil.example)`
после преобразования остаётся запрещённой ссылкой и письмо возвращается пустым.

- [ ] **Шаг 3: запустить RED**

```bash
.venv/bin/python3 -m pytest -q tests/test_ai_analyzer.py -k "plain_text or markdown"
```

Ожидание: Markdown по-прежнему отклоняется или сохраняется без нормализации.

- [ ] **Шаг 4: реализовать нормализацию стандартной библиотекой**

Последовательно:

```python
text = re.sub(r"\A```(?:\w+)?\s*|\s*```\Z", "", text.strip())
text = re.sub(r"`([^`\n]+)`", r"\1", text)
text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", text)
text = re.sub(r"(?m)^\s{0,3}(?:#{1,6}|>|[-+*]|\d+[.)])\s+", "", text)
text = re.sub(r"([*_]{1,3})(?=\S)(.+?)(?<=\S)\1", r"\2", text)
text = re.sub(r"\s*[—–]\s*", ", ", text)
```

Схлопнуть пробелы внутри строк, сохранить один пустой разделитель между
абзацами и удалить остаточные ограждения. После преобразования вызвать
существующую проверку разрешённых URL и prompt-injection.

- [ ] **Шаг 5: добавить остаточную проверку Markdown**

Блокировать оставшиеся fenced/inline code, Markdown-ссылки, заголовки, цитаты,
списки и парные маркеры выделения. Обычные дефисы внутри слов и обычные точки в
предложениях не считать Markdown.

- [ ] **Шаг 6: запустить GREEN**

```bash
.venv/bin/python3 -m pytest -q tests/test_ai_analyzer.py
```

Ожидание: все тесты анализатора проходят, включая прежние проверки ссылок,
длины и незавершённого текста.

### Задача 3: Заголовок и цветные Telegram-кнопки

**Файлы:**
- Изменить: `tg_bot.py`
- Изменить: `tests/test_tg_bot.py`
- Изменить: `README.md`

**Интерфейсы:**
- `TelegramService.send_preview(...)` создаёт две `InlineKeyboardButton` с полем `style`.
- `_rich_card(...)` и `_html_card(...)` используют заголовок `Почему мне подходит`.

- [ ] **Шаг 1: изменить тест кнопок и увидеть RED**

```python
assert [button.text for button in buttons] == [
    "✅ Откликнуться",
    "⏭ Пропустить",
]
assert [button.style for button in buttons] == ["success", "danger"]
assert [button.callback_data for button in buttons] == [
    "apply:job-1",
    "skip:job-1",
]
```

Существующий dry-run тест продолжает требовать `reply_markup is None`.

- [ ] **Шаг 2: добавить падающие проверки нового заголовка**

В Rich Message найти paragraph с `RichTextBold(text="Почему мне подходит: ")`.
В HTML fallback проверить строку `Почему мне подходит:` и отсутствие старого
`Почему подходит:`.

- [ ] **Шаг 3: запустить RED**

```bash
.venv/bin/python3 -m pytest -q tests/test_tg_bot.py -k "buttons or why_it_fits or rich_rejection"
```

Ожидание: старые тексты кнопок, пустые стили и старый заголовок вызывают падение.

- [ ] **Шаг 4: реализовать минимальное изменение Telegram**

```python
InlineKeyboardButton(
    text="✅ Откликнуться",
    style="success",
    callback_data=f"apply:{vacancy.id}",
)
InlineKeyboardButton(
    text="⏭ Пропустить",
    style="danger",
    callback_data=f"skip:{vacancy.id}",
)
```

Заменить только отображаемый заголовок в Rich и HTML. Callback handlers и
значения `callback_data` не менять.

- [ ] **Шаг 5: обновить README**

Описать первое лицо, Humanizer-политику, plain-text письмо и цвета кнопок.
Явно указать, что отображение цвета зависит от актуального клиента Telegram,
а callback работает независимо от визуального стиля.

- [ ] **Шаг 6: запустить GREEN**

```bash
.venv/bin/python3 -m pytest -q tests/test_tg_bot.py
```

Ожидание: все Telegram-тесты проходят.

### Задача 4: Полная безопасная проверка

**Файлы:**
- Проверить все изменённые файлы.

- [ ] **Шаг 1: проверить компиляцию и unit-тесты**

```bash
.venv/bin/python3 -m compileall -q .
.venv/bin/python3 -m pytest -q
```

- [ ] **Шаг 2: проверить зависимости и конфигурацию**

```bash
.venv/bin/python3 -m pip check
.venv/bin/python3 main.py --check-config
```

- [ ] **Шаг 3: проверить diff и границы безопасности**

```bash
git diff --check
git diff -- approval.py hh_client.py
rg -n "submit_application\(" --glob '*.py'
```

`approval.py` и `hh_client.py` не должны получить изменения в этой задаче.
Физическая отправка не запускается.
