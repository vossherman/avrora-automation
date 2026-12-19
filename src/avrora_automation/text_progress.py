"""Count the text of selected JSON records, independent of UI navigation."""

from time import monotonic

from .model import decode_text, is_placeholder


def record_sizes(doc, sections):
    def grid(rows):
        for row in rows:
            yield row, sum(len(row.get(k, "")) for k in ("name", "type", "semantics", "desc"))

    if "method" in sections:
        for rows in doc.method.get("main", {}).values():
            if isinstance(rows, list):
                yield from grid(rows)
        for cls in doc.method.get("classes", []):
            yield cls, len(cls["name"]) + len(cls["desc"])
            for key in ("bases", "fields", "methods"):
                yield from grid(cls[key])
    if "algorithm" in sections:
        for card in doc.algorithms:
            if is_placeholder(card, "algorithm"):
                continue
            yield card, sum(len(card[k]) for k in ("name", "class", "access", "params", "ret", "func"))
            for row in card["algo"]:
                yield row, sum(len(decode_text(row[k])) for k in ("predicate", "actions", "comment"))
                yield (row, "next"), len(row["next"])
    if "source" in sections:
        for file in doc.files or ():
            yield file, len(file.content.replace("\r\n", "\n"))
    if "tests" in sections:
        for test in doc.tests or ():
            yield test, len(test.input) + len(test.output) + len(test.comment or "")


def estimate_minutes(characters, checks=0, rate=10):
    """Use a range because UIA reads and editor response times vary."""
    if characters <= 0 and checks <= 0:
        return ""
    typing = characters / rate
    low = max(1, round((typing * 1.5 + checks * .75) / 60))
    high = max(1, round((typing * 2 + checks * 1.5) / 60))
    return f"≈ {low}–{high} мин" if low != high else f"≈ {high} мин"


def record_key(record):
    # The validated document stays alive across retries. Repeated equal rows
    # are distinct objects, including both branches of a single step.
    if isinstance(record, tuple):
        return id(record[0]), record[1]
    return id(record), ""


class TextProgress:
    def __init__(self, request, report):
        self.sizes = {record_key(record): size for record, size in record_sizes(request.document, request.sections) if size}
        self.total = max(1, sum(self.sizes.values()))
        self.report = report
        self.done = 0
        self.pending = self.typed = 0
        self.last = 0
        self.next_update = 0
        self.costs = {key: (size, 0) for key, size in self.sizes.items()}
        self.rate = 10.0
        self.intervals = self.elapsed = 0
        self.previous_tap = None

    def remaining(self):
        chars = sum(c for c, _ in self.costs.values())
        seconds = sum(s for _, s in self.costs.values())
        if self.typed and self.key in self.costs:
            predicted, _ = self.costs[self.key]
            # If Avrora was edited manually, the first real keystroke
            # supersedes a prediction that the record already matched.
            chars += max(0, (predicted or self.pending) - self.typed) - predicted
        return chars, seconds

    def begin(self, record):
        self.key = record_key(record)
        self.pending = self.sizes.get(self.key, 0)
        self.typed = 0
        self.previous_tap = None

    def character(self):
        if self.typed < self.pending:
            self.typed += 1
            now = monotonic()
            if self.previous_tap is not None:
                interval = now - self.previous_tap
                if .025 <= interval <= .5:
                    self.intervals += 1
                    self.elapsed += interval
                    if self.intervals >= 16:
                        measured = min(16, max(3, self.intervals / self.elapsed))
                        self.rate = .75 * self.rate + .25 * measured
                        self.intervals = self.elapsed = 0
            self.previous_tap = now
            if now >= self.next_update:
                self.publish()
                self.next_update = now + 0.2

    def finish(self):
        # A record already equal in Avrora counts once, just like a write.
        self.costs.pop(self.key, None)
        self.done += self.sizes.pop(self.key, 0)
        self.pending = self.typed = 0
        self.publish()

    def publish(self):
        amount = self.done + self.typed
        if amount > self.last:
            self.last = amount
            self.report(amount)
