"""User-facing agent API: dialogs, SSE streaming, memory and proposal confirmation."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
from typing import Annotated
from urllib.error import URLError
from uuid import UUID, uuid4

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from nimbus.agent.engine import run
from nimbus.agent.requests import key_lock, replay
from nimbus.agent.memory import delete_fact, get_fact, list_facts, save_fact, search_facts
from nimbus.agent.tools import domain_request
from nimbus.api.deps import AuthHeader, ConnDep, UserDep
from nimbus.api.schemas import (
    ChatInput,
    DialogInput,
    ConfirmInput,
    MemoryInput,
    SearchInput,
)
from nimbus.storage.db import engine
from nimbus.storage.models import (
    confirmation_attempts,
    confirmation_keys,
    dialogs,
    messages,
    agent_requests,
    proposals,
)

app = FastAPI(title="NimbusDesk agent API")
ClientKey = Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=200)]


@app.get("/health")
def health(conn: ConnDep) -> dict:
    conn.execute(text("SELECT 1"))
    return {"status": "ok"}


# --- dialogs -------------------------------------------------------------------------
@app.post("/dialogs", status_code=201)
def create_dialog(user: UserDep, conn: ConnDep, body: DialogInput | None = None) -> dict:
    dialog_id = uuid4()
    if body is not None:
        value = conn.execute(pg_insert(dialogs).values(
            dialog_id=dialog_id, user_id=user["user_id"], tenant_id=user["tenant_id"], label=body.name
        ).on_conflict_do_update(index_elements=["user_id", "tenant_id", "label"],
                                set_={"label": body.name}).returning(dialogs.c.dialog_id)).scalar_one()
        conn.commit()
        return {"dialog_id": value, "name": body.name}
    conn.execute(insert(dialogs).values(dialog_id=dialog_id, user_id=user["user_id"], tenant_id=user["tenant_id"]))
    conn.commit()
    return {"dialog_id": dialog_id}


@app.get("/dialogs")
def get_dialogs(user: UserDep, conn: ConnDep) -> list[dict]:
    rows = conn.execute(
        select(dialogs.c.dialog_id, dialogs.c.created_at)
        .where(dialogs.c.user_id == user["user_id"], dialogs.c.tenant_id == user["tenant_id"])
        .order_by(dialogs.c.created_at.desc())
    ).mappings().all()
    return [dict(row) for row in rows]


@app.get("/dialogs/{dialog_id}")
def get_dialog(dialog_id: UUID, user: UserDep, conn: ConnDep) -> dict:
    row = conn.execute(
        select(dialogs.c.dialog_id, dialogs.c.created_at).where(
            dialogs.c.dialog_id == dialog_id, dialogs.c.user_id == user["user_id"],
            dialogs.c.tenant_id == user["tenant_id"])
    ).mappings().first()
    if row is None:
        raise HTTPException(404, "Dialog not found")
    msgs = conn.execute(
        select(messages.c.message_id, messages.c.request_id, messages.c.role, messages.c.content, messages.c.created_at)
        .where(messages.c.dialog_id == dialog_id)
        .order_by(messages.c.created_at, messages.c.role.desc(), messages.c.message_id)
    ).mappings().all()
    return {**dict(row), "messages": [dict(m) for m in msgs]}


# --- chat / stream -------------------------------------------------------------------
@app.post("/dialogs/{dialog_id}/chat")
def chat(dialog_id: UUID, body: ChatInput, authorization: AuthHeader, user: UserDep, conn: ConnDep,
         idempotency_key: ClientKey = None) -> dict:
    result = run(conn, user, authorization, dialog_id, body.text, client_key=idempotency_key)
    if result["state"] == "not_found":
        raise HTTPException(404, "Dialog not found")
    if result["state"] == "conflict":
        raise HTTPException(409, result.get("answer", "Dialog already has an active request"))
    return result


def encode_event(kind, data):
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def replay_response(result):
    if result["state"] == "conflict":
        raise HTTPException(409, result["answer"])

    def events():
        yield encode_event("start", {"request_id": result["request_id"], "replayed": True})
        if result["state"] == "completed":
            yield encode_event("text", {"delta": result.get("answer", "")})
            if result.get("proposal_id"):
                yield encode_event("proposal", {"proposal_id": result["proposal_id"], "ticket": result["ticket"]})
        yield encode_event("finish", {"request_id": result["request_id"], "state": result["state"],
                                     "reason": result.get("answer") if result["state"] != "completed" else None})
    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.post("/dialogs/{dialog_id}/stream")
async def stream_chat(
    dialog_id: UUID, body: ChatInput, request: Request,
    authorization: AuthHeader, user: UserDep, conn: ConnDep,
    idempotency_key: ClientKey = None,
):
    owned = conn.execute(
        select(dialogs.c.dialog_id).where(
            dialogs.c.dialog_id == dialog_id, dialogs.c.user_id == user["user_id"],
            dialogs.c.tenant_id == user["tenant_id"])
    ).first()
    if not owned:
        raise HTTPException(404, "Dialog not found")
    cached = replay(conn, user, dialog_id, body.text, idempotency_key)
    if cached is not None:
        return replay_response(cached)
    worker_conn = engine().connect()
    if idempotency_key is not None:
        locked = worker_conn.execute(text("SELECT pg_try_advisory_lock(hashtextextended(:k, 0))"),
                                     {"k": key_lock(user, idempotency_key)}).scalar_one()
        if not locked:
            worker_conn.close()
            raise HTTPException(409, "Request with this key is still running")
    available = worker_conn.execute(
        text("SELECT pg_try_advisory_lock(hashtextextended(:d, 0)) AS available"), {"d": str(dialog_id)}
    ).mappings().one()["available"]
    if not available:
        worker_conn.execute(text("SELECT pg_advisory_unlock_all()"))
        worker_conn.commit()
        worker_conn.close()
        raise HTTPException(409, "Dialog already has an active request")
    worker_conn.commit()
    cached = replay(worker_conn, user, dialog_id, body.text, idempotency_key)
    if cached is not None:
        worker_conn.execute(text("SELECT pg_advisory_unlock_all()"))
        worker_conn.commit()
        worker_conn.close()
        return replay_response(cached)

    request_id = uuid4()
    cancel = threading.Event()
    queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()

    def emit(kind: str, data: dict):
        loop.call_soon_threadsafe(queue.put_nowait, (kind, data))

    async def work():
        try:
            def execute():
                try:
                    return run(worker_conn, user, authorization, dialog_id, body.text,
                               request_id=request_id, emit=emit, cancel_event=cancel, stream_mode=True,
                               client_key=idempotency_key, key_lock_already_held=idempotency_key is not None,
                               lock_already_held=True)
                finally:
                    worker_conn.rollback()
                    worker_conn.execute(text("SELECT pg_advisory_unlock_all()"))
                    worker_conn.commit()
                    worker_conn.close()
            result = await asyncio.to_thread(execute)
        except Exception:  # noqa: BLE001 - surfaced as a terminal state to the client
            result = {"request_id": str(request_id), "state": "failed", "answer": "Внутренняя ошибка."}
        emit("done", result)

    def encode(kind: str, data: dict) -> str:
        return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"

    async def events():
        task = asyncio.create_task(work())
        try:
            yield encode("start", {"request_id": str(request_id)})
            while True:
                if await request.is_disconnected():
                    cancel.set()
                    break
                try:
                    kind, data = await asyncio.wait_for(queue.get(), timeout=0.2)
                except asyncio.TimeoutError:
                    continue
                if kind == "done":
                    if data.get("proposal_id"):
                        yield encode("proposal", {"proposal_id": data["proposal_id"], "ticket": data["ticket"]})
                    yield encode("finish", {"request_id": str(request_id), "state": data["state"],
                                           "reason": data.get("answer") if data["state"] != "completed" else None})
                    break
                yield encode(kind, data)
        finally:
            cancel.set()
            if task.done():
                await task

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/requests/{request_id}")
def get_request(request_id: UUID, user: UserDep, conn: ConnDep) -> dict:
    row = conn.execute(
        select(agent_requests.c.request_id, agent_requests.c.status, agent_requests.c.started_at,
               agent_requests.c.finished_at, agent_requests.c.first_text_ms, agent_requests.c.duration_ms,
               agent_requests.c.config_version, agent_requests.c.tool_trace, agent_requests.c.error)
        .add_columns(agent_requests.c.usage, agent_requests.c.estimated_cost_usd)
        .select_from(agent_requests.join(dialogs, dialogs.c.dialog_id == agent_requests.c.dialog_id))
        .where(agent_requests.c.request_id == request_id, dialogs.c.user_id == user["user_id"],
               dialogs.c.tenant_id == user["tenant_id"])
    ).mappings().first()
    if row is None:
        raise HTTPException(404, "Request not found")
    return dict(row)


# --- proposals / confirmation --------------------------------------------------------
def _record_attempt(conn, proposal_id: UUID, state: str, ticket_id: str | None = None) -> None:
    conn.execute(insert(confirmation_attempts).values(
        attempt_id=uuid4(), proposal_id=proposal_id, status=state, ticket_id=ticket_id))


@app.get("/proposals/{proposal_id}")
def get_proposal(proposal_id: UUID, user: UserDep, conn: ConnDep) -> dict:
    row = conn.execute(
        select(proposals.c.proposal_id, proposals.c.dialog_id, proposals.c.ticket_data, proposals.c.status,
               proposals.c.ticket_id, proposals.c.request_id, proposals.c.confirmed_at)
        .where(proposals.c.proposal_id == proposal_id, proposals.c.user_id == user["user_id"],
               proposals.c.tenant_id == user["tenant_id"])
    ).mappings().first()
    if row is None:
        raise HTTPException(404, "Proposal not found")
    return dict(row)


@app.get("/proposals/{proposal_id}/attempts")
def get_confirmation_attempts(proposal_id: UUID, user: UserDep, conn: ConnDep) -> list[dict]:
    owned = conn.execute(
        select(proposals.c.proposal_id).where(
            proposals.c.proposal_id == proposal_id, proposals.c.user_id == user["user_id"],
            proposals.c.tenant_id == user["tenant_id"])
    ).first()
    if not owned:
        raise HTTPException(404, "Proposal not found")
    rows = conn.execute(
        select(confirmation_attempts.c.attempt_id, confirmation_attempts.c.status,
               confirmation_attempts.c.ticket_id, confirmation_attempts.c.created_at, proposals.c.request_id)
        .join(proposals, proposals.c.proposal_id == confirmation_attempts.c.proposal_id)
        .where(confirmation_attempts.c.proposal_id == proposal_id)
        .order_by(confirmation_attempts.c.created_at, confirmation_attempts.c.attempt_id)
    ).mappings().all()
    return [dict(row) for row in rows]


@app.post("/proposals/{proposal_id}/confirm")
def confirm_proposal(
    proposal_id: UUID, body: ConfirmInput, authorization: AuthHeader, user: UserDep, conn: ConnDep,
    x_fault_after_write: Annotated[str | None, Header(include_in_schema=False)] = None,
    idempotency_key: ClientKey = None,
) -> dict:
    if body.confirm is not True:
        raise HTTPException(400, "Explicit confirmation required")
    fault = x_fault_after_write == "1"
    if fault and os.getenv("ENABLE_TEST_FAULTS") != "1":
        raise HTTPException(400, "Fault injection disabled")
    row = conn.execute(
        select(proposals.c.proposal_id, proposals.c.ticket_data, proposals.c.status, proposals.c.ticket_id,
               proposals.c.superseded_at)
        .where(proposals.c.proposal_id == proposal_id, proposals.c.user_id == user["user_id"],
               proposals.c.tenant_id == user["tenant_id"])
        .with_for_update()
    ).mappings().first()
    if row is None:
        raise HTTPException(404, "Proposal not found")
    if row["superseded_at"] is not None:
        raise HTTPException(409, "Proposal was replaced; confirm the new proposal")
    if idempotency_key is not None:
        digest = hashlib.sha256(json.dumps([str(proposal_id), row["ticket_data"]], sort_keys=True).encode()).hexdigest()
        conn.execute(pg_insert(confirmation_keys).values(
            user_id=user["user_id"], tenant_id=user["tenant_id"], client_key=idempotency_key,
            proposal_id=proposal_id, content_hash=digest).on_conflict_do_nothing())
        bound = conn.execute(select(confirmation_keys.c.content_hash).where(
            confirmation_keys.c.user_id == user["user_id"], confirmation_keys.c.tenant_id == user["tenant_id"],
            confirmation_keys.c.client_key == idempotency_key)).scalar_one()
        if bound != digest:
            raise HTTPException(409, "Idempotency key already used for another confirmation")
    if row["status"] == "created":
        _record_attempt(conn, proposal_id, "replayed", row["ticket_id"])
        conn.commit()
        return {"ticket_id": row["ticket_id"], "proposal_id": str(proposal_id)}
    conn.execute(update(proposals).where(proposals.c.proposal_id == proposal_id)
                 .values(confirmed_at=func.coalesce(proposals.c.confirmed_at, func.now())))
    conn.commit()
    # Concurrent retries use the same immutable proposal and domain idempotency key.
    try:
        result = domain_request("POST", "/tickets", authorization, row["ticket_data"],
                                f"proposal:{proposal_id}", fault_after_write=fault)
    except URLError:
        result = {}
    if "ticket_id" not in result:
        conn.rollback()
        _record_attempt(conn, proposal_id, "response_lost" if fault else "dependency_error")
        conn.commit()
        raise HTTPException(503, "Ticket service unavailable; retry confirmation")
    conn.execute(update(proposals).where(proposals.c.proposal_id == proposal_id)
                 .values(status="created", ticket_id=result["ticket_id"]))
    _record_attempt(conn, proposal_id, "created", result["ticket_id"])
    conn.commit()
    return {"ticket_id": result["ticket_id"], "proposal_id": str(proposal_id)}


# --- memory --------------------------------------------------------------------------
@app.put("/memory/{key}")
def put_memory(key: str, body: MemoryInput, user: UserDep, conn: ConnDep) -> dict:
    if not 1 <= len(key) <= 100:
        raise HTTPException(422, "Memory key must be 1..100 characters")
    try:
        return save_fact(conn, user, key, body.content)
    except (URLError, KeyError, ValueError) as error:
        raise HTTPException(503, "Embedding service unavailable") from error


@app.get("/memory")
def get_memories(user: UserDep, conn: ConnDep) -> list[dict]:
    return list_facts(conn, user)


@app.post("/memory/search")
def search_memory(body: SearchInput, user: UserDep, conn: ConnDep) -> list[dict]:
    try:
        return search_facts(conn, user, body.query, body.limit)
    except (URLError, KeyError, ValueError) as error:
        raise HTTPException(503, "Embedding service unavailable") from error


@app.get("/memory/{key}")
def read_memory(key: str, user: UserDep, conn: ConnDep) -> dict:
    fact = get_fact(conn, user, key)
    if fact is None:
        raise HTTPException(404, "Fact not found")
    return fact


@app.delete("/memory/{key}", status_code=204)
def remove_memory(key: str, user: UserDep, conn: ConnDep) -> Response:
    if not delete_fact(conn, user, key):
        raise HTTPException(404, "Fact not found")
    return Response(status_code=204)
