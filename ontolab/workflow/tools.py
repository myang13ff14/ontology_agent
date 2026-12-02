"""The agent's tools for any business workflow. They are the same three tools whatever
the workflow is: the workflow is data in the workflow store, and its steps look
answers up in the ontology."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ..tools.generic import _out
from ..tools.registry import Capability, ToolRegistry, ToolSpec
from .engine import WorkflowEngine


class RunArgs(BaseModel):
    run_id: str = Field(description="The id of the workflow run being worked on.")


class SubmitArgs(BaseModel):
    run_id: str
    step_id: str = Field(description="The step being answered: one from ask_now, or an earlier step the customer is correcting.")
    value: str = Field(description="Just the value the customer gave for this step, without filler words. For a choice, one of the choices.")
    said: str = Field(description="What the customer actually said, as close to verbatim as possible.")


class StartTroubleshootingArgs(BaseModel):
    run_id: str
    step_id: str = Field(description="The troubleshoot step in ask_now.")
    description: str = Field(description="The customer's own description of the problem, as close to their words as possible.")


class AbandonArgs(BaseModel):
    run_id: str
    reason: str = Field(description="Why the workflow cannot be completed.")


TOOL_NAMES = ("get_workflow_state", "submit_step", "start_troubleshooting", "abandon_workflow")


def register_workflow_tools(registry: ToolRegistry, engine: WorkflowEngine) -> None:
    read = Capability(operations=("object_details", "neighbor_lookup", "conditional_branching"))
    write = Capability(operations=("resolve_term", "rule_evaluation"))
    for spec in [
        ToolSpec("get_workflow_state",
                 "Where the workflow stands: every step with its status (done, pending, not_applicable), the facts collected "
                 "so far, and ask_now, the question or questions that may be asked next. Call this first.",
                 RunArgs, _out(steps={"type": "array"}, ask_now={"type": "array"}, facts={"type": "object"}),
                 lambda a: engine.state(a.run_id), read, "workflow"),
        ToolSpec("submit_step",
                 "Record the customer's answer to one step. The value is validated and looked up in the ontology; the result "
                 "says what it matched, which facts that added, and what to ask next. A rejected value comes back with a hint "
                 "for asking again. To correct an earlier answer, submit that step again.",
                 SubmitArgs, _out(recorded={"type": "object"}, ask_now={"type": "array"}, all_steps_done={"type": "boolean"}),
                 lambda a: engine.submit_step(a.run_id, a.step_id, a.value, a.said), write, "workflow"),
        ToolSpec("start_troubleshooting",
                 "Open a troubleshooting case for a troubleshoot step in ask_now, from the customer's description of the "
                 "problem. Returns the case_id to pass to every troubleshooting tool. Calling it again returns the open case.",
                 StartTroubleshootingArgs, _out(case_id={"type": "string"}, next={"type": "string"}),
                 lambda a: engine.start_troubleshooting(a.run_id, a.step_id, a.description), write, "workflow"),
        ToolSpec("abandon_workflow",
                 "Stop the workflow when it cannot be completed: the customer refuses, cannot provide a required answer after "
                 "several tries, or wants something else. Returns what was collected.",
                 AbandonArgs, _out(abandoned={"type": "boolean"}, collected_so_far={"type": "object"}),
                 lambda a: engine.abandon(a.run_id, a.reason), write, "workflow"),
    ]:
        registry.register(spec)
