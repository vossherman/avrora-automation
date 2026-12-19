"""Local resume metadata. No document bodies or native window identifiers."""

from dataclasses import asdict, dataclass
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from .runtime import Position, SECTION_ORDER


@dataclass(frozen=True)
class Checkpoint:
    paths: tuple[str, ...]
    labels: tuple[str, ...]
    sections: tuple[str, ...]
    point: Position

    def save(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as stream:
            tmp = Path(stream.name)
            json.dump(asdict(self), stream, ensure_ascii=False)
        try:
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)

    @classmethod
    def load(cls, path: Path):
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not all(isinstance(raw.get(k), list) and all(
                isinstance(s, str) for s in raw[k]) for k in ("paths", "labels", "sections")):
            raise ValueError("Повреждён список файлов сеанса.")
        point = Position(**raw["point"])
        paths = tuple(raw["paths"])
        if (len(paths) != len(raw["labels"]) or len(set(map(Path, paths))) != len(paths)
                or any(not Path(p).is_absolute() for p in paths)
                or not raw["sections"] or set(raw["sections"]) - set(SECTION_ORDER)
                or type(point.index) is not int or not 0 <= point.index < len(paths)
                or not isinstance(point.heading, str) or type(point.from_catalog) is not bool
                or not isinstance(point.last_action, str)):
            raise ValueError("Повреждена точка продолжения.")
        return cls(paths, tuple(raw["labels"]), tuple(raw["sections"]), point)
