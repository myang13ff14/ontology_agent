"""API for automatic ontology generation from uploaded transcripts. The result is read through the ordinary ontology
endpoints with workspace=generated."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..auto_ontology.workspace import AutoOntologyWorkspace
from ..db import loads
from ..errors import ToolError

router = APIRouter(prefix="/auto-ontology", tags=["auto-ontology"])
state: dict[str, Any] = {}


def install(workspace: AutoOntologyWorkspace) -> None:
    state["workspace"] = workspace


def ws() -> AutoOntologyWorkspace:
    return state["workspace"]


def _call(fn, *args):
    try:
        return fn(*args)
    except ToolError as exc:
        raise HTTPException(409 if exc.code in ("generation_running",) else 400, exc.message) from None


class UploadRequest(BaseModel):
    filename: str = Field(max_length=200)
    content: str = Field(description="The file's text (UTF-8).")


class RemoveRequest(BaseModel):
    transcript_ids: list[str] | None = Field(default=None, description="Omit to remove every transcript.")


@router.get("/status")
def status() -> dict:
    return ws().status()


@router.get("/sources")
def list_sources() -> dict:
    return {"sources": ws().sources()}


@router.get("/sources/{transcript_id}")
def get_source(transcript_id: str) -> dict:
    turns = ws().db.query("SELECT turn_index, speaker, text FROM src_turn WHERE transcript_id = ? ORDER BY turn_index",
                          [transcript_id])
    if not turns:
        raise HTTPException(404, f"There is no transcript '{transcript_id}'.")
    case = ws().db.query("SELECT * FROM kb_case WHERE transcript_id = ?", [transcript_id])
    steps = ws().db.query("SELECT * FROM kb_step WHERE transcript_id = ? ORDER BY step_no", [transcript_id])
    for row in case + steps:
        row["evidence"] = loads(row.get("evidence"), [])
    for row in case:
        row["missing_information"] = loads(row.get("missing_information"), [])
    return {"transcript_id": transcript_id, "turns": turns, "case": case[0] if case else None, "steps": steps}


@router.post("/upload")
def upload(body: UploadRequest) -> dict:
    return _call(ws().upload, body.filename, body.content)


@router.post("/sample")
def load_sample() -> dict:
    return _call(ws().load_samples)


@router.post("/sources/remove")
def remove(body: RemoveRequest) -> dict:
    return _call(ws().remove_sources, body.transcript_ids)


@router.post("/generate")
def start() -> dict:
    return _call(ws().start)


@router.get("/rules")
def rule_candidates() -> dict:
    rows = ws().db.query("SELECT * FROM kb_rule_candidate ORDER BY support DESC, symptom")
    for row in rows:
        row["outcomes"], row["transcripts"] = loads(row["outcomes"], {}), loads(row["transcripts"], [])
    return {"rules": rows}


@router.get("/export")
def export() -> dict:
    """The generated ontology as a definition (the same format as data/ontology/*.yaml)."""
    path = ws().export_path
    if not path or not path.exists():
        raise HTTPException(404, "Nothing has been generated yet.")
    import yaml
    return yaml.safe_load(path.read_text())


@router.post("/reset")
def reset() -> dict:
    return _call(ws().reset)
