"""Standalone, opt-in live probe for NativeInput.click on its own Tk window."""
import sys
import threading
import tkinter as tk
from pathlib import Path
import ctypes
from ctypes import wintypes

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from avrora_automation.native_input import NativeInput
from avrora_automation.runtime import RunControl, Timings
from avrora_automation.windows_backend import UIADesktop


class Probe:
    def __init__(self, root):
        self.root = root
        root.title("Native mouse transport probe (standalone)")
        root.geometry("520x300-2200+80")
        root.attributes("-topmost", True)
        self.count = 0
        self.expected_count = None
        self.expected_point = None
        self.status = tk.StringVar(value="Окно теста. Нажмите Enter или Проверить.")
        tk.Label(root, text="Только тестовое окно", font=("Segoe UI", 16)).pack(pady=16)
        self.target = tk.Button(root, text="Цель теста · кликов: 0", width=30, height=3,
                                command=self.hit)
        self.target.pack(pady=8)
        tk.Button(root, text="Проверить", command=self.start).pack(pady=8)
        tk.Label(root, textvariable=self.status, wraplength=470).pack(pady=8)
        root.bind("<Return>", lambda _event: self.start())
        root.after(300, self.focus)

    def focus(self):
        self.root.lift()
        self.root.focus_force()

    def hit(self):
        self.count += 1
        self.target.configure(text=f"Цель теста · кликов: {self.count}")
        self.status.set(f"Цель получила событие click #{self.count}.")

    def start(self):
        self.status.set("Запущена одна проверка NativeInput.click…")
        threading.Thread(target=self.worker, daemon=True).start()

    def worker(self):
        desktop = None
        try:
            desktop = UIADesktop(timeout=4)
            own = desktop.desktop.window(title="Native mouse transport probe (standalone)")
            own.wait("exists", timeout=4)
            own.set_focus()
            btn = own.child_window(title_re=r"Цель теста.*", control_type="Button").wrapper_object()
            rect = btn.rectangle()
            x, y = (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
            hwnd = own.handle
            initial_count = self.count
            control = RunControl()
            native = NativeInput(control, Timings(), lambda: None)
            native.click(hwnd, x, y)
            p = wintypes.POINT()
            ctypes.windll.user32.GetPhysicalCursorPos(ctypes.byref(p))
            self.expected_count = initial_count + 1
            self.expected_point = (x, y)
            actual = (p.x, p.y)
            self.root.after(0, lambda: self.report(rect, actual))
        except Exception as exc:
            message = f"Проверка не подтверждена: {type(exc).__name__}: {exc}"
            self.root.after(0, lambda message=message: self.status.set(message))
        finally:
            if desktop:
                desktop.close()

    def report(self, rect, actual):
        # Read the pointer again after the UI had time to process the click.
        p = wintypes.POINT()
        ctypes.windll.user32.GetPhysicalCursorPos(ctypes.byref(p))
        actual = (p.x, p.y)
        passed = self.count == self.expected_count and actual == self.expected_point
        geometry_is_nonprimary = rect.left < 0 or rect.top < 0
        result = (f"{'PASS' if passed and geometry_is_nonprimary else 'FAIL'}; "
                  f"count={self.count} (ожидалось {self.expected_count}); "
                  f"UIA rect={rect}; nonprimary={geometry_is_nonprimary}; "
                  f"pointer={actual} (ожидалось {self.expected_point})")
        self.status.set(result)
        output = ROOT / "artifacts" / "mouse-probe-result.txt"
        output.parent.mkdir(exist_ok=True)
        output.write_text(result + "\n", encoding="utf-8")
        print(result, flush=True)


if __name__ == "__main__":
    app = tk.Tk()
    Probe(app)
    app.mainloop()
