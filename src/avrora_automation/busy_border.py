"""Non-activating, click-through layered windows on the selected monitor."""

import ctypes as ct
from ctypes import wintypes as wt
import struct
from time import monotonic

from .glow import DEPTH, Ribbon


def edges(rect):
    left, top, right, bottom = rect
    return ((left, top, right - left, DEPTH),
            (left, bottom - DEPTH, right - left, DEPTH),
            (left, top + DEPTH, DEPTH, bottom - top - 2 * DEPTH),
            (right - DEPTH, top + DEPTH, DEPTH, bottom - top - 2 * DEPTH))


class SuccessGlow:
    """Stay green until the pointer leaves a small radius around its final position."""

    def __init__(self, pointer):
        self.origin = pointer
        self.fade_start = None

    def alpha(self, pointer, now):
        if self.fade_start is None:
            dx = pointer[0] - self.origin[0]
            dy = pointer[1] - self.origin[1]
            if dx*dx + dy*dy < 12**2:
                return 255
            self.fade_start = now
        t = min(1., max(0., (now - self.fade_start) / .35))
        return round(255 * (1 - t*t*(3 - 2*t)))


class _Bitmap:
    """A reusable top-down 32-bit DIB selected into a private memory DC."""

    def __init__(self, width, height):
        import win32gui as gui

        create = ct.WinDLL("gdi32", use_last_error=True).CreateDIBSection
        create.argtypes = [wt.HDC, ct.c_void_p, wt.UINT, ct.POINTER(ct.c_void_p), wt.HANDLE, wt.DWORD]
        create.restype = wt.HBITMAP
        self.update = ct.WinDLL("user32", use_last_error=True).UpdateLayeredWindow
        self.update.argtypes = [wt.HWND, wt.HDC, ct.POINTER(wt.POINT), ct.POINTER(wt.SIZE),
                                wt.HDC, ct.POINTER(wt.POINT), wt.DWORD, ct.c_void_p, wt.DWORD]
        self.update.restype = wt.BOOL
        self.size = wt.SIZE(width, height)
        self.nbytes = width * height * 4
        self.bits = ct.c_void_p()
        # BITMAPINFOHEADER: negative height selects top-down rows, BI_RGB.
        info = ct.create_string_buffer(struct.pack("<IiiHH6I", 40, width, -height, 1, 32, 0,
                                                  self.nbytes, 0, 0, 0, 0))
        self.dc = gui.CreateCompatibleDC(0)
        self.old = self.bitmap = None
        try:
            self.bitmap = create(self.dc, info, 0, ct.byref(self.bits), None, 0)
            if not self.bitmap or not self.bits.value:
                raise ct.WinError(ct.get_last_error())
            self.old = gui.SelectObject(self.dc, self.bitmap)
        except Exception:
            self.close()
            raise

    def draw(self, hwnd, bounds, data, alpha):
        if len(data) != self.nbytes:
            raise ValueError("Неверный размер изображения рамки.")
        ct.memmove(self.bits, data, self.nbytes)
        # BLENDFUNCTION: AC_SRC_OVER, no flags, constant alpha, AC_SRC_ALPHA.
        blend = (ct.c_ubyte * 4)(0, 0, alpha, 1)
        if not self.update(hwnd, None, wt.POINT(*bounds[:2]), self.size, self.dc,
                           wt.POINT(0, 0), 0, blend, 2):  # ULW_ALPHA
            raise ct.WinError(ct.get_last_error())

    def close(self):
        import win32gui as gui
        if self.old:
            gui.SelectObject(self.dc, self.old)
        if self.bitmap:
            gui.DeleteObject(self.bitmap)
        gui.DeleteDC(self.dc)


class BusyBorder:
    """Driven on the Tk thread. The desktop centre is never covered."""

    def __init__(self):
        self.windows = []
        self.bitmaps = []
        self.rect = None
        self.ribbon = None
        self.started = None
        self.last_monitor = None

    def show(self, handle, mode="running", alpha=255):
        import win32api as api
        import win32con as con
        import win32gui as gui

        if gui.IsWindow(handle):
            if gui.IsIconic(handle):
                self.hide()
                return
            monitor = api.MonitorFromWindow(handle, con.MONITOR_DEFAULTTONEAREST)
            rect = api.GetMonitorInfo(monitor)["Monitor"]
            self.last_monitor = (handle, rect)
        elif mode == "attention" and self.last_monitor and self.last_monitor[0] == handle:
            # Avrora may have crashed before the recovery dialog appeared.
            rect = self.last_monitor[1]
        else:
            self.hide()
            return
        flags = (con.WS_EX_NOACTIVATE | con.WS_EX_TOOLWINDOW | con.WS_EX_TRANSPARENT |
                 con.WS_EX_TOPMOST | con.WS_EX_LAYERED)
        fresh = self.rect != rect
        try:
            if fresh:
                self.hide()
                self.started = monotonic()
                self.rect = rect
                for bounds in edges(rect):
                    hwnd = gui.CreateWindowEx(flags, "Static", "", con.WS_POPUP, *bounds,
                                              0, 0, api.GetModuleHandle(None), None)
                    self.windows.append(hwnd)
                    self.bitmaps.append(_Bitmap(*bounds[2:]))
            if not self.ribbon or self.ribbon.mode != mode:
                self.ribbon = Ribbon(rect[2] - rect[0], rect[3] - rect[1], mode)
            frame = self.ribbon.frame(monotonic() - self.started)
            for hwnd, bitmap, bounds, pixels in zip(self.windows, self.bitmaps, edges(rect), frame):
                bitmap.draw(hwnd, bounds, pixels, alpha)
                if fresh:
                    gui.SetWindowPos(hwnd, con.HWND_TOPMOST, *bounds,
                                     con.SWP_NOACTIVATE | con.SWP_SHOWWINDOW)
        except Exception:
            self.hide()
            raise

    def hide(self):
        if self.windows:
            import win32gui as gui
            for hwnd in self.windows:
                if gui.IsWindow(hwnd):
                    gui.DestroyWindow(hwnd)
            self.windows.clear()
        for bitmap in self.bitmaps:
            bitmap.close()
        self.bitmaps.clear()
        self.rect = self.ribbon = None

    def close(self):
        self.hide()
