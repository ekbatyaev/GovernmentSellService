from datetime import datetime
from fastapi import BackgroundTasks
from fastapi import APIRouter
from pydantic import EmailStr

from app.routers.dependencies import get_current_user
from app.routers.schemas import ResponseModel
from fastapi import Depends, status, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from app.backend.database.settings import get_db
from app.routers.services.schemas import ProcessDayService, ProcessPeriodService
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from app.backend.functions.tasks import start_job, current_job
from app.backend.functions.notices.process import process_period, process_day
from app.settings import MOSCOW_TZ
from app.backend.database.models import NoticeDatabase, NewsLetterDatabase
from app.backend.database.crud.service import send_auth_code
from app.schemas.service import StatusAuthCode

service_router = APIRouter(prefix="/services", tags=["services"], dependencies=[Depends(get_current_user)])

last_process_day_at, last_backfill_at = None, None


@service_router.get(f"/health", response_model=ResponseModel)
async def health_check(db: AsyncSession = Depends(get_db)):
    """Проверяет доступность БД простым запросом и при успехе возвращает статус success."""
    await db.execute(select(1))
    return ResponseModel(status_message="success", data={})


@service_router.get("/stats", response_model=ResponseModel, status_code=status.HTTP_200_OK)
async def get_statistics(db: AsyncSession = Depends(get_db)):
    """Возвращает количество закупок и подписок, текущее московское время и сохранённые отметки запуска задач."""
    global last_backfill_at, last_process_day_at
    purchases_count = await db.scalar(select(func.count()).select_from(NoticeDatabase))
    newsletter_count = await db.scalar(select(func.count()).select_from(NewsLetterDatabase))
    return ResponseModel(
        status_message="success",
        data={"purchases_count": purchases_count, "timestamp": datetime.now(MOSCOW_TZ).replace(tzinfo=None).isoformat(),
              "newsletter_count": newsletter_count, "last_backfill_at": last_backfill_at,
              "last_process_day_at": last_process_day_at})


@service_router.get("/stats/job_status", response_model=ResponseModel, status_code=status.HTTP_200_OK)
async def get_job_status():
    """Возвращает имя, статус и сообщение текущей фоновой задачи."""
    return ResponseModel(status_message="success", data=current_job)


@service_router.post("/send_auth_code/{email}", response_model=ResponseModel, status_code=status.HTTP_200_OK)
async def call_send_auth_code(
        email: EmailStr,
        db: AsyncSession = Depends(get_db)
):
    try:
        send_auth_code_status: StatusAuthCode = (
            await send_auth_code(db, str(email))
        )
        if send_auth_code_status.status_message == "created":
            return ResponseModel(
                status_message="created",
                data={"guid": send_auth_code_status.guid}
            )
        elif send_auth_code_status.status_message == "not saved":
            raise HTTPException(status_code=500, detail="Code not saved")
        elif send_auth_code_status.status_message == "not found":
            raise HTTPException(status_code=500, detail="Not found")
        elif send_auth_code_status.status_message == "try later":
            raise HTTPException(status_code=500,
                                detail="Подождите 5 минут перед тем как отправить другой проверочный код.")
    except IntegrityError:
        raise HTTPException(status_code=400, detail="Failed to send auth code")


@service_router.post("/run/process_day", response_model=ResponseModel, status_code=status.HTTP_200_OK)
async def run_process_day(process_day_info: ProcessDayService, background: BackgroundTasks):
    """
    Ставит в очередь обработку закупок за выбранную дату с заданным фильтром.
    Записывает время постановки задачи и возвращает дату обработки.
    """
    global last_process_day_at
    date_str = process_day_info.date.strftime("%Y-%m-%d")
    start_job(background, "run_process_day", process_day, date_str,
              filter_number=process_day_info.filter_number)
    last_process_day_at = datetime.now(MOSCOW_TZ).replace(tzinfo=None).isoformat()
    return ResponseModel(status_message="success", data={"date": date_str})


@service_router.post("/run/process_period", response_model=ResponseModel, status_code=status.HTTP_200_OK)
async def run_process_period(process_period_info: ProcessPeriodService, background: BackgroundTasks):
    """
    Ставит в очередь обработку закупок за заданный
    период и возвращает её параметры.

    Сохраняет время постановки задачи в last_backfill_at.
    """
    global last_backfill_at

    start_job(
        background,
        "run_process_period",
        process_period,
        process_period_info.date_from,
        process_period_info.date_to,
        process_period_info.filter_number
    )

    last_backfill_at = datetime.now(
        MOSCOW_TZ
    ).replace(tzinfo=None).isoformat()
    return ResponseModel(status_message="success", data={**(process_period_info.model_dump())})
