"""Idempotently load the given synthetic domain state without deleting new tickets."""
from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy.dialects.postgresql import insert as pg_insert

from nimbus.storage.db import connect, database_url
from nimbus.storage.models import accounts, identities, service_statuses, tickets

ROOT = Path(__file__).resolve().parents[1]


def seed(path: Path = ROOT / "data" / "service_state.json") -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    with connect(database_url()) as conn:
        for row in data["identities"]:
            conn.execute(
                pg_insert(identities)
                .values(user_id=row["user_id"], tenant_id=row["tenant_id"], role=row["role"])
                .on_conflict_do_nothing(index_elements=["user_id"])
            )
        for row in data["accounts"]:
            conn.execute(
                pg_insert(accounts)
                .values(**{k: row[k] for k in ("tenant_id", "name", "plan", "region", "storage_used_gib", "storage_limit_gib")})
                .on_conflict_do_nothing(index_elements=["tenant_id"])
            )
        for row in data["service_statuses"]:
            conn.execute(
                pg_insert(service_statuses)
                .values(**{k: row[k] for k in ("service_id", "region", "status", "incident_id", "description")})
                .on_conflict_do_nothing(index_elements=["service_id", "region"])
            )
        for row in data["tickets"]:
            conn.execute(
                pg_insert(tickets)
                .values(**{k: row[k] for k in ("ticket_id", "user_id", "tenant_id", "service_id", "subject", "description", "priority", "status")})
                .on_conflict_do_nothing(index_elements=["ticket_id"])
            )
        conn.commit()


if __name__ == "__main__":
    seed()
