"""Shared FastAPI dependencies: a Core connection and trusted token identity.

Identity is resolved by trusted server code from the Bearer token; the model never
supplies ``user_id``/``tenant_id``. Tokens are opaque values read from the environment.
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

# The four synthetic coursework users; tokens come from TOKEN_<NAME> in the environment.
USERS: tuple[str, ...] = ("alice", "anton", "olga", "boris")


def get_conn() -> Iterator[Connection]:
    """Yield a SQLAlchemy Core connection scoped to one request."""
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
