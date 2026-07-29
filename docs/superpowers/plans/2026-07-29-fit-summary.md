# План реализации тезисного блока «Почему мне подходит»

> **Для агентных исполнителей:** ОБЯЗАТЕЛЬНЫЙ ПОДНАВЫК: использовать `superpowers:subagent-driven-development` (рекомендуется) или `superpowers:executing-plans` и выполнять план по задачам. Шаги отмечаются чекбоксами `- [ ]`.

**Цель:** Показывать в Telegram короткие тезисы о соответствии вакансии профилю, не используя эти тезисы как критерий фильтрации.

**Архитектура:** Один структурированный ответ LLM содержит строго проверяемое решение и необязательное недоверенное поле `fit_points`. Чистый локальный нормализатор преобразует только `fit_points` в `fit_summary`; SQLite хранит его отдельно от `llm_reason`, а Telegram отображает отдельными строками.

**Стек:** Python 3.13+, Pydantic 2, SQLite, aiogram, pytest.

## Общие ограничения

- `fit_points` и `fit_summary` никогда не меняют `suitable`, `role_match`, `seniority`, `confidence` или статус фильтрации.
- Разрешённые категории: `Опыт`, `Навыки`, `Задачи`, `Формат`, `Локация`.
- Один тезис содержит не более 140 символов текста; весь блок — не более 500 символов.
- Строки не обрезаются посередине; Markdown и неизвестные категории отбрасываются.
- При нуле тезисов показывается `Цель: вакансия соответствует моему направлению развития.`; при одном тезисе эта строка добавляется второй.
- Не добавлять зависимости и не обращаться к реальным HH.ru, Telegram или LLM API.
- Не менять `approval.py`, физическую отправку в `hh_client.py` и существующие защитные проверки.
- Коммиты выполняются только после отдельного явного разрешения пользователя.

---

### Task 1: Чистая нормализация информационных тезисов

**Файлы:**
- Создать: `fit_summary.py`
- Создать: `tests/test_fit_summary.py`

**Интерфейсы:**
- Принимает: `normalize_fit_summary(raw: object) -> str`, где `raw` — недоверенное значение из LLM.
- Возвращает: готовые строки `Категория: текст`, разделённые `\n`, либо `FIT_SUMMARY_FALLBACK`.
- Экспортирует: `FIT_CATEGORIES`, `FIT_SUMMARY_FALLBACK`, `normalize_fit_summary`.

- [ ] **Шаг 1: Написать падающие тесты нормализатора**

```python
import pytest

from fit_summary import FIT_SUMMARY_FALLBACK, normalize_fit_summary


def test_two_valid_points_are_rendered_without_fallback() -> None:
    assert normalize_fit_summary(
        [
            {"category": "Опыт", "text": "backend-сервисы и хакатоны."},
            {"category": "Формат", "text": "частичная удалённая занятость."},
        ]
    ) == (
        "Опыт: backend-сервисы и хакатоны.\n"
        "Формат: частичная удалённая занятость."
    )


def test_one_valid_point_gets_neutral_fallback() -> None:
    assert normalize_fit_summary(
        [{"category": "Навыки", "text": "Python и REST API."}]
    ) == f"Навыки: Python и REST API.\n{FIT_SUMMARY_FALLBACK}"


@pytest.mark.parametrize("raw", [None, "text", {}, 42, [None]])
def test_invalid_or_empty_points_use_fallback(raw: object) -> None:
    assert normalize_fit_summary(raw) == FIT_SUMMARY_FALLBACK


def test_invalid_duplicate_markdown_and_long_points_are_dropped() -> None:
    result = normalize_fit_summary(
        [
            {"category": "Компания", "text": "известный бренд"},
            {"category": "Опыт", "text": "backend-сервисы"},
            {"category": "Опыт", "text": "повтор"},
            {"category": "Навыки", "text": "**Python**"},
            {"category": "Задачи", "text": "x" * 141},
        ]
    )
    assert result == f"Опыт: backend-сервисы\n{FIT_SUMMARY_FALLBACK}"


def test_summary_keeps_only_complete_lines_within_total_limit() -> None:
    result = normalize_fit_summary(
        [
            {"category": category, "text": char * 140}
            for category, char in zip(
                ("Опыт", "Навыки", "Задачи", "Формат"), "abcd", strict=True
            )
        ]
    )
    assert len(result) <= 500
    assert result.splitlines() == [
        f"Опыт: {'a' * 140}",
        f"Навыки: {'b' * 140}",
        f"Задачи: {'c' * 140}",
    ]
```

- [ ] **Шаг 2: Запустить тест и подтвердить ожидаемое падение**

Команда:

```bash
pytest -q tests/test_fit_summary.py
```

Ожидается `ModuleNotFoundError: No module named 'fit_summary'`.

- [ ] **Шаг 3: Реализовать минимальный чистый нормализатор**

```python
from __future__ import annotations

import re


FIT_CATEGORIES = frozenset(("Опыт", "Навыки", "Задачи", "Формат", "Локация"))
FIT_SUMMARY_FALLBACK = "Цель: вакансия соответствует моему направлению развития."
FIT_POINT_MAX_LENGTH = 140
FIT_SUMMARY_MAX_LENGTH = 500
_MARKDOWN = re.compile(
    r"```|`|!?\[[^\]]*\]\([^)]+\)|"
    r"^\s{0,3}(?:#{1,6}|>|[-+*]|\d+[.)])\s+|"
    r"(?:\*{1,3}|_{1,3}|~{2})\S.+?\S(?:\*{1,3}|_{1,3}|~{2})",
    re.MULTILINE,
)


def normalize_fit_summary(raw: object) -> str:
    if not isinstance(raw, list):
        return FIT_SUMMARY_FALLBACK
    lines: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        category = item.get("category")
        text = item.get("text")
        if (
            not isinstance(category, str)
            or category not in FIT_CATEGORIES
            or category in seen
            or not isinstance(text, str)
            or _MARKDOWN.search(text)
        ):
            continue
        text = " ".join(text.split())
        if not text or len(text) > FIT_POINT_MAX_LENGTH:
            continue
        line = f"{category}: {text}"
        candidate = "\n".join((*lines, line))
        if len(candidate) > FIT_SUMMARY_MAX_LENGTH:
            continue
        lines.append(line)
        seen.add(category)
        if len(lines) == 4:
            break
    if not lines:
        return FIT_SUMMARY_FALLBACK
    if len(lines) == 1:
        lines.append(FIT_SUMMARY_FALLBACK)
    return "\n".join(lines)
```

- [ ] **Шаг 4: Запустить тесты нормализатора**

```bash
pytest -q tests/test_fit_summary.py
```

Ожидается: все тесты `tests/test_fit_summary.py` проходят.

- [ ] **Шаг 5: Подготовить отдельный коммит после разрешения пользователя**

```bash
git add fit_summary.py tests/test_fit_summary.py
git commit -m "Add display-only vacancy fit summaries"
```

---

### Task 2: Отделить тезисы от решения LLM

**Файлы:**
- Изменить: `ai_analyzer.py:7-247,332-350`
- Изменить: `tests/test_ai_analyzer.py:1-253`

**Интерфейсы:**
- Принимает: один структурированный JSON с обязательными полями решения и необязательным `fit_points` любого JSON-типа.
- Возвращает: `SuitabilityResult.fit_points: list[dict[str, Any]] | None`; основные поля остаются строго типизированными.
- Не вызывает: `normalize_fit_summary()` и не использует тезисы при принятии решения.

- [ ] **Шаг 1: Написать падающие тесты независимости решения**

Добавить `fit_points` в валидный пример и заменить тесты преобразования `reason`:

```python
@pytest.mark.parametrize("fit_points", [None, "broken", {"category": "Опыт"}, 42])
def test_invalid_fit_points_do_not_change_positive_decision(
    tmp_path: Path, fit_points: object
) -> None:
    raw = json.dumps(
        {
            "suitable": True,
            "role_match": True,
            "seniority": "junior",
            "confidence": 0.82,
            "reason": "Роль соответствует целевым ограничениям.",
            "fit_points": fit_points,
        },
        ensure_ascii=False,
    )
    vacancy_analyzer, _ = analyzer(tmp_path, [response(raw)])

    result = asyncio.run(vacancy_analyzer.assess("Developer", "Description"))

    assert result.suitable is True
    assert result.role_match is True
    assert result.seniority == "junior"
    assert result.fit_points is None


def test_fit_points_cannot_turn_negative_decision_positive(tmp_path: Path) -> None:
    raw = json.dumps(
        {
            "suitable": False,
            "role_match": False,
            "seniority": "other",
            "confidence": 0.2,
            "reason": "Направление не соответствует профилю.",
            "fit_points": [
                {"category": "Опыт", "text": "идеальное совпадение"}
            ],
        },
        ensure_ascii=False,
    )
    vacancy_analyzer, _ = analyzer(tmp_path, [response(raw)])

    result = asyncio.run(vacancy_analyzer.assess("Sales", "Description"))

    assert result.suitable is False
    assert result.role_match is False


def test_assessment_prompt_marks_fit_points_as_display_only(tmp_path: Path) -> None:
    vacancy_analyzer, adapter = analyzer(
        tmp_path,
        [
            response(
                '{"suitable":false,"role_match":false,"seniority":"other",'
                '"confidence":0.1,"reason":"Не подходит."}'
            )
        ],
    )

    asyncio.run(vacancy_analyzer.assess("Developer", "Description"))

    prompt = adapter.requests[0].system_instructions
    assert "fit_points are display-only" in prompt
    assert "two to four" in prompt
    assert "140 characters" in prompt
```

- [ ] **Шаг 2: Запустить новые тесты и увидеть падение**

```bash
pytest -q tests/test_ai_analyzer.py -k "fit_points or display_only"
```

Ожидается: падение из-за отсутствия `fit_points` в модели и новых требований в промпте.

- [ ] **Шаг 3: Расширить модель без усиления фильтра**

Изменить импорт и модель:

```python
from typing import Any, Literal


class SuitabilityResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    suitable: bool
    role_match: bool
    seniority: Literal["intern", "junior", "other", "unknown"]
    confidence: float = Field(ge=0, le=1)
    reason: str = Field(min_length=1, max_length=2000)
    fit_points: list[dict[str, Any]] | None = None

    @field_validator("fit_points", mode="before")
    @classmethod
    def tolerate_invalid_fit_points(cls, value: object) -> object:
        if not isinstance(value, list):
            return None
        return [item for item in value if isinstance(item, dict)]
```

Удалить `normalize_first_person()` и `_normalize_reason()`. В `assess()` убрать оба вызова `_normalize_reason()`: `reason` остаётся внутренним объяснением и проходит только существующие проверки непустого завершённого текста.

- [ ] **Шаг 4: Заменить эссеобразное требование промпта**

После правил `suitable` добавить точные инструкции:

```python
"Write reason as one concise complete Russian sentence explaining the filter "
"decision. For suitable vacancies, add fit_points with two to four concise "
"Russian items using only categories Опыт, Навыки, Задачи, Формат, Локация. "
"Each item must contain category and text of at most 140 characters. "
"fit_points are display-only: never use their presence, quality, or count to "
"change suitable, role_match, seniority, or confidence. Do not name the "
"candidate or write an essay. "
```

В повторном запросе сокращения оставить требование завершить `reason`; не добавлять проверку или повтор из-за `fit_points`.

- [ ] **Шаг 5: Обновить старые ожидания и прогнать модуль**

Удалить тесты `test_positive_reason_is_normalized_to_first_person` и `test_unconvertible_positive_reason_fails_closed`. Во всех прямых сравнениях `SuitabilityResult(...)` либо передать `fit_points=None`, либо полагаться на значение по умолчанию.

```bash
pytest -q tests/test_ai_analyzer.py
```

Ожидается: все тесты анализатора проходят; `NOT YES` и невалидные основные поля по-прежнему дают fail-closed результат.

- [ ] **Шаг 6: Подготовить отдельный коммит после разрешения пользователя**

```bash
git add ai_analyzer.py tests/test_ai_analyzer.py
git commit -m "Separate LLM fit points from filtering"
```

---

### Task 3: Хранить `fit_summary` отдельно и мигрировать SQLite

**Файлы:**
- Изменить: `database.py:26-52,128-238,328-400`
- Изменить: `tests/test_database.py:1-205`

**Интерфейсы:**
- Расширяет: `Vacancy.fit_summary: str`.
- Расширяет: `Database.store_analysis(..., fit_summary: str = "") -> bool`.
- Расширяет: `Database.request_approval(..., fit_summary: str = "") -> bool`.
- Мигрирует: `vacancies.fit_summary TEXT NOT NULL DEFAULT ''`.

- [ ] **Шаг 1: Написать падающий тест хранения и миграции**

```python
def test_fit_summary_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "agent.db"
    database = Database(path)
    database.init()
    discover(database, letter="")

    assert database.store_analysis(
        "job-1",
        cover_letter="Letter",
        llm_decision=True,
        llm_reason="Internal filter reason.",
        confidence=0.8,
        fit_summary="Опыт: backend-сервисы.\nФормат: удалённо.",
    )

    vacancy = Database(path).get("job-1")
    assert vacancy is not None
    assert vacancy.llm_reason == "Internal filter reason."
    assert vacancy.fit_summary == "Опыт: backend-сервисы.\nФормат: удалённо."
```

В `test_init_adds_company_columns_without_losing_existing_vacancy` после повторного `init()` добавить:

```python
assert vacancy.fit_summary == ""
```

- [ ] **Шаг 2: Запустить тесты и подтвердить падение**

```bash
pytest -q tests/test_database.py -k "fit_summary or adds_company_columns"
```

Ожидается: падение из-за отсутствия колонки, поля dataclass и аргумента метода.

- [ ] **Шаг 3: Добавить колонку и аддитивную миграцию**

В `Vacancy` после `llm_reason` добавить:

```python
fit_summary: str
```

В `CREATE TABLE vacancies` после `llm_reason` добавить:

```sql
fit_summary TEXT NOT NULL DEFAULT '',
```

В словарь `migrations` добавить:

```python
"fit_summary": "TEXT NOT NULL DEFAULT ''",
```

В `_vacancy()` добавить:

```python
fit_summary=row["fit_summary"],
```

- [ ] **Шаг 4: Сохранять поле в обоих рабочих режимах**

В `request_approval()` добавить keyword-only параметр `fit_summary: str = ""`, колонку `fit_summary = ?` и значение `fit_summary` в SQL-параметры.

В `store_analysis()` добавить keyword-only параметр `fit_summary: str = ""`, колонку `fit_summary = ?` и значение `fit_summary` в SQL-параметры.

Значение по умолчанию сохраняет совместимость существующих тестовых помощников и не подменяет старые данные догадкой.

- [ ] **Шаг 5: Запустить тесты базы**

```bash
pytest -q tests/test_database.py
```

Ожидается: все тесты проходят, включая сохранение legacy-таблицы `applied_jobs`.

- [ ] **Шаг 6: Подготовить отдельный коммит после разрешения пользователя**

```bash
git add database.py tests/test_database.py
git commit -m "Store vacancy fit summaries separately"
```

---

### Task 4: Передать тезисы в SQLite и Telegram

**Файлы:**
- Изменить: `main.py:20-24,101-157`
- Изменить: `tg_bot.py:277-345`
- Изменить: `tests/test_main.py:47-88,125-175,475-501`
- Изменить: `tests/test_tg_bot.py:103-252`

**Интерфейсы:**
- Использует: `normalize_fit_summary(suitability.fit_points) -> str` только после положительного решения.
- Использует: `Vacancy.fit_summary` для Rich Message и HTML fallback.
- Не использует: `llm_reason` как видимый текст блока «Почему мне подходит».

- [ ] **Шаг 1: Написать падающие интеграционные тесты основного потока**

В `FakeAnalyzer.assess()` вернуть:

```python
return SuitabilityResult(
    suitable=True,
    role_match=True,
    seniority="junior",
    confidence=0.91,
    reason="Internal filter reason.",
    fit_points=[
        {"category": "Опыт", "text": "backend-сервисы."},
        {"category": "Формат", "text": "частичная удалённая занятость."},
    ],
)
```

В тестах `dry_run` и `approval` проверить:

```python
assert vacancy.llm_reason == "Internal filter reason."
assert vacancy.fit_summary == (
    "Опыт: backend-сервисы.\nФормат: частичная удалённая занятость."
)
```

В `DecisionAnalyzer` добавить положительные `fit_points`, а в
`test_role_or_seniority_mismatch_is_rejected_without_preview` проверить:

```python
vacancy = database.get(SUMMARY.id)
assert vacancy.status is VacancyStatus.REJECTED_BY_LLM
assert vacancy.fit_summary == ""
```

- [ ] **Шаг 2: Запустить интеграционные тесты и увидеть падение**

```bash
pytest -q tests/test_main.py -k "dry_run_records or approval_mode_records or role_or_seniority"
```

Ожидается: `fit_summary` не сохранён.

- [ ] **Шаг 3: Нормализовать только после положительного решения и сохранить**

Добавить импорт:

```python
from fit_summary import normalize_fit_summary
```

Сразу после ветки `REJECTED_BY_LLM` вычислить:

```python
fit_summary = normalize_fit_summary(suitability.fit_points)
```

Передать `fit_summary=fit_summary` в `database.store_analysis()` и
`database.request_approval()`. Не передавать его в ветку отклонения.

- [ ] **Шаг 4: Подготовить тестовые данные Telegram**

Расширить `add_preview_vacancy()` необязательным параметром
`fit_summary: str` и передать в `request_approval()`:

```python
fit_summary=(
    "Опыт: backend-сервисы.\n"
    "Формат: частичная удалённая занятость."
),
```

Заменить `test_rich_preview_explains_why_it_fits_me` проверками заголовка и обеих строк. В HTML fallback проверить, что виден `fit_summary`, а `Relevant & local` не показан. Добавить тест старой пустой записи:

```python
def test_empty_fit_summary_uses_neutral_fallback(tmp_path: Path) -> None:
    telegram, database, _, bot = service(tmp_path, "dry_run")
    add_preview_vacancy(database, fit_summary="")

    asyncio.run(telegram.send_preview(database.get("job-1"), include_actions=False))

    assert "Цель: вакансия соответствует моему направлению развития." in repr(
        bot.rich_messages[0]["rich_message"].blocks
    )
```

- [ ] **Шаг 5: Отобразить отдельные тезисы в Rich Message и HTML**

Добавить импорт:

```python
from fit_summary import FIT_SUMMARY_FALLBACK
```

Добавить в `TelegramService`:

```python
@staticmethod
def _fit_lines(vacancy: Vacancy) -> list[str]:
    return (vacancy.fit_summary or FIT_SUMMARY_FALLBACK).splitlines()
```

В `_rich_card()` заменить абзац с `vacancy.llm_reason` на заголовок и отдельные абзацы:

```python
InputRichBlockSectionHeading(text="Почему мне подходит", size=3),
*[
    InputRichBlockParagraph(
        text=[RichTextBold(text=f"{category}: "), value]
    )
    for line in cls._fit_lines(vacancy)
    for category, separator, value in [line.partition(": ")]
    if separator
],
```

В `_html_card()` сформировать безопасный текст:

```python
fit_text = "\n".join(html.escape(line) for line in cls._fit_lines(vacancy))
```

И вывести:

```python
f"<b>Почему мне подходит</b>\n{fit_text}\n"
```

- [ ] **Шаг 6: Запустить тесты потока и Telegram**

```bash
pytest -q tests/test_main.py tests/test_tg_bot.py
```

Ожидается: все тесты проходят; Rich Message и HTML показывают одинаковые тезисы.

- [ ] **Шаг 7: Подготовить отдельный коммит после разрешения пользователя**

```bash
git add main.py tg_bot.py tests/test_main.py tests/test_tg_bot.py
git commit -m "Show concise vacancy fit summaries in Telegram"
```

---

### Task 5: Синхронизировать документацию и выполнить полную проверку

**Файлы:**
- Изменить: `README.md:55-68,347`
- Изменить: `SETUP_CHECKLIST.md:256`
- Проверить: `.gitignore`

**Интерфейсы:**
- Документирует: разделение внутреннего `llm_reason` и информационного `fit_summary`.
- Не меняет: команды безопасного запуска и настройки approval.

- [ ] **Шаг 1: Обновить README**

Заменить описание положительного объяснения текстом:

```text
Один ответ модели содержит решение фильтра и необязательные информационные
тезисы. Решение проверяется отдельно. Тезисы нормализуются локально, хранятся в
`fit_summary` и показываются в блоке `Почему мне подходит`; их отсутствие или
ошибка не меняют результат фильтрации. Сопроводительное письмо содержит
приветствие и обычные абзацы; Markdown локально преобразуется в plain text до
проверок ссылок, длины и безопасности.
```

В контрольном списке карточки заменить «объяснение» на «тезисы `Почему мне подходит`».

- [ ] **Шаг 2: Обновить `SETUP_CHECKLIST.md`**

Заменить строку проверки карточки на:

```text
- [ ] Для каждой карточки отдельно проверьте ссылку, компанию, тезисы
      `Почему мне подходит`, confidence и сопроводительное письмо.
```

- [ ] **Шаг 3: Проверить отсутствие runtime-файлов в Git**

```bash
git status --short
git check-ignore .env profile.yaml state.json agent.db .browser-profile
```

Ожидается: конфигурация, база и browser profile игнорируются; в diff только файлы этого плана.

- [ ] **Шаг 4: Выполнить статическую и полную тестовую проверку**

```bash
python3 -m compileall .
pytest -q
git diff --check
```

Ожидается: compileall без ошибок, весь pytest suite проходит, `git diff --check` не сообщает проблем.

- [ ] **Шаг 5: Проверить, что защитная граница отправки не затронута**

```bash
git diff -- approval.py hh_client.py browser_backend.py
pytest -q tests/test_approval.py tests/test_hh_client.py tests/test_browser_backend.py
```

Ожидается: diff для трёх защищённых файлов пуст; все защитные тесты проходят без реальных сетевых обращений.

- [ ] **Шаг 6: Подготовить документационный коммит после разрешения пользователя**

```bash
git add README.md SETUP_CHECKLIST.md docs/superpowers/specs/2026-07-29-fit-summary-design.md docs/superpowers/plans/2026-07-29-fit-summary.md
git commit -m "Document display-only fit summaries"
```
