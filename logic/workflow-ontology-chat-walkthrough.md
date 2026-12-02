# How a chat message moves through the workflow and the ontology

Written 2026-12-02. Updated the same day: the intake workflow now asks the name and serial number
first, and the location only when the laptop is in warranty. An engineer's walkthrough: one conversation, followed through the code, with the
real payloads at each hop. The tool schemas, tool results and stored records below were produced by the code in this
repository. The model's own tool calls and replies are typical examples, since a model words them
differently each time. The content is synthetic.

Companion files: [workflow-as-data.md](workflow-as-data.md) describes the design,
[workflow-tab.md](workflow-tab.md) the screen, and
[ontology-agent-harness.md](ontology-agent-harness.md) the agent loop in general.

## Contents

1. The four parts and what each one owns
2. What exists before anyone types
3. Message 1: a run is created and the first question is asked
4. Message 2: an answer is matched against the ontology
5. Inside `submit_step`, line by line
6. How the engine works out what to ask next
7. Three things that go wrong, and what the model gets back
8. The last message: closing the run
9. Memory: what is replayed on each turn
10. The same turn under the OpenAI Agents SDK
11. Try it yourself with `curl`
12. Where to change things

---

## 1. The four parts and what each one owns

```
 browser            API                 harness              tool registry          engine
 workflow.js  ──▶  /workflow/chat  ──▶  agent loop    ──▶    execute(name, args) ──▶ WorkflowEngine
                   api/workflow.py      (LLM ⇄ tools)        tools/registry.py       workflow/engine.py
                                                                                      │            │
                                                                              reads/writes      reads (and one write)
                                                                                      ▼            ▼
                                                                              WORKFLOW STORE     ONTOLOGY
                                                                              workflow/store.py  ontology/store.py
                                                                              definitions, runs  kg_node, kg_edge (DuckDB)
```

| Part | Owns | Does not know |
|---|---|---|
| **Workflow store** | The business process (steps, arrows) and the runs (answers given) | Anything about customers or devices |
| **Ontology** | Knowledge: `Customer`, `RegisteredDevice`, `ServiceRegion` objects | That workflows exist |
| **Engine** | The rules: which step is next, is the value valid, what it matched, is the run complete | What any particular workflow is about |
| **Model (LLM)** | Language: phrasing the question, pulling the bare value out of what the customer said | The process. It only sees what the tools return |

The workflow and the ontology meet in exactly two places:

1. **A step's `binding`** names an ontology object type. Example: the serial number step binds to
   `RegisteredDevice`.
2. **A record's `resolved_to`** holds the id of the ontology object an answer matched. Example:
   `RD_PF3K9A2B`.

Everything in this document is those two links being exercised during a chat.

---

## 2. What exists before anyone types

Built once at server start by `build_workflow_workspace` (`ontolab/workflow/workspace.py`):

| Step | Code | Result |
|---|---|---|
| Load the ontology | `ingest(db, definition)` | `data/ontology/support_reference.yaml` becomes rows in `kg_node` in `runs/workflow_knowledge.duckdb` |
| Open the workflow store | `WorkflowStore(shipped, saved, runs)` | Reads `runs/workflow_runs.json` if present |
| Create the engine | `WorkflowEngine(store, workflows)` | Holds both stores, as `self.knowledge` and `self.workflows` |
| Register tools | `register_workflow_tools(registry, engine)` | Three tools, each a thin wrapper around an engine method |
| Load workflows | `builder.load()` | Shipped YAML, then drawn JSON on top; each is checked against the ontology |

A step in the workflow store (from `data/workflows/shipped_workflows.yaml`):

```yaml
- step_id: STEP_SERIAL
  name: Serial number
  ask: What is the serial number? It is on the label underneath the laptop, after the letters S and N.
  collects: serial_number
  value_type: code
  pattern: ^[A-Z0-9]{8}$
  hint: The serial number is eight letters and digits. Ask the customer to read it again, one character at a time.
  binding:                      # link 1: the ontology attached to this step
    object_type: RegisteredDevice
    match: exact
    property: serial_number
    on_missing: continue
    exposes: [model, warranty_status, warranty_end]
    defaults: {warranty_status: unverified}
```

The object it will match, in the ontology (from `data/ontology/support_reference.yaml`):

```yaml
- id: RD_PF3K9A2B
  type: RegisteredDevice
  name: "ThinkPad T14 Gen 4 (PF3K9A2B)"
  properties: {serial_number: PF3K9A2B, model: ThinkPad T14 Gen 4, warranty_status: in_warranty, warranty_end: "2027-09-30"}
```

The tool the model will call, as the model sees it (`registry.llm_tools`):

```json
{
 "name": "submit_step",
 "description": "Record the customer's answer to one step. The value is validated and looked up in the ontology; the result says what it matched, which facts that added, and what to ask next. A rejected value comes back with a hint for asking again. To correct an earlier answer, submit that step again.",
 "input_schema": {
  "type": "object",
  "properties": {
   "run_id":  {"type": "string"},
   "step_id": {"type": "string", "description": "The step being answered: one from ask_now, or an earlier step the customer is correcting."},
   "value":   {"type": "string", "description": "Just the value the customer gave for this step, without filler words. For a choice, one of the choices."},
   "said":    {"type": "string", "description": "What the customer actually said, as close to verbatim as possible."}
  },
  "required": ["run_id", "step_id", "value", "said"]
 }
}
```

That schema is generated from a pydantic class, `SubmitArgs` in `ontolab/workflow/tools.py`. The
other two tools are `get_workflow_state` and `abandon_workflow`.

Note what the model is **not** given: the list of steps, the arrows, the ontology schema, or any
SQL. Its system prompt (`SYSTEM_PROMPT` in `workspace.py`) says only how to use the three tools.

---

## 3. Message 1: a run is created and the first question is asked

The customer types "My laptop will not turn on" with Service Request Intake selected.

**Browser → API.** `web/js/workflow.js` sends:

```http
POST /workflow/chat
{"message": "My laptop will not turn on", "workflow_id": "WF_SERVICE_INTAKE", "harness": "native"}
```

**API** (`chat` in `ontolab/api/workflow.py`). No `conversation_id`, so this is a new conversation:

```python
run_id = ws().engine.start_run(body.workflow_id, message)["run_id"]   # creates RUN_001 in the workflow store
conversation = memory.start(CONFIG.key)                               # creates the chat memory
state["runs"][conversation.conversation_id] = run_id                  # ties the chat to the run
```

`start_run` adds this to the workflow store and writes `runs/workflow_runs.json`:

```json
{"run_id": "RUN_001", "workflow_id": "WF_SERVICE_INTAKE", "status": "in_progress",
 "opened_with": "My laptop will not turn on", "started_at": "2026-12-02T02:33:36", "records": [],
 "definition": { …a copy of the workflow as it is now… }}
```

The run keeps its own copy of the workflow. If someone edits the workflow in the builder while this
conversation is going on, this run still follows the steps it started with.

Nothing has touched the ontology yet.

**API → harness.** The run id is baked into the system prompt, and the loop starts:

```python
trace = state["runtime"].run(message, CONFIG.key, config=CONFIG,
                             system=ws().system_prompt(run_id),      # "...workflow run RUN_001; pass that id to every tool"
                             history=memory.history(conversation))   # empty on the first turn
```

**Harness loop** (`AgentRuntime.run`, `ontolab/agents/runtime.py`). Each pass sends the system
prompt, the history, and the tool schemas to the model. The model answers with either tool calls or
text:

```
pass 1  model → tool call   get_workflow_state {"run_id": "RUN_001"}
        loop  → registry.execute("get_workflow_state", {...}, allowed=CONFIG.tools)
        tool result appended to the messages
pass 2  model → text        "I'll take a few details to open your service request. What is your full name?"
        loop ends
```

**What `get_workflow_state` returned** (trimmed to the fields the model acts on):

```json
{
 "run_id": "RUN_001",
 "workflow": "Service Request Intake",
 "status": "in_progress",
 "all_steps_done": false,
 "facts": {},
 "ask_now": [
  {"step_id": "STEP_NAME", "name": "Customer name",
   "ask": "What is your full name?",
   "value_type": "text", "choices": null, "hint": "Ask for both first and last name."}
 ],
 "opening": "Tell the customer you will take a few details to open the service request."
}
```

`ask_now` is the whole of the model's knowledge of the process at this moment: one step may be
asked. The other seven steps are in `steps` with a status. The City step, for example, is reached
only through a condition, so the model cannot ask for a location until the facts allow it:

```json
{"step_id": "STEP_CITY", "position": 5, "name": "City", "collects": "city",
 "attached_ontology": "ServiceRegion",
 "reached_when": [{"after": "Issue", "condition": "warranty_status == 'in_warranty'"}],
 "status": "later", "value": null, "said": null, "resolved_to": null}
```

**API → browser.** The response carries the agent's text, the trace, and a fresh run state:

```python
return {"conversation_id": ..., "run_id": run_id, "harness": harness, "trace": trace,
        "run": ws().engine.state(run_id)}
```

The right-hand panel in the tab is drawn from `run`; the conversation bubble from
`trace.final_answer`.

---

## 4. Message 2: an answer is matched against the ontology

Skip ahead: the name ("Dana Whitfield") has been answered and matched to `CUST_001`. The agent asks
for the serial number and the customer says **"P F 3 K 9 A 2 B"**.

**Browser → API**, now with the conversation id:

```http
POST /workflow/chat
{"message": "P F 3 K 9 A 2 B", "conversation_id": "c-…"}
```

The API looks up `run_id = state["runs"][conversation_id]` and replays the memory.

**The model's tool call.** This is the model's contribution: it decides the reply answers the
serial-number step and extracts the bare value.

```json
{"name": "submit_step",
 "arguments": {"run_id": "RUN_001", "step_id": "STEP_SERIAL", "value": "pf3k-9a2b", "said": "P F 3 K 9 A 2 B"}}
```

**Registry** (`ToolRegistry.execute`, `ontolab/tools/registry.py`). Before the engine runs:

1. Is the tool name in the agent's allowed list? Otherwise `unknown_tool`.
2. Do the arguments validate against `SubmitArgs`? Otherwise `invalid_arguments`.
3. Run the handler with a timeout: `engine.submit_step(a.run_id, a.step_id, a.value, a.said)`.
4. Wrap the outcome as a `ToolInvocation`: `ok`, `result` or `error`, `duration_ms`,
   `ontology_version`, `provenance`.

**Engine result**, exactly as returned to the model:

```json
{
 "recorded": {
  "record_id": "REC_001_2",
  "step_id": "STEP_SERIAL",
  "value": "PF3K9A2B",
  "corrected_an_earlier_answer": false,
  "matched": {"object_id": "RD_PF3K9A2B", "type": "RegisteredDevice",
              "name": "ThinkPad T14 Gen 4 (PF3K9A2B)", "newly_created": false},
  "facts_added": {"serial_number": "PF3K9A2B", "serial_number_found": true,
                  "model": "ThinkPad T14 Gen 4", "warranty_status": "in_warranty", "warranty_end": "2027-09-30"}
 },
 "status": "in_progress",
 "all_steps_done": false,
 "ask_now": [
  {"step_id": "STEP_ISSUE", "name": "Issue", "ask": "In a sentence or two, what is wrong with the laptop?",
   "value_type": "text", "choices": null, "hint": null}
 ],
 "outcome": null,
 "closing_guidance": null,
 "facts": {"customer_name": "Dana Whitfield", "customer_name_found": true, "account_type": "consumer",
           "serial_number": "PF3K9A2B", "serial_number_found": true, "model": "ThinkPad T14 Gen 4",
           "warranty_status": "in_warranty", "warranty_end": "2027-09-30"},
 "next": "Ask the customer the question in ask_now.",
 "provenance": {"node_ids": ["CUST_001", "RD_PF3K9A2B"], "edge_ids": []}
}
```

Read it as three things the ontology just contributed:

- `matched`: the knowledge object the answer resolved to.
- `facts_added`: properties read from that object. `model` and `warranty_status` did not come from
  the customer; they came from the ontology.
- `ask_now` is **Issue**, not **Model**. The Model step was skipped because the ontology knew the
  device. That is the ontology changing the path through the workflow.
- `warranty_status: in_warranty` will matter after Issue: the arrow into City has the condition
  `warranty_status == 'in_warranty'`, so this customer will be asked where the laptop is. A customer
  whose warranty has expired never is. The location question exists only because of what the
  ontology said about the device.

Two turns later the customer says "I'm in Austin" for the City step, and that is matched against the
ontology too, this time by `mention`:

```json
{"recorded": {"record_id": "REC_001_4", "step_id": "STEP_CITY", "value": "Austin",
  "matched": {"object_id": "REG_AUSTIN", "type": "ServiceRegion", "name": "Austin", "newly_created": false},
  "facts_added": {"city": "Austin", "city_found": true, "service_type": "onsite"}},
 "ask_now": [{"step_id": "STEP_VISIT_SLOT", "name": "Visit slot",
  "ask": "A technician can come to you. Would you prefer a morning or an afternoon visit?",
  "value_type": "choice", "choices": ["morning", "afternoon"]}]}
```

`service_type: onsite` came from the `ServiceRegion` object, and it is why a visit slot is offered.
The street address is asked after that, once a technician visit is decided.

**The model's reply**: "Thanks, I found a ThinkPad T14 Gen 4 with serial number P F 3 K 9 A 2 B. In
a sentence or two, what is wrong with the laptop?"

`provenance.node_ids` lists the ontology objects the run has touched. The trace uses it to draw the
evidence graph in the tab. It contains ontology ids only, because steps and runs are not ontology.

---

## 5. Inside `submit_step`, line by line

`WorkflowEngine.submit_step` in `ontolab/workflow/engine.py`. One lock is held for the whole call.

### 5.1 Is this step allowed now?

```python
state = self.state(run_id)                       # recompute where the run stands (section 6)
if state["status"] != "in_progress":   raise WorkflowError("run_closed", ...)
if step_id not in by_id:               raise WorkflowError("unknown_step", ..., steps=[...])
if current["status"] == "not_applicable": raise WorkflowError("step_not_applicable", ..., ask_now=...)
if not correcting and step_id not in askable: raise WorkflowError("not_next_step", ..., ask_now=...)
```

`correcting` is true when the step is already done; re-submitting a done step is always allowed.

### 5.2 Validate: `_clean`

Driven only by the step's own fields. For `value_type: code`:

```python
text = re.sub(r"[^A-Za-z0-9]", "", text).upper()        # "pf3k-9a2b" → "PF3K9A2B"
if step.get("pattern") and not re.search(step["pattern"], text):
    raise WorkflowError("invalid_value", ..., hint=step.get("hint"))
```

Other types: `email` is lower-cased, `choice` is matched against the step's `choices`, `text` is
trimmed. `required_value` makes a step complete only on one answer (the confirmation step needs
`yes`). The ontology is not involved here.

### 5.3 Look up in the ontology: `_lookup`

This is link 1 in action. It runs only if the step has a `binding`.

```python
spec = step.get("lookup")                                     # the step's binding
candidates = self.knowledge.all_nodes(spec["object_type"])    # SELECT * FROM kg_node WHERE node_type = 'RegisteredDevice'
if spec["match"] == "exact":
    found = [n for n in candidates if str(n["properties"].get(spec["property"], "")).upper() == value.upper()]
elif spec["match"] == "name":       # the object's name or a synonym equals the answer
elif spec["match"] == "mention":    # the name or a synonym appears inside the answer; longest name wins
```

| `match` | Used by | Example |
|---|---|---|
| `exact` | Serial number → `RegisteredDevice.serial_number` | `PF3K9A2B` equals the property |
| `name` | Customer name → `Customer` | `Dana Whitfield`, or the synonym `D. Whitfield` |
| `mention` | City → `ServiceRegion` | "I'm in **Austin**" contains the region's name |

Then the facts:

```python
facts = {f"{step['collects']}_found": bool(found)}            # serial_number_found: True
if found:
    facts.update({key: node["properties"][key] for key in spec["exposes"] if key in node["properties"]})
    return node, False, facts
```

If nothing matches, `defaults` become facts, and `on_missing` decides:

| `on_missing` | Effect |
|---|---|
| `continue` | Carry on. `<fact>_found` is false, so an arrow can branch on it |
| `reject` | Raise `not_found` with the step's hint; the model asks again |
| `create` | `self.knowledge.add_node(...)`: a new object is written to the ontology |

`create` is the **only write the workflow makes to the ontology**. The intake workflow uses it for
an unknown caller: a new `Customer` object, `CUSTOMER_NEW_001`. The write goes through the ontology
store, which validates it against the schema like any other.

### 5.4 Record in the run

Link 2. The record goes to the workflow store, not the ontology:

```python
run["records"].append({
    "record_id": record_id, "step_id": step_id, "step": step["name"], "value": cleaned, "said": said,
    "status": "current", "facts": facts, "recorded_at": _now(),
    "resolved_to": {"object_id": node["node_id"], "type": node["node_type"], "name": node["canonical_name"]} if node else None})
```

As stored in `runs/workflow_runs.json`:

```json
{"record_id": "REC_001_2", "step_id": "STEP_SERIAL", "step": "Serial number",
 "value": "PF3K9A2B", "said": "P F 3 K 9 A 2 B", "status": "current",
 "facts": {"serial_number": "PF3K9A2B", "serial_number_found": true, "model": "ThinkPad T14 Gen 4",
           "warranty_status": "in_warranty", "warranty_end": "2027-09-30"},
 "recorded_at": "2026-12-02T02:33:36",
 "resolved_to": {"object_id": "RD_PF3K9A2B", "type": "RegisteredDevice", "name": "ThinkPad T14 Gen 4 (PF3K9A2B)"}}
```

When an earlier answer is corrected, the old record is marked `superseded` and kept; the new one is
`current`.

### 5.5 Recompute and return

```python
after = self.state(run_id)
if after["all_steps_done"]:
    run.update(status="completed", closed_at=_now())
self.workflows.save_runs()
return {"recorded": {...}, "ask_now": after["ask_now"], "facts": after["facts"], ...}
```

---

## 6. How the engine works out what to ask next

`WorkflowEngine.state`. The run stores only answers. Where the run stands is **recomputed from
scratch on every call**; there is no "current step" pointer to get out of sync.

```python
graph = self.graph(run["workflow_id"], run["definition"])   # the run's own copy; steps in an order every arrow respects
current = {r["step_id"]: r for r in records if r["status"] == "current"}
facts, status = {}, {}
reached = starting_steps                              # steps with no arrow into them

for step in graph["steps"]:
    if step_id in reached:
        if record:                                    # answered
            status[step_id] = "done"
            facts.update(record["facts"])
            reached |= {a["to"] for a in followed_arrows(arrows_out_of(step_id), facts)}
        else:
            status[step_id] = "pending"               # may be asked now
    else:
        status[step_id] = "later" if some_step_leading_here_is_unanswered else "not_applicable"

ask_now = [step for step in steps if status == "pending"]
```

Which arrows are followed (`followed_arrows`):

```python
conditional = [a for a in arrows_out if a.get("condition") and rules.evaluate(a["condition"], facts)["satisfied"] is True]
return conditional or [a for a in arrows_out if not a.get("condition")]   # plain arrows are the "otherwise" route
```

Worked on the serial number step, which has two arrows out:

```
Serial number ─ if serial_number_found == false ─▶ Model
Serial number ─ (no condition) ──────────────────▶ Issue
```

| Facts after the lookup | Arrow followed | Next question |
|---|---|---|
| `serial_number_found: true` (device in the ontology) | the plain one | Issue; Model becomes `not_applicable` |
| `serial_number_found: false` (unknown serial) | the conditional one | Model |

The condition is evaluated by the rule evaluator in `ontolab/ontology/rules.py`. It is
three-valued: a condition that needs a fact not yet known is "unknown", which is not `True`, so the
arrow is not followed.

So the chain of cause is: **ontology object → facts → arrow condition → next step**.

---

## 7. Three things that go wrong, and what the model gets back

Errors are returned to the model as data, not raised to the user. The loop appends them as the tool
result and the model reads them on its next pass.

**The model tries a step too early** (serial number before the name):

```json
{"ok": false, "error": {"code": "not_next_step",
  "message": "Serial number cannot be taken yet: an earlier step has to be answered first.",
  "details": {"ask_now": [{"step_id": "STEP_NAME", "name": "Customer name",
              "ask": "What is your full name?", "hint": "Ask for both first and last name."}]}}}
```

The error carries `ask_now`, so the model can recover without another call.

**The customer reads seven characters instead of eight:**

```json
{"ok": false, "error": {"code": "invalid_value",
  "message": "'PF3K9A2' is not a valid value for Serial number.",
  "details": {"hint": "The serial number is eight letters and digits. Ask the customer to read it again, one character at a time."}}}
```

The prompt tells the model not to guess a different value but to use the hint to ask again. Nothing
is recorded and the ontology is not queried: validation fails before the lookup.

**The serial is well-formed but not in the ontology** (`ZZ000000`). Not an error, because the
binding says `on_missing: continue`:

```json
{"recorded": {"value": "ZZ000000", "matched": null,
  "facts_added": {"serial_number": "ZZ000000", "serial_number_found": false, "warranty_status": "unverified"}},
 "ask_now": [{"step_id": "STEP_MODEL", "name": "Model", ...}]}
```

`warranty_status: unverified` is the binding's default. The Model step is now asked, because the
ontology could not supply the model.

| Code | Raised by | Meaning |
|---|---|---|
| `unknown_tool`, `invalid_arguments`, `timeout` | Registry | The call never reached the engine, or did not finish |
| `unknown_run`, `unknown_workflow`, `unknown_step` | Store / engine | Bad id |
| `run_closed` | Engine | The run is completed or abandoned |
| `not_next_step`, `step_not_applicable` | Engine | Arrow rules |
| `invalid_value`, `not_accepted` | `_clean` | Step validation |
| `not_found` | `_lookup` | No ontology match and `on_missing: reject` |

---

## 8. The last message: closing the run

When the confirmation step is accepted, `state` finds no pending step. Confirmation has three
arrows, each into an **outcome** node:

```
Confirmation ─ if service_type == 'onsite' and warranty_status == 'in_warranty' ─▶ Dispatch technician
Confirmation ─ if warranty_status == 'unverified' ────────────────────────────────▶ Escalate to tier 2
Confirmation ─ (no condition) ───────────────────────────────────────────────────▶ Open work order
```

`followed_arrows` picks among them exactly as it does between steps. In this conversation the city
was Austin (`ServiceRegion` → `service_type: onsite`) and the serial was in warranty
(`RegisteredDevice` → `warranty_status: in_warranty`), so the first arrow is followed:

```json
{"status": "completed", "all_steps_done": true, "ask_now": [],
 "outcome": {"outcome_id": "END_DISPATCH", "name": "Dispatch technician", "kind": "dispatch_technician"},
 "closing_guidance": "Tell the customer a technician will come to the address they gave, in the visit slot they chose, and that they will get a confirmation message the day before.",
 "next": "Every step is done; the run ends in: Dispatch technician. Close the conversation following closing_guidance."}
```

The outcome is chosen by code, from facts the ontology supplied; the model only words the closing,
from that outcome's `closing_guidance`. With an unknown serial the same run would end in "Escalate to
tier 2", and in Denver or with an expired warranty in "Open work order".

The run stores the outcome (`"outcome": {...}` on the run in `runs/workflow_runs.json`), and the
run panel shows "Ended in: Dispatch technician". Reaching an outcome only records it; no work order
or dispatch is created outside the lab.

---

## 9. Memory: what is replayed on each turn

Two different things are remembered, in two places:

| What | Where | Lifetime |
|---|---|---|
| The conversation (messages, tool calls, tool results) | `ConversationMemory` in the API process, or an SDK session | In memory; lost on restart |
| The run (answers, facts, matches) | Workflow store, `runs/workflow_runs.json` | On disk until "Reset runs" |

On each turn the built-in runtime sends: system prompt + remembered turns + the new message. After
a successful turn, `memory.remember(conversation, message, turn_messages)` stores the new messages,
including the tool calls and results.

The run does not depend on the conversation memory. If the model forgot everything, a call to
`get_workflow_state` would return the full state, because the state is computed from the stored
records. That is why the prompt says to call it first.

---

## 10. The same turn under the OpenAI Agents SDK

Send `"harness": "agents_sdk"` on the first message. Only the loop changes
(`ontolab/harness/agents_sdk.py`):

```python
# each registry tool becomes an SDK FunctionTool; the handler is the same registry.execute
async def invoke(_context, raw_arguments: str) -> str:
    invocation = await asyncio.to_thread(source.execute, name, arguments, names, limits["tool_timeout_s"])
    ...
agent = Agent(name=agent_name, instructions=instructions, tools=tools, model=...)
result = await Runner.run(agent, question, session=SQLiteSession(conversation_id), max_turns=max_tool_calls + 4)
```

| | Built-in runtime | OpenAI Agents SDK |
|---|---|---|
| Who runs the model ⇄ tool loop | `AgentRuntime.run` | `Runner.run` |
| API | Chat Completions | Responses |
| Conversation memory | `ConversationMemory`, sliding window | `SQLiteSession`, keeps everything |
| Tools, engine, workflow store, ontology | identical | identical |

Everything from section 4 onward is the same code path. That is the point of the tool registry: the
harness is replaceable, and the workflow and the ontology do not know which one called them.

---

## 11. Try it yourself with `curl`

With the server running (`.venv/bin/uvicorn ontolab.api.main:app --port 8600`):

```bash
# 1. What is in the ontology (knowledge only: no workflow objects)
curl -s 'localhost:8600/ontology/schema?workspace=workflow' | python3 -m json.tool | head -30

# 2. What a step can attach to
curl -s localhost:8600/workflow/builder/catalog | python3 -m json.tool | head -40

# 3. The workflow as stored (note each step's "binding")
curl -s localhost:8600/workflow/definitions/WF_SERVICE_INTAKE | python3 -m json.tool | head -60

# 4. Start a conversation (this calls the model)
curl -s localhost:8600/workflow/chat -H 'content-type: application/json' \
  -d '{"message": "My laptop will not turn on", "workflow_id": "WF_SERVICE_INTAKE"}' > turn1.json
python3 -c "import json; d=json.load(open('turn1.json')); print(d['conversation_id'], d['run_id']); print(d['trace']['final_answer']); print([c['tool'] for c in d['trace']['tool_calls']])"

# 5. Answer, using the conversation id printed above
curl -s localhost:8600/workflow/chat -H 'content-type: application/json' \
  -d '{"message": "Dana Whitfield", "conversation_id": "<id>"}' | python3 -m json.tool | head -40

# 6. Read the run directly, without the model
curl -s localhost:8600/workflow/runs/RUN_001 | python3 -m json.tool | head -60
cat runs/workflow_runs.json
```

Without the model at all, from Python:

```python
from ontolab.workflow.workspace import build_workflow_workspace
ws = build_workflow_workspace(db_path=":memory:")
e = ws.engine
run = e.start_run("WF_SERVICE_INTAKE", "test")["run_id"]
print(e.state(run)["ask_now"])
print(e.submit_step(run, "STEP_NAME", "Dana Whitfield", "…")["recorded"]["matched"])
print(e.submit_step(run, "STEP_SERIAL", "pf3k-9a2b", "…")["ask_now"])
print(e.submit_step(run, "STEP_ISSUE", "It will not turn on", "…")["ask_now"])   # in warranty: City is next
print(e.submit_step(run, "STEP_CITY", "Austin", "…")["recorded"])
print(ws.workflows.runs[run]["records"][-1]["resolved_to"])
```

Inputs worth trying, and what they show:

| Input | Shows |
|---|---|
| Name "Dana Whitfield" | `Customer` match by name |
| Name "Priya Raman" | No match → a new `Customer` is created in the ontology |
| Serial `PF3K9A2B` | Device found, in warranty → Model skipped; after Issue, City is asked |
| Serial `MP1X77QZ` | Device found, warranty expired → no location asked; ends in Open work order |
| Serial `ZZ000000` | Not found → Model asked; no location asked; ends in Escalate to tier 2 |
| City Austin, Seattle or Chicago | `ServiceRegion` match → `service_type: onsite` → Visit slot, then street address |
| City Denver, or a city not on file | `service_type: depot` (from the object, or from the default) → street address, no visit |

---

## 11b. When the workflow troubleshoots

Since later on 2026-12-02 the intake workflow has a **Troubleshoot** step right after Issue. A real
call on `gpt-5.5` (serial `12345678`, "I just can't turn on the laptop", nothing worked), turn by turn:

```
Issue answered      submit_step > start_troubleshooting > match_symptoms > record_assessment > suggest_next_check
                    "Please connect the charger to the laptop, and tell me when it is plugged in."
each check step     record_step_feedback                                 (one step per turn)
end of each check   record_step_feedback > record_check_result > record_assessment > get_applicable_solutions > suggest_next_check
… power lights, fan sound, charger light, another wall socket, charging port, a 30-second power reset, peripherals …
no fix worked       … > get_applicable_solutions > select_solution > get_workflow_state > submit_step
                    "Thanks, we'll need to arrange a repair for the main board. Which city or town is the laptop in?"
```

`submit_step` for the Troubleshoot step carried the case id; the engine read the case and added
`fixed: false`, `symptom: "Laptop Won't Power On"`, `solution: "Depot Repair for Main Board"`. The
arrow `fixed == false and warranty_status == 'in_warranty'` led to City; Cary matched the Raleigh
region (on-site), so a visit slot and the street address followed, and the run ended in Dispatch
technician. Had the customer said a step fixed it, the case would have been resolved and the run
would have ended in Resolved, with no location asked at all.

Two ontologies were used in one conversation: the support reference ontology for the name, serial
number and city, and the troubleshooting ontology for the case. See
[workflow-as-data.md](workflow-as-data.md#troubleshoot-steps-fixing-the-problem-inside-a-workflow).

---

## 12. Where to change things

| To change | Edit |
|---|---|
| The steps or arrows of a workflow | The Workflow tab's Build mode, or `data/workflows/shipped_workflows.yaml` |
| What a step matches against | The step's `binding` (the ontology box in the builder) |
| What is known (customers, devices, regions, new object types) | `data/ontology/support_reference.yaml` |
| How a value is normalised or validated | `WorkflowEngine._clean` |
| How matching works (for example fuzzy matching for names heard over voice) | `WorkflowEngine._lookup` |
| How arrows are read | `followed_arrows` and `WorkflowEngine.state` |
| What the model is told | `SYSTEM_PROMPT` in `ontolab/workflow/workspace.py`, and the tool descriptions in `tools.py` |
| Which loop runs the agent | `harness` on the chat request, or `ONTOLAB_HARNESS` |
