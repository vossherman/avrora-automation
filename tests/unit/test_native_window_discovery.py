"""Win32 window discovery tests with fake DLLs and no desktop interaction."""
import ctypes
from types import SimpleNamespace

from avrora_automation import native_input, windows_backend
from avrora_automation.runtime import RunControl, TargetWindow, Timings


class Function:
    def __init__(self):
        self.implementation = lambda *args: 1

    def __call__(self, *args):
        return self.implementation(*args)


class DLL:
    def __getattr__(self, name):
        value = Function()
        setattr(self, name, value)
        return value


def fake_native(monkeypatch):
    user32, kernel32 = DLL(), DLL()
    metadata = {
        10: (7, r"C:\Apps\ARM_Student.exe", "Avrora"),
        11: (8, r"C:\Apps\other.exe", "Other"),
        12: (9, r"D:\Portable\arm_student.EXE", "Second"),
    }
    user32.EnumWindows.implementation = lambda callback, _: [callback(h, 0) for h in metadata]
    user32.IsWindowVisible.implementation = lambda h: h != 12

    def get_pid(hwnd, ptr):
        ptr._obj.value = metadata[hwnd][0]
        return 1

    def process_image(_process, _flags, buf, size_ptr):
        hwnd = current_hwnd[0]
        buf.value = metadata[hwnd][1]
        size_ptr._obj.value = len(buf.value)
        return 1

    # OpenProcess is called immediately after PID lookup; infer the current hwnd
    # from the PID passed in, while keeping all calls inside these fakes.
    current_hwnd = [10]
    def open_process(_access, _inherit, pid):
        current_hwnd[0] = next(h for h, row in metadata.items() if row[0] == pid)
        return 1

    def title(hwnd, buf, _length):
        buf.value = metadata[hwnd][2]
        return len(buf.value)

    user32.GetWindowThreadProcessId.implementation = get_pid
    user32.GetWindowTextW.implementation = title
    kernel32.OpenProcess.implementation = open_process
    kernel32.QueryFullProcessImageNameW.implementation = process_image
    monkeypatch.setattr(native_input, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **_: user32 if name == "user32" else kernel32,
                        raising=False)
    return native_input.NativeInput(RunControl(), Timings(), lambda: None)


def test_native_discovery_filters_visibility_and_executable_basename(monkeypatch):
    native = fake_native(monkeypatch)
    assert native.target_windows() == (TargetWindow(10, "Avrora", 7),)


def test_list_windows_uses_native_discovery_without_constructing_uia(monkeypatch):
    native = fake_native(monkeypatch)
    monkeypatch.setattr(native_input, "NativeInput", lambda *args: native)
    monkeypatch.setattr(windows_backend, "UIADesktop", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("UIA")))
    assert windows_backend.list_windows() == (TargetWindow(10, "Avrora", 7),)
