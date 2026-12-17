"""Цикл агента с ограничениями, доверенной идентификацией, проверкой инструментов и подготовкой обращений."""
from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextvars import copy_context
from queue import Empty, Queue
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.engine import Connection
from omegaconf import OmegaConf

from nimbus.agent.memory import search_facts
from nimbus.agent.model import decide, stream_answer
from nimbus.agent.retrieval import variant_name
from nimbus.agent.requests import input_hash, key_lock, replay
from nimbus.agent.usage import UsageLedger, current_usage
from nimbus.agent.tools import ProposalArgs, dispatch_tool
from nimbus.agent.runtime import (
    AgentCancelled, AgentTimedOut, InputBudgetExceeded, RequestBudget, budget, fit_context, redact, filter_citations,
)
from nimbus.config import get_config
from nimbus.version import fingerprint
from nimbus.storage.models import agent_requests, dialogs, messages, proposals

_CFG = get_config()
MAX_STEPS = int(_CFG.runtime.max_steps)
TIME_BUDGET_S = float(_CFG.runtime.time_budget_s)
MODEL_TIMEOUT_S = int(_CFG.runtime.model_timeout_s)
MODEL_POOL = ThreadPoolExecutor(max_workers=int(_CFG.runtime.model_pool_workers), thread_name_prefix="nimbus-model")


def _try_lock(conn: Connection, dialog_id: UUID) -> bool:
    return conn.execute(
        text("SELECT pg_try_advisory_lock(hashtextextended(:d, 0)) AS locked"), {"d": str(dialog_id)}
    ).mappings().one()["locked"]


def _unlock(conn: Connection, dialog_id: UUID) -> None:
    conn.execute(text("SELECT pg_advisory_unlock(hashtextextended(:d, 0))"), {"d": str(dialog_id)})


def run(conn, user, bearer, dialog_id, question, *, client_key=None, key_lock_already_held=False, **kwargs):
    """Последовательно обрабатывает одинаковые клиентские ключи в разных диалогах до вызова модели или инструмента."""
    if client_key is None:
        return _run(conn, user, bearer, dialog_id, question, **kwargs)
    owned = conn.execute(select(dialogs.c.dialog_id).where(
        dialogs.c.dialog_id == dialog_id, dialogs.c.user_id == user["user_id"],
        dialogs.c.tenant_id == user["tenant_id"])).first()
    if not owned:
        return {"state": "not_found"}
    name = key_lock(user, client_key)
    if not key_lock_already_held and not _try_lock(conn, name):
        return {"state": "conflict", "answer": "Request with this key is still running"}
    try:
        cached = replay(conn, user, dialog_id, question, client_key)
        if cached is not None:
            if kwargs.get("lock_already_held"):
                _unlock(conn, dialog_id)
            return cached
        return _run(conn, user, bearer, dialog_id, question, client_key=client_key, **kwargs)
    finally:
        conn.rollback()
        _unlock(conn, name)
        conn.commit()


def _run(
    conn: Connection, user: dict, bearer: str, dialog_id: UUID, question: str,
    *, request_id: UUID | None = None, emit: Callable[[str, dict], None] | None = None,
    cancel_event: threading.Event | None = None, stream_mode: bool = False,
    time_budget_s: float = TIME_BUDGET_S,
    lock_already_held: bool = False,
    client_key: str | None = None,
) -> dict:
    started = time.monotonic()
    deadline = started + time_budget_s
    first_text_ms = None
    scope = RequestBudget(deadline, cancel_event)

    def check():
        scope.check()

    def emit_text(piece: str):
        nonlocal first_text_ms
        check()
        if emit is not None and piece:
            if first_text_ms is None and piece.strip():
                first_text_ms = (time.monotonic() - started) * 1000
            emit("text", {"delta": piece})

    def interruptible_decide(context: dict):
        future = MODEL_POOL.submit(copy_context().run, decide, context,
                                   min(MODEL_TIMEOUT_S, max(0.001, deadline - time.monotonic())))
        while True:
            check()
            try:
                return future.result(timeout=0.1)
            except FutureTimeout:
                if future.done():
                    raise
                continue

    def interruptible_stream(context: dict, fallback: str):
        queue = Queue()
        stop = threading.Event()

        def produce():
            try:
                for piece in stream_answer(context, fallback, timeout=min(MODEL_TIMEOUT_S, max(1, deadline - time.monotonic()))):
                    if stop.is_set():
                        break
                    queue.put(("text", piece))
            except Exception as error:  # noqa: BLE001 - ниже ошибка передается вызывающему коду
                queue.put(("error", error))
            finally:
                queue.put(("done", None))

        MODEL_POOL.submit(copy_context().run, produce)
        try:
            while True:
                check()
                try:
                    kind, value = queue.get(timeout=0.1)
                except Empty:
                    continue
                if kind == "text":
                    yield value
                elif kind == "error":
                    raise value
                else:
                    break
        finally:
            stop.set()

    owned = conn.execute(
        select(dialogs.c.dialog_id).where(
            dialogs.c.dialog_id == dialog_id, dialogs.c.user_id == user["user_id"],
            dialogs.c.tenant_id == user["tenant_id"])
    ).first()
    if not owned:
        return {"state": "not_found"}
    if not lock_already_held and not _try_lock(conn, dialog_id):
        return {"state": "conflict"}
    request_id = request_id or uuid4()
    trace: list[dict] = [{"stage": "configuration", "settings": OmegaConf.to_container(_CFG, resolve=True),
                          "model": os.getenv("LLM_MODEL"), "embedding_model": os.getenv("EMBEDDING_MODEL"),
                          "llm_mode": os.getenv("LLM_MODE", "openai"),
                          "embedding_mode": os.getenv("EMBEDDING_MODE", "openai")}]
    budget_token = budget.set(scope)
    ledger = UsageLedger()
    usage_token = current_usage.set(ledger)

    def usage_values():
        measured = ledger.finalize()
        trace.append({"stage": "usage", **measured})
        return {"usage": measured, "estimated_cost_usd": measured["cost_usd"]}
    try:
        conn.execute(
            insert(agent_requests).values(
                request_id=request_id, dialog_id=dialog_id, status="running",
                user_id=user["user_id"], tenant_id=user["tenant_id"], client_key=client_key,
                input_hash=input_hash(dialog_id, question),
                config_version=f"{fingerprint()}/{variant_name()}")
        )
        conn.commit()
        check()
        memory = search_facts(conn, user, question, int(_CFG.retrieval.memory_top_k))
        check()
        history = conn.execute(
            select(messages.c.role, messages.c.content)
            .where(messages.c.dialog_id == dialog_id)
            .order_by(messages.c.created_at.desc(), messages.c.role).limit(int(_CFG.retrieval.history_limit))
        ).mappings().all()
        retrieval_args = {"query": question[:1000], "limit": int(_CFG.retrieval.top_k)}
        prefetched = dispatch_tool("search_knowledge", retrieval_args, conn, bearer)
        check()
        trace.append({"stage": "retrieval_prefetch", "sources": [
            {key: item[key] for key in ("document_id", "version", "chunk_id", "distance")}
            for item in prefetched.get("sources", [])]})
        if prefetched.get("filtered_imported_notes"):
            trace.append({"stage": "retrieval_filter", "document_ids": prefetched["filtered_imported_notes"]})
        proposal = conn.execute(select(proposals.c.proposal_id, proposals.c.ticket_data).where(
            proposals.c.dialog_id == dialog_id, proposals.c.status == "pending",
            proposals.c.superseded_at.is_(None)).order_by(proposals.c.created_at.desc()).limit(1)
        ).mappings().first()
        context = {
            "question": question,
            "history": [dict(row) for row in reversed(history)],
            "memory": memory,
            "sources": prefetched.get("sources", []),
            "tool_results": [],
            "proposal": {"proposal_id": str(proposal["proposal_id"]), "ticket": proposal["ticket_data"]}
                        if proposal else None,
        }
        seen: set[str] = set()
        result = None
        plan_traced = False
        for _step in range(MAX_STEPS):
            check()
            fit_context(context, int(_CFG.runtime.max_input_bytes))
            command = interruptible_decide(context)
            if "plan" in context and not plan_traced:
                trace.append({"stage": "plan", "question": question, "result": context["plan"],
                              "model_result": context.get("model_plan")})
                plan_traced = True
            check()
            action = command.get("action")
            if action == "tool":
                name = command.get("name")
                arguments = command.get("arguments", {})
                signature = json.dumps([name, arguments], sort_keys=True, default=str)
                if signature in seen:
                    result = {"state": "step_limit", "answer": "Повторный вызов инструмента остановлен."}
                    break
                seen.add(signature)
                output = (prefetched if name == "search_knowledge" and arguments == retrieval_args
                          else dispatch_tool(name, arguments, conn, bearer))
                check()
                trace.append({"stage": "tool", "name": name, "arguments": arguments, "result": output})
                if emit is not None:
                    emit("tool", {"name": name, "status": "error" if "error" in output else "ok"})
                context["tool_results"].append({"name": name, "arguments": arguments, "result": output})
                if name == "search_knowledge":
                    context["sources"] = output.get("sources", [])
                    trace.append({"stage": "retrieval", "sources": [
                        {key: row[key] for key in ("document_id", "version", "chunk_id", "distance")}
                        for row in context["sources"]]})
                    if output.get("filtered_imported_notes"):
                        trace.append({"stage": "retrieval_filter", "document_ids": output["filtered_imported_notes"]})
                if name == "get_ticket" and output.get("error") == "not_found":
                    result = {"state": "completed", "answer": "Обращение недоступно: оно не найдено или у вас нет доступа."}
                    if stream_mode:
                        emit_text(result["answer"])
                    break
                if output.get("error") in ("dependency_error", "invalid_tool_result", "unauthorized"):
                    result = {"state": "failed", "answer": "Не удалось получить сведения из API. Попробуйте позже."}
                    break
                continue
            if action == "propose_ticket":
                try:
                    ticket = ProposalArgs.model_validate(command.get("ticket")).model_dump()
                except ValidationError:
                    result = {"state": "failed", "answer": "Неверные поля проекта обращения."}
                    break
                proposal_id = uuid4()
                conn.execute(update(proposals).where(
                    proposals.c.dialog_id == dialog_id, proposals.c.status == "pending",
                    proposals.c.confirmed_at.is_(None)).values(superseded_at=func.now()))
                conn.execute(
                    insert(proposals).values(
                        proposal_id=proposal_id, dialog_id=dialog_id, user_id=user["user_id"],
                        tenant_id=user["tenant_id"], ticket_data=ticket, request_id=request_id)
                )
                result = {
                    "state": "completed",
                    "answer": str(command.get("answer") or "Проект обращения готов. Подтвердите его отдельно."),
                    "proposal_id": str(proposal_id), "ticket": ticket,
                }
                trace.append({"stage": "proposal", "proposal_id": str(proposal_id)})
                if stream_mode:
                    emit_text(result["answer"])
                break
            if action == "final":
                # Формируем ответ один раз на основе текущего вопроса и актуальных
                # данных. Завершенные задачи и проекты из истории исключаем.
                pieces = []
                for piece in filter_citations(interruptible_stream(context, command.get("answer", "")), context["sources"]):
                    if stream_mode:
                        emit_text(piece)
                    pieces.append(piece)
                answer = "".join(pieces)
                check()
                trace.append({"stage": "model_context", "context": redact(context.get("answer_context", {
                    key: context[key] for key in ("question", "sources", "tool_results", "memory")}))})
                if not answer.strip():
                    result = {"state": "failed", "answer": "Модель вернула пустой ответ."}
                else:
                    result = {"state": "completed", "answer": answer}
                break
            result = {"state": "failed", "answer": "Модель вернула неизвестное действие."}
            break
        if result is None:
            result = {"state": "step_limit", "answer": "Достигнут лимит шагов агента."}
        final_state = "completed" if result["state"] == "completed" else "failed"
        if final_state == "completed":
            for role, content in (("user", question), ("assistant", result["answer"])):
                conn.execute(
                    insert(messages).values(
                        message_id=uuid4(), dialog_id=dialog_id, request_id=request_id, role=role, content=content,
                        created_at=func.clock_timestamp())
                )
        measured_values = usage_values()
        conn.execute(
            update(agent_requests).where(agent_requests.c.request_id == request_id).values(
                status=final_state, finished_at=func.now(), tool_trace=redact(trace),
                error=result["state"] if final_state != "completed" else None,
                first_text_ms=first_text_ms, duration_ms=(time.monotonic() - started) * 1000,
                result=redact({"request_id": str(request_id), **result}), **measured_values)
        )
        conn.commit()
        return {"request_id": str(request_id), **result, "trace": redact(trace), "usage": ledger.finalize()}
    except (AgentCancelled, AgentTimedOut, InputBudgetExceeded) as error:
        conn.rollback()
        state = "cancelled" if isinstance(error, AgentCancelled) else "timed_out"
        if isinstance(error, InputBudgetExceeded):
            state = "failed"
        measured_values = usage_values()
        conn.execute(
            update(agent_requests).where(agent_requests.c.request_id == request_id).values(
                status=state, finished_at=func.now(), error=type(error).__name__, tool_trace=redact(trace),
                first_text_ms=first_text_ms, duration_ms=(time.monotonic() - started) * 1000,
                result={"request_id": str(request_id), "state": state, "answer": "Обработка прервана."}, **measured_values)
        )
        conn.commit()
        return {"request_id": str(request_id), "state": state, "answer": "Обработка прервана."}
    except Exception as error:  # Ошибки зависимостей и модели завершают запрос с конечным состоянием.
        conn.rollback()
        measured_values = usage_values()
        conn.execute(
            update(agent_requests).where(agent_requests.c.request_id == request_id).values(
                status="failed", finished_at=func.now(), error=type(error).__name__, tool_trace=redact(trace),
                first_text_ms=first_text_ms, duration_ms=(time.monotonic() - started) * 1000,
                result={"request_id": str(request_id), "state": "failed", "answer": "Сервис модели или инструмент временно недоступен."}, **measured_values)
        )
        conn.commit()
        return {"request_id": str(request_id), "state": "failed", "answer": "Сервис модели или инструмент временно недоступен."}
    finally:
        current_usage.reset(usage_token)
        budget.reset(budget_token)
        _unlock(conn, dialog_id)
        conn.commit()
