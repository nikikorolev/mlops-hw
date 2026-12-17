"""Измерение одинакового набора запросов к настоящей модели при параллелизме 1 и 4."""
import argparse
import json
import os
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import psycopg

from nimbus.agent.retrieval import index_file
from nimbus.config import active_variant
from nimbus.evaluate import (create_database, database_url, drop_database, fingerprint,
                             free_port, message, request, start_server, stop_server)
from nimbus.migrate import migrate
from nimbus.seed import seed
from nimbus.storage.db import dispose_all

ROOT = Path(__file__).resolve().parents[1]
MIX = [
    ("alice", "Какой лимит одного файла для Team?"),
    ("boris", "Проверь фактический тариф нашей организации."),
    ("alice", "Есть ли сейчас сбой загрузки в нашем регионе?"),
    ("alice", "Сколько дней хранится корзина на Team?"),
    ("boris", "Сейчас работает вход в нашей организации?"),
    ("alice", "На Team история файла — дни или версии?"),
    ("alice", "Для чего нужен Retry-After после 429?"),
    ("boris", "Каков срок публичной ссылки на Business?"),
    ("alice", "Есть ли официальный клиент для Linux?"),
    ("alice", "Известна ли точная дата выпуска мобильного клиента?"),
]
WARMUP = [("alice", "Какой у нас тариф?"), ("boris", "Сколько хранится корзина на Business?")]


def metrics(records: list[dict]):
    first = [row["first_text_ms"] for row in records if row["first_text_ms"] is not None]
    complete = [row["duration_ms"] for row in records]
    return {
        "requests": len(records),
        "median_first_text_ms": statistics.median(first) if first else None,
        "median_duration_ms": statistics.median(complete) if complete else None,
        "error_fraction": sum(row["state"] != "completed" for row in records) / len(records),
    }


def run_level(db_url: str, concurrency: int) -> dict:
    domain_port, agent_port = free_port(), free_port()
    while agent_port == domain_port:
        agent_port = free_port()
    domain_base, agent_base = f"http://127.0.0.1:{domain_port}", f"http://127.0.0.1:{agent_port}"
    env = dict(os.environ, DATABASE_URL=db_url, DOMAIN_API_BASE=domain_base, AGENT_VARIANT=active_variant())
    domain = agent = None
    try:
        domain = start_server("api.domain", domain_port, env)
        agent = start_server("api.agent", agent_port, env)

        def prepared(items):
            prepared_items = []
            for user, question in items:
                status, dialog = request(agent_base, "POST", "/dialogs", user)
                if status != 201:
                    raise RuntimeError(f"Cannot create load-test dialog: {status}")
                prepared_items.append((user, dialog["dialog_id"], question))
            return prepared_items

        warmup = []
        for user, dialog_id, question in prepared(WARMUP):
            result = message(agent_base, dialog_id, user, question)
            warmup.append({"user": user, "question": question, **result})
        sample = MIX
        items = prepared(sample)

        def one(item):
            user, dialog_id, question = item
            started = time.monotonic()
            try:
                result = message(agent_base, dialog_id, user, question)
                return {"user": user, "question": question, "request_id": result["request_id"],
                        "state": result["state"], "first_text_ms": result["client_first_text_ms"],
                        "duration_ms": result["client_duration_ms"],
                        "server_first_text_ms": (result["request_record"] or {}).get("first_text_ms"),
                        "server_duration_ms": (result["request_record"] or {}).get("duration_ms")}
            except Exception as error:
                return {"user": user, "question": question, "request_id": None,
                        "state": "error", "first_text_ms": None, "duration_ms": (time.monotonic() - started) * 1000,
                        "error_type": type(error).__name__}

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            records = list(pool.map(one, items))
        return {"concurrency": concurrency, "warmup_requests": len(WARMUP), "warmup": warmup,
                "measurements": records, "summary": metrics(records)}
    finally:
        stop_server(agent)
        stop_server(domain)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--concurrency", type=int, choices=(1, 4), required=True)
    args = parser.parse_args()
    if os.getenv("LLM_MODE", "openai") == "fake" or os.getenv("EMBEDDING_MODE") == "hash":
        raise SystemExit("Load measurement requires a real model and real embeddings")
    base_url = os.environ["DATABASE_URL"]
    template = "nimbus_load_tpl_" + uuid4().hex[:8]
    created = []
    output = {"kind": "real_model_load",
              "started_at": datetime.now(timezone.utc).isoformat(), "code_fingerprint": fingerprint(),
              "variant": active_variant(), "model": os.getenv("LLM_MODEL"),
              "embedding_model": os.getenv("EMBEDDING_MODEL"), "request_mix": MIX,
              "levels": []}
    results_dir = ROOT / "results"
    results_dir.mkdir(exist_ok=True)
    name = f"load-{active_variant()}-c{args.concurrency}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{output['code_fingerprint']}.json"
    path = results_dir / name
    with psycopg.connect(base_url, autocommit=True) as admin:
        try:
            create_database(admin, template)
            created.append(template)
            original = os.environ["DATABASE_URL"]
            os.environ["DATABASE_URL"] = database_url(base_url, template)
            try:
                migrate()
                seed()
                print("Indexing load-test template...", flush=True)
                output["index"] = index_file()
            finally:
                os.environ["DATABASE_URL"] = original
            dispose_all()  # Закрываем соединения пула с шаблонной БД перед клонированием.
            for concurrency in [args.concurrency]:
                dbname = "nimbus_load_" + uuid4().hex[:12]
                create_database(admin, dbname, template)
                created.append(dbname)
                print(f"concurrency={concurrency}...", flush=True)
                level = run_level(database_url(base_url, dbname), concurrency)
                output["levels"].append(level)
                path.write_text(json.dumps(output, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
                drop_database(admin, dbname)
                created.remove(dbname)
            output["finished_at"] = datetime.now(timezone.utc).isoformat()
            path.write_text(json.dumps(output, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        finally:
            for dbname in reversed(created):
                drop_database(admin, dbname)
    print(f"Saved {path}", flush=True)
    for level in output["levels"]:
        print(json.dumps({"concurrency": level["concurrency"], **level["summary"]}), flush=True)


if __name__ == "__main__":
    main()
