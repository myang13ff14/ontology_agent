# Business workflows as data in the ontology

Written 2026-12-01. Updated the same day: workflows became graphs drawn in a builder.

## The idea

A user has a business workflow, for example: ask the address → ask the name → ask the serial
number. At each step the agent interacts with the ontology.

The workflow is not written in the prompt and not written in code. It is stored in the ontology,
beside the knowledge it uses, as a graph: step nodes joined by arrows. It is drawn in a graphical
builder, and one generic engine runs it. A new workflow needs no code.

This is the general form of what the troubleshooting agent does. Troubleshooting has its own engine
with its workflow built into code; here the workflow itself is data.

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

The types offered are the ones an answer is allowed to resolve to in the ontology's schema:
currently `Customer`, `RegisteredDevice` and `ServiceRegion`. The panel shows each type's
description, how many objects are on file, examples, and its properties.

The attachment is checked on save: the type must exist, the compared property and every property
read must be declared on that type.

## What a step is

One thing to collect from the customer, plus how that answer interacts with the ontology. There are
three kinds of interaction, and a step can use all of them:

| Interaction | What happens | Example: the serial number step |
|---|---|---|
| **Validate** | The value is normalised for its type and checked against a pattern or a list of choices | Spaces and dashes removed, upper-cased, must be eight letters and digits |
| **Look up** | The value is matched against objects of the attached type; properties of the match become *facts* | Matched to a `RegisteredDevice`; `model` and `warranty_status` become facts |
| **Record** | A `StepRecord` is written, linked to the step and to the matched object | `REC_001_3` → `STEP_SERIAL`, → `RD_PF3K9A2B` |

Facts then decide which arrows are followed.

## How the arrows are read

- A step with no incoming arrow is a **starting step**. Several starting steps can be asked in any
  order, so a workflow with no arrows at all is "ask these in any order".
- When a step is done, its arrows whose **condition is true** are followed.
- An arrow with **no condition** is the "otherwise" route: it is followed when none of that step's
  conditional arrows is true. If the step has only plain arrows, all of them are followed.
- A step can be asked once an arrow into it has been followed.
- A step that no followed arrow can reach is skipped.
- The run is complete when nothing is left to ask.
- Arrows may not form a loop.

A condition may use facts from the step the arrow leaves and from any step before it. Conditions
use `==`, `!=`, `and`, `or`, `not`, `in`; text values go in quotes.

## The model in the ontology

```
Workflow ─ HAS_STEP {x, y} ─▶ WorkflowStep ─ NEXT {condition} ─▶ WorkflowStep
WorkflowRun ─ RUN_OF ─▶ Workflow
WorkflowRun ─ HAS_RECORD ─▶ StepRecord ─ RECORD_OF ─▶ WorkflowStep
                            StepRecord ─ RESOLVED_TO ─▶ Customer | RegisteredDevice | ServiceRegion
```

| Layer | Object types | Who writes it |
|---|---|---|
| Process | `Workflow`, `WorkflowStep` | The builder, or the ontology file |
| Reference | `Customer`, `RegisteredDevice`, `ServiceRegion` | The ontology file; new customers are added during runs |
| Run | `WorkflowRun`, `StepRecord` | The engine, during a conversation |

`x` and `y` on `HAS_STEP` are the node's position on the canvas. A step belongs to one workflow.

### Where workflows are kept

- `data/ontology/workflow_intake.yaml` (version 0.2.0, synthetic) holds the reference objects and
  the two workflows that ship with the lab.
- Workflows saved in the builder are written into the ontology database and also to
  `data/workflows/saved_workflows.json`. The workspace reloads the YAML file on reset and when it
  changes; the JSON file is re-applied on top each time, so drawn workflows survive.
- Editing a shipped workflow in the builder saves your version on top of the file's.

### A step as stored

```yaml
- id: STEP_SERIAL
  type: WorkflowStep
  name: Serial number
  properties:
    ask: What is the serial number? It is on the label underneath the laptop, after the letters S and N.
    collects: serial_number            # the fact this step produces
    value_type: code                   # text | code | email | choice
    pattern: "^[A-Z0-9]{8}$"
    hint: The serial number is eight letters and digits. Ask the customer to read it again, one character at a time.
    lookup:                            # the ontology attached to this step
      object_type: RegisteredDevice
      match: exact
      property: serial_number
      on_missing: continue
      exposes: [model, warranty_status, warranty_end]
      defaults: {warranty_status: unverified}
```

## The two workflows that ship with the lab

**Service Request Intake**

```
Address ─▶ Customer name ─▶ Serial number ─┬─ if serial_number_found == false ─▶ Model ─▶┐
                                           └─ otherwise ───────────────────────────────▶ Issue
Issue ─┬─ if service_type == 'onsite' and warranty_status == 'in_warranty' ─▶ Visit slot ─▶┐
       └─ otherwise ─────────────────────────────────────────────────────────────────────▶ Confirmation
```

| Step | Validate | Ontology attached | Facts it adds |
|---|---|---|---|
| Address | non-empty text | `ServiceRegion`, by city mentioned | `service_type` (depot if no city matches) |
| Customer name | first and last name | `Customer`, by name; created if not on file | `account_type`, `customer_name_found` |
| Serial number | eight letters and digits | `RegisteredDevice`, by serial | `model`, `warranty_status`, `warranty_end`, `serial_number_found` |
| Model | text | none | `model` |
| Issue | text | none | `issue_summary` |
| Visit slot | morning or afternoon | none | `visit_slot` |
| Confirmation | must be yes | none | `confirmed` |

**Warranty Extension Enquiry**: Serial number, Email, Extension term, with no arrows, so the agent
asks them in any order.

## The generic engine

`ontolab/workflow/engine.py`. It contains no workflow-specific words.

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
4. Write the `StepRecord` and its links. If this corrects an earlier answer, the earlier record is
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
- the attached ontology names a real, attachable object type and real properties of it;
- arrows join existing steps, are not doubled, do not point at their own step, and do not form a loop;
- each condition parses, and only uses facts produced up to that point.

Problems come back as a list, each tied to a step or an arrow. The two shipped workflows are held
to the same checks by a test.

## What the agent sees

Three tools, the same for every workflow (`ontolab/workflow/tools.py`):

| Tool | Purpose |
|---|---|
| `get_workflow_state` | Every step with its status, the facts so far, and `ask_now`: the question or questions to ask next |
| `submit_step` | Record an answer; returns what it matched, the facts added, and what to ask next, or an error with a hint |
| `abandon_workflow` | Stop a run that cannot be completed |

The agent's prompt says nothing about addresses or serial numbers. It says: ask what `ask_now`
says, submit the answer, use the hint when refused, and close with the closing guidance.

## Who decides what

| Decision | Decided by |
|---|---|
| Which workflows exist, their steps and arrows | Whoever draws them; stored in the ontology |
| Which steps may be asked now | Code, from the arrows and their conditions |
| Whether a value is acceptable | Code, from the step's type, pattern and choices |
| What the value matches in the ontology | Code, from the ontology attached to the step |
| When the run is complete | Code |
| How to phrase the question | The model, starting from the step's question text |
| Extracting the bare value from what the customer said | The model |
| The order, when several steps can be asked | The model |
| Whether a reply actually answers the question | The model |

## One exchange, traced

The customer says "P F 3 K 9 A 2 B" when asked for the serial number.

1. The model calls `submit_step(run_id, "STEP_SERIAL", value="PF3K9A2B", said="P F 3 K 9 A 2 B")`.
2. The engine normalises the value and checks the pattern.
3. It finds the `RegisteredDevice` whose `serial_number` is `PF3K9A2B`.
4. It writes a `StepRecord` with links `RECORD_OF → STEP_SERIAL` and `RESOLVED_TO → RD_PF3K9A2B`.
5. Facts added: `serial_number_found = true`, `model = ThinkPad T14 Gen 4`,
   `warranty_status = in_warranty`, `warranty_end = 2027-09-30`.
6. The arrow to Model has the condition `serial_number_found == false`, which is false, so the
   plain arrow to Issue is followed. Model is skipped; Issue is the next question.
7. The model replies: "Thanks, I found a ThinkPad T14 Gen 4 with serial number P F 3 K 9 A 2 B. In a
   sentence or two, what is wrong with the laptop?"

## Limits of this design

- **Only three object types can be attached**, the reference types in the workflow ontology. The
  builder cannot create a new object type or add reference objects; those are edited in the YAML file.
- **The workflow ontology is separate from the troubleshooting ontology.** A step cannot yet be
  attached to a symptom or a check.
- **One value per step.** An address is one piece of text, not street, city and postcode.
- **Lookups are simple matches.** No fuzzy or phonetic matching, which matters for names and codes
  heard over voice.
- **Steps do not call outside systems.** A lookup reads the ontology only.
- **No loops or sub-workflows.**
- **Joins are "any".** A step with several arrows into it can be asked as soon as one is followed;
  there is no way to require all of them.
- **Completing a run only marks it completed.** Nothing downstream is created or triggered.
- **The builder has no undo**, and no zoom or pan beyond scrolling.
- **Troubleshooting is not expressed this way yet.**
