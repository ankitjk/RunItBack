#!/usr/bin/env python3
"""Write RunItBack's label schema for the web labeller: label_format/schemas/runitback.json.

The schema tells a labelling tool what to label, so no class is written in the tool: the classes in
key order, each one's key, colour and definition, and a short guide. It is made
from the sources the desktop tool already uses, so the two cannot drift apart:
- class order, keys, colours and the stage list: tools/label_segments.py
- the characters: data/characters.json, the roster the character detector uses
- definitions and the guide: docs/SCENE_CLASSES.md
- example frames: label_format/schemas/runitback/examples.json, which lists
  images in that folder. Only images the owner approved are listed there,
  since the repo is public and the frames come from tournament broadcasts.

Usage:
    .venv/bin/python tools/make_label_schema.py           # write the schema
    .venv/bin/python tools/make_label_schema.py --check   # exit 1 if it is out of date

tests/test_label_format.py runs the check, so editing a definition without
regenerating the schema fails the tests.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from label_segments import (  # noqa: E402
    CLASS_COLORS,
    CLASS_KEYS,
    OTHER_STAGE,
    SCENE_CLASSES,
    STAGE_KEY,
    STAGES,
    UNKNOWN_STAGE,
)

ROOT = Path(__file__).resolve().parent.parent
DEFINITIONS = ROOT / "docs" / "SCENE_CLASSES.md"
SCHEMA_PATH = ROOT / "label_format" / "schemas" / "runitback.json"
# Example frames: {class: [{"image", "caption", "credit"}]}, images relative to the schema file.
EXAMPLES_PATH = SCHEMA_PATH.parent / "runitback" / "examples.json"
CHARACTERS_PATH = ROOT / "data" / "characters.json"
SCHEMA_FORMAT = 1
# Each player's character, set once per game. Player 1 is the left HUD and
# player 2 the right, as in `runitback analyze --player`. A record of which
# characters have labelled games (tools/label_coverage.py), not a training
# input. Singles only: a doubles set is not labelled. Like the stage it is
# required: a game with labels must have it set (tools/import_labels.py).
UNKNOWN_CHARACTER = "unknown"
CHARACTER_FIELDS = (
    ("character_p1", "Player 1 character (left)", "Q"),
    ("character_p2", "Player 2 character (right)", "W"),
)
# Sections of SCENE_CLASSES.md shown as the labelling guide, in this order.
GUIDE_SECTIONS = ("Terms", "How a frame is classified")
_CLASS_LINE = re.compile(r"^\*\*(\w+)\*\* - ")


def _sections(text: str) -> dict[str, str]:
    """The body of each `## ` section, by heading."""
    sections, heading, body = {}, None, []
    for line in text.splitlines():
        if line.startswith("## "):
            if heading is not None:
                sections[heading] = "\n".join(body).strip()
            heading, body = line[3:].strip(), []
        elif heading is not None:
            body.append(line)
    if heading is not None:
        sections[heading] = "\n".join(body).strip()
    return sections


def parse_definitions(text: str) -> tuple[dict[str, str], str]:
    """({class: definition}, guide) from SCENE_CLASSES.md.

    A definition starts at a line `**class** - ` and runs to the next such line
    or the end of its section. A closing paragraph starting "Order of checks"
    is guide text, not part of the last definition.
    """
    sections = _sections(text)
    definitions: dict[str, str] = {}
    trailing: list[str] = []
    for heading, body in sections.items():
        if not heading.lower().startswith(("classes", "whole-screen classes")):
            continue
        current, lines = None, []
        for line in body.splitlines():
            match = _CLASS_LINE.match(line)
            if match:
                if current:
                    definitions[current] = "\n".join(lines).strip()
                current, lines = match.group(1), [line[match.end():]]
            elif current:
                if line.startswith("Order of checks"):
                    definitions[current] = "\n".join(lines).strip()
                    current = None
                    trailing.append(line)
                else:
                    lines.append(line)
            elif trailing:
                trailing.append(line)
        if current:
            definitions[current] = "\n".join(lines).strip()
    guide = [f"## {h}\n\n{sections[h]}" for h in GUIDE_SECTIONS if h in sections]
    if trailing:
        guide.append("\n".join(trailing).strip())
    return definitions, "\n\n".join(guide)


def character_id(name: str) -> str:
    """A character's id from its name, the same spelling as its files in data/character_references/."""
    slug = name.lower().replace("&", "and").replace(".", "")
    return re.sub(r"[^a-z0-9]+", "_", slug).strip("_")


def load_characters(path: Path = CHARACTERS_PATH) -> dict[str, str]:
    """{id: name} for the roster, sorted by name so a long list is easy to scan."""
    names = sorted((c["name"] for c in json.loads(path.read_text())["characters"]), key=str.lower)
    characters = {character_id(n): n for n in names}
    if len(characters) != len(names) or UNKNOWN_CHARACTER in characters:
        raise ValueError(f"{path}: two characters share an id, or one is called {UNKNOWN_CHARACTER!r}")
    return characters


def load_examples(path: Path = EXAMPLES_PATH) -> dict[str, list[dict]]:
    """Each class's example frames. Every listed image must exist."""
    if not path.exists():
        return {}
    examples = json.loads(path.read_text())
    unknown = [c for c in examples if c not in SCENE_CLASSES]
    if unknown:
        raise ValueError(f"{path}: unknown classes {unknown}")
    for items in examples.values():
        for item in items:
            if set(item) != {"image", "caption", "credit"}:
                raise ValueError(f"{path}: each example needs exactly image, caption and credit: {item}")
            if not (SCHEMA_PATH.parent / item["image"]).is_file():
                raise ValueError(f"{path}: {item['image']} does not exist")
    return examples


def build_schema(definitions_text: str, examples: dict[str, list[dict]] | None = None) -> dict:
    definitions, guide = parse_definitions(definitions_text)
    examples = load_examples() if examples is None else examples
    character_values = [{"id": UNKNOWN_CHARACTER, "name": "Unknown"}] + [
        {"id": k, "name": v} for k, v in load_characters().items()]
    missing = [c for c in SCENE_CLASSES if c not in definitions]
    extra = [c for c in definitions if c not in SCENE_CLASSES]
    if missing or extra:
        raise ValueError(f"docs/SCENE_CLASSES.md does not match label_segments.SCENE_CLASSES: "
                         f"missing {missing}, unknown {extra}")
    return {
        "schema_format": SCHEMA_FORMAT,
        "project": "RunItBack",
        "description": "Scene classes of Super Smash Bros. Ultimate gameplay, labelled per game of a set.",
        "group_name": "game",
        "generated_from": ["tools/label_segments.py", "docs/SCENE_CLASSES.md",
                           "label_format/schemas/runitback/examples.json", "data/characters.json"],
        "classes": [
            {"id": c, "key": CLASS_KEYS[c], "color": CLASS_COLORS[c], "definition": definitions[c],
             "examples": examples.get(c, [])}
            for c in SCENE_CLASSES
        ],
        "group_fields": [
            {
                "id": "stage",
                "name": "Stage",
                "key": STAGE_KEY,
                "default": UNKNOWN_STAGE,
                "required": True,
                "values": [{"id": UNKNOWN_STAGE, "name": "Unknown"}]
                + [{"id": k, "name": v} for k, v in STAGES.items()]
                + [{"id": OTHER_STAGE, "name": "Other"}],
            },
            *({"id": field_id, "name": name, "key": key, "default": UNKNOWN_CHARACTER, "required": True,
               "values": character_values}
              for field_id, name, key in CHARACTER_FIELDS),
        ],
        "guide": guide,
    }


def render(schema: dict) -> str:
    return json.dumps(schema, indent=2, ensure_ascii=False) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Write RunItBack's label schema for the web labeller")
    parser.add_argument("--check", action="store_true", help="Exit 1 if the schema file is out of date")
    args = parser.parse_args()
    text = render(build_schema(DEFINITIONS.read_text()))
    if args.check:
        if not SCHEMA_PATH.exists() or SCHEMA_PATH.read_text() != text:
            sys.exit(f"{SCHEMA_PATH.relative_to(ROOT)} is out of date: run tools/make_label_schema.py")
        print(f"{SCHEMA_PATH.relative_to(ROOT)} is up to date")
        return
    SCHEMA_PATH.parent.mkdir(parents=True, exist_ok=True)
    SCHEMA_PATH.write_text(text)
    print(f"Wrote {SCHEMA_PATH.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
