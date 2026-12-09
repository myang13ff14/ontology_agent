"""Automatic ontology generation from transcripts (the NVIDIA auto-ontology imitation), with a scripted model."""

import json
import re

import pytest
from fastapi.testclient import TestClient

from ontolab.api import auto_ontology as api, main
from ontolab.auto_ontology import extract, sources
from ontolab.auto_ontology.models import (ColumnTerm, ColumnTerms, Concept, ConceptGrouping, Evidence, ExtractedCase,
                                          ExtractedStep, OutcomeJudgement, OutcomeJudgements, RelationLabel,
                                          RelationLabels)
from ontolab.auto_ontology.workspace import SAMPLE_PATH, build_auto_workspace
from ontolab.llm.base import LLMError

T1 = {"transcript_id": "T1", "turns": [
    {"speaker": "customer", "text": "My ThinkPad T14 keys keep repeating."},
    {"speaker": "agent", "text": "Is Num Lock on?"},
    {"speaker": "customer", "text": "No, Num Lock is off."},
    {"speaker": "agent", "text": "Please do a power drain."},
    {"speaker": "customer", "text": "Still repeating after the power drain."}]}
T2 = {"transcript_id": "T2", "turns": [
    {"speaker": "customer", "text": "Keys repeat by themselves on my ThinkPad T14."},
    {"speaker": "agent", "text": "Try a power drain."},
    {"speaker": "customer", "text": "That fixed it, no more repeating."}]}
T3 = {"transcript_id": "T3", "turns": [
    {"speaker": "customer", "text": "The backlight is off."},
    {"speaker": "agent", "text": "Press Fn and space."},
    {"speaker": "customer", "text": "It came on."}]}


def step(symptom, condition, action, outcome, turn, quote, basis="observed"):
    return ExtractedStep(symptom=symptom, hypothesis=None, condition=condition, action=action, outcome=outcome, basis=basis,
                         evidence=[Evidence(turn=turn, quote=quote)])


CASES = {
    "T1": ExtractedCase(product="ThinkPad T14", customer_request="Stop keys repeating", resolution=None,
                        resolution_kind="unresolved", missing_information=["whether an external keyboard works"],
                        evidence=[Evidence(turn=0, quote="My ThinkPad T14 keys keep repeating")],
                        steps=[step("keys keep repeating", "num lock is off", "do a power drain", "issue persists",
                                    1, "Still repeating after the power drain"),  # wrong turn: moved to turn 4
                               step("keys keep repeating", None, "update the bios", "issue persists",
                                    3, "I updated the BIOS")]),  # quote not in the transcript: dropped
    "T2": ExtractedCase(product="ThinkPad T14", customer_request="Stop keys repeating", resolution="fixed by power drain",
                        resolution_kind="fixed_during_call", missing_information=[], evidence=[],
                        steps=[step("keys repeat by themselves", None, "power drain", "issue resolved",
                                    2, "That fixed it")]),
    "T3": ExtractedCase(product="Yoga 9", customer_request="Turn on backlight", resolution="backlight turned on",
                        resolution_kind="fixed_during_call", missing_information=[], evidence=[],
                        steps=[step("backlight is off", None, "press fn and space", "backlight turns on", 2, "It came on")]),
}
SAME = {"keys keep repeating": "keys repeat", "keys repeat by themselves": "keys repeat",
        "do a power drain": "power drain", "power drain": "power drain"}
TERMS = {"product": "LaptopModel", "symptom": "KeyboardSymptom", "condition": "ObservedCondition",
         "action": "TroubleshootingAction", "outcome": "ActionOutcome", "resolution": "CallResolution"}
RELATIONS = {("product", "symptom"): "EXHIBITS", ("symptom", "action"): "ADDRESSED_BY", ("condition", "action"): "PRECEDES",
             ("action", "outcome"): "RESULTS_IN", ("symptom", "resolution"): None}


class ScriptedLLM:
    model = "scripted"

    def __init__(self, fail=()):
        self.fail = set(fail)

    def parse(self, system, user, schema):
        if schema.__name__ in self.fail:
            raise LLMError("scripted failure")
        if schema is ExtractedCase:
            return CASES[re.search(r"Transcript (\S+):", user).group(1)]
        if schema is ColumnTerms:
            cols = re.findall(r"column=(\w+)", user)
            return ColumnTerms(columns=[ColumnTerm(column=c, column_description=f"The {c}.", term_name=TERMS[c],
                                                   term_description=f"A {c}.") for c in cols])
        if schema is ConceptGrouping:
            groups: dict[str, list[int]] = {}
            for i, value in re.findall(r"^(\d+): (.+?)  \(seen", user, flags=re.M):
                groups.setdefault(SAME.get(value, value), []).append(int(i))
            return ConceptGrouping(concepts=[Concept(name=n, description=f"{n}.", value_ids=ids) for n, ids in groups.items()])
        if schema is RelationLabels:
            labels = []
            for i, s, t in re.findall(r"pair_id=(\d+): source \w+ \((\w+)\) → target \w+ \((\w+)\)", user):
                name = RELATIONS[(s, t)]
                labels.append(RelationLabel(pair_id=int(i), relationship=name, description="not meaningful" if name is None
                                            else f"{s} {name.lower()} {t}"))
            return RelationLabels(labels=labels)
        if schema is OutcomeJudgements:  # "same" only when every outcome says the problem is still there
            found = re.findall(r"candidate_id=(\d+):.*?outcomes: (.+)$", user, flags=re.M)
            return OutcomeJudgements(judgements=[OutcomeJudgement(
                candidate_id=int(i), verdict="same" if all(w in o for w in ("persists",)) and "resolved" not in o else "different",
                reason="scripted") for i, o in found])
        raise AssertionError(schema)


@pytest.fixture()
def ws(services):
    workspace = build_auto_workspace(services.settings, db_path=":memory:", llm_factory=ScriptedLLM)
    sources.store_transcripts(workspace.db, [T1, T2, T3], "test.jsonl")
    return workspace


# ------------------------------------------------------------------ uploads

def test_parse_upload_formats():
    jsonl = "\n".join(json.dumps(t) for t in (T1, T2))
    assert [t["transcript_id"] for t in sources.parse_upload("a.jsonl", jsonl)] == ["T1", "T2"]
    assert sources.parse_upload("a.json", json.dumps({"id": "X 1", "text": "Agent: hi\nCustomer: help\nmore words"})) == [
        {"transcript_id": "X-1", "turns": [{"speaker": "agent", "text": "hi"}, {"speaker": "customer", "text": "help more words"}]}]
    csv_text = "transcript_id,speaker,text\nC1,agent,hello\nC1,customer,broken\nC2,customer,hi\n"
    assert [len(t["turns"]) for t in sources.parse_upload("calls.csv", csv_text)] == [2, 1]
    txt = "### A\nAgent: one\n### B\nCustomer: two\n"
    assert [t["transcript_id"] for t in sources.parse_upload("calls.txt", txt)] == ["A", "B"]
    assert sources.parse_upload("call 7.txt", "Customer: hi")[0]["transcript_id"] == "call-7"
    for name, content in [("a.pdf", "x"), ("a.json", "{bad"), ("a.txt", "   "), ("a.csv", "a,b\n1,2")]:
        with pytest.raises(sources.SourceError):
            sources.parse_upload(name, content)


def test_sample_file_parses():
    found = sources.parse_upload(SAMPLE_PATH.name, SAMPLE_PATH.read_text())
    assert len(found) == 16 and all(t["turns"] for t in found)


# ------------------------------------------------------------------ extraction

def test_evidence_is_checked_against_the_transcript():
    kept = extract.ground([Evidence(turn=1, quote="still  REPEATING after"), Evidence(turn=0, quote="made up")], T1["turns"])
    assert kept == [{"turn": 4, "speaker": "customer", "quote": "still  REPEATING after"}]


def test_steps_without_evidence_are_dropped_and_reported(ws):
    case, steps, rejected = extract.extract_one(ScriptedLLM(), T1)
    assert [s["action"] for s in steps] == ["do a power drain"]
    assert json.loads(steps[0]["evidence"])[0]["turn"] == 4
    assert rejected == [{"transcript_id": "T1", "item": "step: update the bios",
                         "reason": "no quote could be found in the transcript"}]
    assert case["product"] == "ThinkPad T14" and json.loads(case["missing_information"]) == ["whether an external keyboard works"]


def test_a_product_not_named_in_the_transcript_is_dropped():
    case, _, rejected = extract.extract_one(ScriptedLLM(), T3)
    assert case["product"] is None and rejected[0]["item"] == "product: Yoga 9"


# ------------------------------------------------------------------ generation

def test_generation_builds_an_ontology_from_the_tables(ws):
    status = ws.start(background=False)
    assert status["job"]["state"] == "done", status["job"]["log"]
    schema = ws.store.get_schema()
    assert {t["name"] for t in schema["object_types"]} == set(TERMS.values())
    assert {r["name"] for r in schema["relationship_types"]} == {"EXHIBITS", "ADDRESSED_BY", "PRECEDES", "RESULTS_IN"}
    assert any("rejected by the model" in l["message"] for l in status["job"]["log"])  # symptom -> resolution
    assert schema["ontology"]["version"] == status["job"]["run_id"]

    # differently worded values were merged into one concept; the other wordings became synonyms
    keys = ws.store.get_object("SYM_keys_repeat")
    assert keys["canonical_name"] == "keys repeat"
    assert set(keys["synonyms"]) == {"keys keep repeating", "keys repeat by themselves"}
    assert keys["properties"]["transcripts"] == ["T1", "T2"]

    # the symptom -> action link carries the conditions and the outcomes it was seen with (the extension)
    edge = next(e for e in ws.store.all_edges() if e["source_node_id"] == "SYM_keys_repeat"
                and e["target_node_id"] == "ACT_power_drain")
    props = edge["properties"]
    assert props["support"] == 2 and props["validation_status"] == "unvalidated"
    assert props["conditions"] == {"num lock is off": 1, "none established": 1}
    assert props["outcomes"] == {"issue persists": 1, "issue resolved": 1}
    assert {e["transcript_id"] for e in props["evidence"]} == {"T1", "T2"}

    # the same symptom and action led to different outcomes in different calls: a conflicting candidate, not a rule
    rules = {(r["symptom"], r["condition"], r["action"]): r for r in ws.db.query("SELECT * FROM kb_rule_candidate")}
    assert rules[("keys repeat", "none established", "power drain")]["status"] == "single_observation"
    assert rules[("backlight is off", "none established", "press fn and space")]["status"] == "single_observation"
    assert all("not approved policy" in r["note"] for r in rules.values())


def test_conflicting_outcomes_are_flagged(ws):
    CASES["T4"] = CASES["T2"].model_copy(update={"steps": [step("keys keep repeating", None, "power drain", "issue persists",
                                                                0, "Keys repeat")]})
    try:
        sources.store_transcripts(ws.db, [{"transcript_id": "T4", "turns": [{"speaker": "customer", "text": "Keys repeat"}]}], "t")
        ws.start(background=False)
        rule = ws.db.query("SELECT * FROM kb_rule_candidate WHERE action = 'power drain' AND condition = 'none established'")[0]
        assert rule["status"] == "conflicting" and json.loads(rule["outcomes"]) == {"issue resolved": 1, "issue persists": 1}
        assert "judged different" in rule["note"]
    finally:
        del CASES["T4"]


def test_outcomes_worded_differently_but_judged_the_same_are_not_a_conflict(ws):
    CASES["T4"] = CASES["T2"].model_copy(update={"steps": [step("keys keep repeating", None, "power drain", "issue persists",
                                                                0, "Keys repeat")]})
    CASES["T5"] = CASES["T2"].model_copy(update={"steps": [step("keys keep repeating", None, "power drain", "it still persists",
                                                                0, "Keys repeat")]})
    try:
        sources.store_transcripts(ws.db, [{"transcript_id": t, "turns": [{"speaker": "customer", "text": "Keys repeat"}]}
                                          for t in ("T4", "T5")], "t")
        ws.remove_sources(["T2"])  # T2 was fixed by the drain: without it, the two remaining outcomes only look different
        status = ws.start(background=False)
        rule = ws.db.query("SELECT * FROM kb_rule_candidate WHERE action = 'power drain' AND condition = 'none established'")[0]
        assert rule["status"] == "consistent" and "judged the same" in rule["note"]
        assert any("judged the same result" in l["message"] for l in status["job"]["log"])
    finally:
        del CASES["T4"], CASES["T5"]


def test_a_failed_conflict_check_leaves_the_conflict_marked(ws):
    CASES["T4"] = CASES["T2"].model_copy(update={"steps": [step("keys keep repeating", None, "power drain", "issue persists",
                                                                0, "Keys repeat")]})
    try:
        sources.store_transcripts(ws.db, [{"transcript_id": "T4", "turns": [{"speaker": "customer", "text": "Keys repeat"}]}], "t")
        ws.llm_factory = lambda: ScriptedLLM(fail={"OutcomeJudgements"})
        ws.start(background=False)
        rule = ws.db.query("SELECT * FROM kb_rule_candidate WHERE action = 'power drain' AND condition = 'none established'")[0]
        assert rule["status"] == "conflicting"
    finally:
        del CASES["T4"]


def test_model_failures_fall_back_and_are_flagged(ws):
    ws.llm_factory = lambda: ScriptedLLM(fail={"ColumnTerms", "ConceptGrouping", "RelationLabels"})
    status = ws.start(background=False)
    assert status["job"]["state"] == "done"
    names = {t["name"] for t in ws.store.get_schema()["object_types"]}
    assert "Symptom" in names and "KeyboardSymptom" not in names
    assert status["job"]["summary"]["fallbacks"] > 0
    assert ws.store.get_object("SYM_keys_keep_repeating")["properties"]["generation_status"] == "fallback"
    assert "SYMPTOM_CO_OCCURS_WITH_ACTION" in {r["name"] for r in ws.store.get_schema()["relationship_types"]}


def test_a_failed_generation_keeps_the_previous_ontology(ws):
    ws.start(background=False)
    before = ws.store.version()
    ws.llm_factory = lambda: ScriptedLLM(fail={"ExtractedCase"})
    status = ws.start(background=False)
    assert status["job"]["state"] == "failed" and "No troubleshooting step" in status["job"]["error"]
    assert ws.store.version() == before
    assert ws.db.scalar("SELECT COUNT(*) FROM ao_run") == 2


def test_cannot_generate_without_sources_or_while_running(ws):
    ws.remove_sources()
    with pytest.raises(Exception, match="Upload transcripts"):
        ws.start(background=False)
    ws.job = {"state": "running", "log": []}
    with pytest.raises(Exception, match="running"):
        ws.upload("a.txt", "Customer: hi")


# ------------------------------------------------------------------ API and Explorer

@pytest.fixture()
def client(services, ws):
    main.install(services)
    api.install(ws)
    with TestClient(main.app) as c:
        yield c


def test_api_upload_generate_and_explore(client, ws):
    assert client.post("/auto-ontology/upload", json={"filename": "more.txt", "content": "Customer: hello"}).json()["ids"] == ["more"]
    assert client.post("/auto-ontology/upload", json={"filename": "x.pdf", "content": "x"}).status_code == 400
    assert client.post("/auto-ontology/sources/remove", json={"transcript_ids": ["more"]}).json()["remaining"] == 3
    ws.start(background=False)
    schema = client.get("/ontology/schema", params={"workspace": "generated"}).json()
    assert schema["ontology"]["name"] == "Auto-generated from transcripts"
    node = client.get("/ontology/node/SYM_keys_repeat", params={"workspace": "generated"}).json()
    assert node["neighbors"]
    tables = {t["name"] for t in client.get("/data/tables", params={"workspace": "generated"}).json()["tables"]}
    assert {"kb_step", "kb_case", "kb_concept", "kb_rule_candidate", "src_turn"} <= tables
    detail = client.get("/auto-ontology/sources/T1").json()
    assert detail["steps"][0]["evidence"][0]["turn"] == 4
    assert client.get("/auto-ontology/rules").json()["rules"]
    assert client.post("/auto-ontology/sample").json()["transcripts"] == 16
    reset = client.post("/auto-ontology/reset").json()
    assert reset["sources"] == 0 and reset["ontology"]["version"] == "empty"


def test_generate_without_a_model_is_refused(client, ws):
    ws.llm_factory = __import__("ontolab.auto_ontology.llm", fromlist=["x"]).make_structured_llm  # LLM_PROVIDER=mock in tests
    response = client.post("/auto-ontology/generate")
    assert response.status_code == 400 and "real OpenAI model" in response.json()["detail"]
