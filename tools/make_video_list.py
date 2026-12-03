#!/usr/bin/env python3
"""Write the list of videos that must not be labelled as training data:
label_format/schemas/runitback/videos.json.

The web labeller reads this list before labelling starts and refuses a listed
video, so nobody labels a set whose labels RunItBack could not use. It is made
from the sources that already decide each case, so it cannot drift from them:
- gold: a file in data/scene_classifier/gold_labels/. Gold videos are the
  yardstick and are never trained on.
- labelled: a file in data/scene_classifier/raw_labels/. Already labelled.
- benchmark: a video the stock-loss benchmark (tools/test_stock_losses.py) or
  the game-detection tests (tests/test_game_detection.py) measure RunItBack on.
  Stock-loss detection uses the scene classifier's `respawning` prediction, so
  a classifier trained on a benchmark set would raise the benchmark's score
  for the wrong reason.

A video can have more than one reason (a benchmark set may be gold).
tools/import_labels.py uses benchmark_video_ids() to refuse a benchmark video
imported as training.

Usage:
    .venv/bin/python tools/make_video_list.py           # write the list
    .venv/bin/python tools/make_video_list.py --check   # exit 1 if it is out of date

tests/test_video_list.py runs the check, so importing a label file or adding a
benchmark set without regenerating the list fails the tests.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from label_segments import GOLD_LABELS_DIR, TRAINING_LABELS_DIR  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LIST_PATH = ROOT / "label_format" / "schemas" / "runitback" / "videos.json"
LIST_FORMAT = 1
# Files that define the videos RunItBack is measured on, each as video_id="<11 characters>".
BENCHMARK_SOURCES = (ROOT / "tools" / "test_stock_losses.py", ROOT / "tests" / "test_game_detection.py")
_VIDEO_ID = re.compile(r'video_id="([A-Za-z0-9_-]{11})"')
# Shown to a labeller, in this order when a video has several.
REASONS = {
    "gold": "Kept for testing RunItBack's models, so it is never used as training data.",
    "labelled": "Already labelled.",
    "benchmark": "Used to measure RunItBack's detection, so it is never used as training data.",
}


def benchmark_video_ids(sources: tuple[Path, ...] = BENCHMARK_SOURCES) -> list[str]:
    """Video ids RunItBack is measured on, sorted. Every source must name at least one."""
    ids: set[str] = set()
    for path in sources:
        found = _VIDEO_ID.findall(path.read_text())
        if not found:
            raise ValueError(f"{path}: no video_id=\"...\" found; the benchmark list would be empty")
        ids.update(found)
    return sorted(ids)


def _label_file_ids(folder: Path) -> list[str]:
    return sorted(p.stem for p in folder.glob("*.json")) if folder.is_dir() else []


def build_list(gold_dir: Path = GOLD_LABELS_DIR, training_dir: Path = TRAINING_LABELS_DIR,
               benchmark: list[str] | None = None) -> dict:
    by_reason = {
        "gold": _label_file_ids(gold_dir),
        "labelled": _label_file_ids(training_dir),
        "benchmark": benchmark_video_ids() if benchmark is None else benchmark,
    }
    videos = sorted({v for ids in by_reason.values() for v in ids})
    return {
        "list_format": LIST_FORMAT,
        "project": "RunItBack",
        "description": "Videos that must not be labelled as training data, and why.",
        "generated_from": ["data/scene_classifier/gold_labels/", "data/scene_classifier/raw_labels/",
                           *(str(p.relative_to(ROOT)) for p in BENCHMARK_SOURCES)],
        "reasons": REASONS,
        "videos": [{"video_id": v, "reasons": [r for r in REASONS if v in by_reason[r]]} for v in videos],
    }


def render(video_list: dict) -> str:
    return json.dumps(video_list, indent=2, ensure_ascii=False) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Write the list of videos that must not be labelled as training")
    parser.add_argument("--check", action="store_true", help="Exit 1 if the list file is out of date")
    args = parser.parse_args()
    text = render(build_list())
    if args.check:
        if not LIST_PATH.exists() or LIST_PATH.read_text() != text:
            sys.exit(f"{LIST_PATH.relative_to(ROOT)} is out of date: run tools/make_video_list.py")
        print(f"{LIST_PATH.relative_to(ROOT)} is up to date")
        return
    LIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    LIST_PATH.write_text(text)
    print(f"Wrote {LIST_PATH.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
