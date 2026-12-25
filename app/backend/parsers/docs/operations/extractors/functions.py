import subprocess
import tempfile
from pathlib import Path
from app.backend.parsers.docs.config import (BLOCKED_TYPES, MIME_TO_EXTENSION, OFFICE_ZIP_EXTENSIONS,
                                             SOFFICE_BIN, LEGACY_OFFICE_EXTENSIONS,
                                             LEGACY_TARGET_FORMAT, MAX_SOFFICE_BATCH, SOFFICE_TIMEOUT,
                                             SOFFICE_USER_PROFILE, SKIPPED_EXTENSIONS, SKIPPED_MIME_TO_EXTENSION)
from app.backend.parsers.docs.functions import format_log_kv
from pathlib import PurePosixPath
from charset_normalizer import from_bytes
from app.settings import logger
import asyncio
import time
import magic
import shutil
import uuid
import hashlib
import unicodedata


def _shorten_filename(name: str, max_bytes: int = 240) -> str:
    """
    Сокращает длинное имя файла до лимита в байтах UTF-8, добавляя короткий хеш и
    по возможности сохраняя расширение.
    """
    encoded = name.encode("utf-8")

    if len(encoded) <= max_bytes:
        return name

    suffix = Path(name).suffix
    stem = name[:-len(suffix)] if suffix else name

    digest = hashlib.sha256(encoded).hexdigest()[:16]

    ending = f"_{digest}{suffix}"
    budget = max_bytes - len(ending.encode("utf-8"))

    if budget <= 0:
        return digest

    shortened = (
        stem.encode("utf-8")[:budget]
        .decode("utf-8", errors="ignore")
    )

    return shortened + ending


def sniff_mime(path: Path) -> str:
    """
    Определяет MIME-тип по содержимому файла.
    При ошибке возвращает application/octet-stream.
    """
    try:
        return magic.from_file(str(path), mime=True)
    except Exception as e:
        logger.warning("MAGIC FAIL | {}".format(format_log_kv(path=path.name, error=str(e))))
        return "application/octet-stream"


def safe_member_target(extract_to: Path, name: str) -> Path:
    """
    Проверяет имя записи архива, сокращает длинные компоненты и
    возвращает путь внутри каталога распаковки.
    При небезопасном пути возбуждает ValueError.
    """
    name = name.replace("\\", "/")
    pure = PurePosixPath(name)

    if (
        not pure.parts
        or pure.is_absolute()
        or ".." in pure.parts
        or ":" in pure.parts[0]
        or "\x00" in name
    ):
        raise ValueError(
            f"Небезопасное имя файла в архиве: {name!r}"
        )

    parts = []

    for part in pure.parts:
        shortened = _shorten_filename(part)

        if shortened != part:
            logger.debug(
                "ARCHIVE NAME SHORTENED | {}".format(
                    format_log_kv(
                        before=part,
                        after=shortened,
                        before_bytes=len(part.encode("utf-8")),
                        after_bytes=len(shortened.encode("utf-8")),
                    ))
            )

        parts.append(shortened)

    root = extract_to.resolve()
    target = (root / Path(*parts)).resolve()

    if target == root or not target.is_relative_to(root):
        raise ValueError(
            f"Выход за пределы директории распаковки: {name!r}"
        )

    return target


def _soffice_convert_batch(
    files: list[Path],
    out_dir: Path
) -> dict[Path, Path]:
    """
    Конвертирует документы пакетами через LibreOffice.

    Каждый пакет получает собственную выходную директорию.
    Одноимённые документы распределяются по разным пакетам.
    """

    if not files or not SOFFICE_BIN:
        return {}

    out_dir.mkdir(parents=True, exist_ok=True)

    by_format: dict[str, list[Path]] = {}

    for f in files:
        target_fmt = LEGACY_TARGET_FORMAT.get(
            f.suffix.lower(),
            "docx"
        )

        by_format.setdefault(target_fmt, []).append(f)

    converted: dict[Path, Path] = {}

    for target_fmt, batch in by_format.items():

        chunks: list[list[Path]] = []
        chunk: list[Path] = []
        names: set[str] = set()

        # Формируем пакеты без конфликтующих имён
        for f in batch:
            name = unicodedata.normalize(
                "NFC", f.stem
            ).casefold()

            if (
                len(chunk) >= MAX_SOFFICE_BATCH
                or name in names
            ):
                chunks.append(chunk)
                chunk = []
                names = set()

            chunk.append(f)
            names.add(name)

        if chunk:
            chunks.append(chunk)

        for chunk in chunks:

            # Изолируем результаты каждого пакета
            chunk_dir = Path(
                tempfile.mkdtemp(
                    prefix=f"lo_{target_fmt}_",
                    dir=out_dir
                )
            )

            profile = (
                f"{SOFFICE_USER_PROFILE}_"
                f"{uuid.uuid4().hex[:8]}"
            )

            cmd = [
                SOFFICE_BIN,
                f"-env:UserInstallation={profile}",
                "--headless",
                "--norestore",
                "--nolockcheck",
                "--nodefault",
                "--convert-to", target_fmt,
                "--outdir", str(chunk_dir.resolve()),
                *[str(f.resolve()) for f in chunk],
            ]

            started = time.perf_counter()

            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=SOFFICE_TIMEOUT,
                )

                logger.debug(
                    "SOFFICE BATCH | {}".format(
                        format_log_kv(
                            files=len(chunk),
                            fmt=target_fmt,
                            rc=proc.returncode,
                            elapsed=(
                                f"{time.perf_counter() - started:.3f}s"
                            ),
                        )
                    )
                )

            except subprocess.TimeoutExpired:
                logger.error(
                    "SOFFICE TIMEOUT | {}".format(
                        format_log_kv(
                            files=len(chunk),
                            fmt=target_fmt
                        )
                    )
                )

                shutil.rmtree(
                    chunk_dir,
                    ignore_errors=True
                )
                continue

            finally:
                shutil.rmtree(
                    profile.replace("file://", ""),
                    ignore_errors=True
                )

            for f in chunk:

                candidate = chunk_dir / (
                    f.stem + "." + target_fmt
                )

                if (
                    candidate.is_file()
                    and candidate.stat().st_size > 0
                ):
                    converted[f] = candidate

                else:
                    logger.warning(
                        "SOFFICE MISS | {}".format(
                            format_log_kv(
                                path=f.name,
                                fmt=target_fmt
                            )
                        )
                    )

    return converted


async def convert_legacy_batch(
    files: list[Path], task_id: str | None = None
) -> tuple[dict[Path, Path], Path | None]:
    """
    Конвертирует файлы старых офисных форматов во временном каталоге в отдельном потоке.
    Возвращает словарь путей к результатам и каталог для последующей очистки.
    """
    legacy = [f for f in files if f.suffix.lower() in LEGACY_OFFICE_EXTENSIONS]
    if not legacy:
        return {}, None
    if not SOFFICE_BIN:
        logger.warning("SOFFICE NOT FOUND | legacy-файлы пойдут напрямую (риск мусора)")
        return {}, None

    tmp = Path(tempfile.mkdtemp(prefix="lo_convert_"))
    try:
        result = await asyncio.to_thread(_soffice_convert_batch, legacy, tmp)
    except Exception as e:
        logger.exception(
            "SOFFICE BATCH ERROR | {}".format(format_log_kv(task_id=task_id, error=str(e)))
        )
        shutil.rmtree(tmp, ignore_errors=True)
        return {}, None
    return result, tmp


def is_binary_bytes(data: bytes) -> bool:
    """Проверяет первые 4096 байт на нулевые байты и долю текстовых символов, чтобы выявить бинарное содержимое."""
    if not data:
        return False
    head = data[:4096]
    if b"\x00" in head:
        return True
    text_like = sum(32 <= b <= 126 or b in b"\r\n\t\f\b" or b >= 128 for b in head)
    return (text_like / max(1, len(head))) < 0.75


def detect_encoding(data: bytes) -> str:
    """Определяет кодировку байтов через charset-normalizer и при необходимости перебирает запасные кодировки."""
    best = from_bytes(data).best()
    if best and best.encoding:
        return best.encoding

    for enc in ("utf-8", "utf-8-sig", "cp1251", "utf-16", "latin-1"):
        try:
            data.decode(enc)
            return enc
        except Exception:
            pass
    return "utf-8"


def detect_true_extension(path: Path) -> str:
    """
    Определяет расширение по MIME-типу, учитывая исходный суффикс
    для офисных ZIP-контейнеров и пропускаемых форматов.
    Возвращает исходный суффикс для неизвестного MIME-типа и возбуждает ValueError для запрещённых типов.
    """
    ext = path.suffix.lower()
    mime = sniff_mime(path)

    if mime in BLOCKED_TYPES:
        raise ValueError(f"Исполняемый файл: {path.name} ({mime})")

    if mime in SKIPPED_MIME_TO_EXTENSION:
        return SKIPPED_MIME_TO_EXTENSION[mime]

    if mime.endswith("+xml"):
        return ".xml"

    if ext in SKIPPED_EXTENSIONS:
        return ext

    true_ext = MIME_TO_EXTENSION.get(mime)
    if true_ext is None:
        return ext
    if true_ext == ".zip" and ext in OFFICE_ZIP_EXTENSIONS:
        return ext
    return true_ext
