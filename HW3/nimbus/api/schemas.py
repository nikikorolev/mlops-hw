"""Общие схемы запросов и ответов Pydantic для предметного API и API агента."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ServiceId = Literal["upload", "auth", "search"]
Priority = Literal["P1", "P2", "P3"]


# Предметный API: обращения.
class TicketCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_id: ServiceId
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    priority: Priority


class TicketCreated(BaseModel):
    ticket_id: str


class TicketOut(BaseModel):
    ticket_id: str
    user_id: str
    tenant_id: str
    service_id: str
    subject: str
    description: str
    priority: str
    status: str


class AccountOut(BaseModel):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: int
    storage_limit_gib: int


class ServiceStatusOut(BaseModel):
    service_id: str
    region: str
    status: str
    incident_id: str | None = None
    description: str


# API агента: диалоги и сообщения.
class DialogInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4000)


# API агента: память.
class MemoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1, max_length=2000)


class SearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=1000)
    limit: int = Field(default=5, ge=1, le=20)


# API агента: проекты обращений и подтверждение.
class ConfirmInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: bool


