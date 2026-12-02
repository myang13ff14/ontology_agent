"""Checking and saving a drawn workflow.

The builder in the web interface sends a whole workflow at once: its steps (with
canvas positions and the ontology attached to each), and the arrows between them.
Everything is checked before anything is written, and the answer lists every
problem found, each tied to the step or arrow it concerns.

A workflow is not part of the ontology. It is saved in the workflow store. What ties
a step to the ontology is its binding: which object type the answer is matched
against, how, what to do when nothing matches, and which properties of the match
become facts of the run. A step may have no binding; then it only records the answer.
The binding is checked against the ontology when the workflow is saved.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from ..errors import ToolError
from ..ontology import rules
from ..ontology.store import OntologyStore
from .engine import TROUBLESHOOT, TROUBLESHOOT_FACTS, WorkflowEngine, topological_order
from .schema import OUTCOME_KINDS, ArrowDraft, Binding, OutcomeDraft, StepDraft, WorkflowDraft  # noqa: F401  (re-exported)
from .store import WorkflowStore

VALUE_TYPES = ("text", "code", "email", "choice", "troubleshoot")
MATCH_MODES = {"exact": "a property equals the answer", "name": "the object's name or a synonym equals the answer",
               "mention": "the object's name or a synonym appears inside the answer"}
ON_MISSING = {"continue": "carry on; the fact <collects>_found is false", "create": "add a new object of this type",
              "reject": "refuse the answer and ask again"}
_IDENT = re.compile(r"^[a-z][a-z0-9_]*$")


class BuilderError(ToolError):
    pass


def _slug(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", text.upper()).strip("_") or "X"


class WorkflowBuilder:
    def __init__(self, knowledge: OntologyStore, workflows: WorkflowStore, engine: WorkflowEngine):
        self.knowledge, self.workflows, self.engine = knowledge, workflows, engine
        self._lock = threading.Lock()
        self.load_problems: list[str] = []

    # ---------------------------------------------------------------- catalog

    def bindable_types(self) -> dict[str, dict]:
        """Object types a step can be attached to: every object type in the ontology."""
        return self.knowledge.object_types()

    def catalog(self) -> dict:
        """What the builder offers when attaching ontology to a step."""
        out = []
        for name, info in self.bindable_types().items():
            nodes = self.knowledge.all_nodes(name)
            out.append({"object_type": name, "description": info["description"], "objects": len(nodes),
                        "examples": [n["canonical_name"] for n in nodes[:4]],
                        "properties": [{"name": p["name"], "type": p["type"], "description": p["description"]} for p in info["properties"]]})
        meta = self.knowledge.meta()
        return {"ontology": {"name": meta["name"], "version": self.knowledge.version()},
                "object_types": out, "value_types": list(VALUE_TYPES), "match_modes": MATCH_MODES, "on_missing": ON_MISSING,
                "outcome_kinds": OUTCOME_KINDS,
                "load_problems": self.load_problems}

    def definition(self, workflow_id: str) -> dict:
        """A stored workflow in the shape the builder edits and saves."""
        return {"outcomes": [], **self.workflows.get(workflow_id), "from_file": workflow_id in self.workflows.shipped_ids}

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
            facts = {step.collects} | (set(TROUBLESHOOT_FACTS) if step.value_type == TROUBLESHOOT else set())
            binding = step.binding
            if binding:
                facts.add(f"{step.collects}_found")
                if binding.object_type not in types:
                    add("step", step.step_id, f"{label}: '{binding.object_type}' is not an object type in the ontology. "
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

        ends = [outcome.outcome_id for outcome in draft.outcomes]
        for outcome in draft.outcomes:
            label = outcome.name.strip() or outcome.outcome_id
            if not outcome.name.strip():
                add("outcome", outcome.outcome_id, "The outcome needs a name.")
            if outcome.kind not in OUTCOME_KINDS:
                add("outcome", outcome.outcome_id, f"{label}: '{outcome.kind}' is not a kind of outcome. "
                                                   f"Choose one of {', '.join(OUTCOME_KINDS)}.")
        arrows = []
        for index, arrow in enumerate(draft.arrows):
            if arrow.source in ends:
                add("arrow", index, "An outcome ends the run, so no arrow can leave it.")
            elif arrow.source not in ids or arrow.target not in ids + ends:
                add("arrow", index, "An arrow points at a step that no longer exists.")
            elif arrow.source == arrow.target:
                add("arrow", index, "An arrow cannot point from a step back to itself.")
            elif any(a["from"] == arrow.source and a["to"] == arrow.target for a in arrows):
                add("arrow", index, "There are two arrows between the same pair of steps.")
            else:
                arrows.append({"from": arrow.source, "to": arrow.target, "condition": arrow.condition, "index": index})
        for outcome in draft.outcomes:
            if not any(a["to"] == outcome.outcome_id for a in arrows):
                add("outcome", outcome.outcome_id, f"{outcome.name.strip() or outcome.outcome_id}: no arrow leads to it, so no run can end here.")
        nodes = ids + ends
        order = topological_order(nodes, arrows) if len(set(nodes)) == len(nodes) else None
        if len(set(nodes)) != len(nodes):
            add("workflow", None, "Two steps or outcomes have the same id.")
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

    def save(self, draft: WorkflowDraft, persist: bool = True, keep_ids: bool = False) -> dict:
        """Check a workflow and put it in the workflow store. `keep_ids` keeps the step ids as given (used when loading files)."""
        problems = self.check(draft)
        if problems:
            raise BuilderError("invalid_workflow", "The workflow cannot be saved until these are fixed.", problems=problems)
        with self.engine.exclusive(), self._lock:  # same lock order as everything else: engine, store, then this
            workflow_id = draft.workflow_id or self._fresh(f"WF_{_slug(draft.name)}", set(self.workflows.definitions))
            old = self.workflows.definitions.get(workflow_id)
            old_steps = {s["step_id"] for s in old["steps"]} if old else set()
            old_outcomes = {o["outcome_id"] for o in (old.get("outcomes") or [])} if old else set()
            taken = {s["step_id"] for d in self.workflows.definitions.values() for s in d["steps"]}
            taken |= {o["outcome_id"] for d in self.workflows.definitions.values() for o in d.get("outcomes") or []}
            final_id: dict[str, str] = {}
            steps = []
            for step in draft.steps:
                if keep_ids or step.step_id in old_steps:
                    step_id = step.step_id
                else:
                    step_id = self._fresh(f"STEP_{_slug(workflow_id.removeprefix('WF_'))}_{_slug(step.collects)}", taken)
                taken.add(step_id)
                final_id[step.step_id] = step_id
                stored = {"step_id": step_id, "name": step.name.strip(), "definition": step.definition.strip(), "ask": step.ask.strip(),
                          "collects": step.collects, "value_type": step.value_type, "pattern": step.pattern or None,
                          "choices": list(step.choices), "hint": step.hint or None, "required_value": step.required_value or None,
                          "binding": ({k: v for k, v in step.binding.model_dump().items() if v not in (None, [], {})}
                                      if step.binding else None),
                          "x": step.x, "y": step.y}
                steps.append(stored)
            outcomes = []
            for outcome in draft.outcomes:
                if keep_ids or outcome.outcome_id in old_outcomes:
                    outcome_id = outcome.outcome_id
                else:
                    outcome_id = self._fresh(f"END_{_slug(workflow_id.removeprefix('WF_'))}_{_slug(outcome.kind)}", taken)
                taken.add(outcome_id)
                final_id[outcome.outcome_id] = outcome_id
                outcomes.append({"outcome_id": outcome_id, "name": outcome.name.strip(), "kind": outcome.kind,
                                 "closing": (outcome.closing or "").strip() or None, "x": outcome.x, "y": outcome.y})
            definition = {"workflow_id": workflow_id, "name": draft.name.strip(), "definition": draft.definition.strip(),
                          "opening": draft.opening or None, "closing": draft.closing or None, "steps": steps, "outcomes": outcomes,
                          "arrows": [{"source": final_id[a.source], "target": final_id[a.target], "condition": a.condition or None}
                                     for a in draft.arrows]}
            if persist:  # write first: if the write fails, the live workspace is left unchanged
                self.workflows.persist_saved(workflow_id, definition)
            self.workflows.put(definition)
            return self.definition(workflow_id)

    def delete(self, workflow_id: str) -> dict:
        with self.engine.exclusive(), self._lock:  # same lock order as everything else: engine, store, then this
            workflow = self.workflows.get(workflow_id)
            if workflow_id in self.workflows.shipped_ids:
                raise BuilderError("defined_in_file", f"{workflow['name']} ships with the lab and cannot be deleted here. It can be edited.")
            if any(run["workflow_id"] == workflow_id for run in self.workflows.runs.values()):
                raise BuilderError("has_runs", f"{workflow['name']} has recorded runs. Reset the runs first, then delete it.")
            self.workflows.persist_saved(workflow_id, None)
            self.workflows.remove(workflow_id)
            return {"deleted": workflow_id}

    @staticmethod
    def _fresh(base: str, taken: set[str]) -> str:
        candidate, n = base, 2
        while candidate in taken:
            candidate, n = f"{base}_{n}", n + 1
        return candidate

    # ---------------------------------------------------------------- loading

    def load(self) -> None:
        """(Re)load every workflow: the shipped file first, then the drawn ones on top. Each is checked against the ontology."""
        self.workflows.file_problems = [p for p in self.workflows.file_problems if "runs" in p]
        self.workflows.definitions = {}
        shipped = self.workflows.read_shipped()
        self.workflows.shipped_ids = {d["workflow_id"] for d in shipped}
        problems: list[str] = []
        saved = list(self.workflows.read_saved().values())
        for definition in shipped + saved:
            try:
                self.save(WorkflowDraft(**definition), persist=False, keep_ids=True)
            except (ToolError, ValueError) as exc:
                detail = getattr(exc, "details", {}).get("problems")
                problems.append(f"{definition.get('workflow_id')}: {exc}" + (f" {[p['message'] for p in detail]}" if detail else ""))
        self.load_problems = self.workflows.file_problems + problems
