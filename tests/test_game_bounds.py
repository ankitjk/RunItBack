"""Game boundaries from GO!/GAME! screens and the HUD (runitback/game_bounds.py).

Timelines are built from sampled frames every 0.5s, so no video is needed.
The shapes follow the real videos measured on 2026-11-30: a GO! inside the HUD
(the entrances show it), a character select GO! with no HUD (ISSUE-022), and
breaks of 15s or more without HUD between games.
"""

from runitback.game_bounds import FrameSignals, analysis_span, find_games


class Timeline:
    """Build a video's frame signals, 0.5s apart."""

    def __init__(self):
        self.frames: list[FrameSignals] = []
        self.go_times: list[float] = []  # every GO! marked, false ones included
        self.hud_starts: list[float] = []  # where each stretch of HUD begins

    def _add(self, seconds: float, hud: bool) -> "Timeline":
        for _ in range(round(seconds / 0.5)):
            self.frames.append(FrameSignals(len(self.frames) * 0.5, False, False, False, hud))
        return self

    def menu(self, seconds: float) -> "Timeline":
        return self._add(seconds, hud=False)

    def hud(self, seconds: float) -> "Timeline":
        if not self.frames or not self.frames[-1].hud:
            self.hud_starts.append(len(self.frames) * 0.5)
        return self._add(seconds, hud=True)

    def go(self) -> "Timeline":
        self.frames[-1].go = True
        self.go_times.append(self.frames[-1].timestamp)
        return self

    def game(self, flash: bool = True) -> "Timeline":
        self.frames[-1].game = True
        if flash:
            self.frames.append(FrameSignals(len(self.frames) * 0.5, False, False, True, True))
        return self

    def time_of(self, idx: int) -> float:
        return self.frames[idx].timestamp


def one_game(t: Timeline, go: bool = True, game: bool = True, length: float = 120) -> Timeline:
    """Character select (which looks like GO!), entrances, the game, results."""
    t.menu(10).go().menu(10)  # character select's false GO!
    t.hud(5)  # entrances
    if go:
        t.go()
    t.hud(length)
    if game:
        t.game()
    t.hud(3).menu(20)  # GAME! screen, then the results
    return t


def bounds(t: Timeline):
    found = find_games(t.frames)
    return found, [(t.time_of(g.start_idx), g.start_source, g.end_source) for g in found.games]


def test_three_clean_games_start_at_go_not_at_character_select():
    t = Timeline()
    for _ in range(3):
        one_game(t)
    found, games = bounds(t)
    assert [(s, e) for _, s, e in games] == [("go", "game")] * 3
    # Each game starts at its own GO!, not at the character select one before it.
    assert [start for start, _, _ in games] == t.go_times[1::2]
    assert found.counts["go_detected"] == 6 and found.counts["go_valid"] == 3


def test_a_missed_go_starts_the_game_where_the_hud_comes_on():
    t = Timeline()
    one_game(t)
    one_game(t, go=False)
    one_game(t)
    found, games = bounds(t)
    assert len(games) == 3
    assert games[1][1:] == ("hud", "game")
    assert games[1][0] == t.hud_starts[1]  # the entrances, 5s before where GO! would be
    assert any("No GO! found" in w for w in found.warnings)


def test_a_missed_game_screen_ends_the_game_where_the_hud_stops_and_keeps_the_next():
    t = Timeline()
    one_game(t)
    one_game(t, game=False)
    one_game(t)
    found, games = bounds(t)
    assert [(s, e) for _, s, e in games] == [("go", "game"), ("go", "hud"), ("go", "game")]
    second = found.games[1]
    # The last HUD frame before the 40s of results and character select after game 2.
    assert t.time_of(second.end_idx + 1) == t.hud_starts[2] - 40.0
    assert any("No GAME! found" in w for w in found.warnings)


def test_a_game_screen_without_a_white_flash_is_not_a_game_end():
    t = Timeline()
    t.menu(10).hud(5).go().hud(60).game(flash=False).hud(60).game().hud(3).menu(20)
    _, games = bounds(t)
    assert len(games) == 1 and games[0][2] == "game"


def test_a_false_go_inside_a_game_is_ignored():
    t = Timeline()
    t.menu(10).hud(5).go().hud(60).go().hud(60).game().hud(3).menu(20)
    found, games = bounds(t)
    assert games == [(t.go_times[0], "go", "game")]
    assert any("Ignored a GO!" in w for w in found.warnings)


def test_a_false_go_just_before_game_screen_does_not_replace_a_missed_go():
    t = Timeline()
    one_game(t)
    t.menu(10).menu(10).hud(5).hud(110).go().hud(10).game().hud(3).menu(20)
    found, games = bounds(t)
    assert len(games) == 2
    assert games[1] == (t.hud_starts[1], "hud", "game")


def test_a_replay_go_right_after_a_game_is_not_a_new_game():
    t = Timeline()
    t.menu(10).hud(5).go().hud(60).game().hud(3).hud(5).go().hud(10).menu(20)
    _, games = bounds(t)
    assert len(games) == 1


def test_a_last_game_without_game_screen_runs_to_the_video_end():
    t = Timeline()
    one_game(t)
    t.menu(20).hud(5).go().hud(60)
    found, games = bounds(t)
    assert games[-1][1:] == ("go", "video_end")
    assert found.games[-1].end_idx == len(t.frames) - 1


def test_a_short_stretch_is_not_a_game():
    t = Timeline()
    t.menu(10).hud(5).go().hud(10).game().hud(3).menu(20)
    found, games = bounds(t)
    assert games == []
    assert any("Dropped" in w for w in found.warnings)


def test_the_analysis_span_keeps_five_seconds_after_game_screen():
    t = Timeline()
    one_game(t)
    found = find_games(t.frames)
    game = found.games[0]
    start, end = analysis_span(game, len(t.frames))
    assert (start, end - game.game_idx) == (game.start_idx, 10)


def test_a_false_game_screen_just_before_the_real_one_does_not_end_the_game_early():
    # nmzdyQz6msI game 5: gameplay read as GAME! 6s before the real screen,
    # passing the flash check on the real screen's flash.
    t = Timeline()
    t.menu(10).hud(5).go().hud(100).game(flash=False).hud(6)
    real = len(t.frames) - 1
    t.game().hud(3).menu(20)
    found, games = bounds(t)
    assert len(games) == 1 and found.games[0].game_idx == real
    assert any("Moved the end of the game" in w for w in found.warnings)


def test_game_screen_hits_on_the_results_screen_do_not_move_the_end():
    # 7oPdiBsgSG0 game 1: GAME! hits for 6s on the results screen, after the
    # wipe's flash, with no flash after them.
    t = Timeline()
    t.menu(10).hud(5).go().hud(100).game()
    real = len(t.frames) - 2
    t.hud(3).menu(5)
    for _ in range(6):
        t.menu(1).game(flash=False)
    t.menu(20)
    found, _ = bounds(t)
    assert found.games[0].game_idx == real
