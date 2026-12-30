# live-dictation

Talk for as long as you like, and watch the words appear in whatever text box has focus — on
Windows, entirely on your own machine.

```
Win+Alt+H   start / stop
```

No time limit. No push-to-talk. No cloud. The words arrive **while you are still speaking**, into
the box you were typing into — not into a scratch window that pastes on release.

## Why this exists

Every option on Windows fails at one of those:

| | what goes wrong |
|---|---|
| **Win+H** (Windows' own) | streams properly, then stops itself after a few seconds of silence — by design, with no setting to disable it. Cloud service. |
| **Push-to-talk tools** (Handy, the mic button in most apps) | hold the text in their own window until you release, then paste it in one go. The target field has to still be focused at that exact moment. If it isn't, the whole dictation is gone. |
| **Whisper / Parakeet CLIs** | hand you a transcript when you are done. That is transcription, not dictation. |

macOS and iOS have had the missing thing for years: talk indefinitely, words land in place as you
say them. This is that, for Windows.

## Install

Windows 10/11, Python 3.10+, `ffmpeg` on PATH (`winget install Gyan.FFmpeg`).

Download and extract the [source ZIP](https://github.com/Stickman803/live-dictation/archive/refs/heads/master.zip), or clone the repository with Git. Open PowerShell in the folder containing `install.ps1` and run the installer.

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
```

That creates the virtualenv, installs the streaming engine, downloads the model (about 1.2 GB,
once) so the first hotkey press is instant, and registers a scheduled task so the daemon is always
running. To skip the scheduled task, add `-NoTask` to the command above and start the daemon
yourself with `.\.venv\Scripts\pythonw.exe live.py --run`.

Press **Win+Alt+H** in any text box and talk. Press it again to stop.

To stop the daemon and remove the task, run the installer again with `-Uninstall`. This leaves
the virtual environment and downloaded model in place.

By hand instead:

```
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python live.py --run
```

`--status` prints a JSON health report; `--quit` stops the daemon.

## How it works, and why each piece is the way it is

**The engine.** NVIDIA's [nemotron-speech-streaming-en-0.6b][nemotron] (January 2026), a
cache-aware FastConformer-RNNT, through [sherpa-onnx][sherpa]. It is fed the audio once, in 1.12 s
chunks, and never revises a token — so there is no re-decoding, nothing is ever retracted, and it
costs about **0.37 of one CPU core while you speak**. Measured against a full offline pass over the
same 209 seconds of real dictation, the streaming output differs by roughly 2% of words once
deliberately stripped fillers are excluded.

`--engine parakeet` swaps in [Parakeet TDT 0.6B v3][parakeet], a non-streaming model driven with
LocalAgreement re-decoding: a little better on hard audio, about nine times the CPU, and it needs
its own virtualenv (see `requirements-parakeet.txt`).

**Text arrives as a paste, never as synthesized keystrokes.** This is not a stylistic choice. On a
machine with low-level keyboard hooks installed — a software KVM, a hotkey daemon, another
dictation tool — a fast `SendInput` burst is collapsed and repeated rather than delivered.
Measured: **284 characters sent, 10 arrived**, with success returned for every one of them. So the
text goes on the clipboard, Ctrl+V is sent, and the clipboard is restored. All 284 characters
arrive in 0.13 s.

**The destination is locked when you press the hotkey.** A fragment that arrives while that window
is not focused *waits* — the indicator turns blue and the text lands the instant you come back.
Nothing is ever delivered to a window you did not aim at. This is the failure that makes
push-to-talk tools lose a whole dictation to a stray click.

**Every paste is then confirmed against the field.** Windows accepting Ctrl+V is not the
destination consuming it. Measured: in a fifteen-fragment dictation, one word was recognised,
written to the transcript, and never arrived — the clipboard had been replaced for the next paste
before the app read it. So after each paste the tool reads the text left of the caret back out of
the field (2.1 ms, through UI Automation) and re-sends anything provably missing **with the next
paste**, at no latency cost. Every check is arranged so that a wrong answer cannot double your
text: anything unclear counts as delivered, because a missing word is one you can say again and a
doubled sentence is a mess you have to clean up.

**Nothing is lost if something breaks.** Each session is written to a transcript file as it is
recognised, *before* delivery is attempted. An error stops the microphone, never the delivery of
words already heard.

**Pauses are fed to the model, not cut out.** Silence is what tells a transducer that a sentence
ended; starve it and you never get a full stop. `--reset-after` (15 s) is the silence that closes a
sentence outright, and it is deliberately long: people pause mid-sentence constantly, and a short
value turns one sentence into three.

**Filler removal.** One word in 38 of real dictation is "um", and none of them was meant.
`--keep-fillers` turns it off.

**A vocabulary that works mid-stream.** `vocab.txt` holds `what it heard => what you meant`, whole
words, reloaded on save. A fragment ending part-way through a rule is briefly held in case the rest
arrives. Read that file's header before adding to it: a list of proper nouns scraped from your own
notes is *not* a correction list, and every needless rule is a chance to corrupt something.

**The indicator** is a mic-and-waveform pill that follows the caret, or sits in the corner of the
window being typed into. Click-through, and it never takes focus.

## Hard-won details, for anyone changing this

Every one of these cost real debugging, and none is obvious:

- **A topmost window does not stay at the front of the topmost band.** Z-order among topmost
  windows goes to whoever asked last, and `ShowWindow` does not ask — so a long-lived window that
  is hidden and shown for weeks keeps its original slot, and anything entering the band after it
  sits above it from then on. The indicator vanished this way with nothing to show for it: correct
  placement, frame drawn, no error. `SetWindowPos(HWND_TOPMOST)` once a second settles it.
- **Nothing drawn may run before anything owed.** The indicator is painted from the same `WM_TIMER`
  handler that delivers text and finishes sessions — and it ran first. A ctypes window procedure
  swallows exceptions whole, so one failed `UpdateLayeredWindow` (a display mode change, a monitor
  waking) took delivery down with it, invisibly, for the rest of that session.
- **Give every Win32 function an explicit `argtypes`.** ctypes guesses `c_int` for an lParam, so
  any value carrying a handle raises `OverflowError` *inside* the window procedure, where it is
  swallowed — and the window then appears to work while doing nothing.
- **A UI Automation text pattern belongs to the document, not to the field.** In an Electron app
  that document is the whole page, so sixteen characters back from an empty message box return the
  sidebar's text. `RangeFromChild` clamps the read to the focused element — and it *refuses* the
  provider's own document, which is exactly the good case (Notepad, Win32 edit controls). Handle
  both. Chromium and Electron provide `TextPattern2` and `GetCaretRange`; classic Win32 edit
  controls return a null pattern for that and need `TextPattern`'s selection instead.
- **Never cut a phrase's audio mid-word to keep a decode window small.** It is the obvious
  optimisation, every seam it makes lands inside a word, and a transducer handed a fragment of a
  word emits a whole wrong one. Cap the phrase instead and decode it whole.
- **A noise-isolating capture device emits exact digital zero between words.** Do not treat a
  silent microphone as a fault; such a check fires on every thinking pause.
- **Log to a file, not behind a `--debug` flag.** Under `pythonw` there is no stdout, so a daemon
  whose diagnostics print to it diagnoses itself into nothing.
- **Per-monitor DPI awareness** (`SetThreadDpiAwarenessContext(-4)`) is required, and it creates a
  coordinate-space trap across mixed-DPI monitors. Read the target window's own rectangle on the
  same thread rather than mixing coordinate spaces.
- **A `<Repetition>` nested inside a `<LogonTrigger>`** in a Windows scheduled task is accepted,
  displays correctly in the UI, and never repeats. Use a separate `<TimeTrigger>`.

## Running it as a daemon

`install.ps1` does this for you. It registers a task that runs `pythonw.exe live.py --run` at
logon, plus a five-minute `TimeTrigger` as a watchdog with "do not start a new instance" — the
single-instance lock makes the extra launches free. Do **not** nest the repetition inside the logon
trigger (see above); it will silently never fire.

## Health, transcripts, and evaluation

- `live.py --status` — JSON: state, pending characters, dropped audio frames, decoder heartbeat
  age, the capture device and its level, and the last delivery note.
- Transcripts and a rolling event log live in `%LOCALAPPDATA%\live-dictation\`.
- `live.py --collect-eval N` saves the next N dictations (audio plus prediction) locally, and
  `evaluate.py` scores them once you have written the reference text yourself. A prediction is
  never used as its own ground truth.
- `Ctrl+Alt+Shift+C` copies the last dictation if delivery never completed.

## Configuration worth knowing

| flag | default | what it does |
|---|---|---|
| `--hotkey` | `win+alt+h` | Windows will not hand over a hotkey another program already owns. |
| `--engine` | `nemotron` | `nemotron-int8` is smaller; `parakeet` is the re-decoding path. |
| `--reset-after` | `15.0` | silence that ends a sentence outright. Shorter splits your sentences. |
| `--sentence-gap` | `1.2` | adds the full stop the model left out before a capitalised word. |
| `--indicator` | `32` | pill height in logical pixels, scaled for DPI. |
| `--indicator-position` | `caret` | or `corner`. |
| `--target-lock` | `window` | or `field`, which locks to the exact text field by UIA runtime id. |
| `--vocab` | `vocab.txt` | reloaded on save. |

## Limitations

- **Windows only.** macOS and iOS already do this; this exists because Windows does not.
- **English only**, because the streaming model is. `--engine parakeet` is multilingual but is not
  wired up for it here.
- About 2.4 GB resident while loaded. That is a deliberate trade against a ten-second cold start,
  since the entire point is that the hotkey is instant.
- The caret-following indicator needs an app that exposes a caret through UI Automation. Where none
  is exposed — most Electron apps — it falls back to the corner of the target window.

## Status

**Unmaintained, and shared as-is.** This was built to solve one person's problem, and it does. It
is public because nothing else appeared to do this, and because the notes above are worth more than
the code. Fork it freely; issues and pull requests may not get a response.

Tests: `python -m unittest test_dictation` — 58 tests, no microphone or model required.

MIT licensed.

[nemotron]: https://huggingface.co/nvidia/nemotron-speech-streaming-en-0.6b
[sherpa]: https://github.com/k2-fsa/sherpa-onnx
[parakeet]: https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3
