#!/usr/bin/env python
"""Live dictation: talk for as long as you like, and watch the words arrive as you say them.

Built 2026-09-14, because nothing on Windows does what macOS and iOS dictation do:

  * talk for an hour if you like,
  * see the words appear **in the box you are typing into, while you are still talking**, and
  * a little mic on screen telling you it is listening.

Handy (and the dictation button in the Claude app) does none of it. Both are push-to-talk: they
hold the text in their own window until you release, then paste it in one go -- so the target
field has to still be focused at that exact moment, and if it is not, the whole dictation is gone.
Windows' own Win+H streams properly but stops itself after a few seconds of silence, by design and
with no setting to turn it off, and it is a cloud service besides.

So this is a resident daemon. Press the hotkey, talk; press it again to stop.

HOW IT WORKS, and why each piece is the way it is

  * **Words arrive while you are still speaking.** Every --stream-every seconds the phrase so far
    is decoded again, and any words the decoder has now agreed on twice running are sent to the
    box -- and only once a moment of audio has followed them, so a word the decoder is still
    revising is never sent. Nothing is ever taken back; text only appends. A phrase is decoded
    whole every time and never cut in the middle: dropping the audio behind committed words is the
    obvious optimisation, and every seam it makes is a fragment of a word that the decoder turns
    into a whole wrong one. --max-phrase caps the window instead.

  * **It never decides you have finished.** No timeout of any kind. A pause of --pause ms closes a
    phrase and starts the next one; the session ends when you press the hotkey again.

  * **A breath is not a word.** Between sentences a mic hears breaths, lip noise and the room, the
    VAD opens a segment on them, and a transducer turns low-information audio into the commonest
    short thing it knows -- "Yeah.", "Okay.", "Check it out." A phrase is only believed once it
    holds a very high speech probability for --gate-ms of its length. Measured on this mic: 45 s of
    idle room never once crossed even p=0.09, and real speech sits near 1.0, so the gate costs
    nothing real and removes the phantoms.

  * **The target window is locked at the moment you start.** If the field you were dictating into
    is not focused when text is ready, this does NOT put it into whatever replaced it and does NOT
    throw it away. It waits -- the mic turns blue -- and delivers the instant that window is back.
    --follow gives the other behaviour.

  * **Nothing can be lost even then.** Every phrase is appended to a dated file in
    transcripts/live/ as it is recognised, before any delivery is attempted.

  * **It never touches focus.** It only ever *reads* which window is in front; it never calls
    SetForegroundWindow, never clicks, and has no window you can tab to.

  * **Text arrives as a paste, not as keystrokes.** Synthesised keystrokes do not survive a
    machine with low-level keyboard hooks installed -- see the comment above `paste_text`, and
    the measurement in the README.

USAGE

    pythonw live.py --run          # start the daemon (no console; this is the normal way)
    python  live.py --run --debug  # same, with a console logging every commit and its latency
    python  live.py --quit         # stop a running one
    python  live.py --list         # microphones
    python  live.py --status

    Win+Alt+H        start / stop dictating       (--hotkey to change)
    Ctrl+Alt+Q       quit the daemon

The hotkey is Win+Alt+H because it is one key from the Win+H everyone's fingers already know, and
because Ctrl+Alt+Space -- the obvious choice -- is already held by Handy on this machine, as is
Ctrl+Alt+D. A hotkey another program owns cannot be taken; --hotkey names a different one.

THE MODEL

Two engines, both transducers, both resident. The choice of family matters for the same reason it
with whisper: it decodes conditioned on the text it just emitted and latches in
silence, and dictation is nothing but speech separated by silences. A transducer has no rolling
text context, so it cannot invent a sentence out of a pause. Both punctuate and capitalise.

  * **nemotron** (the default since 2026-09-15): NVIDIA's nemotron-speech-streaming-en-0.6b,
    cache-aware, through sherpa-onnx in this project's stream-venv. It is fed the audio once in
    32 ms hops and emits tokens it never takes back, so there is no re-decoding and the phrase
    can be any length. One stream runs for the whole dictation, pauses included, which is how it
    places a sentence's full stop: it hears how the next one begins. 3.26% WER on 30 minutes of
    LibriSpeech dev-clean through this exact pipeline, **0.35 cores while you speak at one
    thread**, nothing when you do not.

  * **parakeet** (`--engine parakeet`): Parakeet TDT 0.6B v3, a non-streaming batch model made
    to stream by re-decoding the phrase so far every --stream-every seconds and sending the words two decodes agree on. 3.37% WER on
    the same audio -- the same accuracy -- for 3.2 cores while you speak, because every 0.6 s it
    decodes the whole phrase again. `--provider gpu` applies to this engine only.

The mic is only open during a dictation, so idle is 0.3% of a core either way.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import datetime as dt
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
import wave

from dictation_core import ClipboardLease, StreamingVocabulary

HERE = os.path.dirname(os.path.abspath(__file__))
OUTDIR = os.path.join(os.environ.get("LOCALAPPDATA", HERE), "live-dictation",
                      "transcripts")
STATUS_PATH = os.path.join(OUTDIR, "status.json")
RECOVERY_PATH = os.path.join(OUTDIR, "last-dictation.txt")
LOG_PATH = os.path.join(OUTDIR, "live.log")
EVAL_DIR = os.path.join(os.environ.get("LOCALAPPDATA", HERE), "live-dictation",
                        "evaluation")

HWND_TOPMOST = -1
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_NOOWNERZORDER = 0x0001, 0x0002, 0x0010, 0x0200

SR = 16_000
HOP = 512                      # Silero's frame at 16 kHz: 32 ms
CTX = 64                       # and the context it prepends to each one
HOP_SEC = HOP / SR

# sherpa-onnx ships its own onnxruntime DLL and cannot share a virtualenv with
# onnxruntime-directml, which the Parakeet engine needs. To have both engines available, make
# two virtualenvs and point these at their interpreters; the process re-execs into the right
# one. With a single engine installed, leave them unset.
ASR_VENV = os.environ.get("DICTATION_PARAKEET_PYTHON", "")
STREAM_VENV = os.environ.get("DICTATION_NEMOTRON_PYTHON", "")
HF_HOME = os.environ.get("HF_HOME", "")
MODEL = "nemo-parakeet-tdt-0.6b-v3"
# NVIDIA's nemotron-speech-streaming-en-0.6b (January 2026), exported for sherpa-onnx with the
# 1.12 s chunk. Cache-aware, so it is fed the audio once and never re-decodes anything.
NEMOTRON = {
    "nemotron": ("csukuangfj/sherpa-onnx-nemotron-speech-streaming-en-0.6b-2026-01-14", ""),
    "nemotron-int8": ("csukuangfj/sherpa-onnx-nemotron-speech-streaming-en-0.6b-int8-2026-01-14",
                      ".int8"),
}
SILERO = os.environ.get("DICTATION_SILERO", "")   # else fetched from the Hub on first run


def silero_path():
    """Silero VAD's ONNX export: an explicit path, else downloaded once and cached."""
    if SILERO:
        return SILERO
    from huggingface_hub import hf_hub_download
    return hf_hub_download("istupakov/silero-vad-onnx", "silero_vad.onnx")

CLASS_NAME = "LiveDictationWindow"       # also the single-instance lock
NO_WINDOW = 0x08000000                   # CREATE_NO_WINDOW: mandatory under pythonw

DEBUG = False


_log_lock = threading.Lock()


def log(*a):
    """Always to a rolling file, and to stdout as well under --debug.

    It used to be --debug only, which under pythonw means nowhere at all: every fault the
    daemon diagnosed for itself -- a stalled decode, a restarted capture, a session that heard
    nothing -- was written to a stream no one would ever read. "It interrupted me" then costs a
    round of guessing instead of a look. Bounded at 2 MB with one generation kept, and only
    ever written on an event, so an idle daemon writes nothing.
    """
    line = '%s %s' % (dt.datetime.now().strftime('%H:%M:%S'),
                      ' '.join(str(x) for x in a))
    if DEBUG:
        print(line, flush=True)
    try:
        with _log_lock:
            os.makedirs(OUTDIR, exist_ok=True)
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 2_000_000:
                os.replace(LOG_PATH, LOG_PATH + '.1')
            with open(LOG_PATH, 'a', encoding='utf-8') as fh:
                fh.write(line + chr(10))
    except Exception:                                                      # noqa: BLE001
        pass                          # a log that can break the tool is worse than no log


# ---------------------------------------------------------------------------
# the venv
#
# The Parakeet stack (onnx_asr + onnxruntime-directml) needs its own virtualenv and conflicts
# with the streaming one, so re-exec there rather than duplicating 2 GB of runtime. Under
# pythonw, stay under pythonw.

def use_venv(engine):
    """Re-exec under the interpreter this engine's runtime is installed in, if one was named.

    sherpa-onnx (Nemotron) ships its own onnxruntime DLL and cannot share a virtualenv with
    onnxruntime-directml (Parakeet), so having both engines available means having two. Set
    DICTATION_NEMOTRON_PYTHON and/or DICTATION_PARAKEET_PYTHON to their interpreters. Unset
    means "this interpreter already has it", which is the single-engine case.
    """
    py = STREAM_VENV if engine in NEMOTRON else ASR_VENV
    if not py:
        return
    if sys.executable.lower().endswith("pythonw.exe") and py.lower().endswith("python.exe"):
        py = py[:-len("python.exe")] + "pythonw.exe"
    if not os.path.exists(py):
        die("The interpreter named for --engine %s does not exist: %s" % (engine, py))
    if os.path.normcase(sys.executable) != os.path.normcase(py):
        os.execv(py, [py, os.path.abspath(__file__)] + sys.argv[1:])


def nemotron_dir(engine):
    """The local snapshot of the streaming model, downloading it the first time.

    About 1.2 GB. It is downloaded rather than bundled, and kept resident once loaded, because a
    cold start costs ten seconds and the whole point of the tool is that the hotkey is instant.
    """
    repo, suffix = NEMOTRON[engine]
    from huggingface_hub import snapshot_download
    return snapshot_download(repo), suffix


def die(msg, code=1):
    sys.stderr.write(str(msg).rstrip() + "\n")
    sys.exit(code)


# ---------------------------------------------------------------------------
# Win32

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong
WPARAM, LPARAM, LRESULT = ctypes.c_ulonglong, ctypes.c_longlong, ctypes.c_longlong


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _INPUTunion(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _INPUTunion)]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [("hdc", wt.HDC), ("fErase", wt.BOOL), ("rcPaint", wt.RECT),
                ("fRestore", wt.BOOL), ("fIncUpdate", wt.BOOL), ("rgbReserved", ctypes.c_byte * 32)]


INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_RETURN, VK_CONTROL, VK_SHIFT, VK_V = 0x0D, 0x11, 0x10, 0x56

# Declare the prototypes. ctypes otherwise guesses c_int for a message's lParam, and any value that
# carries a pointer or a handle -- which most of them do -- then raises OverflowError *inside* the
# window procedure, where the exception is swallowed and merely printed: the window appears to work
# while doing nothing at all.
WNDPROCTYPE = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, ctypes.c_uint, WPARAM, LPARAM)
user32.DefWindowProcW.argtypes = [wt.HWND, ctypes.c_uint, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.PostMessageW.argtypes = [wt.HWND, ctypes.c_uint, WPARAM, LPARAM]
user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
user32.CreateWindowExW.restype = wt.HWND
user32.FindWindowW.restype = wt.HWND
user32.BeginPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.BeginPaint.restype = wt.HDC
user32.EndPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.FillRect.argtypes = [wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH]
user32.GetClipboardData.argtypes = [ctypes.c_uint]
user32.GetClipboardData.restype = wt.HANDLE
user32.SetClipboardData.argtypes = [ctypes.c_uint, wt.HANDLE]
user32.SetClipboardData.restype = wt.HANDLE
kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wt.HANDLE
kernel32.GlobalLock.argtypes = [wt.HANDLE]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wt.HANDLE]
gdi32.CreateSolidBrush.argtypes = [wt.COLORREF]
gdi32.CreateSolidBrush.restype = wt.HBRUSH
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
gdi32.GetStockObject.argtypes = [ctypes.c_int]
gdi32.GetStockObject.restype = wt.HGDIOBJ
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.RoundRect.argtypes = [wt.HDC] + [ctypes.c_int] * 6
gdi32.Rectangle.argtypes = [wt.HDC] + [ctypes.c_int] * 4
gdi32.Ellipse.argtypes = [wt.HDC] + [ctypes.c_int] * 4
gdi32.CreateRoundRectRgn.argtypes = [ctypes.c_int] * 6
gdi32.CreateRoundRectRgn.restype = wt.HRGN
user32.SetWindowRgn.argtypes = [wt.HWND, wt.HRGN, wt.BOOL]
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wt.UINT]
user32.SetWindowPos.restype = wt.BOOL


def _send(inputs):
    """One SendInput call per batch."""
    n = len(inputs)
    arr = (INPUT * n)(*inputs)
    sent = user32.SendInput(n, ctypes.byref(arr), ctypes.sizeof(INPUT))
    if sent != n:
        log("SendInput sent %d/%d, error %d" % (sent, n, ctypes.get_last_error()))
        return False
    return True


def type_text(text: str) -> bool:
    """Unicode keystrokes, paced. The fallback only -- see the note above `paste_text`."""
    ok = True
    for part in re.split(r"(\n)", text):
        if not part:
            continue
        if part == "\n":
            ok &= _send([INPUT(type=INPUT_KEYBOARD,
                               ki=KEYBDINPUT(wVk=VK_RETURN, wScan=0, dwFlags=0, time=0,
                                             dwExtraInfo=0)),
                         INPUT(type=INPUT_KEYBOARD,
                               ki=KEYBDINPUT(wVk=VK_RETURN, wScan=0, dwFlags=KEYEVENTF_KEYUP,
                                             time=0, dwExtraInfo=0))])
            continue
        units = part.encode("utf-16-le")
        codes = [int.from_bytes(units[i:i + 2], "little") for i in range(0, len(units), 2)]
        for i in range(0, len(codes), 10):
            batch = []
            for c in codes[i:i + 10]:
                batch.append(INPUT(type=INPUT_KEYBOARD,
                                   ki=KEYBDINPUT(wVk=0, wScan=c, dwFlags=KEYEVENTF_UNICODE,
                                                 time=0, dwExtraInfo=0)))
                batch.append(INPUT(type=INPUT_KEYBOARD,
                                   ki=KEYBDINPUT(wVk=0, wScan=c,
                                                 dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                                                 time=0, dwExtraInfo=0)))
            ok &= _send(batch)
            time.sleep(0.012)
    return ok


# --- the clipboard, and why text arrives by paste rather than by keystroke ---------------------
#
# Synthesised keystrokes do not survive this machine. Measured 2026-09-14: 284 characters in one
# SendInput call, 10 arrived -- 'I ooooows.' -- with success returned for every one of them. Paced
# and chunked is no better: at 20 characters a burst 37 of 69 arrived, at 5 characters 63 of 69 and
# wrong, at 10 it happened to survive twice. It is not a size threshold, it is unreliability. Two
# programs here install low-level keyboard hooks (Deskflow, which shares the keyboard with the
# MacBook, and Handy), and a synthetic burst through a hook chain gets collapsed and repeated
# rather than delivered. Nothing in this process can detect it: the API says it worked.
#
# So text goes in as a paste -- four key events, and the characters never pass through the keyboard
# at all. All 284 arrive, in 0.13 s.
#
# The clipboard is saved once when a dictation starts and put back once when it stops, rather than
# around every paste. Streaming delivers a fragment a second; restoring between each would thrash
# the clipboard and can race the target still reading it.

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002


def _open_clipboard(tries=8):
    """Another process can hold the clipboard for a moment; do not give up on the first refusal."""
    for _ in range(tries):
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.02)
    return False


def get_clipboard_text():
    if not _open_clipboard():
        return None
    try:
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        p = kernel32.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.c_wchar_p(p).value
        finally:
            kernel32.GlobalUnlock(h)
    finally:
        user32.CloseClipboard()


def set_clipboard(text: str) -> bool:
    data = text.encode("utf-16-le") + bytes(2)      # CF_UNICODETEXT wants a NUL terminator
    if not _open_clipboard():
        return False
    try:
        user32.EmptyClipboard()
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        p = kernel32.GlobalLock(h)
        ctypes.memmove(p, data, len(data))
        kernel32.GlobalUnlock(h)
        user32.SetClipboardData(CF_UNICODETEXT, h)
    finally:
        user32.CloseClipboard()
    return True


def _chord(vks):
    ins = [INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=v, wScan=0, dwFlags=0, time=0,
                                                    dwExtraInfo=0)) for v in vks]
    ins += [INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=v, wScan=0, dwFlags=KEYEVENTF_KEYUP,
                                                     time=0, dwExtraInfo=0)) for v in reversed(vks)]
    return _send(ins)


def paste_text(text: str, shift: bool = False) -> bool:
    """Put the text on the clipboard and press Ctrl+V.

    Newlines ride inside the pasted text instead of being pressed as Enter, which matters: in a
    chat box -- the Claude app, a message field -- a synthetic Enter would send the message rather
    than break the line.
    """
    if not set_clipboard(text):
        return False
    ok = _chord([VK_CONTROL, VK_SHIFT, VK_V] if shift else [VK_CONTROL, VK_V])
    # The target reads the clipboard when its own message loop gets to the V, not when SendInput
    # returns. The next fragment must not overwrite the clipboard before that has happened; an
    # Electron window mid-render can take longer than a frame to get there.
    time.sleep(0.12)
    return ok


def rect_of(hwnd: int):
    """A window's screen rectangle, or None. Used to put the indicator on *its* monitor."""
    if not hwnd:
        return None
    r = wt.RECT()
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetWindowRect.restype = wt.BOOL
    if not user32.GetWindowRect(wt.HWND(hwnd), ctypes.byref(r)):
        return None
    if r.right <= r.left or r.bottom <= r.top or r.left < -30000:
        return None                       # minimised windows report (-32000, -32000)
    return (r.left, r.top, r.right, r.bottom)


def foreground() -> int:
    return user32.GetForegroundWindow()


def title_of(hwnd: int) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


# ---------------------------------------------------------------------------
# the indicator
#
# A small status badge in the corner, because "is it listening?" is otherwise unanswerable. It is
# click-through and WS_EX_NOACTIVATE, so it can never take focus from whatever you are writing in, and
# the waveform follows the actual input level -- a mic that does not move is the one
# thing worse than no mic at all.

WS_EX_LAYERED = 0x00080000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TRANSPARENT = 0x00000020
WS_POPUP = 0x80000000
SW_HIDE, SW_SHOWNOACTIVATE = 0, 4
WM_PAINT, WM_TIMER, WM_HOTKEY, WM_CLOSE, WM_DESTROY = 0x000F, 0x0113, 0x0312, 0x0010, 0x0002
SPI_GETWORKAREA = 0x0030
class Indicator:
    def __init__(self, size=32, margin=16):
        self.state = "off"
        self.level = 0.0
        self._shown = None
        user32.SetThreadDpiAwarenessContext.argtypes=[ctypes.c_void_p]
        user32.SetThreadDpiAwarenessContext.restype=ctypes.c_void_p
        user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        scale = user32.GetDpiForSystem() / 96
        self.size, self.margin = round(max(24, size)*scale), round(margin*scale)
        self.width = round(self.size * 70 / 32)
        self.anchor = None
        self.window = None            # the target window's rect, so the corner is on its monitor
        self._display_level = 0.0
        self._draw_note = None        # the last drawing failure, reported once, not every 80 ms
        self._raises = 0              # ticks since the pill last claimed the front of the band
        import indicator_art
        self._art = indicator_art
        self._surface = indicator_art.LayeredSurface(self.width, self.size)
        self._proc = WNDPROCTYPE(self._wndproc)
        self.on_timer = lambda: None
        self.on_hotkey = lambda hid: None
        self.on_close = lambda: user32.PostQuitMessage(0)

        cls = ctypes.create_unicode_buffer(CLASS_NAME)

        class WNDCLASS(ctypes.Structure):
            _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROCTYPE),
                        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                        ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                        ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
                        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR)]

        wc = WNDCLASS()
        wc.lpfnWndProc = self._proc
        wc.hInstance = kernel32.GetModuleHandleW(None)
        wc.lpszClassName = ctypes.cast(cls, wt.LPCWSTR)
        wc.hbrBackground = None
        if not user32.RegisterClassW(ctypes.byref(wc)):
            log("RegisterClassW failed", ctypes.get_last_error())
        self._wc = wc                                   # keep alive

        rect = wt.RECT()
        user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
        self.corner = (rect.right-self.width-self.margin, rect.bottom-self.size-self.margin)
        self.hwnd = user32.CreateWindowExW(
            WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT,
            cls, cls, WS_POPUP,
            rect.right - self.width - margin, rect.bottom - self.size - margin,
            self.width, self.size,
            None, None, kernel32.GetModuleHandleW(None), None)
        user32.SetTimer(self.hwnd, 1, 80, None)

    def set(self, state):
        self.state = state

    def _tick(self):
        want = self.state != "off"
        if want != self._shown:
            # Shown *before* anything is positioned or drawn. It used to be the last statement in
            # this method, so any failure in the placement arithmetic below meant the pill was
            # never shown at all -- silently, since this runs inside a ctypes window procedure.
            self._shown = want
            user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE if want else SW_HIDE)
            self._raises = 0
            # Slow the timer right down when there is nothing to draw. Twelve wake-ups a second
            # to repaint a hidden window is most of what this process costs while idle.
            user32.SetTimer(self.hwnd, 1, 80 if want else 400, None)
        if not want:
            return
        self._raises -= 1
        if self._raises <= 0:
            self._raises = 12                      # about once a second
            self.raise_above_topmost()
        level = max(0.0, min(1.0, self.level)) if self.state == "speech" else 0.0
        rate = 0.7 if level > self._display_level else 0.25
        self._display_level += (level-self._display_level)*rate
        try:
            x, y = self._place()
        except Exception:                                                  # noqa: BLE001
            self._note('placement failed; using the corner', traceback.format_exc())
            x, y = self.corner
        try:
            self._surface.show(self.hwnd,x,y,self.state,self._display_level,time.monotonic())
        except Exception:                                                  # noqa: BLE001
            # UpdateLayeredWindow fails transiently -- a display mode change, a monitor waking,
            # a game taking the screen. It is a frame to skip, not a session to end: the next
            # tick is 80 ms away and will draw. This used to propagate into the window procedure,
            # where it stopped the pill appearing at all and took every timed job down with it.
            self._note('could not draw this frame', traceback.format_exc())
        else:
            self._draw_note = None

    def _note(self, what, detail):
        """Log a drawing failure once per run of them, not twelve times a second."""
        if self._draw_note != what:
            self._draw_note = what
            log('indicator %s:' % what, detail)

    def raise_above_topmost(self):
        """Claim the front of the always-on-top band, not merely a place in it.

        WS_EX_TOPMOST puts a window above ordinary ones, but among topmost windows the order goes
        to whoever asked last -- and `ShowWindow` does not ask. This window is created once at
        logon and then hidden and shown for weeks, keeping its original slot, so anything that
        enters the band after it (the taskbar, a shell thumbnail helper, any transient) sits above
        it from then on. The pill then simply is not there, with nothing in the log to show for
        it: placement correct, frame drawn, no error. Measured 2026-09-16 -- and *not* because the
        target window was topmost, which the session log explicitly checks and denies.

        One call a second settles it.
        """
        user32.SetWindowPos(wt.HWND(self.hwnd), wt.HWND(HWND_TOPMOST), 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOOWNERZORDER)

    def _place(self):
        """Where the pill goes: beside the caret, else the corner of the window being typed into."""
        from desktop_delivery import work_area
        x,y=self.corner
        if self.window:
            # No caret to follow, so sit in the bottom-right corner *of the window being
            # typed into*. Two earlier versions were invisible in practice: one used
            # SPI_GETWORKAREA, which only ever answers for the primary monitor, and the next
            # took a monitor's work area across a DPI boundary and parked the pill off the
            # side of a portrait screen. The target window's own rectangle is read on this
            # thread, in this thread's coordinates, so there is no second space to get wrong.
            left,top,right,bottom=self.window
            x,y=right-self.width-self.margin,bottom-self.size-self.margin
            area=work_area(max(left,min(x,right-1)),max(top,min(y,bottom-1)))
            x=max(area.left+4,min(x,area.right-self.width-4))
            y=max(area.top+4,min(y,area.bottom-self.size-4))
        if self.anchor:
            left,top,right,bottom=self.anchor
            area=work_area(left,top)
            x=max(area.left+4,min(left,area.right-self.width-4))
            y=bottom+6
            if y+self.size>area.bottom-4:
                y=top-self.size-6
            y=max(area.top+4,y)
        return x, y

    def _paint(self, hwnd):
        ps = PAINTSTRUCT()
        user32.BeginPaint(hwnd, ctypes.byref(ps))
        user32.EndPaint(hwnd, ctypes.byref(ps))

    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == WM_TIMER:
            try:
                self._tick()
            except Exception:                                              # noqa: BLE001
                # Everything this tool does on a clock -- delivering text, finishing a session,
                # writing status -- hangs off on_timer, and a ctypes window procedure swallows
                # exceptions whole. Drawing the indicator must never be able to take the rest of
                # it down with it; that failure is invisible and costs you the dictation.
                log('indicator tick failed:', traceback.format_exc())
            self.on_timer()
            return 0
        if msg == WM_PAINT:
            self._paint(hwnd)
            return 0
        if msg == WM_HOTKEY:
            self.on_hotkey(wp)
            return 0
        if msg == WM_CLOSE:
            self.on_close()
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wp, lp)


MODS = {"alt": 0x0001, "ctrl": 0x0002, "control": 0x0002, "shift": 0x0004, "win": 0x0008}
KEYS = {"space": 0x20, "enter": 0x0D, "tab": 0x09, "escape": 0x1B, "esc": 0x1B,
        "insert": 0x2D, "scrolllock": 0x91, "pausekey": 0x13, "`": 0xC0,
        "period": 0xBE, "comma": 0xBC, "semicolon": 0xBA, "quote": 0xDE,
        "slash": 0xBF, "backslash": 0xDC, "minus": 0xBD, "equals": 0xBB,
        "lbracket": 0xDB, "rbracket": 0xDD}
for _i in range(1, 25):
    KEYS["f%d" % _i] = 0x6F + _i
for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
    KEYS[_c.lower()] = ord(_c)


def parse_hotkey(spec):
    mods, vk = 0, None
    for part in spec.lower().replace(" ", "").split("+"):
        if part in MODS:
            mods |= MODS[part]
        elif part in KEYS:
            vk = KEYS[part]
        else:
            die("Don't know the key %r in hotkey %r." % (part, spec))
    if vk is None:
        die("Hotkey %r has no key, only modifiers." % spec)
    return mods | 0x4000, vk           # MOD_NOREPEAT


# ---------------------------------------------------------------------------
# microphone

def list_mics():
    r = subprocess.run(["ffmpeg", "-hide_banner", "-list_devices", "true", "-f", "dshow",
                        "-i", "dummy"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    return re.findall(r'"([^"]+)"\s*\(audio\)', (r.stderr or "") + (r.stdout or ""))


def default_mic_name():
    """The capture device Windows itself is set to, via IMMDeviceEnumerator.

    Worth the raw COM: picking a mic by guessing from a name list gets it wrong in the one way
    that matters here. This machine's default input is the SteelSeries Sonar virtual microphone,
    often where the user's own noise isolation happens (SteelSeries Sonar, NVIDIA Broadcast,
    Krisp). Reaching past it to the physical microphone that feeds it gets the raw,
    un-isolated signal -- the opposite of what they set up. Whatever Windows is pointed at
    """
    ole32 = ctypes.WinDLL("ole32")

    class GUID(ctypes.Structure):
        _fields_ = [("d1", wt.DWORD), ("d2", wt.WORD), ("d3", wt.WORD), ("d4", ctypes.c_byte * 8)]

    class PROPVARIANT(ctypes.Structure):
        _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                    ("r3", ctypes.c_ushort), ("pwsz", ctypes.c_wchar_p), ("pad", ctypes.c_byte * 8)]

    def clsid(s):
        g = GUID()
        ole32.CLSIDFromString(ctypes.c_wchar_p(s), ctypes.byref(g))
        return g

    def method(ptr, index, *argtypes):
        vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
        fn = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[index]
        return ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *argtypes)(fn)

    ole32.CoInitialize(None)
    try:
        enum = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid("{BCDE0395-E52F-467C-8E3D-C4579291692E}")), None, 1,
            ctypes.byref(clsid("{A95664D2-9614-4F35-A746-DE8DB63617E6}")), ctypes.byref(enum))
        if hr or not enum:
            return None
        dev = ctypes.c_void_p()
        # GetDefaultAudioEndpoint(eCapture=1, eConsole=0) is vtable slot 4.
        if method(enum, 4, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(
                enum, 1, 0, ctypes.byref(dev)) or not dev:
            return None
        store = ctypes.c_void_p()
        # IMMDevice::OpenPropertyStore(STGM_READ=0) is slot 4; IPropertyStore::GetValue is slot 5.
        if method(dev, 4, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))(
                dev, 0, ctypes.byref(store)) or not store:
            return None
        key = (GUID * 1)(clsid("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"))   # PKEY_Device_FriendlyName
        pv = PROPVARIANT()

        class PROPERTYKEY(ctypes.Structure):
            _fields_ = [("fmtid", GUID), ("pid", wt.DWORD)]

        pk = PROPERTYKEY(key[0], 14)
        if method(store, 5, ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT))(
                store, ctypes.byref(pk), ctypes.byref(pv)):
            return None
        return pv.pwsz
    except Exception as e:                                                 # noqa: BLE001
        log("default mic lookup failed:", e)
        return None
    finally:
        ole32.CoUninitialize()


def pick_mic(want):
    mics = list_mics()
    if not mics:
        die("No microphone found.")
    if want:
        if want.isdigit() and 0 <= int(want) < len(mics):
            return mics[int(want)]
        for m in mics:
            if want.lower() in m.lower():
                return m
        die("No microphone matching %r. Have: %s" % (want, ", ".join(mics)))

    # Whatever Windows is set to, first. dshow spells a device the same way the endpoint does, but
    # it truncates long names, so match either direction.
    #
    # Do NOT "verify" the device by checking it carries a signal before using it. That was tried
    # and it is backwards: a virtual isolation device such as SteelSeries Sonar, whose
    # whole job is voice isolation, and with nobody speaking it emits samples that are *exactly*
    # zero. A liveness probe reads that as a dead device and falls back to the raw microphone
    # feeding it -- rejecting the isolation for being good at its job, and silently undoing the
    # thing the user set up on purpose.
    default = default_mic_name()
    if default:
        for m in mics:
            if m == default or m in default or default in m:
                return m
        log("Windows default input is %r, which dshow does not list" % default)

    for pref in ("sonar", "broadcast", "krisp", "headset", "arctis"):
        for m in mics:
            if pref in m.lower():
                return m
    for m in mics:
        if not any(v in m.lower() for v in ("steam", "cable", "virtual")):
            return m
    return mics[0]


class Mic:
    """ffmpeg's dshow capture, raw 16 kHz mono PCM on a pipe, one 32 ms hop at a time.

    ffmpeg rather than a Python audio binding because it is already a dependency for device
    needs nothing installed. -audio_buffer_size 50 keeps dshow's own buffering to 50 ms; the
    default is 500 ms and you can feel that as lag on every phrase.
    """

    def __init__(self, name):
        self.name = name
        self.q = queue.Queue(maxsize=400)
        self.proc = None
        self._stop = threading.Event()
        self.done = threading.Event()
        self.error = None
        self.dropped = 0
        self.frames = 0
        self.peak = 0.0
        self.complaint = ''
        self.last_audio = time.monotonic()
        self.record_path = None

    def start(self):
        self._stop.clear()
        self.done.clear()
        self.error, self.dropped = None, 0
        self.frames, self.peak, self.complaint = 0, 0.0, ''
        self.last_audio = time.monotonic()
        self.proc = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
             "-f", "dshow", "-audio_buffer_size", "50", "-i", "audio=%s" % self.name,
             "-ac", "1", "-ar", str(SR), "-f", "s16le", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            bufsize=0, creationflags=NO_WINDOW)
        threading.Thread(target=self._pump, daemon=True).start()
        threading.Thread(target=self._listen_for_complaints, args=(self.proc,),
                         daemon=True).start()

    def _listen_for_complaints(self, proc):
        """Keep whatever ffmpeg says about the device instead of discarding it.

        This used to be DEVNULL, and a session where the mic was muted or held by another app
        looked identical to one where nothing was said: a log header and no text. The pipe has to
        be drained either way -- a full stderr buffer would block ffmpeg -- so keeping the last
        line of it is free, and it is the only place the real reason is ever written down.
        """
        try:
            for line in iter(proc.stderr.readline, b''):
                line = line.decode('utf-8', 'replace').strip()
                if line:
                    self.complaint = line
        except Exception:                                                  # noqa: BLE001
            pass

    def _pump(self):
        import numpy as np
        need = HOP * 2
        buf = b""
        proc = self.proc
        recording = None
        try:
            if self.record_path:
                recording = wave.open(self.record_path, 'wb')
                recording.setparams((1, 2, SR, 0, 'NONE', 'not compressed'))
            while not self._stop.is_set():
                chunk = proc.stdout.read(need - len(buf))
                if not chunk:
                    if not self._stop.is_set():
                        self.error = 'Microphone disconnected or capture stopped'
                    break
                buf += chunk
                if len(buf) < need:
                    continue
                self.last_audio = time.monotonic()
                if recording:
                    recording.writeframesraw(buf)
                a = np.frombuffer(buf, dtype=np.int16).astype(np.float32) / 32768.0
                buf = b""
                self.frames += 1
                self.peak = max(self.peak, float(np.abs(a).max()))
                try:
                    self.q.put_nowait(a)
                except queue.Full:
                    # Twelve seconds of backlog means a decode stalled, not that the session is
                    # broken. Drop the oldest hop and keep the newest: losing 32 ms of audio is
                    # a wrong word, and ending the session here would lose the whole dictation.
                    self.dropped += 1
                    try:
                        self.q.get_nowait()
                        self.q.put_nowait(a)
                    except (queue.Empty, queue.Full):                       # noqa: BLE001
                        pass
        except Exception as e:
            if not self._stop.is_set():
                self.error = 'Capture failed: %s' % e
        finally:
            if recording:
                recording.close()
            self.done.set()

    def silence_report(self):
        """Why a session heard nothing -- audio that never arrived, or audio with nothing in it.

        Recorded, never acted on. A noise-isolating capture device (SteelSeries Sonar, NVIDIA
        Broadcast) emits true digital zero between words, so "silent" is the ordinary shape of a
        session where nothing was said, and a check that treated it as a fault would fire on
        every thinking pause.
        """
        if self.complaint:
            return 'the microphone reported: %s' % self.complaint
        if not self.frames:
            return 'no audio arrived from %r at all' % self.name
        seconds = self.frames * HOP_SEC
        if self.peak == 0.0:
            return ('%.0fs of audio from %r, all of it digital silence -- either nothing was said '
                    'or the input is muted' % (seconds, self.name))
        return '%.0fs of audio from %r, peak %.3f -- heard, but recognised as nothing' % (
            seconds, self.name, self.peak)

    def close(self):
        """Stop capturing but leave the queue alone.

        The difference from `stop` is the whole of the "it lost my last few words" bug. Stopping
        used to empty the queue as well, and the listener is routinely a second behind it because
        every decode stalls it -- so a second of speech was thrown away at the exact moment the
        hotkey was pressed, which is exactly when the last thing said is still in there.
        """
        self._stop.set()
        if self.proc:
            try:
                self.proc.kill()
            except Exception:                                              # noqa: BLE001
                pass
            # The pump owns its local process reference until EOF; the next session gets a
            # new Mic only after both workers finish.

    def stop(self):
        self.close()
        while not self.q.empty():
            try:
                self.q.get_nowait()
            except queue.Empty:
                break


class StreamVad:
    """Silero, frame by frame, carrying its LSTM state -- the streaming form of the same model
    `transcribe.py` runs over files. One thread, CPU: it is thousands of tiny sequential calls and
    a GPU only adds launch latency to each (that measurement cost 56 s of an 80 s run there)."""

    def __init__(self):
        import numpy as np
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = 1
        so.inter_op_num_threads = 1
        self.sess = ort.InferenceSession(silero_path(), sess_options=so,
                                         providers=["CPUExecutionProvider"])
        self.np = np
        self.reset()

    def reset(self):
        np = self.np
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.ctx = np.zeros(CTX, dtype=np.float32)

    def prob(self, hop):
        np = self.np
        frame = np.concatenate([self.ctx, hop])[None, :].astype(np.float32)
        out, self.state = self.sess.run(["output", "stateN"],
                                        {"input": frame, "state": self.state, "sr": [SR]})
        self.ctx = hop[-CTX:]
        return float(out[0][0])


LATIN = re.compile("^[%s-%s%s-%s%s]*$" % (chr(0), chr(0x24F), chr(0x2010), chr(0x2027), chr(0x20AC)))   # Latin, its accents, typographic marks, the euro


def words_with_times(res):
    """Group Parakeet's tokens into words. A token beginning with a space starts a new one.

    Parakeet v3 is multilingual, and about one word in five hundred comes back in the wrong
    script -- a Cyrillic or Greek token in the middle of an English sentence. Those are dropped
    here: a missing word is something to read past, a word of gibberish is something to delete.
    """
    out = []
    for tok, t in zip(res.tokens, res.timestamps):
        if tok.startswith(" ") or not out:
            out.append([tok.strip(), float(t)])
        else:
            out[-1][0] += tok
    words = []
    for w, t in out:
        if not w:
            continue
        if not LATIN.match(w):
            log("dropped %r -- not our script" % w)
            continue
        words.append((w, t))
    return words


def needs_full_stop(model_text, piece):
    """Whether the model began a sentence without having written the stop for the one before.

    `model_text` is what *this session's model* has written, and only that. Text that was already
    in the field cannot be a sentence the model left unfinished, and reading it here put a full
    stop in front of the first word of a dictation: ". This is me testing it."
    """
    return bool(model_text
                and not model_text.rstrip().endswith((".", "!", "?", ":", "\n"))
                and piece.lstrip()[:1].isupper())


def spaced_after_stop(piece):
    """A fragment that follows a full stop the model never wrote owes it a space.

    A joined fragment is appended verbatim, spacing and all, because the model's own spacing is
    right everywhere else -- but the token that begins a sentence does not always carry the
    leading space that the stop it failed to write would have implied. Hence
    "Seems pretty good.I think", reported the first time the gap heuristic fired on real speech.
    """
    if piece[:1] and not piece[:1].isspace():
        return ' ' + piece
    return piece


def lead_in_text(read, previous_tail):
    """What is provably immediately left of the caret, or nothing at all.

    `read` is what the focused field reported: `(text, clamped)`, or None if it would not say.
    A clamped read was cut to the field's own range and is the answer. An unclamped one came from
    a text pattern that spans more than the field -- in the Claude app that is the whole page, and
    an empty message box reads back as the sidebar above it -- so it is believed only where this
    tool's own last delivery confirms it, and otherwise assumed to say nothing. A space that
    cannot be justified is the one the user sees.
    """
    if read is None:
        return ""
    text, clamped = read
    if clamped:
        return text
    if text and previous_tail and text.endswith(previous_tail):
        return text
    return ""


def common_prefix(a, b):
    n = 0
    while n < len(a) and n < len(b) and a[n] == b[n]:
        n += 1
    return n


# The phrases a transducer reaches for when handed audio that carries no words -- a breath, a lip
# noise, a chair. Only ever applied to a short phrase that also failed to hold a confident speech
# probability, so a real "Yeah." said properly still gets through. "Yes", "no" and "right" are
# deliberately not here: each is a whole answer someone might dictate on its own, quietly.
FILLERS = {"yeah", "yep", "okay", "ok", "mm", "hmm", "uh", "um", "ah", "oh", "so", "you", "top",
           "the", "thank you", "check it out", "hey"}

# The hesitations that come out of a transducer as words. Measured on real dictation: 13 of
# the first 494 words were "Um" -- one word in 38 -- and none of them was meant. "Hmm" and "mm"
# are not here on purpose: "hmm" is something people type, and "mm" is millimetres.
UMS = {"um", "umm", "ummm", "uh", "uhh", "uhm", "erm", "er"}

# Said as a phrase on its own, these are typed as the break rather than the words.
COMMANDS = {"new line": "\n", "newline": "\n", "new paragraph": "\n\n", "new para": "\n\n"}
COMMAND_STARTS = {"new"} | set(COMMANDS)


def strip_fillers(text):
    """Take the ums out of a fragment and mend the sentence around each one.

    "fine. Um he actually" -> "fine. He actually"; "I think, um, that" -> "I think that";
    "Um" on its own -> "". The capital after a removed filler is the part that matters -- the
    decoder capitalised the "Um", not the word that follows it.
    """
    out, cap_next = [], False
    for tok in text.split(" "):
        core = tok.rstrip(".,!?;:").lower()
        if core in UMS:
            tail = tok[len(core):]
            if out and tail.startswith(",") and out[-1].endswith(","):
                out[-1] = out[-1][:-1]
            # At the head of a fragment the case is emit's call: it knows whether the fragment
            # before this one ended a sentence. Inside a fragment, the punctuation says.
            cap_next = cap_next or bool(out and out[-1].endswith((".", "!", "?", ":")))
            if tail.startswith((".", "!", "?")) and out and not out[-1].endswith((".", "!", "?")):
                out[-1] += tail[0]
                cap_next = True
            continue
        if cap_next and tok:
            tok = tok[:1].upper() + tok[1:]
            cap_next = False
        out.append(tok)
    return " ".join(out)


# ---------------------------------------------------------------------------
# the daemon

class Dictation:
    def __init__(self, args):
        self.args = args
        self.ui = None
        self.mic = Mic(args.mic_name)
        self.vad = None
        self.model = None
        self.ts_model = None
        self.rec = None                    # the Nemotron recogniser, when that is the engine
        self.ready = threading.Event()

        self.on = False
        self.target = 0
        self.pending = []                  # recognised text not yet delivered
        self.session = []                  # everything this session
        self.logfile = None
        self.last_text = ""
        self.lead_in = ""                  # what is already left of the caret
        self.unconfirmed = ""              # the last paste, until the field shows it arrived
        self.unconfirmed_at = 0.0
        self.unconfirmed_retried = False
        self.lock = threading.Lock()
        self.finished = threading.Event()
        self.finished.set()
        self.inject_lock = threading.Lock()   # one paste at a time, whichever thread asks
        self.gen = 0
        # The Windows default input the mic was last matched to -- main() has just matched it, so
        # the first dictation does not pay for a second dshow listing.
        self.default_seen = None if args.mic else default_mic_name()
        self.cap_pending = False           # a removed "Um." owes the next fragment its capital
        self.vocabulary = None
        self.mic_restarts = 0
        self.output_lock = threading.RLock()
        self.stopping = False
        self.error = None
        self.listener = None
        self.heartbeat = time.monotonic()
        self.focus = None
        self.target_field = None
        self.clipboard = None
        self.main_thread = threading.get_ident()
        self.quit_after_finish = False
        self.last_status = 0.0
        self.last_anchor = 0.0
        self.delivery_note = 'Ready'
        self.delivered_characters = 0

    # -- model ------------------------------------------------------------
    def load(self):
        t0 = time.time()
        os.environ.setdefault("HF_HOME", HF_HOME)
        import numpy as np
        if self.args.engine in NEMOTRON:
            import sherpa_onnx
            d, suf = nemotron_dir(self.args.engine)
            self.rec = sherpa_onnx.OnlineRecognizer.from_transducer(
                tokens=os.path.join(d, "tokens.txt"),
                encoder=os.path.join(d, "encoder%s.onnx" % suf),
                decoder=os.path.join(d, "decoder%s.onnx" % suf),
                joiner=os.path.join(d, "joiner%s.onnx" % suf),
                num_threads=self.args.threads or 1, sample_rate=SR, feature_dim=128,
                decoding_method="greedy_search", model_type="nemotron",
                enable_endpoint_detection=False)       # the VAD decides where phrases end
            self.vad = StreamVad()
            s = self.rec.create_stream()               # warm: the first chunk allocates
            s.accept_waveform(SR, np.zeros(SR * 2, dtype=np.float32))
            while self.rec.is_ready(s):
                self.rec.decode_stream(s)
            self.ready.set()
            log("model ready in %.1fs (%s)" % (time.time() - t0, self.args.engine))
            return
        import onnx_asr
        import onnxruntime as ort
        so = ort.SessionOptions()
        # Bound the burst. Left alone, onnxruntime gives the encoder one thread per physical
        # core, and a phrase re-decoded twice a second then costs 5.5 cores while speaking. Three
        # threads costs 2.6 and is not a trade at all: measured on the same passage it produced
        # byte-identical text, the same 45 deliveries, and each decode was *faster* in wall time
        # than with six (0.38 s against 0.51 s on a 4 s window). Six threads on six cores is
        # oversubscription once the VAD, the audio pump and the message loop are counted.
        if self.args.threads is None:
            so.intra_op_num_threads = 3
        elif self.args.threads:
            so.intra_op_num_threads = self.args.threads
        model = onnx_asr.load_model(MODEL, providers=["CPUExecutionProvider"], sess_options=so)
        if self.args.provider == "gpu" and "DmlExecutionProvider" in ort.get_available_providers():
            from onnx_asr.preprocessors.preprocessor import OnnxPreprocessor
            dml = ["DmlExecutionProvider", "CPUExecutionProvider"]
            asr = model.asr
            asr._encoder = ort.InferenceSession(asr._encoder._model_path, sess_options=so,
                                                providers=dml)
            asr._preprocessor = OnnxPreprocessor(asr._preprocessor_name, {"providers": dml})
        self.model = model
        self.ts_model = model.with_timestamps()
        self.vad = StreamVad()
        # One warm pass: the first decode allocates arenas and would otherwise cost the first
        # phrase of the first dictation about a second.
        self.decode(np.zeros(SR, dtype=np.float32))
        self.ready.set()
        log("model ready in %.1fs (%s)" % (time.time() - t0, self.args.provider))

    def decode(self, audio):
        """Words and their start times, for the window given."""
        try:
            return words_with_times(self.ts_model.recognize(audio, sample_rate=SR))
        except Exception as e:
            raise RuntimeError('Recognition failed: %s' % e) from e

    # -- session ----------------------------------------------------------
    def toggle(self):
        if self.on:
            self.stop()
        else:
            self.start()

    def start(self):
        # A quick second hotkey cannot reuse the first listener's queue or recognizer.
        if self.stopping or (self.listener and self.listener.is_alive()):
            self.ui.set('error' if self.error else 'work')
            return
        # Captured before anything below is reset: the last characters this tool actually
        # delivered into that window are what make a caret read checkable.
        previous_window = self.target
        previous_tail = '' if self.pending else ''.join(self.session)[-12:]
        if self.pending:
            # Starting another dictation explicitly leaves the old destination behind. Its
            # complete text is already in its own transcript; never mix it into the new field.
            self.save_recovery(''.join(self.session).strip())
            self.pending = []
        if not self.ready.is_set():
            self.ui.set('error' if self.error else 'loading')
            log("still loading the model")
            return
        self.target = foreground()
        self.target_field = self.focus.capture() if self.focus else None
        self.delivery_note = 'Listening'
        self.delivered_characters = 0
        self.follow_default_mic()
        self.on = True
        self.gen += 1
        self.session = []
        self.pending = []
        # Two different questions, and conflating them put a full stop in front of the first
        # word. `lead_in` is what is already to the left of the caret: it decides the spacing
        # and the capital of this session's first fragment, and nothing else. `last_text` is
        # what *this session's model* has written, which is what the sentence-gap heuristic
        # reads -- seeded with the field's contents it read text the model never wrote as a
        # sentence the model had left unfinished, and duly finished it.
        read = self.focus.text_left_of_caret() if self.focus else None
        self.lead_in = lead_in_text(read if self.target == previous_window else None,
                                    previous_tail)
        log('lead-in: read %s, previous tail %r -> %r'
            % ('unavailable' if read is None else
               '%d chars, clamped=%s' % (len(read[0]), read[1]),
               previous_tail, self.lead_in))
        self.last_text = ""
        self.unconfirmed, self.unconfirmed_retried = "", False
        self.error = None
        self.cap_pending = False
        self.vocabulary = StreamingVocabulary([self.args.vocab] + self.args.vocab_extra)
        self.mic = Mic(self.mic.name)
        self.mic_restarts = 0
        self.heartbeat = time.monotonic()
        self.vad.reset()
        os.makedirs(OUTDIR, exist_ok=True)
        self.logfile = os.path.join(OUTDIR, dt.datetime.now().strftime("%Y-%m-%d %H%M%S-%f.md"))
        with open(self.logfile, "a", encoding="utf-8") as fh:
            fh.write("\n## %s — into: %s\n\n" % (dt.datetime.now().strftime("%H:%M"),
                                                 title_of(self.target) or "(unknown window)"))
        self.finished.clear()
        self.prepare_evaluation()
        try:
            self.mic.start()
        except Exception as e:
            self.fail('Microphone could not start: %s' % e)
            self.mic.done.set()
            self.finished.set()
            return
        self.listener = threading.Thread(target=self._listen, args=(self.gen,), daemon=True)
        self.listener.start()
        # Aim it *before* it is first shown. The tick that draws the pill runs on the same timer
        # as the one that aims it, so a pill shown first and aimed afterwards appeared in the
        # primary monitor's corner and then darted across the desk to the right window.
        self.aim_indicator()
        self.ui.set("listen")
        log("start, target hwnd %s (%s)%s" % (
            self.target, title_of(self.target),
            ' [target is topmost]' if self.target and
            user32.GetWindowLongW(wt.HWND(self.target), -20) & 8 else ''))

    def follow_default_mic(self):
        """If Windows' default input has changed since the mic was chosen, choose again.

        The daemon runs from logon for days, while devices are switched on and off and plugged in.
        The COM lookup is a millisecond, so it runs on every start. The dshow listing behind
        pick_mic costs half a second of ffmpeg, so that only runs when the default has moved.
        """
        if self.args.mic:
            return
        default = default_mic_name()
        if not default or default == self.default_seen:
            return
        self.default_seen = default
        try:
            name = pick_mic(None)
        except SystemExit:
            return
        if name != self.mic.name:
            log("default input moved: %r -> %r" % (self.mic.name, name))
            self.mic.name = name

    def stop(self):
        """Stop listening -- but finish the phrase that was in the air when you pressed it.

        The waiting happens on its own thread so the message loop -- the mic, and the hotkeys --
        keeps running while the last second of audio is decoded.
        """
        self.on = False
        self.stopping = True
        self.mic.close()          # stop capturing; the listener still drains what is queued
        self.ui.set('error' if self.error else 'work')

    def _finish(self, gen):
        if gen != self.gen or not self.finished.is_set() or not self.mic.done.is_set():
            return
        with self.output_lock:
            self._append_text(self.vocabulary.feed(final=True) if self.vocabulary else '')
        self.flush()
        self.confirm_last_paste()
        text = "".join(self.session).strip()
        if text:
            self.save_recovery(text)
        if self.clipboard:
            self.clipboard.restore()
        self.finish_evaluation(text)
        self.stopping = False
        self.ui.level = 0.0
        self.ui.set('error' if self.error else ('held' if self.pending else 'off'))
        if not text and not self.error:
            # An empty session is the one failure that leaves no trace of itself. Say why in the
            # transcript, so the next "it isn't coming up" answers itself.
            reason = self.mic.silence_report()
            log('stop; nothing recognised -- %s' % reason)
            if self.logfile:
                with open(self.logfile, 'a', encoding='utf-8') as fh:
                    fh.write('*Nothing recognised: %s.*' % reason + chr(10))
        else:
            log("stop; %d chars this session%s"
                % (len(text), " (%d chunks still waiting for your window)" % len(self.pending)
                   if self.pending else ""))

    # -- the listener: VAD, the gate, and the streaming decode -------------
    def _listen(self, gen):
        try:
            if self.args.engine in NEMOTRON:
                self._listen_nemotron(gen)
            else:
                self._listen_parakeet(gen)
        except Exception as e:
            self.fail(str(e))
        finally:
            self.finished.set()

    def _listen_nemotron(self, gen):
        """The same phrase rules over a model that streams natively.

        Nemotron is cache-aware: it is fed the audio once, 32 ms at a time -- silences included,
        one stream for the whole dictation -- and emits tokens it never revises, so there is
        nothing to re-decode and no agreement to wait for. What it has said so far is a string that
        only grows, and the part not yet sent goes out verbatim, whole words at a time while you are
        speaking and everything as soon as you pause. Feeding it the pauses is what gets the
        punctuation right: the model places a sentence's full stop when it hears how the next one
        begins, so "ran upstairs. Then you" arrives as one piece with the stop where it belongs.
        Only a long silence, or the hotkey, ends a stream -- and a stop is added there if the model
        has not put one, since nothing follows.

        The VAD still decides what is speech: text that arrives while a segment has not yet held a
        confident probability for --gate-ms is held back, and a segment that closes without doing
        so keeps only what is not a known phantom. In tests the model itself produced nothing at
        all from 20 s of silence or of noise, so that net now rarely has anything to catch.
        """
        import numpy as np
        a = self.args
        sil_hops = max(1, int(a.pause / 1000 / HOP_SEC))
        min_hops = max(1, int(a.min_phrase / HOP_SEC))
        gate_hops = max(1, int(a.gate_ms / 1000 / HOP_SEC))
        rest_hops = int(a.reset_after / HOP_SEC) if a.reset_after > 0 else None

        gap_hops_needed = int(a.sentence_gap / HOP_SEC) if a.sentence_gap > 0 else None

        stream = self.rec.create_stream()
        text, sent = "", 0                  # the model's text so far, and how much of it is out
        seg_open, seg_probs, seg_mark, silent = False, [], 0, 0
        gap_hops = 0                        # silence before this segment, if it was a long one

        def believable(pb):
            if not a.guard:
                return True
            return len(pb) >= min_hops and sum(1 for p in pb if p > 0.9) >= gate_hops

        def decode():
            """Run whatever chunk is ready. True if the text may have grown."""
            nonlocal text
            if not self.rec.is_ready(stream):
                return False
            while self.rec.is_ready(stream):
                self.rec.decode_stream(stream)
            text = self.rec.get_result(stream)
            return True

        def paste(upto, final=False, weak=False):
            nonlocal sent, gap_hops
            if upto <= sent:
                return
            piece = text[sent:upto]
            # The model writes a sentence's full stop when it hears the next sentence begin, and
            # occasionally it starts the next one -- capital letter and all -- without having
            # written the stop: "get good or else So what you're saying". A capital after a real
            # silence is the one place that is safe to correct. --sentence-gap sets how long a
            # real silence is; short of it, a pause is a thinking pause and gets nothing, which is
            # the mistake that split one sentence into three in the first place.
            if gap_hops and needs_full_stop(self.last_text, piece):
                log("sentence gap %.1fs before %r" % (gap_hops * HOP_SEC, piece.lstrip()[:20]))
                self.emit(".", final=True, joined=True)
                piece = spaced_after_stop(piece)
            gap_hops = 0
            self.emit(piece, final=final, weak=weak, joined=sent > 0)
            sent = upto

        def end_sentence():
            """The stream is ending, so the sentence is: give it the stop the model was holding.

            Only ever on the hotkey or after --reset-after of silence. It must not fire on a
            thinking pause: people pause mid-sentence constantly -- that is the premise of the whole
            project -- and a stop added there splits one sentence into three ("I wonder would the
            faster. Version that you just created improve. Transcription skills", measured on real
            own first dictation with this engine at a 2.5 s window).
            """
            paste(len(text), final=True)
            if text.strip() and text.rstrip()[-1] not in ".!?":
                self.emit(".", final=True, joined=True)

        def close_segment():
            nonlocal seg_open, sent
            seg_open = False
            strong = sum(1 for p in seg_probs if p > 0.9)
            secs = len(seg_probs) * HOP_SEC
            weak = secs < 1.2 and strong < gate_hops * 2
            piece = text[sent:]
            low = re.sub(r"[.,!?]+$", "", piece.strip().lower())
            if not believable(seg_probs):
                # Nothing from it has been sent. Drop what it produced if that is a known phantom;
                # anything else is most likely the tail of the phrase before, decoded late.
                if low in FILLERS:
                    log("dropped %.2fs, %d strong frames -- not speech: %r" % (secs, strong, piece))
                    sent = len(text)
                return
            if sent <= seg_mark and low in COMMANDS:
                self.emit(low, final=True)    # emit turns the command into the break itself
                sent = len(text)
                return
            paste(len(text), final=True, weak=weak)

        grace = 0
        while gen == self.gen:
            self.heartbeat = time.monotonic()
            try:
                hop = self.mic.q.get(timeout=0.1)
            except queue.Empty:
                if self.mic.error:
                    self.fail(self.mic.error)
                if not self.on:
                    grace += 1
                    if grace >= 3:
                        break
                continue
            grace = 0
            p = self.vad.prob(hop)
            self.ui.level = min(1.0, float(np.abs(hop).max()) * 3.2)
            stream.accept_waveform(SR, hop)

            if not seg_open:
                if p > 0.5:
                    if gap_hops_needed and silent >= gap_hops_needed:
                        gap_hops = silent
                    seg_open, seg_probs, seg_mark, silent = True, [p], sent, 0
                    self.ui.set("speech")
                else:
                    silent += 1
                    if rest_hops is not None and silent == rest_hops and text:
                        end_sentence()
                        self.rec.reset(stream)
                        text, sent = "", 0
            else:
                seg_probs.append(p)
                silent = silent + 1 if p < 0.35 else 0
                if silent >= sil_hops:
                    close_segment()
                    self.ui.set("listen" if self.on else "off")

            if not decode():
                continue
            if seg_open:
                if not believable(seg_probs):
                    continue
                # Whole words only while speech continues -- and nothing yet while the segment so
                # far reads like the start of a command, so "new line" can arrive as a phrase.
                # Holding the first words of every segment instead cost a second at each start.
                seg_low = re.sub(r"[.,!?]+$", "", text[seg_mark:].strip().lower())
                if seg_low in COMMAND_STARTS:
                    continue
                whole = text.rfind(" ")
                if whole > sent:
                    paste(whole)
            else:
                paste(len(text))              # a tail decoded after the pause: send it all

        # The hotkey: the last words are in a chunk the model has not been given the rest of.
        if seg_open:
            close_segment()
        stream.accept_waveform(SR, np.zeros(int(SR * 1.3), dtype=np.float32))
        stream.input_finished()
        decode()
        end_sentence()
        if gen == self.gen:
            self.finished.set()

    def _listen_parakeet(self, gen):
        """Hold the mic open, decide what is a phrase, and stream each phrase out as it forms.

        The decode runs on this thread rather than a worker. It stalls the VAD for ~0.2 s each
        time, but the mic queue holds twelve seconds and a backlog costs 0.12 ms a frame to catch
        up on, so nothing is lost and the code has no shared buffer to get wrong.
        """
        import numpy as np
        a = self.args
        sil_hops = max(1, int(a.pause / 1000 / HOP_SEC))
        min_hops = max(1, int(a.min_phrase / HOP_SEC))
        gate_hops = max(1, int(a.gate_ms / 1000 / HOP_SEC))
        max_hops = max(sil_hops * 2, int(a.max_phrase / HOP_SEC))
        soft_hops = max(sil_hops * 2, int(min(a.soft_phrase, a.max_phrase) / HOP_SEC))
        pre_hops = int(0.30 / HOP_SEC)
        tail_hops = int(0.25 / HOP_SEC)
        every = max(1, int(a.stream_every / HOP_SEC))

        pre, buf, probs = [], [], []
        speaking, silent = False, 0
        prev_words, said, since_decode, opened = [], [], 0, False
        head = 0            # words at the window's head already sent (0 right after a trim)
        safe_hop = 0        # the first hop after the audio of every word already sent

        def believable(pb, n_hops):
            """Real speech holds a very high probability for a while; a breath does not."""
            if not a.guard:
                return True
            strong = sum(1 for p in pb if p > 0.9)
            return n_hops >= min_hops and strong >= gate_hops

        def reset_phrase():
            nonlocal buf, probs, speaking, silent, prev_words, said, since_decode, opened, head
            nonlocal safe_hop
            buf, probs = [], []
            speaking, silent = False, 0
            prev_words, said, since_decode, opened, head, safe_hop = [], [], 0, False, 0, 0

        def fresh(window):
            """Decode the window and drop any words at its head that have already been sent.

            A phrase is decoded whole every time and never cut in the middle, which is the reason
            this is simple. Cutting the committed audio away to keep the window small is the
            obvious optimisation and it was tried: every seam it makes is a fragment of a word, and
            a transducer handed a fragment produces a whole word -- "He has has gone", "without a
            bow. Bow, while", "burst the" coming back as "forced the", and a clipped final word
            arriving as "Yeah." Phrases are capped by --max-phrase instead, so the window has a
            ceiling without ever having a seam.
            """
            words = self.decode(np.concatenate(window))
            return words[head:], [w for w, _ in words][head:]

        def stream():
            """Commit the words the decoder has now agreed on twice *and* stopped revising."""
            nonlocal prev_words, buf, probs, said, head, safe_hop
            words, texts = fresh(buf)
            agree = common_prefix(texts, prev_words)
            # A word is only safe once the decoder has had a moment of audio after it. Without
            # this, "Because you are sleeping" commits as "Because you were" on the strength of
            # two decodes that had not yet heard the rest of the word.
            end = len(buf) * HOP_SEC
            n = 0
            while n < agree and words[n][1] < end - a.commit_lag:
                n += 1
            if n <= 0:
                prev_words = texts
                return
            self.emit(" ".join(texts[:n]), final=False)
            said.extend(texts[:n])
            head += n
            prev_words = texts[n:]
            # Where the sent words end: the next word's start, or a generous word after the last.
            safe_hop = int((words[n][1] if n < len(words) else words[n - 1][1] + 0.6) / HOP_SEC)

        def close(phrase, pb):
            """End of phrase: decode what is left and commit all of it."""
            if not believable(pb, len(phrase)):
                log("dropped %.2fs, %d strong frames -- not speech"
                    % (len(phrase) * HOP_SEC, sum(1 for p in pb if p > 0.9)))
                return
            _, texts = fresh(phrase)
            if texts:
                self.emit(" ".join(texts), final=True,
                          weak=(len(phrase) * HOP_SEC < 1.2
                                and sum(1 for p in pb if p > 0.9) < gate_hops * 2))

        grace = 0
        while gen == self.gen:
            self.heartbeat = time.monotonic()
            try:
                hop = self.mic.q.get(timeout=0.1)
            except queue.Empty:
                if self.mic.error:
                    self.fail(self.mic.error)
                if not self.on:
                    # The mic is closed and nothing has arrived for 300 ms: everything said before
                    # the hotkey has now been through the VAD, and the phrase below can be closed.
                    grace += 1
                    if grace >= 3:
                        break
                continue
            grace = 0
            p = self.vad.prob(hop)
            self.ui.level = min(1.0, float(np.abs(hop).max()) * 3.2)

            if not speaking:
                pre.append(hop)
                if len(pre) > pre_hops:
                    pre.pop(0)
                if p > 0.5:
                    speaking = True
                    buf = list(pre) + [hop]
                    probs = [p] * len(buf)
                    pre, silent, since_decode = [], 0, 0
                    self.ui.set("speech")
                continue

            buf.append(hop)
            probs.append(p)
            silent = silent + 1 if p < 0.35 else 0

            if silent >= sil_hops:
                keep = max(len(buf) - (silent - tail_hops), min_hops)
                close(buf[:keep], probs[:keep])
                reset_phrase()
                pre = []
                self.ui.set("listen" if self.on else "off")
                continue

            # A phrase with no pause in it at all. Past --soft-phrase it is cut at the first dip
            # in speech probability -- a gap between words too short to be a pause -- and at
            # --max-phrase at the quietest recent frame. Never at an arbitrary point: that lands
            # inside a word, and a transducer handed half a word emits a whole wrong one. The
            # remainder seeds the next phrase, so no audio is dropped or heard twice, and never
            # inside the audio of a word already sent.
            k = 0
            if len(buf) >= soft_hops and silent >= 2 and len(buf) - silent > safe_hop:
                k = len(buf) - silent
            elif len(buf) >= max_hops:
                lo = max(safe_hop, len(buf) - int(1.5 / HOP_SEC))
                k = lo + int(np.argmin(probs[lo:])) if lo < len(buf) - 1 else len(buf)
            if k:
                where = "dip" if k == len(buf) - silent else "trough"
                rest, prest = buf[k:], probs[k:]
                close(buf[:k], probs[:k])
                reset_phrase()
                buf, probs, speaking, since_decode = rest, prest, bool(rest), 0
                pre, silent = [], 0
                for p in reversed(prest):
                    if p >= 0.35:
                        break
                    silent += 1
                log("cut a %.1fs phrase at a %s, %.2fs carried"
                    % (k * HOP_SEC, where, len(rest) * HOP_SEC))
                continue

            # Stream, but only once the phrase has proved itself real -- and not while draining
            # after the hotkey, where the one closing decode does the job faster.
            since_decode += 1
            if self.args.stream and self.on and since_decode >= every:
                since_decode = 0
                if opened or believable(probs, len(buf)):
                    opened = True
                    stream()

        if buf:
            close(buf, probs)
        if gen == self.gen:
            self.finished.set()

    # -- text -> the box ---------------------------------------------------
    def emit(self, text, final=True, weak=False, joined=False):
        with self.output_lock:
            if self.error and not self.stopping:
                return
            self._emit(text, final, weak, joined)

    def _emit(self, text, final=True, weak=False, joined=False):
        """Join a fragment onto what is already there, write it down, then try to deliver it.

        Written to the session file *before* delivery is attempted. Whatever happens to the window,
        the words exist on disk. `joined` is a fragment continuing a phrase already begun (the
        streaming engine's case): its spacing is the model's and it is appended verbatim.
        """
        if not joined:
            text = text.strip()
        if not text.strip():
            return
        low = re.sub(r"[.,!?]+$", "", text.lower())
        if weak and low in FILLERS:
            log("dropped phantom %r" % text)
            return
        if not self.args.keep_fillers:
            kept = strip_fillers(text)
            if kept != text:
                log("ums out: %r -> %r" % (text, kept))
                # A filler removed from the very end, after a full stop, leaves the capital owed
                # to whatever the next fragment starts with.
                last = text.split(" ")[-1].rstrip(".,!?;:").lower()
                if last in UMS and kept.rstrip().endswith((".", "!", "?", ":")):
                    self.cap_pending = True
            text = kept
            if not text.strip():
                return
        if joined:
            chunk = text
            if self.cap_pending:
                m = re.search(r"[a-z]", chunk)
                if m:
                    chunk = chunk[:m.start()] + chunk[m.start()].upper() + chunk[m.start() + 1:]
                    self.cap_pending = False
        elif low in COMMANDS:
            chunk = COMMANDS[low]
        else:
            chunk = text
            # Parakeet punctuates and capitalises each window on its own, which is right except at
            # one join: a fragment continuing a sentence comes back lower-case.
            prior = self.last_text or self.lead_in
            if not prior or prior.rstrip().endswith((".", "!", "?", ":")):
                chunk = chunk[:1].upper() + chunk[1:]
            if prior and not prior.endswith(("\n", " ")):
                chunk = " " + chunk
        self.last_text = chunk
        # A phrase-end flag can be only a thinking pause. Keep vocabulary prefixes across it;
        # the bounded timer or the explicit session stop releases the remaining suffix.
        # Both engines emit whole words, so nothing is ever cut mid-word: say so, or the lookahead
        # holds every "the" and "a" against the chance of a longer name starting there.
        self._append_text(self.vocabulary.feed(chunk, boundary=True))

    def _append_text(self, chunk):
        if not chunk:
            return
        if self.logfile:
            with open(self.logfile, 'a', encoding='utf-8') as fh:
                fh.write(chunk)
        with self.lock:
            self.session.append(chunk)
            self.pending.append(chunk)
        self.save_recovery(''.join(self.session).strip())
        log('text', chunk)

    def flush(self):
        """Deliver what is waiting into the window the dictation started in -- and nowhere else.

        This is the point of the tool. Handy's failure is that it pastes into whatever has focus
        when it happens to finish, so a stray click loses the dictation. Here a fragment that
        arrives while the target window is not in front simply waits: the mic goes blue, and the
        text lands the instant the window comes back.

        Text that could not be delivered goes back on the queue whole. That is only safe because
        delivery is a paste: the clipboard either opened and Ctrl+V was pressed, or nothing
        happened at all.
        """
        # An error stops *capture*, never delivery: words already recognised are owed to the box
        # was being dictated into, and silently routing them to the recovery file instead is the
        # failure this whole tool exists to prevent.
        if threading.get_ident() != self.main_thread:
            return
        with self.lock:
            if not self.pending:
                return
            target = self.focus.capture() if self.focus else None
            if target is None or (not self.args.follow and target != self.target_field):
                self.delivery_note = ('Waiting for the original text field' if
                                      getattr(self.args, 'target_lock', 'field') == 'field'
                                      else 'Waiting for the original window')
                self.ui.set("held")
                return
            text = "".join(self.pending)
            self.pending = []
        lost = self.lost_paste(target)
        if lost:
            # Re-delivered in the *same* paste as the fragment that is already due, so confirming
            # the last one costs no extra round trip and adds nothing to the streaming latency.
            log('paste never arrived, re-sending with the next one: %r' % lost)
            text = lost + text
            self.unconfirmed_retried = True
        with self.inject_lock:
            ok = self.inject(text, target)
        if not ok:
            with self.lock:
                self.pending.insert(0, text)
            self.ui.set("held")
            return
        if self.on:
            self.ui.set("speech")
        self.delivered_characters = getattr(self, 'delivered_characters', 0) + len(text)
        self.delivery_note = 'Paste sent'
        self.unconfirmed, self.unconfirmed_at = text, time.monotonic()
        self.unconfirmed_retried = False

    def confirm_last_paste(self):
        """Check the final fragment, which has no following paste to ride along with.

        The only place this costs anything: a quarter second at the end of a session, to give the
        destination time to consume the last Ctrl+V before asking the field whether it did.
        """
        if not self.unconfirmed:
            return
        time.sleep(.25)
        target = self.focus.capture() if self.focus else None
        lost = self.lost_paste(target) if target is not None else ''
        if not lost:
            self.unconfirmed = ''
            return
        log('last paste never arrived, re-sending: %r' % lost)
        self.unconfirmed_retried = True
        with self.inject_lock:
            ok = self.inject(lost, target)
        if ok:
            self.delivered_characters += len(lost)
        else:
            with self.lock:
                self.pending.insert(0, lost)
            self.ui.set('held')
        self.unconfirmed = ''

    def lost_paste(self, target):
        """The last paste, if the field can be read and provably does not contain it.

        Ctrl+V being accepted by Windows is not the destination consuming it, and on 2026-09-16
        one fragment in a 15-fragment dictation was recognised, written to the transcript, and
        never arrived: " doing", between " me" and " the dictation", one second either side. The
        clipboard was replaced for the next paste before the app had read it.

        Everything here is arranged so that a wrong answer cannot duplicate the user's text. The read
        must be clamped to the field, the fragment's tail must be absent from a wide window of it,
        the paste must be recent, focus must not have moved, and one fragment is re-sent once.
        Anything unclear is treated as delivered, because a missing word is one you can say
        again and a doubled sentence is a mess someone has to clean up.
        """
        text = self.unconfirmed
        if (not text or self.unconfirmed_retried or self.args.inject != 'paste'
                or not self.focus or time.monotonic() - self.unconfirmed_at > 5
                or not self.focus.matches(target)):
            return ''
        probe = text.strip()[-12:]
        if len(probe) < 3:                 # " ." and the like are always "present"; do not guess
            return ''
        read = self.focus.text_left_of_caret(limit=96)
        if read is None:
            return ''
        seen, clamped = read
        if not clamped or probe in seen:
            return ''
        return text

    def inject(self, text, target):
        if not self.focus.matches(target):
            self.delivery_note = 'Focus changed before delivery'
            return False
        if self.args.inject == 'type':
            return type_text(text)
        if not self.clipboard.put(text):
            self.delivery_note = 'Clipboard unavailable; text saved and waiting'
            return False
        if not self.focus.matches(target) or self.clipboard.backend.sequence() != self.clipboard.owned:
            self.delivery_note = 'Focus or clipboard changed before paste'
            return False
        ok = _chord([VK_CONTROL, VK_SHIFT, VK_V] if self.args.paste_shift else [VK_CONTROL, VK_V])
        if not ok:
            self.delivery_note = 'Windows did not accept the paste shortcut'
        time.sleep(.12)
        return ok

    def fail(self, message):
        self.error = message
        self.on, self.stopping = False, True
        self.mic.close()
        if self.ui:
            self.ui.set('error')
        log('error:', message)

    def save_recovery(self, text):
        os.makedirs(OUTDIR, exist_ok=True)
        temp = RECOVERY_PATH + '.tmp'
        with open(temp, 'w', encoding='utf-8') as fh:
            fh.write(text)
        os.replace(temp, RECOVERY_PATH)

    def copy_last(self):
        # Explicit user action. Never paste automatically or send a message.
        text = ''.join(self.session).strip()
        if not text and os.path.exists(RECOVERY_PATH):
            with open(RECOVERY_PATH, encoding='utf-8') as fh:
                text = fh.read()
        if text and self.clipboard.put(text):
            # This copy is now the user's requested clipboard content, not a temporary paste.
            if self.clipboard.saved is not None:
                self.clipboard.backend.release(self.clipboard.saved)
            self.clipboard.saved, self.clipboard.owned = None, None
            self.ui.set('copied')
            self.copied_until = time.monotonic() + 1.5

    def retarget(self):
        target = self.focus.capture()
        if target:
            self.target_field, self.target = target, target[0]
            self.flush()

    def prepare_evaluation(self):
        self.eval_path = None
        control = os.path.join(EVAL_DIR, 'collection.json')
        if not os.path.exists(control):
            return
        with open(control, encoding='utf-8') as fh:
            config = json.load(fh)
        if config.get('remaining', 0) <= 0:
            return
        config['remaining'] -= 1
        with open(control, 'w', encoding='utf-8') as fh:
            json.dump(config, fh)
        stem = os.path.splitext(os.path.basename(self.logfile))[0]
        self.eval_path = os.path.join(EVAL_DIR, stem)
        self.mic.record_path = self.eval_path + '.wav'

    def finish_evaluation(self, text):
        if not getattr(self, 'eval_path', None):
            return
        sample = {'audio': os.path.basename(self.eval_path) + '.wav', 'engine': self.args.engine,
                  'prediction': text, 'reference': '', 'verified_reference': False,
                  'error': self.error, 'dropped_audio_frames': self.mic.dropped,
                  'recorded_locally': True}
        with open(self.eval_path + '.json', 'w', encoding='utf-8') as fh:
            json.dump(sample, fh, indent=2, ensure_ascii=False)
        self.eval_path = None

    def load_checked(self):
        try:
            self.load()
        except BaseException as e:
            self.error = 'Model could not load: %s' % e
            self.ui.set('error')

    # -- the loop ---------------------------------------------------------
    def run(self):
        self.ui = Indicator(size=self.args.indicator)
        self.ui.on_timer = self.on_timer
        self.ui.on_hotkey = self.on_hotkey
        self.ui.on_close = self.request_quit
        from desktop_delivery import Clipboard, FocusTracker
        self.focus = FocusTracker(strict=self.args.target_lock == 'field')
        self.clipboard = ClipboardLease(Clipboard(self.ui.hwnd))
        self.copied_until = 0

        mods, vk = parse_hotkey(self.args.hotkey)
        if not user32.RegisterHotKey(self.ui.hwnd, 1, mods, vk):
            die("Another program already owns %s, so Windows will not give it to this one.\n"
                "Handy holds ctrl+alt+space on this PC, and ctrl+alt+d is taken too.\n"
                "Free here as of 2026-09-14: win+alt+h (the default), ctrl+shift+space,\n"
                "ctrl+alt+v, ctrl+shift+d, ctrl+alt+period, win+j. Pass one with --hotkey."
                % self.args.hotkey)
        qmods, qvk = parse_hotkey(self.args.quit_hotkey)
        user32.RegisterHotKey(self.ui.hwnd, 2, qmods, qvk)
        for hid, spec in ((3, self.args.copy_hotkey), (4, self.args.target_hotkey)):
            mods, vk = parse_hotkey(spec)
            if not user32.RegisterHotKey(self.ui.hwnd, hid, mods, vk):
                die('Could not register %s; select another hotkey with --copy-hotkey or --target-hotkey' % spec)

        self.ui.set("loading")
        threading.Thread(target=self.load_checked, daemon=True).start()
        log("ready: %s to dictate, %s to quit. Mic: %s"
            % (self.args.hotkey, self.args.quit_hotkey, self.args.mic_name))

        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        self.clipboard.restore()
        self.ui._surface.close()

    def aim_indicator(self, now=None):
        """Point the pill at the caret, or at the window being typed into."""
        self.last_anchor = now if now is not None else time.monotonic()
        self.ui.anchor=(self.focus.caret_rect(self.target_field)
                        if self.args.indicator_position=='caret' and self.target_field else None)
        # Chromium and Electron windows usually expose no system caret, so the anchor is
        # often None even in caret mode. Follow the window instead of the primary monitor.
        self.ui.window=rect_of(self.target) if self.ui.anchor is None else None

    def on_timer(self):
        now = time.monotonic()
        if now-self.last_anchor>=.15 and self.ui.state!='off':
            self.aim_indicator(now)
        if self.on:
            if self.mic.error:
                self.fail(self.mic.error)
            elif now - self.mic.last_audio > 4:
                # Another program opening the same device -- Discord joining a call, Sonar
                # re-routing -- stalls dshow for a moment. Restart capture rather than end the
                # dictation; only a stall that survives two restarts is a real fault.
                if self.mic_restarts < 2:
                    self.mic_restarts += 1
                    log('audio stalled %.1fs; restarting capture (%d)'
                        % (now - self.mic.last_audio, self.mic_restarts))
                    self.mic.close()
                    self.mic.start()
                else:
                    self.fail('Microphone stopped delivering audio')
            elif now - self.heartbeat > 15:
                self.fail('Recognition stalled; use --restart. Text is saved.')
        with self.output_lock:
            if self.vocabulary:
                self._append_text(self.vocabulary.expire())
        if self.stopping and self.finished.is_set() and self.mic.done.is_set():
            self._finish(self.gen)
        if self.ready.is_set() and self.ui.state == "loading":
            self.ui.set("off")
        if self.pending:
            self.flush()
        elif self.ready.is_set() and not self.on and not self.stopping and not self.error:
            if now >= self.copied_until:
                self.ui.set('off')
            self.clipboard.restore()
        if self.error:
            self.ui.set('error')
        if now - self.last_status >= 1:
            self.last_status = now
            os.makedirs(OUTDIR, exist_ok=True)
            data = {'pid': os.getpid(), 'updated': time.time(), 'state': self.ui.state,
                    'listening': self.on, 'finishing': self.stopping, 'error': self.error,
                    'pending_characters': sum(map(len, self.pending)),
                    'dropped_audio_frames': self.mic.dropped,
                    'audio_age_sec': round(now - self.mic.last_audio, 2) if self.on else None,
                    'decoder_age_sec': round(now - self.heartbeat, 2) if self.on else None,
                    'engine': self.args.engine, 'launch_args': sys.argv[1:]}
            data.update(target_lock=self.args.target_lock, delivery_note=self.delivery_note,
                        delivered_characters=self.delivered_characters,
                        microphone=self.mic.name,
                        input_peak=round(self.mic.peak, 4) if self.on else None,
                        microphone_note=self.mic.complaint or None)
            with open(STATUS_PATH + '.tmp', 'w', encoding='utf-8') as fh:
                json.dump(data, fh, indent=2)
            os.replace(STATUS_PATH + '.tmp', STATUS_PATH)
        if self.quit_after_finish and (not self.stopping or now >= self.quit_deadline):
            if self.session:
                with self.output_lock:
                    self.save_recovery(''.join(self.session).strip())
            user32.PostQuitMessage(0)

    def request_quit(self):
        if self.on:
            self.stop()
        self.quit_after_finish = True
        self.quit_deadline = time.monotonic() + 8

    def on_hotkey(self, hid):
        if hid == 1:
            self.toggle()
        elif hid == 2:
            self.request_quit()
        elif hid == 3:
            self.copy_last()
        elif hid == 4:
            self.retarget()


# ---------------------------------------------------------------------------

def find_running():
    return user32.FindWindowW(ctypes.c_wchar_p(CLASS_NAME), None)


def main():
    global DEBUG
    ap = argparse.ArgumentParser(description="Live dictation into the focused text box.")
    ap.add_argument("--run", action="store_true", help="start the daemon")
    ap.add_argument("--quit", action="store_true", help="stop a running daemon")
    ap.add_argument('--restart', action='store_true', help='finish the current session and reload the daemon')
    ap.add_argument('--copy-last', action='store_true', help='copy the latest saved dictation, without pasting')
    ap.add_argument('--collect-eval', type=int, metavar='N', help='save the next N dictations locally for voice evaluation; 0 disables')
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--list", action="store_true", help="list microphones")
    ap.add_argument("--mic", help="microphone index or name fragment")
    ap.add_argument("--hotkey", default="win+alt+h")
    ap.add_argument("--quit-hotkey", default="ctrl+alt+q")
    ap.add_argument('--copy-hotkey', default='ctrl+alt+shift+c')
    ap.add_argument('--target-hotkey', default='ctrl+alt+shift+v')
    ap.add_argument("--pause", type=int, default=550,
                    help="ms of silence that ends a phrase (default 550)")
    ap.add_argument("--max-phrase", type=float, default=12.0,
                    help="seconds before a phrase with no pause in it is closed anyway (default "
                         "12). It also caps the decode window, and the decode is what costs: a "
                         "12 s window is ~0.75 s on the CPU and a tenth of that on --provider gpu")
    ap.add_argument("--soft-phrase", type=float, default=8.0,
                    help="seconds after which a phrase is cut at the next gap between words "
                         "(default 8). Between this and --max-phrase the cut waits for a dip in "
                         "speech probability; at --max-phrase it takes the quietest recent frame")
    ap.add_argument("--keep-fillers", action="store_true",
                    help="keep 'um' and 'uh' in the text (by default they are removed and the "
                         "sentence mended around them)")
    ap.add_argument("--vocab", default=os.path.join(HERE, "vocab.txt"),
                    help="corrections file, `heard => meant` per line, re-read when edited "
                         "(default vocab.txt beside this script)")
    ap.add_argument('--vocab-extra', action='append', default=[], help='optional extra correction file; may be repeated')
    ap.add_argument("--sentence-gap", type=float, default=1.2,
                    help="seconds of silence after which a following capitalised word is treated "
                         "as a new sentence and the missing full stop is added (default 1.2; 0 "
                         "disables). Only ever applied when the model itself left no punctuation")
    ap.add_argument("--reset-after", type=float, default=15.0,
                    help="nemotron: seconds of silence that end a sentence and restart the model's "
                         "stream (default 0: disabled). Shorter reads a thinking pause as a full stop; the "
                         "model itself punctuates a pause correctly once you speak again, so this "
                         "only has to catch the case where you stop and come back to something new")
    ap.add_argument("--min-phrase", type=float, default=0.35,
                    help="seconds of audio below which a phrase is not believed (default 0.35)")
    ap.add_argument("--gate-ms", type=int, default=150,
                    help="ms of very confident speech a phrase must contain to be believed "
                         "(default 150). This is what keeps breaths from becoming 'Yeah.'")
    ap.add_argument("--no-guard", dest="guard", action="store_false",
                    help="accept every segment the VAD opens, phantoms included")
    ap.add_argument("--no-stream", dest="stream", action="store_false",
                    help="deliver each phrase only when it ends, instead of as you speak")
    ap.add_argument("--stream-every", type=float, default=0.6,
                    help="seconds between re-decodes while you are speaking (default 0.6)")
    ap.add_argument("--commit-lag", type=float, default=0.55,
                    help="seconds of audio that must follow a word before it is sent (default "
                         "0.55). Lower is faster on screen and likelier to send a word the "
                         "decoder was still changing its mind about")
    ap.add_argument("--engine", choices=("parakeet", "nemotron", "nemotron-int8"),
                    default="nemotron",
                    help="nemotron (the default): NVIDIA's cache-aware streaming model via "
                         "sherpa-onnx, fed the audio once, never revises a token, 0.35 cores while "
                         "you speak. parakeet: a batch model re-decoding the phrase so "
                         "far every --stream-every seconds and sending the words two decodes agree "
                         "on; the same accuracy on 30 min of LibriSpeech, nine times the CPU")
    ap.add_argument("--provider", choices=("cpu", "gpu"), default="cpu",
                    help="parakeet only; nemotron is CPU")
    ap.add_argument("--threads", type=int, default=None,
                    help="CPU threads the decoder may use. Default 1 for nemotron (a 1.12 s chunk "
                         "decodes in 0.7 s; two threads land words 0.25 s sooner for four times "
                         "the CPU, because onnxruntime's pool spins between chunks) and 3 for "
                         "parakeet (0 lets onnxruntime take one per physical core, which costs 5.5 "
                         "cores AND is slower per decode -- measured, not assumed)")
    ap.add_argument("--indicator", type=int, default=32, help="dictation indicator height in logical pixels (minimum 24)")
    ap.add_argument('--indicator-position',choices=['caret','corner'],default='caret',
                    help='follow the text cursor when exposed by the app, or stay in the corner')
    ap.add_argument("--inject", choices=("paste", "type"), default="paste",
                    help="how text gets into the box. 'paste' is the only reliable one here: "
                         "synthesised keystrokes are mangled by the keyboard hooks Deskflow and "
                         "Handy install (284 chars sent, 10 arrived, measured 2026-09-14)")
    ap.add_argument("--paste-shift", action="store_true",
                    help="paste with Ctrl+Shift+V, for a target that wants that")
    ap.add_argument("--follow", action="store_true",
                    help="deliver into whatever is focused instead of locking onto the window "
                         "you started in")
    ap.add_argument('--target-lock', choices=['window', 'field'], default='window',
                    help='window: compatible foreground-window lock (default); field: strict '
                         'UI Automation field identity, which some apps expose unreliably')
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()
    DEBUG = args.debug

    # Control commands must see the same desktop as the resident window, including
    # when launched by an automation host on an isolated desktop.
    if args.run or args.status or args.restart or args.quit or args.copy_last:
        from desktop_delivery import attach_input_desktop
        interactive_desktop = attach_input_desktop()

    if args.collect_eval is not None:
        if args.collect_eval < 0:
            ap.error('--collect-eval must be zero or greater')
        os.makedirs(EVAL_DIR, exist_ok=True)
        with open(os.path.join(EVAL_DIR, 'collection.json'), 'w', encoding='utf-8') as fh:
            json.dump({'remaining': args.collect_eval}, fh)
        print('Local sample collection: next %d dictations. Folder: %s' % (args.collect_eval, EVAL_DIR))
        return
    if args.copy_last:
        h = find_running()
        if h:
            user32.PostMessageW(h, WM_HOTKEY, 3, 0)
        else:
            print('Start the app to copy safely, or open: ' + RECOVERY_PATH)
        return

    if args.list:
        for i, m in enumerate(list_mics()):
            print("%d  %s" % (i, m))
        return
    if args.status:
        h = find_running()
        print("running (hwnd %s)" % h if h else "not running")
        if h and os.path.exists(STATUS_PATH):
            with open(STATUS_PATH, encoding='utf-8') as fh:
                status = json.load(fh)
            status['status_age_sec'] = round(time.time() - status['updated'], 1)
            print(json.dumps(status, indent=2))
        return
    if args.restart:
        launch = ['--run']
        engine = 'nemotron'
        if os.path.exists(STATUS_PATH):
            with open(STATUS_PATH, encoding='utf-8') as fh:
                old = json.load(fh)
            launch, engine = old.get('launch_args', launch), old.get('engine', engine)
        h = find_running()
        if h:
            user32.PostMessageW(h, WM_CLOSE, 0, 0)
            until = time.monotonic() + 12
            while find_running() and time.monotonic() < until:
                time.sleep(.1)
            if find_running():
                die('Still finishing. Saved text: ' + RECOVERY_PATH)
        py = STREAM_VENV if engine in NEMOTRON else ASR_VENV
        py = py[:-len('python.exe')] + 'pythonw.exe'
        subprocess.Popen([py, os.path.abspath(__file__)] + launch,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        print('Dictation restarted')
        return
    if args.quit:
        h = find_running()
        if not h:
            print("not running")
            return
        user32.PostMessageW(h, WM_CLOSE, 0, 0)
        print("stopped")
        return
    if not args.run:
        ap.print_help()
        return

    if find_running():
        print("Already running. `--quit` stops it.")
        return

    use_venv(args.engine)
    args.mic_name = pick_mic(args.mic)
    Dictation(args).run()


if __name__ == "__main__":
    main()
