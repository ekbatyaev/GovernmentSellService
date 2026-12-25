"""HTTP-тесты роутера purchases. База данных не используется."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError

from app.routers.purchases import router
from app.schemas.purchase import Notice, FilterNotice, UpdateNotice


BASE = "/purchases"
GUID = "test-guid"


@pytest.fixture
def record():
    return Notice(
        guid=GUID, registration_number="123456789", name="Поставка оборудования",
        filter_type_name="Тендеры для OEM", region_number="50", source_file="notice.xml",
        customer={"full_name": "АО Заказчик", "inn": "123", "kpp": "456", "ogrn": "789"},
        contact={"last_name": "Иванов", "first_name": "Иван", "middle_name": "Иванович",
                 "phone": "+70000000000", "email": "contact@example.com"},
        apply_request={"submission_order": "", "submission_place": ""},
        result_info={"Победитель": "АО Победитель"}, documents_list=[], lots=[],
        initial_sum=12500.5, publication_datetime=datetime(2026, 8, 30, 8),
        submission_start_datetime=datetime(2026, 8, 30, 9),
        submission_close_datetime=datetime(2026, 9, 15, 17),
    )


@pytest_asyncio.fixture
async def api():
    app = FastAPI()
    app.include_router(router.purchase_router)
    db = AsyncMock()

    async def get_db():
        yield db

    app.dependency_overrides[router.get_db] = get_db
    app.dependency_overrides[router.get_current_user] = lambda: SimpleNamespace(
        guid="user-guid", role="user"
    )
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                           base_url="http://testserver") as client:
        yield SimpleNamespace(client=client, db=db, app=app)


def mock_crud(monkeypatch, name, result=None, error=None):
    mocked = AsyncMock(return_value=result, side_effect=error)
    monkeypatch.setattr(router, name, mocked)
    return mocked


def integrity_error():
    return IntegrityError("statement", {}, RuntimeError("constraint violation"))


@pytest.mark.asyncio
async def test_create_purchase_returns_201_and_serialized_saved_record(api, monkeypatch, record):
    saved = record.model_copy(update={"guid": "new-guid"})
    create = mock_crud(monkeypatch, "put_purchase", saved)
    response = await api.client.post(BASE, json=record.model_dump(mode="json"))

    assert response.status_code == 201
    assert response.json() == {"status_message": "created", "data": saved.model_dump(mode="json")}
    create.assert_awaited_once_with(api.db, record)


@pytest.mark.asyncio
async def test_get_purchase_returns_200_and_requested_record(api, monkeypatch, record):
    get = mock_crud(monkeypatch, "get_purchase", record)
    response = await api.client.get(f"{BASE}/{GUID}")

    assert response.status_code == 200
    assert response.json() == {"status_message": "found", "data": record.model_dump(mode="json")}
    get.assert_awaited_once_with(api.db, GUID)


@pytest.mark.asyncio
async def test_delete_purchase_returns_deleted_guid(api, monkeypatch):
    delete = mock_crud(monkeypatch, "delete_purchase", True)
    response = await api.client.delete(f"{BASE}/{GUID}")

    assert response.status_code == 200
    assert response.json() == {"status_message": "deleted", "data": {"guid": GUID}}
    delete.assert_awaited_once_with(api.db, GUID)


@pytest.mark.asyncio
async def test_update_purchase_passes_partial_schema_without_changing_other_fields(api, monkeypatch):
    update = mock_crud(monkeypatch, "update_purchase", "updated")
    changes = {"name": "Новое название", "initial_sum": 0.0}
    response = await api.client.patch(f"{BASE}/{GUID}", json=changes)

    assert response.status_code == 200
    assert response.json() == {"status_message": "updated", "data": {"guid": GUID}}
    update.assert_awaited_once_with(api.db, GUID, UpdateNotice(**changes))
    assert update.await_args.args[2].model_dump(exclude_unset=True) == changes


@pytest.mark.asyncio
@pytest.mark.parametrize("with_results", [True, False], ids=["matches", "empty"])
async def test_search_purchases_returns_list_for_valid_filters(api, monkeypatch, record, with_results):
    results = [record] if with_results else []
    search = mock_crud(monkeypatch, "search_purchases", results)
    filters = {"region_numbers": ["50"], "initial_sum_from": 100}
    response = await api.client.post(f"{BASE}/search", json=filters)

    assert response.status_code == 200
    assert response.json() == {"status_message": "found", "data": [r.model_dump(mode="json") for r in results]}
    search.assert_awaited_once_with(api.db, FilterNotice(**filters))


@pytest.mark.asyncio
async def test_search_purchases_accepts_empty_filters(api, monkeypatch):
    search = mock_crud(monkeypatch, "search_purchases", [])
    response = await api.client.post(f"{BASE}/search", json={})
    assert response.status_code == 200
    search.assert_awaited_once_with(api.db, FilterNotice())


@pytest.mark.asyncio
@pytest.mark.parametrize("method, operation, result, body", [
    ("GET", "get_purchase", None, None),
    ("DELETE", "delete_purchase", False, None),
    ("PATCH", "update_purchase", "not found", {"name": "Новое название", "initial_sum": 0.0}),
])
async def test_missing_purchase_returns_404(api, monkeypatch, method, operation, result, body):
    mocked = mock_crud(monkeypatch, operation, result)
    response = await api.client.request(method, f"{BASE}/{GUID}", json=body)
    assert response.status_code == 404
    assert response.json() == {"detail": "Purchase not found"}
    mocked.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("method, suffix, operation, detail", [
    ("POST", "", "put_purchase", "Failed to create purchase"),
    ("GET", f"/{GUID}", "get_purchase", "Failed to get purchase"),
    ("DELETE", f"/{GUID}", "delete_purchase", "Failed to delete purchase"),
    ("PATCH", f"/{GUID}", "update_purchase", "Failed to update purchase"),
    ("POST", "/search", "search_purchases", "Failed to search purchases"),
])
async def test_integrity_errors_are_mapped_to_http_400(api, monkeypatch, record, method, suffix, operation, detail):
    mocked = mock_crud(monkeypatch, operation, error=integrity_error())
    body = record.model_dump(mode="json") if not suffix else {}
    response = await api.client.request(method, BASE + suffix, json=body)
    assert response.status_code == 400
    assert response.json() == {"detail": detail}
    mocked.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("method, suffix, operation, body", [
    ("POST", "", "put_purchase", {}),
    ("POST", "/search", "search_purchases", {"initial_sum_from": "invalid"}),
    ("PATCH", f"/{GUID}", "update_purchase", {"initial_sum": "invalid"}),
])
async def test_invalid_request_body_returns_422_before_crud(api, monkeypatch, method, suffix, operation, body):
    mocked = mock_crud(monkeypatch, operation)
    response = await api.client.request(method, BASE + suffix, json=body)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
    mocked.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method, suffix, operation", [
    ("GET", f"/{GUID}", "get_purchase"),
    ("DELETE", f"/{GUID}", "delete_purchase"),
    ("PATCH", f"/{GUID}", "update_purchase"),
    ("POST", "/search", "search_purchases"),
    ("POST", "", "put_purchase"),
])
async def test_protected_route_rejects_missing_bearer_token_before_crud(api, monkeypatch, record, method, suffix, operation):
    api.app.dependency_overrides.pop(router.get_current_user)
    mocked = mock_crud(monkeypatch, operation)
    body = record.model_dump(mode="json") if not suffix else {}
    response = await api.client.request(method, BASE + suffix, json=body)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    mocked.assert_not_awaited()


@pytest.mark.asyncio
async def test_unexpected_crud_exception_returns_http_500(api, monkeypatch):
    mocked = mock_crud(monkeypatch, "get_purchase", error=RuntimeError("internal detail"))
    response = await api.client.get(f"{BASE}/{GUID}")
    assert response.status_code == 500
    assert "internal detail" not in response.text
    mocked.assert_awaited_once()
