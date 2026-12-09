"""The auto-ontology workspace: uploaded transcripts, the tables extracted from them, and the ontology generated from
those, all in one DuckDB file of its own (runs/auto_ontology.duckdb), shown in the Ontology Explorer as "generated".

A generation runs in a background thread, one at a time, and keeps a log the UI polls. The previous ontology stays
loaded until a new one is complete: the new one replaces it in a single transaction.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import yaml

from ..config import DATA_DIR, Settings
from ..db import Database, dumps, loads
from ..errors import ToolError
from ..llm.base import LLMError
from ..ontology.definition import OntologyDefinition, OntologyInfo
from ..ontology.ingest import ingest
from ..ontology.store import OntologyStore
from . import extract, generate, sources
from .llm import make_structured_llm

SAMPLE_PATH = DATA_DIR / "auto_ontology" / "samples" / "keyboard_transcripts.jsonl"
SAMPLE_NOTE = "sample: synthetic keyboard-failure calls (illustrative, not real Lenovo data)"

TABLE_NOTES = {
    "src_transcript": "Uploaded transcripts: one row per call.",
    "src_turn": "Uploaded transcripts: every turn, verbatim, numbered.",
    "kb_case": "Extracted (stage 1): one row per call: product, request, how it ended, what was never established.",
    "kb_step": "Extracted (stage 1): one row per troubleshooting step: symptom, condition, action, outcome, with quotes.",
    "kb_rejected": "Extracted (stage 1): items the model proposed but whose quote was not in the transcript, so dropped.",
    "kb_profile": "Generated (stages 2-3): each column's profile, description and the object type named for it.",
    "kb_concept": "Generated (stage 4): each concept and the different wordings merged into it.",
    "kb_rule_candidate": "Generated (stage 7): symptom + condition + action → outcomes, counted. Historical, not policy.",
    "ao_run": "Generation runs: when, which model, tokens used, the log, and what was predefined versus generated.",
}

RUN_DDL = """
CREATE TABLE IF NOT EXISTS ao_run (run_id VARCHAR, started_at TIMESTAMP, finished_at TIMESTAMP, status VARCHAR,
    model VARCHAR, transcripts INTEGER, usage VARCHAR, summary VARCHAR, provenance VARCHAR, log VARCHAR, error VARCHAR);
"""


def empty_definition() -> OntologyDefinition:
    return OntologyDefinition(
        ontology=OntologyInfo(name="Auto-generated from transcripts", version="empty", synthetic=True,
                              description="Nothing generated yet. Upload transcripts in the Auto Ontology tab, then "
                                          "generate."),
        object_types=[], relationship_types=[])


class GenerationError(ToolError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass
class AutoOntologyWorkspace:
    settings: Settings
    db: Database
    store: OntologyStore
    export_path: Path | None
    llm_factory: Callable = make_structured_llm
    job: dict = field(default_factory=lambda: {"state": "idle", "log": []})
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # ------------------------------------------------------------------ sources

    def sources(self) -> list[dict]:
        return self.db.query("SELECT transcript_id, source_file, uploaded_at, turn_count FROM src_transcript "
                             "ORDER BY transcript_id")

    def upload(self, filename: str, content: str) -> dict:
        self._not_running()
        found = sources.parse_upload(filename, content)
        ids = sources.store_transcripts(self.db, found, filename)
        return {"file": filename, "transcripts": len(ids), "ids": ids}

    def load_samples(self) -> dict:
        self._not_running()
        found = sources.parse_upload(SAMPLE_PATH.name, SAMPLE_PATH.read_text())
        ids = sources.store_transcripts(self.db, found, SAMPLE_NOTE)
        return {"file": SAMPLE_NOTE, "transcripts": len(ids), "ids": ids}

    def remove_sources(self, transcript_ids: list[str] | None = None) -> dict:
        """Remove some transcripts, or all of them. The generated ontology stays until the next generation."""
        self._not_running()
        with self.db.transaction():
            if transcript_ids is None:
                self.db.execute("DELETE FROM src_turn")
                self.db.execute("DELETE FROM src_transcript")
            else:
                for tid in transcript_ids:
                    self.db.execute("DELETE FROM src_turn WHERE transcript_id = ?", [tid])
                    self.db.execute("DELETE FROM src_transcript WHERE transcript_id = ?", [tid])
        return {"remaining": len(self.sources())}

    def _not_running(self) -> None:
        if self.job.get("state") == "running":
            raise GenerationError("generation_running", "A generation is running; wait for it to finish.")

    # ------------------------------------------------------------------ generation

    def start(self, background: bool = True) -> dict:
        with self._lock:
            self._not_running()
            transcripts = sources.load_transcripts(self.db)
            if not transcripts:
                raise GenerationError("no_sources", "Upload transcripts (or load the sample) before generating.")
            try:
                llm = self.llm_factory()
            except LLMError as exc:
                raise GenerationError("no_model", str(exc)) from None
            run_id = f"AO-{_now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}"
            self.job = {"state": "running", "run_id": run_id, "stage": "extract", "started_at": _now().isoformat(),
                        "model": getattr(llm, "model", "?"), "transcripts": len(transcripts), "log": []}
        if background:
            threading.Thread(target=self._run, args=(llm, transcripts), daemon=True, name=run_id).start()
        else:
            self._run(llm, transcripts)
        return self.status()

    def _log(self, stage: str, message: str) -> None:
        self.job["stage"] = stage
        self.job["log"].append({"t": round(time.time(), 1), "stage": stage, "message": message})

    def _run(self, llm, transcripts: list[dict]) -> None:
        started = _now()
        job = self.job
        try:
            self._log("extract", f"extracting knowledge from {len(transcripts)} transcripts with {job['model']}")
            extracted = extract.extract_all(self.db, llm, transcripts, self._log)
            job["extracted"] = extracted
            if not extracted["steps"]:
                raise GenerationError("nothing_extracted", "No troubleshooting step could be extracted with evidence.")
            files = {r["source_file"] for r in self.sources()}
            definition, summary = generate.build(self.db, llm, self._log, synthetic=files <= {SAMPLE_NOTE},
                                                 source_label=", ".join(sorted(files))[:400])
            definition.ontology.version = job["run_id"]
            with self.db.transaction():
                loaded = ingest(self.db, definition)
            self._export(definition)
            self._log("done", f"loaded {loaded['nodes']} concepts and {loaded['edges']} links into the Explorer")
            job.update(state="done", summary={**extracted, **summary})
        except Exception as exc:  # reported in the UI; the previous ontology stays loaded
            self._log("failed", f"{type(exc).__name__}: {getattr(exc, 'message', None) or exc}")
            job.update(state="failed", error=getattr(exc, "message", None) or str(exc))
        finally:
            job["finished_at"] = _now().isoformat()
            job["usage"] = llm.usage.as_dict() if hasattr(llm, "usage") else None
            self.db.insert_many("ao_run", [{
                "run_id": job["run_id"], "started_at": started, "finished_at": _now(), "status": job["state"],
                "model": job["model"], "transcripts": job["transcripts"], "usage": dumps(job.get("usage")),
                "summary": dumps(job.get("summary")), "provenance": dumps(generate.PROVENANCE),
                "log": dumps(job["log"]), "error": job.get("error")}])

    def _export(self, definition: OntologyDefinition) -> None:
        """The generated ontology as a definition file: the machine-readable deliverable."""
        if not self.export_path:
            return
        self.export_path.parent.mkdir(parents=True, exist_ok=True)
        self.export_path.write_text(yaml.safe_dump(definition.model_dump(mode="json"), sort_keys=False, allow_unicode=True))

    def status(self) -> dict:
        job = dict(self.job)
        if job.get("state") == "idle":  # after a restart, show the last recorded run
            last = self.db.query("SELECT * FROM ao_run ORDER BY started_at DESC LIMIT 1")
            if last:
                r = last[0]
                job = {"state": r["status"], "run_id": r["run_id"], "model": r["model"], "transcripts": r["transcripts"],
                       "started_at": str(r["started_at"]), "finished_at": str(r["finished_at"]), "usage": loads(r["usage"]),
                       "summary": loads(r["summary"]), "log": loads(r["log"], []), "error": r["error"], "from_history": True}
        meta = self.store.meta()
        return {"job": job, "provenance": generate.PROVENANCE, "sources": len(self.sources()),
                "ontology": {"name": meta["name"], "version": meta["version"], "description": meta["description"],
                             "is_synthetic": meta["is_synthetic"]},
                "export_path": str(self.export_path) if self.export_path else None}

    def reset(self) -> dict:
        """Empty everything: transcripts, extracted tables, generated ontology and run history."""
        self._not_running()
        with self.db.transaction():
            for table in list(TABLE_NOTES):
                self.db.execute(f"DELETE FROM {table}")
            ingest(self.db, empty_definition())
        self.job = {"state": "idle", "log": []}
        if self.export_path:
            self.export_path.unlink(missing_ok=True)
        return self.status()


def build_auto_workspace(settings: Settings | None = None, db_path: str | None = None,
                         llm_factory: Callable | None = None) -> AutoOntologyWorkspace:
    settings = settings or Settings()
    path = db_path or str(Path(settings.runs_dir) / "auto_ontology.duckdb")
    export = None if path == ":memory:" else Path(settings.runs_dir) / "auto_ontology" / "generated_ontology.yaml"
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = Database(path)
    # The kb_ tables are rebuilt by every generation, so a file made by an older version simply has them recreated.
    columns = {r["column_name"] for r in db.query("SELECT column_name FROM information_schema.columns WHERE table_name = 'kb_step'")}
    if columns and "hypothesis" not in columns:
        for table in ("kb_case", "kb_step", "kb_rejected", "kb_profile", "kb_concept", "kb_rule_candidate"):
            db.execute(f"DROP TABLE IF EXISTS {table}")
    for ddl in (sources.DDL, extract.DDL, generate.DDL, RUN_DDL):
        db.execute(ddl)
    if not db.scalar("SELECT COUNT(*) FROM ontology_meta"):
        ingest(db, empty_definition())
    store = OntologyStore(db, settings.limits)
    return AutoOntologyWorkspace(settings, db, store, export, llm_factory or make_structured_llm)
