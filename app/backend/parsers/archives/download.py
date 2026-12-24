import asyncio
import os
import uuid
import zipfile
from urllib.parse import urlparse, parse_qs
import aiofiles
import httpx
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)
from app.settings import settings, logger
from app.backend.parsers.archives.config import async_client
from app.backend.parsers.archives.functions import is_retryable_http_error, log_retry


_download_semaphore = asyncio.Semaphore(settings.max_concurrent_semaphore)


class _NotFound(Exception):
    """Служебный сигнал 404 — не ретраим, просто сообщаем вызывающему коду."""


@retry(
    retry=retry_if_exception(is_retryable_http_error),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    before_sleep=log_retry,
    reraise=True,
)
async def _stream_download(
    url: str, params: dict | None, headers: dict, path: str
) -> None:
    """
    Потоково скачивает файл по HTTP и записывает его на диск.
    Повторяет загрузку при сетевых ошибках и статусах 429 или 5xx, а при 404 возбуждает _NotFound.
    """
    async with async_client.stream(
        "GET", url, params=params, headers=headers, timeout=settings.download_timeout
    ) as response:
        if response.status_code == 404:
            raise _NotFound()
        response.raise_for_status()

        async with aiofiles.open(path, "wb") as f:
            async for chunk in response.aiter_bytes(1024 * 1024):
                if chunk:
                    await f.write(chunk)


async def download_archive_from_result(
    archive_url: str,
    out_file: str | None = None,
) -> str | None:
    """
    Скачивает архив по ссылке во временный каталог с ограничением параллельных загрузок.
    Возвращает абсолютный путь к файлу или None, если загрузка не удалась.
    """
    parsed = urlparse(archive_url)
    params = parse_qs(parsed.query)
    doc_request_uid = params.get("docRequestUid", [None])[0]
    compound_uid = params.get("compoundUid", [None])[0]

    headers = {"individualPerson_token": settings.token}

    if archive_url:
        url = archive_url
        req_params = None
    else:
        try:
            if not doc_request_uid or not compound_uid:
                raise ValueError("Archive info missing (docRequestUid/compoundUid)")
            url = settings.download_url
            req_params = {"docRequestUid": doc_request_uid, "compoundUid": compound_uid}

        except Exception:
            logger.exception("Не удалось скачать архив по ссылке {}".format(archive_url))
            return None

    if not out_file:
        out_file = f"{compound_uid or str(uuid.uuid4())}.zip"

    path = os.path.abspath(os.path.join(settings.tmp_dir, out_file))

    async with _download_semaphore:
        try:
            logger.debug("Скачивание архива {}".format(out_file))
            await _stream_download(
                url,
                req_params,
                headers,
                path
            )

            is_valid_archive = await asyncio.to_thread(
                zipfile.is_zipfile,
                path
            )

            if not is_valid_archive:
                os.remove(path)

                logger.error(
                    f"Полученный файл не является ZIP-архивом: "
                    f"{archive_url}"
                )
                return None

            logger.debug(f"Архив сохранён: {path}")
            return path

        except _NotFound:
            logger.warning(
                "Архив не найден (404): {}, пропускаем".format(
                    archive_url or f"{url}?{req_params}")
            )
            return None

        except httpx.HTTPStatusError as e:
            status = e.response.status_code

            if is_retryable_http_error(e):
                logger.error(
                    f"HTTP ошибка {status}. "
                    f"Все попытки скачивания исчерпаны: {e}"
                )
            else:
                logger.error(
                    f"HTTP ошибка {status}. "
                    f"Повтор запроса не предусмотрен: {e}"
                )

            return None

        except httpx.RequestError as e:
            logger.error("Сетевая ошибка после всех попыток: {}".format(e))
            return None

        except Exception:
            logger.exception("Неожиданная ошибка при скачивании {}".format(out_file))
            return None
