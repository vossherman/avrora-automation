"""Ввод настоящими клавишами раскладки через SendInput (vk + scan code).

Самодостаточный модуль (логика адаптирована из client-automation/native_input.py
и human_input.py). KEYEVENTF_UNICODE, kb.type и вставка НЕ используются:
символ либо набирается клавишей (с Shift) в одной из установленных раскладок,
либо план отвергается до первого нажатия.

Платформенный слой (WinApi) отделён от логики: тесты подставляют FakeApi.
"""
import ctypes
import random
import threading
import time
from dataclasses import dataclass

# ----------------------------------------------------------------- темп
# Детектор Авроры (DSUId.min.js ~7905-7967) считает только события keypress
# (символы, Enter; Tab считаем на всякий случай), причём подряд идущие
# одинаковые keyCode считаются как один. Закрытие: >11 в секундной корзине,
# среднее по 10 корзинам >9, либо >50 keyup, пришедших <=1 мс после keydown.
# Shift/Home/End/Delete/стрелки/переключение раскладки keypress не дают.
@dataclass(frozen=True)
class Profile:
    name: str
    hold: tuple          # удержание символа (с)
    gap: tuple           # пауза после символа
    lead: tuple          # модификатор вниз -> основная клавиша
    lag: tuple           # основная вверх -> модификатор вверх
    svc_hold: tuple      # удержание служебной клавиши (Home/End/Delete/Left/Shift+End)
    svc_gap: tuple       # пауза после служебной клавиши
    enter_pause: tuple   # после Enter: редактор ставит автоотступ
    switch_settle: tuple  # после смены раскладки
    windows: tuple       # ((окно с, максимум), ...) скользящие
    count_all: bool      # True: считать каждое keydown (осторожный профиль)


PROFILES = {
    # Прежнее поведение: каждое нажатие (включая Shift) считается, <=8/с и 70/10 с.
    "safe": Profile("safe", (0.05, 0.095), (0.03, 0.12), (0.03, 0.05), (0.02, 0.035),
                    (0.05, 0.095), (0.03, 0.12), (0.15, 0.40), (0.15, 0.45),
                    ((1.0, 8), (10.0, 70)), True),
    # Считаются только keypress-символы (с схлопыванием повторов): <=10 за любую
    # 1 с (корзина >11 закрывает) и <=85 за любые 10 с (среднее 8,5 < 9).
    "fast": Profile("fast", (0.035, 0.075), (0.015, 0.05), (0.015, 0.04), (0.015, 0.04),
                    (0.025, 0.05), (0.02, 0.06), (0.05, 0.20), (0.05, 0.15),
                    ((1.0, 10), (10.0, 85)), False),
    # Живой замер 2026-11-21 (speed_test.py): ровные 10 символов/с 20 с подряд
    # Аврору не закрывают; закрывают рывки >11 символов в одну секунду (неровный
    # t100 вылетел за 1,5 с). Среднее "по 10 корзинам" включает только что
    # обнулённую, поэтому реальный порог - больше 10/с. Почти ровный темп у
    # предела: <=10 за любую 1 с, <=88 за любые 9 с (~9,8/с), без пачек.
    "max": Profile("max", (0.035, 0.06), (0.02, 0.045), (0.015, 0.03), (0.015, 0.03),
                   (0.025, 0.045), (0.015, 0.04), (0.05, 0.12), (0.05, 0.12),
                   ((1.0, 10), (9.0, 88)), False),
}
SPEED = "max"   # "max" | "fast" | "safe"
MIN_HOLD = 0.02  # ни одно удержание короче 20 мс

VK = {"shift": 0x10, "ctrl": 0x11, "alt": 0x12, "enter": 0x0D, "tab": 0x09,
      "home": 0x24, "end": 0x23, "delete": 0x2E, "left": 0x25}
# Без KEYEVENTF_EXTENDEDKEY `code` превращается в клавишу цифровой панели.
EXTENDED = frozenset({0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E})
VK_X = 0x58          # клавиша X: буква и в латинской (x), и в русской (ч) раскладке
VK_CAPITAL = 0x14
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP = 0x1, 0x2


class TypingError(Exception):
    """Ввод невозможен/остановлен по ошибке; сообщение понятно пользователю."""


class UntypeableError(TypingError):
    pass


class Stopped(Exception):
    """Внутренний сигнал остановки (не ошибка)."""


# --------------------------------------------------------- клавиша раскладки
@dataclass(frozen=True)
class KeyStroke:
    layout: int
    vk: int
    modifiers: tuple  # из ("shift", "ctrl", "alt"), в порядке нажатия


def keystroke_from_scan(layout, scan):
    """Разбор результата VkKeyScanEx; None - не обычный человеческий аккорд."""
    if scan is None or scan == -1 or scan == 0xFFFF:
        return None
    vk, state = scan & 0xFF, (scan >> 8) & 0xFF
    if vk in (0, 0xFF):
        return None
    mods = {0: (), 1: ("shift",), 6: ("ctrl", "alt"), 7: ("ctrl", "alt", "shift")}.get(state)
    if mods is None:
        return None
    return KeyStroke(layout, vk, mods)


def choose_keystroke(char, current, layouts, scan):
    """Текущая раскладка в приоритете (минимум переключений), затем остальные."""
    for layout in [current] + [l for l in layouts if l != current]:
        result = scan(char, layout)
        stroke = keystroke_from_scan(layout, result) if result is not None else None
        if stroke is not None:
            return stroke
    return None


@dataclass(frozen=True)
class Action:
    char: object      # символ для сообщений или None
    stroke: object = None       # KeyStroke
    modifiers: tuple = ()       # для именованных клавиш
    vk: int = 0
    sentinel: bool = False      # временная клавиша X текущей раскладки


def check_chord(modifiers, vk):
    if "ctrl" in modifiers and "alt" in modifiers and vk in (0x56, 0x42):
        raise TypingError("Сочетание Ctrl+Alt+V/B закрывает клиент; ввод не начат.")


def resolve_plan(steps, api):
    """Превращает шаги плана в клавиши ДО первого нажатия.

    steps: ("char", c) | ("sentinel", c) | ("key", ("shift", "end")).
    Символ, который нельзя набрать ни в одной установленной раскладке (или
    только через мёртвую клавишу), даёт UntypeableError; ничего не нажато.
    """
    layouts, current = api.layouts(), api.foreground_layout()
    out = []
    for kind, value in steps:
        if kind == "char":
            stroke = choose_keystroke(value, current, layouts, api.scan)
            if stroke is None:
                raise UntypeableError(
                    f"Символ «{value}» (U+{ord(value):04X}) нельзя набрать клавишей ни в одной "
                    "установленной раскладке Windows; ввод не начат.")
            check_chord(stroke.modifiers, stroke.vk)
            current = stroke.layout
            out.append(Action(value, stroke=stroke))
        elif kind == "sentinel":
            # Клавиша X текущей раскладки: слово справа от курсора, переключать не нужно.
            out.append(Action(value, stroke=KeyStroke(current, VK_X, ()), sentinel=True))
        else:
            *mods, last = value
            check_chord(tuple(mods), VK[last])
            out.append(Action(None, modifiers=tuple(mods), vk=VK[last]))
    if api.caps_lock_on() and any(a.stroke and a.char and a.char.isalpha() for a in out):
        raise TypingError("Включён CapsLock: регистр букв был бы перевёрнут. Выключите и повторите; ввод не начат.")
    return out


# ------------------------------------------------------------- исполнитель
class KeyTyper:
    def __init__(self, api, stop: threading.Event, *, profile=None, sleep=None,
                 clock=time.monotonic, rng=random):
        self.api, self.stop = api, stop
        self.profile = profile or PROFILES[SPEED]
        self._raw_sleep = sleep or (lambda s: self.stop.wait(s))
        self.clock, self.rng = clock, rng
        self.held = []
        self.stamps = []
        self.last_code = None   # как _lastCode детектора: меняется только новым keypress

    def _u(self, pair):
        return self.rng.uniform(*pair)

    def _sleep(self, seconds):
        self._raw_sleep(seconds)
        if self.stop.is_set():
            raise Stopped()

    def _rate(self, count, offset=0.0):
        """Подождать, пока в обоих скользящих окнах найдётся место для count
        считаемых нажатий, которые произойдут через offset секунд."""
        if count <= 0:
            return
        eff = self.clock() + offset
        windows = self.profile.windows
        while self.stamps and eff - self.stamps[0] > windows[-1][0]:
            self.stamps.pop(0)
        delay = 0.0
        for window, limit in windows:
            inside = [s for s in self.stamps if eff - s < window]
            over = len(inside) + count - limit
            if over > 0:
                delay = max(delay, inside[over - 1] + window - eff)
        if delay > 0:
            self._sleep(delay)
        self.stamps.extend([eff + delay] * count)

    def _down(self, vk):
        self.held.append(vk)
        self.api.send_key(vk, True)

    def _up(self, vk):
        if vk in self.held:
            self.held.remove(vk)
        self.api.send_key(vk, False)

    def release_all(self):
        while self.held:
            vk = self.held[-1]
            try:
                self._up(vk)
            except Exception:
                if vk in self.held:
                    self.held.remove(vk)

    def _tap(self, modifiers, vk, code=None):
        """Аккорд. code - keyCode keypress, если клавиша даёт символ (иначе None)."""
        p = self.profile
        check_chord(modifiers, vk)
        if not self.held:
            for key in (0x10, 0x11, 0x5B, 0x5C):  # Shift/Ctrl/Win, удерживаемые пользователем
                if self.api.async_pressed(key):
                    raise TypingError("Пользователь удерживает Shift/Ctrl/Win; ввод остановлен.")
        service = code is None
        leads = [self._u(p.lead) for _ in modifiers]
        hold = max(MIN_HOLD, self._u(p.svc_hold if service else p.hold))
        lags = [self._u(p.lag) for _ in modifiers]
        counted = False
        if p.count_all:
            self._rate(len(modifiers) + 1)
        else:
            counted = code is not None and code != self.last_code
            if code is not None:
                self.last_code = code
            if counted:
                self._rate(1, offset=sum(leads))
        try:
            for name, lead in zip(modifiers, leads):
                self._down(VK[name])
                self._sleep(lead)
            self._down(vk)
            if counted:
                self.stamps[-1] = self.clock()   # фактический момент keypress
            self._sleep(hold)
            self._up(vk)
            for name, lag in zip(reversed(modifiers), reversed(lags)):
                self._sleep(lag)
                self._up(VK[name])
        except BaseException:
            self.release_all()
            raise

    def _await_layout(self, predicate, seconds=1.0):
        deadline = self.clock() + seconds
        while True:
            if predicate(self.api.foreground_layout()):
                return True
            if self.clock() >= deadline:
                return False
            self._sleep(0.05)

    def switch_layout(self, target):
        """Как человек (хоткей раскладки); запрос системе - запасной вариант."""
        self.release_all()
        if self.api.foreground_layout() == target:
            return
        hotkey = self.api.toggle_hotkey()   # ("alt", "shift") или ("ctrl", "shift")
        if hotkey:
            for _ in range(max(1, len(self.api.layouts()))):
                before = self.api.foreground_layout()
                self._tap(tuple(hotkey[:-1]), VK[hotkey[-1]])
                if not self._await_layout(lambda l: l != before):
                    break
                if self.api.foreground_layout() == target:
                    self._sleep(self._u(self.profile.switch_settle))
                    return
        self.api.request_layout(target)    # WM_INPUTLANGCHANGEREQUEST, не клавиша
        if not self._await_layout(lambda l: l == target):
            raise TypingError("Не удалось переключить раскладку клавиатуры; ввод остановлен.")
        self._sleep(self._u(self.profile.switch_settle))

    def run(self, actions):
        """Возвращает (выполнено, остановлено). Ошибки -> TypingError."""
        p = self.profile
        done = 0
        try:
            for action in actions:
                if self.stop.is_set():
                    return done, True
                if action.stroke is not None:
                    st = action.stroke
                    if st.layout != self.api.foreground_layout():
                        self.switch_layout(st.layout)
                    # keyCode: символ; временная клавиша X - отдельный код на раскладку
                    code = ("sentinel", st.layout) if action.sentinel else action.char
                    self._tap(st.modifiers, st.vk, code)
                    gap = p.gap
                else:
                    code = None
                    if not action.modifiers:
                        code = {VK["enter"]: "\n", VK["tab"]: "\t"}.get(action.vk)
                    self._tap(action.modifiers, action.vk, code)
                    gap = p.gap if code is not None else p.svc_gap
                done += 1
                if code == "\n":
                    self._sleep(self._u(p.enter_pause))
                self._sleep(self._u(gap))
            return done, False
        except Stopped:
            return done, True
        finally:
            self.release_all()


# ---------------------------------------------------------------- Windows
class WinApi:
    """Тонкая обёртка над user32; создаётся только в Windows."""

    def __init__(self):
        from ctypes import wintypes
        self.user32 = u = ctypes.WinDLL("user32", use_last_error=True)
        size_t = ctypes.c_size_t

        class KeyboardInput(ctypes.Structure):
            _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", size_t)]

        class MouseInput(ctypes.Structure):  # нужен для правильного размера union
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", size_t)]

        class HardwareInput(ctypes.Structure):
            _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

        class Union(ctypes.Union):
            _fields_ = [("ki", KeyboardInput), ("mi", MouseInput), ("hi", HardwareInput)]

        class Input(ctypes.Structure):
            _anonymous_ = ("u",)
            _fields_ = [("type", wintypes.DWORD), ("u", Union)]

        self.Input, self.KeyboardInput = Input, KeyboardInput
        u.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int)
        u.SendInput.restype = wintypes.UINT
        u.GetKeyboardLayout.restype = ctypes.c_void_p
        u.GetKeyboardLayout.argtypes = (wintypes.DWORD,)
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.c_void_p)
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        u.VkKeyScanExW.argtypes = (wintypes.WCHAR, ctypes.c_void_p)
        u.VkKeyScanExW.restype = ctypes.c_short
        u.MapVirtualKeyExW.argtypes = (wintypes.UINT, wintypes.UINT, ctypes.c_void_p)
        u.MapVirtualKeyExW.restype = wintypes.UINT
        u.GetKeyboardLayoutList.argtypes = (ctypes.c_int, ctypes.c_void_p)
        u.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p)

    def foreground_layout(self):
        u = self.user32
        thread = u.GetWindowThreadProcessId(u.GetForegroundWindow(), None)
        return int(u.GetKeyboardLayout(thread) or 0)

    def layouts(self):
        u = self.user32
        count = u.GetKeyboardLayoutList(0, None)
        buffer = (ctypes.c_void_p * max(count, 1))()
        count = u.GetKeyboardLayoutList(count, buffer)
        return tuple(int(item or 0) for item in buffer[:count])

    def scan(self, char, layout):
        """VkKeyScanExW; -1 - нет клавиши, None - мёртвая клавиша."""
        if len(char.encode("utf-16-le", errors="surrogatepass")) != 2:
            return -1
        result = self.user32.VkKeyScanExW(char, layout)
        if result == -1:
            return -1
        if self.user32.MapVirtualKeyExW(result & 0xFF, 2, layout) & 0x80000000:
            return None
        return result & 0xFFFF

    def send_key(self, vk, down):
        scan = self.user32.MapVirtualKeyExW(vk, 0, self.foreground_layout()) & 0xFF
        flags = (0 if down else KEYEVENTF_KEYUP) | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED else 0)
        event = self.Input(type=1, ki=self.KeyboardInput(vk, scan, flags, 0, 0))
        if self.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(self.Input)) != 1:
            raise TypingError("SendInput не подтвердил ввод.")

    def async_pressed(self, vk):
        return bool(self.user32.GetAsyncKeyState(vk) & 0x8000)

    def caps_lock_on(self):
        return bool(self.user32.GetKeyState(VK_CAPITAL) & 1)

    def toggle_hotkey(self):
        value = "1"  # по умолчанию Windows: левый Alt + Shift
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
        return {"1": ("alt", "shift"), "2": ("ctrl", "shift")}.get(value)

    def request_layout(self, target):
        self.user32.PostMessageW(self.user32.GetForegroundWindow(), 0x0050, 0, target)
