"""Учет токенов провайдера для каждого запроса. При отсутствии статистики число токенов неизвестно."""
import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation

current_usage = ContextVar("current_usage", default=None)
PRICE_NAMES = {"llm_input": "LLM_INPUT_USD_PER_MILLION", "llm_output": "LLM_OUTPUT_USD_PER_MILLION",
               "embedding": "EMBEDDING_USD_PER_MILLION"}


class UsageLedger:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []
        self.closed = False
        self.summary = None

    def begin(self, kind, model):
        with self.lock:
            if self.closed:
                return None
            self.calls.append({"kind": kind, "model": model, "usage": None})
            return len(self.calls) - 1

    def end(self, call_id, usage):
        with self.lock:
            if not self.closed and call_id is not None:
                self.calls[call_id]["usage"] = usage

    def finalize(self):
        with self.lock:
            if self.summary is not None:
                return self.summary
            self.closed = True
            totals = {"llm": {"input_tokens": 0, "output_tokens": 0},
                      "embedding": {"input_tokens": 0, "output_tokens": 0}}
            reported = 0
            for call in self.calls:
                usage = call["usage"] or {}
                inputs = usage.get("prompt_tokens", usage.get("input_tokens"))
                outputs = 0 if call["kind"] == "embedding" else usage.get("completion_tokens", usage.get("output_tokens"))
                if type(inputs) is int and inputs >= 0 and type(outputs) is int and outputs >= 0:
                    reported += 1
                    totals[call["kind"]]["input_tokens"] += inputs
                    totals[call["kind"]]["output_tokens"] += outputs
            prices = {}
            pricing_errors = []
            for name, env in PRICE_NAMES.items():
                raw = os.getenv(env, "").strip()
                try:
                    price = Decimal(raw) if raw else None
                    if price is not None and (not price.is_finite() or price < 0):
                        raise InvalidOperation
                except InvalidOperation:
                    price = None
                    pricing_errors.append(env)
                prices[name] = price
            quantities = {"llm_input": totals["llm"]["input_tokens"],
                          "llm_output": totals["llm"]["output_tokens"],
                          "embedding": totals["embedding"]["input_tokens"]}
            complete = reported == len(self.calls)
            priced = complete and bool(self.calls) and not pricing_errors and all(prices[key] is not None for key, n in quantities.items() if n)
            cost = sum(Decimal(n) * (prices[key] or Decimal(0)) / 1_000_000 for key, n in quantities.items()) if priced else None
            self.summary = {"calls": len(self.calls), "reported_calls": reported, "complete": complete,
                            **totals, "cost_usd": str(cost) if cost is not None else None, "pricing_errors": pricing_errors,
                            "prices_usd_per_million": {key: str(value) if value is not None else None for key, value in prices.items()}}
            return self.summary


@contextmanager
def metered(kind, model):
    ledger = current_usage.get()
    call_id = ledger.begin(kind, model) if ledger else None
    result = {}
    try:
        yield result
    finally:
        if ledger:
            ledger.end(call_id, result.get("usage"))
