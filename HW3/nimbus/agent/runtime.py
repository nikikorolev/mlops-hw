"""Общий бюджет запроса для планировщика, эмбеддингов и HTTP-инструментов."""
import json
import os
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextvars import ContextVar
from dataclasses import dataclass

NETWORK_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="nimbus-http")


class AgentCancelled(Exception):
    pass


class AgentTimedOut(Exception):
    pass


class InputBudgetExceeded(Exception):
    pass


@dataclass
class RequestBudget:
    deadline: float
    cancelled: threading.Event | None = None

    def check(self):
        if self.cancelled is not None and self.cancelled.is_set():
            raise AgentCancelled()
        if time.monotonic() >= self.deadline:
            raise AgentTimedOut()


budget: ContextVar[RequestBudget | None] = ContextVar("request_budget", default=None)


def network_json(request: urllib.request.Request, timeout: float = 30):
    scope = budget.get()

    def execute():
        wait = timeout
        if scope is not None:
            scope.check()
            wait = min(wait, max(0.001, scope.deadline - time.monotonic()))
        with urllib.request.urlopen(request, timeout=wait) as response:
            return json.load(response)

    if scope is None:
        return execute()
    scope.check()
    future = NETWORK_POOL.submit(execute)
    try:
        while True:
            scope.check()
            try:
                return future.result(timeout=0.05)
            except FutureTimeout:
                if future.done():
                    raise
                continue
    finally:
        future.cancel()


def redact(value):
    secrets = [v for k, v in os.environ.items()
               if (k.startswith("TOKEN_") or k.endswith("API_KEY") or k == "POSTGRES_PASSWORD") and v]

    def clean(item):
        if isinstance(item, str):
            for secret in sorted(secrets, key=len, reverse=True):
                item = item.replace(secret, "[REDACTED]")
            return item
        if isinstance(item, dict):
            return {clean(k): clean(v) for k, v in item.items()}
        if isinstance(item, list):
            return [clean(v) for v in item]
        return item

    return clean(value)


def fit_context(context: dict, max_bytes: int) -> dict:
    """Сначала удаляет целые пары истории, затем наименее релевантные факты и документы."""
    while len(json.dumps(context, ensure_ascii=False, default=str).encode()) > max_bytes:
        if context["history"]:
            del context["history"][:2]
        elif context["memory"]:
            context["memory"].pop()
        elif context["sources"]:
            context["sources"].pop()
        else:
            raise InputBudgetExceeded()
    return context


def filter_reasoning(pieces):
    """Скрывает блоки рассуждений и отдельные теги, даже если они разделены между фрагментами потока."""
    tags = ("<think>", "</think>")
    pending = ""
    depth = 0
    for piece in pieces:
        pending += piece
        while pending:
            start = pending.find("<")
            if start == -1:
                if not depth:
                    yield pending
                pending = ""
                break
            if start:
                if not depth:
                    yield pending[:start]
                pending = pending[start:]
            if pending.startswith(tags[0]):
                depth += 1
                pending = pending[len(tags[0]):]
            elif pending.startswith(tags[1]):
                depth = max(0, depth - 1)
                pending = pending[len(tags[1]):]
            elif any(tag.startswith(pending) for tag in tags):
                break
            else:
                if not depth:
                    yield pending[0]
                pending = pending[1:]
    # Незавершенный управляющий тег или блок рассуждений не выдается пользователю.


def filter_citations(pieces, sources: list[dict]):
    """Проверяет ссылки, даже если провайдер разделил ссылку между фрагментами потока."""
    allowed = {(source["document_id"], str(source["version"])) for source in sources}
    pending = ""
    for piece in pieces:
        pending += piece
        while pending:
            start = pending.find("[")
            if start == -1:
                yield pending
                pending = ""
                break
            if start:
                yield pending[:start]
                pending = pending[start:]
            end = pending.find("]")
            if end == -1:
                break
            candidate, pending = pending[:end + 1], pending[end + 1:]
            match = re.fullmatch(r"\[([\w-]+) v(\d+)\]", candidate)
            if match is None or match.groups() in allowed:
                yield candidate
    if pending and not pending.startswith("["):
        yield pending
