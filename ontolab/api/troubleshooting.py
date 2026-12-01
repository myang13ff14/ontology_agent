"""API for the troubleshooting workspace (the diagram-based ontology)."""

from __future__ import annotations

import os
import time
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..agents.memory import ConversationMemory
from ..agents.runtime import AgentRuntime
from ..errors import ToolError
from ..harness.agents_sdk import AgentsSDKHarness, HarnessError, sdk_version
from ..llm.base import LLMError
from ..llm.factory import make_llm
from ..troubleshooting.workspace import CONFIG, Workspace

router = APIRouter(prefix="/troubleshooting", tags=["troubleshooting"])
state: dict[str, Any] = {}


def install(workspace: Workspace, llm=None, sdk: AgentsSDKHarness | None = None) -> None:
    state["workspace"] = workspace
    state["runtime"] = AgentRuntime(workspace, llm)
    state["memory"] = ConversationMemory(max_turns=40, ttl_s=workspace.settings.memory_ttl_s)
    state["cases"] = {}  # conversation id -> case id
    state["harness_of"] = {}  # conversation id -> which harness runs it
    state["sdk"] = sdk or AgentsSDKHarness()
    state["default_harness"] = os.environ.get("ONTOLAB_HARNESS", "native")


def ws() -> Workspace:
    return state["workspace"]


class ChatRequest(BaseModel):
    message: str
    conversation_id: str | None = Field(default=None, description="Omit to open a new case.")
    device_id: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    max_tool_calls: int | None = Field(default=None, ge=0, le=40)
    harness: Literal["native", "agents_sdk"] | None = Field(default=None, description=(
        "Which agent loop runs the conversation: 'native' is this project's own runtime, 'agents_sdk' is the OpenAI "
        "Agents SDK. Set on the first message; a conversation keeps its harness. Omit for the server default."))


@router.get("/status")
def status() -> dict:
    return {**ws().status(), "harness": {"default": state["default_harness"], "available": ["native", "agents_sdk"],
                                         "agents_sdk_version": sdk_version()}}


@router.get("/devices")
def devices() -> dict:
    return {"devices": [{"device_id": d["node_id"], "name": d["canonical_name"]} for d in ws().store.all_nodes("Device")]}


@router.get("/tools")
def tools() -> dict:
    return {"tools": [ws().registry.describe(name) for name in CONFIG.tools], "system_prompt": ws().system_prompt("<case id>")}


@router.get("/cases")
def cases() -> dict:
    return {"cases": ws().engine.list_cases()}


@router.get("/cases/{case_id}")
def case(case_id: str) -> dict:
    try:
        return ws().engine.case_state(case_id)
    except ToolError as exc:
        raise HTTPException(404, exc.message) from None


@router.post("/chat")
def chat(body: ChatRequest) -> dict:
    """One customer message. The first message of a conversation opens a case with that message as its description."""
    message = body.message.strip()
    if not message:
        raise HTTPException(400, "Message is empty.")
    memory: ConversationMemory = state["memory"]
    if body.conversation_id:
        conversation = memory.get(body.conversation_id)
        if conversation is None or body.conversation_id not in state["cases"]:
            raise HTTPException(404, "This conversation has expired or does not exist. Start a new case.")
        case_id = state["cases"][body.conversation_id]
        harness = state["harness_of"].get(body.conversation_id, "native")
    else:
        try:
            case_id = ws().engine.open_case(message, body.device_id)["case_id"]
        except ToolError as exc:
            raise HTTPException(400, exc.message) from None
        conversation = memory.start(CONFIG.key)
        state["cases"][conversation.conversation_id] = case_id
        harness = body.harness or state["default_harness"]
        state["harness_of"][conversation.conversation_id] = harness
    if not conversation.lock.acquire(blocking=False):
        raise HTTPException(409, "Still answering the previous message.")
    try:
        if harness == "agents_sdk":
            # Same prompt, same tools, same case engine; only the loop, the memory and the model client change.
            trace = state["sdk"].run(
                message, instructions=ws().system_prompt(case_id), tools=ws().registry, tool_names=list(CONFIG.tools),
                conversation_id=conversation.conversation_id, agent_name=CONFIG.name, config_key=CONFIG.key,
                max_tool_calls=body.max_tool_calls or 16, tool_timeout_s=ws().settings.tool_timeout_s,
                run_timeout_s=ws().settings.run_timeout_s, ontology_version=ws().store.version(), model=body.llm_model)
            conversation.total_turns += 1
            conversation.last_used = time.monotonic()
            trace["conversation"] = {"conversation_id": conversation.conversation_id, "config": CONFIG.key,
                                     "turn": conversation.total_turns, "harness": harness, **trace["memory"]}
            return {"conversation_id": conversation.conversation_id, "case_id": case_id, "harness": harness, "trace": trace,
                    "case": ws().engine.case_state(case_id)}
        llm = make_llm(body.llm_provider, body.llm_model) if (body.llm_provider or body.llm_model) else None
        trace = state["runtime"].run(message, CONFIG.key, llm=llm, config=CONFIG, system=ws().system_prompt(case_id),
                                     history=memory.history(conversation), max_tool_calls=body.max_tool_calls or 16)
        turn_messages = trace.pop("_turn_messages")
        if trace["stop_reason"] != "llm_error":
            memory.remember(conversation, message, turn_messages)
        trace["conversation"] = {**memory.describe(conversation), "harness": harness}
        trace["harness"] = "native"
        return {"conversation_id": conversation.conversation_id, "case_id": case_id, "harness": harness, "trace": trace,
                "case": ws().engine.case_state(case_id)}
    except (LLMError, HarnessError) as exc:
        raise HTTPException(502, str(exc)) from None
    finally:
        conversation.lock.release()


@router.post("/reset")
def reset() -> dict:
    """Restore the ontology file: the three example cases return and lab-created cases are removed."""
    state["cases"].clear()
    state["harness_of"].clear()
    return {"loaded": ws().reset(), "status": ws().status()}
