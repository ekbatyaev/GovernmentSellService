from pathlib import Path
from zoneinfo import ZoneInfo
import httpx
from pydantic_settings import BaseSettings, SettingsConfigDict
from loguru import logger
import sys
from pydantic import Field, EmailStr

async_client_fastapi = httpx.AsyncClient(timeout=30)

MOSCOW_TZ = ZoneInfo("Europe/Moscow")

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"

LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_PATH,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    llm_api_key: str = Field(repr=False)
    llm_base_url: str
    llm_model_name: str

    system_token: str = Field(repr=False)
    kontur_api_key: str | None = None

    daily_job_hour_msk: int = 10
    daily_job_minute_msk: int = 0

    token: str = Field(repr=False)
    postgres_user: str
    postgres_password: str
    postgres_db: str
    postgres_host: str
    postgres_port: str

    retry_count: int
    retry_delay: int

    scheduler_lock_key: int = 424242

    app_url: str
    app_web_open_url: str

    smtp_server: str
    smtp_port: str
    smtp_user: str
    smtp_email: str
    smtp_password: str
    smtp_test_email: str
    supervisor_system_email: EmailStr
    supervisor_system_password: str = Field(min_length=12, repr=False)

    base_url: str
    download_url: str

    LOG_LEVEL_FILE: str = "DEBUG"
    LOG_LEVEL_STDOUT: str = "INFO"

    soap_timeout: int = 30
    max_concurrent_semaphore: int = 5
    download_timeout: int = 60
    tmp_dir: str

    jwt_secret: str
    jwt_expire_minutes: int = 60

    # Сколько регионов обрабатывать одновременно.
    region_process_concurrency: int = 6
    # Сколько архивов (суммарно по всем регионам) скачивать и парсить одновременно.
    archive_process_concurrency: int = 8
    # Сколько записей (purchase/protocol, суммарно по всем архивам) одновременно
    # писать через api_datum_query.
    record_concurrency: int = 16

    max_filename_bytes: int = 150


settings = Settings()

LOG_FORMAT = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS} | "
    "{level} | {name} | {message}"
)

logger.remove()

logger.add(
    sys.stdout,
    format=LOG_FORMAT,
    level=settings.LOG_LEVEL_STDOUT,
)

logger.add(
    LOG_DIR / "app.log",
    format=LOG_FORMAT,
    level=settings.LOG_LEVEL_FILE,
    rotation="00:00",
    retention="14 days",
    encoding="utf-8",
    enqueue=True
)

if __name__ == "__main__":
    print(settings.model_dump())
