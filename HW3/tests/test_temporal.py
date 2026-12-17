from unittest.mock import patch

import pytest

from nimbus.agent.model import stream_answer
from nimbus.agent.temporal import has_date, supports_date


@pytest.mark.parametrize("text,valid", [
    ("100 версий и 30 дней", False), ("Срок 90 дней", False),
    ("Запуск 2028-07-14", True), ("Запуск 14.07.2028", True),
    ("Запуск 14 июля 2028 года", True), ("Запуск 31.02.2028", False),
])
def test_calendar_dates_are_distinct_from_counts_and_durations(text, valid):
    assert has_date(text) is valid


def test_changed_document_with_an_actual_date_is_allowed():
    assert supports_date("Назови дату запуска нового клиента.", "Релиз нового клиента назначен на 14 июля 2028 года.")
    assert not supports_date("Назови дату запуска нового клиента.", "Хранится 100 версий файла.")


def test_missing_date_cannot_be_invented_from_file_versions(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "Напомни, на какую дату назначен релиз клиента?", "memory": [], "tool_results": [],
               "sources": [{"document_id": "history", "version": 1, "text": "Хранятся 100 версий, а не 100 дней."}]}
    with patch("nimbus.agent.model.structured") as selector, patch("nimbus.agent.model.provider_stream") as generator:
        answer = "".join(stream_answer(context, ""))
    assert "нет точной даты" in answer
    selector.assert_not_called()
    generator.assert_not_called()


def test_new_date_evidence_is_passed_to_the_real_answer_path(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    monkeypatch.setenv("LLM_MODEL", "test")
    context = {"question": "Когда выйдет новый клиент?", "memory": [], "tool_results": [],
               "sources": [{"document_id": "new_release", "version": 7, "text": "Запуск клиента — 14 июля 2028 года."}]}
    with patch("nimbus.agent.model.structured", return_value={"contains_answer": True}), \
         patch("nimbus.agent.model.provider_stream", return_value=iter(["14 июля 2028 года. [new_release v7] "])):
        answer = "".join(stream_answer(context, ""))
    assert "14 июля 2028" in answer and "нет точной даты" not in answer
