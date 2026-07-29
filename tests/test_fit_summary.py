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


@pytest.mark.parametrize("text", ["_x_", "*x*", "~~x~~"])
def test_single_character_inline_markdown_is_dropped(text: str) -> None:
    assert normalize_fit_summary([{"category": "Навыки", "text": text}]) == (
        FIT_SUMMARY_FALLBACK
    )


@pytest.mark.parametrize(
    "text",
    ["---", "Заголовок\n---", "Заголовок\n===", "[опыт][ref]", "[опыт][]"],
)
def test_thematic_setext_and_reference_link_markdown_is_dropped(text: str) -> None:
    assert normalize_fit_summary([{"category": "Опыт", "text": text}]) == (
        FIT_SUMMARY_FALLBACK
    )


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
