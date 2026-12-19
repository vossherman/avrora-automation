"""Small, versioned user preferences; never stores input documents or credentials."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import math
import os
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    character_pause: float = 0.0325
    action_pause: float = 0.25
    timeout: float = 10.0
    window_title: str = ""
    task_label: str = ""
    zoom_percent: int = 100
    sections: tuple[str, ...] = ("method", "algorithm", "source", "tests")
    reference_checks: bool = True
    pause_on_error: bool = True
    journal_visible: bool = False
    show_border: bool = True


def settings_path() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / ".config") / "AvroraAutomation" / "settings.json"


def parse_settings(character_pause, action_pause, timeout, window_title="", task_label="", zoom_percent=100,
                   sections=Settings.sections, reference_checks=True, pause_on_error=True, journal_visible=False, show_border=True) -> Settings:
    values = []
    for label, raw, minimum, maximum in (
        ("Средняя пауза между символами", character_pause, 0.01, 10),
        ("Пауза между действиями", action_pause, 0, 30),
        ("Предел ожидания", timeout, 0.1, 120),
    ):
        try:
            if isinstance(raw, bool):
                raise ValueError
            value = float(raw.replace(",", ".") if isinstance(raw, str) else raw)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{label}: укажите число секунд.") from None
        if not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError(f"{label}: допустимо от {minimum} до {maximum} с.")
        values.append(value)
    if not isinstance(window_title, str) or not isinstance(task_label, str):
        raise ValueError("Название окна и работы должны быть строками.")
    if type(zoom_percent) is not int or not 60 <= zoom_percent <= 200 or zoom_percent % 10:
        raise ValueError("Масштаб интерфейса должен быть от 60 до 200% с шагом 10%.")
    if not isinstance(sections, (list, tuple)) or any(key not in Settings.sections for key in sections):
        raise ValueError("Некорректный выбор разделов.")
    if any(type(flag) is not bool for flag in (reference_checks, pause_on_error, journal_visible, show_border)):
        raise ValueError("Некорректное значение флажка.")
    return Settings(*values, window_title, task_label, zoom_percent,
                    tuple(sections), reference_checks, pause_on_error, journal_visible, show_border)


def validate_zoom_percent(value: int) -> int:
    if type(value) is not int or not 60 <= value <= 200 or value % 10:
        raise ValueError("Масштаб интерфейса должен быть от 60 до 200% с шагом 10%.")
    return value


def save_zoom_percent(zoom_percent: int, path: Path | None = None) -> Path:
    """Update only zoom, preserving current or temporarily invalid GUI timing edits."""
    zoom_percent = validate_zoom_percent(zoom_percent)
    path = path if path is not None else settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {"version": 1, **asdict(Settings())}
    except (OSError, ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError(f"Не удалось сохранить масштаб: {exc}") from None
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("Не удалось сохранить масштаб: неподдерживаемый формат настроек.")
    data["zoom_percent"] = zoom_percent
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def load_settings(path: Path | None = None) -> tuple[Settings, str]:
    path = path if path is not None else settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise ValueError("неподдерживаемый формат")
        defaults = asdict(Settings())
        settings = parse_settings(**{key: data.get(key, value) for key, value in defaults.items()})
        return settings, ""
    except FileNotFoundError:
        return Settings(), ""
    except (OSError, ValueError, UnicodeError, RecursionError) as exc:
        return Settings(), f"Настройки не прочитаны; используются значения по умолчанию ({exc})."


def save_settings(settings: Settings, path: Path | None = None) -> Path:
    # Validate before touching an existing preference file.
    validated = parse_settings(**asdict(settings))
    path = path if path is not None else settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(json.dumps({"version": 1, **asdict(validated)}, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path
