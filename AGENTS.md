# Rules for agents working in this repository

## Documentation: one record file per day

- Project records live in `docs/`, **one markdown file per day**, named by date: `docs/YYYY-MM-DD.md`
  (for example `docs/2026-12-01.md`).
- When documenting work, write to the file for today's date. If it already exists, update it; do not
  add a second file for the same day and do not split a day into topic files.
- On a new day, start a new file. Leave earlier days' files as they are: they are the record of
  what was true then.
- Each file states its date at the top, the ontology version and commit it describes, what changed
  that day, and the project owner's current thinking and decisions. The purpose is to be able to
  look back, so record decisions and the reasons for them, not only what was built.

## Explanations: the `logic/` folder

- Write-ups that explain **how something works** (a mechanism, a design, how parts connect) go in
  `logic/`, one markdown file per topic, named for the topic (for example
  `logic/ontology-agent-harness.md`).
- These are not dated. Update the file when the mechanism changes, and note the date of the update
  at the top.
- The day's record in `docs/` links to a `logic/` file instead of repeating it.
