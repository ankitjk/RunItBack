"""tools/make_label_skeleton.py: the skeleton file built from detected games."""

import importlib.util
import sys
from pathlib import Path

import pytest

from runitback.game_bounds import DetectedGame, GameBounds

TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))


def _load_tool(name: str):
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


skel = _load_tool("make_label_skeleton")
from label_segments import VideoLabels  # noqa: E402

TIMES = [i * 0.5 for i in range(1300)]  # a 650s video sampled every 0.5s


def _skeleton(games, role="training", frame_count=39000, fps=60.0):
    bounds = GameBounds(games, {"games": len(games)}, ["a warning"])
    return skel.build_skeleton("vid123", ".video_cache/vid123.mp4", role, fps, frame_count, [1920, 1080],
                               bounds, TIMES)


def _game(go, game, start=None, end=None, start_source="go", end_source="game"):
    """Times in seconds; indices are time * 2."""
    s = start if start is not None else go
    e = end if end is not None else game
    return DetectedGame(int(s * 2), int(e * 2), int(go * 2) if go is not None else None,
                        int(game * 2) if game is not None else None, start_source, end_source)


def test_games_are_contiguous_and_end_ten_seconds_after_game_screen():
    data = _skeleton([_game(31.0, 193.5), _game(237.5, 427.0), _game(466.0, 633.5)])
    games = data["games"]
    assert [(g["start_sec"], g["end_sec"]) for g in games] == [(0.0, 203.5), (203.5, 437.0), (437.0, 650.0)]
    assert [(g["go_sec"], g["game_sec"]) for g in games] == [(31.0, 193.5), (237.5, 427.0), (466.0, 633.5)]
    assert all(g["status"] == "skeleton" and g["bounds_confirmed"] is False and g["labels"] == []
               for g in games)
    assert all(g["ends_with_game_screen"] for g in games)


def test_file_level_fields_record_the_video_and_how_bounds_were_found():
    data = _skeleton([_game(31.0, 193.5)], role="gold", frame_count=30000, fps=30.0)
    assert data["format"] == 1 and data["role"] == "gold"
    assert (data["fps"], data["duration_sec"], data["resolution"]) == (30.0, 1000.0, [1920, 1080])
    assert data["detection"]["method"] == skel.DETECTION_METHOD
    assert data["detection"]["warnings"] == ["a warning"]


def test_a_boundary_stays_ten_seconds_before_the_next_game():
    # The next game starts only 12s after GAME!: the boundary is pulled back to 2s after GAME!.
    data = _skeleton([_game(31.0, 193.5), _game(205.5, 400.0)])
    assert data["games"][0]["end_sec"] == 195.5


def test_missed_markers_are_null_and_their_sources_say_so():
    data = _skeleton([
        _game(None, 193.5, start=25.0, start_source="hud"),
        _game(237.5, None, end=430.0, end_source="hud"),
    ])
    first, second = data["games"]
    assert (first["go_sec"], first["start_source"]) == (None, "hud")
    assert (second["game_sec"], second["end_source"], second["ends_with_game_screen"]) == (None, "hud", False)


def test_times_sit_on_the_video_frame_grid():
    data = _skeleton([_game(31.0, 193.5), _game(237.5, 427.0)], frame_count=19390, fps=29.97)
    for g in data["games"]:
        for t in (g["start_sec"], g["end_sec"]):
            assert abs(t * 29.97 - round(t * 29.97)) < 1e-3
            assert t == round(t, 4)


def test_a_skeleton_round_trips_through_the_label_format_unchanged():
    data = _skeleton([_game(31.0, 193.5), _game(237.5, 427.0)])
    assert VideoLabels.from_dict(data).to_dict() == data


def test_an_unknown_role_is_refused():
    with pytest.raises(ValueError, match="role"):
        _skeleton([_game(31.0, 193.5)], role="test")


def test_video_arguments_resolve_to_the_label_tool_cache(tmp_path):
    for arg in ("https://www.youtube.com/watch?v=g5T1i-l9rrY", "https://youtu.be/g5T1i-l9rrY", "g5T1i-l9rrY"):
        video_id, path, url = skel.resolve_video(arg)
        assert (video_id, path) == ("g5T1i-l9rrY", Path(".video_cache/g5T1i-l9rrY.mp4"))
        assert url == "https://www.youtube.com/watch?v=g5T1i-l9rrY"
    local = tmp_path / "set.mp4"
    local.write_bytes(b"")
    assert skel.resolve_video(str(local)) == ("set", local, None)
    with pytest.raises(ValueError):
        skel.resolve_video("not a video!")


def test_a_role_that_contradicts_the_existing_label_file_is_refused(tmp_path):
    training, gold = tmp_path / "raw_labels", tmp_path / "gold_labels"
    training.mkdir()
    gold.mkdir()
    (gold / "g5T1i-l9rrY.json").write_text("{}")
    assert "use --role gold" in skel.role_conflict("g5T1i-l9rrY", "training", training, gold)
    assert skel.role_conflict("g5T1i-l9rrY", "gold", training, gold) is None
    assert skel.role_conflict("new-video", "training", training, gold) is None
