"""The workflow workspace. It holds two separate things:

  * the workflow store: the business workflows and their runs (not ontology);
  * an ontology: the knowledge the workflow steps attach to, in its own database.

The generic workflow engine and its three tools sit on top of both."""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass
from pathlib import Path

from ..agents.configs import AgentConfig
from ..config import DATA_DIR, Settings
from ..db import Database
from ..errors import ToolError
from ..ontology.definition import load_definition
from ..ontology.ingest import content_hash, ingest, reload_keeping_runtime
from ..ontology.store import OntologyStore
from ..tools.registry import ToolRegistry
from .builder import WorkflowBuilder
from .engine import WorkflowEngine
from .store import WorkflowStore
from ..troubleshooting.tools import TOOL_NAMES as TROUBLESHOOTING_TOOLS
from .tools import TOOL_NAMES, register_workflow_tools

ONTOLOGY_PATH = DATA_DIR / "ontology" / "support_reference.yaml"
SHIPPED_WORKFLOWS_PATH = DATA_DIR / "workflows" / "shipped_workflows.yaml"
SAVED_WORKFLOWS_PATH = DATA_DIR / "workflows" / "saved_workflows.json"
CONFIG = AgentConfig("W", "Workflow agent", "Leads a customer through a business workflow; each step can look its answer up in the ontology.", TOOL_NAMES)

SYSTEM_PROMPT = """\
You are a Lenovo support agent on a voice call, taking a customer through a business process. You are working on \
workflow run {run_id}; pass that id to every tool.

You do not know the process in advance. You reach it only through your tools. The tools \
tell you which question to ask next, check each answer, and decide when the process is complete. Never ask for something \
the tools have not told you to ask for, and never treat a step as done until submit_step has accepted it.

How a run goes:
1. Call get_workflow_state. If it has an opening, say it, then ask the question in ask_now.
2. When the customer answers, call submit_step with the step, the bare value, and their words. If the answer covers \
several steps at once, submit each of them, in the order the workflow allows.
3. If submit_step rejects the value, do not guess a different one: use the hint to ask again. If it says a step cannot \
be taken yet, ask what ask_now says instead.
4. The result tells you what the answer matched in the records and what to ask next. Use what it matched naturally, \
for example the model found for a serial number, and do not invent details it did not return.
5. When ask_now offers several questions, you choose the order and ask them one per turn. When it offers one, ask that one.
6. If the customer corrects an earlier answer, submit that step again with the new value.
7. If the customer's reply does not answer the question, ask again more simply before submitting anything.
8. When all_steps_done is true, tell the customer what happens next, following closing_guidance and the facts. Then stop.
9. If the customer refuses, cannot provide an answer after a few tries, or wants something else, call abandon_workflow \
and tell them a colleague will follow up.

{troubleshooting}Your words are spoken aloud by a voice system, and the customer is not technical. So:
- One or two short sentences per turn, and exactly one question.
- Plain spoken English. No lists, numbering, bullet points, headings, bold or symbols.
- Briefly acknowledge what the customer just said before the next question.
- Read codes such as serial numbers back one character at a time when confirming them.
- Never mention ids, tools, steps, facts or the ontology."""


class ResetError(RuntimeError):
    """A reset did not happen. The message says whether everything was left as it was."""


def _missing_references(store: OntologyStore, workflows: WorkflowStore) -> list[str]:
    """Saved answers that point at an ontology object which is not there any more."""
    present = {node["node_id"] for node in store.all_nodes()}
    missing = sorted({(run_id, record["resolved_to"]["object_id"]) for run_id, run in workflows.runs.items()
                      for record in run["records"] if record.get("resolved_to") and not record["resolved_to"].get("ontology")
                      and record["resolved_to"]["object_id"] not in present})
    return [f"{run_id} recorded an answer that matched {object_id}, which is no longer in the ontology. The answer is kept; "
            "the link is shown as missing." for run_id, object_id in missing]


TROUBLESHOOTING_SECTION = """\
Troubleshooting steps. A step whose value_type is troubleshoot means: fix the problem with the customer before going \
on. For it:
- Call start_troubleshooting with the customer's description of the problem. It opens a case and gives you its case_id.
- Then work the case with the troubleshooting tools, passing that case_id. Run the description through match_symptoms \
and record an assessment with every candidate. Call suggest_next_check, and lead the customer through the check one \
step at a time: say one step, wait, store the reply with record_step_feedback. Record each check's outcome with \
record_check_result, and a new assessment after each one. Once a symptom is confirmed, call get_applicable_solutions; \
keep going with suggest_next_check until a solution applies, then select_solution and lead the customer through it.
- Everything about symptoms, checks and fixes comes from these tools. Never use your own knowledge of laptops for them.
- If the customer confirms the fix worked, call select_solution with outcome "resolved". If the solution is a repair or \
replacement, select it with outcome "awaiting_customer". If nothing fits or the customer cannot do the checks, call \
escalate_case.
- The workflow already knows the model and the warranty status from the serial number. If a check asks for them, \
record the result from those facts with steps_skipped_because instead of asking the customer again.
- Then call submit_step for the troubleshoot step with the case_id as the value. The workflow decides what happens \
next: nothing more if it is fixed, otherwise the details a repair needs.

"""


@dataclass
class WorkflowWorkspace:
    """Duck-types the parts of Services that the agent runtime uses."""
    settings: Settings
    db: Database
    store: OntologyStore        # the ontology: knowledge only
    workflows: WorkflowStore    # the workflows and their runs
    registry: ToolRegistry
    engine: WorkflowEngine
    builder: WorkflowBuilder
    config: AgentConfig = CONFIG   # the agent's tools: the workflow's, plus troubleshooting's when it is connected
    terminology: None = None

    def system_prompt(self, run_id: str) -> str:
        return SYSTEM_PROMPT.format(run_id=run_id, troubleshooting=TROUBLESHOOTING_SECTION if self.engine.troubleshooting else "")

    def reset(self) -> dict:
        """Remove the runs, and restore the ontology file (which removes customers added during runs).
        Workflows, shipped and drawn, are reloaded from their files."""
        try:
            definition = load_definition(ONTOLOGY_PATH)  # a broken ontology file stops here, before anything is changed
        except Exception as exc:
            raise ResetError(f"Reset failed and nothing was changed: the ontology file could not be read ({exc}).") from exc
        # Both stores change together or not at all. The runs file is written last inside the database transaction:
        # if that write fails, the runs are put back in memory and the ontology is rolled back, so a run never
        # points at a customer that has been removed.
        # Locks are taken in the same order as a run change takes them (engine, workflow store, then database);
        # taking the database first could deadlock with an answer being submitted at the same moment.
        # If the commit itself fails after the runs file has been emptied, the database rolls back and the runs are
        # put back, in memory and on disk.
        with self.engine.exclusive():
            runs_before = copy.deepcopy(self.workflows.runs)
            try:
                with self.db.transaction():
                    loaded = ingest(self.db, definition)
                    self.workflows.clear_runs()
            except Exception as exc:
                if self.workflows.runs != runs_before:
                    try:
                        self.workflows.restore_runs(runs_before)
                    except Exception as again:
                        raise ResetError(f"Reset failed ({exc}), and the runs file could not be rewritten ({again}). The ontology "
                                         "is unchanged and the runs are kept in memory; they are lost if the server stops "
                                         "before a later change writes them.") from exc
                raise ResetError(f"Reset failed and nothing was changed: {exc}") from exc
            self.builder.load()  # still exclusive: no run can start while the workflows are being reloaded
        return loaded

    def status(self) -> dict:
        meta = self.store.meta()
        counts = {r["node_type"]: r["n"] for r in self.db.query("SELECT node_type, COUNT(*) AS n FROM kg_node GROUP BY 1 ORDER BY 1")}
        return {"ontology": {"name": meta["name"], "version": self.store.version(), "is_synthetic": meta["is_synthetic"]},
                "counts": counts, "workflows": len(self.workflows.definitions), "runs": len(self.workflows.runs),
                "tools": list(self.config.tools), "troubleshooting_connected": self.engine.troubleshooting is not None}


def build_workflow_workspace(settings: Settings | None = None, db_path: str | None = None,
                             saved_path: str | Path | None = None, runs_path: str | Path | None = None,
                             troubleshooting=None) -> WorkflowWorkspace:
    """`saved_path` is where drawn workflows are kept and `runs_path` where runs are kept. An in-memory
    workspace keeps neither on disk unless a path is given."""
    settings = settings or Settings()
    path = db_path or str(Path(settings.runs_dir) / "workflow_knowledge.duckdb")
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = Database(path)
    store = OntologyStore(db, settings.limits)
    definition = load_definition(ONTOLOGY_PATH)  # reload whenever the ontology file has changed
    problems: list[str] = []
    if db.scalar("SELECT content_hash FROM ontology_meta") != content_hash(definition):
        problems = reload_keeping_runtime(db, store, definition)
    if path != ":memory:":
        saved_path = saved_path or os.environ.get("ONTOLAB_WORKFLOWS_FILE", str(SAVED_WORKFLOWS_PATH))
        runs_path = runs_path or str(Path(settings.runs_dir) / "workflow_runs.json")
    workflows = WorkflowStore(SHIPPED_WORKFLOWS_PATH, Path(saved_path) if saved_path else None, Path(runs_path) if runs_path else None)
    # `troubleshooting` is the troubleshooting workspace. When given, troubleshoot steps work, and the agent also gets
    # the troubleshooting tools: the very same tools, on the troubleshooting ontology.
    engine = WorkflowEngine(store, workflows, troubleshooting.engine if troubleshooting else None)
    registry = ToolRegistry(store.version, settings.tool_timeout_s)
    register_workflow_tools(registry, engine)
    config = CONFIG
    if troubleshooting:
        for name in TROUBLESHOOTING_TOOLS:
            registry.register(troubleshooting.registry.get(name))
        config = AgentConfig(CONFIG.key, CONFIG.name, CONFIG.description + " Troubleshoots with the customer when a step asks for it.",
                             TOOL_NAMES + TROUBLESHOOTING_TOOLS)
    builder = WorkflowBuilder(store, workflows, engine)
    builder.load()
    builder.load_problems += problems + _missing_references(store, workflows)
    return WorkflowWorkspace(settings, db, store, workflows, registry, engine, builder, config)
