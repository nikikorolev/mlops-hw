"""Regressions for the defects found during the assignment audit."""
import json
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from nimbus.agent.runtime import (
    AgentCancelled, AgentTimedOut, InputBudgetExceeded, RequestBudget,
    budget, filter_citations, fit_context, network_json, redact,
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
        assert planner.call_args.args[1] == {"question": context["question"]}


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


def test_citation_filter_handles_split_stream():
    sources = [{"document_id": "upload_limits", "version": 2}]
    answer = "".join(filter_citations([
        "Правило [upload_", "limits v2]. [imported_access_note v", "1] [upload_limits v999]"], sources))
    assert answer == "Правило [upload_limits v2].  "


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
        assert "не нашёл оснований" in "".join(stream_answer(context, ""))
        generator.assert_not_called()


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
