"""Engine/session helpers and schema DDL rendering for the storage layer."""
from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

import sqlalchemy as sa
from sqlalchemy import create_engine
from sqlalchemy.engine import Connection, Engine

from nimbus.storage.models import domain_meta, meta

_engine_cache: dict[str, Engine] = {}


def database_url(raw: str | None = None) -> str:
    """Normalise a libpq-style URL to the SQLAlchemy psycopg (v3) dialect."""
    url = raw if raw is not None else os.environ["DATABASE_URL"]
    for legacy in ("postgresql+psycopg://", "postgresql://", "postgres://"):
        if url.startswith(legacy):
            return "postgresql+psycopg://" + url[len(legacy):]
    return url


def engine(url: str | None = None, **kwargs) -> Engine:
    key = database_url(url)
    if key not in _engine_cache:
        _engine_cache[key] = create_engine(key, pool_pre_ping=True, **kwargs)
    return _engine_cache[key]


def dispose_all() -> None:
    """Dispose cached engines, closing pooled connections.

    Required before ``CREATE DATABASE ... TEMPLATE``: a pooled connection to the
    template database would otherwise make Postgres reject the clone.
    """
    for eng in list(_engine_cache.values()):
        eng.dispose()
    _engine_cache.clear()


@contextmanager
def connect(url: str | None = None) -> Iterator[Connection]:
    with engine(url).connect() as conn:
        yield conn


def create_all(eng: Engine | None = None) -> None:
    """Idempotently create the extension, the domain schema and all tables."""
    eng = eng or engine()
    with eng.begin() as conn:
        conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.execute(sa.text("CREATE SCHEMA IF NOT EXISTS domain"))
    domain_meta.create_all(eng, checkfirst=True)
    meta.create_all(eng, checkfirst=True)


