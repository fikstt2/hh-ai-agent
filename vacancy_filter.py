import re


DEFAULT_STOP_WORDS = (
    "senior",
    "сеньор",
    "middle",
    "мидл",
    "lead",
    "head",
    "cto",
    "архитектор",
    "директор",
    "руководитель",
    "дизайнер",
    "маркетолог",
    "риелтор",
)


def title_rejection_reason(
    title: str, excluded_positions: tuple[str, ...]
) -> str | None:
    normalized = " ".join(title.casefold().split())
    for phrase in (*DEFAULT_STOP_WORDS, *excluded_positions):
        term = " ".join(phrase.casefold().split())
        if term and re.search(rf"(?<!\w){re.escape(term)}(?!\w)", normalized):
            return phrase
    return None


def vacancy_rejection_reason(
    *,
    title: str,
    employment_form: str,
    work_format: str,
    location: str,
    hybrid_locations: tuple[str, ...],
    excluded_positions: tuple[str, ...],
    work_formats: tuple[str, ...] = ("REMOTE", "HYBRID"),
) -> str | None:
    if employment_form != "PART":
        return f"employment_form={employment_form}"
    if work_format not in work_formats:
        return f"work_format={work_format}"
    if work_format == "HYBRID":
        normalized_location = location.casefold()
        if not any(city.casefold() in normalized_location for city in hybrid_locations):
            return f"hybrid_location={location or 'unknown'}"
    rejection = title_rejection_reason(title, excluded_positions)
    return f"title={rejection}" if rejection else None
