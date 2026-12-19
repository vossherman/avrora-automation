"""Offline, fail-closed validation of the original client's JSON format.

The model preserves source values, including placeholders and unsupported fields.
Decoded textarea text is available through ``decode_text``; it is never written
back into the source model. Diagnostics describe representability, not C++ validity.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
import html
import json
import math
from pathlib import Path
import re
from typing import Any


@dataclass(frozen=True)
class Diagnostic:
    path: str
    code: str
    message: str
    severity: str = "error"


@dataclass(frozen=True)
class SourceFile:
    """A native code.files entry; source text is never decoded or normalized."""

    name: str
    content: str
    folder: int
    folder_name: str


@dataclass(frozen=True)
class TestCase:
    """Exact stdin/stdout text; None means the optional comment was omitted."""

    input: str
    output: str
    comment: str | None = None


@dataclass(frozen=True)
class Document:
    """Frozen record with detached JSON dictionaries (treat their contents as read-only)."""

    method: dict[str, Any]
    algorithms: tuple[dict[str, Any], ...]
    raw: dict[str, Any]
    counts: dict[str, int]
    files: tuple[SourceFile, ...] | None = None
    tests: tuple[TestCase, ...] | None = None


@dataclass(frozen=True)
class ValidationResult:
    document: Document | None
    diagnostics: tuple[Diagnostic, ...] = ()

    @property
    def ok(self) -> bool:
        return self.document is not None and not any(
            diagnostic.severity == "error" for diagnostic in self.diagnostics
        )

    def without_reference_checks(self) -> ValidationResult:
        """Keep class and method mismatches visible as non-blocking diagnostics."""
        return replace(self, diagnostics=tuple(
            replace(diagnostic, severity="warning")
            if diagnostic.severity == "error" and diagnostic.code in ("unknown_class", "undeclared_method")
            else diagnostic
            for diagnostic in self.diagnostics
        ))


_TAG = re.compile(r"<!--|<!|<\?|</?[A-Za-z][^>]*>")
_DECIMAL = re.compile(r"(?:0|[1-9][0-9]*)\Z")
_ACCESS = {"private", "protected", "public"}
_IGNORED = {"task_text", "mxGraphScheme"}
_DEVICE_NAME = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.IGNORECASE)


def decode_text(value: str) -> str:
    """Decode exactly once: literal <br/> to LF, then html.unescape.

    Escaped tags remain literal textarea text; raw tags other than the supported
    exact ``<br/>`` spelling cannot be transferred without an explicit policy.
    """
    if not isinstance(value, str):
        raise TypeError("Text must be a string")
    without_breaks = value.replace("<br/>", "\n")
    if _TAG.search(without_breaks):
        raise ValueError("Unsupported raw HTML markup")
    return html.unescape(without_breaks)


def encode_text(value: str) -> str:
    """Encode visible textarea text once, preserving literal entities and LF."""
    if not isinstance(value, str):
        raise TypeError("Text must be a string")
    return html.escape(value, quote=False).replace('"', "&quot;").replace("\n", "<br/>")


def is_placeholder(value: Any, category: str = "") -> bool:
    """Recognize genuinely empty form templates, never partially filled records."""
    if not isinstance(value, dict):
        return False
    if category in {"algorithm", "algorithms"}:
        return (
            value.get("kind", "0") in (0, "0")
            and all(value.get(key, "") == "" for key in ("class", "access", "name", "params", "ret", "func"))
            and isinstance(value.get("algo", []), list)
            and all(is_placeholder(row, "row") for row in value.get("algo", []))
        )
    if category in {"row", "rows"}:
        return all(value.get(key, "") == "" for key in ("predicate", "actions", "next", "comment"))
    if category in {"class", "classes"}:
        return (
            value.get("name", "") == value.get("desc", "") == ""
            and all(isinstance(value.get(key, []), list) and all(is_placeholder(row, key) for row in value.get(key, []))
                    for key in ("bases", "fields", "methods"))
        )
    text_keys = {"objects": ("name", "type", "desc"), "functions": ("name", "semantics"),
                 "custom": ("name",), "bases": ("name",),
                 "fields": ("name", "type", "semantics"), "methods": ("name", "semantics")}
    keys = text_keys.get(category, ("name", "type", "desc", "semantics"))
    return all(value.get(key, "") == "" for key in keys) and (
        category != "bases" or value.get("is_virtual", False) is False
    ) and ("mod" not in value or value["mod"] == ("public" if category == "bases" else "private"))


class _Pairs(list):
    pass


def _child(path: str, key: str) -> str:
    return f"{path}.{key}" if key.isidentifier() else f"{path}[{json.dumps(key, ensure_ascii=False)}]"


class _Validator:
    def __init__(self) -> None:
        self.diagnostics: list[Diagnostic] = []
        self.counts = dict.fromkeys(("objects", "functions", "custom", "classes", "bases", "fields",
                                    "methods", "algorithms", "rows", "steps", "placeholders", "files", "tests"), 0)

    def add(self, path: str, code: str, message: str, severity: str = "error") -> None:
        self.diagnostics.append(Diagnostic(path, code, message, severity))

    def materialize(self, value: Any, path: str = "$") -> Any:
        if isinstance(value, _Pairs):
            result = {}
            for key, item in value:
                target = _child(path, key)
                if key in result:
                    self.add(target, "duplicate_key", "Повторяющийся ключ JSON; импорт неоднозначен.")
                result[key] = self.materialize(item, target)
            return result
        if isinstance(value, list):
            return [self.materialize(item, f"{path}[{i}]") for i, item in enumerate(value)]
        return value

    def obj(self, value: Any, path: str, required: set[str], optional: set[str] | None = None) -> bool:
        if not isinstance(value, dict):
            self.add(path, "type", "Ожидается объект JSON.")
            return False
        for key in sorted(required - value.keys()):
            self.add(_child(path, key), "required", "Обязательное поле отсутствует.")
        for key in value:
            if not isinstance(key, str):
                self.add(path, "type", "Ключи JSON должны быть строками.")
            elif key not in required | (optional or set()):
                self.add(_child(path, key), "unknown_field", "Неизвестное поле сохранено, но не поддерживается импортом.")
        return True

    def array(self, value: Any, path: str) -> list[Any]:
        if not isinstance(value, list):
            self.add(path, "type", "Ожидается массив JSON.")
            return []
        return value

    def text(self, value: Any, path: str, *, nonempty: bool = False, codec: bool = False) -> bool:
        if not isinstance(value, str):
            self.add(path, "type", "Ожидается строка; null и числа не преобразуются автоматически.")
            return False
        if nonempty and not value.strip():
            self.add(path, "empty", "Содержательная запись требует непустого значения.")
        if codec:
            try:
                decode_text(value)
            except ValueError:
                self.add(path, "unsupported_markup", "Разрешён только буквальный <br/>; другие HTML-теги не поддерживаются.")
        return True

    def integer(self, value: Any, path: str, minimum: int) -> bool:
        if type(value) is not int or value < minimum:
            self.add(path, "type", f"Ожидается целое число >= {minimum}, bool не допускается.")
            return False
        return True

    def unique(self, rows: list[tuple[dict, str]], key: str = "name") -> None:
        seen: dict[str, str] = {}
        for row, path in rows:
            name = row.get(key)
            if isinstance(name, str) and name:
                if name in seen:
                    self.add(_child(path, key), "duplicate_name", f"Дубликат/перегрузка не поддерживается; первая запись: {seen[name]}.")
                seen[name] = path

    def source_files(self, raw: dict[str, Any]) -> tuple[SourceFile, ...] | None:
        if "code" not in raw:
            return None
        code = raw["code"]
        if not self.obj(code, "$.code", set(), {"version", "folders", "files"}):
            return None
        # Native metadata stays in raw: do not reinterpret versions or folder IDs.
        if "files" not in code:
            return None
        files = []
        seen: dict[str, str] = {}
        for i, row in enumerate(self.array(code["files"], "$.code.files")):
            path = f"$.code.files[{i}]"
            before = len(self.diagnostics)
            if not self.obj(row, path, {"name", "content", "folder", "folder_name"}):
                continue
            for key in ("name", "content", "folder_name"):
                self.text(row.get(key), path + "." + key)
            if type(row.get("folder")) is not int:
                self.add(path + ".folder", "type", "Ожидается целочисленный родной folder; bool не допускается.")
            name = row.get("name")
            if isinstance(name, str):
                if (not name or name in {".", ".."} or name.endswith((".", " "))
                        or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in name)
                        or _DEVICE_NAME.match(name)):
                    self.add(path + ".name", "unsafe_filename", "Нужно безопасное имя файла Windows без пути и зарезервированных имён.")
                identity = name.casefold()
                if identity in seen:
                    self.add(path + ".name", "duplicate_filename", "Имя файла повторяется без учёта регистра: " + seen[identity])
                seen[identity] = path
            if len(self.diagnostics) == before:
                files.append(SourceFile(name, row["content"], row["folder"], row["folder_name"]))
        self.counts["files"] = len(files)
        return tuple(files)

    def test_cases(self, raw: dict[str, Any]) -> tuple[TestCase, ...] | None:
        if "tests" not in raw:
            self.add("$.tests", "tests_missing", "Тесты не предоставлены; это не явно пустой набор tests: [].", "info")
            return None
        rows = self.array(raw["tests"], "$.tests")
        tests = []
        for i, row in enumerate(rows):
            path = f"$.tests[{i}]"
            before = len(self.diagnostics)
            if not self.obj(row, path, {"input", "output"}, {"comment"}):
                continue
            for key in ("input", "output", "comment"):
                if key == "comment" and key not in row:
                    continue
                if self.text(row.get(key), path + "." + key) and key != "comment" and "\t" in row[key]:
                    self.add(path + "." + key, "unsupported_tab", "Табуляция в input/output не входит в согласованный сценарий.")
            if len(self.diagnostics) == before:
                tests.append(TestCase(row["input"], row["output"], row.get("comment")))
        self.counts["tests"] = len(tests)
        return tuple(tests)

    def method_rows(self, value: Any, path: str, category: str) -> list[tuple[dict, str]]:
        schemas = {"objects": {"id", "name", "type", "desc"},
                   "functions": {"id", "name", "semantics"}, "custom": {"id", "name"},
                   "bases": {"id", "is_virtual", "name", "mod"},
                   "fields": {"id", "semantics", "name", "type", "mod"},
                   "methods": {"id", "semantics", "name"}}
        active = []
        ids: set[int] = set()
        for i, row in enumerate(self.array(value, path)):
            target = f"{path}[{i}]"
            if not self.obj(row, target, schemas[category]):
                continue
            placeholder = is_placeholder(row, category)
            self.counts["placeholders" if placeholder else category] += 1
            if self.integer(row.get("id"), target + ".id", 1):
                if row["id"] in ids:
                    self.add(target + ".id", "duplicate_id", "Технический id повторяется внутри таблицы.")
                ids.add(row["id"])
            for key in schemas[category] - {"id", "mod", "is_virtual"}:
                self.text(row.get(key), _child(target, key), nonempty=not placeholder)
            if "mod" in schemas[category] and (not isinstance(row.get("mod"), str) or row["mod"] not in _ACCESS):
                self.add(target + ".mod", "access", "Допустимы private/protected/public.")
            if category == "bases" and type(row.get("is_virtual")) is not bool:
                self.add(target + ".is_virtual", "type", "Ожидается bool.")
            if not placeholder:
                active.append((row, target))
        self.unique(active)
        return active

    def method(self, value: Any) -> dict[str, set[str]]:
        classes: dict[str, set[str]] = {}
        if not self.obj(value, "$.method2", {"main", "classes"}):
            return classes
        main = value.get("main")
        if self.obj(main, "$.method2.main", {"objects", "functions", "custom"}):
            for category in ("objects", "functions", "custom"):
                self.method_rows(main.get(category), f"$.method2.main.{category}", category)
        class_rows = []
        base_refs = []
        for i, item in enumerate(self.array(value.get("classes"), "$.method2.classes")):
            path = f"$.method2.classes[{i}]"
            if not self.obj(item, path, {"name", "desc", "bases", "fields", "methods"}):
                continue
            placeholder = is_placeholder(item, "classes")
            self.counts["placeholders" if placeholder else "classes"] += 1
            self.text(item.get("name"), path + ".name", nonempty=not placeholder)
            self.text(item.get("desc"), path + ".desc", nonempty=not placeholder)
            children = {category: self.method_rows(item.get(category), path + "." + category, category)
                        for category in ("bases", "fields", "methods")}
            if not placeholder:
                class_rows.append((item, path))
                name = item.get("name")
                if isinstance(name, str):
                    classes[name] = {row["name"] for row, _ in children["methods"] if isinstance(row.get("name"), str)}
                base_refs.extend((name, row.get("name"), p + ".name") for row, p in children["bases"])
        self.unique(class_rows)
        for owner, base, path in base_refs:
            if isinstance(base, str) and base not in classes:
                self.add(path, "unknown_class", "Базовый класс отсутствует в method2.classes.")
            if owner == base:
                self.add(path, "self_inheritance", "Класс не может наследовать себя.")
        return classes

    def steps(self, value: Any, path: str) -> None:
        rows = self.array(value, path)
        active: list[tuple[dict, str]] = []
        ids: set[int] = set()
        for i, row in enumerate(rows):
            target = f"{path}[{i}]"
            if not self.obj(row, target, {"id", "no", "predicate", "actions", "next", "comment"}, {"__rowspan"}):
                continue
            placeholder = is_placeholder(row, "row")
            self.counts["placeholders" if placeholder else "rows"] += 1
            if self.integer(row.get("id"), target + ".id", 0):
                if row["id"] in ids:
                    self.add(target + ".id", "duplicate_id", "Физический id повторяется.")
                ids.add(row["id"])
                if row["id"] != i:
                    self.add(target + ".id", "row_id", "id должен совпадать с физическим индексом строки.")
            self.integer(row.get("no"), target + ".no", 1)
            for key in ("predicate", "actions", "comment"):
                self.text(row.get(key), target + "." + key, codec=True)
            if self.text(row.get("next"), target + ".next") and not placeholder:
                if not _DECIMAL.fullmatch(row["next"]):
                    self.add(target + ".next", "next_format", "Ожидается строковое целое >= 0 без пробелов/знака.")
            if placeholder:
                if i != len(rows) - 1:
                    self.add(target, "placeholder_position", "Пустая штатная строка разрешена только в конце таблицы.")
                if "__rowspan" in row:
                    self.add(target + ".__rowspan", "rowspan", "У пустой строки не может быть объединения номера.")
            else:
                active.append((row, target))
        groups: list[list[tuple[dict, str]]] = []
        seen: set[int] = set()
        for row, target in active:
            number = row.get("no")
            if type(number) is not int or number < 1:
                continue
            if not groups or groups[-1][0][0]["no"] != number:
                if number in seen:
                    self.add(target + ".no", "step_group", "Строки одного шага должны быть соседними.")
                if number != len(groups) + 1:
                    self.add(target + ".no", "step_order", "Группы шагов должны идти последовательно с 1.")
                seen.add(number)
                groups.append([])
            groups[-1].append((row, target))
        self.counts["steps"] += len(groups)
        for group in groups:
            for j, (row, target) in enumerate(group):
                span = row.get("__rowspan")
                if "__rowspan" in row:
                    valid = self.obj(span, target + ".__rowspan", {"no"})
                    if not valid or type(span.get("no")) is not int or span["no"] != len(group) or j != 0 or len(group) < 2:
                        self.add(target + ".__rowspan", "rowspan", "Объединение задаётся только первой строкой и равно размеру группы >= 2.")
                elif j == 0 and len(group) > 1:
                    self.add(target + ".__rowspan", "rowspan", "У первой строки ветвления требуется размер группы.")
                if j == 0 and len(group) > 1 and row.get("predicate") == "":
                    self.add(target + ".predicate", "branch_predicate", "Первая строка ветвления требует предикат.")
                if len(group) == 1 and isinstance(row.get("predicate"), str) and row["predicate"]:
                    self.add(target + ".predicate", "branch_group", "Предикат создаёт ветвление, но группа содержит одну строку.")
                if len(group) > 1 and j == len(group) - 1 and isinstance(row.get("predicate"), str) and row["predicate"]:
                    self.add(target + ".predicate", "branch_terminal_predicate", "Предикат последней ветви автоматически создаст дополнительную строку группы.")
                if len(group) > 2:
                    self.add(target, "unsupported_branch_count", "Перенос более двух ветвей через UI ещё не подтверждён.")
                nxt = row.get("next")
                if isinstance(nxt, str) and _DECIMAL.fullmatch(nxt) and int(nxt) not in seen | {0}:
                    self.add(target + ".next", "next_target", "Целевой логический шаг отсутствует.")
        # Cycles and backward jumps intentionally remain valid.

    def algorithms(self, value: Any, classes: dict[str, set[str]] | None) -> None:
        seen: dict[tuple[Any, str, str], str] = {}
        for i, card in enumerate(self.array(value, "$.algo2")):
            path = f"$.algo2[{i}]"
            if not self.obj(card, path, {"kind", "class", "access", "name", "params", "ret", "func", "algo"}):
                continue
            placeholder = is_placeholder(card, "algorithm")
            self.counts["placeholders" if placeholder else "algorithms"] += 1
            kind_value = card.get("kind")
            kind = int(kind_value) if type(kind_value) is int and kind_value in range(4) or isinstance(kind_value, str) and kind_value in {"0", "1", "2", "3"} else None
            if kind is None:
                self.add(path + ".kind", "kind", "Допустимы только 0/1/2/3 или их строковые формы; bool запрещён.")
            for key in ("class", "access", "name", "params", "ret", "func"):
                self.text(card.get(key), path + "." + key,
                          nonempty=not placeholder and (key == "func" or key == "name" and kind in {0, 1} or key == "ret" and kind in {0, 1}))
            if not placeholder:
                cls, name, access = card.get("class"), card.get("name"), card.get("access")
                if kind == 0:
                    for key in ("class", "access"):
                        if isinstance(card.get(key), str) and card[key]:
                            self.add(path + "." + key, "hidden_field", "У функции поле скрыто; точный перенос через UI не поддерживается.")
                elif kind is not None:
                    if not isinstance(cls, str) or not cls.strip():
                        self.add(path + ".class", "class_required", "Для метода/конструктора/деструктора нужен класс.")
                    elif classes is not None and cls not in classes:
                        self.add(path + ".class", "unknown_class", "Класс отсутствует в method2.classes; автоматически не создаётся.")
                    if not isinstance(access, str) or access not in _ACCESS:
                        self.add(path + ".access", "access", "Для члена класса требуется private/protected/public.")
                    if kind == 1 and isinstance(cls, str) and name in (cls, "~" + cls):
                        self.add(path + ".name", "kind_name", "Имя автоматически меняет тип метода на конструктор/деструктор.")
                    if kind in {2, 3}:
                        expected = cls if kind == 2 else "~" + cls if isinstance(cls, str) else None
                        if name != expected:
                            self.add(path + ".name", "kind_name", "Имя конструктора/деструктора формируется из класса и должно совпадать.")
                        if isinstance(card.get("ret"), str) and card["ret"]:
                            self.add(path + ".ret", "hidden_field", "Поле возврата скрыто для конструктора/деструктора.")
                    if classes is not None and isinstance(cls, str) and cls in classes and isinstance(name, str) and name not in classes[cls]:
                        self.add(path + ".name", "undeclared_method", "Метод не объявлен в method2.classes[].methods.")
                if isinstance(cls, str) and isinstance(name, str):
                    identity = (kind, cls, name)
                    if identity in seen:
                        self.add(path, "duplicate_algorithm", "Дубликаты и перегрузки нельзя однозначно сопоставить с автокарточкой: " + seen[identity])
                    seen[identity] = path
            self.steps(card.get("algo"), path + ".algo")


def parse_document(data: Any) -> ValidationResult:
    """Validate a decoded JSON object, or parse strict JSON text/UTF-8 bytes.

    Strict text parsing rejects duplicate keys, NaN/Infinity, invalid encoding,
    trailing input, and comments. Source dictionaries are detached by deepcopy.
    """
    validator = _Validator()
    if isinstance(data, (str, bytes, bytearray)):
        try:
            if isinstance(data, (bytes, bytearray)):
                data = bytes(data).decode("utf-8-sig")
            parsed = json.loads(data, object_pairs_hook=_Pairs,
                                parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Недопустимая константа " + value)))
            data = validator.materialize(parsed)
        except (ValueError, UnicodeError, RecursionError) as exc:
            return ValidationResult(None, (Diagnostic("$", "json_parse", str(exc)),))
    try:
        raw = deepcopy(data)
    except (TypeError, ValueError, RecursionError) as exc:
        return ValidationResult(None, (Diagnostic("$", "json_type", str(exc)),))
    def check_json(value: Any, path: str, ancestors: set[int]) -> bool:
        if value is None or type(value) in (str, bool, int):
            return True
        if type(value) is float and math.isfinite(value):
            return True
        if type(value) in (dict, list):
            if id(value) in ancestors:
                validator.add(path, "json_type", "Циклическая Python-структура не является JSON.")
                return False
            ancestors = ancestors | {id(value)}
            valid = True
            entries = value.items() if isinstance(value, dict) else enumerate(value)
            for key, item in entries:
                if isinstance(value, dict) and not isinstance(key, str):
                    validator.add(path, "json_type", "Ключ JSON должен быть строкой.")
                    valid = False
                    continue
                target = _child(path, key) if isinstance(value, dict) else f"{path}[{key}]"
                valid = check_json(item, target, ancestors) and valid
            return valid
        validator.add(path, "json_type", "Значение не принадлежит строгому JSON (включая NaN/Infinity).")
        return False

    try:
        json_valid = check_json(raw, "$", set())
    except RecursionError:
        validator.add("$", "json_type", "Превышена допустимая глубина JSON.")
        json_valid = False
    if not json_valid:
        return ValidationResult(None, tuple(validator.diagnostics))
    if not validator.obj(raw, "$", {"version"}, _IGNORED | {"method2", "algo2", "code", "tests"}):
        return ValidationResult(None, tuple(validator.diagnostics))
    if type(raw.get("version")) is not int or raw["version"] != 1:
        validator.add("$.version", "version", "Поддерживается только целочисленная версия 1.")
    for key in sorted(_IGNORED & raw.keys()):
        validator.add(_child("$", key), "ignored_field", "Поле сохранено в raw, но не применяется этим импортёром.", "info")
    if not {"method2", "algo2", "code", "tests"}.intersection(raw):
        validator.add("$", "missing_field", "В JSON отсутствуют разделы для заполнения.")
    classes = validator.method(raw["method2"]) if "method2" in raw else None
    validator.algorithms(raw.get("algo2", []), classes)
    files = validator.source_files(raw)
    tests = validator.test_cases(raw)
    document = Document(
        deepcopy(raw.get("method2")) if isinstance(raw.get("method2"), dict) else {
            "main": {"objects": [], "functions": [], "custom": []}, "classes": []},
        tuple(deepcopy(row) for row in raw.get("algo2", []) if isinstance(row, dict)) if isinstance(raw.get("algo2"), list) else (),
        raw,
        validator.counts.copy(),
        files,
        tests,
    )
    return ValidationResult(document, tuple(validator.diagnostics))


def load_document(path: str | Path) -> ValidationResult:
    """Read a local JSON file without UI/network effects; I/O errors are diagnostics."""
    try:
        return parse_document(Path(path).read_bytes())
    except OSError as exc:
        return ValidationResult(None, (Diagnostic("$", "file_read", str(exc)),))
