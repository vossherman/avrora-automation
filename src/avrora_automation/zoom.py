"""Pure helpers for stable UI font scaling."""

MIN_ZOOM = 60
MAX_ZOOM = 200
ZOOM_STEP = 10


def scaled_font_size(baseline_size: int, zoom_percent: int) -> int:
    """Scale Tk's signed font size from its original baseline (negative means pixels)."""
    magnitude = max(1, round(abs(baseline_size) * zoom_percent / 100))
    return -magnitude if baseline_size < 0 else magnitude


def stepped_zoom(current: int, direction: int) -> int:
    return max(MIN_ZOOM, min(MAX_ZOOM, current + (ZOOM_STEP if direction > 0 else -ZOOM_STEP)))
