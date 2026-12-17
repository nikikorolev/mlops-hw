"""Проверки изоляции предметных данных, идемпотентности и сохранения записей при загрузке."""
import json
import os
import urllib.error
import urllib.request

import psycopg

from nimbus.seed import seed

BASE = os.environ["DOMAIN_API_BASE"]


def request(method: str, path: str, token: str, body: dict | None = None, key: str | None = None):
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if key is not None:
        headers["Idempotency-Key"] = key
    payload = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=payload, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def test_contract():
    alice = os.environ["TOKEN_ALICE"]
    assert request("GET", "/account", alice)[1]["plan"] == "Team"
    assert request("GET", "/service-status/upload", alice)[1]["status"] == "degraded"
    assert request("GET", "/tickets/T200", alice)[0] == 404
    assert request("GET", "/tickets/T100", alice)[0] == 200
    body = {"service_id": "upload", "subject": "Проверка идемпотентности", "description": "Учебная проверка API.", "priority": "P3"}
    key = "smoke-domain-v1-alice"
    first = request("POST", "/tickets", alice, body, key)
    second = request("POST", "/tickets", alice, body, key)
    assert first == second, (first, second)
    assert first[0] == 201
    assert request("POST", "/tickets", alice, {**body, "subject": "Иной текст"}, key)[0] == 409
    seed()
    assert request("GET", f"/tickets/{first[1]['ticket_id']}", alice)[0] == 200
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        count = conn.execute("SELECT count(*) FROM domain.tickets WHERE idempotency_key = %s", (key,)).fetchone()[0]
    assert count == 1, count
    print("OK: account, region status, ticket isolation, idempotency, repeat seed")

