"""Проверяемый прототип клавиатурного ввода; не подключён к живому импорту.

Порт отвечает за UIA-контекст, реальный фокус и свежесть. Этот слой не ищет
окна, не выбирает работу, не меняет раскладку, не читает/пишет clipboard.
"""

from dataclasses import dataclass, replace
from threading import Event
from time import monotonic, sleep
from typing import Protocol


CHARACTER_PAUSE_SECONDS = 0.11


@dataclass(frozen=True)
class EditState:
    target: str
    field: str
    runtime_id: tuple[int, ...]
    text: str
    safe: bool


class EditPort(Protocol):
    """Все вызовы должны иметь конечное время ожидания внутри адаптера.

    read возвращает именно редакторский текст, а не HTML из хранилища.
    safe подтверждает окно, работу, видимость, активный раздел, фокус,
    отсутствие модального окна/ручного вмешательства.
    send_literal передаёт обычные клавиши, никогда вставку из буфера.
    blur фиксирует штатным событием; commit проверяет вызывающий адаптер.
    """

    def read(self) -> EditState: ...
    def send_literal(self, character: str) -> None: ...
    def blur(self) -> None: ...


class InputStopped(RuntimeError):
    pass


class InputOutcomeUnknown(RuntimeError):
    """Возможен частичный ввод. Создание/ввод автоматически не повторяется."""


def literal_key(character: str) -> str:
    """Экранировать ОДИН символ для грамматики pywinauto send_keys.

    Строка из JSON не должна становиться управляющими сочетаниями клавиш.
    Многострочный ввод требует отдельного textarea-сценария и пока отклонён.
    """
    if not isinstance(character, str) or len(character) != 1:
        raise ValueError("Ожидается один символ")
    if ord(character) < 32 or 0x7F <= ord(character) < 0xA0 or 0xD800 <= ord(character) <= 0xDFFF:
        raise ValueError("Управляющие символы и surrogate не поддерживаются")
    if character in "+^%~{}()":
        return "{" + character + "}"
    return character


def pywinauto_send_literal(character: str) -> None:
    """Кандидат native-порта, на оригинале пока НЕ проверен.

    Зависимость импортируется только при явном вызове. VK_PACKET передаёт
    Unicode-клавиши; применимость к Qt WebView должна быть доказана отдельно.
    Документация: https://pywinauto.readthedocs.io/en/latest/code/pywinauto.keyboard.html
    """
    keys = literal_key(character)
    from pywinauto.keyboard import send_keys

    send_keys(keys, with_spaces=True, turn_off_numlock=False, vk_packet=True)


def fill_empty_edit(
    port: EditPort,
    expected: EditState,
    text: str,
    *,
    cancel: Event | None = None,
    timeout: float = 2.0,
    poll_interval: float = 0.05,
) -> EditState:
    """Сначала проверить весь текст, затем набрать пустое поле и вызвать blur.

    После каждой отправленной клавиши обязательная пауза 0,11 с, включая
    последнюю перед blur. Это отдельное ожидание, не poll_interval чтения.
    Ожидание только читает; никакой повторной отправки символа после таймаута.
    Даже успешный результат подтверждает только текст ДО blur. Контроль
    структуры и фиксации после blur остаётся обязанностью ObjectAdapter.
    """
    if not isinstance(text, str):
        raise TypeError("Ожидается строка")
    for character in text:
        literal_key(character)
    if timeout <= 0 or poll_interval < 0:
        raise ValueError("Неверные параметры ожидания")
    if expected.text != "" or not expected.safe:
        raise InputStopped("Нужно подтверждённое пустое поле")

    def checked_read(prefix: str) -> EditState:
        if cancel is not None and cancel.is_set():
            raise InputStopped("Остановлено пользователем; возможен частичный ввод")
        actual = port.read()
        if not actual.safe or (actual.target, actual.field, actual.runtime_id) != (
            expected.target, expected.field, expected.runtime_id
        ):
            raise InputStopped("Изменился фокус, работа или дерево; возможен частичный ввод")
        if actual.text != prefix:
            raise InputStopped("Текст изменился вне ожидаемого действия; возможен частичный ввод")
        return actual

    current = checked_read("")
    prefix = ""
    for character in text:
        checked_read(prefix)
        try:
            port.send_literal(character)
        except Exception as exc:
            raise InputOutcomeUnknown("Результат клавиши неизвестен; не повторять ввод") from exc
        if cancel is None:
            sleep(CHARACTER_PAUSE_SECONDS)
        elif cancel.wait(CHARACTER_PAUSE_SECONDS):
            raise InputStopped("Остановлено пользователем; возможен частичный ввод")
        wanted = prefix + character
        deadline = monotonic() + timeout
        while True:
            if cancel is not None and cancel.is_set():
                raise InputStopped("Остановлено пользователем; возможен частичный ввод")
            actual = port.read()
            if not actual.safe or (actual.target, actual.field, actual.runtime_id) != (
                current.target, current.field, current.runtime_id
            ):
                raise InputStopped("Изменился контекст во время ввода")
            if actual.text == wanted:
                current = actual
                break
            if actual.text != prefix:
                raise InputStopped("Неожиданный результат клавиши; возможен частичный ввод")
            if monotonic() >= deadline:
                raise InputOutcomeUnknown("Чтение не подтвердило клавишу; не повторять ввод")
            sleep(min(poll_interval, max(0, deadline - monotonic())))
        prefix = wanted
    checked_read(text)
    try:
        port.blur()
    except Exception as exc:
        raise InputOutcomeUnknown("Результат фиксации неизвестен; не повторять ввод") from exc
    return replace(current, safe=False)  # после blur прежний фокус уже недействителен
