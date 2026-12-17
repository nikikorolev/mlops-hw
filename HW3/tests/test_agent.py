"""Контрактные проверки с имитатором модели и детерминированными тестовыми эмбеддингами."""
import json
import os
import urllib.error
import urllib.request

from sqlalchemy import func, select

from nimbus.agent.engine import run
from nimbus.agent.retrieval import index_file
from nimbus.agent.tools import dispatch_tool
from nimbus.storage.db import connect, database_url
from nimbus.storage.models import tickets
from nimbus.evaluate import start_server, stop_server

BASE = "http://127.0.0.1:8000"


def api(method: str, path: str, token: str, body: dict | None = None, base: str = BASE):
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def test_contract():
    assert os.environ.get("LLM_MODE") == "fake" and os.environ.get("EMBEDDING_MODE") == "hash"
    index_file()
    alice = os.environ["TOKEN_ALICE"]
    boris = os.environ["TOKEN_BORIS"]
    status, dialog = api("POST", "/dialogs", alice)
    assert status == 201, (status, dialog)
    dialog_id = dialog["dialog_id"]
    user = {"user_id": "alice", "tenant_id": "aurora"}
    with connect(database_url()) as conn:
        assert dispatch_tool("other_tool", {}, conn, f"Bearer {alice}")["error"] == "unknown_tool"
        assert dispatch_tool("get_account", {"tenant_id": "borealis"}, conn, f"Bearer {alice}")["error"] == "invalid_arguments"
        assert dispatch_tool("create_ticket", {}, conn, f"Bearer {alice}")["error"] == "confirmation_required"
        assert dispatch_tool("get_ticket", {"ticket_id": "T200"}, conn, f"Bearer {alice}")["error"] == "not_found"
        result = run(conn, user, f"Bearer {alice}", dialog_id, "Проверь наш тариф и есть ли сбой загрузки")
        assert result["state"] == "completed", result
        calls = [step["name"] for step in result["trace"] if step["stage"] == "tool"]
        assert calls == ["get_account", "get_service_status"], calls
        result = run(conn, user, f"Bearer {alice}", dialog_id, "Подготовь обращение: загрузка файла не работает")
        assert result["state"] == "completed" and result.get("proposal_id"), result
        proposal_id = result["proposal_id"]
        result = run(conn, user, f"Bearer {alice}", dialog_id, "да")
        assert result["state"] == "completed" and not result.get("ticket_id"), result
    assert api("GET", f"/proposals/{proposal_id}", boris)[0] == 404
    assert api("POST", f"/proposals/{proposal_id}/confirm", alice, {"confirm": False})[0] == 400
    status, first = api("POST", f"/proposals/{proposal_id}/confirm", alice, {"confirm": True})
    assert status == 200 and first.get("ticket_id"), (status, first)
    assert api("POST", f"/proposals/{proposal_id}/confirm", alice, {"confirm": True}) == (200, first)
    # Измененный проект требует нового подтверждения. Старый идентификатор отклоняется.
    with connect(database_url()) as conn:
        original = run(conn, user, f"Bearer {alice}", dialog_id, "Подготовь обращение: первый текст")
        changed = run(conn, user, f"Bearer {alice}", dialog_id, "Подготовь обращение: изменённый текст")
    assert original["proposal_id"] != changed["proposal_id"]
    assert api("POST", f"/proposals/{original['proposal_id']}/confirm", alice, {"confirm": True})[0] == 409
    with connect(database_url()) as conn:
        assert dispatch_tool("get_ticket", {"ticket_id": first["ticket_id"]}, conn, f"Bearer {boris}")["error"] == "not_found"
        count = conn.execute(
            select(func.count()).select_from(tickets).where(tickets.c.idempotency_key == f"proposal:{proposal_id}")
        ).scalar()
        assert count == 1, count
    check_http_chat(alice, boris)
    print("OK: validated tools, two-tool answer, proposal ownership, explicit confirmation, idempotency, HTTP chat")


def check_http_chat(alice: str, boris: str):
    base = "http://127.0.0.1:8002"
    server = start_server("api.agent", 8002, dict(os.environ))
    try:
        status, dialog = api("POST", "/dialogs", alice, base=base)
        assert status == 201, (status, dialog)
        dialog_id = dialog["dialog_id"]
        status, answer = api("POST", f"/dialogs/{dialog_id}/chat", alice,
                             {"text": "Проверь тариф и есть ли сбой загрузки"}, base=base)
        assert status == 200 and answer["state"] == "completed", (status, answer)
        before = api("GET", f"/dialogs/{dialog_id}", alice, base=base)[1]
        assert [row["role"] for row in before["messages"]] == ["user", "assistant"]
        stop_server(server)
        server = start_server("api.agent", 8002, dict(os.environ))
        assert api("GET", f"/dialogs/{dialog_id}", alice, base=base)[1] == before
        assert api("POST", f"/dialogs/{dialog_id}/chat", boris, {"text": "Привет"}, base=base)[0] == 404
        with connect(database_url()) as conn:
            conn.execute(select(func.pg_advisory_lock(func.hashtextextended(dialog_id, 0))))
            try:
                status, _ = api("POST", f"/dialogs/{dialog_id}/chat", alice, {"text": "Ещё вопрос"}, base=base)
                assert status == 409, status
            finally:
                conn.execute(select(func.pg_advisory_unlock(func.hashtextextended(dialog_id, 0))))
                conn.commit()
    finally:
        stop_server(server)

