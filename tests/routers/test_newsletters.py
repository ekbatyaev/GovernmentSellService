"""HTTP-тесты роутера newsletters. База данных не используется."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError

from app.routers.newsletters import router
from app.schemas.newsletter import NewsLetter, FilterNewsLetters, UpdateNewsLetter, ConfirmOptionNewsLetter


BASE = "/newsletters"
GUID = "test-guid"


@pytest.fixture
def record():
    return NewsLetter(guid=GUID, email="subscriber@example.com",
                      filter_type_name="Тендеры для OEM", district_name="ЦФО")


@pytest_asyncio.fixture
async def api():
    app = FastAPI()
    app.include_router(router.newsletter_router)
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
async def test_create_newsletter_returns_201_and_serialized_saved_record(api, monkeypatch, record):
    saved = record.model_copy(update={"guid": "new-guid"})
    create = mock_crud(monkeypatch, "put_newsletter", saved)
    response = await api.client.post(BASE, json=record.model_dump(mode="json"))

    assert response.status_code == 201
    assert response.json() == {"status_message": "created", "data": saved.model_dump(mode="json")}
    create.assert_awaited_once_with(api.db, record)


@pytest.mark.asyncio
async def test_get_newsletter_returns_200_and_requested_record(api, monkeypatch, record):
    get = mock_crud(monkeypatch, "get_newsletter", record)
    response = await api.client.get(f"{BASE}/{GUID}")

    assert response.status_code == 200
    assert response.json() == {"status_message": "found", "data": record.model_dump(mode="json")}
    get.assert_awaited_once_with(api.db, GUID)


@pytest.mark.asyncio
async def test_delete_newsletter_returns_deleted_guid(api, monkeypatch):
    delete = mock_crud(monkeypatch, "delete_newsletter", True)
    response = await api.client.delete(f"{BASE}/{GUID}")

    assert response.status_code == 200
    assert response.json() == {"status_message": "deleted", "data": {"guid": GUID}}
    delete.assert_awaited_once_with(api.db, GUID)


@pytest.mark.asyncio
async def test_update_newsletter_passes_partial_schema_without_changing_other_fields(api, monkeypatch):
    update = mock_crud(monkeypatch, "update_newsletter", "updated")
    changes = {"district_name": "СЗФО"}
    response = await api.client.patch(f"{BASE}/{GUID}", json=changes)

    assert response.status_code == 200
    assert response.json() == {"status_message": "updated", "data": {"guid": GUID}}
    update.assert_awaited_once_with(api.db, GUID, UpdateNewsLetter(**changes))
    assert update.await_args.args[2].model_dump(exclude_unset=True) == changes


@pytest.mark.asyncio
@pytest.mark.parametrize("with_results", [True, False], ids=["matches", "empty"])
async def test_search_newsletters_returns_list_for_valid_filters(api, monkeypatch, record, with_results):
    results = [record] if with_results else []
    search = mock_crud(monkeypatch, "search_newsletters", results)
    filters = {"list_emails": ["subscriber@example.com"], "list_district_names": ["ЦФО"]}
    response = await api.client.post(f"{BASE}/search", json=filters)

    assert response.status_code == 200
    assert response.json() == {"status_message": "found", "data": [r.model_dump(mode="json") for r in results]}
    search.assert_awaited_once_with(api.db, FilterNewsLetters(**filters))


@pytest.mark.asyncio
async def test_search_newsletters_accepts_empty_filters(api, monkeypatch):
    search = mock_crud(monkeypatch, "search_newsletters", [])
    response = await api.client.post(f"{BASE}/search", json={})
    assert response.status_code == 200
    search.assert_awaited_once_with(api.db, FilterNewsLetters())


@pytest.mark.asyncio
@pytest.mark.parametrize("method, operation, result, body", [
    ("GET", "get_newsletter", None, None),
    ("DELETE", "delete_newsletter", False, None),
    ("PATCH", "update_newsletter", "not found", {"district_name": "СЗФО"}),
])
async def test_missing_newsletter_returns_404(api, monkeypatch, method, operation, result, body):
    mocked = mock_crud(monkeypatch, operation, result)
    response = await api.client.request(method, f"{BASE}/{GUID}", json=body)
    assert response.status_code == 404
    assert response.json() == {"detail": "Newsletter not found"}
    mocked.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("method, suffix, operation, detail", [
    ("POST", "", "put_newsletter", "Failed to create newsletter"),
    ("GET", f"/{GUID}", "get_newsletter", "Failed to get newsletter"),
    ("DELETE", f"/{GUID}", "delete_newsletter", "Failed to delete newsletter"),
    ("PATCH", f"/{GUID}", "update_newsletter", "Failed to update newsletter"),
    ("POST", "/search", "search_newsletters", "Failed to search newsletters"),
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
    ("POST", "", "put_newsletter", {}),
    ("POST", "/search", "search_newsletters", {"list_emails": "not a list"}),
    ("PATCH", f"/{GUID}", "update_newsletter", {"email": ["not a string"]}),
])
async def test_invalid_request_body_returns_422_before_crud(api, monkeypatch, method, suffix, operation, body):
    mocked = mock_crud(monkeypatch, operation)
    response = await api.client.request(method, BASE + suffix, json=body)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
    mocked.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method, suffix, operation", [
    ("GET", f"/{GUID}", "get_newsletter"),
    ("DELETE", f"/{GUID}", "delete_newsletter"),
    ("PATCH", f"/{GUID}", "update_newsletter"),
    ("POST", "/search", "search_newsletters"),
    ("POST", "", "put_newsletter"),
    ("POST", "/confirm", "confirm_newsletter"),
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
    mocked = mock_crud(monkeypatch, "get_newsletter", error=RuntimeError("internal detail"))
    response = await api.client.get(f"{BASE}/{GUID}")
    assert response.status_code == 500
    assert "internal detail" not in response.text
    mocked.assert_awaited_once()


@pytest.fixture
def confirmation():
    return ConfirmOptionNewsLetter(
        guid="code-guid", email="subscriber@example.com", code=123456,
        filter_type_name="Тендеры для OEM", district_name="ЦФО", option="subscribe",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("option, result", [("subscribe", "created"), ("unsubscribe", "deleted")])
async def test_confirm_newsletter_returns_operation_status_and_code_guid(api, monkeypatch, confirmation, option, result):
    data = confirmation.model_copy(update={"option": option})
    confirm = mock_crud(monkeypatch, "confirm_newsletter", result)
    response = await api.client.post(f"{BASE}/confirm", json=data.model_dump(mode="json"))
    assert response.status_code == 200
    assert response.json() == {"status_message": result, "data": {"guid": data.guid}}
    confirm.assert_awaited_once_with(api.db, data)


@pytest.mark.asyncio
@pytest.mark.parametrize("result, status, detail", [
    ("not found", 500, "Not found"),
    ("expired", 429, "The code is expired"),
    ("too many attempts", 429, "Too many attempts, try again later"),
    ("invalid", 401, "Invalid code"),
    ("failed", 400, "Failed to create newsletter"),
])
async def test_confirm_newsletter_maps_known_failure_statuses(api, monkeypatch, confirmation, result, status, detail):
    confirm = mock_crud(monkeypatch, "confirm_newsletter", result)
    response = await api.client.post(f"{BASE}/confirm", json=confirmation.model_dump(mode="json"))
    assert response.status_code == status
    assert response.json() == {"detail": detail}
    confirm.assert_awaited_once_with(api.db, confirmation)


@pytest.mark.asyncio
async def test_confirm_newsletter_maps_integrity_error_to_http_400(api, monkeypatch, confirmation):
    confirm = mock_crud(monkeypatch, "confirm_newsletter", error=integrity_error())
    response = await api.client.post(f"{BASE}/confirm", json=confirmation.model_dump(mode="json"))
    assert response.status_code == 400
    assert response.json() == {"detail": "Failed to create newsletter"}
    confirm.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"email": "invalid"}, {"option": "unknown"}, {"code": "invalid"}])
async def test_confirm_newsletter_rejects_invalid_input_before_crud(api, monkeypatch, confirmation, changes):
    confirm = mock_crud(monkeypatch, "confirm_newsletter")
    response = await api.client.post(f"{BASE}/confirm", json={**confirmation.model_dump(mode="json"), **changes})
    assert response.status_code == 422
    confirm.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_newsletter_rejects_invalid_email(api, monkeypatch, record):
    create = mock_crud(monkeypatch, "put_newsletter")
    response = await api.client.post(BASE, json={**record.model_dump(mode="json"), "email": "invalid"})
    assert response.status_code == 422
    create.assert_not_awaited()
