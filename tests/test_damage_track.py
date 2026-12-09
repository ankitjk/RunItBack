"""Damage tracking: which reads are dropped as impossible, and how gaps are filled.

Each series is one player's damage per frame (0.5s apart), None where the reader
returned nothing. The misreads are ones the reader made on the damage truth set
(data/damage_truth/damage_truth.json).
"""

import pytest

from runitback.classification.damage_track import carry_forward, reject_impossible_reads

N = None


def kept(reads):
    return reject_impossible_reads([None if r is None else float(r) for r in reads])


@pytest.mark.parametrize(("reads", "expected"), [
    # A digit lost while the number shakes: 26 read as 2, then 26 again.
    ([26, 2, 26, 30], [26, N, 26, 30]),
    # The same, lasting several frames.
    ([26, 2, 2, 2, 27], [26, N, N, N, 27]),
    # With frames that had no read in between.
    ([26, N, 2, N, 26], [26, N, N, N, 26]),
    # A leading digit lost just before the stock is lost: 153 read as 53.
    ([153, 53, 0, 0, 0, 0], [153, N, 0, 0, 0, 0]),
])
def test_a_fall_that_comes_back_or_is_not_confirmed_is_dropped(reads, expected):
    assert kept(reads) == expected


@pytest.mark.parametrize(("reads", "expected"), [
    # The decimal glued on: 9.9 read as 99, 77.8 read as 778.
    ([9, 99, 12], [9, N, 12]),
    ([77, 778, 80], [77, N, 80]),
    # Nothing after it to confirm a rise of 700.
    ([77, 778], [77, N]),
])
def test_a_rise_that_comes_back_or_is_too_large_is_dropped(reads, expected):
    assert kept(reads) == expected


@pytest.mark.parametrize("reads", [
    [120, 0, 0, 0, 0, 5],      # a stock loss
    [20, 45, 45, 60],          # hits
    [0, 62, 62, 80],           # a strong hit from 0
    [50, 40, 40, 45],          # healing
    [50, 70, 65, 65],          # a hit, then a little healing
    [30, 0, 0, 0, 0, 0, 12],   # a stock lost at low damage, hit again after the respawn
])
def test_what_can_happen_is_kept(reads):
    assert kept(reads) == [float(r) for r in reads]


def test_a_wrong_first_read_is_recovered_from():
    # Nothing comes before the first read to judge it by; the true reads after it
    # agree with each other and are kept.
    assert kept([778, 80, 82, 85]) == [778.0, 80.0, 82.0, 85.0]


def test_a_misread_right_after_a_real_hit_is_the_read_dropped():
    # 62 read as 6 right after the hit to 62: the hit stays, the 6 goes.
    assert kept([5, 62, 6, 62, 63]) == [5.0, 62.0, N, 62.0, 63.0]


def test_a_misread_after_a_real_hit_does_not_undo_the_hit():
    # Seen in Ken vs Sonic game 3: a hit from 0 to 33 read four times, then 57
    # read as 7, then 64. The 7 is the wrong read.
    assert kept([0, 0, 33, 33, 33, 33, 7, 64, 64]) == [0.0, 0.0, 33.0, 33.0, 33.0, 33.0, N, 64.0, 64.0]


def test_series_without_reads():
    assert kept([]) == []
    assert kept([N, N]) == [N, N]


def test_carry_forward_stops_after_the_limit():
    assert carry_forward([1.0, N, N, N, 2.0, N], 2) == [1.0, 1.0, 1.0, N, 2.0, 2.0]


def test_carry_forward_without_a_limit():
    assert carry_forward([N, 1.0, N, N, N], None) == [N, 1.0, 1.0, 1.0, 1.0]


def test_detector_keeps_the_reads_and_tracks_from_them():
    from runitback.classification.detector import MAX_CARRIED_FRAMES, GameStateDetector
    from runitback.classification.states import FrameState

    p1_reads = [26.0, 2.0, 26.0] + [N] * (MAX_CARRIED_FRAMES + 1)
    frames = [
        FrameState(timestamp=i * 0.5, frame_index=i, p1_damage=r, p2_damage=N, p1_damage_read=r, p2_damage_read=N)
        for i, r in enumerate(p1_reads)
    ]
    GameStateDetector._track_damage(frames)

    assert [f.p1_damage_read for f in frames] == p1_reads
    # The misread 2 is replaced by the value before it; the last value is carried
    # for MAX_CARRIED_FRAMES frames and then given up (ISSUE-030).
    assert [f.p1_damage for f in frames] == [26.0] * (3 + MAX_CARRIED_FRAMES) + [N]
    assert [f.p1_visible for f in frames] == [True] * (3 + MAX_CARRIED_FRAMES) + [False]
    assert all(f.p2_damage is None and not f.p2_visible for f in frames)
