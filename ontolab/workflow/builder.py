"""Saving a drawn workflow into the ontology.

The builder in the web interface sends a whole workflow at once: its steps (with
canvas positions and the ontology attached to each), and the arrows between them.
Everything is checked before anything is written, and the answer lists every
problem found, each tied to the step or arrow it concerns.

"The ontology attached to a step" is its binding: which object type the answer is
matched against, how, what to do when nothing matches, and which properties of the
match become facts of the run. A step may have no binding; then it only records
the answer.

Saved workflows are also written to a JSON file, because the workspace reloads the
ontology file on reset and when that file changes. The JSON file is re-applied
after each reload, so drawn workflows survive.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..errors import ToolError
from ..ontology import rules
from ..ontology.store import OntologyStore
from .engine import WORKFLOW, WorkflowEngine, topological_order

VALUE_TYPES = ("text", "code", "email", "choice")
MATCH_MODES = {"exact": "a property equals the answer", "name": "the object's name or a synonym equals the answer",
               "mention": "the object's name or a synonym appears inside the answer"}
ON_MISSING = {"continue": "carry on; the fact <collects>_found is false", "create": "add a new object of this type",
              "reject": "refuse the answer and ask again"}
PROCESS_TYPES = {"Workflow", "WorkflowStep", "WorkflowRun", "StepRecord"}
_IDENT = re.compile(r"^[a-z][a-z0-9_]*$")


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
    arrows: list[ArrowDraft] = Field(default_factory=list)


class BuilderError(ToolError):
    pass


def _slug(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", text.upper()).strip("_") or "X"


class WorkflowBuilder:
    def __init__(self, store: OntologyStore, engine: WorkflowEngine, saved_path: Path | None = None):
        self.store, self.engine, self.saved_path = store, engine, saved_path
        self._lock = threading.Lock()
        self.load_problems: list[str] = []

    # ---------------------------------------------------------------- catalog

    def bindable_types(self) -> dict[str, dict]:
        """Object types a step can be attached to: every type an answer is allowed to resolve to."""
        allowed = self.store.relationship_types()["RESOLVED_TO"]["target_types"]
        types = self.store.object_types()
        return {name: types[name] for name in allowed if name in types and name not in PROCESS_TYPES}

    def catalog(self) -> dict:
        """What the builder offers when attaching ontology to a step."""
        out = []
        for name, info in self.bindable_types().items():
            nodes = self.store.all_nodes(name)
            out.append({"object_type": name, "description": info["description"], "objects": len(nodes),
                        "examples": [n["canonical_name"] for n in nodes[:4]],
                        "properties": [{"name": p["name"], "type": p["type"], "description": p["description"]} for p in info["properties"]]})
        return {"object_types": out, "value_types": list(VALUE_TYPES), "match_modes": MATCH_MODES, "on_missing": ON_MISSING,
                "load_problems": self.load_problems}

    def definition(self, workflow_id: str) -> dict:
        """A stored workflow in the shape the builder edits and saves."""
        workflow = self.engine._require(workflow_id, WORKFLOW)
        graph = self.engine.graph(workflow_id)
        keys = ("ask", "collects", "value_type", "pattern", "hint", "required_value")
        return {
            "workflow_id": workflow_id, "name": workflow["canonical_name"], "definition": workflow["definition"],
            "opening": workflow["properties"].get("opening"), "closing": workflow["properties"].get("closing"),
            "from_file": workflow["source"] != "runtime",
            "steps": [{"step_id": s["step_id"], "name": s["name"], "definition": s["definition"], **{k: s.get(k) for k in keys},
                       "choices": s.get("choices") or [], "binding": s.get("lookup"), "x": s["x"], "y": s["y"]} for s in graph["steps"]],
            "arrows": [{"source": a["from"], "target": a["to"], "condition": a["condition"]} for a in graph["arrows"]],
        }

    # ------------------------------------------------------------- validation

    def check(self, draft: WorkflowDraft) -> list[dict]:
        """Every problem with a draft, as {where, id, message}. An empty list means it can be saved."""
        problems: list[dict] = []
        add = lambda where, ident, message: problems.append({"where": where, "id": ident, "message": message})  # noqa: E731
        if not draft.name.strip():
            add("workflow", None, "The workflow needs a name.")
        if not draft.steps:
            add("workflow", None, "Add at least one step.")
        types = self.bindable_types()
        ids = [step.step_id for step in draft.steps]
        seen_collects: dict[str, str] = {}
        produces: dict[str, set[str]] = {}
        for step in draft.steps:
            label = step.name.strip() or step.step_id
            if not step.name.strip():
                add("step", step.step_id, "The step needs a name.")
            if not step.ask.strip():
                add("step", step.step_id, f"{label}: write the question to ask.")
            if not _IDENT.match(step.collects or ""):
                add("step", step.step_id, f"{label}: 'collects' must be a fact name in lower case with underscores, such as serial_number.")
            elif step.collects in seen_collects:
                add("step", step.step_id, f"{label}: the fact name '{step.collects}' is already used by {seen_collects[step.collects]}.")
            else:
                seen_collects[step.collects] = label
            if step.value_type not in VALUE_TYPES:
                add("step", step.step_id, f"{label}: unknown value type '{step.value_type}'.")
            if step.value_type == "choice" and not step.choices:
                add("step", step.step_id, f"{label}: a choice step needs its choices.")
            if step.required_value and step.value_type == "choice" and step.required_value not in step.choices:
                add("step", step.step_id, f"{label}: the required value '{step.required_value}' is not one of the choices.")
            if step.pattern:
                try:
                    re.compile(step.pattern)
                except re.error as exc:
                    add("step", step.step_id, f"{label}: the pattern is not a valid regular expression ({exc}).")
            facts = {step.collects}
            binding = step.binding
            if binding:
                facts.add(f"{step.collects}_found")
                if binding.object_type not in types:
                    add("step", step.step_id, f"{label}: '{binding.object_type}' is not an object type a step can be attached to. "
                                             f"Available: {', '.join(types)}.")
                else:
                    declared = {p["name"] for p in types[binding.object_type]["properties"]}
                    if binding.match == "exact" and binding.property not in declared:
                        add("step", step.step_id, f"{label}: matching exactly needs a property of {binding.object_type} to compare with. "
                                                 f"Available: {', '.join(sorted(declared))}.")
                    for name in binding.exposes:
                        if name not in declared:
                            add("step", step.step_id, f"{label}: {binding.object_type} has no property '{name}' to read.")
                    facts |= set(binding.exposes) | set(binding.defaults)
            produces[step.step_id] = facts

        arrows = []
        for index, arrow in enumerate(draft.arrows):
            if arrow.source not in ids or arrow.target not in ids:
                add("arrow", index, "An arrow points at a step that no longer exists.")
            elif arrow.source == arrow.target:
                add("arrow", index, "An arrow cannot point from a step back to itself.")
            elif any(a["from"] == arrow.source and a["to"] == arrow.target for a in arrows):
                add("arrow", index, "There are two arrows between the same pair of steps.")
            else:
                arrows.append({"from": arrow.source, "to": arrow.target, "condition": arrow.condition, "index": index})
        order = topological_order(ids, arrows) if len(set(ids)) == len(ids) else None
        if len(set(ids)) != len(ids):
            add("workflow", None, "Two steps have the same id.")
        elif order is None:
            add("workflow", None, "The arrows form a loop. A workflow must run from its starting steps to an end.")
        else:
            # A condition may only use facts from the step it leaves or from steps that come before it.
            upstream: dict[str, set[str]] = {}
            for step_id in order:
                known = set(produces.get(step_id, set()))
                for arrow in arrows:
                    if arrow["to"] == step_id:
                        known |= upstream[arrow["from"]]
                upstream[step_id] = known
            names = {step.step_id: step.name.strip() or step.step_id for step in draft.steps}
            for arrow in arrows:
                if not arrow["condition"]:
                    continue
                try:
                    used = set(rules.referenced_names(arrow["condition"]))
                except rules.RuleError as exc:
                    add("arrow", arrow["index"], f"Condition on the arrow from {names[arrow['from']]}: {exc}")
                    continue
                unknown = sorted(used - upstream[arrow["from"]])
                if unknown:
                    add("arrow", arrow["index"], f"Condition on the arrow from {names[arrow['from']]} uses {', '.join(unknown)}, which no "
                                                 f"step up to that point produces. Available there: {', '.join(sorted(upstream[arrow['from']]))}.")
        return problems

    # ------------------------------------------------------------------- save

    def save(self, draft: WorkflowDraft, persist: bool = True) -> dict:
        problems = self.check(draft)
        if problems:
            raise BuilderError("invalid_workflow", "The workflow cannot be saved until these are fixed.", problems=problems)
        with self._lock:
            workflow_id = draft.workflow_id
            properties = {k: v for k, v in (("opening", draft.opening), ("closing", draft.closing)) if v}
            existing = {n["node_id"] for n in self.store.all_nodes()}
            if workflow_id and workflow_id in existing:
                self.engine._require(workflow_id, WORKFLOW)
                self.store.replace_node(workflow_id, draft.name.strip(), draft.definition.strip(), properties)
                old_steps = [n["node_id"] for n in self.engine._out(workflow_id, "HAS_STEP")]
            else:
                workflow_id = workflow_id or self._fresh(f"WF_{_slug(draft.name)}", existing)
                self.store.add_node(workflow_id, WORKFLOW, draft.name.strip(), draft.definition.strip(), properties=properties)
                old_steps = []
            existing.add(workflow_id)

            # Clear the old drawing, then write the new one.
            self.store.remove_edges("HAS_STEP", source_id=workflow_id)
            for step_id in old_steps:
                self.store.remove_edges("NEXT", source_id=step_id)
                self.store.remove_edges("NEXT", target_id=step_id)
            final_id: dict[str, str] = {}
            for step in draft.steps:
                step_properties = {"ask": step.ask.strip(), "collects": step.collects, "value_type": step.value_type}
                for key, value in (("pattern", step.pattern), ("hint", step.hint), ("required_value", step.required_value)):
                    if value:
                        step_properties[key] = value
                if step.choices:
                    step_properties["choices"] = step.choices
                if step.binding:
                    step_properties["lookup"] = {k: v for k, v in step.binding.model_dump().items() if v not in (None, [], {})}
                if step.step_id in old_steps:
                    step_id = step.step_id
                    self.store.replace_node(step_id, step.name.strip(), step.definition.strip(), step_properties)
                else:
                    step_id = self._fresh(f"STEP_{_slug(workflow_id.removeprefix('WF_'))}_{_slug(step.collects)}", existing)
                    self.store.add_node(step_id, "WorkflowStep", step.name.strip(), step.definition.strip(), properties=step_properties)
                    existing.add(step_id)
                final_id[step.step_id] = step_id
                self.store.add_edge(workflow_id, "HAS_STEP", step_id, {"x": step.x, "y": step.y})
            for arrow in draft.arrows:
                self.store.add_edge(final_id[arrow.source], "NEXT", final_id[arrow.target],
                                    {"condition": arrow.condition} if arrow.condition else {})
            for step_id in set(old_steps) - set(final_id.values()):
                # A removed step that earlier runs answered is kept, detached, so those runs stay readable.
                if not self.store.get_neighbors(step_id, "RECORD_OF", "in", 1)["neighbors"]:
                    self.store.remove_node(step_id)
            saved = self.definition(workflow_id)
            if persist:
                self._persist(workflow_id, saved)
            return saved

    def delete(self, workflow_id: str) -> dict:
        with self._lock:
            workflow = self.engine._require(workflow_id, WORKFLOW)
            if workflow["source"] != "runtime":
                raise BuilderError("defined_in_file", f"{workflow['canonical_name']} ships with the ontology file and cannot be deleted "
                                   "here. It can be edited.")
            if self.store.get_neighbors(workflow_id, "RUN_OF", "in", 1)["neighbors"]:
                raise BuilderError("has_runs", f"{workflow['canonical_name']} has recorded runs. Reset the runs first, then delete it.")
            for step in self.engine._out(workflow_id, "HAS_STEP"):
                self.store.remove_node(step["node_id"])
            self.store.remove_node(workflow_id)
            self._persist(workflow_id, None)
            return {"deleted": workflow_id}

    @staticmethod
    def _fresh(base: str, taken: set[str]) -> str:
        candidate, n = base, 2
        while candidate in taken:
            candidate, n = f"{base}_{n}", n + 1
        return candidate

    # ------------------------------------------------------------ persistence

    def _read_saved(self) -> dict:
        if not self.saved_path or not self.saved_path.exists():
            return {}
        return json.loads(self.saved_path.read_text()).get("workflows", {})

    def _persist(self, workflow_id: str, definition: dict | None) -> None:
        if not self.saved_path:
            return
        saved = self._read_saved()
        if definition is None:
            saved.pop(workflow_id, None)
        else:
            saved[workflow_id] = {k: v for k, v in definition.items() if k != "from_file"}
        self.saved_path.parent.mkdir(parents=True, exist_ok=True)
        self.saved_path.write_text(json.dumps({
            "note": "Workflows drawn in the lab's workflow builder. Re-applied on top of data/ontology/workflow_intake.yaml "
                    "whenever that file is reloaded. Synthetic and illustrative.",
            "workflows": saved}, indent=1) + "\n")

    def apply_saved(self) -> None:
        """Re-apply drawn workflows after the ontology file has been (re)loaded."""
        self.load_problems = []
        for workflow_id, definition in self._read_saved().items():
            try:
                self.save(WorkflowDraft(**definition), persist=False)
            except (ToolError, ValueError) as exc:
                detail = getattr(exc, "details", {}).get("problems")
                self.load_problems.append(f"{workflow_id}: {exc}" + (f" {[p['message'] for p in detail]}" if detail else ""))
