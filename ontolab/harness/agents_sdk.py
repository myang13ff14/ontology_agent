"""The agent loop run by the OpenAI Agents SDK instead of our own runtime.

The SDK owns three things here: the loop (call the model, run the tools it asks
for, feed results back, repeat), the conversation memory (an SDK session per
conversation), and the model client.

It does not own the tools. Tools come from a *tool source*: anything with
`llm_tools(names)` and `execute(name, arguments, allowed=..., timeout_s=...)`.
Our ToolRegistry is one, so connecting an ontology means passing its registry:

    harness = AgentsSDKHarness(model="gpt-5.5", api_key=...)
    trace = harness.run("My laptop won't charge", instructions=prompt,
                        tools=workspace.registry, tool_names=names, conversation_id="abc")

Validation, timeouts, structured errors and the rules the case engine enforces all
stay in the tool source, so they hold whichever harness runs the loop.

The returned trace has the same shape as AgentRuntime.run, so the API and the web
interface work with either.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Protocol

MAX_RESULT_CHARS = 24000
NAME = "openai-agents-sdk"


class HarnessError(RuntimeError):
    """The SDK could not complete the run (missing key, model error, network)."""


class ToolSource(Protocol):
    def llm_tools(self, names: list[str], description_overrides: dict[str, str] | None = None) -> list[dict]: ...

    def execute(self, name: str, arguments: Any, allowed: list[str] | None = None, timeout_s: float | None = None) -> Any: ...


def sdk_version() -> str:
    from importlib.metadata import version
    return version("openai-agents")


class AgentsSDKHarness:
    def __init__(self, model: str | None = None, api_key: str | None = None, *, reasoning_effort: str | None = None,
                 tracing: bool | None = None, sdk_model: Any = None):
        """`sdk_model` replaces the OpenAI model with any SDK `Model` object; tests use it to run without a key."""
        self.model_name = model or os.environ.get("LLM_MODEL") or ""
        self._api_key = api_key or os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
        self._reasoning_effort = reasoning_effort or os.environ.get("LLM_REASONING_EFFORT")
        # The SDK can upload a trace of every run to the OpenAI dashboard. Off unless asked for.
        self._tracing = (os.environ.get("ONTOLAB_SDK_TRACING", "0") == "1") if tracing is None else tracing
        self._sdk_model = sdk_model
        self._sessions: dict[str, Any] = {}
        self._lock = threading.Lock()

    def describe(self) -> dict:
        return {"harness": NAME, "sdk_version": sdk_version(), "provider": "openai", "model": self.model_name,
                "api": "responses", "is_mock": False}

    # ------------------------------------------------------------ SDK objects

    def _model(self, name: str | None = None) -> Any:
        if self._sdk_model is not None:
            return self._sdk_model
        name = name or self.model_name
        if not name or not self._api_key:
            raise HarnessError("The OpenAI Agents SDK harness needs LLM_MODEL and LLM_API_KEY to be set.")
        from agents import AsyncOpenAI, OpenAIResponsesModel
        return OpenAIResponsesModel(model=name, openai_client=AsyncOpenAI(api_key=self._api_key))

    def _session(self, conversation_id: str | None) -> Any:
        """One SDK session per conversation: the SDK stores and replays the turns itself. In memory only."""
        if conversation_id is None:
            return None
        from agents import SQLiteSession
        with self._lock:
            if conversation_id not in self._sessions:
                self._sessions[conversation_id] = SQLiteSession(conversation_id)
            return self._sessions[conversation_id]

    def memory_items(self, conversation_id: str) -> list[dict]:
        """Everything the SDK session holds for a conversation: the items it replays to the model, oldest first."""
        with self._lock:
            session = self._sessions.get(conversation_id)
        if session is None:
            return []
        return [item if isinstance(item, dict) else item.model_dump() for item in asyncio.run(session.get_items())]

    def forget(self, conversation_id: str) -> None:
        with self._lock:
            self._sessions.pop(conversation_id, None)

    def _tools(self, source: ToolSource, names: list[str], records: list[dict], limits: dict) -> list[Any]:
        """Wrap each tool of the source as an SDK function tool. Every call is recorded for the trace."""
        from agents import FunctionTool

        def wrap(definition: dict) -> Any:
            name = definition["name"]

            async def invoke(_context: Any, raw_arguments: str) -> str:
                if len(records) >= limits["max_tool_calls"]:
                    return json.dumps({"error": {"code": "tool_budget_exhausted", "details": {}, "message":
                                                 "The tool-call budget is used up. Answer now from the results above."}})
                try:
                    arguments = json.loads(raw_arguments) if raw_arguments else {}
                except json.JSONDecodeError:
                    arguments = raw_arguments  # the source reports invalid_arguments
                invocation = await asyncio.to_thread(source.execute, name, arguments, names, limits["tool_timeout_s"])
                record = invocation.to_dict()
                record["index"] = len(records) + 1
                records.append(record)
                content = json.dumps(invocation.payload(), default=str)
                if len(content) > MAX_RESULT_CHARS:
                    content = content[:MAX_RESULT_CHARS] + "... [result truncated by the harness]"
                    record["truncated_for_llm"] = True
                return content

            # Not strict: our schemas have optional fields, which strict mode does not allow.
            return FunctionTool(name=name, description=definition["description"], params_json_schema=definition["input_schema"],
                                on_invoke_tool=invoke, strict_json_schema=False)

        return [wrap(d) for d in source.llm_tools(names)]

    # -------------------------------------------------------------------- run

    def run(self, question: str, *, instructions: str, tools: ToolSource, tool_names: list[str],
            conversation_id: str | None = None, agent_name: str = "Agent", config_key: str = "",
            max_tool_calls: int = 16, tool_timeout_s: float = 10.0, run_timeout_s: float = 180.0,
            ontology_version: str | None = None, model: str | None = None) -> dict:
        from agents import Agent, ModelSettings, RunConfig, Runner
        from agents.exceptions import AgentsException, MaxTurnsExceeded

        started = time.perf_counter()
        records: list[dict] = []
        limits = {"max_tool_calls": max_tool_calls, "tool_timeout_s": tool_timeout_s}
        settings = ModelSettings(parallel_tool_calls=False)  # tool calls write to the case in order
        if self._reasoning_effort and self._sdk_model is None:
            from openai.types.shared import Reasoning
            settings.reasoning = Reasoning(effort=self._reasoning_effort)
        agent = Agent(name=agent_name, instructions=instructions, model=self._model(model), model_settings=settings,
                      tools=self._tools(tools, tool_names, records, limits))
        session = self._session(conversation_id)

        async def go() -> Any:
            return await asyncio.wait_for(
                Runner.run(agent, question, session=session, max_turns=max_tool_calls + 4,
                           run_config=RunConfig(tracing_disabled=not self._tracing, workflow_name=agent_name)),
                timeout=run_timeout_s)

        final_answer, stop_reason, error, usage = "", "answered", None, None
        try:
            result = asyncio.run(go())
            final_answer = str(result.final_output or "")
            usage = result.context_wrapper.usage
        except asyncio.TimeoutError:
            stop_reason = "timeout"
        except MaxTurnsExceeded:
            stop_reason = "max_tool_calls"
        except AgentsException as exc:
            stop_reason, error = "llm_error", f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # the OpenAI client's own errors: authentication, rate limit, network
            if type(exc).__module__.split(".")[0] not in ("openai", "httpx", "httpx2", "httpcore"):
                raise
            stop_reason, error = "llm_error", f"{type(exc).__name__}: {exc}"

        node_ids, edge_ids = [], []
        for record in records:
            node_ids += [n for n in record["provenance"].get("node_ids", []) if n not in node_ids]
            edge_ids += [e for e in record["provenance"].get("edge_ids", []) if e not in edge_ids]
        remembered = len(asyncio.run(session.get_items())) if session is not None else 0
        return {
            "run_id": uuid.uuid4().hex[:12],
            "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "question": question, "config": config_key, "config_name": agent_name,
            "harness": NAME, "llm": {**self.describe(), **({"model": model} if model else {})}, "is_mock": False, "ontology_version": ontology_version,
            "terminology_version": None, "tools_available": list(tool_names),
            "final_answer": final_answer, "stop_reason": stop_reason, "error": error,
            "tool_calls": records, "llm_turns": [],
            "generated_sql": [r["generated_sql"] for r in records if r.get("generated_sql")],
            "subgraph": {"node_ids": node_ids, "edge_ids": edge_ids},
            "metrics": {
                "tool_call_count": len(records), "tool_error_count": sum(1 for r in records if not r["ok"]),
                "llm_turns": usage.requests if usage else 0,
                "input_tokens": usage.input_tokens if usage else 0, "output_tokens": usage.output_tokens if usage else 0,
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "tool_time_ms": round(sum(r["duration_ms"] for r in records), 1),
            },
            "limits": {"max_tool_calls": max_tool_calls, "run_timeout_s": run_timeout_s},
            "memory": {"session_items": remembered, "kept_by": "OpenAI Agents SDK session (in memory)"},
        }
