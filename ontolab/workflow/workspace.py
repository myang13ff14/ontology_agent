"""The workflow workspace: the workflow ontology in its own database, with the generic
workflow engine and its three tools."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from ..agents.configs import AgentConfig
from ..config import DATA_DIR, Settings
from ..db import Database
from ..ontology.definition import load_definition
from ..ontology.ingest import content_hash, ingest
from ..ontology.store import OntologyStore
from ..tools.registry import ToolRegistry
from .builder import WorkflowBuilder
from .engine import WorkflowEngine
from .tools import TOOL_NAMES, register_workflow_tools

ONTOLOGY_PATH = DATA_DIR / "ontology" / "workflow_intake.yaml"
SAVED_WORKFLOWS_PATH = DATA_DIR / "workflows" / "saved_workflows.json"
CONFIG = AgentConfig("W", "Workflow agent", "Leads a customer through a business workflow stored in the ontology.", TOOL_NAMES)

SYSTEM_PROMPT = """\
You are a Lenovo support agent on a voice call, taking a customer through a business process. You are working on \
workflow run {run_id}; pass that id to every tool.

You do not know the process in advance. It is stored in an ontology and you reach it only through your tools. The tools \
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

Your words are spoken aloud by a voice system, and the customer is not technical. So:
- One or two short sentences per turn, and exactly one question.
- Plain spoken English. No lists, numbering, bullet points, headings, bold or symbols.
- Briefly acknowledge what the customer just said before the next question.
- Read codes such as serial numbers back one character at a time when confirming them.
- Never mention ids, tools, steps, facts or the ontology."""


@dataclass
class WorkflowWorkspace:
    """Duck-types the parts of Services that the agent runtime uses."""
    settings: Settings
    db: Database
    store: OntologyStore
    registry: ToolRegistry
    engine: WorkflowEngine
    builder: WorkflowBuilder
    terminology: None = None

    def system_prompt(self, run_id: str) -> str:
        return SYSTEM_PROMPT.format(run_id=run_id)

    def reset(self) -> dict:
        """Re-ingest the ontology file: runs started in the lab and customers they added are removed.
        Workflows drawn in the builder are kept: they are re-applied from their own file."""
        loaded = ingest(self.db, ONTOLOGY_PATH)
        self.builder.apply_saved()
        return loaded

    def status(self) -> dict:
        meta = self.store.meta()
        counts = {r["node_type"]: r["n"] for r in self.db.query("SELECT node_type, COUNT(*) AS n FROM kg_node GROUP BY 1 ORDER BY 1")}
        return {"ontology": {"name": meta["name"], "version": self.store.version(), "is_synthetic": meta["is_synthetic"]},
                "counts": counts, "tools": list(CONFIG.tools)}


def build_workflow_workspace(settings: Settings | None = None, db_path: str | None = None,
                             saved_path: str | Path | None = None) -> WorkflowWorkspace:
    """`saved_path` is where drawn workflows are kept. An in-memory workspace keeps none unless a path is given."""
    settings = settings or Settings()
    path = db_path or str(Path(settings.runs_dir) / "workflow.duckdb")
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = Database(path)
    store = OntologyStore(db, settings.limits)
    definition = load_definition(ONTOLOGY_PATH)  # reload whenever the file has changed; that removes lab-created runs
    if db.scalar("SELECT content_hash FROM ontology_meta") != content_hash(definition):
        ingest(db, definition)
    engine = WorkflowEngine(store)
    registry = ToolRegistry(store.version, settings.tool_timeout_s)
    register_workflow_tools(registry, engine)
    if saved_path is None and path != ":memory:":
        saved_path = os.environ.get("ONTOLAB_WORKFLOWS_FILE", str(SAVED_WORKFLOWS_PATH))
    builder = WorkflowBuilder(store, engine, Path(saved_path) if saved_path else None)
    builder.apply_saved()
    return WorkflowWorkspace(settings, db, store, registry, engine, builder)
