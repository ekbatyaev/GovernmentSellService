"""Тесты для фильтров закупок OEM, ITM и Россети.

Запуск из корня проекта:
    python -m pytest -v tests/parsers/filters/test_department_filters.py

Функции синхронные: используется обычный pytest.
Регрессионные тесты в конце проверяют предполагаемое бизнес-поведение,
а не закрепляют известные ошибки классификации.
"""

import pytest

from app.backend.parsers.filters.departments import itm, oem, rosseti
from app.backend.parsers.filters.functions import normalize
from app.backend.parsers.filters.schemas import ItmFilter, OemFilter, RossetiFilter
from app.schemas.purchase import Item, Lot


CUSTOMER = "ПАО «Россети Московский регион»"


def make_lot(*codes: str) -> Lot:
    """Создаёт лот с указанными кодами ОКПД2."""
    return Lot(
        guid="f893f010-11f7-4637-9638-a31c9ee33958",
        ordinal_number="1",
        subject="Тестовая закупка",
        initial_sum=1000.0,
        currency="RUB",
        items=[
            Item(
                guid=f"729fea2d-f56d-432a-9d9a-{i:012d}",
                okpd2_code=code,
                okpd2_name="Тестовая позиция",
                additional_info="",
            )
            for i, code in enumerate(codes, start=1)
        ],
    )


# -------------------- oem.py --------------------


@pytest.mark.parametrize("text, field", [
    ("Шкаф управления", "object"),
    ("Щит АВР", "object"),
    ("Поставка НКУ", "object"),
    ("АСУ ТП насосной станции", "object"),
    ("Система SCADA", "object"),
    ("Поставка ПЧ", "component"),
    ("Поставка УПП", "component"),
    ("Программируемый логический контроллер", "component"),
    ("Твердотельное реле", "component"),
    ("Поставка Siemens", "brand"),
    ("Поставка Schneider Electric", "brand"),
    ("Поставка ОВЕН", "brand"),
])
def test_oem_accepts_direct_product_component_and_brand_markers(text, field):
    result = oem.request_filters_oem(text)

    assert isinstance(result, OemFilter)
    assert result.result is True
    assert result.reason.startswith("direct_match:")
    assert getattr(result, field)
    assert not result.force_exclude
    assert not result.exclude_hard


@pytest.mark.parametrize("text", [
    "Поставка насоса",
    "Монтаж КНС",
    "Поставка компрессора",
    "Оборудование котельной",
    "Поставка чиллера",
])
def test_oem_accepts_related_controlled_objects_without_direct_markers(text):
    result = oem.request_filters_oem(text)

    assert result.result is True
    assert result.reason.startswith("controlled_object:")
    assert result.controlled_object
    assert not result.object
    assert not result.component
    assert not result.brand


@pytest.mark.parametrize("text", [
    "Поставка офисной мебели",
    "Поставка лекарственных препаратов",
    "Шкаф медицинский",
    "Монтаж пожарной сигнализации",
    "Поставка маммографа",
    "Поставка автогрейдера",
    "Поставка фреона",
    "Оказание услуг",
    "Разработка проектной документации",
])
def test_oem_rejects_hard_exclusions(text):
    result = oem.request_filters_oem(text)

    assert result.result is False
    assert result.reason.startswith("hard_exclude:")
    assert result.exclude_hard


@pytest.mark.parametrize("text", [
    "Выполнение работ",
    "Выполнение строительных работ",
    "Аукцион",
])
def test_oem_rejects_general_procurement_without_relevant_markers(text):
    result = oem.request_filters_oem(text)

    assert result.result is False
    assert result.reason.startswith("soft_exclude:")
    assert result.exclude_soft


@pytest.mark.parametrize("text", [
    "",
    "   ",
    "Поставка ручек",
    "Поставка бумаги",
    "Поставка шурупов",
    "Поставка канцелярских товаров",
])
def test_oem_returns_no_match_for_empty_or_unrelated_text(text):
    result = oem.request_filters_oem(text)

    assert result.result is False
    assert result.reason.startswith("no_match:")
    assert not any([
        result.force_exclude, result.force_include, result.object,
        result.component, result.brand, result.controlled_object,
        result.exclude_hard, result.exclude_soft,
    ])


@pytest.mark.parametrize("text", [
    "Поставка разъединителя с моторным приводом",
    "Система автоматического полива",
    "Погодозависимая автоматика",
    "Смеситель для ванны",
])
def test_oem_force_exclusion_has_priority_over_other_markers(text):
    result = oem.request_filters_oem(text)

    assert result.result is False
    assert result.reason.startswith("force_exclude:")
    assert result.force_exclude


@pytest.mark.parametrize("text", [
    "Автоматизированная заправочная станция",
    "Система управления движением судов",
    "Поставка котла-утилизатора",
    "ПС Горный Щит",
])
def test_oem_force_inclusion_accepts_calibrated_procurement(text):
    result = oem.request_filters_oem(text)

    assert result.result is True
    assert result.reason.startswith("force_include:")
    assert result.force_include


def test_oem_force_exclusion_wins_when_force_inclusion_also_matches():
    result = oem.request_filters_oem(
        "Поставка разъединителя, автоматизированная заправочная станция"
    )
    assert result.force_exclude and result.force_include
    assert result.result is False
    assert result.reason.startswith("force_exclude:")


def test_oem_force_inclusion_wins_over_hard_exclusion():
    result = oem.request_filters_oem(
        "Автоматизированная заправочная станция и мебель"
    )
    assert result.force_include and result.exclude_hard
    assert result.result is True
    assert result.reason.startswith("force_include:")


def test_oem_hard_exclusion_wins_over_direct_match():
    result = oem.request_filters_oem("Поставка ПЧ и пожарной сигнализации")
    assert result.component and result.exclude_hard
    assert result.result is False
    assert result.reason.startswith("hard_exclude:")


def test_oem_direct_match_wins_over_soft_exclusion():
    result = oem.request_filters_oem("Выполнение работ по монтажу ПЧ")
    assert result.component and result.exclude_soft
    assert result.result is True
    assert result.reason.startswith("direct_match:")


def test_oem_controlled_object_wins_over_soft_exclusion():
    result = oem.request_filters_oem("Оказание услуг по монтажу КНС")
    assert result.controlled_object and result.exclude_soft
    assert result.result is True
    assert result.reason.startswith("controlled_object:")


def test_oem_direct_marker_wins_over_related_object_and_preserves_both_matches():
    result = oem.request_filters_oem("АСУ ТП насосной станции")
    assert result.object and result.controlled_object
    assert result.result is True
    assert result.reason.startswith("direct_match:")


@pytest.mark.parametrize("text", ["  пч  ", "ПЧ", "Поставка\nПЧ", "Поставка\tПЧ"])
def test_oem_normalizes_case_and_whitespace_before_search(text):
    result = oem.request_filters_oem(text)
    assert result.result is True
    assert result.component


# -------------------- rosseti.py --------------------


@pytest.mark.parametrize("customer", [
    "ПАО «Россети Московский регион»",
    "Россети Центр и Приволжье",
    "ПАО Россети Центр",
    "ПАО Россети Волга",
    "  РОССЕТИ\nМОСКОВСКИЙ\tРЕГИОН  ",
    "Филиал Россети Московского региона",
])
def test_rosseti_accepts_supported_customers_with_relevant_work(customer):
    result = rosseti.request_filters_rosseti(customer, "Строительство ТП-10/0,4 кВ")
    assert isinstance(result, RossetiFilter)
    assert result.result is True
    assert result.ok_customer is True
    assert result.ok_job is True
    assert result.excluded_job is False
    assert result.reason.startswith("match:")


@pytest.mark.parametrize("customer", [
    "",
    "Россети",
    "Россети Сибирь",
    "ООО Энергосервис",
    "МУП Водоканал",
])
def test_rosseti_rejects_unsupported_customer_even_if_work_matches(customer):
    result = rosseti.request_filters_rosseti(customer, "Строительство ТП-10/0,4 кВ")
    assert result.result is False
    assert result.ok_customer is False
    assert result.ok_job is True
    assert result.reason.startswith("customer_mismatch:")


@pytest.mark.parametrize("work", [
    "Строительство ТП-10/0,4 кВ",
    "Реконструкция РТП-20/0,4 кВ",
    "Реконструкция РП 6 кВ",
    "Модернизация РП 10 кВ",
    "Строительство БКТП-10/0,4 кВ",
    "Строительство КТП-10/0,4 кВ",
    "ПИР по 3 титулам",
    "ПИР по договору ТП",
    "ПИР на установку приборов учета",
    "ПИР на поставку электротехнического оборудования",
    "ПИР на работы по техническим условиям Россети",
    "ПИР на работы по программе (3 объекта)",
    "Строительство КЛ-10 кВ и строительство ТП-10/0,4 кВ",
    "Строительство ТП и ПС 110 кВ",
])
def test_rosseti_accepts_target_objects_and_supported_special_work_contexts(work):
    result = rosseti.request_filters_rosseti(CUSTOMER, work)
    assert result.ok_customer is True
    assert result.ok_job is True
    assert result.excluded_job is False
    assert result.result is True
    assert result.reason.startswith("match:")


@pytest.mark.parametrize("work", [
    "",
    "Поставка бумаги",
    "СМР",
    "ПИР",
    "Ремонт мебели",
    "Строительство ТПС",
])
def test_rosseti_rejects_irrelevant_work_or_generic_marker_without_context(work):
    result = rosseti.request_filters_rosseti(CUSTOMER, work)
    assert result.ok_customer is True
    assert result.ok_job is False
    assert result.result is False
    assert result.reason.startswith("job_mismatch:")


@pytest.mark.parametrize("work", [
    "Строительство ТП в кабельном исполнении",
    "Строительство ТП и поставка автомобильных шин",
    "Реконструкция ТП, воздушные участки",
    "Строительство ТП и переустройство оборудования",
])
def test_rosseti_hard_excludes_work_even_with_matching_target_object(work):
    result = rosseti.request_filters_rosseti(CUSTOMER, work)
    assert result.ok_customer is True
    assert result.ok_job is True
    assert result.excluded_job is True
    assert result.result is False
    assert result.reason.startswith("excluded_job:")


@pytest.mark.parametrize("work", [
    "Строительство КЛ-10 кВ от ТП-10/0,4 кВ до РТП",
    "ПИР строительство КВЛ-10 кВ",
    "Строительство ВЛ-10 кВ от ТП до РП",
    "ПИР по 3 титулам на ПС 110 кВ",
    "ПИР по 3 титулам на ПС 220 кВ",
    "ПИР по 3 титулам на ПС 500 кВ",
])
def test_rosseti_excludes_line_only_work_and_high_voltage_substations_without_target_action(work):
    result = rosseti.request_filters_rosseti(CUSTOMER, work)
    assert result.ok_customer is True
    assert result.excluded_job is True
    assert result.result is False


def test_rosseti_target_action_overrides_high_voltage_soft_exclusion():
    result = rosseti.request_filters_rosseti(
        CUSTOMER, "Строительство ТП-10/0,4 кВ и ПС 110 кВ"
    )
    assert result.ok_job is True
    assert result.excluded_job is False
    assert result.result is True


def test_rosseti_customer_mismatch_has_priority_over_work_rejection():
    result = rosseti.request_filters_rosseti("ООО Тест", "Поставка автомобильных шин")
    assert result.ok_customer is False
    assert result.excluded_job is True
    assert result.result is False
    assert result.reason.startswith("customer_mismatch:")


# -------------------- itm.py --------------------


@pytest.mark.parametrize("sector, name", [
    (itm.request_filters_itclg, "ITCLG"),
    (itm.request_filters_itraa, "ITRAA"),
    (itm.request_filters_itdig, "ITDIG"),
    (itm.request_filters_it3ph, "IT3PH"),
])
def test_itm_sector_returns_negative_result_with_correct_sector_name(sector, name):
    text = "Поставка канцелярских товаров"
    result = sector(text, [])
    assert isinstance(result, ItmFilter)
    assert result.result is False
    assert result.reason.startswith("no_match:")
    assert result.filter_name == name
    assert result.normalized_text == text
    assert not result.component
    assert not result.brand
    assert not result.work_patterns


@pytest.mark.parametrize("sector, name, text, field, reason", [
    (itm.request_filters_itclg, "ITCLG", "Прецизионный кондиционер", "component", "brand_match:"),
    (itm.request_filters_itclg, "ITCLG", "Водоохлаждающая машина", "component", "brand_match:"),
    (itm.request_filters_itclg, "ITCLG", "Чиллер", "component", "brand_match:"),
    (itm.request_filters_itclg, "ITCLG", "CoolFlow", "brand", "brand_match:"),
    (itm.request_filters_itclg, "ITCLG", "Охлаждение ЦОД", "work_patterns", "work_match:"),
    (itm.request_filters_itclg, "ITCLG", "Изоляция горячего коридора", "work_patterns", "work_match:"),
    (itm.request_filters_itraa, "ITRAA", "Серверный шкаф", "component", "brand_match:"),
    (itm.request_filters_itraa, "ITRAA", "Серверные стойки", "component", "brand_match:"),
    (itm.request_filters_itraa, "ITRAA", "Шкаф 19 дюймов", "component", "brand_match:"),
    (itm.request_filters_itraa, "ITRAA", "Шкаф 42U", "component", "brand_match:"),
    (itm.request_filters_itraa, "ITRAA", "PDU", "component", "brand_match:"),
    (itm.request_filters_itraa, "ITRAA", "Uniprom Rack", "brand", "brand_match:"),
    (itm.request_filters_itraa, "ITRAA", "Кабельный организатор", "work_patterns", "work_match:"),
    (itm.request_filters_itdig, "ITDIG", "Мониторинг микроклимата", "component", "brand_match:"),
    (itm.request_filters_itdig, "ITDIG", "Мониторинг АКБ", "component", "brand_match:"),
    (itm.request_filters_itdig, "ITDIG", "Электронный замок шкафа", "component", "brand_match:"),
    (itm.request_filters_itdig, "ITDIG", "SystemeBotz", "brand", "brand_match:"),
    (itm.request_filters_itdig, "ITDIG", "DC Guard", "brand", "brand_match:"),
    (itm.request_filters_itdig, "ITDIG", "Централизованный мониторинг ЦОД", "work_patterns", "work_match:"),
    (itm.request_filters_it3ph, "IT3PH", "ИБП", "component", "brand_match:"),
    (itm.request_filters_it3ph, "IT3PH", "Источник бесперебойного питания", "component", "brand_match:"),
    (itm.request_filters_it3ph, "IT3PH", "Трехфазный ИБП", "component", "brand_match:"),
    (itm.request_filters_it3ph, "IT3PH", "Smart-Save", "brand", "brand_match:"),
    (itm.request_filters_it3ph, "IT3PH", "Батарейный блок", "work_patterns", "work_match:"),
    (itm.request_filters_it3ph, "IT3PH", "SNMP плата", "work_patterns", "work_match:"),
])
def test_itm_each_sector_recognizes_its_component_brand_and_work_groups(sector, name, text, field, reason):
    result = sector(text, [])
    assert result.result is True
    assert result.filter_name == name
    assert result.reason.startswith(reason)
    assert getattr(result, field)
    assert result.normalized_text == text


@pytest.mark.parametrize("sector, name, code", [
    (itm.request_filters_itclg, "ITCLG", "28.25.13.110"),
    (itm.request_filters_itraa, "ITRAA", "27.33.13.130"),
    (itm.request_filters_itdig, "ITDIG", "26.51.70.190"),
    (itm.request_filters_it3ph, "IT3PH", "27.90.40.110"),
])
def test_itm_sector_accepts_matching_okpd2_even_without_text_markers(sector, name, code):
    result = sector("Поставка оборудования", [make_lot(code)])
    assert result.result is True
    assert result.filter_name == name
    assert result.reason.startswith("has_okpd2_match:")
    assert not result.component
    assert not result.brand
    assert not result.work_patterns


@pytest.mark.parametrize("sector, text, code", [
    (itm.request_filters_itclg, "CoolFlow охлаждение ЦОД", "28.25.13.110"),
    (itm.request_filters_itraa, "PDU кабельный организатор", "27.33.13.130"),
    (itm.request_filters_itdig, "DC Guard мониторинг ЦОД DCIM", "26.51.70.190"),
    (itm.request_filters_it3ph, "ИБП батарейный блок", "27.90.40.110"),
])
def test_itm_sector_prioritizes_work_match_over_brand_component_and_code(sector, text, code):
    result = sector(text, [make_lot(code)])
    assert result.result is True
    assert result.reason.startswith("work_match:")
    assert result.work_patterns
    assert result.component or result.brand


@pytest.mark.parametrize("sector, text, code", [
    (itm.request_filters_itclg, "Чиллер", "28.25.13.110"),
    (itm.request_filters_itraa, "PDU", "27.33.13.130"),
    (itm.request_filters_itdig, "SystemeBotz", "26.51.70.190"),
    (itm.request_filters_it3ph, "ИБП", "27.90.40.110"),
])
def test_itm_sector_prioritizes_direct_text_match_over_code(sector, text, code):
    result = sector(text, [make_lot(code)])
    assert result.result is True
    assert result.reason.startswith("brand_match:")
    assert result.component or result.brand


@pytest.mark.parametrize("lots, target_codes, expected", [
    ([], {"26.20.40.110"}, False),
    ([make_lot()], {"26.20.40.110"}, False),
    ([make_lot("99.99.99.999")], {"26.20.40.110"}, False),
    ([make_lot("26.20.40.110")], {"26.20.40.110"}, True),
    ([make_lot("99.99.99.999", "26.20.40.110")], {"26.20.40.110"}, True),
    ([make_lot("99.99.99.999"), make_lot("26.20.40.110")], {"26.20.40.110"}, True),
    ([make_lot("26.20.40.110")], set(), False),
    ([make_lot("26.20.40.1100")], {"26.20.40.110"}, False),
    ([make_lot("26.20.40")], {"26.20.40.110"}, False),
])
def test_has_okpd2_match_checks_all_lots_and_items_using_exact_codes(lots, target_codes, expected):
    assert itm.has_okpd2_match(lots, target_codes) is expected


@pytest.mark.parametrize("text, expected", [
    ("Прецизионный кондиционер", "ITCLG"),
    ("  ПрЕцИзИоНнЫй\nКоНдИцИоНеР  ", "ITCLG"),
    ("Серверный шкаф", "ITRAA"),
    ("Кабельный организатор", "ITRAA"),
    ("Мониторинг микроклимата", "ITDIG"),
    ("Централизованный мониторинг ЦОД", "ITDIG"),
    ("ИБП", "IT3PH"),
    ("Smart-Save", "IT3PH"),
])
def test_request_filters_itm_routes_single_sector_and_normalizes_input(text, expected):
    result = itm.request_filters_itm(text, [])
    assert result.result is True
    assert result.filter_name == expected
    assert result.normalized_text == normalize(text)


@pytest.mark.parametrize("code, expected", [
    ("28.25.13.110", "ITCLG"),
    ("27.33.13.130", "ITRAA"),
    ("26.51.70.190", "ITDIG"),
    ("27.90.40.110", "IT3PH"),
])
def test_request_filters_itm_searches_all_sectors_for_unique_okpd2(code, expected):
    result = itm.request_filters_itm("Поставка оборудования", [make_lot(code)])
    assert result.result is True
    assert result.reason.startswith("has_okpd2_match:")
    assert result.filter_name == expected


@pytest.mark.parametrize("text, expected", [
    ("Чиллер и серверный шкаф", "ITCLG"),
    ("Серверный шкаф и мониторинг микроклимата", "ITRAA"),
    ("DC Guard и ИБП", "IT3PH"),
])
def test_request_filters_itm_uses_declared_priority_for_multiple_explicit_sector_matches(text, expected):
    result = itm.request_filters_itm(text, [])
    assert result.result is True
    assert result.filter_name == expected


def test_request_filters_itm_uses_declared_priority_when_only_shared_code_matches():
    result = itm.request_filters_itm("Поставка оборудования", [make_lot("26.20.40.110")])
    assert result.result is True
    assert result.filter_name == "ITCLG"
    assert result.reason.startswith("has_okpd2_match:")


@pytest.mark.parametrize("text", ["", " ", "Поставка бумаги", "Поставка офисной мебели", "ИБПabc"])
def test_request_filters_itm_returns_negative_result_without_category_or_matches(text):
    result = itm.request_filters_itm(text, [make_lot("99.99.99.999")])
    assert result.result is False
    assert result.filter_name == ""
    assert result.reason
    assert result.component == []
    assert result.brand == []
    assert result.work_patterns == []


# -------------------- Регрессионные проверки --------------------
# Предлагаемый контракт: специфическое оборудование имеет приоритет
# перед общим брендом или общим кодом ОКПД2, а не только порядком сектора.


@pytest.mark.parametrize("text", [
    "Поставка шкафов управления",
    "Поставка шкафа управления",
    "Поставка щитов управления",
    "Поставка преобразователей частоты",
    "Поставка частотных преобразователей",
])
def test_oem_recognizes_declined_and_plural_direct_equipment_names(text):
    result = oem.request_filters_oem(text)
    assert result.result is True
    assert result.reason.startswith("direct_match:")


@pytest.mark.parametrize("text", [
    "Поставка кофейного автомата",
    "Поставка автомата для продажи кофе",
])
def test_oem_does_not_confuse_vending_machines_with_electrical_circuit_breakers(text):
    result = oem.request_filters_oem(text)
    assert result.result is False


@pytest.mark.parametrize("work", [
    "Модернизация ТП 10/0,4 кВ",
    "Модернизация РТП 20/0,4 кВ",
    "Строительство РЩ",
])
def test_rosseti_recognizes_target_actions_already_declared_in_target_action_patterns(work):
    normalized = normalize(work)
    assert any(p.search(normalized) for p in rosseti.TARGET_OBJECT_ACTION_PATTERNS_ROSSETI)
    result = rosseti.request_filters_rosseti(CUSTOMER, work)
    assert result.ok_job is True
    assert result.result is True


@pytest.mark.parametrize("text, expected", [
    ("ИБП Systeme Electric", "IT3PH"),
    ("Серверный шкаф Systeme Electric", "ITRAA"),
    ("Мониторинг микроклимата Systeme Electric", "ITDIG"),
])
def test_itm_prefers_specific_equipment_over_brand_shared_by_all_sectors(text, expected):
    result = itm.request_filters_itm(text, [])
    assert result.result is True
    assert result.filter_name == expected


@pytest.mark.parametrize("text, expected", [
    ("ИБП", "IT3PH"),
    ("Серверный шкаф", "ITRAA"),
    ("Централизованный мониторинг ЦОД", "ITDIG"),
])
def test_itm_prefers_specific_text_over_okpd2_shared_by_multiple_sectors(text, expected):
    result = itm.request_filters_itm(text, [make_lot("26.20.40.110")])
    assert result.result is True
    assert result.filter_name == expected


@pytest.mark.parametrize("text", ['Шкаф 19"', 'Поставка 19" шкафа'])
def test_itm_itraa_recognizes_inches_written_with_quote_character(text):
    result = itm.request_filters_itraa(text, [])
    assert result.result is True
    assert result.component


def test_itm_preserves_normalized_text_when_no_sector_matched():
    text = "  Поставка\nканцелярских товаров  "
    result = itm.request_filters_itm(text, [])
    assert result.result is False
    assert result.normalized_text == normalize(text)


def test_itm_itclg_work_match_reason_does_not_refer_to_unrelated_ups_equipment():
    result = itm.request_filters_itclg("Охлаждение ЦОД", [])
    assert result.result is True
    assert result.reason.startswith("work_match:")
    assert "ИБП" not in result.reason


def test_oem_force_include_recognizes_boiler_utilizer_in_nominative_case():
    result = oem.request_filters_oem("Котел-утилизатор")
    assert result.result is True
    assert result.reason.startswith("force_include:")


def test_rosseti_excludes_air_section_in_singular_nominative_case():
    result = rosseti.request_filters_rosseti(CUSTOMER, "Реконструкция ТП, воздушный участок")
    assert result.excluded_job is True
    assert result.result is False


def test_itm_itdig_recognizes_access_control_with_natural_preposition():
    result = itm.request_filters_itdig("Контроль доступа в стойки", [])
    assert result.result is True
    assert result.component
