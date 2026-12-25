"""HTTP-тесты users/router.py. База, отправка почты и операции CRUD изолированы."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError

from app.routers.users import router
from app.routers.users.schemas import RegisterUser
from app.schemas.service import StatusAuthCode
from app.schemas.user import User, UpdateUser, FilterUser, LoginUser

BASE = "/users"
GUID = "user-guid"
CODE_GUID = "code-guid"
EMAIL = "user@example.com"
NOW = datetime(2026, 8, 31, 10, 30)
REGISTER = {"email": EMAIL, "password": "NewPassword123", "code": 123456}
RECOVER = {"email": EMAIL, "password": "NewPassword123", "code": 123456}
CHANGE = {"current_password": "OldPassword123", "new_password": "NewPassword123"}


def integrity_error():
    return IntegrityError("statement", {}, RuntimeError("constraint violation"))


@pytest.fixture
def user():
    return User(guid=GUID, email=EMAIL, password="stored-password-hash",
                role="user", created_at=NOW)


@pytest_asyncio.fixture
async def api(monkeypatch, user):
    app = FastAPI()
    app.include_router(router.users_router)
    db = AsyncMock()
    current = user.model_copy()

    async def get_db():
        yield db

    app.dependency_overrides[router.get_db] = get_db
    app.dependency_overrides[router.get_current_user] = lambda: current
    # require_admin остаётся настоящим, чтобы тестировать разграничение ролей.
    mocks = {
        "put_user": AsyncMock(return_value=user),
        "get_user": AsyncMock(return_value=user),
        "delete_user": AsyncMock(return_value=True),
        "update_user": AsyncMock(return_value="updated"),
        "login_user": AsyncMock(return_value=LoginUser(status="updated", payload="test-token")),
        "search_users": AsyncMock(return_value=[user]),
        "send_auth_code": AsyncMock(return_value=StatusAuthCode(status_message="created", guid=CODE_GUID)),
        "check_auth_code": AsyncMock(return_value="approved"),
        "delete_auth_code": AsyncMock(return_value=True),
        "send_email": AsyncMock(),
        "hash_password": Mock(return_value="new-password-hash"),
        "verify_password": Mock(return_value=True),
    }
    for key, value in mocks.items():
        monkeypatch.setattr(router, key, value)
    monkeypatch.setattr(router, "settings", SimpleNamespace(
        app_web_open_url="https://example.test", supervisor_system_email="admin@example.com"))
    monkeypatch.setattr(router, "uuid", SimpleNamespace(uuid4=lambda: "new-user-guid"))

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.replace(tzinfo=tz)

    monkeypatch.setattr(router, "datetime", FrozenDatetime)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                           base_url="http://testserver") as client:
        yield SimpleNamespace(client=client, db=db, app=app, current=current, **mocks)


# -------------------- CRUD и права доступа --------------------


@pytest.mark.asyncio
async def test_admin_can_create_user_and_receive_created_status(api, user):
    api.current.role = "admin"
    response = await api.client.post(BASE, json=user.model_dump(mode="json"))
    assert response.status_code == 201
    assert response.json()["status_message"] == "created"
    assert response.json()["data"]["guid"] == GUID
    api.put_user.assert_awaited_once()
    db, saved = api.put_user.await_args.args
    assert db is api.db
    assert saved.model_dump(exclude={"password"}) == user.model_dump(exclude={"password"})


@pytest.mark.asyncio
async def test_non_admin_cannot_create_user(api, user):
    response = await api.client.post(BASE, json=user.model_dump(mode="json"))
    assert response.status_code == 403
    api.put_user.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role, requester", [("user", GUID), ("admin", "different")])
async def test_get_user_allows_owner_and_admin(api, user, role, requester):
    api.current.role, api.current.guid = role, requester
    response = await api.client.get(f"{BASE}/{GUID}")
    assert response.status_code == 200
    assert response.json()["status_message"] == "found"
    assert response.json()["data"]["email"] == EMAIL
    api.get_user.assert_awaited_once_with(api.db, GUID)


@pytest.mark.asyncio
@pytest.mark.parametrize("role, requester", [("user", GUID), ("admin", "different")])
async def test_delete_user_allows_owner_and_admin(api, role, requester):
    api.current.role, api.current.guid = role, requester
    response = await api.client.delete(f"{BASE}/{GUID}")
    assert response.status_code == 200
    assert response.json() == {"status_message": "deleted", "data": {"guid": GUID}}
    api.delete_user.assert_awaited_once_with(api.db, GUID)


@pytest.mark.asyncio
@pytest.mark.parametrize("method, operation, body", [
    ("GET", "get_user", None), ("DELETE", "delete_user", None),
    ("PATCH", "update_user", {"role": "admin"}),
])
async def test_user_cannot_access_another_users_record(api, method, operation, body):
    response = await api.client.request(method, f"{BASE}/another-user", json=body)
    assert response.status_code == 403
    getattr(api, operation).assert_not_awaited()


@pytest.mark.asyncio
async def test_guest_cannot_update_own_record(api):
    api.current.role = "guest"
    response = await api.client.patch(f"{BASE}/{GUID}", json={"role": "user"})
    assert response.status_code == 403
    api.update_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_regular_user_cannot_change_role_email_or_password_through_patch(api):
    response = await api.client.patch(f"{BASE}/{GUID}", json={
        "role": "admin", "email": "other@example.com", "password": "NewPassword123",
    })
    assert response.status_code == 200
    api.update_user.assert_awaited_once_with(api.db, GUID, UpdateUser())
    assert api.update_user.await_args.args[2].model_dump(exclude_unset=True) == {}
    api.hash_password.assert_not_called()


@pytest.mark.asyncio
async def test_admin_update_hashes_password_and_preserves_requested_role_and_email(api):
    api.current.role = "admin"
    response = await api.client.patch(f"{BASE}/{GUID}", json={
        "role": "admin", "email": "other@example.com", "password": "NewPassword123",
    })
    assert response.status_code == 200
    assert response.json() == {"status_message": "updated", "data": {"guid": GUID}}
    api.hash_password.assert_called_once_with("NewPassword123")
    api.update_user.assert_awaited_once_with(api.db, GUID, UpdateUser(
        role="admin", email="other@example.com", password="new-password-hash"))


@pytest.mark.asyncio
@pytest.mark.parametrize("method, operation, result, body", [
    ("GET", "get_user", None, None),
    ("DELETE", "delete_user", False, None),
    ("PATCH", "update_user", "not found", {}),
])
async def test_missing_user_returns_404(api, method, operation, result, body):
    getattr(api, operation).return_value = result
    response = await api.client.request(method, f"{BASE}/{GUID}", json=body)
    assert response.status_code == 404
    assert response.json() == {"detail": "User not found"}


@pytest.mark.asyncio
@pytest.mark.parametrize("method, suffix, operation, detail", [
    ("POST", "", "put_user", "Failed to create user"),
    ("GET", f"/{GUID}", "get_user", "Failed to get user"),
    ("DELETE", f"/{GUID}", "delete_user", "Failed to delete user"),
    ("PATCH", f"/{GUID}", "update_user", "Failed to update user"),
])
async def test_user_crud_maps_integrity_errors_to_http_400(api, user, method, suffix, operation, detail):
    api.current.role = "admin"
    getattr(api, operation).side_effect = integrity_error()
    body = user.model_dump(mode="json") if not suffix else {}
    response = await api.client.request(method, BASE + suffix, json=body)
    assert response.status_code == 400
    assert response.json() == {"detail": detail}


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"email": "invalid"}, {"role": "superadmin"}])
async def test_user_patch_rejects_invalid_schema_before_crud(api, changes):
    response = await api.client.patch(f"{BASE}/{GUID}", json=changes)
    assert response.status_code == 422
    api.update_user.assert_not_awaited()


# -------------------- Вход и смена пароля --------------------


@pytest.mark.asyncio
async def test_login_accepts_oauth_form_and_returns_bearer_token(api):
    response = await api.client.post(f"{BASE}/login", data={"username": EMAIL, "password": "secret"})
    assert response.status_code == 200
    assert response.json() == {"status_message": "updated", "data": {
        "access_token": "test-token", "token_type": "bearer",
    }}
    api.login_user.assert_awaited_once_with(api.db, EMAIL, "secret")


@pytest.mark.asyncio
async def test_login_rejects_invalid_credentials(api):
    api.login_user.return_value = LoginUser(status="invalid")
    response = await api.client.post(f"{BASE}/login", data={"username": EMAIL, "password": "wrong"})
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid email or password"}


@pytest.mark.asyncio
async def test_login_maps_integrity_error_to_http_400(api):
    api.login_user.side_effect = integrity_error()
    response = await api.client.post(f"{BASE}/login", data={"username": EMAIL, "password": "secret"})
    assert response.status_code == 400
    assert response.json() == {"detail": "Failed to login"}


@pytest.mark.asyncio
async def test_login_does_not_accept_json_instead_of_oauth_form(api):
    response = await api.client.post(f"{BASE}/login", json={"username": EMAIL, "password": "secret"})
    assert response.status_code == 422
    api.login_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_change_password_verifies_old_password_and_saves_new_hash(api, user):
    response = await api.client.post(f"{BASE}/password_change", json=CHANGE)
    assert response.status_code == 200
    assert response.json() == {"status_message": "updated", "data": {}}
    api.verify_password.assert_called_once_with(CHANGE["current_password"], user.password)
    api.hash_password.assert_called_once_with(CHANGE["new_password"])
    api.update_user.assert_awaited_once_with(api.db, GUID, UpdateUser(password="new-password-hash"))


@pytest.mark.asyncio
async def test_change_password_rejects_wrong_current_password_before_update(api):
    api.verify_password.return_value = False
    response = await api.client.post(f"{BASE}/password_change", json=CHANGE)
    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid current password"}
    api.hash_password.assert_not_called()
    api.update_user.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, expected, detail", [
    ("not found", 404, "User not found"),
    ("integrity", 400, "Failed to update user password"),
])
async def test_change_password_maps_update_errors(api, kind, expected, detail):
    if kind == "integrity":
        api.update_user.side_effect = integrity_error()
    else:
        api.update_user.return_value = kind
    response = await api.client.post(f"{BASE}/password_change", json=CHANGE)
    assert response.status_code == expected
    assert response.json() == {"detail": detail}


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["short", "x" * 129])
async def test_change_password_rejects_password_length_violations(api, password):
    response = await api.client.post(f"{BASE}/password_change", json={**CHANGE, "new_password": password})
    assert response.status_code == 422
    api.verify_password.assert_not_called()
    api.update_user.assert_not_awaited()


# -------------------- Запрос кода регистрации и восстановления --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["confirm", "password_recover"])
async def test_send_confirmation_or_recovery_code_returns_guid(api, endpoint):
    if endpoint == "confirm":
        api.search_users.return_value = []
    response = await api.client.post(f"{BASE}/{endpoint}", json={"email": EMAIL})
    assert response.status_code == 201
    assert response.json() == {"status_message": "created", "data": {"guid": CODE_GUID}}
    api.search_users.assert_awaited_once_with(api.db, FilterUser(email=EMAIL))
    api.send_auth_code.assert_awaited_once_with(api.db, EMAIL)


@pytest.mark.asyncio
async def test_confirm_user_rejects_already_registered_email(api):
    response = await api.client.post(f"{BASE}/confirm", json={"email": EMAIL})
    assert response.status_code == 409
    assert response.json() == {"detail": "User already exists"}
    api.send_auth_code.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, status", [("missing", 404), ("guest", 403)])
async def test_password_recovery_code_rejects_missing_or_guest_user(api, user, kind, status):
    api.search_users.return_value = [] if kind == "missing" else [user.model_copy(update={"role": "guest"})]
    response = await api.client.post(f"{BASE}/password_recover", json={"email": EMAIL})
    assert response.status_code == status
    api.send_auth_code.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint, detail", [
    ("confirm", "Failed to confirm user"), ("password_recover", "Failed to get user"),
])
async def test_code_request_maps_user_search_integrity_error(api, endpoint, detail):
    api.search_users.side_effect = integrity_error()
    response = await api.client.post(f"{BASE}/{endpoint}", json={"email": EMAIL})
    assert response.status_code == 400
    assert response.json() == {"detail": detail}
    api.send_auth_code.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["confirm", "password_recover"])
@pytest.mark.parametrize("status, detail", [
    ("not saved", "Code not saved"),
    ("not found", "Not found"),
    ("try later", "Подождите 5 минут перед тем как отправить другой проверочный код."),
])
async def test_code_request_distinguishes_service_failure_statuses(api, endpoint, status, detail):
    if endpoint == "confirm":
        api.search_users.return_value = []
    api.send_auth_code.return_value = StatusAuthCode(status_message=status)
    response = await api.client.post(f"{BASE}/{endpoint}", json={"email": EMAIL})
    assert response.status_code == 500
    assert response.json() == {"detail": detail}


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["confirm", "password_recover"])
async def test_code_request_maps_send_auth_code_integrity_error(api, endpoint):
    if endpoint == "confirm":
        api.search_users.return_value = []
    api.send_auth_code.side_effect = integrity_error()
    response = await api.client.post(f"{BASE}/{endpoint}", json={"email": EMAIL})
    assert response.status_code == 400
    assert response.json() == {"detail": "Failed to send auth code"}


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["confirm", "password_recover"])
async def test_code_request_rejects_invalid_email_before_search(api, endpoint):
    response = await api.client.post(f"{BASE}/{endpoint}", json={"email": "invalid-email"})
    assert response.status_code == 422
    api.search_users.assert_not_awaited()
    api.send_auth_code.assert_not_awaited()


# -------------------- Регистрация и восстановление с кодом --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("email, role, status_message", [
    ("employee@systeme.ru", "user", "created"),
    ("employee@SYSTEME.RU", "user", "created"),
    ("employee@systeme.ru.example.com", "guest", "continued"),
    ("user@example.com", "guest", "continued"),
])
async def test_register_user_assigns_role_by_exact_email_domain_and_hashes_password(api, email, role, status_message):
    data = RegisterUser(**{**REGISTER, "email": email})
    response = await api.client.post(f"{BASE}/register/{CODE_GUID}", json=data.model_dump(mode="json"))
    assert response.status_code == 201
    assert response.json() == {"status_message": status_message, "data": {"guid": "new-user-guid"}}
    api.check_auth_code.assert_awaited_once_with(api.db, CODE_GUID, data.code, str(data.email))
    api.delete_auth_code.assert_awaited_once_with(api.db, CODE_GUID)
    api.hash_password.assert_called_once_with(data.password)
    api.put_user.assert_awaited_once_with(api.db, User(
        guid="new-user-guid", email=data.email, password="new-password-hash", role=role, created_at=NOW,
    ))
    if role == "guest":
        api.send_email.assert_awaited_once()
        recipient, subject, body = api.send_email.await_args.args
        assert recipient == "admin@example.com"
        assert subject == "Подтверждение регистрации пользователя"
        assert "https://example.test/approve/new-user-guid" in body
        assert str(data.email) in body
    else:
        api.send_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_recover_password_checks_code_for_user_email_consumes_code_and_updates_hash(api):
    response = await api.client.post(f"{BASE}/password_recover/{CODE_GUID}", json=RECOVER)
    assert response.status_code == 200
    assert response.json() == {"status_message": "updated", "data": {}}
    api.search_users.assert_awaited_once_with(api.db, FilterUser(email=EMAIL))
    api.check_auth_code.assert_awaited_once_with(api.db, CODE_GUID, RECOVER["code"], EMAIL)
    api.delete_auth_code.assert_awaited_once_with(api.db, CODE_GUID)
    api.hash_password.assert_called_once_with(RECOVER["password"])
    api.update_user.assert_awaited_once_with(api.db, GUID, UpdateUser(password="new-password-hash"))


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["register", "password_recover"])
@pytest.mark.parametrize("status, http_status, detail", [
    ("not found", 500, "Not found auth code"),
    ("expired", 429, "The code is expired"),
    ("too many attempts", 429, "Too many attempts, try again later"),
    ("invalid", 401, "Invalid code"),
])
async def test_code_verification_failure_never_consumes_code_or_changes_user(api, endpoint, status, http_status, detail):
    api.check_auth_code.return_value = status
    response = await api.client.post(f"{BASE}/{endpoint}/{CODE_GUID}", json=REGISTER)
    assert response.status_code == http_status
    assert response.json() == {"detail": detail}
    api.delete_auth_code.assert_not_awaited()
    api.put_user.assert_not_awaited()
    api.update_user.assert_not_awaited()
    api.hash_password.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["register", "password_recover"])
async def test_code_verification_integrity_error_prevents_user_change(api, endpoint):
    api.check_auth_code.side_effect = integrity_error()
    response = await api.client.post(f"{BASE}/{endpoint}/{CODE_GUID}", json=REGISTER)
    assert response.status_code == 400
    assert response.json() == {"detail": "Failed to check auth code"}
    api.delete_auth_code.assert_not_awaited()
    api.put_user.assert_not_awaited()
    api.update_user.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["register", "password_recover"])
async def test_code_deletion_failure_prevents_user_change(api, endpoint):
    api.delete_auth_code.return_value = False
    response = await api.client.post(f"{BASE}/{endpoint}/{CODE_GUID}", json=REGISTER)
    assert response.status_code == 429
    assert response.json() == {"detail": "The code is not deleted"}
    api.put_user.assert_not_awaited()
    api.update_user.assert_not_awaited()
    api.hash_password.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, status", [("missing", 404), ("guest", 403)])
async def test_recover_password_rejects_missing_or_guest_user_before_code_check(api, user, kind, status):
    api.search_users.return_value = [] if kind == "missing" else [user.model_copy(update={"role": "guest"})]
    response = await api.client.post(f"{BASE}/password_recover/{CODE_GUID}", json=RECOVER)
    assert response.status_code == status
    api.check_auth_code.assert_not_awaited()


@pytest.mark.asyncio
async def test_recover_password_maps_user_search_integrity_error(api):
    api.search_users.side_effect = integrity_error()
    response = await api.client.post(f"{BASE}/password_recover/{CODE_GUID}", json=RECOVER)
    assert response.status_code == 400
    assert response.json() == {"detail": "Failed to get user"}
    api.check_auth_code.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, expected, detail", [
    ("not found", 404, "User not found"),
    ("integrity", 400, "Failed to update user password"),
])
async def test_recover_password_maps_update_errors(api, kind, expected, detail):
    if kind == "integrity":
        api.update_user.side_effect = integrity_error()
    else:
        api.update_user.return_value = kind
    response = await api.client.post(f"{BASE}/password_recover/{CODE_GUID}", json=RECOVER)
    assert response.status_code == expected
    assert response.json() == {"detail": detail}


@pytest.mark.asyncio
async def test_registration_maps_create_integrity_error_and_does_not_send_email(api):
    api.put_user.side_effect = integrity_error()
    response = await api.client.post(f"{BASE}/register/{CODE_GUID}", json=REGISTER)
    assert response.status_code == 400
    assert response.json() == {"detail": "Failed to create user"}
    api.send_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_registration_returns_503_when_supervisor_notification_fails(api):
    api.send_email.side_effect = RuntimeError("mail unavailable")
    response = await api.client.post(f"{BASE}/register/{CODE_GUID}", json=REGISTER)
    assert response.status_code == 503
    api.put_user.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["register", "password_recover"])
@pytest.mark.parametrize("changes", [{"email": "invalid"}, {"password": "short"}, {"code": "invalid"}])
async def test_register_and_recover_validate_body_before_code_check(api, endpoint, changes):
    response = await api.client.post(f"{BASE}/{endpoint}/{CODE_GUID}", json={**REGISTER, **changes})
    assert response.status_code == 422
    api.check_auth_code.assert_not_awaited()
    api.put_user.assert_not_awaited()
    api.update_user.assert_not_awaited()


# -------------------- Одобрение регистрации --------------------


@pytest.mark.asyncio
async def test_admin_can_approve_user_and_send_notification(api):
    api.current.role = "admin"
    response = await api.client.post(f"{BASE}/approve/{GUID}", json={"role": "user"})
    assert response.status_code == 200
    assert response.json() == {"status_message": "approved", "data": {}}
    api.get_user.assert_awaited_once_with(api.db, GUID)
    api.update_user.assert_awaited_once_with(api.db, GUID, UpdateUser(role="user"))
    api.send_email.assert_awaited_once()
    assert api.send_email.await_args.args[0] == EMAIL


@pytest.mark.asyncio
async def test_non_admin_cannot_approve_user(api):
    response = await api.client.post(f"{BASE}/approve/{GUID}", json={"role": "user"})
    assert response.status_code == 403
    api.get_user.assert_not_awaited()
    api.update_user.assert_not_awaited()
    api.send_email.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage, kind, http_status, detail", [
    ("get_user", "missing", 409, "User is not exists"),
    ("get_user", "integrity", 400, "Failed to confirm user"),
    ("update_user", "missing", 404, "User not found"),
    ("update_user", "integrity", 400, "Failed to update user"),
])
async def test_approval_errors_do_not_send_success_notification(api, stage, kind, http_status, detail):
    api.current.role = "admin"
    operation = getattr(api, stage)
    if kind == "integrity":
        operation.side_effect = integrity_error()
    else:
        operation.return_value = None if stage == "get_user" else "not found"
    response = await api.client.post(f"{BASE}/approve/{GUID}", json={"role": "user"})
    assert response.status_code == http_status
    assert response.json() == {"detail": detail}
    api.send_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_approval_returns_503_when_notification_fails(api):
    api.current.role = "admin"
    api.send_email.side_effect = RuntimeError("mail unavailable")
    response = await api.client.post(f"{BASE}/approve/{GUID}", json={"role": "user"})
    assert response.status_code == 503
    api.update_user.assert_awaited_once()


@pytest.mark.asyncio
async def test_approval_rejects_invalid_role_without_crud(api):
    api.current.role = "admin"
    response = await api.client.post(f"{BASE}/approve/{GUID}", json={"role": "unknown"})
    assert response.status_code == 422
    api.get_user.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method, path, body", [
    ("POST", "", {}), ("GET", f"/{GUID}", None),
    ("DELETE", f"/{GUID}", None), ("PATCH", f"/{GUID}", {}),
    ("POST", "/password_change", CHANGE), ("POST", f"/approve/{GUID}", {"role": "user"}),
])
async def test_protected_user_routes_require_bearer_token(api, method, path, body):
    api.app.dependency_overrides.pop(router.get_current_user)
    response = await api.client.request(method, BASE + path, json=body)
    assert response.status_code == 401
    for operation in (api.get_user, api.put_user, api.update_user, api.delete_user):
        operation.assert_not_awaited()


# -------------------- Регрессии: известные риски безопасности --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_user_response_never_exposes_password_hash(api, user, method):
    api.current.role = "admin"
    if method == "GET":
        response = await api.client.get(f"{BASE}/{GUID}")
        assert response.status_code == 200
    else:
        response = await api.client.post(BASE, json=user.model_dump(mode="json"))
        assert response.status_code == 201
    assert "password" not in response.json()["data"]
    assert user.password not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["register", "password_recover"])
async def test_unknown_code_status_is_rejected_without_consuming_code_or_changing_user(api, endpoint):
    api.check_auth_code.return_value = "unexpected"
    response = await api.client.post(f"{BASE}/{endpoint}/{CODE_GUID}", json=REGISTER)
    api.delete_auth_code.assert_not_awaited()
    api.put_user.assert_not_awaited()
    api.update_user.assert_not_awaited()
    assert response.status_code >= 400


@pytest.mark.asyncio
async def test_admin_create_user_hashes_password_before_persisting(api, user):
    api.current.role = "admin"
    plaintext = "PlainPassword123"
    response = await api.client.post(BASE, json={
        **user.model_dump(mode="json"), "password": plaintext,
    })
    assert response.status_code == 201
    api.hash_password.assert_called_once_with(plaintext)
    api.put_user.assert_awaited_once()
    assert api.put_user.await_args.args[1].password == "new-password-hash"
