# NVIDIA auto-ontology: what the code actually does

*Written 2026-12-09, from reading github.com/NVIDIA/auto-ontology at commit `7070611` (shallow clone; nothing was
installed or run). Paths are relative to that repository; "L" is a line number at that commit.*

This is the Phase 1 analysis behind [auto-ontology.md](auto-ontology.md), which describes the lab's imitation. Every
claim below was checked in the code, not taken from the README.

## Two builders, not one

The repository holds two separate ontology builders:

| Builder | Where | Input | Used by |
|---|---|---|---|
| SQL semantic layer | `auto_ontology/semantic/` | relational database catalog | the product: Text-to-SQL agent, MCP server |
| Conversation knowledge graph | `auto_ontology/conversations/semantic/` (`pipeline.py:populate_conversation_graph` L160) | chat transcripts | only tests and an example; nothing schedules it |

The conversation builder is closer to our use case, but it is tuned to the BEAM chat-memory benchmark and builds
**one graph per conversation**: nothing aggregates knowledge across many transcripts. The SQL builder is the one that
turns many rows into shared concepts. The lab therefore takes the SQL builder's method and applies it to tables
extracted from transcripts, borrowing the conversation builder's evidence checks.

## How every model call works

All model calls go through `utils/llm_invoke.py:invoke_with_structured_output` (LangChain `with_structured_output`,
L455), at temperature 0, with Pydantic models that forbid extra fields. The code then checks the answer against what
the model was given:

- the model may only choose from ids or columns it was shown, and may answer null;
- unknown or duplicate ids are dropped (`term_extractor._sanitize_result` L166);
- when a call fails, a placeholder is stored with `generation_status='fallback'` (`_fallback_result` L129), so a
  failure is visible rather than silent.

## SQL pipeline, in order

Entry point: `semantic/compile.py:run_semantic_compilation` (L62). Model concurrency is capped at 6.

| # | Stage | Kind | Code |
|---|---|---|---|
| 0 | Catalog ingest: tables, columns, declared keys, joins, query history; embedded into `data_objects_layer` | SQL + embeddings | `catalog/ingest.py:ingest_catalog` L34, `utils/catalog_embed_sync.py` L193 |
| 1 | Pick the tables that have no Term yet, so user edits survive a re-run | deterministic | `pipeline.py:compile_semantic_layer` L175 |
| 2a | Profile each column: 1,000-row sample, distinct ratio, top-5 values, all values when ≤25 distinct | SQL | `visit_enter.calculate_columns_profiling` L722 |
| 2b | Foreign keys, primary keys, junction tables | LLM | `fk_suggester.suggest_potential_foreign_keys` L123 |
| 2c | One-sentence column descriptions, batches of 15: "Use the column name, data type, and sample values as evidence … no speculation" | LLM | `deterministic.fill_missing_column_descriptions` L229 |
| 2e | Terms: one call per table names the Term, describes it and assigns every column to it; a second call extracts synonyms | 2 LLM calls | `term_extractor.extract_term` L252 |
| 2g | Embed the Term and its attributes | embeddings | `embed.SemanticEmbedder.embed_term` L49 |
| 3a–g | Across tables: term families, extension tables, **semantic foreign keys**, join defaults, unmatched keys, SQL attributes from query history, bridge tables | mixed | `compile.py` L136-219 |
| 3h | Late attribute descriptions, written once the links are known | LLM | `attribute_descriptions.describe_column_attributes` L60 |

### How concepts, synonyms and relationships are found

- **Terms.** The system prompt (`term_extractor._SYSTEM` L53-71) says "Strongly prefer ONE Term per table … Assign
  EVERY candidate column to exactly one Term … Do not propose IS_A, PART_OF, or ROLE relationships."
- **Synonyms are copied, never inferred.** `_extract_synonyms` (L235, prompt L86-98) reads only the table's own
  description and keeps names "explicitly written … Do NOT infer, guess." A table with no description gets none.
- **Relationships are only column-level links** (`semantic_fk.py`):
  1. a vector shortlist of candidate target columns (`_vector_hits` L815);
  2. the model picks one candidate or none (`_llm_pick_hit` L1677: "Do NOT guess");
  3. the data must agree: ≥90% of values contained (`_confirm_by_values` L867), better than chance (`_beats_chance`
     L1311), and the join must return rows (`_join_returns_rows` L1055).

  Each link stores `method`, `containment`, `vector_distance`, `join_verified` and `rationale`.

## What is stored

Postgres, through SQLAlchemy Core (`dal/schema.py`): `term` (with `synonyms TEXT[]`, certification flags,
`generation_status`), `column_attribute`, `column__has_attribute`, `column__semantic_fk` (the link evidence),
`sql_attribute`, `term_family`. "Related terms" are derived through tables and links; there are no Term-to-Term verbs.

Vectors are kept in pgvector (HNSW, cosine over `halfvec(2048)`) in several collections (`vdb/__init__.py`). The
embedded text is built by `embed._build_rows` (L217), and synonyms appear in the attribute rows, not the Term row.

## How an agent uses it

The ReAct `retrieve` tool (`retrieval/text_to_sql/react/catalog.py:retrieve` L960) runs a meaning search and a name
search, then expands one step (Term → tables, attribute → column, foreign keys, join path) and renders the result as
text, with no model call inside. The MCP server (`mcp/auto_ontology_mcp/tools.py`, `CURATED` L60-137) exposes an
allow-list of read tools (`search_terms`, `get_term`, …).

## Business rules and conditions: not supported

Checked, not assumed:

- `DomainSummary.business_rules` (`semantic/domain.py` L25) is declared but never read, and nothing writes the file it
  is loaded from.
- The `rule` table (`dal/rules.py`) holds tagging rules (a saved search plus tags), not domain logic.
- Semantic foreign-key links have no condition field (`schema.py` L1103-1152).
- In the conversation graph, edges are open verbs plus five closed relations (`supersedes`, `contradicts`,
  `precedes`, `refines`, `unrelated`); there is no "if this, then that" edge.

So "this action fixes this symptom **when** this condition holds" has no place in NVIDIA's model. The lab adds it.

## What is tied to Text-to-SQL, and what can be reused

| Tied to relational schemas (not imitated) | Reusable for knowledge from text (imitated) |
|---|---|
| live profiling of a database; key, junction and join detection | profile columns, then describe them in one sentence each |
| value containment and join checks | one Term per column of values, with cleanup and a flagged fallback |
| extension tables, term families, bridge tables | synonyms copied from what was written, never invented |
| SQL attributes, sqlglot, query history | relationship = shortlist → model picks or rejects → check against the data → store the evidence |
| join paths, the `run_sql` / `submit` tools | verbatim-quote checks (`conversations/semantic/extract._cited_turns` L741) |
| KumoRFM, BEAM time and revision logic | retrieval as search plus a one-step expansion, without a model |
