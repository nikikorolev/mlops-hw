"""SSE protocol, metrics, cancellation and timeout contract checks."""
import json
import os
import subprocess
import time
import urllib.error
import urllib.request

from nimbus.agent.engine import run
from nimbus.agent.retrieval import index_file
from nimbus.storage.db import connect, database_url

BASE = "http://127.0.0.1:8003"


def api(method: str, path: str, token: str, body: dict | None = None):
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def stream(dialog_id: str, token: str, question: str):
    req = urllib.request.Request(
        BASE + f"/dialogs/{dialog_id}/stream",
        data=json.dumps({"text": question}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, method="POST",
    )
    return urllib.request.urlopen(req, timeout=30)


def events(response):
    kind = None
    for raw in response:
        line = raw.decode().strip()
        if line.startswith("event: "):
            kind = line[7:]
        elif line.startswith("data: "):
            yield kind, json.loads(line[6:])


def test_contract():
    assert os.environ.get("LLM_MODE") == "fake" and os.environ.get("EMBEDDING_MODE") == "hash"
    index_file()
    server_env = dict(os.environ, LLM_FAKE_STREAM_DELAY="0.04", LLM_FAKE_DECIDE_DELAY="0.2")
    server = subprocess.Popen(
        ["python", "-m", "uvicorn", "nimbus.api.agent:app", "--host", "127.0.0.1", "--port", "8003"],
        env=server_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(BASE + "/health", timeout=1).read()
                break
            except urllib.error.URLError:
                time.sleep(0.1)
        else:
            raise AssertionError("SSE test server did not start")
        alice, boris = os.environ["TOKEN_ALICE"], os.environ["TOKEN_BORIS"]
        dialog_id = api("POST", "/dialogs", alice)[1]["dialog_id"]
        with stream(dialog_id, alice, "Проверь тариф и есть ли сбой загрузки") as response:
            received = list(events(response))
        kinds = [kind for kind, _ in received]
        assert kinds[0] == "start" and kinds[-1] == "finish", kinds
        assert "tool" in kinds and kinds.count("text") > 1, kinds
        request_id = received[0][1]["request_id"]
        assert received[-1][1]["state"] == "completed"
        status, saved = api("GET", f"/requests/{request_id}", alice)
        assert status == 200 and saved["status"] == "completed", (status, saved)
        assert saved["first_text_ms"] is not None and saved["duration_ms"] >= saved["first_text_ms"]
        assert api("GET", f"/requests/{request_id}", boris)[0] == 404
        cancel_dialog = api("POST", "/dialogs", alice)[1]["dialog_id"]
        response = stream(cancel_dialog, alice, "Проверь тариф и есть ли сбой загрузки")
        # Admission holds the dialog lock before the first SSE event.
        try:
            with stream(cancel_dialog, alice, "Второй запрос"):
                raise AssertionError("Concurrent SSE request was accepted")
        except urllib.error.HTTPError as error:
            assert error.code == 409
        cancel_id = None
        for kind, data in events(response):
            if kind == "start":
                cancel_id = data["request_id"]
            if kind == "text":
                break
        response.close()
        for _ in range(100):
            status, state = api("GET", f"/requests/{cancel_id}", alice)
            if status == 200 and state["status"] == "cancelled":
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"Request was not cancelled: {status}, {state}")
        assert api("GET", f"/dialogs/{cancel_dialog}", alice)[1]["messages"] == []
        early_dialog = api("POST", "/dialogs", alice)[1]["dialog_id"]
        response = stream(early_dialog, alice, "Проверь тариф")
        early_id = next(events(response))[1]["request_id"]
        response.close()
        for _ in range(100):
            status, state = api("GET", f"/requests/{early_id}", alice)
            if status == 200 and state["status"] == "cancelled":
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"Early request was not cancelled: {status}, {state}")
        assert api("GET", f"/dialogs/{early_dialog}", alice)[1]["messages"] == []
        timeout_dialog = api("POST", "/dialogs", alice)[1]["dialog_id"]
        with connect(database_url()) as conn:
            result = run(conn, {"user_id": "alice", "tenant_id": "aurora"}, f"Bearer {alice}",
                         timeout_dialog, "Сколько можно загрузить?", time_budget_s=0.001)
        assert result["state"] == "timed_out", result
        assert api("GET", f"/dialogs/{timeout_dialog}", alice)[1]["messages"] == []
        print("OK: SSE events, first text metric, owner scope, disconnect cancellation during model wait and streaming, timeout")
    finally:
        server.terminate()
        server.wait(timeout=5)

