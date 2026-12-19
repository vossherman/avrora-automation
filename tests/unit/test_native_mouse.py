"""Exercise production mouse packet construction without touching the desktop."""
import ctypes
import random
from types import SimpleNamespace

import pytest

from avrora_automation import native_input
from avrora_automation.runtime import AutomationError, RunControl, RunStopped, Timings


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
def mouse(monkeypatch):
    user32, kernel32 = DLL(), DLL()
    state = SimpleNamespace(position=(100, 100), positions=[], packets=[], send_sizes=[], swapped=0,
                            hit=123, move_ok=True, read_ok=True, override=None, sent_count=None)

    def position(x, y):
        state.positions.append((x, y))
        state.position = state.override or (x, y)
        return state.move_ok

    def read(pointer):
        pointer._obj.x, pointer._obj.y = state.position
        return state.read_ok

    def send(count, array, size):
        state.send_sizes.append(count)
        state.packets.extend((event.type, event.mi.dx, event.mi.dy, event.mi.dwFlags,
                              event.mi.mouseData) for event in array)
        return count if state.sent_count is None else state.sent_count

    user32.SetPhysicalCursorPos.implementation = position
    user32.GetPhysicalCursorPos.implementation = read
    user32.WindowFromPhysicalPoint.implementation = lambda point: state.hit
    user32.GetAncestor.implementation = lambda handle, mode: handle
    user32.GetAsyncKeyState.implementation = lambda key: 0
    user32.GetSystemMetrics.implementation = lambda metric: state.swapped
    user32.SendInput.implementation = send
    monkeypatch.setattr(native_input, "os", SimpleNamespace(name="nt"))
    state.sleeps = []
    monkeypatch.setattr(native_input, "sleep", state.sleeps.append)
    user32.GetDoubleClickTime.implementation = lambda: 500
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: user32 if name == "user32" else kernel32,
                        raising=False)
    transport = native_input.NativeInput(RunControl(), Timings(), lambda: None, rng=random.Random(7))
    return transport, state


@pytest.mark.parametrize("point", [(-2400, -100), (2900, 600), (400, 300)])
def test_click_glides_to_exact_point_and_never_sends_a_move_packet(mouse, point):
    transport, state = mouse
    transport.click(123, *point)
    assert len(state.positions) >= 8          # a path, not a teleport
    assert state.positions[-1] == point
    assert len(set(state.positions)) > 2
    # Button packets only: without MOVE (1) or ABSOLUTE (0x8000).
    assert state.packets == [(0, 0, 0, 2, 0), (0, 0, 0, 4, 0)]


def test_button_is_held_for_a_human_duration(mouse):
    transport, state = mouse
    transport.click(123, 400, 300)
    # Last sleeps: settle before press, then hold between down and up.
    settle, hold = state.sleeps[-2], state.sleeps[-1]
    assert settle == 0.04
    assert 0.05 <= hold <= 0.12


@pytest.mark.parametrize("interruption", [None, "stop", "pause", "move", "focus"])
def test_long_click_releases_after_requested_duration_or_on_interruption(mouse, monkeypatch, interruption):
    transport, state = mouse
    now = 0.0
    state.foreground = 123
    transport.user32.GetForegroundWindow.implementation = lambda: state.foreground

    def advance(seconds):
        nonlocal now
        now += seconds
        state.sleeps.append(seconds)
        if state.packets and interruption == "stop":
            transport.control.stop()
        elif state.packets and interruption == "pause":
            transport.control.pause()
        elif state.packets and interruption == "move":
            state.position = (130, 100)
        elif state.packets and interruption == "focus":
            state.foreground = 456

    monkeypatch.setattr(native_input, "monotonic", lambda: now)
    monkeypatch.setattr(native_input, "sleep", advance)
    if interruption is None:
        transport.click(123, 100, 100, hold_seconds=1.5)
        assert sum(state.sleeps[1:]) == pytest.approx(1.5)
    else:
        with pytest.raises(RunStopped if interruption == "stop" else AutomationError):
            transport.click(123, 100, 100, hold_seconds=1.5)
        assert sum(state.sleeps[1:]) <= 0.05
    assert [packet[3] for packet in state.packets] == [2, 4]


@pytest.mark.parametrize("button,swapped,flags", [
    ("right", 0, [8, 16]), ("left", 1, [8, 16]), ("right", 1, [2, 4]),
])
def test_secondary_and_swapped_buttons(mouse, button, swapped, flags):
    transport, state = mouse
    state.swapped = swapped
    transport.click(123, -2000, 20, button=button)
    assert [packet[3] for packet in state.packets] == flags


def test_double_click_gap_stays_below_system_double_click_time(mouse):
    transport, state = mouse
    transport.click(123, -2000, 20, double=True)
    assert state.positions[-1] == (-2000, 20)
    assert [packet[3] for packet in state.packets] == [2, 4, 2, 4]
    # hold, gap, hold at the end; gap must be well below 0.5 s.
    gap = state.sleeps[-2]
    assert 0 < gap < 0.3


@pytest.mark.parametrize("failure", ["move", "read", "position", "blocked"])
@pytest.mark.parametrize("action", ["click", "wheel"])
def test_unverified_position_never_sends_a_button_or_wheel_packet(mouse, failure, action):
    transport, state = mouse
    if failure == "move":
        state.move_ok = False
    elif failure == "read":
        state.read_ok = False
    elif failure == "position":
        state.override = (0, 300)
    else:
        state.hit = 999
    with pytest.raises(AutomationError):
        if action == "wheel":
            transport.wheel(123, -2400, -100, -5)
        else:
            transport.click(123, -2400, -100)
    assert state.packets == []


def test_persistent_manual_movement_during_glide_stops_before_click(mouse, monkeypatch):
    transport, state = mouse
    def sleep(seconds):
        state.sleeps.append(seconds)
        state.position = (5 + len(state.sleeps) * 20, 5)  # someone keeps moving the mouse
    monkeypatch.setattr(native_input, "sleep", sleep)
    with pytest.raises(AutomationError, match="вручную: курсор переместился"):
        transport.click(123, -2400, -100)
    assert state.packets == []


def test_single_displacement_replans_the_path_and_clicks_exactly(mouse, monkeypatch):
    transport, state = mouse
    def sleep(seconds):
        state.sleeps.append(seconds)
        if len(state.sleeps) == 3:
            state.position = (5, 5)  # bumped once
    monkeypatch.setattr(native_input, "sleep", sleep)
    transport.click(123, -2400, -100)
    assert state.positions[-1] == (-2400, -100)
    assert state.packets == [(0, 0, 0, 2, 0), (0, 0, 0, 4, 0)]


def test_touchpad_jitter_is_ignored(mouse, monkeypatch):
    transport, state = mouse
    def sleep(seconds):
        state.sleeps.append(seconds)
        if len(state.sleeps) % 2 == 0:
            x, y = state.position
            state.position = (x + 1, y - 2)  # palm on the touchpad
    monkeypatch.setattr(native_input, "sleep", sleep)
    transport.click(123, -2400, -100)
    assert state.packets == [(0, 0, 0, 2, 0), (0, 0, 0, 4, 0)]


def test_clamped_intermediate_points_between_monitors_are_tolerated(mouse):
    transport, state = mouse
    original = transport.user32.SetPhysicalCursorPos.implementation
    def clamp(x, y):
        result = original(x, y)
        if (x, y) != (-2400, -100):
            state.position = (max(x, -1000), y)  # Windows clamps into a monitor
        return result
    transport.user32.SetPhysicalCursorPos.implementation = clamp
    transport.click(123, -2400, -100)
    assert state.packets == [(0, 0, 0, 2, 0), (0, 0, 0, 4, 0)]


@pytest.mark.parametrize("distance", [-5, 5])
def test_wheel_sends_separate_signed_notches_in_one_call(mouse, distance):
    transport, state = mouse
    transport.wheel(123, -2400, -100, distance)
    assert state.positions[-1] == (-2400, -100)
    notch = (120 if distance > 0 else -120) & 0xFFFFFFFF
    assert state.packets == [(0, 0, 0, 0x0800, notch)] * 5
    assert state.send_sizes == [5]

    state.positions.clear()
    state.sleeps.clear()
    transport.wheel(123, -2400, -100, distance)
    assert state.positions == state.sleeps == []
    assert state.send_sizes == [5, 5]


def test_wheel_reports_pointer_displacement_without_retry(mouse):
    transport, state = mouse
    send = transport.user32.SendInput.implementation

    def displaced(*args):
        result = send(*args)
        state.position = (0, 0)
        return result

    transport.user32.SendInput.implementation = displaced
    with pytest.raises(AutomationError, match="Результат прокрутки неизвестен"):
        transport.wheel(123, -2400, -100, 5)
    assert state.send_sizes == [5]


def test_stop_during_glide_prevents_further_motion_and_input(mouse, monkeypatch):
    transport, state = mouse
    monkeypatch.setattr(native_input, "sleep", lambda _: transport.control.stop())
    with pytest.raises(RunStopped):
        transport.click(123, -2400, -100)
    assert len(state.positions) == 1
    assert state.packets == []


def test_movement_between_double_clicks_prevents_the_second_click(mouse, monkeypatch):
    transport, state = mouse
    monkeypatch.setattr(transport.human, "double_gap", lambda _: 0.15)

    def sleep(seconds):
        if seconds == 0.15:
            state.position = (0, 0)

    monkeypatch.setattr(native_input, "sleep", sleep)
    with pytest.raises(AutomationError, match="нажатие не выполнено"):
        transport.click(123, -2400, -100, double=True)
    assert [packet[3] for packet in state.packets] == [2, 4]


def test_failed_button_down_still_releases_the_button(mouse):
    transport, state = mouse
    state.sent_count = 0
    with pytest.raises(AutomationError, match="Повтор запрещён"):
        transport.click(123, -2400, -100)
    assert [packet[3] for packet in state.packets] == [2, 4]


def test_pointer_moved_by_another_component_after_send_is_reported_without_retry(mouse):
    transport, state = mouse
    send = transport.user32.SendInput.implementation
    def displaced(*args):
        result = send(*args)
        state.position = (0, 0)
        return result
    transport.user32.SendInput.implementation = displaced
    with pytest.raises(AutomationError, match="Во время нажатия курсор сдвинулся"):
        transport.click(123, -2400, -100)
    assert len(state.packets) == 2  # the button is still released


def test_pointer_moved_after_release_is_reported_separately(mouse, monkeypatch):
    transport, state = mouse
    send = transport.user32.SendInput.implementation
    def displaced(count, array, size):
        result = send(count, array, size)
        if state.packets[-1][3] == 4:  # after button up
            state.position = (0, 0)
        return result
    transport.user32.SendInput.implementation = displaced
    with pytest.raises(AutomationError, match="После нажатия курсор"):
        transport.click(123, -2400, -100)
    assert len(state.packets) == 2


def test_persistent_two_pixel_offset_checked_against_button(mouse):
    transport, state = mouse
    state.override = (402, 298)
    transport.click(123, 400, 300, bounds=(390, 290, 410, 310))
    assert len(state.packets) == 2
    with pytest.raises(AutomationError, match="границы элемента"):
        transport.click(123, 400, 300, bounds=(399, 299, 402, 302))
    assert len(state.packets) == 2


def test_reported_five_by_four_miss_recovers_before_press(mouse):
    transport, state = mouse
    waits = []
    transport.control.wait = waits.append
    state.override = (2065, 292)
    transport.click(123, 2060, 288, bounds=(2040, 277, 2080, 300))
    assert waits == [.04, .08, .12]
    assert [p[3] for p in state.packets] == [2, 4]


def test_five_pixel_miss_cannot_press_adjacent_control(mouse):
    transport, state = mouse
    transport.control.wait = lambda seconds: None
    state.override = (2065, 292)
    with pytest.raises(AutomationError, match="границы элемента"):
        transport.click(123, 2060, 288, bounds=(2056, 285, 2064, 291))
    assert state.packets == []


def test_reposition_wait_detects_window_loss_before_press(mouse):
    transport, state = mouse
    state.override = (2065, 292)
    transport.control.wait = lambda seconds: setattr(state, "hit", 456)
    with pytest.raises(AutomationError, match="вне окна"):
        transport.click(123, 2060, 288, bounds=(2040, 277, 2080, 300))
    assert state.packets == []


def test_unstable_miss_inside_wide_button_is_not_accepted(mouse):
    transport, state = mouse
    state.override = (2065, 292)
    positions = iter([(2066, 292), (2067, 292), (2068, 292)])
    transport.control.wait = lambda seconds: setattr(state, "position", next(positions))
    with pytest.raises(AutomationError, match="нажатие не выполнено"):
        transport.click(123, 2060, 288, bounds=(2040, 277, 2080, 300))
    assert not state.packets

