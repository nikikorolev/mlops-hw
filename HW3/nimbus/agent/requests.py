"""Постоянные идентификаторы запросов. Ключи повторов не заменяют аутентификацию."""
import hashlib
import json

from sqlalchemy import select

from nimbus.storage.models import agent_requests


def input_hash(dialog_id, question):
    value = json.dumps([str(dialog_id), question], ensure_ascii=False)
    return hashlib.sha256(value.encode()).hexdigest()


def key_lock(user, key):
    return "request:" + json.dumps([user["tenant_id"], user["user_id"], key])


def replay(conn, user, dialog_id, question, key):
    if key is None:
        return None
    row = conn.execute(select(agent_requests).where(
        agent_requests.c.user_id == user["user_id"], agent_requests.c.tenant_id == user["tenant_id"],
        agent_requests.c.client_key == key)).mappings().first()
    if row is None:
        return None
    if row["input_hash"] != input_hash(dialog_id, question):
        return {"state": "conflict", "answer": "Idempotency key already used for another message"}
    if row["status"] == "running":
        return {"state": "conflict", "answer": "Request with this key is still running"}
    return {**row["result"], "trace": row["tool_trace"], "usage": row["usage"], "replayed": True}
