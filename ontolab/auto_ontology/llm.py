"""Structured-output calls to an OpenAI model, with token counts kept for the run report.

Configured like the rest of the lab (LLM_MODEL, LLM_API_KEY, LLM_BASE_URL in .env). AUTO_ONTOLOGY_REASONING sets
the reasoning effort for these calls (default "low": extraction and naming do not need long reasoning).
"""

from __future__ import annotations

import os
import threading
from typing import Protocol, TypeVar

from pydantic import BaseModel

from ..llm.base import LLMError

T = TypeVar("T", bound=BaseModel)


class StructuredLLM(Protocol):
    model: str

    def parse(self, system: str, user: str, schema: type[T]) -> T: ...


class Usage:
    def __init__(self):
        self.calls = self.input_tokens = self.output_tokens = 0
        self._lock = threading.Lock()

    def add(self, input_tokens: int, output_tokens: int) -> None:
        with self._lock:
            self.calls += 1
            self.input_tokens += input_tokens
            self.output_tokens += output_tokens

    def as_dict(self) -> dict:
        return {"calls": self.calls, "input_tokens": self.input_tokens, "output_tokens": self.output_tokens}


class OpenAIStructured:
    def __init__(self, model: str, api_key: str, base_url: str | None = None, reasoning_effort: str | None = "low"):
        from openai import OpenAI  # imported here so the lab still starts if the package is missing

        self.model = model
        self.reasoning_effort = reasoning_effort
        self.usage = Usage()
        self._client = OpenAI(api_key=api_key, base_url=base_url or None, timeout=180.0, max_retries=2)

    def parse(self, system: str, user: str, schema: type[T]) -> T:
        kwargs = {"reasoning": {"effort": self.reasoning_effort}} if self.reasoning_effort else {}
        try:
            response = self._client.responses.parse(
                model=self.model, input=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                text_format=schema, **kwargs)
        except Exception as exc:  # the SDK raises many kinds; the pipeline only needs to know the call failed
            raise LLMError(f"{type(exc).__name__}: {exc}") from None
        usage = getattr(response, "usage", None)
        self.usage.add(getattr(usage, "input_tokens", 0) or 0, getattr(usage, "output_tokens", 0) or 0)
        parsed = response.output_parsed
        if parsed is None:
            raise LLMError("The model returned no structured answer (it may have refused).")
        return parsed


def make_structured_llm() -> OpenAIStructured:
    env = os.environ
    if (env.get("LLM_PROVIDER") or "").strip().lower() == "mock":
        raise LLMError("Ontology generation needs a real OpenAI model; LLM_PROVIDER is 'mock'.")
    model = (env.get("AUTO_ONTOLOGY_MODEL") or env.get("LLM_MODEL") or "").strip()
    key = (env.get("LLM_API_KEY") or env.get("OPENAI_API_KEY") or "").strip()
    if not model or not key:
        raise LLMError("Set LLM_MODEL and LLM_API_KEY in .env to generate an ontology.")
    effort = (env.get("AUTO_ONTOLOGY_REASONING") or "low").strip() or None
    return OpenAIStructured(model, key, env.get("LLM_BASE_URL", "").strip() or None, None if effort == "none" else effort)
