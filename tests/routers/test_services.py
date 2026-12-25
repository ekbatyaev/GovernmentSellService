"""HTTP-тесты services/router.py. ЕИС, почта и БД изолированы."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError

from app.backend.functions import tasks as background_jobs
from app.routers.services import router
from app.schemas.service import StatusAuthCode

BASE = "/services"
NOW = datetime(2026, 8, 31, 10, 30)
DAY = {"date": "2026-08-30T12:00:00", "filter_number": 2}
PERIOD = {"date_from": "2026-08-01T00:00:00", "date_to": "2026-08-30T00:00:00", "filter_number": 2}


@pytest_asyncio.fixture
async def api(monkeypatch):
    app = FastAPI()
    app.include_router(router.service_router)
    db = AsyncMock()

    async def get_db():
        yield db

    app.dependency_overrides[router.get_db] = get_db
    app.dependency_overrides[router.get_current_user] = lambda: SimpleNamespace(guid="uid", role="user")

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(tzinfo=tz)

    state = {"name": None, "status": "idle", "message": None}
    monkeypatch.setattr(router, "current_job", state)
    monkeypatch.setattr(background_jobs, "current_job", state)
    monkeypatch.setattr(router, "last_process_day_at", None)
    monkeypatch.setattr(router, "last_backfill_at", None)
    monkeypatch.setattr(router, "datetime", FrozenDatetime)
    day = AsyncMock()
    period = AsyncMock()
    monkeypatch.setattr(router, "process_day", day)
    monkeypatch.setattr(router, "process_period", period)
    send = AsyncMock(return_value=StatusAuthCode(status_message="created", guid="code-guid"))
    monkeypatch.setattr(router, "send_auth_code", send)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                           base_url="http://testserver") as client:
        yield SimpleNamespace(client=client, app=app, db=db, day=day, period=period, send=send, state=state)


@pytest.mark.asyncio
async def test_health_returns_success_after_database_select(api):
    response = await api.client.get(f"{BASE}/health")
    assert response.status_code == 200
    assert response.json() == {"status_message": "success", "data": {}}
    api.db.execute.assert_awaited_once()
    assert str(api.db.execute.await_args.args[0]).strip() == "SELECT 1"


@pytest.mark.asyncio
async def test_health_does_not_return_success_when_database_is_unavailable(api):
    api.db.execute.side_effect = RuntimeError("database down")
    response = await api.client.get(f"{BASE}/health")
    assert response.status_code == 500
    assert "database down" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("counts", [(0, 0), (12, 4)])
async def test_stats_returns_exact_counts_timestamp_and_last_job_markers(api, monkeypatch, counts):
    api.db.scalar.side_effect = counts
    monkeypatch.setattr(router, "last_backfill_at", "2026-08-29T10:00:00")
    monkeypatch.setattr(router, "last_process_day_at", "2026-08-30T10:00:00")
    response = await api.client.get(f"{BASE}/stats")
    assert response.status_code == 200
    assert response.json() == {"status_message": "success", "data": {
        "purchases_count": counts[0], "newsletter_count": counts[1], "timestamp": NOW.isoformat(),
        "last_backfill_at": "2026-08-29T10:00:00", "last_process_day_at": "2026-08-30T10:00:00",
    }}
    queries = [item.args[0] for item in api.db.scalar.await_args_list]
    assert [query.get_final_froms()[0].name for query in queries] == [
        router.NoticeDatabase.__tablename__, router.NewsLetterDatabase.__tablename__,
    ]


@pytest.mark.asyncio
async def test_stats_returns_500_when_count_query_fails(api):
    api.db.scalar.side_effect = RuntimeError("database unavailable")
    response = await api.client.get(f"{BASE}/stats")
    assert response.status_code == 500
    api.db.scalar.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["idle", "running", "done", "error"])
async def test_job_status_returns_current_state_without_database_call(api, status):
    api.state.update(status=status, name="run_process_day", message="test message")
    response = await api.client.get(f"{BASE}/stats/job_status")
    assert response.status_code == 200
    assert response.json() == {"status_message": "success", "data": api.state}
    api.db.execute.assert_not_awaited()
    api.db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_auth_code_returns_created_guid_and_forwards_email(api):
    response = await api.client.post(f"{BASE}/send_auth_code/user@example.com")
    assert response.status_code == 200
    assert response.json() == {"status_message": "created", "data": {"guid": "code-guid"}}
    api.send.assert_awaited_once_with(api.db, "user@example.com")


@pytest.mark.asyncio
@pytest.mark.parametrize("status, detail", [
    ("not saved", "Code not saved"),
    ("not found", "Not found"),
    ("try later", "Подождите 5 минут перед тем как отправить другой проверочный код."),
])
async def test_send_auth_code_maps_known_failure_statuses(api, status, detail):
    api.send.return_value = StatusAuthCode(status_message=status)
    response = await api.client.post(f"{BASE}/send_auth_code/user@example.com")
    assert response.status_code == 500
    assert response.json() == {"detail": detail}


@pytest.mark.asyncio
async def test_send_auth_code_maps_integrity_error_to_http_400(api):
    api.send.side_effect = IntegrityError("statement", {}, RuntimeError("constraint"))
    response = await api.client.post(f"{BASE}/send_auth_code/user@example.com")
    assert response.status_code == 400
    assert response.json() == {"detail": "Failed to send auth code"}


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_number", [0, 2, None])
async def test_run_process_day_schedules_processing_with_formatted_date(api, filter_number):
    body = {**DAY, "filter_number": filter_number}
    response = await api.client.post(f"{BASE}/run/process_day", json=body)
    assert response.status_code == 200
    assert response.json() == {"status_message": "success", "data": {"date": "2026-08-30"}}
    api.day.assert_awaited_once_with("2026-08-30", filter_number=filter_number)
    api.period.assert_not_awaited()
    assert api.state["status"] == "done"
    assert api.state["name"] == "run_process_day"
    assert router.last_process_day_at == NOW.isoformat()


@pytest.mark.asyncio
async def test_run_process_period_passes_datetimes_and_filter_to_background_task(api):
    response = await api.client.post(f"{BASE}/run/process_period", json=PERIOD)
    assert response.status_code == 200
    assert response.json() == {"status_message": "success", "data": PERIOD}
    api.period.assert_awaited_once_with(datetime(2026, 8, 1), datetime(2026, 8, 30), 2)
    api.day.assert_not_awaited()
    assert api.state["status"] == "done"
    assert api.state["name"] == "run_process_period"


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint, body", [("process_day", DAY), ("process_period", PERIOD)])
async def test_run_endpoint_returns_409_when_another_job_is_running(api, endpoint, body):
    api.state.update(name="existing", status="running")
    response = await api.client.post(f"{BASE}/run/{endpoint}", json=body)
    assert response.status_code == 409
    assert "existing" in response.json()["detail"]
    assert api.state["name"] == "existing"
    assert router.last_process_day_at is None
    assert router.last_backfill_at is None
    api.day.assert_not_awaited()
    api.period.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint, body, mock_name", [
    ("process_day", DAY, "day"), ("process_period", PERIOD, "period"),
])
async def test_background_failure_is_reflected_in_job_status(api, endpoint, body, mock_name):
    getattr(api, mock_name).side_effect = RuntimeError("processing failed")
    response = await api.client.post(f"{BASE}/run/{endpoint}", json=body)
    assert response.status_code == 200  # Запрос принят, ошибка произошла в фоне.
    state_response = await api.client.get(f"{BASE}/stats/job_status")
    assert state_response.json()["data"]["status"] == "error"
    assert "processing failed" in state_response.json()["data"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint, body", [
    ("process_day", {}), ("process_day", {"date": "invalid"}),
    ("process_day", {"date": "2026-08-30", "filter_number": "invalid"}),
    ("process_period", {"date_from": "2026-08-01"}),
    ("process_period", {**PERIOD, "date_to": "invalid"}),
])
async def test_run_endpoint_rejects_malformed_request_before_scheduling(api, endpoint, body):
    response = await api.client.post(f"{BASE}/run/{endpoint}", json=body)
    assert response.status_code == 422
    api.day.assert_not_awaited()
    api.period.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method, path, body", [
    ("GET", "/health", None), ("GET", "/stats", None),
    ("GET", "/stats/job_status", None), ("POST", "/send_auth_code/user@example.com", None),
    ("POST", "/run/process_day", DAY), ("POST", "/run/process_period", PERIOD),
])
async def test_services_require_bearer_token(api, method, path, body):
    api.app.dependency_overrides.pop(router.get_current_user)
    response = await api.client.request(method, BASE + path, json=body)
    assert response.status_code == 401
    api.db.execute.assert_not_awaited()
    api.db.scalar.assert_not_awaited()
    api.send.assert_not_awaited()
    api.day.assert_not_awaited()
    api.period.assert_not_awaited()


# Регрессионные проверки: ожидаемое безопасное поведение, а не закрепление дефекта.


@pytest.mark.asyncio
async def test_run_process_period_updates_backfill_timestamp_not_daily_timestamp(api):
    previous = "2026-08-29T08:00:00"
    router.last_process_day_at = previous
    response = await api.client.post(f"{BASE}/run/process_period", json=PERIOD)
    assert response.status_code == 200
    assert router.last_backfill_at == NOW.isoformat()
    assert router.last_process_day_at == previous


@pytest.mark.asyncio
async def test_run_process_period_rejects_reversed_date_range_before_scheduling(api):
    response = await api.client.post(f"{BASE}/run/process_period", json={
        **PERIOD, "date_from": PERIOD["date_to"], "date_to": PERIOD["date_from"],
    })
    api.period.assert_not_awaited()
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_send_auth_code_rejects_invalid_email_before_sending(api):
    response = await api.client.post(f"{BASE}/send_auth_code/invalid-email")
    api.send.assert_not_awaited()
    assert response.status_code == 422
