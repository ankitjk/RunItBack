#!/usr/bin/env python3
"""Measure the damage reader against moments whose true damage is written down.

The truth file (data/damage_truth/damage_truth.json) lists moments in videos as
(video id, time, player) with the whole-number damage on screen, or null when
no number can be read there (hidden by a hit flash, or gone after a death). It
names moments, not crops, so the reader's crop can change and the same truth
still scores it. The videos are not in git: the benchmark sets are in the
analysis cache and the labelled videos in .video_cache/.

    .venv/bin/python tools/damage_truth.py score      # score the current reader
    .venv/bin/python tools/damage_truth.py review     # write a page to check the truth by eye
    .venv/bin/python tools/damage_truth.py sample     # choose moments and fill them in with the reader

`sample` writes what the reader says, marked "reader". That is a draft: a truth
file only measures the reader once a person has checked it. `review` writes
.cache/damage_truth/review.html, one picture per read with its number in a box;
correct the wrong ones and press Save, then put the downloaded file over the
truth file. Every read in it is then marked "human".

Scoring takes a few minutes (one OCR call per read).
"""

from __future__ import annotations

import argparse
import base64
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

TRUTH_PATH = ROOT / "data" / "damage_truth" / "damage_truth.json"
REVIEW_DIR = ROOT / ".cache" / "damage_truth"
LABEL_VIDEO_DIR = ROOT / ".video_cache"
TRUTH_FORMAT = 1
FRAMES_PER_VIDEO = 20
FRAMES_NEAR_A_LOSS = 4  # of FRAMES_PER_VIDEO, on videos with stock-loss ground truth
# What a person sees when checking a read: wider than the reader's crop, so the
# picture does not depend on it. (x1, y1, x2, y2) as fractions of the frame.
REVIEW_PANELS = {1: (0.20, 0.80, 0.46, 0.97), 2: (0.60, 0.80, 0.86, 0.97)}
# Game 1 of these sets was looked at while the parser's rules were written, so
# reads from it are reported apart from the rest.
TUNED_ON_VIDEOS = ("7oPdiBsgSG0", "nmzdyQz6msI", "KfMZ9bQUbtk", "UgGQkF1wkoA")


def video_path(video_id: str) -> Path:
    """The local copy of a video: the labelling cache first, then the analysis cache."""
    from runitback.config import settings
    from runitback.video.downloader import get_cache_path

    labelled = LABEL_VIDEO_DIR / f"{video_id}.mp4"
    if labelled.exists():
        return labelled
    cached = get_cache_path(f"https://www.youtube.com/watch?v={video_id}", settings.cache_dir)
    if cached.exists():
        return cached
    raise FileNotFoundError(f"No local copy of {video_id} ({labelled} or {cached})")


def load_truth(path: Path = TRUTH_PATH) -> dict:
    return json.loads(path.read_text())


def render(truth: dict) -> str:
    """One read per line, so a corrected number is a one-line diff."""
    head = {k: v for k, v in truth.items() if k != "reads"}
    text = json.dumps(head, indent=2, ensure_ascii=False)[:-2]
    lines = ",\n".join("    " + json.dumps(r, ensure_ascii=False) for r in truth["reads"])
    return f'{text},\n  "reads": [\n{lines}\n  ]\n}}\n'


def score_reads(reads: list[dict], values: list[float | None]) -> dict:
    """Counts for the reader's values against the truth, read by read.

    Where the truth is a number: right, wrong, or missed (no value). Where the
    truth is null (no number on screen): quiet (no value) or phantom (a value).
    """
    counts = {"right": 0, "wrong": 0, "missed": 0, "quiet": 0, "phantom": 0}
    for read, value in zip(reads, values):
        truth = read["damage"]
        if truth is None:
            counts["quiet" if value is None else "phantom"] += 1
        elif value is None:
            counts["missed"] += 1
        else:
            counts["right" if int(value) == int(truth) else "wrong"] += 1
    return counts


def _frames(reads: list[dict]):
    """Yield (read, frame image), opening each video's frames once per moment."""
    from runitback.video.frame_extractor import extract_single_frame

    last_key, image = None, None
    for read in reads:
        key = (read["video_id"], read["time_sec"])
        if key != last_key:
            image = extract_single_frame(video_path(read["video_id"]), read["time_sec"]).image
            last_key = key
        yield read, image


def read_all(reads: list[dict]) -> list[float | None]:
    """The current reader's value for every read."""
    from runitback.cv.ocr import read_damage_percentage
    from runitback.cv.ui_detector import P1_DAMAGE_ROI, P2_DAMAGE_ROI, get_roi

    rois = {1: P1_DAMAGE_ROI, 2: P2_DAMAGE_ROI}
    return [read_damage_percentage(get_roi(image, rois[read["player"]]))[0] for read, image in _frames(reads)]


def _line(name: str, counts: dict) -> str:
    shown = counts["right"] + counts["wrong"] + counts["missed"]
    blank = counts["quiet"] + counts["phantom"]
    share = f"{counts['right'] / shown:.1%}" if shown else "-"
    return (f"{name:28} {shown:5} {counts['right']:6} {share:>7} {counts['wrong']:6} {counts['missed']:7}"
            f" {blank:8} {counts['phantom']:8}")


def cmd_score(args: argparse.Namespace) -> None:
    truth = load_truth()
    reads = truth["reads"]
    values = read_all(reads)
    groups = {
        "All reads": lambda r: True,
        "Checked by a person": lambda r: r["checked_by"] == "human",
        "Not seen while tuning": lambda r: not r["tuned_on"],
        "Damage 100 or more": lambda r: r["damage"] is not None and r["damage"] >= 100,
        "Damage under 100": lambda r: r["damage"] is not None and r["damage"] < 100,
    }
    print(f"{'':28} {'shown':>5} {'right':>6} {'':>7} {'wrong':>6} {'missed':>7} {'no number':>8} {'phantom':>8}")
    for name, keep in groups.items():
        picked = [(r, v) for r, v in zip(reads, values) if keep(r)]
        print(_line(name, score_reads([r for r, _ in picked], [v for _, v in picked])))
    unchecked = sum(r["checked_by"] != "human" for r in reads)
    if unchecked:
        print(f"\n{unchecked} of {len(reads)} reads have not been checked by a person.")
    if args.misses:
        print()
        for read, value in zip(reads, values):
            if (None if value is None else int(value)) != read["damage"]:
                print(f"  {read['video_id']} {read['time_sec']:7.1f}s P{read['player']}: "
                      f"truth {read['damage']}, read {value}")


def _game_ranges() -> dict[str, list[tuple[float, float, list[float]]]]:
    """Per video: (start, end, stock-loss times) of each game to sample from."""
    import test_stock_losses as benchmark
    from label_segments import GOLD_LABELS_DIR, TRAINING_LABELS_DIR

    ranges: dict[str, list[tuple[float, float, list[float]]]] = {}
    for video in benchmark.TEST_VIDEOS:
        games = []
        for game in video.expected_games:
            losses = [m * 60.0 + s for m, s in (loss.timestamp for loss in game.stock_losses)]
            games.append((max(3.0, losses[0] - 25), losses[-1] - 1.0, losses[:-1]))
        ranges[video.video_id] = games
    for folder in (TRAINING_LABELS_DIR, GOLD_LABELS_DIR):
        for path in sorted(folder.glob("*.json")):
            games = [(g["start_sec"] + 5, g["end_sec"] - 3, [])
                     for g in json.loads(path.read_text())["games"] if g.get("labels")]
            ranges[path.stem] = games
    return ranges


def choose_moments(ranges: dict[str, list[tuple[float, float, list[float]]]], seed: int = 0) -> list[dict]:
    """FRAMES_PER_VIDEO moments per video, each for both players, in time order."""
    rng = random.Random(seed)
    reads = []
    for video_id in sorted(ranges):
        games = ranges[video_id]
        losses = [t for _, _, game_losses in games for t in game_losses]
        times = {round(t + rng.uniform(-1.0, 4.0), 1)
                 for t in rng.sample(losses, min(FRAMES_NEAR_A_LOSS, len(losses)))}
        while len(times) < FRAMES_PER_VIDEO:
            start, end, _ = rng.choice(games)
            times.add(round(rng.uniform(start, end), 1))
        first_start, first_end, _ = games[0]
        for t in sorted(times):
            tuned_on = video_id in TUNED_ON_VIDEOS and first_start <= t <= first_end
            reads.extend({"video_id": video_id, "time_sec": t, "player": p, "damage": None,
                          "checked_by": "reader", "tuned_on": tuned_on} for p in (1, 2))
    return reads


def cmd_sample(args: argparse.Namespace) -> None:
    if TRUTH_PATH.exists() and not args.force:
        sys.exit(f"{TRUTH_PATH.relative_to(ROOT)} exists; --force replaces it and every check made in it")
    reads = choose_moments(_game_ranges())
    for read, value in zip(reads, read_all(reads)):
        read["damage"] = None if value is None else int(value)
    truth = {
        "format": TRUTH_FORMAT,
        "description": "Whole-number damage on screen at moments in the benchmark and labelled videos; "
                       "null where no number can be read. checked_by is 'reader' until a person has "
                       "checked the read (tools/damage_truth.py review).",
        "reads": reads,
    }
    TRUTH_PATH.parent.mkdir(parents=True, exist_ok=True)
    TRUTH_PATH.write_text(render(truth))
    print(f"Wrote {len(reads)} reads to {TRUTH_PATH.relative_to(ROOT)}, filled in by the reader")


_PAGE = """<!doctype html><meta charset="utf-8"><title>Damage truth review</title>
<style>body{font:14px sans-serif;margin:16px}
#grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:12px}
.card{border:1px solid #bbb;padding:6px}.card img{width:100%;display:block}.card input{width:70px;font-size:18px}
.changed{background:#ffe9a8}
#bar{position:sticky;top:0;background:#fff;padding:8px 0;border-bottom:1px solid #bbb;z-index:1}</style>
<div id="bar"><b>Damage truth review.</b> Each box holds the whole number shown (118.9% is 118).
Empty the box when no number can be read. <button id="save">Save</button> <span id="count"></span></div>
<div id="grid"></div>
<script>
const truth = __TRUTH__, images = __IMAGES__;
const grid = document.getElementById("grid");
truth.reads.forEach((r, i) => {
  const card = document.createElement("div"); card.className = "card";
  card.innerHTML = `<img src="data:image/jpeg;base64,${images[i]}">${r.video_id} ${r.time_sec}s P${r.player}
    <input inputmode="numeric" value="${r.damage === null ? "" : r.damage}">`;
  const input = card.querySelector("input"), first = input.value;
  input.addEventListener("input", () => { card.classList.toggle("changed", input.value !== first); count(); });
  grid.appendChild(card);
});
function count() { document.getElementById("count").textContent =
  document.querySelectorAll(".changed").length + " changed of " + truth.reads.length; }
count();
document.getElementById("save").onclick = () => {
  const inputs = document.querySelectorAll(".card input");
  for (let i = 0; i < inputs.length; i++) {
    const v = inputs[i].value.trim();
    if (v !== "" && !/^\\d{1,3}$/.test(v)) { inputs[i].focus(); alert("Not a whole number: " + v); return; }
    truth.reads[i].damage = v === "" ? null : Number(v); truth.reads[i].checked_by = "human";
  }
  const head = Object.assign({}, truth); delete head.reads;
  const field = ([k, v]) => JSON.stringify(k) + ": " + JSON.stringify(v);
  const line = r => "    {" + Object.entries(r).map(field).join(", ") + "}";
  const text = JSON.stringify(head, null, 2).slice(0, -2) + ',\\n  "reads": [\\n' +
    truth.reads.map(line).join(",\\n") + "\\n  ]\\n}\\n";
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], {type: "application/json"}));
  a.download = "damage_truth.json"; a.click();
};
</script>
"""


def cmd_review(args: argparse.Namespace) -> None:
    import cv2

    from runitback.cv.ui_detector import get_roi

    truth = load_truth()
    images = []
    for read, image in _frames(truth["reads"]):
        panel = get_roi(image, REVIEW_PANELS[read["player"]])
        panel = cv2.resize(panel, (333, 122), interpolation=cv2.INTER_AREA)
        images.append(base64.b64encode(cv2.imencode(".jpg", panel, [cv2.IMWRITE_JPEG_QUALITY, 90])[1]).decode())
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    page = REVIEW_DIR / "review.html"
    page.write_text(_PAGE.replace("__TRUTH__", json.dumps(truth)).replace("__IMAGES__", json.dumps(images)))
    print(f"Wrote {page.relative_to(ROOT)}: open it in a browser, correct the numbers, press Save,\n"
          f"then put the downloaded file over {TRUTH_PATH.relative_to(ROOT)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure the damage reader against written-down damage")
    commands = parser.add_subparsers(dest="command", required=True)
    score = commands.add_parser("score", help="Score the current reader against the truth file")
    score.add_argument("--misses", action="store_true", help="Also list every read that differs from the truth")
    score.set_defaults(run=cmd_score)
    commands.add_parser("review", help="Write the page for checking the truth by eye").set_defaults(run=cmd_review)
    sample = commands.add_parser("sample", help="Choose moments and fill them in with the reader")
    sample.add_argument("--force", action="store_true", help="Replace an existing truth file")
    sample.set_defaults(run=cmd_sample)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
