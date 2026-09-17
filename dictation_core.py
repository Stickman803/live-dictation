"""Platform-independent streaming and clipboard ownership rules."""
import re
import threading
import time
from pathlib import Path


class ClipboardChangedError(RuntimeError):
    def __init__(self, sequence):
        self.sequence = sequence


def starts_phrase(rule, suffix, boundary):
    """Could `suffix` be the beginning of `rule` -- and is it worth holding the text to find out?

    `boundary` says the caller's fragment ended on a complete word, which both of this program's
    engines guarantee. Then only a whole-word prefix can continue, and a character prefix must not
    hold: "a" is a character prefix of "a ten ninety nine", so honouring it stalled every
    sentence containing the commonest word in English. Without that guarantee -- a caller that may
    cut mid-word -- a character prefix is the only safe test, and "cl" must still hold "cloud code".
    """
    words, held = rule.split(), suffix.split()
    if len(held) <= len(words) and words[:len(held) - 1] == held[:-1]:
        if words[len(held) - 1] == held[-1]:
            return len(held) < len(words)                  # whole words so far, more to come
        if not boundary and words[len(held) - 1].startswith(held[-1]):
            return True                                    # part-way through a word
    return False


class StreamingVocabulary:
    """Corrections over a stream, including a phrase split across two fragments.

    The lookahead is the whole cost of that: a fragment ending in a word that *could* begin a
    correction is held until the next fragment proves it or `max_wait` gives up. Keep that wait
    short. At 1.6 s, with a vocabulary whose rules begin "a", "well", "home", "deep", "blue" and
    two dozen first names, a large fraction of ordinary fragments stalled and the words arrived in
    visible lurches -- which is worse than missing the occasional split name, because it happens
    on every sentence rather than once a week. Only multi-word rules are worth waiting for at all:
    a single-word rule is already complete at the word boundary and needs no lookahead.
    """

    def __init__(self, paths=(), max_wait=0.3, clock=time.monotonic):
        self.paths = [Path(p) for p in paths if p]
        self.max_wait, self.clock = max_wait, clock
        self.pending, self.since = '', None
        self.signature, self.rules, self.prefixes = None, [], []
        self.lock = threading.RLock()

    def refresh(self):
        signature = tuple((p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None
                          for p in self.paths)
        if signature == self.signature:
            return
        pairs = {}
        for path in self.paths:
            if not path.exists():
                continue
            for line in path.read_text(encoding='utf-8').splitlines():
                if line.strip().startswith('#') or '=>' not in line:
                    continue
                heard, meant = (s.strip() for s in line.split('=>', 1))
                if heard:
                    pairs[' '.join(heard.lower().split())] = meant
        self.rules = sorted(pairs.items(), key=lambda pair: -len(pair[0]))
        self.prefixes = [heard for heard in pairs if ' ' in heard]
        self.pattern = (re.compile(r'(?<!\w)(?:' + '|'.join(
            r'\s+'.join(re.escape(w) for w in heard.split()) for heard, _ in self.rules)
            + r')(?!\w)', re.I) if pairs else None)
        self.replacements = pairs
        self.signature = signature

    def correct(self, text):
        self.refresh()
        if not self.pattern:
            return text
        return self.pattern.sub(lambda m: self.replacements[' '.join(m[0].lower().split())], text)

    def feed(self, text='', final=False, boundary=False):
        with self.lock:
            self.refresh()
            combined = self.pending + text
            cut = len(combined)
            if not final:
                for match in re.finditer(r'(?<!\w)\w', combined):
                    suffix = ' '.join(combined[match.start():].lower().split())
                    if suffix and any(starts_phrase(p, suffix, boundary) for p in self.prefixes):
                        cut = match.start()
                        break
            output = self.correct(combined[:cut])
            was_pending = bool(self.pending)
            self.pending = combined[cut:]
            if self.pending and (not was_pending or cut):
                self.since = self.clock()
            if not self.pending:
                self.since = None
            return output

    def expire(self):
        with self.lock:
            if self.since is not None and self.clock() - self.since >= self.max_wait:
                return self.feed(final=True)
            return ''


class ClipboardLease:
    """Preserve the latest external copy; never restore over a newer clipboard owner.

    Backend operations compare the sequence *inside* their clipboard lock. Snapshot handles
    belong to this lease and are released explicitly. All calls run on the delivery thread.
    """
    def __init__(self, backend):
        self.backend = backend
        self.saved = None
        self.owned = None

    def put(self, text):
        sequence = self.backend.sequence()
        if self.saved is None or sequence != self.owned:
            snapshot, sequence = self.backend.snapshot()
            if snapshot is None:
                return False
            if self.saved is not None:
                self.backend.release(self.saved)
            self.saved = snapshot
        try:
            result = self.backend.put_text(text, expected=sequence)
        except ClipboardChangedError as e:
            self.owned = e.sequence
            self.restore()
            return False
        if result is None:
            return False
        self.owned = result
        return True

    def restore(self):
        if self.saved is None:
            return True
        sequence = self.backend.sequence()
        if sequence != self.owned:
            self.backend.release(self.saved)
            self.saved, self.owned = None, None
            return True
        try:
            result = self.backend.restore(self.saved, expected=self.owned)
        except ClipboardChangedError as e:
            self.owned = e.sequence
            return False  # retain the snapshot for a later retry
        if result:
            self.backend.release(self.saved)
            self.saved, self.owned = None, None
        return result
