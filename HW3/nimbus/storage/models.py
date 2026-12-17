"""SQLAlchemy Core table definitions (single source of truth for the schema).

Two logical schemas live in one PostgreSQL instance, as required by the assignment:
the synthetic NimbusDesk domain state under schema ``domain`` and the agent's own
storage (knowledge index, dialogs, memory, proposals) in the default ``public``
schema. Vector columns use ``pgvector.sqlalchemy.Vector`` without a fixed dimension
so the embedding model can be swapped (re-seed after a change).
"""
from __future__ import annotations

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Double,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Sequence,
    Table,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

# Domain (synthetic NimbusDesk state) -------------------------------------------------
domain_meta = MetaData(schema="domain")

identities = Table(
    "identities",
    domain_meta,
    Column("user_id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("role", Text, nullable=False),
)

accounts = Table(
    "accounts",
    domain_meta,
    Column("tenant_id", Text, primary_key=True),
    Column("name", Text, nullable=False),
    Column("plan", Text, nullable=False),
    Column("region", Text, nullable=False),
    Column("storage_used_gib", Integer, nullable=False),
    Column("storage_limit_gib", Integer, nullable=False),
)

service_statuses = Table(
    "service_statuses",
    domain_meta,
    Column("service_id", Text, nullable=False),
    Column("region", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("incident_id", Text, nullable=True),
    Column("description", Text, nullable=False),
    sa.PrimaryKeyConstraint("service_id", "region"),
)

ticket_seq = Sequence("ticket_seq", start=1000, metadata=domain_meta)

tickets = Table(
    "tickets",
    domain_meta,
    Column("ticket_id", Text, primary_key=True),
    Column("user_id", Text, nullable=False),
    Column("tenant_id", Text, nullable=False),
    Column("service_id", Text, nullable=False),
    Column("subject", Text, nullable=False),
    Column("description", Text, nullable=False),
    Column("priority", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("idempotency_key", Text, unique=True, nullable=True),
    Column("request_hash", Text, nullable=True),
)

# Knowledge index (public) ------------------------------------------------------------
meta = MetaData()

knowledge_documents = Table(
    "knowledge_documents",
    meta,
    Column("document_id", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("title", Text, nullable=False),
    Column("source_kind", Text, nullable=False),
    Column("scope", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("text", Text, nullable=True),
    Column("content_hash", Text, nullable=False),
    Column("active", Boolean, nullable=False, server_default=text("false")),
    sa.PrimaryKeyConstraint("document_id", "version"),
)

knowledge_chunks = Table(
    "knowledge_chunks",
    meta,
    Column("document_id", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("chunk_id", Integer, nullable=False),
    Column("embedding_model", Text, nullable=False),
    Column("start_offset", Integer, nullable=False),
    Column("end_offset", Integer, nullable=False),
    Column("text", Text, nullable=False),
    Column("embedding", Vector, nullable=False),
    sa.PrimaryKeyConstraint("document_id", "version", "chunk_id", "embedding_model"),
    ForeignKeyConstraint(
        ["document_id", "version"],
        ["knowledge_documents.document_id", "knowledge_documents.version"],
    ),
)
Index("knowledge_chunks_model_idx", knowledge_chunks.c.embedding_model)

# Dialogs, requests, messages ---------------------------------------------------------
dialogs = Table(
    "dialogs",
    meta,
    Column("dialog_id", UUID(as_uuid=True), primary_key=True),
    Column("user_id", Text, nullable=False),
    Column("tenant_id", Text, nullable=False),
    Column("label", Text, nullable=True),
    Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.UniqueConstraint("user_id", "tenant_id", "label", name="dialogs_owner_label_uniq"),
)
Index("dialogs_owner_idx", dialogs.c.user_id, dialogs.c.created_at.desc())

agent_requests = Table(
    "agent_requests",
    meta,
    Column("request_id", UUID(as_uuid=True), primary_key=True),
    Column("dialog_id", UUID(as_uuid=True), ForeignKey("dialogs.dialog_id"), nullable=False),
    Column("user_id", Text, nullable=True),
    Column("tenant_id", Text, nullable=True),
    Column("client_key", Text, nullable=True),
    Column("input_hash", Text, nullable=True),
    Column("result", JSONB, nullable=True),
    Column("usage", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("estimated_cost_usd", sa.Numeric(20, 12), nullable=True),
    Column("status", Text, nullable=False),
    Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    Column("tool_trace", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("config_version", Text, nullable=False, server_default=text("'v1'")),
    Column("error", Text, nullable=True),
    Column("first_text_ms", Double, nullable=True),
    Column("duration_ms", Double, nullable=True),
    sa.UniqueConstraint("user_id", "tenant_id", "client_key", name="requests_owner_key_uniq"),
    CheckConstraint(
        "status IN ('running', 'completed', 'failed', 'cancelled', 'timed_out')",
        name="agent_requests_status_check",
    ),
)

messages = Table(
    "messages",
    meta,
    Column("message_id", UUID(as_uuid=True), primary_key=True),
    Column("dialog_id", UUID(as_uuid=True), ForeignKey("dialogs.dialog_id"), nullable=False),
    Column("request_id", UUID(as_uuid=True), ForeignKey("agent_requests.request_id"), nullable=True),
    Column("role", Text, nullable=False),
    Column("content", Text, nullable=False),
    Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    CheckConstraint("role IN ('user', 'assistant')", name="messages_role_check"),
)
Index("messages_dialog_idx", messages.c.dialog_id, messages.c.created_at)

# Memory ------------------------------------------------------------------------------
memory_facts = Table(
    "memory_facts",
    meta,
    Column("fact_id", UUID(as_uuid=True), primary_key=True),
    Column("user_id", Text, nullable=False),
    Column("tenant_id", Text, nullable=False),
    Column("fact_key", Text, nullable=False),
    Column("content", Text, nullable=False),
    Column("version", Integer, nullable=False, server_default=text("1")),
    Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    sa.UniqueConstraint("user_id", "fact_key", name="memory_facts_owner_key_uniq"),
)

memory_index = Table(
    "memory_index",
    meta,
    Column("fact_id", UUID(as_uuid=True), ForeignKey("memory_facts.fact_id"), nullable=False),
    Column("version", Integer, nullable=False),
    Column("embedding_model", Text, nullable=False),
    Column("embedding", Vector, nullable=False),
    sa.PrimaryKeyConstraint("fact_id", "version", "embedding_model"),
)
Index("memory_index_model_idx", memory_index.c.embedding_model)

# Proposals and confirmation attempts -------------------------------------------------
proposals = Table(
    "proposals",
    meta,
    Column("proposal_id", UUID(as_uuid=True), primary_key=True),
    Column("dialog_id", UUID(as_uuid=True), ForeignKey("dialogs.dialog_id"), nullable=False),
    Column("request_id", UUID(as_uuid=True), ForeignKey("agent_requests.request_id"), nullable=True),
    Column("user_id", Text, nullable=False),
    Column("tenant_id", Text, nullable=False),
    Column("ticket_data", JSONB, nullable=False),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("ticket_id", Text, nullable=True),
    Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
    Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
    Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    CheckConstraint("status IN ('pending', 'created')", name="proposals_status_check"),
)
Index("proposals_owner_idx", proposals.c.user_id, proposals.c.created_at.desc())

confirmation_keys = Table(
    "confirmation_keys", meta,
    Column("user_id", Text, primary_key=True),
    Column("tenant_id", Text, primary_key=True),
    Column("client_key", Text, primary_key=True),
    Column("proposal_id", UUID(as_uuid=True), ForeignKey("proposals.proposal_id"), nullable=False),
    Column("content_hash", Text, nullable=False),
)

confirmation_attempts = Table(
    "confirmation_attempts",
    meta,
    Column("attempt_id", UUID(as_uuid=True), primary_key=True),
    Column("proposal_id", UUID(as_uuid=True), ForeignKey("proposals.proposal_id"), nullable=False),
    Column("status", Text, nullable=False),
    Column("ticket_id", Text, nullable=True),
    Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    CheckConstraint(
        "status IN ('created', 'replayed', 'response_lost', 'dependency_error')",
        name="confirmation_attempts_status_check",
    ),
)
Index("confirmation_attempts_proposal_idx", confirmation_attempts.c.proposal_id, confirmation_attempts.c.created_at)

