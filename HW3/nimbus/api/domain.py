"""Предметный HTTP API NimbusDesk на SQLAlchemy Core, имитирующий внешнюю систему.

Читает выданные предметные данные и сохраняет новые обращения. Повтор записи после
потери ответа возвращает тот же ticket_id. Управляемый сбой включается отдельно
и используется только для контрактных проверок.
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import Annotated

from fastapi import FastAPI, Header, HTTPException, status
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from nimbus.api.deps import ConnDep, UserDep
from nimbus.api.schemas import (
    AccountOut,
    ServiceStatusOut,
    TicketCreate,
    TicketCreated,
    TicketOut,
)
from nimbus.storage.models import accounts, service_statuses, ticket_seq, tickets

app = FastAPI(title="NimbusDesk domain API")


@app.get("/health")
def health(conn: ConnDep) -> dict:
    conn.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/account", response_model=AccountOut)
def get_account(user: UserDep, conn: ConnDep) -> dict:
    row = conn.execute(
        select(accounts).where(accounts.c.tenant_id == user["tenant_id"])
    ).mappings().first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found")
    return dict(row)


@app.get("/service-status/{service_id}", response_model=ServiceStatusOut)
def get_service_status(service_id: str, user: UserDep, conn: ConnDep) -> dict:
    if service_id not in ("upload", "auth", "search"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown service_id")
    row = conn.execute(
        select(service_statuses)
        .join(accounts, accounts.c.region == service_statuses.c.region)
        .where(accounts.c.tenant_id == user["tenant_id"], service_statuses.c.service_id == service_id)
    ).mappings().first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Service status not found")
    return dict(row)


@app.get("/tickets/{ticket_id}", response_model=TicketOut)
def get_ticket(ticket_id: str, user: UserDep, conn: ConnDep) -> dict:
    row = conn.execute(
        select(
            tickets.c.ticket_id, tickets.c.user_id, tickets.c.tenant_id, tickets.c.service_id,
            tickets.c.subject, tickets.c.description, tickets.c.priority, tickets.c.status,
        ).where(
            tickets.c.ticket_id == ticket_id,
            tickets.c.user_id == user["user_id"],
            tickets.c.tenant_id == user["tenant_id"],
        )
    ).mappings().first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ticket not found")
    return dict(row)


@app.post("/tickets", status_code=status.HTTP_201_CREATED, response_model=TicketCreated)
def create_ticket(
    body: TicketCreate,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=200)],
    user: UserDep,
    conn: ConnDep,
    x_fault_after_write: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> dict:
    payload = body.model_dump()
    request_hash = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    inserted = conn.execute(
        pg_insert(tickets)
        .values(
            ticket_id=func.concat("T", ticket_seq.next_value()),
            user_id=user["user_id"],
            tenant_id=user["tenant_id"],
            service_id=body.service_id,
            subject=body.subject,
            description=body.description,
            priority=body.priority,
            status="open",
            idempotency_key=idempotency_key,
            request_hash=request_hash,
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(tickets.c.ticket_id)
    ).mappings().first()
    if inserted is not None:
        ticket_id = inserted["ticket_id"]
        conn.commit()
    else:
        existing = conn.execute(
            select(tickets.c.ticket_id, tickets.c.user_id, tickets.c.tenant_id, tickets.c.request_hash)
            .where(tickets.c.idempotency_key == idempotency_key)
        ).mappings().first()
        if existing is None or existing["user_id"] != user["user_id"] \
                or existing["tenant_id"] != user["tenant_id"] or existing["request_hash"] != request_hash:
            conn.rollback()
            raise HTTPException(status.HTTP_409_CONFLICT, "Idempotency key already used for another request")
        ticket_id = existing["ticket_id"]
        conn.commit()
    # Запись уже подтверждена. Затем имитируем потерю ответа, чтобы повтор вернул ту же запись.
    if x_fault_after_write == "1" and os.getenv("ENABLE_TEST_FAULTS") == "1":
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Simulated response loss after ticket commit")
    return {"ticket_id": ticket_id}
