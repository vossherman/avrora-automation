"""Windows input transport. No clipboard, SetValue, shell, or network access.

Only instantiated by an explicit UI import; module import is platform neutral.
Keys are real layout keys (virtual key + scan code) with human pacing from
human_input: the original logs keydown/keyup and sends them to the server.
KEYEVENTF_UNICODE is deliberately not used: it yields an empty `code`.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from math import isfinite
import os
from time import monotonic, sleep

from .human_input import HumanTiming
from .helper_keyboard import avrora_helper, keys, keyboard_profile
from .runtime import AutomationError, RunStopped


# Pointer moved by something else during a glide: ignore jitter up to this
# many pixels, re-plan the path at most this many times, then stop.
POINTER_JITTER = 4
POINTER_CORRECTION_LIMIT = 8
POINTER_RETRY_DELAYS = (.04, .08, .12)
POINTER_REPLANS = 2


def utf16_units(text: str) -> tuple[int, ...]:
    raw = text.encode("utf-16-le", errors="strict")
    return tuple(raw[i] | raw[i + 1] << 8 for i in range(0, len(raw), 2))


class NativeInput:
    VK = {"CTRL": 0x11, "SHIFT": 0x10, "ALT": 0x12, "A": 0x41,
          "S": 0x53, "ENTER": 0x0D, "TAB": 0x09, "ESC": 0x1B,
          "HOME": 0x24, "END": 0x23, "DELETE": 0x2E, "RIGHT": 0x27}
    # Need KEYEVENTF_EXTENDEDKEY, otherwise `code` becomes a numpad key.
    EXTENDED = frozenset({0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E})

    def __init__(self, control, timings, guard, *, rng=None):
        if os.name != "nt":
            raise AutomationError("Windows UIA доступен только в Windows.")
        self.control, self.timings, self.guard = control, timings, guard
        self.human = HumanTiming(timings.character_pause, rng)
        self._held: list[int] = []
        self._typing_window = None
        try:
            # Default Windows timer: every pause rounds up to 15.6 ms.
            ctypes.WinDLL("winmm").timeBeginPeriod(1)
        except Exception:
            pass
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ulong_ptr = ctypes.c_size_t

        class Keyboard(ctypes.Structure):
            _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("dwExtraInfo", ulong_ptr)]

        class Mouse(ctypes.Structure):
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                        ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ulong_ptr)]

        class Hardware(ctypes.Structure):
            _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                        ("wParamH", wintypes.WORD)]

        class Union(ctypes.Union):
            _fields_ = [("ki", Keyboard), ("mi", Mouse), ("hi", Hardware)]

        class Input(ctypes.Structure):
            _anonymous_ = ("payload",)
            _fields_ = [("type", wintypes.DWORD), ("payload", Union)]

        self.Keyboard, self.Mouse, self.Input = Keyboard, Mouse, Input
        self.user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int]
        self.user32.SendInput.restype = wintypes.UINT
        self.user32.GetForegroundWindow.restype = wintypes.HWND
        self.user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self.user32.GetAncestor.restype = wintypes.HWND
        self.user32.WindowFromPhysicalPoint.argtypes = [wintypes.POINT]
        self.user32.WindowFromPhysicalPoint.restype = wintypes.HWND
        self.user32.SetPhysicalCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        self.user32.SetPhysicalCursorPos.restype = wintypes.BOOL
        self.user32.GetPhysicalCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        self.user32.GetPhysicalCursorPos.restype = wintypes.BOOL
        self.user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        self.user32.GetSystemMetrics.restype = ctypes.c_int
        self.user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        self.user32.GetAsyncKeyState.restype = ctypes.c_short
        self.user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        callback_type = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
        self.user32.EnumWindows.argtypes = [callback_type(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM), wintypes.LPARAM]
        self.user32.EnumWindows.restype = wintypes.BOOL
        self.user32.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user32.IsWindowVisible.restype = wintypes.BOOL
        self.user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.user32.GetWindowTextW.restype = ctypes.c_int
        self.kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel32.OpenProcess.restype = wintypes.HANDLE
        self.kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                          wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        hkl = ctypes.c_void_p
        self.user32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
        self.user32.GetKeyboardLayout.restype = hkl
        self.user32.GetKeyboardLayoutList.argtypes = [ctypes.c_int, ctypes.POINTER(hkl)]
        self.user32.GetKeyboardLayoutList.restype = ctypes.c_int
        self.user32.VkKeyScanExW.argtypes = [wintypes.WCHAR, hkl]
        self.user32.VkKeyScanExW.restype = ctypes.c_short
        self.user32.MapVirtualKeyExW.argtypes = [wintypes.UINT, wintypes.UINT, hkl]
        self.user32.MapVirtualKeyExW.restype = wintypes.UINT
        self.user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.user32.PostMessageW.restype = wintypes.BOOL
        self.user32.GetKeyState.argtypes = [ctypes.c_int]
        self.user32.GetKeyState.restype = ctypes.c_short
        self.user32.GetDoubleClickTime.restype = wintypes.UINT
        self.user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self._typer = _ApplicationKeyTyper(self)

    def target_windows(self):
        """Enumerate visible ARM Student top-level windows using Win32 only."""
        from .runtime import TargetWindow
        windows = []
        callback_type = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)

        @callback_type(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def visit(handle, _):
            handle = int(handle)
            if not self.user32.IsWindowVisible(handle):
                return True
            pid, path = self.process(handle)
            if path.replace("\\", "/").rsplit("/", 1)[-1].lower() != "arm_student.exe":
                return True
            title = ctypes.create_unicode_buffer(512)
            self.user32.GetWindowTextW(handle, title, len(title))
            windows.append(TargetWindow(handle, title.value, pid))
            return True

        self.user32.EnumWindows(visit, 0)
        return tuple(windows)

    def foreground(self) -> int:
        return int(self.user32.GetForegroundWindow() or 0)

    def guard_click_point(self, target: int, x: int, y: int):
        """Reject stale or occluded UIA geometry before sending mouse input."""
        hit = self.user32.WindowFromPhysicalPoint(wintypes.POINT(x, y))
        # Root owner includes owned popup windows belonging to the target.
        hit_root = self.user32.GetAncestor(hit, 2) if hit else 0
        hit_owner = self.user32.GetAncestor(hit, 3) if hit else 0
        target_root = self.user32.GetAncestor(target, 2)
        target_owner = self.user32.GetAncestor(target, 3)
        if not hit or not target_root or not target_owner or not (
            hit_root == target_root or hit_owner == target_owner
        ):
            raise AutomationError(f"Точка клика ({x}, {y}) находится вне окна Авроры или перекрыта; ввод остановлен.")

    def process(self, handle: int) -> tuple[int, str]:
        pid = wintypes.DWORD()
        self.user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        process = self.kernel32.OpenProcess(0x1000, False, pid.value)
        if not process:
            return pid.value, ""
        try:
            size = wintypes.DWORD(32768)
            name = ctypes.create_unicode_buffer(size.value)
            if not self.kernel32.QueryFullProcessImageNameW(process, 0, name, ctypes.byref(size)):
                return pid.value, ""
            return pid.value, name.value
        finally:
            self.kernel32.CloseHandle(process)

    def pixels(self, rect) -> list[tuple[int, int, int]]:
        """RGB of screen pixels inside rect (physical coordinates). Read only."""
        gdi = getattr(self, "gdi32", None)
        if gdi is None:
            gdi = self.gdi32 = ctypes.WinDLL("gdi32")
            gdi.GetPixel.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
            gdi.GetPixel.restype = wintypes.DWORD
            self.user32.GetDC.argtypes = [wintypes.HWND]
            self.user32.GetDC.restype = wintypes.HDC
            self.user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        left, top, right, bottom = rect
        dc = self.user32.GetDC(None)
        if not dc:
            return []
        try:
            result = []
            for y in range(top, bottom):
                for x in range(left, right):
                    color = gdi.GetPixel(dc, x, y)
                    if color == 0xFFFFFFFF:  # CLR_INVALID: outside the screen
                        return []
                    result.append((color & 0xFF, (color >> 8) & 0xFF, (color >> 16) & 0xFF))
            return result
        finally:
            self.user32.ReleaseDC(None, dc)

    def physical_position(self):
        position = wintypes.POINT()
        if not self.user32.GetPhysicalCursorPos(ctypes.byref(position)):
            raise AutomationError("Не удалось проверить физическое положение курсора.")
        return position.x, position.y

    # ------------------------------------------------------------------ mouse

    def _mouse_event(self, flags: int, data: int = 0):
        # No MOVE or ABSOLUTE flag: button/wheel packets must not reposition
        # the cursor using a primary-monitor coordinate transformation.
        return self.Input(type=0, mi=self.Mouse(0, 0, data & 0xFFFFFFFF, flags, 0, 0))

    def _verify_at(self, target: int, x: int, y: int, bounds=None, *, retry=True):
        self._before()
        self.guard_click_point(target, x, y)
        position = self.physical_position()
        if position != (x, y) and self._near(position, x, y):
            self.guard_click_point(target, *position)
            self._snap_back(x, y)
            position = self.physical_position()
        # A small offset at the end of a glide can be caused by another
        # monitor or a pending move. No button event has been sent yet.
        previous = None
        for delay in (POINTER_RETRY_DELAYS if retry else ()):
            if self._near(position, x, y) or max(abs(position[0] - x), abs(position[1] - y)) > POINTER_CORRECTION_LIMIT:
                break
            self.guard_click_point(target, *position)
            previous = position
            if not self.user32.SetPhysicalCursorPos(x, y):
                raise AutomationError("Не удалось вернуть курсор в целевую точку.")
            self.control.wait(delay)
            self._before()
            self.guard_click_point(target, x, y)
            position = self.physical_position()
        if not self._near(position, x, y):
            if not bounds or position != previous:
                raise AutomationError(f"Курсор оказался в {position} вместо ({x}, {y}). После проверки нажатие не выполнено.")
        if position != (x, y):
            self.guard_click_point(target, *position)
            if bounds is not None:
                left, top, right, bottom = bounds
                if not (left <= position[0] < right and top <= position[1] < bottom):
                    raise AutomationError("Курсор вышел за границы элемента. Нажатие отменено.")

        return position

    def _move_to(self, target: int, x: int, y: int, *, for_click=False):
        """Follow a short path while checking for cursor movement by the user.

        An isolated displacement can be recovered. Persistent movement stops
        input, and the cursor must be on the verified target before dispatch.
        """
        self._before()
        self.guard_click_point(target, x, y)
        observed = self.physical_position()
        if observed == (x, y):
            return
        path = self.human.mouse_path(observed, (x, y))
        replans = 0
        step = 0
        while step < len(path):
            self.control.checkpoint()
            now = self.physical_position()
            if not self._near(now, *observed):
                replans += 1
                if replans > POINTER_REPLANS:
                    raise AutomationError(
                        f"Мышь сдвинута вручную: курсор переместился из {observed} в {now}. "
                        "Не трогайте мышь и тачпад; утилиты, переставляющие курсор "
                        "(например, LittleBigMouse), закройте. Ввод остановлен.")
                path, step = self.human.mouse_path(now, (x, y)), 0
            point, delay = path[step]
            if not self.user32.SetPhysicalCursorPos(*point):
                raise AutomationError("Не удалось переместить курсор в целевую точку; нажатие не выполнено.")
            # Points between monitors are clamped by Windows: remember the
            # real position, not the requested one, for the next manual check.
            observed = self.physical_position()
            step += 1
            if delay:
                sleep(delay)
        self.control.checkpoint()
        if not for_click:
            self._snap_back(x, y)
            self._verify_at(target, x, y)

    def _near(self, position, x, y) -> bool:
        return max(abs(position[0] - x), abs(position[1] - y)) <= POINTER_JITTER

    def _snap_back(self, x: int, y: int):
        """Undo touchpad jitter right before a press; a larger move is left
        for the strict check that follows to reject."""
        position = self.physical_position()
        if position != (x, y) and self._near(position, x, y):
            self.user32.SetPhysicalCursorPos(x, y)

    def _hold_at(self, target: int, x: int, y: int, seconds: float):
        deadline = monotonic() + seconds
        while True:
            # A regular checkpoint would block on pause with the button down.
            if self.control.stopped:
                raise RunStopped("Удержание кнопки мыши остановлено пользователем.")
            if self.control.paused:
                raise AutomationError("Удержание кнопки прервано паузой. Проверьте состояние подтверждения в Авроре.")
            if self.foreground() != target:
                raise AutomationError("Во время удержания кнопки изменилось активное окно. Ввод остановлен.")
            if not self._near(self.physical_position(), x, y):
                raise AutomationError("Во время удержания кнопки сдвинулся курсор. Ввод остановлен.")
            remaining = deadline - monotonic()
            if remaining <= 0:
                return
            sleep(min(remaining, 0.05))

    def click(self, target: int, x: int, y: int, *, button="left", double=False, hold_seconds=None, bounds=None):
        if button not in {"left", "right"}:
            raise AutomationError("Неподдержанная кнопка мыши.")
        if hold_seconds is not None and (double or not isfinite(hold_seconds) or hold_seconds <= 0):
            raise AutomationError("Некорректная длительность удержания кнопки мыши.")
        self._move_to(target, x, y, for_click=True)
        swapped = bool(self.user32.GetSystemMetrics(23))  # SM_SWAPBUTTON
        primary = (button == "left") != swapped
        down, up = (0x0002, 0x0004) if primary else (0x0008, 0x0010)
        sleep(self.human.mouse_settle())
        for index in range(2 if double else 1):
            if index:
                limit = (self.user32.GetDoubleClickTime() or 500) / 1000
                sleep(self.human.double_gap(limit))
            self.control.checkpoint()
            self._snap_back(x, y)
            x, y = self._verify_at(target, x, y, bounds, retry=index == 0)
            pressed = True
            try:
                self._send([self._mouse_event(down)])
                if hold_seconds is None:
                    sleep(self.human.mouse_hold())
                else:
                    self._hold_at(target, x, y, hold_seconds)
                during = self.physical_position()
                self._send([self._mouse_event(up)])
                pressed = False
            finally:
                if pressed:  # never leave a button down after a failed send
                    try:
                        self._send([self._mouse_event(up)])
                    except Exception:
                        pass
            if not self._near(during, x, y):
                raise AutomationError(
                    f"Во время нажатия курсор сдвинулся извне в {during} вместо ({x}, {y}): "
                    "клик мог стать перетаскиванием. Не трогайте мышь и тачпад во время работы; "
                    "утилиты, переставляющие курсор (например, LittleBigMouse), закройте. "
                    "Результат клика неизвестен; повтор не выполнен.")
            actual = self.physical_position()
            if not self._near(actual, x, y):
                raise AutomationError(
                    f"После нажатия курсор оказался в {actual} вместо ({x}, {y}): его сдвинули извне "
                    "(мышь, тачпад, утилиты вроде LittleBigMouse). Результат клика неизвестен; повтор не выполнен."
                )
        return actual

    def wheel(self, target: int, x: int, y: int, distance: int):
        if not distance:
            return
        notch = 120 if distance > 0 else -120
        # Keep each notch as a separate event while sending the scroll in one call.
        events = [self._mouse_event(0x0800, notch) for _ in range(abs(distance))]
        self._move_to(target, x, y)
        self._send(events)
        actual = self.physical_position()
        if not self._near(actual, x, y):
            raise AutomationError(
                f"После прокрутки курсор оказался в {actual} вместо ({x}, {y}). "
                "Результат прокрутки неизвестен; повтор не выполнен."
            )

    def _send(self, events):
        array = (self.Input * len(events))(*events)
        if self.user32.SendInput(len(array), array, ctypes.sizeof(self.Input)) != len(array):
            raise AutomationError("SendInput не подтвердил ввод; результат неизвестен. Повтор запрещён.")

    # --------------------------------------------------------------- keyboard

    def _before(self):
        # A pause must never freeze with our Shift/Ctrl held down globally.
        if self._held and self.control.paused:
            self._release_all()
        if self._held:
            if self.control.stopped:
                self._release_all()
                self.control.checkpoint()  # raises RunStopped
        else:
            self.control.checkpoint()
            self.guard()
        own = set(self._held)
        if any(self.user32.GetAsyncKeyState(key) & 0x8000
               for key in (0x10, 0x11, 0x12, 0x5B, 0x5C) if key not in own):
            self._release_all()
            raise AutomationError("Обнаружена удерживаемая клавиша пользователя; ввод остановлен.")

    def _key_event(self, vk: int, up: bool):
        scan = self.user32.MapVirtualKeyExW(vk, 0, self._layout()) & 0xFF  # MAPVK_VK_TO_VSC
        flags = (2 if up else 0) | (1 if vk in self.EXTENDED else 0)
        return self.Input(type=1, ki=self.Keyboard(vk, scan, flags, 0, 0))

    def _down(self, vk: int):
        if self.control.stopped:
            raise RunStopped("Ввод остановлен пользователем.")
        if self._typing_window is not None and self.foreground() != self._typing_window:
            raise AutomationError("Во время ввода изменилось активное окно. Ввод остановлен.")
        self._held.append(vk)
        self._send([self._key_event(vk, False)])

    def _up(self, vk: int):
        if vk in self._held:
            self._held.remove(vk)
        self._send([self._key_event(vk, True)])

    def _release_all(self):
        while self._held:
            vk = self._held[-1]
            try:
                self._up(vk)
            except Exception:
                if vk in self._held:
                    self._held.remove(vk)

    def key(self, *names: str):
        action = keys.Action(None, modifiers=tuple(name.lower() for name in names[:-1]), vk=self.VK[names[-1]])
        self._run_actions((action,))

    def _layout(self) -> int:
        thread = self.user32.GetWindowThreadProcessId(self.user32.GetForegroundWindow(), None)
        return int(self.user32.GetKeyboardLayout(thread) or 0)

    def _layouts(self) -> tuple[int, ...]:
        count = self.user32.GetKeyboardLayoutList(0, None)
        buffer = (ctypes.c_void_p * max(count, 1))()
        count = self.user32.GetKeyboardLayoutList(count, buffer)
        return tuple(int(item or 0) for item in buffer[:count])

    def _scan(self, character: str, layout: int):
        if len(character.encode("utf-16-le", errors="surrogatepass")) != 2:
            return -1  # outside the BMP: no physical key types it
        result = self.user32.VkKeyScanExW(character, layout)
        if result == -1:
            return -1
        if self.user32.MapVirtualKeyExW(result & 0xFF, 2, layout) & 0x80000000:
            return None  # dead key: a person would need a second key
        return result & 0xFFFF

    def plan(self, text: str, *, tabs: bool = False):
        steps = []
        for char in text:
            if char == "\t" and not tabs:
                raise AutomationError("Tab в этом редакторе управляет фокусом.")
            if char == "\n":
                steps.append(("key", ("enter",)))
            elif char == "\t":
                steps.append(("key", ("tab",)))
            elif ord(char) < 32 or ord(char) == 127:
                raise AutomationError("Неподдержанный управляющий символ во вводе.")
            else:
                steps.append(("char", char))
        try:
            return keys.resolve_plan(steps, self._typer.api)
        except keys.TypingError as exc:
            raise AutomationError(str(exc)) from exc

    def check_typeable(self, texts):
        for text, tabs in texts:
            self.plan(text, tabs=tabs)

    def _toggle_hotkey(self):
        value = "1"  # Windows default: Left Alt + Shift
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Keyboard Layout\\Toggle") as key:
                for name in ("Language Hotkey", "Hotkey"):
                    try:
                        value = str(winreg.QueryValueEx(key, name)[0])
                        break
                    except OSError:
                        continue
        except Exception:
            pass
        return {"1": ("ALT", "SHIFT"), "2": ("CTRL", "SHIFT")}.get(value)

    def switch_layout(self, target: int):
        self._before()
        try:
            self._typer.switch_layout(target)
        except keys.TypingError as exc:
            raise AutomationError(str(exc)) from exc
        finally:
            self._typer.release_all()

    def _run_actions(self, actions):
        self._before()
        self._typing_window = self.foreground()
        try:
            _, stopped = self._typer.run(actions)
            if stopped:
                raise RunStopped("Ввод остановлен пользователем.")
        except keys.TypingError as exc:
            raise AutomationError(str(exc)) from exc
        finally:
            self._typer.release_all()
            self._typing_window = None

    def text(self, text: str, *, tabs: bool = False):
        self._run_actions(self.plan(text, tabs=tabs))

    def source_text(self, text: str):
        # Preserve the JSON text, including trailing whitespace and newlines.
        # Clipboard normalization remains specific to manual helper mode.
        try:
            actions = keys.resolve_plan(avrora_helper.plan_keys(text), self._typer.api)
        except keys.TypingError as exc:
            raise AutomationError(str(exc)) from exc
        self._run_actions(actions)


class _KeyboardApi(keys.WinApi):
    def __init__(self, native):
        self.native = native
        self.user32 = native.user32

    def layouts(self):
        return self.native._layouts()

    def scan(self, char, layout):
        return self.native._scan(char, layout)

    def send_key(self, vk, down):
        if down:
            self.native._down(vk)
        else:
            self.native._up(vk)

    def toggle_hotkey(self):
        hotkey = self.native._toggle_hotkey()
        return tuple(name.lower() for name in hotkey) if hotkey else None


class _StopSignal:
    def __init__(self, control):
        self.control = control

    def is_set(self):
        return self.control.stopped


class _ApplicationKeyTyper(keys.KeyTyper):
    def __init__(self, native):
        self.native = native
        super().__init__(_KeyboardApi(native), _StopSignal(native.control),
                         profile=keyboard_profile(), sleep=self._wait,
                         clock=lambda: monotonic(), rng=native.human.rng)

    def _wait(self, seconds):
        # Complete the short active chord before honouring a pause, so neither
        # the main key nor its modifiers stay pressed during a paused session.
        if self.held:
            sleep(seconds)
        else:
            self.native.control.wait(seconds)

    def _tap(self, modifiers, vk, code=None):
        self.native._before()
        super()._tap(modifiers, vk, code)
        callback = getattr(self.native, "on_character", None)
        if callback and isinstance(code, str):
            callback()
