# The Workflow tab

Written 2026-12-01. Updated 2026-12-02 (troubleshoot steps added later that day): a workflow is no longer stored in the ontology. The workflow is the
business process and has its own store; the ontology is the knowledge a step attaches to.

This is a guide to the tab itself: what is on screen, what each control does, and what happens
behind it. For the model underneath (how a workflow is stored and how the engine reads the arrows),
see [workflow-as-data.md](workflow-as-data.md).

Open it at `http://localhost:8600/#workflow`. It is the second tab.

## What the tab is for

A business workflow is a set of steps the agent takes a customer through, such as ask the name →
ask the serial number → ask what is wrong. In this tab you **draw** such a workflow, attach ontology to
its steps, and then **run** it by talking to the agent as the customer.

The tab has two modes, switched with the control under the title:

| Mode | What you do there |
|---|---|
| **Run a workflow** | Play the customer. The agent leads you through a workflow while the run fills in beside the conversation |
| **Build a workflow** | Draw or edit a workflow on a canvas |

Everything shown is synthetic: the customers, serial numbers and service regions are invented.

---

## Build a workflow

### The screen

```
┌ toolbar ────────────────────────────────────────────────────────────────┐
│ Workflow ▾  Add step  Add outcome  Tidy up  Save  Run it  Delete  status │
├ canvas ─────────────────────────────────────┬ side panel ────────────────┤
│                                             │                            │
│   ┌────────┐      ┌────────┐     ╭╌╌╌╌╌╌╌╮  │  Workflow / Step /         │
│   │ Step   │●────▶│ Step   │●───▶┆Outcome┆  │  Outcome / Arrow settings  │
│   └────────┘      └────────┘     ╰╌╌╌╌╌╌╌╯  │  for whatever is selected  │
│                                             │                            │
└─────────────────────────────────────────────┴────────────────────────────┘
```

### The toolbar

| Control | What it does |
|---|---|
| **Workflow** dropdown | Opens an existing workflow for editing, or "＋ New workflow" for an empty canvas |
| **Add step** | Places a new step to the right of the last one and selects it |
| **Add outcome** | Places a new outcome (an end node) at the right, below any other outcome there, and selects it |
| **Tidy up** | Rearranges the steps in rows, top to bottom, by how far each is from a starting step |
| **Save** | Checks the drawing and, if nothing is wrong, saves it in the workflow store |
| **Run it** | Switches to Run mode with this workflow chosen. Shown only when there are no unsaved changes |
| **Delete workflow** | Removes a workflow you drew. Not shown for the two that ship with the lab |
| Status text | "Unsaved changes", "Saved" or "Not saved yet" |

Switching to another workflow discards unsaved changes on the current one without asking.

### A step node

```
┌──────────────────────────┐
│ Serial number   [start]  │   name; "start" if no arrow points into it
│ collects serial_number   │   the fact this step produces
│ ◆ RegisteredDevice       │   the ontology attached, or "◇ no ontology attached"
└──────────────────────────●   the blue dot is the connection handle
```

A red outline means the last Save found a problem with that step.

### Working on the canvas

| To do this | Do this |
|---|---|
| Select a step | Click it |
| Move a step | Drag it. Arrows follow as you drag |
| Connect two steps | Press on the blue dot of the first step, drag onto the second, release |
| Select an arrow | Click it |
| Delete a step or arrow | Select it and press Delete or Backspace, or use the red button in the side panel. Deleting a step removes its arrows |
| Deselect | Click empty canvas |

An arrow leaves the side of a step that faces its target (right, bottom, top or left), so the
layout can run across or down. Dragging a second connection between the same two steps selects the
existing arrow instead of adding another.

### The side panel

What it shows depends on what is selected.

**Nothing selected: the workflow**

| Field | Used for |
|---|---|
| Name | Shown in the dropdowns and on the run |
| What it is for | A description |
| What the agent says first | Given to the agent as the opening before the first question |
| How the agent closes | Guidance given to the agent once every step is done. It can refer to facts, for example "if warranty_status is expired, say a paid quote will be sent" |

**A step selected**

| Field | Meaning |
|---|---|
| Name | The node's title |
| Question to ask the customer | The agent starts from this wording |
| Fact name (collects) | The name the answer is stored under, in lower case with underscores, for example `serial_number`. Conditions on arrows refer to it |
| Answer type | `text`; `code` (letters and digits only, upper-cased); `email` (lower-cased); `choice` (one of a list) |
| Choices | Only for `choice`: comma separated |
| *Checks on the answer* (collapsed) | A pattern the answer must match; what to say when it is not accepted; and "only done when the answer is exactly", used for confirmations that must be "yes" |
| **Ontology attached to this step** | See below |
| Facts this step produces | A read-only list, updated as you edit |

**The ontology box on a step**

This is where a step is registered against the ontology.

| Setting | Meaning |
|---|---|
| Look the answer up in | An object type, or "Nothing: only record the answer". The list shows how many objects of each type are on file |
| Match by | `exact`: a property equals the answer. `name`: the object's name or a synonym equals it. `mention`: the name appears somewhere inside the answer, useful for finding a city in an address |
| Property to compare | Only for `exact` |
| If nothing matches | `continue`: carry on. `create`: add a new object of that type. `reject`: refuse the answer so the agent asks again |
| Read these properties into facts | Click the properties of the matched object you want available to later conditions |
| Facts to use when nothing matches | Fallbacks, written `name=value, name=value` |

Whenever a type is attached, the step also produces a fact named `<fact name>_found`, true or false.

The types offered today are `Customer`, `RegisteredDevice` and `ServiceRegion`.

**An arrow selected**

| Field | Meaning |
|---|---|
| Follow this arrow only if | A condition. Leave empty for "always", or "otherwise" when the step also has conditional arrows |
| Facts known at this point | The facts you can use in the condition: those produced by the step the arrow leaves and every step before it |

Conditions use `==`, `!=`, `and`, `or`, `not`, `in`. Text values go in quotes:
`service_type == 'onsite' and warranty_status == 'in_warranty'`.

On the canvas a conditional arrow is labelled "if …", and a plain arrow beside it is labelled
"otherwise".

### How the arrows decide the flow

- A step with no arrow into it is a starting step. Several starting steps are asked in any order.
- When a step is answered, its arrows whose condition is true are followed.
- A plain arrow is followed when none of that step's conditional arrows is true.
- A step no followed arrow reaches is skipped.
- The run ends when nothing is left to ask, at the outcome an arrow led to.

### Outcomes: where a run ends

An outcome node is drawn with a dashed, rounded border, an icon and its kind:
✓ Resolved, ↑ Escalate, ▤ Open work order, ⚑ Dispatch technician. It asks nothing and has no dot,
because no arrow can leave it. Drag from a step's dot onto an outcome to lead into it.

Clicking an outcome shows:

| Field | Meaning |
|---|---|
| Name | Shown on the canvas and in the run panel, for example "Escalate to tier 2" |
| Kind | Resolved, Escalate, Open work order, or Dispatch technician |
| What the agent tells the customer when the run ends here | The closing line for this outcome |
| Reached from | Each arrow into it, with its condition or "(otherwise)" |

Saving checks that each outcome has a name and a known kind, that an arrow leads to it, and that
no arrow leaves it. The arrows decide the outcome; the agent does not choose it. An arrow's label
into an outcome sits just above the outcome, shortened; hover over it for the full condition.

The shipped intake workflow ends at one of three outcomes after Confirmation: Dispatch technician
(on-site region and in warranty), Escalate to tier 2 (serial number not on file), or Open work order
(otherwise).

### Saving

Save checks the whole drawing first. If anything is wrong, nothing is written and a red box lists
every problem. Clicking a problem selects the step or arrow it concerns.

| Checked | Example message |
|---|---|
| The workflow has a name and at least one step | "Add at least one step." |
| Each step has a name, a question and a valid, unique fact name | "'collects' must be a fact name in lower case with underscores" |
| A choice step has choices | "a choice step needs its choices." |
| A pattern is a valid regular expression | |
| The attached ontology exists | "RegisteredDevice has no property 'shoe_size' to read." |
| Arrows are sound | "The arrows form a loop." |
| Conditions only use available facts | "…uses colour, which no step up to that point produces. Available there: …" |

When it saves, the green note reads `Saved "<name>". It can be run now.`

Where a saved workflow goes:

Into `data/workflows/saved_workflows.json`: the steps with their canvas positions and attached
ontology, and the arrows with their conditions. Nothing is written to the ontology. The ontology is
only read, to check that the object type and properties a step attaches to exist.

Editing one of the two shipped workflows saves your version on top of the file's version.

### Walk-through: build a three-step workflow

1. Workflow dropdown → "＋ New workflow". Click empty canvas and name it "Return Request".
2. **Add step.** Name "Serial", question "What is the serial number?", fact name `serial_number`,
   answer type `code`.
3. In the ontology box choose `RegisteredDevice`, match `exact`, property `serial_number`, and click
   `warranty_status` under "Read these properties into facts".
4. **Add step.** Name "Reason", question "Why are you returning it?", fact name `reason`.
5. **Add step.** Name "Refund", question "Card or store credit?", fact name `refund_method`, answer
   type `choice`, choices `card, store_credit`.
6. Drag from the dot on Serial onto Reason, then from the dot on Reason onto Refund.
7. Click the second arrow and type `warranty_status == 'in_warranty'`.
8. **Save**, then **Run it**.

Result: a customer whose device is in warranty is asked all three questions; one whose warranty has
expired is asked two, and the run ends after the reason.

---

## Run a workflow

### Starting

| Control | Meaning |
|---|---|
| Workflow | Which workflow to run |
| Agent loop run by | The built-in runtime or the OpenAI Agents SDK |
| The summary line | The workflow's steps, how many arrows it has and how many carry a condition, with a link to open it in the builder |
| Example openings | Click one to send it |

Type as the customer and press Enter. The first message starts a run. Both choices are fixed for
that conversation; "New run" starts another.

### The conversation (left)

Your messages and the agent's replies. Under each reply, "What the agent did" expands to show its
tool calls with arguments, results and timing. A ✗ beside a tool name means the call was refused,
for example because an answer failed its pattern.

### The run panel (right)

| Part | What it shows |
|---|---|
| Header | Run id, workflow name, and status: in progress, completed or abandoned |
| **Steps** table | Every step in flow order, with its status, the answer recorded, and what it matched in the ontology |
| **Facts** table | Every fact collected so far, including those read from matched objects |
| Corrected answers | Appears if the customer changed an earlier answer. The earlier record is kept |
| Ended in | When the run is complete and reached an outcome: its name and kind |
| **Outcomes** table | Each outcome with its status (still possible, reached, not reached) and the arrows into it |
| Closing guidance | Appears when the run is complete: the closing line the agent was given, from the outcome reached |

Step statuses:

| Status | Meaning |
|---|---|
| asking now | The agent may ask this next |
| done | Answered and accepted |
| not reached yet | A step leading to it has not been answered |
| skipped | No arrow leads to it given the answers so far |

A step reached through a conditional arrow shows the condition under its name, for example
"after Serial number if serial_number_found == false".

### Recorded runs and Reset

"Recorded runs" lists every run. Click one to read it; "Back to the live run" returns.

**Reset runs** removes all runs, and restores the ontology file, which removes any customers the
runs added to the ontology.
Workflows you drew are kept.

### What to try on the shipped intake workflow

| Say this | What it shows |
|---|---|
| A first name only | Refused; the agent asks for the full name |
| `Dana Whitfield` or `Luis Ortega` | Matched to a customer on file. Any other full name is added as a new customer |
| Serial `PF3K9A2B` or `YX9004LK` | A registered device in warranty; the model question is skipped, and after the issue the agent asks which city the laptop is in |
| Serial `MP1X77QZ` or `LG5R2210` | A registered device whose warranty has expired; no location is asked at all |
| Any other eight letters and digits | Not on file; the agent asks for the model, and no location is asked |
| City Austin, Seattle or Chicago (in warranty) | On-site service: a visit slot is offered, then the street address |
| City Denver or Miami, or any other city (in warranty) | Depot service: no visit; the street address is asked for the repair box |
| Fewer than eight characters | Refused; the agent asks you to read it again |
| "No" at the confirmation | Not accepted; correct the detail and confirm again |
| "I can't turn on the laptop" as the issue | The agent opens a troubleshooting case and leads you through the power checks one step at a time |
| Say a step worked ("it turns on now") | The case is resolved and the run ends in **Resolved**; nothing about location is asked |
| Serial `12345678` (X1 Carbon, in warranty) and city Cary | Not fixed after troubleshooting: Cary has on-site service, so a visit slot and the street address follow |
| `PF3K9A2B` + Austin, then confirm | Ends in **Dispatch technician** |
| `PF3K9A2B` + Denver, or serial `MP1X77QZ`, then confirm | Ends in **Open work order** |
| An unknown serial such as `ZZ000000`, then confirm | Ends in **Escalate to tier 2** |

---

## What happens behind each action

| Action in the tab | Request | What the backend does |
|---|---|---|
| Open Build mode | `GET /workflow/workflows`, `GET /workflow/builder/catalog` | Lists workflows; lists attachable object types with their properties |
| Choose a workflow to edit | `GET /workflow/definitions/{id}` | Returns steps, positions, attached ontology and arrows |
| Save | `POST /workflow/definitions/check`, then `POST /workflow/definitions` | Validates against the ontology; writes the workflow to the saved-workflows file |
| Delete workflow | `DELETE /workflow/definitions/{id}` | Refused for shipped workflows and for workflows that have runs |
| Send a message | `POST /workflow/chat` | Starts a run on the first message; runs the agent; returns the reply, the trace and the run state |
| Click a recorded run | `GET /workflow/runs/{id}` | Returns that run's state |
| Reset runs | `POST /workflow/reset` | Removes the runs, restores the ontology file, reloads the workflows |

During a run the agent has three tools, whatever the workflow: `get_workflow_state`, `submit_step`
and `abandon_workflow`. It learns the questions from the first and records answers with the second.

## Files

| File | Role |
|---|---|
| `web/js/workflow.js` | The tab: mode switch and Run mode |
| `web/js/workflow_builder.js` | Build mode: canvas, side panel, saving |
| `ontolab/api/workflow.py` | The endpoints above |
| `ontolab/workflow/engine.py` | Runs any workflow: state, validation, lookup, recording |
| `ontolab/workflow/builder.py` | Checks and saves a drawing |
| `ontolab/workflow/tools.py`, `workspace.py` | The agent's three tools and its prompt |
| `ontolab/workflow/store.py` | The workflow store: definitions and runs, kept apart from the ontology |
| `data/workflows/shipped_workflows.yaml` | The two workflows that ship with the lab |
| `data/ontology/support_reference.yaml` | The ontology the steps attach to: customers, registered devices, service regions |
| `runs/workflow_runs.json` | The recorded runs |
| `data/workflows/saved_workflows.json` | Workflows drawn in the builder; created on first save |

## Things to know

- **No undo.** A deleted step is gone unless you reload the workflow without saving.
- **Unsaved changes are not guarded.** Switching workflow, leaving the tab's Build mode after a
  page reload, or closing the page loses them.
- **Deleting needs no runs.** A workflow with recorded runs cannot be deleted until "Reset runs".
- **Editing a workflow that has runs** is allowed. A run follows the workflow as
  it was when the run started, so earlier runs are not changed by the edit; only new runs use it.
- **Any object type in the ontology can be attached**; today that is three. New object types and
  objects are added in the ontology file, not in the tab.
- **The canvas scrolls but does not zoom.**
- **A step with several arrows into it** can be asked as soon as any one of them is followed.
