"""Check the installed runtime without opening the assistant or the target client."""
from pathlib import Path
import ctypes
import runpy
import sys
import tkinter as tk

root = Path(sys.executable).resolve().parents[1]
assert sys.flags.isolated and Path(sys.prefix) == root / 'runtime', sys.path
assert all(Path(p).resolve().is_relative_to(root) for p in sys.path), sys.path
sys.path.insert(0, str(root / "src"))
assert tk.Tcl().eval('info patchlevel').startswith('8.6')
import customtkinter
import tkinterdnd2
import pywinauto
import win32api, win32gui, pythoncom
import comtypes.client
import pynput.keyboard, pyperclip
from avrora_automation import gui, windows_backend, session, helper_keyboard

for dll in ("mfc140u.dll", "vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll"):
    handle = ctypes.WinDLL(str(root / "runtime" / dll))
    buffer = ctypes.create_unicode_buffer(1024)
    assert ctypes.windll.kernel32.GetModuleFileNameW(ctypes.c_void_p(handle._handle), buffer, len(buffer))
    assert Path(buffer.value).resolve().parent == root / "runtime", buffer.value

assert (Path(tkinterdnd2.__file__).parent / 'tkdnd/win-x64/pkgIndex.tcl').is_file()
assert helper_keyboard.HELPER_SCRIPT.is_relative_to(root)
runpy.run_path(str(helper_keyboard.HELPER_SCRIPT), run_name="check_helper")
print("Bundled runtime, Tcl, inputs, UIA and helper imports OK")
