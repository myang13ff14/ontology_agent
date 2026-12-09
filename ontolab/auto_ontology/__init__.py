"""Automatic ontology generation from customer-service transcripts, modelled on NVIDIA auto-ontology.

NVIDIA's framework (github.com/NVIDIA/auto-ontology) generates a semantic layer from relational databases for
Text-to-SQL. This package keeps its method and applies it to transcripts: knowledge is first extracted into tables,
and the ontology is then generated from those tables the way NVIDIA generates one from a database.

  sources.py    stage 0  upload and store transcripts, turn by turn
  extract.py    stage 1  transcripts -> kb_case / kb_step tables, every row with a verbatim quote checked in code
  generate.py   stages 2-7  profile -> terms -> concepts and synonyms -> relationship types -> links -> rule candidates
  workspace.py  the DuckDB file, the background generation job, and the ontology the Explorer shows ("generated")
  models.py     the structured outputs the model returns
  llm.py        OpenAI structured-output calls, with token counts

How it works, and which NVIDIA functions each stage imitates: logic/auto-ontology.md.
"""
