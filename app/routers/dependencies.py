import secrets
import jwt
from fastapi import Depends, HTTPException, status, Header
from fastapi.security import OAuth2PasswordBearer
from pwdlib import PasswordHash
from sqlalchemy.ext.asyncio import AsyncSession
from app.settings import settings
from app.backend.database.models import UserDatabase
from app.backend.database.settings import get_db
from app.schemas.user import User

password_hash = PasswordHash.recommended()
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/users/login")


def hash_password(password: str) -> str:
    """Хеширует пароль с помощью рекомендованной конфигурации pwdlib."""
    return password_hash.hash(password)


async def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> User | None:
    """
    Проверяет Bearer-токен и загружает пользователя по GUID из поля sub.
    Возвращает HTTP 401 при недействительном токене, отсутствии пользователя или роли guest.
    """
    credentials_error = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid token",
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=["HS256"],
            options={
                "require": ["sub", "exp"]
            }
        )
    except jwt.InvalidTokenError:
        raise credentials_error

    subject = payload.get("sub")

    if not isinstance(subject, str) or not subject.strip():
        raise credentials_error

    user = await db.get(UserDatabase, subject)

    if user is None or user.role == "guest":
        raise credentials_error

    return User.model_validate(user)


async def require_admin(user: UserDatabase = Depends(get_current_user)) -> UserDatabase:
    """Возвращает текущего пользователя с ролью admin, иначе возбуждает HTTPException со статусом 403."""
    if user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin only")
    return user


async def require_token(token: str = Header()):
    if not secrets.compare_digest(
        settings.system_token.encode("utf-8"),
        token.encode("utf-8")
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token"
        )
