"""tools/make_video_list.py: the published list of videos that must not be labelled as training."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
spec = importlib.util.spec_from_file_location("make_video_list", ROOT / "tools" / "make_video_list.py")
mvl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mvl)

BENCHMARK = ["7oPdiBsgSG0", "KfMZ9bQUbtk", "St7XW7w_jaA", "UgGQkF1wkoA", "fRcif5Qa2Is", "nmzdyQz6msI"]


def test_the_list_file_is_up_to_date():
    result = subprocess.run([sys.executable, str(ROOT / "tools" / "make_video_list.py"), "--check"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr + result.stdout


def test_the_benchmark_video_ids_are_the_six_sets():
    # Pinned on purpose: adding or dropping a benchmark set should be a visible change here.
    assert mvl.benchmark_video_ids() == BENCHMARK


def test_a_source_that_names_no_video_is_an_error(tmp_path):
    empty = tmp_path / "empty.py"
    empty.write_text("TEST_VIDEOS = []\n")
    with pytest.raises(ValueError, match="no video_id"):
        mvl.benchmark_video_ids((empty,))


def test_each_video_is_listed_once_with_every_reason(tmp_path):
    gold, training = tmp_path / "gold", tmp_path / "raw"
    gold.mkdir()
    training.mkdir()
    (gold / "bbbbbbbbbbb.json").write_text("{}")
    (training / "aaaaaaaaaaa.json").write_text("{}")
    (training / "notes.txt").write_text("not a label file")
    built = mvl.build_list(gold, training, benchmark=["bbbbbbbbbbb", "ccccccccccc"])
    assert built["videos"] == [
        {"video_id": "aaaaaaaaaaa", "reasons": ["labelled"]},
        {"video_id": "bbbbbbbbbbb", "reasons": ["gold", "benchmark"]},
        {"video_id": "ccccccccccc", "reasons": ["benchmark"]},
    ]
    assert set(built["reasons"]) == {"gold", "labelled", "benchmark"}


def test_a_missing_label_folder_lists_nothing(tmp_path):
    built = mvl.build_list(tmp_path / "none", tmp_path / "none2", benchmark=[])
    assert built["videos"] == []


def test_no_training_label_file_is_a_benchmark_video():
    # The leak this list exists to prevent, checked on the repo's own data.
    training = {p.stem for p in mvl.TRAINING_LABELS_DIR.glob("*.json")}
    assert not training & set(mvl.benchmark_video_ids())


def test_the_published_list_names_every_label_file():
    published = json.loads(mvl.LIST_PATH.read_text())
    reasons = {v["video_id"]: v["reasons"] for v in published["videos"]}
    for path in mvl.GOLD_LABELS_DIR.glob("*.json"):
        assert "gold" in reasons[path.stem]
    for path in mvl.TRAINING_LABELS_DIR.glob("*.json"):
        assert "labelled" in reasons[path.stem]
