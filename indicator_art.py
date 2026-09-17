"""Native, supersampled artwork for the dictation badge. No model or GUI lifecycle here."""
import ctypes
import ctypes.wintypes as wt
import math

gdi = ctypes.WinDLL('gdi32', use_last_error=True)
ui = ctypes.WinDLL('user32', use_last_error=True)

def _api(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, list(args)
    return fn

_api(gdi, 'CreateCompatibleDC', wt.HDC, wt.HDC)
_api(gdi, 'CreateCompatibleBitmap', wt.HBITMAP, wt.HDC, ctypes.c_int, ctypes.c_int)
_api(gdi, 'SelectObject', wt.HGDIOBJ, wt.HDC, wt.HGDIOBJ)
_api(gdi, 'DeleteObject', wt.BOOL, wt.HGDIOBJ)
_api(gdi, 'DeleteDC', wt.BOOL, wt.HDC)
_api(gdi, 'GetStockObject', wt.HGDIOBJ, ctypes.c_int)
_api(gdi, 'CreateSolidBrush', wt.HBRUSH, wt.COLORREF)
_api(gdi, 'RoundRect', wt.BOOL, wt.HDC, *([ctypes.c_int] * 6))
_api(gdi, 'Ellipse', wt.BOOL, wt.HDC, *([ctypes.c_int] * 4))
_api(gdi, 'SetBkMode', ctypes.c_int, wt.HDC, ctypes.c_int)
_api(gdi, 'SetTextColor', wt.COLORREF, wt.HDC, wt.COLORREF)
_api(gdi, 'CreateFontW', wt.HFONT, *([ctypes.c_int] * 5), *([wt.DWORD] * 8), wt.LPCWSTR)
_api(gdi, 'SetStretchBltMode', ctypes.c_int, wt.HDC, ctypes.c_int)
_api(gdi, 'SetBrushOrgEx', wt.BOOL, wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
_api(gdi, 'StretchBlt', wt.BOOL, wt.HDC, *([ctypes.c_int] * 4), wt.HDC,
     *([ctypes.c_int] * 4), wt.DWORD)
_api(ui, 'FillRect', ctypes.c_int, wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH)
_api(ui, 'DrawTextW', ctypes.c_int, wt.HDC, wt.LPCWSTR, ctypes.c_int,
     ctypes.POINTER(wt.RECT), wt.UINT)

def rgb(hex_color):
    r, g, b = bytes.fromhex(hex_color)
    return r | g << 8 | b << 16

STATES = {
    'listen': ('Listening', 'Ready when you are', 'CED9EA'),
    'speech': ('Listening', '', '70E5BB'),
    'work': ('Finishing', 'One moment', 'F3C777'),
    'held': ('Text waiting', 'Return to your window', '8FBFFF'),
    'loading': ('Starting', 'Getting ready', 'B7ADF4'),
    'error': ('Dictation paused', 'Text saved; check status', 'FF9A9E'),
    'copied': ('Copied', 'Last dictation', '70E5BB'),
}

def paint(hdc, width, height, state, level=0.0, phase=0.0):
    """Paint compact artwork; LayeredSurface supplies the antialiased transparent outline."""
    scale = 3
    w, h = width * scale, height * scale
    factor = h / 32
    dc = gdi.CreateCompatibleDC(hdc)
    bitmap = gdi.CreateCompatibleBitmap(hdc, w, h)
    if not dc or not bitmap:
        if bitmap:
            gdi.DeleteObject(bitmap)
        if dc:
            gdi.DeleteDC(dc)
        return
    old_bitmap = gdi.SelectObject(dc, bitmap)
    old_pen = gdi.SelectObject(dc, gdi.GetStockObject(8))  # NULL_PEN
    brushes, fonts = [], []

    def brush(color):
        b = gdi.CreateSolidBrush(rgb(color))
        brushes.append(b)
        return b

    def shape(box, color, radius=0, ellipse=False):
        previous = gdi.SelectObject(dc, brush(color))
        coords = [round(v * factor) for v in box]
        if ellipse:
            gdi.Ellipse(dc, *coords)
        else:
            r = max(1, round(radius * 2 * factor))
            gdi.RoundRect(dc, *coords, r, r)
        gdi.SelectObject(dc, previous)

    def text(value, x, y, size, color, weight=400):
        font = gdi.CreateFontW(-round(size * factor), 0, 0, 0, weight,
                               0, 0, 0, 1, 0, 0, 4, 0, 'Segoe UI')
        fonts.append(font)
        previous = gdi.SelectObject(dc, font)
        gdi.SetBkMode(dc, 1)
        gdi.SetTextColor(dc, rgb(color))
        rect = wt.RECT(round(x * factor), round(y * factor), w - round(9 * factor), h)
        ui.DrawTextW(dc, value, -1, ctypes.byref(rect), 0x20 | 0x100 | 0x800)  # single/no clip/no prefix
        gdi.SelectObject(dc, previous)

    try:
        ui.FillRect(dc, ctypes.byref(wt.RECT(0, 0, w, h)), brush('151A23'))
        label, detail, accent = STATES.get(state, STATES['listen'])
        if state in ('held', 'error'):
            shape((12, 10, 15, 22), accent, 1.5)
            shape((19, 10, 22, 22), accent, 1.5)
        elif state in ('work', 'loading'):
            for i in range(8):
                angle = i * math.tau / 8 - math.pi / 2
                x, y = 17 + 7 * math.cos(angle), 16 + 7 * math.sin(angle)
                active = i == int(phase * 8) % 8
                shape((x - 1.2, y - 1.2, x + 1.2, y + 1.2),
                      accent if active else '515A69', ellipse=True)
        else:
            # Rounded capsule and U-shaped cradle, with no square junctions.
            shape((11, 13, 23, 22), accent, 6)
            shape((12.7, 11, 21.3, 20), '151A23', 4.3)
            shape((14, 7.5, 20, 18.5), accent, 3)
            shape((16.2, 21, 17.8, 24), accent, .8)
            shape((13, 23, 21, 24.6), accent, .8)
        level = max(0.0, min(1.0, level)) if state == 'speech' else 0
        for i in range(5):
            envelope = (0.45, 0.8, 1.0, 0.7, 0.4)[i]
            motion = .7 + .3 * math.sin(phase * 8 + i * .9)
            bar = 3 + 13 * level * envelope * motion
            x = 33 + i * 5.5
            shape((x, 16 - bar / 2, x + 2.8, 16 + bar / 2), accent, 1.4)

        old_mode = gdi.SetStretchBltMode(hdc, 4)  # HALFTONE
        origin = wt.POINT()
        gdi.SetBrushOrgEx(hdc, 0, 0, ctypes.byref(origin))
        gdi.StretchBlt(hdc, 0, 0, width, height, dc, 0, 0, w, h, 0x00CC0020)
        gdi.SetBrushOrgEx(hdc, origin.x, origin.y, None)
        gdi.SetStretchBltMode(hdc, old_mode)
    finally:
        gdi.SelectObject(dc, old_pen)
        gdi.SelectObject(dc, old_bitmap)
        for obj in brushes + fonts:
            gdi.DeleteObject(obj)
        gdi.DeleteObject(bitmap)
        gdi.DeleteDC(dc)


class BitmapInfo(ctypes.Structure):
    _fields_ = [('size', wt.DWORD), ('width', wt.LONG), ('height', wt.LONG),
                ('planes', wt.WORD), ('bits', wt.WORD), ('compression', wt.DWORD),
                ('image_size', wt.DWORD), ('xppm', wt.LONG), ('yppm', wt.LONG),
                ('colors', wt.DWORD), ('important', wt.DWORD)]

class Blend(ctypes.Structure):
    _fields_ = [('operation', ctypes.c_byte), ('flags', ctypes.c_byte),
                ('alpha', ctypes.c_byte), ('format', ctypes.c_byte)]

_api(gdi, 'CreateDIBSection', wt.HBITMAP, wt.HDC, ctypes.c_void_p, wt.UINT,
     ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD)
_api(gdi, 'GdiFlush', wt.BOOL)
_api(ui, 'UpdateLayeredWindow', wt.BOOL, wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT),
     ctypes.POINTER(wt.SIZE), wt.HDC, ctypes.POINTER(wt.POINT), wt.COLORREF,
     ctypes.POINTER(Blend), wt.DWORD)


class LayeredSurface:
    """Premultiplied BGRA, including partial coverage on every rounded edge.

    No window region, color key or globally translucent GDI window: those leave jagged or
    unpainted edge pixels when desktop scaling changes. Buffers and the coverage mask are reused.
    """
    def __init__(self, width, height):
        import numpy as np
        self.np, self.width, self.height = np, width, height
        self.dc = gdi.CreateCompatibleDC(None)
        info = BitmapInfo(ctypes.sizeof(BitmapInfo), width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = ctypes.c_void_p()
        self.bitmap = gdi.CreateDIBSection(self.dc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
        if not self.bitmap or not bits.value:
            if self.dc:
                gdi.DeleteDC(self.dc)
            raise OSError('Could not allocate dictation artwork')
        self.old_bitmap = gdi.SelectObject(self.dc, self.bitmap)
        self.pixels = np.ctypeslib.as_array((ctypes.c_ubyte * (width * height * 4)).from_address(bits.value)).reshape(height, width, 4)
        y, x = np.mgrid[:height, :width]
        radius = (height - 3) / 2
        dx = np.maximum(np.abs(x + .5 - width / 2) - (width / 2 - 1.5 - radius), 0)
        dy = np.abs(y + .5 - height / 2)
        distance = np.sqrt(dx * dx + dy * dy) - radius
        self.alpha = (np.clip(.5 - distance, 0, 1) * 248).astype(np.uint16)

    def render(self, state, level, phase):
        paint(self.dc, self.width, self.height, state, level, phase)
        gdi.GdiFlush()
        self.pixels[:, :, :3] = ((self.pixels[:, :, :3].astype(self.np.uint16)
                                  * self.alpha[:, :, None] + 127) // 255).astype(self.np.uint8)
        self.pixels[:, :, 3] = self.alpha.astype(self.np.uint8)

    def show(self, hwnd, x, y, state, level, phase):
        self.render(state, level, phase)
        blend = Blend(0, 0, -1, 1)
        if not ui.UpdateLayeredWindow(hwnd, None, ctypes.byref(wt.POINT(x, y)),
                                     ctypes.byref(wt.SIZE(self.width, self.height)), self.dc,
                                     ctypes.byref(wt.POINT(0, 0)), 0, ctypes.byref(blend), 2):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        if self.dc:
            gdi.SelectObject(self.dc, self.old_bitmap)
            gdi.DeleteObject(self.bitmap)
            gdi.DeleteDC(self.dc)
            self.dc = None
