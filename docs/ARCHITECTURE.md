# RunItBack Architecture

How the pipeline works **now**. History - what was tried, measured and changed,
and why - is in the [DEVELOPMENT.md](DEVELOPMENT.md) changelog; open bugs are in
[ISSUES.md](ISSUES.md). When code changes make a statement here untrue, fix it
in the same commit.

File layout and example output: see the [README](../README.md).

## Pipeline

```
YouTube URL -> download (yt-dlp) -> sample a frame every 0.5s (OpenCV)
  -> game boundaries -> per game: characters, damage OCR, scene class
  -> game state (neutral / advantage / disadvantage) + stock losses -> report
```

Stack: Python 3.11+, Typer + Rich CLI, yt-dlp, OpenCV, PaddleOCR, onnxruntime,
optional Gemini Vision (`google-generativeai`, model `gemini-2.5-flash`).

## 1. Game boundaries

`runitback/game_bounds.py`, `find_games()`: shared by `analyze`
(`runitback/cli.py`, `detect_games()`, which then adds characters) and the
label skeleton (`tools/make_label_skeleton.py`). Rules measured on frames every
0.5s of `XUkRx6CpL04`, `g5T1i-l9rrY` and `QgVHJs1CWU0` (2026-11-30):

- **GO!** is found by orange/yellow colour in the screen centre
  (`ui_detector.py`). It counts only with the gameplay HUD around it (at least
  half the frames from 5s before to 10s after): the character select screen
  also looks like GO! but has no HUD (ISSUE-022), while the entrances before a
  real GO! already show the HUD.
- **GAME!** is found by green colour with moderate brightness, and counts only
  if a white flash follows within 8s. All 9 real GAME! screens passed; 13 false
  hits failed. A game ends at the *last* GAME! that passes within 20s of the
  first: a finishing-blow zoom or a gameplay frame can read as GAME! just
  before the real screen and borrow its flash (`nmzdyQz6msI` games 4 and 5,
  1.5s and 6s early), while hits on the results screen after the real one
  have no flash after them.
- **Games come from both markers** (ISSUE-023). A GAME! with no GO! before it
  starts its game where the HUD comes on. A second GO! with no GAME! between
  ends the first game where the HUD stops, if 13s or more without HUD
  separates them (measured: 15.5-45.5s between games, at most 11.5s inside
  one); otherwise it is a false GO! and is ignored. A GO! within 20s after a
  GAME! is a replay. Each such decision is returned as a warning.
- **Fallback:** runs of frames with a gameplay HUD (portraits, stock icons,
  damage numbers), when no game is found from the markers.
- Games shorter than 30s are dropped (`min_game_duration`). `analyze` reads
  each game from its start to 5s after GAME!. OCR is skipped outside games.
- Accuracy on 29 games (the six benchmark sets and the three local videos,
  2026-11-30), against the first frame showing GO! or GAME! read from frame
  strips: every game found; starts 0-0.5s after GO!, ends 0-1s after GAME!.
- A missed GAME! ends the game 8-20s late, because results screens sometimes
  read as HUD; a missed GO! starts it 6-10s early, at the entrances.

Tried and rejected: HUD presence alone (menus with similar layouts gave false
games); template matching alone for GO!/GAME! (brittle across video qualities);
the first GO! after each GAME! (it was character select, ISSUE-022); the
first GAME! that passes the flash check (it was sometimes the finishing blow).

## 2. Characters

`runitback/cv/character_detector.py`, `runitback/cv/llm_detector.py`.

- **With `GEMINI_API_KEY`:** Gemini Vision on frames at 10/25/50/75/90% of each
  game, majority vote. Results are cached by frame hash.
- **Without a key (current setup):** template matching of HUD portraits against
  `data/character_references/`. Often wrong, and it ignores the title hints
  (ISSUE-013).
- Character names in the video title are parsed as hints.
- `_apply_character_consistency()` (`cli.py`): if one character dominates a set
  (>= 75% of games), outliers from commonly confused pairs (Mario/Luigi,
  Ken/Terry, ...) are corrected.

## 3. Damage OCR

`runitback/cv/ocr.py`; regions in `runitback/cv/ui_detector.py`.

- PaddleOCR (English, PP-OCRv5; orientation and unwarping off) on each player's
  damage number, normalised `(x1, y1, x2, y2)`: P1 `(0.255, 0.835, 0.375, 0.922)`,
  P2 `(0.640, 0.835, 0.760, 0.922)`. The region holds the number only, wide
  enough for three digits, and ends above the player tag. The game feed must
  fill the frame; checked on seven broadcasts at 720p and 1080p.
- The game shows damage as N.N%, the decimal digit and % much smaller. OCR
  returns the large digits as the first text box in most frames.
  `damage_from_text_boxes()` takes the first box that `extract_damage_value()`
  accepts as a number, judged alone with its own confidence (0.3 or more).
- **Only the whole number is returned.** The decimal digit is read too
  unreliably to use.
- `extract_damage_value()` rejects text with more letters than digits (a tag),
  and swaps look-alike letters for digits (O->0, S->5, ...) only in text that
  is mostly digits. A lone "O" is 0. A 4-digit run is N.N with the point lost.
- When text detection finds nothing, `read_whole_crop()` reads the region with
  the recognition model alone, and the result is used only if it shows where
  the whole number ends (`0.0%`, `17.0%`, `0%`). This recovers a plain "0.0%"
  that detection misses.
- `has_damage_digits()` says whether the raw text has any digit - used to tell
  a blank damage display from a number at the GAME! screen.
- `P1/P2_DAMAGE_PANEL_ROI` are the older, larger regions. Only
  `detect_damage_display()` uses them, for HUD presence in game detection.
- **Measured** with `tools/damage_truth.py score` against
  `data/damage_truth/damage_truth.json`: 360 reads (20 moments x 2 players in
  each of the 6 benchmark sets and 3 labelled videos), each with the whole
  number on screen or null where none can be read. December 8, 2026: 323 of
  337 visible numbers right (95.8%), 8 wrong, 6 missed, no phantom on the 23
  moments with no number; at 100% damage and above, 98 of 101. The reader
  before December 6 scored 245 of 337 (72.7%), 11 phantoms, and 43 of 101. The
  truth was filled in by the reader, checked against each picture by Claude,
  then reviewed by the owner (`checked_by` in the file); the parser's rules
  were written after seeing reads from these videos.
- Remaining misreads come mostly from the hit animation (digits spread apart
  or faded) and from the decimal glued on (41.4% read as 414). The tracking
  drops them (section 5). Parallel OCR
  exists but is off (ISSUE-011).

Tried and rejected: recognition without text detection for every read (four
times faster, 0.06s against 0.25s, but the decimal is glued on - 90.6% comes
back as 906 - and consecutive reads then jump as often as the old reader's).

## 4. Scene classification

`runitback/cv/scene_classifier.py`. ConvNeXt-Tiny, fine-tuned from ImageNet,
run with onnxruntime one frame at a time; a 5-frame median filter smooths the
live path.

- **Deployed model** (`data/models/scene_classifier.onnx`, fetched by
  `scripts/fetch_model.sh`): 7 classes. Trained on a random frame split of one
  video, so it has no honest accuracy figure.
- **Class names** come from the `class_mapping.json` beside the model (index ->
  name, written by training); the deployed model predates that file and uses
  `LEGACY_CLASS_ORDER`. A model whose output count does not match its class
  list is disabled rather than mislabelled. `pre_game` and `game_end` are not
  gameplay (`SceneState.is_gameplay`); the stock-loss rules key on
  `respawning`, so a GAME! screen predicted as `game_end` no longer extends a
  respawn run.
- **Class definitions:** [SCENE_CLASSES.md](SCENE_CLASSES.md): 14 classes. The
  label tool, extraction and training share one list (`SCENE_CLASSES` in
  `tools/label_segments.py`); `pre_game`, `game_end` and `finishing_blow`
  (keys P, X, F) are labelled in `XUkRx6CpL04`. Inference reads them from
  a model's `class_mapping.json`; the deployed model predates them.
- **Measured on unseen games** (game held out, November 16-24, 2026, before the
  GAME! screens were relabelled as `respawning`): 39-51% accuracy across runs; pooled 48.3% over three folds.
  The same code on a random frame split scores 76.4% - the difference is
  near-duplicate frames leaking across splits. `respawning` recall is 97-100%,
  but its precision is 19-54%: rare classes are over-predicted.
- **First 14-class model** (`2026-11-29_14class-g3-midval-sqrt`, game 3 held
  out, one run): 55.0% accuracy, macro recall 52.9%. `game_end` 14/14,
  `pre_game` 3/7, `respawning` 24/25. Not trained: `finishing_blow` (6
  frames). Largest confusions: `both_grounded` read as `one_airborne`, and
  off-stage frames read as `non_gameplay`.
- **Labelled data:** one video (`XUkRx6CpL04`, 3 games, ~1,600 frames). This is
  the main limit (ISSUE-006).

The label-file format and its editing rules are fixed in `label_format/`: a
README, and cases as data files that every label tool runs (here,
`tests/test_label_format.py`). `label_format/schemas/runitback.json` gives a
labelling tool the classes (keys, colours, definitions, example
frames) and the per-game fields (the stage and each player's character); it is generated by
`tools/make_label_schema.py`. The web labeller loads it from this path on `main` each
time labelling starts, so the path must not move. The stage list in `label_segments.py` must match
`runitback/cv/stage_detector.py` (a test checks).

A label file made outside RunItBack (the web labeller) comes in through
`tools/import_labels.py <file> --as training|gold`. It refuses the file, naming
every problem, for a class outside the schema, overlapping segments, a role
that contradicts `--as` (a gold file is never imported as training), a
`video_id` that is not the file name, an email in `labelled_by`, or video
properties that differ from RunItBack's cached copy (fps by more than 0.01,
duration by more than 1.0s, resolution at all). A gold import is also refused
if any game was labelled in YouTube mode, and a training import if the video is
one the benchmark or the game-detection tests measure on (it may be gold). A gold game counts only with at most
2.0s unlabelled; the import lists which games count. The checks are cases in
`label_format/cases/import/`. The file is written unchanged except for `role`
and `video_path`.

Each player's character (`character_p1` left HUD, `character_p2` right HUD;
the roster is `data/characters.json`) is recorded per game by the labeller, as
the stage is. It is a record of coverage, not a training input:
`tools/label_coverage.py` counts labelled games and minutes per character and
per stage, training and gold apart, and lists the characters with none. In
the desktop tool Q and W set them from a list narrowed by typing, a field
still unknown is shown in amber, and saving names the labelled games that have
one. Quit is Ctrl+Q.

The stage and both characters are **required** on every game that has labels
(`required` in the schema). A stage outside the list is recorded as `other`;
`unknown` means not set. Three places hold the rule: the web labeller will not
send such a file; `tools/import_labels.py` refuses it (`required_field_not_set`,
and `field_value_not_in_schema` for a value the schema does not list); and,
because the desktop tool saves straight into the label folders and never
refuses a save, `tests/test_import_labels.py` fails while a labelled game there
has one unset.

`label_format/schemas/runitback/videos.json` lists the videos not to label as
training, each with its reasons: `gold` and `labelled` (a file in
`gold_labels/` or `raw_labels/`) and `benchmark` (a `video_id` in
`tools/test_stock_losses.py` or `tests/test_game_detection.py`). The web
labeller reads it from `main` and refuses a listed video before labelling
starts. It is generated by `tools/make_video_list.py`; run that after an import
or after adding a benchmark set, or the tests fail.

Training workflow (`tools/`): `scene_labeler.py` (PyQt5; writes time-segment
labels to `data/scene_classifier/raw_labels/<video_id>.json`, or for a gold
(test-only) video, with `--gold`, to `data/scene_classifier/gold_labels/`,
which extraction refuses; its edits are in
`label_segments.py`: labelling already-labelled time replaces it, so segments
never overlap, times are stored per frame, and fields the tool does not use are
kept on save; a segment a person decides is marked `source: "human"`;
coloured strips show the game's segments and a 10s close-up),
then
`build_scene_model.py`, which runs the next two steps into a run folder
`data/models/runs/<name>/` and records labels, split and results in `run.json`:
- `extract_labeled_frames.py`: frames every 0.5s, 0.25s for rare classes. A
  video's earlier frames are replaced, so a label edit leaves nothing stale.
  Splits **by game**. By default nothing is held out and the model is scored
  on the gold set instead; with `--test-game` one game, or with `--test-video`
  every game of one video, is a test set. 15% from the middle of each
  other game is validation, with a 5s gap on each side. The middle, not the end, so the
  end-of-game classes (`game_end`, `finishing_blow`) can be trained
  (ISSUE-026).
- `train_scene_classifier.py`: drops classes with under 10 training frames,
  weights each class by the square root of its inverse frequency (plain
  inverse frequency made rare classes swamp gameplay, ISSUE-027;
  `--class-weighting inverse` restores it; `--seed` makes a run repeatable), scores the test set once, writes `test_metrics.json` and `class_mapping.json`,
  and exports ONNX that accepts any batch size, checked against PyTorch before
  the run ends.
- **Comparing models:** on the gold set, scored by runitback-labeler (model
  alone is free; with the LLM it is a paid run). Not on validation or a
  held-out game, and not from one run per recipe: three seeds of one recipe
  gave game-3 test accuracy of 37-55% and validation of 61-66%, neither
  following the gold scores, which stayed within 47-55% for every run of both
  recipes (DEVELOPMENT.md, November 30, 2026). Train two or three seeds before
  calling one recipe better.
- It never writes the deployed model's folder; deploying (copying a run's ONNX
  file and `class_mapping.json` there) is a separate decision.

## 5. Game state

`runitback/classification/detector.py`; data classes in `states.py`
(`FrameState`, `StateSegment`, `StockLoss`, `GameStateAnalysis`).

- **Damage tracking** (`runitback/classification/damage_track.py`,
  `GameStateDetector._track_damage`): each frame keeps what the reader returned
  (`p1_damage_read`, `p2_damage_read`); the damage the rules below use is made
  from the whole series of reads:
  - `reject_impossible_reads()` drops a read that cannot be the damage on
    screen. Within a stock damage rises, falls a little (healing) or resets to
    0, so a value that leaves and comes back did not happen. Dropped: a fall
    followed, within `LOOKAHEAD_READS` (4) readable frames, by a read back at
    the earlier damage or above; a rise followed by a read `MIN_BUMP_FALL` (10)
    or more below it; in both cases only when the read after the return stays
    there. Also a rise over `MAX_RISE` (100) that the next read does not carry
    on from, and a fall to something other than 0 that the next read does not
    agree with (within `FALL_AGREEMENT`, 30).
  - `carry_forward()` gives a frame with no read the last value, for at most
    `MAX_CARRIED_FRAMES` (10 frames, 5s). After that the damage is unknown
    (None) until the next read.
  - Measured December 8, 2026 on the 20 benchmark games (15,434 reads, Gemini
    off): 163 reads dropped (1.1%). Between consecutive values, rises over 70
    went from 97 to 0, falls that are not a reset from 134 to 0, and hits from
    1,209 to 1,163. The state changed on 1.9% of frames. The rules were written
    on these games; no other video has been checked.
- A damage increase of at least `hit_threshold` (4.0) is a hit. The opponent
  hit -> **advantage**; you hit -> **disadvantage**.
- Back to **neutral** when the scene is `both_grounded`, or after
  `neutral_reset_time` without damage (3.0s as the CLI calls it; the class
  default is 1.5s).
- Segments are built from runs of equal state. Neutral segments under 1.0s and
  advantage/disadvantage segments under 1.5s are dropped, neighbours merged,
  and their stock losses carried to the previous segment.
- Disadvantage segments are tagged (juggle, offstage/edgeguard, ledgetrap, tech
  chase, respawning) from the scene class.

- **Not measured yet.** `tools/state_truth.py score` compares the reported
  states with labelled truth in `data/game_state/truth/` (rules in
  `docs/GAME_STATES.md`), at every sampled frame inside a labelled segment:
  seconds of each labelled state reported as each state, how many labelled
  advantages were found and how late, and reported advantages nobody
  labelled. The truth has a fourth state, `scramble` (hits back and forth with
  neither player in control), which the analysis does not report: that time is
  shown with what was reported during it and left out of the agreement. No
  game is labelled yet (December 12, 2026), so there is no number.

Tried and rejected: dropping every excursion that a single later read
contradicts (a hit from 0 to 33, read four times, was dropped because the next
read, 57, came back as 7 - so a return must be confirmed by the read after it);
per-frame state without duration filtering (OCR noise made it flicker); detecting grounded/airborne with classical image processing (89
characters, costumes, effects) - the scene classifier does this instead.

## 6. Stock losses

`runitback/classification/detector.py`.

| Signal | Rule |
|---|---|
| **Damage reset** (main) | Damage <= 2% for `CONFIRM_FRAMES` (3) frames in a row, after a recent maximum >= `MIN_KILL_DAMAGE` (50) |
| **Respawn** | When a run of `respawning` frames ends, a player whose damage is now under 20% and at least 20 below their recent maximum lost a stock (both can, on a trade) |
| **Final stock** | Find the GAME! screen (searching back up to 40s from the game's end). The loser is the player whose damage display is blank in the 2s after it; fallback: clearly higher damage before it; otherwise nothing is recorded. Skipped when a loss was already found in the 8s before GAME! (`FINAL_STOCK_ALREADY_FOUND_SECS`), unless that loss is the other player's |
| **Gemini post-pass** (off without a key) | Low-percent kills and unattributed respawns, from the stock-count splash |

- `STOCK_LOSS_COOLDOWN`: 10s per player.
- A guard treats both players resetting together as a game transition (ISSUE-003).
- A player whose damage is unknown is never given a loss by the respawn rule.
- Cap of 3 losses per player per game. It always keeps the game's final stock:
  the earliest loss within `FINAL_STOCK_WINDOW_SECS` (6s) of the game's end.

Tried and rejected, with the measurement where there is one: a single
low-damage frame (OCR noise); OCR on the stock-count splash (transparent, slow,
absent on the last stock); counting HUD stock icons by brightness (1 of 14
correct, October 2026); reading the blank damage display at GAME! scored 11
right, 0 wrong, 3 undecided and was adopted.

**Benchmark** (`tools/test_stock_losses.py`; 6 sets, 20 games, 89 hand-labelled
losses; a detection must be within 5s and credit the right player): recall
100% (89/89), no false positives - December 8, 2026, Gemini off. Before the
damage tracking of section 5: 97.8% (87/89), 2 false positives (December 6,
2026). Before the damage reader of section 3: 83.1%, 27 false positives
(October 24, 2026). The tracking rules and the final-stock rule were written
on these six sets, so the figure says they no longer fail here, not how often
they fail elsewhere. Per-set results are in the README. Runs with and without Gemini are not
comparable.

## 7. Stages (detector switched off)

Every game reports `Stage.UNKNOWN` (ISSUE-009); `stage_detector.py` (histogram
matching against `data/stage_references/` plus platform counting) is not
called. Notes for when it is re-enabled:

| Stage | Platforms | Notes |
|---|---|---|
| Small Battlefield | 2 (sides) | Near-identical colours to Battlefield |
| Battlefield | 3 (2 sides + top) | Tell apart from Small Battlefield by platform count |
| Final Destination | 0 | |
| Pokemon Stadium 2 | 2 (sides) | Background varies slightly |
| Smashville | 1 (centre) | |
| Town and City | 1-3 | Platforms appear, move and leave; background changes |
| Kalos Pokemon League | 2 (sides) | |
| Hollow Bastion | 1 (centre) | Cycles between warm (sunset) and cool (blue) colours |

Histograms cannot separate Battlefield from Small Battlefield. Stream overlays
shift colours, so reference images taken from real broadcasts match better than
clean screenshots.

## Configuration

- **Settings** (`runitback/config.py`): environment prefix `RUNITBACK_`, `.env`
  supported. Only `cache_dir` (default `~/.cache/runitback/`) is read by the
  code. The other fields (`video_quality`, `sample_interval_sec`,
  `ocr_confidence_threshold`, `stage_match_threshold`, `verbose`) are unused:
  the sample rate comes from `analyze --sample-rate`, the OCR threshold from
  the function default.
- **`GEMINI_API_KEY`** is read with `os.environ` at each call site. It is not a
  `Settings` field, so a `.env` entry is ignored. Unset = Gemini paths off.
  `RUNITBACK_USE_GEMINI=0` only affects character detection
  (`character_detector.py:22`).
- Keeping the key out of the repo (macOS Keychain):
  ```bash
  security add-generic-password -a "$USER" -s GEMINI_API_KEY -w   # prompts, no echo
  # then in ~/.zprofile:
  export GEMINI_API_KEY="$(security find-generic-password -a "$USER" -s GEMINI_API_KEY -w 2>/dev/null)"
  ```

## Caches (all outside git)

| Path | Holds |
|---|---|
| `~/.cache/runitback/` | Videos for `analyze` and the benchmark, named by URL hash |
| `.video_cache/` | Videos for the labelling tools, named by video ID (not shared with the above) |
| `.cache/` | Gemini results by frame hash (`llm_results/`, `stage_results/`, `stock_counter_results/`); only exists once a key has been used |
| `data/models/`, `data/scene_classifier/frames/`, `data/scene_classifier/splits/` | Model and generated training data |
| `data/scene_classifier/skeletons/` | Label skeletons from `tools/make_label_skeleton.py` |
| `debug_frames/` | Output of the debug tools |
