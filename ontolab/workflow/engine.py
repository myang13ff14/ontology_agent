"""A generic engine for business workflows stored as data in an ontology.

Nothing here knows what any particular workflow is about. A workflow is a graph
read from the ontology:

    Workflow --HAS_STEP {x, y}--> WorkflowStep {ask, collects, value_type, pattern, choices, lookup}
    WorkflowStep --NEXT {condition}--> WorkflowStep

and a run of it is written back to the ontology:

    WorkflowRun --RUN_OF--> Workflow
    WorkflowRun --HAS_RECORD--> StepRecord --RECORD_OF--> WorkflowStep
                                StepRecord --RESOLVED_TO--> the object the answer matched or created

Each step interacts with the ontology in up to three ways:
  * it is validated (value type, pattern, allowed choices);
  * it is looked up: the answer is matched against objects of a type, and
    properties of the match become facts of the run;
  * it is recorded: a StepRecord is written, linked to the step and to the match.

How the arrows are read:
  * a step with no incoming arrow is a starting step; several can be taken in any order;
  * when a step is done, its arrows whose condition is true are followed;
  * an arrow with no condition is the "otherwise" route: it is followed when none of
    the step's conditional arrows is true (always, if the step has only plain arrows);
  * a step can be taken once an arrow into it has been followed.

Decided by code, not by the model: which steps may be taken now, whether a value is
acceptable, what it matched, and when the run is complete.
"""

from __future__ import annotations

import re
import threading
from datetime import datetime

from ..errors import ToolError
from ..ontology import rules
from ..ontology.store import OntologyStore
from ..text import contains_phrase, normalize

WORKFLOW, STEP, RUN, RECORD = "Workflow", "WorkflowStep", "WorkflowRun", "StepRecord"


def topological_order(step_ids: list[str], arrows: list[dict]) -> list[str] | None:
    """Steps ordered so every arrow points forward, keeping the given order among equals. None if there is a loop."""
    incoming = {step: 0 for step in step_ids}
    for arrow in arrows:
        incoming[arrow["to"]] += 1
    ready = [step for step in step_ids if incoming[step] == 0]
    ordered = []
    while ready:
        step = ready.pop(0)
        ordered.append(step)
        for arrow in arrows:
            if arrow["from"] == step:
                incoming[arrow["to"]] -= 1
                if incoming[arrow["to"]] == 0:
                    ready.append(arrow["to"])
        ready.sort(key=step_ids.index)
    return ordered if len(ordered) == len(step_ids) else None


def followed_arrows(arrows_out: list[dict], facts: dict) -> list[dict]:
    """Which of a finished step's arrows are followed, given the facts so far."""
    conditional = [a for a in arrows_out if a.get("condition") and rules.evaluate(a["condition"], facts)["satisfied"] is True]
    return conditional or [a for a in arrows_out if not a.get("condition")]


class WorkflowError(ToolError):
    pass


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class WorkflowEngine:
    def __init__(self, store: OntologyStore):
        self.store = store
        self._lock = threading.RLock()

    # ------------------------------------------------------------ definitions

    def _require(self, object_id: str, object_type: str) -> dict:
        try:
            node = self.store.get_object(object_id)
        except ToolError:
            raise WorkflowError(f"unknown_{object_type.lower()}", f"There is no {object_type} '{object_id}'.") from None
        if node["node_type"] != object_type:
            raise WorkflowError("wrong_object_type", f"'{object_id}' is a {node['node_type']}, not a {object_type}.")
        return node

    def _out(self, node_id: str, relationship: str) -> list[dict]:
        return self.store.get_neighbors(node_id, relationship, "out", 200)["neighbors"]

    def graph(self, workflow_id: str) -> dict:
        """The workflow as drawn: its steps (in an order every arrow respects) and the arrows between them."""
        links = sorted(self._out(workflow_id, "HAS_STEP"),
                       key=lambda n: (n["edge_properties"].get("x", 0), n["edge_properties"].get("y", 0), n["node_id"]))
        steps = {link["node_id"]: {"step_id": link["node_id"], "name": link["canonical_name"],
                                   "x": link["edge_properties"].get("x", 0), "y": link["edge_properties"].get("y", 0),
                                   "definition": self.store.get_object(link["node_id"])["definition"],
                                   **self.store.get_object(link["node_id"])["properties"]} for link in links}
        arrows = [{"from": step_id, "to": target["node_id"], "condition": target["edge_properties"].get("condition"), "edge_id": target["edge_id"]}
                  for step_id in steps for target in self._out(step_id, "NEXT") if target["node_id"] in steps]
        order = topological_order(list(steps), arrows)
        if order is None:
            raise WorkflowError("bad_definition", f"Workflow {workflow_id} has arrows that form a loop.")
        return {"steps": [steps[step_id] for step_id in order], "arrows": arrows}

    def list_workflows(self) -> dict:
        workflows = self.store.all_nodes(WORKFLOW)
        return {"workflows": [{"workflow_id": w["node_id"], "name": w["canonical_name"], "definition": w["definition"],
                               "editable_in_builder": True, "from_file": w["source"] != "runtime",
                               "steps": [{k: s[k] for k in ("step_id", "name", "collects")} for s in graph["steps"]],
                               "arrows": [{k: a[k] for k in ("from", "to", "condition")} for a in graph["arrows"]]}
                              for w in workflows for graph in [self.graph(w["node_id"])]],
                "provenance": {"node_ids": [w["node_id"] for w in workflows], "edge_ids": []}}

    # -------------------------------------------------------------- run state

    def _records(self, run_id: str) -> list[dict]:
        out = []
        for item in self._out(run_id, "HAS_RECORD"):
            node = self.store.get_object(item["node_id"])
            step = self._out(item["node_id"], "RECORD_OF")[0]
            resolved = self._out(item["node_id"], "RESOLVED_TO")
            out.append({"record_id": node["node_id"], "step_id": step["node_id"], **node["properties"],
                        "resolved_to": ({"object_id": resolved[0]["node_id"], "type": resolved[0]["node_type"],
                                         "name": resolved[0]["canonical_name"]} if resolved else None),
                        "_edges": [item["edge_id"], step["edge_id"]] + [r["edge_id"] for r in resolved]})
        return sorted(out, key=lambda r: (r["recorded_at"], r["record_id"]))

    def state(self, run_id: str) -> dict:
        """Where the run stands: every step with its status, the facts so far, and what may be asked now."""
        run = self._require(run_id, RUN)
        workflow = self.store.get_object(self._out(run_id, "RUN_OF")[0]["node_id"])
        graph = self.graph(workflow["node_id"])
        records = self._records(run_id)
        current = {r["step_id"]: r for r in records if r["status"] == "current"}

        # Walk the steps in an order every arrow respects, so the facts a condition needs are known when it is read.
        facts: dict = {}
        status: dict[str, str] = {}
        reached = {step["step_id"] for step in graph["steps"]} - {arrow["to"] for arrow in graph["arrows"]}  # starting steps
        steps = []
        for position, step in enumerate(graph["steps"], start=1):
            step_id = step["step_id"]
            record = current.get(step_id)
            incoming = [a for a in graph["arrows"] if a["to"] == step_id]
            if step_id in reached:
                if record:
                    status[step_id] = "done"
                    facts.update(record.get("facts") or {})
                    reached |= {a["to"] for a in followed_arrows([a for a in graph["arrows"] if a["from"] == step_id], facts)}
                else:
                    status[step_id] = "pending"
            else:
                # Still possible only if a step that leads here has not been answered yet.
                status[step_id] = "later" if any(status[a["from"]] in ("pending", "later") for a in incoming) else "not_applicable"
            done = status[step_id] == "done"
            steps.append({"step_id": step_id, "position": position, "name": step["name"], "collects": step["collects"], "ask": step["ask"],
                          "value_type": step["value_type"], "choices": step.get("choices"), "hint": step.get("hint"),
                          "reached_when": [{"after": next(s["name"] for s in graph["steps"] if s["step_id"] == a["from"]),
                                            "condition": a["condition"]} for a in incoming],
                          "status": status[step_id], "value": record["value"] if done else None, "said": record["said"] if done else None,
                          "resolved_to": record["resolved_to"] if done else None})

        pending = [step for step in steps if step["status"] == "pending"]
        complete = not pending
        open_run = run["properties"]["status"] == "in_progress"
        strip = lambda item: {k: v for k, v in item.items() if not k.startswith("_")}  # noqa: E731
        return {
            "run_id": run_id, "workflow_id": workflow["node_id"], "workflow": workflow["canonical_name"], **run["properties"],
            "all_steps_done": complete, "facts": facts, "steps": steps,
            "ask_now": [{k: step[k] for k in ("step_id", "name", "ask", "value_type", "choices", "hint")} for step in pending] if open_run else [],
            "opening": workflow["properties"].get("opening") if not records else None,
            "closing_guidance": workflow["properties"].get("closing") if complete else None,
            "records": [strip(r) for r in records],
            "provenance": {"node_ids": list(dict.fromkeys([run_id, workflow["node_id"]] + [s["step_id"] for s in steps]
                                                          + [r["record_id"] for r in records]
                                                          + [r["resolved_to"]["object_id"] for r in records if r["resolved_to"]])),
                           "edge_ids": [e for r in records for e in r["_edges"]] + [a["edge_id"] for a in graph["arrows"]]},
        }

    def list_runs(self) -> list[dict]:
        runs = []
        for run in self.store.all_nodes(RUN):
            workflow = self._out(run["node_id"], "RUN_OF")[0]
            runs.append({"run_id": run["node_id"], "workflow": workflow["canonical_name"], **run["properties"]})
        return sorted(runs, key=lambda r: r.get("started_at") or "", reverse=True)

    # ----------------------------------------------------------------- writes

    def start_run(self, workflow_id: str, opened_with: str = "") -> dict:
        with self._lock:
            workflow = self._require(workflow_id, WORKFLOW)
            number = 1 + max((int(r["node_id"].split("_")[1]) for r in self.store.all_nodes(RUN)), default=0)
            run_id = f"RUN_{number:03d}"
            self.store.add_node(run_id, RUN, f"Run {number:03d}: {workflow['canonical_name']}", "Started in the lab.",
                                properties={"status": "in_progress", "opened_with": opened_with, "started_at": _now()})
            self.store.add_edge(run_id, "RUN_OF", workflow_id)
            return self.state(run_id)

    @staticmethod
    def _clean(step: dict, value: str) -> str:
        """Normalise a value for its type and check it. Raises invalid_value with the step's hint."""
        text = str(value).strip()
        kind = step["value_type"]
        if kind == "code":
            text = re.sub(r"[^A-Za-z0-9]", "", text).upper()
        elif kind == "email":
            text = text.lower()
        elif kind == "choice":
            wanted = normalize(text).replace(" ", "_")
            match = [c for c in step.get("choices") or [] if c == wanted or c.replace("_", "") == wanted.replace("_", "")]
            if not match:
                raise WorkflowError("invalid_value", f"'{value}' is not one of the choices for {step['name']}.",
                                    choices=step.get("choices"), hint=step.get("hint"))
            text = match[0]
        if not text:
            raise WorkflowError("invalid_value", f"{step['name']} needs a value.", hint=step.get("hint"))
        if step.get("pattern") and not re.search(step["pattern"], text):
            raise WorkflowError("invalid_value", f"'{text}' is not a valid value for {step['name']}.", hint=step.get("hint"))
        if step.get("required_value") and text != step["required_value"]:
            raise WorkflowError("not_accepted", f"{step['name']} is only complete when the answer is '{step['required_value']}'.",
                                hint=step.get("hint"))
        return text

    def _lookup(self, step: dict, value: str) -> tuple[dict | None, bool, dict]:
        """Match the value against the ontology. Returns (matched object, created, facts read from it)."""
        spec = step.get("lookup")
        if not spec:
            return None, False, {}
        candidates = self.store.all_nodes(spec["object_type"])
        names = lambda node: [node["canonical_name"]] + node["synonyms"]  # noqa: E731
        if spec["match"] == "exact":
            found = [n for n in candidates if str(n["properties"].get(spec["property"], "")).upper() == value.upper()]
        elif spec["match"] == "name":
            found = [n for n in candidates if normalize(value) in {normalize(name) for name in names(n)}]
        elif spec["match"] == "mention":
            found = sorted((n for n in candidates if any(contains_phrase(value, name) for name in names(n))),
                           key=lambda n: -len(n["canonical_name"]))
        else:
            raise WorkflowError("bad_definition", f"Step {step['step_id']} has an unknown lookup match '{spec['match']}'.")
        facts = {f"{step['collects']}_found": bool(found)}
        if found:
            node = found[0]
            facts.update({key: node["properties"][key] for key in spec.get("exposes", []) if key in node["properties"]})
            return node, False, facts
        facts.update(spec.get("defaults") or {})
        policy = spec.get("on_missing", "continue")
        if policy == "reject":
            raise WorkflowError("not_found", f"No {spec['object_type']} matches '{value}'.", hint=step.get("hint"))
        if policy == "create":
            declared = {p["name"] for p in self.store.object_types()[spec["object_type"]]["properties"]}
            number = 1 + sum(1 for n in candidates if n["source"] == "runtime")
            node = self.store.add_node(f"{spec['object_type'].upper()}_NEW_{number:03d}", spec["object_type"], value,
                                       "Added during a workflow run.",
                                       properties={k: v for k, v in (spec.get("defaults") or {}).items() if k in declared})
            return node, True, facts
        return None, False, facts

    def submit_step(self, run_id: str, step_id: str, value: str, said: str) -> dict:
        """Record the customer's answer to a step: validate it, look it up in the ontology, write the record."""
        with self._lock:
            state = self.state(run_id)
            if state["status"] != "in_progress":
                raise WorkflowError("run_closed", f"Run {run_id} is {state['status']} and can no longer be changed.")
            by_id = {step["step_id"]: step for step in state["steps"]}
            if step_id not in by_id:
                raise WorkflowError("unknown_step", f"'{step_id}' is not a step of {state['workflow']}.",
                                    steps=[{"step_id": s["step_id"], "name": s["name"], "status": s["status"]} for s in state["steps"]])
            current = by_id[step_id]
            askable = [s["step_id"] for s in state["ask_now"]]
            correcting = current["status"] == "done"
            if current["status"] == "not_applicable":
                raise WorkflowError("step_not_applicable", f"{current['name']} does not apply to this run: no arrow leads to it "
                                    "given the answers so far.", ask_now=state["ask_now"])
            if not correcting and step_id not in askable:
                raise WorkflowError("not_next_step", f"{current['name']} cannot be taken yet: an earlier step has to be answered first.",
                                    ask_now=state["ask_now"])
            step = next(s for s in self.graph(state["workflow_id"])["steps"] if s["step_id"] == step_id)
            cleaned = self._clean(step, value)
            node, created, read = self._lookup(step, cleaned)
            facts = {step["collects"]: cleaned, **read}

            number = run_id.split("_")[1]
            record_id = f"REC_{number}_{len(state['records']) + 1}"
            for old in state["records"]:
                if old["step_id"] == step_id and old["status"] == "current":
                    self.store.update_properties(old["record_id"], {"status": "superseded"})
            self.store.add_node(record_id, RECORD, f"Run {number}: {step['name']}",
                                properties={"value": cleaned, "said": said, "status": "current", "facts": facts, "recorded_at": _now()})
            self.store.add_edge(run_id, "HAS_RECORD", record_id)
            self.store.add_edge(record_id, "RECORD_OF", step_id)
            if node:
                self.store.add_edge(record_id, "RESOLVED_TO", node["node_id"])

            after = self.state(run_id)
            if after["all_steps_done"]:
                self.store.update_properties(run_id, {"status": "completed", "closed_at": _now()})
                after = self.state(run_id)
            return {
                "recorded": {"record_id": record_id, "step_id": step_id, "value": cleaned, "corrected_an_earlier_answer": correcting,
                             "matched": ({"object_id": node["node_id"], "type": node["node_type"], "name": node["canonical_name"],
                                          "newly_created": created} if node else None),
                             "facts_added": facts},
                "status": after["status"], "all_steps_done": after["all_steps_done"], "ask_now": after["ask_now"],
                "closing_guidance": after["closing_guidance"], "facts": after["facts"],
                "next": ("Every step is done. Close the conversation following closing_guidance." if after["all_steps_done"] else
                         "Ask the customer the question in ask_now."),
                "provenance": after["provenance"],
            }

    def abandon(self, run_id: str, reason: str) -> dict:
        with self._lock:
            state = self.state(run_id)
            if state["status"] != "in_progress":
                raise WorkflowError("run_closed", f"Run {run_id} is already {state['status']}.")
            self.store.update_properties(run_id, {"status": "abandoned", "closed_at": _now(), "closed_because": reason})
            state = self.state(run_id)
            return {"abandoned": True, "reason": reason, "collected_so_far": state["facts"], "provenance": state["provenance"]}
