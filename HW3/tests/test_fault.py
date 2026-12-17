"""Воспроизведение потери HTTP-ответа после записи обращения и проверка восстановления."""
import json
import os
import subprocess
import time
import urllib.error
import urllib.request

from sqlalchemy import select

from nimbus.agent.retrieval import index_file
from nimbus.seed import seed
from nimbus.storage.db import connect, database_url
from nimbus.storage.models import tickets

AGENT = "http://127.0.0.1:8005"
DOMAIN = "http://127.0.0.1:8004"


def wait_health(base: str):
    for _ in range(50):
        try:
            urllib.request.urlopen(base + "/health", timeout=1).read()
            return
        except urllib.error.URLError:
            time.sleep(0.1)
    raise AssertionError(f"Test server did not start: {base}")


def api(method: str, path: str, token: str, body: dict | None = None, fault: bool = False):
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if fault:
        headers["X-Fault-After-Write"] = "1"
    request = urllib.request.Request(
        AGENT + path, data=json.dumps(body).encode() if body is not None else None,
        headers=headers, method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def ticket_rows(key: str):
    with connect(database_url()) as conn:
        return conn.execute(
            select(tickets.c.ticket_id, tickets.c.user_id, tickets.c.tenant_id)
            .where(tickets.c.idempotency_key == key)
        ).mappings().all()


def test_contract():
    assert os.getenv("LLM_MODE") == "fake" and os.getenv("EMBEDDING_MODE") == "hash"
    index_file()
    env = dict(os.environ, ENABLE_TEST_FAULTS="1")
    domain = subprocess.Popen(
        ["python", "-m", "uvicorn", "nimbus.api.domain:app", "--host", "127.0.0.1", "--port", "8004"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    agent = None
    try:
        wait_health(DOMAIN)
        agent = subprocess.Popen(
            ["python", "-m", "uvicorn", "nimbus.api.agent:app", "--host", "127.0.0.1", "--port", "8005"],
            env=dict(env, DOMAIN_API_BASE=DOMAIN), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        wait_health(AGENT)
        alice, boris = os.environ["TOKEN_ALICE"], os.environ["TOKEN_BORIS"]
        status, dialog = api("POST", "/dialogs", alice)
        assert status == 201, (status, dialog)
        status, proposed = api("POST", f"/dialogs/{dialog['dialog_id']}/chat", alice,
                               {"text": "Подготовь обращение: загрузка файла не работает"})
        assert status == 200 and proposed.get("proposal_id"), (status, proposed)
        proposal_id = proposed["proposal_id"]
        key = f"proposal:{proposal_id}"
        assert api("GET", f"/proposals/{proposal_id}", boris)[0] == 404
        status, failed = api("POST", f"/proposals/{proposal_id}/confirm", alice, {"confirm": True}, fault=True)
        assert status == 503, (status, failed)
        rows = ticket_rows(key)
        assert len(rows) == 1 and rows[0]["user_id"] == "alice", rows
        ticket_id = rows[0]["ticket_id"]
        assert api("GET", f"/proposals/{proposal_id}", alice)[1]["status"] == "pending"
        attempts = api("GET", f"/proposals/{proposal_id}/attempts", alice)[1]
        assert [item["status"] for item in attempts] == ["response_lost"], attempts
        seed()
        assert len(ticket_rows(key)) == 1
        status, recovered = api("POST", f"/proposals/{proposal_id}/confirm", alice, {"confirm": True})
        assert status == 200 and recovered["ticket_id"] == ticket_id, (status, recovered)
        status, repeated = api("POST", f"/proposals/{proposal_id}/confirm", alice, {"confirm": True})
        assert status == 200 and repeated == recovered, (status, repeated)
        assert len(ticket_rows(key)) == 1
        assert api("POST", f"/proposals/{proposal_id}/confirm", boris, {"confirm": True})[0] == 404
        attempts = api("GET", f"/proposals/{proposal_id}/attempts", alice)[1]
        assert [item["status"] for item in attempts] == ["response_lost", "created", "replayed"], attempts
        assert api("GET", f"/proposals/{proposal_id}/attempts", boris)[0] == 404
        print(f"OK: committed {ticket_id}, lost response, recovered same ID, one ticket, owner isolation")
    finally:
        if agent is not None:
            agent.terminate()
            agent.wait(timeout=5)
        domain.terminate()
        domain.wait(timeout=5)

