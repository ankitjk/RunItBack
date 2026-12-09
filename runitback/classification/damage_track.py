"""Turning one player's damage reads into the damage the tracking uses.

The reader (`runitback/cv/ocr.py`) reads each frame on its own, and a few
percent of its reads are wrong, mostly while the number shakes after a hit: a
digit is lost (26 read as 2), or the decimal is glued on (9.9 read as 99). Read
as they come, each of those is a hit that never happened, or a fall that looks
like the start of a stock loss.

Within a stock, damage rises, falls a little (healing), or resets to 0 when the
stock is lost. A value that leaves and comes straight back did not happen. The
rules here use the reads on both sides of a read, so they need the whole series
and are not for live use.
"""

from __future__ import annotations

# How many readable frames after a read are looked at to judge it. At the
# pipeline's 0.5s frames this is 2 seconds, longer than the shake after a hit.
LOOKAHEAD_READS = 4
# Reads this far apart or less are the same number (the decimal is dropped, so
# 68.9 then 69.0 is a rise of 1).
SAME_VALUE = 1.0
# A stock loss resets damage to 0; a read at or under this is that reset.
RESET_MAX = 2.0
# More than any hit or string of hits adds between two frames half a second apart.
MAX_RISE = 100.0
# A read that jumps up and is followed by one at least this far below it was a
# misread, not a hit followed by healing.
MIN_BUMP_FALL = 10.0
# A fall that is not a reset is believed when the next read is this close to it.
FALL_AGREEMENT = 30.0


def reject_impossible_reads(reads: list[float | None]) -> list[float | None]:
    """Replace reads that cannot be the damage on screen with None.

    Args:
        reads: One player's damage per frame, None where nothing was read.

    Returns:
        A list of the same length. A read is removed when:
        - it falls below the damage before it and a later read, within
          LOOKAHEAD_READS readable frames, is back at that damage or above and
          the read after that one stays there (a dip: every read from the fall
          up to the return is removed);
        - it rises, and a later read within the same reach is back below it by
          MIN_BUMP_FALL or more without going under the damage before the rise,
          and the read after that one stays below (a bump: removed up to the
          return);
        - it rises by more than MAX_RISE and the next read does not carry on
          from it;
        - it falls to something that is not a reset and the next read does not
          agree with it.
    """
    cleaned = list(reads)
    readable = [i for i, value in enumerate(reads) if value is not None]
    accepted: float | None = None
    position = 0
    while position < len(readable):
        index = readable[position]
        value = reads[index]
        assert value is not None
        if accepted is None:
            accepted = value
            position += 1
            continue

        # One read more than the reach, to confirm a return found at its end.
        ahead = [reads[i] for i in readable[position + 1: position + 2 + LOOKAHEAD_READS]]
        ahead_values = [v for v in ahead if v is not None]
        rejected_through = position - 1  # last position in `readable` to remove, if any

        if value < accepted - SAME_VALUE:
            back = _return(ahead_values, lambda v: accepted - SAME_VALUE <= v <= accepted + MAX_RISE,
                           lambda v: v >= accepted - SAME_VALUE)
            if back is not None:
                rejected_through = position + back
            elif value > RESET_MAX and not (
                ahead_values and abs(ahead_values[0] - value) <= FALL_AGREEMENT and ahead_values[0] < accepted
            ):
                rejected_through = position
        elif value > accepted + SAME_VALUE:
            back = _return(ahead_values, lambda v: accepted - SAME_VALUE <= v <= value - MIN_BUMP_FALL,
                           lambda v: v <= value - MIN_BUMP_FALL)
            if back is not None:
                rejected_through = position + back
            elif value - accepted > MAX_RISE and not (
                ahead_values and value - SAME_VALUE <= ahead_values[0] <= value + MAX_RISE
            ):
                rejected_through = position

        if rejected_through >= position:
            for removed in readable[position: rejected_through + 1]:
                cleaned[removed] = None
            position = rejected_through + 1
        else:
            accepted = value
            position += 1
    return cleaned


def _return(values: list[float], is_back, stays_back) -> int | None:
    """Index of the first value that is back where the damage was, or None.

    One read is not enough when another follows it: the read after the return
    must stay on the same side, or the "return" is itself the misread (a hit
    from 0 to 33 read four times, then 7, then 64: the 7 is wrong, not the 33s).
    """
    for i, value in enumerate(values[:LOOKAHEAD_READS]):
        if is_back(value) and (i + 1 >= len(values) or stays_back(values[i + 1])):
            return i
    return None


def carry_forward(values: list[float | None], max_frames: int | None) -> list[float | None]:
    """Fill a missing value with the last one, for at most max_frames frames in a row.

    A number that was on screen a moment ago is still the best guess for a frame
    with no read, but not for ever: after max_frames missing frames the value
    stays None until the next read. None for max_frames carries without limit.
    """
    filled: list[float | None] = []
    last: float | None = None
    missing = 0
    for value in values:
        if value is not None:
            last, missing = value, 0
            filled.append(value)
            continue
        missing += 1
        filled.append(last if max_frames is None or missing <= max_frames else None)
    return filled
