"""Run an import or navigation check without the Tk window.

Same engine as the GUI (ImportController + WindowsBackend); the journal is
printed and written to a file so a run can be followed and diagnosed from a
terminal. The user still must not touch mouse and keyboard during a run.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import time

from .model import load_document
from .runtime import ImportController, ImportRequest, RunControl, RunState, Timings

SECTIONS = {"method": "Метод решения", "algorithm": "Алгоритм", "source": "Исходный код", "tests": "Тестирование"}
PROGRESS_SECTIONS = {**SECTIONS, "preflight": "Проверка цели", "navigation": "Проверка переходов", "save": "Сохранение"}
STATE_LABELS = {RunState.COMPLETED: "Завершено", RunState.STOPPED: "Остановлено", RunState.FAILED: "Ошибка"}


def default_sections(document) -> tuple[str, ...]:
    sections = [key for key, name in (("method", "method2"), ("algorithm", "algo2")) if not hasattr(document, "raw") or name in document.raw]
    if document.files is not None:
        sections.append("source")
    if document.tests is not None:
        sections.append("tests")
    return tuple(sections)


def describe(progress) -> str:
    counter = f" [{progress.current}/{progress.total}]" if progress.current is not None and progress.total else ""
    return f"{PROGRESS_SECTIONS.get(progress.section, progress.section)} — {progress.action}{counter}"


def run(path, task_label, *, sections=None, resume=False, fix=False, navigation=False, log_path=None,
        timings: Timings | None = None, out=print) -> int:
    result = load_document(path)
    if not result.ok:
        for diagnostic in result.diagnostics:
            if diagnostic.severity == "error":
                out(f"JSON: {diagnostic.path}: {diagnostic.message}")
        return 2
    from .native_input import NativeInput
    from .windows_backend import create_windows_backend
    windows = NativeInput(RunControl(), Timings(), lambda: None).target_windows()
    if len(windows) != 1:
        out(f"Нужно ровно одно окно оригинальной Авроры, найдено {len(windows)}.")
        return 2
    document = result.document
    chosen = tuple(sections) if sections else default_sections(document)
    unknown = set(chosen) - set(SECTIONS)
    if unknown:
        out(f"Неизвестные разделы: {', '.join(sorted(unknown))}")
        return 2
    request = ImportRequest(document, windows[0], task_label, chosen, timings or Timings(),
                            resume=resume or fix, fix=fix)
    log = Path(log_path) if log_path else None
    if log is not None:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("", encoding="utf-8")

    def write(line: str):
        stamped = f"{datetime.now():%H:%M:%S} {line}"
        out(stamped)
        if log is not None:
            with log.open("a", encoding="utf-8") as handle:
                handle.write(stamped + "\n")

    mode = "проверка переходов" if navigation else (
        "исправление по JSON" if fix else ("продолжение импорта" if resume else "импорт"))
    write(f"Старт: {mode}; разделы {', '.join(SECTIONS[s] for s in chosen)}; файл {path}")
    controller = ImportController(create_windows_backend)
    controller.start(request, navigation_only=navigation)
    final = None
    last_verified = None
    try:
        while True:
            for event in controller.drain_events():
                if event.message:
                    write(event.message)
                if event.progress is not None:
                    text = describe(event.progress)
                    if not event.progress.verified:
                        write(text)
                    elif text != last_verified:
                        write("Подтверждено: " + text)
                        last_verified = text
                if event.result is not None:
                    final = event.result
            if final is not None and not controller.alive:
                break
            time.sleep(0.2)
    except KeyboardInterrupt:
        write("Остановка по Ctrl+C: ввод прерывается между действиями.")
        controller.stop()
        controller.join(30)
        for event in controller.drain_events():
            if event.result is not None:
                final = event.result
    if final is None:
        write("Итог не получен.")
        return 1
    boundary = describe(final.last_verified) if final.last_verified else "подтверждённых действий нет"
    partial = "Возможен частичный ввод." if final.partial else "Движок не сообщает о частичном вводе."
    write(f"{STATE_LABELS.get(final.status, str(final.status))}: {final.message}")
    for warning in final.warnings:
        write(warning)
    write(f"Граница сверки: {boundary}. {partial}")
    return 0 if final.status == RunState.COMPLETED else 1
