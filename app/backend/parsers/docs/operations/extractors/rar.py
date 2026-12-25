from pathlib import Path
from app.backend.parsers.docs.config import MAX_ARCHIVE_TOTAL_BYTES, BLOCKED_TYPES, MAX_ARCHIVE_MEMBERS
from app.backend.parsers.docs.functions import format_log_kv
from app.backend.parsers.docs.operations.extractors.functions import (sniff_mime, safe_member_target)
from app.settings import logger
import rarfile
import shutil


def extract_rar(path: Path, extract_to: Path) -> int:
    """
    Безопасно распаковывает RAR-архив.

    Проверяет ограничения размера и количества записей,
    пропускает небезопасные пути, ссылки, конфликты
    имён и запрещённые типы файлов.
    """

    problems: list[str] = []
    extracted = 0

    try:
        with rarfile.RarFile(path) as rf:

            if rf.needs_password():
                raise RuntimeError(
                    "RAR-архив защищён паролем"
                )

            members = rf.infolist()

            if len(members) > MAX_ARCHIVE_MEMBERS:
                raise ValueError(
                    f"Слишком много файлов в архиве: "
                    f"{len(members)}"
                )

            total = sum(
                member.file_size for member in members
            )

            if total > MAX_ARCHIVE_TOTAL_BYTES:
                raise ValueError(
                    f"Архив слишком большой после распаковки: "
                    f"{total} байт"
                )

            for member in members:

                target = None
                created = False
                success = False

                try:
                    # Пропускаем ссылки
                    if (
                        member.is_symlink()
                        or member.file_redir is not None
                    ):
                        logger.warning(
                            "RAR SKIP MEMBER | {}".format(
                                format_log_kv(
                                    path=path.name,
                                    member=member.filename,
                                    reason="link"
                                )
                            )
                        )
                        continue

                    # Проверяем безопасность пути
                    target = safe_member_target(
                        extract_to,
                        member.filename
                    )

                    # Директории не учитываем в счётчике
                    if member.is_dir():
                        target.mkdir(
                            parents=True,
                            exist_ok=True
                        )
                        continue

                    if not member.is_file():
                        continue

                    # Не перезаписываем существующие файлы
                    if target.exists():
                        raise ValueError(
                            f"Конфликт пути: {member.filename}"
                        )

                    target.parent.mkdir(
                        parents=True,
                        exist_ok=True
                    )

                    # Извлекаем содержимое
                    with rf.open(member) as src:
                        with target.open("xb") as dst:
                            created = True
                            shutil.copyfileobj(src, dst)

                    # Проверяем фактический тип файла
                    mime = sniff_mime(target)

                    if mime in BLOCKED_TYPES:
                        logger.warning(
                            "RAR BLOCKED MEMBER | {}".format(
                                format_log_kv(
                                    path=path.name,
                                    member=member.filename,
                                    mime=mime
                                )
                            )
                        )
                        continue

                    extracted += 1
                    success = True

                except rarfile.PasswordRequired:
                    problems.append(
                        f"Под паролем: {member.filename}"
                    )

                    logger.warning(
                        "RAR SKIP MEMBER | {}".format(
                            format_log_kv(
                                path=path.name,
                                member=member.filename,
                                reason="password"
                            )
                        )
                    )

                except (
                    rarfile.NeedFirstVolume,
                    rarfile.RarCannotExec
                ):
                    raise

                except Exception as e:
                    problems.append(
                        f"Не распакован {member.filename}: {e}"
                    )

                    logger.warning(
                        "RAR BAD MEMBER | {}".format(
                            format_log_kv(
                                path=path.name,
                                member=member.filename,
                                error_type=type(e).__name__,
                                error=str(e)
                            )
                        )
                    )

                finally:
                    # Удаляем только созданный нами файл,
                    # если обработка завершилась неуспешно
                    if created and not success and target is not None:
                        try:
                            target.unlink(missing_ok=True)

                        except OSError as cleanup_error:
                            logger.warning(
                                "RAR CLEANUP ERROR | {}".format(
                                    format_log_kv(
                                        path=path.name,
                                        member=member.filename,
                                        error=str(cleanup_error)
                                    )
                                )
                            )

            if problems:
                logger.warning(
                    f"Список проблемных файлов: {problems}"
                )

            return extracted

    except rarfile.BadRarFile as e:
        raise RuntimeError(
            f"RAR-архив повреждён или имеет "
            f"неподдерживаемый формат: {e}"
        ) from e

    except rarfile.NeedFirstVolume as e:
        raise RuntimeError(
            "Для распаковки многотомного RAR "
            "нужен первый том архива"
        ) from e

    except rarfile.PasswordRequired as e:
        raise RuntimeError(
            "RAR-архив защищён паролем"
        ) from e

    except rarfile.RarCannotExec as e:
        raise RuntimeError(
            f"Не удалось запустить unrar: {e}"
        ) from e

    except (RuntimeError, ValueError):
        raise

    except Exception as e:
        raise RuntimeError(
            f"Не удалось распаковать RAR: {e}"
        ) from e
