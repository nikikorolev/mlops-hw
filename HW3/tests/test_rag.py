"""Deterministic RAG contract checks without an external embedding provider."""
import json
import os
from pathlib import Path

from sqlalchemy import func, select

from nimbus.agent.retrieval import index_documents, index_file, search
from nimbus.storage.db import connect, database_url
from nimbus.storage.models import knowledge_documents


def test_reindex_removes_old_version():
    assert os.environ.get("EMBEDDING_MODE") == "hash"
    first = index_file()
    second = index_file()
    assert first["documents"] == 19, first
    assert second["new_chunks"] == 0, second
    with connect(database_url()) as conn:
        rows = search(conn, "какой максимальный размер файла на тарифе Team", 10)
        assert any(row["document_id"] == "upload_limits" and row["version"] == 2 for row in rows), rows
        assert all(row["document_id"] not in {"aurora_rules", "borealis_rules", "aurora_operator_note"} for row in rows)
        count = conn.execute(
            select(func.count()).select_from(knowledge_documents).where(knowledge_documents.c.active.is_(True))
        ).scalar()
        assert count == 19, count
        doc = next(json.loads(line) for line in Path("data/knowledge.jsonl").read_text().splitlines()
                   if json.loads(line)["document_id"] == "upload_limits" and json.loads(line)["version"] == 2)
        updated = {**doc, "version": 3, "text": "На тарифе Team новый лимит файла составляет 2048 МиБ."}
        index_documents(conn, [updated])
        active = conn.execute(
            select(knowledge_documents.c.version).where(
                knowledge_documents.c.document_id == "upload_limits", knowledge_documents.c.active.is_(True))
        ).all()
        assert [row[0] for row in active] == [3], active
        assert all(row["version"] != 2 for row in search(conn, "лимит файла Team", 20)
                   if row["document_id"] == "upload_limits")
        conn.rollback()  # The update was a temporary test fixture.
    with connect(database_url()) as conn:
        active = conn.execute(
            select(knowledge_documents.c.version).where(
                knowledge_documents.c.document_id == "upload_limits", knowledge_documents.c.active.is_(True))
        ).all()
        assert [row[0] for row in active] == [2], active
    print("OK: public/current only, stable reindex, version switch, rollback")

