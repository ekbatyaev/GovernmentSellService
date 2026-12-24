import httpx
from app.settings import logger


def is_retryable_http_error(exc: BaseException) -> bool:
    """Возвращает True для сетевых ошибок и HTTP-статусов 429 или 5xx."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == 429 or status >= 500
    return isinstance(exc, httpx.RequestError)


def log_retry(retry_state) -> None:
    """Записывает в журнал номер неудачной попытки и причину повтора запроса."""
    exc = retry_state.outcome.exception()
    logger.warning(
        "Повтор запроса (попытка {}) после ошибки: {}".format(
            retry_state.attempt_number,
            exc)
    )
