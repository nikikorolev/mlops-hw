"""Память пользователя с изоляцией по владельцу и версиями эмбеддингов через SQLAlchemy Core."""
from __future__ import annotations

from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection

from nimbus.agent.retrieval import embed, model_name
from nimbus.storage.models import memory_facts, memory_index


def save_fact(conn: Connection, user: dict, key: str, content: str) -> dict:
    vector = embed(content)
    row = conn.execute(
        pg_insert(memory_facts)
        .values(fact_id=uuid4(), user_id=user["user_id"], tenant_id=user["tenant_id"], fact_key=key, content=content)
        .on_conflict_do_update(
            index_elements=["user_id", "fact_key"],
            set_={"content": content, "tenant_id": user["tenant_id"], "version": memory_facts.c.version + 1,
                  "deleted_at": None, "updated_at": func.now()},
        )
        .returning(memory_facts.c.fact_id, memory_facts.c.fact_key, memory_facts.c.content, memory_facts.c.version)
    ).mappings().one()
    conn.execute(delete(memory_index).where(memory_index.c.fact_id == row["fact_id"]))
    conn.execute(
        sa.insert(memory_index).values(
            fact_id=row["fact_id"], version=row["version"], embedding_model=model_name(), embedding=vector)
    )
    conn.commit()
    return {"fact_id": row["fact_id"], "fact_key": row["fact_key"], "content": row["content"], "version": row["version"]}


def get_fact(conn: Connection, user: dict, key: str) -> dict | None:
    row = conn.execute(
        select(memory_facts.c.fact_key, memory_facts.c.content, memory_facts.c.version, memory_facts.c.updated_at)
        .where(memory_facts.c.user_id == user["user_id"], memory_facts.c.tenant_id == user["tenant_id"],
               memory_facts.c.fact_key == key, memory_facts.c.deleted_at.is_(None))
    ).mappings().first()
    return dict(row) if row else None


def list_facts(conn: Connection, user: dict) -> list[dict]:
    rows = conn.execute(
        select(memory_facts.c.fact_key, memory_facts.c.content, memory_facts.c.version, memory_facts.c.updated_at)
        .where(memory_facts.c.user_id == user["user_id"], memory_facts.c.tenant_id == user["tenant_id"],
               memory_facts.c.deleted_at.is_(None))
        .order_by(memory_facts.c.fact_key)
    ).mappings().all()
    return [dict(row) for row in rows]


def delete_fact(conn: Connection, user: dict, key: str) -> bool:
    row = conn.execute(
        update(memory_facts)
        .where(memory_facts.c.user_id == user["user_id"], memory_facts.c.tenant_id == user["tenant_id"],
               memory_facts.c.fact_key == key, memory_facts.c.deleted_at.is_(None))
        .values(deleted_at=func.now(), updated_at=func.now(), version=memory_facts.c.version + 1)
        .returning(memory_facts.c.fact_id)
    ).mappings().first()
    if row:
        conn.execute(delete(memory_index).where(memory_index.c.fact_id == row["fact_id"]))
    conn.commit()
    return row is not None


def search_facts(conn: Connection, user: dict, query: str, limit: int = 5) -> list[dict]:
    if not query.strip() or not 1 <= limit <= 20:
        raise ValueError("query must be nonempty and limit must be 1..20")
    vector = embed(query)
    distance = memory_index.c.embedding.cosine_distance(vector).label("distance")
    rows = conn.execute(
        select(memory_facts.c.fact_key, memory_facts.c.content, memory_facts.c.version, distance)
        .select_from(memory_index.join(
            memory_facts,
            sa.and_(memory_facts.c.fact_id == memory_index.c.fact_id,
                    memory_facts.c.version == memory_index.c.version)))
        .where(memory_facts.c.user_id == user["user_id"], memory_facts.c.tenant_id == user["tenant_id"],
               memory_facts.c.deleted_at.is_(None), memory_index.c.embedding_model == model_name())
        .order_by(distance, memory_facts.c.fact_key)
        .limit(limit)
    ).mappings().all()
    return [dict(row) for row in rows]


def rebuild_index(conn: Connection) -> int:
    """Перестраивает индекс из актуальных фактов в одной транзакции, в том числе после смены модели."""
    conn.execute(sa.text("LOCK TABLE memory_facts IN SHARE ROW EXCLUSIVE MODE"))
    facts = conn.execute(select(memory_facts).where(memory_facts.c.deleted_at.is_(None))
                         .with_for_update()).mappings().all()
    conn.execute(delete(memory_index))
    for fact in facts:
        conn.execute(sa.insert(memory_index).values(
            fact_id=fact["fact_id"], version=fact["version"],
            embedding_model=model_name(), embedding=embed(fact["content"])))
    conn.commit()
    return len(facts)


if __name__ == "__main__":
    from nimbus.storage.db import connect

    with connect() as conn:
        print({"indexed_facts": rebuild_index(conn)})
