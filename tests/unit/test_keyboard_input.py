from dataclasses import replace
from threading import Event

import pytest

import avrora_automation.keyboard_input as keyboard_input
from avrora_automation.keyboard_input import (
    EditState, InputOutcomeUnknown, InputStopped, fill_empty_edit, literal_key,
)


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    monkeypatch.setattr(keyboard_input, "sleep", lambda _: None)


class Port:
    def __init__(self):
        self.state = EditState("work", "object.name", (42,), "", True)
        self.sent = []
        self.blurs = 0
        self.after_key = None

    def read(self):
        return self.state

    def send_literal(self, character):
        self.sent.append(character)
        self.state = replace(self.state, text=self.state.text + character)
        if self.after_key:
            self.after_key(self)

    def blur(self):
        self.blurs += 1


def test_unicode_and_key_syntax_remain_literal_characters():
    port = Port()
    text = 'ввод <A> & "Q" + ^ % ~ {ENTER} (x) /'
    result = fill_empty_edit(port, port.state, text)
    assert port.sent == list(text)
    assert result.text == text and result.safe is False
    assert port.blurs == 1
    assert literal_key("{") == "{{}"
    assert literal_key("}") == "{}}"
    assert literal_key("^") == "{^}"


@pytest.mark.parametrize("text", ["a\nb", "\t", "\r", "\x00", "\x7f", "\ud800"])
def test_complete_text_is_rejected_before_any_key(text):
    port = Port()
    with pytest.raises(ValueError):
        fill_empty_edit(port, port.state, text)
    assert not port.sent and not port.blurs


def test_timeout_after_sending_one_key_never_retries_it():
    port = Port()
    port.after_key = lambda p: setattr(p, "state", replace(p.state, text=""))
    with pytest.raises(InputOutcomeUnknown):
        fill_empty_edit(port, port.state, "abc", timeout=0.001, poll_interval=0)
    assert port.sent == ["a"] and not port.blurs


def test_partial_outcome_after_exception_is_not_replayed():
    port = Port()
    def fail(_):
        raise TimeoutError
    port.after_key = fail
    with pytest.raises(InputOutcomeUnknown):
        fill_empty_edit(port, port.state, "abc")
    assert port.state.text == "a" and port.sent == ["a"]


@pytest.mark.parametrize("change", [{"target": "other"}, {"field": "chat"},
                                   {"runtime_id": (43,)}, {"safe": False}, {"text": "manual"}])
def test_context_or_manual_edit_stops_after_first_key(change):
    port = Port()
    port.after_key = lambda p: setattr(p, "state", replace(p.state, **change))
    with pytest.raises(InputStopped):
        fill_empty_edit(port, port.state, "abc")
    assert port.sent == ["a"] and not port.blurs


def test_cancellation_prevents_following_key_and_blur():
    port = Port()
    cancel = Event()
    port.after_key = lambda _: cancel.set()
    with pytest.raises(InputStopped):
        fill_empty_edit(port, port.state, "abc", cancel=cancel)
    assert port.sent == ["a"] and not port.blurs


def test_immediate_readback_still_pauses_after_every_key_before_next_key_or_blur(monkeypatch):
    port = Port()
    events = []
    port.after_key = lambda p: events.append(("key", p.sent[-1]))
    monkeypatch.setattr(keyboard_input, "sleep", lambda seconds: events.append(("pause", seconds)))
    monkeypatch.setattr(port, "blur", lambda: events.append(("blur", None)))
    fill_empty_edit(port, port.state, "ab")
    assert events == [("key", "a"), ("pause", 0.11),
                      ("key", "b"), ("pause", 0.11), ("blur", None)]


def test_cancellation_during_character_pause_stops_without_next_key_or_blur():
    class CancelDuringPause(Event):
        def wait(self, timeout=None):
            assert timeout == 0.11
            self.set()
            return True

    port = Port()
    with pytest.raises(InputStopped):
        fill_empty_edit(port, port.state, "abc", cancel=CancelDuringPause())
    assert port.sent == ["a"] and not port.blurs
