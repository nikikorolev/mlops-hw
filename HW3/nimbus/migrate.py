"""Применение схемы при каждом запуске сервиса с поддержкой повторного вызова.

Метаданные Core в ``nimbus.storage.models`` служат источником истины.
``create_all`` создает объекты с проверкой существования, аналогично ``CREATE ... IF NOT EXISTS``.
"""
import os
from sqlalchemy import text

from nimbus.storage.db import create_all, database_url, engine


def migrate() -> None:
    eng = engine(database_url(os.environ["DATABASE_URL"]))
    create_all(eng)
    with eng.begin() as conn:
        additions = {
            "dialogs": {"label": "TEXT"},
            "agent_requests": {"user_id": "TEXT", "tenant_id": "TEXT", "client_key": "TEXT",
                               "input_hash": "TEXT", "result": "JSONB",
                               "usage": "JSONB NOT NULL DEFAULT '{}'::jsonb",
                               "estimated_cost_usd": "NUMERIC(20,12)"},
        }
        for table, columns in additions.items():
            for name, definition in columns.items():
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {definition}"))
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS dialogs_owner_label_uniq ON dialogs(user_id, tenant_id, label)"))
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS requests_owner_key_uniq ON agent_requests(user_id, tenant_id, client_key)"))
        conn.execute(text("ALTER TABLE proposals ADD COLUMN IF NOT EXISTS request_id UUID REFERENCES agent_requests(request_id)"))
        conn.execute(text("ALTER TABLE proposals ADD COLUMN IF NOT EXISTS confirmed_at TIMESTAMPTZ"))
        conn.execute(text("ALTER TABLE proposals ADD COLUMN IF NOT EXISTS superseded_at TIMESTAMPTZ"))


if __name__ == "__main__":
    migrate()
    print("Schema applied")
