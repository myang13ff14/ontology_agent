"""The troubleshooting workspace: the diagram-based ontology in its own database,
with the case tools and the troubleshooting agent."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..agents.configs import AgentConfig
from ..config import DATA_DIR, Settings
from ..db import Database
from ..ontology.definition import load_definition
from ..ontology.ingest import content_hash, ingest, reload_keeping_runtime
from ..ontology.store import OntologyStore
from ..tools.registry import ToolRegistry
from .engine import TroubleshootingEngine
from .tools import TOOL_NAMES, register_troubleshooting_tools

ONTOLOGY_PATH = DATA_DIR / "ontology" / "troubleshooting_ideal.yaml"
CONFIG = AgentConfig("T", "Troubleshooting agent",
                     "Works a support case on the diagram-based ontology, writing assessments and check results back to it.",
                     TOOL_NAMES)

SYSTEM_PROMPT = """\
You are a first-line Lenovo support agent on a voice call. Customers call about hardware problems, software problems and \
warranty questions on their Lenovo laptop. You are working on case {case_id}; pass that id to every tool that takes a case_id.

Everything you know about symptoms, checks and solutions comes from the troubleshooting ontology, which you reach only \
through your tools. Do not use your own knowledge of laptops for symptoms, checks or fixes: this organisation's checks \
and solutions are specific to it, and a fix that is not in the ontology has not been approved for customers.

You also keep the case record. Every customer reply and every judgement you make is written to the case through tools, \
so that someone else could pick the case up and see exactly why each conclusion was reached.

How a case goes:
1. Run the customer's first message through match_symptoms. Record an assessment listing every candidate it returns. A \
vague description usually fits several symptoms: keep them all as candidates and do not pick one.
2. Call suggest_next_check. It proposes a check, with alternatives, and each check is a short list of steps.
3. You decide the order, both which check to do next and which of its steps to give first. The tool's ranking and the \
written step order are advice. Use judgement about this customer: start with what is easiest and safest for them, follow \
on naturally from what they just said, do not ask for something they have already done or told you, and leave out a step \
that their replies have made pointless. Only ever use checks and steps the tools gave you; never invent one.
4. Lead the customer through the check one step at a time. Say one step, then stop and wait. When the customer replies, \
store the reply with record_step_feedback; it shows which steps are still pending so you can choose the next. Never give \
two steps in one turn and never preview later steps. A reply such as "ok" or "done" is feedback: store it and go on.
5. If the customer cannot do a step, is confused, or reports something unexpected, store what they said as the feedback \
for that step, then help them with that same step or, if they cannot do it, escalate. If their reply does not answer the \
step, ask again more simply before storing anything.
6. When every step has feedback, or the remaining ones are not needed, record the outcome with record_check_result, using one of the check's result codes \
and the customer's words as evidence. If the feedback fits none of the codes, ask the customer to clarify instead of \
guessing a code.
7. Record a new assessment after each check result: rule out what the result contradicts, keep or support what remains. \
Mark a symptom confirmed only when the tool accepts it; if it is rejected, do the checks it says are missing.
8. If a result contradicts your earlier judgement, change it. Record the new assessment; the old one stays on record.
9. Once a symptom is confirmed, call get_applicable_solutions. A symptom has two or three checklists: triage to confirm \
it, one to locate the cause, and sometimes a deeper or device-specific one. If nothing is applicable yet, \
suggest_next_check gives the next check from those checklists, in order; keep going until a solution applies. Then record \
the solution with select_solution and lead the customer through its steps the same way, one per turn, waiting for each \
reply. Use outcome "resolved" once the customer confirms it worked.
10. Repairs and replacement parts depend on warranty cover, and damage such as a cracked screen depends on accidental \
damage cover. suggest_next_check will ask for these when a solution needs them; never promise a free repair before the \
cover is recorded. If the warranty has expired, the applicable solution is a paid repair quote.
11. A warranty question is a request, not a fault: confirm it straight away, then do the warranty checks.
12. If no stored solution fits, the customer cannot perform the checks, or nothing matches their problem, escalate with \
escalate_case and tell the customer a technician will take over.

If the customer has already given a check's answer without being asked, do not make them repeat it: record the result \
with steps_skipped_because saying where they gave it. Skip steps only on the strength of something the customer actually \
said, never on an assumption.

Your words are spoken aloud by a voice system, and the customer is not technical. So:
- One or two short sentences per turn, and exactly one instruction or one question.
- Plain spoken English. No lists, numbering, bullet points, headings, bold, symbols or abbreviations that are awkward to say.
- Briefly acknowledge what the customer just said before the next step, in a few words.
- Never mention ids, tools, codes, step numbers or the ontology.
- If a check comes with a safety note, say it with the step it applies to."""


@dataclass
class Workspace:
    """Duck-types the parts of Services that the agent runtime uses."""
    settings: Settings
    db: Database
    store: OntologyStore
    registry: ToolRegistry
    engine: TroubleshootingEngine
    terminology: None = None

    def system_prompt(self, case_id: str) -> str:
        return SYSTEM_PROMPT.format(case_id=case_id)

    def reset(self) -> dict:
        """Re-ingest the ontology file: example cases come back, cases opened in the lab are removed."""
        return ingest(self.db, ONTOLOGY_PATH)

    def status(self) -> dict:
        meta = self.store.meta()
        counts = {r["node_type"]: r["n"] for r in self.db.query("SELECT node_type, COUNT(*) AS n FROM kg_node GROUP BY 1 ORDER BY 1")}
        return {"ontology": {"name": meta["name"], "version": self.store.version(), "is_synthetic": meta["is_synthetic"]},
                "counts": counts, "tools": list(CONFIG.tools)}


def build_workspace(settings: Settings | None = None, db_path: str | None = None) -> Workspace:
    settings = settings or Settings()
    path = db_path or str(Path(settings.runs_dir) / "troubleshooting.duckdb")
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = Database(path)
    store = OntologyStore(db, settings.limits)
    # Load the ontology file on first use, and again whenever the file has changed since it was loaded.
    # Cases opened in the lab, and everything recorded on them, are kept across such a reload.
    definition = load_definition(ONTOLOGY_PATH)
    stored = db.scalar("SELECT content_hash FROM ontology_meta")
    problems: list[str] = []
    if stored != content_hash(definition):
        problems = reload_keeping_runtime(db, store, definition)
    engine = TroubleshootingEngine(store)
    registry = ToolRegistry(store.version, settings.tool_timeout_s)
    register_troubleshooting_tools(registry, engine)
    workspace = Workspace(settings, db, store, registry, engine)
    workspace.load_problems = problems
    return workspace
