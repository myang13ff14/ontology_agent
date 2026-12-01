"""Test chat: a free conversation for trying out the agent workflow, memory and harness.

Unlike the Troubleshooting section, nothing here is tied to a case. You choose who
runs the loop (the built-in runtime or the OpenAI Agents SDK), which tools the agent
gets, how much it remembers and what its instructions are, then talk to it and look
at what it did and what it remembers.

A conversation keeps the settings it started with; changing them starts a new one.
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..agents.configs import CONFIGS, AgentConfig
from ..agents.memory import ConversationMemory
from ..agents.runtime import AgentRuntime
from ..errors import ToolError
from ..harness.agents_sdk import AgentsSDKHarness, HarnessError, sdk_version
from ..llm.base import LLMError
from ..llm.factory import describe, make_llm
from ..tools.generic import NoArgs
from ..tools.registry import Capability, ToolRegistry, ToolSpec

router = APIRouter(prefix="/sandbox", tags=["test chat"])
state: dict[str, Any] = {}

DEFAULT_PROMPT = ("You are a helpful assistant in a test chat. Keep answers short. When a tool can supply a fact, call it "
                  "instead of guessing, and say when a tool returned an error.")
PREVIEW = 400


# ----------------------------------------------------------------- test tools

class AddArgs(BaseModel):
    a: float = Field(description="First number.")
    b: float = Field(description="Second number.")


class NoteArgs(BaseModel):
    text: str = Field(description="The note to save.")


def _test_registry() -> ToolRegistry:
    """Three trivial tools for checking the loop itself: a lookup, a calculation, and one that always fails."""
    registry = ToolRegistry(lambda: "test-tools", timeout_s=5)
    out = {"type": "object"}

    def fail(_args: NoArgs) -> dict:
        raise ToolError("always_fails", "This tool fails on purpose, to show how the agent handles a tool error.", hint="Tell the user it failed.")

    for spec in [
        ToolSpec("get_current_time", "The current date and time on the server. Use it instead of guessing the time.", NoArgs, out,
                 lambda a: {"now": datetime.now().isoformat(timespec="seconds"), "weekday": datetime.now().strftime("%A")},
                 Capability(), "test"),
        ToolSpec("add_numbers", "Add two numbers and return the exact sum.", AddArgs, out,
                 lambda a: {"a": a.a, "b": a.b, "sum": a.a + a.b}, Capability(), "test"),
        ToolSpec("failing_tool", "A tool that always returns an error. Call it only when the user asks to test a failing tool.",
                 NoArgs, out, fail, Capability(), "test"),
    ]:
        registry.register(spec)
    return registry


def install(services: Any, workspace: Any, llm=None, sdk: AgentsSDKHarness | None = None) -> None:
    b, c = CONFIGS["B"], CONFIGS["C"]
    state["toolsets"] = {
        "none": {"label": "No tools (plain chat)", "registry": _test_registry(), "tools": [], "about": "Tests memory and the model alone."},
        "test": {"label": "Test tools", "registry": _test_registry(), "tools": ["get_current_time", "add_numbers", "failing_tool"],
                 "about": "Three trivial tools: read the clock, add two numbers, and one that always fails."},
        "troubleshooting": {"label": "Lenovo ontology: knowledge tools", "registry": workspace.registry,
                            "tools": ["match_symptoms", "list_symptoms", "describe_symptom"],
                            "about": "Read-only tools on the troubleshooting ontology. No case is opened."},
        "generic": {"label": "Benchmark ontology: generic graph tools", "registry": services.registry,
                    "tools": [t for t in c.tools if services.registry.has(t)],
                    "about": "Agent C's tools: the agent discovers the graph's structure itself."},
        "domain": {"label": "Benchmark ontology: domain tools", "registry": services.registry,
                   "tools": [t for t in b.tools if services.registry.has(t)],
                   "about": "Agent B's tools: business-shaped tools on the laptop-support ontology."},
    }
    state.update(settings=services.settings, store=services.store, llm=llm, sdk=sdk or AgentsSDKHarness(), conversations={},
                 lock=threading.Lock())


class ChatRequest(BaseModel):
    message: str
    conversation_id: str | None = Field(default=None, description="Omit to start a new conversation with the settings below.")
    harness: Literal["native", "agents_sdk"] = "native"
    toolset: str = "none"
    tools: list[str] | None = Field(default=None, description="A subset of the toolset's tools; omit for all of them.")
    system_prompt: str = DEFAULT_PROMPT
    memory: bool = Field(default=True, description="False: every message is answered with no memory of earlier ones.")
    memory_turns: int = Field(default=6, ge=1, le=50, description="Built-in runtime only: how many recent turns are replayed.")
    max_tool_calls: int = Field(default=12, ge=0, le=40)
    llm_model: str | None = None


def _conversation(conversation_id: str) -> dict:
    conversation = state["conversations"].get(conversation_id)
    if conversation is None:
        raise HTTPException(404, "This test conversation does not exist any more. Start a new one.")
    return conversation


def _preview(value: Any) -> str:
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= PREVIEW else text[:PREVIEW] + "…"


def _memory_view(conversation: dict) -> dict:
    """What would be replayed to the model on the next message, in the order it is sent."""
    settings = conversation["settings"]
    if not settings["memory"]:
        return {"kept_by": "nothing: memory is off", "items": [], "note": "Each message is answered on its own."}
    if settings["harness"] == "agents_sdk":
        items = []
        for item in state["sdk"].memory_items(conversation["id"]):
            kind = item.get("type") or "message"
            if kind == "function_call":
                items.append({"kind": "tool call", "who": "agent", "text": f"{item.get('name')}({_preview(item.get('arguments', ''))})"})
            elif kind == "function_call_output":
                items.append({"kind": "tool result", "who": "tool", "text": _preview(item.get("output", ""))})
            elif kind == "message":
                content = item.get("content")
                if isinstance(content, list):
                    content = " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
                items.append({"kind": "message", "who": {"assistant": "agent"}.get(item.get("role"), item.get("role")), "text": _preview(content or "")})
            else:
                items.append({"kind": kind, "who": "agent", "text": ""})
        return {"kept_by": "OpenAI Agents SDK session", "items": items, "turns": conversation["turns"],
                "note": "The SDK keeps every item and replays all of them; nothing is dropped."}
    memory: ConversationMemory = conversation["memory"]
    items = []
    for message in memory.history(conversation["native"]):
        if message["role"] == "tool":
            items.append({"kind": "tool result", "who": "tool", "text": _preview(message["content"])})
            continue
        for call in message.get("tool_calls") or []:
            items.append({"kind": "tool call", "who": "agent", "text": f"{call.name}({_preview(call.raw_arguments or '')})"})
        if message.get("content"):
            items.append({"kind": "message", "who": {"assistant": "agent"}.get(message["role"], message["role"]),
                          "text": _preview(message["content"])})
    described = memory.describe(conversation["native"])
    return {"kept_by": "built-in runtime, sliding window", "items": items, "turns": described["turn"],
            "remembered_turns": described["remembered_turns"], "dropped_turns": described["dropped_turns"], "window": memory.max_turns,
            "note": f"Only the last {memory.max_turns} turn(s) are replayed; older turns are dropped whole."}


@router.get("/options")
def options() -> dict:
    registry_tools = lambda entry: [{"name": d["name"], "description": d["description"]} for d in entry["registry"].llm_tools(entry["tools"])]  # noqa: E731
    return {
        "harnesses": [{"value": "native", "label": "Built-in runtime", "about": "This project's own loop; Chat Completions API; sliding-window memory."},
                      {"value": "agents_sdk", "label": f"OpenAI Agents SDK {sdk_version()}", "about": "The SDK's loop and session memory; Responses API."}],
        "toolsets": [{"value": key, "label": entry["label"], "about": entry["about"], "tools": registry_tools(entry)}
                     for key, entry in state["toolsets"].items()],
        "default_prompt": DEFAULT_PROMPT,
        "server_model": describe(state["llm"] or make_llm()),
    }


@router.post("/chat")
def chat(body: ChatRequest) -> dict:
    message = body.message.strip()
    if not message:
        raise HTTPException(400, "Message is empty.")
    if body.conversation_id:
        conversation = _conversation(body.conversation_id)
    else:
        if body.toolset not in state["toolsets"]:
            raise HTTPException(400, f"Unknown toolset '{body.toolset}'. Valid: {sorted(state['toolsets'])}")
        entry = state["toolsets"][body.toolset]
        unknown = [t for t in body.tools or [] if t not in entry["tools"]]
        if unknown:
            raise HTTPException(400, f"Not in toolset '{body.toolset}': {unknown}")
        memory = ConversationMemory(max_turns=body.memory_turns, ttl_s=24 * 3600)
        conversation = {
            "id": uuid.uuid4().hex[:16], "turns": 0, "lock": threading.Lock(), "memory": memory, "native": memory.start("S"),
            "settings": {"harness": body.harness, "toolset": body.toolset, "tools": list(body.tools if body.tools is not None else entry["tools"]),
                         "system_prompt": body.system_prompt.strip() or DEFAULT_PROMPT, "memory": body.memory,
                         "memory_turns": body.memory_turns, "max_tool_calls": body.max_tool_calls, "llm_model": body.llm_model},
        }
        with state["lock"]:
            while len(state["conversations"]) >= 100:  # keep the newest hundred
                state["conversations"].pop(next(iter(state["conversations"])))
            state["conversations"][conversation["id"]] = conversation
    settings = conversation["settings"]
    entry = state["toolsets"][settings["toolset"]]
    if not conversation["lock"].acquire(blocking=False):
        raise HTTPException(409, "Still answering the previous message.")
    try:
        started = time.perf_counter()
        if settings["harness"] == "agents_sdk":
            trace = state["sdk"].run(
                message, instructions=settings["system_prompt"], tools=entry["registry"], tool_names=settings["tools"],
                conversation_id=conversation["id"] if settings["memory"] else None, agent_name="Test chat", config_key="S",
                max_tool_calls=settings["max_tool_calls"], tool_timeout_s=state["settings"].tool_timeout_s,
                run_timeout_s=state["settings"].run_timeout_s, model=settings["llm_model"])
        else:
            shim = SimpleNamespace(settings=state["settings"], registry=entry["registry"], store=state["store"], terminology=None)
            llm = make_llm(None, settings["llm_model"]) if settings["llm_model"] else state["llm"]
            memory, native = conversation["memory"], conversation["native"]
            trace = AgentRuntime(shim, llm).run(
                message, "S", config=AgentConfig("S", "Test chat", "", tuple(settings["tools"])), system=settings["system_prompt"],
                history=memory.history(native) if settings["memory"] else [], max_tool_calls=settings["max_tool_calls"])
            turn_messages = trace.pop("_turn_messages")
            trace["harness"] = "native"
            if settings["memory"] and trace["stop_reason"] != "llm_error":
                memory.remember(native, message, turn_messages)
        conversation["turns"] += 1
        trace["subgraph"]["workspace"] = "troubleshooting" if settings["toolset"] == "troubleshooting" else "benchmark"
        return {"conversation_id": conversation["id"], "turn": conversation["turns"], "settings": settings, "trace": trace,
                "memory": _memory_view(conversation), "seconds": round(time.perf_counter() - started, 1)}
    except (LLMError, HarnessError) as exc:
        raise HTTPException(502, str(exc)) from None
    finally:
        conversation["lock"].release()


@router.get("/conversations/{conversation_id}/memory")
def memory(conversation_id: str) -> dict:
    return _memory_view(_conversation(conversation_id))


@router.post("/conversations/{conversation_id}/forget")
def forget(conversation_id: str) -> dict:
    """Wipe what the agent remembers but keep the conversation and its settings: the next message starts from nothing."""
    conversation = _conversation(conversation_id)
    state["sdk"].forget(conversation_id)
    conversation["memory"] = ConversationMemory(max_turns=conversation["settings"]["memory_turns"], ttl_s=24 * 3600)
    conversation["native"] = conversation["memory"].start("S")
    return {"forgotten": True, "memory": _memory_view(conversation)}
