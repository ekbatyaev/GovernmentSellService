import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any, Optional
from openai import AsyncOpenAI, APIConnectionError, APITimeoutError, OpenAIError, NOT_GIVEN, APIStatusError
from app.settings import settings, logger


class LLMClientError(Exception):
    """Базовое исключение клиента."""


class LLMRequestError(LLMClientError):
    """Не удалось получить корректный ответ после всех попыток."""


class LLMResponseParseError(LLMClientError):
    """Ответ модели пришёл, но его не удалось распарсить в ожидаемый формат."""


_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.MULTILINE)


def _extract_json(content: str) -> Any:
    """
    Удаляет Markdown-ограждение и разбирает ответ модели как JSON.
    Если ответ целиком не разбирается, пытается извлечь JSON-объект из окружающего текста.
    При неудаче возбуждает LLMResponseParseError.
    """
    cleaned = content.strip()

    cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        candidate = cleaned[start: end + 1]
        try:
            return json.loads(candidate)
        except json.JSONDecodeError as e:
            raise LLMResponseParseError(
                f"Не удалось распарсить content как JSON: {content!r}"
            ) from e

    raise LLMResponseParseError(f"Не удалось распарсить content как JSON: {content!r}")


@dataclass
class LLMClient:
    api_key: str = settings.llm_api_key
    api_base: str = settings.llm_base_url or "https://tenders.systeme.ru/litellm/v1"
    model_name: str = settings.llm_model_name or "deepseek-v4.1-flash"
    max_tokens: int = 150000
    temperature: float = 0.6
    request_timeout: float = 100.0
    max_retries: int = 3
    system_prompt: str = ""

    async def send_request(
        self,
        user_content: Any,
        guided_json: Optional[dict] = None,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None
    ) -> dict:
        """
        Отправляет запрос к модели через Responses API с опциональной JSON-схемой и возвращает разобранный JSON.
        Повторяет попытки при таймаутах, ошибках соединения, ответах 429 и 5xx и ошибках разбора JSON.
        При исчерпании попыток или отказе API со статусом ниже 500, кроме 429, возбуждает LLMRequestError.
        """

        text_format = (
            {
                "format": {
                    "type": "json_schema",
                    "name": "extraction",
                    "schema": guided_json,
                    "strict": True,
                }
            }
            if guided_json is not None
            else NOT_GIVEN
        )

        last_error: Optional[Exception] = None

        async with AsyncOpenAI(
            api_key=self.api_key,
            base_url=self.api_base,
            timeout=self.request_timeout,
        ) as async_http_client:
            for attempt in range(1, self.max_retries + 1):
                try:
                    response = await async_http_client.responses.create(
                        model=f"{self.model_name}",
                        instructions=system_prompt if system_prompt is not None else self.system_prompt,
                        max_output_tokens=self.max_tokens,
                        temperature=temperature if temperature is not None else self.temperature,
                        input=[
                            {
                                "role": "user",
                                "content": user_content,
                            }
                        ],
                        text=text_format,
                        stream=False
                    )

                    raw_output = response.output_text or ""

                    result = _extract_json(raw_output)
                    return result

                except APITimeoutError as e:
                    last_error = e
                    logger.warning("Таймаут на попытке {}/{}".format(attempt, self.max_retries))
                    await asyncio.sleep(3)

                except APIStatusError as e:
                    if e.status_code < 500 and e.status_code != 429:
                        raise LLMRequestError(f"Запрос отклонён ({e.status_code}): {e.message}") from e
                    last_error = e
                    logger.warning("Ошибка API на попытке {}/{}: {}".format(attempt, self.max_retries, e))
                    await asyncio.sleep(3)

                except (APIConnectionError, OpenAIError) as e:
                    last_error = e
                    logger.warning(
                        "Ошибка запроса на попытке {}/{}: {}".format(attempt, self.max_retries, e)
                    )
                    await asyncio.sleep(3)

                except LLMResponseParseError as e:
                    last_error = e
                    logger.warning(
                        "Ошибка парсинга ответа на попытке {}/{}: {}".format(
                            attempt,
                            self.max_retries,
                            e)
                    )

        raise LLMRequestError(
            f"Превышено количество попыток ({self.max_retries})"
        ) from last_error


client = LLMClient()


async def main() -> None:
    result = await client.send_request(
        user_content=[{"type": "input_text", "text": "Верни JSON с полем code = 'print(1)'"}],
        guided_json={
            "type": "object",
            "properties": {"code": {"type": "string"}},
            "required": ["code"],
            "additionalProperties": False,
        }
    )
    print(result)

if __name__ == "__main__":
    asyncio.run(main())
