"""Всплывающие окна в «дорогом» стиле: глубокий чёрный блок с большими скруглениями и мягкой тенью,
крупный белый текст, синий значок-«таблетка» сверху, пульсирующая точка-курсор.

Окно рисуется как картинка (Pillow, со сглаживанием) и показывается через «многослойные» окна
Windows (UpdateLayeredWindow) — с настоящей прозрачностью по каждому пикселю. Окна не забирают фокус:
текст продолжает печататься туда, где стоит курсор.
"""
import ctypes
import math
import os
import re
import time
from ctypes import wintypes

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

user32, gdi32, kernel32 = ctypes.windll.user32, ctypes.windll.gdi32, ctypes.windll.kernel32
winmm = ctypes.windll.winmm

# ─────────────────────────── многослойное окно Windows ───────────────────────────

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
# Точные типы: на 64-битной Windows дескрипторы не помещаются в int по умолчанию
user32.GetDC.restype = wintypes.HDC
user32.GetDC.argtypes = [wintypes.HWND]
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p),
                                   wintypes.HANDLE, wintypes.DWORD]
user32.UpdateLayeredWindow.argtypes = [wintypes.HWND, wintypes.HDC, ctypes.c_void_p, ctypes.c_void_p, wintypes.HDC,
                                       ctypes.c_void_p, wintypes.COLORREF, ctypes.c_void_p, wintypes.DWORD]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                wintypes.UINT]
user32.LoadCursorW.restype = wintypes.HANDLE
user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
user32.SetCursor.argtypes = [wintypes.HANDLE]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


_CLASS = "VoiceAssistantOverlay"
_handlers: dict[int, "LayeredWindow"] = {}


def _wndproc(hwnd, msg, wparam, lparam):
    win = _handlers.get(hwnd)
    try:
        if win is not None:
            if msg == 0x0021:                                   # WM_MOUSEACTIVATE — не забирать фокус
                return 3                                        # MA_NOACTIVATE
            if msg == 0x0201 and win.on_down:                   # WM_LBUTTONDOWN — начало перетаскивания
                x, y = ctypes.c_short(lparam & 0xFFFF).value, ctypes.c_short((lparam >> 16) & 0xFFFF).value
                win.on_down(x, y)
                return 0
            if msg == 0x0202 and win.on_click:                  # WM_LBUTTONUP
                x, y = ctypes.c_short(lparam & 0xFFFF).value, ctypes.c_short((lparam >> 16) & 0xFFFF).value
                win.on_click(x, y)
                return 0
            if msg == 0x020A and win.on_wheel:                  # WM_MOUSEWHEEL
                win.on_wheel(ctypes.c_short((wparam >> 16) & 0xFFFF).value)
                return 0
            if msg == 0x0020 and win.on_click:                  # WM_SETCURSOR — «рука» над кнопками
                user32.SetCursor(user32.LoadCursorW(None, 32649 if win.hover_hand else 32512))
                return 1
            if msg == 0x0200 and win.on_move:                   # WM_MOUSEMOVE
                x, y = ctypes.c_short(lparam & 0xFFFF).value, ctypes.c_short((lparam >> 16) & 0xFFFF).value
                win.on_move(x, y)
    except Exception as e:                                      # noqa: BLE001
        print("overlay wndproc:", e, flush=True)
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


_proc = WNDPROC(_wndproc)                                       # держим ссылку, иначе её соберёт GC
_registered = False


def _register():
    global _registered
    if _registered:
        return
    wc = WNDCLASSW()
    wc.lpfnWndProc = _proc
    wc.hInstance = kernel32.GetModuleHandleW(None)
    wc.lpszClassName = _CLASS
    user32.RegisterClassW(ctypes.byref(wc))
    _registered = True


class LayeredWindow:
    """Окно без рамки поверх всех: картинка с прозрачностью, не забирает фокус."""

    def __init__(self, clickable: bool):
        _register()
        ex = 0x00080000 | 0x00000008 | 0x00000080 | 0x08000000     # LAYERED | TOPMOST | TOOLWINDOW | NOACTIVATE
        if not clickable:
            ex |= 0x00000020                                        # TRANSPARENT — клики проходят насквозь
        self.hwnd = user32.CreateWindowExW(ex, _CLASS, "overlay", 0x80000000, 0, 0, 1, 1,     # WS_POPUP
                                           None, None, kernel32.GetModuleHandleW(None), None)
        _handlers[self.hwnd] = self
        self.on_click = self.on_wheel = self.on_move = self.on_down = None
        self.hover_hand = False
        self.visible = False
        self.img = None
        self.pos = (0, 0)

    def update(self, img: Image.Image, x: int, y: int, alpha: int = 255):
        """Показать картинку RGBA в точке (x, y) экрана с общей прозрачностью alpha."""
        self.img, self.pos = img, (x, y)
        w, h = img.size
        bgra = img.convert("RGBa").tobytes("raw", "BGRa")          # «премультипликация» альфы — силами Pillow
        screen = user32.GetDC(None)
        mem = gdi32.CreateCompatibleDC(screen)
        bmi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        ctypes.memmove(bits, bgra, w * h * 4)
        old = gdi32.SelectObject(mem, hbmp)
        size = wintypes.SIZE(w, h)
        src = wintypes.POINT(0, 0)
        dst = wintypes.POINT(x, y)
        blend = BLENDFUNCTION(0, 0, max(0, min(255, alpha)), 1)    # AC_SRC_ALPHA
        user32.UpdateLayeredWindow(self.hwnd, screen, ctypes.byref(dst), ctypes.byref(size), mem,
                                   ctypes.byref(src), 0, ctypes.byref(blend), 2)                  # ULW_ALPHA
        gdi32.SelectObject(mem, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(mem)
        user32.ReleaseDC(None, screen)

    def show(self):
        if not self.visible:
            user32.ShowWindow(self.hwnd, 4)                        # SW_SHOWNOACTIVATE
            self.visible = True
        user32.SetWindowPos(self.hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)   # HWND_TOPMOST

    def hide(self):
        if self.visible:
            user32.ShowWindow(self.hwnd, 0)
            self.visible = False


def work_area() -> tuple[int, int, int, int]:
    r = wintypes.RECT()
    user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0)
    return r.left, r.top, r.right, r.bottom


# ─────────────────────────── рисование ───────────────────────────

FONTS_DIR = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")


def _font(name: str, size: int):
    for f in (name, "segoeui.ttf"):
        try:
            return ImageFont.truetype(os.path.join(FONTS_DIR, f), size)
        except OSError:
            continue
    return ImageFont.load_default()


PALETTE = {
    "bubble": (12, 12, 14, 255), "edge": (255, 255, 255, 26), "white": (255, 255, 255, 255),
    "grey": (142, 142, 150, 255), "dim": (110, 112, 122, 255), "link": (147, 197, 253, 255),
    "dot": (59, 130, 246, 255),
    "badge_blue": ((29, 78, 216), (37, 99, 235)), "badge_violet": ((91, 63, 210), (124, 108, 242)),
    "badge_green": ((4, 120, 87), (16, 185, 129)), "badge_red": ((185, 28, 28), (239, 68, 68)),
}


def _gradient(w: int, h: int, c1, c2) -> Image.Image:
    t = np.linspace(0, 1, w)[None, :, None]
    row = (np.array(c1)[None, None, :] * (1 - t) + np.array(c2)[None, None, :] * t).astype(np.uint8)
    return Image.fromarray(np.repeat(row, h, axis=0), "RGB")


def wrap_runs(runs: list[tuple[str, str]], styles: dict, width: int) -> list[list[tuple[str, str]]]:
    """Перенос по словам для текста из кусков разного стиля. '\\n' — новая строка."""
    lines: list[list[tuple[str, str]]] = [[]]
    line_w = 0.0
    for text, style in runs:
        font = styles[style]["font"]
        for para_i, para in enumerate(text.split("\n")):
            if para_i > 0:
                lines.append([])
                line_w = 0.0
            for word in para.split(" "):
                if not word:
                    continue
                piece = (" " if lines[-1] else "") + word
                w = font.getlength(piece)
                if line_w + w > width and lines[-1]:
                    lines.append([])
                    line_w = 0.0
                    piece, w = word, font.getlength(word)
                lines[-1].append((piece, style))
                line_w += w
    return [ln for ln in lines] or [[]]


def _ease(t: float) -> float:
    """Плавное замедление к концу (ease-out cubic)."""
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


_erf = np.frompyfunc(math.erf, 1, 1)


def _blur_profile(n: int, start: float, end: float, sigma: float) -> np.ndarray:
    """Размытый «прямоугольник» по одной оси: так выглядит тень вдоль ширины или высоты."""
    x = np.arange(n) + 0.5
    k = 1 / (sigma * math.sqrt(2))
    return (0.5 * (_erf((x - start) * k) - _erf((x - end) * k))).astype(np.float32)


class Shadow:
    """Мягкая тень под блоком любого размера. Гауссово размытие прямоугольника раскладывается на
    произведение двух одномерных — считается за миллисекунду, без тяжёлого размытия картинки."""

    def __init__(self, sigma: float, alpha: int = 150):
        self.sigma, self.alpha = sigma, alpha
        self.cache: dict = {}

    def make(self, size: tuple[int, int], box: tuple[int, int, int, int]) -> Image.Image:
        key = (size, box)
        img = self.cache.get(key)
        if img is None:
            w, h = size
            x0, y0, x1, y1 = box
            a = np.outer(_blur_profile(h, y0, y1, self.sigma), _blur_profile(w, x0, x1, self.sigma)) * self.alpha
            img = Image.new("RGBA", size, (0, 0, 0, 0))
            img.putalpha(Image.fromarray(a.astype(np.uint8), "L"))
            if len(self.cache) > 48:
                self.cache.clear()
            self.cache[key] = img
        return img.copy()


class Bubble:
    """Общее: чёрный блок с тенью и значок-«таблетка» сверху. Наследники задают содержимое."""
    WIDTH = 600
    PAD = (28, 24)

    def __init__(self, root, scale: float, clickable: bool):
        self.root, self.s = root, scale
        self.win = LayeredWindow(clickable)
        self.alpha = 0
        self._anim = None
        self._hide_job = None
        self._ticking = False
        s = scale
        self.f_badge = _font("seguisb.ttf", int(12.5 * s))
        self.f_main = _font("seguisb.ttf", int(17 * s))
        self.f_small = _font("segoeui.ttf", int(12 * s))
        self.f_small_b = _font("seguisb.ttf", int(11.5 * s))
        self.f_orig = _font("segoeui.ttf", int(14 * s))
        self.f_close = _font("segoeui.ttf", int(19 * s))
        self.badge = ("", "badge_blue", True)   # текст, цвета, пульсирующая точка
        self.pulse = 1.0
        self.bottom_offset = int(24 * s)
        self.last_size = (0, 0)
        self.shadow = Shadow(13 * s)
        self._badge_cache: dict = {}
        self._body_cache: dict = {}

    @property
    def visible(self) -> bool:
        return self.win.visible

    # — отрисовка —
    def content(self, draw: ImageDraw.ImageDraw, x0: int, y0: int, width: int, measure_only: bool) -> int:
        """Нарисовать содержимое внутри блока; вернуть его высоту."""
        raise NotImplementedError

    def _body(self, img: Image.Image, box: tuple[int, int, int, int], radius: int | None = None):
        """Сам блок: еле заметный градиент сверху вниз, тонкая светлая кромка — как стекло."""
        s = self.s
        x0, y0, x1, y1 = box
        w, h = x1 - x0, y1 - y0
        radius = min(radius or int(26 * s), h // 2)
        key = (w, h, radius)
        body = self._body_cache.get(key)
        if body is None:
            t = np.linspace(0, 1, h)[:, None, None]
            top, bottom = np.array([24, 24, 28]), np.array(PALETTE["bubble"][:3])
            grad = np.clip(top * (1 - np.minimum(1, t * 1.6)) + bottom * np.minimum(1, t * 1.6), 0, 255)
            body = Image.fromarray(np.repeat(grad, w, axis=1).astype(np.uint8), "RGB").convert("RGBA")
            mask = Image.new("L", (w, h), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius, fill=255)
            body.putalpha(mask)
            d = ImageDraw.Draw(body)
            d.rounded_rectangle((0, 0, w - 1, h - 1), radius, outline=PALETTE["edge"], width=max(1, int(1 * s)))
            # блик по верхней кромке
            d.arc((0, 0, 2 * radius, 2 * radius), 200, 270, fill=(255, 255, 255, 40), width=max(1, int(1 * s)))
            d.line((radius, 0, w - radius, 0), fill=(255, 255, 255, 40), width=max(1, int(1 * s)))
            d.arc((w - 1 - 2 * radius, 0, w - 1, 2 * radius), 270, 340, fill=(255, 255, 255, 40),
                  width=max(1, int(1 * s)))
            if len(self._body_cache) > 48:
                self._body_cache.clear()
            self._body_cache[key] = body
        img.alpha_composite(body, (x0, y0))

    def render(self) -> Image.Image:
        s = self.s
        W = int(self.WIDTH * s)
        pad_x, pad_y = int(self.PAD[0] * s), int(self.PAD[1] * s)
        margin = int(46 * s)                     # место для тени — чтобы она растворялась без края
        badge_h = int(30 * s)
        probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
        content_h = self.content(probe, 0, 0, W - 2 * pad_x, measure_only=True)
        bubble_h = content_h + 2 * pad_y + int(6 * s)
        total_w = W + 2 * margin
        total_h = badge_h // 2 + bubble_h + 2 * margin
        bx0, by0 = margin, margin + badge_h // 2
        bx1, by1 = bx0 + W, by0 + bubble_h
        img = self.shadow.make((total_w, total_h), (bx0, by0 + int(6 * s), bx1, by1 + int(6 * s)))
        self._body(img, (bx0, by0, bx1, by1))
        self._canvas = img                       # наследник может положить на холст свой слой (не только рисовать)
        d = ImageDraw.Draw(img)
        self.content(d, bx0 + pad_x, by0 + pad_y + int(6 * s), W - 2 * pad_x, measure_only=False)
        self._draw_badge(img, (bx0 + bx1) // 2, margin)
        self.origin = (bx0, by0)
        self.last_size = (total_w, total_h)
        return img

    def _badge_image(self, text: str, colors: str) -> Image.Image:
        """Значок-«таблетка» со свечением (без точки) — рисуется один раз на каждый текст."""
        key = (text, colors)
        img = self._badge_cache.get(key)
        if img is None:
            s = self.s
            h = int(30 * s)
            dot_r = int(4 * s)
            tw = int(self.f_badge.getlength(text))
            w = tw + int(28 * s) + 2 * dot_r + int(8 * s)
            g = int(14 * s)                                      # поле под свечение
            img = Image.new("RGBA", (w + 2 * g, h + 2 * g), (0, 0, 0, 0))
            glow = Image.new("RGBA", img.size, (0, 0, 0, 0))
            ImageDraw.Draw(glow).rounded_rectangle((g, g + int(3 * s), g + w, g + h + int(3 * s)), h // 2,
                                                   fill=(*PALETTE[colors][1], 90))
            img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(int(8 * s))))
            grad = _gradient(w, h, *PALETTE[colors]).convert("RGBA")
            mask = Image.new("L", (w, h), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), h // 2, fill=255)
            img.paste(grad, (g, g), mask)
            d = ImageDraw.Draw(img)
            d.rounded_rectangle((g, g, g + w - 1, g + h - 1), h // 2, outline=(255, 255, 255, 60),
                                width=max(1, int(1 * s)))
            d.text((g + int(14 * s) + 2 * dot_r + int(8 * s), g + h // 2), text, font=self.f_badge,
                   fill=(255, 255, 255, 255), anchor="lm")
            if len(self._badge_cache) > 32:
                self._badge_cache.clear()
            self._badge_cache[key] = img
        return img

    def _draw_badge(self, img: Image.Image, cx: int, top: int):
        text, colors, pulsing = self.badge
        if not text:
            return
        s = self.s
        b = self._badge_image(text, colors)
        g = int(14 * s)
        x0 = cx - (b.width - 2 * g) // 2
        img.alpha_composite(b, (x0 - g, top - g))
        h, dot_r = int(30 * s), int(4 * s)
        dx, cy = x0 + int(14 * s) + dot_r, top + h // 2
        a = int(120 + 135 * self.pulse) if pulsing else 255
        ImageDraw.Draw(img).ellipse((dx - dot_r, cy - dot_r, dx + dot_r, cy + dot_r), fill=(255, 255, 255, a))

    # — показ —
    def refresh(self):
        img = self.render()
        left, _top, right, bottom = work_area()
        w, h = img.size
        x = (left + right - w) // 2
        y = bottom - h - self.bottom_offset + int(46 * self.s)        # тень может заходить за край
        self.win.update(img, x, y, self.alpha)

    def show(self):
        self.cancel_hide()
        if not self.win.visible:
            self.alpha = 0
            self.refresh()
            self.win.show()
            self._fade(255)
        else:
            self.refresh()
        self._start_tick()

    def hide(self):
        self.cancel_hide()
        if self.win.visible:
            self._fade(0, then=self.win.hide)

    def hide_later(self, ms: int):
        self.cancel_hide()
        self._hide_job = self.root.after(ms, self.hide)

    def cancel_hide(self):
        if self._hide_job:
            self.root.after_cancel(self._hide_job)
            self._hide_job = None

    def _fade(self, target: int, then=None):
        if self._anim:
            self.root.after_cancel(self._anim)
        start, t0 = self.alpha, time.perf_counter()
        dur = 0.18 if target > start else 0.26

        def step():
            try:
                k = _ease((time.perf_counter() - t0) / dur)
                self.alpha = int(start + (target - start) * k)
                if self.win.img is not None:
                    self.win.update(self.win.img, *self.win.pos, self.alpha)
            except Exception as e:                              # noqa: BLE001 — окно не должно «зависнуть»
                print("overlay fade:", e, flush=True)
                k = 1
                self.alpha = target
            if k < 1:
                self._anim = self.root.after(16, step)
            else:
                self._anim = None
                if then:
                    then()
        step()

    TICK_MS = 85

    def _start_tick(self):
        if not self._ticking:
            self._ticking = True
            # точный таймер, пока окно видно: иначе Windows будит программу раз в 15,6 мс, и вместо
            # 30 кадров в секунду выходило ~22 — анимация шла рывками
            winmm.timeBeginPeriod(1)
            self._next = time.perf_counter()
            self.root.after(self.tick_ms(), self._tick)

    def tick_ms(self) -> int:
        return self.TICK_MS

    def _tick(self):
        """Анимация (пульсация точки и т. п.), пока окно видно."""
        if not self.win.visible:
            self._ticking = False
            winmm.timeEndPeriod(1)
            return
        try:
            if self.animate() and self.alpha == 255 and not self._anim:
                self.refresh()
        except Exception as e:                                  # noqa: BLE001
            print("overlay tick:", e, flush=True)
        # следующий кадр — по часам, а не «через N мс после этого»: время отрисовки не растягивает интервал
        period, now = self.tick_ms() / 1000, time.perf_counter()
        self._next += period
        if self._next < now:                                    # отстали (процессор занят) — не догоняем пачкой
            self._next = now + 0.002
        self.root.after(max(1, int((self._next - now) * 1000)), self._tick)

    def animate(self) -> bool:
        """Сдвинуть анимацию на кадр; True — надо перерисовать."""
        if not self.badge[2]:
            return False
        self.pulse = 0.575 + 0.425 * math.cos(time.perf_counter() * 4.2)
        return True


def _norm_word(w: str) -> str:
    return re.sub(r"[^\w']", "", w.lower())


class DictationBubble(Bubble):
    """Диктовка: ваши слова крупным белым, «уточняющийся» хвост серым, после текста — живой индикатор голоса.

    Плавность: слово не «печатается» по буквам и не стирается назад — новое слово мягко проявляется,
    исправленное — проявляется на своём месте, засчитанное — светлеет из серого в белый. Если хвост
    на миг стал короче (модель «передумала»), прежние слова держатся ещё 0,7 с. Новая строка
    выезжает снизу, окно растёт плавно."""
    WIDTH = 540
    MAX_LINES = 3
    PAD = (24, 16)
    TICK_MS = 33             # ~30 кадров в секунду — индикатор голоса и проявление слов
    FADE = 0.24              # с — слово проявляется
    BRIGHTEN = 0.35          # с — засчитанное слово светлеет
    HOLD_SHRINK = 0.7        # с — держим прежний хвост, если новый короче

    COLORS = {"main": (245, 245, 247), "live": (150, 152, 162), "ph": (110, 112, 122), "warn": (252, 165, 165)}

    CLICKABLE = False

    def __init__(self, root, scale):
        super().__init__(root, scale, clickable=self.CLICKABLE)
        self.f_main = _font("seguisb.ttf", int(16 * scale))
        self.line_h = int(self.f_main.size * 1.45)
        self.space = self.f_main.getlength(" ")
        self.state = "idle"
        self.lang = "RU"
        self.problem = ""
        self.placeholder = "Говорите…"
        self.done_label = "Вставлено"
        self.committed = self.live = ""
        self.words: list[list] = []            # [слово, стиль, когда появилось, когда сменило стиль]
        self.level_source = lambda: 0.0
        self.level = 0.0
        self.floor_db = -60.0
        self.ready = False
        self.started = time.time()
        self._pending = None
        self.anim_h = float(self.line_h)
        self.shift = 0.0
        self.n_lines = 1
        self._t_last = time.perf_counter()

    # — состояние —
    def set_state(self, state: str, lang: str = "", done_label: str = ""):
        if lang:
            self.lang = lang.upper()
        if done_label:
            self.done_label = done_label
        if state == "rec" and self.state != "rec":       # новая диктовка — с чистого листа
            self.started = time.time()
            self.ready = False
            self.level = 0.0
            self.words, self.committed, self.live, self._pending = [], "", "", None
            self.n_lines, self.anim_h, self.shift = 1, float(self.line_h), 0.0
            self._cur = None                                   # курсор — сразу в начало, без «проезда»
        self.state = state
        if state != "problem":
            self.problem = ""
        self._update_badge()

    def set_lang(self, lang: str):
        self.lang = lang.upper()
        self._update_badge()

    def set_ready(self):
        self.ready = True

    def _update_badge(self):
        if self.state == "rec":
            sec = int(time.time() - self.started)
            timer = f" · {sec // 60}:{sec % 60:02d}" if sec >= 1 else ""
            self.badge = (f"Диктовка · {self.lang}{timer}", "badge_blue", True)
        else:
            self.badge = {
                "busy": ("Уточняю текст…", "badge_violet", True),
                "done": (self.done_label, "badge_green", False),
                "problem": ("Микрофон", "badge_red", False),
            }.get(self.state, ("", "badge_blue", False))

    def set_problem(self, text: str):
        self.problem = text
        self.set_state("problem")
        self._apply("", "")

    # — текст —
    @staticmethod
    def _tokens(text: str) -> list[str]:
        return re.findall(r"\n|[^\s]+", text)

    def set_text(self, committed: str, live: str = "", placeholder: str = ""):
        if placeholder:
            self.placeholder = placeholder
        committed, live = committed.strip(), live.strip()
        old_live = [_norm_word(w) for w in self.live.split()]
        new_live = [_norm_word(w) for w in live.split()]
        if committed == self.committed and len(new_live) < len(old_live) and old_live[:len(new_live)] == new_live:
            # хвост укоротился, а начало то же — скорее всего, модель на миг «передумала»: не стираем сразу
            if self._pending is None:
                self._pending = [committed, live, time.time() + self.HOLD_SHRINK]
            else:
                self._pending[:2] = committed, live
            return
        self._pending = None
        self._apply(committed, live)

    def _apply(self, committed: str, live: str):
        import difflib
        now = time.time()
        new = [(w, "main") for w in self._tokens(committed)] + [(w, "live") for w in self._tokens(live)]
        old = self.words
        sm = difflib.SequenceMatcher(None, [_norm_word(w[0]) or w[0] for w in old],
                                     [_norm_word(w) or w for w, _ in new], autojunk=False)
        born = [now] * len(new)
        since = [now - 10] * len(new)
        glide: list = [None] * len(new)              # где слово было нарисовано (окошко Aqua — плавный сдвиг)
        for a, b, size in sm.get_matching_blocks():
            for k in range(size):
                o = old[a + k]
                born[b + k] = o[2]
                since[b + k] = o[3] if o[1] == new[b + k][1] else now
                glide[b + k] = o[4] if len(o) > 4 else None
        self.words = [[w, st, born[i], since[i], glide[i]] for i, (w, st) in enumerate(new)]
        self.committed, self.live = committed, live

    def show_all(self):
        """Показать весь текст сразу (итог после «стоп»)."""
        for w in self.words:
            w[2] = min(w[2], time.time() - self.FADE)

    # — раскладка —
    def _layout(self, width: float):
        """Строки: [(x, индекс слова)]; слова без места переносятся на новую строку."""
        lines: list[list] = [[]]
        x = 0.0
        for i, (w, *_rest) in enumerate(self.words):
            if w == "\n":
                lines.append([])
                x = 0.0
                continue
            ww = self.f_main.getlength(w)
            if lines[-1] and x + self.space + ww > width:
                lines.append([])
                x = 0.0
            if lines[-1]:
                x += self.space
            lines[-1].append((x, i, ww))
            x += ww
        return lines

    def _bars_w(self) -> int:
        return int(5 * 3.5 * self.s + 4 * 3 * self.s)

    # — анимация —
    def animate(self) -> bool:
        now_p = time.perf_counter()
        dt = min(0.1, now_p - self._t_last)
        self._t_last = now_p
        if self._pending and time.time() >= self._pending[2]:
            committed, live, _ = self._pending
            self._pending = None
            self._apply(committed, live)
        if self.state == "rec":
            self._update_badge()
            raw = max(float(self.level_source() or 0.0), 1e-6)
            db = 20 * math.log10(raw)
            # уровень шума: быстро вниз, медленно вверх — индикатор реагирует на голос, а не на гул
            self.floor_db = db if db < self.floor_db else self.floor_db + 2.0 * dt
            v = max(0.0, min(1.0, (db - self.floor_db - 4) / 24))
            self.level += (v - self.level) * (0.55 if v > self.level else 0.18)
        else:
            self.level += (0 - self.level) * 0.2
        self.pulse = 0.575 + 0.425 * math.cos(now_p * 4.2)
        # высота окна и прокрутка строк — плавно
        target_h = max(1, min(self.MAX_LINES, self.n_lines)) * self.line_h
        k = min(1.0, dt * 12)
        self.anim_h += (target_h - self.anim_h) * k
        self.shift += (0 - self.shift) * k
        if abs(self.anim_h - target_h) < 0.5:
            self.anim_h = float(target_h)
        if abs(self.shift) < 0.5:
            self.shift = 0.0
        moving = self.anim_h != target_h or self.shift != 0.0
        fading = any(time.time() - w[2] < self.FADE or time.time() - w[3] < self.BRIGHTEN for w in self.words)
        return moving or fading or self.state in ("rec", "busy") or self.badge[2]

    # — отрисовка —
    def render(self) -> Image.Image:
        s = self.s
        W = int(self.WIDTH * s)
        pad_x, pad_y = int(self.PAD[0] * s), int(self.PAD[1] * s)
        margin = int(46 * s)
        badge_h = int(30 * s)
        text_w = W - 2 * pad_x
        bars_gap = int(12 * s)
        # слова → строки
        if self.problem:
            shown = [[w, "warn", 0.0, 0.0] for w in self._tokens(self.problem)]
        elif self.words:
            shown = self.words
        else:
            shown = [[w, "ph", 0.0, 0.0] for w in self._tokens(self.placeholder)]
        saved, self.words = self.words, shown
        lines = self._layout(text_w - self._bars_w() - bars_gap)
        self.words = saved
        if len(lines) != self.n_lines:                          # новая строка — выезжает снизу
            self.shift += (len(lines) - self.n_lines) * self.line_h
            self.shift = max(-2.0 * self.line_h, min(2.0 * self.line_h, self.shift))
            self.n_lines = len(lines)
        text_h = max(1, int(round(self.anim_h)))
        max_text_h = self.MAX_LINES * self.line_h
        canvas = (W + 2 * margin, badge_h // 2 + max_text_h + 2 * pad_y + int(4 * s) + 2 * margin)
        bubble_h = text_h + 2 * pad_y + int(4 * s)
        bx0, bx1 = margin, margin + W
        by1 = canvas[1] - margin
        by0 = by1 - bubble_h
        img = self.shadow.make(canvas, (bx0, by0 + int(6 * s), bx1, by1 + int(6 * s)))
        self._body(img, (bx0, by0, bx1, by1))
        # текст — на отдельном слое высотой с видимую часть (что выше — плавно растворяется)
        layer = Image.new("RGBA", (text_w, text_h), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        now = time.time()
        n = len(lines)
        x_end, y_last = 0.0, text_h - self.line_h + self.shift
        for li, line in enumerate(lines):
            y = text_h - (n - li) * self.line_h + self.shift
            if y <= -self.line_h or y >= text_h:
                continue
            for x, i, _width in line:
                w, style, born, since = shown[i][:4]
                k = _ease((now - born) / self.FADE)
                col = self.COLORS[style]
                if style == "main":
                    kb = _ease((now - since) / self.BRIGHTEN)
                    g = self.COLORS["live"]
                    col = tuple(int(g[c] + (col[c] - g[c]) * kb) for c in range(3))
                d.text((x, y + (1 - k) * 5 * s), w, font=self.f_main, fill=(*col, int(255 * k)))
            if li == n - 1:
                x_end = (line[-1][0] + line[-1][2]) if line else 0.0
                y_last = y
        if self.state in ("rec", "busy"):
            self._draw_bars(d, x_end + bars_gap if x_end else 0, y_last + self.line_h * 0.5)
        if n > self.MAX_LINES or self.shift > 1:                # верх растворяется, если строки уходят вверх
            fade = int(10 * s)
            a = np.asarray(layer).copy()
            ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]
            a[:fade, :, 3] = (a[:fade, :, 3] * ramp).astype(np.uint8)
            layer = Image.fromarray(a, "RGBA")
        img.alpha_composite(layer, (bx0 + pad_x, by0 + pad_y + int(2 * s)))
        self._draw_badge(img, (bx0 + bx1) // 2, by0 - badge_h // 2)
        self.last_size = (canvas[0], badge_h // 2 + bubble_h + 2 * margin)
        return img

    def _draw_bars(self, d: ImageDraw.ImageDraw, x0: float, cy: float):
        """Живой индикатор голоса: пять столбиков пляшут в такт речи; «уточняю» — мягкая волна."""
        s = self.s
        t = time.perf_counter()
        bw, gap = 3.5 * s, 3 * s
        min_h, max_h = 4 * s, 20 * s
        pattern = (0.55, 0.85, 1.0, 0.8, 0.5)
        for i in range(5):
            if self.state == "busy":
                v = 0.25 + 0.3 * (0.5 + 0.5 * math.sin(t * 7 - i * 0.9))
                col = (167, 139, 250)
            else:
                wobble = 0.72 + 0.28 * math.sin(t * 11 + i * 1.7)
                idle = 0.08 * (0.5 + 0.5 * math.sin(t * 2.4 + i * 0.8)) if self.ready else 0.0
                v = max(idle, self.level * pattern[i] * wobble)
                k = i / 4
                col = (int(59 + (99 - 59) * k), int(130 + (102 - 130) * k), int(246 + (241 - 246) * k))
            h = min_h + (max_h - min_h) * v
            x = x0 + i * (bw + gap)
            a = 255 if (self.ready or self.state == "busy") else 110
            d.rounded_rectangle((x, cy - h / 2, x + bw, cy + h / 2), radius=bw / 2, fill=(*col, a))

    def relayout(self, bottom_offset: int):
        self.bottom_offset = bottom_offset
        if self.visible:
            self.refresh()


class AquaBubble(DictationBubble):
    """Окошко диктовки в духе Aqua Voice — небольшое, без лишнего.

    • Начинается с одной строки и плавно растёт, когда текста становится больше (до 4 строк, дальше
      старые строки мягко уходят вверх).
    • Слова, которые ещё уточняются, чуть размыты; когда фраза засчитана — становятся чёткими. Поэтому
      правки модели выглядят как «проявление», а не как прыжки текста.
    • Новые слова появляются не пачкой, а одно за другим — ввод не «замирает» между обновлениями.
    • Синяя точка-курсор дышит в такт голосу.

    Неподвижные части (тень, блок, текст) рисуются один раз и запоминаются; каждый кадр — только курсор
    и значок. 60 кадров в секунду — пока что-то движется, 30 — когда только дышит курсор."""
    WIDTH = 400
    MAX_LINES = 4
    TICK_MS = 16
    SHARPEN = 0.35           # с — засчитанное слово из размытого становится чётким
    RADIUS = 22
    GLIDE = 18               # скорость, с которой курсор и сдвинутые слова доезжают до места (~0,15 с)
    TEXT_FRAME = 0.03        # с — не чаще перерисовываем проявляющийся текст

    def __init__(self, root, scale):
        super().__init__(root, scale)
        s = scale
        self.f_main = _font("seguisb.ttf", int(15.5 * s))
        self.line_h = int(self.f_main.size * 1.42)
        self.space = self.f_main.getlength(" ")
        self.anim_h = float(self.line_h)
        self._box_cache: dict = {}
        self._glow_cache: dict = {}
        self._base = None                 # (ключ, картинка без курсора и значка, где курсор)
        self._moving = True
        self._growing = False
        self._gliding = False             # слова ещё доезжают до своих мест
        self._cur = None                  # где нарисован курсор (относительно текста) — едет за словами
        self._t_render = time.perf_counter()
        self._glide_k = 1.0

    # — слова появляются одно за другим, а не пачкой —
    def _apply(self, committed: str, live: str):
        t = time.time()
        super()._apply(committed, live)
        fresh = [w for w in self.words if w[2] >= t]
        if len(fresh) > 1:
            step = min(0.06, 0.4 / len(fresh))
            for i, w in enumerate(fresh):
                w[2] = t + i * step

    def tick_ms(self) -> int:
        return 16 if self._moving else 33           # 60 кадров/с — пока что-то движется, иначе хватает 30

    # — отрисовка —
    def _box(self, w: int, h: int) -> Image.Image:
        key = (w, h)
        img = self._box_cache.get(key)
        if img is None:
            s = self.s
            r = min(int(self.RADIUS * s), h // 2)
            img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            mask = Image.new("L", (w, h), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), r, fill=255)
            img.paste(Image.new("RGBA", (w, h), (6, 6, 8, 250)), (0, 0), mask)
            ImageDraw.Draw(img).rounded_rectangle((0, 0, w - 1, h - 1), r, outline=(255, 255, 255, 30),
                                                  width=max(1, int(s)))
            if len(self._box_cache) > 40:
                self._box_cache.clear()
            self._box_cache[key] = img
        return img

    def _geometry(self):
        s = self.s
        return dict(W=int(self.WIDTH * s), pad_x=int(20 * s), pad_top=int(19 * s), pad_bot=int(15 * s),
                    margin=int(34 * s), badge_h=int(30 * s), cursor_room=int(22 * s))

    def render(self) -> Image.Image:
        s = self.s
        g = self._geometry()
        W, pad_x, pad_top, pad_bot = g["W"], g["pad_x"], g["pad_top"], g["pad_bot"]
        margin, badge_h = g["margin"], g["badge_h"]
        text_w = W - 2 * pad_x
        if self.problem:
            shown = [[w, "warn", 0.0, 0.0] for w in self._tokens(self.problem)]
        elif self.words:
            shown = self.words
        else:
            shown = [[w, "ph", 0.0, 0.0] for w in self._tokens(self.placeholder)]
        saved, self.words = self.words, shown
        lines = self._layout(text_w - g["cursor_room"])
        self.words = saved
        # окно растёт и курсор движется вслед за уже показанными словами, а не за теми, что ещё появятся
        now = time.time()
        revealed = [i for i, wd in enumerate(shown) if wd[2] <= now]
        if revealed:
            last = revealed[-1]
            upto = max((li for li, line in enumerate(lines) for _, i, _ in line if i <= last), default=0)
            lines = lines[:upto + 1]
        else:
            lines = lines[:1]
        if len(lines) != self.n_lines:                          # новая строка — выезжает снизу
            self.shift += (len(lines) - self.n_lines) * self.line_h
            self.shift = max(-2.0 * self.line_h, min(2.0 * self.line_h, self.shift))
            self.n_lines = len(lines)
        text_h = max(1, int(round(self.anim_h)))
        box_h = pad_top + text_h + pad_bot
        # холст — по размеру окошка, а не «на 4 строки»: каждый кадр целиком уходит в Windows, и пустые
        # пиксели над короткой фразой стоили столько же, сколько текст (окно прижато к низу — не прыгает)
        canvas = (W + 2 * margin, badge_h // 2 + box_h + 2 * margin)
        bx0 = margin
        by1 = canvas[1] - margin
        by0 = by1 - box_h

        now_p = time.perf_counter()
        dt, self._t_render = min(0.1, now_p - self._t_render), now_p
        self._glide_k = 1 - math.exp(-dt * self.GLIDE)       # одинаковая скорость при любой частоте кадров
        # слова в движении (проявляются, становятся чёткими, доезжают) — рисуем заново; иначе берём запомненное
        settled = not self._gliding and all(
            (now - w[2]) >= self.FADE and (w[1] != "main" or (now - w[3]) >= self.SHARPEN) for w in shown)
        key = (tuple((w[0], w[1]) for w in shown), text_h, round(self.shift, 1), len(lines))
        target_h = max(1, min(self.MAX_LINES, len(lines))) * self.line_h
        self._growing = abs(self.shift) > 0.5 or abs(self.anim_h - target_h) > 0.5
        self._moving = not settled or self._growing or self._pending is not None
        # текст с размытием — самое дорогое: пока слова проявляются, перерисовываем его 30 раз в секунду
        # (глазу хватает), а курсор и рост окошка — все 60
        cached = self._base is not None and self._base[0] == key
        if cached and (self._base[3] or (not settled and now_p - self._base[4] < self.TEXT_FRAME)):
            base, (x_end, y_last) = self._base[1], self._base[2]
        else:
            base, x_end, y_last = self._draw_base(canvas, shown, lines, text_w, text_h, bx0, by0, by1, g, now)
            self._base = (key, base, (x_end, y_last), settled, now_p)
        img = base.copy()

        # курсор: синяя точка дышит в такт голосу; «уточняю» — фиолетовая. Не прыгает за словами, а доезжает
        if self.state in ("rec", "busy"):
            tx, ty = bx0 + pad_x, by0 + pad_top
            target = (x_end + int(12 * s) if x_end else int(6 * s),
                      min(max(y_last, 0), text_h - self.line_h) + self.line_h * 0.5)
            if self._cur is None:
                self._cur = list(target)
            for c in (0, 1):
                self._cur[c] += (target[c] - self._cur[c]) * self._glide_k
                if abs(target[c] - self._cur[c]) < 0.3:
                    self._cur[c] = target[c]
            if self._cur != list(target):
                self._moving = True
            cx, cy = tx + self._cur[0], ty + self._cur[1]
            if self.state == "busy":
                col, r = (167, 139, 250), 6 * s * (0.85 + 0.15 * self.pulse)
            else:
                col, r = (59, 130, 246), 6 * s * (0.9 + 0.45 * self.level)
            a = int(150 + 105 * self.pulse) if self.ready or self.state == "busy" else 110
            glow = self._glow(r, col, a // 2)
            img.alpha_composite(glow, (int(cx - glow.width / 2), int(cy - glow.height / 2)))
            d = ImageDraw.Draw(img)
            d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(*col, a))
            d.ellipse((cx - r * 0.45, cy - r * 0.75, cx + r * 0.25, cy - r * 0.15), fill=(255, 255, 255, a // 3))
        self._draw_badge(img, bx0 + W // 2, by0 - badge_h // 2)
        self.last_size = (canvas[0], badge_h // 2 + box_h + 2 * margin)
        return img

    def _glow(self, r: float, col: tuple, a: int) -> Image.Image:
        """Свечение вокруг курсора: размытие — дорогое, поэтому запоминаем (радиус и яркость — ступеньками)."""
        key = (round(r * 2), col, a // 6)
        img = self._glow_cache.get(key)
        if img is None:
            r = key[0] / 2
            img = Image.new("RGBA", (int(r * 6), int(r * 6)), (0, 0, 0, 0))
            ImageDraw.Draw(img).ellipse((r * 1.5, r * 1.5, r * 4.5, r * 4.5), fill=(*col, key[2] * 6))
            img = img.filter(ImageFilter.GaussianBlur(r * 0.8))
            if len(self._glow_cache) > 200:
                self._glow_cache.clear()
            self._glow_cache[key] = img
        return img

    def _draw_base(self, canvas, shown, lines, text_w, text_h, bx0, by0, by1, g, now):
        """Тень, блок и текст (чёткий слой + мягко размытый + лёгкое свечение)."""
        s = self.s
        W = g["W"]
        img = self.shadow.make(canvas, (bx0, by0 + int(7 * s), bx0 + W, by1 + int(7 * s)))
        img.alpha_composite(self._box(W, by1 - by0), (bx0, by0))
        sharp = Image.new("RGBA", (text_w, text_h), (0, 0, 0, 0))
        soft = Image.new("RGBA", (text_w, text_h), (0, 0, 0, 0))
        ds, dsoft = ImageDraw.Draw(sharp), ImageDraw.Draw(soft)
        n = len(lines)
        x_end, y_last = 0.0, text_h - self.line_h + self.shift
        any_soft = gliding = False
        for li, line in enumerate(lines):
            y = text_h - (n - li) * self.line_h + self.shift
            if y <= -self.line_h or y >= text_h:
                continue
            for x, i, width in line:
                entry = shown[i]
                w, style, born, since = entry[:4]
                if len(entry) > 4:
                    # слово сдвинулось в строке (модель поправила слово перед ним) — доезжает, а не прыгает;
                    # на другую строку — сразу: переезд через всю строку выглядит хуже прыжка
                    pos = entry[4]
                    if pos is None or pos[1] != li:
                        entry[4] = [float(x), li]
                    elif abs(pos[0] - x) > 0.3:
                        pos[0] += (x - pos[0]) * self._glide_k
                        x, gliding = pos[0], True
                    else:
                        pos[0] = float(x)
                k = _ease((now - born) / self.FADE) if now >= born else 0.0
                if k <= 0:
                    continue
                if k > 0.25:
                    x_end, y_last = x + width, y                # курсор — сразу за последним показанным
                yy = y + (1 - k) * 4 * s
                if style == "live":
                    dsoft.text((x, yy), w, font=self.f_main, fill=(236, 238, 245, int(235 * k)))
                    ds.text((x, yy), w, font=self.f_main, fill=(236, 238, 245, int(70 * k)))
                    any_soft = True
                elif style == "main":
                    kc = _ease((now - since) / self.SHARPEN)          # из размытого — в чёткий
                    if kc < 1:
                        dsoft.text((x, yy), w, font=self.f_main, fill=(245, 245, 247, int(235 * k * (1 - kc))))
                        any_soft = True
                    ds.text((x, yy), w, font=self.f_main, fill=(245, 245, 247, int(255 * k * (0.27 + 0.73 * kc))))
                else:
                    ds.text((x, yy), w, font=self.f_main, fill=(*self.COLORS[style], int(255 * k)))
            if li == n - 1 and not line:                        # пустая строка после «новой строки»
                x_end, y_last = 0.0, y
        self._gliding = gliding
        layer = Image.new("RGBA", (text_w, text_h), (0, 0, 0, 0))
        small = sharp.resize((max(1, text_w // 3), max(1, text_h // 3)), Image.BILINEAR)
        glow = small.filter(ImageFilter.GaussianBlur(2.2 * s)).resize((text_w, text_h), Image.BILINEAR)
        ga = np.asarray(glow).copy()
        ga[..., 3] = (ga[..., 3] * 0.45).astype(np.uint8)
        layer.alpha_composite(Image.fromarray(ga, "RGBA"))
        if any_soft:
            layer.alpha_composite(soft.filter(ImageFilter.GaussianBlur(1.6 * s)))
        layer.alpha_composite(sharp)
        if n > self.MAX_LINES or self.shift > 1:                # верх растворяется, если строки уходят вверх
            fade = int(11 * s)
            a = np.asarray(layer).copy()
            ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]
            a[:fade, :, 3] = (a[:fade, :, 3] * ramp).astype(np.uint8)
            layer = Image.fromarray(a, "RGBA")
        img.alpha_composite(layer, (bx0 + g["pad_x"], by0 + g["pad_top"]))
        return img, x_end, y_last


class CompactBubble(DictationBubble):
    """Компактное окошко диктовки — капсула в одну строку внизу экрана.

    Слева пляшет индикатор голоса, посередине — ваши слова: новые мягко проявляются, строка плавно
    уезжает влево, а старые слова растворяются у левого края. Справа — язык и время записи.
    Анимации те же, что у большого окошка (DictationBubble), меняется только раскладка."""
    WIDTH = 460
    HEIGHT = 46
    PAD_X = 18
    META = {"live": (142, 142, 150), "busy": (196, 181, 253), "done": (110, 231, 183), "warn": (252, 165, 165)}

    def __init__(self, root, scale):
        super().__init__(root, scale)
        s = scale
        self.f_main = _font("seguisb.ttf", int(14.5 * s))
        self.space = self.f_main.getlength(" ")
        self.line_h = int(self.f_main.size * 1.45)
        self.f_meta = _font("seguisb.ttf", int(11.5 * s))
        self.shadow = Shadow(11 * s, alpha=140)
        self.xoff = 0.0                       # насколько строка уехала влево (плавно догоняет target)
        self.target_xoff = 0.0
        self._t_x = time.perf_counter()

    def set_state(self, state: str, lang: str = "", done_label: str = ""):
        if state == "rec" and self.state != "rec":
            self.xoff = self.target_xoff = 0.0
        super().set_state(state, lang, done_label)

    def animate(self) -> bool:
        busy = super().animate()
        now = time.perf_counter()
        dt, self._t_x = min(0.1, now - self._t_x), now
        self.xoff += (self.target_xoff - self.xoff) * min(1.0, dt * 9)
        if abs(self.xoff - self.target_xoff) < 0.5:
            self.xoff = self.target_xoff
        return busy or self.xoff != self.target_xoff

    def _meta(self) -> tuple[str, tuple]:
        if self.state == "rec":
            sec = int(time.time() - self.started)
            return f"{self.lang} · {sec // 60}:{sec % 60:02d}", self.META["live"]
        if self.state == "busy":
            return "Уточняю…", self.META["busy"]
        if self.state == "done":
            return self.done_label, self.META["done"]
        return "", self.META["live"]

    def render(self) -> Image.Image:
        if self.problem:
            return self._render_problem()
        s = self.s
        W, H = int(self.WIDTH * s), int(self.HEIGHT * s)
        margin = int(36 * s)
        pad = int(self.PAD_X * s)
        canvas = (W + 2 * margin, H + 2 * margin)
        bx0, by0 = margin, margin
        bx1, by1 = bx0 + W, by0 + H
        img = self.shadow.make(canvas, (bx0, by0 + int(5 * s), bx1, by1 + int(5 * s)))
        self._body(img, (bx0, by0, bx1, by1), radius=H // 2)
        d = ImageDraw.Draw(img)
        cy = by0 + H / 2
        # слева — индикатор: голос / «уточняю» / галочка «готово»
        ind_w = self._bars_w()
        if self.state in ("rec", "busy"):
            self._draw_bars(d, bx0 + pad, cy)
        elif self.state == "done":
            r = 9 * s
            cx = bx0 + pad + ind_w / 2
            d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(16, 185, 129, 255))
            d.line((cx - r * 0.45, cy + r * 0.02, cx - r * 0.1, cy + r * 0.38, cx + r * 0.5, cy - r * 0.35),
                   fill=(255, 255, 255, 255), width=max(2, int(2.2 * s)), joint="curve")
        # справа — язык и время, «Уточняю…» или «Вставлено»
        meta, meta_col = self._meta()
        mw = self.f_meta.getlength(meta) if meta else 0
        mx = bx1 - pad - mw
        if meta:
            d.text((mx, cy), meta, font=self.f_meta, fill=(*meta_col, 255), anchor="lm")
        # посередине — слова в одну строку
        tx0 = bx0 + pad + ind_w + int(12 * s)
        tx1 = (mx - int(14 * s)) if meta else (bx1 - pad)
        area = max(10, int(tx1 - tx0))
        layer = Image.new("RGBA", (area, H), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        shown = self.words or [[w, "ph", 0.0, 0.0] for w in self._tokens(self.placeholder)]
        widths = [self.f_main.getlength(w) if w != "\n" else 0.0 for w, *_ in shown]
        xs, x = [], 0.0
        for w in widths:
            xs.append(x)
            x += w + (self.space if w else 0.0)
        total = max(0.0, x - self.space)
        self.target_xoff = max(0.0, total - area)
        now = time.time()
        for (w, style, born, since, *_), x0, ww in zip(shown, xs, widths, strict=True):
            x = x0 - self.xoff
            if not ww or x + ww < 0 or x > area:
                continue
            k = _ease((now - born) / self.FADE)
            col = self.COLORS[style]
            if style == "main":
                kb = _ease((now - since) / self.BRIGHTEN)
                g = self.COLORS["live"]
                col = tuple(int(g[c] + (col[c] - g[c]) * kb) for c in range(3))
            ld.text((x, H / 2 + (1 - k) * 4 * s), w, font=self.f_main, fill=(*col, int(255 * k)), anchor="lm")
        if self.xoff > 1:                                     # старые слова растворяются у левого края
            fade = min(area, int(42 * s))
            a = np.asarray(layer).copy()
            ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[None, :] ** 1.5
            a[:, :fade, 3] = (a[:, :fade, 3] * ramp).astype(np.uint8)
            layer = Image.fromarray(a, "RGBA")
        img.alpha_composite(layer, (int(tx0), by0))
        self.last_size = canvas
        return img

    def _render_problem(self) -> Image.Image:
        """Предупреждение (например, «микрофон выключен») — в несколько строк, красным."""
        s = self.s
        W = int(self.WIDTH * s)
        margin, pad = int(36 * s), int(self.PAD_X * s)
        styles = {"warn": {"font": self.f_main, "fill": (*self.META["warn"], 255)}}
        lines = wrap_runs([(self.problem, "warn")], styles, W - 2 * pad - int(20 * s))
        line_h = int(self.f_main.size * 1.45)
        H = max(int(self.HEIGHT * s), len(lines) * line_h + 2 * int(12 * s))
        canvas = (W + 2 * margin, H + 2 * margin)
        bx0, by0 = margin, margin
        img = self.shadow.make(canvas, (bx0, by0 + int(5 * s), bx0 + W, by0 + H + int(5 * s)))
        self._body(img, (bx0, by0, bx0 + W, by0 + H), radius=min(H // 2, int(22 * s)))
        d = ImageDraw.Draw(img)
        r = 4 * s
        d.ellipse((bx0 + pad, by0 + H / 2 - r, bx0 + pad + 2 * r, by0 + H / 2 + r), fill=(239, 68, 68, 255))
        y = by0 + (H - len(lines) * line_h) / 2
        for line in lines:
            text = "".join(piece for piece, _ in line).lstrip()
            d.text((bx0 + pad + int(20 * s), y), text, font=self.f_main, fill=styles["warn"]["fill"])
            y += line_h
        self.last_size = canvas
        return img


class LectureBubble(Bubble):
    """Окно лекции — как страница книги: весь текст остаётся, его можно листать колёсиком назад; новые слова
    мягко проявляются по одному. Сверху — состояние, время записи и кнопки «Пауза», «Копировать», «×».
    Окно можно перетащить мышкой; закрывается только крестиком."""
    WIDTH = 480
    MAX_LINES = 6
    RADIUS = 24
    FADE = 0.35              # с — новое слово проявляется
    STAGGER = 0.045          # с — слова пачки появляются одно за другим
    SCROLL_SPEED = 12        # как быстро строки доезжают при прокрутке (~0,25 с)
    TICK_MS = 33
    STATES = {               # состояние → (подпись, цвет точки, пульсирует)
        "rec": ("Запись", (239, 68, 68), True),
        "paused": ("Пауза", (245, 158, 11), False),
        "saving": ("Сохраняю…", (167, 139, 250), True),
        "idle": ("", (110, 112, 122), False),
    }

    def __init__(self, root, scale, on_close, on_copy, on_open, on_pause=lambda: None, on_moved=lambda pos: None):
        super().__init__(root, scale, clickable=True)
        s = scale
        self.f_main = _font("seguisb.ttf", int(15.5 * s))
        self.f_head = _font("seguisb.ttf", int(13 * s))
        self.f_chip = _font("seguisb.ttf", int(11.5 * s))
        self.f_small = _font("segoeui.ttf", int(11 * s))
        self.f_close = _font("segoeui.ttf", int(16 * s))
        self.line_h = int(self.f_main.size * 1.5)
        self.shadow = Shadow(18 * s, alpha=170)
        self.on_close, self.on_copy, self.on_open = on_close, on_copy, on_open
        self.on_pause, self.on_moved = on_pause, on_moved
        self.win.on_click = self._click
        self.win.on_wheel = self._wheel
        self.win.on_move = self._move
        self.win.on_down = self._down
        self.state = "idle"
        self.src_title = "Слушаю"
        self.lang = "en"
        self.mode = ""
        self.hint = ""
        self.path = ""
        self.copied = False
        self.last_text = ""
        self.copy_text = ""                 # что копирует кнопка: перевод, а без перевода — английский текст
        self.words: list[list] = []         # [слово, стиль, когда появилось]
        self.follow = True
        self.scroll = 0.0                   # px: насколько текст пролистан от начала
        self.yshift = 0.0                   # px: текст ещё доезжает после прокрутки
        self._t_anim = time.perf_counter()
        self.rec_started = 0.0              # время записи: пауза его останавливает
        self.rec_total = 0.0
        self.buttons: list[tuple[tuple[int, int, int, int], str]] = []
        self.hover = None
        self.pos = None                     # своё место на экране (перетащили мышкой) — левый верхний угол
        self._drag = None
        self._box_cache: dict = {}
        self._max_scroll = 0.0

    # — состояния —
    def start_session(self, title: str, lang: str):
        """Новая лекция — с чистой страницы."""
        self.src_title, self.lang = title, lang
        self.words, self.copy_text, self.last_text, self.path = [], "", "", ""
        self.follow, self.scroll, self.yshift = True, 0.0, 0.0
        self.rec_total, self.rec_started = 0.0, time.time()
        self.hint = ""
        self.state = "rec"

    def listening(self, en: str, live: str, ru: str | None = None, pending: str = ""):
        """Текст лекции вживую. ru — перевод по ходу (субтитры): белым — русский, серым — английский,
        который ещё не переведён (последние фразы и живой хвост)."""
        self.last_text = (en + " " + live).strip()
        if ru is not None:
            main, tail = ru, (pending + " " + live).strip()
            self.copy_text = ru or en
        else:
            main, tail = en, live
            self.copy_text = en
        self._set_words([(main, "main"), (tail, "live")])

    def paused(self):
        if self.state == "rec":
            self.rec_total += time.time() - self.rec_started
        self.state = "paused"

    def resumed(self):
        if self.state != "rec":
            self.rec_started = time.time()
        self.state = "rec"

    def saving(self):
        if self.state == "rec":
            self.rec_total += time.time() - self.rec_started
        self.state = "saving"

    # совместимость со старыми вызовами
    def translating(self, en: str):
        self.saving()

    def done(self, en: str, ru: str, path: str = ""):
        self.path = path or self.path
        self.copy_text = ru or en
        self.paused()

    def set_path(self, path: str):
        self.path = path

    def set_mode(self, text: str):
        self.mode = text

    def set_hint(self, text: str):
        self.hint = text

    def flash_copied(self):
        self.copied = True
        if self.visible:
            self.refresh()
        self.root.after(1600, lambda: (setattr(self, "copied", False), self.visible and self.refresh()))

    @property
    def ru(self) -> str:                    # app.py копирует panel.ru
        return self.copy_text

    # — слова: новые проявляются по одному, уже показанные не мигают —
    @staticmethod
    def _tokens(runs) -> list[tuple[str, str]]:
        out = []
        for text, style in runs:
            for para in text.split("\n"):
                out += [(w, style) for w in para.split(" ") if w]
        return out

    def _set_words(self, runs):
        import difflib
        new = self._tokens(runs)
        old = self.words
        now = time.time()
        born: list[float | None] = [None] * len(new)
        sm = difflib.SequenceMatcher(None, [_norm_word(w[0]) or w[0] for w in old],
                                     [_norm_word(w) or w for w, _ in new], autojunk=False)
        for a, b, size in sm.get_matching_blocks():
            for k in range(size):
                if old[a + k][1] == new[b + k][1]:
                    born[b + k] = old[a + k][2]
        fresh = [i for i, b in enumerate(born) if b is None]
        step = min(self.STAGGER, 0.5 / max(1, len(fresh)))
        for n, i in enumerate(fresh):
            born[i] = now + n * step
        self.words = [[w, st, born[i]] for i, (w, st) in enumerate(new)]

    # — раскладка —
    def _lines(self, width: float) -> list[list[tuple[float, int]]]:
        """Строки: [(x, индекс слова)]."""
        lines: list[list] = [[]]
        x, space = 0.0, self.f_main.getlength(" ")
        for i, (w, _st, _b) in enumerate(self.words):
            ww = self.f_main.getlength(w)
            if lines[-1] and x + space + ww > width:
                lines.append([])
                x = 0.0
            if lines[-1]:
                x += space
            lines[-1].append((x, i))
            x += ww
        return lines

    def _hint_lines(self, width: float) -> list[str]:
        """Подсказка внизу; не влезает в строку — «Alt+X …» переносится на вторую, а не обрезается."""
        if not self.hint:
            return []
        f = self.f_small
        if f.getlength(self.hint) <= width:
            return [self.hint]
        head, sep, tail = self.hint.rpartition("   ·   ")
        if not sep:
            return [self._fit(self.hint, f, width)]
        return [self._fit(head, f, width), self._fit(tail, f, width)] if head.strip() else [self._fit(tail, f, width)]

    @staticmethod
    def _fit(text: str, font, width: float) -> str:
        if font.getlength(text) <= width:
            return text
        while text and font.getlength(text + "…") > width:
            text = text[:-1]
        return text.rstrip() + "…"

    # — отрисовка —
    def _box(self, w: int, h: int) -> Image.Image:
        """Блок как тёмное стекло: еле заметный свет сверху, тонкая кромка и блик по верхнему краю."""
        key = (w, h)
        img = self._box_cache.get(key)
        if img is None:
            s = self.s
            r = min(int(self.RADIUS * s), h // 2)
            t = np.linspace(0, 1, h)[:, None, None]
            top, bottom = np.array([30, 30, 36]), np.array([11, 11, 14])
            grad = top * (1 - np.minimum(1, t * 2.2)) + bottom * np.minimum(1, t * 2.2)
            img = Image.fromarray(np.repeat(grad, w, axis=1).astype(np.uint8), "RGB").convert("RGBA")
            mask = Image.new("L", (w, h), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), r, fill=248)
            img.putalpha(mask)
            d = ImageDraw.Draw(img)
            lw = max(1, int(s))
            d.rounded_rectangle((0, 0, w - 1, h - 1), r, outline=(255, 255, 255, 26), width=lw)
            d.line((r, 0, w - r, 0), fill=(255, 255, 255, 46), width=lw)
            if len(self._box_cache) > 40:
                self._box_cache.clear()
            self._box_cache[key] = img
        return img

    def _chip(self, d, x1: float, y: float, label: str, action: str, icon: str = "") -> float:
        """Кнопка-«таблетка» правым краем в x1; возвращает её левый край."""
        s = self.s
        h = int(24 * s)
        tw = self.f_chip.getlength(label) if label else 0
        iw = int(9 * s) if icon else 0
        w = int(tw + iw + (int(6 * s) if icon and label else 0) + 2 * int(10 * s)) if label else h
        x0 = x1 - w
        hot = self.hover == action
        d.rounded_rectangle((x0, y, x1, y + h), h // 2, fill=(255, 255, 255, 34 if hot else 16))
        col = (110, 231, 183, 255) if action == "copy" and self.copied else (226, 226, 232, 255)
        cx = x0 + int(10 * s)
        cy = y + h / 2
        if icon == "pause":
            bw, bh = 2.4 * s, 9 * s
            d.rounded_rectangle((cx, cy - bh / 2, cx + bw, cy + bh / 2), bw / 2, fill=col)
            d.rounded_rectangle((cx + 4.6 * s, cy - bh / 2, cx + 4.6 * s + bw, cy + bh / 2), bw / 2, fill=col)
        elif icon == "play":
            d.polygon([(cx, cy - 4.8 * s), (cx, cy + 4.8 * s), (cx + 8 * s, cy)], fill=col)
        if label:
            d.text((cx + iw + (int(6 * s) if icon else 0), cy), label, font=self.f_chip, fill=col, anchor="lm")
        else:                                                  # × — круглая кнопка
            d.text((x0 + h / 2, cy - s), "×", font=self.f_close, fill=(200, 200, 208, 255), anchor="mm")
        self.buttons.append(((int(x0), int(y), int(x1), int(y + h)), action))
        return x0

    def render(self) -> Image.Image:
        s = self.s
        W = int(self.WIDTH * s)
        m = int(40 * s)                                        # поле под тень
        pad_x, pad_top, pad_bot = int(22 * s), int(16 * s), int(14 * s)
        head_h, gap = int(26 * s), int(12 * s)
        text_w = W - 2 * pad_x - int(8 * s)                    # справа — место под полосу прокрутки
        lines = self._lines(text_w) if self.words else []
        n_vis = max(1, min(self.MAX_LINES, len(lines)))
        body_h = n_vis * self.line_h
        hints = self._hint_lines(W - 2 * pad_x)
        foot_h = (int(10 * s) + len(hints) * int(17 * s)) if hints else 0
        box_h = pad_top + head_h + gap + body_h + foot_h + pad_bot
        canvas = (W + 2 * m, box_h + 2 * m)
        bx0, by0 = m, m
        img = self.shadow.make(canvas, (bx0, by0 + int(8 * s), bx0 + W, by0 + box_h + int(8 * s)))
        img.alpha_composite(self._box(W, box_h), (bx0, by0))
        ov = Image.new("RGBA", canvas, (0, 0, 0, 0))     # полупрозрачное — на своём слое: ImageDraw не смешивает
        d = ImageDraw.Draw(ov)

        # шапка: точка состояния, «Запись · EN · 12:34», справа кнопки
        self.buttons = []
        hy = by0 + pad_top
        label, col, pulsing = self.STATES.get(self.state, self.STATES["idle"])
        cx, cy = bx0 + pad_x + int(5 * s), hy + head_h / 2
        a = int(140 + 115 * self.pulse) if pulsing else 255
        if pulsing:
            glow = Image.new("RGBA", (int(24 * s), int(24 * s)), (0, 0, 0, 0))
            ImageDraw.Draw(glow).ellipse((7 * s, 7 * s, 17 * s, 17 * s), fill=(*col, int(a * 0.5)))
            img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(3 * s)), (int(cx - 12 * s), int(cy - 12 * s)))
        r = 4.5 * s
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(*col, a))
        x1 = bx0 + W - pad_x + int(4 * s)
        x1 = self._chip(d, x1, hy + (head_h - int(24 * s)) / 2, "", "close") - int(6 * s)
        if self.copy_text:
            x1 = self._chip(d, x1, hy + (head_h - int(24 * s)) / 2,
                            "Скопировано ✓" if self.copied else "Копировать", "copy") - int(6 * s)
        if self.state == "rec":
            x1 = self._chip(d, x1, hy + (head_h - int(24 * s)) / 2, "Пауза", "pause", "pause") - int(6 * s)
        elif self.state == "paused":
            x1 = self._chip(d, x1, hy + (head_h - int(24 * s)) / 2, "Продолжить", "pause", "play") - int(6 * s)
        if self.path and self.state == "paused":
            x1 = self._chip(d, x1, hy + (head_h - int(24 * s)) / 2, "Файл", "open") - int(6 * s)
        sec = self.rec_total + (time.time() - self.rec_started if self.state == "rec" else 0)
        title = f"{label} · {self.lang.upper()}" if label else self.lang.upper()
        tx = cx + int(12 * s)
        title = self._fit(title, self.f_head, x1 - tx - int(60 * s))
        d.text((tx, cy), title, font=self.f_head, fill=(236, 236, 240, 255), anchor="lm")
        tw = self.f_head.getlength(title)
        timer = f"{int(sec) // 60}:{int(sec) % 60:02d}"
        d.text((tx + tw + int(8 * s), cy), timer, font=self.f_head, fill=(128, 130, 140, 255), anchor="lm")

        # текст — страница: весь текст на месте, видно последние строки (или пролистанное место)
        ty = hy + head_h + gap
        total_h = len(lines) * self.line_h
        self._max_scroll = max(0.0, total_h - body_h)
        if self.follow:
            target = self._max_scroll
            if target > self.scroll:                           # новая строка — поднимается плавно
                self.yshift += target - self.scroll
            self.scroll = target
        self.scroll = max(0.0, min(self.scroll, self._max_scroll))
        self.yshift = max(-body_h, min(body_h, self.yshift))
        layer = Image.new("RGBA", (text_w, body_h), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        now = time.time()
        colors = {"main": (244, 244, 247), "live": (138, 140, 152), "ph": (110, 112, 122)}
        if not self.words:
            ld.text((0, 0), "Жду речь — слова появятся здесь…", font=self.f_main, fill=(*colors["ph"], 255))
        for li, line in enumerate(lines):
            y = li * self.line_h - self.scroll + self.yshift
            if y <= -self.line_h or y >= body_h:
                continue
            for x, i in line:
                w, st, born = self.words[i]
                k = _ease((now - born) / self.FADE) if now >= born else 0.0
                if k <= 0:
                    continue
                col = colors.get(st, colors["main"])
                ld.text((x, y + (1 - k) * 4 * s), w, font=self.f_main, fill=(*col, int(255 * k)))
        fade = min(body_h // 2, int(16 * s))
        a_ = np.asarray(layer).copy()
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        if self.scroll - self.yshift > 1:                      # сверху есть ещё текст — край растворяется
            a_[:fade, :, 3] = (a_[:fade, :, 3] * ramp[:, None]).astype(np.uint8)
        if self.scroll < self._max_scroll - 1:                 # снизу тоже (пролистали назад)
            a_[-fade:, :, 3] = (a_[-fade:, :, 3] * ramp[::-1, None]).astype(np.uint8)
        img.alpha_composite(Image.fromarray(a_, "RGBA"), (bx0 + pad_x, ty))
        if self._max_scroll > 0:                               # тонкая полоса прокрутки
            bar_h = max(int(18 * s), body_h * body_h / total_h)
            bar_y = ty + (body_h - bar_h) * (self.scroll / self._max_scroll)
            sx = bx0 + W - pad_x + int(6 * s)
            d.rounded_rectangle((sx, bar_y, sx + int(3 * s), bar_y + bar_h), int(2 * s), fill=(255, 255, 255, 44))

        # подвал: источник, прогресс, подсказка
        fy = ty + body_h + int(10 * s)
        for i, line in enumerate(hints):
            d.text((bx0 + pad_x, fy + i * int(17 * s)), line, font=self.f_small, fill=(112, 114, 124, 255))
        img.alpha_composite(ov)
        self.origin = (bx0, by0)
        self.last_size = canvas
        return img

    # — показ: своё место (перетащили) или по центру внизу —
    def refresh(self):
        img = self.render()
        left, top, right, bottom = work_area()
        w, h = img.size
        m = int(40 * self.s)
        if self.pos is not None:                               # левый верхний угол блока; не уходим за экран
            x = min(max(self.pos[0], left), right - (w - 2 * m)) - m
            y = min(max(self.pos[1], top), bottom - (h - 2 * m)) - m
        else:
            x = (left + right - w) // 2
            y = bottom - h - self.bottom_offset + m
        self.win.update(img, x, y, self.alpha)

    def relayout(self, bottom_offset: int):
        self.bottom_offset = bottom_offset
        if self.visible:
            self.refresh()

    # — анимация —
    def animate(self) -> bool:
        now = time.perf_counter()
        dt, self._t_anim = min(0.1, now - self._t_anim), now
        moving = bool(self.yshift)
        if moving:
            self.yshift *= math.exp(-dt * self.SCROLL_SPEED)
            if abs(self.yshift) < 0.5:
                self.yshift = 0.0
        self.pulse = 0.575 + 0.425 * math.cos(now * 4.2)
        t = time.time()
        fading = any(t - w[2] < self.FADE for w in self.words[-60:])
        return True if (moving or fading or self.state in ("rec", "saving")) else False

    def tick_ms(self) -> int:
        t = time.time()
        busy = self.yshift or any(t - w[2] < self.FADE for w in self.words[-60:])
        return 16 if busy else self.TICK_MS

    # — мышь —
    def _hit(self, x, y):
        for (x0, y0, x1, y1), action in self.buttons:
            if x0 <= x <= x1 and y0 <= y <= y1:
                return action
        return None

    def _down(self, x, y):
        if self._hit(x, y) is None:                            # не по кнопке — тащим окно
            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            m = int(40 * self.s)
            self._drag = (pt.x, pt.y, self.win.pos[0] + m, self.win.pos[1] + m, False)
            user32.SetCapture(self.win.hwnd)

    def _move(self, x, y):
        if self._drag:
            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            sx, sy, bx, by, moved = self._drag
            dx, dy = pt.x - sx, pt.y - sy
            if moved or abs(dx) + abs(dy) > 4:
                self._drag = (sx, sy, bx, by, True)
                self.pos = (bx + dx, by + dy)
                m = int(40 * self.s)
                if self.win.img is not None:
                    self.win.update(self.win.img, self.pos[0] - m, self.pos[1] - m, self.alpha)
            return
        hot = self._hit(x, y)
        self.win.hover_hand = hot is not None
        if hot != self.hover:
            self.hover = hot
            self.refresh()

    def _click(self, x, y):
        if self._drag:
            moved = self._drag[4]
            self._drag = None
            user32.ReleaseCapture()
            if moved:
                self.on_moved(self.pos)
                self.refresh()
                return
        action = self._hit(x, y)
        if action == "close":
            self.on_close()
        elif action == "copy":
            self.on_copy()
        elif action == "pause":
            self.on_pause()
        elif action == "open" and self.path:
            self.on_open(self.path)

    def _wheel(self, delta: int):
        before = self.scroll
        self.scroll = max(0.0, min(self._max_scroll, self.scroll - (delta / 120) * self.line_h * 2))
        self.yshift += self.scroll - before
        self.follow = self.scroll >= self._max_scroll - 1      # долистали до конца — снова следим за текстом
        self.refresh()
