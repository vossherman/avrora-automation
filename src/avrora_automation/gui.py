"""Russian Tk control panel; native automation stays outside the Tk thread."""

from __future__ import annotations

import json
import queue
import os
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
import subprocess
import sys
import threading
from time import monotonic
from uuid import uuid4
import tkinter as tk
from tkinter import filedialog, messagebox

import customtkinter as ctk
from tkinterdnd2 import COPY, DND_FILES, REFUSE_DROP, TkinterDnD

from .gui_view import AssistantView, AssistantWindow, ACCENT, BG, TEXT, WARN, ERR, OK, button
from .model import ValidationResult, load_document
from .runtime import ImportController, ImportRequest, RunState, Timings, validate_request
from .busy_border import BusyBorder, SuccessGlow
from .text_progress import estimate_minutes
from .estimates import WorkHistory, plan, totals
from .checkpoint import Checkpoint
from .runtime import Position
from .settings import settings_path, load_settings, parse_settings, save_settings
from .helper_keyboard import HELPER_SCRIPT


SECTIONS = {"method": "Метод решения", "algorithm": "Алгоритм", "source": "Исходный код", "tests": "Тестирование"}
NAVIGATION_LOG_DIR = Path(__file__).resolve().parents[2] / "artifacts"
PROGRESS_SECTIONS = {**SECTIONS, "preflight": "Проверка цели", "navigation": "Проверка переходов", "save": "Сохранение"}
ACTIVE = {RunState.RUNNING, RunState.PAUSED, RunState.STOPPING}
STATE_LABELS = {
    RunState.IDLE: "Ожидание", RunState.RUNNING: "Выполняется", RunState.PAUSED: "Пауза",
    RunState.STOPPING: "Остановка", RunState.COMPLETED: "Завершено",
    RunState.STOPPED: "Остановлено", RunState.FAILED: "Ошибка",
}


@dataclass
class QueueItem:
    path: Path
    validation: ValidationResult
    expected_label: str
    outcome: str = ""

    def estimate(self, sections, previous):
        if not self.relaxed_validation.ok:
            return 0, 0
        key = (sections, previous)
        if getattr(self, "_estimate_key", None) != key:
            self._cost = totals(plan(self.validation.document, sections, previous))
            self._estimate_key = key
        return self._cost

    @cached_property
    def relaxed_validation(self) -> ValidationResult:
        return self.validation.without_reference_checks()


def _backend_factory(*args, **kwargs):
    from .windows_backend import create_windows_backend
    return create_windows_backend(*args, **kwargs)


def _discover():
    from .windows_backend import list_windows
    return list_windows()


def _pause_key(stop, messages):
    """Own F8 in a dedicated Windows message queue, independent of Tk and file drops."""
    import ctypes as ct
    from ctypes import wintypes as wt

    user = ct.WinDLL("user32")
    user.RegisterHotKey.argtypes = (wt.HWND, ct.c_int, wt.UINT, wt.UINT)
    user.UnregisterHotKey.argtypes = (wt.HWND, ct.c_int)
    user.PeekMessageW.argtypes = (ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT)
    if not user.RegisterHotKey(None, 8, 0x4000, 0x77):  # MOD_NOREPEAT, VK_F8
        messages.put(("hotkey_error", None, None))
        return
    try:
        msg = wt.MSG()
        while not stop.wait(0.03):
            if user.PeekMessageW(ct.byref(msg), None, 0x0312, 0x0312, 1):  # WM_HOTKEY
                messages.put(("pause", stop, None))
    finally:
        user.UnregisterHotKey(None, 8)


class Application(AssistantView):
    sections = SECTIONS

    def __init__(self, root: ctk.CTk, checkpoint_path=None):
        self.root = root
        self.checkpoint_path = checkpoint_path
        self.restored = None
        self._question = None
        self.history = WorkHistory(checkpoint_path.with_name("history.json")) if checkpoint_path else None
        self.controller = ImportController(_backend_factory, discover=_discover, history=self.history)
        self.messages = queue.Queue()
        self.items: list[QueueItem] = []
        self.current_item: QueueItem | None = None
        self.available_sections: set[str] = set()
        self.windows = ()
        self.loading = False
        self.refreshing = False
        self.closing = False
        self.last_logged_progress = None
        settings, warning = load_settings()
        self.preferred_window = settings.window_title
        self.zoom_percent = settings.zoom_percent
        self._settings = settings
        self._save_job = None
        self._editor = self._drag = None
        self._pending_start = None
        self._run_items = []
        self._hotkey_stop = None
        self._work_number = 1
        self._fraction = 0.0
        self._moving = False
        self._helper_running = False
        self.action_pause = tk.StringVar(value=str(settings.action_pause))
        self.timeout = tk.StringVar(value=str(settings.timeout))
        self.section_vars = {key: tk.BooleanVar(value=key in settings.sections) for key in SECTIONS}
        self.reference_checks = tk.BooleanVar(value=settings.reference_checks)
        self.pause_on_error = tk.BooleanVar(value=settings.pause_on_error)
        self.journal_visible = tk.BooleanVar(value=settings.journal_visible)
        self.show_border = tk.BooleanVar(value=settings.show_border)
        self._border = BusyBorder()
        self._border_failed = False
        self._border_job = None
        self._border_mode = None
        self._recover_until = 0.0
        self._success_glow = None
        self.estimate_text = tk.StringVar(value="")
        self._remaining_time = ""
        self.state_text = tk.StringVar(value="Ожидание запуска")
        self.footer_text = tk.StringVar(value=self.state_text.get())
        self.state_text.trace_add("write", lambda *_: self.footer_text.set(self.state_text.get().split("\n")[0]))
        self.running_navigation_only = False
        self.helper_process = None
        self.helper_stop_file = None
        self.helper_stop_started = None
        self.editable = []
        self._build()
        for var in (self.action_pause, self.timeout, self.reference_checks, self.pause_on_error,
                    self.journal_visible, self.show_border, *self.section_vars.values()):
            var.trace_add("write", self._schedule_save)
        root.bind("<F8>", lambda _: self._command("pause"))
        self._update_controls()
        if warning:
            self._log(warning)
        if self.history and self.history.warning:
            self._log(self.history.warning, "warning")
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self.root.after(100, self._poll)
        self._enable_drop()
        self._refresh_windows()
        if checkpoint_path is not None and checkpoint_path.exists():
            try:
                saved = Checkpoint.load(checkpoint_path)
                self._load_items(saved.paths)
                self.restored = saved
                for key, var in self.section_vars.items():
                    var.set(key in saved.sections)
            except (OSError, KeyError, TypeError, ValueError):
                self._log("Не удалось прочитать точку продолжения.", "warning")

    def _save_point(self):
        if not self.checkpoint_path or self.running_navigation_only or not self._run_items:
            return
        offset = len(self.items) - len(self._run_items)
        point = self.controller.position or Position(0, "", len(self.items) > 1)
        point = replace(point, index=offset + point.index)
        saved = Checkpoint(tuple(str(item.path) for item in self.items),
                           tuple(item.expected_label for item in self.items),
                           tuple(k for k, var in self.section_vars.items() if var.get()), point)
        try:
            saved.save(self.checkpoint_path)
        except OSError:
            self._log("Не удалось сохранить точку продолжения на диске.", "error")

    def _clear_point(self):
        self.restored = None
        if self.checkpoint_path:
            try:
                self.checkpoint_path.unlink(missing_ok=True)
            except OSError:
                self._log("Не удалось удалить старую точку продолжения.", "warning")

    def _busy(self):
        return self.restored is not None or self.loading or self.closing or self.controller.state in ACTIVE or self._pending_start is not None

    def _schedule_save(self, *_):
        if self._save_job is not None:
            self.root.after_cancel(self._save_job)
        self._save_job = self.root.after(400, self._save_settings)

    def _preferences(self):
        window = self._selected_window()
        return parse_settings(
            self._settings.character_pause, self.action_pause.get(), self.timeout.get(),
            window.title if window else self.preferred_window, zoom_percent=self.zoom_percent,
            sections=tuple(key for key, var in self.section_vars.items() if var.get()),
            reference_checks=self.reference_checks.get(), pause_on_error=self.pause_on_error.get(),
            journal_visible=self.journal_visible.get(), show_border=self.show_border.get(),
        )

    def _save_settings(self):
        self._save_job = None
        try:
            preferences = self._preferences()
            if preferences != self._settings:
                save_settings(preferences)
                self._settings = preferences
        except (ValueError, OSError) as exc:
            self._log(f"Настройки не сохранены. {exc}", "warning")

    def _copy_output(self, widget, *, selection=False):
        try:
            text = widget.get("sel.first", "sel.last") if selection and widget.tag_ranges("sel") else widget.get("1.0", "end-1c")
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
        except tk.TclError as exc:
            self.state_text.set(f"Не удалось скопировать текст: {exc}")

    def _output_shortcut(self, event, widget):
        # Windows virtual key codes stay the same with English/Russian layout.
        key = getattr(event, "keysym", "").lower()
        code = getattr(event, "keycode", None)
        if code == 67 or key in ("c", "cyrillic_es"):
            self._copy_output(widget, selection=True)
            return "break"
        if code == 65 or key in ("a", "cyrillic_ef"):
            widget.tag_add("sel", "1.0", "end-1c")
            return "break"

    @staticmethod
    def _set_text(widget, text):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")

    def _log(self, text, tag=""):
        log_path = getattr(self, "_navigation_log_path", None)
        if log_path is not None:
            try:
                with log_path.open("a", encoding="utf-8") as output:
                    output.write(str(text)[:1400] + "\n")
            except OSError:
                self._navigation_log_path = None
                self.state_text.set("Не удалось записать файл журнала; сообщения остаются в окне.")
        follow = (not self.logbox.winfo_manager() or self.journal.yview()[1] >= 0.999
                  or getattr(self, "_journal_scroll_pending", False))
        self.journal.configure(state="normal")
        self.journal.insert("end", str(text) + "\n", (tag,) if tag else ())
        if int(self.journal.index("end-1c").split(".")[0]) > 2000:
            self.journal.delete("1.0", "101.0")
        self.journal.configure(state="disabled")
        if follow and not getattr(self, "_journal_scroll_pending", False):
            self._journal_scroll_pending = True
            self.root.after_idle(self._finish_journal_scroll)

    def _finish_journal_scroll(self):
        self._journal_scroll_pending = False
        try:
            self.journal.yview_moveto(1.0)
        except tk.TclError:
            # The root can be closing while an idle callback is queued.
            pass

    def _background(self, kind, work):
        def worker():
            try:
                self.messages.put((kind, work(), None))
            except Exception as exc:
                self.messages.put((kind, None, str(exc)))
        threading.Thread(target=worker, name=f"avrora-gui-{kind}", daemon=True).start()

    def _choose(self):
        paths = filedialog.askopenfilenames(parent=self.root, title="JSON решений Авроры",
                                           filetypes=[("JSON", "*.json"), ("Все файлы", "*.*")])
        if paths:
            self._load_items(paths)

    def _enable_drop(self):
        try:
            TkinterDnD._require(self.root)
            for target in (self.drop_zone, self.queue_view):
                target.drop_target_register(DND_FILES)
                target.dnd_bind("<<DropEnter>>", self._drag_enter)
                target.dnd_bind("<<DropLeave>>", lambda _: self._paint_drop())
                target.dnd_bind("<<Drop>>", self._drop_files)
        except (RuntimeError, tk.TclError, OSError) as exc:
            self._log(f"Перетаскивание недоступно. Используйте «Добавить JSON». {exc}", "warning")

    def _drag_enter(self, event):
        if self._busy():
            return REFUSE_DROP
        if event.widget is self.drop_zone:
            self._paint_drop(hover=True)
        return COPY

    def _drop_files(self, event):
        self._paint_drop()
        if self._busy():
            return REFUSE_DROP
        # The shell passes a Tcl list, including quoted paths with spaces and braces.
        paths = self.root.tk.splitlist(event.data)
        files = tuple(path for path in paths if Path(path).suffix.casefold() == ".json")
        if not files:
            self.state_text.set("Перетащите файлы с расширением .json.")
            return REFUSE_DROP
        if len(files) != len(paths):
            self._log("При перетаскивании пропущены файлы без расширения .json.", "warning")
        self._finish_edit()
        self._load_items(files)
        return COPY

    def _load_items(self, paths):
        if self._busy():
            return
        self.loading = True
        self.state_text.set("Проверка JSON…")
        self._update_controls()

        def read_items():
            files = tuple(dict.fromkeys(Path(path).expanduser().absolute() for path in paths))
            return tuple(QueueItem(path, load_document(path), path.stem) for path in files)

        self._background("documents", read_items)

    def _add_items(self, incoming):
        by_path = {item.path: item for item in self.items}
        for item in incoming:
            existing = by_path.get(item.path)
            if existing is not None:
                item.expected_label = existing.expected_label
            by_path[item.path] = item
        self.items[:] = by_path.values()
        self._sync_sections()
        self._draw_queue(by_path[incoming[0].path] if incoming else self.current_item)
        self._show_validation_summary()
        self._target_changed()

    def _validation(self, item):
        return item.validation if self.reference_checks.get() else item.relaxed_validation

    def _show_validation_summary(self):
        self._fraction = 0.0
        self._bar()
        invalid = sum(not self._validation(item).ok for item in self.items)
        if invalid:
            self.state_text.set(f"JSON с ошибками: {invalid}. Подробности в предпросмотре.")
        elif self.items:
            self.state_text.set(f"JSON проверено: {len(self.items)}.")
        else:
            self.state_text.set("Выберите JSON для загрузки.")

    def _reference_checks_changed(self):
        self._draw_queue(self.current_item)
        self._show_document(self.current_item)
        self._show_validation_summary()
        self._update_controls()

    def _clear_items(self):
        if self._busy() or not self.items:
            return
        if messagebox.askyesno("Очистить список", "Очистить список файлов? Файлы останутся на диске.",
                               parent=self.root, default="no"):
            self._finish_edit()
            self.items.clear()
            self._sync_sections()
            self._draw_queue(None)
            self._show_validation_summary()
            self._target_changed()

    def _remove_item(self, index=None):
        if self._busy() or not self.items:
            return
        self._finish_edit()
        if index is None:
            if self.current_item is None:
                return
            index = self.items.index(self.current_item)
        self.items.pop(index)
        selected = self.items[min(index, len(self.items) - 1)] if self.items else None
        self._sync_sections()
        self._draw_queue(selected)
        self._show_validation_summary()
        self._target_changed()

    def _queue_status(self, item):
        if not self._validation(item).ok:
            return "Ошибка JSON"
        return item.outcome or "Проверен"

    def _row_press(self, event):
        self._finish_edit()
        tree = self.queue_view
        row = tree.identify_row(event.y)
        self._drag = None
        if self._busy() or not row:
            return
        if tree.identify_column(event.x) == "#4":
            self._remove_item(int(row))
            return "break"
        self._drag = int(row), event.y

    def _row_drag(self, event):
        if self._drag is not None and abs(event.y - self._drag[1]) > 4:
            tree = self.queue_view
            tree.configure(cursor="fleur")
            if event.y > tree.winfo_height() - 12 or event.y < 24:
                tree.yview_scroll(1 if event.y > 24 else -1, "units")
            target = tree.identify_row(event.y)
            if target:
                tree.selection_set(target)
            return "break"

    def _row_release(self, event):
        self.queue_view.configure(cursor="")
        drag, self._drag = self._drag, None
        if drag is None or self._busy() or abs(event.y - drag[1]) <= 4:
            return
        target = self.queue_view.identify_row(event.y)
        if target and int(target) != drag[0]:
            item = self.items.pop(drag[0])
            self.items.insert(int(target), item)
            self._draw_queue(item)

    @staticmethod
    def _entry_shortcut(event):
        # Tk's default bindings can miss Ctrl+C/V with the Russian layout.
        code = getattr(event, "keycode", None)
        widget = event.widget
        if code == 65:
            widget.selection_range(0, "end")
            widget.icursor("end")
        elif code in (67, 86, 88):
            widget.event_generate({67: "<<Copy>>", 86: "<<Paste>>", 88: "<<Cut>>"}[code])
        else:
            return
        return "break"

    def _row_edit(self, event):
        self._drag = None
        if self._busy():
            return
        tree = self.queue_view
        if getattr(event, "keysym", "") == "F2":
            row = tree.focus()
        else:
            row = tree.identify_row(event.y)
            if tree.identify_column(event.x) != "#1":
                return
        if not row or not tree.bbox(row, "task"):
            return
        self._finish_edit()
        item = self.items[int(row)]
        x, y, width, height = tree.bbox(row, "task")
        entry = tk.Entry(tree, bg=BG, fg=TEXT, insertbackground=TEXT, relief="flat",
                         font=self._tree_style.lookup("Aurora.Treeview", "font"))
        self._editor = (entry, item, row)
        entry.place(x=x, y=y, width=width, height=height)
        entry.insert(0, item.expected_label)
        entry.selection_range(0, "end")
        entry.focus_set()
        entry.bind("<Control-KeyPress>", self._entry_shortcut)
        entry.bind("<Return>", lambda _: self._finish_edit())
        entry.bind("<FocusOut>", lambda _: self._finish_edit())
        entry.bind("<Escape>", lambda _: self._finish_edit(cancel=True))
        return "break"

    def _finish_edit(self, cancel=False):
        if self._editor is None:
            return
        entry, item, row = self._editor
        self._editor = None
        if not cancel:
            item.expected_label = entry.get().strip() or item.path.stem
            self.queue_view.set(row, "task", item.expected_label)
        entry.destroy()

    def _draw_queue(self, selected):
        self._finish_edit()
        tree = self.queue_view
        tree.delete(*tree.get_children())
        if self.items:
            self.drop_zone.configure(cursor="arrow")
            tree.grid(row=0, column=0, sticky="nsew")
            self.queue_scroll.grid(row=0, column=1, sticky="ns")
        else:
            tree.grid_remove()
            self.queue_scroll.grid_forget()
            self.drop_zone.configure(cursor="hand2")
            self._paint_drop()
            self._fraction = 0.0
            self._bar()
        for index, item in enumerate(self.items):
            status = self._queue_status(item)
            tag = ("error" if status.startswith("Ошибка") else "done" if status in ("Сохранено", "Сверено")
                   else "current" if status == "Выполняется" else "")
            tree.insert("", "end", iid=str(index), tags=(tag,),
                        values=(item.expected_label, item.path.name, status, "🗑"))
        if selected is not None:
            row = str(self.items.index(selected))
            tree.selection_set(row)
            tree.focus(row)
            tree.see(row)
        self._queue_selection_changed()

    def _queue_selection_changed(self, _event=None):
        selected = self.queue_view.selection()
        item = self.items[int(selected[0])] if selected else None
        if item is not self.current_item:
            self.current_item = item
            self._show_document(item)
        self._update_controls()

    @staticmethod
    def _present_sections(document):
        if document is None:
            return set()
        return {
            key for key, present in (
                ("method", "method2" in document.raw), ("algorithm", "algo2" in document.raw),
                ("source", document.files is not None), ("tests", document.tests is not None),
            ) if present
        }

    def _sync_sections(self):
        available = set()
        for item in self.items:
            available.update(self._present_sections(item.validation.document))
        self.available_sections = available

    def _show_document(self, item):
        if item is None:
            self._set_text(self.preview, "Выберите JSON для предпросмотра.")
            return
        result = self._validation(item)
        doc = result.document
        lines = [item.path.name]
        if doc is not None:
            present = self._present_sections(doc)
            for key, label in SECTIONS.items():
                if key not in present:
                    description = "отсутствует"
                elif key == "method":
                    objs = sum(doc.counts.get(k, 0) for k in ("objects", "functions", "custom", "classes"))
                    description = f"классов: {doc.counts.get('classes', 0)}, записей: {objs}"
                elif key == "algorithm":
                    description = f"карточек: {doc.counts.get('algorithms', 0)}, строк: {doc.counts.get('rows', 0)}"
                elif key == "source":
                    description = f"файлов: {len(doc.files or ())}"
                else:
                    description = f"тестов: {len(doc.tests or ())}"
                lines.append(f"{label}: {description}")
            if doc.files:
                lines.append("Исходные файлы: " + ", ".join(file.name for file in doc.files))
        if result.diagnostics:
            lines.append("\nДиагностика")
            lines.extend(f"{entry.path} [{entry.severity}, {entry.code}]: {entry.message}" for entry in result.diagnostics)
        self._set_text(self.preview, "\n".join(lines))

    def _full_preview(self):
        item = self.current_item
        if item is None:
            return
        doc = item.validation.document
        try:
            value = (json.dumps(doc.raw, ensure_ascii=False, indent=2) if doc is not None
                     else item.path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError) as exc:
            self.state_text.set(str(exc))
            return
        dialog = ctk.CTkToplevel(self.root, fg_color=BG)
        dialog.title(item.path.name)
        dialog.geometry("820x620")
        dialog.transient(self.root)
        box = self._textbox(dialog, height=400)
        button(dialog, "Копировать JSON", lambda: self._copy_output(box._textbox),
               width=150).pack(side="bottom", anchor="e", padx=12, pady=(0, 12))
        box.pack(expand=True, fill="both", padx=12, pady=12)
        self._set_text(box, value)
        dialog.bind("<Escape>", lambda _: dialog.destroy())

    def _refresh_windows(self):
        if self.refreshing or self.controller.state in ACTIVE:
            return
        self.refreshing = True
        self._update_controls()
        self._background("windows", _discover)

    def _selected_window(self):
        text = self.window_combo.get()
        return next((w for w in self.windows if self._window_label(w) == text), None)

    @staticmethod
    def _window_label(window):
        return f"{window.title} · {window.process_id}/{window.handle}"

    def _target_changed(self, *_):
        window = self._selected_window()
        if window and window.title != self.preferred_window:
            self.preferred_window = window.title
            self._schedule_save()
        self._update_controls()

    def _request(self, item=None, *, queued=False):
        item = self.current_item if item is None else item
        if item is None or not self._validation(item).ok:
            raise ValueError("Нужен JSON без блокирующих ошибок.")
        window = self._selected_window()
        if window is None:
            raise ValueError("Выберите открытое окно оригинальной Авроры.")
        preferences = self._preferences()
        document = item.validation.document
        present = self._present_sections(document)
        sections = tuple(key for key, variable in self.section_vars.items() if variable.get() and key in present)
        request = ImportRequest(document, window, item.expected_label.strip() if queued else "", sections,
                                Timings(character_pause=preferences.character_pause, action_pause=preferences.action_pause,
                                        timeout=preferences.timeout),
                                resume=True, fix=True, interactive=True, label=item.expected_label.strip(),
                                pause_on_error=self.pause_on_error.get())
        errors = validate_request(request)
        if errors:
            raise ValueError(item.path.name + " — " + "\n".join(errors))
        return request


    def _start(self, navigation_only=False, *, queued=None, continuing=False):
        if self._busy() and not (continuing and self.restored and not self.loading and not self.closing):
            return
        self._finish_edit()
        if not self.items:
            self.state_text.set("Добавьте JSON для проверки или запуска.")
            return
        if self.helper_process is not None:
            self._pending_start = (navigation_only, queued)
            self._stop_helper()
            self._update_controls()
            return
        try:
            if continuing:
                point = self.restored.point
                targets = self.items[point.index:]
                queued = len(self.items) > 1
                requests = tuple(self._request(item, queued=queued) for item in targets)
                request = replace(requests[0], bound_heading=point.heading,
                                  from_catalog=point.from_catalog or queued, restoring=True)
                requests = (request, *requests[1:])
            elif queued is None:
                queued = len(self.items) > 1
            if not continuing:
                targets = self.items[:] if queued else [self.current_item]
                if queued:
                    requests = tuple(self._request(item, queued=True) for item in targets)
                else:
                    request = self._request()
            self._navigation_log_path = None
            if navigation_only:
                log_path = NAVIGATION_LOG_DIR / "last-navigation-check.log"
                try:
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_path.write_text("", encoding="utf-8")
                    self._navigation_log_path = log_path
                except OSError:
                    self._log("Файл журнала недоступен. Проверка будет показана в окне.")

            self.last_logged_progress = None
            self._work_number = 1
            self._fraction = 0.0
            self.state_text.set("Проверка цели…")
            if queued:
                self.controller.start_queue(requests, navigation_only=navigation_only)
            else:
                self.controller.start(request, navigation_only=navigation_only)
            self.restored = None
            self.running_navigation_only = navigation_only
            self._run_items = targets
            self._remaining_time = "" if navigation_only else self._predicted_time(targets)
            for item in targets:
                if item is not None:
                    item.outcome = "Ожидает"
            self._draw_queue(self.current_item)
            if navigation_only:
                check = "очереди" if queued else "переходов"
                self._log(f"Проверка {check}: данные не вводятся.")
            else:
                self._log("Запуск: проверка цели перед вводом.")
            if self._navigation_log_path:
                self._log(f"Журнал проверки: {self._navigation_log_path}")
        except Exception as exc:
            self.state_text.set(str(exc))
            self._log(f"Запуск отклонён: {exc}", "error")
            self._show_log(True)
        self._update_controls()

    def _command(self, command):
        if self.restored:
            if command == "resume":
                self._start(continuing=True)
            elif command == "stop":
                self._clear_point()
                self.state_text.set("Продолжение отменено")
                self._update_controls()
            return
        try:
            if command == "resume" and self._question:
                if "retry" not in self.controller.choices:
                    self._question.deiconify()
                    self._question.lift()
                    return
                self._dismiss_question()
            getattr(self.controller, command)()
            if command == "pause" and self.controller.state == RunState.PAUSED:
                self._save_point()
            if command == "stop" and not self.closing:
                self._clear_point()
        except Exception as exc:
            self.state_text.set(str(exc))
            self._log(str(exc))
        self._update_controls()

    def _predicted_time(self, items):
        sections = tuple(k for k, var in self.section_vars.items() if var.get())
        chars = checks = 0
        for item in items:
            if not item:
                continue
            prior = self.history.lookup(item.expected_label) if self.history else None
            size, overhead = item.estimate(sections, prior)
            chars += size
            checks += overhead
        return estimate_minutes(chars, checks)

    def _estimate(self):
        if self._run_items:
            value = "Осталось " + self._remaining_time if self._remaining_time else ""
        else:
            start = self.restored.point.index if self.restored else 0
            value = self._predicted_time(self.items[start:])
            if self.items and all(i.outcome == "Сохранено" for i in self.items):
                value = ""
        if value != self.estimate_text.get():
            self.estimate_text.set(value)

    def _border_tick(self):
        self._border_job = None
        self._sync_border()

    def _sync_border(self):
        if self._border_failed:
            return
        now = monotonic()
        target, state = self.controller.target, self.controller.state
        mode, alpha = None, 255
        if not self.closing and target and self.show_border.get():
            if state == RunState.RUNNING:
                mode = "recovering" if self._moving or now < self._recover_until else "running"
            elif state == RunState.PAUSED and (self.controller.choices or self._question):
                mode = "attention"
            elif state == RunState.COMPLETED and self._success_glow is not None:
                alpha = self._success_glow.alpha(self.root.winfo_pointerxy(), now)
                if alpha:
                    mode = "success"
        if mode != "success":
            self._success_glow = None
        if self._border_job is not None:
            if mode == self._border_mode:
                return
            self.root.after_cancel(self._border_job)
            self._border_job = None
        try:
            if mode:
                self._border.show(target.handle, mode, alpha)
                self._border_job = self.root.after(33, self._border_tick)
            elif self._border_mode:
                self._border.hide()
            self._border_mode = mode
        except Exception as exc:
            self._border_failed = True
            self._log(f"Рамка недоступна ({exc}). Выполнение продолжается.", "warning")
            self._border.hide()

    def _update_controls(self):
        self._estimate()
        state = self.controller.state
        blocked = self._busy()
        running = self.helper_process is not None
        stopping = self.helper_stop_started is not None
        if running != self._helper_running:
            self._helper_running = running
            if running:
                self.helper_animation.grid(row=0, column=0, sticky="sew", padx=8)
                self.helper_animation.start()
            else:
                self.helper_animation.stop()
                self.helper_animation.grid_forget()
        self.helper_button.configure(
            text="Отключение вставки…" if stopping else (
                "Выключить вставку" if running else "Включить вставку"),
            fg_color="#156454" if running else ACCENT, hover_color="#197967" if running else "#2563eb",
            state="disabled" if blocked or stopping else "normal",
        )
        for widget in (*self.editable, self.open_button):
            widget.configure(state="disabled" if blocked else "normal")
        self.start_button.configure(fg_color=ACCENT if not blocked else "#294675")
        lock_window = blocked and not self.restored
        self.window_combo.configure(state="disabled" if lock_window else "readonly")
        self.refresh_button.configure(state="disabled" if lock_window or self.refreshing else "normal")
        self.clear_button.configure(state="normal" if not blocked and self.items else "disabled")
        self.expand_button.configure(state="normal" if self.current_item else "disabled")
        for key, check in self.section_buttons.items():
            check.configure(state="normal" if not blocked and (not self.items or key in self.available_sections)
                            else "disabled")
        ready = not blocked and not self.refreshing and self._selected_window() and self.items
        selected = {key for key, var in self.section_vars.items() if var.get()}

        def valid(item):
            return item and self._validation(item).ok and selected.intersection(
                self._present_sections(item.validation.document))

        all_valid = ready and all(valid(i) for i in self.items)
        self.start_button.configure(state="normal" if all_valid else "disabled")
        self.navigation_button.configure(state="normal" if ready and valid(self.current_item) else "disabled")
        self.queue_button.configure(state="normal" if all_valid else "disabled")
        can_restore = bool(self.restored and not self.loading and not self.refreshing and self._selected_window()
                           and self.items and all(valid(i) for i in self.items[self.restored.point.index:]))
        for control, enabled in ((self.pause_button, state == RunState.RUNNING),
                                 (self.resume_button, state == RunState.PAUSED or can_restore),
                                 (self.stop_button, self.restored or state in (RunState.RUNNING, RunState.PAUSED))):
            control.configure(state="normal" if enabled and not self.closing else "disabled")
        want_key = sys.platform == "win32" and state in (RunState.RUNNING, RunState.PAUSED)
        if want_key and self._hotkey_stop is None:
            self._hotkey_stop = threading.Event()
            threading.Thread(target=_pause_key, args=(self._hotkey_stop, self.messages),
                             name="avrora-pause", daemon=True).start()
        elif not want_key and self._hotkey_stop is not None:
            self._hotkey_stop.set()
            self._hotkey_stop = None

    def _bar(self, color=TEXT, *, moving=False):
        if self._moving != moving:
            self.progress.stop()
            self.progress.configure(mode="indeterminate" if moving else "determinate")
            if moving:
                self.progress.start()
            self._moving = moving
        self.progress.configure(progress_color=color)
        if not moving:
            self.progress.set(self._fraction)

    @staticmethod
    def _describe_progress(progress):
        return f"{PROGRESS_SECTIONS.get(progress.section, progress.section)} — {progress.action}"

    def _dismiss_question(self):
        if self._question is not None:
            self._question.destroy()
            self._question = None

    def _ask(self, event):
        if self.closing or self.controller.state != RunState.PAUSED:
            return
        self._dismiss_question()
        self._save_point()
        self._show_log(True)
        self._log(event.message, "error")
        self._bar(ERR)
        self.state_text.set("Пауза · " + event.message.splitlines()[0])
        dialog = self._question = ctk.CTkToplevel(self.root)
        dialog.title("Выполнение приостановлено")
        dialog.transient(self.root)
        dialog.protocol("WM_DELETE_WINDOW", dialog.withdraw)
        ctk.CTkLabel(dialog, text=event.message, wraplength=480, justify="left").pack(
            padx=22, pady=18, anchor="w")
        entry = None
        if "edit" in event.choices:
            entry = ctk.CTkEntry(dialog, width=350)
            entry.bind("<Control-KeyPress>", self._entry_shortcut)
            entry.insert(0, self._run_items[event.index].expected_label)
            entry.pack(padx=22, pady=(0, 12), fill="x")

        def respond(choice):
            label = entry.get().strip() if entry and choice == "edit" else ""
            if label:
                self._run_items[event.index].expected_label = label
                self._draw_queue(self._run_items[event.index])
                self._save_point()
            self._dismiss_question()
            if choice == "stop":
                self._command("stop")
            else:
                self.controller.resume(choice, label)

        actions = ctk.CTkFrame(dialog, fg_color="transparent")
        actions.pack(padx=18, pady=(0, 18))
        names = {"retry": "Повторить", "edit": "Проверить название", "confirm": "Заполнить открытую работу",
                 "skip": "Пропустить работу", "stop": "Стоп"}
        for choice in (*event.choices, "stop"):
            button(actions, names[choice], lambda key=choice: respond(key), width=100).pack(side="left", padx=4)
        dialog.lift()

    def _runtime_event(self, event):
        if event.kind == "fraction":
            self._fraction = max(self._fraction, event.fraction)
            if event.estimate is not None:
                self._remaining_time = event.estimate
            self._estimate()
            self._bar()
            return
        if event.kind == "question":
            self._ask(event)
            return
        if event.kind == "work":
            if event.index < len(self._run_items):
                item = self._run_items[event.index]
                item.outcome = event.message
                self._draw_queue(item)
            return
        if event.kind == "state" and event.state is not None:
            state = event.state
            self._recover_until = 0.0
            self._success_glow = None
            if state != RunState.PAUSED:
                self._dismiss_question()
            self.state_text.set(STATE_LABELS[state])
            if state == RunState.COMPLETED:
                self._fraction = 1.0
            color = {RunState.PAUSED: WARN, RunState.FAILED: ERR, RunState.COMPLETED: OK}.get(state, TEXT)
            self._bar(color)
        if event.message:
            self._log(event.message, "warning")
        if event.progress is not None:
            p = event.progress
            if p.section == "preflight" and p.current and p.total:
                self._work_number = p.current
            if self._run_items:
                item = self._run_items[self._work_number - 1]
                if item and item.outcome != "Выполняется":
                    item.outcome = "Выполняется"
                    self._draw_queue(item)
            count = len(self._run_items) or 1
            description = self._describe_progress(p)
            caption = f"Работа {self._work_number}/{count} · " if count > 1 else ""
            recovering = p.action.startswith(("Повторная сверка", "Восстанавливаю"))
            stage = "Восстановление" if recovering else PROGRESS_SECTIONS.get(p.section, "Подготовка")
            self.footer_text.set(caption + stage)
            if recovering:
                self._recover_until = monotonic() + .8
                self._bar(WARN, moving=True)
            elif self._moving:
                self._bar()
            if not p.verified or description != self.last_logged_progress:
                self._log(("Подтверждено: " if p.verified else "") + description)
                self.last_logged_progress = description
        if event.result is not None:
            self._show_result(event.result)

    def _show_result(self, result):
        success = (result.status == RunState.COMPLETED and not result.partial
                   and all(work.status == RunState.COMPLETED for work in result.items))
        self._success_glow = SuccessGlow(self.root.winfo_pointerxy()) if success and self.show_border.get() else None
        if not self.running_navigation_only and (
                result.status == RunState.COMPLETED or result.status == RunState.STOPPED and not self.closing):
            self._clear_point()
        message = f"{STATE_LABELS[result.status]}: {result.message}"
        targets = self._run_items or self.items
        completed = "Сверено" if self.running_navigation_only else "Сохранено"
        self._log(message, "error" if result.status == RunState.FAILED else "")
        if result.last_verified:
            self._log("Последнее подтверждённое действие: " + self._describe_progress(result.last_verified))
        for warning in result.warnings:
            self._log(warning, "warning")
        for index, item in enumerate(targets):
            work = result.items[index] if result.items else result
            item.outcome = completed if work.status == RunState.COMPLETED else STATE_LABELS[work.status]
            if work.status == RunState.IDLE or (len(targets) > 1 and not result.items):
                item.outcome = "Не начато"
            if result.items:
                self._log(f"{item.path.name} → {work.label}. {work.message}",
                          "error" if work.status == RunState.FAILED else "")
                if work.status == RunState.FAILED:
                    if result.status == RunState.COMPLETED:
                        item.outcome = "Частично выполнена" if work.partial else "Пропущена"
                        self._bar(WARN)
                    else:
                        message = f"{work.label} · {work.message}"
                for warning in work.warnings:
                    self._log(warning, "warning")
        if result.partial:
            self._log("Возможен частичный ввод. Проверьте оригинал.", "warning")
        if result.partial or result.status == RunState.FAILED:
            self._show_log(True)
        self.state_text.set(message)
        if result.status == RunState.COMPLETED:
            issues = any(work.status == RunState.FAILED for work in result.items)
            self.footer_text.set("Завершено с замечаниями" if issues or result.warnings else "Завершено")
        self._run_items = []
        self._draw_queue(self.current_item)

    def _toggle_helper(self):
        if self.helper_process is not None:
            self._stop_helper()
            self._update_controls()
            return
        if self.controller.state in ACTIVE or self.closing:
            return
        try:
            if not HELPER_SCRIPT.is_file():
                raise FileNotFoundError(f"Скрипт не найден: {HELPER_SCRIPT}")
            NAVIGATION_LOG_DIR.mkdir(parents=True, exist_ok=True)
            stop_file = NAVIGATION_LOG_DIR / f"helper-stop-{uuid4().hex}"
            log_path = NAVIGATION_LOG_DIR / "aurora-helper.log"
            with log_path.open("w", encoding="utf-8") as output:
                self.helper_process = subprocess.Popen(
                    [sys.executable, "-u", str(HELPER_SCRIPT), "--stop-file", str(stop_file)],
                    cwd=HELPER_SCRIPT.parent, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                )
            self.helper_stop_file = stop_file
            self.state_text.set("Вставка включена. Alt/Pause прерывают набор, Esc завершает скрипт.")
            self._log(f"Вставка включена. Журнал: {log_path}")
        except (OSError, ValueError) as exc:
            self.state_text.set(f"Не удалось включить вставку: {exc}")
        self._update_controls()

    def _stop_helper(self):
        if self.helper_process is None or self.helper_stop_started is not None:
            return
        try:
            self.helper_stop_file.touch()
            self.helper_stop_started = monotonic()
        except OSError as exc:
            self.state_text.set(f"Не удалось выключить вставку: {exc}")
            self.helper_stop_started = monotonic() - 5

    def _poll_helper(self):
        process = self.helper_process
        if process is None:
            return
        code = process.poll()
        if code is not None:
            self.helper_process = None
            self.helper_stop_started = None
            try:
                self.helper_stop_file.unlink(missing_ok=True)
            except OSError:
                self._log("Не удалось убрать служебный файл остановки aurora_helper.")
            self.helper_stop_file = None
            self.state_text.set("Вставка выключена." if code == 0 else
                                "Вставка завершилась с ошибкой. Подробности в artifacts/aurora-helper.log.")
            pending, self._pending_start = self._pending_start, None
            self._update_controls()
            if pending and not self.closing and code == 0:
                self._start(pending[0], queued=pending[1])
        elif self.helper_stop_started is not None and monotonic() - self.helper_stop_started > 5:
            process.terminate()
            self.helper_stop_started = monotonic()
            self._log("Вставка не остановилась вовремя. Завершён только запущенный помощником процесс.")

    def _poll(self):
        self._poll_helper()
        changed = False
        try:
            while True:
                kind, value, error = self.messages.get_nowait()
                changed = True
                if kind == "pause" and value is self._hotkey_stop:
                    self._command("pause")
                elif kind == "hotkey_error":
                    self._log("F8 занята. Используйте кнопку паузы.", "warning")
                elif kind == "documents":
                    self.loading = False
                    if error:
                        self.state_text.set("Ошибка чтения JSON: " + error)
                        self._log("Ошибка чтения JSON: " + error)
                    else:
                        if self.restored:
                            for i, item in enumerate(value):
                                item.expected_label = self.restored.labels[i]
                                if i < self.restored.point.index:
                                    item.outcome = "Обработано"
                        self._add_items(value)
                        if self.restored:
                            p = self.restored.point
                            item = self.items[p.index]
                            item.outcome = "Пауза"
                            self._draw_queue(item)
                            self._fraction = p.index / len(self.items)
                            self._bar(WARN)
                            self.state_text.set(f"Пауза · {p.heading or item.expected_label} · Продолжить после сверки")
                            self._log(f"Восстановлена очередь. Последнее действие — {p.last_action or 'подготовка'}.")
                elif kind == "windows":
                    self.refreshing = False
                    old = self._selected_window()
                    self.windows = tuple(value or ())
                    self.window_combo.configure(values=[self._window_label(w) for w in self.windows])
                    index = next((i for i, w in enumerate(self.windows) if old and w.handle == old.handle), -1)
                    if index < 0 and self.preferred_window:
                        matches = [i for i, w in enumerate(self.windows) if w.title == self.preferred_window]
                        if len(matches) == 1:
                            index = matches[0]
                    if index < 0 and len(self.windows) == 1:
                        index = 0
                    if index >= 0:
                        self.window_combo.set(self._window_label(self.windows[index]))
                    else:
                        self.window_combo.set("Выберите окно" if self.windows else "Окна не найдены")
                    self._target_changed()
                    if error:
                        self._log("Поиск окон недоступен: " + error)
                        self.state_text.set("Поиск окон недоступен: " + error)
                    elif not self.windows:
                        self._log("Окна оригинальной Авроры не найдены. Откройте оригинал и нажмите «Обновить».")
        except queue.Empty:
            pass
        for event in self.controller.drain_events():
            self._runtime_event(event)
            changed |= event.kind in ("state", "result")
        if changed:
            self._update_controls()
        self._sync_border()
        if self.closing and self.helper_process is None and self.controller.state not in ACTIVE and not self.controller.alive:
            try:
                self._border.close()
            finally:
                self.root.destroy()
            return
        self.root.after(100, self._poll)

    def _close(self):
        if self.closing:
            return
        self.closing = True
        self._pending_start = None
        if self._save_job:
            self.root.after_cancel(self._save_job)
        self._save_settings()
        self._stop_helper()
        if self.controller.state in ACTIVE:
            self.state_text.set("Остановка перед закрытием; ожидаем завершения текущего действия и потока…")
            if self.controller.state != RunState.STOPPING:
                self._save_point()
            self._command("stop")
        else:
            self._update_controls()


def run():
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    root = AssistantWindow()
    Application(root, settings_path().with_name('session.json'))
    root.mainloop()
