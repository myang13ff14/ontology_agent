"""Business workflows stored as data in the ontology, and the generic engine that runs them."""

import json

import pytest
from fastapi.testclient import TestClient

from ontolab.agents.runtime import AgentRuntime
from ontolab.api import main, workflow as api
from ontolab.llm.base import LLMResponse, ToolCall
from ontolab.llm.mock import MockLLM
from ontolab.ontology.definition import load_definition
from ontolab.workflow.builder import BuilderError, WorkflowDraft
from ontolab.workflow.engine import WorkflowError
from ontolab.workflow.workspace import CONFIG, ONTOLOGY_PATH, build_workflow_workspace


@pytest.fixture()
def workspace(services):
    return build_workflow_workspace(services.settings, db_path=":memory:")


def answer(engine, run_id, step, value):
    return engine.submit_step(run_id, step, value, value)


def statuses(engine, run_id):
    return {s["step_id"]: s["status"] for s in engine.state(run_id)["steps"]}


def test_definition_is_valid_and_passes_the_builders_own_checks(workspace):
    definition = load_definition(ONTOLOGY_PATH)
    assert len([n for n in definition.nodes if n.type == "Workflow"]) == 2
    # The shipped workflows are held to the same rules as drawn ones: bindings name real types and
    # properties, and every arrow's condition only uses facts produced up to that point.
    for workflow_id in ("WF_SERVICE_INTAKE", "WF_WARRANTY_EXTENSION"):
        draft = WorkflowDraft(**workspace.builder.definition(workflow_id))
        assert workspace.builder.check(draft) == [], workflow_id


def test_chained_workflow_validates_looks_up_branches_and_completes(workspace):
    engine = workspace.engine
    run = engine.start_run("WF_SERVICE_INTAKE", "I need a repair")["run_id"]
    state = engine.state(run)
    assert [s["step_id"] for s in state["ask_now"]] == ["STEP_ADDRESS"] and state["opening"]

    with pytest.raises(WorkflowError) as exc:  # out of order
        answer(engine, run, "STEP_NAME", "Sam Lee")
    assert exc.value.code == "not_next_step" and exc.value.details["ask_now"][0]["step_id"] == "STEP_ADDRESS"

    address = answer(engine, run, "STEP_ADDRESS", "12 Lake St, Austin TX")  # looked up by mention of a city
    assert address["recorded"]["matched"]["object_id"] == "REG_AUSTIN" and address["facts"]["service_type"] == "onsite"

    with pytest.raises(WorkflowError) as exc:  # fails the pattern
        answer(engine, run, "STEP_NAME", "Sam")
    assert exc.value.code == "invalid_value" and "last name" in exc.value.details["hint"]
    name = answer(engine, run, "STEP_NAME", "Sam Lee")  # not on file: created in the ontology
    assert name["recorded"]["matched"]["newly_created"] and name["facts"]["customer_name_found"] is False
    assert workspace.store.get_object(name["recorded"]["matched"]["object_id"])["node_type"] == "Customer"

    with pytest.raises(WorkflowError):
        answer(engine, run, "STEP_SERIAL", "12345")
    serial = answer(engine, run, "STEP_SERIAL", "pf3k-9a2b")  # normalised, then matched exactly
    assert serial["recorded"]["value"] == "PF3K9A2B" and serial["facts"]["warranty_status"] == "in_warranty"
    assert statuses(engine, run)["STEP_MODEL"] == "not_applicable", "the model is asked only when the serial is unknown"
    assert serial["ask_now"][0]["step_id"] == "STEP_ISSUE"

    answer(engine, run, "STEP_ISSUE", "it will not charge")
    assert engine.state(run)["ask_now"][0]["step_id"] == "STEP_VISIT_SLOT", "onsite and in warranty, so a visit is offered"
    with pytest.raises(WorkflowError) as exc:
        answer(engine, run, "STEP_VISIT_SLOT", "evening")
    assert exc.value.details["choices"] == ["morning", "afternoon"]
    answer(engine, run, "STEP_VISIT_SLOT", "Morning")

    # The customer corrects the name before confirming: the old record is kept, marked superseded.
    corrected = answer(engine, run, "STEP_NAME", "Dana Whitfield")
    assert corrected["recorded"]["corrected_an_earlier_answer"] and corrected["recorded"]["matched"]["object_id"] == "CUST_001"
    with pytest.raises(WorkflowError) as exc:
        answer(engine, run, "STEP_CONFIRM", "no")
    assert exc.value.code == "not_accepted"
    done = answer(engine, run, "STEP_CONFIRM", "yes")
    assert done["all_steps_done"] and done["status"] == "completed" and "technician" in done["closing_guidance"]

    state = engine.state(run)
    assert state["facts"]["customer_name"] == "Dana Whitfield" and state["facts"]["customer_name_found"] is True
    assert [r["status"] for r in state["records"] if r["step_id"] == "STEP_NAME"] == ["superseded", "current"]
    with pytest.raises(WorkflowError) as exc:
        answer(engine, run, "STEP_ISSUE", "something else")
    assert exc.value.code == "run_closed"


def test_branches_follow_what_the_ontology_returns(workspace):
    engine = workspace.engine
    run = engine.start_run("WF_SERVICE_INTAKE")["run_id"]
    answer(engine, run, "STEP_ADDRESS", "4 Elm Road, Portland")  # no service region matches: depot by default
    assert engine.state(run)["facts"] == {"address": "4 Elm Road, Portland", "address_found": False, "service_type": "depot"}
    answer(engine, run, "STEP_NAME", "Luis Ortega")
    unknown = answer(engine, run, "STEP_SERIAL", "ZZ00ZZ00")  # well-formed but not on file
    assert unknown["recorded"]["matched"] is None and unknown["ask_now"][0]["step_id"] == "STEP_MODEL"
    answer(engine, run, "STEP_MODEL", "ThinkPad E14")
    answer(engine, run, "STEP_ISSUE", "screen flickers")
    after = statuses(engine, run)
    assert after["STEP_VISIT_SLOT"] == "not_applicable" and engine.state(run)["ask_now"][0]["step_id"] == "STEP_CONFIRM"
    assert after["STEP_MODEL"] == "done"
    with pytest.raises(WorkflowError) as exc:
        answer(engine, run, "STEP_VISIT_SLOT", "morning")
    assert exc.value.code == "step_not_applicable"


def test_a_second_workflow_is_only_data_and_can_be_taken_in_any_order(workspace):
    engine = workspace.engine
    run = engine.start_run("WF_WARRANTY_EXTENSION")["run_id"]
    assert {s["step_id"] for s in engine.state(run)["ask_now"]} == {"STEP_EXT_SERIAL", "STEP_EMAIL", "STEP_TERM"}, "no arrows: any order"
    answer(engine, run, "STEP_TERM", "two years")  # last step first
    with pytest.raises(WorkflowError):
        answer(engine, run, "STEP_EMAIL", "sam at example")
    answer(engine, run, "STEP_EMAIL", "Sam@Example.com")
    done = answer(engine, run, "STEP_EXT_SERIAL", "MP1X77QZ")
    assert done["all_steps_done"] and done["facts"]["warranty_status"] == "expired" and done["facts"]["email"] == "sam@example.com"
    assert done["facts"]["extension_term"] == "two_years"
    engine.abandon(engine.start_run("WF_SERVICE_INTAKE")["run_id"], "customer hung up")
    assert [r["status"] for r in engine.list_runs()].count("abandoned") == 1
    workspace.reset()
    assert engine.list_runs() == []


class Scripted:
    provider, model, is_mock = "scripted", "scripted-1", False

    def __init__(self, turns):
        self.turns = list(turns)

    def complete(self, system, messages, tools):
        self.tools = [t["name"] for t in tools]
        return self.turns.pop(0)


def call(name, arguments, call_id):
    return LLMResponse(text="", tool_calls=[ToolCall(call_id, name, arguments, json.dumps(arguments))], input_tokens=5, output_tokens=5)


def test_agent_and_api_drive_a_run_through_the_three_tools(workspace, services):
    run = workspace.engine.start_run("WF_SERVICE_INTAKE", "hi")["run_id"]
    llm = Scripted([call("get_workflow_state", {"run_id": run}, "c1"),
                    call("submit_step", {"run_id": run, "step_id": "STEP_ADDRESS", "value": "9 Pine Ave, Seattle", "said": "9 Pine Ave in Seattle"}, "c2"),
                    LLMResponse(text="Thanks. What is your full name?", input_tokens=5, output_tokens=5)])
    trace = AgentRuntime(workspace, llm).run("9 Pine Ave in Seattle", CONFIG.key, config=CONFIG, system=workspace.system_prompt(run))
    assert [c["tool"] for c in trace["tool_calls"]] == ["get_workflow_state", "submit_step"] and llm.tools == list(CONFIG.tools)
    assert workspace.engine.state(run)["facts"]["service_type"] == "onsite"

    main.install(services, MockLLM())
    api.install(build_workflow_workspace(services.settings, db_path=":memory:"), MockLLM())
    with TestClient(main.app) as client:
        assert [w["workflow_id"] for w in client.get("/workflow/workflows").json()["workflows"]] == ["WF_SERVICE_INTAKE", "WF_WARRANTY_EXTENSION"]
        assert client.post("/workflow/chat", json={"message": "hi"}).status_code == 400  # no workflow chosen
        first = client.post("/workflow/chat", json={"message": "hi", "workflow_id": "WF_SERVICE_INTAKE"}).json()
        assert first["run_id"] == "RUN_001" and first["run"]["ask_now"][0]["step_id"] == "STEP_ADDRESS" and first["harness"] == "native"
        # The builder's endpoints: what can be attached, an editable definition, a check, and a save.
        catalog = client.get("/workflow/builder/catalog").json()
        assert {t["object_type"] for t in catalog["object_types"]} == {"Customer", "RegisteredDevice", "ServiceRegion"}
        draft = client.get("/workflow/definitions/WF_WARRANTY_EXTENSION").json()
        draft["arrows"] = [{"source": "STEP_EMAIL", "target": "STEP_TERM", "condition": "nonsense == 1"}]
        assert "nonsense" in client.post("/workflow/definitions/check", json=draft).json()["problems"][0]["message"]
        assert client.post("/workflow/definitions", json=draft).status_code == 400
        draft["arrows"][0]["condition"] = None
        assert client.post("/workflow/definitions", json=draft).json()["saved"]["arrows"] == [{"source": "STEP_EMAIL", "target": "STEP_TERM", "condition": None}]
        second = client.post("/workflow/chat", json={"message": "Austin", "conversation_id": first["conversation_id"]}).json()
        assert second["run_id"] == "RUN_001" and len(client.get("/workflow/runs").json()["runs"]) == 1
        # The workflow ontology is browsable in the Explorer like the others.
        assert "Workflow" in {t["name"] for t in client.get("/ontology/schema", params={"workspace": "workflow"}).json()["object_types"]}


def step(step_id, collects, **extra):
    return {"step_id": step_id, "name": collects.replace("_", " ").title(), "ask": f"What is the {collects}?", "collects": collects, **extra}


def test_a_drawn_workflow_is_checked_saved_run_edited_and_survives_a_reload(services, tmp_path):
    saved_file = tmp_path / "saved.json"
    workspace = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=saved_file)
    builder, engine = workspace.builder, workspace.engine
    draft = {
        "name": "Return Request", "definition": "Take back a recent purchase.", "closing": "Say a return label will be sent.",
        "steps": [
            step("a", "serial_number", value_type="code", pattern="^[A-Z0-9]{8}$", x=40, y=40,
                 binding={"object_type": "RegisteredDevice", "match": "exact", "property": "serial_number",
                          "exposes": ["warranty_status"], "defaults": {"warranty_status": "unverified"}}),
            step("b", "reason", x=260, y=40),
            step("c", "refund_method", value_type="choice", choices=["card", "store_credit"], x=480, y=40),
        ],
        "arrows": [{"source": "a", "target": "b"}, {"source": "b", "target": "c", "condition": "warranty_status == 'in_warranty'"}],
    }

    # Every problem is reported at once, tied to the step or arrow it concerns.
    broken = json.loads(json.dumps(draft))
    broken["steps"][0]["binding"].update(object_type="Spaceship")
    broken["steps"][1]["collects"] = "Reason For Return"
    broken["steps"][2]["choices"] = []
    broken["arrows"] += [{"source": "c", "target": "a"}, {"source": "b", "target": "c", "condition": "colour == 'red'"}]
    messages = " | ".join(p["message"] for p in builder.check(WorkflowDraft(**broken)))
    for expected in ("Spaceship", "lower case", "needs its choices", "loop", "two arrows"):
        assert expected in messages, expected
    unknown_fact = json.loads(json.dumps(draft))
    unknown_fact["arrows"][1]["condition"] = "colour == 'red'"
    assert "colour" in builder.check(WorkflowDraft(**unknown_fact))[0]["message"]
    not_a_property = json.loads(json.dumps(draft))
    not_a_property["steps"][0]["binding"]["exposes"] = ["shoe_size"]
    with pytest.raises(BuilderError) as exc:
        builder.save(WorkflowDraft(**not_a_property))
    assert "shoe_size" in exc.value.details["problems"][0]["message"]

    saved = builder.save(WorkflowDraft(**draft))
    workflow_id = saved["workflow_id"]
    assert workflow_id == "WF_RETURN_REQUEST" and [s["collects"] for s in saved["steps"]] == ["serial_number", "reason", "refund_method"]
    assert saved["steps"][0]["binding"]["object_type"] == "RegisteredDevice" and (saved["steps"][0]["x"], saved["steps"][0]["y"]) == (40, 40)

    # It runs straight away on the generic engine: the attached ontology is looked up, and the arrow's condition branches.
    run = engine.start_run(workflow_id)["run_id"]
    first = engine.submit_step(run, saved["steps"][0]["step_id"], "MP1X77QZ", "MP1X77QZ")  # expired warranty
    assert first["recorded"]["matched"]["object_id"] == "RD_MP1X77QZ" and first["facts"]["warranty_status"] == "expired"
    done = engine.submit_step(run, saved["steps"][1]["step_id"], "changed my mind", "changed my mind")
    assert done["all_steps_done"], "the arrow to the refund step is not followed for an expired warranty"

    # Editing: remove a step, move one, keep ids. The answered step that was removed stays readable in the old run.
    edited = json.loads(json.dumps(saved))
    edited["steps"] = [s for s in edited["steps"] if s["collects"] != "reason"]
    edited["steps"][0]["x"] = 300
    edited["arrows"] = [{"source": edited["steps"][0]["step_id"], "target": edited["steps"][1]["step_id"]}]
    again = builder.save(WorkflowDraft(**edited))
    assert [s["collects"] for s in again["steps"]] == ["serial_number", "refund_method"] and again["steps"][0]["x"] == 300
    assert workspace.store.get_object(saved["steps"][1]["step_id"])["canonical_name"] == "Reason"

    # A reset reloads the ontology file; the drawn workflow comes back from its own file, the runs do not.
    assert workflow_id in json.loads(saved_file.read_text())["workflows"]
    workspace.reset()
    assert engine.list_runs() == [] and builder.load_problems == []
    assert [s["collects"] for s in builder.definition(workflow_id)["steps"]] == ["serial_number", "refund_method"]
    with pytest.raises(BuilderError) as exc:
        builder.delete("WF_SERVICE_INTAKE")
    assert exc.value.code == "defined_in_file"
    builder.delete(workflow_id)
    assert workflow_id not in json.loads(saved_file.read_text())["workflows"]
    assert workflow_id not in [w["workflow_id"] for w in engine.list_workflows()["workflows"]]
