"""Единые тесты для operations/regex/fields.py и operations/regex/rar.py.

Запуск: python -m pytest -v tests/parsers/docs/operations/regex/test_regex_functions.py
Все функции синхронные: используется обычный pytest, без asyncio, skip и xfail.
Регрессионные проверки в конце описывают ожидаемое поведение и выявляют дефекты.
"""

import pytest

from app.backend.parsers.docs.operations.regex import fields, rar
from app.backend.parsers.docs.schemas import RarAnalysisInfo
from app.backend.parsers.docs.operations.regex.zip import (
    is_zip_part_filename,
)


# -------------------- fields.py --------------------


@pytest.mark.parametrize("value", ["", " ", ";;; ", None])
def test_pick_longest_designer_returns_empty_string_when_no_names(value):
    assert fields.pick_longest_designer(value) == ""


@pytest.mark.parametrize("value, expected", [
    ("ООО «Альфа»", "ООО «Альфа»"),
    ("ООО «Альфа»; ПАО «Энергосервис»", "ПАО «Энергосервис»"),
    (" ПАО «Энергосервис» ; ; ООО «Альфа» ; ПАО «Энергосервис» ", "ПАО «Энергосервис»"),
    (" ; ООО «Проект» ; ; ", "ООО «Проект»"),
    ("ООО «Альфа»;ООО «Омега»", "ООО «Альфа»"),
])
def test_pick_longest_designer_selects_longest_trimmed_unique_name_and_keeps_first_on_tie(value, expected):
    assert fields.pick_longest_designer(value) == expected


@pytest.mark.parametrize("value, expected", [
    ('ООО "Энергопроект"', "ООО «Энергопроект»"),
    ("АО “Энергопроект”", "АО «Энергопроект»"),
    ("  ООО\u00a0« Проект »  ", "ООО «Проект»"),
    ("ООО\t«М - ЭНЕРГО»", "ООО «М-ЭНЕРГО»"),
    ("ООО «м энерго»", "ООО «М-ЭНЕРГО»"),
    ("ООО «М-ЭНЕРГО»", "ООО «М-ЭНЕРГО»"),
    ("общество  с ограниченной\nответственностью «Проект»", "Общество с Ограниченной Ответственностью «Проект»"),
    (" ; ООО «Проект»,.: ", "ООО «Проект»"),
    ("", ""),
    (None, ""),
])
def test_normalize_designer_name_normalizes_quotes_spacing_and_known_company_forms(value, expected):
    result = fields._normalize_designer_name(value)
    assert result == expected
    assert fields._normalize_designer_name(result) == expected


@pytest.mark.parametrize("value, expected", [
    ("  РАБОЧАЯ\u00a0ДОКУМЕНТАЦИЯ  ", "рабочая документация"),
    ("Рабочая\n\t  документация", "рабочая документация"),
    ("ЁЛКА ёж", "елка еж"),
    ("  Раздел № 1.\nОбъект  ", "раздел № 1. объект"),
    ("", ""),
    ("\t\n ", ""),
    (None, ""),
])
def test_normalize_for_title_check_normalizes_register_yo_and_whitespace(value, expected):
    result = fields.normalize_for_title_check(value)
    assert result == expected
    assert fields.normalize_for_title_check(result) == expected


@pytest.mark.parametrize("text", [
    "РАБОЧАЯ ДОКУМЕНТАЦИЯ",
    "Рабочая\nдокументация",
    "Рабочая\u00a0\tдокументация",
    "ООО «Проект»\nРабочая документация\n2026",
    "Рабочая документация. Том 1",
])
def test_is_working_documentation_title_page_recognizes_title_phrase(text):
    assert fields.is_working_documentation_title_page(text) is True


@pytest.mark.parametrize("text", [
    "", None, "  ", "Проектная документация", "Рабочий проект",
    "Техническая документация", "Договор поставки", "Документация рабочая",
])
def test_is_working_documentation_title_page_rejects_text_without_title_phrase(text):
    assert fields.is_working_documentation_title_page(text) is False


@pytest.mark.parametrize("text", [
    "ПЧ", "чп", "УПП", "scada", "ШУ",
    "Поставка ПЧ-01", "ШУ/УПП", "(SCADA)",
    "преобразователь частоты", "преобразователи переменной частоты",
    "устройство плавного пуска", "устройства с плавным пуском",
    "шкаф управления", "шкафы автоматического управления",
])
def test_check_availability_of_fields_from_text_detects_equipment_markers(text):
    assert fields.check_availability_of_fields_from_text(text) == "Есть"


@pytest.mark.parametrize("text", [
    "", "   ", "Поставка кабеля", "Описание технического задания",
    "Трансформатор силовой", "Протокол заседания комиссии",
    "Частотный диапазон", "Шкаф для хранения документов",
    "Система освещения здания",
])
def test_check_availability_of_fields_from_text_returns_netu_without_markers(text):
    assert fields.check_availability_of_fields_from_text(text) == "Нету"


@pytest.mark.parametrize("text, expected", [
    ("ООО «Энергопроект»", "ООО «Энергопроект»"),
    ('АО "Энергопроект"', "АО «Энергопроект»"),
    ("ПАО “Энергопроект”", "ПАО «Энергопроект»"),
    ("Общество с Ограниченной Ответственностью «Проект»", "Общество с Ограниченной Ответственностью «Проект»"),
    ("Общество с ограниченной ответственностью Энергопроект", "Общество с Ограниченной Ответственностью Энергопроект"),
    ("ООО Энергопроект", "ООО Энергопроект"),
    ("АО Энергопроект", "АО Энергопроект"),
    ("ПАО Энергопроект", "ПАО Энергопроект"),
    ("ООО\n«М - ЭНЕРГО»", "ООО «М-ЭНЕРГО»"),
    ("ООО\u00a0«Проект»", "ООО «Проект»"),
    ("Общество с Ограниченной Ответственностью\nЭнергопроект", "Общество с Ограниченной Ответственностью Энергопроект"),
    ("ООО «Проект»\nИНН 1234567890\nРабочая документация", "ООО «Проект»"),
    ("Заказчик: АО «Энерго»\nПроектировщик: ООО «Энергопроект»", "ООО «Энергопроект»"),
    ("ООО «Проект» ИНН 1234567890", "ООО «Проект»"),
    ("ООО «Проект»\nООО «Проект»\nПАО «Энергосервис»", "ПАО «Энергосервис»"),
])
def test_extract_designer_from_title_text_recognizes_company_forms_and_layouts(text, expected):
    assert fields.extract_designer_from_title_text(text) == expected


@pytest.mark.parametrize("text", [
    "", None, " \n\t", "Рабочая документация",
    "Генеральный директор Иванов И.И.", "ООО", "АО",
    "ИП Иванов Иван Иванович", "ИНН 1234567890",
    "ООО ИНН 1234567890", "ООО Генеральный директор",
])
def test_extract_designer_from_title_text_returns_empty_without_suitable_company(text):
    assert fields.extract_designer_from_title_text(text) == ""


def test_extract_designer_from_title_text_keeps_quoted_company_beyond_first_eight_lines():
    header = "\n".join(f"Строка {i}" for i in range(10))
    assert fields.extract_designer_from_title_text(header + "\nООО «Энергопроект»") == "ООО «Энергопроект»"


def test_extract_designer_from_title_text_picks_full_legal_name_over_abbreviated_duplicate():
    text = "ООО «Проект»\nОбщество с Ограниченной Ответственностью «Проект»"
    assert fields.extract_designer_from_title_text(text) == "Общество с Ограниченной Ответственностью «Проект»"


# -------------------- rar.py --------------------


@pytest.mark.parametrize("filename", [
    "archive.part1.rar", "archive.part01.rar", "archive.part002.rar",
    "ARCHIVE.PART10.RAR", "поставка.part1.rar", "a.b.part123.rar",
    "archive.r00", "archive.r01", "archive.R99",
    " archive.part1.rar ", "\tarchive.r02\n", "имя файла.part03.rar",
])
def test_is_rar_part_filename_recognizes_modern_and_oldstyle_subparts(filename):
    assert rar.is_rar_part_filename(filename) is True


@pytest.mark.parametrize("filename", [
    "", None, " ", "archive.rar", "archive.zip", "archive.7z",
    "archive.part.rar", "archive.partA.rar", "archive.part-1.rar",
    "archive.part1.zip", "archive.part1.rar.bak", "archive.r1",
    "archive.r001", ".part1.rar", ".r00", "archive.rAA",
])
def test_is_rar_part_filename_rejects_names_without_recognized_volume_pattern(filename):
    assert rar.is_rar_part_filename(filename) is False


@pytest.mark.parametrize("filename, scheme, base, part_num, is_start", [
    ("archive.part1.rar", "part", "archive", 1, True),
    ("archive.part01.rar", "part", "archive", 1, True),
    ("archive.part0002.rar", "part", "archive", 2, False),
    ("ARCHIVE.PART12.RAR", "part", "ARCHIVE", 12, False),
    ("техническое задание.part3.rar", "part", "техническое задание", 3, False),
    ("a.b.part1.rar", "part", "a.b", 1, True),
    ("archive.rar", "oldstyle_main", "archive", 0, True),
    ("Archive.RAR", "oldstyle_main", "Archive", 0, True),
    ("поставка.2026.rar", "oldstyle_main", "поставка.2026", 0, True),
    ("archive.r00", "oldstyle_subpart", "archive", 1, False),
    ("archive.r01", "oldstyle_subpart", "archive", 2, False),
    ("archive.R09", "oldstyle_subpart", "archive", 10, False),
    ("archive.r99", "oldstyle_subpart", "archive", 100, False),
])
def test_get_rar_group_info_returns_exact_scheme_base_number_and_start(filename, scheme, base, part_num, is_start):
    result = rar.get_rar_group_info(filename)
    assert isinstance(result, RarAnalysisInfo)
    assert result.scheme == scheme
    assert result.base == base
    assert result.part_num == part_num
    assert result.is_start is is_start
    assert rar.is_rar_part_filename(filename) is (scheme != "oldstyle_main")


@pytest.mark.parametrize("filename", [
    "", None, " ", "archive.zip", "archive.7z", "document.pdf", "archive",
    "archive.rar.bak", "archive.part1.rar.bak", "archive.r1",
    "archive.r001", ".rar", ".r00", "archive.rAA",
])
def test_get_rar_group_info_returns_none_for_non_rar_names(filename):
    assert rar.get_rar_group_info(filename) is None


def test_get_rar_group_info_modern_volume_numbers_sort_in_numeric_order():
    names = ["archive.part10.rar", "archive.part2.rar", "archive.part01.rar"]
    parsed = [rar.get_rar_group_info(name) for name in names]
    ordered = sorted(parsed, key=lambda group: group.part_num)
    assert [group.part_num for group in ordered] == [1, 2, 10]
    assert {group.base for group in ordered} == {"archive"}
    assert [group.is_start for group in ordered] == [True, False, False]


def test_get_rar_group_info_oldstyle_main_precedes_all_numbered_subparts():
    names = ["archive.r01", "archive.rar", "archive.r00"]
    parsed = [rar.get_rar_group_info(name) for name in names]
    ordered = sorted(parsed, key=lambda group: group.part_num)
    assert [group.part_num for group in ordered] == [0, 1, 2]
    assert [group.is_start for group in ordered] == [True, False, False]
    assert {group.base for group in ordered} == {"archive"}


# -------------------- Регрессионные проверки --------------------
# Проверяем ожидаемое бизнес-поведение, не фиксируем текущие дефекты как норму.


@pytest.mark.parametrize("text", [
    "Поставка шурупов",
    "Купить шуруповёрт",
    "Разбивка на группы товаров",  # «УПП» не является отдельным маркером
    "SCADAX",
])
def test_check_availability_of_fields_from_text_does_not_match_abbreviations_inside_unrelated_words(text):
    assert fields.check_availability_of_fields_from_text(text) == "Нету"


@pytest.mark.parametrize("text", [
    "Преобразователь\nчастоты",
    "Устройство плавного\nпуска",
    "Шкаф\nуправления",
])
def test_check_availability_of_fields_from_text_matches_phrases_split_by_pdf_line_breaks(text):
    assert fields.check_availability_of_fields_from_text(text) == "Есть"


@pytest.mark.parametrize("text", ["нерабочая документация", "рабочая документацияx"])
def test_is_working_documentation_title_page_does_not_match_phrase_inside_other_words(text):
    assert fields.is_working_documentation_title_page(text) is False


@pytest.mark.parametrize("text", [
    "ООО «Инновационные технологии»",
    "ООО «Проектный лист»",
    "АО «Объект»",
])
def test_extract_designer_from_title_text_preserves_legal_names_containing_stop_word_substrings(text):
    assert fields.extract_designer_from_title_text(text) == text


@pytest.mark.parametrize("text", ["ООО «»", 'АО ""', "ПАО «   »"])
def test_extract_designer_from_title_text_rejects_legal_form_with_empty_company_name(text):
    assert fields.extract_designer_from_title_text(text) == ""


def test_extract_designer_from_title_text_does_not_match_legal_form_inside_other_word():
    assert fields.extract_designer_from_title_text("НЕООО «Проект»") == ""


def test_extract_designer_from_title_text_does_not_append_document_title_to_unquoted_company():
    text = "Общество с ограниченной ответственностью\nМ-ЭНЕРГО\nРабочая документация"
    assert fields.extract_designer_from_title_text(text) == "Общество с Ограниченной Ответственностью М-ЭНЕРГО"


def test_extract_designer_from_title_text_does_not_treat_document_title_as_company():
    text = "Общество с ограниченной ответственностью\nРабочая документация"
    assert fields.extract_designer_from_title_text(text) == ""


def test_normalize_designer_name_removes_all_whitespace_inside_quotes():
    assert fields._normalize_designer_name("ООО «   Проект   »") == "ООО «Проект»"


@pytest.mark.parametrize("filename, expected", [
    (" archive.part01.rar ", ("part", "archive", 1, True)),
    ("\tarchive.r02\n", ("oldstyle_subpart", "archive", 3, False)),
    (" archive.rar ", ("oldstyle_main", "archive", 0, True)),
])
def test_get_rar_group_info_trims_same_surrounding_whitespace_as_part_detector(filename, expected):
    result = rar.get_rar_group_info(filename)
    assert isinstance(result, RarAnalysisInfo)
    assert (result.scheme, result.base, result.part_num, result.is_start) == expected


@pytest.mark.parametrize("filename", ["archive.part0.rar", "archive.part000.rar"])
def test_is_rar_part_filename_rejects_zero_number_in_modern_scheme(filename):
    # Новая схема начинается с part1.
    assert rar.is_rar_part_filename(filename) is False


@pytest.mark.parametrize("filename", ["archive.part0.rar", "archive.part000.rar"])
def test_get_rar_group_info_rejects_zero_number_in_modern_scheme(filename):
    # Некорректный номер не должен маскироваться под обычный .rar.
    assert rar.get_rar_group_info(filename) is None


@pytest.mark.parametrize("filename, expected", [
    ("archive.zip.001", True),
    ("archive.zip.013", True),
    ("archive.ZIP.001", True),
    ("archive.z01", True),
    ("archive.Z02", True),
    ("Проект.zip.001", True),
    ("archive.zip", False),
    ("archive.zip.zip", False),
    ("archive.rar", False),
    ("archive.part01.rar", False),
    ("document.pdf", False),
    ("", False),
])
def test_is_zip_part_filename_detects_supported_naming_schemes(
        filename, expected
):
    assert is_zip_part_filename(filename) is expected
