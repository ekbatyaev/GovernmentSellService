import asyncio
import uuid
from datetime import datetime, timedelta
import xmltodict
from aiolimiter import AsyncLimiter
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)
from app.settings import settings, logger, MOSCOW_TZ
from app.backend.parsers.archives.schemas import ParseSoapResponse
from app.backend.parsers.archives.config import async_client
from app.backend.parsers.archives.functions import is_retryable_http_error, log_retry


soap_rate_limiter = AsyncLimiter(max_rate=1, time_period=60 / 80)


class ServiceError(Exception):
    """Сервис вернул ошибку в теле ответа."""

    def __init__(self, code, message):
        """Сохраняет код и текст ошибки сервиса и формирует сообщение исключения."""
        self.code = code
        self.message = message
        super().__init__(f"Код ошибки: {code}. Текст ошибки: {message}")


class RateLimitExceeded(ServiceError):
    """Превышен лимит запросов к сервису (код 13)."""


def parse_soap_response(xml_text: str) -> ParseSoapResponse:
    """Извлекает из SOAP-ответа список ссылок на архивы и сведения об ошибке сервиса."""
    data = xmltodict.parse(xml_text)
    main_info_body = data.get("soap:Envelope", {}).get("soap:Body", {}).get(
        "ns2:getDocsByOrgRegionResponse", {}
    )

    data_info = main_info_body.get("dataInfo") or {}
    archive_urls = data_info.get("archiveUrl") or []

    error_info = data_info.get("errorInfo") or {}

    if isinstance(archive_urls, str):
        archive_urls = [archive_urls]

    return ParseSoapResponse(archive_urls=archive_urls, **error_info)


@retry(
    retry=retry_if_exception(is_retryable_http_error),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.5, min=0.5, max=8),
    before_sleep=log_retry,
    reraise=True,
)
async def soap_post(envelope_xml: str) -> dict:
    """
    Отправляет SOAP-запрос с ограничением частоты и возвращает HTTP-статус и разобранный ответ.
    Повторяет запрос при сетевых ошибках и статусах 429 или 5xx.
    Ошибки в теле ответа преобразует в исключения сервиса.
    """
    headers = {
        "Content-Type": "text/xml; charset=utf-8",
        "individualPerson_token": settings.token,
    }
    async with soap_rate_limiter:
        response = await async_client.post(
            settings.base_url,
            content=envelope_xml,
            headers=headers,
            timeout=settings.soap_timeout,
        )
    response.raise_for_status()

    parsed = parse_soap_response(response.text)

    if parsed.message or parsed.code:
        logger.error(f"Обнаружена ошибка при получении данных с сервиса, ответ сервиса:\nКод ошибки:{parsed.code}\n"
                     f"Текст ошибки: {parsed.message}\n")
        if parsed.code == 13:
            raise RateLimitExceeded(parsed.code, parsed.message)
        raise ServiceError(parsed.code, parsed.message)

    return {"httpStatus": response.status_code, **(parsed.model_dump())}


async def get_docs_by_region(
    org_region: str,
    document_type: str,
    exact_date: str | None = None,
    subsystem_type: str = "RI223",
    attempts: int = 3
) -> dict:
    """
    Запрашивает документы по региону, типу и дате, используя вчерашнюю дату по умолчанию.
    Повторяет запрос при ошибках сервиса и возвращает пустой словарь, если эти попытки исчерпаны.
    """
    exact_date = exact_date or (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")

    envelope = f"""
<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
xmlns:ws="http://zakupki.gov.ru/fz44/get-docs-ip/ws">
   <soapenv:Header>
      <individualPerson_token>{settings.token}</individualPerson_token>
   </soapenv:Header>
   <soapenv:Body>
      <ws:getDocsByOrgRegionRequest>
         <index>
            <id>{str(uuid.uuid4())}</id>
            <createDateTime>{datetime.now(MOSCOW_TZ).replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S")}</createDateTime>
            <mode>PROD</mode>
         </index>
         <selectionParams>
            <orgRegion>{org_region}</orgRegion>
            <subsystemType>{subsystem_type}</subsystemType>
            <documentType223>{document_type}</documentType223>
            <periodInfo>
               <exactDate>{exact_date}</exactDate>
            </periodInfo>
         </selectionParams>
      </ws:getDocsByOrgRegionRequest>
   </soapenv:Body>
</soapenv:Envelope>
""".strip()

    logger.info("Запрос закупок | region={} date={}".format(org_region, exact_date))
    soap_post_response = {}
    for attempt in range(1, attempts + 1):
        try:
            soap_post_response = await soap_post(envelope)
            break
        except RateLimitExceeded as e:
            logger.warning(
                f"Превышен лимит запросов, ждём {settings.download_timeout} с, попытка №{attempt}"
                f"Ошибка: {e}"
            )
            await asyncio.sleep(settings.download_timeout)
        except ServiceError as e:
            logger.error(
                f"Ошибка: {e}, попытка №{attempt}"
            )
    return soap_post_response
