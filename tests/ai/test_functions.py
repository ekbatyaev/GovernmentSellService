import asyncio
import os
from importlib import import_module
from unittest.mock import AsyncMock, Mock

import pytest


EXTRACTOR_PACKAGE = os.getenv("PROTOCOL_EXTRACTORS_PACKAGE", "app.backend.ai.functions")
EXTRACTOR_MODULES = {
    provider: f"{EXTRACTOR_PACKAGE}.{provider}_protocol_extractor".lstrip(".")
    for provider in ("itm", "oem", "rosseti")
}

EXPECTED_FIELDS = {
    "itm": {
        "Победитель", "ИНН", "Итоговая цена контракта", "Другие участники"
    },
    "oem": {"Победитель", "Итоговая цена контракта"},
    "rosseti": {
        "Победитель", "Другие участники", "Дата исполнения договора", "Филиал/РЭС"
    },
}

USER_PROMPT_PREFIX = "Проанализируй следующий текст закупки и извлеки поля:\n\n"


def load_extractor(provider):
    module = import_module(EXTRACTOR_MODULES[provider])
    function = getattr(module, f"{provider}_get_model_extraction")
    return module, function


@pytest.fixture(params=("itm", "oem", "rosseti"))
def extractor(request):
    """Каждый общий тест выполняется для всех трех экстракторов."""
    provider = request.param
    module, function = load_extractor(provider)
    return provider, module, function


@pytest.fixture
def mock_dependencies(monkeypatch, extractor):
    """Изолируем LLM-клиент и логирование от внешних сервисов."""
    _, module, _ = extractor
    send_request = AsyncMock()
    logger = Mock()
    monkeypatch.setattr(module, "client", Mock(send_request=send_request))
    monkeypatch.setattr(module, "logger", logger)
    return send_request, logger


# Ожидаемые результаты заданы независимо от реализации GUIDED_JSON.
# Эти же сценарии используются в опциональных интеграционных тестах.
EXTRACTION_CASES = [
    pytest.param(
        "itm",
        'Заявки: ООО «Альфа», ИНН 7701234567, 3 900 000,00 руб. с НДС; '
        'ООО «Бета», ИНН 7709876543, 4 200 000 руб. '
        'Решили признать победителем ООО «Альфа».',
        {
            "Победитель": "ООО «Альфа»",
            "ИНН": "7701234567",
            "Итоговая цена контракта": "3900000.00",
            "Другие участники": "ООО «Бета»",
        },
        id="itm_winner_inn_final_price_and_other_participant",
    ),
    pytest.param(
        "itm",
        'Решили заключить договор с единственным поставщиком АО «Альфа». '
        'Сумма договора 12 457 768 рублей 80 копеек. ИНН 7714259315.',
        {
            "Победитель": "АО «Альфа»",
            "ИНН": "7714259315",
            "Итоговая цена контракта": "12457768.80",
            "Другие участники": "",
        },
        id="itm_single_supplier_with_rubles_and_kopecks",
    ),
    pytest.param(
        "itm",
        'Поступили заявки: ООО «Дельта» и ООО «Омега». '
        'Ранжировать заявки, провести переторжку. Победитель не определен.',
        {
            "Победитель": "", "ИНН": "", "Итоговая цена контракта": "",
            "Другие участники": "ООО «Дельта»; ООО «Омега»",
        },
        id="itm_ranking_without_winner",
    ),
    pytest.param(
        "itm",
        'Решили заключить договор с ООО «Альфа» за 500 000,00 руб. '
        'ИНН заказчика 7709876543.',
        {
            "Победитель": "ООО «Альфа»", "ИНН": "",
            "Итоговая цена контракта": "500000.00", "Другие участники": "",
        },
        id="itm_missing_winner_inn_does_not_use_customer_inn",
    ),
    pytest.param(
        "itm",
        'По лоту 1 признать победителем ООО «Альфа», ИНН 7701234567, '
        'цена 500 000,00 руб.; по лоту 2 признать победителем АО «Бета», '
        'ИНН 7709876543, цена 600 000,00 руб.',
        {
            "Победитель": "ООО «Альфа»; АО «Бета»",
            "ИНН": "7701234567; 7709876543",
            "Итоговая цена контракта": "500000.00; 600000.00",
            "Другие участники": "",
        },
        id="itm_multiple_winners_with_matching_inns_and_prices",
    ),
    pytest.param(
        "oem",
        'Начальная цена 5 000 000,00 руб. '
        'Победитель ООО «Альфа» предложил 3 000 000,00 руб. без НДС '
        'и 3 660 000,00 руб. с НДС. Решили заключить договор с ООО «Альфа».',
        {"Победитель": "ООО «Альфа»", "Итоговая цена контракта": "3660000.00"},
        id="oem_final_price_with_vat_instead_of_initial_price",
    ),
    pytest.param(
        "oem",
        'Утвердить единственного поставщика АО «Бета». '
        'Сумма договора 3,5 млн руб.',
        {"Победитель": "АО «Бета»", "Итоговая цена контракта": "3500000.00"},
        id="oem_price_in_millions",
    ),
    pytest.param(
        "oem",
        'Закупка признана несостоявшейся. ООО «Альфа» подало заявку. '
        'Начальная цена 2 000 000,00 руб. Договор заключать не решено.',
        {"Победитель": "", "Итоговая цена контракта": ""},
        id="oem_failed_procurement_without_contract_decision",
    ),
    pytest.param(
        "oem",
        'Решили заключить договор с ООО «Альфа». Сумма не указана.',
        {"Победитель": "ООО «Альфа»", "Итоговая цена контракта": ""},
        id="oem_winner_with_missing_price",
    ),
    pytest.param(
        "rosseti",
        'Закупка для нужд СЭС - филиала ПАО «Россети Московский регион». '
        'Заявки ООО «Альфа» и АО «Бета». Признать победителем ООО «Альфа». '
        'Срок выполнения работ по 15 марта 2027 г.',
        {
            "Победитель": "ООО «Альфа»", "Другие участники": "АО «Бета»",
            "Дата исполнения договора": "15.03.2027", "Филиал/РЭС": "СЭС",
        },
        id="rosseti_winner_participants_exact_date_and_branch",
    ),
    pytest.param(
        "rosseti",
        'Для нужд филиала «Нижновэнерго» (Дивеевский РЭС). '
        'Сроки работ: октябрь 2026 – декабрь 2026. '
        'Ранжировать заявки ООО «Дельта» и ООО «Омега». '
        'Назначить переторжку 14.10.2026.',
        {
            "Победитель": "", "Другие участники": "ООО «Дельта»; ООО «Омега»",
            "Дата исполнения договора": "31.12.2026",
            "Филиал/РЭС": "Нижновэнерго, Дивеевский РЭС",
        },
        id="rosseti_no_winner_month_range_and_res",
    ),
    pytest.param(
        "rosseti",
        'Дата протокола 14.10.2026. Заказчик ПАО «Россети Московский регион». '
        'Единственная заявка ООО «Альфа». Срок выполнения работ согласно ТЗ. '
        'Решение о заключении договора не принято.',
        {
            "Победитель": "", "Другие участники": "ООО «Альфа»",
            "Дата исполнения договора": "", "Филиал/РЭС": "",
        },
        id="rosseti_no_contract_decision_date_or_branch",
    ),
    pytest.param(
        "rosseti",
        'Для нужд филиала Тулэнерго. Победитель коллективный участник: '
        'ООО «Альфа» (лидер), АО «Бета» (член). Другой участник ООО «Гамма». '
        'Окончание работ этапа 1: 30.04.2027; этапа 2: 31.05.2027.',
        {
            "Победитель": "ООО «Альфа»; АО «Бета»",
            "Другие участники": "ООО «Гамма»",
            "Дата исполнения договора": "31.05.2027", "Филиал/РЭС": "Тулэнерго",
        },
        id="rosseti_collective_winner_and_latest_completion_date",
    ),
]


# -------------------- UNIT TESTS --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("provider, message, expected", EXTRACTION_CASES)
async def test_returns_expected_client_result_and_sends_correct_request(
    monkeypatch, provider, message, expected
):
    """Проверяем передачу текста, параметров и результата без преобразований."""
    module, function = load_extractor(provider)
    send_request = AsyncMock(return_value=expected.copy())
    logger = Mock()
    monkeypatch.setattr(module, "client", Mock(send_request=send_request))
    monkeypatch.setattr(module, "logger", logger)

    result = await function(message)

    assert result == expected
    assert isinstance(result, dict)
    send_request.assert_awaited_once_with(
        system_prompt=module.SYSTEM_PROMPT,
        user_content=[{"type": "input_text", "text": USER_PROMPT_PREFIX + message}],
        guided_json=module.GUIDED_JSON,
        temperature=0.1,
    )
    logger.debug.assert_called_once_with(
        f"Результаты извлечения полей из протокола {provider.upper()}: {expected}"
    )
    logger.error.assert_not_called()


@pytest.mark.asyncio
async def test_sends_schema_with_exact_required_string_fields(
    extractor, mock_dependencies
):
    """Схема запрещает лишние поля и требует все нужные строковые поля."""
    provider, module, function = extractor
    send_request, _ = mock_dependencies
    send_request.return_value = {key: "" for key in EXPECTED_FIELDS[provider]}

    await function("Тестовый протокол")

    kwargs = send_request.await_args.kwargs
    schema = kwargs["guided_json"]

    assert schema["type"] == "object"
    assert set(schema["required"]) == EXPECTED_FIELDS[provider]
    assert set(schema["properties"]) == EXPECTED_FIELDS[provider]
    assert schema["additionalProperties"] is False
    assert all(field["type"] == "string" for field in schema["properties"].values())
    assert isinstance(kwargs["system_prompt"], str)
    assert kwargs["system_prompt"].strip()
    assert all(key in kwargs["system_prompt"] for key in EXPECTED_FIELDS[provider])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        pytest.param("", id="empty_string"),
        pytest.param(" \t\n ", id="whitespace_only"),
        pytest.param("���\x00", id="corrupted_ocr_text"),
        pytest.param("Протокол\nООО «Альфа»\nСумма: 100 руб.", id="multiline_unicode"),
        pytest.param("Длинный протокол\n" * 1000, id="long_document"),
        pytest.param(None, id="none"),
        pytest.param(123, id="integer"),
    ],
)
async def test_forwards_input_without_local_validation_or_truncation(
    extractor, mock_dependencies, message
):
    """Текущая реализация форматирует любую вводную и передает ее клиенту."""
    provider, module, function = extractor
    send_request, logger = mock_dependencies
    expected = {key: "" for key in EXPECTED_FIELDS[provider]}
    send_request.return_value = expected

    result = await function(message)

    assert result == expected
    send_request.assert_awaited_once_with(
        system_prompt=module.SYSTEM_PROMPT,
        user_content=[{"type": "input_text", "text": USER_PROMPT_PREFIX + str(message)}],
        guided_json=module.GUIDED_JSON,
        temperature=0.1,
    )
    logger.error.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_type, error_message",
    [
        pytest.param(TimeoutError, "Модель не ответила вовремя", id="timeout"),
        pytest.param(ConnectionError, "Нет соединения с LLM", id="connection_error"),
        pytest.param(ValueError, "Некорректный JSON модели", id="invalid_json"),
        pytest.param(RuntimeError, "Ошибка сервера модели", id="server_error"),
    ],
)
async def test_logs_client_error_and_reraises_original_exception(
    extractor, mock_dependencies, error_type, error_message
):
    """Ошибка не скрывается, не заменяется пустым словарем и не повторяется."""
    _, _, function = extractor
    send_request, logger = mock_dependencies
    original_error = error_type(error_message)
    send_request.side_effect = original_error

    with pytest.raises(error_type) as exc_info:
        await function("Протокол закупки")

    assert exc_info.value is original_error
    send_request.assert_awaited_once()
    logger.error.assert_called_once_with(f"Ошибка при обработке запроса: {error_message}")
    logger.debug.assert_not_called()


@pytest.mark.asyncio
async def test_propagates_async_cancellation_without_swallowing_it(
    extractor, mock_dependencies
):
    """Отмена запроса должна оставаться отменой задачи."""
    _, _, function = extractor
    send_request, logger = mock_dependencies
    send_request.side_effect = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await function("Протокол закупки")

    send_request.assert_awaited_once()
    logger.debug.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        pytest.param({}, id="empty_dict"),
        pytest.param({"Победитель": "ООО «Альфа»"}, id="missing_required_fields"),
        pytest.param({"Неизвестное поле": "значение"}, id="unexpected_field"),
        pytest.param({"Победитель": 123}, id="wrong_field_type"),
        pytest.param(None, id="none_response"),
        pytest.param("not a dict", id="non_dict_response"),
    ],
)
async def test_currently_returns_unvalidated_client_response_unchanged(
    extractor, mock_dependencies, response
):
    """Фиксируем отсутствие локальной валидации: это не гарантия корректности."""
    _, _, function = extractor
    send_request, _ = mock_dependencies
    send_request.return_value = response

    result = await function("Протокол закупки")

    assert result is response
    send_request.assert_awaited_once()


# -------------------- OPTIONAL LLM INTEGRATION TESTS --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("provider, message, expected", EXTRACTION_CASES)
async def test_real_model_extracts_expected_procurement_fields(
    provider, message, expected
):
    """Проверяем именно извлечение из текста, без моков; возможны сетевые расходы."""
    _, function = load_extractor(provider)

    result = await function(message)

    assert isinstance(result, dict)
    assert set(result) == EXPECTED_FIELDS[provider]
    assert all(isinstance(value, str) for value in result.values())
    assert result == expected
