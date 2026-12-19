"""Avrora Helper: если Аврора заблокировала вставку Ctrl+V, набирает текст из
буфера обмена обычными нажатиями клавиш.

Ввод - только настоящие клавиши раскладки через SendInput (модуль keys.py);
pynput используется лишь как слушатель клавиатуры (Ctrl+V и стоп-клавиши).
Чистая логика проверяется офлайн-тестами; pynput/pyperclip грузятся при работе.
"""
import ctypes
import argparse
from pathlib import Path
import threading
import time
import unicodedata

if __package__:
    from . import keys
else:
    import keys

shutdown_event = threading.Event()

# ----------------------------------------------------------------- настройки
CLIPBOARD_CHECK_INTERVAL = 0.2
CHECK_DELAY = 0.1            # задержка перед проверкой буфера после Ctrl+V

# Темп и лимиты - профили в keys.py (PROFILES). Профиль выбирается здесь: "fast" | "safe".
SPEED = "max"   # "max" (~0,1 с/символ) | "fast" | "safe"

# Клавиши экстренной остановки ввода (физические; синтетические игнорируются).
# Alt/Pause — только прерывают набор текста. Esc — завершает программу полностью.
# Ctrl+Alt+V / Ctrl+Alt+B не использовать: это сочетания-триггеры детектора.
STOP_KEY_NAMES = ("alt", "pause")
VK_STOP = {0x12: "Alt", 0xA4: "Alt", 0xA5: "Alt",   # VK_MENU / LMENU / RMENU
           0x13: "Pause"}
VK_EXIT = 0x1B  # Esc — полное завершение процесса
VK_V = 0x56

AUTOCLOSE_OPENERS = "([{'\""   # closebrackets CodeMirror автозакрывает эти символы
GUARD_BRACKETS = True           # временная буква справа от курсора (см. plan_keys)
SENTINEL = "x"                  # шаг-метка; жмётся клавиша X текущей раскладки (x/ч)
KEEP_INDENT = True              # ведущие пробелы/табы строк набираются буквально
STRIP_TRAILING_NEWLINES = True  # хвостовые \n буфера не набираются


# ------------------------------------------------------ нормализация текста
_NEWLINES = ("\r\n", "\r", " ", " ", "\x85")


def normalize_text(text: str) -> str:
    """Приводит текст буфера к тому, что можно набрать клавишами.

    * \\r\\n, \\r, U+2028/2029, NEL -> \\n (иначе двойной перенос);
    * неразрывные и прочие «пробелы» категории Zs (U+00A0, U+202F, U+3000 ...) -> ' ';
    * невидимые Cf (U+200B, U+FEFF, мягкий перенос, bidi-метки) и прочие
      управляющие символы, кроме \\n и \\t, удаляются;
    * пробелы/табы в конце строк убираются (последняя строка не трогается);
    * хвостовые переводы строки в конце текста убираются (STRIP_TRAILING_NEWLINES).
    Пустые строки сохраняются, табы остаются табами.
    """
    for nl in _NEWLINES:
        text = text.replace(nl, "\n")
    out = []
    for ch in text:
        if ch in "\n\t ":
            out.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat == "Zs":
            out.append(" ")
        elif cat in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"):
            continue
        else:
            out.append(ch)
    lines = "".join(out).split("\n")
    lines = [ln.rstrip(" \t") for ln in lines[:-1]] + lines[-1:]
    result = "\n".join(lines)
    if STRIP_TRAILING_NEWLINES:
        result = result.rstrip("\n")
    return result


# ----------------------------------------------------------- план нажатий
# Шаг: ("char", "a") - символ раскладки; ("key", ("shift", "end")) - аккорд.
def plan_keys(text: str, guard: bool = None, keep_indent: bool = None):
    """Строит список нажатий для уже нормализованного текста.

    Для каждой строки после первой: Enter, затем Home, Shift+End, Delete -
    стираем автоотступ CodeMirror на новой пустой строке, затем строка набирается
    буквально (ведущие пробелы - клавишей Пробел, табы - клавишей Tab).
    Строка с любым из ([{'" набирается так: 'x', Left, <строка>, Delete: слово
    справа от курсора блокирует автопару скобок/кавычек, затем 'x' удаляется;
    Enter всегда нажимается в конце строки. Первая строка набирается там, где
    стоит курсор (без Home), поэтому Left, а не Home.
    """
    guard = GUARD_BRACKETS if guard is None else guard
    keep_indent = KEEP_INDENT if keep_indent is None else keep_indent
    steps = []
    for index, line in enumerate(text.split("\n")):
        if index:
            steps.append(("key", ("enter",)))
            steps.append(("key", ("home",)))
            steps.append(("key", ("shift", "end")))
            steps.append(("key", ("delete",)))
        if not keep_indent:
            line = line.lstrip(" \t")
        guarded = guard and any(c in line for c in AUTOCLOSE_OPENERS)
        if guarded:
            steps.append(("sentinel", SENTINEL))
            steps.append(("key", ("left",)))
        for ch in line:
            steps.append(("key", ("tab",)) if ch == "\t" else ("char", ch))
        if guarded:
            steps.append(("key", ("delete",)))
    return steps


def describe_plan(steps) -> str:
    """Компактная запись плана для тестов и отладки."""
    parts = []
    for kind, value in steps:
        parts.append(value if kind in ("char", "sentinel") else "<" + "+".join(value) + ">")
    return "".join(parts)


# --------------------------------------------------------------- состояние
cached_clipboard = ""
ctrl_pressed = False
v_down = False
stop_event = threading.Event()
_job_lock = threading.Lock()
busy = False  # идёт ожидание или набор: только тогда стоп-клавиша что-то значит


def say(message):
    """print, не падающий на консоли без поддержки кириллицы."""
    try:
        print(message)
    except UnicodeEncodeError:
        print(message.encode("ascii", "replace").decode("ascii"))


def key_vk(key):
    vk = getattr(key, "vk", None)
    if vk is None:
        vk = getattr(getattr(key, "value", None), "vk", None)
    return vk


def is_stop_event(key, injected: bool) -> bool:
    """Физическая стоп-клавиша; синтетические нажатия (LLKHF_INJECTED) игнорируются."""
    return (not injected) and (key_vk(key) in VK_STOP or key_vk(key) == VK_EXIT)


def clipboard_monitor():
    """Фоновый мониторинг буфера обмена"""
    import pyperclip
    global cached_clipboard
    while not shutdown_event.is_set():
        try:
            current = pyperclip.paste()
            if current and current != cached_clipboard:
                cached_clipboard = current
                print(f"[буфер] сохранён ({len(current)} символов)")
        except Exception:
            pass
        shutdown_event.wait(CLIPBOARD_CHECK_INTERVAL)


def type_text(text: str, api=None, stop=None, sleep=None):
    """Нормализует, проверяет набираемость и набирает; возвращает (нажатий, остановлено)."""
    stop = stop or stop_event
    text = normalize_text(text)
    try:
        api = api or keys.WinApi()
        actions = keys.resolve_plan(plan_keys(text), api)   # ошибка здесь - ничего не нажато
        started = time.perf_counter()
        done, stopped = keys.KeyTyper(api, stop, profile=keys.PROFILES[SPEED], sleep=sleep).run(actions)
        elapsed = time.perf_counter() - started
    except keys.TypingError as e:
        say(f"[ошибка] {e}")
        return 0, False
    except Exception as e:
        say(f"[ошибка] {e}")
        return 0, False
    if stopped:
        say(f"[СТОП] ввод прерван клавишей остановки: {done} из {len(actions)} нажатий; "
              f"все клавиши отпущены. Проверьте поле: у курсора мог остаться временный символ.")
    else:
        say(f"[ok] введено {len(text)} символов ({len(actions)} действий) за {elapsed:.1f} с, "
            f"{elapsed / max(1, len(text)):.3f} с/символ")
    return done, stopped


def delayed_type(text: str):
    """Ждёт отпускания Ctrl, потом вводит. Одновременно - только одно задание."""
    global busy
    if not _job_lock.acquire(blocking=False):
        print("[!] Уже идёт ввод, пропущено")
        return
    busy = True
    try:
        while ctrl_pressed and not stop_event.is_set():
            stop_event.wait(0.05)
        if not stop_event.wait(0.2):
            type_text(text)
        else:
            print("[СТОП] ввод отменён до начала")
    finally:
        busy = False
        _job_lock.release()


def check_and_paste():
    """Проверяет буфер после Ctrl+V и вставляет, если Аврора не справилась"""
    import pyperclip
    time.sleep(CHECK_DELAY)
    if shutdown_event.is_set():
        return
    try:
        current_buffer = pyperclip.paste()
    except Exception:
        current_buffer = ""

    if not current_buffer or current_buffer != cached_clipboard:
        print("[?] Буфер очищен/изменён - Аврора не справилась")
        print(f"[>] Автоматический ввод из кэша ({len(cached_clipboard)} символов)")
        if cached_clipboard:
            threading.Thread(target=delayed_type, args=(cached_clipboard,), daemon=True).start()
        else:
            print("[!] Кэш пуст - нечего вводить")
    else:
        print("[ok] Аврора вставила сама - пропускаем")


def on_paste():
    if shutdown_event.is_set():
        return
    if not cached_clipboard:
        print("[!] Кэш пуст - сначала скопируйте текст")
        return
    if not busy:
        stop_event.clear()
    print("[Ctrl+V] обнаружен - проверяем буфер...")
    threading.Thread(target=check_and_paste, daemon=True).start()


def on_press(key, injected=False):
    global ctrl_pressed, v_down
    if injected:       # собственный ввод скрипта (и чужие синтетические события)
        return
    vk = key_vk(key)
    if vk == VK_EXIT:  # Esc — завершить процесс полностью
        shutdown_event.set()
        stop_event.set()
        return False
    if is_stop_event(key, injected):  # Alt, Pause — экстренная остановка ввода
        if busy:
            stop_event.set()
        return
    if key in _ctrl_keys():
        ctrl_pressed = True
    if ctrl_pressed and key_vk(key) == VK_V and not v_down:   # автоповтор не считаем
        v_down = True
        on_paste()


def on_release(key, injected=False):
    global ctrl_pressed, v_down
    if injected:
        return
    if key in _ctrl_keys():
        ctrl_pressed = False
    if key_vk(key) == VK_V:
        v_down = False


def _ctrl_keys():
    from pynput.keyboard import Key
    return (Key.ctrl_l, Key.ctrl_r, Key.ctrl)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stop-file", type=Path)
    args = parser.parse_args()
    from pynput import keyboard
    try:
        # Таймер Windows по умолчанию 15,6 мс округляет каждую паузу вверх.
        ctypes.WinDLL("winmm").timeBeginPeriod(1)
    except Exception:
        pass
    print("=" * 60)
    print("Avrora Helper - перехват Ctrl+V")
    print("=" * 60)
    print("Ctrl+V - обычная вставка; если Аврора очистит буфер, скрипт наберёт текст сам")
    prof = keys.PROFILES[SPEED]
    print(f"Темп: профиль {SPEED}; символ держится {int(prof.hold[0]*1000)}-{int(prof.hold[1]*1000)} мс, "
          f"не более {prof.windows[0][1]} считаемых нажатий/с и {prof.windows[1][1]} за {prof.windows[1][0]:g} с; "
          "ввод - клавишами раскладки (без Unicode)")
    print("Отступы: автоотступ редактора стирается, строки набираются буквально")
    print("СТОП ввода: Alt (любой) или Pause - прерывают набор; Esc - завершает программу полностью")
    print("Ctrl+C в консоли - выход")
    print("=" * 60)
    threading.Thread(target=clipboard_monitor, daemon=True).start()
    with keyboard.Listener(on_press=on_press, on_release=on_release) as listener:
        try:
            while listener.is_alive() and not shutdown_event.wait(0.1):
                if args.stop_file is not None and args.stop_file.exists():
                    break
        except KeyboardInterrupt:
            print("\nЗавершено")
        finally:
            shutdown_event.set()
            stop_event.set()
            listener.stop()
            # Let an active typing job release its keys before Python exits.
            if _job_lock.acquire(timeout=3.0):
                _job_lock.release()


if __name__ == "__main__":
    main()
