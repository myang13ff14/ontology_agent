"""The OpenAI Agents SDK harness, run against a scripted model so no key or network is needed."""

import json

from agents import ModelResponse, Usage
from agents.models.interface import Model
from fastapi.testclient import TestClient
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

from ontolab.api import main, sandbox, troubleshooting as api
from ontolab.harness.agents_sdk import AgentsSDKHarness
from ontolab.llm.mock import MockLLM
from ontolab.troubleshooting.workspace import CONFIG, build_workspace


def tool_call(name, arguments, call_id):
    return ResponseFunctionToolCall(type="function_call", name=name, arguments=json.dumps(arguments), call_id=call_id, id=f"fc_{call_id}")


def say(text):
    return ResponseOutputMessage(id="msg_1", type="message", role="assistant", status="completed",
                                 content=[ResponseOutputText(type="output_text", text=text, annotations=[])])


class ScriptedModel(Model):
    """Replays a fixed list of model outputs and records what the SDK sent each time."""

    def __init__(self, outputs):
        self.outputs, self.requests = list(outputs), []

    async def get_response(self, system_instructions, input, model_settings, tools, output_schema, handoffs, tracing, **kwargs):
        self.requests.append({"system": system_instructions, "tools": [t.name for t in tools],
                              "items": len(input) if isinstance(input, list) else 1})
        return ModelResponse(output=[self.outputs.pop(0)], usage=Usage(requests=1, input_tokens=5, output_tokens=5), response_id=None)

    def stream_response(self, *args, **kwargs):
        raise NotImplementedError


def test_sdk_harness_runs_the_loop_over_the_ontology_tools_and_remembers(services):
    workspace = build_workspace(services.settings, db_path=":memory:")
    case_id = workspace.engine.open_case("My computer screen is dead")["case_id"]
    three = [{"symptom_id": s, "verdict": "candidate"} for s in ("S_NO_POWER", "S_BLACK_SCREEN", "S_SCREEN_DAMAGE")]
    model = ScriptedModel([
        tool_call("match_symptoms", {"description": "My computer screen is dead"}, "c1"),
        tool_call("record_assessment", {"case_id": case_id, "evidence": "vague wording", "candidates": three}, "c2"),
        tool_call("record_check_result", {"case_id": case_id, "check_id": "CK_POWER_LED", "result": "glowing", "evidence": "x"}, "c3"),
        say("Please connect the charger to the laptop."),
        say("Thanks. Now press the power button once."),
    ])
    harness = AgentsSDKHarness(sdk_model=model)
    run = lambda text: harness.run(text, instructions=workspace.system_prompt(case_id), tools=workspace.registry,  # noqa: E731
                                   tool_names=list(CONFIG.tools), conversation_id="conv1", agent_name=CONFIG.name)
    trace = run("My computer screen is dead")

    assert trace["harness"] == "openai-agents-sdk" and trace["stop_reason"] == "answered"
    assert trace["final_answer"] == "Please connect the charger to the laptop."
    assert [c["tool"] for c in trace["tool_calls"]] == ["match_symptoms", "record_assessment", "record_check_result"]
    # The SDK offered exactly the ontology tools, and the tool calls wrote to the case in the graph.
    assert model.requests[0]["tools"] == list(CONFIG.tools) and case_id in model.requests[0]["system"]
    assert len(workspace.engine.case_state(case_id)["current_candidates"]) == 3 and trace["subgraph"]["node_ids"]
    # A rule the engine enforces still holds under this harness: the invalid result code is refused, as data.
    refused = trace["tool_calls"][2]
    assert not refused["ok"] and refused["error"]["code"] == "invalid_result_code"
    assert trace["metrics"]["tool_call_count"] == 3 and trace["metrics"]["llm_turns"] == 4

    # Second turn: the SDK session replays the first turn, so the model is sent more than the new message.
    second = run("ok")
    assert second["final_answer"].startswith("Thanks") and model.requests[-1]["items"] > 1
    assert second["memory"]["session_items"] > trace["memory"]["session_items"]


def test_tool_budget_is_enforced_inside_the_sdk_loop(services):
    workspace = build_workspace(services.settings, db_path=":memory:")
    model = ScriptedModel([tool_call("list_symptoms", {}, "c1"), tool_call("list_symptoms", {}, "c2"), say("done")])
    trace = AgentsSDKHarness(sdk_model=model).run("hi", instructions="x", tools=workspace.registry, tool_names=["list_symptoms"],
                                                  max_tool_calls=1)
    assert trace["metrics"]["tool_call_count"] == 1 and trace["final_answer"] == "done"


def test_api_runs_a_conversation_on_the_chosen_harness(services):
    main.install(services, MockLLM())
    model = ScriptedModel([say("Please connect the charger to the laptop."), say("Now press the power button once.")])
    api.install(build_workspace(services.settings, db_path=":memory:"), MockLLM(), AgentsSDKHarness(sdk_model=model))
    with TestClient(main.app) as client:
        status = client.get("/troubleshooting/status").json()["harness"]
        assert status["default"] == "native" and "agents_sdk" in status["available"]
        first = client.post("/troubleshooting/chat", json={"message": "It won't start", "harness": "agents_sdk"}).json()
        assert first["harness"] == "agents_sdk" and first["trace"]["harness"] == "openai-agents-sdk"
        assert first["case"]["raw_description"] == "It won't start" and first["trace"]["final_answer"].startswith("Please connect")
        # The conversation keeps its harness without being told again.
        second = client.post("/troubleshooting/chat", json={"message": "ok", "conversation_id": first["conversation_id"]}).json()
        assert second["harness"] == "agents_sdk" and second["trace"]["conversation"]["turn"] == 2
        native = client.post("/troubleshooting/chat", json={"message": "It won't start"}).json()
        assert native["harness"] == "native" and native["trace"]["harness"] == "native"


def test_test_chat_runs_on_either_harness_and_shows_its_memory(services):
    main.install(services, MockLLM())
    workspace = build_workspace(services.settings, db_path=":memory:")
    api.install(workspace, MockLLM())
    model = ScriptedModel([tool_call("add_numbers", {"a": 2, "b": 3}, "c1"), say("The sum is 5."), say("You asked me to add 2 and 3.")])
    sandbox.install(services, workspace, MockLLM(), AgentsSDKHarness(sdk_model=model))
    with TestClient(main.app) as client:
        options = client.get("/sandbox/options").json()
        assert [h["value"] for h in options["harnesses"]] == ["native", "agents_sdk"]
        assert {t["value"] for t in options["toolsets"]} == {"none", "test", "troubleshooting", "generic", "domain"}

        first = client.post("/sandbox/chat", json={"message": "add 2 and 3", "harness": "agents_sdk", "toolset": "test"}).json()
        assert first["trace"]["final_answer"] == "The sum is 5." and first["trace"]["tool_calls"][0]["result"]["sum"] == 5
        kinds = [i["kind"] for i in first["memory"]["items"]]
        assert kinds == ["message", "tool call", "tool result", "message"], "the whole turn is remembered, tool call with its result"
        second = client.post("/sandbox/chat", json={"message": "what did I ask?", "conversation_id": first["conversation_id"]}).json()
        assert second["turn"] == 2 and model.requests[-1]["items"] > 1 and len(second["memory"]["items"]) == 6
        cleared = client.post(f"/sandbox/conversations/{first['conversation_id']}/forget").json()
        assert cleared["memory"]["items"] == []

        # Built-in runtime, window of one turn: the second turn pushes the first out.
        native = client.post("/sandbox/chat", json={"message": "hello", "harness": "native", "toolset": "none", "memory_turns": 1}).json()
        assert native["trace"]["harness"] == "native" and native["trace"]["tools_available"] == [] and native["memory"]["remembered_turns"] == 1
        again = client.post("/sandbox/chat", json={"message": "hello again", "conversation_id": native["conversation_id"]}).json()
        assert again["memory"]["remembered_turns"] == 1 and again["memory"]["dropped_turns"] == 1
        assert again["memory"]["items"][0]["text"] == "hello again"

        off = client.post("/sandbox/chat", json={"message": "hello", "toolset": "none", "memory": False}).json()
        assert off["memory"]["items"] == [] and "off" in off["memory"]["kept_by"]
        assert client.post("/sandbox/chat", json={"message": "x", "toolset": "nope"}).status_code == 400
        assert client.post("/sandbox/chat", json={"message": "x", "toolset": "test", "tools": ["match_symptoms"]}).status_code == 400
