"""What the model is asked to return at each LLM stage, as Pydantic models.

Every LLM stage asks for structured output in one of these shapes, at a fixed reasoning effort, and code then checks the
answer against what it was given, as NVIDIA auto-ontology does (`invoke_with_structured_output` + a `_sanitize_*` step).
Fields have no defaults on purpose: OpenAI's strict structured output requires every field, and a field the model
cannot fill is null, never guessed.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ------------------------------------------------------------------ stage 1: knowledge extraction (one per transcript)

class Evidence(_Strict):
    turn: int
    quote: str


class ExtractedStep(_Strict):
    symptom: str | None
    hypothesis: str | None
    condition: str | None
    action: str | None
    outcome: str | None
    basis: Literal["observed", "inferred"]
    evidence: list[Evidence]


class ExtractedCase(_Strict):
    product: str | None
    customer_request: str
    resolution: str | None
    resolution_kind: Literal["fixed_during_call", "agent_decision", "unresolved", "unknown"]
    missing_information: list[str]
    steps: list[ExtractedStep]
    evidence: list[Evidence]


# ------------------------------------------------------------------ stage 3: column descriptions and terms

class ColumnTerm(_Strict):
    column: str
    column_description: str
    term_name: str
    term_description: str


class ColumnTerms(_Strict):
    columns: list[ColumnTerm]


# ------------------------------------------------------------------ stage 4: concepts and synonyms

class Concept(_Strict):
    name: str
    description: str
    value_ids: list[int]


class ConceptGrouping(_Strict):
    concepts: list[Concept]


# ------------------------------------------------------------------ stage 5: relationship types

class RelationLabel(_Strict):
    pair_id: int
    relationship: str | None
    description: str


class RelationLabels(_Strict):
    labels: list[RelationLabel]


# ------------------------------------------------------------------ stage 7: do differing outcomes really differ?

class OutcomeJudgement(_Strict):
    candidate_id: int
    verdict: Literal["same", "different"]
    reason: str


class OutcomeJudgements(_Strict):
    judgements: list[OutcomeJudgement]
