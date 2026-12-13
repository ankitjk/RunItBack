"""tools/state_truth.py: the game-state schema, and comparing reported states with labelled truth."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import state_truth as st  # noqa: E402


def test_the_schema_file_is_up_to_date():
    result = subprocess.run([sys.executable, str(ROOT / "tools" / "state_truth.py"), "schema", "--check"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr + result.stdout


def test_the_schema_has_the_states_and_what_the_web_labeller_requires():
    schema = json.loads(st.SCHEMA_PATH.read_text())
    assert schema["schema_format"] == 1
    assert [c["id"] for c in schema["classes"]] == ["neutral", "p1_advantage", "p2_advantage", "scramble"]
    assert len({c["key"] for c in schema["classes"]}) == 4
    assert all(c["definition"] and c["color"].startswith("#") and len(c["color"]) == 7 for c in schema["classes"])
    assert schema["group_name"] == "game" and schema["group_fields"] == []
    assert "## Rules" in schema["guide"]


def test_a_definitions_file_missing_a_state_is_refused():
    text = st.DEFINITIONS.read_text().replace("**p2_advantage** - ", "**someone_else** - ")
    with pytest.raises(ValueError, match="someone_else"):
        st.build_schema(text)


def test_truth_segments_reads_every_game_and_refuses_another_class():
    labels = {"video_id": "v", "games": [
        {"labels": [{"start_sec": 12.0, "end_sec": 14.0, "class": "p1_advantage"}]},
        {"labels": [{"start_sec": 2.0, "end_sec": 5.0, "class": "neutral"}]},
    ]}
    assert st.truth_segments(labels) == [(2.0, 5.0, "neutral"), (12.0, 14.0, "p1_advantage")]
    labels["games"][0]["labels"][0]["class"] = "both_grounded"
    with pytest.raises(ValueError, match="both_grounded"):
        st.truth_segments(labels)


TRUTH = [(0.0, 4.0, "neutral"), (4.0, 6.0, "p1_advantage"), (6.0, 8.0, "neutral"), (8.0, 10.0, "p2_advantage")]
TIMES = [i * 0.5 for i in range(24)]  # 0.0 to 11.5; from 10.0 on nothing is labelled


def test_compare_counts_each_sampled_frame_inside_labelled_time():
    reported = [(0.0, 5.0, "neutral"), (5.0, 6.0, "p1_advantage"), (6.0, 12.0, "neutral")]
    result = st.compare(TRUTH, reported, TIMES)
    assert result["confusion"] == {
        ("neutral", "neutral"): 12,
        ("p1_advantage", "neutral"): 2,
        ("p1_advantage", "p1_advantage"): 2,
        ("p2_advantage", "neutral"): 4,
    }
    assert sum(result["confusion"].values()) == 20  # the four frames after 10.0 are not scored


def test_compare_says_which_advantages_were_found_and_how_late():
    reported = [(0.0, 5.0, "neutral"), (5.0, 6.0, "p1_advantage"), (6.0, 12.0, "neutral")]
    found, missed = st.compare(TRUTH, reported, TIMES)["advantages"]
    assert (found["state"], found["found"], found["delay"]) == ("p1_advantage", True, 1.0)
    assert (missed["state"], missed["found"], missed["delay"]) == ("p2_advantage", False, None)


def test_compare_lists_a_reported_advantage_nobody_labelled():
    reported = [(1.0, 2.0, "p2_advantage"), (4.0, 6.0, "p1_advantage"), (8.5, 9.0, "p1_advantage"),
                (10.5, 11.0, "p1_advantage")]
    false = st.compare(TRUTH, reported, TIMES)["false_advantages"]
    # In neutral; the wrong player's; the one after 10.0 is outside labelled time and not judged.
    assert [(f["start"], f["state"]) for f in false] == [(1.0, "p2_advantage"), (8.5, "p1_advantage")]


def test_a_scramble_is_counted_but_is_neither_an_advantage_to_find_nor_a_false_one():
    truth = [(0.0, 2.0, "neutral"), (2.0, 4.0, "scramble"), (4.0, 6.0, "p1_advantage")]
    reported = [(0.0, 2.5, "neutral"), (2.5, 3.5, "p2_advantage"), (3.5, 6.0, "p1_advantage")]
    result = st.compare(truth, reported, [i * 0.5 for i in range(12)])
    assert result["confusion"][("scramble", "p2_advantage")] == 2
    assert [a["state"] for a in result["advantages"]] == ["p1_advantage"]
    assert result["false_advantages"] == []


def test_the_report_leaves_scramble_out_of_the_agreement(capsys):
    confusion = {("neutral", "neutral"): 6, ("p1_advantage", "neutral"): 2, ("scramble", "neutral"): 4}
    st.report({"v": {"confusion": confusion, "advantages": [], "false_advantages": []}}, misses=False)
    out = capsys.readouterr().out
    assert "Agreement: 75.0% of 4s labelled neutral or advantage" in out
    assert "Labelled scramble, which the analysis does not report: 2s" in out


def test_a_frame_no_segment_covers_is_not_reported():
    result = st.compare([(0.0, 1.0, "neutral")], [], [0.0, 0.5])
    assert result["confusion"] == {("neutral", st.NOT_REPORTED): 2}


def test_reported_segments_names_states_from_player_one_and_covers_the_last_frame():
    from runitback.classification.states import GameState, GameStateAnalysis, StateSegment

    def segment(state, start, end):
        return StateSegment(state=state, start_time=start, end_time=end, start_frame=0, end_frame=0)

    analysis = GameStateAnalysis(
        player_perspective=1,
        neutral_segments=[segment(GameState.NEUTRAL, 0.0, 1.5)],
        advantage_segments=[segment(GameState.ADVANTAGE, 4.0, 5.0)],
        disadvantage_segments=[segment(GameState.DISADVANTAGE, 2.0, 3.5)],
        frame_states=[],
    )
    assert st.reported_segments(analysis) == [
        (0.0, 2.0, "neutral"), (2.0, 4.0, "p2_advantage"), (4.0, 5.5, "p1_advantage")]
