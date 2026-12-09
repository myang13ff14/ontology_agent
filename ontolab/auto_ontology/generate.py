"""Stages 2-7: structured knowledge tables -> an ontology, the way NVIDIA auto-ontology builds its semantic layer.

NVIDIA reads relational tables and generates Terms (concepts), descriptions, synonyms and links between them. Here the
"relational tables" are the ones stage 1 extracted from transcripts (kb_case, kb_step). Stage by stage:

  2 profile      SQL only: counts, distinct values, samples per column.
                 ~ visit_enter.calculate_columns_profiling
  3 terms        one LLM call: a one-sentence description of each column and the Term (object type) its values are.
                 ~ deterministic.fill_missing_column_descriptions + term_extractor.extract_term, with the same cleanup
                 (_sanitize_result) and a flagged fallback when the model fails (_fallback_result).
  4 concepts     one LLM call per column: the distinct values grouped into concepts, choosing only from the value ids
                 given. Synonyms are the other surface forms in the group, copied, never invented.
                 ~ conversations/semantic/consolidate.plan_merges + term_extractor._extract_synonyms ("Do NOT infer")
  5 relations    candidate pairs come from columns that occur in the same row; one LLM call names each relationship
                 type from sample rows, or rejects it (null).
                 ~ semantic_fk: shortlist -> LLM pick with null allowed (_llm_pick_hit) -> checked against the data
  6 instances    deterministic: every row becomes edges between concepts, aggregated, with support counts and the
                 verbatim evidence. EXTENSION: edges carry the conditions and outcomes they were seen with, which
                 NVIDIA's model has no place for (its links have no condition field).
  7 candidates   deterministic: (symptom, condition, action) -> outcomes, counted. These are candidate rules from
                 historical behaviour, labelled as such; NVIDIA has no business-rule representation at all.
                 Where the outcomes differ, one LLM call judges whether they really differ or are the same result
                 worded differently (closed answer: same / different).
                 ~ conversations/semantic/relate.relate_nodes (judging pairs of statements with a closed set)

What is predefined, and what is generated, is listed in PROVENANCE and stored with every run.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from ..db import dumps, loads
from ..llm.base import LLMError
from ..ontology.definition import (Edge, Node, ObjectType, OntologyDefinition, OntologyInfo, PropertyDef,
                                   RelationshipType)
from .models import ColumnTerms, ConceptGrouping, OutcomeJudgements, RelationLabels

# The columns whose values become concepts, and where they live. Predefined by the extraction schema.
COLUMNS = [("product", "kb_case", "PRD"), ("symptom", "kb_step", "SYM"), ("hypothesis", "kb_step", "HYP"),
           ("condition", "kb_step", "CND"),
           ("action", "kb_step", "ACT"), ("outcome", "kb_step", "OUT"), ("resolution", "kb_case", "RES")]
# Column pairs that occur together in one row (or one case), so that a relationship between them can be looked for.
PAIRS = [("product", "symptom", "case"), ("symptom", "hypothesis", "step"), ("symptom", "action", "step"), ("condition", "action", "step"),
         ("action", "outcome", "step"), ("symptom", "resolution", "case")]
GROUP_BATCH = 150

PROVENANCE = {
    "predefined": [
        "The intermediate tables and their columns: kb_case (product, customer_request, resolution, resolution_kind, "
        "missing_information) and kb_step (symptom, hypothesis, condition, action, outcome, basis). The extraction prompt defines them.",
        "Which columns become concepts (product, symptom, hypothesis, condition, action, outcome, resolution).",
        "Which column pairs may hold a relationship (those that occur in the same row or case).",
        "The fixed values of basis (observed / inferred) and resolution_kind.",
    ],
    "generated": [
        "Object type names and descriptions: named by the model from each column's sample values.",
        "Column descriptions.",
        "The concepts: which differently worded values mean the same thing, each concept's name and description.",
        "Synonyms: the other wordings found in the transcripts for each concept (copied, not invented).",
        "Relationship type names and descriptions, and whether a column pair is a relationship at all.",
        "Every concept-to-concept link, its support, the conditions and outcomes it was seen with, and its evidence.",
        "Candidate rules: (symptom, condition, action) -> outcomes, counted from the steps.",
    ],
}

DDL = """
CREATE TABLE IF NOT EXISTS kb_profile (column_name VARCHAR, table_name VARCHAR, non_null INTEGER, distinct_values INTEGER,
    null_share DOUBLE, top_values VARCHAR, column_description VARCHAR, term_name VARCHAR, term_description VARCHAR,
    generation_status VARCHAR);
CREATE TABLE IF NOT EXISTS kb_concept (node_id VARCHAR, term_name VARCHAR, column_name VARCHAR, name VARCHAR,
    description VARCHAR, surface_forms VARCHAR, mentions INTEGER, generation_status VARCHAR);
CREATE TABLE IF NOT EXISTS kb_rule_candidate (symptom VARCHAR, condition VARCHAR, action VARCHAR, outcomes VARCHAR,
    support INTEGER, transcripts VARCHAR, status VARCHAR, note VARCHAR);
"""

RULE_NOTE = "Counted from historical calls. Describes what agents did and what happened, not approved policy."


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:48] or "item"


def _pascal(text: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", text)
    return "".join(w[:1].upper() + w[1:] for w in words)[:48]


def _upper_snake(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", text.upper()).strip("_")[:48]


# --------------------------------------------------------------------------- stage 2: profile

def profile(db) -> list[dict]:
    rows = []
    for column, table, _ in COLUMNS:
        total = db.scalar(f"SELECT COUNT(*) FROM {table}") or 0
        non_null = db.scalar(f"SELECT COUNT({column}) FROM {table}") or 0
        top = db.query(f"SELECT {column} AS value, COUNT(*) AS n FROM {table} WHERE {column} IS NOT NULL "
                       f"GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 12")
        rows.append({"column_name": column, "table_name": table, "non_null": non_null,
                     "distinct_values": db.scalar(f"SELECT COUNT(DISTINCT {column}) FROM {table}") or 0,
                     "null_share": round(1 - non_null / total, 3) if total else 0.0, "top_values": top})
    return rows


# --------------------------------------------------------------------------- stage 3: column descriptions and terms

TERMS_SYSTEM = """\
You name the business concepts held in the columns of a table that was extracted from customer-service transcripts.

For each column given:
- column_description: ONE concise sentence on what the column holds. Use the column name and the sample values as \
evidence. No speculation.
- term_name: a singular PascalCase name for the kind of thing each value is (an object type in an ontology). Make it \
specific to the domain the samples show, not generic ("KeyboardSymptom" rather than "Thing").
- term_description: one sentence defining that kind of thing.

Return exactly one entry per column, with the column name exactly as given. Do not propose IS_A, PART_OF or ROLE \
relationships."""


def name_terms(llm, profiles: list[dict], log) -> list[dict]:
    lines = [f"column={p['column_name']} (table {p['table_name']}, {p['non_null']} values, {p['distinct_values']} distinct) "
             f"samples: " + "; ".join(f'"{v["value"]}"' for v in p["top_values"][:8]) for p in profiles if p["non_null"]]
    answer = {}
    if lines:
        try:
            result = llm.parse(TERMS_SYSTEM, "\n".join(lines), ColumnTerms)
            answer = {c.column: c for c in result.columns}
        except LLMError as exc:
            log("terms", f"the model call failed, every column falls back to its own name ({exc})")
    used: set[str] = set()
    for p in profiles:
        got = answer.get(p["column_name"])
        name = _pascal(got.term_name) if got else ""
        if got and name and name[0].isalpha() and name not in used:
            p.update(column_description=got.column_description.strip(), term_name=name,
                     term_description=got.term_description.strip(), generation_status="generated")
        else:  # NVIDIA's _fallback_result: a placeholder, flagged, so nothing is silently lost
            name = _pascal(p["column_name"])
            while name in used:
                name += "Value"
            p.update(column_description=f"Values of the {p['column_name']} column.", term_name=name,
                     term_description=f"A {p['column_name']} found in the transcripts.", generation_status="fallback")
        used.add(p["term_name"])
    log("terms", "object types: " + ", ".join(f"{p['column_name']} → {p['term_name']}"
                                               + (" (fallback)" if p["generation_status"] == "fallback" else "")
                                               for p in profiles if p["non_null"]))
    return profiles


# --------------------------------------------------------------------------- stage 4: concepts and synonyms

GROUP_SYSTEM = """\
The values below were written by an extraction step, in different words for different calls. They are all values of \
one kind of thing: {term} ({definition}).

Group the values that name the same thing in practice. For each group return:
- name: a short lowercase canonical name; prefer one of the values in the group.
- description: one sentence describing it, using only what the values say.
- value_ids: the ids of the values in the group.

Values that differ only in wording name the same thing, including a value that restates the problem instead of \
naming the result (for example "didn't help" and "it still types double letters" both say the step did not fix it).

Every id must appear in exactly one group. Use only the ids given. Keep apart values that differ in a way that matters \
for troubleshooting (for example "external keyboard works" and "external keyboard does not work", or different keys \
or different products). When unsure, keep values apart."""


def group_concepts(llm, db, p: dict, log) -> list[dict]:
    column, table = p["column_name"], p["table_name"]
    values = db.query(f"SELECT {column} AS value, COUNT(*) AS n FROM {table} WHERE {column} IS NOT NULL "
                      f"GROUP BY 1 ORDER BY 2 DESC, 1")
    concepts: list[dict] = []
    for start in range(0, len(values), GROUP_BATCH):
        batch = values[start:start + GROUP_BATCH]
        user = "\n".join(f"{i}: {v['value']}  (seen {v['n']}×)" for i, v in enumerate(batch))
        groups: list = []
        try:
            groups = llm.parse(GROUP_SYSTEM.format(term=p["term_name"], definition=p["term_description"]), user,
                               ConceptGrouping).concepts
        except LLMError as exc:
            log("concepts", f"{column}: the model call failed, each value is kept as its own concept ({exc})")
        taken: set[int] = set()
        for g in groups:  # sanitize: only known ids, each once
            ids = [i for i in dict.fromkeys(g.value_ids) if 0 <= i < len(batch) and i not in taken]
            if not ids:
                continue
            taken.update(ids)
            forms = [batch[i]["value"] for i in ids]
            name = (g.name or "").strip().lower() or forms[0]
            concepts.append({"name": name, "description": g.description.strip(), "forms": forms,
                             "mentions": sum(batch[i]["n"] for i in ids), "generation_status": "generated"})
        for i, v in enumerate(batch):  # anything the model left out stays, as its own concept
            if i not in taken:
                concepts.append({"name": v["value"], "description": "", "forms": [v["value"]], "mentions": v["n"],
                                 "generation_status": "fallback"})
    merged = sum(len(c["forms"]) for c in concepts) - len(concepts)
    log("concepts", f"{column}: {len(values)} distinct wordings → {len(concepts)} concepts ({merged} merged)")
    return concepts


# --------------------------------------------------------------------------- stage 5: relationship types

RELATION_SYSTEM = """\
Each pair below is two kinds of thing that were recorded together in customer-service transcripts, with sample rows \
showing values that occurred together.

For each pair, decide whether the source relates to the target in a way worth keeping in an ontology. If it does:
- relationship: an UPPER_SNAKE_CASE verb phrase read from source to target (for example HAS_SYMPTOM, RESULTS_IN).
- description: one sentence, from the sample rows only.
If the rows show no meaningful relationship, return relationship null and say why in description. Do not guess."""


def name_relationships(llm, db, terms: dict[str, dict], resolve, log) -> dict[tuple, dict]:
    pairs = [(s, t, scope) for s, t, scope in PAIRS if terms.get(s) and terms.get(t)]
    blocks, samples = [], {}
    for i, (s, t, scope) in enumerate(pairs):
        rows = _pair_rows(db, s, t, scope)
        samples[i] = rows
        shown = "; ".join(f'"{a}" → "{b}"' for a, b, _ in rows[:6])
        blocks.append(f"pair_id={i}: source {terms[s]['term_name']} ({s}) → target {terms[t]['term_name']} ({t}); "
                      f"{len(rows)} co-occurrences. Samples: {shown}")
    labels = {}
    if blocks:
        try:
            labels = {l.pair_id: l for l in llm.parse(RELATION_SYSTEM, "\n".join(blocks), RelationLabels).labels}
        except LLMError as exc:
            log("relations", f"the model call failed, pairs get fallback names ({exc})")
    out, used = {}, set()
    for i, (s, t, scope) in enumerate(pairs):
        label = labels.get(i)
        if not samples[i]:
            continue
        if label is not None and label.relationship is None:
            log("relations", f"{s} → {t}: rejected by the model ({label.description.strip()})")
            continue
        name = _upper_snake(label.relationship) if label else ""
        status = "generated" if name else "fallback"
        if not name:
            name = f"{s.upper()}_CO_OCCURS_WITH_{t.upper()}"
        if name in used:
            name = f"{name}_{t.upper()}"
        used.add(name)
        out[(s, t)] = {"name": name, "scope": scope, "rows": samples[i], "generation_status": status,
                       "description": (label.description.strip() if label else f"{s} and {t} recorded together.")}
    log("relations", "relationship types: " + ", ".join(f"{s}→{t}: {r['name']}" for (s, t), r in out.items()))
    return out


def _pair_rows(db, source: str, target: str, scope: str) -> list[tuple]:
    """(source value, target value, row) for every row where both are present."""
    if scope == "step":
        sql = f"SELECT * FROM kb_step WHERE {source} IS NOT NULL AND {target} IS NOT NULL ORDER BY transcript_id, step_no"
        return [(r[source], r[target], r) for r in db.query(sql)]
    # case scope: a case-level column with each distinct step-level value in the same transcript
    case_col, step_col = (source, target) if source in ("product", "resolution") else (target, source)
    sql = (f"SELECT DISTINCT c.{case_col} AS case_value, s.{step_col} AS step_value, c.transcript_id, c.resolution_kind, "
           f"c.evidence FROM kb_case c JOIN kb_step s USING (transcript_id) WHERE c.{case_col} IS NOT NULL "
           f"AND s.{step_col} IS NOT NULL ORDER BY c.transcript_id")
    rows = db.query(sql)
    if case_col == source:
        return [(r["case_value"], r["step_value"], r) for r in rows]
    return [(r["step_value"], r["case_value"], r) for r in rows]


# --------------------------------------------------------------------------- stage 6 and 7: instances and candidates

def build(db, llm, log, *, synthetic: bool, source_label: str) -> tuple[OntologyDefinition, dict]:
    profiles = name_terms(llm, profile(db), log)
    terms = {p["column_name"]: p for p in profiles if p["non_null"]}
    prefix = {c: pre for c, _, pre in COLUMNS}

    # concepts -> node ids; a (column, wording) pair resolves to exactly one node
    resolve: dict[tuple[str, str], str] = {}
    nodes: list[Node] = []
    concept_rows = []
    used_ids: set[str] = set()
    for column, p in terms.items():
        for c in group_concepts(llm, db, p, log):
            node_id = f"{prefix[column]}_{_slug(c['name'])}"
            while node_id in used_ids:
                node_id += "_2"
            used_ids.add(node_id)
            for form in c["forms"]:
                resolve[(column, form)] = node_id
            transcripts = _transcripts_for(db, p["table_name"], column, c["forms"])
            nodes.append(Node(id=node_id, type=p["term_name"], name=c["name"], definition=c["description"],
                              synonyms=[f for f in c["forms"] if f != c["name"]], source="auto_ontology",
                              properties={"mentions": c["mentions"], "transcripts": transcripts, "column": column,
                                          "generation_status": c["generation_status"]}))
            concept_rows.append({"node_id": node_id, "term_name": p["term_name"], "column_name": column, "name": c["name"],
                                 "description": c["description"], "surface_forms": dumps(c["forms"]),
                                 "mentions": c["mentions"], "generation_status": c["generation_status"]})

    relations = name_relationships(llm, db, terms, resolve, log)
    names = {n.id: n.name for n in nodes}
    edges = _edges(relations, resolve, names)
    candidates = judge_conflicts(llm, _rule_candidates(db, resolve, names), log)

    object_types = [ObjectType(
        name=p["term_name"],
        description=f"{p['term_description']} [Values from column '{p['column_name']}' of {p['table_name']}; the column "
                    f"is predefined by the extraction schema, this name and description were generated.]",
        properties=[PropertyDef(name="mentions", type="number", description="Rows in which the concept was found."),
                    PropertyDef(name="transcripts", type="list", description="Transcripts the concept was found in."),
                    PropertyDef(name="column", type="string", description="The extracted column the concept came from."),
                    PropertyDef(name="generation_status", type="string",
                                description="generated, or fallback when the model gave no usable answer.")])
        for p in terms.values()]
    edge_props = [PropertyDef(name=n, type=t, description=d) for n, t, d in [
        ("support", "number", "Distinct transcripts in which the link was seen."),
        ("transcripts", "list", "Those transcripts."),
        ("evidence", "list", "Up to three verbatim quotes, with transcript and turn."),
        ("basis", "object", "How many supporting rows were observed and how many inferred by the extractor."),
        ("conditions", "object", "Conditions the link was seen under, with counts (extension: conditional link)."),
        ("outcomes", "object", "Outcomes seen after it, with counts (extension)."),
        ("contexts", "object", "Symptom | condition the link was seen in, with counts (extension)."),
        ("resolution_kinds", "object", "How the calls ended: fixed during the call, or an agent's decision."),
        ("validation_status", "string", "unvalidated: nobody has confirmed this is correct business practice."),
    ]]
    relationship_types = [RelationshipType(
        name=r["name"], description=f"{r['description']} [Generated from co-occurring {s} and {t} values.]",
        source_types=[terms[s]["term_name"]], target_types=[terms[t]["term_name"]], properties=edge_props)
        for (s, t), r in relations.items()]
    transcripts = db.scalar("SELECT COUNT(*) FROM kb_case") or 0
    definition = OntologyDefinition(
        ontology=OntologyInfo(
            name="Auto-generated from transcripts", version="auto", source=source_label, synthetic=synthetic,
            description=f"Generated from {transcripts} customer-service transcripts by the lab's imitation of NVIDIA "
                        f"auto-ontology. Concepts, names, synonyms and links come from the data; the extraction columns "
                        f"were predefined. Nothing in it is validated business policy."),
        object_types=object_types, relationship_types=relationship_types, nodes=nodes, edges=edges)
    definition.validate_constraints()

    with db.transaction():
        for table in ("kb_profile", "kb_concept", "kb_rule_candidate"):
            db.execute(f"DELETE FROM {table}")
        db.insert_many("kb_profile", [{**{k: p[k] for k in ("column_name", "table_name", "non_null", "distinct_values",
                                                             "null_share", "column_description", "term_name",
                                                             "term_description", "generation_status")},
                                       "top_values": dumps(p["top_values"])} for p in profiles if "term_name" in p])
        db.insert_many("kb_concept", concept_rows)
        db.insert_many("kb_rule_candidate", candidates)
    statuses = Counter(c["status"] for c in candidates)
    log("candidates", f"{len(candidates)} candidate rules: " + ", ".join(f"{n} {s}" for s, n in statuses.items()))
    summary = {"object_types": len(object_types), "relationship_types": len(relationship_types), "concepts": len(nodes),
               "links": len(edges), "rule_candidates": len(candidates), "rule_status": dict(statuses),
               "fallbacks": sum(1 for p in terms.values() if p["generation_status"] == "fallback")
               + sum(1 for c in concept_rows if c["generation_status"] == "fallback")}
    return definition, summary


def _transcripts_for(db, table: str, column: str, forms: list[str]) -> list[str]:
    marks = ", ".join("?" for _ in forms)
    return [r["transcript_id"] for r in db.query(
        f"SELECT DISTINCT transcript_id FROM {table} WHERE {column} IN ({marks}) ORDER BY 1", forms)]


def _edges(relations: dict, resolve: dict, names: dict) -> list[Edge]:
    groups: dict[tuple, dict] = {}
    for (s, t), rel in relations.items():
        for source_value, target_value, row in rel["rows"]:
            a, b = resolve.get((s, source_value)), resolve.get((t, target_value))
            if not (a and b):
                continue
            g = groups.setdefault((rel["name"], a, b), {"transcripts": set(), "evidence": [], "basis": Counter(),
                                                        "conditions": Counter(), "outcomes": Counter(),
                                                        "contexts": Counter(), "resolution_kinds": Counter(), "pair": (s, t)})
            g["transcripts"].add(row["transcript_id"])
            for item in loads(row.get("evidence"), [])[:1]:
                if len(g["evidence"]) < 3:
                    g["evidence"].append({"transcript_id": row["transcript_id"], **item})
            if rel["scope"] == "step":
                g["basis"][row["basis"]] += 1
                if (s, t) == ("symptom", "action"):
                    g["conditions"][names.get(resolve.get(("condition", row["condition"])), "none established")
                                    if row["condition"] else "none established"] += 1
                    if row["outcome"]:
                        g["outcomes"][names.get(resolve.get(("outcome", row["outcome"])), row["outcome"])] += 1
                if (s, t) == ("action", "outcome"):
                    symptom = names.get(resolve.get(("symptom", row["symptom"])), row["symptom"] or "?")
                    condition = names.get(resolve.get(("condition", row["condition"])), "none established") \
                        if row["condition"] else "none established"
                    g["contexts"][f"{symptom} | {condition}"] += 1
            else:
                g["resolution_kinds"][row["resolution_kind"]] += 1
    edges = []
    for (rel_name, a, b), g in sorted(groups.items()):
        rows = sum(g["basis"].values())
        properties = {"support": len(g["transcripts"]), "transcripts": sorted(g["transcripts"]), "evidence": g["evidence"],
                      "validation_status": "unvalidated"}
        for key in ("basis", "conditions", "outcomes", "contexts", "resolution_kinds"):
            if g[key]:
                properties[key] = dict(g[key].most_common())
        edges.append(Edge(source=a, type=rel_name, target=b, properties=properties, provenance="auto_ontology",
                          confidence=round(g["basis"]["observed"] / rows, 3) if rows else 1.0))
    return edges


def _rule_candidates(db, resolve: dict, names: dict) -> list[dict]:
    groups: dict[tuple, dict] = {}
    for row in db.query("SELECT * FROM kb_step WHERE symptom IS NOT NULL AND action IS NOT NULL"):
        key = (names.get(resolve.get(("symptom", row["symptom"]))),
               names.get(resolve.get(("condition", row["condition"]))) if row["condition"] else None,
               names.get(resolve.get(("action", row["action"]))))
        if not (key[0] and key[2]):
            continue
        g = groups.setdefault(key, {"outcomes": Counter(), "transcripts": set()})
        g["outcomes"][names.get(resolve.get(("outcome", row["outcome"])), row["outcome"]) if row["outcome"] else "not stated"] += 1
        g["transcripts"].add(row["transcript_id"])
    rows = []
    for (symptom, condition, action), g in sorted(groups.items(), key=lambda kv: (-len(kv[1]["transcripts"]), kv[0][0])):
        stated = [o for o in g["outcomes"] if o != "not stated"]
        status = ("conflicting" if len(stated) > 1 else "single_observation" if len(g["transcripts"]) == 1
                  else "consistent")
        rows.append({"symptom": symptom, "condition": condition or "none established", "action": action,
                     "outcomes": dumps(dict(g["outcomes"].most_common())), "support": len(g["transcripts"]),
                     "transcripts": dumps(sorted(g["transcripts"])), "status": status, "note": RULE_NOTE})
    return rows


JUDGE_SYSTEM = """\
Each candidate below is one troubleshooting situation (symptom, condition, action) that was seen in several calls, \
with the outcomes recorded in those calls. The outcomes are worded differently.

For each candidate, decide whether the outcomes say the same thing (verdict "same", for example "didn't help" and \
"still repeating" both say the action did not fix the problem) or genuinely different results (verdict "different", \
for example "backlight came on" and "nothing happens"). Give a one-sentence reason. Judge only from the words given."""


def judge_conflicts(llm, candidates: list[dict], log) -> list[dict]:
    """Candidates whose outcomes only look different are marked consistent; the judgement is kept in the note."""
    open_ = [i for i, c in enumerate(candidates) if c["status"] == "conflicting"]
    if not open_:
        return candidates
    lines = [f"candidate_id={i}: symptom \"{candidates[i]['symptom']}\"; condition \"{candidates[i]['condition']}\"; "
             f"action \"{candidates[i]['action']}\"; outcomes: " + "; ".join(f'"{o}" ({n}x)' for o, n in loads(candidates[i]["outcomes"]).items())
             for i in open_]
    try:
        judgements = llm.parse(JUDGE_SYSTEM, "\n".join(lines), OutcomeJudgements).judgements
    except LLMError as exc:
        log("candidates", f"the conflict check failed, differing outcomes stay marked conflicting ({exc})")
        return candidates
    for j in judgements:
        if j.candidate_id not in open_:
            continue
        c = candidates[j.candidate_id]
        if j.verdict == "same":
            c["status"] = "consistent"
            c["note"] = f"{RULE_NOTE} Outcomes are worded differently but judged the same: {j.reason.strip()}"
        else:
            c["note"] = f"{RULE_NOTE} Outcomes judged different: {j.reason.strip()}"
    log("candidates", f"{len(open_)} candidates had differing outcomes; {sum(1 for j in judgements if j.verdict == 'same' and j.candidate_id in open_)} judged the same result in other words")
    return candidates
