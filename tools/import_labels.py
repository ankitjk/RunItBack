#!/usr/bin/env python3
"""Import a label file made outside RunItBack (the web labeller) into raw_labels/ or gold_labels/.

The file is checked against the label-format rules and RunItBack's copy of the
video before anything is written. The checks are fixed as shared cases in
label_format/cases/import/, which tests/test_label_format.py runs against
check_label_file() below. Each problem has a code, so the web labeller can run
the same cases to warn before a file is sent.

Usage:
    .venv/bin/python tools/import_labels.py <label file> --as training|gold [--force]

The video is downloaded to .video_cache/<video_id>.mp4 first if it is not there,
the same copy tools/scene_labeler.py uses. The file is written unchanged except
for `role` (set to --as) and `video_path` (RunItBack's copy): no time is
re-rounded and unknown fields are kept.

Refused, by code:
- format_unsupported: `format` is present and not 1.
- video_id_not_file_name: `video_id` differs from the file name, case included.
- class_not_in_schema: a segment's class is not one of the schema's classes.
- overlap: two segments of a game overlap.
- role_mismatch: the file says it is gold and is imported as training, or the
  reverse. A file without `role` takes the role it is imported as.
- handle_looks_like_email: a `labelled_by` entry contains "@". The files are
  public, so a handle must never be an email address.
- video_properties_missing: no `duration_sec`, or no `fps`/`resolution` while
  some game was not labelled entirely in YouTube mode.
- fps_mismatch, resolution_mismatch, duration_mismatch: the file was labelled
  on a different copy of the video (another encode, a trimmed download), so its
  times may not line up with RunItBack's frames.
- gold_youtube_mode: a game of a gold import was labelled in YouTube mode, where
  times are approximate. Gold is the yardstick, so it is labelled frame-exact.
- field_value_not_in_schema: a game's stage or character (any of the schema's
  per-game fields) holds a value the schema does not list.
- required_field_not_set: a game with labels has a required per-game field
  missing or still at its default ("unknown"). The stage and both characters
  are required, so every labelled game says what was played. A game with no
  labels is not checked.
- benchmark_video: a training import of a video RunItBack's detection is
  measured on (tools/make_video_list.py lists them). Stock-loss detection uses
  the scene classifier, so training on a benchmark set would inflate the
  benchmark. Such a video may be imported as gold, which is never trained on.

Not refused, but reported for a gold import: which games count as gold. A gold
game counts only when its labels cover it with at most GOLD_MAX_UNLABELLED_SEC
unlabelled; an unfinished or empty game stays in the file but is not scored on.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import make_video_list  # noqa: E402
from label_segments import EPS, GOLD_LABELS_DIR, TRAINING_LABELS_DIR  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "label_format" / "schemas" / "runitback.json"
ROLES = ("training", "gold")
FORMAT = 1
# A gold game counts as labelled with at most this much of it unlabelled (the
# rule runitback-labeler scores by).
GOLD_MAX_UNLABELLED_SEC = 2.0
# Frame rates closer than this are the same (59.94 and 60 are not).
FPS_TOLERANCE = 0.01
# The web labeller reads the duration from the browser's player, which reports
# the container's length (audio included) and, in YouTube mode, may round it. A
# trimmed or different download is off by more than this.
DURATION_TOLERANCE_SEC = 1.0


def schema_classes(path: Path = SCHEMA_PATH) -> list[str]:
    return [c["id"] for c in json.loads(path.read_text())["classes"]]


def schema_group_fields(path: Path = SCHEMA_PATH) -> list[dict]:
    """The schema's per-game fields: each {"id", "default", "values": [{"id"}], "required"?}."""
    return json.loads(path.read_text())["group_fields"]


def field_problems(game: dict, group_fields: Iterable[dict]) -> list[tuple[str, str]]:
    """A game's per-game fields against the schema's: a value it does not list, or a required one not set.

    A missing key reads as the field's default. Required is checked only for a game with labels.
    """
    problems = []
    n = game["game_number"]
    for f in group_fields:
        value = game.get(f["id"], f["default"])
        if value not in [v["id"] for v in f["values"]]:
            problems.append(("field_value_not_in_schema", f"game {n}: {f['id']} is {value!r}, which the schema "
                             "does not list"))
        elif f.get("required") and value == f["default"] and game.get("labels"):
            problems.append(("required_field_not_set", f"game {n}: {f['id']} is not set"))
    return problems


def _segment_class(segment: dict) -> str:
    return segment["class"] if "class" in segment else segment.get("scene_class", "")


def unlabelled_sec(game: dict) -> float:
    """Seconds of [start_sec, end_sec) that no segment covers."""
    start, end = game["start_sec"], game["end_sec"]
    covered, reach = 0.0, start
    for s in sorted(game.get("labels", []), key=lambda s: s["start_sec"]):
        a, b = max(s["start_sec"], reach), min(s["end_sec"], end)
        if b > a:
            covered += b - a
            reach = b
    return max(0.0, end - start - covered)


def gold_games_counted(data: dict) -> list[int]:
    """Game numbers that count as gold: labelled, with at most GOLD_MAX_UNLABELLED_SEC unlabelled."""
    return [g["game_number"] for g in data.get("games", [])
            if g.get("labels") and unlabelled_sec(g) <= GOLD_MAX_UNLABELLED_SEC + EPS]


def check_label_file(data: dict, file_name: str, role: str, video: dict, classes: list[str],
                     benchmark_video_ids: Iterable[str] = (),
                     group_fields: Iterable[dict] = ()) -> list[tuple[str, str]]:
    """Every reason to refuse importing `data` as `role`: a list of (code, message), empty if none.

    `video` is RunItBack's copy: {"fps", "duration_sec", "resolution"}.
    `benchmark_video_ids` are the ids of the videos RunItBack is measured on.
    `group_fields` are the schema's per-game fields; none are checked when it is empty.
    """
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}, not {role!r}")
    problems: list[tuple[str, str]] = []
    games = data.get("games", [])

    if "format" in data and data["format"] != FORMAT:
        problems.append(("format_unsupported", f"format {data['format']!r}; only format {FORMAT} is read"))
    stem = Path(file_name).stem
    if data.get("video_id") != stem:
        problems.append(("video_id_not_file_name", f"video_id {data.get('video_id')!r} but the file is {file_name!r}"))

    for g in games:
        n = g["game_number"]
        segments = sorted(g.get("labels", []), key=lambda s: s["start_sec"])
        for s in segments:
            if _segment_class(s) not in classes:
                problems.append(("class_not_in_schema",
                                 f"game {n}: {_segment_class(s)!r} at {s['start_sec']:.3f}s is not a class"))
        for a, b in zip(segments, segments[1:]):
            if b["start_sec"] < a["end_sec"] - EPS:
                problems.append(("overlap", f"game {n}: segments at {a['start_sec']:.3f}s and "
                                 f"{b['start_sec']:.3f}s overlap"))
        for handle in g.get("labelled_by", []):
            if "@" in str(handle):
                problems.append(("handle_looks_like_email", f"game {n}: labelled_by holds an email address; "
                                 "use a handle"))
        problems.extend(field_problems(g, group_fields))

    file_role = data.get("role")
    if file_role is not None and file_role != role:
        problems.append(("role_mismatch", f"the file's role is {file_role!r}; it cannot be imported as {role}"))

    all_youtube = bool(games) and all(g.get("mode") == "youtube" for g in games)
    missing = [k for k in ("duration_sec",) if k not in data]
    if not all_youtube:
        missing += [k for k in ("fps", "resolution") if k not in data]
    if missing:
        problems.append(("video_properties_missing", f"no {', '.join(missing)}"
                         + ("" if all_youtube else " (needed unless every game was labelled in YouTube mode)")))
    if "fps" in data and abs(data["fps"] - video["fps"]) > FPS_TOLERANCE:
        problems.append(("fps_mismatch", f"labelled at {data['fps']} fps; RunItBack's copy is {video['fps']} fps"))
    if "resolution" in data and list(data["resolution"]) != list(video["resolution"]):
        problems.append(("resolution_mismatch", f"labelled at {data['resolution']}; "
                         f"RunItBack's copy is {video['resolution']}"))
    if "duration_sec" in data and abs(data["duration_sec"] - video["duration_sec"]) > DURATION_TOLERANCE_SEC:
        problems.append(("duration_mismatch", f"labelled on a {data['duration_sec']:.2f}s video; "
                         f"RunItBack's copy is {video['duration_sec']:.2f}s"))

    if role == "gold":
        for g in games:
            if g.get("mode") == "youtube":
                problems.append(("gold_youtube_mode", f"game {g['game_number']} was labelled in YouTube mode; "
                                 "gold is labelled frame-exact"))
    if role == "training" and data.get("video_id") in set(benchmark_video_ids):
        problems.append(("benchmark_video", f"{data.get('video_id')} is a video RunItBack is measured on; "
                         "it is never trained on (it may be imported as gold)"))
    return problems


def import_file(path: Path, role: str, video: dict, video_path: str, training_dir: Path = TRAINING_LABELS_DIR,
                gold_dir: Path = GOLD_LABELS_DIR, force: bool = False,
                classes: list[str] | None = None,
                benchmark_video_ids: Iterable[str] | None = None,
                group_fields: Iterable[dict] | None = None) -> tuple[Path, dict]:
    """Check `path` and write it to its folder. Returns (written path, written data).

    Raises ValueError, naming every problem, if the file is refused.
    """
    data = json.loads(path.read_text())
    problems = [msg for _, msg in check_label_file(
        data, path.name, role, video, schema_classes() if classes is None else classes,
        make_video_list.benchmark_video_ids() if benchmark_video_ids is None else benchmark_video_ids,
        schema_group_fields() if group_fields is None else group_fields)]
    video_id = data.get("video_id", path.stem)
    own, other = (gold_dir, training_dir) if role == "gold" else (training_dir, gold_dir)
    if (other / f"{video_id}.json").exists():
        problems.append(f"{other / f'{video_id}.json'} already holds labels for this video; "
                        "a video is training or gold, never both")
    out = own / f"{video_id}.json"
    if out.exists() and not force:
        problems.append(f"{out} already exists; pass --force to replace it")
    if problems:
        raise ValueError("\n".join(f"- {p}" for p in problems))
    data = {**data, "video_path": video_path, "role": role}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return out, data


def main() -> None:
    parser = argparse.ArgumentParser(description="Check a label file and import it into raw_labels/ or gold_labels/")
    parser.add_argument("file", type=Path, help="The label file, named <video_id>.json")
    parser.add_argument("--as", dest="role", required=True, choices=ROLES,
                        help="training: trained on. gold: test only, never trained on")
    parser.add_argument("--force", action="store_true", help="Replace the video's existing label file")
    args = parser.parse_args()

    from make_label_skeleton import download, resolve_video, video_properties  # needs OpenCV and yt-dlp

    video_id = json.loads(args.file.read_text()).get("video_id", args.file.stem)
    try:
        _, video_path, url = resolve_video(video_id)
    except ValueError as e:
        sys.exit(f"Error: {e}")
    if not video_path.exists():
        download(url, video_path)
    fps, frames, resolution = video_properties(video_path)
    video = {"fps": fps, "duration_sec": frames / fps, "resolution": resolution}

    try:
        out, data = import_file(args.file, args.role, video, str(video_path), force=args.force)
    except ValueError as e:
        sys.exit(f"Refused {args.file}:\n{e}")
    print(f"Wrote {out} ({args.role}).")
    print("Run tools/make_video_list.py: the list of videos not to label has changed.")
    if args.role == "gold":
        counted = gold_games_counted(data)
        for g in data["games"]:
            n = g["game_number"]
            if n in counted:
                print(f"  Game {n}: counts as gold")
            elif not g.get("labels"):
                print(f"  Game {n}: not labelled; does not count")
            else:
                print(f"  Game {n}: {unlabelled_sec(g):.1f}s unlabelled (more than "
                      f"{GOLD_MAX_UNLABELLED_SEC}s); does not count until it is finished")


if __name__ == "__main__":
    main()
