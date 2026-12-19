import math
import random

import pytest

from avrora_automation.human_input import HumanTiming, KeyStroke, choose_keystroke, keystroke_from_scan


@pytest.mark.parametrize("scan,expected", [
    (0x41, KeyStroke(1, 0x41, ())),
    (0x141, KeyStroke(1, 0x41, ("SHIFT",))),
    (0x651, KeyStroke(1, 0x51, ("CTRL", "ALT"))),       # AltGr
    (0x751, KeyStroke(1, 0x51, ("CTRL", "ALT", "SHIFT"))),
    (0x241, None),                                       # Ctrl-only: control char
    (0x841, None),                                       # Hankaku state
    (-1, None), (0xFFFF, None),
])
def test_keystroke_decoding(scan, expected):
    assert keystroke_from_scan(1, scan) == expected


def test_active_layout_is_preferred_then_installed_order():
    tables = {1: {"a": 0x41}, 2: {"a": 0x51, "ф": 0x41}}
    scan = lambda char, layout: tables[layout].get(char, -1)
    assert choose_keystroke("a", 2, (1, 2), scan).layout == 2
    assert choose_keystroke("ф", 1, (1, 2), scan).layout == 2
    assert choose_keystroke("«", 1, (1, 2), scan) is None


def test_dead_key_mapping_is_skipped():
    scan = lambda char, layout: None if layout == 1 else 0x41
    assert choose_keystroke("^", 1, (1, 2), scan).layout == 2


def test_invalid_mean_is_rejected():
    for value in (0, -1, math.inf, math.nan):
        with pytest.raises(ValueError):
            HumanTiming(value)


def test_mouse_path_ends_exactly_and_bows():
    timing = HumanTiming(0.11, random.Random(5))
    path = timing.mouse_path((0, 0), (1000, 0))
    points = [point for point, _ in path]
    assert points[-1] == (1000, 0)
    assert 8 <= len(points) <= 40
    assert all(delay >= 0 for _, delay in path)
    assert sum(delay for _, delay in path) == pytest.approx(0.14)
    assert sum(delay for _, delay in timing.mouse_path((0, 0), (4000, 0))) == pytest.approx(0.25)
    xs = [x for x, _ in points]
    assert xs == sorted(xs)  # moves forward, no jitter backwards


def test_tiny_move_is_a_single_step():
    timing = HumanTiming(0.11, random.Random(5))
    assert timing.mouse_path((10, 10), (11, 10)) == [((11, 10), 0.0)]


def test_double_click_gap_respects_system_limit():
    timing = HumanTiming(0.11, random.Random(9))
    assert all(timing.double_gap(0.2) <= 0.12 for _ in range(200))
