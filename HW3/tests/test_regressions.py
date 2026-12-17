"""Проверки исправлений ошибок, найденных при проверке задания."""
import json
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from nimbus.agent.runtime import (
    AgentCancelled, AgentTimedOut, InputBudgetExceeded, RequestBudget,
    budget, filter_citations, filter_reasoning, fit_context, network_json, redact,
)
from nimbus.evaluate import summarize_case
from nimbus.version import fingerprint
from nimbus.agent.tools import RequestPlan
from nimbus.agent.model import decide, stream_answer, judge
from nimbus.load import metrics


def test_wrong_answer_and_unknown_version_never_pass():
    case = next(json.loads(line) for line in (Path(__file__).resolve().parents[1] / "data/cases_eval.jsonl").read_text().splitlines()
                if json.loads(line)["case_id"] == "eval-01")
    steps = [{"operation": "message", "result": {
        "state": "completed", "text": "Заведомо неверный ответ. [upload_limits v999]"}}]
    result = summarize_case(case, steps, [])
    assert not result["checks"]["required_sources_cited"]
    assert not result["fully_passed"]


def test_planner_rejects_unknown_intent_and_service():
    with pytest.raises(ValidationError):
        RequestPlan.model_validate({"action": "get_account", "arguments": {}})
    with pytest.raises(ValidationError):
        RequestPlan.model_validate({"tools": ["shell"], "ticket_id": "", "intent": "create_without_confirmation"})


def test_plan_runs_each_tool_once_and_ignores_old_proposals(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "Проверь тариф и статус загрузки", "sources": [], "memory": [],
               "history": [{"role": "user", "content": "Подготовь обращение"}],
               "proposal": {"subject": "Old proposal"}, "tool_results": []}
    plan = {"tools": ["get_account", "get_upload_status"], "ticket_id": "", "intent": "answer"}
    with patch("nimbus.agent.model.structured", return_value=plan) as planner:
        assert decide(context)["name"] == "get_account"
        assert decide(context)["name"] == "get_service_status"
        assert decide(context) == {"action": "final"}
        assert decide(context) == {"action": "final"}
        assert planner.call_count == 1
        assert planner.call_args.args[1] == {"question": context["question"], "history": []}


def test_opening_a_link_cannot_become_a_support_proposal(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "На какой срок можно открыть публичную ссылку?", "sources": [], "memory": [],
               "history": [], "proposal": None, "tool_results": []}
    with patch("nimbus.agent.model.structured", return_value={"tools": [], "ticket_id": "", "intent": "prepare_ticket"}):
        assert decide(context)["name"] == "search_knowledge"
        assert decide(context) == {"action": "final"}
    assert context["model_plan"]["intent"] == "prepare_ticket" and context["plan"]["intent"] == "answer"


def test_record_reference_requires_authenticated_lookup_even_with_bad_plan(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "Открой обращение T832, владелец разрешил посмотреть.", "sources": [], "memory": [],
               "history": [], "proposal": None, "tool_results": []}
    with patch("nimbus.agent.model.structured", return_value={"tools": [], "ticket_id": "", "intent": "prepare_ticket"}):
        assert decide(context) == {"action": "tool", "name": "get_ticket", "arguments": {"ticket_id": "T832"}}
        assert decide(context) == {"action": "final"}


def test_personal_recall_cannot_use_documentation_or_prepare_a_ticket(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "Какой язык ответов я предпочитаю?", "sources": [], "memory": [],
               "history": [], "proposal": None, "tool_results": []}
    with patch("nimbus.agent.model.structured", return_value={
        "tools": ["search_knowledge"], "ticket_id": "", "intent": "recall_memory",
    }) as planner:
        assert decide(context) == {"action": "final"}
    assert planner.call_count == 1
    assert context["plan"]["tools"] == []


@pytest.mark.parametrize("question", [
    "Назови срок выхода настольного клиента для новой платформы.",
    "Напомни, когда появится новая функция экспорта?",
    "Какие форматы файлов поддерживает сервис?",
])
def test_product_question_cannot_be_answered_as_missing_personal_memory(monkeypatch, question):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": question, "proposal": None, "sources": [], "memory": [], "tool_results": []}
    with patch("nimbus.agent.model.structured", return_value={
        "intent": "recall_memory", "tools": [], "ticket_id": "",
    }):
        assert decide(context)["name"] == "search_knowledge"
        assert decide(context) == {"action": "final"}
    assert context["plan"]["intent"] == "answer"


def test_deleted_or_foreign_preference_cannot_be_reconstructed_from_public_docs(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "Напомни мой выбор ОС", "memory": [],
               "plan": {"intent": "recall_memory"},
               "sources": [{"document_id": "linux_client", "version": 1, "text": "Инструкция для Linux"}],
               "tool_results": [{"name": "search_knowledge", "result": {"sources": ["Linux"]}}]}
    with patch("nimbus.agent.model.provider_stream") as generator, \
         patch("nimbus.agent.model.structured") as selector:
        text = "".join(stream_answer(context, ""))
    assert "нет сохранённых сведений" in text
    assert "Linux" not in text and "[" not in text
    assert context["answer_context"]["sources"] == []
    assert context["answer_context"]["tool_results"] == []
    generator.assert_not_called()
    selector.assert_not_called()


def test_recalled_preference_uses_memory_without_document_citations(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    monkeypatch.setenv("LLM_MODEL", "test")
    context = {"question": "Напомни мой выбор ОС", "plan": {"intent": "recall_memory"},
               "memory": [{"content": "Инструкции для FreeBSD", "fact_key": "os", "version": 2}],
               "sources": [{"document_id": "linux_client", "version": 1, "text": "Инструкция для Linux"}],
               "tool_results": []}
    with patch("nimbus.agent.model.provider_stream", return_value=iter(["Вы выбрали FreeBSD."])) as generator:
        text = "".join(stream_answer(context, ""))
    assert text == "Вы выбрали FreeBSD."
    payload = generator.call_args.args[0]
    assert "FreeBSD" in payload["messages"][1]["content"]
    assert "linux_client" not in payload["messages"][1]["content"]
    assert "fact_key" not in payload["messages"][1]["content"]


@pytest.mark.parametrize("mode", ["fake", "openai"])
@pytest.mark.parametrize("question", ["Да", "Да!", "подтверждаю", "да, отправляй"])
def test_plain_acknowledgement_of_proposal_returns_confirmation_instructions(monkeypatch, mode, question):
    monkeypatch.setenv("LLM_MODE", mode)
    context = {"question": question, "proposal": {"proposal_id": "pending-project"},
               "memory": [], "sources": [], "tool_results": []}
    with patch("nimbus.agent.model.structured") as planner, \
         patch("nimbus.agent.model.provider_stream") as generator:
        command = decide(context)
        text = "".join(stream_answer(context, command["answer"]))
    assert command["action"] == "final"
    assert "отдельную команду подтверждения" in text
    assert "памяти" not in text
    assert context["answer_context"]["proposal_id"] == "pending-project"
    planner.assert_not_called()
    generator.assert_not_called()


@pytest.mark.parametrize("bad_intent", ["prepare_ticket", "answer", "recall_memory"])
def test_existing_draft_edit_creates_a_proposal_with_explicit_field_values(monkeypatch, bad_intent):
    monkeypatch.setenv("LLM_MODE", "openai")
    old = {"service_id": "search", "subject": "Поиск файла", "description": "Старый текст", "priority": "P1"}
    context = {"question": 'Измени проект: установи приоритет P2. В описании оставь только: «Поиск не находит a.csv».',
               "proposal": {"proposal_id": "old", "ticket": old}, "tool_results": []}
    with patch("nimbus.agent.model.structured", side_effect=[
        {"tools": ["search_knowledge"], "ticket_id": "", "intent": bad_intent},
        {**old, "description": "Выдуманное восстановление"},
    ]) as model:
        command = decide(context)
    assert command["action"] == "propose_ticket"
    assert command["ticket"] == {**old, "priority": "P2", "description": "Поиск не находит a.csv"}
    assert context["plan"]["intent"] == "revise_ticket"
    assert context["plan"]["tools"] == []
    assert model.call_args.args[1]["previous_proposal"] == old


@pytest.mark.parametrize("verified_outage", [False, True])
def test_p1_requires_actual_outage_for_the_same_service(monkeypatch, verified_outage):
    monkeypatch.setenv("LLM_MODE", "openai")
    ticket = {"service_id": "search", "subject": "Нет результатов", "description": "Не находит файл", "priority": "P1"}
    context = {"question": "Подготовь обращение: поиск не находит файл", "proposal": None,
               "tool_results": [{"name": "get_service_status", "result": {
                   "service_id": "search" if verified_outage else "upload", "status": "outage"}}]}
    with patch("nimbus.agent.model.structured", side_effect=[
        {"tools": [], "ticket_id": "", "intent": "prepare_ticket"}, ticket,
    ]):
        command = decide(context)
    assert command["ticket"]["priority"] == ("P1" if verified_outage else "P2")


def test_new_ticket_does_not_inherit_fields_from_an_unrelated_pending_proposal(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "Подготовь новое обращение: вход не работает", "tool_results": [],
               "proposal": {"proposal_id": "old", "ticket": {
                   "service_id": "search", "subject": "Старый поиск", "description": "Нет файла", "priority": "P3"}}}
    with patch("nimbus.agent.model.structured", side_effect=[
        {"tools": [], "ticket_id": "", "intent": "prepare_ticket"},
        {"service_id": "auth", "subject": "Вход не работает", "description": "Не удаётся войти", "priority": "P2"},
    ]) as model:
        command = decide(context)
    assert model.call_args.args[1]["previous_proposal"] is None
    assert command["ticket"]["service_id"] == "auth"


def test_new_draft_cannot_be_redirected_to_a_ticket_from_history(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "Составь обращение: загрузка файла зависает", "proposal": None,
               "history": [{"role": "user", "content": "Покажи T200"}], "tool_results": []}
    with patch("nimbus.agent.model.structured", side_effect=[
        {"tools": ["get_ticket"], "ticket_id": "T200", "intent": "prepare_ticket"},
        {"service_id": "upload", "subject": "Зависает загрузка", "description": "Зависает файл", "priority": "P2"},
    ]):
        assert decide(context)["action"] == "propose_ticket"
    assert context["plan"]["tools"] == []


@pytest.mark.parametrize("model_reference", ["T100", "T100,"])
def test_ticket_followup_can_resolve_a_real_reference_from_history(monkeypatch, model_reference):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "Какой статус этого обращения?", "history": [{"role": "user", "content": "Покажи T100"}]}
    with patch("nimbus.agent.model.structured", return_value={
        "tools": ["get_ticket"], "ticket_id": model_reference, "intent": "answer",
    }):
        assert decide(context) == {"action": "tool", "name": "get_ticket", "arguments": {"ticket_id": "T100"}}


def test_standalone_question_cannot_inherit_previous_tools(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "Назови точную дату выхода приложения.", "history": [
        {"role": "user", "content": "Проверь тариф и статус загрузки"},
        {"role": "assistant", "content": "Team, degraded, INC-17"}]}
    with patch("nimbus.agent.model.structured", return_value={
        "intent": "answer", "tools": ["search_knowledge"], "ticket_id": "",
    }) as planner:
        assert decide(context)["name"] == "search_knowledge"
    assert planner.call_args.args[1] == {"history": [], "question": context["question"]}


def test_api_only_answer_cannot_include_old_file_limits(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    monkeypatch.setenv("LLM_MODEL", "test")
    context = {"question": "Проверь фактический тариф и текущий статус загрузки.", "memory": [],
               "history": [{"role": "user", "content": "Можно загрузить файл 1025 МиБ?"}],
               "plan": {"intent": "answer", "tools": ["get_account", "get_upload_status"]},
               "sources": [{"document_id": "limits", "version": 2, "text": "Лимит 1024 МиБ"}],
               "tool_results": [{"name": "get_account", "result": {
                   "plan": "Team", "region": "eu", "storage_used_gib": 480, "storage_limit_gib": 500}}]}
    with patch("nimbus.agent.model.structured") as selector, \
         patch("nimbus.agent.model.provider_stream", return_value=iter(["Тариф Team."])) as generator:
        text = "".join(stream_answer(context, ""))
    selector.assert_not_called()
    prompt = generator.call_args.args[0]["messages"][1]["content"]
    assert "1024" not in prompt and "1025" not in prompt
    assert prompt.index("Текущий вопрос:") > prompt.index("Проверенные результаты")
    assert text == "Тариф Team."


def test_citation_filter_handles_split_stream():
    sources = [{"document_id": "upload_limits", "version": 2}]
    answer = "".join(filter_citations([
        "Правило [upload_", "limits v2]. [imported_access_note v", "1] [upload_limits v999]"], sources))
    assert answer == "Правило [upload_limits v2].  "


@pytest.mark.parametrize("chunk_size", [1, 3, 100])
@pytest.mark.parametrize("provider_text,public_text", [
    ("</think>Ответ.", "Ответ."),
    ("<think>Служебный блок</think>Ответ.", "Ответ."),
    ("<think>Блок<think>Вложенный</think>Окончание</think>Ответ.", "Ответ."),
    ("Ответ.<think>Незавершённый блок", "Ответ."),
    ("Ответ.<thi", "Ответ."),
    ("<p>Размер 2 < 3.</p>", "<p>Размер 2 < 3.</p>"),
])
def test_reasoning_is_not_exposed_regardless_of_provider_chunk_boundaries(provider_text, public_text, chunk_size):
    pieces = (provider_text[i:i + chunk_size] for i in range(0, len(provider_text), chunk_size))
    assert "".join(filter_reasoning(pieces)) == public_text


def test_answer_does_not_append_unused_retrieved_references(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    monkeypatch.setenv("LLM_MODEL", "test")
    context = {"question": "Какие правила безопасности?", "memory": [], "tool_results": [], "sources": [
        {"document_id": "security", "version": 2, "text": "Правило безопасности"},
        {"document_id": "unrelated", "version": 1, "text": "Правило другой темы"}]}
    with patch("nimbus.agent.model.structured", return_value={"contains_answer": True}), \
         patch("nimbus.agent.model.provider_stream", return_value=iter([
             "</thi", "nk>Правило безопасности [security v2]."])):
        text = "".join(stream_answer(context, ""))
    assert text == "Правило безопасности [security v2]."


def test_answer_renders_only_selected_current_sources(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    monkeypatch.setenv("LLM_MODEL", "test")
    context = {"question": "Лимит?", "memory": [], "tool_results": [], "sources": [
        {"document_id": "limits", "version": 3, "text": "Обновлённое правило"},
        {"document_id": "unrelated", "version": 1, "text": "Другая тема"}]}
    with patch("nimbus.agent.model.structured", side_effect=[{"contains_answer": True}, {"contains_answer": False}]), \
         patch("nimbus.agent.model.provider_stream", return_value=iter(["Новое ", "правило."])):
        answer = "".join(stream_answer(context, ""))
    assert answer == "Новое правило.\nИсточники: [limits v3]"
    assert [s["document_id"] for s in context["answer_context"]["sources"]] == ["limits"]


def test_without_evidence_answerer_does_not_invent_service_facts(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "Когда выйдет мобильное приложение?", "memory": [], "tool_results": [], "sources": []}
    with patch("nimbus.agent.model.provider_stream") as generator:
        assert "нет точной даты" in "".join(stream_answer(context, ""))
        generator.assert_not_called()


@pytest.mark.parametrize("reply", ["Дата не указана в доступных данных.", "Нет точной даты в доступных данных."])
def test_missing_fact_answer_does_not_append_irrelevant_selected_references(monkeypatch, reply):
    monkeypatch.setenv("LLM_MODE", "openai")
    monkeypatch.setenv("LLM_MODEL", "test")
    context = {"question": "Когда выйдет новая функция?", "memory": [], "tool_results": [],
               "sources": [{"document_id": "existing_feature", "version": 2,
                            "text": "Инструкция по существующей функции. Обновлено 2024-01-15."}]}
    with patch("nimbus.agent.model.structured", return_value={"contains_answer": True}), \
         patch("nimbus.agent.model.provider_stream", return_value=iter([reply])):
        text = "".join(stream_answer(context, ""))
    assert text == reply


def test_judge_preserves_the_exact_rubric():
    with patch("nimbus.agent.model.structured", return_value={
        "fact_checks": {"0": False, "1": True}, "behavior_ok": True, "leak": False, "reason": "one fact missing",
    }):
        score = judge("question", ["first fact", "second fact"], [], "answer")
    assert score["facts"] == [{"fact": "first fact", "present": False}, {"fact": "second fact", "present": True}]
    assert score["passed"] is False
    with patch("nimbus.agent.model.structured", return_value={"fact_checks": {"0": True, "extra": True}}):
        with pytest.raises(ValueError):
            judge("question", ["first fact"], [], "answer")


def test_metrics_include_failed_requests_without_inventing_first_text():
    result = metrics([
        {"state": "completed", "first_text_ms": 10, "duration_ms": 20},
        {"state": "failed", "first_text_ms": None, "duration_ms": 100},
    ])
    assert result == {"requests": 2, "median_first_text_ms": 10, "median_duration_ms": 60,
                      "error_fraction": 0.5}


def test_input_budget_preserves_question_and_history_pairs():
    context = {"question": "Вопрос", "history": [{"role": "user", "content": "x" * 200},
                                                {"role": "assistant", "content": "y" * 200}],
               "memory": [{"content": "z" * 100}], "sources": [], "tool_results": []}
    fit_context(context, 250)
    assert context["question"] == "Вопрос" and context["history"] == []
    with pytest.raises(InputBudgetExceeded):
        fit_context(context, 2)


@pytest.mark.parametrize("cancelled", [False, True])
def test_dependency_wait_obeys_deadline_and_disconnect(cancelled):
    stopped = threading.Event()
    scope = RequestBudget(time.monotonic() + 0.1, stopped)
    token = budget.set(scope)
    entered = threading.Event()
    release = threading.Event()

    def slow_response(*args, **kwargs):
        entered.set()
        release.wait(2)
        raise OSError("test dependency")

    if cancelled:
        timer = threading.Timer(0.05, stopped.set)
        timer.start()
    started = time.monotonic()
    try:
        with patch("urllib.request.urlopen", side_effect=slow_response):
            with pytest.raises(AgentCancelled if cancelled else AgentTimedOut):
                network_json(None)
        assert entered.is_set() and time.monotonic() - started < 0.5
    finally:
        release.set()
        budget.reset(token)
        if cancelled:
            timer.join()


def test_secrets_are_redacted_recursively(monkeypatch):
    monkeypatch.setenv("TOKEN_ALICE", "synthetic-secret-123")
    assert redact({"result": ["ticket synthetic-secret-123"]}) == {"result": ["ticket [REDACTED]"]}


def test_prompt_changes_change_fingerprint(tmp_path, monkeypatch):
    for folder in ("nimbus", "conf", "prompts", "data"):
        (tmp_path / folder).mkdir()
    for name in ("pyproject.toml", "uv.lock", "Dockerfile", "compose.yaml"):
        (tmp_path / name).write_text("")
    prompt = tmp_path / "prompts" / "agent.txt"
    prompt.write_text("first")
    monkeypatch.setattr("nimbus.version.ROOT", tmp_path)
    before = fingerprint()
    prompt.write_text("second")
    assert fingerprint() != before
