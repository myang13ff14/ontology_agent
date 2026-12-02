"""A generic engine for business workflows.

Nothing here knows what any particular workflow is about. A workflow is the business
process: a graph of steps joined by arrows, kept in the workflow store. It is not part
of the ontology. The ontology is the knowledge, and a step may attach to it.

    workflow:  steps {ask, collects, value_type, pattern, choices, binding}  and  arrows {condition}
    run:       the answers recorded for one conversation, kept in the workflow store
    ontology:  the objects an answer is matched against (for example Customer, RegisteredDevice)

Each step does up to three things with the customer's answer:
  * validates it (value type, pattern, allowed choices);
  * looks it up in the ontology, if ontology is attached to the step: the answer is matched
    against objects of the attached type, and properties of the match become facts of the run;
  * records it in the run, with the id of the ontology object it matched.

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
from contextlib import contextmanager
from datetime import datetime

from ..errors import ToolError
from ..ontology import rules
from ..ontology.store import OntologyStore
from ..text import contains_phrase, normalize
from .store import WorkflowError, WorkflowStore

# A troubleshoot step hands the conversation to the troubleshooting engine: a case is opened in the troubleshooting
# ontology and worked check by check. The step is done when the case is closed, and it adds these facts.
TROUBLESHOOT = "troubleshoot"
TROUBLESHOOT_FACTS = ("fixed", "symptom", "solution")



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


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class WorkflowEngine:
    def __init__(self, knowledge: OntologyStore, workflows: WorkflowStore, troubleshooting=None):
        self.knowledge = knowledge              # the ontology: what answers are matched against
        self.workflows = workflows              # the workflows and their runs
        self.troubleshooting = troubleshooting  # the troubleshooting engine, for troubleshoot steps (optional)
        self._lock = threading.RLock()

    @contextmanager
    def exclusive(self):
        """Hold off every run change while something else changes the stores (a reset).

        Lock order, everywhere: engine, then workflow store, then database. A run change takes them in that
        order (the database last, when it looks an answer up), so anything that needs more than one must too."""
        with self._lock, self.workflows._lock:
            yield

    # ------------------------------------------------------------ definitions

    def graph(self, workflow_id: str, definition: dict | None = None) -> dict:
        """The workflow as drawn: its steps (in an order every arrow respects), its outcomes, and the arrows.
        An arrow leaves a step and leads to a step or an outcome. `definition` reads a given revision
        (the one a run started with) instead of the current one."""
        definition = definition or self.workflows.get(workflow_id)
        drawn = sorted(definition["steps"], key=lambda s: (s.get("x", 0), s.get("y", 0), s["step_id"]))
        steps = {s["step_id"]: {**s, "lookup": s.get("binding")} for s in drawn}
        outcomes = {o["outcome_id"]: o for o in definition.get("outcomes") or []}
        arrows = [{"from": a["source"], "to": a["target"], "condition": a.get("condition")}
                  for a in definition["arrows"] if a["source"] in steps and (a["target"] in steps or a["target"] in outcomes)]
        order = topological_order(list(steps) + list(outcomes), arrows)
        if order is None:
            raise WorkflowError("bad_definition", f"Workflow {workflow_id} has arrows that form a loop.")
        return {"steps": [steps[node] for node in order if node in steps], "outcomes": list(outcomes.values()), "arrows": arrows}

    def list_workflows(self) -> dict:
        return {"workflows": [{"workflow_id": w["workflow_id"], "name": w["name"], "definition": w.get("definition", ""),
                               "editable_in_builder": True, "from_file": w["workflow_id"] in self.workflows.shipped_ids,
                               "steps": [{"step_id": s["step_id"], "name": s["name"], "collects": s["collects"],
                                          "attached_ontology": (s.get("binding") or {}).get("object_type")} for s in graph["steps"]],
                               "outcomes": [{k: o.get(k) for k in ("outcome_id", "name", "kind")} for o in graph["outcomes"]],
                               "arrows": graph["arrows"]}
                              for w in self.workflows.definitions.values() for graph in [self.graph(w["workflow_id"])]],
                "provenance": {"node_ids": [], "edge_ids": []}}

    # -------------------------------------------------------------- run state

    def state(self, run_id: str) -> dict:
        """Where the run stands: every step with its status, the facts so far, and what may be asked now."""
        run = self.workflows.run(run_id)
        # A run follows the workflow as it was when the run started. Editing the workflow affects later runs only.
        workflow = run.get("definition") or self.workflows.get(run["workflow_id"])
        graph = self.graph(run["workflow_id"], workflow)
        records = sorted(run["records"], key=lambda r: (r["recorded_at"], r["record_id"]))
        # Is each matched object still in the ontology? A changed ontology file can remove one.
        # (A troubleshooting case lives in the troubleshooting ontology and is checked there.)
        referenced = list(dict.fromkeys(r["resolved_to"]["object_id"] for r in records
                                        if r.get("resolved_to") and not r["resolved_to"].get("ontology")))
        present = {row["node_id"] for row in self.knowledge.db.query(
            f"SELECT node_id FROM kg_node WHERE node_id IN ({', '.join('?' for _ in referenced)})", referenced)} if referenced else set()
        present |= {r["resolved_to"]["object_id"] for r in records if r.get("resolved_to") and r["resolved_to"].get("ontology")
                    and self._case_exists(r["resolved_to"]["object_id"])}
        records = [{**r, "resolved_to": {**r["resolved_to"], "in_ontology": r["resolved_to"]["object_id"] in present}}
                   if r.get("resolved_to") else r for r in records]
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
                          "value_type": step["value_type"], "choices": step.get("choices") or None, "hint": step.get("hint"),
                          "attached_ontology": (step.get("lookup") or {}).get("object_type"),
                          "reached_when": [{"after": next(s["name"] for s in graph["steps"] if s["step_id"] == a["from"]),
                                            "condition": a["condition"]} for a in incoming],
                          "status": status[step_id], "value": record["value"] if done else None, "said": record["said"] if done else None,
                          "resolved_to": record["resolved_to"] if done else None})

        pending = [step for step in steps if step["status"] == "pending"]
        complete = not pending
        open_run = run["status"] == "in_progress"

        # Outcomes: an outcome is reached when an arrow into it is followed. When every step is done, the run ends
        # at the first outcome reached, in the order they are listed. A workflow with no outcomes simply completes.
        outcomes = []
        for node in graph["outcomes"]:
            incoming = [a for a in graph["arrows"] if a["to"] == node["outcome_id"]]
            outcome_status = ("reached" if node["outcome_id"] in reached else
                              "later" if any(status[a["from"]] in ("pending", "later") for a in incoming) else "not_reached")
            outcomes.append({"outcome_id": node["outcome_id"], "name": node["name"], "kind": node["kind"], "status": outcome_status,
                             "reached_when": [{"after": next(s["name"] for s in graph["steps"] if s["step_id"] == a["from"]),
                                               "condition": a["condition"]} for a in incoming]})
        ending = next((node for node in graph["outcomes"] if node["outcome_id"] in reached), None) if complete else None
        return {
            "run_id": run_id, "workflow_id": run["workflow_id"], "workflow": workflow["name"],
            **{k: v for k, v in run.items() if k not in ("run_id", "workflow_id", "records", "definition")},
            "all_steps_done": complete, "facts": facts, "steps": steps, "outcomes": outcomes,
            "outcome": {k: ending[k] for k in ("outcome_id", "name", "kind")} if ending else None,
            "ask_now": [self._asking(run, step) for step in pending] if open_run else [],
            "opening": workflow.get("opening") if not records else None,
            "closing_guidance": ((ending or {}).get("closing") or workflow.get("closing")) if complete else None,
            "records": records,
            # Provenance lists ontology objects only: the knowledge this run touched.
            "provenance": {"node_ids": [object_id for object_id in referenced if object_id in present],
                           "edge_ids": []},
        }

    def _asking(self, run: dict, step: dict) -> dict:
        item = {k: step[k] for k in ("step_id", "name", "ask", "value_type", "choices", "hint")}
        if step["value_type"] == TROUBLESHOOT:
            case_id = (run.get("cases") or {}).get(step["step_id"])
            item["case_id"] = case_id
            item["how"] = ("Troubleshoot with the customer. " + (
                f"Case {case_id} is open: keep working it with the troubleshooting tools." if case_id else
                "Call start_troubleshooting with the customer's description of the problem; it opens a case.")
                + " When the case is resolved, escalated, or has a solution selected, call submit_step with the case id.")
        return item

    def _case_exists(self, case_id: str) -> bool:
        if not self.troubleshooting:
            return False
        try:
            self.troubleshooting.case_state(case_id)
            return True
        except ToolError:
            return False

    def list_runs(self) -> list[dict]:
        runs = [{"run_id": run_id, "workflow": (run.get("definition") or self.workflows.definitions.get(run["workflow_id"], {})).get("name", run["workflow_id"]),
                 **{k: v for k, v in run.items() if k not in ("records", "definition")}} for run_id, run in self.workflows.runs.items()]
        return sorted(runs, key=lambda r: (r.get("started_at") or "", r["run_id"]), reverse=True)

    # ----------------------------------------------------------------- writes

    def start_run(self, workflow_id: str, opened_with: str = "") -> dict:
        with self._lock, self.workflows.changing_runs():
            definition = self.workflows.snapshot(workflow_id)
            number = 1 + max((int(run_id.split("_")[1]) for run_id in self.workflows.runs), default=0)
            run_id = f"RUN_{number:03d}"
            self.workflows.runs[run_id] = {"run_id": run_id, "workflow_id": workflow_id, "status": "in_progress",
                                           "opened_with": opened_with, "started_at": _now(), "records": [],
                                           "definition": definition}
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
        candidates = self.knowledge.all_nodes(spec["object_type"])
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
            declared = {p["name"] for p in self.knowledge.object_types()[spec["object_type"]]["properties"]}
            number = 1 + sum(1 for n in candidates if n["source"] == "runtime")
            node = self.knowledge.add_node(f"{spec['object_type'].upper()}_NEW_{number:03d}", spec["object_type"], value,
                                       "Added during a workflow run.",
                                       properties={k: v for k, v in (spec.get("defaults") or {}).items() if k in declared})
            return node, True, facts
        return None, False, facts

    def submit_step(self, run_id: str, step_id: str, value: str, said: str) -> dict:
        """Record the customer's answer to a step: validate it, look it up in the attached ontology, write the record.
        All or nothing: if the run cannot be written, the answer is not kept and an object created for it is removed."""
        created: list[str] = []
        with self._lock:
            try:
                with self.workflows.changing_runs():
                    return self._submit(run_id, step_id, value, said, created)
            except BaseException:
                for node_id in created:
                    self.knowledge.remove_node(node_id)
                raise

    def _submit(self, run_id: str, step_id: str, value: str, said: str, created_objects: list[str]) -> dict:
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
        step = next(s for s in self.graph(state["workflow_id"], self.workflows.run(run_id).get("definition"))["steps"]
                    if s["step_id"] == step_id)
        if step["value_type"] == TROUBLESHOOT:
            cleaned, node, read = self._troubleshooting_result(self.workflows.run(run_id), step, value)
            created = False
        else:
            cleaned = self._clean(step, value)
            node, created, read = self._lookup(step, cleaned)
            if created:
                created_objects.append(node["node_id"])
        facts = {step["collects"]: cleaned, **read}

        number = run_id.split("_")[1]
        run = self.workflows.run(run_id)
        record_id = f"REC_{number}_{len(run['records']) + 1}"
        for old in run["records"]:
            if old["step_id"] == step_id and old["status"] == "current":
                old["status"] = "superseded"
        run["records"].append({
            "record_id": record_id, "step_id": step_id, "step": step["name"], "value": cleaned, "said": said, "status": "current",
            "facts": facts, "recorded_at": _now(),
            # The only link from a run into the ontology: the id of the object the answer matched or created.
            "resolved_to": ({"object_id": node["node_id"], "type": node["node_type"], "name": node["canonical_name"],
                             **({"ontology": node["ontology"]} if node.get("ontology") else {})} if node else None)})

        after = self.state(run_id)
        if after["all_steps_done"]:
            run.update(status="completed", closed_at=_now(), outcome=after["outcome"])
            after = self.state(run_id)
        return {
            "recorded": {"record_id": record_id, "step_id": step_id, "value": cleaned, "corrected_an_earlier_answer": correcting,
                         "matched": ({"object_id": node["node_id"], "type": node["node_type"], "name": node["canonical_name"],
                                      "newly_created": created} if node else None),
                         "facts_added": facts},
            "status": after["status"], "all_steps_done": after["all_steps_done"], "ask_now": after["ask_now"],
            "outcome": after["outcome"], "closing_guidance": after["closing_guidance"], "facts": after["facts"],
            "next": (f"Every step is done{'; the run ends in: ' + after['outcome']['name'] if after['outcome'] else ''}. "
                     "Close the conversation following closing_guidance." if after["all_steps_done"] else
                     "Ask the customer the question in ask_now."),
            "provenance": after["provenance"],
        }

    # ---------------------------------------------------------- troubleshooting

    def _troubleshoot_step(self, run_id: str, step_id: str) -> dict:
        state = self.state(run_id)
        if state["status"] != "in_progress":
            raise WorkflowError("run_closed", f"Run {run_id} is {state['status']} and can no longer be changed.")
        step = next((s for s in state["steps"] if s["step_id"] == step_id), None)
        if not step or step["value_type"] != TROUBLESHOOT:
            raise WorkflowError("not_a_troubleshoot_step", f"'{step_id}' is not a troubleshooting step of {state['workflow']}.",
                                ask_now=state["ask_now"])
        if step_id not in [s["step_id"] for s in state["ask_now"]]:
            raise WorkflowError("not_next_step", f"{step['name']} cannot be started yet.", ask_now=state["ask_now"])
        if not self.troubleshooting:
            raise WorkflowError("troubleshooting_unavailable", "Troubleshooting is not connected to this workflow workspace.")
        return state

    def start_troubleshooting(self, run_id: str, step_id: str, description: str) -> dict:
        """Open a troubleshooting case for a troubleshoot step, from the customer's own description of the problem.
        The device is linked when the model the workflow found is one the troubleshooting ontology knows."""
        with self._lock:
            state = self._troubleshoot_step(run_id, step_id)
            existing = (self.workflows.run(run_id).get("cases") or {}).get(step_id)
            if existing and self.troubleshooting.case_state(existing)["status"] == "in_progress":
                case = self.troubleshooting.case_state(existing)
            else:
                model = str(state["facts"].get("model") or "")
                device = next((d["node_id"] for d in self.troubleshooting.store.all_nodes("Device") if model and any(
                    contains_phrase(model, name) or contains_phrase(name, model) for name in [d["canonical_name"]] + d["synonyms"])), None)
                with self.workflows.changing_runs():
                    case = self.troubleshooting.open_case(description, device, channel="voice")
                    self.workflows.run(run_id).setdefault("cases", {})[step_id] = case["case_id"]
            return {"case_id": case["case_id"], "device": case["device"], "status": case["status"],
                    "next": "Run the customer's description through match_symptoms and record an assessment, then call "
                            "suggest_next_check and lead the customer through it one step at a time. Pass this case_id to "
                            "every troubleshooting tool. When the case is resolved, escalated, or has a solution selected, "
                            "call submit_step for this step with the case id.",
                    "facts_known": {k: v for k, v in state["facts"].items() if k in ("model", "warranty_status", "warranty_end")}}

    def _troubleshooting_result(self, run: dict, step: dict, value: str) -> tuple[str, dict, dict]:
        """A troubleshoot step is done when its case is closed: fixed (resolved), or not (escalated, or a solution such
        as a repair selected but not confirmed as a fix). Returns the case id, the case, and the facts it adds."""
        if not self.troubleshooting:
            raise WorkflowError("troubleshooting_unavailable", "Troubleshooting is not connected to this workflow workspace.")
        case_id = (run.get("cases") or {}).get(step["step_id"])
        if not case_id:
            raise WorkflowError("troubleshooting_not_started", f"{step['name']}: no case has been opened yet. Call start_troubleshooting first.")
        if str(value).strip() and str(value).strip() != case_id:
            raise WorkflowError("wrong_case", f"{step['name']} is being worked as case {case_id}, not '{value}'.", case_id=case_id)
        case = self.troubleshooting.case_state(case_id)
        if case["status"] == "in_progress" and not case["selected_solution"]:
            raise WorkflowError("troubleshooting_not_finished", f"Case {case_id} is still open. Keep troubleshooting with the customer.",
                                hint="Continue with suggest_next_check. Use select_solution with outcome 'resolved' once the customer "
                                     "confirms the fix worked, or escalate_case if it cannot be fixed on this call.")
        symptom = case["confirmed_symptom"]
        facts = {"fixed": case["status"] == "resolved",
                 "symptom": symptom["name"] if symptom else None,
                 "solution": case["selected_solution"]["name"] if case["selected_solution"] else None}
        node = {"node_id": case_id, "node_type": "SupportCase", "canonical_name": case["name"], "ontology": "troubleshooting"}
        return case_id, node, facts

    def abandon(self, run_id: str, reason: str) -> dict:
        with self._lock, self.workflows.changing_runs():
            state = self.state(run_id)
            if state["status"] != "in_progress":
                raise WorkflowError("run_closed", f"Run {run_id} is already {state['status']}.")
            self.workflows.run(run_id).update(status="abandoned", closed_at=_now(), closed_because=reason)
            state = self.state(run_id)
            return {"abandoned": True, "reason": reason, "collected_so_far": state["facts"], "provenance": state["provenance"]}
