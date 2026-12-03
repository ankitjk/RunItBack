"""tools/label_coverage.py: labelled games per character and per stage."""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
spec = importlib.util.spec_from_file_location("label_coverage", ROOT / "tools" / "label_coverage.py")
cov = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cov)


def _game(n, seconds, **fields):
    labels = [{"start_sec": 0.0, "end_sec": seconds, "class": "both_grounded"}] if seconds else []
    return {"game_number": n, "start_sec": 0.0, "end_sec": 100.0, "labels": labels, **fields}


def test_a_game_counts_for_both_characters_and_its_stage():
    counts = cov.coverage([("training", {"games": [
        _game(1, 60.0, character_p1="ken", character_p2="sonic", stage="battlefield")]})])
    assert counts["characters"]["ken"] == {"training_games": 1, "gold_games": 0, "training_sec": 60.0, "gold_sec": 0.0}
    assert counts["characters"]["sonic"]["training_games"] == 1
    assert counts["stages"] == {"battlefield": {"training_games": 1, "gold_games": 0,
                                                "training_sec": 60.0, "gold_sec": 0.0}}


def test_the_same_character_on_both_sides_counts_once():
    counts = cov.coverage([("training", {"games": [_game(1, 30.0, character_p1="ken", character_p2="ken")]})])
    assert counts["characters"] == {"ken": {"training_games": 1, "gold_games": 0,
                                            "training_sec": 30.0, "gold_sec": 0.0}}


def test_a_game_with_no_labels_is_not_counted():
    counts = cov.coverage([("gold", {"games": [_game(1, 0, character_p1="ken", character_p2="sonic")]})])
    assert counts == {"characters": {}, "stages": {}}


def test_a_field_never_set_counts_as_unknown():
    counts = cov.coverage([("gold", {"games": [_game(1, 10.0, character_p1="ken")]})])
    assert set(counts["characters"]) == {"ken", "unknown"}
    assert counts["stages"]["unknown"]["gold_games"] == 1


def test_training_and_gold_are_counted_apart():
    files = [("training", {"games": [_game(1, 60.0, character_p1="ken", character_p2="sonic")]}),
             ("gold", {"games": [_game(1, 20.0, character_p1="ken", character_p2="pit")]})]
    ken = cov.coverage(files)["characters"]["ken"]
    assert ken == {"training_games": 1, "gold_games": 1, "training_sec": 60.0, "gold_sec": 20.0}


def test_the_table_lists_characters_with_no_game_and_values_outside_the_schema():
    counts = cov.coverage([("training", {"games": [_game(1, 60.0, character_p1="ken", character_p2="typo")]})])
    text = cov.render("Character", counts["characters"], {"unknown": "Unknown", "ken": "Ken", "pit": "Pit"})
    assert "typo (not in the schema)" in text
    assert "No labelled game (1): Pit" in text


def test_the_repo_s_label_files_can_be_counted():
    counts = cov.coverage(cov.load_files())
    assert sum(r["training_games"] + r["gold_games"] for r in counts["stages"].values()) >= 1
