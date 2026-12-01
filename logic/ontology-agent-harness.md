# How the ontology is connected to the agent through a harness

Written 2026-12-01. Describes the code as it stands after the harness and Test Chat work.

## The short version

The agent never sees the ontology. It sees **tools**. A tool is a named function with a
description and a list of arguments. The harness shows the tools to the model, and when the model
asks to call one, the harness runs it and hands back the result. Each tool reads or writes the
ontology on the agent's behalf.

So the connection is not between "agent" and "ontology" directly. It is a chain of four links:

```
model  ⇄  harness  ⇄  tool registry  ⇄  case engine  ⇄  graph store (the ontology in DuckDB)
```

The harness is the only part that talks to the model. The graph store is the only part that touches
the ontology tables. Everything between them is plain Python that we control.

## The five layers, bottom to top

| Layer | What it is | Where | What it knows about |
|---|---|---|---|
| 1. Ontology definition | A YAML file: object types, relationship types, and the objects themselves | `data/ontology/troubleshooting_ideal.yaml` | Lenovo symptoms, checks, solutions |
| 2. Graph store | The ontology loaded into DuckDB tables, with read, traverse and schema-checked write methods | `ontolab/ontology/store.py` | Nodes and edges. No domain words |
| 3. Case engine | The troubleshooting logic: match a description, pick the next check, record results, decide what is confirmed and which solution applies | `ontolab/troubleshooting/engine.py` | What a symptom, a check and a case are |
| 4. Tools and registry | Each engine operation wrapped as a named tool with a description and an argument schema; the registry validates and runs calls | `ontolab/troubleshooting/tools.py`, `ontolab/tools/registry.py` | Tool names, argument shapes |
| 5. Harness | The loop that talks to the model, offers the tools, runs the ones the model asks for, and keeps the conversation | `ontolab/harness/agents_sdk.py` (OpenAI Agents SDK) or `ontolab/agents/runtime.py` (built-in) | Nothing about ontologies at all |

Each layer only calls the one below it. That is what makes the harness swappable: it depends on
layer 4's two methods and on nothing else.

## Link 1: ontology file → graph store

At start-up `build_workspace` (`ontolab/troubleshooting/workspace.py`) loads the YAML file,
validates it against its own schema and writes it into DuckDB:

- `kg_node`: one row per object (a symptom, a check definition, a case…), with its properties as JSON.
- `kg_edge`: one row per relationship (`HAS_CHECKLIST`, `RESOLVED_BY`…), with its properties as JSON.
- `ontology_object_type`, `ontology_relationship_type`, `ontology_property_def`: the schema.

The store then offers a small set of methods: `get_object`, `get_neighbors`, `traverse_graph`,
`all_nodes`, and for writing `add_node`, `add_edge`, `update_properties`. Writes are checked against
the schema, so nothing can be stored that the ontology does not allow.

## Link 2: graph store → case engine

The engine turns graph operations into troubleshooting operations. Two examples:

- `match_symptoms(description)` reads every `Symptom` node, compares the description with each
  symptom's `typical_expressions` and `vague_expressions`, and returns ranked candidates.
- `record_check_result(case_id, check_id, result, evidence)` reads the `CheckDefinition` node,
  refuses a result code that is not in its `possible_results`, refuses if steps lack feedback, then
  adds a `CheckResult` node and two edges (`HAS_CHECK_RESULT` from the case, `RESULT_OF` to the check).

This is where the business rules live. The engine raises a structured error (`CaseError` with a
code, a message and details) when a rule is broken.

## Link 3: case engine → tools

`register_troubleshooting_tools` (`ontolab/troubleshooting/tools.py`) wraps each engine operation as
a `ToolSpec`. A tool has four parts that matter here:

| Part | Example for `record_check_result` | Who reads it |
|---|---|---|
| Name | `record_check_result` | The model, to call it |
| Description | "Record the outcome of a check. The result must be one of the check's result codes. It is rejected while steps lack customer feedback…" | The model, to decide when to call it |
| Argument schema | `case_id`, `check_id`, `result`, `evidence` required; `steps_skipped_because` optional | The model, to fill in arguments; the registry, to validate them |
| Function | `engine.record_check_result(...)` | The registry, to run it |

The argument schema is written once, as a Pydantic class, and converted to JSON Schema
automatically. This is the definition the model actually receives:

```json
{
  "name": "record_check_result",
  "description": "Record the outcome of a check. The result must be one of the check's result codes. …",
  "input_schema": {
    "type": "object",
    "properties": {
      "case_id":  {"type": "string"},
      "check_id": {"type": "string", "description": "The check definition that was performed."},
      "result":   {"type": "string", "description": "One of that check's result codes."},
      "evidence": {"type": "string", "description": "What the customer said or observed, as close to verbatim as possible."},
      "steps_skipped_because": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": null}
    },
    "required": ["case_id", "check_id", "result", "evidence"]
  }
}
```

The **registry** (`ontolab/tools/registry.py`) holds the tools and exposes exactly two methods to
whatever sits above it:

- `llm_tools(names)` returns the definitions above, for the model.
- `execute(name, arguments, allowed, timeout_s)` validates the arguments against the schema, runs
  the function with a timeout, and returns either the result or a structured error. It never raises.

These two methods are the whole contract between the ontology side and the harness side.

## Link 4: tools → harness

A harness needs to do three things with the tools: tell the model they exist, run one when the
model asks, and give the result back. In `ontolab/harness/agents_sdk.py` this is the `_tools`
method. Simplified:

```python
def _tools(self, source, names, records, limits):
    from agents import FunctionTool

    def wrap(definition):
        name = definition["name"]

        async def invoke(_context, raw_arguments: str) -> str:
            arguments = json.loads(raw_arguments)
            invocation = await asyncio.to_thread(source.execute, name, arguments, names, limits["tool_timeout_s"])
            records.append(invocation.to_dict())           # kept for the trace shown in the interface
            return json.dumps(invocation.payload())        # what the model sees: the result, or the error

        return FunctionTool(name=name, description=definition["description"],
                            params_json_schema=definition["input_schema"],
                            on_invoke_tool=invoke, strict_json_schema=False)

    return [wrap(d) for d in source.llm_tools(names)]
```

`source` is the registry. For each tool definition the harness builds an SDK `FunctionTool` whose
name, description and schema are copied from our definition, and whose action is "call
`source.execute`". The SDK does not know or care that an ontology is behind it.

Then the run itself is three SDK objects:

```python
agent = Agent(name=..., instructions=system_prompt, model=OpenAIResponsesModel(...), tools=self._tools(...))
result = await Runner.run(agent, customer_message, session=SQLiteSession(conversation_id))
answer = result.final_output
```

- `Agent` bundles the instructions, the model and the tools.
- `Runner.run` is the loop: send to the model; if it asks for tools, run them and send the results
  back; repeat until it answers in words.
- The session is the conversation memory. The SDK stores each turn in it and replays it next time.

Calling it for the troubleshooting agent (`ontolab/api/troubleshooting.py`):

```python
trace = sdk.run(message,
                instructions=workspace.system_prompt(case_id),   # the Lenovo voice-agent prompt
                tools=workspace.registry,                        # ← the ontology is connected here
                tool_names=list(CONFIG.tools),                   # the 11 case tools
                conversation_id=conversation.conversation_id)
```

**`tools=workspace.registry` is the connection.** Pass a different registry and the same harness
works a different ontology.

## The structure of the OpenAI Agents SDK harness

Based on the installed version (0.26.2) and what was inspected in it, not on a full read of its
current documentation.

### The core: three objects

```
Runner.run(agent, input, session=...)
   │
   ├─ Agent     what the agent is: instructions + model + tools (+ handoffs, guardrails)
   ├─ Runner    the loop that drives it
   └─ Session   the conversation memory
```

### The loop inside `Runner.run`

1. Load earlier turns from the session and add the new input.
2. Run input guardrails, if any.
3. Call the model with the instructions, the conversation and the tool definitions.
4. Look at what the model returned:
   - **Words with no tool calls:** that is the final output; go to step 5.
   - **Tool calls:** run each tool, append the results, and go back to step 3.
   - **A handoff:** switch to the other agent and go back to step 3.
5. Run output guardrails, save the turn to the session, and return the result.

The loop stops early if it exceeds `max_turns`.

### The parts

| Part | What it does | Used in this project |
|---|---|---|
| **Agent** | Holds instructions, model, model settings, tools, handoffs, guardrails | Yes |
| **Runner** | Runs the loop; also has streaming and synchronous variants | Yes |
| **Tools** | Function tools (your own code), hosted tools (web search, file search, code interpreter), MCP servers, and other agents used as tools | Function tools only: the 11 case tools |
| **Model** | The model client: Responses API by default, Chat Completions as an alternative | Yes, Responses |
| **Session** | Stores and replays conversation items: in-memory or file SQLite, or OpenAI-hosted conversations | Yes, in-memory SQLite |
| **Handoffs** | One agent passes the conversation to another, for example triage to a specialist | No |
| **Guardrails** | Checks on the input, the output, or individual tool calls, which can halt the run | No |
| **Context** | Your own object passed to every tool and hook, never sent to the model | No |
| **Hooks** | Callbacks at lifecycle points: agent start, tool start and end, and so on | No |
| **Run config** | Per-run settings: model override, tracing, session behaviour | Tracing switch only |
| **Tracing** | Records each run's model calls and tool calls, viewable in the OpenAI dashboard | Switched off |
| **Voice and real-time** | Speech-in and speech-out pipelines, and live audio agents | No |

### How this project sits in it

```
Agent(instructions = Lenovo voice-agent prompt,
      model        = gpt-5.5 via Responses,
      tools        = [FunctionTool wrapping registry.execute, × 11])
Runner.run(agent, customer_message, session = SQLiteSession(conversation_id))
```

The SDK supplies the loop and the memory. The registry, case engine and ontology sit behind the
function tools.

### Parts worth considering next

- **Voice and real-time:** the route to an actual speaking agent.
- **Tool guardrails:** a second place to enforce rules, though the case engine already does that.
- **Handoffs:** a triage agent could pass to separate hardware, software and warranty agents. With
  eight symptoms, one agent is enough for now.
- **Session trimming:** the session currently resends the whole history every turn.

## One customer message, traced end to end

The customer types "My computer screen is dead".

1. **API.** `/troubleshooting/chat` opens a `SupportCase` node in the graph and calls the harness
   with the prompt (which contains the case id), the registry and the tool names.
2. **Harness → model.** The SDK sends the prompt, the message and the 11 tool definitions to the
   model.
3. **Model → harness.** The model does not answer. It replies: call
   `match_symptoms({"description": "My computer screen is dead"})`.
4. **Harness → registry.** The SDK runs our `invoke`, which calls `registry.execute`. The registry
   validates the arguments and calls `engine.match_symptoms`.
5. **Engine → store.** The engine reads the `Symptom` nodes from `kg_node` and scores the wording.
6. **Result back up.** The model receives:

   ```json
   {"description_quality": "vague",
    "candidates": [
      {"symptom_id": "S_BLACK_SCREEN",  "name": "Black Screen",           "matched_as": "vague", "matched_expression": "the screen is dead"},
      {"symptom_id": "S_NO_POWER",      "name": "Laptop Won't Power On",  "matched_as": "vague", "matched_expression": "my computer is dead"},
      {"symptom_id": "S_SCREEN_DAMAGE", "name": "Physical Screen Damage", "matched_as": "vague", "matched_expression": "the screen is dead"}],
    "provenance": {"node_ids": ["S_BLACK_SCREEN", "S_NO_POWER", "S_SCREEN_DAMAGE"], "edge_ids": []}}
   ```

7. **More calls.** The model calls `record_assessment` (the engine writes a `SymptomAssessment` node
   and three `ASSESSES` edges), then `suggest_next_check` (the engine works out which check rules
   out the most candidates and returns its steps).
8. **Answer.** The model now replies in words: "Please connect the charger to the laptop." The loop
   ends and the SDK stores the whole turn in the session.
9. **API → browser.** The API returns the reply, the list of tool calls with arguments and results,
   and the case record read back from the graph.

Every fact in the reply came from step 6 or 7. The model contributed the choice of tools, the
wording, and the judgement about what to do next.

## What happens when the model gets it wrong

The model can make a bad call. The layers below catch it and return an error **as data**, which the
model reads and corrects. Two real examples:

A result code that the check does not have, caught by the engine:

```json
{"error": {"code": "invalid_result_code",
           "message": "'glowing' is not a result of Power indicator light.",
           "details": {"valid_results": [{"code": "lit", "label": "The light comes on"},
                                         {"code": "off", "label": "The light stays off"}]}}}
```

Missing arguments, caught by the registry before the engine is reached:

```json
{"error": {"code": "invalid_arguments",
           "message": "Arguments for record_check_result failed validation.",
           "details": {"problems": [{"field": "result", "problem": "Field required"},
                                    {"field": "evidence", "problem": "Field required"}]}}}
```

Because these checks sit below the harness, they hold whichever harness runs the loop. A test
(`tests/test_harness.py`) sends the invalid result code through the Agents SDK and confirms it is
still refused.

## Who is responsible for what

| Concern | Owner | Changes if the harness is swapped? |
|---|---|---|
| Talking to the model | Harness | Yes |
| The loop: call model, run tools, repeat | Harness | Yes |
| Conversation memory | Harness | Yes |
| Tool-call budget and run time limit | Harness | Yes |
| Tool names, descriptions, argument schemas | Tools | No |
| Argument validation, tool timeout, structured errors | Registry | No |
| Valid result codes, step feedback, confirmation, solution conditions | Case engine | No |
| What may be stored at all | Graph store, against the ontology schema | No |
| The knowledge itself | Ontology file | No |
| How the agent speaks and how it orders its work | System prompt | No |

## The two harnesses side by side

Both receive the same prompt, the same registry and the same tool names.

| | Built-in runtime | OpenAI Agents SDK |
|---|---|---|
| File | `ontolab/agents/runtime.py` | `ontolab/harness/agents_sdk.py` |
| Loop | Our own `while` loop, about 100 lines | `Runner.run` |
| Offers tools by | `registry.llm_tools(names)` passed to our OpenAI client | `registry.llm_tools(names)` wrapped as `FunctionTool` objects |
| Runs a tool by | `registry.execute(...)` | `registry.execute(...)`, inside `on_invoke_tool` |
| OpenAI API | Chat Completions | Responses |
| Memory | `ConversationMemory`: a sliding window of whole turns | SDK session: keeps everything, replays everything |
| Extras available | None | Guardrails, hand-offs, tracing, voice and real-time (none used yet) |

The only lines that differ in how the ontology is reached are the wrapping lines. `registry.execute`
is the same call in both.

## Connecting a different ontology

To put another ontology behind the same harness:

1. **Write the ontology file** in the same YAML format (object types, relationship types, nodes, edges).
2. **Load it** into its own database with the existing ingestion code. The generic store works unchanged.
3. **Decide the tools.** Either reuse the nine generic graph tools (`get_schema`, `search_objects`,
   `get_neighbors`, `traverse_graph`…), which work on any ontology, or write domain tools on top of
   a small engine, as the troubleshooting workspace does.
4. **Register them** in a `ToolRegistry`.
5. **Pass that registry to the harness**: `harness.run(message, instructions=..., tools=registry, tool_names=[...])`.

Steps 1 and 2 are data. Step 3 is the real design work: generic tools are free but make the model
discover the structure itself; domain tools take effort but let code enforce the rules. Step 5 is
one argument.

Anything with `llm_tools(names)` and `execute(name, arguments, ...)` can stand in for the registry,
so the tools do not have to be backed by this project's graph store at all.

## Try it without the troubleshooting flow

The **Test Chat** section runs the same harness code with a tool set you choose. Pick "OpenAI
Agents SDK" and "Lenovo ontology: knowledge tools", ask "My computer screen is dead. Which problems
could that be?", and "What the agent did last turn" shows the `match_symptoms` call, its arguments
and the result above.

## What is not connected yet

- The harness uses only the SDK's loop and session. Its voice, real-time, guardrail and hand-off
  features are unused.
- The SDK session is never trimmed, so a long conversation resends its whole history each turn.
- Agents A to E and the benchmark run only on the built-in runtime.
- The ontology is reached only through tools. Nothing puts ontology content into the prompt ahead of
  time, apart from agent E's terminology mappings in the benchmark lab.
