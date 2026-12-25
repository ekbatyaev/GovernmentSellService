"""Тесты app/routers/dependencies.py.

Запуск из корня проекта:
    python -m pytest -v tests/routers/test_dependencies.py

JWT, pwdlib и FastAPI настоящие. Запросы к БД заменены AsyncMock.
Регрессионные тесты в конце проверяют предлагаемую строгую политику JWT.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.routers import dependencies
from app.schemas.user import User


JWT_SECRET = "unit-test-jwt-secret-not-for-production-1234567890"
WRONG_SECRET = "another-unit-test-secret-not-for-production-123456"
SYSTEM_TOKEN = "unit-test-system-token"
GUID = "test-user-guid"


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    # Не используем production-токены или секреты из .env в тестах.
    monkeypatch.setattr(
        dependencies,
        "settings",
        SimpleNamespace(jwt_secret=JWT_SECRET, system_token=SYSTEM_TOKEN),
    )


@pytest.fixture
def db():
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = None
    return session


@pytest.fixture
def user():
    return User(
        guid=GUID,
        email="user@example.com",
        password="test-password-hash",
        role="user",
        created_at=datetime(2026, 8, 31, 10, 30),
    )


def make_token(*, claims=None, secret=JWT_SECRET, algorithm="HS256"):
    payload = {
        "sub": GUID,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
    }
    if claims:
        payload.update(claims)
    return jwt.encode(payload, secret, algorithm=algorithm)


def assert_credentials_error(error):
    assert error.status_code == 401
    assert error.detail == "Invalid token"
    assert error.headers == {"WWW-Authenticate": "Bearer"}


# -------------------- hash_password --------------------


@pytest.mark.parametrize("password", ["StrongPassword123!", "Пароль-123🔑"])
def test_hash_password_produces_verifiable_hash_without_plaintext(password):
    hashed = dependencies.hash_password(password)

    assert isinstance(hashed, str)
    assert hashed
    assert hashed != password
    assert dependencies.password_hash.verify(password, hashed) is True
    assert dependencies.password_hash.verify("wrong-password", hashed) is False


def test_hash_password_uses_random_salt_for_same_password():
    password = "StrongPassword123!"
    first = dependencies.hash_password(password)
    second = dependencies.hash_password(password)

    assert first != second
    assert dependencies.password_hash.verify(password, first)
    assert dependencies.password_hash.verify(password, second)


# -------------------- get_current_user --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "admin"])
async def test_get_current_user_accepts_valid_token_and_returns_user_schema(db, user, role):
    expected = user.model_copy(update={"role": role})
    # Имитируем ORM-объект, а не готовую Pydantic-модель.
    db.get.return_value = SimpleNamespace(**expected.model_dump())

    actual = await dependencies.get_current_user(token=make_token(), db=db)

    assert isinstance(actual, User)
    assert actual.model_dump() == expected.model_dump()
    db.get.assert_awaited_once_with(dependencies.UserDatabase, GUID)


@pytest.mark.asyncio
async def test_get_current_user_uses_subject_from_token_as_database_key(db, user):
    other_guid = "another-guid"
    db.get.return_value = SimpleNamespace(**user.model_copy(
        update={"guid": other_guid}
    ).model_dump())

    actual = await dependencies.get_current_user(
        token=make_token(claims={"sub": other_guid}), db=db
    )

    assert actual.guid == other_guid
    db.get.assert_awaited_once_with(dependencies.UserDatabase, other_guid)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "malformed", "empty", "wrong_signature", "expired",
    "future_nbf", "wrong_algorithm", "unsigned",
])
async def test_get_current_user_rejects_invalid_jwt_before_database_lookup(db, case):
    now = datetime.now(timezone.utc)
    tokens = {
        "malformed": lambda: "not-a-jwt",
        "empty": lambda: "",
        "wrong_signature": lambda: make_token(secret=WRONG_SECRET),
        "expired": lambda: make_token(claims={"exp": now - timedelta(minutes=10)}),
        "future_nbf": lambda: make_token(claims={"nbf": now + timedelta(minutes=10)}),
        "wrong_algorithm": lambda: make_token(algorithm="HS384"),
        "unsigned": lambda: make_token(secret="", algorithm="none"),
    }

    with pytest.raises(HTTPException) as caught:
        await dependencies.get_current_user(token=tokens[case](), db=db)

    assert_credentials_error(caught.value)
    db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_current_user_rejects_token_of_deleted_or_missing_user(db):
    db.get.return_value = None

    with pytest.raises(HTTPException) as caught:
        await dependencies.get_current_user(token=make_token(), db=db)

    assert_credentials_error(caught.value)
    db.get.assert_awaited_once_with(dependencies.UserDatabase, GUID)


@pytest.mark.asyncio
async def test_get_current_user_rejects_guest_even_with_valid_token(db, user):
    db.get.return_value = SimpleNamespace(**user.model_copy(
        update={"role": "guest"}
    ).model_dump())

    with pytest.raises(HTTPException) as caught:
        await dependencies.get_current_user(token=make_token(), db=db)

    assert_credentials_error(caught.value)
    db.get.assert_awaited_once_with(dependencies.UserDatabase, GUID)


@pytest.mark.asyncio
async def test_get_current_user_propagates_database_failure(db):
    db.get.side_effect = RuntimeError("database unavailable")

    with pytest.raises(RuntimeError, match="database unavailable"):
        await dependencies.get_current_user(token=make_token(), db=db)


# -------------------- require_admin --------------------


@pytest.mark.asyncio
async def test_require_admin_returns_original_admin_user(user):
    admin = user.model_copy(update={"role": "admin"})

    result = await dependencies.require_admin(user=admin)

    assert result is admin


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "guest"])
async def test_require_admin_rejects_non_admin_roles(user, role):
    current = user.model_copy(update={"role": role})

    with pytest.raises(HTTPException) as caught:
        await dependencies.require_admin(user=current)

    assert caught.value.status_code == 403
    assert caught.value.detail == "Admin only"


# -------------------- require_token --------------------


@pytest.mark.asyncio
async def test_require_token_accepts_exact_system_token():
    result = await dependencies.require_token(token=SYSTEM_TOKEN)

    assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [
    "", "wrong-token", SYSTEM_TOKEN.upper(), SYSTEM_TOKEN + " ",
    " " + SYSTEM_TOKEN, SYSTEM_TOKEN[:-1],
])
async def test_require_token_rejects_nonmatching_system_tokens(token):
    with pytest.raises(HTTPException) as caught:
        await dependencies.require_token(token=token)

    assert caught.value.status_code == 401
    assert caught.value.detail == "Invalid token"


# -------------------- HTTP-интеграция зависимостей --------------------


@pytest_asyncio.fixture
async def api(db):
    app = FastAPI()

    @app.get("/me")
    async def me(current=Depends(dependencies.get_current_user)):
        return {"guid": current.guid, "role": current.role}

    @app.get("/admin")
    async def admin(current=Depends(dependencies.require_admin)):
        return {"guid": current.guid, "role": current.role}

    @app.get("/system", dependencies=[Depends(dependencies.require_token)])
    async def system():
        return {"status": "ok"}

    async def get_db():
        yield db

    # Подменяем только БД, оставляя реальные зависимости авторизации.
    app.dependency_overrides[dependencies.get_db] = get_db

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/me", "/admin"])
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Basic abc"}])
async def test_http_protected_routes_reject_missing_bearer_credentials(api, db, path, headers):
    response = await api.get(path, headers=headers)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_http_me_accepts_valid_bearer_token(api, db, user):
    db.get.return_value = SimpleNamespace(**user.model_dump())
    response = await api.get("/me", headers={"Authorization": f"Bearer {make_token()}"})

    assert response.status_code == 200
    assert response.json() == {"guid": GUID, "role": "user"}


@pytest.mark.asyncio
async def test_http_me_returns_401_for_invalid_bearer_token(api, db):
    response = await api.get("/me", headers={"Authorization": "Bearer invalid-jwt"})

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid token"}
    assert response.headers["www-authenticate"] == "Bearer"
    db.get.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role, expected", [("admin", 200), ("user", 403), ("guest", 401)])
async def test_http_admin_route_enforces_authentication_then_role(api, db, user, role, expected):
    db.get.return_value = SimpleNamespace(**user.model_copy(update={"role": role}).model_dump())

    response = await api.get("/admin", headers={"Authorization": f"Bearer {make_token()}"})

    assert response.status_code == expected
    db.get.assert_awaited_once_with(dependencies.UserDatabase, GUID)
    if expected == 200:
        assert response.json() == {"guid": GUID, "role": "admin"}
    elif expected == 403:
        assert response.json() == {"detail": "Admin only"}
    else:
        assert response.json() == {"detail": "Invalid token"}


@pytest.mark.asyncio
async def test_http_system_route_accepts_token_header(api, db):
    response = await api.get("/system", headers={"token": SYSTEM_TOKEN})

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_http_system_route_rejects_wrong_token_header(api):
    response = await api.get("/system", headers={"token": "wrong-token"})

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid token"}


@pytest.mark.asyncio
async def test_http_system_route_requires_header(api):
    # Сейчас обязательный Header() без значения FastAPI отклоняет с HTTP 422.
    response = await api.get("/system")

    assert response.status_code == 422
    assert any(item["loc"] == ["header", "token"] for item in response.json()["detail"])


# -------------------- Регрессии: строгий контракт JWT --------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", [{}, {"sub": ""}, {"sub": "   "}, {"sub": None}])
async def test_get_current_user_rejects_missing_or_blank_subject_before_database_lookup(db, claims):
    payload = {"exp": datetime.now(timezone.utc) + timedelta(minutes=10), **claims}
    token = jwt.encode(payload, JWT_SECRET, algorithm="HS256")

    with pytest.raises(HTTPException) as caught:
        await dependencies.get_current_user(token=token, db=db)

    assert_credentials_error(caught.value)
    db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_current_user_rejects_token_without_expiration(db, user):
    # Проект выдаёт JWT с exp; предлагаем требовать его и при проверке.
    db.get.return_value = SimpleNamespace(**user.model_dump())
    token = jwt.encode({"sub": GUID}, JWT_SECRET, algorithm="HS256")

    with pytest.raises(HTTPException) as caught:
        await dependencies.get_current_user(token=token, db=db)

    assert_credentials_error(caught.value)
    db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_require_token_rejects_non_ascii_token_with_http_401():
    # compare_digest для str не поддерживает произвольные Unicode-символы.
    with pytest.raises(HTTPException) as caught:
        await dependencies.require_token(token="неверный-токен")

    assert caught.value.status_code == 401
    assert caught.value.detail == "Invalid token"


@pytest.mark.asyncio
async def test_http_system_route_returns_401_not_500_for_non_ascii_header(api):
    response = await api.get("/system", headers=[(b"token", b"\xe9")])

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid token"}
