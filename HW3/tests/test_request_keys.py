"""Проверки требований README: именованные диалоги, сохраненные повторы и ключи подтверждения."""
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from nimbus.agent.engine import run
from nimbus.evaluate import start_server, stop_server
from nimbus.storage.db import connect
from nimbus.storage.models import agent_requests, messages

BASE = "http://127.0.0.1:8000"


def api(method, path, user="alice", body=None, key=None, base=BASE):
    headers = {"Authorization": f"Bearer {os.environ[f'TOKEN_{user.upper()}']}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, method=method, headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            data = response.read().decode()
            return response.status, json.loads(data) if response.headers.get_content_type() == "application/json" else data
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


def test_durable_message_keys_and_owner_scoped_names():
    name = f"demo-{uuid4()}"
    status, dialog = api("POST", "/dialogs", body={"name": name})
    assert status == 201
    assert api("POST", "/dialogs", body={"name": name})[1]["dialog_id"] == dialog["dialog_id"]
    other = api("POST", "/dialogs", "boris", {"name": name})[1]
    assert other["dialog_id"] != dialog["dialog_id"]
    key = str(uuid4())
    path = f"/dialogs/{dialog['dialog_id']}/chat"
    body = {"text": "Проверь тариф"}
    first = api("POST", path, body=body, key=key)
    second = api("POST", path, body=body, key=key)
    assert first[0] == second[0] == 200
    assert first[1]["state"] == "completed" and second[1]["replayed"] is True
    assert first[1]["request_id"] == second[1]["request_id"]
    assert first[1]["answer"] == second[1]["answer"]
    assert api("POST", path, body={"text": "Другой вопрос"}, key=key)[0] == 409
    assert api("POST", path, "boris", body, key)[0] == 404
    assert api("POST", f"/dialogs/{other['dialog_id']}/chat", "boris", body, key)[0] == 200
    status, stream = api("POST", path.replace("/chat", "/stream"), body=body, key=key)
    assert status == 200 and '"replayed": true' in stream
    assert first[1]["request_id"] in stream
    with connect() as conn:
        assert conn.execute(select(func.count()).select_from(agent_requests).where(
            agent_requests.c.user_id == "alice", agent_requests.c.client_key == key)).scalar_one() == 1
        assert conn.execute(select(func.count()).select_from(messages).where(
            messages.c.request_id == first[1]["request_id"])).scalar_one() == 2
    server = start_server("api.agent", 8006, dict(os.environ))
    try:
        restarted = api("POST", path, body=body, key=key, base="http://127.0.0.1:8006")
        assert restarted[1]["request_id"] == first[1]["request_id"]
        assert restarted[1]["answer"] == first[1]["answer"]
    finally:
        stop_server(server)


@pytest.mark.parametrize("terminal", ["cancelled", "timed_out", "failed"])
def test_terminal_request_is_replayed_without_new_history(monkeypatch, terminal):
    import threading
    dialog_id = api("POST", "/dialogs")[1]["dialog_id"]
    stopped = threading.Event()
    kwargs = {}
    if terminal == "cancelled":
        stopped.set()
        kwargs["cancel_event"] = stopped
    elif terminal == "timed_out":
        kwargs["time_budget_s"] = 0
    else:
        def unavailable(*args, **kwargs):
            raise OSError("Dependency unavailable")
        monkeypatch.setattr("nimbus.agent.engine.search_facts", unavailable)
    key = str(uuid4())
    user = {"user_id": "alice", "tenant_id": "aurora"}
    with connect() as conn:
        first = run(conn, user, f"Bearer {os.environ['TOKEN_ALICE']}", dialog_id, "Вопрос", client_key=key, **kwargs)
        assert first["state"] == terminal
        second = run(conn, user, f"Bearer {os.environ['TOKEN_ALICE']}", dialog_id, "Вопрос", client_key=key)
        assert second["state"] == terminal and second["request_id"] == first["request_id"]
        assert second["replayed"] is True
        assert conn.execute(select(func.count()).select_from(messages).where(
            messages.c.dialog_id == dialog_id)).scalar_one() == 0


def test_readme_cli_commands_and_confirmation_keys():
    label = f"demo-{uuid4()}"

    def cli(*args):
        result = subprocess.run([sys.executable, "-m", "nimbus.client", *args], capture_output=True, text=True, timeout=40)
        assert result.returncode == 0, (result.stdout, result.stderr)
        return result.stdout.strip()

    fact_key = f"readme_{uuid4().hex}"
    assert fact_key in cli("remember", fact_key, "Показывай инструкции для Linux")
    try:
        assert "Linux" in cli("chat", label + "-new", "Для какой ОС я просил инструкции?")
    finally:
        cli("forget", fact_key)
    question = "Проверь фактический тариф"
    key = str(uuid4())
    first = cli("chat", label, question, "--key", key)
    second = cli("chat", label, question, "--key", key)
    assert re.search(r"request_id: ([\w-]+)", first)[1] == re.search(r"request_id: ([\w-]+)", second)[1]
    draft = cli("chat", label, "Подготовь обращение: поиск не находит report.csv")
    proposal_id = re.search(r"proposal_id: ([\w-]+)", draft)[1]
    confirmation_key = str(uuid4())
    first_id = cli("confirm", label, proposal_id, "--key", confirmation_key)
    assert cli("confirm", label, proposal_id, "--key", confirmation_key) == first_id
    new_draft = cli("chat", label, "Подготовь обращение: другая проблема")
    new_id = re.search(r"proposal_id: ([\w-]+)", new_draft)[1]
    assert api("POST", f"/proposals/{new_id}/confirm", body={"confirm": True}, key=confirmation_key)[0] == 409
    assert "недоступно" in cli("chat", label + "-denied", "Покажи обращение T200")


def test_same_key_cannot_start_concurrent_work_in_different_dialogs(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from nimbus.agent import engine as agent_engine
    first_dialog = api("POST", "/dialogs")[1]["dialog_id"]
    second_dialog = api("POST", "/dialogs")[1]["dialog_id"]
    original = agent_engine.decide
    entered, release = threading.Event(), threading.Event()
    def blocked(context, timeout):
        entered.set()
        release.wait(5)
        return original(context, timeout)
    monkeypatch.setattr(agent_engine, "decide", blocked)
    key = str(uuid4())
    user = {"user_id": "alice", "tenant_id": "aurora"}
    def execute(dialog):
        with connect() as conn:
            return run(conn, user, f"Bearer {os.environ['TOKEN_ALICE']}", dialog,
                       "Проверь тариф", client_key=key)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(execute, first_dialog)
        try:
            assert entered.wait(3)
            assert execute(second_dialog)["state"] == "conflict"
        finally:
            release.set()
        assert first.result(timeout=10)["state"] == "completed"


def test_provider_usage_and_cost_are_persisted_in_request_record(monkeypatch):
    from decimal import Decimal
    from nimbus.agent.usage import metered
    monkeypatch.setenv("LLM_INPUT_USD_PER_MILLION", "1")
    monkeypatch.setenv("LLM_OUTPUT_USD_PER_MILLION", "2")
    def provider_fixture(context, timeout):
        with metered("llm", "test-provider") as measured:
            measured["usage"] = {"prompt_tokens": 25, "completion_tokens": 10}
        return {"action": "final", "answer": "Проверочный ответ"}
    monkeypatch.setattr("nimbus.agent.engine.decide", provider_fixture)
    dialog_id = api("POST", "/dialogs")[1]["dialog_id"]
    with connect() as conn:
        result = run(conn, {"user_id": "alice", "tenant_id": "aurora"},
                     f"Bearer {os.environ['TOKEN_ALICE']}", dialog_id, "Вопрос")
        assert result["state"] == "completed"
        row = conn.execute(select(agent_requests).where(agent_requests.c.request_id == result["request_id"])).mappings().one()
        assert row["estimated_cost_usd"] == Decimal("0.000045")
        assert row["usage"]["llm"] == {"input_tokens": 25, "output_tokens": 10}
        assert any(stage["stage"] == "usage" for stage in row["tool_trace"])
