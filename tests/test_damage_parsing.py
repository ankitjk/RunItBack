"""Turning OCR text into a damage percentage - pure string logic, no OCR model.

The texts are ones PaddleOCR returned on real broadcasts. The game shows damage
as N.N%; the reader returns the whole number.
"""

import pytest

from runitback.cv.ocr import (
    damage_from_text_boxes,
    damage_from_whole_crop_text,
    extract_damage_value,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("118", 118.0),     # the large digits as their own text box: the usual case
        ("0", 0.0),
        ("O", 0.0),         # the 0 of 0.0% read as a letter
        ("118.9%", 118.0),  # the small decimal part attached
        ("118:", 118.0),
        ("17.", 17.0),
        ("-8", 8.0),        # a stroke of the portrait's edge read as a dash
        ("103X", 103.0),
        ("S5", 55.0),       # S misread for 5, in text that is mostly digits
        ("449%", 44.0),     # 44.9% with the point lost
        ("9%", None),       # the decimal part alone, large digits missed
        ("12345", None),
        ("U.0", None),
        ("P1", None),       # the player marker shown where the number was
        ("", None),
        ("%", None),
    ],
)
def test_parses_damage_text(text, expected):
    assert extract_damage_value(text) == expected


@pytest.mark.parametrize("tag", ["gleeb glob", "rohan", "Spence", "EO", "FF"])
def test_player_tag_is_not_damage(tag):
    # ISSUE-001: these used to parse as numbers ("gleeb glob" as 61, "rohan" as 0).
    assert extract_damage_value(tag) is None


def test_merged_decimal_is_recovered():
    # ISSUE-002: 118.9% read as "1189" used to be discarded as over 999.
    assert extract_damage_value("1189") == 118.0


@pytest.mark.parametrize(
    ("texts", "scores", "expected"),
    [
        (["68", "3%"], [0.99, 0.9], 68.0),            # large digits, then the decimal part
        (["O", "0%"], [0.9, 0.9], 0.0),
        (["17.", ".0%"], [0.9, 0.9], 17.0),
        (["Spence", "99", "6%"], [0.99, 0.9, 0.9], 99.0),  # a tag first is skipped, not parsed
        (["gleeb glob"], [0.99], None),
        (["3%"], [0.9], None),                        # only the decimal part was found
        (["68", "3%"], [0.2, 0.9], None),             # a poor read of the digits is not rescued
        ([], [], None),
    ],
)
def test_damage_from_text_boxes(texts, scores, expected):
    assert damage_from_text_boxes(texts, scores)[0] == expected


def test_confidence_is_the_used_box_alone():
    # Joined with the tag's 0.99 this used to average above the threshold.
    assert damage_from_text_boxes(["68", "kit"], [0.25, 0.99]) == (None, 0.99)
    assert damage_from_text_boxes(["68", "kit"], [0.8, 0.99]) == (68.0, 0.8)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("0.0%", 0.0),
        ("-0.0%", 0.0),
        ("O.%", 0.0),
        ("0%", 0.0),
        ("17.0%", 17.0),
        ("906", None),   # 90.6% with the point lost: where the whole number ends is unknown
        ("120", None),
        ("24", None),
        ("-6", None),
        ("", None),
    ],
)
def test_whole_crop_text_needs_the_decimal_point(text, expected):
    assert damage_from_whole_crop_text(text) == expected
