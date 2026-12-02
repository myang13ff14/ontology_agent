"""Where workflows and their runs are kept. This is not the ontology.

A workflow is the business process: steps joined by arrows. The ontology is the
knowledge the steps work with. They are stored apart:

  * workflow definitions: a YAML file of the workflows that ship with the lab, and a
    JSON file of the ones drawn in the builder (a drawn workflow with the same id
    replaces the shipped one);
  * runs: one record per conversation, with the answers given, in a JSON file;
  * the ontology: its own database, read through OntologyStore.

A step points at the ontology by naming an object type (its binding), and a recorded
answer points at the ontology object it matched by id. Nothing else crosses over.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

import yaml

from ..errors import ToolError
from .schema import check_stored_definition


class WorkflowError(ToolError):
    pass


def _write_json(path: Path, payload: dict) -> None:
    """Write to a temporary file beside the destination, then swap it in, so a crash mid-write cannot leave half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w") as out:
            out.write(json.dumps(payload, indent=1) + "\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


_RECORD_KEYS = ("record_id", "step_id", "value", "said", "status", "recorded_at", "resolved_to")


def _check_saved(workflows: object) -> None:
    if not isinstance(workflows, dict) or not all(isinstance(w, dict) for w in workflows.values()):
        raise ValueError("'workflows' must be an object of workflow objects")


def _check_runs(runs: object) -> None:
    if not isinstance(runs, dict):
        raise ValueError("'runs' must be an object")
    for run_id, run in runs.items():
        ok = (isinstance(run, dict) and isinstance(run.get("workflow_id"), str) and isinstance(run.get("status"), str)
              and isinstance(run.get("records"), list)
              and all(isinstance(r, dict) and all(k in r for k in _RECORD_KEYS) for r in run["records"]))
        if not ok:
            raise ValueError(f"run '{run_id}' does not have the expected shape")
        if "definition" in run:  # the workflow revision the run keeps: must be a workflow the engine can read
            try:
                check_stored_definition(run["definition"])
            except ValueError as exc:
                raise ValueError(f"run '{run_id}' has an invalid workflow snapshot: {str(exc).splitlines()[0]}") from None


class WorkflowStore:
    def __init__(self, shipped_path: Path | None = None, saved_path: Path | None = None, runs_path: Path | None = None):
        self.shipped_path, self.saved_path, self.runs_path = shipped_path, saved_path, runs_path
        self.definitions: dict[str, dict] = {}
        self.shipped_ids: set[str] = set()
        self.runs: dict[str, dict] = {}
        self.file_problems: list[str] = []   # files that could not be read; shown in the builder
        self._lock = threading.RLock()
        self.runs = self._read_json(runs_path, "runs", _check_runs)

    def _read_json(self, path: Path | None, key: str, check) -> dict:
        """The `key` object of a JSON file, once `check` accepts its shape. A file that cannot be read, or that parses
        but does not have the expected structure, is set aside and reported, so the workspace still starts."""
        if not path or not path.exists():
            return {}
        try:
            document = json.loads(path.read_text())
            if not isinstance(document, dict):
                raise ValueError("the file must hold a JSON object")
            content = document.get(key, {})
            check(content)
            return content
        except (ValueError, OSError) as exc:
            aside = path.with_name(f"{path.name}.unreadable")
            try:
                os.replace(path, aside)
            except OSError:
                aside = path
            self.file_problems.append(f"{path.name} could not be read ({exc}); it was set aside as {aside.name} and an empty one is used.")
            return {}

    # ------------------------------------------------------------ definitions

    def read_shipped(self) -> list[dict]:
        if not self.shipped_path or not self.shipped_path.exists():
            return []
        return (yaml.safe_load(self.shipped_path.read_text()) or {}).get("workflows", [])

    def read_saved(self) -> dict[str, dict]:
        return self._read_json(self.saved_path, "workflows", _check_saved)

    def get(self, workflow_id: str) -> dict:
        try:
            return self.definitions[workflow_id]
        except KeyError:
            raise WorkflowError("unknown_workflow", f"There is no workflow '{workflow_id}'.") from None

    def put(self, definition: dict) -> None:
        self.definitions[definition["workflow_id"]] = definition

    def remove(self, workflow_id: str) -> None:
        self.definitions.pop(workflow_id, None)

    def persist_saved(self, workflow_id: str, definition: dict | None) -> None:
        """Write a drawn workflow to the saved file, or remove it from there when `definition` is None."""
        if not self.saved_path:
            return
        with self._lock:
            saved = self.read_saved()
            if definition is None:
                saved.pop(workflow_id, None)
            else:
                saved[workflow_id] = {k: v for k, v in definition.items() if k != "from_file"}
            _write_json(self.saved_path, {
                "note": "Workflows drawn in the lab's workflow builder. A workflow here replaces the shipped one with the same id "
                        "(data/workflows/shipped_workflows.yaml). Synthetic and illustrative.",
                "workflows": saved})

    # ------------------------------------------------------------------- runs

    def snapshot(self, workflow_id: str) -> dict:
        """A copy of a workflow as it is now, for a run to keep. Later edits do not reach the copy."""
        return copy.deepcopy(self.get(workflow_id))

    def run(self, run_id: str) -> dict:
        try:
            return self.runs[run_id]
        except KeyError:
            raise WorkflowError("unknown_run", f"There is no workflow run '{run_id}'.") from None

    @contextmanager
    def changing_runs(self):
        """Change runs, then write them. If anything fails, including the write, the runs in memory are put back as
        they were, so the live workspace never shows a change that is not on disk."""
        with self._lock:
            before = copy.deepcopy(self.runs)
            try:
                yield
                if self.runs_path:
                    _write_json(self.runs_path, {"runs": self.runs})
            except BaseException:
                self.runs = before
                raise

    def restore_runs(self, runs: dict) -> None:
        """Put runs back after a reset that cleared them could not finish. Memory first, so they are not lost
        while this process runs, then the file; if the file cannot be written, that is raised."""
        with self._lock:
            self.runs = runs
            if self.runs_path:
                _write_json(self.runs_path, {"runs": self.runs})

    def clear_runs(self) -> None:
        with self.changing_runs():
            self.runs = {}
