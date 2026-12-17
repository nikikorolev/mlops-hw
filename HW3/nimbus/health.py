"""Проверка хранилища, предметного API и серверов моделей без раскрытия ключей доступа."""
import json
import os
import urllib.request

from sqlalchemy import text

from nimbus.storage.db import connect


def main():
    with connect() as conn:
        conn.execute(text("SELECT '[1,0]'::vector <=> '[1,0]'::vector"))
    result = {"postgres_vector": "ok"}
    for name, base, key in (
        ("domain", os.environ["DOMAIN_API_BASE"], ""),
        ("llm", os.environ["LLM_API_BASE"], os.getenv("LLM_API_KEY", "")),
        ("embeddings", os.environ["EMBEDDING_API_BASE"], os.getenv("EMBEDDING_API_KEY", "")),
    ):
        path = "/health" if name == "domain" else "/models"
        req = urllib.request.Request(base.rstrip("/") + path,
                                     headers={"Authorization": f"Bearer {key}"} if key else {})
        try:
            with urllib.request.urlopen(req, timeout=3):
                result[name] = "ok"
        except Exception:
            result[name] = "unavailable"
    print(json.dumps(result))


if __name__ == "__main__":
    main()
