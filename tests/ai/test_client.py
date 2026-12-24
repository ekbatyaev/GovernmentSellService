"""Unit- и интеграционные тесты LLMClient и парсера JSON.

Все тесты: python -m pytest -v test_llm_client.py
Только unit-тесты: python -m pytest -v test_llm_client.py -k "not live"
Только реальные запросы: python -m pytest -v test_llm_client.py -k live

Интеграционные тесты используют настройки приложения и обращаются к LLM.
Они не пропускаются автоматически. Запуск расходует токены.
Два регрессионных теста требуют исправления temperature и system_prompt.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call

import httpx
import pytest
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    NOT_GIVEN,
    OpenAIError,
)

# Если клиент находится в другом пакете, измените строку импорта.
import importlib

client_module = importlib.import_module("app.backend.ai.client")

LLMClient = client_module.LLMClient
LLMClientError = client_module.LLMClientError
LLMRequestError = client_module.LLMRequestError
LLMResponseParseError = client_module.LLMResponseParseError
_extract_json = client_module._extract_json


USER_CONTENT = [{"type": "input_text", "text": "Извлеки данные из протокола"}]

JSON_SCHEMA = {
    "type": "object",
    "properties": {"winner": {"type": "string"}},
    "required": ["winner"],
    "additionalProperties": False,
}


@pytest.fixture
def llm_client():
    """Клиент с тестовыми параметрами, не использующий реальные API-ключи."""
    return LLMClient(
        api_key="test-key",
        api_base="https://example.invalid/v1",
        model_name="test-model",
        max_tokens=2048,
        temperature=0.6,
        request_timeout=12.0,
        max_retries=3,
        system_prompt="Системный промпт клиента",
    )


@pytest.fixture
def mock_openai(monkeypatch):
    """Подменяем AsyncOpenAI, его контекстный менеджер и responses.create."""
    create = AsyncMock()
    api = MagicMock()
    api.responses.create = create

    context = MagicMock()
    context.__aenter__.return_value = api
    context.__aexit__.return_value = False

    openai_factory = Mock(return_value=context)
    logger = Mock()

    monkeypatch.setattr(client_module, "AsyncOpenAI", openai_factory)
    monkeypatch.setattr(client_module, "logger", logger)

    return SimpleNamespace(
        create=create,
        context=context,
        factory=openai_factory,
        logger=logger,
    )


def model_response(output_text):
    """Минимальный объект ответа Responses API."""
    return SimpleNamespace(output_text=output_text)


def api_error(status_code):
    """Настоящее исключение SDK OpenAI с указанным HTTP-статусом."""
    request = httpx.Request("POST", "https://example.invalid/v1/responses")
    response = httpx.Response(status_code, request=request)
    return APIStatusError(
        f"HTTP {status_code}", response=response, body={"error": "test"}
    )


def retryable_error(kind):
    request = httpx.Request("POST", "https://example.invalid/v1/responses")

    if kind == "timeout":
        return APITimeoutError(request=request)
    if kind == "connection":
        return APIConnectionError(request=request)
    if kind == "openai":
        return OpenAIError("Ошибка SDK")
    return api_error(int(kind))


# -------------------- _extract_json --------------------


@pytest.mark.parametrize(
    "content, expected",
    [
        pytest.param('{"winner": "Альфа"}', {"winner": "Альфа"}, id="json_object"),
        pytest.param('  \n {"code": 1} \t', {"code": 1}, id="outer_whitespace"),
        pytest.param('{"data": {"items": [1, true, null]}}',
                     {"data": {"items": [1, True, None]}}, id="nested_json"),
        pytest.param('{}', {}, id="empty_object"),
        pytest.param('{"name": "ООО «Альфа»"}',
                     {"name": "ООО «Альфа»"}, id="unicode"),
        pytest.param('{"text": "строка { внутри }"}',
                     {"text": "строка { внутри }"}, id="braces_inside_string"),
        pytest.param('[1, 2, 3]', [1, 2, 3], id="json_array"),
        pytest.param('null', None, id="json_null"),
        pytest.param('true', True, id="json_boolean"),
        pytest.param('"text"', "text", id="json_string"),
        pytest.param('12.5', 12.5, id="json_number"),
    ],
)
def test_extract_json_parses_valid_json(content, expected):
    """Парсер разбирает корректные JSON-значения и сохраняет их типы."""
    result = _extract_json(content)

    assert result == expected
    assert type(result) is type(expected)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param('```json\n{"winner": "Альфа"}\n```', id="json_fence"),
        pytest.param('```JSON\n{"winner": "Альфа"}\n```', id="uppercase_fence"),
        pytest.param('```\n{"winner": "Альфа"}\n```', id="plain_fence"),
        pytest.param('  ```json\n{"winner": "Альфа"}\n```  ', id="whitespace"),
    ],
)
def test_extract_json_removes_markdown_code_fences(content):
    """Markdown-ограждения не мешают разбору JSON."""
    assert _extract_json(content) == {"winner": "Альфа"}


@pytest.mark.parametrize(
    "content",
    [
        pytest.param('Вот результат: {"winner": "Альфа"}', id="leading_text"),
        pytest.param('{"winner": "Альфа"}\nГотово.', id="trailing_text"),
        pytest.param('Ответ:\n{"winner": "Альфа"}\nКонец', id="surrounding_text"),
    ],
)
def test_extract_json_recovers_object_from_surrounding_text(content):
    """Извлекаем объект из ответа с пояснениями модели."""
    assert _extract_json(content) == {"winner": "Альфа"}


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("", id="empty_string"),
        pytest.param(" \n\t ", id="whitespace"),
        pytest.param("Не удалось обработать запрос", id="plain_text"),
        pytest.param('{"winner":', id="incomplete_json"),
        pytest.param('{"winner": }', id="invalid_value"),
        pytest.param("{'winner': 'Альфа'}", id="single_quotes"),
        pytest.param('{"winner": "Альфа",}', id="trailing_comma"),
        pytest.param('{"a": 1} {"b": 2}', id="multiple_objects"),
        pytest.param('```json\n```', id="empty_markdown_fence"),
    ],
)
def test_extract_json_raises_parse_error_for_invalid_content(content):
    """Нераспознаваемый ответ должен вызвать специальное исключение."""
    with pytest.raises(LLMResponseParseError, match="Не удалось распарсить") as exc:
        _extract_json(content)

    assert repr(content) in str(exc.value)
    assert isinstance(exc.value, LLMClientError)


def test_extract_json_preserves_original_json_decode_error():
    """Ошибка разбора извлеченного объекта сохраняется в цепочке исключений."""
    import json

    with pytest.raises(LLMResponseParseError) as exc:
        _extract_json('Результат: {"a": }')

    assert isinstance(exc.value.__cause__, json.JSONDecodeError)


# -------------------- send_request: корректный запрос --------------------


@pytest.mark.asyncio
async def test_send_request_creates_openai_client_with_configured_connection(
    llm_client, mock_openai
):
    """Проверяем URL, ключ, таймаут и закрытие асинхронного клиента."""
    mock_openai.create.return_value = model_response('{"ok": true}')

    result = await llm_client.send_request(USER_CONTENT)

    assert result == {"ok": True}
    mock_openai.factory.assert_called_once_with(
        api_key="test-key",
        base_url="https://example.invalid/v1",
        timeout=12.0,
    )
    mock_openai.context.__aenter__.assert_awaited_once()
    mock_openai.context.__aexit__.assert_awaited_once_with(None, None, None)


@pytest.mark.asyncio
async def test_send_request_passes_model_prompt_schema_and_generation_parameters(
    llm_client, mock_openai
):
    """Проверяем все передаваемые в Responses API параметры."""
    mock_openai.create.return_value = model_response('{"winner": "Альфа"}')

    result = await llm_client.send_request(
        user_content=USER_CONTENT,
        guided_json=JSON_SCHEMA,
        system_prompt="Извлеки победителя",
        temperature=0.2,
    )

    assert result == {"winner": "Альфа"}
    mock_openai.create.assert_awaited_once_with(
        model="test-model",
        instructions="Извлеки победителя",
        max_output_tokens=2048,
        temperature=0.2,
        input=[{"role": "user", "content": USER_CONTENT}],
        text={
            "format": {
                "type": "json_schema",
                "name": "extraction",
                "schema": JSON_SCHEMA,
                "strict": True,
            }
        },
        stream=False,
    )
    mock_openai.logger.warning.assert_not_called()


@pytest.mark.asyncio
async def test_send_request_omits_text_format_when_schema_is_not_provided(
    llm_client, mock_openai
):
    mock_openai.create.return_value = model_response('{}')

    assert await llm_client.send_request(USER_CONTENT) == {}

    kwargs = mock_openai.create.await_args.kwargs
    assert kwargs["text"] is NOT_GIVEN
    assert kwargs["temperature"] == llm_client.temperature
    mock_openai.create.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_request_preserves_explicit_empty_schema(llm_client, mock_openai):
    mock_openai.create.return_value = model_response('{}')

    await llm_client.send_request(USER_CONTENT, guided_json={})

    assert mock_openai.create.await_args.kwargs["text"] == {
        "format": {
            "type": "json_schema", "name": "extraction", "schema": {}, "strict": True
        }
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user_content",
    [
        pytest.param("Обычный текст", id="string"),
        pytest.param([], id="empty_list"),
        pytest.param("", id="empty_string"),
        pytest.param(None, id="none"),
        pytest.param([{"type": "input_text", "text": "Привет"},
                      {"type": "input_text", "text": "Мир"}], id="multiple_blocks"),
    ],
)
async def test_send_request_forwards_user_content_unchanged(
    llm_client, mock_openai, user_content
):
    """Клиент не меняет структуру и содержимое переданного сообщения."""
    mock_openai.create.return_value = model_response('{}')

    await llm_client.send_request(user_content)

    assert mock_openai.create.await_args.kwargs["input"] == [
        {"role": "user", "content": user_content}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output_text, expected",
    [
        pytest.param('{"a": 1}', {"a": 1}, id="json_object"),
        pytest.param('```json\n{"a": 1}\n```', {"a": 1}, id="markdown_json"),
        pytest.param('Результат: {"a": 1}', {"a": 1}, id="surrounding_text"),
        pytest.param('{}', {}, id="empty_dict"),
    ],
)
async def test_send_request_returns_parsed_json_on_first_attempt(
    llm_client, mock_openai, output_text, expected
):
    """Проверяем реальные вызовы парсера, не подменяя _extract_json."""
    mock_openai.create.return_value = model_response(output_text)

    result = await llm_client.send_request(USER_CONTENT)

    assert result == expected
    mock_openai.create.assert_awaited_once()
    mock_openai.logger.warning.assert_not_called()


# -------------------- send_request: повторные попытки --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["timeout", "connection", "openai", "429", "500", "502", "503"])
async def test_send_request_retries_transient_error_and_returns_success(
    llm_client, mock_openai, kind
):
    """Таймауты, сетевые ошибки, ошибки SDK, HTTP 429 и 5xx допускают повтор."""
    mock_openai.create.side_effect = [
        retryable_error(kind),
        model_response('{"ok": true}'),
    ]

    result = await llm_client.send_request(USER_CONTENT)

    assert result == {"ok": True}
    assert mock_openai.create.await_count == 2
    assert mock_openai.create.await_args_list[0] == mock_openai.create.await_args_list[1]
    mock_openai.logger.warning.assert_called_once()
    assert "1/3" in mock_openai.logger.warning.call_args.args[0]
    mock_openai.context.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("output_text", [None, "", "не JSON", '{"a": }'])
async def test_send_request_retries_invalid_or_empty_model_response(
    llm_client, mock_openai, output_text
):
    """Некорректный JSON модели вызывает повторный запрос."""
    mock_openai.create.side_effect = [
        model_response(output_text),
        model_response('{"ok": true}'),
    ]

    assert await llm_client.send_request(USER_CONTENT) == {"ok": True}

    assert mock_openai.create.await_count == 2
    mock_openai.logger.warning.assert_called_once()
    assert "Ошибка парсинга ответа на попытке 1/3" in (
        mock_openai.logger.warning.call_args.args[0]
    )


@pytest.mark.asyncio
async def test_send_request_returns_success_on_last_allowed_attempt(
    llm_client, mock_openai
):
    mock_openai.create.side_effect = [
        retryable_error("timeout"),
        api_error(503),
        model_response('{"ok": true}'),
    ]

    assert await llm_client.send_request(USER_CONTENT) == {"ok": True}

    assert mock_openai.create.await_count == 3
    assert mock_openai.logger.warning.call_count == 2
    assert "1/3" in mock_openai.logger.warning.call_args_list[0].args[0]
    assert "2/3" in mock_openai.logger.warning.call_args_list[1].args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["timeout", "connection", "openai", "429", "500", "503"])
async def test_send_request_raises_request_error_after_retries_are_exhausted(
    llm_client, mock_openai, kind
):
    """При исчерпании попыток возвращается LLMRequestError с исходной причиной."""
    errors = [retryable_error(kind) for _ in range(llm_client.max_retries)]
    mock_openai.create.side_effect = errors

    with pytest.raises(LLMRequestError, match=r"Превышено количество попыток \(3\)") as exc:
        await llm_client.send_request(USER_CONTENT)

    assert exc.value.__cause__ is errors[-1]
    assert isinstance(exc.value, LLMClientError)
    assert mock_openai.create.await_count == 3
    assert mock_openai.logger.warning.call_count == 3
    mock_openai.context.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("output_text", [None, "", "incorrect JSON"])
async def test_send_request_raises_request_error_after_repeated_parse_errors(
    llm_client, mock_openai, output_text
):
    mock_openai.create.return_value = model_response(output_text)

    with pytest.raises(LLMRequestError, match="Превышено количество попыток") as exc:
        await llm_client.send_request(USER_CONTENT)

    assert isinstance(exc.value.__cause__, LLMResponseParseError)
    assert mock_openai.create.await_count == 3
    assert mock_openai.logger.warning.call_count == 3
    for attempt, log_call in enumerate(mock_openai.logger.warning.call_args_list, 1):
        assert f"Ошибка парсинга ответа на попытке {attempt}/3" in log_call.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("max_retries", [1, 2, 4])
async def test_send_request_respects_configured_attempt_limit(
    llm_client, mock_openai, max_retries
):
    llm_client.max_retries = max_retries
    mock_openai.create.side_effect = retryable_error("timeout")

    with pytest.raises(LLMRequestError, match=rf"Превышено количество попыток \({max_retries}\)"):
        await llm_client.send_request(USER_CONTENT)

    assert mock_openai.create.await_count == max_retries
    assert mock_openai.logger.warning.call_count == max_retries
    assert mock_openai.logger.warning.call_args_list == [
        call(f"Таймаут на попытке {attempt}/{max_retries}")
        for attempt in range(1, max_retries + 1)
    ]


# -------------------- send_request: ошибки без повторов --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422])
async def test_send_request_rejects_non_retryable_http_error_immediately(
    llm_client, mock_openai, status_code
):
    """HTTP 4xx, кроме 429, не должны расходовать оставшиеся попытки."""
    original_error = api_error(status_code)
    mock_openai.create.side_effect = original_error

    with pytest.raises(LLMRequestError, match=rf"Запрос отклонён \({status_code}\)") as exc:
        await llm_client.send_request(USER_CONTENT)

    assert exc.value.__cause__ is original_error
    assert original_error.message in str(exc.value)
    mock_openai.create.assert_awaited_once()
    mock_openai.logger.warning.assert_not_called()
    mock_openai.context.__aexit__.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_request_stops_retries_when_permanent_error_follows_transient_error(
    llm_client, mock_openai
):
    permanent_error = api_error(401)
    mock_openai.create.side_effect = [api_error(503), permanent_error]

    with pytest.raises(LLMRequestError, match=r"Запрос отклонён \(401\)") as exc:
        await llm_client.send_request(USER_CONTENT)

    assert exc.value.__cause__ is permanent_error
    assert mock_openai.create.await_count == 2
    mock_openai.logger.warning.assert_called_once()


@pytest.mark.asyncio
async def test_send_request_propagates_unexpected_exception_and_closes_client(
    llm_client, mock_openai
):
    """Неизвестная программная ошибка не маскируется как ошибка API."""
    original_error = RuntimeError("Неожиданная ошибка")
    mock_openai.create.side_effect = original_error

    with pytest.raises(RuntimeError, match="Неожиданная ошибка") as exc:
        await llm_client.send_request(USER_CONTENT)

    assert exc.value is original_error
    mock_openai.create.assert_awaited_once()
    mock_openai.context.__aexit__.assert_awaited_once()
    assert mock_openai.context.__aexit__.await_args.args[1] is original_error
    mock_openai.logger.warning.assert_not_called()


@pytest.mark.asyncio
async def test_send_request_propagates_cancellation_without_retry(
    llm_client, mock_openai
):
    mock_openai.create.side_effect = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await llm_client.send_request(USER_CONTENT)

    mock_openai.create.assert_awaited_once()
    mock_openai.context.__aexit__.assert_awaited_once()
    mock_openai.logger.warning.assert_not_called()


# -------------------- Регрессионные тесты параметров --------------------


@pytest.mark.asyncio
async def test_send_request_preserves_explicit_zero_temperature(
    llm_client, mock_openai
):
    """Нулевая температура является допустимым явно заданным значением."""
    mock_openai.create.return_value = model_response('{}')

    await llm_client.send_request(USER_CONTENT, temperature=0.0)

    assert mock_openai.create.await_args.kwargs["temperature"] == 0.0


@pytest.mark.asyncio
async def test_send_request_uses_default_system_prompt_when_argument_omitted(
    llm_client, mock_openai
):
    """При отсутствии аргумента используется системный промпт экземпляра."""
    mock_openai.create.return_value = model_response('{}')

    await llm_client.send_request(USER_CONTENT)

    assert llm_client.system_prompt
    assert mock_openai.create.await_args.kwargs["instructions"] == llm_client.system_prompt


# -------------------- Текущее поведение и ограничения --------------------
# Следующие тесты фиксируют существующую реализацию, а не желаемый контракт.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output_text, expected",
    [
        pytest.param('[]', [], id="array"),
        pytest.param('null', None, id="null"),
        pytest.param('"text"', "text", id="string"),
        pytest.param('123', 123, id="integer"),
        pytest.param('{}', {}, id="missing_required_field"),
        pytest.param('{"winner": 123}', {"winner": 123}, id="wrong_field_type"),
        pytest.param('{"extra": true}', {"extra": True}, id="unexpected_field"),
    ],
)
async def test_currently_returns_json_without_local_schema_validation(
    llm_client, mock_openai, output_text, expected
):
    """Схема передается серверу, но локальной проверки результата нет."""
    mock_openai.create.return_value = model_response(output_text)

    result = await llm_client.send_request(USER_CONTENT, guided_json=JSON_SCHEMA)

    assert result == expected
    assert type(result) is type(expected)
    mock_openai.create.assert_awaited_once()
    mock_openai.logger.warning.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("max_retries", [0, -1])
async def test_currently_nonpositive_attempt_limit_raises_without_sending_request(
    llm_client, mock_openai, max_retries
):
    """При нулевом или отрицательном лимите Responses API не вызывается."""
    llm_client.max_retries = max_retries

    with pytest.raises(LLMRequestError, match=rf"Превышено количество попыток \({max_retries}\)") as exc:
        await llm_client.send_request(USER_CONTENT)

    assert exc.value.__cause__ is None
    mock_openai.create.assert_not_awaited()
    mock_openai.logger.warning.assert_not_called()


# -------------------- INTEGRATION TESTS: РЕАЛЬНАЯ LLM --------------------
# Здесь нет monkeypatch, AsyncMock или подмены ответа сервера.
# Используются реальные настройки app.settings, передаются только тестовые данные.


@pytest.fixture
def live_client():
    """Реальный клиент с небольшим лимитом генерации и одной внешней попыткой."""
    return LLMClient(
        max_tokens=4096,
        temperature=0.1,
        request_timeout=45.0,
        max_retries=1,
    )


def text_input(text):
    return [{"type": "input_text", "text": text}]


@pytest.mark.asyncio
async def test_live_request_returns_expected_json_with_guided_schema(live_client):
    """Проверяем доступность сервера, ключ, Responses API и structured output."""
    result = await live_client.send_request(
        user_content=text_input("Извлеки победителя: ООО Альфа."),
        system_prompt='Верни только JSON с ключом winner. Значение: "ООО Альфа".',
        guided_json=JSON_SCHEMA,
    )

    assert isinstance(result, dict)
    assert result == {"winner": "ООО Альфа"}


@pytest.mark.asyncio
async def test_live_request_returns_expected_json_without_guided_schema(live_client):
    """Модель должна вернуть разбираемый JSON даже без серверной JSON-схемы."""
    result = await live_client.send_request(
        user_content=text_input("Сложи числа 2 и 3. Верни только JSON с ключом sum."),
        system_prompt="Возвращай только JSON, значение суммы — целое число.",
    )

    assert isinstance(result, dict)
    assert result == {"sum": 5}
    assert type(result["sum"]) is int


@pytest.mark.asyncio
async def test_live_request_follows_explicit_system_prompt(live_client):
    """Системный промпт определяет ответ на тестовое сообщение."""
    schema = {
        "type": "object",
        "properties": {"status": {"type": "string"}},
        "required": ["status"],
        "additionalProperties": False,
    }
    result = await live_client.send_request(
        user_content=text_input("PING"),
        system_prompt='Если пользователь прислал PING, верни {"status": "ready"}.',
        guided_json=schema,
    )

    assert result == {"status": "ready"}


@pytest.mark.asyncio
async def test_live_request_extracts_fields_from_multiline_cyrillic_text(live_client):
    """Проверяем сохранение кириллицы и извлечение нескольких типов данных."""
    schema = {
        "type": "object",
        "properties": {
            "supplier": {"type": "string"},
            "inn": {"type": "string"},
            "amount": {"type": "integer"},
        },
        "required": ["supplier", "inn", "amount"],
        "additionalProperties": False,
    }
    result = await live_client.send_request(
        user_content=text_input(
            'Протокол закупки № 42\n'
            'Поставщик: ООО «Север»\n'
            'ИНН: 7701234567\n'
            'Сумма договора: 125000 руб.'
        ),
        system_prompt=(
            "Извлеки поставщика, ИНН и сумму договора. "
            "Сохрани имя поставщика точно как в тексте. "
            "ИНН верни строкой, сумму — целым числом."
        ),
        guided_json=schema,
    )

    assert isinstance(result, dict)
    assert result == {
        "supplier": "ООО «Север»",
        "inn": "7701234567",
        "amount": 125000,
    }
    assert type(result["amount"]) is int


@pytest.mark.asyncio
async def test_live_request_respects_required_fields_and_disallows_extra_fields(live_client):
    """Схема ограничивает структуру ответа, в том числе при лишних данных во вводе."""
    schema = {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "count": {"type": "integer"},
        },
        "required": ["code", "count"],
        "additionalProperties": False,
    }
    result = await live_client.send_request(
        user_content=text_input("Код: X42. Количество: 7. Комментарий: тест."),
        system_prompt="Извлеки только код и количество. Возвращай JSON.",
        guided_json=schema,
    )

    assert isinstance(result, dict)
    assert set(result) == {"code", "count"}
    assert result["code"] == "X42"
    assert type(result["count"]) is int
    assert result["count"] == 7


@pytest.mark.asyncio
async def test_live_request_handles_multiple_input_text_blocks(live_client):
    """Проверяем обработку нескольких блоков input_text одним запросом."""
    schema = {
        "type": "object",
        "properties": {"first": {"type": "integer"}, "second": {"type": "integer"}},
        "required": ["first", "second"],
        "additionalProperties": False,
    }
    result = await live_client.send_request(
        user_content=[
            {"type": "input_text", "text": "Первое число: 11."},
            {"type": "input_text", "text": "Второе число: 22."},
        ],
        system_prompt="Верни первое и второе числа в JSON как first и second.",
        guided_json=schema,
    )

    assert result == {"first": 11, "second": 22}


@pytest.mark.asyncio
async def test_live_request_rejects_invalid_json_schema(live_client):
    """Некорректная схема должна быть отвергнута сервером или шлюзом."""
    invalid_schema = {
        "type": "object",
        "properties": {"value": {"type": "definitely-not-a-valid-json-type"}},
        "required": ["value"],
        "additionalProperties": False,
    }

    with pytest.raises(LLMRequestError) as exc:
        await live_client.send_request(
            user_content=text_input("Верни value равным 1."),
            system_prompt="Верни JSON.",
            guided_json=invalid_schema,
        )

    # Не считаем сетевую ошибку или таймаут успешным отклонением схемы.
    assert isinstance(exc.value.__cause__, APIStatusError)
    assert exc.value.__cause__.status_code in (400, 422)


@pytest.mark.asyncio
async def test_live_request_rejects_nonexistent_model(live_client):
    """Запрос к заведомо неизвестной модели должен завершиться ошибкой API."""
    live_client.model_name = "nonexistent-test-model-8c3d6fd4-4dcf-484d-b725"

    with pytest.raises(LLMRequestError) as exc:
        await live_client.send_request(
            user_content=text_input("Верни JSON с полем winner."),
            system_prompt="Верни JSON.",
            guided_json=JSON_SCHEMA,
        )

    # Проверяем именно отказ из-за запроса, а не недоступность сервера.
    assert isinstance(exc.value.__cause__, APIStatusError)
    assert exc.value.__cause__.status_code in (400, 403, 404, 422)
