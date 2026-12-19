"""Pure identity reconciliation for the original client's automatic cards.

This module never edits cards or uses parameters to guess overload identities.
It models algo2.js:1127–1174 after the original onChanged normalization.
"""

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .model import Diagnostic, is_placeholder


Identity = tuple[int, str, str]


@dataclass(frozen=True)
class Reconciliation:
    matches: tuple[tuple[int, int], ...]
    missing: tuple[Identity, ...]
    unexpected: tuple[int, ...]
    ambiguous: tuple[Identity, ...]
    errors: tuple[Diagnostic, ...]
    order_matches: bool

    @property
    def ready(self) -> bool:
        return not (self.missing or self.unexpected or self.ambiguous or self.errors) and self.order_matches


def _identity(card: Mapping[str, Any]) -> Identity:
    kind = card.get("kind")
    if type(kind) is int and kind in range(4):
        pass
    elif isinstance(kind, str) and kind in {"0", "1", "2", "3"}:
        kind = int(kind)
    else:
        raise ValueError("kind must be 0/1/2/3; bool is not an identity")
    cls, name = card.get("class"), card.get("name")
    if not isinstance(cls, str) or not isinstance(name, str) or not name:
        raise ValueError("class and nonempty name must be strings")
    if cls != cls.strip() or name != name.strip():
        raise ValueError("identity contains whitespace changed by the original onChanged")
    if kind == 0:
        if cls:
            raise ValueError("function class is hidden and must be empty")
    else:
        if not cls:
            raise ValueError("member identity requires a class")
        if kind == 1 and name in (cls, "~" + cls):
            raise ValueError("method name would change kind automatically")
        if kind in (2, 3) and name != (cls if kind == 2 else "~" + cls):
            raise ValueError("constructor/destructor name disagrees with class")
    return kind, cls, name


def reconcile_algorithm_cards(
    desired: Iterable[Mapping[str, Any]], observed: Iterable[Mapping[str, Any]],
) -> Reconciliation:
    """Match unique identities, retaining physical source and observed indices.

    Missing/unexpected/duplicate identities block readiness. Even complete unique
    matches do not imply the source order: that is checked independently. Empty
    templates recognized by model.is_placeholder are excluded from both sides.
    """
    errors: list[Diagnostic] = []

    def index(cards: Iterable[Mapping[str, Any]], side: str) -> dict[Identity, list[int]]:
        result: dict[Identity, list[int]] = defaultdict(list)
        for i, card in enumerate(cards):
            if is_placeholder(card, "algorithm"):
                continue
            try:
                if not isinstance(card, Mapping):
                    raise ValueError("algorithm card must be an object")
                identity = _identity(card)
            except ValueError as exc:
                errors.append(Diagnostic(f"{side}[{i}]", "card_identity", str(exc)))
                continue
            result[identity].append(i)
        return dict(result)

    source = index(desired, "desired")
    actual = index(observed, "observed")
    identities = tuple(dict.fromkeys((*source, *actual)))
    ambiguous = tuple(key for key in identities if len(source.get(key, ())) > 1 or len(actual.get(key, ())) > 1)
    for key in ambiguous:
        errors.append(Diagnostic("cards", "ambiguous_identity", f"Duplicate/overload identity {key!r}; parameters are not a matching key."))
    matches = tuple(sorted((indices[0], actual[key][0]) for key, indices in source.items()
                           if key in actual and key not in ambiguous))
    missing = tuple(key for key in source if key not in actual)
    unexpected = tuple(sorted(i for key, indices in actual.items() if key not in source for i in indices))
    # A partial match is insufficient evidence about the final card order.
    order_matches = not (errors or missing or unexpected or ambiguous) and tuple(j for _, j in matches) == tuple(sorted(j for _, j in matches))
    return Reconciliation(matches, missing, unexpected, ambiguous, tuple(errors), order_matches)


def predict_auto_cards(
    method: Mapping[str, Any], observed: Iterable[Mapping[str, Any]] = (),
) -> tuple[Identity, ...]:
    """Predict missing automatic identities in class/method order.

    Input is the validated method after its normal onChanged commit. Method
    names are trimmed by show; class names are compared verbatim there, so a
    non-normalized class is rejected rather than silently repaired. Passing
    existing observed cards models a repeated show without duplicate creation.
    Duplicates/overloads raise ValueError because import cannot distinguish them.
    """
    predicted: list[Identity] = []
    class_names: set[str] = set()
    for cls in method["classes"]:
        if is_placeholder(cls, "classes"):
            continue
        name = cls["name"]
        if not isinstance(name, str) or not name or name != name.strip():
            raise ValueError("class name must be nonempty and already committed without surrounding whitespace")
        if name in class_names:
            raise ValueError("duplicate class name")
        class_names.add(name)
        method_names: set[str] = set()
        for row in cls["methods"]:
            row_name = row["name"]
            if not isinstance(row_name, str):
                raise ValueError("method name must be a string")
            row_name = row_name.strip()
            if not row_name:
                continue
            if row_name in method_names:
                raise ValueError("duplicate/overloaded method name")
            method_names.add(row_name)
            kind = 2 if row_name == name else 3 if row_name == "~" + name else 1
            predicted.append((kind, name, row_name))
    cards = tuple({"kind": kind, "class": cls, "name": name} for kind, cls, name in predicted)
    reconciliation = reconcile_algorithm_cards(cards, observed)
    if reconciliation.errors:
        raise ValueError("; ".join(error.message for error in reconciliation.errors))
    # Existing unrelated cards are retained by show; they do not stop generation.
    return reconciliation.missing
