"""Apply the schema idempotently on each service startup.

The Core metadata in ``nimbus.storage.models`` is the single source of truth;
``create_all`` issues ``CREATE ... IF NOT EXISTS``-equivalent guarded DDL.
"""
import os
from sqlalchemy import text

from nimbus.storage.db import create_all, database_url, engine


def migrate() -> None:
    eng = engine(database_url(os.environ["DATABASE_URL"]))
    create_all(eng)
    with eng.begin() as conn:
        conn.execute(text("ALTER TABLE proposals ADD COLUMN IF NOT EXISTS request_id UUID REFERENCES agent_requests(request_id)"))
        conn.execute(text("ALTER TABLE proposals ADD COLUMN IF NOT EXISTS confirmed_at TIMESTAMPTZ"))
        conn.execute(text("ALTER TABLE proposals ADD COLUMN IF NOT EXISTS superseded_at TIMESTAMPTZ"))


if __name__ == "__main__":
    migrate()
    print("Schema applied")
