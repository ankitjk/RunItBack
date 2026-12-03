#!/usr/bin/env python3
"""Count the labelled games per character and per stage, to choose what to label next.

Reads every label file in data/scene_classifier/raw_labels/ (training) and
gold_labels/ (gold). A game counts when it has at least one label. Its
characters and stage are the per-game fields `character_p1`, `character_p2`
and `stage`, set by the person who labelled it; a game where one was never set
counts under "unknown". A game with the same character on both sides counts
once for that character.

Usage:
    .venv/bin/python tools/label_coverage.py            # the tables
    .venv/bin/python tools/label_coverage.py --json     # the same counts as JSON

The characters are a record of coverage only. Nothing trains on them.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from label_segments import GOLD_LABELS_DIR, TRAINING_LABELS_DIR  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "label_format" / "schemas" / "runitback.json"
UNKNOWN = "unknown"
CHARACTER_FIELDS = ("character_p1", "character_p2")


def labelled_sec(game: dict) -> float:
    return sum(s["end_sec"] - s["start_sec"] for s in game.get("labels", []))


def coverage(files: list[tuple[str, dict]]) -> dict:
    """Counts from (role, label file data) pairs.

    Returns {"characters": {id: row}, "stages": {id: row}}, where a row is
    {"training_games", "gold_games", "training_sec", "gold_sec"}.
    """
    counts: dict[str, dict[str, dict[str, float]]] = {"characters": {}, "stages": {}}

    def add(table: str, key: str, role: str, seconds: float) -> None:
        row = counts[table].setdefault(key, {"training_games": 0, "gold_games": 0,
                                             "training_sec": 0.0, "gold_sec": 0.0})
        row[f"{role}_games"] += 1
        row[f"{role}_sec"] += seconds

    for role, data in files:
        for game in data.get("games", []):
            if not game.get("labels"):
                continue
            seconds = labelled_sec(game)
            for character in sorted({game.get(f, UNKNOWN) for f in CHARACTER_FIELDS}):
                add("characters", character, role, seconds)
            add("stages", game.get("stage", UNKNOWN), role, seconds)
    return counts


def load_files(training_dir: Path = TRAINING_LABELS_DIR, gold_dir: Path = GOLD_LABELS_DIR) -> list[tuple[str, dict]]:
    return [(role, json.loads(p.read_text()))
            for role, folder in (("training", training_dir), ("gold", gold_dir))
            for p in sorted(folder.glob("*.json"))]


def field_values(schema: dict, field_id: str) -> dict[str, str]:
    """{value id: name} for one of the schema's per-game fields."""
    field = next(f for f in schema["group_fields"] if f["id"] == field_id)
    return {v["id"]: v["name"] for v in field["values"]}


def render(title: str, rows: dict, names: dict[str, str]) -> str:
    """One table: every value the schema names, most labelled first, then values no game has."""
    def total(key: str) -> tuple:
        row = rows.get(key)
        return (-(row["training_games"] + row["gold_games"]) if row else 0, names.get(key, key).lower())

    lines = [f"{title:<28}{'training':>10}{'gold':>7}{'training min':>14}{'gold min':>10}"]
    for key in sorted(set(rows) | set(names), key=total):
        row = rows.get(key)
        name = names.get(key, f"{key} (not in the schema)")
        if row:
            lines.append(f"{name:<28}{row['training_games']:>10}{row['gold_games']:>7}"
                         f"{row['training_sec'] / 60:>14.1f}{row['gold_sec'] / 60:>10.1f}")
    missing = [names[k] for k in names if k not in rows and k != UNKNOWN]
    lines.append(f"No labelled game ({len(missing)}): {', '.join(missing) if missing else 'none'}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Count labelled games per character and per stage")
    parser.add_argument("--json", action="store_true", help="Print the counts as JSON")
    args = parser.parse_args()
    counts = coverage(load_files())
    if args.json:
        print(json.dumps(counts, indent=2))
        return
    schema = json.loads(SCHEMA_PATH.read_text())
    print("Games with at least one label. Columns: games, then labelled minutes.\n")
    print(render("Character", counts["characters"], field_values(schema, CHARACTER_FIELDS[0])))
    print()
    print(render("Stage", counts["stages"], field_values(schema, "stage")))


if __name__ == "__main__":
    main()
