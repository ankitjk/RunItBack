"""Label format 1: tools/label_segments.py against the shared cases in label_format/cases/.

The cases are data files so that every tool that reads or writes label files
(scene_labeler.py here, runitback-labeler, the web labeller) can run the same
ones. label_format/README.md says how a runner works.
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "label_format" / "cases"
TIME_TOLERANCE = 1e-6

sys.path.insert(0, str(ROOT / "tools"))
spec = importlib.util.spec_from_file_location("label_segments", ROOT / "tools" / "label_segments.py")
ls = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ls)
spec = importlib.util.spec_from_file_location("import_labels", ROOT / "tools" / "import_labels.py")
imp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(imp)


def _cases(folder: str):
    paths = sorted((CASES / folder).glob("*.json"))
    assert paths, f"no cases in {CASES / folder}"
    return [pytest.param(json.loads(p.read_text()), id=p.stem) for p in paths]


def same(a, b) -> bool:
    """Structural equality: key order ignored, numbers equal within TIME_TOLERANCE."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= TIME_TOLERANCE
    return a == b


def _segments(dicts: list[dict]) -> list:
    game = ls.VideoLabels.from_dict({"video_id": "x", "games": [{"game_number": 1, "labels": dicts}]}).games[0]
    return game.labels


def _dicts(segments: list) -> list[dict]:
    video = ls.VideoLabels("x", "", [ls.GameLabels(1, labels=segments)])
    return video.to_dict()["games"][0]["labels"]


def apply(labels: list, edit: dict) -> list:
    op = edit["op"]
    if op == "label":
        return ls.overwrite(labels, edit["start"], edit["end"], edit["class"])
    index = ls.segment_at(labels, edit["at"])
    if index is None:
        raise ls.EditError(f"no segment at {edit['at']}")
    if op == "set_class":
        return ls.set_class(labels, index, edit["class"])
    if op == "cut":
        return ls.split(labels, index, edit["at"])
    if op == "move_edge":
        return ls.move_edge(labels, index, edit["edge"], edit["to"])
    if op == "delete":
        return ls.delete(labels, index)
    raise ValueError(f"unknown op {op!r}")


@pytest.mark.parametrize("case", _cases("edits"))
def test_edit_case(case):
    before = _segments(case["before"])
    if case.get("refused"):
        with pytest.raises(ls.EditError):
            apply(before, case["edit"])
        return
    after = _dicts(apply(before, case["edit"]))
    assert same(after, case["after"]), f"{case['rule']}\n got:      {after}\n expected: {case['after']}"
    assert not ls.overlaps(_segments(after))


@pytest.mark.parametrize("case", _cases("roundtrip"))
def test_roundtrip_case(case):
    saved = ls.VideoLabels.from_dict(json.loads(json.dumps(case["file"]))).to_dict()
    expected = case.get("saved", case["file"])
    assert same(saved, expected), f"{case['rule']}\n got:      {saved}\n expected: {expected}"


@pytest.mark.parametrize("case", _cases("import"))
def test_import_case(case):
    problems = imp.check_label_file(json.loads(json.dumps(case["file"])), case["file_name"], case["import_as"],
                                    case["video"], imp.schema_classes(), case.get("benchmark_video_ids", []),
                                    case.get("group_fields", []))
    codes = sorted({code for code, _ in problems})
    assert codes == sorted(case["refused"]), f"{case['rule']}\n got: {problems}"
    if "gold_games_counted" in case:
        assert imp.gold_games_counted(case["file"]) == case["gold_games_counted"], case["rule"]


def test_every_case_states_its_rule():
    for path in CASES.rglob("*.json"):
        assert json.loads(path.read_text()).get("rule"), path


def test_the_schema_file_is_up_to_date():
    result = subprocess.run([sys.executable, str(ROOT / "tools" / "make_label_schema.py"), "--check"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr + result.stdout


def test_the_schema_matches_the_label_tool():
    schema = json.loads((ROOT / "label_format" / "schemas" / "runitback.json").read_text())
    assert [c["id"] for c in schema["classes"]] == ls.SCENE_CLASSES
    assert [c["key"] for c in schema["classes"]][:10] == [str(i) for i in range(10)]
    assert len({c["key"] for c in schema["classes"]}) == len(schema["classes"])


def test_the_stage_list_matches_the_analysis_code():
    from runitback.cv.stage_detector import Stage

    assert list(ls.STAGES) == [s.value for s in Stage if s.value != ls.UNKNOWN_STAGE]
    assert {k: v for k, v in ls.STAGES.items()} == {s.value: s.display_name for s in Stage if s.value != "unknown"}


def test_the_schema_group_fields_are_usable():
    schema = json.loads((ROOT / "label_format" / "schemas" / "runitback.json").read_text())
    class_keys = {c["key"] for c in schema["classes"]}
    for field in schema["group_fields"]:
        assert field["key"] not in class_keys, f"{field['id']} key {field['key']} is a class key"
        assert field["default"] in [v["id"] for v in field["values"]]
    stage = next(f for f in schema["group_fields"] if f["id"] == "stage")
    assert [v["id"] for v in stage["values"]] == [ls.UNKNOWN_STAGE, *ls.STAGES, ls.OTHER_STAGE]
    # The stage and both characters must be set on every labelled game.
    assert [f["id"] for f in schema["group_fields"] if f.get("required")] == ["stage", "character_p1", "character_p2"]


def test_the_character_fields_list_the_whole_roster():
    spec = importlib.util.spec_from_file_location("make_label_schema", ROOT / "tools" / "make_label_schema.py")
    mls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mls)
    schema = json.loads((ROOT / "label_format" / "schemas" / "runitback.json").read_text())
    roster = [c["name"] for c in json.loads((ROOT / "data" / "characters.json").read_text())["characters"]]
    fields = {f["id"]: f for f in schema["group_fields"]}
    assert [f for f in fields if f.startswith("character")] == ["character_p1", "character_p2"]
    for field_id, side in (("character_p1", "left"), ("character_p2", "right")):
        field = fields[field_id]
        assert side in field["name"], "the name is the only place a labeller reads which player is which"
        assert field["default"] == "unknown" and field["values"][0] == {"id": "unknown", "name": "Unknown"}
        names = [v["name"] for v in field["values"][1:]]
        assert names == sorted(roster, key=str.lower)
        assert len({v["id"] for v in field["values"]}) == len(roster) + 1
    keys = [f["key"] for f in schema["group_fields"]] + [c["key"] for c in schema["classes"]]
    assert len(set(keys)) == len(keys)
    # Keys the web labeller keeps for itself.
    assert not {f["key"] for f in schema["group_fields"]} & {" ", "S", "E", "C", "K", "G", "[", "]"}


def test_a_character_id_is_spelled_like_its_reference_images():
    spec = importlib.util.spec_from_file_location("make_label_schema", ROOT / "tools" / "make_label_schema.py")
    mls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mls)
    assert mls.character_id("Mr. Game & Watch") == "mr_game_and_watch"
    assert mls.character_id("R.O.B.") == "rob"
    assert mls.character_id("Pyra/Mythra") == "pyra_mythra"
    assert mls.character_id("Pac-Man") == "pac_man"
    references = {p.name.rsplit("_", 1)[0] for p in (ROOT / "data" / "character_references" / "icon").glob("*.png")}
    assert references <= set(mls.load_characters())


def test_every_listed_example_image_exists():
    schema_dir = ROOT / "label_format" / "schemas"
    schema = json.loads((schema_dir / "runitback.json").read_text())
    for c in schema["classes"]:
        for example in c["examples"]:
            assert (schema_dir / example["image"]).is_file(), example["image"]
