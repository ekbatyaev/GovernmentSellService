from pathlib import Path
from app.backend.parsers.docs.functions import format_log_kv
from app.backend.parsers.docs.operations.extractors.functions import detect_true_extension
from app.backend.parsers.docs.operations.extractors.zip import extract_zip
from app.backend.parsers.docs.operations.extractors.rar import extract_rar
from app.settings import logger
import asyncio
import zipfile
import rarfile
import time


async def extract_archive(path: Path, extract_to: Path, task_id: str | None = None) -> None:
    """
    Определяет формат архива по содержимому и распаковывает его в указанный каталог в отдельном потоке.
    Записывает в журнал число извлечённых записей и время распаковки.
    """
    ext = await asyncio.to_thread(
        detect_true_extension, path
    )
    started = time.perf_counter()
    logger.debug("EXTRACT START | {}".format(format_log_kv(task_id=task_id, path=path.name, ext=ext)))

    if ext == ".zip":
        if not zipfile.is_zipfile(path):
            raise ValueError(f"Это не ZIP-архив: {path.name}")

        worker = extract_zip

    elif ext == ".rar":
        if not rarfile.is_rarfile(path):
            raise ValueError(f"Это не RAR-архив: {path.name}")

        worker = extract_rar

    else:
        raise ValueError(
            f"Неподдерживаемый формат архива: "
            f"{ext or 'без расширения'} ({path.name})"
        )

    files = await asyncio.to_thread(worker, path, extract_to)

    logger.debug(
        "EXTRACT DONE | {}".format(
            format_log_kv(
                task_id=task_id, path=path.name, files=files,
                elapsed=f"{time.perf_counter() - started:.3f}s",
            ))
    )
