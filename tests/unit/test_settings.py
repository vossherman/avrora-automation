import json

import pytest

from avrora_automation.settings import Settings, load_settings, parse_settings, save_settings, save_zoom_percent
from avrora_automation.zoom import scaled_font_size, stepped_zoom


def test_round_trip_preserves_user_preferences_without_document(tmp_path):
    path = tmp_path / "user" / "settings.json"
    expected = Settings(0.11, 0.5, 12, "Аврора — окно", "Работа 2.1",
                        sections=("method", "source"), reference_checks=False,
                        pause_on_error=False, journal_visible=True, show_border=False)
    assert save_settings(expected, path) == path
    actual, warning = load_settings(path)
    assert actual == expected
    assert warning == ""
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {
        "version", "character_pause", "action_pause", "timeout", "window_title", "task_label", "zoom_percent",
        "sections", "reference_checks", "pause_on_error", "journal_visible", "show_border",
    }
    assert not path.with_suffix(".json.tmp").exists()


@pytest.mark.parametrize("contents", ['{', '[]', '{"version":2}', '{"version":true}', '{"version":1,"timeout":0}',
                                     '{"version":1,"character_pause":NaN}', '{"version":1,"task_label":null}'])
def test_corrupt_preferences_fall_back_without_crashing(tmp_path, contents):
    path = tmp_path / "settings.json"
    path.write_text(contents, encoding="utf-8")
    settings, warning = load_settings(path)
    assert settings == Settings()
    assert warning
    assert path.read_text(encoding="utf-8") == contents


def test_missing_file_uses_defaults_without_warning(tmp_path):
    assert load_settings(tmp_path / "missing.json") == (Settings(), "")


def test_version_one_preferences_without_zoom_load_at_100_percent(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"version":1,"character_pause":0.4,"action_pause":0.7,"timeout":15,"window_title":"old","task_label":"task"}', encoding="utf-8")
    settings, warning = load_settings(path)
    assert settings == Settings(0.4, 0.7, 15, "old", "task", 100)
    assert warning == ""


def test_zoom_round_trip_and_independent_save_preserves_other_preferences(tmp_path):
    path = tmp_path / "settings.json"
    original = Settings(0.2, 0.8, 20, "window", "task", 140)
    save_settings(original, path)
    save_zoom_percent(160, path)
    actual, warning = load_settings(path)
    assert actual == Settings(0.2, 0.8, 20, "window", "task", 160)
    assert warning == ""


def test_independent_zoom_save_preserves_in_progress_invalid_timing(tmp_path):
    path = tmp_path / "settings.json"
    data = {"version": 1, "character_pause": 0.11, "action_pause": "unfinished", "timeout": 10,
            "window_title": "window", "task_label": "task"}
    path.write_text(json.dumps(data), encoding="utf-8")
    save_zoom_percent(120, path)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["action_pause"] == "unfinished"
    assert saved["window_title"] == "window"
    assert saved["zoom_percent"] == 120


@pytest.mark.parametrize("value", [50, 210, 105, True, "120", None])
def test_invalid_zoom_is_rejected_without_overwriting(tmp_path, value):
    path = tmp_path / "settings.json"
    save_settings(Settings(), path)
    before = path.read_bytes()
    with pytest.raises(ValueError):
        save_zoom_percent(value, path)
    assert path.read_bytes() == before


@pytest.mark.parametrize("baseline,zoom,expected", [(10, 60, 6), (10, 150, 15), (-11, 150, -16)])
def test_font_scaling_uses_unmodified_baseline(baseline, zoom, expected):
    assert scaled_font_size(baseline, zoom) == expected


def test_zoom_steps_stop_at_boundaries():
    assert stepped_zoom(100, 1) == 110
    assert stepped_zoom(100, -1) == 90
    assert stepped_zoom(200, 1) == 200
    assert stepped_zoom(60, -1) == 60


def test_comma_decimal_and_zero_action_pause():
    assert parse_settings("0,11", "0", "10").character_pause == 0.11
    assert parse_settings(0.01, 0, 1).action_pause == 0


@pytest.mark.parametrize("field,value", [("character_pause", -1), ("character_pause", 0),
                                         ("character_pause", 11), ("action_pause", float("inf")),
                                         ("action_pause", 31), ("timeout", 0), ("timeout", 121),
                                         ("timeout", "NaN"), ("timeout", True)])
def test_invalid_timings_cannot_overwrite_valid_preferences(tmp_path, field, value):
    path = tmp_path / "settings.json"
    save_settings(Settings(), path)
    before = path.read_bytes()
    values = {"character_pause": 0.11, "action_pause": 0.25, "timeout": 10, field: value}
    with pytest.raises(ValueError):
        save_settings(Settings(**values), path)
    assert path.read_bytes() == before
