"""The shape of a workflow: what the builder sends, what the workflow store keeps, and what a run
keeps a copy of. One definition, so all three are checked the same way."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class Binding(BaseModel):
    """The ontology attached to a step."""
    object_type: str
    match: Literal["exact", "name", "mention"] = "exact"
    property: str | None = Field(default=None, description="For match 'exact': the property compared with the answer.")
    on_missing: Literal["continue", "create", "reject"] = "continue"
    exposes: list[str] = Field(default_factory=list, description="Properties of the matched object that become facts.")
    defaults: dict[str, Any] = Field(default_factory=dict, description="Facts used when nothing matches.")


class StepDraft(BaseModel):
    step_id: str = Field(description="An existing step id, or any temporary id for a new step.")
    name: str = ""
    definition: str = ""
    ask: str = ""
    collects: str = ""
    value_type: str = "text"
    pattern: str | None = None
    choices: list[str] = Field(default_factory=list)
    hint: str | None = None
    required_value: str | None = None
    binding: Binding | None = None
    x: float = 0
    y: float = 0


# How a contact-centre workflow can end. Each outcome node on the canvas is one of these.
OUTCOME_KINDS = {
    "resolved": "Resolved: fixed during the conversation, nothing further to do",
    "escalate": "Escalate: hand over to tier 2 or a specialist",
    "work_order": "Open work order: a depot repair, or a part to send",
    "dispatch_technician": "Dispatch technician: an on-site visit is booked",
}


class OutcomeDraft(BaseModel):
    """An end node: where a run finishes, and what happens next. It asks nothing."""
    outcome_id: str = Field(description="An existing outcome id, or any temporary id for a new one.")
    name: str = ""
    kind: str = "resolved"
    closing: str | None = Field(default=None, description="What the agent tells the customer when the run ends here.")
    x: float = 0
    y: float = 0


class ArrowDraft(BaseModel):
    source: str
    target: str
    condition: str | None = None


class WorkflowDraft(BaseModel):
    workflow_id: str | None = Field(default=None, description="Omit to create a new workflow.")
    name: str = ""
    definition: str = ""
    opening: str | None = None
    closing: str | None = None
    steps: list[StepDraft] = Field(default_factory=list)
    outcomes: list[OutcomeDraft] = Field(default_factory=list)
    arrows: list[ArrowDraft] = Field(default_factory=list)


# What the engine reads from a stored step and arrow without a default.
_STEP_KEYS = ("step_id", "name", "ask", "collects", "value_type")


def check_stored_definition(definition: object) -> None:
    """Raise ValueError unless `definition` is a workflow the engine can read: right types, and the fields it relies on."""
    if not isinstance(definition, dict):
        raise ValueError("a workflow definition must be an object")
    WorkflowDraft(**definition)  # types; pydantic's ValidationError is a ValueError
    if not isinstance(definition.get("name"), str) or "steps" not in definition or "arrows" not in definition:
        raise ValueError("a workflow definition needs a name, steps and arrows")
    for step in definition["steps"]:
        missing = [key for key in _STEP_KEYS if not step.get(key)]
        if missing:
            raise ValueError(f"step '{step.get('step_id')}' is missing {', '.join(missing)}")
    for outcome in definition.get("outcomes") or []:  # optional: older workflows have none
        missing = [key for key in ("outcome_id", "name", "kind") if not outcome.get(key)]
        if missing:
            raise ValueError(f"outcome '{outcome.get('outcome_id')}' is missing {', '.join(missing)}")
