"""Общие зависимости FastAPI: соединение Core и доверенная идентификация по токену.

Доверенный серверный код определяет пользователя по Bearer-токену. Модель не задает
``user_id`` и ``tenant_id``. Значения токенов считываются из окружения.
"""
from __future__ import annotations

import hmac
import os
from typing import Annotated, Iterator

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.engine import Connection

from nimbus.storage.db import engine
from nimbus.storage.models import identities

# Четыре учебных пользователя. Токены берутся из переменных окружения TOKEN_<NAME>.
USERS: tuple[str, ...] = ("alice", "anton", "olga", "boris")


def get_conn() -> Iterator[Connection]:
    """Предоставляет соединение SQLAlchemy Core на время обработки одного запроса."""
    with engine().connect() as conn:
        yield conn


ConnDep = Annotated[Connection, Depends(get_conn)]


def _user_id_from_token(token: str) -> str | None:
    for name in USERS:
        expected = os.getenv(f"TOKEN_{name.upper()}")
        if expected and hmac.compare_digest(token, expected):
            return name
    return None


def get_identity(
    authorization: Annotated[str | None, Header()] = None,
    conn: ConnDep = None,  # type: ignore[assignment]
) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Bearer token required")
    token = authorization.removeprefix("Bearer ")
    user_id = _user_id_from_token(token)
    if user_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid token")
    row = conn.execute(
        select(identities).where(identities.c.user_id == user_id)
    ).mappings().first()
    if row is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unknown identity")
    return {"user_id": row["user_id"], "tenant_id": row["tenant_id"], "role": row["role"]}


UserDep = Annotated[dict, Depends(get_identity)]
AuthHeader = Annotated[str, Header()]
