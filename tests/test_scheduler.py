"""Unit-тесты scheduler/functions.py, tasks.py и config.py.

Запуск из корня проекта: python -m pytest -v tests/test_scheduler.py
Реальная БД, ЕИС и почтовая рассылка не используются.
"""

from contextlib import asynccontextmanager
from datetime import datetime, date, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, sentinel

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from app.backend.scheduler import config, functions, tasks
from app.backend.scheduler.schemas import ResultDailyTask
from app.backend.schemas import GroupsRegNumbers
from app.schemas.newsletter import FilterNewsLetters, NewsLetter
from app.schemas.purchase import FilterNotice, Notice
from app.schemas.service import AuthCode, FilterAuthCode

ROSSETI = "Тендеры для Россетей"
OEM = "Тендеры для OEM"
ITM = "Тендеры для ITM"
DISTRICT = "Центральный федеральный округ"
NOW = datetime(2026, 8, 31, 10, 30)
YESTERDAY = date(2026, 8, 30)

ROSSETI_FIELDS = [
    "Победитель", "Другие участники", "Ячейки", "Кол-во ячеек",
    "Типовой проект", "Проектировщик", "Дата исполнения договора", "Филиал/РЭС",
]
OEM_FIELDS = ["Победитель", "Итоговая цена контракта", "Слова маячки в тз"]
ITM_FIELDS = ["Победитель", "ИНН", "Итоговая цена контракта", "Другие участники"]
BASE_FIELDS = {
    "Реестровый номер", "Название закупки", "Сумма закупки",
    "Дата начала подачи заявок", "Дата окончания подачи заявок",
    "Дата публикации", "Заказчик название",
}


def integrity_error():
    return IntegrityError("statement", {}, RuntimeError("constraint violation"))


@pytest.fixture
def purchase():
    values = {key: f"Значение: {key}" for key in ROSSETI_FIELDS + OEM_FIELDS + ITM_FIELDS}
    return Notice(
        guid="purchase-guid", registration_number="123456789",
        name="Поставка оборудования", filter_type_name=ROSSETI,
        region_number="50", source_file="notice.xml",
        customer={"full_name": "АО Заказчик", "inn": "123", "kpp": "456", "ogrn": "789"},
        contact={"last_name": "Иванов", "first_name": "Иван", "middle_name": "Иванович",
                 "phone": "+70000000000", "email": "contact@example.com"},
        apply_request={"submission_order": "", "submission_place": ""},
        result_info=values, documents_list=[], lots=[], initial_sum=12500.5,
        publication_datetime=datetime(2026, 8, 30, 8),
        submission_start_datetime=datetime(2026, 8, 30, 9),
        submission_close_datetime=datetime(2026, 9, 15, 17),
    )


@pytest.fixture
def auth_code():
    return AuthCode(guid="code-guid", email="test@example.com", code=123456,
                    created_at=NOW, last_checked_at=NOW)


# -------------------- functions.py --------------------


def test_moscow_datetime_converts_utc_to_moscow_and_removes_timezone(monkeypatch):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 8, 30, 22, 30, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(functions, "datetime", FixedDatetime)
    result = functions.moscow_datetime()

    assert result == datetime(2026, 8, 31, 1, 30)
    assert result.tzinfo is None


@pytest.mark.asyncio
async def test_get_row_base_info_maps_all_fields_and_preserves_types(purchase):
    result = await functions.get_row_base_info(purchase)
    assert result == {
        "Реестровый номер": purchase.registration_number,
        "Название закупки": purchase.name,
        "Сумма закупки": 12500.5,
        "Дата начала подачи заявок": purchase.submission_start_datetime,
        "Дата окончания подачи заявок": purchase.submission_close_datetime,
        "Дата публикации": purchase.publication_datetime,
        "Заказчик название": purchase.customer.full_name,
    }


@pytest.mark.asyncio
async def test_get_row_base_info_preserves_zero_sum_and_missing_dates(purchase):
    purchase.initial_sum = 0
    purchase.publication_datetime = None
    purchase.submission_start_datetime = None
    purchase.submission_close_datetime = None

    result = await functions.get_row_base_info(purchase)

    assert result["Сумма закупки"] == 0
    assert result["Дата публикации"] is None
    assert result["Дата начала подачи заявок"] is None
    assert result["Дата окончания подачи заявок"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_name, fields", [
    (ROSSETI, ROSSETI_FIELDS), (OEM, OEM_FIELDS), (ITM, ITM_FIELDS),
])
async def test_complete_row_tender_maps_only_fields_for_selected_filter(purchase, filter_name, fields):
    row = await functions.complete_row_tender(filter_name, purchase)
    expected_keys = BASE_FIELDS | set(fields) | {"Ссылка на тендер"}
    if filter_name == OEM:
        expected_keys |= {"Контактное лицо", "Телефон", "Email"}
        assert row["Контактное лицо"] == "Иванов Иван Иванович"
        assert row["Телефон"] == purchase.contact.phone
        assert row["Email"] == purchase.contact.email

    assert set(row) == expected_keys
    assert all(row[field] == purchase.result_info[field] for field in fields)
    assert row["Ссылка на тендер"] == (
        "https://zakupki.gov.ru/epz/order/notice/notice223/"
        f"common-info.html?regNumber={purchase.registration_number}"
    )
    base = await functions.get_row_base_info(purchase)
    assert {key: row[key] for key in BASE_FIELDS} == base


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_name, fields", [
    (ROSSETI, ROSSETI_FIELDS), (OEM, OEM_FIELDS), (ITM, ITM_FIELDS),
])
async def test_complete_row_tender_returns_none_for_missing_result_fields(purchase, filter_name, fields):
    purchase.result_info = {}
    row = await functions.complete_row_tender(filter_name, purchase)
    assert all(row[field] is None for field in fields)


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_name", ["", "Неизвестный фильтр", "Тендеры для oem"])
async def test_complete_row_tender_returns_only_base_row_for_unknown_filter(purchase, filter_name):
    assert await functions.complete_row_tender(filter_name, purchase) == (
        await functions.get_row_base_info(purchase)
    )


@pytest.mark.asyncio
async def test_complete_row_tender_does_not_mutate_purchase(purchase):
    before = purchase.model_dump()
    await functions.complete_row_tender(OEM, purchase)
    assert purchase.model_dump() == before


# Общий набор сценариев для обеих функций очистки.
CLEANUP_CASES = [
    ("clean_notices", "search_purchases", "delete_purchase", FilterNotice,
     "publication_datetime_to", "purchase"),
    ("clean_auth_codes", "search_auth_codes", "delete_auth_code", FilterAuthCode,
     "created_at_to", "auth_code"),
]


@pytest.fixture(params=CLEANUP_CASES, ids=["notices", "auth_codes"])
def cleanup(request, monkeypatch):
    name, search_name, delete_name, schema, field, record = request.param
    search = AsyncMock(return_value=[])
    delete = AsyncMock(return_value=True)
    logger = Mock()
    monkeypatch.setattr(functions, search_name, search)
    monkeypatch.setattr(functions, delete_name, delete)
    monkeypatch.setattr(functions, "logger", logger)
    return SimpleNamespace(
        run=getattr(functions, name), search=search, delete=delete,
        logger=logger, schema=schema, kwargs={field: NOW},
        record=request.getfixturevalue(record),
    )


@pytest.mark.asyncio
async def test_cleanup_passes_validated_filter_and_deletes_each_guid(cleanup):
    rows = [cleanup.record.model_copy(update={"guid": guid}) for guid in ["a", "b", "c"]]
    cleanup.search.return_value = rows
    cleanup.delete.side_effect = [True, False, True]

    assert await cleanup.run(sentinel.db, **cleanup.kwargs) is None

    cleanup.search.assert_awaited_once_with(sentinel.db, cleanup.schema(**cleanup.kwargs))
    assert cleanup.delete.await_args_list == [call(sentinel.db, guid) for guid in ["a", "b", "c"]]
    assert "успешно удалено 2" in cleanup.logger.info.call_args.args[0]
    assert "из 3" in cleanup.logger.info.call_args.args[0]


@pytest.mark.asyncio
async def test_cleanup_does_not_delete_anything_when_search_is_empty(cleanup):
    await cleanup.run(sentinel.db, **cleanup.kwargs)
    cleanup.search.assert_awaited_once()
    cleanup.delete.assert_not_awaited()
    assert "успешно удалено 0" in cleanup.logger.info.call_args.args[0]


@pytest.mark.asyncio
async def test_cleanup_propagates_integrity_error_from_search(cleanup):
    error = integrity_error()
    cleanup.search.side_effect = error
    with pytest.raises(IntegrityError) as caught:
        await cleanup.run(sentinel.db, **cleanup.kwargs)

    assert caught.value is error
    cleanup.delete.assert_not_awaited()
    cleanup.logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_cleanup_continues_after_integrity_error_deleting_one_record(cleanup):
    cleanup.search.return_value = [
        cleanup.record.model_copy(update={"guid": "a"}),
        cleanup.record.model_copy(update={"guid": "b"}),
    ]
    cleanup.delete.side_effect = [integrity_error(), True]

    await cleanup.run(sentinel.db, **cleanup.kwargs)

    assert cleanup.delete.await_args_list == [call(sentinel.db, "a"), call(sentinel.db, "b")]
    cleanup.logger.exception.assert_called_once()
    assert "успешно удалено 1" in cleanup.logger.info.call_args.args[0]


@pytest.mark.asyncio
async def test_cleanup_propagates_unexpected_delete_error(cleanup):
    cleanup.search.return_value = [cleanup.record]
    cleanup.delete.side_effect = RuntimeError("unexpected")
    with pytest.raises(RuntimeError, match="unexpected"):
        await cleanup.run(sentinel.db, **cleanup.kwargs)


@pytest.mark.asyncio
async def test_cleanup_rejects_invalid_filter_before_database_access(cleanup):
    field = next(iter(cleanup.kwargs))
    with pytest.raises(ValidationError):
        await cleanup.run(sentinel.db, **{field: "invalid date"})

    cleanup.search.assert_not_awaited()
    cleanup.delete.assert_not_awaited()


# -------------------- tasks.py --------------------


@pytest.fixture
def daily(monkeypatch, purchase):
    data = {
        ROSSETI: {"50": GroupsRegNumbers(created=["R1"], updated=["R2"], skipped=["R3"])},
        OEM: {"50": GroupsRegNumbers(created=["O1"], skipped=["O2"]),
              "77": GroupsRegNumbers(updated=["O3"], created=["O4"])},
        ITM: {"50": GroupsRegNumbers(created=["I1"]),
              "77": GroupsRegNumbers(skipped=["I2", "I3"])},
    }
    clock = Mock(return_value=NOW)
    process = AsyncMock(return_value=data)
    clean_notices = AsyncMock()
    clean_codes = AsyncMock()
    send = AsyncMock()
    sleep = AsyncMock()
    logger = Mock()
    sessions = []

    @asynccontextmanager
    async def session():
        sessions.append("enter")
        try:
            yield sentinel.db
        finally:
            sessions.append("exit")

    async def newsletters(db, filters):
        assert db is sentinel.db
        assert isinstance(filters, FilterNewsLetters)
        return [NewsLetter(guid="newsletter", email="test@example.com",
                           filter_type_name=filters.list_filter_type_names[0],
                           district_name=filters.list_district_names[0])]

    async def purchases(db, filters):
        assert db is sentinel.db
        assert isinstance(filters, FilterNotice)
        reg = filters.registration_number or "EXTRA"
        return [purchase.model_copy(update={
            "registration_number": reg, "filter_type_name": filters.list_filter_type_name[0],
        })]

    search_newsletters = AsyncMock(side_effect=newsletters)
    search_purchases = AsyncMock(side_effect=purchases)
    row = AsyncMock(wraps=functions.complete_row_tender)
    patches = {
        "settings": SimpleNamespace(retry_count=3, retry_delay=2),
        "asyncio": SimpleNamespace(sleep=sleep), "logger": logger,
        "moscow_datetime": clock, "process_day": process, "db_session": session,
        "clean_notices": clean_notices, "clean_auth_codes": clean_codes,
        "search_newsletters": search_newsletters, "search_purchases": search_purchases,
        "complete_row_tender": row, "send_analysis": send,
        "REGIONS_OF_THE_FILTERS": {ROSSETI: ["50"]},
        "REGION_CODES_BY_FEDERAL_DISTRICT": {DISTRICT: ["50", "77"]},
    }
    for key, value in patches.items():
        monkeypatch.setattr(tasks, key, value)

    return SimpleNamespace(
        data=data, process=process, clean_notices=clean_notices, clean_codes=clean_codes,
        send=send, sleep=sleep, logger=logger, search_newsletters=search_newsletters,
        search_purchases=search_purchases, row=row, sessions=sessions, clock=clock,
    )


@pytest.mark.asyncio
async def test_daily_task_processes_previous_moscow_day_and_aggregates_all_subscribed_groups(daily):
    result = await tasks.daily_task()
    assert isinstance(result, ResultDailyTask)
    assert result.model_dump() == {
        "status": True, "created": 4, "updated": 2, "skipped": 4, "date": "2026-08-30",
    }
    daily.process.assert_awaited_once_with("2026-08-30", 0)
    daily.sleep.assert_not_awaited()
    assert daily.sessions.count("enter") == daily.sessions.count("exit")


@pytest.mark.asyncio
async def test_daily_task_cleans_six_month_old_notices_and_five_minute_old_codes(daily):
    result = await tasks.daily_task()
    assert result.status is True
    daily.clean_notices.assert_awaited_once_with(
        db=sentinel.db, publication_datetime_to=datetime(2026, 2, 28, 10, 30))
    daily.clean_codes.assert_awaited_once_with(
        db=sentinel.db, created_at_to=datetime(2026, 8, 31, 10, 25))


@pytest.mark.asyncio
async def test_daily_task_sends_separate_reports_with_exact_rows_recipients_and_counts(daily):
    assert (await tasks.daily_task()).status
    calls = [item.kwargs for item in daily.send.await_args_list]
    assert len(calls) == 3
    for report, registrations, counts in zip(
            calls, [["R1", "R2", "R3"], ["O1", "O2", "O4", "O3"], ["I1", "I2", "I3"]],
            [(1, 1, 1), (2, 1, 1), (1, 0, 2)]):
        assert report["date_of_processing_notices"] == YESTERDAY
        assert report["emails"] == ["test@example.com"]
        assert [row["Реестровый номер"] for row in report["rows"]] == registrations
        assert tuple(report[key] for key in ("created", "updated", "skipped")) == counts

    assert [row["Реестровый номер"] for row in calls[0]["extra_rows"]] == ["EXTRA"]
    assert "extra_rows" not in calls[1]
    assert "extra_rows" not in calls[2]
    assert [item.args[1] for item in daily.search_newsletters.await_args_list] == [
        FilterNewsLetters(list_filter_type_names=[ROSSETI], list_district_names=["50"]),
        FilterNewsLetters(list_filter_type_names=[OEM], list_district_names=[DISTRICT]),
        FilterNewsLetters(list_filter_type_names=[ITM], list_district_names=[DISTRICT]),
    ]


@pytest.mark.asyncio
async def test_daily_task_searches_rosseti_extra_rows_by_region_and_filter(daily):
    await tasks.daily_task()
    extra_filters = [item.args[1] for item in daily.search_purchases.await_args_list
                     if item.args[1].registration_number is None]
    assert extra_filters == [FilterNotice(list_filter_type_name=[ROSSETI], region_numbers=["50"])]


@pytest.mark.asyncio
async def test_daily_task_skips_groups_without_subscribers_and_counts_only_subscribed_groups(daily):
    daily.search_newsletters.side_effect = None
    daily.search_newsletters.return_value = []
    result = await tasks.daily_task()
    assert result.model_dump() == {
        "status": True, "created": 0, "updated": 0, "skipped": 0, "date": "2026-08-30",
    }
    assert daily.search_newsletters.await_count == 3
    daily.search_purchases.assert_not_awaited()
    daily.send.assert_not_awaited()
    daily.clean_notices.assert_awaited_once()
    daily.clean_codes.assert_awaited_once()


@pytest.mark.asyncio
async def test_daily_task_continues_when_requested_purchase_is_missing(daily):
    daily.search_purchases.side_effect = None
    daily.search_purchases.return_value = []
    result = await tasks.daily_task()
    assert result.status is True
    assert daily.send.await_count == 3
    assert all(item.kwargs["rows"] == [] for item in daily.send.await_args_list)
    assert daily.send.await_args_list[0].kwargs["extra_rows"] == []
    daily.row.assert_not_awaited()
    daily.logger.warning.assert_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, 2])
async def test_daily_task_retries_processing_then_succeeds(daily, failures):
    daily.process.side_effect = [RuntimeError("temporary")] * failures + [daily.data]
    assert (await tasks.daily_task()).status is True
    assert daily.process.await_args_list == [call("2026-08-30", 0)] * (failures + 1)
    assert daily.sleep.await_args_list == [call(2)] * failures
    daily.clean_notices.assert_awaited_once()


@pytest.mark.asyncio
async def test_daily_task_returns_failed_status_after_retry_limit(daily):
    daily.process.side_effect = RuntimeError("unavailable")
    result = await tasks.daily_task()
    assert result.model_dump() == {
        "status": False, "created": 0, "updated": 0, "skipped": 0, "date": "2026-08-30",
    }
    assert daily.process.await_count == 3
    assert daily.sleep.await_count == 2
    daily.clean_notices.assert_not_awaited()
    daily.clean_codes.assert_not_awaited()
    daily.send.assert_not_awaited()
    daily.logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_daily_task_fails_when_processing_returns_none(daily):
    daily.process.return_value = None
    result = await tasks.daily_task()
    assert result.status is False
    daily.process.assert_awaited_once()
    daily.clean_notices.assert_not_awaited()
    daily.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_task_fails_if_retry_count_is_zero(daily, monkeypatch):
    monkeypatch.setattr(tasks.settings, "retry_count", 0)
    assert (await tasks.daily_task()).status is False
    daily.process.assert_not_awaited()
    daily.clean_notices.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["clean_notices", "clean_codes", "search_newsletters",
                                      "search_purchases", "row", "send"])
async def test_daily_task_returns_failed_status_and_stops_after_dependency_error(daily, boundary):
    dependency = getattr(daily, boundary)
    dependency.side_effect = integrity_error() if boundary.startswith("search_") else RuntimeError("failure")
    result = await tasks.daily_task()
    assert result.status is False
    daily.process.assert_awaited_once()
    dependency.assert_awaited_once()
    if boundary != "send":
        daily.send.assert_not_awaited()
    else:
        # Счётчики первой группы начислены до попытки рассылки.
        assert (result.created, result.updated, result.skipped) == (1, 1, 1)
    if boundary == "clean_notices":
        daily.clean_codes.assert_not_awaited()
    assert daily.sessions.count("enter") == daily.sessions.count("exit")
    daily.logger.exception.assert_called()


@pytest.mark.asyncio
async def test_daily_task_returns_failed_status_when_processing_result_has_missing_group(daily):
    daily.process.return_value = {}
    assert (await tasks.daily_task()).status is False
    daily.clean_notices.assert_awaited_once()
    daily.send.assert_not_awaited()


# -------------------- config.py --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("hour, minute", [(0, 0), (10, 30), (23, 59)])
async def test_create_scheduler_registers_daily_cron_job_in_moscow_without_starting(monkeypatch, hour, minute):
    monkeypatch.setattr(config, "settings", SimpleNamespace(
        daily_job_hour_msk=hour, daily_job_minute_msk=minute))
    scheduler = await config.create_scheduler()

    assert isinstance(scheduler, AsyncIOScheduler)
    assert scheduler.running is False
    assert str(scheduler.timezone) == "Europe/Moscow"
    jobs = scheduler.get_jobs()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.id == "daily_pipeline"
    assert job.func is tasks.daily_task
    assert isinstance(job.trigger, CronTrigger)
    assert str(job.trigger.timezone) == "Europe/Moscow"
    assert job.max_instances == 1
    assert job.coalesce is True
    assert job.misfire_grace_time == 3600
    before = datetime(2026, 8, 30, 0, tzinfo=config.MOSCOW_TZ)
    next_run = job.trigger.get_next_fire_time(None, before)
    assert next_run == before.replace(hour=hour, minute=minute)


@pytest.mark.asyncio
@pytest.mark.parametrize("hour, minute", [(-1, 0), (24, 0), (10, -1), (10, 60)])
async def test_create_scheduler_rejects_invalid_cron_time(monkeypatch, hour, minute):
    monkeypatch.setattr(config, "settings", SimpleNamespace(
        daily_job_hour_msk=hour, daily_job_minute_msk=minute))
    with pytest.raises(ValueError):
        await config.create_scheduler()


@pytest.mark.asyncio
async def test_create_scheduler_passes_replace_existing_and_concurrency_options(monkeypatch):
    scheduler = Mock()
    factory = Mock(return_value=scheduler)
    monkeypatch.setattr(config, "AsyncIOScheduler", factory)
    monkeypatch.setattr(config, "settings", SimpleNamespace(
        daily_job_hour_msk=10, daily_job_minute_msk=0))
    assert await config.create_scheduler() is scheduler
    factory.assert_called_once_with(timezone=config.MOSCOW_TZ)
    scheduler.add_job.assert_called_once()
    args, kwargs = scheduler.add_job.call_args
    assert args == (tasks.daily_task,)
    assert kwargs["id"] == "daily_pipeline"
    assert kwargs["replace_existing"] is True
    assert kwargs["max_instances"] == 1
    assert kwargs["coalesce"] is True
    assert kwargs["misfire_grace_time"] == 3600
    scheduler.start.assert_not_called()
