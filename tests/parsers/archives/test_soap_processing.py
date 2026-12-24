"""SOAP, HTTP и загрузка архивов: один файл тестов четырех модулей.

Запуск: python -m pytest -v test_archive_service.py

HTTP-запросы проходят через настоящий httpx.AsyncClient и MockTransport:
нет подключения к ЕИС, используются только тестовый токен, XML и ZIP.
Tenacity повторяет запросы, но ожидание подменено, чтобы тесты были быстрыми.
Тесты с префиксом test_regression_ фиксируют желаемый контракт и могут
обнаружить дефекты в текущей реализации. Skip/xfail не используются.
"""

import asyncio
import io
import zipfile
from collections import deque
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID
from xml.etree import ElementTree as ET
from xml.parsers.expat import ExpatError
from xml.sax.saxutils import escape

import httpx
import pytest
import pytest_asyncio
from pydantic import ValidationError

from app.backend.parsers.archives import config, download, functions, soap
from app.backend.parsers.archives.schemas import ParseSoapResponse


BASE_URL = "https://service.example.invalid/soap"
ARCHIVE_URL = "https://service.example.invalid/archive?docRequestUid=req-1&compoundUid=arc-1"
ARCHIVE_URL_2 = "https://service.example.invalid/archive?compoundUid=arc-2"
TOKEN = "test-token"
ENVELOPE = "<test-request/>"
NOW = datetime(2026, 12, 24, 10, 30, 45)


def soap_xml(*urls, code=None, message=None, prefix="soap", response_prefix="ns2"):
    """Реалистичный XML: коды приходят строкой, а одна ссылка — не список."""
    links = "".join(f"<archiveUrl>{escape(url)}</archiveUrl>" for url in urls)
    error = ""
    if code is not None or message is not None:
        code_xml = "" if code is None else f"<code>{escape(str(code))}</code>"
        message_xml = "" if message is None else f"<message>{escape(message)}</message>"
        error = f"<errorInfo>{code_xml}{message_xml}</errorInfo>"
    return (
        f'<{prefix}:Envelope xmlns:{prefix}="http://schemas.xmlsoap.org/soap/envelope/" '
        f'xmlns:{response_prefix}="http://zakupki.gov.ru/fz44/get-docs-ip/ws">'
        f'<{prefix}:Body><{response_prefix}:getDocsByOrgRegionResponse>'
        f'<dataInfo>{links}{error}</dataInfo>'
        f'</{response_prefix}:getDocsByOrgRegionResponse></{prefix}:Body></{prefix}:Envelope>'
    )


def soap_fault():
    return (
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        '<soap:Body><soap:Fault><faultcode>soap:Server</faultcode>'
        '<faultstring>Service unavailable</faultstring></soap:Fault>'
        '</soap:Body></soap:Envelope>'
    )


def zip_bytes():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("test.xml", "<root>Тест</root>")
    return buffer.getvalue()


def http_error(status):
    request = httpx.Request("GET", ARCHIVE_URL)
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)


def network_error(kind):
    request = httpx.Request("GET", ARCHIVE_URL)
    return kind("network failure", request=request)


@pytest_asyncio.fixture
async def service_http(monkeypatch, tmp_path):
    """Настоящий HTTPX с контролируемой очередью ответов, без сетевого доступа."""
    responses = deque()
    requests = []

    async def handler(request):
        requests.append(request)
        assert responses, f"Unexpected request: {request.method} {request.url}"
        outcome = responses.popleft()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    settings = SimpleNamespace(
        token=TOKEN, base_url=BASE_URL, soap_timeout=11, download_timeout=7,
        download_url="https://service.example.invalid/fallback", tmp_dir=tmp_path,
        max_concurrent_semaphore=2,
    )
    logger = Mock()
    retry_logger = Mock()
    soap_sleep = AsyncMock()
    download_sleep = AsyncMock()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for module in (soap, download):
            monkeypatch.setattr(module, "async_client", client)
            monkeypatch.setattr(module, "settings", settings)
            monkeypatch.setattr(module, "logger", logger)
        monkeypatch.setattr(functions, "logger", retry_logger)
        monkeypatch.setattr(soap, "soap_rate_limiter", asyncio.Semaphore(1))
        monkeypatch.setattr(download, "_download_semaphore", asyncio.Semaphore(2))
        monkeypatch.setattr(soap.soap_post.retry, "sleep", soap_sleep)
        monkeypatch.setattr(download._stream_download.retry, "sleep", download_sleep)
        yield SimpleNamespace(
            responses=responses, requests=requests, settings=settings, logger=logger,
            retry_logger=retry_logger, soap_sleep=soap_sleep, download_sleep=download_sleep,
        )


# -------------------- config.py / functions.py --------------------


def test_config_creates_httpx_client_containing_default_headers_and_timeout():
    assert isinstance(config.async_client, httpx.AsyncClient)
    assert config.async_client.headers["User-Agent"] == config.DEFAULT_HEADERS["User-Agent"]
    assert config.async_client.headers["Referer"] == "https://zakupki.gov.ru/"
    assert config.async_client.headers["Accept"] == "*/*"
    assert config.async_client.timeout.connect == 30
    assert config.async_client.timeout.read == 30
    assert config.async_client.timeout.write == 30
    assert config.async_client.timeout.pool == 30


@pytest.mark.parametrize("status, expected", [
    (200, False), (204, False), (301, False), (302, False), (399, False),
    (400, False), (401, False), (403, False), (404, False), (408, False),
    (422, False), (428, False), (429, True), (499, False),
    (500, True), (502, True), (503, True), (504, True), (599, True),
])
def test_retry_classifier_separates_http_status_codes(status, expected):
    assert functions.is_retryable_http_error(http_error(status)) is expected


@pytest.mark.parametrize("kind", [
    httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
    httpx.WriteTimeout, httpx.PoolTimeout, httpx.ReadError, httpx.RemoteProtocolError,
])
def test_retry_classifier_marks_network_errors_as_retryable(kind):
    assert functions.is_retryable_http_error(network_error(kind)) is True


@pytest.mark.parametrize("error", [
    ValueError("invalid input"), TypeError("wrong type"), OSError("disk failure"),
    soap.ServiceError(10, "service error"), soap.RateLimitExceeded(13, "limit"),
    download._NotFound(), asyncio.CancelledError(), httpx.InvalidURL("bad URL"),
])
def test_retry_classifier_does_not_retry_non_http_or_service_body_errors(error):
    assert functions.is_retryable_http_error(error) is False


def test_log_retry_records_attempt_and_original_exception(monkeypatch):
    logger = Mock()
    monkeypatch.setattr(functions, "logger", logger)
    error = RuntimeError("test error")
    outcome = Mock()
    outcome.exception.return_value = error
    functions.log_retry(SimpleNamespace(outcome=outcome, attempt_number=2))
    outcome.exception.assert_called_once_with()
    logger.warning.assert_called_once_with("Повтор запроса (попытка 2) после ошибки: test error")


# -------------------- parse_soap_response --------------------


@pytest.mark.parametrize("urls", [(), (ARCHIVE_URL,), (ARCHIVE_URL, ARCHIVE_URL_2)])
def test_parse_soap_response_returns_list_for_zero_one_or_multiple_archive_urls(urls):
    result = soap.parse_soap_response(soap_xml(*urls))
    assert isinstance(result, ParseSoapResponse)
    assert result.archive_urls == list(urls)
    assert isinstance(result.archive_urls, list)
    assert all(isinstance(url, str) for url in result.archive_urls)
    assert result.code is None
    assert result.message is None


@pytest.mark.parametrize("code, message", [(13, "Лимит"), (7, "Ошибка"), (0, None), (None, "Ошибка без кода")])
def test_parse_soap_response_distinguishes_numeric_code_and_message(code, message):
    result = soap.parse_soap_response(soap_xml(code=code, message=message))
    assert result.code == code
    assert result.message == message
    assert result.archive_urls == []
    if code is not None:
        assert type(result.code) is int


def test_parse_soap_response_keeps_links_and_error_info_separate():
    result = soap.parse_soap_response(soap_xml(ARCHIVE_URL, code=13, message="Лимит"))
    assert result.archive_urls == [ARCHIVE_URL]
    assert result.code == 13
    assert result.message == "Лимит"


@pytest.mark.parametrize("malformed", ["", "not XML", "<soap:Envelope>", "<a><b></a>"])
def test_parse_soap_response_raises_xml_parse_error_for_malformed_body(malformed):
    with pytest.raises(ExpatError):
        soap.parse_soap_response(malformed)


def test_parse_soap_response_rejects_non_numeric_error_code():
    with pytest.raises(ValidationError):
        soap.parse_soap_response(soap_xml(code="not-an-integer", message="Ошибка"))


def test_parse_soap_response_rejects_single_nested_object_as_archive_url():
    xml = soap_xml(ARCHIVE_URL).replace(escape(ARCHIVE_URL), "<url>nested</url>")
    with pytest.raises(ValidationError):
        soap.parse_soap_response(xml)


@pytest.mark.parametrize("field, xml", [
    pytest.param("dataInfo", soap_xml().replace("<dataInfo></dataInfo>",
                 "<dataInfo>invalid</dataInfo>"), id="data_info"),
    pytest.param("errorInfo", soap_xml().replace("<dataInfo></dataInfo>",
                 "<dataInfo><errorInfo>invalid</errorInfo></dataInfo>"), id="error_info"),
])
def test_parse_soap_response_rejects_non_mapping_service_blocks(field, xml):
    """Текст вместо структурированного блока должен вызывать ошибку формата."""
    with pytest.raises(ValueError, match=f"Некорректный формат {field}"):
        soap.parse_soap_response(xml)


# -------------------- soap_post: классификация HTTP и SOAP --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("urls", [(), (ARCHIVE_URL,), (ARCHIVE_URL, ARCHIVE_URL_2)])
async def test_soap_post_success_returns_typed_dictionary_and_correct_request(service_http, urls):
    h = service_http
    h.responses.append(httpx.Response(200, text=soap_xml(*urls)))
    result = await soap.soap_post(ENVELOPE)
    assert isinstance(result, dict)
    assert result == {"httpStatus": 200, "archive_urls": list(urls), "code": None, "message": None}
    assert type(result["httpStatus"]) is int
    request, = h.requests
    assert request.method == "POST"
    assert str(request.url) == BASE_URL
    assert request.headers["Content-Type"] == "text/xml; charset=utf-8"
    assert request.headers["individualPerson_token"] == TOKEN
    assert request.content.decode() == ENVELOPE
    assert request.extensions["timeout"]["read"] == 11
    h.soap_sleep.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("code, message, error_type", [
    (13, "Лимит", soap.RateLimitExceeded),
    (7, "Ошибка", soap.ServiceError),
    (None, "Ошибка без кода", soap.ServiceError),
    (7, None, soap.ServiceError),
    (0, "Сообщение", soap.ServiceError),
])
async def test_soap_post_http_200_with_error_body_raises_exact_service_exception(service_http, code,
                                                                                 message, error_type):
    h = service_http
    h.responses.append(httpx.Response(200, text=soap_xml(ARCHIVE_URL, code=code, message=message)))
    with pytest.raises(error_type) as exc:
        await soap.soap_post(ENVELOPE)
    assert type(exc.value) is error_type  # RateLimitExceeded — подкласс ServiceError.
    assert exc.value.code == code
    assert exc.value.message == message
    assert isinstance(exc.value, soap.ServiceError)
    assert len(h.requests) == 1
    h.soap_sleep.assert_not_awaited()
    h.logger.error.assert_called_once()


@pytest.mark.asyncio
async def test_soap_post_zero_code_without_message_is_success(service_http):
    service_http.responses.append(httpx.Response(200, text=soap_xml(code=0)))
    result = await soap.soap_post(ENVELOPE)
    assert result["code"] == 0
    assert result["message"] is None
    assert result["archive_urls"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 408, 422, 302])
async def test_soap_post_permanent_http_error_does_not_parse_body_or_retry(service_http, status):
    h = service_http
    # Даже если в теле код 13, HTTP-ошибка имеет приоритет.
    h.responses.append(httpx.Response(status, text=soap_xml(code=13, message="Лимит")))
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await soap.soap_post(ENVELOPE)
    assert exc.value.response.status_code == status
    assert len(h.requests) == 1
    h.soap_sleep.assert_not_awaited()
    h.logger.error.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_soap_post_retries_transient_http_error_and_recovers(service_http, status):
    h = service_http
    h.responses.extend([
        httpx.Response(status, text="temporary error"),
        httpx.Response(200, text=soap_xml(ARCHIVE_URL)),
    ])
    result = await soap.soap_post(ENVELOPE)
    assert result["archive_urls"] == [ARCHIVE_URL]
    assert len(h.requests) == 2
    assert h.requests[0].content == h.requests[1].content
    h.soap_sleep.assert_awaited_once()
    h.retry_logger.warning.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 503])
async def test_soap_post_raises_last_http_error_after_three_attempts(service_http, status):
    h = service_http
    h.responses.extend(httpx.Response(status) for _ in range(3))
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await soap.soap_post(ENVELOPE)
    assert exc.value.response.status_code == status
    assert len(h.requests) == 3
    assert h.soap_sleep.await_count == 2
    assert h.retry_logger.warning.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [httpx.ConnectError, httpx.ReadTimeout, httpx.RemoteProtocolError])
async def test_soap_post_retries_network_errors_before_success(service_http, kind):
    h = service_http
    h.responses.extend([network_error(kind), httpx.Response(200, text=soap_xml())])
    assert (await soap.soap_post(ENVELOPE))["archive_urls"] == []
    assert len(h.requests) == 2
    h.soap_sleep.assert_awaited_once()


@pytest.mark.asyncio
async def test_soap_post_reraises_last_network_error_after_retry_limit(service_http):
    h = service_http
    errors = [network_error(httpx.ReadTimeout) for _ in range(3)]
    h.responses.extend(errors)
    with pytest.raises(httpx.ReadTimeout) as exc:
        await soap.soap_post(ENVELOPE)
    assert exc.value is errors[-1]
    assert len(h.requests) == 3
    assert h.soap_sleep.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("body, error", [
    ("not xml", ExpatError),
    (soap_xml(code="wrong"), ValidationError),
])
async def test_soap_post_malformed_body_is_not_a_retryable_http_error(service_http, body, error):
    h = service_http
    h.responses.append(httpx.Response(200, text=body))
    with pytest.raises(error):
        await soap.soap_post(ENVELOPE)
    assert len(h.requests) == 1
    h.soap_sleep.assert_not_awaited()


# -------------------- get_docs_by_region --------------------


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.replace(tzinfo=tz)


@pytest.fixture
def region_dependencies(monkeypatch, service_http):
    """Убираем только паузу внешнего цикла, сохраняя настоящую SOAP-обработку."""
    sleep = AsyncMock()
    monkeypatch.setattr(soap, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(soap, "datetime", FrozenDateTime)
    return sleep


def assert_request_fields(request, region, document_type, date, subsystem):
    root = ET.fromstring(request.content)
    assert root.findtext(".//individualPerson_token") == TOKEN
    assert UUID(root.findtext(".//id")).version == 4
    assert root.findtext(".//mode") == "PROD"
    assert root.findtext(".//createDateTime") == "2026-12-24T10:30:45"
    assert root.findtext(".//orgRegion") == region
    assert root.findtext(".//documentType223") == document_type
    assert root.findtext(".//subsystemType") == subsystem
    assert root.findtext(".//exactDate") == date


@pytest.mark.asyncio
@pytest.mark.parametrize("document_type", ["purchaseNotice", "purchaseProtocol"])
async def test_get_docs_by_region_keeps_document_type_and_explicit_date_distinct(service_http, region_dependencies,
                                                                                 document_type):
    h = service_http
    h.responses.append(httpx.Response(200, text=soap_xml(ARCHIVE_URL)))
    result = await soap.get_docs_by_region("52", document_type, exact_date="2026-12-20", subsystem_type="RI223")
    assert result["archive_urls"] == [ARCHIVE_URL]
    assert_request_fields(h.requests[0], "52", document_type, "2026-12-20", "RI223")
    region_dependencies.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_docs_by_region_uses_yesterday_and_default_subsystem(service_http, region_dependencies):
    h = service_http
    h.responses.append(httpx.Response(200, text=soap_xml()))
    assert (await soap.get_docs_by_region("77", "purchaseNotice"))["archive_urls"] == []
    assert_request_fields(h.requests[0], "77", "purchaseNotice", "2026-12-23", "RI223")


@pytest.mark.asyncio
async def test_get_docs_by_region_does_not_retry_valid_empty_archive_list(service_http, region_dependencies):
    h = service_http
    h.responses.append(httpx.Response(200, text=soap_xml()))
    result = await soap.get_docs_by_region("52", "purchaseNotice")
    assert result != {}
    assert result["archive_urls"] == []
    assert result["httpStatus"] == 200
    assert len(h.requests) == 1
    region_dependencies.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_docs_by_region_waits_after_service_code_13_then_recovers(service_http, region_dependencies):
    h = service_http
    h.responses.extend([
        httpx.Response(200, text=soap_xml(code=13, message="Лимит")),
        httpx.Response(200, text=soap_xml(ARCHIVE_URL)),
    ])
    assert (await soap.get_docs_by_region("52", "purchaseNotice"))["archive_urls"] == [ARCHIVE_URL]
    assert len(h.requests) == 2
    region_dependencies.assert_awaited_once_with(h.settings.download_timeout)
    h.soap_sleep.assert_not_awaited()  # Это внешний retry, не HTTP retry.


@pytest.mark.asyncio
async def test_get_docs_by_region_retries_other_service_errors_without_rate_limit_pause(service_http,
                                                                                        region_dependencies):
    h = service_http
    h.responses.extend([
        httpx.Response(200, text=soap_xml(code=7, message="Сервисная ошибка")),
        httpx.Response(200, text=soap_xml(ARCHIVE_URL)),
    ])
    assert (await soap.get_docs_by_region("52", "purchaseProtocol"))["archive_urls"] == [ARCHIVE_URL]
    assert len(h.requests) == 2
    region_dependencies.assert_not_awaited()
    h.soap_sleep.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [7, 13])
@pytest.mark.parametrize("attempts", [1, 3])
async def test_get_docs_by_region_returns_empty_dict_only_after_service_retry_limit(service_http, region_dependencies,
                                                                                    code, attempts):
    h = service_http
    h.responses.extend(httpx.Response(200, text=soap_xml(code=code, message="Ошибка")) for _ in range(attempts))
    result = await soap.get_docs_by_region("52", "purchaseNotice", attempts=attempts)
    assert result == {}
    assert len(h.requests) == attempts
    expected_waits = attempts - 1 if code == 13 else 0
    assert region_dependencies.await_args_list == [
        call(h.settings.download_timeout) for _ in range(expected_waits)
    ]
    assert h.logger.warning.call_count == expected_waits
    if code == 13:
        assert f"Все {attempts} попыток исчерпаны" in h.logger.error.call_args.args[0]
    h.soap_sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_docs_by_region_http_429_and_service_code_13_use_different_retry_layers(service_http,
                                                                                          region_dependencies):
    h = service_http
    h.responses.extend([
        httpx.Response(429),
        httpx.Response(200, text=soap_xml(code=13, message="Лимит")),
        httpx.Response(200, text=soap_xml(ARCHIVE_URL)),
    ])
    result = await soap.get_docs_by_region("52", "purchaseNotice", attempts=2)
    assert result["archive_urls"] == [ARCHIVE_URL]
    assert len(h.requests) == 3
    h.soap_sleep.assert_awaited_once()
    region_dependencies.assert_awaited_once_with(h.settings.download_timeout)


@pytest.mark.asyncio
async def test_get_docs_by_region_propagates_http_error_after_internal_retries(service_http, region_dependencies):
    h = service_http
    h.responses.extend(httpx.Response(503) for _ in range(3))
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await soap.get_docs_by_region("52", "purchaseNotice", attempts=3)
    assert exc.value.response.status_code == 503
    assert len(h.requests) == 3
    region_dependencies.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_docs_by_region_does_not_mask_invalid_xml_as_empty_success(service_http, region_dependencies):
    h = service_http
    h.responses.append(httpx.Response(200, text="bad XML"))
    with pytest.raises(ExpatError):
        await soap.get_docs_by_region("52", "purchaseProtocol")
    assert len(h.requests) == 1
    region_dependencies.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_docs_by_region_propagates_cancellation_without_retry(service_http, region_dependencies):
    service_http.responses.append(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await soap.get_docs_by_region("52", "purchaseNotice")
    assert len(service_http.requests) == 1
    region_dependencies.assert_not_awaited()


# -------------------- download.py --------------------


@pytest.mark.asyncio
async def test_stream_download_writes_real_zip_bytes_and_preserves_http_parameters(service_http, tmp_path):
    h = service_http
    data = zip_bytes()
    target = tmp_path / "direct.zip"
    h.responses.append(httpx.Response(200, content=data))
    assert await download._stream_download(ARCHIVE_URL, {"extra": "value"}, {"test": "header"}, str(target)) is None
    assert target.read_bytes() == data
    with zipfile.ZipFile(target) as archive:
        assert archive.read("test.xml").decode() == "<root>Тест</root>"
    request, = h.requests
    assert request.method == "GET"
    assert request.url.params["extra"] == "value"
    assert request.headers["test"] == "header"
    assert request.extensions["timeout"]["read"] == 7


@pytest.mark.asyncio
async def test_stream_download_404_raises_specific_not_found_without_creating_file(service_http, tmp_path):
    h = service_http
    h.responses.append(httpx.Response(404))
    target = tmp_path / "missing.zip"
    with pytest.raises(download._NotFound):
        await download._stream_download(ARCHIVE_URL, None, {}, str(target))
    assert len(h.requests) == 1
    assert not target.exists()
    h.download_sleep.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 422, 302])
async def test_stream_download_permanent_http_error_is_not_retried(service_http, tmp_path, status):
    h = service_http
    h.responses.append(httpx.Response(status, content=b"error"))
    target = tmp_path / "error.zip"
    with pytest.raises(httpx.HTTPStatusError) as exc:
        await download._stream_download(ARCHIVE_URL, None, {}, str(target))
    assert exc.value.response.status_code == status
    assert not target.exists()
    assert len(h.requests) == 1
    h.download_sleep.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_stream_download_retries_temporary_http_status_and_saves_archive(service_http, tmp_path, status):
    h = service_http
    data = zip_bytes()
    h.responses.extend([httpx.Response(status), httpx.Response(200, content=data)])
    target = tmp_path / "recovered.zip"
    await download._stream_download(ARCHIVE_URL, None, {}, str(target))
    assert target.read_bytes() == data
    assert len(h.requests) == 2
    h.download_sleep.assert_awaited_once()
    h.retry_logger.warning.assert_called_once()


class InterruptedStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        # Один полный буфер успевает записаться на диск перед сбоем.
        yield b"x" * (1024 * 1024)
        raise network_error(httpx.ReadError)

    async def aclose(self):
        pass


@pytest.mark.asyncio
async def test_stream_download_restarts_file_instead_of_appending_after_interruption(service_http, tmp_path):
    h = service_http
    data = zip_bytes()
    h.responses.extend([httpx.Response(200, stream=InterruptedStream()), httpx.Response(200, content=data)])
    target = tmp_path / "retry.zip"
    await download._stream_download(ARCHIVE_URL, None, {}, str(target))
    assert target.read_bytes() == data
    assert len(h.requests) == 2
    h.download_sleep.assert_awaited_once()


@pytest.mark.asyncio
async def test_download_archive_uses_compound_uid_and_returns_absolute_path(service_http, tmp_path):
    h = service_http
    h.responses.append(httpx.Response(200, content=zip_bytes()))
    result = await download.download_archive_from_result(ARCHIVE_URL)
    assert isinstance(result, str)
    assert Path(result) == (tmp_path / "arc-1.zip").resolve()
    assert zipfile.is_zipfile(result)
    request, = h.requests
    assert str(request.url) == ARCHIVE_URL
    assert request.headers["individualPerson_token"] == TOKEN


@pytest.mark.asyncio
@pytest.mark.parametrize("out_file", ["named.zip", None])
async def test_download_archive_uses_explicit_filename_or_uuid_when_compound_uid_absent(service_http, tmp_path,
                                                                                        out_file):
    h = service_http
    h.responses.append(httpx.Response(200, content=zip_bytes()))
    result = await download.download_archive_from_result(BASE_URL, out_file=out_file)
    assert Path(result).parent == tmp_path.resolve()
    if out_file is None:
        assert UUID(Path(result).stem).version == 4
        assert Path(result).suffix == ".zip"
    else:
        assert Path(result).name == out_file


@pytest.mark.asyncio
async def test_download_archive_empty_link_returns_none_without_http_request(service_http):
    h = service_http
    assert await download.download_archive_from_result("") is None
    assert h.requests == []
    h.logger.exception.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("status, attempts, log_method", [
    (404, 1, "warning"), (400, 1, "error"), (401, 1, "error"), (403, 1, "error"),
    (429, 3, "error"), (500, 3, "error"), (503, 3, "error"),
])
async def test_download_archive_distinguishes_http_failures_and_returns_none(service_http, tmp_path,
                                                                             status, attempts, log_method):
    h = service_http
    h.responses.extend(httpx.Response(status) for _ in range(attempts))
    result = await download.download_archive_from_result(ARCHIVE_URL)
    assert result is None
    assert len(h.requests) == attempts
    assert h.download_sleep.await_count == attempts - 1
    getattr(h.logger, log_method).assert_called_once()
    log_message = getattr(h.logger, log_method).call_args.args[0]
    assert str(status) in log_message
    if status == 404:
        assert "Архив не найден" in log_message
    elif attempts == 3:
        assert "Все попытки скачивания исчерпаны" in log_message
    else:
        assert "Повтор запроса не предусмотрен" in log_message
    assert not (tmp_path / "arc-1.zip").exists()


@pytest.mark.asyncio
async def test_download_archive_network_error_after_three_attempts_returns_none(service_http, tmp_path):
    h = service_http
    h.responses.extend(network_error(httpx.ReadTimeout) for _ in range(3))
    assert await download.download_archive_from_result(ARCHIVE_URL) is None
    assert len(h.requests) == 3
    assert h.download_sleep.await_count == 2
    h.logger.error.assert_called_once()
    assert not (tmp_path / "arc-1.zip").exists()


@pytest.mark.asyncio
async def test_download_archive_unexpected_disk_write_error_returns_none(monkeypatch, service_http):
    h = service_http
    h.responses.append(httpx.Response(200, content=zip_bytes()))
    monkeypatch.setattr(download.aiofiles, "open", Mock(side_effect=OSError("disk full")))
    assert await download.download_archive_from_result(ARCHIVE_URL) is None
    assert len(h.requests) == 1
    h.download_sleep.assert_not_awaited()
    h.logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_download_archive_propagates_cancellation(service_http):
    service_http.responses.append(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await download.download_archive_from_result(ARCHIVE_URL)
    assert len(service_http.requests) == 1


# -------------------- Регрессии: опасное смешение типов ответов --------------------


def test_regression_parse_soap_response_accepts_equivalent_namespace_prefixes():
    """Префиксы XML произвольны: soapenv и ns5 не означают другой тип ответа."""
    result = soap.parse_soap_response(soap_xml(ARCHIVE_URL, prefix="soapenv", response_prefix="ns5"))
    assert result.archive_urls == [ARCHIVE_URL]


@pytest.mark.asyncio
async def test_regression_soap_fault_is_not_a_successful_empty_archive_list(service_http):
    """SOAP Fault в 200-м HTTP-ответе должен оставаться ошибкой сервиса."""
    service_http.responses.append(httpx.Response(200, text=soap_fault()))
    with pytest.raises(soap.ServiceError) as exc:
        await soap.soap_post(ENVELOPE)
    assert type(exc.value) is soap.ServiceError
    assert exc.value.code == "soap:Server"
    assert exc.value.message == "Service unavailable"
    assert len(service_http.requests) == 1
    service_http.soap_sleep.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["<html><body>Maintenance</body></html>", "<root/>"])
async def test_regression_unrelated_xml_is_not_a_valid_empty_soap_response(service_http, body):
    """Неизвестный XML/HTML нельзя путать с корректным SOAP без архивов."""
    service_http.responses.append(httpx.Response(200, text=body))
    with pytest.raises((ValueError, soap.ServiceError)):
        await soap.soap_post(ENVELOPE)


def test_regression_parse_soap_response_rejects_nested_objects_inside_archive_urls():
    """Каждая ссылка должна быть строкой, а не XML-словарем."""
    xml = soap_xml(ARCHIVE_URL, ARCHIVE_URL_2).replace(escape(ARCHIVE_URL_2), "<url>nested</url>")
    with pytest.raises(ValidationError):
        soap.parse_soap_response(xml)


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type, body", [
    ("text/html", b"<html>Maintenance</html>"),
    ("application/json", b'{"error":"unavailable"}'),
    ("application/zip", b"PK broken archive"),
    ("application/octet-stream", b""),
])
async def test_regression_download_archive_rejects_non_zip_success_response(service_http, tmp_path, content_type, body):
    """Статус HTTP 200 не гарантирует, что получен пригодный ZIP-архив."""
    service_http.responses.append(httpx.Response(200, headers={"Content-Type": content_type}, content=body))
    result = await download.download_archive_from_result(ARCHIVE_URL)
    assert result is None
    assert not (tmp_path / "arc-1.zip").exists()
    assert len(service_http.requests) == 1
    service_http.download_sleep.assert_not_awaited()
    service_http.logger.error.assert_called_once()
    assert "Полученный файл не является ZIP-архивом" in service_http.logger.error.call_args.args[0]
