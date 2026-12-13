#!/usr/bin/env python3
"""Measure neutral / advantage / disadvantage against labelled truth.

The truth is one label file per video in data/game_state/truth/ (the label
format of label_format/README.md), whose segments say `neutral`,
`p1_advantage`, `p2_advantage` or `scramble` by the rules in docs/GAME_STATES.md. It is
labelled in the web labeller with the schema this tool writes:

    https://ankitjk.github.io/runitback-web-labeler/?schema=https://raw.githubusercontent.com/ankitjk/RunItBack/main/label_format/schemas/game_state.json

With another schema the page does not send; "Save file" downloads the label
file, which goes in data/game_state/truth/<video_id>.json.

Usage:
    .venv/bin/python tools/state_truth.py schema            # write the schema from docs/GAME_STATES.md
    .venv/bin/python tools/state_truth.py schema --check    # exit 1 if it is out of date
    .venv/bin/python tools/state_truth.py score [--misses]  # run the analysis and compare

`score` runs the same steps as `analyze` (frames every 0.5s, game detection,
state detection from player 1's side) and compares the state it reports with
the truth at every sampled frame inside a labelled segment. About 4 minutes a
game. Time outside a labelled segment is not scored. The analysis has no
scramble state, so time labelled `scramble` is shown with what was reported
during it and left out of the agreement.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from make_label_schema import _CLASS_LINE, _sections  # noqa: E402

DEFINITIONS = ROOT / "docs" / "GAME_STATES.md"
SCHEMA_PATH = ROOT / "label_format" / "schemas" / "game_state.json"
TRUTH_DIR = ROOT / "data" / "game_state" / "truth"
SCHEMA_FORMAT = 1
FRAME_INTERVAL = 0.5
# Class, key in the labeller, colour. Player 1 is the left HUD.
STATE_CLASSES = (
    ("neutral", "1", "#9E9E9E"),
    ("p1_advantage", "2", "#2196F3"),
    ("p2_advantage", "3", "#F44336"),
    ("scramble", "4", "#FF9800"),
)
STATES = tuple(c for c, _, _ in STATE_CLASSES)
# Labelled, but not a state the analysis reports: never counted as agreement.
UNREPORTED_STATES = ("scramble",)
REPORTED_STATES = tuple(s for s in STATES if s not in UNREPORTED_STATES)
ADVANTAGE_STATES = ("p1_advantage", "p2_advantage")
Segment = tuple[float, float, str]  # start, end, state
# What the analysis reports when no segment covers a frame.
NOT_REPORTED = "not_reported"
GUIDE_SECTIONS = ("Terms", "Rules")


def build_schema(definitions_text: str) -> dict:
    """The web labeller's schema for game states, from docs/GAME_STATES.md."""
    sections = _sections(definitions_text)
    definitions: dict[str, str] = {}
    current, lines = None, []
    for line in sections.get("Classes", "").splitlines():
        match = _CLASS_LINE.match(line)
        if match:
            if current:
                definitions[current] = "\n".join(lines).strip()
            current, lines = match.group(1), [line[match.end():]]
        elif current:
            lines.append(line)
    if current:
        definitions[current] = "\n".join(lines).strip()
    if set(definitions) != set(STATES):
        raise ValueError(f"{DEFINITIONS.name} defines {sorted(definitions)}, not {sorted(STATES)}")
    missing = [h for h in GUIDE_SECTIONS if h not in sections]
    if missing:
        raise ValueError(f"{DEFINITIONS.name} has no section {missing}")
    return {
        "schema_format": SCHEMA_FORMAT,
        "project": "RunItBack game states",
        "description": "Neutral and advantage in Super Smash Bros. Ultimate gameplay, labelled per game of a set.",
        "group_name": "game",
        "generated_from": ["docs/GAME_STATES.md", "tools/state_truth.py"],
        "classes": [
            {"id": state, "key": key, "color": color, "definition": definitions[state], "examples": []}
            for state, key, color in STATE_CLASSES
        ],
        "group_fields": [],
        "guide": "\n\n".join(f"## {h}\n\n{sections[h]}" for h in GUIDE_SECTIONS),
    }


def render_schema(schema: dict) -> str:
    return json.dumps(schema, indent=2, ensure_ascii=False) + "\n"


def truth_segments(labels: dict) -> list[Segment]:
    """(start, end, state) for every labelled segment of a truth file, in time order."""
    segments = []
    for game in labels["games"]:
        for segment in game["labels"]:
            state = segment.get("class", segment.get("scene_class"))
            if state not in STATES:
                raise ValueError(f"{labels.get('video_id')}: {state!r} is not a game state ({', '.join(STATES)})")
            segments.append((float(segment["start_sec"]), float(segment["end_sec"]), state))
    return sorted(segments)


def state_at(segments: list[Segment], t: float) -> str | None:
    """The state of the segment covering t (start <= t < end), or None."""
    for start, end, state in segments:
        if start <= t < end:
            return state
    return None


def compare(truth: list[Segment], reported: list[Segment],
            times: list[float]) -> dict:
    """Compare reported states with the truth at the sampled times.

    Returns:
        confusion: Counter of (truth state, reported state) over the times inside
            a truth segment; reported is NOT_REPORTED where no segment covers one.
        advantages: one dict per truth advantage segment that holds a sampled
            time: start, end, state, found (some sample in it is reported as that
            state) and delay (first such sample minus the start; None if not found).
        false_advantages: reported advantage segments that no truth segment of
            the same state, or labelled scramble, overlaps, among those that
            overlap labelled time.
    """
    confusion: Counter = Counter()
    for t in times:
        actual = state_at(truth, t)
        if actual is not None:
            confusion[(actual, state_at(reported, t) or NOT_REPORTED)] += 1

    advantages = []
    for start, end, state in truth:
        inside = [t for t in times if start <= t < end]
        if state not in ADVANTAGE_STATES or not inside:
            continue
        hits = [t for t in inside if state_at(reported, t) == state]
        advantages.append({"start": start, "end": end, "state": state, "found": bool(hits),
                           "delay": hits[0] - start if hits else None})

    false_advantages = []
    for start, end, state in reported:
        if state == "neutral":
            continue
        labelled = any(s < end and start < e for s, e, _ in truth)
        matched = any(s < end and start < e and truth_state in (state, *UNREPORTED_STATES)
                      for s, e, truth_state in truth)
        if labelled and not matched:
            false_advantages.append({"start": start, "end": end, "state": state})
    return {"confusion": confusion, "advantages": advantages, "false_advantages": false_advantages}


def reported_segments(analysis) -> list[Segment]:
    """(start, end, state) of an analysis made from player 1's side, in truth's names.

    A segment's end is the time of its last frame, so it is extended by one
    frame interval to cover that frame.
    """
    named = (
        (analysis.neutral_segments, "neutral"),
        (analysis.advantage_segments, "p1_advantage"),
        (analysis.disadvantage_segments, "p2_advantage"),
    )
    return sorted((s.start_time, s.end_time + FRAME_INTERVAL, name) for segments, name in named for s in segments)


def analyse_video(video_id: str, truth: list[Segment]) -> tuple[list[Segment], list[float]]:
    """Run the analysis on the games that hold labelled time: (reported segments, sampled times)."""
    from damage_truth import video_path

    from runitback.classification.detector import GameStateDetector
    from runitback.cli import detect_games
    from runitback.video.frame_extractor import extract_frames

    frames = list(extract_frames(video_path(video_id), interval_sec=FRAME_INTERVAL))
    games = detect_games(frames)
    detector = GameStateDetector(player_perspective=1, hit_threshold=4.0, neutral_reset_time=3.0)
    starts, ends = [g.start_timestamp for g in games], [g.end_timestamp for g in games]
    reported: list[Segment] = []
    for game in games:
        if not any(s < game.end_timestamp and game.start_timestamp < e for s, e, _ in truth):
            continue
        game_frames = [f for f in frames if game.start_timestamp <= f.timestamp <= game.end_timestamp]
        analysis = detector.detect_states(game_frames, frame_interval=FRAME_INTERVAL,
                                          game_end_times=ends, game_start_times=starts)
        reported += reported_segments(analysis)
    return sorted(reported), [f.timestamp for f in frames]


def _seconds(count: int) -> str:
    return f"{count * FRAME_INTERVAL:7.1f}s"


def report(results: dict[str, dict], misses: bool) -> None:
    total: Counter = Counter()
    for result in results.values():
        total.update(result["confusion"])
    columns = (*REPORTED_STATES, NOT_REPORTED)
    print(f"\n{'truth':14}" + "".join(f"{c:>15}" for c in columns) + f"{'agree':>9}")
    for actual in STATES:
        row = [total[(actual, c)] for c in columns]
        scored_row = actual in REPORTED_STATES and sum(row)
        share = f"{row[columns.index(actual)] / sum(row) * 100:7.1f}%" if scored_row else "       -"
        print(f"{actual:14}" + "".join(f"{_seconds(n):>15}" for n in row) + f"{share:>9}")
    scored = sum(n for (actual, _), n in total.items() if actual in REPORTED_STATES)
    agreed = sum(total[(s, s)] for s in REPORTED_STATES)
    if scored:
        print(f"\nAgreement: {agreed / scored * 100:.1f}% of {scored * FRAME_INTERVAL:.0f}s labelled "
              f"neutral or advantage ({len(results)} video(s))")
    unscored = sum(total.values()) - scored
    if unscored:
        print(f"Labelled scramble, which the analysis does not report: {unscored * FRAME_INTERVAL:.0f}s, "
              "not in the agreement")
    advantages = [a for r in results.values() for a in r["advantages"]]
    found = [a for a in advantages if a["found"]]
    false = [f for r in results.values() for f in r["false_advantages"]]
    if advantages:
        delays = sorted(a["delay"] for a in found)
        middle = f", median delay {delays[len(delays) // 2]:.1f}s" if delays else ""
        print(f"Labelled advantages found: {len(found)} of {len(advantages)}{middle}")
    print(f"Reported advantages with no labelled advantage of that player: {len(false)}")
    if misses:
        for video_id, result in results.items():
            for a in result["advantages"]:
                if not a["found"]:
                    print(f"  {video_id} {a['start']:7.1f}-{a['end']:7.1f}s {a['state']}: not reported")
            for f in result["false_advantages"]:
                print(f"  {video_id} {f['start']:7.1f}-{f['end']:7.1f}s {f['state']}: reported, not labelled")


def cmd_score(args: argparse.Namespace) -> None:
    files = sorted(TRUTH_DIR.glob("*.json"))
    if not files:
        sys.exit(f"No truth files in {TRUTH_DIR.relative_to(ROOT)}; see the top of this file for how to make one")
    results = {}
    for path in files:
        labels = json.loads(path.read_text())
        truth = truth_segments(labels)
        if not truth:
            print(f"{path.name}: no labelled segments, skipped")
            continue
        reported, times = analyse_video(path.stem, truth)
        results[path.stem] = compare(truth, reported, times)
    report(results, args.misses)


def cmd_schema(args: argparse.Namespace) -> None:
    text = render_schema(build_schema(DEFINITIONS.read_text()))
    if args.check:
        if not SCHEMA_PATH.exists() or SCHEMA_PATH.read_text() != text:
            sys.exit(f"{SCHEMA_PATH.relative_to(ROOT)} is out of date: run tools/state_truth.py schema")
        print(f"{SCHEMA_PATH.relative_to(ROOT)} is up to date")
        return
    SCHEMA_PATH.write_text(text)
    print(f"Wrote {SCHEMA_PATH.relative_to(ROOT)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure game states against labelled truth")
    commands = parser.add_subparsers(dest="command", required=True)
    schema = commands.add_parser("schema", help="Write the web labeller's schema for game states")
    schema.add_argument("--check", action="store_true", help="Exit 1 if the schema file is out of date")
    schema.set_defaults(run=cmd_schema)
    score = commands.add_parser("score", help="Run the analysis and compare its states with the truth")
    score.add_argument("--misses", action="store_true",
                       help="List advantages not reported, and reported ones not labelled")
    score.set_defaults(run=cmd_score)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
