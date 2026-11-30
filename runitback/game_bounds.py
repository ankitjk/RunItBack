"""Game boundaries from GO! and GAME! screens and the gameplay HUD.

Shared by `analyze` (runitback/cli.py `detect_games`) and the label skeleton
(tools/make_label_skeleton.py). No character or stage detection here.

The rules, measured on frames every 0.5s of XUkRx6CpL04, g5T1i-l9rrY and
QgVHJs1CWU0 (2026-11-30):

- A GO! counts only with the gameplay HUD around it. The character select
  screen also looks like GO! (ISSUE-022), but it has no HUD before or after;
  a real GO! has the HUD on both sides, since the entrances already show it.
- A GAME! counts only when a white flash follows within 8s. All 9 real GAME!
  screens passed; the 13 false hits (green stage parts, menus) failed.
- A game ends at the last GAME! that passes, within 20s of the first. A
  finishing-blow zoom or a gameplay frame can read as GAME! just before the
  real screen and borrow its flash (nmzdyQz6msI, 1.5s and 6s early); hits on
  the results screen after the real one have no flash after them.
- Games come from both markers, so one missed marker does not lose or merge a
  game (ISSUE-023). A GAME! with no GO! before it starts its game where the HUD
  comes on. A second GO! with no GAME! between ends the first game where the
  HUD stops, if a long stretch without HUD separates them; otherwise it is a
  false GO! inside the game and is ignored. Without HUD, gaps between games
  measured 15.5-45.5s and gaps inside a game up to 11.5s.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np

from runitback.cv.ui_detector import FrameType, detect_frame_type, detect_game_screen, detect_go_screen

FRAME_INTERVAL_SEC = 0.5

# A GO! needs at least this share of HUD frames from 5s before it to 10s after it.
GO_HUD_BEFORE_FRAMES = 10
GO_HUD_AFTER_FRAMES = 20
GO_MIN_HUD_SHARE = 0.5
# A GAME! needs a white flash within this many frames after it.
GAME_FLASH_WITHIN_FRAMES = 16
FLASH_MIN_BRIGHTNESS = 180
FLASH_MIN_WHITE_SHARE = 0.5
# Detections of one marker closer than this are one event.
MARKER_BURST_FRAMES = 4
# GAME! hits this close together are one showing of the screen.
GAME_RUN_GAP_FRAMES = 2
# A GO! this soon after a GAME! is a replay, not a new game.
MIN_FRAMES_AFTER_GAME = 40
# A stretch without HUD at least this long separates two games.
BETWEEN_GAMES_GAP_SEC = 13.0
# Where the HUD comes on: a HUD frame followed by at least this share of HUD frames.
HUD_ONSET_FRAMES = 20
HUD_ONSET_MIN_SHARE = 0.6
# The analysis span keeps this many frames after the GAME! screen.
FRAMES_KEPT_AFTER_GAME = 10


@dataclass
class FrameSignals:
    """What the boundary rules need from one sampled frame."""

    timestamp: float
    go: bool
    game: bool
    flash: bool
    hud: bool


@dataclass
class DetectedGame:
    """One game's markers and analysis span, as indices into the signal list.

    start_source: "go" (a GO! screen) or "hud" (GO! missed; where the HUD came on).
    end_source: "game" (a GAME! screen), "hud" (GAME! missed; where the HUD
    stopped) or "video_end".
    """

    start_idx: int
    end_idx: int
    go_idx: int | None
    game_idx: int | None
    start_source: str
    end_source: str


@dataclass
class GameBounds:
    games: list[DetectedGame]
    counts: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def is_white_flash(image: np.ndarray) -> bool:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    return bool(np.mean(gray) > FLASH_MIN_BRIGHTNESS and np.mean(gray > 200) > FLASH_MIN_WHITE_SHARE)


def frame_signals(image: np.ndarray, timestamp: float, frame_type: FrameType | None = None) -> FrameSignals:
    """Run the detectors on one frame. Pass frame_type if it is already known."""
    if frame_type is None:
        frame_type = detect_frame_type(image)
    return FrameSignals(
        timestamp=timestamp,
        go=bool(detect_go_screen(image)),
        game=bool(detect_game_screen(image)),
        flash=is_white_flash(image),
        hud=frame_type == FrameType.GAMEPLAY,
    )


def _bursts(indices: list[int]) -> list[int]:
    """The first index of each burst of detections."""
    firsts: list[int] = []
    for i in indices:
        if not firsts or i - firsts[-1] >= MARKER_BURST_FRAMES:
            firsts.append(i)
    return firsts


def find_games(signals: list[FrameSignals], min_game_sec: float = 30.0) -> GameBounds:
    """Find the games in a video from its sampled frames (one every 0.5s)."""
    n = len(signals)
    hud = [s.hud for s in signals]
    warnings: list[str] = []

    def t(i: int) -> str:
        return f"{signals[i].timestamp:.1f}s"

    def hud_share(lo: int, hi: int) -> float:
        lo, hi = max(lo, 0), min(hi, n)
        return sum(hud[lo:hi]) / (hi - lo) if hi > lo else 0.0

    def long_gap(lo: int, hi: int) -> tuple[int, int] | None:
        """The first stretch without HUD of BETWEEN_GAMES_GAP_SEC or more inside [lo, hi)."""
        need = round(BETWEEN_GAMES_GAP_SEC / FRAME_INTERVAL_SEC)
        start = None
        for i in range(max(lo, 0), min(hi, n)):
            if not hud[i]:
                start = i if start is None else start
                if i - start + 1 >= need:
                    end = i
                    while end + 1 < min(hi, n) and not hud[end + 1]:
                        end += 1
                    return start, end
            else:
                start = None
        return None

    def hud_onset(lo: int, hi: int) -> int | None:
        for i in range(max(lo, 0), min(hi, n)):
            if hud[i] and hud_share(i, i + HUD_ONSET_FRAMES) >= HUD_ONSET_MIN_SHARE:
                return i
        return None

    go_raw = _bursts([i for i, s in enumerate(signals) if s.go])
    go_valid = [i for i in go_raw
                if hud_share(i - GO_HUD_BEFORE_FRAMES, i + GO_HUD_AFTER_FRAMES) >= GO_MIN_HUD_SHARE]
    def flash_follows(i: int) -> bool:
        return any(signals[j].flash for j in range(i + 1, min(i + 1 + GAME_FLASH_WITHIN_FRAMES, n)))

    game_hits = [i for i, s in enumerate(signals) if s.game]
    game_raw = _bursts(game_hits)
    game_valid = [i for i in game_raw if flash_follows(i)]

    def last_game_screen(idx: int) -> int:
        """The last GAME! showing that passes, within MIN_FRAMES_AFTER_GAME of this one."""
        last, prev = idx, None
        for i in game_hits:
            if i < idx or i >= idx + MIN_FRAMES_AFTER_GAME:
                continue
            if (prev is None or i - prev > GAME_RUN_GAP_FRAMES) and flash_follows(i):
                last = i
            prev = i
        return last

    games: list[DetectedGame] = []
    open_game: dict | None = None
    last_game_idx: int | None = None  # the last GAME! that closed a game

    def close(end_idx: int, game_idx: int | None, end_source: str) -> None:
        nonlocal open_game
        assert open_game is not None
        games.append(DetectedGame(open_game["start"], end_idx, open_game["go"], game_idx,
                                  open_game["start_source"], end_source))
        open_game = None

    min_frames = min_game_sec / FRAME_INTERVAL_SEC

    def start_from_hud(game_idx: int) -> int | None:
        """Where the HUD came on before this GAME!, after the previous game's break."""
        lo = 0
        if games:
            gap = long_gap(games[-1].end_idx, game_idx)
            lo = gap[1] + 1 if gap else games[-1].end_idx + MIN_FRAMES_AFTER_GAME
        return hud_onset(lo, game_idx)

    events = sorted([(i, "go") for i in go_valid] + [(i, "game") for i in game_valid])
    for idx, kind in events:
        if kind == "go":
            if open_game is None:
                if last_game_idx is not None and idx - last_game_idx < MIN_FRAMES_AFTER_GAME:
                    continue  # a replay right after the game
                open_game = {"start": idx, "go": idx, "start_source": "go"}
                continue
            gap = long_gap(open_game["start"], idx)
            if gap is None:
                warnings.append(f"Ignored a GO! at {t(idx)}: inside the game that started at "
                                f"{t(open_game['start'])}, with no break in the HUD between")
                continue
            warnings.append(f"No GAME! found for the game starting at {t(open_game['start'])}; "
                            f"it ends where the HUD stops, {t(gap[0] - 1)}")
            close(max(gap[0] - 1, open_game["start"]), None, "hud")
            open_game = {"start": idx, "go": idx, "start_source": "go"}
        else:
            if open_game is None:
                if last_game_idx is not None and idx - last_game_idx < MIN_FRAMES_AFTER_GAME:
                    continue  # the same GAME! screen again
                start = start_from_hud(idx)
                if start is None:
                    warnings.append(f"Ignored a GAME! at {t(idx)}: no GO! and no gameplay HUD before it")
                    continue
                warnings.append(f"No GO! found for the game ending at {t(idx)}; "
                                f"it starts where the HUD comes on, {t(start)}")
                open_game = {"start": start, "go": None, "start_source": "hud"}
            elif idx - open_game["start"] < min_frames:
                # Too short to be a game: the GO! was a false one inside a game
                # whose real GO! was missed. Start where the HUD came on instead.
                start = start_from_hud(idx)
                if start is not None and start < open_game["start"]:
                    warnings.append(f"The GO! at {t(open_game['start'])} is too close to the GAME! at "
                                    f"{t(idx)}; the game starts where the HUD comes on, {t(start)}")
                    open_game = {"start": start, "go": None, "start_source": "hud"}
            end = last_game_screen(idx)
            if end != idx:
                warnings.append(f"Moved the end of the game from a GAME! at {t(idx)} to a later one at "
                                f"{t(end)}: the first was probably a finishing blow or gameplay")
            close(end, end, "game")
            last_game_idx = end

    if open_game is not None:
        gap = long_gap(open_game["start"], n)
        if gap is not None:
            warnings.append(f"No GAME! found for the game starting at {t(open_game['start'])}; "
                            f"it ends where the HUD stops, {t(gap[0] - 1)}")
            close(max(gap[0] - 1, open_game["start"]), None, "hud")
        else:
            close(n - 1, None, "video_end")

    kept = []
    for g in games:
        if g.end_idx - g.start_idx < min_frames:
            warnings.append(f"Dropped a {(g.end_idx - g.start_idx) * FRAME_INTERVAL_SEC:.0f}s game at "
                            f"{t(g.start_idx)}: shorter than {min_game_sec:.0f}s")
        else:
            kept.append(g)

    counts = {"go_detected": len(go_raw), "go_valid": len(go_valid),
              "game_detected": len(game_raw), "game_valid": len(game_valid), "games": len(kept)}
    return GameBounds(kept, counts, warnings)


def analysis_span(game: DetectedGame, n_frames: int) -> tuple[int, int]:
    """The frames `analyze` reads for a game: from its start to a little after GAME!."""
    if game.end_source == "game":
        return game.start_idx, min(game.end_idx + FRAMES_KEPT_AFTER_GAME, n_frames - 1)
    return game.start_idx, game.end_idx
