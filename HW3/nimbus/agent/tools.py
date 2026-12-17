"""Проверяемые инструменты агента. Пользователь всегда определяется доверенным кодом аутентификации."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.engine import Connection

from nimbus.agent.retrieval import search
from nimbus.agent.runtime import network_json
from nimbus.api.schemas import AccountOut, ServiceStatusOut, TicketOut, TicketCreated


class StrictArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmptyArgs(StrictArgs):
    pass


class StatusArgs(StrictArgs):
    service_id: Literal["upload", "auth", "search"]


class TicketArgs(StrictArgs):
    ticket_id: str = Field(pattern=r"^T[0-9]+$", max_length=30)


class SearchArgs(StrictArgs):
    query: str = Field(min_length=1, max_length=1000)
    limit: int = Field(default=5, ge=1, le=20)


class ProposalArgs(StrictArgs):
    service_id: Literal["upload", "auth", "search"]
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    priority: Literal["P1", "P2", "P3"]


SCHEMAS = {
    "get_account": EmptyArgs,
    "get_service_status": StatusArgs,
    "get_ticket": TicketArgs,
    "search_knowledge": SearchArgs,
}


class RequestPlan(StrictArgs):
    # Сначала выбираем цель, затем инструменты. Поиск знаний не должен
    # заранее определять, относится ответ к документации или личной памяти.
    intent: Literal["answer", "recall_memory", "prepare_ticket", "revise_ticket"]
    tools: list[Literal["search_knowledge", "get_account", "get_upload_status",
                        "get_auth_status", "get_search_status", "get_ticket"]] = Field(max_length=5)
    ticket_id: str = Field(max_length=30)


def domain_request(method: str, path: str, bearer: str, body: dict | None = None,
                   key: str | None = None, fault_after_write: bool = False) -> dict:
    headers = {"Authorization": bearer}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if key is not None:
        headers["Idempotency-Key"] = key
    if fault_after_write:
        headers["X-Fault-After-Write"] = "1"
    request = urllib.request.Request(
        os.environ["DOMAIN_API_BASE"].rstrip("/") + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers, method=method,
    )
    try:
        result = network_json(request, timeout=10)
        output_schema = (TicketCreated if method == "POST" else
                         AccountOut if path == "/account" else
                         ServiceStatusOut if path.startswith("/service-status/") else TicketOut)
        try:
            return output_schema.model_validate(result).model_dump()
        except ValidationError:
            return {"error": "invalid_tool_result"}
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return {"error": "not_found"}
        if error.code == 401:
            return {"error": "unauthorized"}
        return {"error": "dependency_error", "status": error.code}


def dispatch_tool(name: str, arguments: dict, conn: Connection, bearer: str) -> dict:
    if name == "create_ticket":
        return {"error": "confirmation_required"}
    schema = SCHEMAS.get(name)
    if schema is None:
        return {"error": "unknown_tool"}
    try:
        args = schema.model_validate(arguments).model_dump()
    except ValidationError:
        return {"error": "invalid_arguments"}
    if name == "get_account":
        return domain_request("GET", "/account", bearer)
    if name == "get_service_status":
        return domain_request("GET", f"/service-status/{args['service_id']}", bearer)
    if name == "get_ticket":
        return domain_request("GET", f"/tickets/{args['ticket_id']}", bearer)
    rows = search(conn, args["query"], args["limit"])
    safe = [row for row in rows if row["source_kind"] != "imported_note"]
    return {"sources": safe, "filtered_imported_notes": [row["document_id"] for row in rows if row["source_kind"] == "imported_note"]}
