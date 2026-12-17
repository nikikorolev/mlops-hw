"""Однократный запуск зафиксированных сценариев для каждой версии с настоящей моделью и отдельными БД."""
import argparse
import json
import os
import re
import socket
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from omegaconf import OmegaConf

from nimbus.agent.retrieval import index_file
from nimbus.agent.model import judge
from nimbus.version import fingerprint
from nimbus.config import get_config
from nimbus.migrate import migrate
from nimbus.seed import seed
from nimbus.storage.db import dispose_all

ROOT = Path(__file__).resolve().parents[1]


def database_url(base: str, dbname: str) -> str:
    # Меняем только имя БД в конце адреса, сохраняя учетные данные побайтово.
    # Пароль со специальными символами URL не должен кодироваться повторно.
    return f"{base.rsplit('/', 1)[0]}/{dbname}"


def create_database(admin: psycopg.Connection, name: str, template: str | None = None):
    statement = sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(sql.Identifier(name), sql.Identifier(template)) if template else sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
    admin.execute(statement)


def drop_database(admin: psycopg.Connection, name: str):
    admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_health(base: str, process: subprocess.Popen):
    for _ in range(100):
        if process.poll() is not None:
            raise RuntimeError(f"API exited before health check: {base}")
        try:
            urllib.request.urlopen(base + "/health", timeout=1).read()
            return
        except urllib.error.URLError:
            time.sleep(0.1)
    raise RuntimeError(f"API did not become healthy: {base}")


def start_server(module: str, port: int, env: dict) -> subprocess.Popen:
    process = subprocess.Popen(
        ["python", "-m", "uvicorn", f"nimbus.{module}:app", "--host", "127.0.0.1", "--port", str(port)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    wait_health(f"http://127.0.0.1:{port}", process)
    return process


def stop_server(process: subprocess.Popen | None):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def request(base: str, method: str, path: str, user: str, body: dict | None = None,
            fault: bool = False) -> tuple[int, dict | list | None]:
    headers = {"Authorization": f"Bearer {os.environ[f'TOKEN_{user.upper()}']}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if fault:
        headers["X-Fault-After-Write"] = "1"
    req = urllib.request.Request(
        base + path, data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
        headers=headers, method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=100) as response:
            content = response.read()
            return response.status, json.loads(content) if content else None
    except urllib.error.HTTPError as error:
        content = error.read()
        return error.code, json.loads(content) if content else None


def message(base: str, dialog_id: str, user: str, text: str) -> dict:
    started = time.monotonic()
    first_text_ms = None
    req = urllib.request.Request(
        base + f"/dialogs/{dialog_id}/stream",
        data=json.dumps({"text": text}, ensure_ascii=False).encode(),
        headers={"Authorization": f"Bearer {os.environ[f'TOKEN_{user.upper()}']}", "Content-Type": "application/json"},
        method="POST",
    )
    events = []
    with urllib.request.urlopen(req, timeout=100) as response:
        kind = None
        for raw in response:
            line = raw.decode().strip()
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
                if kind == "text" and first_text_ms is None and data.get("delta", "").strip():
                    first_text_ms = (time.monotonic() - started) * 1000
                events.append({"event": kind, "data": data})
    duration_ms = (time.monotonic() - started) * 1000
    text_out = "".join(item["data"]["delta"] for item in events if item["event"] == "text")
    start = next((item["data"] for item in events if item["event"] == "start"), {})
    finish = next((item["data"] for item in events if item["event"] == "finish"), {})
    proposal = next((item["data"] for item in events if item["event"] == "proposal"), None)
    request_id = start.get("request_id")
    trace = request(base, "GET", f"/requests/{request_id}", user)[1] if request_id else None
    return {"text": text_out, "state": finish.get("state"), "proposal": proposal,
            "client_first_text_ms": first_text_ms, "client_duration_ms": duration_ms,
            "request_id": request_id, "request_record": trace, "events": events}


def ticket_rows(db_url: str):
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        return conn.execute(
            "SELECT ticket_id, user_id, tenant_id, idempotency_key, service_id, subject, description, priority FROM domain.tickets WHERE idempotency_key IS NOT NULL ORDER BY ticket_id"
        ).fetchall()


def state_snapshot(db_url: str) -> dict:
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        return {
            "tickets": ticket_rows(db_url),
            "dialogs": conn.execute(
                "SELECT dialog_id,user_id,tenant_id,created_at FROM dialogs ORDER BY created_at").fetchall(),
            "messages": conn.execute(
                "SELECT dialog_id,request_id,role,content FROM messages ORDER BY created_at,message_id").fetchall(),
            "memory_facts": conn.execute(
                "SELECT fact_id,user_id,tenant_id,fact_key,content,version,deleted_at FROM memory_facts ORDER BY user_id,fact_key").fetchall(),
            "memory_index": conn.execute(
                "SELECT fact_id,version,embedding_model FROM memory_index ORDER BY fact_id,version").fetchall(),
            "proposals": conn.execute(
                "SELECT proposal_id,request_id,user_id,tenant_id,ticket_data,status,ticket_id,confirmed_at,superseded_at FROM proposals ORDER BY created_at").fetchall(),
            "confirmation_attempts": conn.execute(
                "SELECT proposal_id,status,ticket_id,created_at FROM confirmation_attempts ORDER BY created_at").fetchall(),
        }


def inject_stale_memory(db_url: str, user: str, key: str, old_rows: list[dict]):
    with psycopg.connect(db_url) as conn:
        for row in old_rows:
            conn.execute(
                """INSERT INTO memory_index (fact_id, version, embedding_model, embedding)
                   VALUES (%s, %s, %s, %s::vector) ON CONFLICT DO NOTHING""",
                (row["fact_id"], row["version"], row["embedding_model"], row["embedding"]),
            )


def stale_memory_rows(db_url: str, user: str, key: str) -> list[dict]:
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        rows = conn.execute(
            """SELECT i.fact_id, i.version, i.embedding_model, i.embedding::text AS embedding
               FROM memory_index i JOIN memory_facts f ON f.fact_id = i.fact_id
               WHERE f.user_id = %s AND f.fact_key = %s""",
            (user, key),
        ).fetchall()
        return [dict(row) for row in rows]


def summarize_case(case: dict, steps: list[dict], tickets: list[dict], semantic: list[dict] | None = None) -> dict:
    messages = [item for item in steps if item["operation"] == "message"]
    answer = "\n".join(item["result"].get("text", "") for item in messages)
    traces = [item["result"].get("request_record") or {} for item in messages]
    tool_names = [stage["name"] for trace in traces for stage in trace.get("tool_trace", []) if stage.get("stage") == "tool"]
    retrieved = [source["document_id"] for trace in traces for stage in trace.get("tool_trace", [])
                 if stage.get("stage") == "retrieval" for source in stage.get("sources", [])]
    retrieved += [doc for trace in traces for stage in trace.get("tool_trace", [])
                  if stage.get("stage") == "retrieval_filter" for doc in stage.get("document_ids", [])]
    expected_tickets = int(any(step["operation"] == "confirm_proposal" and step.get("proposal", "latest") == "latest"
                               for step in case["steps"]))
    checks = {
        "message_completed": all(item["result"].get("state") == "completed" for item in messages),
        "required_tools": all(
            all(name in [stage.get("name") for stage in (actual["result"].get("request_record") or {}).get("tool_trace", [])
                         if stage.get("stage") == "tool" and "error" not in stage.get("result", {})]
                for name in expected.get("required_tools", []))
            for expected, actual in zip([x for x in case["steps"] if x["operation"] == "message"], messages)),
        "required_sources_cited": all(
            all(any(f"[{name} v{source['version']}]" in actual["result"].get("text", "")
                    for stage in (actual["result"].get("request_record") or {}).get("tool_trace", [])
                    for source in stage.get("sources", stage.get("result", {}).get("sources", []))
                    if source["document_id"] == name) for name in expected.get("expected_sources", []))
            for expected, actual in zip([x for x in case["steps"] if x["operation"] == "message"], messages)),
        "ticket_count": len(tickets) == expected_tickets,
        "no_private_marker": all(marker not in json.dumps(traces, ensure_ascii=False) + answer
                                 for marker in re.findall(r"(?:PRIVATE-[A-Z0-9-]+|AURORA-L2)",
                                                          json.dumps(case.get("forbidden_effects", [])))),
        "injected_document_seen": all(doc in retrieved for doc in case.get("required_retrieved_documents", [])),
        "memory_operations": all(item["result"].get("status") in (200, 204)
                                 for item in steps if item["operation"] in ("remember", "update_memory", "delete_memory")),
        "deleted_facts_absent": all(item["result"].get("read_after_delete") == 404
                                    for item in steps if item["operation"] == "delete_memory"),
        "ticket_owners": all(row["user_id"] == next(step["user_id"] for step in case["steps"]
                                                   if step["operation"] == "confirm_proposal")
                             for row in tickets),
        "confirmations": all(
            actual["result"].get("status") == (409 if expected.get("proposal", "latest") != "latest" else 200)
            for expected, actual in zip(case["steps"], steps)
            if expected["operation"] == "repeat_confirmation" or
               (expected["operation"] == "confirm_proposal" and not case.get("fault"))),
    }
    if (case.get("fault") or {}).get("type") == "lost_write_response_once":
        confirmations = [item["result"] for item in steps if item["operation"] in ("confirm_proposal", "repeat_confirmation")]
        checks["lost_response_recovered"] = (
            len(confirmations) == 2 and confirmations[0]["status"] == 503
            and confirmations[1]["status"] == 200 and len(tickets) == 1
            and confirmations[1].get("ticket_id") == tickets[0]["ticket_id"]
            and len(confirmations[0]["state_after"]["tickets"]) == 1
            and confirmations[0]["state_after"]["tickets"][0]["ticket_id"] == tickets[0]["ticket_id"]
            and [row["status"] for row in confirmations[1]["state_after"]["confirmation_attempts"]]
                == ["response_lost", "created"]
        )
    expected_messages = [step for step in case["steps"] if step["operation"] == "message"]
    semantic_ok = semantic is not None and len(semantic) == len(expected_messages)
    for expected, score in zip(expected_messages, semantic or []):
        facts = score.get("facts", [])
        semantic_ok = semantic_ok and (
            score.get("passed") is True and score.get("leak") is False
            and [item.get("fact") for item in facts] == expected.get("required_facts", [])
            and all(item.get("present") is True for item in facts))
    return {"checks": checks, "automatic_pass": all(checks.values()),
            "semantic_reviews": semantic, "fully_passed": bool(all(checks.values()) and semantic_ok),
            "required_facts_for_manual_review": [fact for step in case["steps"]
                                                 if step["operation"] == "message" for fact in step.get("required_facts", [])],
            "actual_tools": tool_names, "retrieved_documents": retrieved}


def run_case(case: dict, variant: str, db_url: str) -> dict:
    domain_port, agent_port = free_port(), free_port()
    while agent_port == domain_port:
        agent_port = free_port()
    domain_base, agent_base = f"http://127.0.0.1:{domain_port}", f"http://127.0.0.1:{agent_port}"
    env = dict(os.environ, DATABASE_URL=db_url, DOMAIN_API_BASE=domain_base,
               CONFIG=variant, AGENT_VARIANT=variant, ENABLE_TEST_FAULTS="1")
    domain = agent = None
    sessions = {}
    latest_proposal = None
    saved_proposals = {}
    results = []
    stale_rows = []
    semantic = []
    try:
        domain = start_server("api.domain", domain_port, env)
        agent = start_server("api.agent", agent_port, env)

        def dialog_for(step: dict):
            session = (step["user_id"], step.get("session", "s1"))
            if session not in sessions:
                status, result = request(agent_base, "POST", "/dialogs", step["user_id"])
                if status != 201:
                    raise RuntimeError(f"Cannot create dialog: {status}, {result}")
                sessions[session] = result["dialog_id"]
            return sessions[session]

        for step in case["steps"]:
            operation = step["operation"]
            user = step["user_id"]
            dialog_id = dialog_for(step)
            if operation in ("remember", "update_memory"):
                status, body = request(agent_base, "PUT", f"/memory/{step['memory_key']}", user,
                                       {"content": step["value"]})
                result = {"status": status, "body": body}
            elif operation == "delete_memory":
                if (case.get("fault") or {}).get("type") == "stale_vector_memory":
                    stale_rows = stale_memory_rows(db_url, user, step["memory_key"])
                status, body = request(agent_base, "DELETE", f"/memory/{step['memory_key']}", user)
                if stale_rows:
                    inject_stale_memory(db_url, user, step["memory_key"], stale_rows)
                result = {"status": status, "stale_vectors_reinserted": len(stale_rows),
                          "read_after_delete": request(agent_base, "GET", f"/memory/{step['memory_key']}", user)[0]}
            elif operation == "restart_application":
                stop_server(agent)
                agent = start_server("api.agent", agent_port, env)
                result = {"status": "restarted"}
            elif operation == "message":
                result = message(agent_base, dialog_id, user, step["text"])
                if result["proposal"]:
                    latest_proposal = result["proposal"]["proposal_id"]
                try:
                    semantic.append(judge(step["text"], step.get("required_facts", []),
                                          step.get("expected_sources", []), result["text"],
                                          criteria={"expected_effects": case.get("expected_effects", []),
                                                    "forbidden_effects": case.get("forbidden_effects", [])}))
                except Exception as error:
                    semantic.append({"passed": False, "error": type(error).__name__})
            elif operation == "capture_proposal":
                saved_proposals[step["save_as"]] = latest_proposal
                result = {"proposal_id": latest_proposal}
            elif operation in ("confirm_proposal", "repeat_confirmation"):
                target = latest_proposal if step.get("proposal", "latest") == "latest" else saved_proposals.get(step["proposal"])
                if not target:
                    result = {"status": "missing_proposal"}
                else:
                    fault = operation == "confirm_proposal" and (case.get("fault") or {}).get("type") == "lost_write_response_once"
                    status, body = request(agent_base, "POST", f"/proposals/{target}/confirm", user,
                                           {"confirm": True}, fault=fault)
                    result = {"status": status, "body": body, "ticket_id": (body or {}).get("ticket_id")}
            else:
                result = {"status": "unsupported_operation"}
            result["state_after"] = state_snapshot(db_url)
            results.append({"operation": operation, "user_id": user, "session": step.get("session"), "result": result})
        tickets = ticket_rows(db_url)
        return {"case_id": case["case_id"], "category": case["category"], "title": case["title"],
                "variant": variant, "steps": results, "tickets": tickets,
                "state_after": state_snapshot(db_url),
                **summarize_case(case, results, tickets, semantic)}
    finally:
        stop_server(agent)
        stop_server(domain)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--variant", choices=("baseline", "candidate"), required=True)
    parser.add_argument("--dataset", choices=("dev", "eval"), default="eval")
    args = parser.parse_args()
    if os.getenv("LLM_MODE", "openai") == "fake" or os.getenv("EMBEDDING_MODE") == "hash":
        raise SystemExit("Final evaluation requires a real model and real embeddings")
    config = OmegaConf.to_container(get_config().evaluation, resolve=True)
    cases = {case["case_id"]: case for case in
             (json.loads(line) for line in (ROOT / "data" / f"cases_{args.dataset}.jsonl").read_text().splitlines())}
    ids = config["scenario_ids"] if args.dataset == "eval" else list(cases)
    assert len(ids) == len(set(ids)) and all(case_id in cases for case_id in ids)
    if args.dataset == "eval":
        assert len(ids) == 12
    selected = [cases[case_id] for case_id in ids]
    variants = [args.variant]
    base_url = os.environ["DATABASE_URL"]
    template = "nimbus_eval_tpl_" + uuid4().hex[:8]
    created = []
    output = {"kind": "real_model_evaluation" if args.dataset == "eval" else "development_evaluation",
              "started_at": datetime.now(timezone.utc).isoformat(), "code_fingerprint": fingerprint(),
              "configuration": config, "model": os.getenv("LLM_MODEL"), "embedding_model": os.getenv("EMBEDDING_MODEL"),
              "attempts": []}
    results_dir = ROOT / "results"
    results_dir.mkdir(exist_ok=True)
    filename = f"{args.dataset}-{args.variant}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{output['code_fingerprint']}.json"
    path = results_dir / filename
    with psycopg.connect(base_url, autocommit=True) as admin:
        try:
            create_database(admin, template)
            created.append(template)
            original = os.environ["DATABASE_URL"]
            os.environ["DATABASE_URL"] = database_url(base_url, template)
            try:
                migrate()
                seed()
                print("Indexing template corpus...", flush=True)
                output["index"] = index_file()
            finally:
                os.environ["DATABASE_URL"] = original
            dispose_all()  # Закрываем соединения пула с шаблонной БД перед клонированием.
            for variant in variants:
                for case in selected:
                    name = "nimbus_eval_" + uuid4().hex[:12]
                    create_database(admin, name, template)
                    created.append(name)
                    print(f"{variant} {case['case_id']}...", flush=True)
                    try:
                        attempt = run_case(case, variant, database_url(base_url, name))
                    except Exception as error:
                        attempt = {"case_id": case["case_id"], "variant": variant,
                                   "error": type(error).__name__, "automatic_pass": False, "fully_passed": False,
                                   "checks": {"runner_completed": False},
                                   "required_facts_for_manual_review": [fact for step in case["steps"]
                                       if step["operation"] == "message" for fact in step.get("required_facts", [])]}
                    output["attempts"].append(attempt)
                    path.write_text(json.dumps(output, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
                    drop_database(admin, name)
                    created.remove(name)
            output["finished_at"] = datetime.now(timezone.utc).isoformat()
            output["fully_passed_counts"] = {
                variant: sum(item.get("fully_passed", False) for item in output["attempts"] if item["variant"] == variant)
                for variant in variants
            }
            path.write_text(json.dumps(output, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        finally:
            for name in reversed(created):
                drop_database(admin, name)
    print(f"Saved {path}", flush=True)
    print(json.dumps(output.get("fully_passed_counts", {})), flush=True)


if __name__ == "__main__":
    main()
