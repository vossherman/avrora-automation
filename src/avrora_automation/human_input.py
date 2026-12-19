"""Mouse timing and layout mapping utilities. Platform neutral."""
from __future__ import annotations

from dataclasses import dataclass
import math
import random


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


@dataclass(frozen=True)
class KeyStroke:
    """One character on a concrete layout: virtual key plus modifiers."""
    layout: int
    vk: int
    modifiers: tuple[str, ...]  # subset of ("SHIFT", "CTRL", "ALT"), in press order


def keystroke_from_scan(layout: int, scan: int) -> KeyStroke | None:
    """Decode a VkKeyScanEx result. Returns None for untypeable mappings."""
    if scan == -1 or scan == 0xFFFF:
        return None
    vk, state = scan & 0xFF, (scan >> 8) & 0xFF
    if vk in (0, 0xFF):
        return None
    modifiers = {0: (), 1: ("SHIFT",), 6: ("CTRL", "ALT"), 7: ("CTRL", "ALT", "SHIFT")}.get(state)
    if modifiers is None:  # Hankaku/Kana/other states are not a plain human chord.
        return None
    return KeyStroke(layout, vk, modifiers)


def choose_keystroke(character: str, current: int, layouts, scan) -> KeyStroke | None:
    """Prefer the active layout; otherwise the first installed layout typing it.

    scan(character, layout) -> VkKeyScanEx-like int or None for dead keys.
    """
    order = [current] + [layout for layout in layouts if layout != current]
    for layout in order:
        result = scan(character, layout)
        stroke = keystroke_from_scan(layout, result) if result is not None else None
        if stroke is not None:
            return stroke
    return None


class HumanTiming:
    """Mouse movement and click timing. Pass rng for deterministic tests."""

    def __init__(self, mean_gap: float, rng: random.Random | None = None):
        if not math.isfinite(mean_gap) or mean_gap <= 0:
            raise ValueError("Средняя пауза должна быть положительной")
        self.rng = rng or random.Random()

    def mouse_travel(self, distance: float) -> float:
        return min(0.25, 0.04 + distance / 10_000)

    def mouse_settle(self) -> float:
        """Arrival -> button down."""
        return 0.04

    def mouse_hold(self) -> float:
        return self.rng.uniform(0.05, 0.12)

    def double_gap(self, limit_seconds: float) -> float:
        """Between the clicks of a double click, safely below the system limit."""
        high = min(0.16, limit_seconds * 0.6)
        return self.rng.uniform(min(0.06, high), high)

    def mouse_path(self, start: tuple[int, int], end: tuple[int, int]) -> list[tuple[tuple[int, int], float]]:
        """Points (excluding start, ending exactly at end) with per-step delays.

        Quadratic Bezier with a sideways bow and ease-in-out timing.
        """
        (x0, y0), (x1, y1) = start, end
        distance = math.hypot(x1 - x0, y1 - y0)
        if distance < 3:
            return [(end, 0.0)]
        total = self.mouse_travel(distance)
        steps = int(_clamp(distance / 25, 8, 40))
        bow = self.rng.uniform(-0.18, 0.18) * distance
        nx, ny = -(y1 - y0) / distance, (x1 - x0) / distance
        cx, cy = (x0 + x1) / 2 + nx * bow, (y0 + y1) / 2 + ny * bow
        points: list[tuple[tuple[int, int], float]] = []
        previous_t = 0.0
        for index in range(1, steps + 1):
            u = index / steps
            t = u * u * (3 - 2 * u)  # smoothstep: slow start and finish
            x = (1 - t) ** 2 * x0 + 2 * (1 - t) * t * cx + t * t * x1
            y = (1 - t) ** 2 * y0 + 2 * (1 - t) * t * cy + t * t * y1
            point = (x1, y1) if index == steps else (round(x), round(y))
            points.append((point, total * (u - previous_t)))
            previous_t = u
        return points
