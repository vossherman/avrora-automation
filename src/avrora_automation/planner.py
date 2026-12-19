"""Объяснимый офлайн-план. Операции описывают цели, а не количество кликов.

План никогда не содержит технических UIA/DS индексов. Перед выполнением каждой
операции адаптер обязан прочитать форму и проверить её предусловия заново.
"""

from dataclasses import asdict, dataclass
from typing import Any

from .model import ValidationResult, is_placeholder
from .reconcile import predict_auto_cards


@dataclass(frozen=True)
class Operation:
    phase: str
    action: str
    path: str
    expected: Any
    check: str


@dataclass(frozen=True)
class Plan:
    # ready означает только успешный preflight данных, не доказанную поддержку UI.
    ready: bool
    operations: tuple[Operation, ...]
    blocked_by: tuple[str, ...] = ()
    live_ready: bool = False
    live_gates: tuple[str, ...] = (
        "Выбрана и проверена пустая доступная работа.",
        "На оригинале доказан сценарий объект → blur → чтение → автострока.",
        "Проверены классы, автоалгоритмы и порядок карточек, ветви/циклы.",
        "Реализован и проверен адаптер полного импорта; отдельно проверено сохранение.",
    )

    def to_dict(self) -> dict:
        return asdict(self)


def _rows(rows):
    # Валидатор уже проверил структуру. Технические id и defaults не превращают
    # штатную пустую строку в содержательную сущность.
    for i, row in enumerate(rows):
        if any(row.get(key, "") for key in ("name", "type", "desc", "semantics")):
            yield i, row


def build_plan(result: ValidationResult) -> Plan:
    if not result.ok or result.document is None:
        return Plan(False, (), tuple(
            f"{d.path}: {d.message}" for d in result.diagnostics if d.severity == "error"
        ))
    document = result.document
    # show создаст и такие методы, которых вообще нет в algo2. Обнаружить их
    # до записи метода, иначе итог заведомо содержит лишние автокарточки.
    try:
        auto_cards = predict_auto_cards(document.method)
    except ValueError as exc:
        return Plan(False, (), (str(exc),))
    desired_identities = {
        (int(card["kind"]), card["class"], card["name"])
        for card in document.algorithms if not is_placeholder(card, "algorithm")
    }
    missing_targets = tuple(identity for identity in auto_cards if identity not in desired_identities)
    if missing_targets:
        return Plan(False, (), tuple(
            f"$.algo2: отсутствует алгоритм объявленного метода {identity}; оригинал создаст лишнюю автокарточку."
            for identity in missing_targets
        ))
    ops = []

    def add(phase, action, path, expected, check):
        ops.append(Operation(phase, action, path, expected, check))

    add("PREFLIGHT", "verify_selected_empty_task", "$", None,
        "Выбранная пользователем работа; обе формы пусты, нет диалога; заготовки распознаны.")
    for table in ("objects", "functions", "custom"):
        for i, row in _rows(document.method["main"][table]):
            add("METHOD", "fill_existing_placeholder", f"$.method2.main.{table}[{i}]",
                {k: v for k, v in row.items() if k != "id"},
                "После каждого поля blur и чтение; использовать автостроку, не нажимать добавление вслепую.")
    for i, cls in enumerate(document.method["classes"]):
        if is_placeholder(cls, "classes"):
            continue
        base = f"$.method2.classes[{i}]"
        add("METHOD", "create_class_once", base, {k: cls[k] for k in ("name", "desc")},
            "Ровно одна новая карточка, затем свежий поиск её полей.")
        for table in ("bases", "fields", "methods"):
            for j, row in _rows(cls[table]):
                add("METHOD", "fill_existing_placeholder", f"{base}.{table}[{j}]",
                    {k: v for k, v in row.items() if k != "id"},
                    "Проверить порядок, checkbox/access и одну штатную автостроку.")
    add("METHOD", "verify_method", "$.method2", document.method,
        "Совпадают все значения и порядок; допускаются только распознанные пустые строки.")
    add("ALGORITHM_STRUCTURE", "open_and_observe_auto_cards", "$.algo2", None,
        "Оригинал создаёт карточки методов. Сопоставить kind/class/name; не дублировать.")
    for i, card in enumerate(document.algorithms):
        if is_placeholder(card, "algorithm"):
            continue
        path = f"$.algo2[{i}]"
        kind = int(card["kind"])
        add("ALGORITHM_STRUCTURE", "match_or_create_card_once", path,
            {k: card[k] for k in ("kind", "class", "name")},
            "Однозначное совпадение с автозаготовкой либо одно создание с контрольным чтением.")
        fields = ["kind"]
        if kind != 0:
            fields += ["class", "access"]
        if kind <= 1:
            fields += ["name"]
        fields += ["params"]
        if kind <= 1:
            fields += ["ret"]
        fields += ["func"]
        add("ALGORITHM_VALUES", "fill_card_fields_in_order", path,
            {key: card[key] for key in fields},
            "Порядок оригинальной формы сверху вниз; тип прежде зависимых полей. Перед каждым полем свежий поиск; вычисленные имя конструктора/деструктора только сверить.")
        active_steps = [row for row in card["algo"] if not is_placeholder(row, "row")]
        add("ALGORITHM_STRUCTURE", "reconcile_step_groups", path + ".algo",
            [{k: row[k] for k in ("no", "predicate", "actions", "__rowspan") if k in row}
             for row in active_steps],
            "После predicate/actions перечитать автостроки и группы; каждое структурное действие однократно.")
        add("ALGORITHM_VALUES", "fill_step_text", path + ".algo", active_steps,
            "Однократный HTML codec; проверить точные значения, переносы и ветви после blur.")
        add("ALGORITHM_VALUES", "set_final_transitions", path + ".algo",
            [row["next"] for row in active_steps],
            "Установить next после последней структурной операции; сверить все переходы, включая обратные и 0.")
    add("VERIFY", "verify_full_result", "$", None,
        "Повторно прочитать обе формы, проверить значения, порядок, группы, переходы и отсутствие дублей.")
    # Сохранение намеренно не операция импорта: оно требует отдельного действия
    # и подтверждения успеха оригинального клиента после полной сверки.
    return Plan(True, tuple(ops))
