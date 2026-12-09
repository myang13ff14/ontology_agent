"""Stage 0: uploaded transcripts, parsed into turns and stored as they were said.

Accepted files (UTF-8 text):
  * .jsonl / .json  one object per transcript: {"transcript_id": ..., "turns": [{"speaker": ..., "text": ...}]},
                    or {"transcript_id": ..., "text": "Agent: ...\\nCustomer: ..."}. A .json file may hold a list.
  * .csv            one row per turn, columns transcript_id, speaker, text.
  * .txt / .md      "Speaker: text" lines. A line "### <id>" starts a new transcript; without one the whole file is one
                    transcript named after the file.

Imitates NVIDIA auto-ontology's conversation ingest (`conversations/ingest.py`): turns are stored verbatim and
numbered, so every extracted item can point back to the turn it came from.
"""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timezone
from pathlib import PurePath

from ..errors import ToolError

MAX_FILE_CHARS = 5_000_000
_ID = re.compile(r"[^A-Za-z0-9_.:-]+")
_LINE = re.compile(r"^\s*([A-Za-z][A-Za-z .'_-]{0,30}?)\s*:\s*(.+)$")

DDL = """
CREATE TABLE IF NOT EXISTS src_transcript (transcript_id VARCHAR PRIMARY KEY, source_file VARCHAR, uploaded_at TIMESTAMP,
    turn_count INTEGER);
CREATE TABLE IF NOT EXISTS src_turn (transcript_id VARCHAR, turn_index INTEGER, speaker VARCHAR, text VARCHAR);
"""


class SourceError(ToolError):
    pass


def _clean_id(value: object, fallback: str) -> str:
    text = _ID.sub("-", str(value or "").strip()).strip("-")
    return text[:80] or fallback


def _turns_from_text(text: str) -> list[dict]:
    turns: list[dict] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        match = _LINE.match(line)
        if match:
            turns.append({"speaker": match.group(1).strip().lower(), "text": match.group(2).strip()})
        elif turns:  # a continuation of the previous turn
            turns[-1]["text"] += " " + line.strip()
        else:
            turns.append({"speaker": "unknown", "text": line.strip()})
    return turns


def _from_object(obj: object, fallback: str) -> dict:
    if not isinstance(obj, dict):
        raise SourceError("bad_transcript", "Each transcript must be a JSON object.")
    tid = _clean_id(obj.get("transcript_id") or obj.get("id"), fallback)
    if isinstance(obj.get("turns"), list):
        turns = [{"speaker": str(t.get("speaker") or t.get("role") or "unknown").strip().lower(),
                  "text": str(t.get("text") or t.get("content") or "").strip()}
                 for t in obj["turns"] if isinstance(t, dict)]
    elif isinstance(obj.get("text") or obj.get("transcript"), str):
        turns = _turns_from_text(obj.get("text") or obj.get("transcript"))
    else:
        raise SourceError("bad_transcript", f"Transcript '{tid}' has neither 'turns' nor 'text'.")
    return {"transcript_id": tid, "turns": [t for t in turns if t["text"]]}


def parse_upload(filename: str, content: str) -> list[dict]:
    """Transcripts in a file, as [{"transcript_id", "turns": [{"speaker", "text"}]}]. Raises SourceError."""
    if len(content) > MAX_FILE_CHARS:
        raise SourceError("file_too_large", f"{filename} is larger than {MAX_FILE_CHARS:,} characters.")
    stem = _clean_id(PurePath(filename).stem, "upload")
    suffix = PurePath(filename).suffix.lower()
    try:
        if suffix == ".jsonl":
            rows = [json.loads(line) for line in content.splitlines() if line.strip()]
            found = [_from_object(row, f"{stem}-{i}") for i, row in enumerate(rows, 1)]
        elif suffix == ".json":
            data = json.loads(content)
            items = data if isinstance(data, list) else data.get("transcripts", [data]) if isinstance(data, dict) else []
            found = [_from_object(row, f"{stem}-{i}") for i, row in enumerate(items, 1)]
        elif suffix == ".csv":
            grouped: dict[str, list[dict]] = {}
            reader = csv.DictReader(io.StringIO(content))
            if not reader.fieldnames or not {"transcript_id", "text"} <= {f.strip() for f in reader.fieldnames}:
                raise SourceError("bad_csv", "A CSV needs the columns transcript_id, speaker and text.")
            for row in reader:
                tid = _clean_id(row.get("transcript_id"), stem)
                if (row.get("text") or "").strip():
                    grouped.setdefault(tid, []).append({"speaker": (row.get("speaker") or "unknown").strip().lower(),
                                                        "text": row["text"].strip()})
            found = [{"transcript_id": tid, "turns": turns} for tid, turns in grouped.items()]
        elif suffix in (".txt", ".md", ""):
            parts = re.split(r"^###\s*(.+?)\s*$", content, flags=re.M)
            if len(parts) == 1:
                found = [{"transcript_id": stem, "turns": _turns_from_text(content)}]
            else:
                found = [{"transcript_id": _clean_id(parts[i], f"{stem}-{i}"), "turns": _turns_from_text(parts[i + 1])}
                         for i in range(1, len(parts) - 1, 2)]
        else:
            raise SourceError("unsupported_file", f"{filename}: use .jsonl, .json, .csv or .txt.")
    except json.JSONDecodeError as exc:
        raise SourceError("bad_json", f"{filename} is not valid JSON: {exc}") from None
    found = [t for t in found if t["turns"]]
    if not found:
        raise SourceError("empty_upload", f"No transcript with any turns was found in {filename}.")
    return found


def store_transcripts(db, transcripts: list[dict], source_file: str) -> list[str]:
    """Add or replace transcripts by id. Returns the ids stored."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    ids = [t["transcript_id"] for t in transcripts]
    with db.transaction():
        for tid in ids:
            db.execute("DELETE FROM src_turn WHERE transcript_id = ?", [tid])
            db.execute("DELETE FROM src_transcript WHERE transcript_id = ?", [tid])
        db.insert_many("src_transcript", [{"transcript_id": t["transcript_id"], "source_file": source_file,
                                           "uploaded_at": now, "turn_count": len(t["turns"])} for t in transcripts])
        db.insert_many("src_turn", [{"transcript_id": t["transcript_id"], "turn_index": i, "speaker": turn["speaker"],
                                     "text": turn["text"]} for t in transcripts for i, turn in enumerate(t["turns"])])
    return ids


def load_transcripts(db) -> list[dict]:
    turns: dict[str, list[dict]] = {}
    for row in db.query("SELECT transcript_id, turn_index, speaker, text FROM src_turn ORDER BY transcript_id, turn_index"):
        turns.setdefault(row["transcript_id"], []).append({"speaker": row["speaker"], "text": row["text"]})
    return [{"transcript_id": tid, "turns": t} for tid, t in turns.items()]
