"""Keyboard transport: real layout keys with human pacing, no desktop access."""
import ctypes
import random
import statistics
from types import SimpleNamespace

import pytest

from avrora_automation import native_input
from avrora_automation.runtime import AutomationError, RunStopped, Timings

EN, RU = 0x04090409, 0x04190419
SHIFT, CTRL, ALT = 0x10, 0x11, 0x12

# VkKeyScanEx-like tables: char -> (shift_state << 8) | vk
KEYS = {
    EN: {**{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz"},
         **{c: 0x100 | ord(c) for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"},
         **{c: ord(c) for c in "0123456789"},
         " ": 0x20, ";": 0xBA, "{": 0x1DB, "}": 0x1DD, "(": 0x139, ")": 0x130, '"': 0x1DE, ".": 0xBE},
    RU: {"ф": 0x41, "Ф": 0x141, "ы": 0x53, "в": 0x44, " ": 0x20, "№": 0x133, ".": 0xBF},
}
SCANS = {SHIFT: 0x2A, CTRL: 0x1D, ALT: 0x38, 0x24: 0x47, 0x23: 0x4F, 0x2E: 0x53, 0x0D: 0x1C, 0x09: 0x0F}


class Function:
    def __init__(self, implementation=lambda *args: 1):
        self.implementation = implementation

    def __call__(self, *args):
        return self.implementation(*args)


class DLL:
    def __init__(self):
        self.functions = {}

    def __getattr__(self, name):
        return self.functions.setdefault(name, Function())


@pytest.fixture
def keyboard(monkeypatch):
    user32, kernel32 = DLL(), DLL()
    state = SimpleNamespace(layout=EN, events=[], sleeps=[], waits=[], down=set(), posted=[],
                            user_keys=set(), hotkey=("ALT", "SHIFT"), hotkey_works=True,
                            caps_lock=False, foreground=123, on_key=lambda vk, up: None)

    def send(count, array, size):
        for event in array:
            vk, scan, flags = event.ki.wVk, event.ki.wScan, event.ki.dwFlags
            state.events.append((vk, scan, flags))
            if flags & 2:
                # Windows switches on release of Alt+Shift when both were down.
                if state.hotkey_works and vk == SHIFT and ALT in state.down:
                    state.layout = RU if state.layout == EN else EN
                state.down.discard(vk)
            else:
                state.down.add(vk)
            state.on_key(vk, bool(flags & 2))
        return count

    def layout_list(count, buffer):
        if not buffer:
            return 2
        buffer[0], buffer[1] = EN, RU
        return 2

    def post(hwnd, message, wparam, lparam):
        state.posted.append((message, lparam))
        state.layout = lparam
        return 1

    user32.SendInput.implementation = send
    user32.GetForegroundWindow.implementation = lambda: state.foreground
    user32.GetWindowThreadProcessId.implementation = lambda handle, pid: 9
    user32.GetKeyboardLayout.implementation = lambda thread: state.layout
    user32.GetKeyboardLayoutList.implementation = layout_list
    user32.VkKeyScanExW.implementation = lambda char, layout: KEYS[layout].get(char, -1)
    user32.MapVirtualKeyExW.implementation = lambda code, kind, layout: SCANS.get(code, code & 0x7F) if kind == 0 else 0
    user32.GetAsyncKeyState.implementation = lambda key: 0x8000 if key in state.user_keys or key in state.down else 0
    user32.GetKeyState.implementation = lambda key: int(state.caps_lock) if key == 0x14 else 0
    user32.PostMessageW.implementation = post
    monkeypatch.setattr(native_input, "os", SimpleNamespace(name="nt"))
    state.now = 1000.0
    def sleep(seconds):
        state.sleeps.append(seconds)
        state.now += seconds
    def wait(seconds):
        state.waits.append(seconds)
        state.now += seconds
    monkeypatch.setattr(native_input, "sleep", sleep)
    monkeypatch.setattr(native_input, "monotonic", lambda: state.now)
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: user32 if name == "user32" else kernel32,
                        raising=False)
    control = SimpleNamespace(paused=False, stopped=False, checkpoint=lambda: None,
                              wait=wait)
    transport = native_input.NativeInput(control, Timings(), lambda: None, rng=random.Random(3))
    transport._toggle_hotkey = lambda: state.hotkey
    return transport, state


def downs(state):
    return [vk for vk, _, flags in state.events if not flags & 2]


def test_text_uses_real_virtual_keys_and_scan_codes_never_unicode_packets(keyboard):
    transport, state = keyboard
    transport.text("ab;")
    assert downs(state) == [0x41, 0x42, 0xBA]
    assert all(not flags & 4 for _, _, flags in state.events)  # no KEYEVENTF_UNICODE
    assert all(scan for _, scan, _ in state.events)
    assert [flags & 2 for _, _, flags in state.events] == [0, 2] * 3
    assert state.down == set()


def test_text_plan_resolves_repeated_characters_without_input(keyboard):
    transport, state = keyboard
    plan = transport.plan("aaaaa")
    assert [(action.stroke.layout, action.stroke.vk) for action in plan] == [(EN, 0x41)] * 5
    assert not state.events


def test_each_key_is_held_for_a_human_duration(keyboard):
    transport, state = keyboard
    transport.text("abcdef")
    holds = state.sleeps  # no modifiers: every sleep is a key hold
    assert len(holds) == 6
    assert all(0.035 <= hold <= 0.11 for hold in holds)
    assert len(set(holds)) > 1


def test_gaps_between_keys_are_irregular(keyboard):
    transport, state = keyboard
    transport.text("abcdefghi")
    gaps = state.waits[:-1]
    assert len(gaps) == 8
    assert min(gaps) >= 0.02
    assert statistics.pstdev(gaps) > 0.005
    assert 0.02 < statistics.mean(gaps) < 0.045


def test_editor_shortcuts_use_the_helper_service_delays(keyboard):
    transport, state = keyboard
    transport.key("HOME")
    assert len(state.sleeps) == 1
    assert 0.025 <= state.sleeps[0] <= 0.045
    assert len(state.waits) == 1
    assert 0.015 <= state.waits[0] <= 0.04


def test_shift_wraps_capitals_without_leaking_into_lowercase(keyboard):
    transport, state = keyboard
    observed = []

    def on_key(vk, up):
        if not up and vk != SHIFT:
            observed.append((vk, SHIFT in state.down))

    state.on_key = on_key
    transport.text("aBCd")
    assert observed == [(0x41, False), (0x42, True), (0x43, True), (0x44, False)]
    assert state.down == set()


def test_cyrillic_switches_layout_with_the_users_hotkey(keyboard):
    transport, state = keyboard
    transport.text("a ф")
    keys = downs(state)
    assert keys[:2] == [0x41, 0x20]
    assert keys[2:4] == [ALT, SHIFT]          # human layout switch
    assert keys[-1] == 0x41                   # 'ф' sits on the A key
    assert state.layout == RU and state.posted == []


def test_layout_falls_back_to_system_request_when_no_hotkey(keyboard):
    transport, state = keyboard
    state.hotkey = None
    transport.text("ф")
    assert ALT not in downs(state)
    assert state.posted == [(0x0050, RU)]
    assert downs(state) == [0x41]


def test_ignored_hotkey_uses_fallback_instead_of_typing_wrong_letters(keyboard):
    transport, state = keyboard
    state.hotkey_works = False
    transport.text("ф")
    assert state.posted == [(0x0050, RU)]
    assert downs(state)[-1] == 0x41 and state.layout == RU


def test_untypeable_character_is_rejected_before_any_key(keyboard):
    transport, state = keyboard
    for text in ("ab«", "a😀"):
        with pytest.raises(AutomationError, match="нельзя набрать"):
            transport.text(text)
    assert state.events == []


def test_caps_lock_is_rejected_before_typing_letters(keyboard):
    transport, state = keyboard
    state.caps_lock = True
    with pytest.raises(AutomationError, match="CapsLock"):
        transport.text("aB")
    assert state.events == []


def test_check_typeable_covers_all_texts_before_input(keyboard):
    transport, state = keyboard
    transport.check_typeable([("ab", False), ("Ф№.", False), ("a\n\tb", True)])
    with pytest.raises(AutomationError, match="управляет фокусом"):
        transport.check_typeable([("a\tb", False)])
    assert state.events == []


def test_extended_navigation_keys_carry_the_extended_flag(keyboard):
    transport, state = keyboard
    transport.key("HOME")
    transport.key("DELETE")
    assert [(vk, flags) for vk, _, flags in state.events] == [(0x24, 1), (0x24, 3), (0x2E, 1), (0x2E, 3)]


def test_shortcut_presses_modifier_first_and_releases_it_last(keyboard):
    transport, state = keyboard
    transport.key("CTRL", "A")
    assert [(vk, flags & 2) for vk, _, flags in state.events] == [(CTRL, 0), (0x41, 0), (0x41, 2), (CTRL, 2)]
    assert state.down == set()


def test_pause_never_leaves_our_shift_held(keyboard):
    transport, state = keyboard
    wait = transport.control.wait
    paused = []

    def on_key(vk, up):
        if vk == SHIFT and not up:
            transport.control.paused = True

    def wait_and_resume(seconds):
        if transport.control.paused:
            assert not state.down
            paused.append(True)
            transport.control.paused = False
        wait(seconds)

    state.on_key = on_key
    transport.control.wait = wait_and_resume
    transport.text("A")
    assert paused == [True]
    assert state.down == set()
    assert state.events[-1] == (SHIFT, 0x2A, 2)


def test_stop_while_shift_held_releases_and_stops(keyboard):
    transport, state = keyboard
    def on_key(vk, up):
        if vk == SHIFT and not up:
            transport.control.stopped = True

    state.on_key = on_key
    with pytest.raises(RunStopped):
        transport.text("AB")
    assert downs(state) == [SHIFT]
    assert state.down == set()


def test_foreground_change_stops_typing_and_leaves_no_keys_held(keyboard):
    transport, state = keyboard

    def guard():
        if transport.foreground() != 123:
            raise AutomationError("Фокус перешёл из выбранного окна")

    def on_key(vk, up):
        if vk == 0x41 and up:
            state.foreground = 456

    transport.guard = guard
    state.on_key = on_key
    with pytest.raises(AutomationError, match="Фокус перешёл"):
        transport.text("AB")
    assert downs(state) == [SHIFT, 0x41]
    assert not state.down

    state.foreground = 123
    transport.text("b")
    assert downs(state)[-1] == 0x42
    assert not state.down


def test_user_held_modifier_still_stops_input(keyboard):
    transport, state = keyboard
    state.user_keys.add(CTRL)
    with pytest.raises(AutomationError, match="удерживаемая клавиша"):
        transport.text("a")
    assert state.events == []


def test_tab_in_single_line_text_is_rejected(keyboard):
    transport, state = keyboard
    with pytest.raises(AutomationError, match="управляет фокусом"):
        transport.text("\t")
    assert state.events == []


def test_newline_and_tab_are_real_keys_in_multiline_text(keyboard):
    transport, state = keyboard
    transport.text("a\n\tb", tabs=True)
    assert downs(state) == [0x41, 0x0D, 0x09, 0x42]


def test_source_text_matches_the_helper_engine_packets_and_timing(keyboard):
    from threading import Event
    from avrora_automation._helper import avrora_helper, keys

    transport, state = keyboard
    text = "int main() {\n    A(123);\n}\n"
    transport.source_text(text)
    actual_events = list(state.events)
    actual_time = state.now
    state.events.clear()
    state.now = 1000.0
    state.layout = EN

    def advance(seconds):
        state.now += seconds

    actions = keys.resolve_plan(avrora_helper.plan_keys(text), transport._typer.api)
    reference = keys.KeyTyper(transport._typer.api, Event(), profile=transport._typer.profile,
                             clock=lambda: state.now, sleep=advance, rng=random.Random(3))
    done, stopped = reference.run(actions)
    assert done == len(actions) and not stopped
    assert state.events == actual_events
    assert state.now == pytest.approx(actual_time)
    assert state.down == set()


def test_ctrl_alt_v_or_b_is_never_sent(keyboard):
    transport, state = keyboard
    for key in ("V", "B"):
        transport.VK[key] = ord(key)
        with pytest.raises(AutomationError, match="закрывает клиент"):
            transport.key("CTRL", "ALT", key)
    assert state.events == []


def test_foreground_change_during_modifier_lead_prevents_the_letter(keyboard, monkeypatch):
    transport, state = keyboard

    def sleep(seconds):
        state.now += seconds
        if SHIFT in state.down:
            state.foreground = 456

    monkeypatch.setattr(native_input, "sleep", sleep)
    with pytest.raises(AutomationError, match="активное окно"):
        transport.text("A")
    assert 0x41 not in downs(state)
    assert state.down == set()
