"""Pure, strict gates for an observed work before its first mutation.

An empty tuple of diagnostics is the only successful result. These functions
inspect detached observations; they cannot establish that an actual window was
read completely or that its target/context is still current. A UI adapter must
establish those facts separately before marking its snapshot empty_verified.

Unlike model.is_placeholder, missing text keys and unknown data never imply
emptiness. No normalization, implicit clearing, or source mutation is performed.
"""

import json


_TABLE_FIELDS = {
    "objects": ("name", "type", "desc"),
    "functions": ("name", "semantics"),
    "custom": ("name",),
}


def _path(parent: str, key: str) -> str:
    return parent + "." + key if key.isidentifier() else parent + "[" + json.dumps(key, ensure_ascii=False) + "]"


def _check_keys(
    value: dict, path: str, required: tuple[str, ...], optional: tuple[str, ...], issues: list[str]
) -> None:
    for key in required:
        if key not in value:
            issues.append(_path(path, key) + ": обязательное поле отсутствует; пустота не подтверждена.")
    for key in value:
        if type(key) is not str:
            issues.append(path + ": ключ JSON должен быть строкой; пустота не подтверждена.")
        elif key not in required and key not in optional:
            issues.append(_path(path, key) + ": неизвестное поле; пустота не подтверждена.")


def _check_table(value: object, path: str, fields: tuple[str, ...], issues: list[str]) -> None:
    if type(value) is not list:
        issues.append(path + ": ожидается массив [] или одна штатная пустая строка.")
        return
    if len(value) > 1:
        issues.append(path + ": более одной строки; штатная пустая таблица не подтверждена.")
    for index, row in enumerate(value):
        row_path = f"{path}[{index}]"
        if type(row) is not dict:
            issues.append(row_path + ": ожидается объект штатной пустой строки.")
            continue
        _check_keys(row, row_path, fields, ("id",), issues)
        # id is the sole optional default. If observed, it must be a positive
        # integer; it has no semantic role in deciding whether text is empty.
        if "id" in row and (type(row["id"]) is not int or row["id"] < 1):
            issues.append(row_path + ".id: ожидается целое число >= 1, bool не допускается.")
        for field in fields:
            if field not in row:
                continue
            if type(row[field]) is not str:
                issues.append(row_path + "." + field + ": ожидается пустая строка, без преобразования типов.")
            elif row[field] != "":
                issues.append(row_path + "." + field + ": содержимое непустое; очистка не разрешена.")


def verify_empty_method(method: dict) -> tuple[str, ...]:
    """Accept exactly main's three empty tables and classes=[].

    Each table may be [] or one row containing all its text keys as exact
    empty strings, plus an optional positive integer id. Even an apparently
    empty class card is outside this initial baseline and is rejected.
    Malformed input produces diagnostics rather than being interpreted as empty.
    """
    issues: list[str] = []
    if type(method) is not dict:
        return ("$.method2: ожидается объект метода; пустота не подтверждена.",)
    _check_keys(method, "$.method2", ("main", "classes"), (), issues)
    if "main" in method:
        main = method["main"]
        if type(main) is not dict:
            issues.append("$.method2.main: ожидается объект с таблицами objects/functions/custom.")
        else:
            _check_keys(main, "$.method2.main", tuple(_TABLE_FIELDS), (), issues)
            for category, fields in _TABLE_FIELDS.items():
                if category in main:
                    _check_table(main[category], "$.method2.main." + category, fields, issues)
    if "classes" in method:
        if type(method["classes"]) is not list:
            issues.append("$.method2.classes: ожидается строго пустой массив [].")
        elif method["classes"]:
            issues.append("$.method2.classes: уже есть карточки классов; требуется строго [].")
    return tuple(issues)


def verify_empty_algorithms(algo: list) -> tuple[str, ...]:
    """Accept only algo2=[] before import, never an empty-looking card."""
    if type(algo) is not list:
        return ("$.algo2: ожидается строго пустой массив [].",)
    if algo:
        return ("$.algo2: уже есть карточки или неизвестные данные; до импорта требуется строго [].",)
    return ()
