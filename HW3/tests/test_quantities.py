"""Проверки числовых выводов на границах, при разных единицах и изменении документов."""
from unittest.mock import patch

import pytest

from nimbus.agent.model import stream_answer
from nimbus.agent.quantities import file_size_answer


def document(limit="1024 МиБ", plan="Team", version=2):
    return {"document_id": "custom_upload_policy", "version": version,
            "text": f"Максимальный размер одного файла: {plan} — {limit}. Граница включается."}


@pytest.mark.parametrize("size,allowed", [
    ("1023 МиБ", True), ("1024 МиБ", True), ("1025 МиБ", False),
    ("1 ГиБ", True), ("1,001 ГиБ", False), ("1025 МБ", True),
    ("1.1 GB", False),
])
def test_comparison_respects_boundary_and_binary_decimal_units(size, allowed):
    result = file_size_answer(f"Можно ли загрузить файл {size} на Team?", [document()])
    assert result["calculation"]["allowed"] is allowed
    assert "[custom_upload_policy v2]" in result["text"]
    assert ("Загрузить такой файл нельзя" in result["text"]) is not allowed


def test_implicit_plan_uses_verified_account_instead_of_guessing():
    question = "Проверь фактический тариф. Можно ли загрузить файл 1300 МиБ?"
    docs = [document(), document("10240 МиБ", "Business")]
    assert file_size_answer(question, docs) is None
    assert file_size_answer(question, docs, account_plan="Team")["calculation"]["allowed"] is False
    assert file_size_answer(question, docs, account_plan="Business")["calculation"]["allowed"] is True
    assert file_size_answer("Можно загрузить файл 1300 МиБ на Unknown?", docs, account_plan="Team") is None


@pytest.mark.parametrize("limit,size,allowed", [
    ("768 МиБ", "769 МиБ", False), ("2048 МиБ", "1025 МиБ", True),
    ("1.5 ГиБ", "1536 МиБ", True), ("1.5 ГиБ", "1537 МиБ", False),
])
def test_changed_policy_and_new_plan_are_used_without_old_constants(limit, size, allowed):
    result = file_size_answer(f"Пройдёт ли файл размером {size} на Enterprise?",
                              [document(limit, "Enterprise", 7)])
    assert result["calculation"]["allowed"] is allowed
    assert "[custom_upload_policy v7]" in result["text"]
    assert limit in result["text"]


@pytest.mark.parametrize("question,sources", [
    ("Сколько версий файла размером 100 МиБ хранится на Team?", [document()]),
    ("Можно восстановить файл 100 МиБ на Team?", [document()]),
    ("Можно загрузить файл 1025 МиБ на Unknown?", [document()]),
    ("Можно загрузить файл 1025 МиБ на Team?", []),
    ("Можно загрузить файл 1025 МиБ на Team?", [document(), document("2048 МиБ", version=3)]),
    ("Можно загрузить файлы 500 МиБ и 2000 МиБ на Team?", [document()]),
    ("Можно загрузить файл 1025 МиБ на Team?", [{"text": "Квота хранилища: Team — 2000 МиБ."}]),
    ("Можно загрузить файл 1024 МиБ на Team?", [{"text": "Максимальный размер файла: Team — 1024 МиБ."}]),
])
def test_missing_or_ambiguous_evidence_is_not_a_comparison(question, sources):
    assert file_size_answer(question, sources) is None


def test_stream_does_not_ask_model_to_override_calculation_or_invent_status(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "Можно ли загрузить один файл размером 1025 МиБ на Team?",
               "sources": [document()], "memory": [], "tool_results": []}
    with patch("nimbus.agent.model.provider_stream") as generator, \
         patch("nimbus.agent.model.structured") as selector:
        text = "".join(stream_answer(context, ""))
    generator.assert_not_called()
    selector.assert_not_called()
    assert "1025 МиБ > 1024 МиБ" in text
    assert "нельзя" in text
    assert "статус" not in text.lower() and "инцидент" not in text.lower()
    assert context["answer_context"]["calculation"]["allowed"] is False


def test_status_is_reported_from_actual_tool_result(monkeypatch):
    monkeypatch.setenv("LLM_MODE", "openai")
    context = {"question": "Можно ли загрузить файл 1025 МиБ на Team и какой статус загрузки?",
               "sources": [document()], "memory": [], "tool_results": [{
                   "name": "get_service_status", "result": {
                       "service_id": "upload", "status": "degraded", "incident_id": "INC-999"}}]}
    text = "".join(stream_answer(context, ""))
    assert "нельзя" in text and "degraded" in text and "INC-999" in text
