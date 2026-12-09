"""Game state detection based on damage percentage tracking.

Detects neutral, advantage, and disadvantage states by analyzing
damage percentage changes between frames.

Key concepts:
- NEUTRAL: Neither player has taken significant damage recently, both are on stage
- ADVANTAGE: You hit the opponent (their damage increased)
- DISADVANTAGE: Opponent hit you (your damage increased)

The detector uses a reset timer to return to neutral after a period
of no damage exchanges while both players are visible (on stage).

Stock loss detection methods:
1. PRIMARY: Damage reset detection (instant, free) - detects when damage goes from
   high (50%+) to 0% over consecutive frames
2. SMART GEMINI: Automatic Gemini for uncertain situations:
   - Low-percent kills: damage drops but never reached 50% threshold
   - GAME! screens: final stock loss (no damage reset occurs after)
3. FULL GEMINI: Check every frame with Gemini (most accurate, highest cost)
"""

import logging
import os
from typing import Any

import numpy as np

from runitback.classification.damage_track import carry_forward, reject_impossible_reads
from runitback.classification.states import (
    DisadvantageType,
    FrameState,
    GameState,
    GameStateAnalysis,
    StateSegment,
    StockLoss,
)
from runitback.cv.ocr import has_damage_digits, read_damage_batch_parallel, read_damage_percentage
from runitback.cv.ui_detector import (
    P1_DAMAGE_ROI,
    P2_DAMAGE_ROI,
    detect_game_screen,
    detect_stock_counts,
    get_roi,
)

logger = logging.getLogger(__name__)

# Final-stock detection without Gemini (ISSUE-005)
REJECT_IMPOSSIBLE_READS = True  # drop reads that cannot be the damage on screen (damage_track.py)
MAX_CARRIED_FRAMES: int | None = 10  # frames a missing read keeps the last value (5s); None = no limit
FINAL_STOCK_SEARCH_FRAMES = 80  # search 40s back from a game's end for GAME! (0.5s frames)
FINAL_STOCK_ALREADY_FOUND_SECS = 8.0  # a loss this close before GAME! is the final stock
FINAL_STOCK_BLANK_CHECK_FRAMES = 4  # frames after GAME! checked for a blank damage display (2s)
FINAL_STOCK_WINDOW_SECS = 6.0  # a loss this close to a game's end is its final stock (no respawn follows)


class GameStateDetector:
    """Detects game states from video frames using damage tracking.

    The detector works by:
    1. Reading damage percentages from each frame via OCR
    2. Detecting significant damage increases (hits)
    3. Tracking state transitions based on who got hit
    4. Using a reset timer to return to neutral
    5. Optionally confirming stock losses with Gemini Vision API

    Attributes:
        hit_threshold: Minimum damage increase to count as a hit (filters self-damage)
        neutral_reset_time: Seconds without damage before returning to neutral
        player_perspective: Which player to analyze (1 or 2)
        use_gemini_stock_detection: Whether to use Gemini for stock loss confirmation
        gemini_api_key: API key for Gemini (uses env var if not provided)
    """

    def __init__(
        self,
        player_perspective: int = 1,
        hit_threshold: float = 4.0,
        neutral_reset_time: float = 1.5,
        use_gemini_stock_detection: bool = False,
        use_smart_gemini: bool = True,
        gemini_api_key: str | None = None,
        use_scene_classification: bool = True,
        use_parallel_ocr: bool = False,  # Disabled by default - pool creation overhead
        ocr_workers: int = 4,
    ):
        """Initialize the detector.

        Args:
            player_perspective: Which player to analyze (1 or 2)
            hit_threshold: Minimum damage increase to count as a hit
            neutral_reset_time: Seconds without damage to return to neutral.
                Used as fallback when scene classification is unavailable.
            use_gemini_stock_detection: Enable FULL Gemini detection (check every frame).
                More accurate but highest cost (~$0.0001 per frame).
            use_smart_gemini: Enable SMART Gemini detection (default True).
                Uses Gemini only for uncertain situations:
                - Low-percent kills (damage drops but was below 50% threshold)
                - GAME! screens (final stock, no damage reset after)
                Cost: ~$0.0001 per uncertain frame (typically 1-5 per game).
            gemini_api_key: Gemini API key. If not provided, uses GEMINI_API_KEY
                environment variable.
            use_scene_classification: Enable ML-based scene classification for
                position-based neutral reset. When both players are grounded,
                returns to neutral immediately instead of waiting for timeout.
            use_parallel_ocr: Enable parallel OCR processing for faster damage
                reading. Uses multiprocessing to distribute OCR across workers.
            ocr_workers: Number of parallel OCR workers (default 4).
        """
        self.player_perspective = player_perspective
        self.hit_threshold = hit_threshold
        self.neutral_reset_time = neutral_reset_time
        self.use_gemini_stock_detection = use_gemini_stock_detection
        self.use_smart_gemini = use_smart_gemini
        self.gemini_api_key = gemini_api_key or os.environ.get("GEMINI_API_KEY")
        self.use_scene_classification = use_scene_classification
        self.use_parallel_ocr = use_parallel_ocr
        self.ocr_workers = ocr_workers

        # Import scene classifier if enabled
        self._scene_classifier = None
        if self.use_scene_classification:
            try:
                from runitback.cv.scene_classifier import SceneClassifier
                self._scene_classifier = SceneClassifier()
                if self._scene_classifier.available:
                    logger.info("Scene classification enabled for position-based neutral reset")
                else:
                    logger.warning("Scene classifier model not available, falling back to time-based reset")
                    self._scene_classifier = None
            except ImportError as e:
                logger.warning(f"Could not import SceneClassifier: {e}")
                self._scene_classifier = None

        # Import stock counter detector if any Gemini mode is enabled
        self._stock_counter_tracker = None
        if self.use_gemini_stock_detection or self.use_smart_gemini:
            try:
                from runitback.cv.stock_counter_detector import StockCounterTracker
                self._stock_counter_tracker = StockCounterTracker(use_gemini=True)
                if self.use_gemini_stock_detection:
                    logger.info("Full Gemini stock counter detection enabled")
                elif self.use_smart_gemini:
                    logger.info("Smart Gemini stock detection enabled (uncertain situations only)")
            except ImportError as e:
                logger.warning(f"Could not import StockCounterTracker: {e}")
                self.use_gemini_stock_detection = False
                self.use_smart_gemini = False

    def detect_states(
        self,
        frames: list,
        frame_interval: float = 0.5,
        game_end_times: list[float] | None = None,
        game_start_times: list[float] | None = None,
    ) -> GameStateAnalysis:
        """Detect game states from a list of frames.

        Args:
            frames: List of Frame objects (with .image and .timestamp)
            frame_interval: Time between frames in seconds
            game_end_times: Optional list of known game end timestamps (from CLI game detection).
                If provided, smart Gemini will check these times for GAME! screens
                to detect final stock losses.
            game_start_times: Optional list of known game start timestamps.
                If provided, stock loss detection will be skipped for a few seconds
                after each game starts (to avoid false positives from GO! screen).

        Returns:
            GameStateAnalysis with detected segments
        """
        if not frames:
            return GameStateAnalysis(
                player_perspective=self.player_perspective,
                neutral_segments=[],
                advantage_segments=[],
                disadvantage_segments=[],
                frame_states=[],
            )

        # Store game times for use in smart Gemini postprocessing
        self._game_end_times = game_end_times or []
        self._game_start_times = game_start_times or []

        # Reset stock counter tracker for new analysis
        if self._stock_counter_tracker:
            self._stock_counter_tracker.reset()

        # Extract damage values from each frame
        frame_states = self._extract_frame_states(frames)

        # Detect state transitions (pass frames for Gemini detection)
        self._detect_state_transitions(frame_states, frames)

        # Merge consecutive frames into segments
        segments = self._build_segments(frame_states)

        # Filter segments to only include those within game boundaries
        if self._game_start_times and self._game_end_times:
            segments = self._filter_segments_by_game_bounds(segments)

        return GameStateAnalysis(
            player_perspective=self.player_perspective,
            neutral_segments=[s for s in segments if s.state == GameState.NEUTRAL],
            advantage_segments=[s for s in segments if s.state == GameState.ADVANTAGE],
            disadvantage_segments=[s for s in segments if s.state == GameState.DISADVANTAGE],
            frame_states=frame_states,
        )

    def _is_within_game_bounds(self, timestamp: float) -> bool:
        """Check if a timestamp falls within any game's boundaries.

        Args:
            timestamp: The timestamp to check

        Returns:
            True if within game bounds, False if outside (or no bounds defined)
        """
        if not self._game_start_times or not self._game_end_times:
            # No bounds defined - consider all frames as within bounds
            return True

        # Check if timestamp is within any game interval
        for start, end in zip(self._game_start_times, self._game_end_times):
            if start <= timestamp <= end:
                return True
        return False

    def _extract_frame_states(self, frames: list) -> list[FrameState]:
        """Extract damage percentages, stock information, and scene state from frames.

        Uses parallel OCR when enabled and skips frames outside game boundaries
        for performance optimization.

        Args:
            frames: List of Frame objects

        Returns:
            List of FrameState with damage values, stock counts, and scene state
        """
        frame_states: list[FrameState] = []

        # Batch scene classification for efficiency
        scene_states = []
        if self._scene_classifier:
            images = [f.image for f in frames]
            classifications = self._scene_classifier.classify_batch(images)
            scene_states = [c.state.value for c in classifications]
            logger.info(f"Classified {len(scene_states)} frames with scene classifier")

        # Option 1: Identify which frames are within game boundaries
        # Skip OCR for frames outside game bounds to save processing time
        frames_to_ocr: list[tuple[int, np.ndarray, np.ndarray]] = []  # (index, p1_roi, p2_roi)
        frames_outside_bounds = 0

        for i, frame in enumerate(frames):
            if self._is_within_game_bounds(frame.timestamp):
                p1_roi = get_roi(frame.image, P1_DAMAGE_ROI)
                p2_roi = get_roi(frame.image, P2_DAMAGE_ROI)
                frames_to_ocr.append((i, p1_roi, p2_roi))
            else:
                frames_outside_bounds += 1

        if frames_outside_bounds > 0:
            logger.info(f"Skipping OCR for {frames_outside_bounds} frames outside game boundaries")

        # Option 5: Process OCR in parallel if enabled and we have enough frames
        ocr_results: dict[int, tuple[float | None, float, float | None, float]] = {}

        if self.use_parallel_ocr and len(frames_to_ocr) >= 4:
            # Collect all ROIs for parallel processing
            p1_rois = [roi[1] for roi in frames_to_ocr]
            p2_rois = [roi[2] for roi in frames_to_ocr]

            logger.info(f"Processing {len(frames_to_ocr)} frames with parallel OCR ({self.ocr_workers} workers)")

            # Process P1 and P2 damage ROIs in parallel batches
            p1_results = read_damage_batch_parallel(p1_rois, num_workers=self.ocr_workers)
            p2_results = read_damage_batch_parallel(p2_rois, num_workers=self.ocr_workers)

            # Map results back to frame indices
            for idx, (frame_idx, _, _) in enumerate(frames_to_ocr):
                p1_damage, p1_conf = p1_results[idx]
                p2_damage, p2_conf = p2_results[idx]
                ocr_results[frame_idx] = (p1_damage, p1_conf, p2_damage, p2_conf)
        else:
            # Sequential OCR processing (for small batches or when parallel is disabled)
            for frame_idx, p1_roi, p2_roi in frames_to_ocr:
                p1_damage, p1_conf = read_damage_percentage(p1_roi)
                p2_damage, p2_conf = read_damage_percentage(p2_roi)
                ocr_results[frame_idx] = (p1_damage, p1_conf, p2_damage, p2_conf)

        # Build frame states from results
        for i, frame in enumerate(frames):
            # Get scene state if available
            scene_state = scene_states[i] if scene_states else None

            # Get OCR results if this frame was processed
            if i in ocr_results:
                p1_damage, p1_conf, p2_damage, p2_conf = ocr_results[i]

                # Detect stock counts from HUD stock icons
                p1_stocks, p2_stocks = detect_stock_counts(frame.image)

                # Log damage readings periodically for debugging
                if i % 20 == 0:  # Every 10 seconds at 0.5s intervals
                    logger.debug(
                        f"Frame {i} ({frame.timestamp:.1f}s): "
                        f"P1={p1_damage}% (conf={p1_conf:.2f}), "
                        f"P2={p2_damage}% (conf={p2_conf:.2f}), "
                        f"scene={scene_state}"
                    )

                # Log stock counts periodically for debugging
                if i % 20 == 0:
                    logger.debug(
                        f"Frame {i} ({frame.timestamp:.1f}s): "
                        f"Stock counts: P1={p1_stocks}, P2={p2_stocks}"
                    )
            else:
                # Frame outside game bounds - no OCR performed
                p1_damage = None
                p2_damage = None
                p1_stocks = None
                p2_stocks = None

            frame_states.append(
                FrameState(
                    timestamp=frame.timestamp,
                    frame_index=i,
                    p1_damage=p1_damage,
                    p2_damage=p2_damage,
                    p1_stocks=p1_stocks,
                    p2_stocks=p2_stocks,
                    state=GameState.UNKNOWN,
                    scene_state=scene_state,
                    p1_damage_read=p1_damage,
                    p2_damage_read=p2_damage,
                )
            )

        self._track_damage(frame_states)
        return frame_states

    @staticmethod
    def _track_damage(frame_states: list[FrameState]) -> None:
        """Set each frame's damage from the reads of the whole series.

        Reads that cannot be the damage on screen are dropped (ISSUE-029), then a
        frame with no read takes the last value, for a limited time (ISSUE-030).
        The reads themselves stay in `p1_damage_read` and `p2_damage_read`.
        """
        for player in ("p1", "p2"):
            reads = [getattr(fs, f"{player}_damage_read") for fs in frame_states]
            if REJECT_IMPOSSIBLE_READS:
                reads = reject_impossible_reads(reads)
            for fs, value in zip(frame_states, carry_forward(reads, MAX_CARRIED_FRAMES)):
                setattr(fs, f"{player}_damage", value)
                # Visible means a damage value is known for the frame
                setattr(fs, f"{player}_visible", value is not None)

    def _detect_state_transitions(
        self, frame_states: list[FrameState], frames: list | None = None
    ) -> None:
        """Detect state transitions based on damage changes.

        Modifies frame_states in place to set the state attribute.

        Args:
            frame_states: List of FrameState to analyze
            frames: Optional list of Frame objects (for Gemini stock detection)
        """
        if not frame_states:
            return

        # Start in neutral
        current_state = GameState.NEUTRAL
        last_hit_time: float | None = None

        # Track previous damage values
        prev_p1_damage: float | None = None
        prev_p2_damage: float | None = None


        # Track last stock loss time to prevent duplicate detections
        last_p1_stock_loss_time: float | None = None
        last_p2_stock_loss_time: float | None = None
        STOCK_LOSS_COOLDOWN = 10.0  # Seconds before another stock loss can be detected for same player

        # Track consecutive low-damage frames to confirm stock loss
        # (helps filter OCR noise where damage briefly reads as 0)
        p1_low_damage_frames = 0
        p2_low_damage_frames = 0
        p1_high_damage_before_low: float | None = None  # Damage before low streak started
        p2_high_damage_before_low: float | None = None
        CONFIRM_FRAMES = 3  # Require 3 consecutive low frames (1.5 seconds at 0.5s interval)
        MIN_KILL_DAMAGE = 50  # Minimum damage before stock loss is plausible (filters OCR noise)
        LOW_PERCENT_KILL_THRESHOLD = 15  # Damage drop to 0 from this range triggers smart Gemini

        # Track respawn detection for proactive stock loss detection
        # When scene classifier detects 'respawning', it's a strong signal of stock loss
        # even if OCR didn't catch the damage reset properly
        p1_in_respawn = False
        p2_in_respawn = False
        p1_damage_before_respawn: float | None = None
        p2_damage_before_respawn: float | None = None

        # Track uncertain situations for smart Gemini
        # These are frame indices where we'll later check with Gemini
        # (frame index, player, damage before the drop) for possible low-percent kills
        uncertain_low_percent_kills: list[tuple[int, int, float]] = []
        uncertain_respawn_frames: list[int] = []  # Frames where respawn seen but no stock loss attributed

        # Track maximum damage seen to handle OCR noise
        # This prevents losing track of high damage when OCR has intermediate errors
        p1_recent_max_damage: float = 0.0
        p2_recent_max_damage: float = 0.0

        # Track consecutive frames with None damage (game transition detection)
        # When we see many None frames in a row, it means we're in a game transition
        # (character select, results screen, etc.) and should reset state
        consecutive_none_frames = 0
        GAME_TRANSITION_THRESHOLD = 10  # 5 seconds of None damage = game transition
        in_game_transition = False  # Track if we're in a transition period

        # Max stocks per player per game (enforced in _enforce_stock_loss_limit)
        MAX_STOCKS_PER_PLAYER = 3

        # Build frame lookup for Gemini detection
        frame_by_index = {}
        if frames and self.use_gemini_stock_detection:
            frame_by_index = {i: f for i, f in enumerate(frames)}

        for fs in frame_states:
            # Detect game transitions by counting consecutive frames with no damage reading
            if fs.p1_damage is None and fs.p2_damage is None:
                consecutive_none_frames += 1
                if consecutive_none_frames >= GAME_TRANSITION_THRESHOLD:
                    if not in_game_transition:
                        logger.debug(f"Game transition detected at {fs.timestamp:.1f}s (resetting state)")
                    in_game_transition = True
                    # Reset tracking state for new game
                    p1_recent_max_damage = 0.0
                    p2_recent_max_damage = 0.0
                    p1_low_damage_frames = 0
                    p2_low_damage_frames = 0
                    p1_high_damage_before_low = None
                    p2_high_damage_before_low = None
            else:
                # Only exit transition mode after we see BOTH players with valid damage
                # This prevents false positives from intermittent OCR during transitions
                if in_game_transition:
                    if fs.p1_damage is not None and fs.p2_damage is not None:
                        in_game_transition = False
                        consecutive_none_frames = 0
                        logger.debug(f"Game transition ended at {fs.timestamp:.1f}s")
                else:
                    consecutive_none_frames = 0

            # Calculate damage deltas
            p1_delta = 0.0
            p2_delta = 0.0

            # Detect stock losses using multiple methods:
            # 1. PRIMARY: Stock splash screen (shows "X-Y" when stock is lost)
            # 2. FALLBACK: Damage reset detection (damage goes to 0)
            p1_stock_loss = False
            p2_stock_loss = False

            # Detect stock losses using damage reset as primary indicator
            # When a player loses a stock, their damage resets to 0%
            # Require consecutive low damage frames to filter OCR noise
            cooldown_p1_ok = (
                last_p1_stock_loss_time is None or
                fs.timestamp - last_p1_stock_loss_time >= STOCK_LOSS_COOLDOWN
            )
            cooldown_p2_ok = (
                last_p2_stock_loss_time is None or
                fs.timestamp - last_p2_stock_loss_time >= STOCK_LOSS_COOLDOWN
            )

            # Update recent max damage tracking
            # Only update when damage is reasonably high (>10%) and below 200% (filter OCR errors)
            if fs.p1_damage is not None and 10 < fs.p1_damage < 200:
                p1_recent_max_damage = max(p1_recent_max_damage, fs.p1_damage)
            if fs.p2_damage is not None and 10 < fs.p2_damage < 200:
                p2_recent_max_damage = max(p2_recent_max_damage, fs.p2_damage)

            # Track P1 low damage frames and remember high damage before the streak
            # Stock loss resets damage to exactly 0%, so only count frames at 0-2%
            # (allowing small OCR variance like "1%" when it should be "0%")
            if fs.p1_damage is not None and fs.p1_damage <= 2:
                if p1_low_damage_frames == 0:
                    # Use recent max damage instead of just prev_p1_damage
                    # This handles cases where OCR had errors between high and low
                    p1_high_damage_before_low = p1_recent_max_damage
                p1_low_damage_frames += 1
            else:
                p1_low_damage_frames = 0
                p1_high_damage_before_low = None
                # Don't decay max here - keep tracking max until stock loss is confirmed
                # Max will be reset after stock loss detection

            # Track P2 low damage frames and remember high damage before the streak
            # Stock loss resets damage to exactly 0%, so only count frames at 0-2%
            if fs.p2_damage is not None and fs.p2_damage <= 2:
                if p2_low_damage_frames == 0:
                    # Use recent max damage instead of just prev_p2_damage
                    p2_high_damage_before_low = p2_recent_max_damage
                p2_low_damage_frames += 1
            else:
                p2_low_damage_frames = 0
                p2_high_damage_before_low = None
                # Don't decay max here - keep tracking max until stock loss is confirmed

            # Check if this is a game transition (both players reset to 0% from HIGH damage)
            # This happens between games and should NOT be counted as a stock loss
            # Both players must have had significant damage (>= MIN_KILL_DAMAGE) before resetting
            # to distinguish from game start (where one player may have been at 0% the whole time)
            both_reset = (p1_low_damage_frames >= CONFIRM_FRAMES and
                          p2_low_damage_frames >= CONFIRM_FRAMES and
                          p1_high_damage_before_low is not None and
                          p2_high_damage_before_low is not None and
                          p1_high_damage_before_low >= MIN_KILL_DAMAGE and
                          p2_high_damage_before_low >= MIN_KILL_DAMAGE)

            # Skip stock loss detection entirely during game transitions
            # Also skip near game starts (avoid GO! screen false positives)
            if in_game_transition or self._is_near_game_start(fs.timestamp):
                fs.state = current_state
                continue

            # P1 stock loss: confirm only after consecutive low damage frames
            # and only if damage was high enough before the low streak
            # MIN_KILL_DAMAGE filters OCR noise (e.g., 62% misread as 3%)
            # Note: We detect ALL potential stock losses here and filter to max 3 per game later
            # This ensures we keep the most confident detections, not just the first 3
            if (p1_low_damage_frames == CONFIRM_FRAMES and
                p1_high_damage_before_low is not None and
                p1_high_damage_before_low >= MIN_KILL_DAMAGE and cooldown_p1_ok and
                not both_reset):
                p1_stock_loss = True
                last_p1_stock_loss_time = fs.timestamp
                # Reset recent max after stock loss (player starts fresh)
                p1_recent_max_damage = 0.0
                logger.debug(
                    f"P1 stock loss detected (damage reset): "
                    f"{p1_high_damage_before_low:.0f}% -> low at {fs.timestamp:.1f}s"
                )
            # SMART GEMINI: Check for low-percent kills (damage dropped but was below MIN_KILL_DAMAGE)
            elif (p1_low_damage_frames == CONFIRM_FRAMES and
                  p1_high_damage_before_low is not None and
                  LOW_PERCENT_KILL_THRESHOLD <= p1_high_damage_before_low < MIN_KILL_DAMAGE and
                  cooldown_p1_ok and not both_reset):
                # Possible low-percent kill - mark for Gemini check
                uncertain_low_percent_kills.append((fs.frame_index, 1, p1_high_damage_before_low))
                logger.debug(
                    f"P1 uncertain low-percent kill: {p1_high_damage_before_low:.0f}% -> low at "
                    f"{fs.timestamp:.1f}s (will check with Gemini)"
                )

            # P2 stock loss: confirm only after consecutive low damage frames
            # and only if damage was high enough before the low streak
            if (p2_low_damage_frames == CONFIRM_FRAMES and
                p2_high_damage_before_low is not None and
                p2_high_damage_before_low >= MIN_KILL_DAMAGE and cooldown_p2_ok and
                not both_reset):
                p2_stock_loss = True
                last_p2_stock_loss_time = fs.timestamp
                # Reset recent max after stock loss (player starts fresh)
                p2_recent_max_damage = 0.0
                logger.debug(
                    f"P2 stock loss detected (damage reset): "
                    f"{p2_high_damage_before_low:.0f}% -> low at {fs.timestamp:.1f}s"
                )
            # SMART GEMINI: Check for low-percent kills (damage dropped but was below MIN_KILL_DAMAGE)
            elif (p2_low_damage_frames == CONFIRM_FRAMES and
                  p2_high_damage_before_low is not None and
                  LOW_PERCENT_KILL_THRESHOLD <= p2_high_damage_before_low < MIN_KILL_DAMAGE and
                  cooldown_p2_ok and not both_reset):
                # Possible low-percent kill - mark for Gemini check
                uncertain_low_percent_kills.append((fs.frame_index, 2, p2_high_damage_before_low))
                logger.debug(
                    f"P2 uncertain low-percent kill: {p2_high_damage_before_low:.0f}% -> low at "
                    f"{fs.timestamp:.1f}s (will check with Gemini)"
                )

            # If both reset at same time, log it as game transition
            if both_reset and p1_low_damage_frames == CONFIRM_FRAMES:
                logger.debug(f"Game transition detected at {fs.timestamp:.1f}s (both players reset to 0%)")

            # RESPAWN-BASED STOCK LOSS DETECTION
            # The scene classifier detecting 'respawning' is a strong signal of stock loss
            # This catches cases where OCR misreads damage during death animation
            # (e.g., reads 50% instead of 0% during the kill explosion)
            # Note: Both players CAN respawn at the same time (trade kills)
            # Note: 0% kills (gimps, stage spikes) won't be caught here - requires Gemini
            if fs.scene_state == "respawning":
                # Player is on respawn platform - record damage at respawn start
                # We track both players and use damage drop to determine who died

                # Check P1 respawn
                if not p1_in_respawn and cooldown_p1_ok and not p1_stock_loss:
                    p1_in_respawn = True
                    p1_damage_before_respawn = p1_recent_max_damage

                # Check P2 respawn
                if not p2_in_respawn and cooldown_p2_ok and not p2_stock_loss:
                    p2_in_respawn = True
                    p2_damage_before_respawn = p2_recent_max_damage
            else:
                # Not in respawn state - check if we just exited a respawn
                # Use damage drop to determine which player(s) lost a stock
                # Both can lose stocks on trades

                # A player with no damage value (no read for longer than a value is
                # carried, ISSUE-030) has not been seen to drop: no loss from this check.
                current_p1_damage = fs.p1_damage if fs.p1_damage is not None else float("inf")
                current_p2_damage = fs.p2_damage if fs.p2_damage is not None else float("inf")

                # Calculate damage drops - a real stock loss shows significant drop
                p1_drop = (p1_damage_before_respawn or 0) - current_p1_damage
                p2_drop = (p2_damage_before_respawn or 0) - current_p2_damage

                # Require meaningful damage drop to filter false positives
                # This won't catch 0% kills but handles 99%+ of cases
                MIN_DAMAGE_DROP = 20

                # P1 respawn check
                if p1_in_respawn and cooldown_p1_ok and not p1_stock_loss:
                    p1_lost_stock = (p1_damage_before_respawn is not None and
                                    current_p1_damage < 20 and
                                    p1_drop >= MIN_DAMAGE_DROP)

                    if p1_lost_stock:
                        p1_stock_loss = True
                        last_p1_stock_loss_time = fs.timestamp
                        p1_recent_max_damage = 0.0
                        logger.debug(
                            f"P1 stock loss detected (respawn): {p1_damage_before_respawn:.0f}% -> "
                            f"{current_p1_damage:.0f}% at {fs.timestamp:.1f}s (drop={p1_drop:.0f}%)"
                        )

                p1_in_respawn = False
                p1_damage_before_respawn = None

                # P2 respawn check
                if p2_in_respawn and cooldown_p2_ok and not p2_stock_loss:
                    p2_lost_stock = (p2_damage_before_respawn is not None and
                                    current_p2_damage < 20 and
                                    p2_drop >= MIN_DAMAGE_DROP)

                    if p2_lost_stock:
                        p2_stock_loss = True
                        last_p2_stock_loss_time = fs.timestamp
                        p2_recent_max_damage = 0.0
                        logger.debug(
                            f"P2 stock loss detected (respawn): {p2_damage_before_respawn:.0f}% -> "
                            f"{current_p2_damage:.0f}% at {fs.timestamp:.1f}s (drop={p2_drop:.0f}%)"
                        )

                # SMART GEMINI: If respawn was detected but no stock loss attributed,
                # mark for Gemini check (catches 0% kills, gimps, etc.)
                saw_respawn = p1_in_respawn or p2_in_respawn
                if saw_respawn and not p1_stock_loss and not p2_stock_loss:
                    uncertain_respawn_frames.append(fs.frame_index)
                    logger.debug(
                        f"Uncertain respawn at {fs.timestamp:.1f}s - no stock loss attributed "
                        f"(P1: {p1_damage_before_respawn}% -> {current_p1_damage}%, "
                        f"P2: {p2_damage_before_respawn}% -> {current_p2_damage}%)"
                    )

                p2_in_respawn = False
                p2_damage_before_respawn = None

            # GEMINI STOCK COUNTER DETECTION
            # Use Gemini to detect stock counter splash for additional accuracy
            # This catches low-percent kills that damage-reset would miss
            if (self.use_gemini_stock_detection and
                self._stock_counter_tracker is not None and
                fs.frame_index in frame_by_index):

                frame = frame_by_index[fs.frame_index]
                (
                    gemini_p1_lost,
                    gemini_p2_lost,
                    gemini_p1_stocks,
                    gemini_p2_stocks,
                    gemini_is_game_end,
                ) = self._stock_counter_tracker.update(
                    frame.image,
                    fs.timestamp,
                    api_key=self.gemini_api_key,
                )

                # Use Gemini detection if it found a stock loss
                # Note: We detect ALL stock losses here and filter to max 3 per game later
                if gemini_p1_lost and cooldown_p1_ok:
                    if not p1_stock_loss:
                        logger.info(
                            f"P1 stock loss detected by Gemini at {fs.timestamp:.1f}s "
                            f"(stocks: {gemini_p1_stocks})"
                        )
                    p1_stock_loss = True
                    last_p1_stock_loss_time = fs.timestamp
                    p1_recent_max_damage = 0.0

                if gemini_p2_lost and cooldown_p2_ok:
                    if not p2_stock_loss:
                        logger.info(
                            f"P2 stock loss detected by Gemini at {fs.timestamp:.1f}s "
                            f"(stocks: {gemini_p2_stocks})"
                        )
                    p2_stock_loss = True
                    last_p2_stock_loss_time = fs.timestamp
                    p2_recent_max_damage = 0.0

                # Update stock counts from Gemini if available
                if gemini_p1_stocks is not None:
                    fs.p1_stocks = gemini_p1_stocks
                if gemini_p2_stocks is not None:
                    fs.p2_stocks = gemini_p2_stocks

            # Calculate damage deltas for hit detection
            if fs.p1_damage is not None and prev_p1_damage is not None:
                p1_delta = fs.p1_damage - prev_p1_damage
                # Reset delta if damage dropped significantly (stock loss)
                if p1_delta < -20:
                    p1_delta = 0.0

            if fs.p2_damage is not None and prev_p2_damage is not None:
                p2_delta = fs.p2_damage - prev_p2_damage
                # Reset delta if damage dropped significantly (stock loss)
                if p2_delta < -20:
                    p2_delta = 0.0

            # Record stock losses on the frame state
            fs.p1_stock_loss = p1_stock_loss
            fs.p2_stock_loss = p2_stock_loss

            # Stock loss handling:
            # The stock loss is the RESULT of disadvantage (getting combo'd/edgeguarded)
            # So the frame where the stock was lost should remain in advantage/disadvantage
            # Then we transition to neutral for the NEXT frame (respawn)
            if p1_stock_loss or p2_stock_loss:
                # Determine whose advantage/disadvantage this was based on who lost the stock
                if p1_stock_loss:
                    # P1 lost stock = P1 was in disadvantage (opponent took the stock)
                    if self.player_perspective == 1:
                        fs.state = GameState.DISADVANTAGE
                    else:
                        fs.state = GameState.ADVANTAGE
                elif p2_stock_loss:
                    # P2 lost stock = P2 was in disadvantage (player 1 took the stock)
                    if self.player_perspective == 1:
                        fs.state = GameState.ADVANTAGE
                    else:
                        fs.state = GameState.DISADVANTAGE

                # Reset to neutral for the NEXT iteration (respawn state)
                current_state = GameState.NEUTRAL
                last_hit_time = None

                # Update previous damage values
                if fs.p1_damage is not None:
                    prev_p1_damage = fs.p1_damage
                if fs.p2_damage is not None:
                    prev_p2_damage = fs.p2_damage
                continue

            # Determine who got hit
            p1_got_hit = p1_delta >= self.hit_threshold
            p2_got_hit = p2_delta >= self.hit_threshold

            # Determine disadvantage type from scene state
            disadvantage_type = self._get_disadvantage_type(fs.scene_state)

            # State transition logic
            if p1_got_hit and p2_got_hit:
                # Trade - both took damage
                # Brief trade returns to neutral quickly
                last_hit_time = fs.timestamp
                # Keep current state for now (trade doesn't immediately change state)
            elif p1_got_hit:
                # Player 1 got hit
                if self.player_perspective == 1:
                    current_state = GameState.DISADVANTAGE
                else:
                    current_state = GameState.ADVANTAGE
                last_hit_time = fs.timestamp
            elif p2_got_hit:
                # Player 2 got hit
                if self.player_perspective == 1:
                    current_state = GameState.ADVANTAGE
                else:
                    current_state = GameState.DISADVANTAGE
                last_hit_time = fs.timestamp
            else:
                # No significant damage this frame
                # Check if we should return to neutral
                if current_state != GameState.NEUTRAL and last_hit_time is not None:
                    # Position-based reset: both_grounded = return to neutral immediately
                    if fs.scene_state == "both_grounded":
                        current_state = GameState.NEUTRAL
                        last_hit_time = None
                    else:
                        # Fallback: time-based reset when scene classification unavailable
                        time_since_hit = fs.timestamp - last_hit_time
                        if (
                            time_since_hit >= self.neutral_reset_time
                            and fs.p1_visible
                            and fs.p2_visible
                        ):
                            current_state = GameState.NEUTRAL
                            last_hit_time = None

            fs.state = current_state
            fs.disadvantage_type = disadvantage_type if current_state != GameState.NEUTRAL else DisadvantageType.UNKNOWN

            # Update previous damage values
            if fs.p1_damage is not None:
                prev_p1_damage = fs.p1_damage
            if fs.p2_damage is not None:
                prev_p2_damage = fs.p2_damage

        # SMART GEMINI POST-PROCESSING
        # Check uncertain situations with Gemini Vision API
        if self.use_smart_gemini and self._stock_counter_tracker and frames:
            self._smart_gemini_postprocess(
                frame_states, frames, uncertain_low_percent_kills, uncertain_respawn_frames
            )

        # FINAL STOCKS WITHOUT GEMINI (ISSUE-005)
        # A game's last stock has no respawn or damage reset after it, so the passes
        # above cannot see it. With a key, the Gemini post-pass finds the GAME! screen;
        # without one, find it with the local detector instead.
        if not self.gemini_api_key and frames:
            self._detect_final_stocks_locally(frame_states, frames)

        # FINAL VALIDATION: Enforce max 3 stock losses per player per game
        # This catches any excess stock losses added by Smart Gemini postprocessing
        self._enforce_stock_loss_limit(frame_states, MAX_STOCKS_PER_PLAYER)

    def _is_near_game_start(self, timestamp: float, cooldown: float = 5.0) -> bool:
        """Check if timestamp is within cooldown period after a game start.

        Args:
            timestamp: The timestamp to check
            cooldown: Seconds after game start to skip (default 5 seconds)

        Returns:
            True if timestamp is too close to a game start
        """
        if not hasattr(self, '_game_start_times') or not self._game_start_times:
            return False

        for start_time in self._game_start_times:
            # Skip frames within cooldown seconds after game start
            if 0 <= timestamp - start_time < cooldown:
                return True
        return False

    def _get_current_game_index(self, timestamp: float) -> int:
        """Get the game index (0-based) for a given timestamp.

        Args:
            timestamp: The timestamp to check

        Returns:
            Game index (0, 1, 2, etc.) or -1 if not within any game
        """
        if not self._game_start_times or not self._game_end_times:
            # No game boundaries - treat as single game (index 0)
            return 0

        for i, (start, end) in enumerate(zip(self._game_start_times, self._game_end_times)):
            if start <= timestamp <= end:
                return i
        return -1

    def _verify_stock_loss_with_respawn(
        self, frame_states: list[FrameState], loss_timestamp: float, game_end_time: float
    ) -> bool:
        """Verify a stock loss by checking for respawn detection nearby.

        After a real stock loss, the player respawns on the invincibility platform.
        The scene classifier should detect 'respawning' within a window around
        the stock loss detection time.

        Note: Due to timing differences between damage-reset detection and
        visual respawn, we check a window from 2s before to 5s after the
        stock loss timestamp.

        For game-ending stock losses (near game end), we skip this check since
        there's no respawn after the final stock.

        Args:
            frame_states: List of FrameState with scene classifications
            loss_timestamp: Timestamp of the detected stock loss
            game_end_time: End time of the current game

        Returns:
            True if the stock loss is verified (respawn found or game-ending)
        """
        # If this is near the end of the game (within 6s), it's likely the game-ending stock
        # Don't require respawn verification for game-ending kills
        # Using 6s to account for timing variations and edge cases (5s was too tight)
        if game_end_time - loss_timestamp <= FINAL_STOCK_WINDOW_SECS:
            logger.debug(f"Stock loss at {loss_timestamp:.1f}s is near game end - skipping respawn check")
            return True

        # Look for respawning scene state in a window around the stock loss
        # The window extends from 2s before (damage-reset can lag behind visual)
        # to 5s after (respawn happens after death animation)
        WINDOW_BEFORE = 2.0
        WINDOW_AFTER = 5.0

        for fs in frame_states:
            if fs.timestamp < loss_timestamp - WINDOW_BEFORE:
                continue
            if fs.timestamp > loss_timestamp + WINDOW_AFTER:
                break

            # Check if scene state indicates respawning
            if fs.scene_state == "respawning":
                logger.debug(f"Stock loss at {loss_timestamp:.1f}s verified by respawn at {fs.timestamp:.1f}s")
                return True

        # No respawn detected - this may be a false positive
        logger.debug(f"Stock loss at {loss_timestamp:.1f}s NOT verified (no respawn within window)")
        return False

    def _enforce_stock_loss_limit(
        self, frame_states: list[FrameState], max_stocks: int = 3
    ) -> None:
        """Enforce maximum stock losses per player per game.

        When more than max_stocks losses are detected for a player in a game,
        uses respawn verification to identify false positives. Stock losses
        without a subsequent respawn detection are removed first. If still
        over the limit, keeps the first max_stocks chronologically.

        Args:
            frame_states: List of FrameState to validate (modified in place)
            max_stocks: Maximum stock losses allowed per player per game
        """
        # Build index for quick lookups
        fs_by_idx = {fs.frame_index: fs for fs in frame_states}

        # Collect all stock losses per game (chronologically ordered since frame_states is ordered)
        losses_by_game: dict[int, dict[str, list[tuple[int, float]]]] = {}
        # Structure: {game_idx: {'p1': [(frame_idx, timestamp), ...], 'p2': [...]}}

        for fs in frame_states:
            game_idx = self._get_current_game_index(fs.timestamp)
            if game_idx < 0:
                continue  # Skip frames outside game bounds

            if game_idx not in losses_by_game:
                losses_by_game[game_idx] = {'p1': [], 'p2': []}

            if fs.p1_stock_loss:
                losses_by_game[game_idx]['p1'].append((fs.frame_index, fs.timestamp))

            if fs.p2_stock_loss:
                losses_by_game[game_idx]['p2'].append((fs.frame_index, fs.timestamp))

        # For each game, verify stock losses and remove false positives
        for game_idx, player_losses in losses_by_game.items():
            # Get game end time for this game
            game_end_time = float('inf')
            if self._game_end_times and game_idx < len(self._game_end_times):
                game_end_time = self._game_end_times[game_idx]

            # A game has one final stock: the earliest loss, by either player, in the
            # window before its end. Later ones there are screen changes after GAME!
            # (seen as damage resets), not deaths - so only this one is protected.
            near_end = [
                (timestamp, key, frame_idx)
                for key in ('p1', 'p2')
                for frame_idx, timestamp in player_losses[key]
                if game_end_time - timestamp <= FINAL_STOCK_WINDOW_SECS
            ]
            game_final = min(near_end) if near_end else None

            for player_key in ['p1', 'p2']:
                losses = player_losses[player_key]
                if len(losses) <= max_stocks:
                    continue  # No filtering needed

                # Log warning - detecting more than max stocks indicates potential issues
                timestamps = [f"{ts:.1f}s" for _, ts in losses]
                logger.warning(
                    f"Game {game_idx + 1} {player_key.upper()}: detected {len(losses)} stock losses "
                    f"(max is {max_stocks}). Timestamps: {timestamps}. "
                    f"Using respawn verification to identify false positives."
                )

                # Verify each stock loss using respawn detection
                verified_losses = []
                unverified_losses = []

                for frame_idx, timestamp in losses:
                    if self._verify_stock_loss_with_respawn(frame_states, timestamp, game_end_time):
                        verified_losses.append((frame_idx, timestamp))
                    else:
                        unverified_losses.append((frame_idx, timestamp))

                # Remove unverified losses first (likely false positives)
                for frame_idx, timestamp in unverified_losses:
                    loss_fs = fs_by_idx.get(frame_idx)
                    if loss_fs:
                        if player_key == 'p1':
                            loss_fs.p1_stock_loss = False
                        else:
                            loss_fs.p2_stock_loss = False
                        logger.info(
                            f"Removed {player_key.upper()} stock loss at {timestamp:.1f}s "
                            f"(no respawn detected - likely false positive)"
                        )

                # If still over limit after removing unverified, keep the game's final stock
                # plus the earliest others. The final stock (at the game's end, with no
                # respawn after it) is the most certain loss; keeping only the earliest
                # max_stocks always discarded it whenever earlier false positives filled
                # the cap (ISSUE-016).
                if len(verified_losses) > max_stocks:
                    final_stock = [
                        loss for loss in verified_losses
                        if game_final is not None and game_final[1] == player_key and loss[0] == game_final[2]
                    ]
                    others = [loss for loss in verified_losses if loss not in final_stock]
                    kept = final_stock + others[: max_stocks - len(final_stock)]
                    logger.warning(
                        f"Game {game_idx + 1} {player_key.upper()}: still have {len(verified_losses)} "
                        f"verified stock losses (max is {max_stocks}). Keeping "
                        f"{'the final stock and ' if final_stock else ''}the earliest others."
                    )
                    to_keep = {frame_idx for frame_idx, _ in kept}
                    for frame_idx, timestamp in verified_losses:
                        if frame_idx not in to_keep:
                            loss_fs = fs_by_idx.get(frame_idx)
                            if loss_fs:
                                if player_key == 'p1':
                                    loss_fs.p1_stock_loss = False
                                else:
                                    loss_fs.p2_stock_loss = False
                                logger.debug(
                                    f"Removed excess {player_key.upper()} stock loss at {timestamp:.1f}s "
                                    f"(game {game_idx + 1}, over the {max_stocks}-stock cap)"
                                )

        # Log final stock loss counts
        final_counts: dict[int, dict[str, int]] = {}
        for fs in frame_states:
            game_idx = self._get_current_game_index(fs.timestamp)
            if game_idx < 0:
                continue
            if game_idx not in final_counts:
                final_counts[game_idx] = {'p1': 0, 'p2': 0}
            if fs.p1_stock_loss:
                final_counts[game_idx]['p1'] += 1
            if fs.p2_stock_loss:
                final_counts[game_idx]['p2'] += 1

        for game_idx, counts in sorted(final_counts.items()):
            logger.debug(
                f"Game {game_idx + 1} final stock losses: P1={counts['p1']}, P2={counts['p2']}"
            )

    def _get_disadvantage_type(self, scene_state: str | None) -> DisadvantageType:
        """Map scene state to disadvantage type.

        Args:
            scene_state: Scene classification result (string value of SceneState)

        Returns:
            DisadvantageType based on scene classification
        """
        if scene_state is None:
            return DisadvantageType.UNKNOWN

        # Map scene states to disadvantage types
        # Note: We can't determine WHO is in disadvantage from scene alone
        # That's determined by damage tracking (who took the hit)
        scene_to_disadvantage = {
            # Juggle situations
            "one_airborne": DisadvantageType.JUGGLE,
            "both_airborne": DisadvantageType.JUGGLE,
            # Offstage/edgeguard situations
            "one_offstage": DisadvantageType.OFFSTAGE,
            "both_offstage": DisadvantageType.OFFSTAGE,
            # Ledgetrap situations
            "one_on_ledge": DisadvantageType.LEDGETRAP,
            "both_on_ledge": DisadvantageType.LEDGETRAP,
            # Tech chase situations
            "one_knocked_down": DisadvantageType.TECH_CHASE,
            "both_knocked_down": DisadvantageType.TECH_CHASE,
            # Respawning
            "respawning": DisadvantageType.RESPAWNING,
            # Neutral (shouldn't reach here in disadvantage)
            "both_grounded": DisadvantageType.UNKNOWN,
            "non_gameplay": DisadvantageType.UNKNOWN,
            # Whole-screen classes (2026-11-26). The GAME!/TIME! screen is
            # game_end, no longer part of a respawning run; the final-stock red
            # flash gets no tag of its own (the hit is already counted).
            "pre_game": DisadvantageType.UNKNOWN,
            "game_end": DisadvantageType.UNKNOWN,
            "finishing_blow": DisadvantageType.UNKNOWN,
        }

        return scene_to_disadvantage.get(scene_state, DisadvantageType.UNKNOWN)

    def _smart_gemini_postprocess(
        self,
        frame_states: list[FrameState],
        frames: list,
        uncertain_low_percent_kills: list,
        uncertain_respawn_frames: list[int] | None = None,
    ) -> None:
        """Post-process with Gemini for uncertain stock loss situations.

        Uses Gemini Vision API selectively for:
        1. Low-percent kills that damage-reset missed (below 50% threshold)
        2. Uncertain respawns where no stock loss was attributed (0% kills, gimps)
        3. GAME! screens at the end of each game (final stock has no damage reset)

        Args:
            frame_states: List of FrameState to update
            frames: List of Frame objects with images
            uncertain_low_percent_kills: List of (frame_index, player, damage) tuples
            uncertain_respawn_frames: List of frame indices where respawn was seen
                but no stock loss was attributed to either player
        """
        if uncertain_respawn_frames is None:
            uncertain_respawn_frames = []
        from runitback.cv.stock_counter_detector import detect_stock_counter_gemini

        # Build frame lookup
        frame_by_index = {i: f for i, f in enumerate(frames)}
        fs_by_index = {fs.frame_index: fs for fs in frame_states}

        gemini_calls = 0

        # 1. Check uncertain low-percent kills
        # The stock counter splash appears BEFORE the damage reset (during kill animation)
        # So we need to check frames BEFORE the detection point
        for frame_idx, player, damage in uncertain_low_percent_kills:
            # Skip if near a game start (avoid GO! screen false positives)
            fs = fs_by_index.get(frame_idx)
            if fs and self._is_near_game_start(fs.timestamp):
                logger.debug(f"Skipping uncertain kill at {fs.timestamp:.1f}s (near game start)")
                continue

            # Check frames from 3 seconds before to the detection point
            # Stock counter splash typically appears 1-2 seconds after the kill
            found_kill = False
            for offset in range(-6, 3):  # -3s to +1.5s at 0.5s intervals
                check_idx = frame_idx + offset
                if check_idx not in frame_by_index:
                    continue

                frame = frame_by_index[check_idx]
                detected, p1_stocks, p2_stocks, is_game_end = detect_stock_counter_gemini(
                    frame.image, api_key=self.gemini_api_key
                )
                gemini_calls += 1

                if detected or is_game_end:
                    # Find the best frame to mark the stock loss (use check_idx)
                    check_fs = fs_by_index.get(check_idx)
                    if check_fs:
                        # Skip if near a game start (avoid GO! screen false positives)
                        if self._is_near_game_start(check_fs.timestamp):
                            logger.debug(f"Skipping Gemini detection at {check_fs.timestamp:.1f}s (near game start)")
                            continue

                        if player == 1:
                            check_fs.p1_stock_loss = True
                            logger.info(
                                f"Smart Gemini confirmed P1 low-percent kill "
                                f"({damage:.0f}%) at {check_fs.timestamp:.1f}s"
                            )
                        else:
                            check_fs.p2_stock_loss = True
                            logger.info(
                                f"Smart Gemini confirmed P2 low-percent kill "
                                f"({damage:.0f}%) at {check_fs.timestamp:.1f}s"
                            )
                        found_kill = True
                        break  # Found it, no need to check more frames

            if not found_kill:
                logger.debug(f"Smart Gemini did not confirm low-percent kill at frame {frame_idx}")

        # 2. Check uncertain respawn frames (0% kills, gimps, etc.)
        # These are respawns where we couldn't determine who lost based on damage
        for frame_idx in uncertain_respawn_frames:
            fs = fs_by_index.get(frame_idx)
            if fs and self._is_near_game_start(fs.timestamp):
                logger.debug(f"Skipping uncertain respawn at {fs.timestamp:.1f}s (near game start)")
                continue

            # Check frames around the respawn for stock counter splash
            found_kill = False
            for offset in range(-6, 6):  # -3s to +3s at 0.5s intervals
                check_idx = frame_idx + offset
                if check_idx not in frame_by_index:
                    continue

                frame = frame_by_index[check_idx]
                detected, p1_stocks, p2_stocks, is_game_end = detect_stock_counter_gemini(
                    frame.image, api_key=self.gemini_api_key
                )
                gemini_calls += 1

                if detected or is_game_end:
                    check_fs = fs_by_index.get(check_idx)
                    if check_fs:
                        if self._is_near_game_start(check_fs.timestamp):
                            logger.debug(f"Skipping Gemini detection at {check_fs.timestamp:.1f}s (near game start)")
                            continue

                        # Determine who lost based on stock counts from Gemini
                        # The player with fewer stocks is the one who just lost
                        if p1_stocks is not None and p2_stocks is not None:
                            if p1_stocks < p2_stocks or p1_stocks == 0:
                                check_fs.p1_stock_loss = True
                                logger.info(
                                    f"Smart Gemini confirmed P1 0%/low-percent kill "
                                    f"at {check_fs.timestamp:.1f}s (stocks: P1={p1_stocks}, P2={p2_stocks})"
                                )
                            else:
                                check_fs.p2_stock_loss = True
                                logger.info(
                                    f"Smart Gemini confirmed P2 0%/low-percent kill "
                                    f"at {check_fs.timestamp:.1f}s (stocks: P1={p1_stocks}, P2={p2_stocks})"
                                )
                        elif is_game_end:
                            # GAME! screen but stock counts unclear - infer from damage
                            self._infer_game_end_loser(frame_states, check_idx)
                        found_kill = True
                        break

            if not found_kill:
                logger.debug(f"Smart Gemini did not confirm uncertain respawn at frame {frame_idx}")

        # 3. Detect GAME! screens - check frames near potential game endings
        # A game ends when total detected stock losses reach certain thresholds
        # For a 3-stock game: game ends when one player has lost 3 stocks total
        # We look for the GAME! screen in the frames following the last detected kill
        game_end_candidates = self._find_game_end_candidates(frame_states)

        for end_frame_idx in game_end_candidates:
            # Check frames BEFORE the game end
            # GAME! screen appears 30-60 seconds before the "end timestamp" because
            # the end timestamp includes results screen, character select, etc.
            # The GAME! screen is only visible for ~1-2 seconds, so we need fine granularity
            # Search from -40s to -5s before end, checking every 1s (2 frames)

            for offset in range(-80, 0, 2):  # -40s to 0s, every 1s
                check_idx = end_frame_idx + offset
                if check_idx not in frame_by_index:
                    continue

                # Skip if near a game start (avoid GO! screen false positives)
                check_fs = fs_by_index.get(check_idx)
                if check_fs and self._is_near_game_start(check_fs.timestamp):
                    continue

                frame = frame_by_index[check_idx]
                detected, p1_stocks, p2_stocks, is_game_end = detect_stock_counter_gemini(
                    frame.image, api_key=self.gemini_api_key
                )
                gemini_calls += 1

                if is_game_end:
                    fs = fs_by_index.get(check_idx)
                    if fs:
                        # Determine who lost based on stock counts or previous state
                        if p1_stocks == 0:
                            fs.p1_stock_loss = True
                            logger.info(f"Smart Gemini detected GAME! P1 lost final stock at {fs.timestamp:.1f}s")
                        elif p2_stocks == 0:
                            fs.p2_stock_loss = True
                            logger.info(f"Smart Gemini detected GAME! P2 lost final stock at {fs.timestamp:.1f}s")
                        else:
                            self._infer_game_end_loser(frame_states, check_idx)
                    break  # Found GAME!, move to next game end candidate

        if gemini_calls > 0:
            logger.info(f"Smart Gemini made {gemini_calls} API calls for uncertain situations")

    def _find_game_end_candidates(self, frame_states: list[FrameState]) -> list[int]:
        """Find frame indices that might be near game endings.

        Uses multiple sources:
        1. PRIMARY: Known game end times (from CLI game detection)
        2. FALLBACK: Stock loss patterns and damage gaps

        Returns:
            List of frame indices to check for GAME! screen
        """
        candidates = []

        # PRIMARY: Use known game end times if provided
        # These come from the CLI's detect_games() which uses GO!/GAME! screen detection
        if hasattr(self, '_game_end_times') and self._game_end_times:
            logger.debug(f"Using {len(self._game_end_times)} known game end times for GAME! detection")
            for end_time in self._game_end_times:
                # Find the frame closest to this end time
                closest_idx = None
                closest_diff = float('inf')
                for fs in frame_states:
                    diff = abs(fs.timestamp - end_time)
                    if diff < closest_diff:
                        closest_diff = diff
                        closest_idx = fs.frame_index
                if closest_idx is not None and closest_idx not in candidates:
                    candidates.append(closest_idx)
            return candidates

        # FALLBACK: Use heuristics when no game end times provided
        logger.debug("No game end times provided, using heuristics for GAME! detection")

        # Track stock losses per player within current "game window"
        p1_losses = 0
        p2_losses = 0

        # Track gaps in damage to detect game transitions
        prev_damage_time = 0.0
        GAP_THRESHOLD = 15.0  # Seconds of no damage suggests game transition

        for i, fs in enumerate(frame_states):
            # Check for long gaps (potential game transition/end)
            if fs.timestamp - prev_damage_time > GAP_THRESHOLD:
                # Add the frame BEFORE the gap as a potential game end
                if i > 0 and frame_states[i-1].frame_index not in candidates:
                    candidates.append(frame_states[i-1].frame_index)
                # Reset per-game stock counts for new game
                p1_losses = 0
                p2_losses = 0

            # Track damage changes
            if fs.p1_damage is not None and fs.p1_damage > 5:
                prev_damage_time = fs.timestamp
            if fs.p2_damage is not None and fs.p2_damage > 5:
                prev_damage_time = fs.timestamp

            # Track stock losses
            if fs.p1_stock_loss:
                p1_losses += 1
                # After 2 losses in current game, check for potential GAME!
                if p1_losses >= 2 and fs.frame_index not in candidates:
                    candidates.append(fs.frame_index)

            if fs.p2_stock_loss:
                p2_losses += 1
                if p2_losses >= 2 and fs.frame_index not in candidates:
                    candidates.append(fs.frame_index)

        # Also check the very end of the video
        if frame_states:
            last_fs = frame_states[-1]
            if last_fs.frame_index not in candidates:
                candidates.append(last_fs.frame_index)

        return candidates

    def _detect_final_stocks_locally(self, frame_states: list[FrameState], frames: list) -> None:
        """Detect each game's final stock loss from the GAME! screen, without Gemini.

        For each known game end, searches backwards for the GAME! screen with the
        local colour detector, then infers who lost from the damage and stock losses
        before it. Skips a game if its final stock was already detected, or if the
        loser cannot be determined (rather than guessing).

        Args:
            frame_states: All frame states (stock losses are set in place)
            frames: Frame objects with images, in the same order as frame_states
        """
        frame_by_index = dict(enumerate(frames))
        fs_by_index = {fs.frame_index: fs for fs in frame_states}

        for end_idx in self._find_game_end_candidates(frame_states):
            # The CLI's game end is ~5s after GAME!; search back up to 40s, nearest first.
            game_idx = None
            for check_idx in range(end_idx, end_idx - FINAL_STOCK_SEARCH_FRAMES, -1):
                check_fs = fs_by_index.get(check_idx)
                frame = frame_by_index.get(check_idx)
                if check_fs is None or frame is None or self._is_near_game_start(check_fs.timestamp):
                    continue
                if detect_game_screen(frame.image):
                    game_idx = check_idx
                    break
            if game_idx is None:
                logger.debug(f"No GAME! screen found before frame {end_idx}; final stock not inferred")
                continue

            # GAME! spans several frames; step back to its first one.
            while game_idx - 1 in frame_by_index and detect_game_screen(frame_by_index[game_idx - 1].image):
                game_idx -= 1

            # Already caught by the damage-reset or respawn logic - don't double count.
            # A loss just before GAME! is the final stock only if it is the loser's:
            # the other player can lose a stock seconds before the game ends (ISSUE-031).
            game_time = fs_by_index[game_idx].timestamp
            loser = self._loser_from_blank_damage(frame_by_index, game_idx)
            recent = [
                fs for fs in frame_states
                if game_time - FINAL_STOCK_ALREADY_FOUND_SECS <= fs.timestamp <= game_time + 1.0
            ]
            if any(
                (fs.p1_stock_loss and loser != 2) or (fs.p2_stock_loss and loser != 1)
                for fs in recent
            ):
                logger.debug(f"Final stock before GAME! at {game_time:.1f}s already detected")
                continue

            if loser is not None:
                fs = fs_by_index[game_idx]
                if loser == 1:
                    fs.p1_stock_loss = True
                else:
                    fs.p2_stock_loss = True
                logger.info(f"P{loser} lost final stock at {fs.timestamp:.1f}s (damage display blank at GAME!)")
            else:
                self._infer_game_end_loser(frame_states, game_idx, default_to_p1=False)

    def _loser_from_blank_damage(self, frame_by_index: dict[int, Any], game_idx: int) -> int | None:
        """Identify the final-stock loser from whose damage display is blank at GAME!.

        When a game ends, the loser's damage number disappears (only their name tag
        remains) while the winner's stays on screen. Checks several frames just
        after GAME! and returns the player whose display is blank in more of them.
        Measured 11 right, 0 wrong, 3 undecided on the 14 game endings in the
        benchmark sets (October 23, 2026).

        Returns:
            1 or 2, or None if no frame gives a clear answer.
        """
        p1_lost = p2_lost = 0
        for offset in range(1, FINAL_STOCK_BLANK_CHECK_FRAMES + 1):
            frame = frame_by_index.get(game_idx + offset)
            if frame is None:
                continue
            p1_digits = has_damage_digits(get_roi(frame.image, P1_DAMAGE_ROI))
            p2_digits = has_damage_digits(get_roi(frame.image, P2_DAMAGE_ROI))
            if p1_digits is False and p2_digits is True:
                p1_lost += 1
            elif p2_digits is False and p1_digits is True:
                p2_lost += 1

        if p1_lost > p2_lost:
            return 1
        if p2_lost > p1_lost:
            return 2
        return None

    def _infer_game_end_loser(
        self, frame_states: list[FrameState], game_end_idx: int, default_to_p1: bool = True
    ) -> None:
        """Infer who lost the game when GAME! is detected but stocks are unclear.

        Uses multiple signals to determine the loser:
        1. Who had higher damage right before the GAME! (they were about to die)
        2. If damage is similar, look at stock loss patterns within this game

        Args:
            frame_states: All frame states
            game_end_idx: Frame index where GAME! was detected
            default_to_p1: When neither signal decides, mark P1 (the Gemini path's
                historical behaviour). The local path passes False and skips instead.
        """
        # Find the frame state at the game end
        fs = next((f for f in frame_states if f.frame_index == game_end_idx), None)
        if not fs:
            return

        # Look at damage values in the frames just BEFORE the GAME! screen
        # The player with higher damage was about to die
        p1_damage_before = 0.0
        p2_damage_before = 0.0

        # Check up to 10 frames (5 seconds) before the GAME! screen
        for check_fs in reversed(frame_states):
            if check_fs.frame_index >= game_end_idx:
                continue
            if check_fs.frame_index < game_end_idx - 10:
                break
            # Get the last known damage values (ignore obviously bad OCR readings > 200%)
            if check_fs.p1_damage is not None and check_fs.p1_damage > p1_damage_before and check_fs.p1_damage < 200:
                p1_damage_before = check_fs.p1_damage
            if check_fs.p2_damage is not None and check_fs.p2_damage > p2_damage_before and check_fs.p2_damage < 200:
                p2_damage_before = check_fs.p2_damage

        logger.debug(
            f"GAME! at {fs.timestamp:.1f}s - damage before: "
            f"P1={p1_damage_before:.0f}%, P2={p2_damage_before:.0f}%"
        )

        # Player with significantly higher damage was the one who died
        # (they were in kill percent when the final hit landed)
        damage_diff = p1_damage_before - p2_damage_before

        if damage_diff > 20:  # P1 had much higher damage
            fs.p1_stock_loss = True
            logger.info(
                f"Inferred P1 lost final stock "
                f"(higher damage: {p1_damage_before:.0f}%) at {fs.timestamp:.1f}s"
            )
        elif damage_diff < -20:  # P2 had much higher damage
            fs.p2_stock_loss = True
            logger.info(
                f"Inferred P2 lost final stock "
                f"(higher damage: {p2_damage_before:.0f}%) at {fs.timestamp:.1f}s"
            )
        else:
            # Similar damage - fall back to stock loss count within this game
            # Find the game start (last game end before this one, or start of video)
            game_start_time = 0.0
            for check_fs in reversed(frame_states):
                if check_fs.frame_index >= game_end_idx:
                    continue
                # A new game starts after a long gap in damage or when stocks reset
                if (
                    check_fs.p1_damage is not None and check_fs.p1_damage < 5
                    and check_fs.p2_damage is not None and check_fs.p2_damage < 5
                ):
                    # Both players at 0% suggests game just started
                    game_start_time = check_fs.timestamp
                    break

            # Count losses within this game only
            p1_losses = 0
            p2_losses = 0
            for check_fs in frame_states:
                if check_fs.timestamp < game_start_time:
                    continue
                if check_fs.frame_index >= game_end_idx:
                    break
                if check_fs.p1_stock_loss:
                    p1_losses += 1
                if check_fs.p2_stock_loss:
                    p2_losses += 1

            if p1_losses > p2_losses:
                fs.p1_stock_loss = True
                logger.info(
                    f"Inferred P1 lost final stock "
                    f"(more losses in game: {p1_losses}) at {fs.timestamp:.1f}s"
                )
            elif p2_losses > p1_losses:
                fs.p2_stock_loss = True
                logger.info(
                    f"Inferred P2 lost final stock "
                    f"(more losses in game: {p2_losses}) at {fs.timestamp:.1f}s"
                )
            elif default_to_p1:
                # Still can't determine - this shouldn't happen in a normal game
                # Default to P1 with a warning
                fs.p1_stock_loss = True
                logger.warning(f"Couldn't determine GAME! loser at {fs.timestamp:.1f}s, defaulting to P1")
            else:
                logger.info(f"Couldn't determine GAME! loser at {fs.timestamp:.1f}s; final stock not recorded")

    def _get_dominant_disadvantage_type(
        self, frame_states: list[FrameState]
    ) -> DisadvantageType:
        """Get the most common disadvantage type in a set of frames.

        Args:
            frame_states: List of FrameState to analyze

        Returns:
            Most common DisadvantageType (excluding UNKNOWN if possible)
        """
        from collections import Counter

        types = [fs.disadvantage_type for fs in frame_states if fs.disadvantage_type != DisadvantageType.UNKNOWN]
        if not types:
            return DisadvantageType.UNKNOWN

        # Return most common type
        counter = Counter(types)
        return counter.most_common(1)[0][0]

    def _build_segments(self, frame_states: list[FrameState]) -> list[StateSegment]:
        """Build continuous segments from frame states.

        Args:
            frame_states: List of FrameState with states assigned

        Returns:
            List of StateSegment
        """
        if not frame_states:
            return []

        segments: list[StateSegment] = []
        current_state = frame_states[0].state
        segment_start = frame_states[0]
        segment_start_idx = 0
        prev_fs = frame_states[0]

        for i, fs in enumerate(frame_states[1:], start=1):
            if fs.state != current_state:
                # State changed - close current segment
                # Collect stock losses from frames in this segment
                segment_frames = frame_states[segment_start_idx:i]
                stock_losses = self._collect_stock_losses(segment_frames)
                disadvantage_type = self._get_dominant_disadvantage_type(segment_frames)
                # End time is the PREVIOUS frame's timestamp (last frame in this segment)
                segments.append(
                    StateSegment(
                        state=current_state,
                        start_time=segment_start.timestamp,
                        end_time=prev_fs.timestamp,
                        start_frame=segment_start.frame_index,
                        end_frame=prev_fs.frame_index,
                        stock_losses=stock_losses,
                        disadvantage_type=disadvantage_type,
                    )
                )
                current_state = fs.state
                segment_start = fs
                segment_start_idx = i
            prev_fs = fs

        # Close final segment
        final_fs = frame_states[-1]
        segment_frames = frame_states[segment_start_idx:]
        stock_losses = self._collect_stock_losses(segment_frames)
        disadvantage_type = self._get_dominant_disadvantage_type(segment_frames)
        segments.append(
            StateSegment(
                state=current_state,
                start_time=segment_start.timestamp,
                end_time=final_fs.timestamp,
                start_frame=segment_start.frame_index,
                end_frame=final_fs.frame_index,
                stock_losses=stock_losses,
                disadvantage_type=disadvantage_type,
            )
        )

        # Filter out very short segments
        # - Short neutral segments (< 1s) between hits are likely noise
        # - Short advantage/disadvantage segments (< 1.5s) are often OCR jitter
        # EXCEPTION: Segments with stock losses are NEVER filtered (they represent important events)
        MIN_NEUTRAL_DURATION = 1.0
        MIN_ADV_DISADV_DURATION = 1.5
        filtered_segments: list[StateSegment] = []

        for seg in segments:
            # Never filter segments that contain stock losses - they're important events
            if seg.stock_losses:
                filtered_segments.append(seg)
                continue

            if seg.state == GameState.NEUTRAL and seg.duration < MIN_NEUTRAL_DURATION:
                # Skip very short neutral segments, but carry stock losses forward
                if seg.stock_losses and filtered_segments:
                    filtered_segments[-1].stock_losses.extend(seg.stock_losses)
                continue
            if seg.state in (GameState.ADVANTAGE, GameState.DISADVANTAGE) and seg.duration < MIN_ADV_DISADV_DURATION:
                # Skip very short advantage/disadvantage segments, but carry stock losses forward
                if seg.stock_losses and filtered_segments:
                    filtered_segments[-1].stock_losses.extend(seg.stock_losses)
                continue
            filtered_segments.append(seg)

        # Merge consecutive segments of the same state
        merged_segments: list[StateSegment] = []
        for seg in filtered_segments:
            if merged_segments and merged_segments[-1].state == seg.state:
                # Extend previous segment and merge stock losses
                prev = merged_segments[-1]
                merged_stock_losses = prev.stock_losses + seg.stock_losses
                merged_segments[-1] = StateSegment(
                    state=prev.state,
                    start_time=prev.start_time,
                    end_time=seg.end_time,
                    start_frame=prev.start_frame,
                    end_frame=seg.end_frame,
                    stock_losses=merged_stock_losses,
                )
            else:
                merged_segments.append(seg)

        return merged_segments

    def _filter_segments_by_game_bounds(
        self, segments: list[StateSegment]
    ) -> list[StateSegment]:
        """Filter and clip segments to only exist within game boundaries.

        Segments outside of any game (before first GO! or after GAME!) are removed.
        Segments that span game boundaries are clipped to fit within the game.

        Args:
            segments: List of StateSegment to filter

        Returns:
            Filtered list of StateSegment
        """
        if not self._game_start_times or not self._game_end_times:
            return segments

        # Build list of (start, end) game intervals
        # Pair up start and end times
        game_intervals = list(zip(self._game_start_times, self._game_end_times))
        if not game_intervals:
            return segments

        logger.debug(f"Filtering segments by {len(game_intervals)} game bounds")
        for i, (start, end) in enumerate(game_intervals):
            logger.debug(f"  Game {i+1}: {start:.1f}s - {end:.1f}s")

        filtered_segments: list[StateSegment] = []

        for seg in segments:
            # Check if this segment overlaps with any game interval
            for game_start, game_end in game_intervals:
                # No overlap - segment is entirely before or after this game
                if seg.end_time < game_start or seg.start_time > game_end:
                    continue

                # Segment overlaps with this game - clip to game bounds
                clipped_start = max(seg.start_time, game_start)
                clipped_end = min(seg.end_time, game_end)

                # Filter stock losses to only those within the clipped bounds
                clipped_stock_losses = [
                    sl for sl in seg.stock_losses
                    if clipped_start <= sl.timestamp <= clipped_end
                ]

                # Skip if the clipped segment is too short AND has no stock losses
                # Segments with stock losses are always kept (they're important events)
                if clipped_end - clipped_start < 0.5 and not clipped_stock_losses:
                    continue

                clipped_seg = StateSegment(
                    state=seg.state,
                    start_time=clipped_start,
                    end_time=clipped_end,
                    start_frame=seg.start_frame,  # Approximate, not recalculated
                    end_frame=seg.end_frame,
                    stock_losses=clipped_stock_losses,
                )
                filtered_segments.append(clipped_seg)

        # Sort by start time and merge consecutive same-state segments
        filtered_segments.sort(key=lambda s: s.start_time)

        # Merge consecutive segments of the same state (may have been split by game bounds)
        merged: list[StateSegment] = []
        for seg in filtered_segments:
            if merged and merged[-1].state == seg.state:
                # Check if segments are adjacent (within 1 second)
                if seg.start_time - merged[-1].end_time < 1.0:
                    prev = merged[-1]
                    merged[-1] = StateSegment(
                        state=prev.state,
                        start_time=prev.start_time,
                        end_time=seg.end_time,
                        start_frame=prev.start_frame,
                        end_frame=seg.end_frame,
                        stock_losses=prev.stock_losses + seg.stock_losses,
                    )
                    continue
            merged.append(seg)

        logger.debug(f"Filtered {len(segments)} segments to {len(merged)} within game bounds")
        return merged

    def _collect_stock_losses(self, frame_states: list[FrameState]) -> list[StockLoss]:
        """Collect stock losses from a list of frame states.

        Args:
            frame_states: List of FrameState to check

        Returns:
            List of StockLoss events
        """
        stock_losses: list[StockLoss] = []
        for fs in frame_states:
            if fs.p1_stock_loss:
                stock_losses.append(StockLoss(timestamp=fs.timestamp, player=1))
            if fs.p2_stock_loss:
                stock_losses.append(StockLoss(timestamp=fs.timestamp, player=2))
        return stock_losses


def format_timestamp(seconds: float) -> str:
    """Format seconds as MM:SS.

    Args:
        seconds: Time in seconds

    Returns:
        Formatted string like "1:23"
    """
    minutes = int(seconds // 60)
    secs = int(seconds % 60)
    return f"{minutes}:{secs:02d}"


def format_analysis_output(analysis: GameStateAnalysis, game_start_time: float = 0.0) -> str:
    """Format analysis results for display.

    Args:
        analysis: GameStateAnalysis to format
        game_start_time: Offset to add to timestamps (for video time)

    Returns:
        Formatted string output
    """
    lines: list[str] = []

    # Summary stats
    total_time = analysis.total_analyzed_time
    if total_time > 0:
        neutral_pct = (analysis.total_neutral_time / total_time) * 100
        adv_pct = (analysis.total_advantage_time / total_time) * 100
        disadv_pct = (analysis.total_disadvantage_time / total_time) * 100

        lines.append("STATE SUMMARY:")
        lines.append(f"  Neutral:      {format_timestamp(analysis.total_neutral_time)} ({neutral_pct:.0f}%)")
        lines.append(f"  Advantage:    {format_timestamp(analysis.total_advantage_time)} ({adv_pct:.0f}%)")
        lines.append(f"  Disadvantage: {format_timestamp(analysis.total_disadvantage_time)} ({disadv_pct:.0f}%)")
        lines.append("")

    # Neutral segments
    if analysis.neutral_segments:
        lines.append("NEUTRAL SEGMENTS:")
        for seg in analysis.neutral_segments:
            start = format_timestamp(seg.start_time + game_start_time)
            end = format_timestamp(seg.end_time + game_start_time)
            lines.append(f"  {start} - {end}")
        lines.append("")

    # Advantage segments
    if analysis.advantage_segments:
        lines.append("ADVANTAGE SEGMENTS:")
        for seg in analysis.advantage_segments:
            start = format_timestamp(seg.start_time + game_start_time)
            end = format_timestamp(seg.end_time + game_start_time)
            lines.append(f"  {start} - {end}")
        lines.append("")

    # Disadvantage segments
    if analysis.disadvantage_segments:
        lines.append("DISADVANTAGE SEGMENTS:")
        for seg in analysis.disadvantage_segments:
            start = format_timestamp(seg.start_time + game_start_time)
            end = format_timestamp(seg.end_time + game_start_time)
            lines.append(f"  {start} - {end}")

    return "\n".join(lines)
