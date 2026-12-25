import re

import pytest

from app.backend.parsers.filters.functions import matches, normalize


# -------------------- normalize --------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("ёлка", "елка"),
        ("ЁЛКА", "ЕЛКА"),
        ("Ёж и ёж", "Еж и еж"),
        ("Шкаф управления", "Шкаф управления"),
        ("Поставка 10 кВ, 0,4 кВ", "Поставка 10 кВ, 0,4 кВ"),
    ],
)
def test_normalize_replaces_yo_without_changing_case(text, expected):
    assert normalize(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("  Шкаф   управления  ", "Шкаф управления"),
        ("Шкаф\tуправления\n10 кВ", "Шкаф управления 10 кВ"),
        ("Шкаф\r\nуправления", "Шкаф управления"),
        ("Шкаф\u00a0управления", "Шкаф управления"),
        ("Шкаф\u2003управления\u202f10 кВ", "Шкаф управления 10 кВ"),
        ("  \tЁж\n\u00a0управляет\r  ", "Еж управляет"),
    ],
)
def test_normalize_collapses_whitespace_and_strips_edges(text, expected):
    assert normalize(text) == expected


@pytest.mark.parametrize("text", [None, "", "   ", "\t\n\r\u00a0"])
def test_normalize_returns_empty_string_for_missing_or_blank_text(text):
    assert normalize(text) == ""


@pytest.mark.parametrize(
    "value, expected",
    [
        (0, "0"),
        (42, "42"),
        (-15, "-15"),
        (0.0, "0.0"),
        (10.5, "10.5"),
        (False, "False"),
        (True, "True"),
    ],
)
def test_normalize_converts_non_string_values_without_losing_falsey_values(
        value, expected
):
    assert normalize(value) == expected


def test_normalize_is_idempotent():
    text = "  Ёж\tи\nшкаф\u00a0  "
    normalized = normalize(text)

    assert normalized == "Еж и шкаф"
    assert normalize(normalized) == normalized


def test_normalize_propagates_error_when_string_conversion_fails():
    class InvalidValue:
        def __str__(self):
            raise ValueError("Invalid value")

    with pytest.raises(ValueError, match="Invalid value"):
        normalize(InvalidValue())


# -------------------- matches --------------------


def test_matches_returns_only_patterns_that_match_text():
    patterns = [
        re.compile("шкаф"),
        re.compile("насос"),
        re.compile("управлен"),
    ]

    assert matches(patterns, "Поставка шкафа управления") == [
        "шкаф",
        "управлен",
    ]


def test_matches_searches_inside_text_not_only_at_start():
    pattern = re.compile("шкаф")

    assert matches([pattern], "Поставка шкафа") == ["шкаф"]


def test_matches_returns_regex_sources_instead_of_matched_fragments():
    pattern = re.compile(r"шкаф[а-яё]*")

    assert matches([pattern], "Поставка шкафов") == [pattern.pattern]


def test_matches_preserves_original_pattern_order():
    patterns = [re.compile("щит"), re.compile("шкаф")]

    assert matches(patterns, "шкаф и щит") == ["щит", "шкаф"]


def test_matches_returns_each_pattern_once_for_multiple_occurrences():
    assert matches([re.compile("шкаф")], "шкаф, шкаф, шкаф") == ["шкаф"]


def test_matches_preserves_duplicate_patterns_from_input():
    patterns = [re.compile("шкаф"), re.compile("шкаф")]

    assert matches(patterns, "шкаф") == ["шкаф", "шкаф"]


def test_matches_respects_case_insensitive_regex_flag():
    patterns = [re.compile("шкаф", re.IGNORECASE)]

    assert matches(patterns, "ШКАФ") == ["шкаф"]


def test_matches_respects_case_sensitive_patterns():
    assert matches([re.compile("шкаф")], "ШКАФ") == []


def test_matches_returns_empty_list_when_nothing_matches():
    patterns = [re.compile("насос"), re.compile("чиллер")]

    assert matches(patterns, "Поставка шкафов") == []


def test_matches_returns_empty_list_for_empty_patterns():
    assert matches([], "Поставка шкафов") == []


def test_matches_returns_empty_list_for_empty_text_and_nonempty_pattern():
    assert matches([re.compile("шкаф")], "") == []


def test_matches_supports_pattern_matching_empty_text():
    pattern = re.compile(r"^$")

    assert matches([pattern], "") == [pattern.pattern]


def test_matches_accepts_tuple_of_compiled_patterns():
    patterns = (re.compile("шкаф"), re.compile("щит"))

    assert matches(patterns, "шкаф и щит") == ["шкаф", "щит"]


def test_matches_accepts_generator_of_compiled_patterns():
    patterns = (re.compile(value) for value in ("шкаф", "насос"))

    assert matches(patterns, "Поставка шкафа") == ["шкаф"]


@pytest.mark.parametrize("text", [None, 42, False, b"test"])
def test_matches_raises_type_error_for_invalid_text_type(text):
    with pytest.raises(TypeError):
        matches([re.compile("шкаф")], text)


@pytest.mark.parametrize("pattern", ["шкаф", None, 42])
def test_matches_raises_attribute_error_for_uncompiled_pattern(pattern):
    with pytest.raises(AttributeError):
        matches([pattern], "шкаф")


def test_matches_works_with_normalized_text():
    text = normalize("  Ёмкость\nи\tшкаф  ")
    patterns = [
        re.compile(r"емкост[а-яё]*", re.IGNORECASE),
        re.compile(r"шкаф[а-яё]*"),
    ]

    assert matches(patterns, text) == [
        patterns[0].pattern,
        patterns[1].pattern,
    ]
