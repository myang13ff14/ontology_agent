"""API for the workflow workspace: business workflows, and the ontology their steps attach to."""

from __future__ import annotations

import os
import time
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..agents.memory import ConversationMemory
from ..agents.runtime import AgentRuntime
from ..errors import ToolError
from ..harness.agents_sdk import AgentsSDKHarness, HarnessError
from ..llm.base import LLMError
from ..llm.factory import make_llm
from ..workflow.builder import WorkflowDraft
from ..workflow.workspace import ResetError, WorkflowWorkspace

router = APIRouter(prefix="/workflow", tags=["workflow"])
state: dict[str, Any] = {}


def install(workspace: WorkflowWorkspace, llm=None, sdk: AgentsSDKHarness | None = None) -> None:
    state.update(workspace=workspace, runtime=AgentRuntime(workspace, llm), sdk=sdk or AgentsSDKHarness(),
                 memory=ConversationMemory(max_turns=40, ttl_s=workspace.settings.memory_ttl_s),
                 runs={}, harness_of={}, default_harness=os.environ.get("ONTOLAB_HARNESS", "native"))


def ws() -> WorkflowWorkspace:
    return state["workspace"]


class ChatRequest(BaseModel):
    message: str
    conversation_id: str | None = Field(default=None, description="Omit to start a new run of `workflow_id`.")
    workflow_id: str | None = Field(default=None, description="Which workflow to run. Required on the first message.")
    harness: Literal["native", "agents_sdk"] | None = None
    llm_model: str | None = None
    max_tool_calls: int | None = Field(default=None, ge=0, le=40)


@router.get("/status")
def status() -> dict:
    return {**ws().status(), "harness": {"default": state["default_harness"], "available": ["native", "agents_sdk"]}}


@router.get("/workflows")
def workflows() -> dict:
    return ws().engine.list_workflows()


@router.get("/builder/catalog")
def catalog() -> dict:
    """What can be attached to a step: the object types, their properties, and the matching options."""
    return ws().builder.catalog()


@router.get("/definitions/{workflow_id}")
def definition(workflow_id: str) -> dict:
    try:
        return ws().builder.definition(workflow_id)
    except ToolError as exc:
        raise HTTPException(404, exc.message) from None


@router.post("/definitions/check")
def check(draft: WorkflowDraft) -> dict:
    """Validate a drawn workflow without saving it."""
    return {"problems": ws().builder.check(draft)}


@router.post("/definitions")
def save(draft: WorkflowDraft) -> dict:
    """Save a drawn workflow. Rejected, with every problem listed, unless it is valid."""
    try:
        return {"saved": ws().builder.save(draft), "problems": []}
    except ToolError as exc:
        raise HTTPException(400, {"message": exc.message, "problems": exc.details.get("problems", [])}) from None


@router.delete("/definitions/{workflow_id}")
def delete(workflow_id: str) -> dict:
    try:
        return ws().builder.delete(workflow_id)
    except ToolError as exc:
        raise HTTPException(400, exc.message) from None


@router.get("/tools")
def tools() -> dict:
    return {"tools": [ws().registry.describe(name) for name in ws().config.tools], "system_prompt": ws().system_prompt("<run id>")}


@router.get("/runs")
def runs() -> dict:
    return {"runs": ws().engine.list_runs()}


@router.get("/runs/{run_id}")
def run(run_id: str) -> dict:
    try:
        return ws().engine.state(run_id)
    except ToolError as exc:
        raise HTTPException(404, exc.message) from None


@router.post("/chat")
def chat(body: ChatRequest) -> dict:
    """One customer message. The first message of a conversation starts a run of the chosen workflow."""
    message = body.message.strip()
    if not message:
        raise HTTPException(400, "Message is empty.")
    memory: ConversationMemory = state["memory"]
    if body.conversation_id:
        conversation = memory.get(body.conversation_id)
        if conversation is None or body.conversation_id not in state["runs"]:
            raise HTTPException(404, "This conversation has expired or does not exist. Start a new run.")
        run_id, harness = state["runs"][body.conversation_id], state["harness_of"][body.conversation_id]
    else:
        if not body.workflow_id:
            raise HTTPException(400, "Choose a workflow to start.")
        try:
            run_id = ws().engine.start_run(body.workflow_id, message)["run_id"]
        except ToolError as exc:
            raise HTTPException(400, exc.message) from None
        conversation = memory.start(ws().config.key)
        harness = body.harness or state["default_harness"]
        state["runs"][conversation.conversation_id], state["harness_of"][conversation.conversation_id] = run_id, harness
    if not conversation.lock.acquire(blocking=False):
        raise HTTPException(409, "Still answering the previous message.")
    try:
        if harness == "agents_sdk":
            trace = state["sdk"].run(
                message, instructions=ws().system_prompt(run_id), tools=ws().registry, tool_names=list(ws().config.tools),
                conversation_id=conversation.conversation_id, agent_name=ws().config.name, config_key=ws().config.key,
                max_tool_calls=body.max_tool_calls or 12, tool_timeout_s=ws().settings.tool_timeout_s,
                run_timeout_s=ws().settings.run_timeout_s, ontology_version=ws().store.version(), model=body.llm_model)
            conversation.total_turns += 1
            conversation.last_used = time.monotonic()
        else:
            llm = make_llm(None, body.llm_model) if body.llm_model else None
            trace = state["runtime"].run(message, ws().config.key, llm=llm, config=ws().config, system=ws().system_prompt(run_id),
                                         history=memory.history(conversation), max_tool_calls=body.max_tool_calls or 12)
            turn_messages = trace.pop("_turn_messages")
            trace["harness"] = "native"
            if trace["stop_reason"] != "llm_error":
                memory.remember(conversation, message, turn_messages)
        # A turn spent troubleshooting touched the troubleshooting ontology: draw its evidence from there.
        troubleshooting = ws().engine.troubleshooting
        touched = set(troubleshooting.store.get_objects(trace["subgraph"]["node_ids"])) if troubleshooting else set()
        trace["subgraph"]["workspace"] = "troubleshooting" if touched else "workflow"
        return {"conversation_id": conversation.conversation_id, "run_id": run_id, "harness": harness, "trace": trace,
                "run": ws().engine.state(run_id)}
    except (LLMError, HarnessError) as exc:
        raise HTTPException(502, str(exc)) from None
    finally:
        conversation.lock.release()


@router.post("/reset")
def reset() -> dict:
    """Remove the runs and restore the ontology file, which removes customers added during runs."""
    try:
        loaded = ws().reset()
    except ResetError as exc:
        raise HTTPException(500, str(exc)) from None
    state["runs"].clear()  # only once the reset has succeeded, so open conversations survive a failed one
    state["harness_of"].clear()
    return {"loaded": loaded, "status": ws().status()}
