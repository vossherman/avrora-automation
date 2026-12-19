"""Native UIA driver for the original ARM_Student.exe.

The DS numbers below are *patterns*, discovered anew from labelled containers.
This implementation has offline coverage and read-only UIA research; a complete
live import still needs explicit acceptance on an empty work. Unknown UI, stale
focus, unsupported Toggle/Text patterns, and ambiguous outcomes fail closed.
No browser/debug protocols, clipboard, SetValue, or application internals.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import ctypes
import os
from pathlib import Path
import re
from time import monotonic
from typing import Callable, Iterable

from .steps import Step, alignment, desired_steps, signature
from .model import TestCase, decode_text, is_placeholder
from .runtime import AutomationError, ImportRequest, Progress, QueueTarget, TargetWindow, WorkProblem


SECTION_LABELS = {"method": "Метод решения", "algorithm": "Алгоритм",
                  "source": "Исходный код", "tests": "Тестирование"}
DRIVER_REVISION = "2026-12-19.session"
ACCESS_LABELS = {"private": "Закрытое", "protected": "Защищенное", "public": "Открытое"}
KIND_LABELS = {0: "Функция", 1: "Метод", 2: "Конструктор", 3: "Деструктор"}
MAIN_TABLES = {"objects": "Используемые объекты", "functions": "Используемые функции",
               "custom": "Другие инструменты"}
CLASS_TABLES = {"bases": "Базовые классы", "fields": "Свойства/поля", "methods": "Функционал"}
TABLE_FIELDS = {"objects": ("name", "type", "desc"), "functions": ("name", "semantics"),
                "custom": ("name",), "bases": ("is_virtual", "mod", "name"),
                "fields": ("semantics", "type", "mod", "name"),
                "methods": ("semantics", "name")}
_EDIT = re.compile(r"DS\d+_edit_(\d+)_(name|type|desc|semantics|mod|is_virtual)(?:\d*)$")
_CARD = re.compile(r"\.DS\d+-row-\d+\.QObject$")
_TEST_ROW = re.compile(r"(?:^|\.)DS\d+_row_(\d+)(?:\.QObject)?$")
_TEST_STATUS = re.compile(
    r"^\s*(\d+)\s+(?:н/д|Успех|Отказ|Превышен лимит времени|Превышен лимит вывода|"
    r"Превышен лимит ошибок|Неопознанная ошибка|Time out|Output limit|Error limit|Error|[+\-])(?:\s|$)"
)
_WORK_CODE = re.compile(r"[\w]+(?:[_.][\w]+)+")
_CATALOG_TAB = re.compile(r"(?:^|[.\-])tasklist_tab_[\w-]+$")
_CATALOG_DATE = re.compile(r"\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2}")
CLOSE_WORK = "Закрыть задачу"


class ReadUnavailable(AutomationError):
    """Retry obtaining a snapshot, without replaying the previous input."""


class VerificationTimeout(AutomationError):
    """The observation deadline and all recovery checks were exhausted."""


class FieldMismatch(AutomationError):
    """Input is paused at a specific field, independent of login state."""


class UIANotReady(AutomationError):
    """A missing control during a rebuild; only observational polling retries it."""


@dataclass
class Node:
    """One uncached UIA observation. Wrappers never serve as persistent row IDs."""
    name: str = ""
    kind: str = "Custom"
    aid: str = ""
    value: str | None = None
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    visible: bool = True
    enabled: bool = True
    wrapper: object = None
    children: list["Node"] = field(default_factory=list)
    parent: "Node | None" = field(default=None, repr=False)

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()

    def add(self, child):
        child.parent = self
        self.children.append(child)
        return child


def only(nodes: Iterable[Node], description: str) -> Node:
    nodes = list(nodes)
    if len(nodes) != 1:
        if not nodes:
            raise UIANotReady(f"UIA ещё не предоставил: {description}.")
        raise AutomationError(f"Неоднозначный UIA: {description} (найдено {len(nodes)}). Запись остановлена.")
    return nodes[0]


def labelled_container(scope: Node, label: str, predicate: Callable[[Node], bool]) -> Node:
    """Smallest ancestor of one exact label containing the requested control."""
    candidates = []
    for label_node in scope.walk():
        if label_node.name != label or label_node.kind not in ("Text", "Header", "Custom"):
            continue
        node = label_node.parent
        while node is not None:
            if any(predicate(item) for item in node.walk()):
                candidates.append(node)
                break
            if node is scope:
                break
            node = node.parent
    # Ancestors may expose duplicate accessible labels for the same DS field.
    unique = {id(node): node for node in candidates}
    return only(unique.values(), label)


def _work_code(token: str) -> str:
    return token.replace(".", "_").casefold()


def task_matches(heading: str, requested: str) -> bool:
    heading = " ".join(heading.split())
    requested = " ".join(requested.split())
    if not requested:
        return False
    bare = re.sub(r"^задание\s+", "", heading, flags=re.IGNORECASE)
    if requested.casefold() in (heading.casefold(), bare.casefold()):
        return True
    # A bare work code ("3.3", "3_3", "ПВ_1") must equal the heading's own code
    # (its first word, after an optional «Задание»), never an incidental
    # mention in task text. "3.3" does not match "3_30", "ПВ_1" not "ПВ_10".
    if not _WORK_CODE.fullmatch(requested):
        return False
    words = heading.split()
    if words and words[0].casefold() == "задание":
        words = words[1:]
    return bool(words) and _work_code(words[0]) == _work_code(requested)


def selected_panel(root: Node, requested: str) -> tuple[Node, Node]:
    nav_names = set(SECTION_LABELS.values())
    def contains_navigation(node):
        return nav_names <= {n.name for n in node.walk() if n.kind == "Text"}
    # The original's tab bar is a sibling of its heading block. Discover the
    # smallest complete tab bar first, then examine its *own parent*. Searching
    # upwards from a sidebar heading could reach the whole document and borrow
    # another work's navigation.
    nav_groups = [n for n in root.walk() if contains_navigation(n) and
                  not any(contains_navigation(child) for child in n.children)]
    candidates = []
    for nav in nav_groups:
        panel = nav.parent
        if panel is None or panel is root or panel.kind in ("Window", "Document"):
            continue
        # The work name is the first label in the top block, ahead of the
        # subject and teacher. The content and sidebar are outside this block.
        before = panel.children[:panel.children.index(nav)]
        heading = next((n for block in before for n in block.walk()
                        if n.kind == "Text" and n.visible and n.name.strip()), None)
        if heading is not None and (not requested.strip() or task_matches(heading.name, requested)):
            candidates.append((panel, heading))
    if len(candidates) != 1:
        if not candidates:
            raise UIANotReady("Не найдена открытая выбранная работа.")
        raise AutomationError("Не подтверждена единственная открытая выбранная работа. Укажите её номер или полный заголовок.")
    return candidates[0]


def catalog_matches(heading, requested):
    def split(label):
        label = re.sub(r"^задание\s+", "", " ".join(label.casefold().split()))
        code, _, title = label.partition(" ")
        return (_work_code(code), title) if _WORK_CODE.fullmatch(code) else ("", label)

    if task_matches(heading, requested):
        return True
    actual_code, actual_title = split(heading)
    given_code, given_title = split(requested)
    return bool(given_title and given_title == actual_title and (not given_code or given_code == actual_code))


def catalog_scope(root):
    """The «Мои задания» pane has the catalog category tabs under its heading."""
    heading = only((n for n in root.walk() if n.visible and n.kind in ("Text", "Header")
                    and n.name == "Мои задания"), "заголовок «Мои задания»")
    scope = heading.parent
    while scope is not None and scope.kind not in ("Window", "Document"):
        if any(_CATALOG_TAB.search(n.aid) for n in scope.walk()):
            return scope
        scope = scope.parent
    raise UIANotReady("Не распознана панель списка работ «Мои задания».")


def catalog_entries(scope):
    """Catalog cards start with a name and have a dated metadata block."""
    entries = []
    used = set()
    for date in scope.walk():
        if date.kind != "Text" or not _CATALOG_DATE.fullmatch(date.name.strip()) or not date.enabled:
            continue
        card = date.parent
        while card is not None and card is not scope:
            children = card.children
            labels = [n for n in children[0].walk() if n.kind == "Text" and n.name.strip()] if children else []
            if card.parent is scope:
                break
            if len(children) >= 3 and len(labels) == 1 and not _CATALOG_DATE.fullmatch(labels[0].name.strip()):
                if id(labels[0]) not in used:
                    entries.append(labels[0])
                    used.add(id(labels[0]))
                break
            card = card.parent
    return entries


def card_nodes(scope: Node, label: str) -> list[Node]:
    """Class/algorithm cards holding a field label, in document order.

    Cards created in this session expose the DS panel body «…DSnnn-row-2»
    (_CARD). Cards the original loaded from the server do not (live
    2026-11-19, ПВ_1: their body chain is «…element-DS840.QObject…» only), so
    a card is also the smallest ancestor of its label that holds the card's
    own 📄 copy button and no other card's label.
    """
    result, seen = [], set()
    for item in scope.walk():
        if item.name != label:
            continue
        node, found = item.parent, None
        while node is not None and node is not scope.parent:
            if _CARD.search(node.aid) or any(n.kind == "Button" and "📄" in n.name for n in node.walk()):
                found = node
                break
            node = node.parent
        if found is None:
            continue
        if not _CARD.search(found.aid) and sum(1 for n in found.walk() if n.name == label) != 1:
            continue
        if id(found) not in seen:
            seen.add(id(found))
            result.append(found)
    return result


def field_node(scope: Node, label: str) -> Node:
    container = labelled_container(scope, label, lambda node: node.kind == "Edit")
    return only((node for node in container.walk() if node.kind == "Edit"), label)


_ITEM = re.compile(r"\.DS\d+_item(?:\.|$)")


def is_dropdown_item(node: Node) -> bool:
    """An entry of an opened DS combo list (never its selected-value text)."""
    return ".DSitems." in node.aid or bool(_ITEM.search(node.aid))


def combo_key(owner: Node) -> str:
    """Stable part of a combo's id shared by its popup items (seen live 2026-11-16:
    owner element-DS484_edit_0_mod1, items ...DS484_edit_0_mod1.element-DS529.DS529_item)."""
    segment = owner.aid.rsplit(".", 1)[-1]
    segment = segment[len("element-"):] if segment.startswith("element-") else segment
    return segment[:-len("_self")] if segment.endswith("_self") else segment


def selected_labels(owner: Node, labels) -> set[str]:
    """Selected value(s) of a combo, ignoring entries of its open list.

    Visibility is not required: a combo scrolled out of view still shows its
    value (live 2026-11-17), and list entries are excluded by their ids."""
    return {n.name for n in owner.walk() if n.name in labels and not is_dropdown_item(n)}


def dropdown_option(root: Node, label: str, owner: Node | None = None) -> Node:
    candidates = [node for node in root.walk() if node.visible and node.enabled and
                  node.name == label and node.kind == "Text" and is_dropdown_item(node)]
    # The same label is also the selected value of other combos on the page:
    # only entries of an opened list qualify, preferably this combo's own.
    if owner is not None and len(candidates) > 1:
        key = f".{combo_key(owner)}."
        own = [node for node in candidates if key in node.aid]
        candidates = own or candidates
    if owner is not None and not candidates:
        # This combo's own entry below the window edge is flagged offscreen;
        # the click then scrolls it into view (live 2026-11-17).
        key = f".{combo_key(owner)}."
        candidates = [node for node in root.walk() if node.enabled and node.name == label and
                      node.kind == "Text" and is_dropdown_item(node) and key in node.aid]
    if not candidates:
        raise UIANotReady(f"Раскрытый список с вариантом {label} ещё не появился.")
    return only(candidates, f"вариант {label} в раскрытом списке")


# Folded DS panel cards (the original loads saved cards folded: algo2.js
# addAlgo(true); method2 class cards likewise, live 2026-11-19 on ПВ_1).
# Title pattern and the label only an unfolded body contains, per section.
# Class titles: «Класс cl_x» / «Класс cl_x: public cl_y»; Latin names keep the
# algorithm card field «Класс объекта» out.
NEW_ALGORITHM_TITLE = "Новый алгоритм"
FOLDED_CARDS = {
    "algorithm": (re.compile(r"^(?:(Метод|Функция|Конструктор|Деструктор) \S.*\(|Новый алгоритм$)"), "Метод/функция"),
    "method": (re.compile(r"^Класс [A-Za-z_]\w*(?::|$)"), "Имя класса"),
}


def collapsed_cards(panel: Node, section: str) -> list[Node]:
    """Titles of folded cards. A folded body is display:none, so its fields and
    label are absent from UIA; an unfolded card keeps the title and has its own
    label. The card's DS id is the last «element-DSnnn» of the title's chain
    (live: title …element-DS839.DS839.element-DS840…, label …DS840.QObject…)."""
    pattern, label = FOLDED_CARDS[section]
    nodes = list(panel.walk())
    labels = [n.aid for n in nodes if n.name.strip() == label]
    def expanded(title):
        ids = re.findall(r"element-(DS\d+)", title.aid)
        if not ids:
            return False
        own = re.compile(rf"(?<![A-Za-z0-9]){ids[-1]}(?![0-9])")
        return any(own.search(aid) for aid in labels)
    return [n for n in nodes if n.kind == "Text" and pattern.match(n.name.strip()) and not expanded(n)]


def collapsed_algorithm_cards(panel: Node) -> list[Node]:
    return collapsed_cards(panel, "algorithm")


def card_delete_button(card: Node) -> Node:
    """The card's own ❌ (DS button right after its 📄 copy button), never a
    row ❌ of a grid inside the card (method2/algo2: copy, delete, fields)."""
    buttons = [n for n in card.walk() if n.kind == "Button"]
    copies = [i for i, n in enumerate(buttons) if "📄" in n.name]
    if not copies:
        raise UIANotReady("кнопка 📄 карточки")
    following = buttons[copies[0] + 1:copies[0] + 2]
    if not following or following[0].name.strip() != "❌":
        raise AutomationError("Кнопка удаления карточки не распознана.")
    return following[0]


def grid_row_button(scope: Node, row: int, label: str) -> Node:
    """❌/＋ of one method grid row: the smallest ancestor of the row's edits
    that holds exactly one such button and no edit of another row."""
    anchors = [n for n in scope.walk() if (m := _EDIT.search(n.aid)) and int(m[1]) == row]
    if not anchors:
        raise UIANotReady(f"строка {row + 1}")
    node = anchors[0].parent
    while node is not None and node is not scope.parent:
        rows = {int(m[1]) for n in node.walk() if (m := _EDIT.search(n.aid))}
        if rows - {row}:
            break
        buttons = [n for n in node.walk() if n.kind == "Button" and n.name.strip() == label]
        if len(buttons) == 1:
            return buttons[0]
        node = node.parent
    raise AutomationError(f"Кнопка {label} строки {row + 1} не найдена.")


def _norm(text) -> str:
    return " ".join(str(text or "").split())


def _first_folded_title(root: Node, panel: Node, section: str = "algorithm") -> Node:
    folded = collapsed_cards(panel, section)
    if not folded:
        raise UIANotReady("свёрнутая карточка")
    return folded[0]


def section_ready(panel: Node, section: str) -> bool:
    visible = [node for node in panel.walk() if node.visible]
    names = {node.name.strip() for node in visible}
    if section == "method":
        return bool(names & {"Используемые объекты", "Добавить класс", "Имя класса"})
    if section == "algorithm":
        # Live 2026-11-19: the section keeps its scroll position; inside a long
        # card neither the card label nor «Добавить» is on screen, but row
        # buttons are. «＋» exists only in algo2 (method2 has ❌ but no ＋).
        return "Метод/функция" in names or any(node.kind == "Button" and node.name in ("Добавить", "＋")
                                                for node in visible) or any(
            node.visible for node in collapsed_algorithm_cards(panel))
    if section == "source":
        return {"Header Files", "Source Files"} <= names or any(
            node.aid.endswith("element-editor_area_left") for node in visible
        )
    # Add Test belongs to the window's top menu, outside the selected task
    # panel. Both empty and populated testing sections contain this table.
    return any(node.kind == "Table" and {"СТАТУС", "КОММЕНТАРИЙ"} <= {
        child.name.strip().upper() for child in node.walk() if child.visible
    } for node in visible)


def table_container(scope: Node, label: str) -> Node:
    # Main tables may be rendered as Custom when they contain only auto rows;
    # the DS edit pattern remains available independently of Table semantics.
    return labelled_container(scope, label, lambda n: bool(_EDIT.search(n.aid)) or n.kind == "Table")


def grid_edit(scope: Node, row: int, key: str) -> Node:
    nodes = []
    for node in scope.walk():
        match = _EDIT.search(node.aid)
        if match and int(match[1]) == row and match[2] == key:
            # Prefer actual Edit and the outer custom renderer for checkbox/combo.
            if node.kind == "Edit" or key in ("mod", "is_virtual") and node.aid.rsplit(".", 1)[-1].startswith("element-"):
                nodes.append(node)
    return only(nodes, f"строка {row + 1}, {key}")


def grid_rows(scope: Node) -> list[int]:
    return sorted({int(match[1]) for node in scope.walk() if (match := _EDIT.search(node.aid))})


def algorithm_rows(scope: Node) -> list[list[Node]]:
    tables = [node for node in scope.walk() if node.kind == "Table" and
              any(child.name.upper() == "ПРЕДИКАТ" for child in node.walk())]
    table = only(tables, "таблица алгоритма")
    rows = []
    for row in table.children:
        if row.kind not in ("HeaderItem", "DataItem", "Custom"):
            continue
        cells = [child for child in row.children if child.kind == "DataItem"]
        if cells and any(node.kind == "Button" for node in cells[-1].walk()):
            rows.append(cells)
    # First branch has number cell; subsequent branches omit the rowspan cell.
    if not rows or any(len(row) not in (5, 6) for row in rows):
        raise AutomationError("Структура строк алгоритма не распознана полностью.")
    return rows


def algorithm_cells(row: list[Node]) -> dict[str, Node]:
    return dict(zip(("predicate", "actions", "next", "comment"), row[-5:-1]))


def algorithm_identity(card: Node) -> tuple[int, str, str]:
    kind_container = labelled_container(card, "Метод/функция", lambda n: n.aid.endswith("_self"))
    values = {node.name for node in kind_container.walk() if not is_dropdown_item(node)} & set(KIND_LABELS.values())
    label = next(iter(values)) if len(values) == 1 else None
    if label is None:
        raise AutomationError("Не распознан тип карточки алгоритма.")
    kind = next(key for key, value in KIND_LABELS.items() if value == label)
    cls = field_node(card, "Класс объекта").value if kind else ""
    if cls is None:
        raise UIANotReady("Не прочитан класс карточки алгоритма.")
    name = field_node(card, "Имя").value if kind <= 1 else ("~" if kind == 3 else "") + cls
    if name is None:
        raise UIANotReady("Не прочитано имя карточки алгоритма.")
    return kind, cls, name


UNSAVED_NOTICE = "Имеются несохраненные изменения"
CARD_DELETE_HOLD_SECONDS = 1.5
LIST_ROOM = 130  # px under a combo for its opened list
CHECKBOX_ROOM = 60  # px kept clear around a checkbox read by its colour
# Live 2026-11-19 (ПВ_1): pinned overlays cover the top ~85 px of the task
# pane (996,340)-(1561,424); a click on a field at y=379 hit them and the
# field never got focus. Every click keeps this much room above its target.
TOP_ROOM = 100
SCROLL_STEPS = 80  # wheel observations per element (large works are long)
SCROLL_RETRIES = 4  # wheels in a row that may move nothing before stopping


def wheel_point(clip, attempt=0):
    """Pane centre first; on retries its left/right margins and upper part,
    away from nested scrollable fields that swallow the wheel."""
    left, top, right, bottom = clip
    cx, cy = (left + right) // 2, (top + bottom) // 2
    points = ((cx, cy), (left + 16, cy), (right - 14, cy), (cx, top + (bottom - top) // 4),
              (left + 16, top + (bottom - top) * 3 // 4))
    return points[attempt % len(points)]


class _InputTracker:
    """Native input proxy: every real input invalidates the UIA snapshot cache."""
    _MUTATING = frozenset(("click", "wheel", "key", "text", "source_text", "switch_layout"))

    def __init__(self, inner, on_input):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_on_input", on_input)

    def __getattr__(self, name):
        value = getattr(self._inner, name)
        if name not in self._MUTATING or not callable(value):
            return value
        def call(*args, **kwargs):
            self._on_input()
            try:
                return value(*args, **kwargs)
            finally:
                self._on_input()
        return call

    def __setattr__(self, name, value):
        setattr(self._inner, name, value)

CHECK_GLYPH = "\uf00c"  # icon font check mark, present in both states


def checkbox_from_pixels(pixels) -> int | None:
    """State of a DSUI checkbox from its glyph pixels (measured live 2026-11-16).

    Checked: blue fill (28, 127, 232) with a white mark, hovered or not.
    Unchecked: white or hover-grey (171, 171, 171) with a grey (186) border.
    Anything else (occluded, mid-repaint) is unknown, never guessed.
    """
    pixels = list(pixels)
    if not pixels:
        return None
    blue = sum(1 for r, g, b in pixels if b >= 180 and b - r >= 100)
    neutral = sum(1 for r, g, b in pixels if max(r, g, b) - min(r, g, b) <= 12 and min(r, g, b) >= 150)
    if blue >= len(pixels) * 0.5:
        return 1
    if neutral >= len(pixels) * 0.9:
        return 0
    return None


def empty_algorithm(identity: tuple[int, str, str]) -> bool:
    """An unused card: no class and no name, whatever its default kind."""
    _, cls, name = identity
    return cls == "" and name in ("", "~")


def source_creation_order(files):
    """Headers first: their automatic cpp counterpart must be observed, not added twice."""
    return sorted(files, key=lambda item: (not item.name.endswith((".h", ".hpp")),))


def source_templates(name: str) -> tuple[str, ...]:
    if name.endswith((".h", ".hpp")):
        base = name.rsplit(".", 1)[0] + "."
        ident = "__" + re.sub("[^A-Za-z0-9]", "_", base).upper() + "_H"
        return (f"#ifndef {ident}\n#define {ident}\n\n\n\n#endif",)
    return ("",)


def resume_source_state(name: str, current: str, content: str) -> str:
    """'done' (exactly the JSON file), 'fresh' (to be cleared and typed) or 'partial'.

    'fresh' covers an empty file, the original's scaffold (live 2026-11-17: a
    cpp created with its header starts with '#include "<stem>.h"'), scaffold
    followed by the JSON code (duplicate guards/includes) and an interrupted
    typing of the JSON code. Only text that is not part of the JSON file and
    not a known scaffold is 'partial' and is never erased.
    """
    stem = name.rsplit(".", 1)[0]
    scaffolds = {t.strip() for t in source_templates(name) if t.strip()}
    if name.endswith((".cpp", ".cc", ".cxx")):
        scaffolds.add(f'#include "{stem}.h"')
    body = content.strip()
    text = current.strip()
    if text == body:
        return "done"
    rest = text
    for scaffold in sorted(scaffolds, key=len, reverse=True):
        if rest.startswith(scaffold):
            rest = rest[len(scaffold):].strip()
            break
    if not rest or rest == body or body.startswith(rest.rstrip()):
        return "fresh"
    return "partial"


def source_append_matches(before: str, content: str, actual: str) -> bool:
    """Verify old text and the new suffix, allowing unreadable EOF blank lines.

    TextPattern may omit final LF before insertion but expose those same LF
    once they become internal. Only this newline seam is flexible; spaces,
    tabs and all other text in both parts remain significant.
    """
    suffix = content.rstrip("\n")
    value = actual.rstrip("\n")
    if not value.endswith(suffix):
        return False
    prefix = value[:-len(suffix)] if suffix else value
    return prefix.rstrip("\n") == before.rstrip("\n") and (
        not before or not suffix or prefix.endswith("\n")
    )


def validate_transport(request):
    """Reject unrepresentable keystrokes before the first content mutation."""
    for text, multiline, tabs in transport_texts(request):
        try:
            text.encode("utf-16-le", errors="strict")
        except UnicodeError as exc:
            raise WorkProblem("JSON содержит непарный Unicode surrogate; ввод невозможен.") from exc
        if any((ord(c) < 32 and not (c == "\n" and multiline or c == "\t" and tabs)) or ord(c) == 127 for c in text):
            raise WorkProblem("Выбранные данные содержат управляющий символ, не поддержанный штатным редактором (Tab/CR/перенос в однострочном поле).")


def transport_texts(request):
    """Every string the selected sections will type: (text, multiline, tabs)."""
    def walk_strings(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from walk_strings(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                yield from walk_strings(item)
    document = request.document
    if "method" in request.sections:
        for text in walk_strings(document.method):
            yield text, False, False
    if "algorithm" in request.sections:
        for card in document.algorithms:
            for key in ("class", "access", "name", "params", "ret", "func"):
                yield card[key], False, False
            for row in card["algo"]:
                for key in ("predicate", "actions", "comment"):
                    yield decode_text(row[key]), True, False
    if "source" in request.sections:
        for file in document.files or ():
            yield file.name, False, False
            yield file.content.replace("\r\n", "\n"), True, True
    if "tests" in request.sections:
        for test in document.tests or ():
            for text in (test.input, test.output, test.comment or ""):
                yield text, True, False


class _COM:
    def __init__(self):
        if os.name != "nt":
            raise AutomationError("UIA backend требует Windows.")
        # Use WinDLL so RPC_E_CHANGED_MODE is returned, not auto-raised by
        # OleDLL's HRESULT checker. Prefer MTA for UIA's cross-window access.
        self.dll = ctypes.WinDLL("ole32")
        self.dll.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self.dll.CoInitializeEx.restype = ctypes.c_long
        self.dll.CoUninitialize.argtypes = []
        self.dll.CoUninitialize.restype = None
        result = self.dll.CoInitializeEx(None, 0)
        self.owned = result >= 0
        if result < 0 and result & 0xFFFFFFFF != 0x80010106:
            raise AutomationError("Не удалось инициализировать COM для UIA.")

    def close(self):
        if self.owned:
            self.owned = False
            self.dll.CoUninitialize()


class _DpiContext:
    """Keep UIA screen rectangles and mouse coordinates in physical pixels."""
    def __init__(self, user32=None):
        try:
            user32 = user32 or ctypes.WinDLL("user32", use_last_error=True)
            self.set_context = user32.SetThreadDpiAwarenessContext
            self.set_context.argtypes = [ctypes.c_void_p]
            self.set_context.restype = ctypes.c_void_p
            # Per-monitor V2, then V1 on older Windows. Both use physical pixels.
            self.previous = self.set_context(ctypes.c_void_p(-4)) or self.set_context(ctypes.c_void_p(-3))
        except (AttributeError, OSError) as exc:
            raise AutomationError("Не удалось включить DPI-aware контекст; управление остановлено.") from exc
        if not self.previous:
            raise AutomationError("Не удалось включить DPI-aware контекст; управление остановлено.")

    def close(self):
        if self.previous:
            previous, self.previous = self.previous, None
            self.set_context(previous)


class UIADesktop:
    """All OS dependencies are lazy and confined to the import worker."""
    def __init__(self, *, control=None, timeout=10.0):
        self.dpi = _DpiContext()
        try:
            self.com = _COM()
        except Exception:
            self.dpi.close()
            raise
        self.control = control
        self.timeout = timeout
        try:
            from pywinauto import Desktop
            from pywinauto.uia_defines import IUIA
            import comtypes.client
            client = IUIA()
            self.client = client
            # CUIAutomation8 exposes per-provider timeouts. The default legacy
            # client can otherwise spend twenty seconds in a single read.
            api = client.ui_automation_client
            automation = comtypes.client.CreateObject(api.CUIAutomation8, interface=api.IUIAutomation2)
            automation.ConnectionTimeout = min(2000, max(100, int(timeout * 1000)))
            automation.TransactionTimeout = min(5000, max(100, int(timeout * 1000)))
            self.automation = automation.QueryInterface(api.IUIAutomation)
            client.iuia = self.automation
            client.root = self.automation.GetRootElement()
            client.true_condition = self.automation.CreateTrueCondition()
            client.get_focused_element = self.automation.GetFocusedElement
            self.desktop = Desktop(backend="uia")
        except ImportError as exc:
            try:
                self.com.close()
            finally:
                self.dpi.close()
            raise AutomationError("Установите Windows-зависимости pywinauto и comtypes для помощника.") from exc
        except Exception as exc:
            try:
                self.com.close()
            finally:
                self.dpi.close()
            raise AutomationError(f"Не удалось подключиться к Windows UI Automation ({type(exc).__name__}).") from exc

    def close(self):
        self.desktop = None
        try:
            self.com.close()
        finally:
            self.dpi.close()

    def window(self, handle):
        return self.desktop.window(handle=handle).wrapper_object()

    def snapshot(self, handle):
        clock = self.control.active_time if self.control is not None else monotonic
        deadline = clock() + self.timeout

        def checkpoint():
            if self.control is not None:
                self.control.checkpoint()
            if clock() >= deadline:
                raise ReadUnavailable("Превышено время чтения интерфейса Авроры. Проверьте доступность окна и повторите проверку.")

        def build(element, depth=0):
            checkpoint()
            if depth > 90:
                raise AutomationError("UIA дерево слишком глубокое для полной проверки.")
            kind = self.client.known_control_type_ids.get(element.CachedControlType, "Custom")
            rect = element.CachedBoundingRectangle
            value = element.GetCachedPropertyValue(self.client.UIA_dll.UIA_ValueValuePropertyId) if kind == "Edit" else None
            value = value if isinstance(value, str) else None
            node = Node(element.CachedName or "", kind, element.CachedAutomationId or "", value,
                        (rect.left, rect.top, rect.right, rect.bottom),
                        not element.CachedIsOffscreen, bool(element.CachedIsEnabled), self._wrap_cached(element, kind))
            children = element.GetCachedChildren()
            if children:
                for index in range(children.Length):
                    node.add(build(children.GetElement(index), depth + 1))
            return node
        try:
            checkpoint()
            cache = self.automation.CreateCacheRequest()
            cache.TreeScope = self.client.tree_scope["subtree"]
            cache.TreeFilter = self.client.true_condition
            for name in ("ControlType", "Name", "AutomationId", "BoundingRectangle", "IsOffscreen", "IsEnabled", "ValueValue"):
                cache.AddProperty(getattr(self.client.UIA_dll, f"UIA_{name}PropertyId"))
            # One fresh subtree request avoids round trips for every property
            # of every element. Cache lifetimes end with this observation.
            root = self.automation.ElementFromHandleBuildCache(handle, cache)
            return build(root)
        except AutomationError:
            raise
        except Exception as exc:
            raise ReadUnavailable("Не удалось прочитать полное UIA дерево; запись остановлена.") from exc

    @staticmethod
    def _wrap_cached(element, kind):
        from pywinauto.uia_element_info import UIAElementInfo
        from pywinauto.controls.uiawrapper import UIAWrapper
        info = UIAElementInfo(element)
        # Wrapper dispatch needs only this stable type. Keep focus, text and
        # geometry live for guarded actions after the observation.
        info._get_control_type = lambda: kind
        return UIAWrapper(info)

    def selected_text(self, node):
        try:
            selection = node.wrapper.iface_text.GetSelection()
            return "".join(selection.GetElement(i).GetText(-1) for i in range(selection.Length))
        except Exception as exc:
            raise AutomationError("Редактор не предоставляет UIA TextPattern для точной сверки.") from exc


def list_windows() -> tuple[TargetWindow, ...]:
    from .native_input import NativeInput
    from .runtime import RunControl, Timings
    return NativeInput(RunControl(), Timings(), lambda: None).target_windows()


class WindowsBackend:
    def __init__(self, request: ImportRequest, control, emit, *, desktop=None, native=None):
        self.request, self.control, self.emit = request, control, emit
        self.desktop = desktop or UIADesktop(control=control, timeout=request.timings.timeout)
        self.stats = Counter()
        self.text_progress = None
        self.completed_cards = set()
        self.current_card = ""
        self.current_step = ""
        self.mutated = False
        self.activated = False
        self.source_checked = False
        self.pending_files = set()
        self.section = "preflight"
        self.focus = None
        self.heading = None
        self.allowed_modal = None
        self.expected_heading = None
        self._catalog_mode = False
        self.preflight_done = False
        self.closed = False
        self.restore_autoclose = None
        self.resume_revision = getattr(control, "resume_revision", 0)
        self.created_files: set[str] = set()
        self.notes: list[str] = []  # warnings shown with the final result
        # Fix mode (user request 2026-11-19): bring a filled work to the JSON —
        # overwrite differing fields, delete extra rows/cards. Implies resume.
        self.fixing = bool(getattr(request, "fix", False))
        self.allowed_confirm = None  # text a DS.confirm must contain to be expected
        self.source_initial: dict[str, str] = {}
        self.source_deletions: list[str] = []
        # One UIA snapshot is reused until real input, a wait or a poll retry:
        # reading the whole window costs ~1 s on a large work (live 2026-11-17).
        self._cached = None
        try:
            if native is None:
                from .native_input import NativeInput
                native = NativeInput(control, request.timings, self._guard)
            self.native = _InputTracker(native, self._invalidate)
        except Exception:
            self.desktop.close()
            raise

    def _begin_text(self, record):
        if self.text_progress:
            self.text_progress.begin(record)
            self.native.on_character = self.text_progress.character

    def _finish_text(self):
        if self.text_progress:
            self.native.on_character = None
            self.text_progress.finish()

    def _progress(self, action, verified=False, current=None, total=None):
        self.emit(Progress(self.section, action, verified, current, total))

    def _guard(self):
        self.control.checkpoint()
        revision = getattr(self.control, "resume_revision", 0)
        if revision != self.resume_revision:
            # Resume is explicit permission to return from the helper GUI.
            # Revalidate work/modal state before acquiring window/editor focus.
            previous = self.focus
            self._snapshot()
            self.desktop.window(self.request.target.handle).set_focus()
            if previous is not None:
                previous.wrapper.set_focus()
                self._poll(lambda: previous.wrapper.has_keyboard_focus(), "возврат фокуса после продолжения")
            self.resume_revision = revision
            self._cached = None
        if self.native.foreground() != self.request.target.handle:
            raise AutomationError("Фокус перешёл из выбранного окна Авроры; ввод остановлен.")
        if self.heading is not None and self.heading.wrapper.window_text() != self.expected_heading:
            raise AutomationError("Открытая работа изменилась; ввод остановлен.")
        if self.focus is not None and not self.focus.wrapper.has_keyboard_focus():
            raise AutomationError("Редактор потерял фокус; ввод остановлен.")

    def _invalidate(self):
        self._cached = None

    def _wait(self, seconds):
        self._cached = None
        self.control.wait(seconds)
        self._cached = None

    def _read_root(self):
        for attempt in range(4):
            self.control.checkpoint()
            try:
                root = self.desktop.snapshot(self.request.target.handle)
            except ReadUnavailable:
                if attempt == 3 or not getattr(self.request, "interactive", False):
                    raise
                self._progress(f"Повторная сверка {attempt + 1}/3 — чтение Авроры")
                self._wait(.35 * 2 ** attempt)
                self._guard()
            else:
                if attempt:
                    self.stats["recoveries"] += 1
                    self._progress("Восстановлено чтение Авроры", True)
                return root

    def _snapshot(self):
        self.control.checkpoint()
        if self._cached is None:
            root = self._read_root()
            if getattr(self, "_catalog_mode", False):
                if self._close_work_buttons(root):
                    raise UIANotReady("Для проверки очереди откройте в Авроре список «Мои задания».")
                panel = catalog_scope(root)
            else:
                label = self.expected_heading if self.expected_heading is not None else self.request.task_label
                panel, heading = selected_panel(root, label)
                if self.expected_heading is not None and heading.name != self.expected_heading:
                    raise AutomationError("Открытая работа изменилась; ввод остановлен.")
                self.heading = heading
                self.expected_heading = heading.name
            # DS modal windows are custom nodes, not OS Window controls.
            dialogs = {node.name for node in root.walk() if node.visible and node.kind == "Text" and
                       node.name in {"Новый файл", "Создать тест", "Редактировать тест", "Восстановление данных",
                                     "Подтверждение", "Ошибка", "Авторизация"}}
            confirm = any(n.visible and n.kind == "Button" and n.name in {"Да", "Нет", "OK", "ОК"}
                          and ".DSitems." in n.aid for n in root.walk())
            self._cached = (root, panel, dialogs, confirm)
        root, panel, dialogs, confirm = self._cached
        # Checked on every call: allowed_modal may have changed since the read.
        if dialogs - ({self.allowed_modal} if self.allowed_modal else set()):
            unexpected = ", ".join(sorted(dialogs - ({self.allowed_modal} if self.allowed_modal else set())))
            raise AutomationError(f"Обнаружено неожиданное модальное окно «{unexpected}». Ввод остановлен.")
        if confirm and not self.allowed_confirm:
            raise AutomationError("Открыт неожиданный запрос подтверждения. Ввод остановлен.")
        return root, panel

    def _confirm(self, text, *, hold_seconds=None):
        """Answer «Да» to the DS.confirm the previous click opened; its message
        must contain text (e.g. «Удалить класс»)."""
        def yes(root, panel):
            if not any(text in n.name for n in root.walk() if n.visible):
                raise UIANotReady(f"запрос «{text}»")
            return only((n for n in root.walk() if n.visible and n.kind == "Button" and n.name == "Да"
                         and ".DSitems." in n.aid), "кнопка «Да»")
        try:
            self._poll(lambda: yes(*self._snapshot()), f"запрос подтверждения «{text}»")
            self._click(yes, hold_seconds=hold_seconds)
            self._poll(lambda: not any(n.visible and n.kind == "Button" and n.name == "Да" and ".DSitems." in n.aid
                                       for n in self._snapshot()[0].walk()), "закрытие запроса подтверждения")
        finally:
            self.allowed_confirm = None
            self._cached = None

    def _delete_card(self, card, what, field_label):
        """❌ of a whole class/algorithm card + «Да». Irreversible: fix mode only."""
        if not self.fixing:
            raise AutomationError("Удаление карточек разрешено только в режиме исправления.")
        self._progress(f"Удаляю карточку {what}")
        before = len(self._cards(field_label))
        self.allowed_confirm = "Удалить"
        self._click(lambda root, panel: card_delete_button(card()))
        self._confirm("Удалить", hold_seconds=CARD_DELETE_HOLD_SECONDS)
        self._poll(lambda: len(self._cards(field_label)) == before - 1, f"удаление карточки {what}")
        self.mutated = True
        self.notes.append(f"Удалена карточка {what}.")
        self._progress(f"Карточка {what} удалена", True)

    def _poll(self, read, description, *, retry_unchanged=None):
        # Count provider time as well as pacing. Paused time is excluded by
        # checkpoint()/wait(), while slow observations consume the budget.
        remaining = self.request.timings.timeout
        last_missing = None
        retries = 0
        while True:
            self.control.checkpoint()
            started = self.control.active_time()
            try:
                result = read()
            except UIANotReady as exc:
                last_missing = str(exc)
                result = None
            remaining -= self.control.active_time() - started
            if result:
                if retries:
                    self.stats["recoveries"] += 1
                    self._progress(f"Восстановлено — {description}", True)
                return result
            if remaining <= 0:
                if getattr(self.request, "interactive", False) and retries < 3:
                    retries += 1
                    self._progress(f"Повторная сверка {retries}/3 — {description}")
                    self._wait(0.35 * 2 ** (retries - 1))
                    if retry_unchanged:
                        self._guard()
                        if retry_unchanged():
                            # A new edit needs its own commit deadline.
                            remaining = self.request.timings.timeout
                    continue
                detail = f" Последнее наблюдение: {last_missing}" if last_missing else ""
                raise VerificationTimeout(f"Не подтверждено: {description}. Результат неизвестен; повтор не выполнен.{detail}")
            delay = min(self.request.timings.poll_interval, remaining)
            self._wait(delay)
            remaining -= delay

    def _panel(self):
        return self._snapshot()[1]

    def _click(self, resolve, *, double=False, button="left", trace=False, hold_seconds=None):
        self.focus = None
        self._guard()
        # Never click from a cached view: a dialog may have appeared since.
        self._cached = None
        node = self._reveal(resolve, room_above=TOP_ROOM)
        self._guard()
        if not node.enabled:
            raise AutomationError("Нужный элемент UIA отключён.")
        left, top, right, bottom = node.rect
        point = ((left + right) // 2, (top + bottom) // 2)
        if trace:
            ancestor = node
            while ancestor.parent is not None:
                ancestor = ancestor.parent
            self._progress(f"Цель клика: «{node.name}», {node.kind}; элемент {node.rect}; "
                           f"окно {ancestor.rect}; экранная точка {point}")
        try:
            click_options = {"button": button, "double": double}
            if getattr(self.request, "interactive", False):
                click_options["bounds"] = node.rect
            if hold_seconds is not None:
                click_options["hold_seconds"] = hold_seconds
            actual = self.native.click(self.request.target.handle, *point, **click_options)
        except AutomationError:
            raise
        except Exception as exc:
            raise AutomationError("Результат клика неизвестен; автоматический повтор запрещён.") from exc
        self._wait(self.request.timings.action_pause)
        if trace:
            self._progress(f"Нажатие отправлено; физический курсор {actual}")
        return point

    def _reveal(self, resolve, *, room_below=0, room_above=0):
        """Bring the element into the visible task pane.

        room_below asks for free space under it (an opening DS list drops down;
        live 2026-11-17 its lower entries fell below the window). At the page
        end that space may be impossible; the element itself is then enough.
        """
        previous = None
        stale = 0
        stuck = 0
        for _ in range(SCROLL_STEPS):
            def locate():
                root, panel = self._snapshot()
                return root, panel, resolve(root, panel)
            # Renaming/changing kind can temporarily rebuild the whole card.
            # Retry only this observation, never the preceding input/click.
            root, panel, node = self._poll(locate, "поиск элемента после перестроения формы")
            left, top, right, bottom = node.rect
            pl, pt, pr, pb = panel.rect
            wl, wt, wr, wb = root.rect
            ancestor = node
            in_panel = False
            while ancestor:
                # Resolver helpers may obtain a second uncached snapshot. UIA
                # wrapper equality compares the real element identity, unlike
                # DS automation_id strings which siblings sometimes share.
                if ancestor is panel or ancestor.wrapper == panel.wrapper:
                    in_panel = True
                    break
                ancestor = ancestor.parent
            clip = (max(wl, pl), max(wt, pt), min(wr, pr), min(wb, pb)) if in_panel else root.rect
            inside = right > left and bottom > top and left >= clip[0] and right <= clip[2] and top >= clip[1] and bottom <= clip[3]
            # The top of the pane can be covered by a pinned header (live
            # 2026-11-17: a checkbox at y=181 under it read as black/grey).
            short_below = inside and in_panel and bottom + room_below > clip[3]
            short_above = inside and in_panel and top - room_above < clip[1]
            short_of_room = short_below or short_above
            if inside and node.visible and not short_of_room:
                return node
            if inside and not short_of_room:
                # Live 2026-11-16: a freshly re-rendered row was briefly flagged
                # offscreen while fully on screen; scrolling the last card at the
                # page end then "failed". Re-observe instead of scrolling, and
                # finally trust geometry (the click point is still verified to
                # belong to the Aurora window before any press).
                stale += 1
                if stale > 3:
                    return node
                self._wait(self.request.timings.poll_interval)
                continue
            if not in_panel:
                raise AutomationError("Меню или модальная форма вне видимой области окна.")
            # Use only the selected task's central pane, never side list/chat.
            if pr <= pl or pb <= pt:
                raise AutomationError("Не определена прокручиваемая область работы.")
            direction = "up" if top < max(pt, wt) else "down"
            signature = node.rect
            if signature == previous:
                if inside:
                    return node  # page end: no more room below, element visible
                # Live 2026-11-18 (large works): one wheel sometimes moved
                # nothing — the pointer was over a nested scrollable field or
                # the page had not re-rendered yet; a restart then went on.
                # Retry from other points of the pane before giving up.
                stuck += 1
                if stuck > SCROLL_RETRIES:
                    raise AutomationError("Прокрутка не открыла целевой элемент; ввод остановлен.")
                self._progress(f"Прокрутка не сдвинула страницу, повтор из другой точки ({stuck}/{SCROLL_RETRIES})")
                self._wait(self.request.timings.action_pause + 0.3 * stuck)
            else:
                stuck = 0
            previous = signature
            # Small steps when only making room, so the element stays in view;
            # far targets get more notches (≈100 px each) per observation.
            if short_of_room:
                distance = 2 if short_above else -2
            else:
                gap = (clip[1] - top) if direction == "up" else (bottom - clip[3])
                notches = max(3, min(8, gap // 100 + 1))
                distance = notches if direction == "up" else -notches
            self._guard()
            try:
                self.native.wheel(self.request.target.handle, *wheel_point(clip, stuck), distance)
            except AutomationError:
                raise
            except Exception as exc:
                raise AutomationError("Результат прокрутки неизвестен; ввод остановлен.") from exc
            self._wait(self.request.timings.action_pause)
        raise AutomationError("Целевой элемент не стал видимым после прокрутки.")

    def _focus(self, resolve, *, double=False):
        if resolve is WindowsBackend._editor:
            # CodeMirror's real textarea may be tiny/offscreen until its code
            # surface is activated. Click the visible tab body, not that input.
            self._click(self._source_surface)
            def source_focused():
                node = self._editor(*self._snapshot())
                return node if node.wrapper.has_keyboard_focus() else None
            self.focus = self._poll(source_focused, "фокус редактора исходника")
            return self.focus
        self._click(resolve, double=double)
        def focused():
            root, panel = self._snapshot()
            node = resolve(root, panel)
            if node.kind != "Edit":
                l, t, r, b = node.rect
                edits = [item for item in root.walk() if item.kind == "Edit" and item.wrapper.has_keyboard_focus()
                         and item.rect[0] >= l - 5 and item.rect[1] >= t - 5
                         and item.rect[2] <= r + 5 and item.rect[3] <= b + 5]
                if len(edits) != 1:
                    return None
                node = edits[0]
            return node if node.wrapper.has_keyboard_focus() else None
        self.focus = self._poll(focused, "фокус целевого редактора")
        return self.focus

    def _read_selected(self, resolve, *, trim_end=False, double=False):
        self._focus(resolve, double=double)
        self.native.key("CTRL", "A")
        def read():
            self._guard()
            return (self.desktop.selected_text(self.focus),)
        text = self._poll(read, "выделенный текст")[0].replace("\r\n", "\n")
        return text.rstrip("\n") if trim_end else text

    def _write(self, resolve, text, *, double=False, description=None):
        before = self._current_text(resolve) if getattr(self.request, "interactive", False) else None

        exact_match = False
        observed = None
        attempts = 0

        def enter():
            nonlocal attempts
            attempts += 1
            self._focus(resolve, double=double)
            self.native.key("CTRL", "A")
            self.native.key("DELETE")
            self.mutated = True
            self.native.text(text)
            self.native.key("TAB")
            self.focus = None

        def retry_unchanged():
            nonlocal exact_match
            try:
                current = self._current_text(resolve)
            except UIANotReady:
                return False
            if current is None or before is None or current == text:
                return False
            # Qt sometimes reports a truncated cell name. Read the actual
            # editor before deciding that a long action needs another pass.
            if double and current != before:
                exact = self._read_selected(resolve, double=True)
                self.native.key("TAB")
                self.focus = None
                if exact == text:
                    exact_match = True
                    return False
                if not (exact == current and text.startswith(exact) and len(exact) < len(text)):
                    return False
                self._invalidate()
                if self._current_text(resolve) != exact:
                    return False
                self._progress(f"Ячейка заполнена частично ({len(exact)} из {len(text)}). Повторяю ввод.")
            elif current != before:
                return False
            enter()
            return True

        enter()

        def confirmed():
            nonlocal observed
            if exact_match:
                return True
            root, panel = self._snapshot()
            node = resolve(root, panel)
            if node.kind == "Edit":
                observed = node.value
            else:
                observed = node.name
            # Non-renderer algorithm cells commit and remove their textarea.
            if observed == text:
                return True
            # Qt Value/Name may flatten whitespace; require TextPattern below.
            return observed is not None and " ".join(observed.split()) == " ".join(text.split())
        try:
            self._poll(confirmed, "значение поля после ввода", retry_unchanged=retry_unchanged)
        except VerificationTimeout as exc:
            if not getattr(self.request, "interactive", False):
                raise
            actual = f"{len(observed)} симв." if observed is not None else "поле не прочитано"
            raise FieldMismatch(f"Не удалось подтвердить ввод после трёх повторных проверок. "
                                f"Ожидалось {len(text)} симв., получено {actual}. "
                                f"Попыток ввода — {attempts}. Проверьте поле и нажмите «Повторить».") from exc
        if any(c in text for c in ("\n", "\t")) or "  " in text or text != text.strip():
            actual = self._read_selected(resolve, double=double)
            if actual != text:
                raise AutomationError("Точная сверка пробелов/переносов поля не совпала.")
            self.native.key("TAB")
            self.focus = None
        self.stats["fields"] += 1
        self._progress(description or "Поле подтверждено", True)

    def _current_text(self, resolve):
        node = resolve(*self._snapshot())
        return node.value if node.kind == "Edit" else node.name

    def _fill_text(self, resolve, text, *, double=False, description=None, where="", replaceable=()):
        """Keep equal fields and only overwrite differences in the allowed modes."""
        current = self._current_text(resolve)
        if current is None:
            raise AutomationError(f"UIA не прочитал поле{where}; продолжение невозможно без чтения.")
        equal = current == text
        if not equal and current.strip() and _norm(current) == _norm(text):
            if self.fixing:
                equal = self._read_selected(resolve, double=double) == text
                self.native.key("TAB")
                self.focus = None
            else:
                equal = True
        if equal:
            if text.strip():
                self._progress(f"{description or ('Поле ' + where.strip())}: уже заполнено", True)
            return False
        if self.fixing and current.strip():
            self._progress(f"Исправляю поле{where}: «{current[:40]}» → «{text[:40]}»")
            self._write(resolve, text, double=double, description=description)
            return True
        if current.strip() and " ".join(current.split()) in {" ".join(v.split()) for v in replaceable if v}:
            # A value the original itself put there (e.g. method description
            # copied into an auto card's «Функционал»), not user data.
            self._write(resolve, text, double=double, description=description)
            return True
        if current.strip():
            raise AutomationError(f"Поле{where} уже содержит «{current[:60]}», а в JSON «{text[:60]}». "
                                  "Данные не перезаписываются; исправьте вручную или включите режим исправления.")
        self._write(resolve, text, double=double, description=description)
        return True

    def _row_record(self, container, row, category):
        record = {}
        for key in TABLE_FIELDS[category]:
            node = grid_edit(container, row, key)
            if key == "is_virtual":
                visible = self._reveal(lambda root, panel, aid=node.aid: only(
                    (n for n in panel.walk() if n.aid == aid), "флажок виртуального наследования"),
                    room_above=CHECKBOX_ROOM, room_below=CHECKBOX_ROOM)
                record[key] = bool(self._toggle_state(visible))
            elif key == "mod":
                labels = selected_labels(node, set(ACCESS_LABELS.values()))
                if len(labels) != 1:
                    raise AutomationError("Не распознан доступ штатной строки.")
                record[key] = next(key for key, label in ACCESS_LABELS.items() if label in labels)
            elif node.value is None:
                raise AutomationError("UIA не прочитал поле метода; пустота не подтверждена.")
            else:
                record[key] = node.value
        return record

    def _choose(self, resolve, label):
        labels = set(ACCESS_LABELS.values()) | set(KIND_LABELS.values())
        current = resolve(*self._snapshot())
        if selected_labels(current, labels) == {label}:
            return
        # Room for the whole drop-down list (up to 4 entries of ~31 px).
        self._reveal(resolve, room_below=LIST_ROOM)
        self._click(resolve)
        self._click(lambda root, panel: dropdown_option(root, label, resolve(root, panel)))
        self._poll(lambda: selected_labels(resolve(*self._snapshot()), labels) == {label}, "выбранный вариант")
        self.stats["fields"] += 1

    def _toggle_state(self, node):
        for child in node.walk():
            try:
                state = child.wrapper.iface_toggle.CurrentToggleState
                if state in (0, 1):
                    return state
            except Exception:
                pass
            try:
                legacy = child.wrapper.iface_legacy_iaccessible
                # STATE_SYSTEM_CHECKED is meaningful for a real CheckButton.
                # A generic Custom/Client with state=0 proves nothing.
                if legacy.CurrentRole == 0x2C and not legacy.CurrentState & 0x20:
                    return int(bool(legacy.CurrentState & 0x10))
            except Exception:
                pass
        # DSUI checkbox: the real <input> is transparent and absent from UIA;
        # the always-present glyph changes only by CSS class. Read its colour.
        # The glyph's own UIA visibility is unreliable (live: False while the
        # box is on screen). The caller reveals the cell; the glyph must lie
        # inside that cell.
        cl, ct, cr, cb = node.rect
        glyphs = [n for n in node.walk() if n.kind == "Text" and n.name == CHECK_GLYPH
                  and n.rect[2] > n.rect[0] and n.rect[3] > n.rect[1]
                  and cl <= n.rect[0] and n.rect[2] <= cr and ct <= n.rect[1] and n.rect[3] <= cb]
        read = getattr(self.native, "pixels", None)
        detail = f"галочек в ячейке {len(glyphs)}"
        if len(glyphs) == 1 and read is not None and self.native.foreground() == self.request.target.handle:
            pixels = read(glyphs[0].rect)
            state = checkbox_from_pixels(pixels)
            if state is not None:
                return state
            colours = Counter(pixels).most_common(3)
            detail = f"область {glyphs[0].rect}, цвета {colours}"
        raise AutomationError(f"UIA не сообщает достоверное состояние флажка, и по изображению оно не распознано ({detail}).")

    def _checkbox(self, resolve, desired):
        # The colour check needs the box on screen, clear of pane edges.
        self._reveal(resolve, room_above=CHECKBOX_ROOM, room_below=CHECKBOX_ROOM)
        current = self._toggle_state(resolve(*self._snapshot()))
        if current != int(desired):
            def box(root, panel):
                # Click the visible box itself, not the centre of the wide cell.
                cell = resolve(root, panel)
                glyphs = [n for n in cell.walk() if n.kind == "Text" and n.name == CHECK_GLYPH]
                return glyphs[0] if len(glyphs) == 1 else cell
            self._click(box)
            self._poll(lambda: self._toggle_state(resolve(*self._snapshot())) == int(desired), "состояние флажка")
            self.stats["fields"] += 1

    def _navigate(self, section):
        self.section = section
        label = SECTION_LABELS[section]
        if getattr(self.request, "interactive", False) and self.preflight_done:
            panel = self._panel()
            if [key for key in SECTION_LABELS if section_ready(panel, key)] == [section]:
                if section in FOLDED_CARDS:
                    self._expand_cards(section)
                self._progress(f"Раздел «{label}» уже открыт", True)
                return
        self._progress(f"Открываю раздел «{label}»")
        self._click(lambda root, panel: only((node for node in panel.walk() if node.name == label and
                                             node.kind == "Text" and node.visible), label), trace=True)
        previous = None
        def opened():
            nonlocal previous
            panel = self._panel()
            visible = tuple(key for key in SECTION_LABELS if section_ready(panel, key))
            if visible != previous:
                summary = ", ".join(SECTION_LABELS[key] for key in visible) or "содержимое ещё не распознано"
                self._progress(f"UIA после клика: {summary}; область работы {panel.rect}")
                previous = visible
            return section in visible
        self._poll(opened, f"открытие раздела «{label}»")
        if section in FOLDED_CARDS:
            self._expand_cards(section)
        self._progress(f"Раздел «{label}» открыт и прочитан", True)

    def _expand_cards(self, section="algorithm"):
        """Unfold every class/algorithm card (the original loads saved cards folded).

        Folded cards are invisible to the card search: continuing would treat
        them as missing and create duplicates (live 2026-11-19: a second
        cl_base card). A click on the title row only toggles the DS panel
        (DSUId panel template: row-0 onclick=toggle); the copy/delete buttons
        live in the body. Only folded titles are clicked, and each click must
        unfold exactly one card.
        """
        folded = collapsed_cards(self._panel(), section)
        total = len(folded)
        for done in range(total):
            title = folded[0].name.strip()
            self._progress(f"Разворачиваю карточку «{title[:60]}»", False, done + 1, total)
            self._click(lambda root, panel: _first_folded_title(root, panel, section))
            remaining = total - done - 1
            self._poll(lambda: len(collapsed_cards(self._panel(), section)) == remaining,
                       f"разворачивание карточки «{title[:60]}»")
            folded = collapsed_cards(self._panel(), section)
        if collapsed_cards(self._panel(), section):
            raise AutomationError("Не все карточки развернулись; ввод остановлен.")
        if total:
            self._progress(f"Развёрнуто карточек: {total}", True)

    def _expand_algorithm_cards(self):
        self._expand_cards("algorithm")

    def _cards(self, label):
        return card_nodes(self._panel(), label)

    def _class(self, name):
        return only(self._class_cards(name), f"класс {name}")

    def _algorithm(self, identity):
        return only(self._algorithm_cards(identity), "карточка алгоритма")

    def _assert_empty_grid(self, container, category):
        rows = grid_rows(container)
        if not rows:
            raise AutomationError("Не распознаны штатные пустые строки метода.")
        for row in rows:
            if not is_placeholder(self._row_record(container, row, category), category):
                raise AutomationError("Метод решения уже содержит данные. Очистка не выполняется.")

    def _activate_window(self, request):
        if self.activated and getattr(request, 'interactive', False):
            self._guard()
            self._invalidate()
            return
        self._progress(f"Драйвер {DRIVER_REVISION}; файл {Path(__file__).resolve()}")
        self._progress("Проверка процесса оригинальной Авроры")
        pid, executable = self.native.process(request.target.handle)
        if executable.replace("\\", "/").rsplit("/", 1)[-1].lower() != "arm_student.exe" or request.target.process_id not in (0, pid):
            raise AutomationError("Выбранное окно не принадлежит оригинальному ARM_Student.exe.")
        window = self.desktop.window(request.target.handle)
        # Restore, never maximize. Only this initial operation may acquire focus.
        self._progress("Активация выбранного окна")
        window.restore()
        window.set_focus()
        self.activated = True
        self._cached = None

    def _activate_target(self, request):
        self._activate_window(request)
        self._progress("Чтение интерфейса выбранной работы")
        self._poll(self._snapshot, "открытая выбранная работа")
        self._guard()

    @staticmethod
    def _close_work_buttons(root, panel=None):
        excluded = {id(n) for n in panel.walk()} if panel is not None else set()
        return [n for n in root.walk() if n.visible and n.enabled and n.kind in ("Text", "Button")
                and id(n) not in excluded and n.name == CLOSE_WORK
                and not any(child.name == CLOSE_WORK for child in n.children)]

    def _activate_catalog(self):
        self._catalog_mode = True
        self._activate_window(self.request)
        root = self._read_root()
        if self._close_work_buttons(root):
            raise AutomationError("Перед запуском очереди закройте открытую работу и откройте «Мои задания» в Авроре.")
        self._poll(self._snapshot, "список «Мои задания»")

    def _catalog_tab(self, category):
        self._click(lambda root, panel: only((n for n in panel.walk() if n.aid == category), "категория списка работ"))

    def location(self):
        """Read the actual heading independently of the JSON name."""
        self._activate_window(self.request)
        root = self._read_root()
        try:
            _, heading = selected_panel(root, "")
        except UIANotReady:
            if self._close_work_buttons(root):
                raise
            catalog_scope(root)
            self._catalog_mode = True
            self.expected_heading = None
            self.heading = None
        else:
            self._catalog_mode = False
            self.expected_heading = heading.name
        self._snapshot()
        self._guard()
        return self.expected_heading

    def _exercises(self):
        tabs = [n for n in self._panel().walk() if _CATALOG_TAB.search(n.aid)]
        # The task list can append a numeric badge to the accessible label.
        title = re.compile(r"упражнения(?:\s*(?:\d+|\(\d+\)))?", re.I)
        tab = only((n for n in tabs if any(title.fullmatch(c.name.strip()) for c in n.walk())),
                   "вкладка «Упражнения»")
        # A plain Qt text tab may expose no SelectionItem pattern. Select
        # only this category once when we cannot verify the active tab.
        if len(tabs) > 1:
            try:
                selected = bool(tab.wrapper.is_selected())
            except Exception:
                selected = False
            if not selected:
                self._catalog_tab(tab.aid)
        return tab.aid

    def catalog_targets(self):
        self._activate_catalog()
        category = self._exercises()
        self._catalog_category = category
        return [QueueTarget(n.name, category) for n in catalog_entries(self._panel())]

    def resolve_queue(self, labels):
        entries = self.catalog_targets()
        matched = []
        errors = []
        for index, label in enumerate(labels, 1):
            candidates = [entry for entry in entries if catalog_matches(entry.heading, label)]
            if len(candidates) == 1:
                matched.append(candidates[0])
            elif candidates:
                errors.append(f"Строка {index}. «{label}»: несколько совпадений.")
            else:
                errors.append(f"Строка {index}. «{label}»: работа не найдена в «Мои задания».")
        if errors:
            raise AutomationError("\n".join(errors))
        return tuple(matched)

    def open_queue_work(self, target):
        self._activate_catalog()
        if getattr(self, "_catalog_category", None) != target.category:
            if self._exercises() != target.category:
                raise AutomationError("Список упражнений изменился. Проверьте выбранную работу.")
        self._catalog_category = None
        self._click(lambda root, panel: only((n for n in catalog_entries(panel) if n.name == target.heading),
                                             f"работа «{target.heading}»"))
        self._catalog_mode = False
        self.expected_heading = target.heading
        self._invalidate()
        self._poll(self._snapshot, f"открытие работы «{target.heading}»")
        self._guard()

    def return_to_catalog(self):
        self._invalidate()
        if any(n.visible and n.name.startswith(UNSAVED_NOTICE) for n in self._snapshot()[0].walk()):
            raise AutomationError("Аврора показывает несохранённые изменения. Очередь остановлена.")
        def close_button(root, panel):
            if any(n.visible and (n.name.startswith(UNSAVED_NOTICE) or n.name.casefold().startswith(
                    ("не удалось сохранить", "ошибка сохранения", "ошибка при сохранении", "изменения не сохранены")))
                    for n in root.walk()):
                raise AutomationError("Сохранение не подтверждено. Работа остаётся открытой.")
            return only(self._close_work_buttons(root, panel), CLOSE_WORK)
        self._click(close_button)
        self.heading = None
        self.expected_heading = None
        self._catalog_mode = True
        self._invalidate()
        self._poll(self._snapshot, "возврат к списку «Мои задания»")

    def inspect_navigation(self, request):
        """Exercise the real navigation/input path without filling or saving."""
        self._activate_target(request)
        for section in request.sections:
            self._navigate(section)
            if self.fixing:
                self.notes.extend(self._deletion_preview(section, request.document))

    def _deletion_preview(self, section, document):
        if section == "method":
            wanted = {item["name"] for item in document.method["classes"] if not is_placeholder(item, "classes")}
            names = Counter(field_node(card, "Имя класса").value for card in self._cards("Имя класса"))
            return [f"Будут удалены карточки класса «{name}»: {count - (name in wanted)}."
                    for name, count in names.items() if name and count > (name in wanted)]
        if section == "algorithm":
            wanted = {(int(a["kind"]), a["class"], a["name"]) for a in document.algorithms
                      if not is_placeholder(a, "algorithm")}
            identities = Counter(algorithm_identity(card) for card in self._cards("Метод/функция"))
            return [f"Будут удалены карточки алгоритма «{self._algorithm_name(identity)}»: {count - (identity in wanted)}."
                    for identity, count in identities.items() if not empty_algorithm(identity) and count > (identity in wanted)]
        if section == "source":
            return [f"Будет удалён файл «{name}»." for name in self.planned_source_deletions(document.files)]
        return []

    def preflight(self, request):
        validate_transport(request)
        self._activate_target(request)
        check_typeable = getattr(self.native, "check_typeable", None)
        if check_typeable is not None:
            # Real layout keys: every character must exist on an installed layout.
            try:
                check_typeable((text, tabs) for text, _, tabs in transport_texts(request))
            except AutomationError as exc:
                self.control.checkpoint()
                raise WorkProblem(str(exc)) from exc
        resume = getattr(request, "resume", False) or self.fixing
        if getattr(request, "interactive", False) and resume:
            # Interactive sync verifies each section immediately before filling
            # it. Opening all tabs here would also trigger automatic cards.
            if "source" in request.sections:
                self._validate_source_pairs(request.document.files or ())
            self.preflight_done = True
            return
        for section in request.sections:
            self._navigate(section)
            if resume:
                self._resume_preflight(section, request)
                continue
            if section == "method":
                panel = self._panel()
                for category, title in MAIN_TABLES.items():
                    self._assert_empty_grid(table_container(panel, title), category)
                for card in card_nodes(panel, "Имя класса"):
                    if field_node(card, "Имя класса").value != "" or field_node(card, "Описание").value != "":
                        raise AutomationError("В работе уже есть класс. Импорт остановлен без очистки.")
                    for category, title in CLASS_TABLES.items():
                        self._assert_empty_grid(table_container(card, title), category)
            elif section == "algorithm":
                # Existing auto cards from a pre-existing method are not empty work.
                for card in self._cards("Метод/функция"):
                    if not empty_algorithm(algorithm_identity(card)) or any(
                            field_node(card, label).value != "" for label in ("Параметры", "Возвращаемое значение", "Функционал")):
                        raise AutomationError("Алгоритм уже содержит карточку. Импорт остановлен.")
                    if any(cell.name for row in algorithm_rows(card) for cell in algorithm_cells(row).values()):
                        raise AutomationError("Таблица алгоритма не пуста.")
            elif section == "source":
                names = {file.name for file in request.document.files or ()}
                if any(file.name.endswith((".h", ".hpp")) and file.name.rsplit(".", 1)[0] + ".cpp" not in names
                       for file in request.document.files or ()):
                    raise WorkProblem("Header автоматически создаст cpp, отсутствующий в JSON.")
                files = self._file_nodes()
                if set(files) - {"main.cpp"}:
                    raise AutomationError("В исходниках уже есть файлы пользователя. Импорт остановлен.")
                if "main.cpp" in files:
                    self._open_file("main.cpp")
                    # Append mode preserves the existing scaffold. Remember it
                    # so an intervening manual edit cannot silently be accepted.
                    self.source_initial["main.cpp"] = self._read_selected(self._editor)
            else:
                table = self._test_table()
                if self._test_rows() or not any(n.visible and n.name == "Нет данных для вывода" for n in table.walk()):
                    raise AutomationError("Тестирование не подтверждено пустым. Импорт остановлен.")
            self._progress("Пустота раздела подтверждена", True)
        self.preflight_done = True

    @staticmethod
    def _validate_source_pairs(files):
        names = {file.name for file in files}
        if any(file.name.endswith((".h", ".hpp")) and file.name.rsplit(".", 1)[0] + ".cpp" not in names
               for file in files):
            raise WorkProblem("Header автоматически создаст cpp, отсутствующий в JSON.")

    def _resume_preflight(self, section, request):
        """Partially filled work: nothing is required to be empty. Conflicts are
        found field by field during filling, before anything is overwritten."""
        if section == "source":
            files = request.document.files or ()
            self._validate_source_pairs(files)
            foreign = self.planned_source_deletions(files)
            if self.fixing:
                self.source_deletions = foreign
                if foreign:
                    self._progress(f"Исходники к удалению: {', '.join(foreign)}")
            else:
                foreign = [name for name in foreign if name != "main.cpp"]
                if foreign:
                    raise AutomationError(f"В исходниках есть файл {foreign[0]}, которого нет в JSON. Данные не удаляются.")
        self._progress("Раздел прочитан. Продолжение сверит уже введённые данные", True)

    def _require_preflight(self):
        if not self.preflight_done:
            raise AutomationError("Запись запрещена до полной проверки цели и выбранных данных.")

    def _match_grid(self, scope, desired, category, where):
        # Names are local to this grid. Preserve existing order and partial
        # unnamed rows, and never shift a suffix by rewriting its names.
        container = scope()
        indices = grid_rows(container)
        if indices != list(range(len(indices))):
            raise AutomationError(f"{where} не удалось проверить нумерацию строк.")
        pending = {row["name"]: row for row in desired}
        if len(pending) != len(desired):
            raise WorkProblem(f"{where} имена в JSON повторяются.")
        kept, extra = [], []
        for i in indices:
            name = grid_edit(container, i, "name").value
            if name is None:
                raise AutomationError(f"{where} не прочитано имя строки {i + 1}.")
            if name in pending:
                kept.append(pending.pop(name))
            elif name:
                extra.append(i)
            elif i != indices[-1]:
                kept.append(None)
        for i in reversed(extra):
            count = len(grid_rows(scope()))
            self._progress(f"{where} удаляю лишнюю строку {i + 1}")
            self._click(lambda root, panel: grid_row_button(scope(), i, "❌"))
            self._poll(lambda: len(grid_rows(scope())) == count - 1, "удаление лишней строки")
            self.stats["rows"] += 1
        missing = iter(pending.values())
        ordered = [row if row is not None else next(missing, None) for row in kept]
        for i in reversed(range(len(ordered))):
            if ordered[i] is None:
                count = len(grid_rows(scope()))
                self._click(lambda root, panel: grid_row_button(scope(), i, "❌"))
                self._poll(lambda: len(grid_rows(scope())) == count - 1, "удаление пустой строки")
                self.stats["rows"] += 1
                ordered.pop(i)
        return ordered + list(missing)

    def _fill_grid(self, scope_resolve, category, rows, where=""):
        active = [item for item in rows if not is_placeholder(item, category)]
        if self.fixing:
            active = self._match_grid(scope_resolve, active, category, where)
        for index, row in enumerate(active):
            self._poll(lambda index=index: index in grid_rows(scope_resolve()), "строка таблицы")
            self._begin_text(row)
            for key in TABLE_FIELDS[category]:
                resolve = lambda root, panel, key=key, index=index: grid_edit(scope_resolve(), index, key)
                if key == "mod":
                    self._choose(resolve, ACCESS_LABELS[row[key]])
                elif key == "is_virtual":
                    self._checkbox(resolve, row[key])
                elif row[key] or self.fixing:
                    self._fill_text(resolve, row[key], where=f"{where} строка {index + 1}, {key}")
            self._finish_text()
            # The name is entered last where it creates the next auto row.
            self._poll(lambda: index + 1 in grid_rows(scope_resolve()), "следующая пустая автострока")
        if self.fixing:
            # Extra data rows: ❌ (no confirm in method2) on the first row past
            # the JSON until only the trailing empty auto row remains there.
            while True:
                container = scope_resolve()
                rows = grid_rows(container)
                extra = len(active)
                if extra not in rows or is_placeholder(self._row_record(container, extra, category), category):
                    break
                before = len(rows)
                self._progress(f"{where} удаляю лишнюю строку {extra + 1}")
                self._click(lambda root, panel: grid_row_button(scope_resolve(), extra, "❌"))
                self._poll(lambda: len(grid_rows(scope_resolve())) == before - 1, "удаление лишней строки")
        # Resumed work: nothing beyond the JSON rows may hold data.
        container = scope_resolve()
        for extra in grid_rows(container):
            if extra >= len(active) and not is_placeholder(self._row_record(container, extra, category), category):
                raise AutomationError(f"{where} строка {extra + 1} содержит данные, которых нет в JSON.")

    def fill_method(self, method):
        self._require_preflight()
        self._navigate("method")
        for category, title in MAIN_TABLES.items():
            self._fill_grid(lambda title=title: table_container(self._panel(), title), category,
                            method["main"][category], where=f"«{title}»:")
        classes = [item for item in method["classes"] if not is_placeholder(item, "classes")]
        wanted = {item["name"] for item in classes}
        names = [field_node(c, "Имя класса").value for c in self._cards("Имя класса")]
        unknown = [name for name in names if name and name not in wanted]
        if unknown and self.fixing:
            for name in unknown:
                self._delete_card(lambda name=name: self._class_cards(name)[-1], f"класса {name}", "Имя класса")
        elif unknown:
            raise AutomationError(f"В работе есть класс «{unknown[0]}», которого нет в JSON. Данные не удаляются. "
                                  "Включите режим исправления, чтобы привести работу к JSON.")
        for item in classes:
            existing = self._class_cards(item["name"])
            while len(existing) > 1 and self.fixing:
                # Keep the first card; later copies (e.g. one created while
                # the original was folded) are removed.
                self._delete_card(lambda name=item["name"]: self._class_cards(name)[-1],
                                  f"класса {item['name']} (копия)", "Имя класса")
                existing = self._class_cards(item["name"])
            if len(existing) > 1:
                raise AutomationError(f"Класс {item['name']} встречается в работе несколько раз.")
            self.current_card = f"Класс {item['name']}"
            if existing and item["name"] in self.completed_cards:
                continue
            changes = sum(self.stats.values())
            self._begin_text(item)
            if existing:
                self._progress(f"Класс {item['name']}: карточка уже есть", True)
            else:
                before = len(self._cards("Имя класса"))
                empty = [c for c in self._cards("Имя класса") if field_node(c, "Имя класса").value == ""]
                if not empty:
                    self._click(lambda root, panel: only((n for n in panel.walk() if n.kind == "Button" and n.name == "Добавить класс"), "Добавить класс"))
                    self._poll(lambda: len(self._cards("Имя класса")) == before + 1, "создание карточки класса")
                # Name changes the locator, so use the known card position only
                # until the rename commits, then resolve by the new semantic key.
                card_index = next(i for i, c in enumerate(self._cards("Имя класса")) if field_node(c, "Имя класса").value == "")
                self._write(lambda root, panel: field_node(card_nodes(panel, "Имя класса")[card_index], "Имя класса"), item["name"])
            if item["desc"] or self.fixing:
                self._fill_text(lambda root, panel: field_node(self._class(item["name"]), "Описание"), item["desc"],
                                where=f" «Описание» класса {item['name']}")
            self._finish_text()
            for category, title in CLASS_TABLES.items():
                self._fill_grid(lambda title=title: table_container(self._class(item["name"]), title), category,
                                item[category], where=f"Класс {item['name']}, «{title}»:")

            self._card_done(item["name"], not existing, changes)
        self.current_card = ""

    def _card_done(self, key, created, changes):
        self.completed_cards.add(key)
        if created:
            self.stats["cards"] += 1
        elif sum(self.stats.values()) == changes:
            self.stats["matches"] += 1

    def _class_cards(self, name):
        return [card for card in self._cards("Имя класса") if field_node(card, "Имя класса").value == name]

    def _algorithm_cards(self, identity):
        return [card for card in self._cards("Метод/функция") if algorithm_identity(card) == identity]

    @staticmethod
    def _add_algorithm_button(root, panel):
        return only((node for node in panel.walk() if node.kind == "Button" and node.name == "Добавить"),
                    "кнопка «Добавить» в разделе алгоритмов")

    def _add_algorithm_card(self, identity=None):
        button = self._add_algorithm_button
        self._reveal(button, room_above=TOP_ROOM)
        if collapsed_algorithm_cards(self._panel()):
            self._expand_cards("algorithm")
        before = self._cards("Метод/функция")
        if identity is not None and any(algorithm_identity(card) == identity for card in before):
            return None  # Scrolling to «Добавить» exposed an existing card.
        available = [card for card in before if empty_algorithm(algorithm_identity(card))]
        if available:
            return available[0]
        old_ids = {card.aid for card in before}
        self._progress(f"Добавляю карточку алгоритма. Распознано карточек до клика: {len(before)}")
        self._click(button, trace=True)

        def new_draft():
            cards = self._cards("Метод/функция")
            drafts = [card for card in cards if card.aid and card.aid not in old_ids
                      and empty_algorithm(algorithm_identity(card))]
            if len(drafts) > 1:
                raise AutomationError("После одного клика появились несколько пустых карточек алгоритма. Ввод остановлен.")
            return drafts[0] if drafts else None

        try:
            draft = new_draft()
        except UIANotReady:
            draft = None
        if draft is None:
            # The original inserts the card above «Добавить». Moving the
            # displaced button back into view is observational only.
            self._reveal(button)
            if any(title.name.strip() == NEW_ALGORITHM_TITLE for title in collapsed_algorithm_cards(self._panel())):
                self._expand_cards("algorithm")
            draft = self._poll(new_draft, "новая пустая карточка после одного клика «Добавить»")
        self._progress("Новая пустая карточка алгоритма распознана", True)
        return draft

    @staticmethod
    def _algorithm_name(identity):
        kind, cls, name = identity
        return f"{KIND_LABELS[kind]} {cls + '::' if cls else ''}{name}"

    @staticmethod
    def _unused_algorithm_body(card):
        # A named but otherwise untouched draft is safe to remove when a
        # populated original comes back into the UIA tree after scrolling.
        if any(field_node(card, label).value != "" for label in ("Параметры", "Функционал")):
            return False
        if algorithm_identity(card)[0] <= 1 and field_node(card, "Возвращаемое значение").value != "":
            return False
        rows = algorithm_rows(card)
        return len(rows) == 1 and all(cell.name == "" for cell in algorithm_cells(rows[0]).values())

    def _unique_algorithm(self, identity, draft_id=None):
        matches = self._algorithm_cards(identity)
        if len(matches) <= 1:
            return matches
        if not self.fixing:
            raise AutomationError("Несколько автокарточек соответствуют одному алгоритму.")
        self._invalidate()
        matches = self._algorithm_cards(identity)
        while len(matches) > 1:
            title = self._algorithm_name(identity)
            ids = {card.aid for card in matches}
            if "" in ids or len(ids) != len(matches):
                raise AutomationError(f"{title} — Аврора вернула повторяющиеся идентификаторы карточек.")
            drafts = [c.aid for c in matches if self._unused_algorithm_body(c)]
            if not drafts:
                raise AutomationError(f"{title} — найдено несколько заполненных карточек. "
                                      "Проверьте их вручную и оставьте одну.")
            remove = draft_id if draft_id in drafts else drafts[-1]

            def empty_copy():
                current = self._algorithm_cards(identity)
                if {c.aid for c in current} != ids or len(current) != len(ids):
                    raise AutomationError(f"{title} — состав карточек изменился.")
                return only((c for c in current if c.aid == remove and self._unused_algorithm_body(c)),
                            "пустая копия алгоритма")

            self._delete_card(empty_copy, f"{title} (пустая копия)", "Метод/функция")
            matches = self._algorithm_cards(identity)
            if len(matches) != len(ids) - 1 or any(c.aid == remove for c in matches):
                raise AutomationError(f"{title} — удаление пустой копии не подтверждено.")
        return matches

    def fill_algorithms(self, algorithms):
        self._require_preflight()
        self._navigate("algorithm")
        wanted = {(int(a["kind"]), a["class"], a["name"]) for a in algorithms if not is_placeholder(a, "algorithm")}
        for existing in self._cards("Метод/функция"):
            identity = algorithm_identity(existing)
            if not empty_algorithm(identity) and identity not in wanted and self.fixing:
                self._delete_card(lambda identity=identity: self._algorithm_cards(identity)[-1],
                                  self._algorithm_name(identity), "Метод/функция")
            elif not empty_algorithm(identity) and identity not in wanted:
                raise AutomationError(f"В работе есть карточка {self._algorithm_name(identity)}, которой нет в JSON. "
                                      "Исправьте её вручную или включите режим исправления.")
        for index, item in enumerate(row for row in algorithms if not is_placeholder(row, "algorithm")):
            identity = (int(item["kind"]), item["class"], item["name"])
            self.current_card = self._algorithm_name(identity)
            matched = self._unique_algorithm(identity)
            if not matched and self.fixing:
                self._invalidate()
                self._expand_cards("algorithm")
                matched = self._unique_algorithm(identity)
                if not matched:
                    title = self.current_card + "()"
                    if any(n.kind == "Text" and n.name.strip() == title for n in self._panel().walk()):
                        self._reveal(lambda root, panel: only((n for n in panel.walk()
                                     if n.kind == "Text" and n.name.strip() == title), title))
                        self._invalidate()
                        matched = self._unique_algorithm(identity)
                        if not matched:
                            raise AutomationError(f"Видна карточка «{title}», но не прочитаны её поля. "
                                                  "Разверните её и повторите сверку.")
            if matched and identity in self.completed_cards:
                continue
            changes = sum(self.stats.values())
            self._begin_text(item)
            draft = None
            if not matched:
                cards = self._cards("Метод/функция")
                # A new card defaults to «Метод» (seen live 2026-11-16), so an
                # unused card is any kind with empty class and name.
                empty = next((card for card in cards if empty_algorithm(algorithm_identity(card))), None)
                draft = empty if empty is not None else self._add_algorithm_card(identity)
                if draft is None:
                    matched = self._unique_algorithm(identity)
            if draft is not None:
                if not draft.aid:
                    raise AutomationError("У пустой карточки алгоритма не распознан идентификатор. Ввод остановлен.")
                card_at = lambda: only((card for card in self._cards("Метод/функция") if card.aid == draft.aid),
                                       "та же пустая карточка алгоритма")
                kind_resolve = lambda root, panel: only((n for n in labelled_container(card_at(), "Метод/функция",
                                      lambda n: n.aid.endswith("_self")).walk() if n.aid.endswith("_self")), "тип алгоритма")
                # Always set the type: never assume the card's default kind.
                # _choose does not open the list when the label is already set.
                self._choose(kind_resolve, KIND_LABELS[int(item["kind"])])
                if int(item["kind"]) != 0:
                    self._write(lambda root, panel: field_node(card_at(), "Класс объекта"), item["class"])
                if int(item["kind"]) <= 1:
                    self._write(lambda root, panel: field_node(card_at(), "Имя"), item["name"])
            # Every later locator binds the auto card by kind/class/name.
            title = f"{KIND_LABELS[int(item['kind'])]} {item['class'] + '::' if item['class'] else ''}{item['name']}"
            self._progress(f"Поиск карточки: {title}")
            self._poll(lambda: self._algorithm_cards(identity), f"карточка {title} после изменения типа/имени")
            if draft is not None:
                self._invalidate()
                found = self._unique_algorithm(identity, draft.aid)
                if not found:
                    raise AutomationError(f"Карточка {title} пропала после ввода имени.")
                if found[0].aid != draft.aid:
                    matched = found
            card = lambda: self._algorithm(identity)
            if int(item["kind"]) != 0:
                self._fill_text(lambda root, panel: field_node(card(), "Модификатор доступа"), item["access"],
                                description=f"{title}: модификатор доступа подтверждён", where=f" «Модификатор доступа» ({title})")
            for key, label in (("params", "Параметры"), ("ret", "Возвращаемое значение"), ("func", "Функционал")):
                if (key != "ret" or int(item["kind"]) <= 1) and (item[key] or self.fixing):
                    self._fill_text(lambda root, panel, label=label: field_node(card(), label), item[key],
                                    description=f"{title}: {label} подтверждено", where=f" «{label}» ({title})",
                                    replaceable=self._auto_texts(item) if key == "func" else ())
            self._finish_text()
            self._fill_steps(card, item["algo"])
            self._card_done(identity, not matched, changes)
            self.current_step = ""
            self._progress(f"Алгоритм подтверждён — {title}", True, index + 1, len(algorithms))
        self.current_card = ""
        expected = {(int(a["kind"]), a["class"], a["name"]) for a in algorithms if not is_placeholder(a, "algorithm")}
        actual = {identity for c in self._cards("Метод/функция")
                  if not empty_algorithm(identity := algorithm_identity(c))}
        if expected - actual:
            raise AutomationError("После сверки пропала ожидаемая карточка алгоритма.")
        if actual - expected:
            raise WorkProblem("Обнаружена лишняя автокарточка алгоритма; импорт остановлен.")

    def _auto_texts(self, item):
        """Texts the original copies into an auto card (live 2026-11-17:
        «Функционал» of Square::Square held the method description)."""
        method = self.request.document.method or {}
        kind, cls, name = int(item["kind"]), item["class"], item["name"]
        name = cls if kind == 2 else ("~" + cls if kind == 3 else name)
        texts = [m.get("semantics", "") for c in method.get("classes", []) if c.get("name") == cls
                 for m in c.get("methods", []) if m.get("name") == name]
        if kind == 0:
            texts += [f.get("semantics", "") for f in method.get("main", {}).get("functions", []) if f.get("name") == name]
        return tuple(texts)

    @staticmethod
    def _observed_steps(table):
        groups = []
        for row in table:
            if len(row) == 6:
                if row[0].name.strip() != str(len(groups) + 1):
                    raise AutomationError("Нумерация шагов изменилась. Требуется повторная сверка.")
                groups.append([])
            if not groups:
                raise AutomationError("Не удалось определить начало шага.")
            cells = algorithm_cells(row)
            groups[-1].append(signature(*(cells[key].name for key in ("predicate", "actions", "comment"))))
        return [Step(tuple(group)) for group in groups]

    def _change_step_row(self, card, index, button):
        """One verified structural edit. Never click again on an unknown result."""
        before = algorithm_rows(card())
        groups = self._observed_steps(before)
        cell_texts = [tuple(n.name for n in r[-5:-1]) for r in before]

        def resolve(root, panel):
            observed = algorithm_rows(card())
            if self._observed_steps(observed) != groups or [
                    tuple(n.name for n in r[-5:-1]) for r in observed] != cell_texts:
                raise AutomationError("Строки изменились перед правкой. Сверьте алгоритм.")
            return only((n for n in observed[index][-1].walk() if n.kind == "Button" and n.name == button),
                        f"кнопка {button} строки {index + 1}")

        expected = list(zip((len(r) for r in before), (v[:2] + v[3:] for v in cell_texts)))
        if button == "＋":
            expected.insert(index + 1, (6, ("", "", "")))
        else:
            expected.pop(index)
        description = f"{button} строка алгоритма {index + 1}"
        self._progress(description)
        self._click(resolve)
        self.mutated = True

        def changed():
            observed = algorithm_rows(card())
            if len(observed) != len(expected):
                return False
            self._observed_steps(observed)
            return [(len(r), (r[-5].name, r[-4].name, r[-2].name)) for r in observed] == expected

        self._poll(changed, description)
        self.stats["rows"] += 1
        self._progress(description, True)

    def _align_steps(self, card, active):
        table = algorithm_rows(card())
        current = self._observed_steps(table)
        desired = desired_steps(active)
        if any(len(step.branches) > 2 for step in desired):
            raise AutomationError("Больше двух ветвей одного шага не поддерживается.")
        if not desired:
            # One mandatory placeholder must remain.
            if len(table) > 1 or any(n.name for n in algorithm_cells(table[0]).values()):
                self._clear_steps(card, "Пустой алгоритм")
            return
        if current == desired:
            return
        if len(current[-1].branches) == 1 and not any(n.name for n in algorithm_cells(table[-1]).values()):
            current.pop()  # automatic trailing placeholder is available for appends
        if not current:
            return
        slots = alignment(current, desired)
        keep = {i for i in slots if i is not None}
        # Delete backwards, last branch first, keeping all lower indices stable.
        end = sum(len(step.branches) for step in current)
        for i in range(len(current) - 1, -1, -1):
            start = end - len(current[i].branches)
            if i not in keep:
                for pos in range(end - 1, start - 1, -1):
                    self._change_step_row(card, pos, "❌")
            end = start

        # Use the last physical branch for ＋, otherwise Avrora inserts a
        # subrow of the preceding step. The normal fill loop handles appends.
        pos = 0
        remaining = len(keep)
        for slot, step in zip(slots, desired):
            if not remaining:
                break
            if slot is None:
                self._change_step_row(card, pos - 1, "＋")
                pos += 1
                continue
            remaining -= 1
            size = len(current[slot].branches)
            while size > len(step.branches):
                self._change_step_row(card, pos + size - 1, "❌")
                size -= 1
            pos += size

    def _clear_steps(self, card, title):
        """Only for an explicitly empty target. Keep the mandatory first row."""
        self._progress(f"{title} — удаляю шаги по пустому списку в JSON")
        while len(algorithm_rows(card())) > 1:
            before = len(algorithm_rows(card()))
            self._change_step_row(card, before - 1, "❌")
        for key in ("predicate", "actions", "next", "comment"):
            resolve = lambda root, panel, key=key: algorithm_cells(algorithm_rows(card())[0])[key]
            if self._current_text(resolve).strip():
                self._write(resolve, "", double=True)
        table = algorithm_rows(card())
        if len(table) != 1 or any(n.name for n in algorithm_cells(table[0]).values()):
            raise AutomationError("Не удалось подтвердить очистку таблицы алгоритма.")
        self._progress(f"{title}: таблица алгоритма очищена", True)

    def _step_cell(self, card, index, key, number, child):
        table = algorithm_rows(card())
        if getattr(self.request, "interactive", False):
            first = index - int(child)
            if (index >= len(table) or len(table[index]) != (5 if child else 6)
                    or len(table[first]) != 6 or table[first][0].name.strip() != str(number)):
                raise UIANotReady(f"Ожидается шаг {number} в строке {index + 1}.")
        return algorithm_cells(table[index])[key]

    def _fill_steps(self, card, rows):
        active = [r for r in rows if not is_placeholder(r, "row")]
        if self.fixing:
            self._align_steps(card, active)
            if not active:
                return
        for index, row in enumerate(active):
            step = f"шаг {row['no']}, строка {index + 1}"
            self.current_step = step
            child = index > 0 and active[index - 1]["no"] == row["no"]
            # algo2.js: only actions on the last row (new step) and a predicate
            # (second branch) create rows. After a row with empty actions, e.g.
            # a pure-jump branch, the next step needs «＋» on the last row,
            # which inserts a full row numbered no + 1 (live 2026-11-17).
            if index and len(algorithm_rows(card())) <= index:
                if active[index]["no"] == active[index - 1]["no"]:
                    raise AutomationError(f"Строка алгоритма {index + 1}: третья и следующие ветки одного шага "
                                          "не поддерживаются.")
                if self.fixing:
                    self._change_step_row(card, index - 1, "＋")
                else:
                    self._click(lambda root, panel, index=index: only(
                        (n for n in algorithm_rows(card())[index - 1][-1].walk() if n.kind == "Button" and n.name == "＋"),
                    "кнопка ＋ последней строки алгоритма"))
            self._poll(lambda: len(algorithm_rows(card())) > index, "автоматическая строка алгоритма")
            self._begin_text(row)
            # Predicate first creates its sibling branch; actions then creates
            # a new logical step only when this really is the final row.
            for key in ("predicate", "actions", "comment"):
                value = decode_text(row[key])
                if value or self.fixing:
                    label = {"predicate": "Предикат", "actions": "Действия", "comment": "Комментарии"}[key]
                    self.current_step = f"{step} · {label}"
                    self._fill_text(lambda root, panel, key=key, index=index:
                                    self._step_cell(card, index, key, row["no"], child), value, double=True,
                                    where=f" шага, строка {index + 1}, {key}")
                    if self.fixing and key == "predicate" and value:
                        def branch_created():
                            table = algorithm_rows(card())
                            return len(table) > index + 1 and len(table[index + 1]) == 5
                        self._poll(branch_created, f"вторая ветвь шага {row['no']}")
            self._finish_text()
        if self.fixing:
            table = algorithm_rows(card())
            if len(table) == len(active) + 1 and len(table[-1]) == 6 and not any(
                    n.name for n in algorithm_cells(table[-1]).values()):
                self._change_step_row(card, len(active), "❌")
            observed = self._observed_steps(algorithm_rows(card()))
            if [len(g.branches) for g in observed] != [len(g.branches) for g in desired_steps(active)]:
                raise AutomationError("Структура шагов не подтверждена перед записью переходов.")
        # Structural actions can shift transitions; write next only at the end.
        # The original fills next itself (e.g. "2" when actions create a row),
        # so a transition is owned by the import: equal is kept, else set.
        for index, row in enumerate(active):
            self._begin_text((row, "next"))
            self.current_step = f"переход шага {row['no']}, строка {index + 1}"
            child = index > 0 and active[index - 1]["no"] == row["no"]
            resolve = lambda root, panel, index=index: self._step_cell(card, index, "next", row["no"], child)
            if self._current_text(resolve) == row["next"]:
                self._progress(f"Переход строки {index + 1}: уже {row['next']}", True)
            else:
                self._write(resolve, row["next"], double=True)
            self._finish_text()
        observed = algorithm_rows(card())
        if len(observed) not in (len(active), len(active) + 1):
            raise AutomationError("Число физических строк алгоритма расходится с JSON.")
        logical_no = ""
        for index, row in enumerate(active):
            cells = algorithm_cells(observed[index])
            if len(observed[index]) == 6:
                logical_no = observed[index][0].name
            if str(row["no"]) != logical_no:
                raise AutomationError("Номера/группы шагов расходятся с JSON.")
            for key, cell in cells.items():
                expected = row[key] if key == "next" else decode_text(row[key])
                if cell.name != expected:
                    # Name/Value may flatten whitespace in Qt. An exact
                    # TextPattern selection is required; collapsed text alone
                    # never verifies C++ string literals or comments.
                    actual = self._read_selected(lambda root, panel, index=index, key=key:
                                                 algorithm_cells(algorithm_rows(card())[index])[key], double=True)
                    self.native.key("TAB")
                    self.focus = None
                    if actual != expected:
                        raise WorkProblem("Итоговая точная сверка алгоритма не совпала с JSON.")
        if len(observed) > len(active) and any(n.name for n in algorithm_cells(observed[-1]).values()):
            raise AutomationError("Завершающая строка алгоритма не пуста.")
        if len(observed) == len(active) + 1:
            # The original leaves an empty step after the last actions; it is
            # flagged as an error and blocks handing in. Delete it with ❌.
            self._click(lambda root, panel: only(
                (n for n in algorithm_rows(card())[-1][-1].walk() if n.kind == "Button" and n.name == "❌"),
                "кнопка ❌ завершающей пустой строки"))
            self._poll(lambda: len(algorithm_rows(card())) == len(active), "удаление завершающей пустой строки")
            self._progress("Завершающая пустая строка алгоритма удалена", True)

    def _file_nodes(self):
        panel = self._panel()
        left = only((n for n in panel.walk() if n.aid.endswith("element-editor_area_left")), "дерево исходников")
        files = {}
        for n in left.walk():
            if n.kind == "Text" and re.search(r"\.DS\d+-title\.QObject$", n.aid) and n.name not in ("Header Files", "Source Files"):
                if n.name in files:
                    raise AutomationError("Неоднозначные имена файлов в дереве.")
                files[n.name] = n
        return files

    def _open_file(self, name):
        self._click(lambda root, panel: self._file_nodes()[name])
        self._poll(lambda: self._source_surface(*self._snapshot()), "область вкладки исходника")

    def planned_source_deletions(self, files) -> list[str]:
        """List extra files in the open source pane without modifying the work."""
        names = {file.name for file in files}
        return sorted(set(self._file_nodes()) - names)

    def _delete_source_file(self, name):
        if not self.fixing or name not in self.source_deletions:
            raise AutomationError("Удаление файла допускается после проверки в режиме исправления.")
        before = set(self._file_nodes())
        if name not in before:
            raise AutomationError(f"Файл «{name}» исчез до удаления. Исправление остановлено.")

        confirmation = "Вы действительно хотите удалить этот файл? Это действие нельзя отменить."
        success = f"Файл {name} успешно удален"
        failure = f"Не удалось удалить файл {name}"

        def checked_files():
            files = self._file_nodes()
            if set(files) != before:
                raise AutomationError("Дерево исходников изменилось перед удалением. Исправление остановлено.")
            return files

        def delete_entries(root):
            return [n for n in root.walk() if n.visible and n.name == "Удалить"
                    and n.kind in ("Text", "MenuItem", "Button")]

        def delete_entry(root, panel):
            checked_files()
            labels = {n.name for n in root.walk() if n.visible}
            if not {"Копировать", "Переименовать"} <= labels:
                raise UIANotReady("контекстное меню исходного файла")
            return only(delete_entries(root), "контекстное действие «Удалить»")

        def messages():
            return {n.name for n in self._snapshot()[0].walk() if n.visible}

        self._poll(lambda: not ({success, failure} & messages()), f"закрытие предыдущего сообщения о файле «{name}»")
        if delete_entries(self._snapshot()[0]):
            raise AutomationError("Контекстное меню открыто до выбора исходного файла.")
        self._progress(f"Удаляю файл «{name}»")
        self._click(lambda root, panel: checked_files()[name], button="right")
        self._poll(lambda: delete_entry(*self._snapshot()), f"контекстное меню файла «{name}»")
        self.allowed_confirm = confirmation
        self.allowed_modal = "Подтверждение"
        try:
            self._click(delete_entry)
            self._confirm(confirmation)
        finally:
            self.allowed_confirm = None
            self.allowed_modal = None
            self._cached = None

        def removed():
            shown = messages()
            if failure in shown:
                raise AutomationError(f"Аврора не подтвердила удаление файла «{name}». Исправление остановлено.")
            return success in shown and set(self._file_nodes()) == before - {name}

        self._poll(removed, f"удаление только файла «{name}»")
        self.mutated = True
        self.notes.append(f"Удалён файл «{name}».")
        self._progress(f"Удаление файла «{name}» подтверждено", True)

    @staticmethod
    def _source_surface(root, panel):
        areas = [n for n in panel.walk() if n.aid.endswith("element-editor_area_right")]
        area = only(areas, "правая область редактора исходников")
        tabs = [n for n in area.walk() if n.aid.endswith("element-tabs_code")]
        surface = only(tabs, "область вкладки исходника") if tabs else area
        if not surface.visible or not surface.enabled:
            raise UIANotReady("Область вкладки исходника ещё не видима.")
        return surface

    @staticmethod
    def _editor(root, panel):
        # A textarea's own AutomationId need not repeat its parent's ID.
        # Scope by ancestry first; never fall back to chat/search editors.
        containers = [n for n in panel.walk() if n.aid.endswith("element-editor_area_right")]
        def usable(node):
            if node.kind != "Edit" or not node.enabled:
                return False
            if node.visible:
                return True
            try:
                return node.wrapper.has_keyboard_focus()
            except Exception:
                return False

        if containers:
            area = only(containers, "правая область редактора исходников")
            candidates = (n for n in area.walk() if usable(n))
        else:
            # Some Qt providers only expose the full path on descendants.
            candidates = (n for n in panel.walk() if
                          "element-editor_area_right" in n.aid and usable(n))
        return only(candidates, "редактор исходника")

    def _autoclose(self, desired=None):
        self._click(lambda root, panel: only((n for n in root.walk() if n.kind == "Text" and n.name == "Опции" and n.visible), "Опции"))
        resolve = lambda root, panel: labelled_container(root, "Автозакрытие скобок", lambda n: n.kind != "Text")
        node = resolve(*self._snapshot())
        current = self._toggle_state(node)
        if desired is not None and current != int(desired):
            self._checkbox(resolve, desired)
        self.focus = None
        self.native.key("ESC")
        return current

    def _new_file(self, file):
        before = set(self._file_nodes())
        expected = {file.name}
        if file.name.endswith((".h", ".hpp")):
            expected.add(file.name.rsplit(".", 1)[0] + ".cpp")
        # The folder is a fresh semantic tree node, not an absolute coordinate.
        self._click(lambda root, panel: only((n for n in panel.walk() if n.kind == "Text" and
                    n.name == file.folder_name and "element-editor_area_left" in n.aid), "раздел файлов"), button="right")
        self.allowed_modal = "Новый файл"
        self._click(lambda root, panel: only((n for n in root.walk() if n.kind == "Text" and
                    n.name == "Добавить новый файл" and n.visible), "Добавить новый файл"))
        dialog = lambda: labelled_container(self._snapshot()[0], "Новый файл", lambda n: any(c.kind == "Edit" for c in n.walk()))
        self._poll(lambda: any(n.name == "Новый файл" for n in self._snapshot()[0].walk()), "форма нового файла")
        self._write(lambda root, panel: only((n for n in dialog().walk() if n.kind == "Edit"), "имя нового файла"), file.name)
        self._click(lambda root, panel: only((n for n in dialog().walk() if n.kind == "Button" and n.name == "Добавить"), "Добавить файл"))
        def completed():
            root, _ = self._snapshot()
            after = set(self._file_nodes())
            if after - before - expected:
                raise AutomationError("Набор созданных файлов неожиданен; повтор создания запрещён.")
            dialog_open = any(n.visible and n.name == "Новый файл" for n in root.walk())
            return after == before | expected and not dialog_open

        self._poll(completed, "создание файлов «" + ", ".join(sorted(expected)) + "» и закрытие формы «Новый файл»")
        after = set(self._file_nodes())
        self.allowed_modal = None
        self.created_files.update(after - before)
        self._progress("Создание файлов подтверждено: " + ", ".join(sorted(after - before)), True)

    def fill_source(self, files):
        self._require_preflight()
        self._navigate("source")
        if getattr(self.request, "interactive", False):
            self._resume_preflight("source", self.request)
        # Automatic counterparts must all be explicit input targets: otherwise
        # importing a header would silently add an unrequested source file.
        names = {file.name for file in files}
        for file in files:
            if file.name.endswith((".h", ".hpp")) and file.name.rsplit(".", 1)[0] + ".cpp" not in names:
                raise WorkProblem("Header автоматически создаст cpp, отсутствующий в JSON.")
        if self.fixing and self.planned_source_deletions(files) != self.source_deletions:
            raise AutomationError("Список лишних файлов изменился после проверки. Исправление остановлено.")
        resume = getattr(self.request, "resume", False) or self.fixing
        for index, file in enumerate(source_creation_order(files)):
            self.current_card = file.name
            if file.name not in self._file_nodes():
                self._new_file(file)
            self._begin_text(file)
            expected_content = file.content.replace("\r\n", "\n")
            if file.name not in self.created_files and file.name != "main.cpp" and not resume:
                raise AutomationError("Перезапись ранее существующего файла запрещена.")
            self._open_file(file.name)
            before = self._read_selected(self._editor)
            if file.name in self.source_initial and before != self.source_initial[file.name]:
                raise AutomationError("Исходный файл изменился после проверки; добавление остановлено.")
            if resume and file.name not in self.created_files:
                state = resume_source_state(file.name, before, expected_content)
                if state == "done":
                    if file.name in self.pending_files:
                        self._save_editor(file.name)
                        self.pending_files.discard(file.name)
                        self.stats["files"] += 1
                    self._finish_text()
                    self._progress(f"Файл {file.name} уже набран полностью", True, index + 1, len(files))
                    continue
                if state == "partial" and self.fixing:
                    self._progress(f"Файл {file.name} отличается от JSON: будет очищен и набран заново")
                elif state == "partial":
                    raise AutomationError(f"Файл {file.name} содержит текст, которого нет в JSON. "
                                          "Помощник чужой код не стирает; очистите файл вручную "
                                          "или включите режим исправления.")
            self.pending_files.add(file.name)
            if before.strip():
                # The original's scaffold (#ifndef __X__H…, #include "X.h",
                # main.cpp template) differs from the JSON file: clear it so no
                # duplicate guards or includes remain (user request 2026-11-17).
                self._focus(self._editor)
                self.native.key("CTRL", "A")
                self.native.key("DELETE")
                self.focus = None
                if self._read_selected(self._editor).strip():
                    raise AutomationError(f"Файл {file.name} не очистился перед набором; ввод остановлен.")
                self._progress(f"Файл {file.name}: заготовка удалена перед набором", True)
            self._focus(self._editor)
            self.mutated = True
            self._type_source(expected_content, separate=False)
            actual = self._read_selected(self._editor, trim_end=True)
            if not source_append_matches("", expected_content, actual):
                raise WorkProblem("Набранный код не совпал с JSON; повтор запрещён.")
            self._save_editor(file.name)
            self.pending_files.discard(file.name)
            self.stats["files"] += 1
            self._finish_text()
            self._progress("Файл сохранён; внутренние пробелы сверены, хвост LF/CRLF недоступен", True, index + 1, len(files))
        if self.fixing:
            if set(self._file_nodes()) != names | set(self.source_deletions):
                raise AutomationError("Дерево исходников изменилось после записи. Исправление остановлено.")
            for name in self.source_deletions:
                self._delete_source_file(name)
            if set(self._file_nodes()) != names:
                raise WorkProblem("Итоговый набор исходников не совпадает с JSON.")
        self.current_card = ""
        self.source_checked = True
        if self.restore_autoclose is not None:
            self._autoclose(bool(self.restore_autoclose))
            self.restore_autoclose = None

    def _type_source(self, content, *, separate=True):
        self.native.key("CTRL", "END")
        self.native.source_text(("\n" if separate else "") + content)

    def _test_table(self):
        _, panel = self._snapshot()
        return only((n for n in panel.walk() if n.visible and n.kind == "Table" and
                     any(c.name == "СТАТУС" for c in n.walk())), "таблица тестирования")

    def fill_tests(self, tests):
        self._require_preflight()
        self._navigate("tests")
        existing = self._poll(lambda: (len(self._test_rows()),), "чтение существующих тестов")[0]
        self._progress(f"Распознано существующих тестов: {existing}; в JSON: {len(tests)}", True)
        if existing > len(tests) and not self.fixing:
            raise AutomationError(f"В работе {existing} тестов, в JSON {len(tests)}. Включите режим исправления.")
        total = max(existing, len(tests))
        for index in range(existing):
            self.current_card = f"Тест №{index + 1}"
            extra = index >= len(tests)
            test = TestCase("0", "0", "0") if extra else tests[index]
            self._begin_text(test)
            changed = self._edit_test(index, test, existing)
            self._finish_text()
            if extra:
                note = f"Тест №{index + 1} отсутствует в JSON. Вход, выход и комментарий установлены в «0». Тест остаётся в работе и может повлиять на результат."
                self.notes.append(note)
                self._progress(note, True, index + 1, total)
            else:
                action = "Тест исправлен" if changed else "Тест совпадает с JSON"
                self._progress(action, True, index + 1, total)
        for index in range(existing, len(tests)):
            self.current_card = f"Тест №{index + 1}"
            count = self._poll(lambda: (len(self._test_rows()),), "сверка числа тестов перед добавлением")[0]
            if count != index:
                raise AutomationError("Число тестов изменилось перед добавлением. Заполнение остановлено.")
            test = tests[index]
            self.allowed_modal = "Создать тест"
            self._click(lambda root, panel: only((n for n in root.walk() if n.kind == "Text" and n.name == "Добавить тест" and n.visible), "Добавить тест"))
            self._poll(lambda: self._test_dialog(*self._snapshot()), "форма нового теста")
            self._begin_text(test)
            self._write_test_fields(test, (True, True, True))
            self._finish_test_dialog("Добавить", index + 1)
            self._finish_text()
            self._progress("Тест добавлен", True, index + 1, total)
        self.current_card = ""

    def _test_rows(self):
        table = self._test_table()
        rows = []

        def displayed_number(row):
            # Saved HTML rows can have no DS automation ID. Match their
            # native columns (#, status, comment) instead of a generated ID.
            cells = [child for child in row.children if child.kind == "DataItem"]
            if len(cells) == 3 and re.fullmatch(r"[1-9]\d*", cells[0].name.strip()):
                return int(cells[0].name.strip()) - 1
            if row.kind in ("DataItem", "ListItem"):
                match = _TEST_STATUS.match(row.name)
                if match:
                    return int(match[1]) - 1
            return None

        def visit(parent):
            position = 0
            while position < len(parent.children):
                child = parent.children[position]
                position += 1
                if child.kind == "Table":
                    # Expanded stdin/stdout is a separate nested table.
                    continue
                match = _TEST_ROW.search(child.aid)
                if match:
                    rows.append((int(match[1]), child))
                else:
                    number = displayed_number(child)
                    if number is not None:
                        rows.append((number, child))
                    else:
                        cells = parent.children[position - 1:position + 2]
                        if len(cells) == 3 and all(cell.kind == "DataItem" for cell in cells) and re.fullmatch(r"[1-9]\d*", child.name.strip()):
                            rows.append((int(child.name.strip()) - 1, child))
                            position += 2
                        else:
                            visit(child)

        visit(table)
        numbers = [number for number, _ in rows]
        if numbers != list(range(len(rows))):
            raise AutomationError("Не удалось прочитать полный последовательный список тестов. Добавление остановлено.")
        if not rows:
            if not any(n.visible and n.name.strip() == "Нет данных для вывода" for n in table.walk()):
                kinds = Counter(n.kind for n in table.walk())
                shape = ", ".join(f"{kind}: {count}" for kind, count in sorted(kinds.items()))
                raise UIANotReady(f"Строки таблицы тестов не распознаны. Пустота не подтверждена. Структура UIA ({shape}).")
        return [row for _, row in rows]

    def _test_row(self, index):
        rows = self._test_rows()
        if index >= len(rows):
            raise UIANotReady(f"тест №{index + 1}")
        return rows[index]

    def _test_markers(self, index):
        def detail_fields():
            record = self._test_row(index)
            siblings = record.parent.children
            following = siblings[siblings.index(record) + 1:]
            other_rows = {id(row) for row in self._test_rows()}
            detail = None
            for sibling in following:
                if id(sibling) in other_rows:
                    break
                if any(n.kind == "Table" for n in sibling.walk()):
                    detail = sibling
                    break
            if detail is None:
                return None
            nested = [n for n in detail.walk() if n.kind == "Table"]
            if len(nested) != 1 or len(nested[0].children) < 2:
                raise AutomationError(f"Не распознаны данные раскрытого теста №{index + 1}.")
            cells = [n for n in nested[0].children[-1].children if n.kind == "DataItem"]
            if len(cells) != 2:
                raise AutomationError(f"Не распознаны вход и выход теста №{index + 1}.")
            return tuple(re.sub(r"[ \r\n]", "", cell.name) for cell in cells)

        markers = detail_fields()
        if markers is None:
            self._click(lambda root, panel: self._test_row(index))
            markers = self._poll(detail_fields, f"данные раскрытого теста №{index + 1}")
        return markers

    def _test_io_changes(self, index, test):
        expected = (text.replace("\r\n", "\n").replace(" ", "˽").replace("\n", "↵")
                    for text in (test.input, test.output))
        return tuple(shown != value for shown, value in zip(self._test_markers(index), expected))

    def _test_dialog(self, root, panel):
        title = self.allowed_modal
        label = only((n for n in root.walk() if n.visible and n.kind == "Text" and n.name == title), title)
        dialog = label.parent
        while dialog is not None and dialog is not root:
            if any(n.visible and n.kind == "Edit" for n in dialog.walk()):
                return dialog
            dialog = dialog.parent
        raise UIANotReady(f"форма «{title}»")

    def _test_field(self, root, panel, position):
        fields = [n for n in self._test_dialog(root, panel).walk() if n.visible and n.kind == "Edit"]
        if len(fields) != 3:
            raise AutomationError("В форме теста ожидались три редактора.")
        return fields[position]

    def _open_test_edit(self, index):
        def edit_items(root):
            return [n for n in root.walk() if n.visible and n.name == "Изменить"
                    and n.kind in ("Text", "MenuItem", "Button")]

        def edit_item(root, panel):
            return only(edit_items(root), "контекстное действие «Изменить»")

        if edit_items(self._snapshot()[0]):
            raise AutomationError("Контекстное меню открыто до выбора строки теста.")
        self.allowed_modal = "Редактировать тест"
        self._click(lambda root, panel: self._test_row(index), button="right")
        self._poll(lambda: edit_item(*self._snapshot()), "контекстное меню теста")
        self._click(edit_item)
        self._poll(lambda: self._test_dialog(*self._snapshot()), "форма редактирования теста")

    def _read_test_comment(self):
        return self._read_selected(lambda root, panel: self._test_field(root, panel, 2))

    def _write_test_fields(self, test, changed):
        # UIA can omit a terminal LF in textarea selection. The saved input
        # and output are also checked against their visible whitespace markers.
        for position, value in enumerate((test.input, test.output, test.comment or "")):
            if not changed[position]:
                continue
            self._focus(lambda root, panel: self._test_field(root, panel, position))
            self.native.key("CTRL", "A")
            self.native.key("DELETE")
            self.native.text(value)
            self.native.key("CTRL", "A")
            self._guard()
            observed = self.desktop.selected_text(self.focus).replace("\r\n", "\n")
            if observed.rstrip("\n") != value.replace("\r\n", "\n").rstrip("\n"):
                raise AutomationError("Текст теста не совпал перед сохранением формы.")
            self.native.key("TAB")
            self.focus = None
            self.stats["fields"] += 1

    def _finish_test_dialog(self, action, count):
        title = self.allowed_modal
        if action == "Закрыть":
            self._click(self._test_close_button)
        else:
            self._click(lambda root, panel: only((n for n in self._test_dialog(root, panel).walk()
                                                 if n.visible and n.kind == "Button" and n.name == action), f"«{action}» в форме теста"))
        if action != "Закрыть":
            self.mutated = True
        self._poll(lambda: not any(n.visible and n.name == title for n in self._snapshot()[0].walk())
                   and len(self._test_rows()) == count, "закрытие формы и число строк тестов")
        self.allowed_modal = None

    def _test_close_button(self, root, panel):
        dialog = self._test_dialog(root, panel)
        title = only((n for n in dialog.walk() if n.visible and n.kind == "Text"
                      and n.name == self.allowed_modal), "заголовок формы теста")
        header = title.parent
        while header is not None and header is not dialog:
            if any(n.kind == "Edit" for n in header.walk()):
                break
            # tests.js puts one window-button-close in the title row.
            # DSUI renders it as <img>; Qt can omit its tooltip from Name.
            images = [n for n in header.walk() if n.visible and n.enabled and n.kind == "Image"]
            if images:
                return only(images, "крестик в заголовке формы теста")
            header = header.parent
        return only((n for n in dialog.walk() if n.visible and n.enabled
                     and n.kind in ("Button", "Image", "Text", "Custom")
                     and n.name.strip().casefold() in ("закрыть", "close")), "кнопка закрытия формы теста")

    def _edit_test(self, index, test, count):
        io_changes = self._test_io_changes(index, test)
        self._open_test_edit(index)
        expected = (test.comment or "").replace("\r\n", "\n")
        actual = self._read_test_comment()
        changed = (*io_changes, actual != expected)
        if not any(changed) or not self.fixing:
            self._finish_test_dialog("Закрыть", count)
            if any(changed):
                raise AutomationError(f"Тест №{index + 1} отличается от JSON. Включите режим исправления.")
            return False
        self._write_test_fields(test, changed)
        self._finish_test_dialog("Сохранить", count)
        return True

    def _save_editor(self, filename=None):
        def saved():
            for n in self._snapshot()[0].walk():
                if not n.visible:
                    continue
                if n.name.casefold().startswith(("не удалось сохранить", "ошибка сохранения")):
                    raise AutomationError("Ошибка сохранения исходника. Проверьте соединение и открытый файл.")
                if filename and n.name == f"Файл {filename} успешно сохранен":
                    return True
                if not filename and n.name.startswith("Файл ") and "успешно сохранен" in n.name:
                    return True
            return False

        if getattr(self.request, "interactive", False):
            self._poll(lambda: not saved(), "закрытие предыдущего уведомления о сохранении")
        self.native.key("CTRL", "S")
        self.focus = None
        self._poll(saved, "сохранение файла")

    def save_open_work(self):
        """Never close while saving is uncertain. Ctrl+S is editor-specific."""
        self.focus = None
        self._invalidate()
        root, panel = self._snapshot()

        def dirty(root):
            return any(n.visible and n.name.startswith(UNSAVED_NOTICE) for n in root.walk())

        def checked_root():
            root = self._snapshot()[0]
            if any(n.visible and n.kind == "Text" and re.search(
                    r"^(?:не удалось сохранить|ошибка (?:при )?сохранени[ия]|изменения не сохранены)",
                    n.name, re.I) for n in root.walk()):
                raise AutomationError("Аврора сообщила об ошибке сохранения. Работа остаётся открытой.")
            return root

        checked_root()
        if section_ready(panel, "source"):
            if not self.source_checked:
                try:
                    self._editor(root, panel)
                except UIANotReady:
                    if dirty(root):
                        raise AutomationError("Не удалось проверить открытый исходник. Сохраните его вручную.")
                else:
                    self._focus(self._editor)
                    self._save_editor()
            self._navigate("method")
        self.section = "save"
        self.focus = None
        if dirty(checked_root()):
            self.native.key("CTRL", "S")
            self._wait(max(0.35, self.request.timings.action_pause))
            self._poll(lambda: not dirty(checked_root()), "сохранение работы по Ctrl+S")
            self._wait(.35)
            if dirty(checked_root()):
                raise AutomationError("Аврора снова показывает несохранённые изменения.")
            self._progress("Работа сохранена, отметка несохранённых изменений исчезла", True)
        else:
            self._progress("Несохранённых изменений в работе нет", True)

    def save(self):
        self._require_preflight()
        # Leave code editor first: Ctrl+S there only saves that particular file.
        self._navigate("algorithm" if "algorithm" in self.request.sections else "method")
        self.focus = None
        # task-module.js: Ctrl+S calls taskSave() without a message and only
        # hides «Имеются несохраненные изменения.»; a click on that notice
        # saves and shows «Сохранено». Either way the notice must be gone.
        def notices(root):
            return [n for n in root.walk() if n.visible and n.name.startswith(UNSAVED_NOTICE)]
        if notices(self._snapshot()[0]):
            self._click(lambda root, panel: only(notices(root), "надпись о несохранённых изменениях"))
            self._poll(lambda: not notices(self._snapshot()[0]), "сохранение по надписи")
            self._progress("Работа сохранена: надпись о несохранённых изменениях исчезла", True)
        elif self.fixing:
            self._progress("Несохранённых изменений в работе нет", True)
        else:
            self.native.key("CTRL", "S")
            self._wait(max(self.request.timings.action_pause, 1.0))
            self._poll(lambda: not notices(self._snapshot()[0]), "отсутствие несохранённых изменений")
            self._progress("Работа сохранена: несохранённых изменений нет", True)

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            if self.restore_autoclose is not None:
                # Stop/context loss must never cause blind cleanup keystrokes.
                if self.control.stopped:
                    raise AutomationError("После Stop автозакрытие не восстановлено автоматически; восстановите настройку вручную.")
                self.focus = None
                self._guard()
                self._autoclose(bool(self.restore_autoclose))
                self.restore_autoclose = None
        finally:
            self.desktop.close()


def create_windows_backend(request, control, emit):
    return WindowsBackend(request, control, emit)
