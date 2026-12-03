"""tools/import_labels.py: writing an imported label file. The checks themselves are
the shared cases in label_format/cases/import/, run by tests/test_label_format.py."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))
spec = importlib.util.spec_from_file_location("import_labels", TOOLS / "import_labels.py")
imp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(imp)

VIDEO = {"fps": 60.0, "duration_sec": 60.0, "resolution": [1920, 1080]}
CACHE_PATH = ".video_cache/abcDEF12345.mp4"


def _file(tmp_path, **top):
    data = {"video_id": "abcDEF12345", "video_path": "C:/Users/someone/abcDEF12345.mp4", "format": 1,
            "fps": 60.0, "duration_sec": 60.0, "resolution": [1920, 1080],
            "games": [{"game_number": 1, "stage": "battlefield", "character_p1": "ken", "character_p2": "sonic",
                       "start_sec": 0.0, "end_sec": 60.0,
                       "labels": [{"start_sec": 0.0, "end_sec": 60.0, "class": "both_grounded",
                                   "source": "human"}],
                       "mode": "local", "labelled_by": ["handle-one"]}],
            **top}
    path = tmp_path / "in" / "abcDEF12345.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def _dirs(tmp_path):
    return tmp_path / "raw_labels", tmp_path / "gold_labels"


def test_import_writes_the_file_with_role_and_video_path_set(tmp_path):
    training, gold = _dirs(tmp_path)
    out, data = imp.import_file(_file(tmp_path, end_note=0.123456789), "gold", VIDEO, CACHE_PATH, training, gold)
    assert out == gold / "abcDEF12345.json"
    saved = json.loads(out.read_text())
    assert saved == data
    assert saved["role"] == "gold" and saved["video_path"] == CACHE_PATH
    assert saved["end_note"] == 0.123456789  # unknown fields kept, numbers not re-rounded
    assert saved["games"][0]["labelled_by"] == ["handle-one"]


def test_import_refuses_a_video_already_on_the_other_side(tmp_path):
    training, gold = _dirs(tmp_path)
    gold.mkdir()
    (gold / "abcDEF12345.json").write_text("{}")
    with pytest.raises(ValueError, match="training or gold, never both"):
        imp.import_file(_file(tmp_path, games=[{
            "game_number": 1, "stage": "battlefield", "character_p2": "sonic", "start_sec": 0.0, "end_sec": 60.0,
            "labels": [{"start_sec": 0.0, "end_sec": 60.0, "class": "both_grounded", "source": "human"}],
            "mode": "local", "labelled_by": ["handle-one"]}]), "training", VIDEO, CACHE_PATH, training, gold)
    assert not (training / "abcDEF12345.json").exists()


def test_import_refuses_a_benchmark_video_as_training_and_takes_it_as_gold(tmp_path):
    training, gold = _dirs(tmp_path)
    with pytest.raises(ValueError, match="measured on"):
        imp.import_file(_file(tmp_path), "training", VIDEO, CACHE_PATH, training, gold,
                        benchmark_video_ids=["abcDEF12345"])
    assert not (training / "abcDEF12345.json").exists()
    out, _ = imp.import_file(_file(tmp_path), "gold", VIDEO, CACHE_PATH, training, gold,
                             benchmark_video_ids=["abcDEF12345"])
    assert out == gold / "abcDEF12345.json"


def test_import_uses_the_real_benchmark_list_by_default(tmp_path):
    training, gold = _dirs(tmp_path)
    data = json.loads(_file(tmp_path).read_text())
    data["video_id"] = "nmzdyQz6msI"
    path = tmp_path / "in" / "nmzdyQz6msI.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="measured on"):
        imp.import_file(path, "training", VIDEO, ".video_cache/nmzdyQz6msI.mp4", training, gold)


def test_import_does_not_overwrite_without_force(tmp_path):
    training, gold = _dirs(tmp_path)
    training.mkdir()
    (training / "abcDEF12345.json").write_text("{}")
    with pytest.raises(ValueError, match="--force"):
        imp.import_file(_file(tmp_path), "training", VIDEO, CACHE_PATH, training, gold)
    imp.import_file(_file(tmp_path), "training", VIDEO, CACHE_PATH, training, gold, force=True)
    assert json.loads((training / "abcDEF12345.json").read_text())["role"] == "training"


def test_refusal_names_every_problem_and_writes_nothing(tmp_path):
    training, gold = _dirs(tmp_path)
    with pytest.raises(ValueError) as e:
        imp.import_file(_file(tmp_path, role="gold", fps=30.0), "training", VIDEO, CACHE_PATH, training, gold)
    assert "role is 'gold'" in str(e.value) and "30.0 fps" in str(e.value)
    assert not training.exists()


def test_existing_label_files_pass_the_class_and_overlap_checks():
    """The live label files would pass the class and overlap checks: the import rules
    describe files RunItBack already has."""
    root = Path(__file__).resolve().parent.parent
    files = sorted((root / "data" / "scene_classifier").glob("*_labels/*.json"))
    if not files:
        pytest.skip("no label files in this checkout")
    for path in files:
        data = json.loads(path.read_text())
        problems = imp.check_label_file(data, path.name, data.get("role", "training"), VIDEO,
                                        imp.schema_classes())
        codes = {c for c, _ in problems} - {"video_properties_missing", "duration_mismatch"}
        assert not codes, (path.name, problems)


@pytest.mark.xfail(strict=True, reason="The five games labelled before the fields existed have no characters, and "
                   "the two gold games no stage. The owner is supplying them; remove this mark when they are written.")
def test_every_labelled_game_in_the_label_folders_has_its_stage_and_characters():
    """The stage and both characters are required. The desktop tool saves straight into the
    label folders and never refuses a save, so this is where a game with one unset is stopped."""
    root = Path(__file__).resolve().parent.parent
    fields = imp.schema_group_fields()
    problems = [(path.name, message)
                for path in sorted((root / "data" / "scene_classifier").glob("*_labels/*.json"))
                for game in json.loads(path.read_text()).get("games", [])
                for _, message in imp.field_problems(game, fields)]
    assert not problems, problems


def test_import_refuses_a_labelled_game_with_a_required_field_unset(tmp_path):
    training, gold = _dirs(tmp_path)
    with pytest.raises(ValueError, match="character_p1 is not set"):
        imp.import_file(_file(tmp_path, games=[{
            "game_number": 1, "stage": "battlefield", "character_p2": "sonic", "start_sec": 0.0, "end_sec": 60.0,
            "labels": [{"start_sec": 0.0, "end_sec": 60.0, "class": "both_grounded", "source": "human"}],
            "mode": "local", "labelled_by": ["handle-one"]}]), "training", VIDEO, CACHE_PATH, training, gold)
    assert not (training / "abcDEF12345.json").exists()
