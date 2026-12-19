"""CustomTkinter shell adapted from new-client/gui-client/aurora_gui/app.py."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

import customtkinter as ctk

from .window_chrome import WindowChrome
from .zoom import stepped_zoom

ACCENT = "#3b82f6"
BG = "#16181d"
PANEL = "#1f2229"
PANEL_2 = "#272b34"
TEXT = "#e6e8ee"
MUTED = "#9aa3b2"
OK = "#22c55e"
WARN = "#f59e0b"
ERR = "#ef4444"
HOVER = "#353a45"


def button(parent, text, command, **options):
    style = dict(width=32, height=32, fg_color=PANEL_2, hover_color=HOVER,
                 text_color=TEXT, text_color_disabled="#818998", corner_radius=7)
    return ctk.CTkButton(parent, text=text, command=command, **(style | options))


def hint(parent, explanation):
    label = ctk.CTkLabel(parent, text="ⓘ", width=22, height=22, text_color=MUTED,
                         font=ctk.CTkFont(family="Segoe UI Symbol", size=16), cursor="hand2")
    tooltip(label, explanation)
    return label


def tooltip(widget, explanation):
    popup = None
    pending = None

    def show():
        nonlocal popup, pending
        pending = None
        popup = tk.Toplevel(widget, bg=HOVER)
        popup.withdraw()
        popup.overrideredirect(True)
        tk.Label(popup, text=explanation, fg=TEXT, bg=HOVER, font=("Segoe UI", 10),
                 wraplength=310, justify="left", padx=12, pady=8).pack()
        popup.update_idletasks()
        x = widget.winfo_rootx() + widget.winfo_width() - popup.winfo_reqwidth()
        popup.geometry(f"{x:+d}{widget.winfo_rooty() + widget.winfo_height() + 2:+d}")
        popup.deiconify()

    def hide(_event):
        nonlocal popup, pending
        if pending is not None:
            widget.after_cancel(pending)
            pending = None
        if popup is not None:
            popup.destroy()
            popup = None

    def schedule(event):
        nonlocal pending
        hide(event)
        pending = widget.after(400, show)

    widget.bind("<Enter>", schedule)
    widget.bind("<Leave>", hide)
    widget.bind("<ButtonPress-1>", hide)


class AssistantWindow(ctk.CTk):
    def _set_scaling(self, new_widget_scaling, new_window_scaling):
        # CTk 5.2.2 resets geometry and pins min/max for a second even on a
        # widget-only zoom. Only a change of monitor DPI needs a window resize.
        if self._get_window_scaling() != new_window_scaling:
            super()._set_scaling(new_widget_scaling, new_window_scaling)


def dashboard_layout(width, height, requested, journal):
    """Logical pixels at system DPI. Fit four panels before reserving extra log space."""
    min_width, min_height = 920, 632
    log_space = 80 if journal else 0
    limit = min(width / min_width, height / (min_height + log_space))
    percent = min(requested, max(40, int(limit * 20) * 5))
    available = height * 100 / percent
    log_height = min(130, max(72, int(available - min_height - 8))) if journal else 0
    compact = available - (log_height + 8 if journal else 0) < 704
    return percent, compact, log_height


class AssistantView:
    def _build(self):
        root = self.root
        root.title("Аврора — помощник")
        scale = root._get_window_scaling()
        width = min(1080, max(600, int(root.winfo_screenwidth() / scale) - 48))
        height = min(746, max(420, int(root.winfo_screenheight() / scale) - 88))
        root.geometry(f"{width}x{height}")
        root.minsize(min(800, width), min(520, height))
        root.configure(fg_color=BG)
        self._layout_job = None
        self._compact = None
        self._scale, compact, _ = dashboard_layout(width, height, self.zoom_percent, self.journal_visible.get())
        ctk.set_widget_scaling(self._scale / 100)
        self._build_topbar()
        self._build_log()
        self.content = ctk.CTkFrame(root, fg_color=BG, corner_radius=0)
        self.content.pack(fill="both", expand=True)
        for index in range(2):
            self.content.grid_columnconfigure(index, weight=1, uniform="columns")
            self.content.grid_rowconfigure(index, weight=1, uniform="rows")
        self._style_treeview()
        self._build_upload(self._panel(0, 0, "Загрузка"))
        self._build_run_controls(self._panel(0, 1, "Выполнение"))
        self._build_settings(self._panel(1, 0, "Настройки"))
        self._build_diagnostics(self._panel(1, 1, "Отладка"))
        self._apply_treeview_scale()
        self._arrange_sections(compact)
        root.bind("<Configure>", self._schedule_layout, add="+")
        for key in ("plus", "equal", "KP_Add"):
            root.bind(f"<Control-KeyPress-{key}>", lambda _: self._zoom(1))
        for key in ("minus", "KP_Subtract"):
            root.bind(f"<Control-KeyPress-{key}>", lambda _: self._zoom(-1))
        for key in ("0", "KP_0"):
            root.bind(f"<Control-KeyPress-{key}>", lambda _: self._set_zoom(100))
        root.after_idle(self._install_window_chrome)
        root.after_idle(self._fit_layout)

    def _panel(self, row, column, title):
        box = ctk.CTkFrame(self.content, fg_color=PANEL, corner_radius=10, width=1, height=1)
        box.grid(row=row, column=column, sticky="nsew",
                 padx=(14, 6) if not column else (6, 14), pady=(14, 6) if not row else (6, 14))
        box.grid_columnconfigure(0, weight=1)
        box.grid_rowconfigure(1, weight=1)
        titlebar = ctk.CTkFrame(box, height=30, fg_color="transparent")
        titlebar.grid(row=0, column=0, sticky="ew", padx=18, pady=(13, 10))
        ctk.CTkLabel(titlebar, text=title, text_color=TEXT,
                     font=ctk.CTkFont(size=17, weight="bold")).pack(side="left")
        body = ctk.CTkFrame(box, width=1, height=1, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew", padx=18, pady=(0, 16))
        return titlebar, body

    def _build_topbar(self):
        bar = ctk.CTkFrame(self.root, fg_color=PANEL, corner_radius=0, height=48)
        bar.pack(fill="x")
        self.topbar = bar
        self.brand_label = ctk.CTkLabel(bar, text="Аврора  ·  Помощник", font=ctk.CTkFont(size=16, weight="bold"),
                                      text_color=TEXT)
        self.brand_label.pack(side="left", padx=(16, 12), pady=10)
        self.scale_box = ctk.CTkFrame(bar, fg_color="transparent")
        self.scale_box.pack(side="right", padx=12)
        button(self.scale_box, "−", lambda: self._zoom(-1), height=28).pack(side="left")
        self.zoom_label = button(self.scale_box, f"{self._scale}%", lambda: self._set_zoom(100),
                                 width=58, height=28, fg_color="transparent", text_color=MUTED)
        self.zoom_label.pack(side="left")
        button(self.scale_box, "+", lambda: self._zoom(1), height=28).pack(side="left")
        self.window_buttons = ctk.CTkFrame(bar, fg_color="transparent")
        ctk.CTkButton(self.window_buttons, text="—", width=38, height=32,
                      fg_color="transparent", hover_color=PANEL_2,
                      command=lambda: self._window_chrome.minimize()).pack(side="left")
        self.maximize_btn = ctk.CTkButton(self.window_buttons, text="□", width=38, height=32,
                      fg_color="transparent", hover_color=PANEL_2, command=self._toggle_maximize)
        self.maximize_btn.pack(side="left")
        ctk.CTkButton(self.window_buttons, text="✕", width=38, height=32,
                      fg_color="transparent", hover_color="#b52c35",
                      command=self._close).pack(side="left")

    def _install_window_chrome(self):
        self._window_chrome = WindowChrome(self.root)
        try:
            installed = self._window_chrome.install()
        except OSError:
            self._log("Не удалось объединить панель окна; используется стандартная рамка")
            return
        if not installed:
            return
        # Reserve window controls before flexible labels, including at high zoom.
        self.window_buttons.pack(side="right", before=self.scale_box, padx=(4, 6))
        for widget in (self.topbar, self.brand_label):
            widget.bind("<ButtonPress-1>", self._window_chrome.start_move, add="+")
            widget.bind("<B1-Motion>", self._window_chrome.move, add="+")
            widget.bind("<ButtonRelease-1>", self._window_chrome.end_move, add="+")
            widget.bind("<Double-Button-1>", self._toggle_maximize, add="+")
        self.root.bind("<Configure>", self._update_maximize_button, add="+")

    def _toggle_maximize(self, _event=None):
        self._window_chrome.toggle_maximize()
        self._update_maximize_button()
        return "break"

    def _update_maximize_button(self, _event=None):
        if _event is not None and _event.widget is not self.root:
            return
        symbol = "❐" if self._window_chrome.is_maximized() else "□"
        if self.maximize_btn.cget("text") != symbol:
            self.maximize_btn.configure(text=symbol)

    def _build_log(self):
        bottom = ctk.CTkFrame(self.root, fg_color=PANEL, corner_radius=0)
        bottom.pack(fill="x", side="bottom")
        bottom.grid_columnconfigure(1, weight=1)
        self.copy_log = button(bottom, "Копировать", lambda: self._copy_output(self.journal),
                               width=100, fg_color="transparent", text_color=MUTED)
        self.copy_log.grid(row=0, column=0, padx=(8, 0), pady=3)
        self.log_toggle = button(bottom, "Журнал ▴", self._toggle_log, width=96,
                                 fg_color="transparent", text_color=MUTED)
        self.log_toggle.grid(row=0, column=2, padx=(0, 8))
        self.logbox = self._textbox(bottom, height=130, size=12)
        self.journal = self.logbox._textbox
        self.journal.tag_configure("error", foreground=ERR)
        self.journal.tag_configure("warning", foreground=WARN)
        self._show_log(self.journal_visible.get())

    def _toggle_log(self):
        self.journal_visible.set(not self.logbox.winfo_manager())
        self._show_log(self.journal_visible.get())

    def _show_log(self, visible):
        if visible:
            self.logbox.grid(row=1, column=0, columnspan=3, sticky="ew", padx=12, pady=(0, 8))
            self.log_toggle.configure(text="Журнал ▾")
        else:
            self.logbox.grid_forget()
            self.log_toggle.configure(text="Журнал ▴")
        if hasattr(self, "content"):
            self._schedule_layout()

    def _textbox(self, parent, height, size=13):
        box = ctk.CTkTextbox(parent, height=height, width=1, fg_color=BG, text_color=TEXT,
                             wrap="word", border_spacing=7, font=ctk.CTkFont(family="Consolas", size=size))
        box.configure(state="disabled")
        box.bind("<Control-KeyPress>", lambda e: self._output_shortcut(e, box._textbox))
        box.bind("<MouseWheel>", self._local_wheel)
        return box

    @staticmethod
    def _local_wheel(event):
        if not event.state & 0x5:
            target = event.widget
            delta = getattr(target, "_wheel_delta", 0) - event.delta
            steps = int(delta / 120)
            target._wheel_delta = delta - steps * 120
            if steps:
                target.yview_scroll(steps, "units")
        return "break"

    def _style_treeview(self):
        st = ttk.Style(self.root)
        st.theme_use("clam")
        self._tree_style = st
        st.configure("Aurora.Treeview", background=PANEL, fieldbackground=PANEL, foreground=TEXT,
                     borderwidth=0)
        st.configure("Aurora.Treeview.Heading", background=PANEL_2, foreground=MUTED, relief="flat")
        st.map("Aurora.Treeview", background=[("selected", "#2d4a7a")], foreground=[("selected", TEXT)])
        st.map("Aurora.Treeview.Heading", background=[("active", PANEL_2)])
        # drop the clam field border (the light frame around the table)
        st.layout("Aurora.Treeview", [("Aurora.Treeview.treearea", {"sticky": "nswe"})])

    def _apply_treeview_scale(self):
        self._tree_factor = factor = self.content._get_widget_scaling()
        style = self._tree_style
        style.configure("Aurora.Treeview", rowheight=round(36 * factor),
                        font=("Segoe UI", -round(13 * factor)))
        style.configure("Aurora.Treeview.Heading", font=("Segoe UI", -round(12 * factor), "bold"))
        for column, width in (("task", 112), ("file", 128), ("status", 110), ("delete", 36)):
            self.queue_view.column(column, width=round(width * factor), minwidth=round(32 * factor))

    def _zoom(self, direction):
        baseline = self.zoom_percent if self._layout_job is not None else self._scale
        return self._set_zoom(stepped_zoom(baseline, direction))

    def _set_zoom(self, percent):
        if self.zoom_percent != percent:
            self._finish_edit()
            self.zoom_percent = percent
            self._schedule_layout()
            self._schedule_save()
        return "break"

    def _schedule_layout(self, event=None):
        if event is not None and event.widget is not self.root:
            return
        if self._layout_job is not None:
            self.root.after_cancel(self._layout_job)
        # One CTk redraw for a burst of zoom keys or a resize gesture.
        self._layout_job = self.root.after(85, self._fit_layout)

    def _fit_layout(self):
        if self._layout_job is not None:
            self.root.after_cancel(self._layout_job)
            self._layout_job = None
        if self.root.winfo_width() <= 1 or self.root.winfo_height() <= 1:
            return
        dpi = self.root._get_window_scaling()
        zoom, compact, log_height = dashboard_layout(
            self.root.winfo_width() / dpi, self.root.winfo_height() / dpi,
            self.zoom_percent, bool(self.logbox.winfo_manager()))
        self._arrange_sections(compact)
        if log_height and self.logbox.cget("height") != log_height:
            self.logbox.configure(height=log_height)
        if self._scale != zoom:
            self._finish_edit()
            self._scale = zoom
            ctk.set_widget_scaling(zoom / 100)
            self.zoom_label.configure(text=f"{zoom}%")
            self._paint_drop()
        if self._tree_factor != self.content._get_widget_scaling():
            self._apply_treeview_scale()

    def _arrange_sections(self, compact):
        if compact == self._compact:
            return
        self._compact = compact
        for row in range(4):
            self.section_box.grid_rowconfigure(row, weight=int(not compact or row < 2))
        for index, check in enumerate(self.section_buttons.values()):
            row, col = divmod(index, 2 if compact else 1)
            check.grid(row=row, column=col, sticky="w", pady=1)

    def _build_upload(self, panel):
        title, body = panel
        self.clear_button = button(title, "Очистить список", self._clear_items, height=28, width=118)
        self.clear_button.pack(side="right")
        self.open_button = button(title, "+  Добавить JSON", self._choose, height=28, width=126)
        self.open_button.pack(side="right", padx=(0, 8))
        # Keep the actual DnD surface mounted for the lifetime of the
        # window. Only its children (table and scrollbar) come and go.
        self.drop_zone = canvas = tk.Canvas(body, width=1, height=1, highlightthickness=0, bg=BG, cursor="hand2")
        canvas.place(x=0, y=0, relwidth=1, relheight=1)
        canvas.grid_propagate(False)
        canvas.grid_columnconfigure(0, weight=1)
        canvas.grid_rowconfigure(0, weight=1)
        self.queue_view = tree = ttk.Treeview(canvas, columns=("task", "file", "status", "delete"),
                                              show="headings", style="Aurora.Treeview",
                                              height=3, selectmode="browse")
        for key, name in (("task", "Работа"), ("file", "Файл"), ("status", "Состояние"), ("delete", "")):
            tree.heading(key, text=name, anchor="w")
            tree.column(key, anchor="center" if key == "delete" else "w", stretch=key == "file")
        self.queue_scroll = ctk.CTkScrollbar(canvas, command=tree.yview, bg_color=BG)
        tree.configure(yscrollcommand=self.queue_scroll.set)
        tree.bind("<<TreeviewSelect>>", self._queue_selection_changed)
        tree.bind("<ButtonPress-1>", self._row_press)
        tree.bind("<Double-Button-1>", self._row_edit)
        tree.bind("<B1-Motion>", self._row_drag)
        tree.bind("<ButtonRelease-1>", self._row_release)
        tree.bind("<MouseWheel>", self._local_wheel)
        tree.bind("<Delete>", lambda _: self._remove_item())
        tree.bind("<F2>", self._row_edit)
        tree.tag_configure("error", foreground="#fa8383")
        tree.tag_configure("done", foreground=OK)
        tree.tag_configure("current", foreground="#89b8ff")
        canvas.bind("<Configure>", self._paint_drop)
        canvas.bind("<Map>", self._paint_drop)
        canvas.bind("<Enter>", lambda _: self._paint_drop(hover=True))
        canvas.bind("<Leave>", self._paint_drop)
        canvas.bind("<ButtonRelease-1>", lambda _: self._choose() if not self._busy() else None)

    def _paint_drop(self, event=None, *, hover=False):
        canvas = self.drop_zone
        width, height = canvas.winfo_width(), canvas.winfo_height()
        x, y = width / 2, height / 2
        scale = min(height / 100, self.content._get_widget_scaling())
        if scale <= 0.1 or width < 10:
            return
        canvas.delete("all")
        ink = ACCENT if hover else MUTED
        canvas.create_rectangle(1, 1, width - 2, height - 2, outline=ACCENT if hover else "#3a4250",
                                dash=(6, 5), width=max(1, round(scale)))
        for points in (((0, -23), (0, 9)), ((-12, -3), (0, 9), (12, -3)),
                       ((-22, 8), (-22, 21), (22, 21), (22, 8))):
            canvas.create_line([(x + dx * scale, y + dy * scale) for dx, dy in points],
                               fill=ink, width=3 * scale, capstyle="round", joinstyle="round")

    def _build_run_controls(self, panel):
        title, body = panel
        body.grid_columnconfigure(0, weight=1)
        self.progress = ctk.CTkProgressBar(body, height=7, fg_color="#343945", progress_color=TEXT)
        self.progress.set(0)
        self.progress.grid(row=0, column=0, sticky="ew", pady=(2, 0))
        # A long status must never widen both dashboard columns.
        caption = ctk.CTkFrame(body, width=1, height=21, fg_color="transparent")
        caption.grid(row=1, column=0, sticky="ew", pady=(3, 10))
        self.footer_label = ctk.CTkLabel(caption, textvariable=self.footer_text, anchor="w",
                                         width=1, height=21, font=ctk.CTkFont(size=12), text_color=MUTED)
        caption.grid_propagate(False)
        caption.grid_columnconfigure(0, weight=1)
        self.footer_label.grid(row=0, column=0, sticky="ew")
        self.estimate_label = ctk.CTkLabel(caption, textvariable=self.estimate_text, anchor="e",
                                           height=21, font=ctk.CTkFont(size=12), text_color=MUTED)
        self.estimate_label.grid(row=0, column=1, sticky="e", padx=(6, 0))
        tooltip(self.estimate_label, "Оценка по последнему сохранённому JSON и объёму сверки. "
                "При первом запуске учитывается весь текст. Во время ввода учитывается скорость набора.")
        buttons = ctk.CTkFrame(body, fg_color="transparent")
        buttons.grid(row=2, column=0, sticky="ew")
        self.start_button = button(buttons, "Запуск", self._start, fg_color=ACCENT, hover_color="#2563eb",
                                   text_color="#ffffff", text_color_disabled="#ffffff")
        self.pause_button = button(buttons, "Пауза  F8", lambda: self._command("pause"))
        self.resume_button = button(buttons, "Продолжить", lambda: self._command("resume"))
        self.stop_button = button(buttons, "Стоп", lambda: self._command("stop"), hover_color="#9a3540")
        for i, control in enumerate((self.start_button, self.pause_button, self.resume_button, self.stop_button)):
            buttons.grid_columnconfigure(i, weight=(10, 11, 14, 8)[i], uniform="controls")
            control.grid(row=0, column=i, sticky="ew", padx=(6 if i else 0, 0))
        self.section_buttons = {}
        self.section_box = ctk.CTkFrame(body, fg_color="transparent", width=1, height=1)
        self.section_box.grid(row=3, column=0, sticky="nsew", pady=(6, 0))
        body.grid_rowconfigure(3, weight=1)
        self.section_box.grid_columnconfigure((0, 1), weight=1, uniform="sections")
        for key, label in self.sections.items():
            self.section_buttons[key] = self._checkbox(
                self.section_box, label, self.section_vars[key], self._update_controls)
        targets = ctk.CTkFrame(body, fg_color="transparent")
        targets.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        ctk.CTkLabel(targets, text="Окно Авроры", text_color=MUTED).pack(side="left", padx=(0, 10))
        self.refresh_button = button(targets, "↻", self._refresh_windows, height=30,
                                     font=ctk.CTkFont(family="Segoe UI Symbol", size=18))
        self.refresh_button.pack(side="right", padx=(8, 0))
        self.window_combo = ctk.CTkComboBox(targets, values=[], width=120, height=30,
                                            command=self._target_changed, state="readonly",
                                            fg_color=BG, border_color=HOVER, button_color=HOVER,
                                            button_hover_color="#454e60", dropdown_fg_color=PANEL_2)
        self.window_combo.set("Окно не выбрано")
        self.window_combo.pack(side="left", fill="x", expand=True)

    @staticmethod
    def _checkbox(parent, text, variable, command=None):
        return ctk.CTkCheckBox(parent, text=text, variable=variable, command=command, height=23,
                               checkbox_width=18, checkbox_height=18, border_width=2, corner_radius=5,
                               fg_color=ACCENT, hover_color="#2563eb", border_color="#626b7e", text_color=TEXT)

    def _build_settings(self, panel):
        title, body = panel
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(5, weight=1)
        for i, (name, variable, info) in enumerate((
            ("Пауза между действиями, с", self.action_pause, "Задержка после действий интерфейса. На скорость набора текста не влияет."),
            ("Предел ожидания отклика, с", self.timeout, "Сколько ждать результата одного действия, например появления карточки. Затем помощник дополнительно проверит результат до трёх раз. Время на паузе не учитывается."),
        )):
            ctk.CTkLabel(body, text=name, text_color=TEXT).grid(row=i, column=0, sticky="w", pady=(0, 6))
            entry = ctk.CTkEntry(body, width=75, height=30, textvariable=variable, justify="center",
                                 fg_color=BG, border_color=HOVER, border_width=1)
            entry.grid(row=i, column=1, sticky="e", pady=(0, 6))
            self.editable.append(entry)
            hint(body, info).grid(row=i, column=2, padx=(10, 0), pady=(0, 6))
        self.border_button = self._checkbox(body, "Рамка экрана во время выполнения", self.show_border)
        self.error_button = self._checkbox(body, "Приостанавливать при ошибке", self.pause_on_error)
        self.reference_checks_button = self._checkbox(body, "Проверять соответствие классов и методов",
                                                      self.reference_checks, self._reference_checks_changed)
        for i, (check, info) in enumerate((
            (self.error_button, "При ошибке дождаться вашего решения. Если выключить, помощник пропустит проблемную работу. При потере окна или сбое сохранения он всегда остановится на паузе."),
            (self.reference_checks_button, "При отключении неизвестные классы и необъявленные методы вызывают предупреждения. Проверка структуры JSON остаётся обязательной."),
            (self.border_button, "Голубая с белым — идёт работа, оранжевая — восстановление, красная — нужен ответ. Зелёная означает успех и гаснет при движении мыши. При ручной паузе рамка исчезает."),
        ), 2):
            check.grid(row=i, column=0, columnspan=2, sticky="w", pady=2)
            hint(body, info).grid(row=i, column=2, padx=(10, 0))
        self.editable.extend((self.error_button, self.reference_checks_button))
        ctk.CTkLabel(body, text="Скорость набора ≈ 10 символов/с", text_color=MUTED,
                     font=ctk.CTkFont(size=12)).grid(row=6, column=0, columnspan=3, sticky="w")

    def _build_diagnostics(self, panel):
        title, body = panel
        body.grid_columnconfigure(0, weight=1)
        body.grid_rowconfigure(3, weight=1)
        self.helper_button = button(body, "Включить вставку", self._toggle_helper,
                                    height=36, fg_color=ACCENT, hover_color="#2563eb",
                                    text_color="#ffffff", text_color_disabled="#ffffff")
        self.helper_button.grid(row=0, column=0, sticky="ew")
        tooltip(self.helper_button, "Скопируйте текст с помощью Ctrl+C и нажмите Ctrl+V в Авроре. "
                "Если обычная вставка недоступна, помощник наберёт текст с клавиатуры.")
        self.helper_animation = ctk.CTkProgressBar(body, height=3, fg_color="#164e46", progress_color="#7fe4c3",
                                                   mode="indeterminate", indeterminate_speed=0.65)
        checks = ctk.CTkFrame(body, fg_color="transparent")
        checks.grid(row=1, column=0, sticky="ew", pady=(9, 8))
        checks.grid_columnconfigure((0, 1), weight=1, uniform="checks")
        self.navigation_button = button(checks, "Проверить переходы", lambda: self._start(True, queued=False))
        self.queue_button = button(checks, "Проверить очередь", lambda: self._start(True, queued=True))
        self.navigation_button.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.queue_button.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        row = ctk.CTkFrame(body, fg_color="transparent")
        row.grid(row=2, column=0, sticky="ew", pady=(0, 4))
        ctk.CTkLabel(row, text="Предпросмотр JSON", text_color=MUTED, height=24,
                     font=ctk.CTkFont(size=12, weight="bold")).pack(side="left")
        self.expand_button = button(row, "⤢", self._full_preview, height=24, fg_color="transparent",
                                    font=ctk.CTkFont(family="Segoe UI Symbol", size=17))
        self.expand_button.pack(side="right")
        box = self._textbox(body, height=54, size=12)
        box.grid(row=3, column=0, sticky="nsew")
        self.preview = box._textbox
        self._show_document(None)
