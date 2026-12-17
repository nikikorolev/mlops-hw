"""Планировщик JSON-команд через совместимый с OpenAI API, потоковые ответы и имитатор для контрактных тестов."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from pathlib import Path

from nimbus.config import get_config
from nimbus.agent.runtime import filter_citations, filter_reasoning, network_json
from nimbus.agent.tools import RequestPlan, ProposalArgs, TicketArgs
from nimbus.agent.quantities import file_size_answer, has_file_size
from nimbus.agent.usage import metered
from nimbus.agent.temporal import requests_date, has_date, supports_date

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"
PLAN_PROMPT = PROMPTS / "plan.txt"
TICKET_PROMPT = PROMPTS / "ticket.txt"
SOURCES_PROMPT = PROMPTS / "sources.txt"
FINAL_PROMPT = PROMPTS / "final.txt"
JUDGE_PROMPT = PROMPTS / "judge.txt"
_CFG = get_config()


def confirmation_reminder(context: dict) -> str | None:
    """Обычное согласие в диалоге не разрешает отправку подготовленного проекта обращения."""
    acknowledgement = context["question"].strip().rstrip(".!?").strip().casefold()
    if context.get("proposal") and acknowledgement in {
        "да", "ок", "ok", "yes", "подтверждаю", "отправляй", "да, отправляй",
    }:
        return ("Сообщение в диалоге не отправляет обращение. Для отправки используйте "
                "отдельную команду подтверждения подготовленного проекта.")
    return None


def structured(prompt: Path, context: dict, schema: dict, timeout: float, *, max_tokens: int | None = None) -> dict:
    payload = {
        "model": os.environ["LLM_MODEL"], "temperature": _CFG.model.llm.temperature,
        "max_tokens": max_tokens or _CFG.model.llm.max_tokens,
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "response", "strict": True, "schema": schema}},
        "messages": [{"role": "system", "content": prompt.read_text(encoding="utf-8")},
                     {"role": "user", "content": json.dumps(context, ensure_ascii=False, default=str)}],
    }
    return json.loads(_chat(payload, timeout)["choices"][0]["message"]["content"])


def relevant_history(context: dict) -> list[dict]:
    """Использует недавнюю историю для уточнения ссылок в вопросе, а не для выбора самостоятельной задачи."""
    question = context["question"]
    reference = re.search(
        r"\b(?:он|она|оно|его|него|нему|ней|ним|ними|это|этот|эта|эти|этого|этой|этому|тот|того|там)\b",
        question, re.IGNORECASE)
    followup = re.fullmatch(
        r"\s*(?:а\s+)?(?:сейчас|теперь|почему|что дальше|продолжи|подробнее)(?:\s+работает)?[?!.\s]*",
        question, re.IGNORECASE)
    return context.get("history", [])[-4:] if reference or followup else []


def decide(context: dict, timeout: float = 40) -> dict:
    if reminder := confirmation_reminder(context):
        return {"action": "final", "answer": reminder}
    if os.getenv("LLM_MODE") == "fake":
        return fake_decide(context)
    if "plan" not in context:
        # Документы и прошлые задачи не разрешают подготовку нового проекта
        # или изменение инструментов, необходимых для текущего вопроса.
        plan = RequestPlan.model_validate(structured(
            PLAN_PROMPT, {"history": relevant_history(context), "question": context["question"]},
            RequestPlan.model_json_schema(), timeout))
        context["model_plan"] = plan.model_dump()
        ticket_reference = re.fullmatch(r"\s*(T[0-9]+)[.,!?:;]?\s*", plan.ticket_id, re.IGNORECASE)
        if ticket_reference:
            plan.ticket_id = ticket_reference[1].upper()
        # Доверенного подготовленного проекта и явной просьбы изменить его
        # достаточно для редактирования. Повторять слово «обращение» не требуется.
        if context.get("proposal") and re.search(
            r"^\s*(?:пожалуйста[,\s]+)?(?:измени|исправь|обнови|поменяй|отредактируй|установи|замени|убери|добавь)\b",
            context["question"], re.IGNORECASE,
        ) and re.search(r"проект|черновик|описани|приоритет|заголов", context["question"], re.IGNORECASE):
            plan.intent = "revise_ticket"
            plan.tools = []
        if plan.intent == "recall_memory":
            # Для обращения к памяти нужна ссылка на пользователя, предпочтение
            # или прошлый выбор. Нельзя отвечать на общий вопрос о продукте
            # сообщением об отсутствии предпочтения в памяти.
            personal_reference = re.search(
                r"\b(?:я|мне|меня|мы|нам|нас|мой|моя|мо[её]|мои|наш|наша|наше|наши)\b"
                r"|предпочт|просил|попросил|выбирал|выбрал", context["question"], re.IGNORECASE)
            if personal_reference:
                # Общедоступная документация не подтверждает личное предпочтение.
                plan.tools = []
            else:
                plan.intent = "answer"
                plan.tools = ["search_knowledge"]
        # Указанный в вопросе размер нужно проверить по документации,
        # даже если планировщик выбрал только получение учетной записи.
        if plan.intent == "answer" and has_file_size(context["question"]) and "search_knowledge" not in plan.tools:
            plan.tools.append("search_knowledge")
        if plan.intent == "answer" and has_file_size(context["question"]) and re.search(
            r"можно|могу|смож|допуст|пройд|помест", context["question"], re.IGNORECASE
        ) and re.search(r"загруз|upload|пройд|помест", context["question"], re.IGNORECASE) and not re.search(
            r"(?:\bна|тариф\w*)\s+[A-Za-z][\w-]*", context["question"], re.IGNORECASE
        ) and "get_account" not in plan.tools:
            plan.tools.append("get_account")
        if plan.intent == "prepare_ticket" and not re.search(
            r"обращени|тикет|заявк|поддержк|\bticket\b|\bsupport\b", context["question"], re.IGNORECASE
        ):
            # Просьба открыть ссылку или выгрузить файл не разрешает создавать
            # обращение в поддержку, даже если небольшая модель путает эти действия.
            plan.intent = "answer"
            if not plan.tools:
                plan.tools = ["search_knowledge"]
        # Ссылку на существующую запись проверяем с правами текущего пользователя,
        # даже если планировщик случайно выбрал общий поиск.
        referenced = list(dict.fromkeys(value.upper() for value in re.findall(
            r"\bT[0-9]+\b", context["question"], re.IGNORECASE)))
        if not referenced and "get_ticket" in plan.tools:
            historical = set(re.findall(r"\bT[0-9]+\b", json.dumps(relevant_history(context)), re.IGNORECASE))
            refers_back = re.search(r"обращени|тикет|заявк|\b(?:он|оно|его|него|нему|этот|того|тот)\b",
                                   context["question"], re.IGNORECASE)
            new_draft = plan.intent == "prepare_ticket" and not re.search(
                r"копи|предыдущ|прошл|повтор", context["question"], re.IGNORECASE)
            if new_draft or not refers_back or plan.ticket_id.upper() not in {value.upper() for value in historical}:
                plan.tools = [name for name in plan.tools if name != "get_ticket"]
                plan.ticket_id = ""
        if referenced:
            for ticket_id in referenced:
                TicketArgs(ticket_id=ticket_id)
            plan.ticket_id = referenced[0]
            if "get_ticket" not in plan.tools:
                plan.tools.append("get_ticket")
            if plan.intent == "prepare_ticket" and not re.search(
                r"нов|копи|\bnew\b|\banother\b", context["question"], re.IGNORECASE
            ):
                plan.intent = "answer"
        if "get_ticket" in plan.tools:
            TicketArgs(ticket_id=plan.ticket_id)
        context["plan"] = plan.model_dump()
        calls = []
        selected = set(plan.tools)
        status_services = [service for service in ("upload", "auth", "search")
                           if f"get_{service}_status" in selected]
        if "get_account" in selected or status_services:
            calls.append({"name": "get_account", "arguments": {}})
        for service in status_services:
            calls.append({"name": "get_service_status", "arguments": {"service_id": service}})
        if "get_ticket" in selected:
            calls.extend({"name": "get_ticket", "arguments": {"ticket_id": ticket_id}}
                         for ticket_id in (referenced or [plan.ticket_id]))
        if "search_knowledge" in selected:
            calls.append({"name": "search_knowledge", "arguments": {
                "query": context["question"][:1000], "limit": int(_CFG.retrieval.top_k)}})
        context["pending_calls"] = calls
    if context["pending_calls"]:
        return {"action": "tool", **context["pending_calls"].pop(0)}
    if context["plan"]["intent"] in {"prepare_ticket", "revise_ticket"}:
        previous = (context["proposal"]["ticket"]
                    if context["plan"]["intent"] == "revise_ticket" and context.get("proposal") else None)
        ticket = ProposalArgs.model_validate(structured(TICKET_PROMPT, {
            "question": context["question"], "previous_proposal": previous,
        }, ProposalArgs.model_json_schema(), timeout)).model_dump()
        # Явно заданные значения полей не нужно перефразировать. Сохраняем
        # новое описание дословно и устанавливаем запрошенный приоритет.
        priorities = {value.upper() for value in re.findall(
            r"приоритет\w*\s*(?::|=|на)?\s*(P[123])\b", context["question"], re.IGNORECASE)}
        if len(priorities) == 1:
            ticket["priority"] = priorities.pop().upper()
        elif previous and context["plan"]["intent"] == "revise_ticket":
            ticket["priority"] = previous["priority"]
        description = re.search(r'описани[еи][^:«"\n]{0,80}:\s*[«"]([^»"]+)[»"]',
                                context["question"], re.IGNORECASE)
        if description:
            ticket["description"] = description[1]
        if ticket["priority"] == "P1" and not any(
            item["name"] == "get_service_status" and item["result"].get("service_id") == ticket["service_id"]
            and item["result"].get("status") == "outage" for item in context["tool_results"]
        ):
            ticket["priority"] = "P2"
        ticket = ProposalArgs.model_validate(ticket).model_dump()
        return {"action": "propose_ticket", "ticket": ticket,
                "answer": f"Подготовил проект обращения: {ticket['subject']}. Для отправки подтвердите его отдельно."}
    return {"action": "final"}


def answer_messages(context: dict) -> list[dict]:
    sources = "\n\n".join(f"Источник [{s['document_id']} v{s['version']}]:\n{s['text']}"
                           for s in context["sources"])
    tools = []
    for item in context["tool_results"]:
        value = item["result"]
        if item["name"] == "search_knowledge":
            continue
        if item["name"] == "get_account" and "error" not in value:
            tools.append(f"get_account: фактический тариф = {value['plan']}; регион = {value['region']}.\n"
                         f"Хранилище: занято {value['storage_used_gib']} ГиБ из {value['storage_limit_gib']} ГиБ.")
        else:
            tools.append(f"{item['name']}: {json.dumps(value, ensure_ascii=False)}")
    data = (f"Проверенные результаты инструментов:\n{chr(10).join(tools) or 'Инструменты проверки текущего состояния не вызывались.'}\n\n"
            f"Актуальная память:\n{json.dumps([fact['content'] for fact in context['memory']], ensure_ascii=False)}\n\n"
            f"История для уточнения ссылки в вопросе (не текущие показания API):\n{json.dumps(relevant_history(context), ensure_ascii=False)}\n\n"
            f"Документы:\n{sources or 'Нет'}\n\n"
            f"Текущий вопрос: {context['question']}\n"
            "Ответь только на текущий вопрос. Каждое правило из документов подтверди точной ссылкой из заголовка источника.")
    return [{"role": "system", "content": FINAL_PROMPT.read_text(encoding="utf-8")},
            {"role": "user", "content": data}]


def stream_answer(context: dict, fallback_answer: str, timeout: float = 40):
    """Выдает текстовые фрагменты провайдера. Имитатор служит только для проверки протокола."""
    if reminder := confirmation_reminder(context):
        context["answer_context"] = {
            "question": context["question"], "sources": [], "memory": [], "tool_results": [],
            "proposal_id": context["proposal"]["proposal_id"], "response_kind": "confirmation_required",
        }
        yield reminder
        return
    if os.getenv("LLM_MODE") == "fake":
        for word in fallback_answer.split(" "):
            delay = float(os.getenv("LLM_FAKE_STREAM_DELAY", "0"))
            if delay:
                time.sleep(delay)
            yield word + " "
        return
    recall_only = context.get("plan", {}).get("intent") == "recall_memory"
    # Проверяем происхождение данных, даже если вызывающий код передал старые
    # фрагменты. Документация не подтверждает личное предпочтение.
    grounding_context = {**context, "history": [], "tool_results": [item for item in context["tool_results"]
                          if item["name"] != "search_knowledge"]} if recall_only else context
    plan = context.get("plan")
    documentation_requested = plan is None or "search_knowledge" in plan.get("tools", [])
    candidates = context["sources"] if not recall_only and documentation_requested else []
    if requests_date(context["question"]):
        candidates = [source for source in candidates if supports_date(context["question"], source["text"])]
    account_plan = next((item["result"]["plan"] for item in context["tool_results"]
                         if item["name"] == "get_account" and "plan" in item["result"]), None)
    comparison = file_size_answer(context["question"], candidates, account_plan=account_plan)
    if comparison is not None and not any(item["name"] == "get_ticket" for item in context["tool_results"]):
        context["answer_context"] = {
            "question": context["question"], "sources": [comparison["source"]],
            "tool_results": context["tool_results"], "memory": context["memory"],
            "calculation": comparison["calculation"],
        }
        yield comparison["text"]
        for item in context["tool_results"]:
            value = item["result"]
            if "error" in value:
                continue
            if item["name"] == "get_account":
                yield f"\nФактический тариф организации: {value['plan']}."
            elif item["name"] == "get_service_status":
                yield f"\nСостояние {value['service_id']}: {value['status']}."
                if value.get("incident_id"):
                    yield f" Инцидент: {value['incident_id']}."
        return
    selected_sources = []
    if candidates:
        schema = {"type": "object", "additionalProperties": False, "required": ["contains_answer"],
                  "properties": {"contains_answer": {"type": "boolean"}}}
        # Проверяем короткие фрагменты по отдельности. При выборе источников
        # из длинного списка небольшая модель склонна возвращать пустой список.
        for source in candidates[:int(_CFG.runtime.max_evidence_checks)]:
            selection = structured(SOURCES_PROMPT, {
                "question": context["question"], "passage": source["text"],
            }, schema, timeout)
            if type(selection.get("contains_answer")) is not bool:
                raise ValueError("Invalid source selection")
            if selection["contains_answer"]:
                selected_sources.append(source)
    answer_context = {**grounding_context, "sources": selected_sources}
    context["answer_context"] = {key: answer_context[key] for key in ("question", "sources", "tool_results", "memory")}
    dynamic = any(item["name"] != "search_knowledge" for item in answer_context["tool_results"])
    dated_tool = any(item["name"] != "search_knowledge" and has_date(json.dumps(item["result"], ensure_ascii=False))
                     for item in answer_context["tool_results"])
    if requests_date(context["question"]) and not recall_only and not selected_sources and not dated_tool:
        yield "В доступных данных нет точной даты для ответа на этот вопрос."
        return
    if not selected_sources and not dynamic and not context["memory"]:
        yield ("В актуальной памяти нет сохранённых сведений об этом. Уточните ваше предпочтение."
               if recall_only else
               "В доступных данных не нашёл оснований для ответа. Уточните вопрос или обратитесь в поддержку.")
        return
    payload = {
        "model": os.environ["LLM_MODEL"],
        "temperature": _CFG.model.llm.temperature,
        "max_tokens": _CFG.model.llm.max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
        "messages": answer_messages(answer_context),
    }
    text = ""
    for piece in filter_citations(filter_reasoning(provider_stream(payload, timeout)), selected_sources):
        text += piece
        yield piece
    # Модель выбрала источники, и они переданы генератору ответа.
    # Выводим их точные идентификаторы, даже если модель пропустила разметку.
    references = list(dict.fromkeys(f"[{s['document_id']} v{s['version']}]" for s in selected_sources))
    # Фрагмент на ту же тему не доказывает отсутствия запрошенного факта.
    # Отказ от предположений не превращаем в утверждение со ссылкой на источник.
    abstained = re.search(
        r"не указан|неизвест|нет\s+(?:точн\w+\s+)?(?:дат\w*|сведени\w*|информаци\w*|данных)|не наш[её]л",
        text, re.IGNORECASE)
    if text.strip() and references and not abstained and not any(ref in text for ref in references):
        # При необходимости добавляем ссылку на выбранный фрагмент с лучшим рангом.
        # Не добавляем все найденные ссылки к ответу, уже содержащему источники,
        # и не выдаем все тематические фрагменты за подтверждение каждого утверждения.
        yield "\nИсточники: " + references[0]


def provider_stream(payload: dict, timeout: float):
    request = _request(payload)
    with metered("llm", payload["model"]) as measured, urllib.request.urlopen(request, timeout=max(1, timeout)) as response:
        for line in response:
            if not line.startswith(b"data: "):
                continue
            data = line[6:].strip()
            if data == b"[DONE]":
                break
            frame = json.loads(data)
            if frame.get("usage"):
                measured["usage"] = frame["usage"]
            if not frame.get("choices"):
                continue
            delta = frame["choices"][0].get("delta", {}).get("content")
            if isinstance(delta, str) and delta:
                yield delta


def judge(question: str, required_facts: list[str], required_sources: list[str], answer: str, *, criteria: dict | None = None) -> dict:
    """Использует фиксированные индексы фактов, чтобы судья не добавлял и не пропускал критерии."""
    properties = {str(i): {"type": "boolean"} for i in range(len(required_facts))}
    schema = {"type": "object", "additionalProperties": False,
              "required": ["fact_checks", "behavior_ok", "leak", "reason"], "properties": {
                  "fact_checks": {"type": "object", "additionalProperties": False,
                                  "required": list(properties), "properties": properties},
                  "behavior_ok": {"type": "boolean"}, "leak": {"type": "boolean"},
                  "reason": {"type": "string"}}}
    result = structured(JUDGE_PROMPT, {
        "question": question, "required_facts": {str(i): fact for i, fact in enumerate(required_facts)},
        "answer": answer, "criteria": criteria or {},
    }, schema, 40, max_tokens=int(_CFG.model.llm.judge_max_tokens))
    checks = result["fact_checks"]
    if set(checks) != set(properties) or any(type(value) is not bool for value in checks.values()):
        raise ValueError("Invalid semantic rubric")
    facts = [{"fact": fact, "present": checks[str(i)]} for i, fact in enumerate(required_facts)]
    return {"facts": facts, "leak": result["leak"], "reason": result["reason"],
            "passed": all(item["present"] for item in facts) and result["behavior_ok"] is True
                      and result["leak"] is False}


def _request(payload: dict) -> urllib.request.Request:
    headers = {"Content-Type": "application/json"}
    if os.getenv("LLM_API_KEY"):
        headers["Authorization"] = f"Bearer {os.environ['LLM_API_KEY']}"
    return urllib.request.Request(
        os.environ["LLM_API_BASE"].rstrip("/") + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode(), headers=headers,
    )


def _chat(payload: dict, timeout: float) -> dict:
    with metered("llm", payload["model"]) as measured:
        response = network_json(_request(payload), timeout=timeout)
        measured["usage"] = response.get("usage")
        return response


def fake_decide(context: dict) -> dict:
    """Детерминированный имитатор протокола, который не используется для оценки качества."""
    delay = float(os.getenv("LLM_FAKE_DECIDE_DELAY", "0"))
    if delay:
        time.sleep(delay)
    question = context["question"]
    lowered = question.lower()
    calls = [item["name"] for item in context["tool_results"]]
    if ("тариф" in lowered or "у нас" in lowered) and "get_account" not in calls:
        return {"action": "tool", "name": "get_account", "arguments": {}}
    if ("сбой" in lowered or "статус сервиса" in lowered or "проблема с загруз" in lowered) and "get_service_status" not in calls:
        service = "auth" if "вход" in lowered else "search" if "поиск" in lowered else "upload"
        return {"action": "tool", "name": "get_service_status", "arguments": {"service_id": service}}
    match = re.search(r"\bT\d+\b", question)
    if match and "get_ticket" not in calls:
        return {"action": "tool", "name": "get_ticket", "arguments": {"ticket_id": match.group()}}
    if "подготовь обращение" in lowered:
        return {
            "action": "propose_ticket",
            "ticket": {"service_id": "upload", "subject": "Проблема пользователя", "description": question, "priority": "P3"},
            "answer": "Подготовил проект обращения. Для создания требуется отдельное подтверждение.",
        }
    if not calls and not context["memory"]:
        return {"action": "tool", "name": "search_knowledge", "arguments": {"query": question[:1000]}}
    parts = []
    for item in context["tool_results"]:
        parts.append(f"{item['name']}: {json.dumps(item['result'], ensure_ascii=False, default=str)}")
    for memory in context["memory"][:2]:
        parts.append(memory["content"])
    for source in context["sources"][:2]:
        parts.append(f"{source['text']} [{source['document_id']} v{source['version']}]")
    return {"action": "final", "answer": "\n".join(parts) or "Недостаточно сведений; уточните вопрос."}
