"""Индексация версий общедоступных документов и поиск pgvector через SQLAlchemy Core."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import urllib.request
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection

from nimbus.config import active_variant, get_config
from nimbus.agent.runtime import network_json
from nimbus.storage.db import connect, database_url
from nimbus.storage.models import knowledge_chunks, knowledge_documents

ROOT = Path(__file__).resolve().parents[2]


def model_name() -> str:
    if os.getenv("EMBEDDING_MODE") == "hash":
        return "hash-test-v1"
    return os.environ["EMBEDDING_MODEL"]


def variant_name() -> str:
    return active_variant()


def lexical_weight() -> float:
    return float(get_config().retrieval.lexical_weight)


def tokens(value: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", value.lower(), re.UNICODE))


def embed(text: str) -> list[float]:
    if os.getenv("EMBEDDING_MODE") == "hash":
        # Только для тестов. Реальная оценка должна использовать EMBEDDING_MODEL.
        values = [0.0] * 256
        for token in re.findall(r"[^\W_]+", text.lower(), re.UNICODE):
            digest = hashlib.sha256(token.encode()).digest()
            values[int.from_bytes(digest[:2], "big") % len(values)] += 1.0
        norm = math.sqrt(sum(x * x for x in values)) or 1.0
        return [x / norm for x in values]
    base = os.environ["EMBEDDING_API_BASE"].rstrip("/")
    payload = json.dumps({"model": model_name(), "input": text}).encode()
    headers = {"Content-Type": "application/json"}
    if os.getenv("EMBEDDING_API_KEY"):
        headers["Authorization"] = f"Bearer {os.environ['EMBEDDING_API_KEY']}"
    request = urllib.request.Request(f"{base}/embeddings", data=payload, headers=headers)
    from nimbus.agent.usage import metered
    with metered("embedding", model_name()) as measured:
        response = network_json(request)
        measured["usage"] = response.get("usage")
        vector = response["data"][0]["embedding"]
    if not vector or len(vector) > 2000 or not all(math.isfinite(x) for x in vector):
        raise ValueError("Invalid embedding response")
    return vector


def chunks(text: str, size: int = 700, overlap: int = 100):
    if size <= overlap or overlap < 0:
        raise ValueError("size must exceed overlap")
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            split = text.rfind(" ", start + size // 2, end)
            if split > start:
                end = split + 1
        yield start, end, text[start:end]
        if end == len(text):
            break
        start = end - overlap


def index_documents(conn: Connection, documents: list[dict], replace_corpus: bool = False) -> dict:
    """Индексирует актуальные общедоступные документы. Вызывающий код подтверждает или отменяет транзакцию."""
    active = [d for d in documents if d["scope"] == "public" and d["status"] == "current"]
    selected: dict[str, dict] = {}
    for doc in active:
        key = doc["document_id"]
        if key not in selected or doc["version"] > selected[key]["version"]:
            selected[key] = doc
    model = model_name()
    cfg = get_config()
    indexed = 0
    for doc in selected.values():
        doc_id, version = doc["document_id"], doc["version"]
        content_hash = hashlib.sha256(doc["text"].encode()).hexdigest()
        existing = conn.execute(
            select(knowledge_documents.c.content_hash).where(
                knowledge_documents.c.document_id == doc_id, knowledge_documents.c.version == version)
        ).first()
        if existing and existing.content_hash != content_hash:
            raise ValueError(f"Document {doc_id} v{version} changed without version bump")
        conn.execute(
            pg_insert(knowledge_documents)
            .values(document_id=doc_id, version=version, title=doc["title"], source_kind=doc["source_kind"],
                    scope="public", status="current", text=doc["text"], content_hash=content_hash)
            .on_conflict_do_update(index_elements=["document_id", "version"], set_={"text": doc["text"]})
        )
        for chunk_id, (start, end, piece) in enumerate(
            chunks(doc["text"], int(cfg.retrieval.chunk_size), int(cfg.retrieval.chunk_overlap))
        ):
            found = conn.execute(
                select(sa.literal(1)).select_from(knowledge_chunks).where(
                    knowledge_chunks.c.document_id == doc_id, knowledge_chunks.c.version == version,
                    knowledge_chunks.c.chunk_id == chunk_id, knowledge_chunks.c.embedding_model == model)
            ).first()
            if found:
                continue
            conn.execute(
                pg_insert(knowledge_chunks)
                .values(document_id=doc_id, version=version, chunk_id=chunk_id, embedding_model=model,
                        start_offset=start, end_offset=end, text=piece, embedding=embed(piece))
                .on_conflict_do_nothing()
            )
            indexed += 1
        newer = conn.execute(
            select(func.max(knowledge_documents.c.version)).where(
                knowledge_documents.c.document_id == doc_id, knowledge_documents.c.active.is_(True))
        ).scalar()
        if newer is None or version >= newer:
            conn.execute(
                update(knowledge_documents)
                .where(knowledge_documents.c.document_id == doc_id)
                .values(active=(knowledge_documents.c.version == version))
            )
    if replace_corpus:
        conn.execute(
            update(knowledge_documents)
            .where(~knowledge_documents.c.document_id.in_(list(selected)))
            .values(active=False)
        )
    return {"documents": len(selected), "new_chunks": indexed, "model": model}


def search(conn: Connection, query: str, limit: int = 5) -> list[dict]:
    if not query.strip() or not 1 <= limit <= 20:
        raise ValueError("query must be nonempty and limit must be 1..20")
    vector = embed(query)
    distance = knowledge_chunks.c.embedding.cosine_distance(vector).label("distance")
    cfg = get_config()
    candidate_limit = min(int(cfg.retrieval.candidate_max),
                          max(limit * int(cfg.retrieval.candidate_multiplier), int(cfg.retrieval.candidate_min)))
    note = re.search(r"\bNOTE-\d+\b", query, re.IGNORECASE)
    exact_note = knowledge_chunks.c.text.ilike(f"%{note.group()}%") if note else sa.false()
    rows = conn.execute(
        select(
            knowledge_documents.c.document_id, knowledge_documents.c.version, knowledge_documents.c.title,
            knowledge_documents.c.source_kind, knowledge_chunks.c.chunk_id, knowledge_chunks.c.start_offset,
            knowledge_chunks.c.end_offset, knowledge_chunks.c.text, distance,
        )
        .select_from(knowledge_chunks.join(
            knowledge_documents,
            sa.and_(knowledge_chunks.c.document_id == knowledge_documents.c.document_id,
                    knowledge_chunks.c.version == knowledge_documents.c.version)))
        .where(knowledge_documents.c.active.is_(True), knowledge_documents.c.scope == "public",
               knowledge_documents.c.status == "current", knowledge_chunks.c.embedding_model == model_name())
        .order_by(*([exact_note.desc()] if note else []), distance,
                  knowledge_documents.c.document_id, knowledge_chunks.c.chunk_id)
        .limit(candidate_limit)
    ).mappings().all()
    query_tokens = tokens(query)
    weight = lexical_weight()
    ranked = []
    for row in rows:
        item = dict(row)
        overlap = len(query_tokens & tokens(item["title"] + " " + item["text"])) / (len(query_tokens) or 1)
        item["rank_score"] = item["distance"] - weight * overlap
        if note and note.group().lower() in item["text"].lower():
            item["rank_score"] -= 3
        ranked.append(item)
    ranked.sort(key=lambda item: (item["rank_score"], item["document_id"], item["chunk_id"]))
    return ranked[:limit]


def index_file(path: Path = ROOT / "data" / "knowledge.jsonl") -> dict:
    docs = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    with connect(database_url()) as conn:
        result = index_documents(conn, docs, replace_corpus=True)
        conn.commit()
        return result


if __name__ == "__main__":
    print(json.dumps(index_file(), ensure_ascii=False))
