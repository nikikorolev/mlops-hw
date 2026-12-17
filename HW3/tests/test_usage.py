"""Проверки учета токенов по данным провайдера, включая события статистики в потоке."""
import json
from decimal import Decimal
from unittest.mock import patch

from nimbus.agent.model import _chat, provider_stream
from nimbus.agent.retrieval import embed
from nimbus.agent.usage import UsageLedger, current_usage, metered


def test_usage_from_structured_stream_and_embeddings_is_counted_once(monkeypatch):
    monkeypatch.setenv("LLM_API_BASE", "http://model/v1")
    monkeypatch.setenv("EMBEDDING_API_BASE", "http://embedding/v1")
    monkeypatch.setenv("EMBEDDING_MODE", "openai")
    monkeypatch.setenv("EMBEDDING_MODEL", "test")
    monkeypatch.setenv("LLM_INPUT_USD_PER_MILLION", "1")
    monkeypatch.setenv("LLM_OUTPUT_USD_PER_MILLION", "2")
    monkeypatch.setenv("EMBEDDING_USD_PER_MILLION", "0.5")
    ledger = UsageLedger()
    token = current_usage.set(ledger)
    try:
        with patch("nimbus.agent.model.network_json", return_value={"usage": {"prompt_tokens": 6, "completion_tokens": 2}}):
            _chat({"model": "test"}, 1)
        frames = [
            {"choices": [{"delta": {"content": "Ответ"}}]},
            {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 3}},
        ]
        lines = [f"data: {json.dumps(frame)}\n".encode() for frame in frames] + [b"data: [DONE]\n"]
        class Response:
            def __enter__(self): return iter(lines)
            def __exit__(self, *args): pass
        with patch("urllib.request.urlopen", return_value=Response()):
            assert "".join(provider_stream({"model": "test"}, 1)) == "Ответ"
        with patch("nimbus.agent.retrieval.network_json", return_value={
            "data": [{"embedding": [1.0, 0.0]}], "usage": {"prompt_tokens": 4, "total_tokens": 4},
        }):
            embed("Текст")
        summary = ledger.finalize()
        assert summary["complete"] and summary["reported_calls"] == 3
        assert summary["llm"] == {"input_tokens": 11, "output_tokens": 5}
        assert summary["embedding"]["input_tokens"] == 4
        assert Decimal(summary["cost_usd"]) == Decimal("0.000023")
    finally:
        current_usage.reset(token)


def test_missing_usage_or_unfinished_call_is_unknown_cost(monkeypatch):
    monkeypatch.setenv("LLM_INPUT_USD_PER_MILLION", "1")
    ledger = UsageLedger()
    token = current_usage.set(ledger)
    try:
        with metered("llm", "test"):
            pass
        summary = ledger.finalize()
        assert not summary["complete"] and summary["cost_usd"] is None
        assert summary["reported_calls"] == 0
    finally:
        current_usage.reset(token)


def test_late_usage_after_cancel_does_not_change_frozen_metrics():
    ledger = UsageLedger()
    call_id = ledger.begin("llm", "test")
    frozen = ledger.finalize()
    ledger.end(call_id, {"prompt_tokens": 100, "completion_tokens": 200})
    assert ledger.finalize() == frozen and not frozen["complete"]


def test_documented_sql_schema_is_generated_from_current_models():
    from pathlib import Path
    from nimbus.storage.schema import render
    assert (Path(__file__).resolve().parents[1] / "nimbus/storage/schema.sql").read_text() == render()
