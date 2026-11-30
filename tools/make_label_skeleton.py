#!/usr/bin/env python3
"""Write a label skeleton: a video's games, found by detection, with no labels yet.

The skeleton is the label-file format (format 1) with empty `labels` and extra
fields saying where each game's bounds came from. runitback-labeler drafts
labels into it; a person confirms the bounds and reviews the draft in
tools/scene_labeler.py. Detection proposes the bounds and never confirms them:
every game starts with `bounds_confirmed: false`.

Usage:
    .venv/bin/python tools/make_label_skeleton.py <video> --role training|gold [--force]

<video> is a YouTube URL, a YouTube video ID, or a local video file. A YouTube
video is downloaded to .video_cache/<video_id>.mp4 first if it is not there,
the same copy tools/scene_labeler.py uses.

Output: data/scene_classifier/skeletons/<video_id>.json (not committed).

Bounds (games are contiguous, as in a hand-label file):
- Game 1 starts at 0.0. Each game ends 10s after its GAME! screen (or after
  the last gameplay HUD if GAME! was missed), so the boundary falls in the
  results screen, and the next game starts there. A boundary is pulled back
  if that would put it within 10s of the next game's start. The last game
  ends at the video's end.
- `go_sec` and `game_sec` are the detected GO! and GAME! screens: sampled
  every 0.5s, so up to 0.5s late, and GAME! is detected 0-1.3s late. `null`
  when not found.
- `start_source`: "go" (GO! found) or "hud" (GO! missed; the game's play starts
  where the HUD came on). `end_source`: "game", "hud" (GAME! missed; where the
  HUD stopped) or "video_end".
- `ends_with_game_screen` is proposed true when GAME! was found. A person
  confirms it: a recording or stream may cut off before the GAME! screen.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

import cv2

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from label_segments import GOLD_LABELS_DIR, TRAINING_LABELS_DIR, VideoLabels, frame_time  # noqa: E402

from runitback.game_bounds import GameBounds, find_games, frame_signals  # noqa: E402
from runitback.video.frame_extractor import extract_frames  # noqa: E402

SKELETONS_DIR = Path("data/scene_classifier/skeletons")
VIDEO_CACHE = Path(".video_cache")
FORMAT = 1
DETECTION_METHOD = "go-game-hud-2"  # runitback/game_bounds.py; change when its rules change
SAMPLE_INTERVAL_SEC = 0.5
# A boundary sits this long after GAME!, in the results screen.
BOUNDARY_AFTER_GAME_SEC = 10.0
# ... and at least this long before the next game's start.
BOUNDARY_BEFORE_NEXT_SEC = 10.0
ROLES = ("training", "gold")
_YOUTUBE_ID = re.compile(r"(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/embed/)([\w-]+)")


def resolve_video(video: str) -> tuple[str, Path, str | None]:
    """(video_id, local path, URL to download from or None) for a URL, an ID or a file."""
    path = Path(video)
    if path.suffix and path.exists():
        return path.stem, path, None
    match = _YOUTUBE_ID.search(video)
    video_id = match.group(1) if match else video
    if not re.fullmatch(r"[\w-]{6,}", video_id):
        raise ValueError(f"{video!r} is not a video file, a YouTube URL or a YouTube video ID")
    return video_id, VIDEO_CACHE / f"{video_id}.mp4", f"https://www.youtube.com/watch?v={video_id}"


def download(url: str, out: Path) -> None:
    """Download as tools/scene_labeler.py does, so both use the same copy."""
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "yt_dlp",
           "-f", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
           "-o", str(out), "--merge-output-format", "mp4", "--no-playlist", url]
    print(f"Downloading {url} to {out}")
    subprocess.run(cmd, check=True)


def video_properties(path: Path) -> tuple[float, int, list[int]]:
    """(fps, frame count, [width, height]) of a video file."""
    cap = cv2.VideoCapture(str(path))
    if not cap.isOpened():
        raise RuntimeError(f"Cannot open video {path}")
    try:
        fps = cap.get(cv2.CAP_PROP_FPS)
        frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        size = [int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))]
    finally:
        cap.release()
    if not fps or frames <= 0:
        raise RuntimeError(f"{path} reports no frame rate or frame count")
    return fps, frames, size


def role_conflict(video_id: str, role: str, training_dir: Path = TRAINING_LABELS_DIR,
                  gold_dir: Path = GOLD_LABELS_DIR) -> str | None:
    """Why `role` contradicts the video's existing label file, or None.

    A video's hand labels in gold_labels/ make it gold, in raw_labels/ training.
    runitback-labeler refuses a skeleton whose role disagrees, so catch it here.
    """
    other = {"training": ("gold", gold_dir), "gold": ("training", training_dir)}[role]
    path = other[1] / f"{video_id}.json"
    if path.exists():
        return f"{path} holds {other[0]} labels for this video; use --role {other[0]}"
    return None


def build_skeleton(
    video_id: str,
    video_path: str,
    role: str,
    fps: float,
    frame_count: int,
    resolution: list[int],
    bounds: GameBounds,
    timestamps: list[float],
) -> dict:
    """The skeleton file's contents. `timestamps[i]` is the time of sampled frame i."""
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}, not {role!r}")
    duration = frame_time(frame_count, fps)

    def snap(t: float) -> float:
        """A time on the video's frame grid, inside the video."""
        return min(max(frame_time(round(t * fps), fps), 0.0), duration)

    games = bounds.games
    # Where each game's play starts and ends, by detection.
    play_start = [timestamps[g.start_idx] for g in games]
    play_end = [timestamps[g.game_idx] if g.game_idx is not None else timestamps[g.end_idx] for g in games]

    boundaries = [0.0]
    for k in range(len(games) - 1):
        boundary = min(play_end[k] + BOUNDARY_AFTER_GAME_SEC, play_start[k + 1] - BOUNDARY_BEFORE_NEXT_SEC)
        boundaries.append(snap(max(boundary, play_end[k])))
    boundaries.append(duration)

    game_entries = []
    for k, g in enumerate(games):
        game_entries.append({
            "game_number": k + 1,
            "stage": "unknown",
            "start_sec": boundaries[k],
            "end_sec": boundaries[k + 1],
            "labels": [],
            "status": "skeleton",
            "bounds_confirmed": False,
            "ends_with_game_screen": g.game_idx is not None,
            "go_sec": timestamps[g.go_idx] if g.go_idx is not None else None,
            "game_sec": timestamps[g.game_idx] if g.game_idx is not None else None,
            "start_source": g.start_source,
            "end_source": g.end_source,
        })

    return {
        "video_id": video_id,
        "video_path": video_path,
        "games": game_entries,
        "format": FORMAT,
        "role": role,
        "fps": fps,
        "duration_sec": duration,
        "resolution": resolution,
        "detection": {
            "method": DETECTION_METHOD,
            "sample_interval_sec": SAMPLE_INTERVAL_SEC,
            "counts": bounds.counts,
            "warnings": bounds.warnings,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Write a label skeleton: a video's detected games, unlabelled")
    parser.add_argument("video", help="YouTube URL, YouTube video ID, or a local video file")
    parser.add_argument("--role", required=True, choices=ROLES,
                        help="training: drafted and reviewed, then trained on. gold: test only, labelled "
                        "by hand and never trained on")
    parser.add_argument("--out-dir", type=Path, default=SKELETONS_DIR, help="Where to write <video_id>.json")
    parser.add_argument("--force", action="store_true", help="Replace an existing skeleton")
    args = parser.parse_args()

    try:
        video_id, path, url = resolve_video(args.video)
    except ValueError as e:
        sys.exit(f"Error: {e}")
    out = args.out_dir / f"{video_id}.json"
    if out.exists() and not args.force:
        sys.exit(f"Error: {out} already exists; pass --force to replace it")
    conflict = role_conflict(video_id, args.role)
    if conflict:
        sys.exit(f"Error: {conflict}")
    for labels_dir in (TRAINING_LABELS_DIR, GOLD_LABELS_DIR):
        if (labels_dir / f"{video_id}.json").exists():
            print(f"Note: {labels_dir / f'{video_id}.json'} already holds labels for this video; "
                  "the skeleton does not change it.")
    if not path.exists():
        if url is None:
            sys.exit(f"Error: {path} does not exist")
        download(url, path)

    fps, frame_count, resolution = video_properties(path)
    print(f"{video_id}: {frame_count} frames at {fps:g} fps ({frame_time(frame_count, fps):.1f}s), "
          f"{resolution[0]}x{resolution[1]}. Reading a frame every {SAMPLE_INTERVAL_SEC}s...")
    timestamps, signals = [], []
    for frame in extract_frames(path, interval_sec=SAMPLE_INTERVAL_SEC):
        timestamps.append(frame.timestamp)
        signals.append(frame_signals(frame.image, frame.timestamp))
    bounds = find_games(signals)

    skeleton = build_skeleton(video_id, str(path), args.role, fps, frame_count, resolution, bounds, timestamps)
    # Check it is a label file the label tool can read, before writing it.
    VideoLabels.from_dict(skeleton)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(skeleton, indent=2) + "\n")

    print(f"\n{len(skeleton['games'])} games ({bounds.counts}):")
    for g in skeleton["games"]:
        go = f"{g['go_sec']:.1f}s" if g["go_sec"] is not None else "not found"
        game = f"{g['game_sec']:.1f}s" if g["game_sec"] is not None else "not found"
        print(f"  Game {g['game_number']}: {g['start_sec']:.2f}-{g['end_sec']:.2f}s  GO! {go}, GAME! {game}  "
              f"({g['start_source']} -> {g['end_source']})")
    for warning in bounds.warnings:
        print(f"  Warning: {warning}")
    print(f"\nWrote {out}. Bounds are proposals: confirm them before any game is labelled.")


if __name__ == "__main__":
    main()
