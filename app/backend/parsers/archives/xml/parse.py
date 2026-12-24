import asyncio
import os
import zipfile
from app.settings import logger
from app.backend.parsers.archives.schemas import Notice
from app.backend.parsers.archives.xml.process import process_purchase_entry, process_protocol_entry


MAX_CONCURRENT_FILES = 8


async def parse_zip_archive_protocols(zip_path: str, region: int, filter_number: int) -> list[Notice] | None:
    """
    Параллельно обрабатывает XML-протоколы из ZIP и возвращает записи, прошедшие фильтрацию.
    Удаляет архив после обработки, в том числе при ошибке.
    """
    zip_path = os.path.abspath(zip_path)
    all_data: list[Notice] = []
    logger.info("Открываем архив: {}".format(zip_path))

    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            xml_files = [f for f in archive.namelist() if f.lower().endswith(".xml")]
            logger.info("Найдено XML файлов: {}".format(len(xml_files)))

            semaphore = asyncio.Semaphore(MAX_CONCURRENT_FILES)

            async def _bounded(file_name: str) -> list[Notice]:
                """Обрабатывает один XML-протокол с ограничением числа одновременно разбираемых файлов."""
                async with semaphore:
                    return await process_protocol_entry(archive, file_name, region, filter_number)

            results = await asyncio.gather(*[_bounded(f) for f in xml_files])
            for r in results:
                all_data.extend(r)
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)

    logger.info("Парсинг завершён. Подходит под фильтры: {}".format(len(all_data)))
    return all_data


async def parse_zip_archive_purchases(zip_path: str, region: int, filter_number: int) -> list[Notice] | None:
    """
    Параллельно обрабатывает XML-извещения из ZIP и возвращает записи, прошедшие фильтрацию.
    Удаляет архив после обработки, в том числе при ошибке.
    """
    zip_path = os.path.abspath(zip_path)
    all_data: list[Notice] = []
    logger.info("Открываем архив: {}".format(zip_path))

    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            xml_files = [f for f in archive.namelist() if f.lower().endswith(".xml")]
            logger.info("Найдено XML файлов: {}".format(len(xml_files)))

            semaphore = asyncio.Semaphore(MAX_CONCURRENT_FILES)

            async def _bounded(file_name: str) -> list[Notice]:
                """Обрабатывает одно XML-извещение с ограничением числа одновременно разбираемых файлов."""
                async with semaphore:
                    return await process_purchase_entry(archive, file_name, region, filter_number)

            results = await asyncio.gather(*[_bounded(f) for f in xml_files])
            for r in results:
                all_data.extend(r)
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)

    logger.info("Парсинг завершён. Подходит под фильтры: {}".format(len(all_data)))
    return all_data
