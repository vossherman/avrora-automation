"""Local time estimates only. Never use these records to authorize or skip input."""

from itertools import groupby
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from .model import decode_text, is_placeholder, parse_document
from .steps import alignment, desired_steps
from .text_progress import record_key, record_sizes
from .windows_backend import catalog_matches


SECTION_KEYS = {"method": "method2", "algorithm": "algo2", "source": "code", "tests": "tests"}


def work_number(label):
    match = re.match(r"^(?:задание\s+)?((?:\d+|[а-яёa-z]+)(?:[_.]\d+)+)(?=\s|$)",
                     label.strip(), re.I)
    return match[1].casefold().replace("_", ".") if match else ""


def _normalized(label):
    value = " ".join(label.casefold().split()).removeprefix("задание ")
    number = work_number(value)
    return number + value[len(number):] if number else value


class WorkHistory:
    """One local snapshot per actual title, merging only successful sections."""

    def __init__(self, path: Path):
        self.path = path
        self.entries = {}
        self.warning = ""
        try:
            records = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(records, dict) or records.get("version") != 1:
                raise ValueError()
            for title, record in records["works"].items():
                label = record["label"]
                result = parse_document(record["data"]).without_reference_checks()
                if not isinstance(label, str) or not result.ok:
                    raise ValueError()
                self.entries[title] = (label, result.document)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            self.warning = "История заполнения прочитана не полностью. Для неизвестных работ показано полное время."

    def lookup(self, label, *, confirmed=False):
        entries = self.entries
        key = _normalized(label)
        if key in entries:
            return entries[key][1]
        if confirmed or not key:
            return None
        # A filename alias or a bare number is just a preliminary hint.
        number = work_number(label)
        found = [doc for title, (alias, doc) in entries.items()
                 if catalog_matches(title, label) or
                 (number and work_number(title) == number) or
                 (not number and key == _normalized(alias))]
        return found[0] if len(found) == 1 else None

    def remember(self, title, label, document, sections):
        key = _normalized(title)
        if not key:
            return
        previous = self.lookup(title, confirmed=True)
        data = dict(previous.raw) if previous else {"version": 1}
        for section in sections:
            name = SECTION_KEYS[section]
            if name in document.raw:
                data[name] = document.raw[name]
        result = parse_document(data).without_reference_checks()
        if not result.ok:
            raise ValueError("Невозможно объединить разделы истории.")
        updated = {**self.entries, key: (label, result.document)}
        payload = {"version": 1, "works": {t: {"label": alias, "data": doc.raw}
                                           for t, (alias, doc) in updated.items()}}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile("w", dir=self.path.parent, delete=False, encoding="utf-8") as stream:
            tmp = Path(stream.name)
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        finally:
            tmp.unlink(missing_ok=True)
        self.entries = updated


def _changes(current, old, keys, decode=False):
    size = 0
    for key in keys:
        value = current.get(key, "")
        previous = old.get(key, "")
        if decode:
            value, previous = decode_text(value), decode_text(previous)
        if previous != value:
            size += len(value)
    return size


def _groups(rows):
    return [list(group) for _, group in groupby(rows, key=lambda row: row["no"])]


def _step_costs(card, prior):
    rows = [r for r in card["algo"] if not is_placeholder(r, "row")]
    old = [r for r in prior.get("algo", []) if not is_placeholder(r, "row")]
    groups = _groups(old)
    slots = alignment(desired_steps(old), desired_steps(rows))
    for group, slot in zip(_groups(rows), slots):
        previous = groups[slot] if slot is not None else []
        for i, row in enumerate(group):
            before = previous[i] if i < len(previous) else {}
            size = _changes(row, before, ("predicate", "actions", "comment"), decode=True)
            yield row, size, .12 if before else 1.5
            yield (row, "next"), _changes(row, before, ("next",)), .04


def _grid_costs(rows, old, category):
    prior = {r["name"]: r for r in old if not is_placeholder(r, category)}
    for row in rows:
        if not is_placeholder(row, category):
            before = prior.get(row["name"], {})
            size = _changes(row, before, ("name", "type", "desc", "semantics"))
            yield row, size, .2 + (1 if any(row.get(k) != before.get(k) for k in ("mod", "is_virtual")) else 0)


def _costs(doc, sections, previous):
    # Seconds here approximate the UI work even if no characters need typing.
    known = {key for key in sections if previous and SECTION_KEYS[key] in previous.raw
             and SECTION_KEYS[key] in doc.raw}
    for record, size in record_sizes(doc, set(sections) - known):
        yield record, size, 0
    if "method" in known:
        old = previous.method
        for key in ("objects", "functions", "custom"):
            yield from _grid_costs(doc.method["main"][key], old["main"][key], key)
        classes = {c["name"]: c for c in old["classes"]}
        for cls in doc.method["classes"]:
            if is_placeholder(cls, "classes"):
                continue
            before = classes.get(cls["name"], {})
            yield cls, _changes(cls, before, ("name", "desc")), 2
            for key in ("fields", "bases", "methods"):
                yield from _grid_costs(cls[key], before.get(key, []), key)
    if "algorithm" in known:
        def identity(card):
            return int(card["kind"]), card["class"], card["name"]
        cards = {identity(c): c for c in previous.algorithms if not is_placeholder(c, "algorithm")}
        for card in doc.algorithms:
            if is_placeholder(card, "algorithm"):
                continue
            before = cards.get(identity(card), {})
            yield card, _changes(card, before, ("class", "name", "access", "params", "ret", "func")), 2
            yield from _step_costs(card, before)
    if "source" in known:
        files = {f.name: f.content.replace("\r\n", "\n") for f in previous.files}
        for file in doc.files:
            content = file.content.replace("\r\n", "\n")
            yield file, 0 if files.get(file.name) == content else len(content), 4
    if "tests" in known:
        for i, test in enumerate(doc.tests):
            old = previous.tests[i] if i < len(previous.tests) else None
            size = sum(len(getattr(test, k) or "") for k in ("input", "output", "comment")
                       if (getattr(test, k) or "") != (getattr(old, k, None) or ""))
            yield test, size, 6


def plan(doc, sections, previous):
    return {record_key(row): (size, seconds) for row, size, seconds in _costs(doc, sections, previous)}


def totals(costs):
    return sum(c for c, _ in costs.values()), sum(s for _, s in costs.values())
