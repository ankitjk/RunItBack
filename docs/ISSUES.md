# Known Issues

Open bugs and problems in RunItBack - what is still to be worked on. Maintained
with the `/issues` skill.

- Bugs only. When one is fixed, its entry is replaced by a single line in the
  **Fixed** list at the bottom. The full story of the fix goes in the
  `docs/DEVELOPMENT.md` Changelog, citing the issue ID.
- A fixed bug that comes back is **reopened** under its old ID - moved back up,
  with a "Reopened" note - rather than filed again.
- IDs are never reused. The next ID is below; increment it when adding.
- Every commit message must say `Fixes: ISSUE-NNN`, `Found: ISSUE-NNN`, or
  `Issues: none`. `scripts/hooks/commit-msg` rejects a commit whose line does
  not match this file. `git log --grep "ISSUE-NNN"` finds every commit for an issue.
- Planned features (edgeguard detection, Slippi, etc.) are not issues - they live
  under "Future Improvements" in `docs/DEVELOPMENT.md`.

**Next ID:** ISSUE-032

Severity: **High** = causes wrong results on real videos. **Medium** = blocks
measuring or improving accuracy. **Low** = tooling, docs, or performance.

---

## High

### ISSUE-029: Damage tracking accepts changes that cannot happen
- **Area:** Game state, stock-loss detection - **Found:** 2026-12-06, damage-reading audit
- **What happens:** Any rise of `hit_threshold` (4%) or more between two frames
  counts as a hit, with no upper limit, and a fall that is not a reset to 0 is
  taken as it is read. A single misread therefore makes a hit that never
  happened and flips the state to advantage or disadvantage. The reader fixed on
  2026-12-06 still misreads about 2% of visible numbers, mostly during the hit
  animation, when the digits spread apart (26 read as 2) or the decimal is glued
  on (77.8 read as 778).
- **Evidence:** Game 1 of four benchmark sets with the reader before 2026-12-06:
  335 rises of 4% or more, 143 of them over 70% in half a second. With the new
  reader, 8 wrong and 6 missed in the 360 reads of
  `data/damage_truth/damage_truth.json` (`tools/damage_truth.py score --misses`).
- **Where:** `runitback/classification/detector.py:722` (deltas), `:769` (hits)
- **Suggested fix:** Within a stock damage only rises: hold back a rise over
  about 70% or a fall that is not to 0 until the next reads agree with it.

### ISSUE-030: A missing damage read is replaced by the last value for ever
- **Area:** Game state - **Found:** 2026-12-06, damage-reading audit (reading the code)
- **What happens:** When a frame has no read, the previous value is used, with
  no limit on how old it is. After a player's first read their damage is never
  missing again, so `p1_visible`/`p2_visible` are always true, the
  10-missing-frames game-transition check cannot fire, and a new game starts
  with the last game's final damage until its first read. No wrong result has
  been traced to it yet.
- **Where:** `runitback/classification/detector.py:328` (carry forward),
  `:435` (the check that needs a missing value)
- **Suggested fix:** Let a carried value expire after a few frames.

### ISSUE-031: Game-ending stock missed in Cloud vs Pit game 2 since the new damage reader
- **Area:** Stock-loss detection - **Found:** 2026-12-06, stock-loss benchmark on the new damage reader
- **What happens:** The last stock of the game (P2) is not reported: 4 losses
  detected against 5 expected. The October 24 run, on the old reader, found it.
  Cause unknown.
- **Evidence:** `KfMZ9bQUbtk` game 2, 7:31, P2. Benchmark of 2026-12-06, Gemini off.

### ISSUE-003: `both_reset` guard blocks a real stock loss
- **Area:** Stock-loss detection - **Found:** 2026-01-11 investigation
- **What happens:** When both players read 0% - one from an earlier death, one
  from a new one - the guard treats it as a game transition and the new death
  is missed. Phantom 0% readings from player tags (ISSUE-001, fixed 2026-12-06)
  made this fire more often; not re-checked since.
- **Evidence:** Steve vs Palutena 102.0s - log reads "Game transition detected
  (both players reset to 0%)" mid-game.
- **Where:** `runitback/classification/detector.py:519` (and its uses at 540, 553, 566, 579)

### ISSUE-004: Stale max damage is carried forward
- **Area:** Stock-loss detection - **Found:** 2026-01-11 investigation
- **What happens:** `p1/p2_recent_max_damage` keeps a high value past the point
  it should reset. A later drop to 0% then looks like a kill from that stale
  value, crediting the death to the wrong player.
- **Evidence:** Steve vs Palutena - stale P2 max of 113 (from 88.5s) took credit
  for P1's death at 100.5s.
- **Where:** `runitback/classification/detector.py:486` (refill),
  `:609` (`p2_damage_before_respawn = p2_recent_max_damage`)
- **Note:** ISSUE-001 to 004 together caused the "right time, wrong player"
  attribution flips (2 in the October 23 benchmark). ISSUE-001 and -002 were
  fixed on 2026-12-06. The benchmark on the new reader that day had no
  wrong-player case, and one mid-game miss on this set (game 1, 2:09, P2) that
  has not been traced to this issue or to ISSUE-003.

### ISSUE-013: Template-matching fallback misidentifies characters and ignores title hints
- **Area:** Character detection - **Found:** 2026-10-23, verifying the fixed `/analyze` skill
- **What happens:** With no Gemini key, character detection falls back to
  template matching, which named Steve vs Palutena as "Little Mac vs Zero Suit
  Samus". The video title names both characters and they are parsed as hints
  (`Title hints - P1: ['Palutena', 'Steve']`), but the fallback is called
  without them, so the title cannot correct it.
- **Evidence:** `analyze nmzdyQz6msI --player 1 --games 1` - game 1 header reads
  "You: Little Mac | Opponent: Zero Suit Samus".
- **Where:** `runitback/cv/character_detector.py:1264`
  (`_detect_characters_template_matching(frames, sample_positions)` - hints not passed)
- **Suggested fix:** Pass the title hints to the fallback and restrict matching
  to the hinted characters when there are exactly two.

## Medium

### ISSUE-015: OCR engine failures are swallowed per frame
- **Area:** OCR - **Found:** 2026-10-23, first CI run
- **What happens:** If PaddleOCR itself is broken (bad install, incompatible
  model), every read raises, `read_damage_percentage` logs a warning and returns
  no value, and the pipeline carries on. The analysis completes with no damage
  data instead of failing, so a broken install looks like a run with poor results.
- **Evidence:** CI on `a1def5b` installed paddleocr 3.7.0 (PP-OCRv6); every OCR
  call failed with `ConvertPirAttribute2RuntimeAttribute not support`, and the
  only symptom was two tests reading `None`.
- **Where:** `runitback/cv/ocr.py:299` (`except` -> warning, `return None`)
- **Suggested fix:** Distinguish "no text in this crop" from "the engine failed":
  re-raise, or abort after N consecutive engine errors.

### ISSUE-006: Too little labeled data to retrain the scene classifier
- **Area:** Scene classifier - **Found:** 2026-10-23, `label-auditor`
- **What happens:** The whole corpus is one video (`XUkRx6CpL04`). `respawning`
  - the class meant to become the primary stock-loss signal - has 107
  frames (63 before the GAME! screens were relabelled, 2026-11-25) against a
  ~200 floor. 7 of 11 classes are under 200;
  `both_knocked_down` has none.
- **Suggested fix:** Label 3-5 more videos with varied stages and characters,
  favoring games with many stock losses (`tools/scene_labeler.py`).

### ISSUE-007: YouTube's bot check can block benchmark downloads
- **Area:** Benchmark - **Found:** 2026-10-23 benchmark
- **What happens:** YouTube's "Sign in to confirm you're not a bot" check
  sometimes blocks yt-dlp. On October 23 it blocked Cloud vs Pit
  (`KfMZ9bQUbtk`) and Mario vs Ness (`UgGQkF1wkoA`); both were downloaded for the October
  24 benchmark, and all 6 sets are now cached in `~/.cache/runitback/`.
  A new clone or a cleared cache can hit it again, and the run is then partial
  (see ISSUE-008).
- **Suggested fix:** Pass yt-dlp `--cookies-from-browser`. Uses your YouTube
  login - a decision for the user.

### ISSUE-008: Benchmark summary silently omits failed videos
- **Area:** Benchmark - **Found:** 2026-10-23 benchmark
- **What happens:** A video that errors is printed and skipped, and the summary
  recall is computed over the videos that ran. The October 23 run printed
  "Recall: 72.6% (45/62)" with no sign that 27 ground-truth losses were left out.
- **Where:** `tools/test_stock_losses.py:453` (`except Exception`)
- **Suggested fix:** Print "N of 6 videos analyzed" in the summary and exit
  non-zero when any video failed.

### ISSUE-009: Stage detection is switched off
- **Area:** Stage detection - **Found:** pre-existing (`TODO` in code)
- **What happens:** Every game reports `Stage.UNKNOWN`. `stage_detector.py`
  exists but the call is disabled, and there are no stage test images.
- **Where:** `runitback/cli.py:440`, `tests/test_game_detection.py:571`

## Low

### ISSUE-011: Parallel OCR is disabled
- **Area:** Performance - **Found:** 2026-01-06
- **What happens:** `read_damage_batch_parallel` exists but is not used because
  process-pool overhead outweighed the gain. A benchmark run takes ~20 min per video.
- **Where:** `runitback/cv/ocr.py:396`

---

## Fixed

One line per fixed issue, newest first:
`- ISSUE-NNN: <title> (fixed YYYY-MM-DD, DEVELOPMENT.md <Month D, YYYY>)`

- ISSUE-014: Leading damage digit lost at the ROI's left edge (fixed 2026-12-06, DEVELOPMENT.md December 6, 2026)
- ISSUE-002: Merged decimals make real high damage unreadable (fixed 2026-12-06, DEVELOPMENT.md December 6, 2026)
- ISSUE-001: OCR reads player tags as damage (fixed 2026-12-06, DEVELOPMENT.md December 6, 2026)
- ISSUE-023: A missed GO! drops a game; a missed GAME! merges two games (fixed 2026-11-30, DEVELOPMENT.md November 30, 2026)
- ISSUE-022: Character select screen detected as GO!, so games start up to 22s early (fixed 2026-11-30, DEVELOPMENT.md November 30, 2026)
- ISSUE-028: Label tool writes the last game's end time unrounded (fixed 2026-11-30, DEVELOPMENT.md November 30, 2026)
- ISSUE-027: Rare classes are over-predicted; with the new classes it swamps gameplay (fixed 2026-11-29, DEVELOPMENT.md November 29, 2026)
- ISSUE-026: The validation block is each game's end, so end-of-game classes are never trained (fixed 2026-11-29, DEVELOPMENT.md November 29, 2026)
- ISSUE-017: Inference hardcodes the deployed model's 7 classes (fixed 2026-11-27, DEVELOPMENT.md November 27, 2026)
- ISSUE-025: Labelling over existing labels in the label tool stacks a second, overlapping label (fixed 2026-11-27, DEVELOPMENT.md November 27, 2026)
- ISSUE-024: Label tool's S mark is ignored: the next class key starts the label at the playhead (fixed 2026-11-27, DEVELOPMENT.md November 27, 2026)
- ISSUE-021: Re-extracting frames after a label edit leaves stale frames (fixed 2026-11-25, DEVELOPMENT.md November 25, 2026)
- ISSUE-020: Exported scene model only accepts a batch of 1 (fixed 2026-11-25, DEVELOPMENT.md November 25, 2026)
- ISSUE-019: Retraining on current labels collapses onto a 1-frame class; `class_mapping.json` written in the wrong order (fixed 2026-11-16, DEVELOPMENT.md November 16, 2026)
- ISSUE-018: Random frame-level split leaked near-duplicate frames; test split never evaluated (fixed 2026-11-16, DEVELOPMENT.md November 16, 2026)
- ISSUE-016: Stock cap keeps the earliest losses, dropping a real final stock (fixed 2026-10-24, DEVELOPMENT.md October 24, 2026)
- ISSUE-005: Final-stock losses missed without a Gemini key (fixed 2026-10-24, DEVELOPMENT.md October 24, 2026)
- ISSUE-012: `/analyze` skill has broken commands (fixed 2026-10-23, DEVELOPMENT.md October 23, 2026)
- ISSUE-010: `/debug-video` skill has broken commands (fixed 2026-10-23, DEVELOPMENT.md October 23, 2026)
