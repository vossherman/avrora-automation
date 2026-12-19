"""Plan changes to groups of algorithm rows, independently of UIA."""

from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import groupby

from .model import decode_text


@dataclass(frozen=True)
class Step:
    # Each tuple is one physical branch. Numbers and transitions are maintained
    # by the editor and can change on every structural operation.
    branches: tuple[tuple[str, str, str], ...]


def signature(predicate, actions, comment):
    return tuple(" ".join(text.split()) for text in (predicate, actions, comment))


def desired_steps(rows):
    return [Step(tuple(signature(*(decode_text(row[key]) for key in ("predicate", "actions", "comment")))
                       for row in group)) for _, group in groupby(rows, key=lambda row: row["no"])]


def alignment(current, desired):
    """For each target step, identify a reusable original index or a new slot.

    Keep exact runs including repetitions. For a changed interval, reuse its
    existing rows positionally so an edited cell costs one write, not two clicks.
    """
    # Anchor both ends first. With repeated actions a longest common run
    # alone can otherwise move an unchanged prefix through the insertion.
    first = 0
    while first < min(len(current), len(desired)) and current[first] == desired[first]:
        first += 1
    old_end, new_end = len(current), len(desired)
    while min(old_end, new_end) > first and current[old_end-1] == desired[new_end-1]:
        old_end -= 1
        new_end -= 1
    slots = list(range(first))
    matcher = SequenceMatcher(None, current[first:old_end], desired[first:new_end], autojunk=False)
    for _, start, end, left, right in matcher.get_opcodes():
        reuse = min(end - start, right - left)
        slots.extend(range(first + start, first + start + reuse))
        slots.extend([None] * (right - left - reuse))
    slots.extend(range(old_end, len(current)))
    if slots and current and slots[0] is None:
        # The editor only inserts *after* a row. Repurpose the first slot and
        # recreate at most one displaced step, retaining the rest of the run.
        if 0 in slots:
            slots[slots.index(0)] = None
        slots[0] = 0
    return slots
