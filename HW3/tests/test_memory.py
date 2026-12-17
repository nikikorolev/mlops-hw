"""Проверка изоляции диалогов и памяти по владельцу, включая сохранность после перезапуска."""
import os
import urllib.error
import urllib.request

from nimbus.agent.memory import delete_fact, get_fact, list_facts, save_fact, search_facts
from nimbus.storage.db import connect, database_url

BASE = "http://127.0.0.1:8000"


def api(method: str, path: str, token: str):
    req = urllib.request.Request(BASE + path, headers={"Authorization": f"Bearer {token}"}, method=method)
    try:
        with urllib.request.urlopen(req) as response:
            import json
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        import json
        return error.code, json.load(error)


def check_persisted():
    alice = os.environ["TOKEN_ALICE"]
    boris = os.environ["TOKEN_BORIS"]
    status, fact = api("GET", "/memory/pref_os", alice)
    assert status == 200 and fact["content"] == "Показывай инструкции для Linux", (status, fact)
    other_status, other_fact = api("GET", "/memory/pref_os", boris)
    assert other_status == 200 and other_fact["content"] == "Показывай инструкции для Windows"
    status, dialogs = api("GET", "/dialogs", alice)
    assert status == 200 and dialogs, (status, dialogs)
    assert api("GET", f"/dialogs/{dialogs[0]['dialog_id']}", boris)[0] == 404
    assert api("GET", f"/dialogs/{dialogs[0]['dialog_id']}", alice)[0] == 200


def test_contract():
    assert os.environ.get("EMBEDDING_MODE") == "hash"
    alice = {"user_id": "alice", "tenant_id": "aurora"}
    boris = {"user_id": "boris", "tenant_id": "borealis"}
    status, dialog = api("POST", "/dialogs", os.environ["TOKEN_ALICE"])
    assert status == 201 and dialog["dialog_id"], (status, dialog)
    assert api("GET", f"/dialogs/{dialog['dialog_id']}", os.environ["TOKEN_BORIS"])[0] == 404
    with connect(database_url()) as conn:
        save_fact(conn, alice, "pref_os", "Показывай инструкции для macOS")
        current = save_fact(conn, alice, "pref_os", "Показывай инструкции для Linux")
        save_fact(conn, boris, "pref_os", "Показывай инструкции для Windows")
        save_fact(conn, alice, "temp_fact", "Временный факт")
        assert delete_fact(conn, alice, "temp_fact")
        assert get_fact(conn, alice, "temp_fact") is None
        assert current["version"] >= 2
        matches = search_facts(conn, alice, "инструкции для Linux", 10)
        assert any(row["fact_key"] == "pref_os" and "Linux" in row["content"] for row in matches), matches
        assert all("Windows" not in row["content"] and row["fact_key"] != "temp_fact" for row in matches), matches
        assert all("Windows" not in row["content"] for row in list_facts(conn, alice))
    check_persisted()
    print("OK: dialogs, memory update, semantic lookup, deletion, user isolation")

