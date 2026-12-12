"""Thin wrapper over the Anthropic Messages API with usage accounting.

- Model and effort come from env (PLANNER_MODEL, PLANNER_EFFORT) with defaults below.
- Server-side refusal fallbacks are enabled where the model supports them (beta
  `server-side-fallback-2026-07-01`, `fallbacks="default"`); Haiku 5.5 has none.
- Every call returns a usage record so traces and usage_report.md can be built exactly.
"""
from __future__ import annotations

import json
import os
import time

import anthropic

DEFAULT_MODEL = os.environ.get("PLANNER_MODEL", "claude-haiku-5-5")
DEFAULT_EFFORT = os.environ.get("PLANNER_EFFORT", "medium")
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Server-side refusal fallbacks exist for these models only (not Haiku 5.5).
FALLBACK_MODELS = {"claude-sonnet-5-5", "claude-opus-5-5", "claude-opus-5", "claude-fable-5-2", "claude-fable-5-1"}

# USD per million tokens: input, output, cache read, cache write (5-minute TTL = 1.25x input).
PRICES = {
    "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50),
    "claude-opus-5-5": (4.00, 20.00, 0.20, 5.00),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-sonnet-5": (2.00, 10.00, 0.20, 2.50),
}


class LLMError(RuntimeError):
    pass


def cost_usd(u: dict) -> float:
    p = PRICES.get(u["model"])
    if not p:
        return 0.0
    return (u["input_tokens"] * p[0] + u["output_tokens"] * p[1]
            + u["cache_read_input_tokens"] * p[2] + u["cache_creation_input_tokens"] * p[3]) / 1e6


def usage_record(resp, purpose: str, started: float) -> dict:
    u = resp.usage
    rec = {
        "purpose": purpose,
        "model": resp.model,
        "input_tokens": u.input_tokens or 0,
        "output_tokens": u.output_tokens or 0,
        "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
        "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
        "stop_reason": resp.stop_reason,
        "seconds": round(time.time() - started, 2),
        "request_id": getattr(resp, "_request_id", None),
    }
    rec["cost_usd"] = round(cost_usd(rec), 6)
    return rec


class LLM:
    def __init__(self, model: str = DEFAULT_MODEL, effort: str = DEFAULT_EFFORT) -> None:
        self.model = model
        self.effort = effort
        self.client = anthropic.Anthropic(max_retries=4)

    def create(self, purpose: str, **kwargs):
        """One Messages call. Returns (response, usage_record)."""
        kwargs.setdefault("model", self.model)
        oc = kwargs.setdefault("output_config", {})
        oc.setdefault("effort", self.effort)
        started = time.time()
        if kwargs["model"] in FALLBACK_MODELS:
            resp = self.client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kwargs)
        else:
            resp = self.client.beta.messages.create(**kwargs)
        rec = usage_record(resp, purpose, started)
        if resp.stop_reason == "refusal":
            cat = getattr(resp.stop_details, "category", None) if resp.stop_details else None
            raise LLMError(f"refusal (category={cat}) on {purpose}")
        if resp.stop_reason == "max_tokens":
            raise LLMError(f"max_tokens reached on {purpose}")
        return resp, rec

    def structured(self, content, schema: dict, purpose: str, max_tokens: int = 8000,
                   system: str | None = None) -> tuple[dict, dict]:
        kwargs = dict(max_tokens=max_tokens, messages=[{"role": "user", "content": content}],
                      output_config={"format": {"type": "json_schema", "schema": schema}})
        if system:
            kwargs["system"] = system
        resp, rec = self.create(purpose, **kwargs)
        text = next(b.text for b in resp.content if b.type == "text")
        return json.loads(text), rec
