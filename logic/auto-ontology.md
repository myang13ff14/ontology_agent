# Auto Ontology: generating an ontology from transcripts

*Written 2026-12-09.*

The **Auto Ontology** tab takes uploaded customer-service transcripts and generates an ontology from them. The result
appears in the Ontology Explorer as **Auto-generated (from transcripts)**. The method follows NVIDIA auto-ontology,
whose code is analysed in [nvidia-auto-ontology-analysis.md](nvidia-auto-ontology-analysis.md). The code lives in its
own package, [ontolab/auto_ontology/](../ontolab/auto_ontology/), with its own API
([ontolab/api/auto_ontology.py](../ontolab/api/auto_ontology.py)) and page
([web/js/auto_ontology.js](../web/js/auto_ontology.js)).

## The idea

NVIDIA generates a semantic layer from **relational tables**: it profiles columns, names the concept (Term) behind
them, copies synonyms, and finds links between columns that it then checks against the data. Transcripts are not
tables, so the work is done in two halves:

```mermaid
flowchart LR
    A[Uploaded transcripts] --> B["Stage 1: extraction<br/>(one model call per call)"]
    B --> C["Tables: kb_case, kb_step<br/>every row with a verbatim quote"]
    C --> D["Stages 2-7: NVIDIA's method<br/>profile, terms, concepts, relations, links, rules"]
    D --> E[Ontology in its own DuckDB]
    E --> F[Ontology Explorer: 'generated']
```

The first half (extraction) is ours. The second half imitates NVIDIA stage by stage.

## Stages, and what each imitates

| # | File | What happens | Model? | Imitates (NVIDIA) |
|---|---|---|---|---|
| 0 | `sources.py` | Upload is parsed into numbered turns and stored verbatim (`src_transcript`, `src_turn`). | no | `conversations/ingest.py` |
| 1 | `extract.py` | One call per transcript (6 in parallel). The transcript is sent as `<turn n=…>` blocks with an injection guard. The model returns the product, request, resolution, what was never established, and a list of steps; each step must quote the transcript. **The quote is checked in code**: a quote cited against the wrong turn is moved to the right one, and a step with no quote that can be found is dropped into `kb_rejected`. A product not named in the transcript is dropped too. | yes | `conversations/semantic/extract.py:extract_graph`, `_cited_turns` |
| 2 | `generate.py:profile` | Per column: count, distinct values, null share, the most common values. | no (SQL) | `visit_enter.calculate_columns_profiling` |
| 3 | `generate.py:name_terms` | One call: a one-sentence description of each column and the object type (Term) its values are, e.g. `symptom → KeyboardSymptom`. Names are cleaned to PascalCase and made unique; a column the model fails on keeps its own name, flagged `fallback`. | yes | `deterministic.fill_missing_column_descriptions`, `term_extractor.extract_term` / `_sanitize_result` / `_fallback_result` |
| 4 | `generate.py:group_concepts` | One call per column: the distinct wordings, numbered, are grouped into concepts. The model may use only the numbers it was given; every number ends up in exactly one concept, and any it leaves out becomes its own concept (`fallback`). **Synonyms are the other wordings in the group**, copied from the transcripts, never invented. | yes | `consolidate.plan_merges`, `term_extractor._extract_synonyms` |
| 5 | `generate.py:name_relationships` | Candidate pairs are columns that occur in the same row (or the same call). One call names each pair's relationship type from sample rows, or rejects it (null, with a reason in the log). | yes | `semantic_fk`: shortlist → `_llm_pick_hit` (null allowed) |
| 6 | `generate.py:_edges` | Every row becomes links between concepts, aggregated: support (calls), the transcripts, up to 3 quotes, how many rows were observed vs inferred. **Extension:** symptom → action links also record the conditions they were seen under and the outcomes that followed; action → outcome links record the symptom and condition. | no | the evidence columns of `column__semantic_fk`, plus a condition field NVIDIA lacks |
| 7 | `generate.py:_rule_candidates`, `judge_conflicts` | (symptom, condition, action) → outcomes, counted: `consistent`, `single_observation` or `conflicting`. Where the outcomes are worded differently, one call judges whether they really differ (closed answer: same / different, with a reason kept in the note). | one call | `conversations/semantic/relate.relate_nodes` (closed set of verdicts) |

The finished ontology is validated, version-stamped with the run id (`AO-…`), and loaded in one transaction, so
the previous ontology stays loaded if a generation fails. It is also written as a definition file,
`runs/auto_ontology/generated_ontology.yaml`, in the same format as `data/ontology/*.yaml`.

## What was predefined, and what was generated

The spec asks that nothing be called "discovered" if it was decided in advance. The split is stored with every run
(`ao_run.provenance`) and shown on the page.

**Predefined, by the extraction schema:**

- the two tables and their columns: `kb_case` (product, customer_request, resolution, resolution_kind,
  missing_information) and `kb_step` (symptom, hypothesis, condition, action, outcome, basis);
- which columns become concepts, and which column pairs may hold a relationship;
- the fixed values of `basis` and `resolution_kind`.

**Generated, from the data:** object type names and descriptions; column descriptions; which wordings are the same
concept, with names, descriptions and synonyms; relationship type names, and whether a pair is a relationship at all;
every link with its support, conditions, outcomes and evidence; the candidate rules and their status.

In plain terms: the *shape* (symptom, condition, action, outcome) is ours; the *content* (which symptoms exist, what
they are called, which actions follow which conditions) comes from the transcripts.

## Things kept honest

- **Evidence or nothing.** Every step and every link carries the transcript id, turn number and a quote that was
  found in that turn.
- **Observed vs inferred.** The extractor marks each step; links count both.
- **Unknown stays unknown.** Missing values are null. `missing_information` lists what the call never established.
- **History is not policy.** Every link and candidate rule is `validation_status: unvalidated`, and every candidate
  rule's note says it describes what agents did, not approved practice. Agent decisions (`resolution_kind:
  agent_decision`) are kept apart from fixes the customer confirmed (`fixed_during_call`).
- **Failures are visible.** A failed model call leaves a `fallback` marker, never a silent gap.

## Example: one generated link

From the 16 sample calls, `keys repeat by themselves` → `HAS_TROUBLESHOOTING_ACTION` → `check external keyboard works`:

```json
{"support": 2, "transcripts": ["KB-0001", "KB-0016"], "basis": {"observed": 2},
 "conditions": {"power reset did not help": 2}, "outcomes": {"external keyboard works": 2},
 "evidence": [{"transcript_id": "KB-0001", "turn": 8, "quote": "Does an external USB keyboard type normally?"}, …],
 "validation_status": "unvalidated"}
```

And the candidate rule that shows why conditions matter: `keyboard backlight doesn't turn on` + `press fn and space`
worked in KB-0002 and did nothing in KB-0012, where the laptop had no backlit keyboard. It is marked `conflicting`,
which points at the condition that was missing.

## Uploading

The upload formats are:

| Format | Shape |
|---|---|
| `.jsonl` / `.json` | `{"transcript_id", "turns": [{"speaker", "text"}]}` or `{"transcript_id", "text": "Agent: …\nCustomer: …"}` |
| `.csv` | `transcript_id, speaker, text`, one row per turn |
| `.txt` / `.md` | `Speaker: text` lines; `### <id>` starts the next call |

A transcript with an id that already exists replaces the old one. The sample, 16 synthetic keyboard-failure calls in
`data/auto_ontology/samples/keyboard_transcripts.jsonl`, is illustrative and is not Lenovo data.

## Where things are stored

Everything is in `runs/auto_ontology.duckdb`, which is git-ignored. Its tables can be browsed under Explorer →
Database tables:

| Table group | Holds |
|---|---|
| `src_*` | the uploads |
| `kb_case`, `kb_step`, `kb_rejected` | extraction |
| `kb_profile`, `kb_concept`, `kb_rule_candidate` | generation |
| `kg_*`, `ontology_*` | the ontology itself |
| `ao_run` | every run's log, token count and provenance |

`AUTO_ONTOLOGY_MODEL` and `AUTO_ONTOLOGY_REASONING` override the model (default `LLM_MODEL`) and the reasoning effort
(default `low`).

## Measured on the sample (gpt-5.5, 2026-12-09)

| | |
|---|---|
| Calls in | 16 |
| Time | about 65 seconds |
| Model calls | 26 |
| Tokens | 24,028 in / 10,194 out |
| Steps extracted | 35, none dropped for lack of evidence |
| Generated | 7 object types, 6 relationship types, 120 concepts, 121 links |
| Candidate rules | 31: 1 conflicting, 3 consistent, 27 single observation |

Most candidates are single observations: 16 calls are too few for anything to repeat. Repeated runs differ a little,
because the model words things differently each time.

## Limits, and what is not built yet

- **Spec phases 4 and 5 are not built yet.** There is no agent answering from this ontology, no evaluation against
  raw-transcript RAG (baseline A) or the bare tables (baseline B), and no source/evaluation split.
- **Every run starts from scratch.** NVIDIA's compile keeps human edits and only processes new tables. Here, every
  run re-extracts every transcript and replaces the result.
- **Grouping is one call per column**, in batches of 150 wordings, with no merging across batches. At scale this needs
  NVIDIA's embedding shortlist before the model call.
- **Nothing can be certified.** There is no "an expert approved this" flag; everything stays `unvalidated`.
- **Conditions are only on links.** They are stored as properties, not as rule objects an agent can reason over.
