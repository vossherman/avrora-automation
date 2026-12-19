"""Offline checks for adaptive sizing and title bar movement."""

from types import SimpleNamespace

import pytest

from avrora_automation.gui_view import dashboard_layout
from avrora_automation.window_chrome import WindowChrome


@pytest.mark.parametrize("size", [(800, 520), (1080, 746), (1366, 680), (1920, 1080)])
@pytest.mark.parametrize("journal", [False, True])
def test_dashboard_fits_without_scrolling(size, journal):
    width, height = size
    zoom, compact, log_height = dashboard_layout(width, height, 200, journal)
    assert 920 * zoom / 100 <= width
    assert ((632 if compact else 704) + (log_height + 8 if journal else 0)) * zoom / 100 <= height
    assert bool(log_height) == journal


class WindowAPI:
    maximized = False

    def __init__(self):
        self.moves = []

    def IsZoomed(self, hwnd):
        return self.maximized

    def ShowWindow(self, hwnd, command):
        self.maximized = command == 3

    def GetWindowRect(self, hwnd, output):
        rect = output._obj
        rect.left, rect.top = (0, 0) if self.maximized else (-1200, 50)
        rect.right = rect.left + (1920 if self.maximized else 960)
        return True

    def SetWindowPos(self, hwnd, after, x, y, w, h, flags):
        self.moves.append((x, y))
        return True


def test_drag_after_maximize_restore_uses_fresh_window_rect():
    chrome = WindowChrome(None)
    chrome.user32 = WindowAPI()
    chrome.toggle_maximize()
    chrome.toggle_maximize()
    chrome.start_move(SimpleNamespace(x_root=-1000, y_root=80))
    chrome.move(SimpleNamespace(x_root=-930, y_root=78))
    chrome.end_move()
    chrome.move(SimpleNamespace(x_root=300, y_root=100))
    assert chrome.user32.moves == [(-1130, 48)]


def test_maximized_drag_restores_under_pointer():
    chrome = WindowChrome(None)
    chrome.user32 = WindowAPI()
    chrome.toggle_maximize()
    chrome.start_move(SimpleNamespace(x_root=960, y_root=20))
    chrome.move(SimpleNamespace(x_root=959, y_root=22))
    assert chrome.is_maximized()
    chrome.move(SimpleNamespace(x_root=900, y_root=80))
    assert not chrome.is_maximized()
    assert chrome.user32.moves == [(420, 60)]
