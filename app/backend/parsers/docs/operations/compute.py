from app.backend.parsers.docs.config import (TASK_PROTOCOL, TASK_TZ_MARKERS, TASK_DESIGNER,
                                             PROTOCOL_EXTRACTORS, MAX_TEXT_CHARS, llm_semaphore)
from app.settings import logger
from typing import Optional
from app.backend.parsers.docs.operations.classify import classify_document
from app.backend.parsers.docs.functions import format_log_kv
from app.backend.parsers.docs.operations.regex.fields import (is_working_documentation_title_page,
                                                              check_availability_of_fields_from_text,
                                                              extract_designer_from_title_text)


async def _run_llm(extractor, text: str) -> dict:
    """Обрезает текст до лимита символов и вызывает модель с ограничением числа одновременных запросов."""
    if len(text) > MAX_TEXT_CHARS:
        logger.warning("LLM INPUT TRUNCATED | {}".format(format_log_kv(text_len=len(text), limit=MAX_TEXT_CHARS)))
        text = text[:MAX_TEXT_CHARS]

    async with llm_semaphore:
        return await extractor(text)


async def compute_fields(
    text: str,
    filename: str,
    protocol_mode: bool,
    filter_type: int,
    task_id: str | None = None,
) -> Optional[dict]:
    """
    Извлекает поля протокола через модель, ищет проектировщика на титульном листе или проверяет маркеры ТЗ.
    Возвращает пустой словарь при отсутствии полей и None при ошибке.
    """
    try:
        task = classify_document(filename, protocol_mode, filter_type)

        if task == TASK_PROTOCOL:
            result = await _run_llm(
                PROTOCOL_EXTRACTORS[filter_type],
                text
            )

            if result is None:
                return {}

            if not isinstance(result, dict):
                raise TypeError(
                    f"Некорректный тип ответа LLM: "
                    f"{type(result).__name__}. "
                    f"Ожидался dict."
                )

            return result

        if task == TASK_DESIGNER and is_working_documentation_title_page(text):
            designer = extract_designer_from_title_text(text)
            if designer:
                logger.debug(
                    "PDF DESIGNER EXTRACTED | {}".format(
                        format_log_kv(task_id=task_id, filename=filename, designer=designer))
                )
                return {"Проектировщик": designer}

            logger.debug(
                "PDF DESIGNER NOT FOUND | {}".format(
                    format_log_kv(task_id=task_id, filename=filename, text_len=len(text)))
            )
            return {}

        if task == TASK_TZ_MARKERS:
            found = check_availability_of_fields_from_text(text)
            logger.debug(
                "PURCHASE WORK FILE COMPLETED | {}".format(
                    format_log_kv(task_id=task_id, filename=filename, found=found))
            )
            return {"Слова маячки в тз": found}

        return {}

    except Exception as e:
        logger.exception(
            "EXTRACT_FIELDS ERROR | {}".format(
                format_log_kv(task_id=task_id, filename=filename, error=str(e)))
        )
        return None
