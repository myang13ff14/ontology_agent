# Business workflows as data, and the ontology they attach to

Written 2026-12-01. Updated 2026-12-02: the workflow was moved out of the ontology into its own store,
workflows gained outcomes, the nodes a run ends at, the intake workflow asks for a location only
when it is needed, and a step can troubleshoot with the customer using the troubleshooting ontology.

## The idea

A user has a business workflow, for example: ask the name → ask the serial number → ask what is
wrong. At each step the agent interacts with the ontology.

These are two different things, and they are kept apart:

| | What it is | Where it lives |
|---|---|---|
| **Workflow** | The business process: steps joined by arrows | The workflow store (`data/workflows/`) |
| **Ontology** | The knowledge: customers, registered devices, service regions | The ontology database, from `data/ontology/support_reference.yaml` |

A step **attaches** ontology: it names the object type its answer is matched against. That
attachment, and the id of the object an answer matched, are the only links between the two.

The workflow is not written in the prompt and not written in code. It is data: drawn in a
graphical builder, and run by one generic engine. A new workflow needs no code.

Troubleshooting has its own engine with its workflow built into code; here the workflow is data.

## Building a workflow graphically

Workflow section → "Build a workflow" (`web/js/workflow_builder.js`).

| To do this | Do this |
|---|---|
| Add a step | Click "Add step" |
| Move a step | Drag it |
| Connect two steps | Drag from the dot on a step's right edge onto another step |
| Set a condition on an arrow | Click the arrow, type the condition in the side panel |
| Edit a step, or attach ontology to it | Click the step; the side panel shows its settings and an "Ontology attached to this step" box |
| Delete a step or an arrow | Select it, then press Delete or use the button in the side panel |
| Edit the workflow's name, opening and closing | Click empty canvas |
| Lay it out neatly | Click "Tidy up" |
| Save | Click "Save"; every problem is listed, and clicking one selects the step or arrow it concerns |
| Try it | Click "Run it" after saving |

Each node shows its name, the fact it collects, and the ontology attached to it (or "no ontology
attached"). A step with no arrow into it is marked "start".

### Attaching ontology to a step

Clicking a step opens its panel. The ontology box asks:

| Setting | Meaning |
|---|---|
| Look the answer up in | The object type the answer is matched against, or "Nothing: only record the answer" |
| Match by | `exact` (a property equals the answer), `name` (the object's name or a synonym equals it), `mention` (the name appears inside the answer) |
| Property to compare | For `exact`: which property |
| If nothing matches | `continue` (carry on; the fact `<name>_found` is false), `create` (add a new object), `reject` (ask again) |
| Read these properties into facts | Properties of the matched object that later conditions can use |
| Facts to use when nothing matches | Fallback values |

The types offered are all the object types in the ontology: currently `Customer`,
`RegisteredDevice` and `ServiceRegion`. The panel shows each type's description, how many objects
are on file, examples, and its properties.

The attachment is checked on save: the type must exist, the compared property and every property
read must be declared on that type.

## What a step is

One thing to collect from the customer, plus how that answer interacts with the ontology. There are
three kinds of interaction, and a step can use all of them:

| Interaction | What happens | Example: the serial number step |
|---|---|---|
| **Validate** | The value is normalised for its type and checked against a pattern or a list of choices | Spaces and dashes removed, upper-cased, must be eight letters and digits |
| **Look up** | The value is matched against objects of the attached type; properties of the match become *facts* | Matched to a `RegisteredDevice`; `model` and `warranty_status` become facts |
| **Record** | A record is added to the run, naming the step and the id of the matched ontology object | `REC_001_3`: step `STEP_SERIAL`, matched `RD_PF3K9A2B` |

Facts then decide which arrows are followed.

## How the arrows are read

- A step with no incoming arrow is a **starting step**. Several starting steps can be asked in any
  order, so a workflow with no arrows at all is "ask these in any order".
- When a step is done, its arrows whose **condition is true** are followed.
- An arrow with **no condition** is the "otherwise" route: it is followed when none of that step's
  conditional arrows is true. If the step has only plain arrows, all of them are followed.
- A step can be asked once an arrow into it has been followed.
- A step that no followed arrow can reach is skipped.
- The run is complete when nothing is left to ask. It ends at the **outcome** an arrow led to (below).
- Arrows may not form a loop.

A condition may use facts from the step the arrow leaves and from any step before it. Conditions
use `==`, `!=`, `and`, `or`, `not`, `in`; text values go in quotes.

## Troubleshoot steps: fixing the problem inside a workflow

A step whose answer type is `troubleshoot` does not ask one question. It hands the conversation to
the troubleshooting engine, which works a **case** in the troubleshooting ontology (symptoms, checks,
solutions) one check step at a time, and the workflow carries on only once the case is closed.

How a troubleshoot step runs:

1. The step appears in `ask_now` with `value_type: troubleshoot` and a `how` note.
2. The agent calls `start_troubleshooting(run_id, step_id, description)` with the customer's own words.
   The workflow engine opens a case through the troubleshooting engine, links the troubleshooting
   ontology's `Device` when the workflow already found the model (for example `ThinkPad X1 Carbon Gen 11`
   → `DEV_X1C`), stores the case id on the run, and passes the known warranty facts along.
3. The agent works the case with the troubleshooting tools, exactly as the troubleshooting agent does:
   `match_symptoms`, `record_assessment`, `suggest_next_check`, one step per turn with
   `record_step_feedback`, `record_check_result`, `get_applicable_solutions`, `select_solution`,
   `escalate_case`.
4. The agent calls `submit_step` with the case id. The engine accepts it only if the case is closed:
   resolved, escalated, or with a solution selected. Otherwise it answers `troubleshooting_not_finished`.
5. The step adds three facts for the arrows after it:

| Fact | Value |
|---|---|
| `fixed` | `true` if the case was resolved, `false` otherwise |
| `symptom` | The confirmed symptom's name, if one was confirmed |
| `solution` | The selected solution's name, if one was selected |

The run records the case as the step's match, with `"ontology": "troubleshooting"`, because the case
lives in the troubleshooting ontology, not in the one the other steps look up.

The two engines stay separate. The workflow engine only opens a case and reads how it ended; the
troubleshooting engine knows nothing about workflows. The workflow workspace is given the
troubleshooting workspace when the server starts (`build_workflow_workspace(..., troubleshooting=...)`),
and the agent then gets the troubleshooting tools as well (15 tools in all). Without it, a
troubleshoot step answers `troubleshooting_unavailable`.

## How a run ends: outcomes

A contact-centre workflow ends in a disposition: what was decided and who acts next. In a workflow
this is an **outcome node**: an end node on the canvas that asks nothing.

| Kind | Meaning |
|---|---|
| `resolved` | Fixed during the conversation; nothing further |
| `escalate` | Hand over to tier 2 or a specialist |
| `work_order` | Open a work order: a depot repair, or a part to send |
| `dispatch_technician` | An on-site visit is booked |

- Arrows lead from a step into an outcome, with or without a condition, like any other arrow. No
  arrow can leave an outcome.
- An outcome is **reached** when an arrow into it is followed. When every step is done, the run ends
  at the first outcome reached, in the order the outcomes are listed. Write the conditions so only one
  can be reached.
- **Code picks the outcome, not the model.** The model is told which outcome was reached and is given
  that outcome's closing line.
- Each outcome has its own closing line. The workflow's own closing text is used only when the run
  reaches no outcome.
- The run records the outcome (`outcome: {outcome_id, name, kind}`), and the run panel and the list of
  recorded runs show it.
- Outcomes are optional. A workflow without any simply completes; Warranty Extension Enquiry is one.
- Abandoning a run is separate: it means the process could not finish.

Reaching an outcome only records it. Nothing outside the lab is created: no real work order, ticket
or dispatch.

## How it is stored

```
WORKFLOW STORE (not ontology)                         ONTOLOGY (knowledge only)

workflow                                              Customer
 ├─ steps  {ask, collects, validation, x, y,          RegisteredDevice
 │          binding: {object_type, match, …}} ───────▶ ServiceRegion
 ├─ outcomes {name, kind, closing, x, y}
 └─ arrows {source: a step, target: a step or an outcome, condition}
run
 └─ records {step, value, facts, resolved_to: id} ───▶ one object
```

| What | Where | Who writes it |
|---|---|---|
| Shipped workflows | `data/workflows/shipped_workflows.yaml` | Edited by hand |
| Drawn workflows | `data/workflows/saved_workflows.json` | The builder |
| Runs and their answers | `runs/workflow_runs.json` | The engine, during a conversation |
| Ontology | `data/ontology/support_reference.yaml` (version 0.3.0, synthetic), loaded into `runs/workflow_knowledge.duckdb` | The file; a step set to "create" adds a new customer during a run |

- A drawn workflow with the same id as a shipped one replaces it, so editing a shipped workflow
  saves your version on top.
- "Reset runs" removes the runs and restores the ontology file, together: if either cannot be done,
  neither is, so a run never points at a customer that has been removed. Workflows are reloaded from
  their files.
- The ontology holds no workflow, step, run or record. The Ontology Explorer shows it as
  "Support reference (used by workflows)".
- Locks are always taken in one order: engine, workflow store, database, builder. A reset and a
  workflow save hold the engine and store locks for their whole duration, so they cannot interleave
  with an answer being recorded.
- `x` and `y` on a step are its position on the canvas.
- **A run keeps the workflow as it was when the run started.** A copy of the definition is stored
  with the run. Editing the workflow affects runs started afterwards only, so a finished run stays
  finished and an open run carries on with the steps it began with.
- Both JSON files are written to a temporary file and then swapped in, so an interrupted write cannot
  leave half a file. A file that cannot be read is renamed to `<name>.unreadable`, an empty one is
  used, and the problem is shown in the builder.
  The same happens to a file that parses but has the wrong structure, including a run whose copy of
  the workflow is not a valid workflow.
- A change reaches memory only if it reaches the disk. If a write fails, the workflow or run is left as
  it was, and a customer created in the ontology for that answer is removed again.

The code follows the same split (`ontolab/workflow/`): `store.py` is the workflow store,
`engine.py` takes both the workflow store and the ontology store, and only its lookup reads the
ontology.

### A step as stored

```yaml
- step_id: STEP_SERIAL
  name: Serial number
  ask: What is the serial number? It is on the label underneath the laptop, after the letters S and N.
  collects: serial_number            # the fact this step produces
  value_type: code                   # text | code | email | choice
  pattern: "^[A-Z0-9]{8}$"
  hint: The serial number is eight letters and digits. Ask the customer to read it again, one character at a time.
  binding:                           # the ontology attached to this step
    object_type: RegisteredDevice
    match: exact
    property: serial_number
    on_missing: continue
    exposes: [model, warranty_status, warranty_end]
    defaults: {warranty_status: unverified}
  x: 470
  y: 40
```

## The two workflows that ship with the lab

**Service Request Intake**

Identify the customer and the laptop, understand the problem, **try to fix it on the call**, and only
if that fails collect what the repair needs. Nothing about location is asked unless the laptop is in
warranty, because only then can a technician be sent or a free repair box be shipped.

```
Customer name ─▶ Serial number ─┬─ if serial_number_found == false ─▶ Model ─▶┐
                                └─ otherwise ───────────────────────────────▶ Issue ─▶ Troubleshoot
Troubleshoot ─┬─ if fixed == true ─────────────────────────────────▶ (Resolved)
              ├─ if fixed == false and warranty_status == 'in_warranty' ─▶ City ─┬─ if service_type == 'onsite' ─▶ Visit slot ─▶┐
              │                                                                  └─ otherwise ──────────────────────────────────▶ Street address ─▶┐
              └─ otherwise ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────▶ Confirmation
Confirmation ─┬─ if service_type == 'onsite' and warranty_status == 'in_warranty' ─▶ (Dispatch technician)
              ├─ if warranty_status == 'unverified' ─────────────────────────────▶ (Escalate to tier 2)
              └─ otherwise ──────────────────────────────────────────────────────▶ (Open work order)
```

| Customer | Asked | Ends in |
|---|---|---|
| Fixed during troubleshooting | Name, Serial, (Model), Issue, Troubleshoot | Resolved |
| Not fixed; in warranty, city with on-site service | Name, Serial, Issue, Troubleshoot, City, Visit slot, Street address, Confirmation | Dispatch technician |
| Not fixed; in warranty, city with depot service, or not on file | Name, Serial, Issue, Troubleshoot, City, Street address, Confirmation | Open work order (repair box sent) |
| Not fixed; warranty expired | Name, Serial, Issue, Troubleshoot, Confirmation | Open work order (paid quote first) |
| Not fixed; serial number not on file | Name, Serial, Model, Issue, Troubleshoot, Confirmation | Escalate to tier 2 |

The outcome and the questions both depend on what the ontology returned. A serial number not on file
gives `warranty_status == 'unverified'` (the step's default), so no location is asked and the run
escalates.

| Step | Validate | Ontology attached | Facts it adds |
|---|---|---|---|
| Customer name | first and last name | `Customer`, by name; created if not on file | `account_type`, `customer_name_found` |
| Serial number | eight letters and digits | `RegisteredDevice`, by serial | `model`, `warranty_status`, `warranty_end`, `serial_number_found` |
| Model | text | none | `model` |
| Issue | text | none | `issue_summary` |
| Troubleshoot | a closed troubleshooting case | the troubleshooting ontology, through a case | `fixed`, `symptom`, `solution` |
| City | non-empty text | `ServiceRegion`, by city mentioned | `service_type` (depot if no city matches), `city_found` |
| Visit slot | morning or afternoon | none | `visit_slot` |
| Street address | text | none | `address` |
| Confirmation | must be yes | none | `confirmed` |

**Warranty Extension Enquiry**: Serial number, Email, Extension term, with no arrows, so the agent
asks them in any order. It has no outcomes and uses the workflow's closing text.

## The generic engine

`ontolab/workflow/engine.py`. It contains no workflow-specific words. It reads the workflow and the run
from the workflow store, and the ontology only when a step has ontology attached.

**Working out where a run stands** (`state`). Walk the steps in an order every arrow respects,
building up the facts:

1. A step that has been reached and has a current record is *done*; its facts are added and its
   arrows are evaluated, which reaches further steps.
2. A step that has been reached and has no record is *to do*.
3. A step not reached is *not reached yet* if a step leading to it is still unanswered, otherwise
   *skipped*.

Every *to do* step is offered to the agent. When there are none, the run is complete.

**Recording an answer** (`submit_step`):

1. Refuse if the run is closed, the step is not part of the workflow, the step is skipped, or it has
   not been reached.
2. Normalise and validate the value. A bad value is refused with the step's hint.
3. Look the value up in the attached ontology, creating an object if the step says so.
4. Add the record to the run. If this corrects an earlier answer, the earlier record is
   kept and marked superseded.
5. Recompute the state. If nothing is left to ask, mark the run completed and return the workflow's
   closing guidance.

Correcting an earlier answer is always allowed, and everything that depended on it is recomputed.

## Saving a drawing

`ontolab/workflow/builder.py`. The builder sends the whole workflow at once. Everything is checked
before anything is written:

- the workflow has a name and at least one step;
- each step has a name, a question and a fact name (lower case with underscores), unique in the workflow;
- a choice step has choices; a pattern is a valid regular expression;
- the attached ontology names a real object type and real properties of it;
- arrows join existing steps, are not doubled, do not point at their own step, and do not form a loop;
- each condition parses, and only uses facts produced up to that point.

Problems come back as a list, each tied to a step or an arrow. The two shipped workflows are held
to the same checks by a test.

## What the agent sees

Four tools, the same for every workflow (`ontolab/workflow/tools.py`), plus the troubleshooting
tools when troubleshooting is connected:

| Tool | Purpose |
|---|---|
| `get_workflow_state` | Every step with its status, the facts so far, and `ask_now`: the question or questions to ask next |
| `submit_step` | Record an answer; returns what it matched, the facts added, and what to ask next, or an error with a hint |
| `start_troubleshooting` | Open a troubleshooting case for a troubleshoot step; returns the case id |
| `abandon_workflow` | Stop a run that cannot be completed |

The agent's prompt says nothing about addresses or serial numbers. It says: ask what `ask_now`
says, submit the answer, use the hint when refused, and close with the closing guidance.

## Who decides what

| Decision | Decided by |
|---|---|
| Which workflows exist, their steps and arrows | Whoever draws them; stored in the workflow store |
| What is known (customers, devices, regions) | The ontology |
| Which steps may be asked now | Code, from the arrows and their conditions |
| Whether a value is acceptable | Code, from the step's type, pattern and choices |
| What the value matches in the ontology | Code, from the ontology attached to the step |
| When the run is complete | Code |
| Which outcome the run ends in | Code, from the arrows into the outcomes |
| How to phrase the question | The model, starting from the step's question text |
| Extracting the bare value from what the customer said | The model |
| The order, when several steps can be asked | The model |
| Whether a reply actually answers the question | The model |

## One exchange, traced

The customer says "P F 3 K 9 A 2 B" when asked for the serial number.

1. The model calls `submit_step(run_id, "STEP_SERIAL", value="PF3K9A2B", said="P F 3 K 9 A 2 B")`.
2. The engine normalises the value and checks the pattern.
3. It finds the `RegisteredDevice` whose `serial_number` is `PF3K9A2B`.
4. It adds a record to the run: step `STEP_SERIAL`, matched ontology object `RD_PF3K9A2B`.
5. Facts added: `serial_number_found = true`, `model = ThinkPad T14 Gen 4`,
   `warranty_status = in_warranty`, `warranty_end = 2027-09-30`.
6. The arrow to Model has the condition `serial_number_found == false`, which is false, so the
   plain arrow to Issue is followed. Model is skipped; Issue is the next question.
7. The model replies: "Thanks, I found a ThinkPad T14 Gen 4 with serial number P F 3 K 9 A 2 B. In a
   sentence or two, what is wrong with the laptop?"

## Limits of this design

- **A step attaches to one ontology**, the support reference one, which has three object types. The
  builder cannot create a new object type or add objects; those are edited in the YAML file.
- **Two ontologies, joined only through a troubleshoot step.** A lookup step attaches to the support
  reference ontology; a troubleshoot step works a case in the troubleshooting ontology. A lookup cannot
  match against symptoms or checks.
- **The troubleshooting result does not choose the service.** If troubleshooting selects "Depot Repair
  for Main Board" but the city has on-site service, the run still ends in Dispatch technician, because
  the arrows after Confirmation look at the region and the warranty, not at the solution's name.
- **One value per step.** The street address is one piece of text, not house number, street and postcode.
- **Lookups are simple matches.** No fuzzy or phonetic matching, which matters for names and codes
  heard over voice.
- **Steps do not call outside systems.** A lookup reads the ontology only.
- **No loops or sub-workflows.**
- **Joins are "any".** A step with several arrows into it can be asked as soon as one is followed;
  there is no way to require all of them.
- **Reaching an outcome only records it.** No work order, ticket or dispatch is created anywhere.
- **The builder has no undo**, and no zoom or pan beyond scrolling.
- **Troubleshooting itself is not a workflow.** Its checks and their order live in the troubleshooting
  engine and ontology; the workflow sees it as one step.
