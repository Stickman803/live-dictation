"""Windows focus identity and clipboard preservation for local dictation."""
import ctypes as c
import ctypes.wintypes as w
import time
from dictation_core import ClipboardChangedError

ui, kernel, gdi, ole = (c.WinDLL(n, use_last_error=True) for n in
                        ('user32', 'kernel32', 'gdi32', 'ole32'))

def api(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, list(args)
    return fn

api(ui, 'GetForegroundWindow', w.HWND)
api(ui, 'GetWindowThreadProcessId', w.DWORD, w.HWND, c.POINTER(w.DWORD))
api(ui, 'OpenDesktopW', w.HANDLE,w.LPCWSTR,w.DWORD,w.BOOL,w.DWORD)
api(ui, 'SetThreadDesktop', w.BOOL,w.HANDLE)
api(ui, 'ClientToScreen', w.BOOL,w.HWND,c.POINTER(w.POINT))
api(ui, 'OpenClipboard', w.BOOL, w.HWND)
api(ui, 'CloseClipboard', w.BOOL)
api(ui, 'EmptyClipboard', w.BOOL)
api(ui, 'EnumClipboardFormats', w.UINT, w.UINT)
api(ui, 'GetClipboardData', w.HANDLE, w.UINT)
api(ui, 'SetClipboardData', w.HANDLE, w.UINT, w.HANDLE)
api(ui, 'GetClipboardSequenceNumber', w.DWORD)
api(ui, 'GetClipboardOwner', w.HWND)
api(kernel, 'GlobalAlloc', w.HANDLE, w.UINT, c.c_size_t)
api(kernel, 'GlobalLock', c.c_void_p, w.HANDLE)
api(kernel, 'GlobalUnlock', w.BOOL, w.HANDLE)
api(kernel, 'GlobalFree', w.HANDLE, w.HANDLE)
api(ole, 'OleDuplicateData', w.HANDLE, w.HANDLE, w.WORD, w.UINT)
api(gdi, 'DeleteObject', w.BOOL, w.HANDLE)
api(gdi, 'DeleteMetaFile', w.BOOL, w.HANDLE)
api(gdi, 'DeleteEnhMetaFile', w.BOOL, w.HANDLE)
api(gdi, 'CopyEnhMetaFileW', w.HANDLE, w.HANDLE, w.LPCWSTR)

class MetaFile(c.Structure):
    _fields_ = [('mode', c.c_int), ('x', c.c_int), ('y', c.c_int), ('handle', w.HANDLE)]

def duplicate(fmt, handle):
    if fmt in (14, 142):
        return gdi.CopyEnhMetaFileW(handle, None)
    mapped = {130: 2, 131: 3}.get(fmt, fmt)
    return ole.OleDuplicateData(handle, mapped, 0)

def free(fmt, handle):
    if fmt in (2, 9, 130):
        gdi.DeleteObject(handle)
    elif fmt in (14, 142):
        gdi.DeleteEnhMetaFile(handle)
    else:
        if fmt in (3, 131):
            ptr = kernel.GlobalLock(handle)
            if ptr:
                gdi.DeleteMetaFile(c.cast(ptr, c.POINTER(MetaFile)).contents.handle)
                kernel.GlobalUnlock(handle)
        kernel.GlobalFree(handle)


class Clipboard:
    def __init__(self, owner):
        self.owner = owner

    def sequence(self):
        return ui.GetClipboardSequenceNumber()

    def open(self):
        for _ in range(5):
            if ui.OpenClipboard(self.owner):
                return True
            time.sleep(.01)
        return False

    @staticmethod
    def release(snapshot):
        for fmt, handle in snapshot:
            free(fmt, handle)

    def snapshot(self):
        if not self.open():
            return None, None
        data = []
        try:
            fmt = 0
            while True:
                fmt = ui.EnumClipboardFormats(fmt)
                if not fmt:
                    break
                source = ui.GetClipboardData(fmt)
                handle = duplicate(fmt, source) if source else None
                if not handle:
                    self.release(data)
                    return None, None  # preserve unsupported clipboard objects in place
                data.append((fmt, handle))
            return data, self.sequence()
        finally:
            ui.CloseClipboard()

    def put_text(self, text, expected):
        raw = text.encode('utf-16-le') + b'\0\0'
        handle = kernel.GlobalAlloc(2, len(raw))
        if not handle:
            return None
        ptr = kernel.GlobalLock(handle)
        if not ptr:
            kernel.GlobalFree(handle)
            return None
        c.memmove(ptr, raw, len(raw))
        kernel.GlobalUnlock(handle)
        if not self.open():
            kernel.GlobalFree(handle)
            return None
        failure = None
        try:
            if self.sequence() != expected or not ui.EmptyClipboard():
                return None
            if not ui.SetClipboardData(13, handle):
                failure = ClipboardChangedError(self.sequence())
                raise failure
            handle = None  # ownership passed to Windows
        finally:
            ui.CloseClipboard()
            if failure is not None and ui.GetClipboardOwner() == self.owner:
                failure.sequence = self.sequence()
            if handle:
                kernel.GlobalFree(handle)
        # Windows synthesizes companion text formats on CloseClipboard, advancing the sequence
        # again. Observe the committed sequence, and only claim ownership if it is still ours.
        return self.sequence() if ui.GetClipboardOwner() == self.owner else None

    def restore(self, snapshot, expected):
        # Duplicate before clearing: originals stay available if allocation fails.
        copies = []
        for fmt, original in snapshot:
            handle = duplicate(fmt, original)
            if not handle:
                self.release(copies)
                return False
            copies.append((fmt, handle))
        if not self.open():
            self.release(copies)
            return False
        failure = None
        try:
            if self.sequence() != expected:
                return True  # an external copy wins the race
            if not ui.EmptyClipboard():
                return False
            for i, (fmt, handle) in enumerate(copies):
                if not ui.SetClipboardData(fmt, handle):
                    failure = ClipboardChangedError(self.sequence())
                    raise failure
                copies[i] = (fmt, None)
            return True
        finally:
            ui.CloseClipboard()
            if failure is not None and ui.GetClipboardOwner() == self.owner:
                failure.sequence = self.sequence()
            self.release([(fmt, h) for fmt, h in copies if h])


# IUIAutomationTextRange endpoints and units, for reading the characters left of the caret.
RANGE_START, RANGE_END = 0, 1
UNIT_CHARACTER = 0
PATTERN_TEXT, PATTERN_TEXT2 = 10014, 10024


class FocusTracker:
    """Identity only, never the text in the field. COM stays on the message-loop thread."""
    def __init__(self, strict=True):
        self.strict = strict
        import comtypes.client
        self.module = comtypes.client.GetModule('UIAutomationCore.dll')
        self.automation = comtypes.client.CreateObject(
            self.module.CUIAutomation, interface=self.module.IUIAutomation)

    def capture(self):
        self.last_error = None
        window = ui.GetForegroundWindow()
        if not self.strict:
            # Chromium accessibility may be lazy, transient, or rebuilt during editing.
            # The compatibility default depends only on the actual foreground window;
            # accessibility remains an optional field lock and a visual caret hint.
            process = w.DWORD()
            if not window or not ui.GetWindowThreadProcessId(window, c.byref(process)):
                self.last_error = 'No foreground application'
                return None
            return (int(window), int(process.value), ())
        try:
            element = self.automation.GetFocusedElement()
            if not element or element.CurrentIsPassword or not element.CurrentIsEnabled:
                return None
            # Browser and Electron text boxes commonly share one HWND. RuntimeId distinguishes
            # their accessibility elements. A Document ancestor distinguishes tab documents.
            identity = tuple(element.GetRuntimeId())
            if not identity or not element.CurrentHasKeyboardFocus:
                return None
            control = element.CurrentControlType
            editable = control in (50004, 50030)  # Edit / Document
            if not editable:
                editable = bool(element.GetCurrentPropertyValue(30043))  # ValuePattern available
            if not editable:
                return None
            return (int(window or 0), int(element.CurrentProcessId), identity)
        except Exception as e:
            self.last_error = str(e)
            return None

    def matches(self, target):
        return target is not None and self.capture() == target

    def text_left_of_caret(self, limit=16):
        """The few characters immediately left of the caret *within the focused field*.

        The one place this class looks at content instead of identity, and it looks at as little
        as it can: whether a fragment about to be pasted owes the text on its left a space, and
        whether it begins a sentence. Nothing read here is logged or kept beyond that decision.

        The clamp is the whole trick. A text pattern belongs to the document, not to the field --
        in the Claude app that document is the entire page, so sixteen characters back from an
        empty message box walk straight out of it and return the sidebar above ("Resize sidebar /
        New / Artifacts"), which read as text owed a space. `RangeFromChild` gives the focused
        element's own range and the read is cut to it, so the answer is the field's text or
        nothing -- correct by construction rather than by which app happens to be in front.

        Returns `(text, clamped)` or None. `clamped` false means the read could not be cut to
        the field and is only as good as the caller's own check of it.
        """
        found = self._caret_range()
        if found is None:
            return None
        pattern, caret, element = found
        try:
            span = caret.Clone()
            # A selection is replaced by the paste, so its start is what the text lands after.
            span.MoveEndpointByRange(RANGE_END, caret, RANGE_START)
            span.MoveEndpointByUnit(RANGE_START, UNIT_CHARACTER, -limit)
        except Exception:
            return None
        field = None
        try:
            field = pattern.RangeFromChild(element)
        except Exception:                      # noqa: BLE001
            # RangeFromChild wants a descendant and refuses the provider's own document -- which
            # is exactly the good case, a field that *is* the whole text (Notepad, a Win32 edit).
            try:
                field = pattern.DocumentRange
            except Exception:                  # noqa: BLE001
                field = None
        clamped = False
        try:
            if field:
                if span.CompareEndpoints(RANGE_START, field, RANGE_START) < 0:
                    span.MoveEndpointByRange(RANGE_START, field, RANGE_START)
                clamped = True
        except Exception:                      # noqa: BLE001
            clamped = False
        try:
            return (span.GetText(limit * 2) or '')[-limit:], clamped
        except Exception:
            return None

    def _caret_range(self):
        """The text pattern, the caret as an empty range, and the element they belong to.

        TextPattern2's `GetCaretRange` is the direct answer, but a classic Win32 edit control
        returns a null pattern for it -- Notepad, every dialog box, most of the non-web desktop.
        Those support TextPattern, whose selection is one degenerate range at the caret when
        nothing is selected. Try the precise one, fall back to the common one.
        """
        try:
            element = self.automation.GetFocusedElement()
        except Exception:
            return None
        try:
            raw = element.GetCurrentPattern(PATTERN_TEXT2)
            if raw:
                pattern = raw.QueryInterface(self.module.IUIAutomationTextPattern2)
                active, caret = pattern.GetCaretRange()
                if active and caret:
                    return pattern, caret, element
        except Exception:                      # noqa: BLE001  -- the fallback is the answer
            pass
        try:
            raw = element.GetCurrentPattern(PATTERN_TEXT)
            if not raw:
                return None
            pattern = raw.QueryInterface(self.module.IUIAutomationTextPattern)
            selection = pattern.GetSelection()
            if not selection or selection.Length < 1:
                return None
            return pattern, selection.GetElement(0), element
        except Exception:
            return None

    def caret_rect(self, target):
        if not self.matches(target):
            return None
        class GuiInfo(c.Structure):
            _fields_ = [('size',w.DWORD),('flags',w.DWORD),('active',w.HWND),('focus',w.HWND),
                        ('capture',w.HWND),('menu',w.HWND),('move',w.HWND),('caret',w.HWND),('rect',w.RECT)]
        api(ui,'GetGUIThreadInfo',w.BOOL,w.DWORD,c.POINTER(GuiInfo))
        info=GuiInfo()
        info.size=c.sizeof(info)
        if ui.GetGUIThreadInfo(0,c.byref(info)) and info.caret and info.rect.bottom>info.rect.top:
            point=w.POINT(info.rect.left,info.rect.top)
            if ui.ClientToScreen(info.caret,c.byref(point)):
                return (point.x,point.y,point.x+max(1,info.rect.right-info.rect.left),
                        point.y+info.rect.bottom-info.rect.top)
        try:
            element=self.automation.GetFocusedElement()
            pattern=element.GetCurrentPattern(10024).QueryInterface(self.module.IUIAutomationTextPattern2)
            active, caret=pattern.GetCaretRange()
            if not active:
                return None
            rects=caret.GetBoundingRectangles()
            if len(rects)>=4 and rects[3]>0:
                x,y,width,height=rects[:4]
                return (round(x),round(y),round(x+width),round(y+height))
        except Exception:
            pass
        return None


def attach_input_desktop():
    """A CLI launched by an automation host may inherit its isolated desktop."""
    desktop=ui.OpenDesktopW('Default',0,False,0x01FF)
    if not desktop or not ui.SetThreadDesktop(desktop):
        raise OSError('Cannot attach dictation to the interactive desktop')
    return desktop  # retained for the process lifetime


def work_area(x,y):
    class MonitorInfo(c.Structure):
        _fields_=[('size',w.DWORD),('monitor',w.RECT),('work',w.RECT),('flags',w.DWORD)]
    api(ui,'MonitorFromPoint',w.HANDLE,w.POINT,w.DWORD)
    api(ui,'GetMonitorInfoW',w.BOOL,w.HANDLE,c.POINTER(MonitorInfo))
    info=MonitorInfo()
    info.size=c.sizeof(info)
    handle=ui.MonitorFromPoint(w.POINT(x,y),2)
    if ui.GetMonitorInfoW(handle,c.byref(info)):
        return info.work
    return w.RECT(0,0,1920,1080)
