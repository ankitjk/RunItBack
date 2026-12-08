"""The damage truth file and the tool that scores the reader against it.

Fast: no video and no OCR. Scoring itself (tools/damage_truth.py score) needs
the videos and takes minutes, so it is run by hand.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import damage_truth  # noqa: E402


def read(damage, **fields):
    return {"video_id": "v", "time_sec": 1.0, "player": 1, "damage": damage,
            "checked_by": "human", "tuned_on": False, **fields}


def test_score_counts_each_outcome():
    reads = [read(50), read(50), read(50), read(None), read(None)]
    values = [50.0, 5.0, None, None, 3.0]
    assert damage_truth.score_reads(reads, values) == {
        "right": 1, "wrong": 1, "missed": 1, "quiet": 1, "phantom": 1}


def test_score_compares_whole_numbers():
    assert damage_truth.score_reads([read(118)], [118.9])["right"] == 1


def test_truth_file_is_well_formed():
    truth = damage_truth.load_truth()
    assert truth["format"] == damage_truth.TRUTH_FORMAT
    seen = set()
    for r in truth["reads"]:
        assert set(r) == {"video_id", "time_sec", "player", "damage", "checked_by", "tuned_on"}
        assert r["player"] in (1, 2)
        assert r["damage"] is None or (isinstance(r["damage"], int) and 0 <= r["damage"] <= 999)
        assert r["checked_by"] in ("reader", "claude", "human")
        key = (r["video_id"], r["time_sec"], r["player"])
        assert key not in seen
        seen.add(key)


def test_truth_file_is_written_as_render_writes_it():
    # One read per line, so the review page's download and a hand edit diff cleanly.
    assert damage_truth.TRUTH_PATH.read_text() == damage_truth.render(damage_truth.load_truth())


def test_render_round_trips():
    truth = {"format": 1, "description": "d", "reads": [read(5), read(None, player=2)]}
    assert json.loads(damage_truth.render(truth)) == truth


def test_choose_moments_gives_both_players_per_moment_and_is_repeatable():
    ranges = {"aaa": [(10.0, 100.0, [40.0, 70.0])], "bbb": [(5.0, 50.0, []), (60.0, 90.0, [])]}
    reads = damage_truth.choose_moments(ranges)
    assert reads == damage_truth.choose_moments(ranges)
    assert len(reads) == 2 * 2 * damage_truth.FRAMES_PER_VIDEO
    assert [r["player"] for r in reads[:4]] == [1, 2, 1, 2]
    assert all(r["checked_by"] == "reader" and r["damage"] is None for r in reads)
