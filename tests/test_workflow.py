"""Business workflows, kept apart from the ontology their steps attach to, and the generic engine that runs them."""

import json
import os

import pytest
from fastapi.testclient import TestClient

from ontolab.agents.runtime import AgentRuntime
from ontolab.api import main, workflow as api
from ontolab.llm.base import LLMResponse, ToolCall
from ontolab.llm.mock import MockLLM
from ontolab.ontology.definition import load_definition
from ontolab.workflow.builder import BuilderError, WorkflowDraft
from ontolab.workflow.engine import WorkflowError
from ontolab.troubleshooting.workspace import build_workspace
from ontolab.workflow.workspace import CONFIG, ONTOLOGY_PATH, build_workflow_workspace


@pytest.fixture()
def workspace(services):
    # Connected to an in-memory troubleshooting workspace, so troubleshoot steps work.
    return build_workflow_workspace(services.settings, db_path=":memory:", troubleshooting=build_workspace(services.settings, db_path=":memory:"))


def answer(engine, run_id, step, value):
    if step == "STEP_TROUBLESHOOT":  # "fixed" or "not fixed": a troubleshooting case is opened and closed that way
        return troubleshoot(engine, run_id, fixed=value == "fixed")
    return engine.submit_step(run_id, step, value, value)


def troubleshoot(engine, run_id, fixed):
    """Stand-in for the agent working the case with the customer: open it, then close it as fixed or as needing repair."""
    case_id = engine.start_troubleshooting(run_id, "STEP_TROUBLESHOOT", "I can't turn on the laptop")["case_id"]
    if fixed:
        engine.troubleshooting.store.update_properties(case_id, {"status": "resolved"})
    else:
        engine.troubleshooting.escalate(case_id, "a power reset did not help; it needs a repair")
    return engine.submit_step(run_id, "STEP_TROUBLESHOOT", case_id, "")


def by_step(state, step_id):
    return next(s for s in state["steps"] if s["step_id"] == step_id)


def statuses(engine, run_id):
    return {s["step_id"]: s["status"] for s in engine.state(run_id)["steps"]}


def test_definition_is_valid_and_passes_the_builders_own_checks(workspace):
    # A workflow is not ontology: the ontology file holds knowledge only, and the workflows are in their own store.
    definition = load_definition(ONTOLOGY_PATH)
    assert {n.type for n in definition.nodes} == {"Customer", "RegisteredDevice", "ServiceRegion"}
    assert set(workspace.store.object_types()) == {"Customer", "RegisteredDevice", "ServiceRegion"}
    assert set(workspace.workflows.definitions) == {"WF_SERVICE_INTAKE", "WF_WARRANTY_EXTENSION"} and workspace.builder.load_problems == []
    # The shipped workflows are held to the same rules as drawn ones: bindings name real types and
    # properties, and every arrow's condition only uses facts produced up to that point.
    for workflow_id in ("WF_SERVICE_INTAKE", "WF_WARRANTY_EXTENSION"):
        draft = WorkflowDraft(**workspace.builder.definition(workflow_id))
        assert workspace.builder.check(draft) == [], workflow_id


def test_chained_workflow_validates_looks_up_branches_and_completes(workspace):
    engine = workspace.engine
    run = engine.start_run("WF_SERVICE_INTAKE", "I need a repair")["run_id"]
    state = engine.state(run)
    assert [s["step_id"] for s in state["ask_now"]] == ["STEP_NAME"] and state["opening"]

    with pytest.raises(WorkflowError) as exc:  # out of order
        answer(engine, run, "STEP_SERIAL", "PF3K9A2B")
    assert exc.value.code == "not_next_step" and exc.value.details["ask_now"][0]["step_id"] == "STEP_NAME"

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
    assert {statuses(engine, run)[k] for k in ("STEP_CITY", "STEP_VISIT_SLOT", "STEP_ADDRESS")} == {"later"}, "no location asked yet"

    issue = answer(engine, run, "STEP_ISSUE", "it will not charge")
    assert issue["ask_now"][0]["step_id"] == "STEP_TROUBLESHOOT", "try to fix it before anything else"
    fixed = answer(engine, run, "STEP_TROUBLESHOOT", "not fixed")
    assert fixed["recorded"]["facts_added"]["fixed"] is False and fixed["recorded"]["matched"]["type"] == "SupportCase"
    assert fixed["ask_now"][0]["step_id"] == "STEP_CITY", "not fixed and in warranty, so where the laptop is now matters"
    city = answer(engine, run, "STEP_CITY", "Austin, Texas")  # looked up by mention of a city
    assert city["recorded"]["matched"]["object_id"] == "REG_AUSTIN" and city["facts"]["service_type"] == "onsite"
    assert city["ask_now"][0]["step_id"] == "STEP_VISIT_SLOT", "on-site region, so a visit is offered"
    with pytest.raises(WorkflowError) as exc:
        answer(engine, run, "STEP_VISIT_SLOT", "evening")
    assert exc.value.details["choices"] == ["morning", "afternoon"]
    slot = answer(engine, run, "STEP_VISIT_SLOT", "Morning")
    assert slot["ask_now"][0]["step_id"] == "STEP_ADDRESS", "the street address only once a visit is booked"
    answer(engine, run, "STEP_ADDRESS", "12 Lake Street")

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
    answer(engine, run, "STEP_NAME", "Luis Ortega")
    unknown = answer(engine, run, "STEP_SERIAL", "ZZ00ZZ00")  # well-formed but not on file
    assert unknown["recorded"]["matched"] is None and unknown["ask_now"][0]["step_id"] == "STEP_MODEL"
    answer(engine, run, "STEP_MODEL", "ThinkPad E14")
    answer(engine, run, "STEP_ISSUE", "screen flickers")
    answer(engine, run, "STEP_TROUBLESHOOT", "not fixed")
    after = statuses(engine, run)
    # Warranty unverified: no location is asked at all; straight to confirmation.
    assert {after[k] for k in ("STEP_CITY", "STEP_VISIT_SLOT", "STEP_ADDRESS")} == {"not_applicable"}
    assert engine.state(run)["ask_now"][0]["step_id"] == "STEP_CONFIRM" and after["STEP_MODEL"] == "done"
    with pytest.raises(WorkflowError) as exc:
        answer(engine, run, "STEP_CITY", "Austin")
    assert exc.value.code == "step_not_applicable"

    # In warranty, in a city with no service region: depot by default, so no visit slot, but the address is asked.
    run = engine.start_run("WF_SERVICE_INTAKE")["run_id"]
    for step_id, value in [("STEP_NAME", "Luis Ortega"), ("STEP_SERIAL", "YX9004LK"), ("STEP_ISSUE", "hinge broke"),
                           ("STEP_TROUBLESHOOT", "not fixed")]:
        answer(engine, run, step_id, value)
    city = answer(engine, run, "STEP_CITY", "Portland")
    assert city["recorded"]["facts_added"] == {"city": "Portland", "city_found": False, "service_type": "depot"}
    assert city["ask_now"][0]["step_id"] == "STEP_ADDRESS" and statuses(engine, run)["STEP_VISIT_SLOT"] == "not_applicable"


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
                    call("submit_step", {"run_id": run, "step_id": "STEP_NAME", "value": "Dana Whitfield", "said": "It's Dana Whitfield"}, "c2"),
                    LLMResponse(text="Thanks, Dana. What is the serial number?", input_tokens=5, output_tokens=5)])
    trace = AgentRuntime(workspace, llm).run("It's Dana Whitfield", CONFIG.key, config=workspace.config, system=workspace.system_prompt(run))
    assert [c["tool"] for c in trace["tool_calls"]] == ["get_workflow_state", "submit_step"] and llm.tools == list(workspace.config.tools)
    assert workspace.engine.state(run)["facts"]["customer_name_found"] is True

    main.install(services, MockLLM())
    api.install(build_workflow_workspace(services.settings, db_path=":memory:"), MockLLM())
    with TestClient(main.app) as client:
        assert [w["workflow_id"] for w in client.get("/workflow/workflows").json()["workflows"]] == ["WF_SERVICE_INTAKE", "WF_WARRANTY_EXTENSION"]
        assert client.post("/workflow/chat", json={"message": "hi"}).status_code == 400  # no workflow chosen
        first = client.post("/workflow/chat", json={"message": "hi", "workflow_id": "WF_SERVICE_INTAKE"}).json()
        assert first["run_id"] == "RUN_001" and first["run"]["ask_now"][0]["step_id"] == "STEP_NAME" and first["harness"] == "native"
        # The builder's endpoints: what can be attached, an editable definition, a check, and a save.
        catalog = client.get("/workflow/builder/catalog").json()
        assert {t["object_type"] for t in catalog["object_types"]} == {"Customer", "RegisteredDevice", "ServiceRegion"}
        draft = client.get("/workflow/definitions/WF_WARRANTY_EXTENSION").json()
        draft["arrows"] = [{"source": "STEP_EMAIL", "target": "STEP_TERM", "condition": "nonsense == 1"}]
        assert "nonsense" in client.post("/workflow/definitions/check", json=draft).json()["problems"][0]["message"]
        assert client.post("/workflow/definitions", json=draft).status_code == 400
        draft["arrows"][0]["condition"] = None
        assert client.post("/workflow/definitions", json=draft).json()["saved"]["arrows"] == [{"source": "STEP_EMAIL", "target": "STEP_TERM", "condition": None}]
        second = client.post("/workflow/chat", json={"message": "Dana Whitfield", "conversation_id": first["conversation_id"]}).json()
        assert second["run_id"] == "RUN_001" and len(client.get("/workflow/runs").json()["runs"]) == 1
        # The ontology the steps attach to is browsable in the Explorer. It holds knowledge only: no workflow, step or run.
        schema = client.get("/ontology/schema", params={"workspace": "workflow"}).json()
        assert {t["name"] for t in schema["object_types"]} == {"Customer", "RegisteredDevice", "ServiceRegion"}
        assert {n["node_type"] for n in client.get("/ontology/nodes", params={"workspace": "workflow"}).json()["nodes"]} <= {"Customer", "RegisteredDevice", "ServiceRegion"}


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
    assert "Reason" in [r["step"] for run in workspace.workflows.runs.values() for r in run["records"]]

    # A reset removes the runs; the drawn workflow comes back from its own file.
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


def test_a_run_keeps_the_workflow_revision_it_started_with(services, tmp_path):
    workspace = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=tmp_path / "saved.json", runs_path=tmp_path / "runs.json")
    engine, builder = workspace.engine, workspace.builder
    saved = builder.save(WorkflowDraft(name="One Question", steps=[step("a", "reason")]))
    run = engine.start_run(saved["workflow_id"])["run_id"]
    assert engine.submit_step(run, saved["steps"][0]["step_id"], "too slow", "too slow")["status"] == "completed"
    open_run = engine.start_run(saved["workflow_id"])["run_id"]

    # Edit the workflow: a second, required step. Runs that already started are not affected.
    edited = json.loads(json.dumps(saved))
    edited["steps"].append(step("b", "email", value_type="email"))
    builder.save(WorkflowDraft(**edited))
    finished = engine.state(run)
    assert finished["status"] == "completed" and finished["all_steps_done"] and [s["collects"] for s in finished["steps"]] == ["reason"]
    assert [s["collects"] for s in engine.state(open_run)["steps"]] == ["reason"]
    assert engine.submit_step(open_run, saved["steps"][0]["step_id"], "noisy", "noisy")["status"] == "completed"
    # A run started after the edit follows the new revision.
    later = engine.start_run(saved["workflow_id"])
    assert {s["collects"] for s in later["steps"]} == {"reason", "email"} and not later["all_steps_done"]
    # The pinned revision survives a restart, because it is stored with the run.
    again = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=tmp_path / "saved.json", runs_path=tmp_path / "runs.json")
    assert again.engine.state(run)["all_steps_done"] and "definition" not in again.engine.list_runs()[0]


def test_a_damaged_store_file_is_set_aside_and_the_workspace_still_starts(services, tmp_path):
    saved_file, runs_file = tmp_path / "saved.json", tmp_path / "runs.json"
    workspace = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=saved_file, runs_path=runs_file)
    workspace.builder.save(WorkflowDraft(name="One Question", steps=[step("a", "reason")]))
    workspace.engine.start_run("WF_ONE_QUESTION")
    assert not list(tmp_path.glob(".*.tmp"))  # writes go through a temporary file that is swapped in
    saved_file.write_text(saved_file.read_text()[:40])  # as left by an interrupted write
    runs_file.write_text("{")
    again = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=saved_file, runs_path=runs_file)
    assert set(again.workflows.definitions) == {"WF_SERVICE_INTAKE", "WF_WARRANTY_EXTENSION"} and again.engine.list_runs() == []
    assert len(again.builder.load_problems) == 2 and all("set aside" in p for p in again.builder.load_problems)
    assert (tmp_path / "saved.json.unreadable").exists() and (tmp_path / "runs.json.unreadable").exists()
    again.reset()  # a reload does not forget that the runs file was damaged
    assert any("runs.json" in p for p in again.builder.load_problems)


def test_a_failed_write_leaves_the_live_workspace_unchanged(services, tmp_path, monkeypatch):
    from ontolab.workflow import store as store_module
    workspace = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=tmp_path / "saved.json", runs_path=tmp_path / "runs.json")
    engine, builder = workspace.engine, workspace.builder
    run = engine.start_run("WF_SERVICE_INTAKE")["run_id"]
    customers = len(workspace.store.all_nodes("Customer"))

    def disk_full(*_args, **_kwargs):
        raise OSError("No space left on device")
    monkeypatch.setattr(store_module.os, "replace", disk_full)
    with pytest.raises(OSError):
        builder.save(WorkflowDraft(name="One Question", steps=[step("a", "reason")]))
    with pytest.raises(OSError):
        engine.start_run("WF_SERVICE_INTAKE")
    with pytest.raises(OSError):
        answer(engine, run, "STEP_NAME", "Priya Raman")  # would add a customer to the ontology
    with pytest.raises(OSError):
        engine.abandon(run, "test")
    with pytest.raises(OSError):
        workspace.workflows.clear_runs()
    monkeypatch.undo()

    # Nothing that failed to reach the disk is visible, and no temporary files are left behind.
    assert "WF_ONE_QUESTION" not in workspace.workflows.definitions
    assert [r["run_id"] for r in engine.list_runs()] == [run]
    state = engine.state(run)
    assert state["status"] == "in_progress" and [s["step_id"] for s in state["ask_now"]] == ["STEP_NAME"]
    assert len(workspace.store.all_nodes("Customer")) == customers and not list(tmp_path.glob(".*.tmp"))
    # A retry now succeeds once, with no duplicate.
    assert builder.save(WorkflowDraft(name="One Question", steps=[step("a", "reason")]))["workflow_id"] == "WF_ONE_QUESTION"
    assert engine.start_run("WF_SERVICE_INTAKE")["run_id"] == "RUN_002"
    assert answer(engine, run, "STEP_NAME", "Priya Raman")["recorded"]["matched"]["object_id"] == "CUSTOMER_NEW_001"


@pytest.mark.parametrize("saved_text, runs_text", [
    ('{"workflows": null}', '{"runs": null}'),
    ('{"workflows": {"WF_X": "not an object"}}', '{"runs": {"RUN_001": {"workflow_id": "WF_SERVICE_INTAKE"}}}'),
    ('[]', '{"runs": {"RUN_001": {"workflow_id": "WF_SERVICE_INTAKE", "status": "in_progress", "records": [{"step_id": "STEP_ADDRESS"}]}}}'),
])
def test_valid_json_with_the_wrong_structure_is_set_aside_too(services, tmp_path, saved_text, runs_text):
    saved_file, runs_file = tmp_path / "saved.json", tmp_path / "runs.json"
    saved_file.write_text(saved_text)
    runs_file.write_text(runs_text)
    workspace = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=saved_file, runs_path=runs_file)
    assert set(workspace.workflows.definitions) == {"WF_SERVICE_INTAKE", "WF_WARRANTY_EXTENSION"} and workspace.engine.list_runs() == []
    assert len(workspace.builder.load_problems) == 2 and (tmp_path / "saved.json.unreadable").exists() and (tmp_path / "runs.json.unreadable").exists()
    assert workspace.engine.start_run("WF_SERVICE_INTAKE")["run_id"] == "RUN_001"


def test_a_saved_workflow_that_fails_its_checks_is_reported_not_fatal(services, tmp_path):
    saved_file = tmp_path / "saved.json"
    saved_file.write_text(json.dumps({"workflows": {"WF_BAD": {"workflow_id": "WF_BAD", "name": "Bad", "steps": "nope"},
                                                    "WF_EMPTY": {}}}))
    workspace = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=saved_file)
    assert set(workspace.workflows.definitions) == {"WF_SERVICE_INTAKE", "WF_WARRANTY_EXTENSION"} and len(workspace.builder.load_problems) == 2


@pytest.mark.parametrize("snapshot", [
    {"name": "Incomplete"},
    {"name": "No question", "steps": [{"step_id": "S", "name": "S", "collects": "s", "value_type": "text"}], "arrows": []},
    {"name": "Wrong types", "steps": "nope", "arrows": []},
    "not an object",
])
def test_a_run_with_an_invalid_workflow_snapshot_is_set_aside_at_load(services, tmp_path, snapshot):
    runs_file = tmp_path / "runs.json"
    runs_file.write_text(json.dumps({"runs": {"RUN_001": {"run_id": "RUN_001", "workflow_id": "WF_SERVICE_INTAKE", "status": "in_progress",
                                                          "records": [], "definition": snapshot}}}))
    workspace = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=tmp_path / "saved.json", runs_path=runs_file)
    assert workspace.engine.list_runs() == [] and "invalid workflow snapshot" in workspace.builder.load_problems[0]
    assert (tmp_path / "runs.json.unreadable").exists()


def test_runs_written_by_the_engine_load_again_and_open_through_the_api(services, tmp_path, monkeypatch):
    runs_file = tmp_path / "runs.json"
    workspace = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=tmp_path / "saved.json", runs_path=runs_file)
    run = workspace.engine.start_run("WF_SERVICE_INTAKE")["run_id"]
    answer(workspace.engine, run, "STEP_NAME", "Dana Whitfield")
    again = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=tmp_path / "saved.json", runs_path=runs_file)
    assert again.builder.load_problems == [] and again.engine.state(run)["facts"]["account_type"] == "consumer"
    # A run from before runs kept a snapshot has none; it follows the current workflow, and a missing one is a 404, not a crash.
    again.workflows.runs["RUN_OLD"] = {"run_id": "RUN_OLD", "workflow_id": "WF_GONE", "status": "in_progress", "records": []}
    monkeypatch.setitem(api.state, "workspace", again)
    with TestClient(main.app) as client:
        assert client.get(f"/workflow/runs/{run}").status_code == 200
        assert client.get("/workflow/runs/RUN_OLD").status_code == 404 and client.get("/workflow/runs").status_code == 200


@pytest.mark.parametrize("db_file", [":memory:", "knowledge.duckdb"])
def test_a_failed_reset_changes_neither_the_runs_nor_the_ontology(services, tmp_path, monkeypatch, db_file):
    from ontolab.workflow import store as store_module
    db_path = db_file if db_file == ":memory:" else str(tmp_path / db_file)
    workspace = build_workflow_workspace(services.settings, db_path=db_path, saved_path=tmp_path / "saved.json", runs_path=tmp_path / "runs.json")
    engine = workspace.engine
    run = engine.start_run("WF_SERVICE_INTAKE")["run_id"]
    created = answer(engine, run, "STEP_NAME", "Priya Raman")["recorded"]["matched"]["object_id"]
    monkeypatch.setitem(api.state, "workspace", workspace)
    monkeypatch.setitem(api.state, "runs", {"conversation": run})
    monkeypatch.setitem(api.state, "harness_of", {"conversation": "native"})

    def disk_full(*_args, **_kwargs):
        raise OSError("No space left on device")
    real_replace = os.replace
    with TestClient(main.app, raise_server_exceptions=False) as client:
        monkeypatch.setattr(store_module.os, "replace", disk_full)
        failed = client.post("/workflow/reset")
        monkeypatch.setattr(store_module.os, "replace", real_replace)
        assert failed.status_code == 500 and "nothing was changed" in failed.json()["detail"]
        # The run is still there, and so is the customer it points at; the conversation is still tied to its run.
        state = engine.state(run)
        assert created in state["provenance"]["node_ids"] and workspace.store.get_object(created)["canonical_name"] == "Priya Raman"
        assert [r["run_id"] for r in engine.list_runs()] == [run] and api.state["runs"] == {"conversation": run}
        assert json.loads((tmp_path / "runs.json").read_text())["runs"][run]["records"][-1]["resolved_to"]["object_id"] == created
        assert answer(engine, run, "STEP_SERIAL", "PF3K9A2B")["facts"]["model"] == "ThinkPad T14 Gen 4"  # the run carries on

        # A reset that can write succeeds: runs gone, customer gone, both together.
        assert client.post("/workflow/reset").status_code == 200
        assert engine.list_runs() == [] and api.state["runs"] == {}
        assert created not in [n["node_id"] for n in workspace.store.all_nodes("Customer")] and len(workspace.store.all_nodes("Customer")) == 3
        assert json.loads((tmp_path / "runs.json").read_text())["runs"] == {}


def test_a_reset_and_an_answer_at_the_same_moment_do_not_deadlock(services, tmp_path):
    import threading
    workspace = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=tmp_path / "saved.json", runs_path=tmp_path / "runs.json")
    engine = workspace.engine
    run = engine.start_run("WF_SERVICE_INTAKE")["run_id"]

    # Force the overlap: the answer is paused just before it reads the ontology, holding the run locks,
    # and the reset starts while it waits.
    in_lookup, go_on = threading.Event(), threading.Event()
    real_all_nodes = workspace.store.all_nodes

    def paused_all_nodes(*args, **kwargs):
        if threading.current_thread().name == "answer":
            in_lookup.set()
            assert go_on.wait(5)
        return real_all_nodes(*args, **kwargs)
    workspace.store.all_nodes = paused_all_nodes

    outcome = {}

    def submit():
        try:
            outcome["answer"] = answer(engine, run, "STEP_NAME", "Dana Whitfield")["recorded"]["matched"]["object_id"]
        except Exception as exc:  # noqa: BLE001
            outcome["answer"] = exc

    def reset():
        try:
            outcome["reset"] = workspace.reset()["nodes"]
        except Exception as exc:  # noqa: BLE001
            outcome["reset"] = exc

    answering = threading.Thread(target=submit, name="answer", daemon=True)
    resetting = threading.Thread(target=reset, name="reset", daemon=True)
    answering.start()
    assert in_lookup.wait(5)
    resetting.start()
    resetting.join(0.3)   # give the reset time to take whatever locks it takes first
    go_on.set()
    answering.join(5)
    resetting.join(5)
    assert not answering.is_alive() and not resetting.is_alive(), "reset and answer are stuck waiting for each other"
    # The answer finished first, then the reset removed its run.
    assert outcome == {"answer": "CUST_001", "reset": 15} and engine.list_runs() == []

    # Many overlapping answers, resets and workflow saves also finish, in whatever order they land.
    workspace.store.all_nodes = real_all_nodes
    errors = []

    def worker(n):
        try:
            for _ in range(5):
                if n % 3 == 1:
                    workspace.reset()
                elif n % 3 == 2:
                    workspace.builder.save(WorkflowDraft(workflow_id="WF_ONE_QUESTION", name="One Question", steps=[step("a", "reason")]))
                else:
                    try:
                        answer(engine, engine.start_run("WF_SERVICE_INTAKE")["run_id"], "STEP_NAME", "Dana Whitfield")
                    except WorkflowError as exc:  # the run was reset away between starting it and answering
                        assert exc.code == "unknown_run"
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    threads = [threading.Thread(target=worker, args=(n,), daemon=True) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert not any(t.is_alive() for t in threads) and errors == []


class _CommitFails:
    """A database connection whose COMMIT fails, as on a full disk; everything else goes through."""
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, *args):
        if sql.strip().upper() == "COMMIT":
            import duckdb
            raise duckdb.IOException("Could not write the database file: no space left on device")
        return self.conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self.conn, name)


@pytest.mark.parametrize("db_file", [":memory:", "knowledge.duckdb"])
def test_a_failed_commit_during_reset_keeps_the_runs(services, tmp_path, monkeypatch, db_file):
    db_path = db_file if db_file == ":memory:" else str(tmp_path / db_file)
    runs_file = tmp_path / "runs.json"
    workspace = build_workflow_workspace(services.settings, db_path=db_path, saved_path=tmp_path / "saved.json", runs_path=runs_file)
    engine = workspace.engine
    run = engine.start_run("WF_SERVICE_INTAKE")["run_id"]
    created = answer(engine, run, "STEP_NAME", "Priya Raman")["recorded"]["matched"]["object_id"]
    monkeypatch.setitem(api.state, "workspace", workspace)
    monkeypatch.setitem(api.state, "runs", {"conversation": run})
    monkeypatch.setitem(api.state, "harness_of", {"conversation": "native"})

    with TestClient(main.app, raise_server_exceptions=False) as client:
        real = workspace.db._conn
        monkeypatch.setattr(workspace.db, "_conn", _CommitFails(real))
        failed = client.post("/workflow/reset")
        monkeypatch.setattr(workspace.db, "_conn", real)
        assert failed.status_code == 500 and "nothing was changed" in failed.json()["detail"]
        # The ontology was rolled back, and the runs, which had already been cleared, are back in memory and on disk.
        assert workspace.store.get_object(created)["canonical_name"] == "Priya Raman"
        assert [r["run_id"] for r in engine.list_runs()] == [run] and api.state["runs"] == {"conversation": run}
        assert run in json.loads(runs_file.read_text())["runs"]
        assert created in engine.state(run)["provenance"]["node_ids"]
        assert answer(engine, run, "STEP_SERIAL", "PF3K9A2B")["facts"]["model"] == "ThinkPad T14 Gen 4"
        # A restart reads the same runs back.
        again = build_workflow_workspace(services.settings, db_path=":memory:", saved_path=tmp_path / "saved.json", runs_path=runs_file)
        assert [r["run_id"] for r in again.engine.list_runs()] == [run]
        # With a working disk, the reset goes through.
        assert client.post("/workflow/reset").status_code == 200 and engine.list_runs() == []


def _ontology_file(tmp_path, change):
    import yaml
    from ontolab.workflow import workspace as workspace_module
    data = yaml.safe_load(workspace_module.ONTOLOGY_PATH.read_text())
    change(data)
    path = tmp_path / "support_reference.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def test_a_changed_ontology_file_keeps_the_objects_runs_created(services, tmp_path, monkeypatch):
    from ontolab.workflow import workspace as workspace_module
    paths = dict(db_path=str(tmp_path / "knowledge.duckdb"), saved_path=tmp_path / "saved.json", runs_path=tmp_path / "runs.json")
    workspace = build_workflow_workspace(services.settings, **paths)
    run = workspace.engine.start_run("WF_SERVICE_INTAKE")["run_id"]
    created = answer(workspace.engine, run, "STEP_NAME", "Priya Raman")["recorded"]["matched"]["object_id"]
    answer(workspace.engine, run, "STEP_SERIAL", "PF3K9A2B")
    workspace.db.close()

    # A new version of the ontology file: it is loaded at startup, and the customer the run created is kept.
    monkeypatch.setattr(workspace_module, "ONTOLOGY_PATH", _ontology_file(tmp_path, lambda d: d["ontology"].update(version="0.3.1")))
    reopened = build_workflow_workspace(services.settings, **paths)
    assert reopened.store.version() == "0.3.1" and reopened.builder.load_problems == []
    assert reopened.store.get_object(created)["canonical_name"] == "Priya Raman"
    state = reopened.engine.state(run)
    assert created in state["provenance"]["node_ids"] and by_step(state, "STEP_NAME")["resolved_to"]["in_ontology"] is True
    reopened.db.close()

    # A version that drops the Customer type cannot keep it. The run keeps the answer; the link is reported and marked missing.
    def drop_customers(d):
        d["ontology"]["version"] = "0.4.0"
        d["object_types"] = [t for t in d["object_types"] if t["name"] != "Customer"]
        d["nodes"] = [n for n in d["nodes"] if n["type"] != "Customer"]
    monkeypatch.setattr(workspace_module, "ONTOLOGY_PATH", _ontology_file(tmp_path, drop_customers))
    dropped = build_workflow_workspace(services.settings, **paths)
    problems = " | ".join(dropped.builder.load_problems)
    assert f"{created} (Customer)" in problems and f"{run} recorded an answer that matched {created}" in problems
    state = dropped.engine.state(run)
    assert created not in state["provenance"]["node_ids"] and by_step(state, "STEP_NAME")["value"] == "Priya Raman"
    assert by_step(state, "STEP_NAME")["resolved_to"]["in_ontology"] is False
    assert by_step(state, "STEP_SERIAL")["resolved_to"]["in_ontology"] is True  # the device is still there
    dropped.db.close()


def test_a_run_ends_at_the_outcome_its_arrows_lead_to(workspace):
    engine = workspace.engine

    def intake(serial, *extra):
        run = engine.start_run("WF_SERVICE_INTAKE")["run_id"]
        for step_id, value in [("STEP_NAME", "Dana Whitfield"), ("STEP_SERIAL", serial), *extra]:
            out = answer(engine, run, step_id, value)
        return run, out

    run, out = intake("PF3K9A2B", ("STEP_ISSUE", "no power"), ("STEP_TROUBLESHOOT", "not fixed"), ("STEP_CITY", "Austin"), ("STEP_VISIT_SLOT", "morning"),
                      ("STEP_ADDRESS", "5 Pine Road"), ("STEP_CONFIRM", "yes"))
    assert out["outcome"]["kind"] == "dispatch_technician" and "technician" in out["closing_guidance"] and "Dispatch technician" in out["next"]
    assert engine.list_runs()[0]["outcome"]["kind"] == "dispatch_technician"
    assert {o["name"]: o["status"] for o in engine.state(run)["outcomes"]} == {
        "Resolved": "not_reached", "Dispatch technician": "reached", "Open work order": "not_reached", "Escalate to tier 2": "not_reached"}
    # Fixed on the call: the run ends in Resolved, and nothing about location is asked, even when the serial is unknown.
    run, out = intake("ZZ000000", ("STEP_MODEL", "Yoga 7"), ("STEP_ISSUE", "no power"), ("STEP_TROUBLESHOOT", "fixed"))
    assert out["outcome"]["kind"] == "resolved" and out["status"] == "completed"
    assert {s for s, v in statuses(engine, run).items() if v == "not_applicable"} == {"STEP_CITY", "STEP_VISIT_SLOT", "STEP_ADDRESS", "STEP_CONFIRM"}
    # Expired warranty, or a depot region: a work order. Unknown serial: escalate (the ontology could not verify it).
    run, out = intake("MP1X77QZ", ("STEP_ISSUE", "no power"), ("STEP_TROUBLESHOOT", "not fixed"), ("STEP_CONFIRM", "yes"))
    assert out["outcome"]["kind"] == "work_order" and "facts" in out and "address" not in out["facts"], "expired: no location asked"
    assert intake("PF3K9A2B", ("STEP_ISSUE", "no power"), ("STEP_TROUBLESHOOT", "not fixed"), ("STEP_CITY", "Denver"), ("STEP_ADDRESS", "1 Main Street"),
                  ("STEP_CONFIRM", "yes"))[1]["outcome"]["kind"] == "work_order"
    out = intake("ZZ000000", ("STEP_MODEL", "Yoga 7"), ("STEP_ISSUE", "no power"), ("STEP_TROUBLESHOOT", "not fixed"), ("STEP_CONFIRM", "yes"))[1]
    assert out["outcome"]["kind"] == "escalate" and "call back" in out["closing_guidance"]
    # Before the last step the outcome is open; a workflow without outcomes simply completes.
    run = engine.start_run("WF_SERVICE_INTAKE")["run_id"]
    assert engine.state(run)["outcome"] is None and {o["status"] for o in engine.state(run)["outcomes"]} == {"later"}
    run = engine.start_run("WF_WARRANTY_EXTENSION")["run_id"]
    for step_id, value in [("STEP_EXT_SERIAL", "PF3K9A2B"), ("STEP_EMAIL", "dana@example.com"), ("STEP_TERM", "one year")]:
        out = answer(engine, run, step_id, value)
    assert out["status"] == "completed" and out["outcome"] is None and out["closing_guidance"]


def test_the_builder_checks_outcomes_and_saves_them(workspace):
    builder = workspace.builder
    assert set(builder.catalog()["outcome_kinds"]) == {"resolved", "escalate", "work_order", "dispatch_technician"}
    draft = {"name": "Quick Fix", "steps": [step("a", "fixed", value_type="choice", choices=["yes", "no"])],
             "outcomes": [{"outcome_id": "o1", "name": "Resolved", "kind": "resolved", "closing": "Say goodbye."},
                          {"outcome_id": "o2", "name": "Escalate", "kind": "escalate"}],
             "arrows": [{"source": "a", "target": "o1", "condition": "fixed == 'yes'"}, {"source": "a", "target": "o2"}]}
    broken = json.loads(json.dumps(draft))
    broken["outcomes"].append({"outcome_id": "o3", "name": "", "kind": "teleport"})
    broken["arrows"].append({"source": "o1", "target": "a"})
    messages = " | ".join(p["message"] for p in builder.check(WorkflowDraft(**broken)))
    for expected in ("needs a name", "teleport", "no arrow can leave it", "no arrow leads to it"):
        assert expected in messages, expected
    saved = builder.save(WorkflowDraft(**draft))
    assert [o["outcome_id"] for o in saved["outcomes"]] == ["END_QUICK_FIX_RESOLVED", "END_QUICK_FIX_ESCALATE"]
    assert {a["target"] for a in saved["arrows"]} == {"END_QUICK_FIX_RESOLVED", "END_QUICK_FIX_ESCALATE"}
    run = workspace.engine.start_run(saved["workflow_id"])["run_id"]
    out = answer(workspace.engine, run, saved["steps"][0]["step_id"], "no")
    assert out["outcome"]["name"] == "Escalate" and out["status"] == "completed"
    again = builder.save(WorkflowDraft(**saved))  # saving again keeps the ids
    assert [o["outcome_id"] for o in again["outcomes"]] == ["END_QUICK_FIX_RESOLVED", "END_QUICK_FIX_ESCALATE"]



def test_a_troubleshoot_step_finishes_only_when_its_case_does(workspace):
    engine, cases = workspace.engine, workspace.engine.troubleshooting
    run = engine.start_run("WF_SERVICE_INTAKE")["run_id"]
    for step_id, value in [("STEP_NAME", "Dana Whitfield"), ("STEP_SERIAL", "12345678"), ("STEP_ISSUE", "I can't turn on the laptop")]:
        out = answer(engine, run, step_id, value)
    asking = out["ask_now"][0]
    assert asking["value_type"] == "troubleshoot" and asking["case_id"] is None and "start_troubleshooting" in asking["how"]
    with pytest.raises(WorkflowError) as exc:
        engine.submit_step(run, "STEP_TROUBLESHOOT", "", "")
    assert exc.value.code == "troubleshooting_not_started"
    with pytest.raises(WorkflowError) as exc:
        engine.start_troubleshooting(run, "STEP_CITY", "x")
    assert exc.value.code == "not_a_troubleshoot_step"

    started = engine.start_troubleshooting(run, "STEP_TROUBLESHOOT", "I can't turn on the laptop")
    case_id = started["case_id"]
    # The model the workflow found is linked as the troubleshooting ontology's device; the warranty is passed on.
    assert started["device"]["device_id"] == "DEV_X1C" and started["facts_known"]["warranty_status"] == "in_warranty"
    assert engine.start_troubleshooting(run, "STEP_TROUBLESHOOT", "again")["case_id"] == case_id, "the open case is reused"
    assert engine.state(run)["ask_now"][0]["case_id"] == case_id
    # The everyday wording matches the troubleshooting ontology, vaguely: the checks have to tell the candidates apart.
    match = cases.match_symptoms("I can't turn on the laptop")
    assert match["description_quality"] == "vague" and {"S_NO_POWER", "S_BLACK_SCREEN"} <= {c["symptom_id"] for c in match["candidates"]}
    with pytest.raises(WorkflowError) as exc:
        engine.submit_step(run, "STEP_TROUBLESHOOT", case_id, "")
    assert exc.value.code == "troubleshooting_not_finished" and "select_solution" in exc.value.details["hint"]
    with pytest.raises(WorkflowError) as exc:
        engine.submit_step(run, "STEP_TROUBLESHOOT", "CASE_999", "")
    assert exc.value.code == "wrong_case"

    cases.store.update_properties(case_id, {"status": "resolved"})
    done = engine.submit_step(run, "STEP_TROUBLESHOOT", case_id, "")
    assert done["outcome"]["kind"] == "resolved" and done["recorded"]["facts_added"]["fixed"] is True
    record = engine.state(run)["steps"][4]["resolved_to"]
    assert record == {"object_id": case_id, "type": "SupportCase", "name": cases.case_state(case_id)["name"],
                      "ontology": "troubleshooting", "in_ontology": True}


def test_the_workflow_agent_gets_the_troubleshooting_tools_only_when_connected(services, workspace):
    alone = build_workflow_workspace(services.settings, db_path=":memory:")
    assert alone.config.tools == CONFIG.tools and "Troubleshooting steps" not in alone.system_prompt("RUN_001")
    assert {"match_symptoms", "suggest_next_check", "record_step_feedback", "select_solution", "escalate_case"} <= set(workspace.config.tools)
    assert "start_troubleshooting" in workspace.config.tools and "Troubleshooting steps" in workspace.system_prompt("RUN_001")
    with pytest.raises(WorkflowError) as exc:  # without troubleshooting, a troubleshoot step says so plainly
        run = alone.engine.start_run("WF_SERVICE_INTAKE")["run_id"]
        for step_id, value in [("STEP_NAME", "Dana Whitfield"), ("STEP_SERIAL", "PF3K9A2B"), ("STEP_ISSUE", "no power")]:
            answer(alone.engine, run, step_id, value)
        alone.engine.start_troubleshooting(run, "STEP_TROUBLESHOOT", "no power")
    assert exc.value.code == "troubleshooting_unavailable"


def test_a_changed_troubleshooting_ontology_keeps_the_cases_opened_in_the_lab(services, tmp_path, monkeypatch):
    import yaml
    from ontolab.troubleshooting import workspace as ts_module
    path = str(tmp_path / "troubleshooting.duckdb")
    ts = build_workspace(services.settings, db_path=path)
    case_id = ts.engine.open_case("My laptop will not charge")["case_id"]
    ts.engine.record_assessment(case_id, [{"symptom_id": "S_NOT_CHARGING", "verdict": "candidate"}], "from the description")
    before = ts.engine.case_state(case_id)
    ts.db.close()
    data = yaml.safe_load(ts_module.ONTOLOGY_PATH.read_text())
    data["ontology"]["version"] = "9.9.9"
    changed = tmp_path / "troubleshooting.yaml"
    changed.write_text(yaml.safe_dump(data, sort_keys=False))
    monkeypatch.setattr(ts_module, "ONTOLOGY_PATH", changed)
    again = build_workspace(services.settings, db_path=path)
    after = again.engine.case_state(case_id)
    assert again.store.version() == "9.9.9" and again.load_problems == []
    assert after["raw_description"] == before["raw_description"] and len(after["assessments"]) == len(before["assessments"]) == 1
    assert after["provenance"]["edge_ids"] == before["provenance"]["edge_ids"], "links keep their ids"
    again.db.close()
