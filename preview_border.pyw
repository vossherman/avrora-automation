"""Double-click to preview the real overlay without connecting to Avrora."""
from pathlib import Path
import subprocess
import sys
from time import monotonic


def main():
    project = Path(__file__).resolve().parent
    python = project / ".venv" / "Scripts" / "pythonw.exe"
    if python.exists() and Path(sys.prefix).resolve() != python.parent.parent:
        subprocess.Popen([str(python), str(Path(__file__).resolve())], cwd=project)
        return
    sys.path.insert(0, str(project / "src"))
    import ctypes
    import tkinter as tk
    from tkinter import messagebox, ttk
    from avrora_automation.busy_border import BusyBorder, SuccessGlow

    ctypes.windll.shcore.SetProcessDpiAwareness(2)
    root = tk.Tk()
    root.title("Проверка рамки")
    root.resizable(False, False)
    border = BusyBorder()
    modes = [("Пауза", None), ("Выполнение", "running"), ("Восстановление", "recovering"),
             ("Нужен ответ", "attention"), ("Готово", "success")]
    selected = tk.IntVar(value=1)
    success = None

    def select(index):
        nonlocal success
        selected.set(index)
        success = SuccessGlow(root.winfo_pointerxy()) if modes[index][1] == "success" else None

    def tick():
        mode = modes[selected.get()][1]
        try:
            alpha = success.alpha(root.winfo_pointerxy(), monotonic()) if mode == "success" else 255
            if mode and alpha:
                border.show(root.winfo_id(), mode, alpha)
            else:
                border.hide()
                selected.set(0)
        except Exception as exc:
            border.close()
            messagebox.showerror("Не удалось показать рамку", str(exc), parent=root)
            root.destroy()
            return
        root.after(33, tick)

    panel = ttk.Frame(root, padding=16)
    panel.pack()
    for i in (1, 2, 3, 4, 0):
        ttk.Radiobutton(panel, text=f"{i}   {modes[i][0]}", variable=selected, value=i,
                        command=lambda n=i: select(n)).pack(anchor="w", pady=3)
        root.bind(str(i), lambda event, n=i: select(n))
    ttk.Label(panel, text="Перенесите окно на нужный монитор.\nДвигайте мышью, чтобы убрать зелёную рамку.\nEsc — закрыть",
              foreground="#626870").pack(pady=(12, 0))
    root.bind("<Escape>", lambda event: root.destroy())
    root.after(50, tick)
    try:
        root.mainloop()
    finally:
        border.close()


if __name__ == "__main__":
    main()
