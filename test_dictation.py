"""Deterministic regressions: no microphone, clipboard mutation, model or real text insertion."""
import io
import json
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from dictation_core import ClipboardChangedError, ClipboardLease, StreamingVocabulary
import live

# The daemon's log is a real file in the transcripts folder, and these tests deliberately provoke
# the failures it is there to record. Point it somewhere disposable, or a test run buries the one
# log a "it interrupted me" report has to be answered from.
live.LOG_PATH = str(Path(tempfile.gettempdir()) / 'live-dictation-test.log')


class VocabularyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'vocab.txt'
        self.path.write_text('cloud code => Claude Code\nnemo tron => Nemotron\n'
                             'parry keet => Parakeet\n'
                             'parry keet tea => Parakeet TDT\n')
        self.now = [0.0]

    def tearDown(self):
        self.tmp.cleanup()

    def stream(self):
        return StreamingVocabulary([self.path], clock=lambda: self.now[0])

    def test_every_split_and_longer_entry(self):
        for raw, expected in [('cloud code', 'Claude Code'), ('nemo tron', 'Nemotron'),
                              ('parry keet tea', 'Parakeet TDT')]:
            for split in range(1, len(raw)):
                with self.subTest(raw=raw, split=split):
                    stream = self.stream()
                    actual = stream.feed(raw[:split]) + stream.feed(raw[split:]) + stream.feed(final=True)
                    self.assertEqual(actual, expected)

    def test_ordinary_words_are_immediate(self):
        self.assertEqual(self.stream().feed('This is ordinary prose.'), 'This is ordinary prose.')

    def test_timeout_and_final_tail(self):
        s = self.stream()
        self.assertEqual(s.feed('Use cloud'), 'Use ')
        self.now[0] = 2
        self.assertEqual(s.expire(), 'cloud')
        self.assertEqual(s.feed(' code.'), ' code.')
        self.assertEqual(s.feed(final=True), '')

    def test_no_substring_or_cascading_replacement(self):
        self.assertEqual(self.stream().feed('cloud coder', final=True), 'cloud coder')

    def test_hot_reload(self):
        s = self.stream()
        self.assertEqual(s.feed('hello'), 'hello')
        self.path.write_text('hello world => Hello World!\n')
        self.assertEqual(s.feed('hello world', final=True), 'Hello World!')

    def test_optional_ambiguous_rule(self):
        root = Path(live.HERE)
        s = StreamingVocabulary([root / 'vocab.txt'])
        self.assertEqual(s.feed('Spock is a Vulcan.', final=True), 'Spock is a Vulcan.')
        s = StreamingVocabulary([root / 'vocab.txt', root / 'vocab-technical.txt'])
        self.assertEqual(s.feed('Use vulcan.', final=True), 'Use Vulkan.')


class FakeClipboard:
    def __init__(self):
        self.seq, self.value, self.released = 1, {'text': 'old', 'image': b'pixels'}, []
        self.race = False

    def sequence(self):
        return self.seq

    def snapshot(self):
        return self.value.copy(), self.seq

    def put_text(self, text, expected):
        if self.race:
            self.external('copied during snapshot')
        if self.seq != expected:
            return None
        self.value = {'text': text}
        self.seq += 1
        return self.seq

    def external(self, value):
        self.value = {'text': value}
        self.seq += 1

    def restore(self, value, expected):
        if self.seq != expected:
            return False
        self.value = value.copy()
        self.seq += 1
        return True

    def release(self, value):
        self.released.append(value)


class ClipboardTests(unittest.TestCase):
    def test_partial_write_restores_original(self):
        b = FakeClipboard()
        def fail(text, expected):
            b.value = {}
            b.seq += 1
            raise ClipboardChangedError(b.seq)
        b.put_text = fail
        lease = ClipboardLease(b)
        self.assertFalse(lease.put('fragment'))
        self.assertEqual(b.value, {'text': 'old', 'image': b'pixels'})

    def test_restores_all_formats(self):
        b = FakeClipboard()
        lease = ClipboardLease(b)
        self.assertTrue(lease.put('fragment'))
        self.assertTrue(lease.restore())
        self.assertEqual(b.value, {'text': 'old', 'image': b'pixels'})

    def test_copy_while_streaming_survives_next_fragment(self):
        b = FakeClipboard()
        lease = ClipboardLease(b)
        lease.put('first')
        b.external('new user copy')
        lease.put('second')
        lease.restore()
        self.assertEqual(b.value, {'text': 'new user copy'})

    def test_copy_after_last_paste_wins(self):
        b = FakeClipboard()
        lease = ClipboardLease(b)
        lease.put('first')
        b.external('newest')
        lease.restore()
        self.assertEqual(b.value, {'text': 'newest'})

    def test_clipboard_race_cancels_write(self):
        b = FakeClipboard()
        b.race = True
        lease = ClipboardLease(b)
        self.assertFalse(lease.put('fragment'))
        lease.restore()
        self.assertEqual(b.value, {'text': 'copied during snapshot'})


def dictation():
    d = live.Dictation.__new__(live.Dictation)
    d.args = SimpleNamespace(follow=False, keep_fillers=False, inject='paste', paste_shift=False)
    d.session, d.pending, d.last_text = [], [], ''
    d.lead_in = ''
    d.unconfirmed, d.unconfirmed_at, d.unconfirmed_retried = '', 0.0, False
    d.delivered_characters = 0
    d.logfile, d.cap_pending = None, False
    d.error, d.stopping, d.on = None, False, False
    d.lock, d.output_lock, d.inject_lock = threading.Lock(), threading.RLock(), threading.Lock()
    d.main_thread = threading.get_ident()
    d.vocabulary = StreamingVocabulary([Path(live.HERE) / 'vocab.txt'])
    d.save_recovery = Mock()
    d.ui = SimpleNamespace(set=Mock(), level=0)
    d.target_field = (123, 7, (8, 9))
    d.focus = SimpleNamespace(capture=Mock(return_value=d.target_field), matches=Mock(return_value=True))
    d.inject = Mock(return_value=True)
    return d


class SpacingTests(unittest.TestCase):
    def test_a_fragment_after_an_injected_stop_gets_its_space(self):
        self.assertEqual(live.spaced_after_stop('I think'), ' I think')

    def test_the_model_own_spacing_is_left_alone(self):
        self.assertEqual(live.spaced_after_stop(' I think'), ' I think')
        self.assertEqual(live.spaced_after_stop(''), '')


class CaretContextTests(unittest.TestCase):
    """What is actually on the left of the caret beats what the last session left behind."""

    def tracker(self, text, active=True, explode=False):
        import desktop_delivery
        span = Mock()
        span.GetText.return_value = text
        span.CompareEndpoints.return_value = 0
        caret = Mock()
        caret.Clone.return_value = span
        pattern = Mock()
        pattern.GetCaretRange.return_value = (active, caret)
        element = Mock()
        element.GetCurrentPattern.return_value.QueryInterface.return_value = pattern
        tracker = desktop_delivery.FocusTracker.__new__(desktop_delivery.FocusTracker)
        tracker.automation = Mock()
        tracker.automation.GetFocusedElement.side_effect = (
            RuntimeError('no accessibility') if explode else None)
        if not explode:
            tracker.automation.GetFocusedElement.return_value = element
        tracker.module = Mock()
        return tracker

    def test_it_reads_the_characters_left_of_the_caret(self):
        self.assertEqual(self.tracker('typed manually.').text_left_of_caret(),
                         ('typed manually.', True))

    def test_an_empty_field_reads_as_empty_not_unknown(self):
        self.assertEqual(self.tracker('').text_left_of_caret(), ('', True))

    def test_no_caret_is_unknown(self):
        self.assertIsNone(self.tracker('anything', active=False).text_left_of_caret())

    def test_no_accessibility_is_unknown(self):
        self.assertIsNone(self.tracker('anything', explode=True).text_left_of_caret())

    def test_a_classic_edit_control_uses_the_older_pattern(self):
        """Win32 edits return a null TextPattern2; TextPattern's selection is the caret."""
        import desktop_delivery
        span = Mock(); span.GetText.return_value = 'Notepad text.'
        span.CompareEndpoints.return_value = 0
        caret = Mock(); caret.Clone.return_value = span
        selection = Mock(); selection.Length = 1; selection.GetElement.return_value = caret
        text1 = Mock(); text1.GetSelection.return_value = selection
        element = Mock()
        element.GetCurrentPattern.side_effect = lambda pid: (
            None if pid == desktop_delivery.PATTERN_TEXT2 else Mock(
                **{'QueryInterface.return_value': text1}))
        tracker = desktop_delivery.FocusTracker.__new__(desktop_delivery.FocusTracker)
        tracker.automation = Mock()
        tracker.automation.GetFocusedElement.return_value = element
        tracker.module = Mock()
        self.assertEqual(tracker.text_left_of_caret(), ('Notepad text.', True))

    def test_text_already_in_the_field_never_earns_a_full_stop(self):
        """The regression that put ". This is me testing it." in front of the first word."""
        self.assertFalse(live.needs_full_stop('', 'This is me testing it'))

    def test_the_model_own_unfinished_sentence_still_earns_one(self):
        self.assertTrue(live.needs_full_stop('get good or else', 'So what you are saying'))
        self.assertFalse(live.needs_full_stop('get good or else.', 'So what you are saying'))
        self.assertFalse(live.needs_full_stop('get good or else', 'and so'))

    def test_the_field_seeds_the_join_but_not_the_heuristic(self):
        """lead_in spaces the first fragment; last_text is what the gap heuristic may read."""
        d = dictation()
        d.lead_in, d.last_text, d.logfile = 'something already here', '', None
        self.assertFalse(live.needs_full_stop(d.last_text, 'This is me testing it'))
        d._emit('this is me testing it', final=True)
        # Spaced, and *not* capitalised: unpunctuated text in the field is a sentence in progress.
        self.assertEqual(''.join(d.session), ' this is me testing it')

    def test_a_clamped_read_is_the_answer(self):
        """Cut to the field's own range, so it needs no confirming -- Notepad, Win32 edits."""
        self.assertEqual(live.lead_in_text(('typed manually. ', True), ''), 'typed manually. ')
        self.assertEqual(live.lead_in_text(('', True), 'improvement.'), '')

    def test_an_unclamped_read_needs_our_own_text_to_confirm_it(self):
        """Claude's page-scoped read of an empty message box returns the sidebar above it."""
        self.assertEqual(live.lead_in_text(('Artifacts Customize', False), 'improvement.'), '')
        self.assertEqual(live.lead_in_text(('a great improvement.', False), 'improvement.'),
                         'a great improvement.')
        self.assertEqual(live.lead_in_text(None, 'improvement.'), '')
        self.assertEqual(live.lead_in_text(('a great improvement.', False), ''), '')

    def test_the_caret_at_the_start_of_the_field_gets_no_space(self):
        d = dictation()
        d.lead_in, d.last_text, d.logfile = '', '', None
        d._emit('This is me talking', final=True)
        self.assertEqual(''.join(d.session), 'This is me talking')

    def test_a_space_already_there_is_not_doubled(self):
        d = dictation()
        d.lead_in, d.last_text, d.logfile = 'typed manually. ', '', None
        d._emit('this is me talking', final=True)
        self.assertEqual(''.join(d.session), 'This is me talking')

    def test_a_confirmed_tail_spaces_and_capitalises(self):
        d = dictation()
        d.lead_in, d.last_text, d.logfile = 'a great improvement.', '', None
        d._emit("and I'm going to try", final=True)
        self.assertEqual(''.join(d.session), " And I'm going to try")


class IndicatorTests(unittest.TestCase):
    """The pill must never be able to cost the user the dictation it is only there to illustrate."""

    def indicator(self):
        ind = live.Indicator.__new__(live.Indicator)
        ind.state, ind.level, ind._shown, ind._display_level = 'off', 0.0, None, 0.0
        ind.size, ind.margin, ind.width = 40, 16, 88
        ind.anchor, ind.window, ind.corner = None, None, (3332, 1320)
        ind._draw_note, ind.hwnd, ind._raises = None, 4242, 0
        ind._surface = SimpleNamespace(show=Mock())
        return ind

    def test_the_pill_claims_the_front_of_the_topmost_band(self):
        """The Claude app sets WS_EX_TOPMOST on itself when active, and would sit over it."""
        ind = self.indicator()
        ind.set('listen')
        with patch.object(live.user32, 'ShowWindow'), patch.object(live.user32, 'SetTimer'),                 patch.object(live.user32, 'SetWindowPos') as place:
            ind._tick()
            self.assertEqual(place.call_count, 1)
            for _ in range(11):
                ind._tick()
            self.assertEqual(place.call_count, 1)      # about once a second, not every frame
            ind._tick()
            self.assertEqual(place.call_count, 2)
        self.assertEqual(place.call_args[0][1].value, live.wt.HWND(live.HWND_TOPMOST).value)

    def test_a_failed_frame_still_shows_the_window(self):
        """UpdateLayeredWindow fails transiently; the pill used to stay hidden for the session."""
        ind = self.indicator()
        ind._surface.show = Mock(side_effect=OSError('UpdateLayeredWindow failed'))
        ind.set('listen')
        with patch.object(live.user32, 'ShowWindow') as show,                 patch.object(live.user32, 'SetTimer'):
            ind._tick()
        show.assert_called_once()
        self.assertEqual(show.call_args[0][1], live.SW_SHOWNOACTIVATE)

    def test_a_failed_frame_is_retried_not_fatal(self):
        ind = self.indicator()
        ind._surface.show = Mock(side_effect=[OSError('nope'), None])
        ind.set('listen')
        with patch.object(live.user32, 'ShowWindow'), patch.object(live.user32, 'SetTimer'):
            ind._tick()
            ind._tick()
        self.assertEqual(ind._surface.show.call_count, 2)
        self.assertIsNone(ind._draw_note)          # cleared once a frame lands

    def test_bad_placement_falls_back_to_the_corner(self):
        ind = self.indicator()
        ind.anchor = 'not a rectangle'
        ind.set('listen')
        with patch.object(live.user32, 'ShowWindow'), patch.object(live.user32, 'SetTimer'):
            ind._tick()
        self.assertEqual(ind._surface.show.call_args[0][1:3], ind.corner)

    def test_a_drawing_failure_never_stops_the_clock(self):
        """Delivery, finishing and status all hang off on_timer, which runs after the draw."""
        ind = self.indicator()
        ind.on_timer = Mock()
        ind.on_hotkey = ind.on_close = Mock()
        ind._tick = Mock(side_effect=RuntimeError('the pill exploded'))
        ind._wndproc(ind.hwnd, live.WM_TIMER, 0, 0)
        ind.on_timer.assert_called_once()


class DeliveryTests(unittest.TestCase):
    def test_empty_session_preserves_previous_recovery(self):
        d = dictation()
        d.gen = 1
        d.finished = threading.Event()
        d.finished.set()
        d.mic = SimpleNamespace(done=d.finished, silence_report=lambda: 'no audio arrived')
        d.clipboard = Mock()
        d.finish_evaluation = Mock()
        d._finish(1)
        d.save_recovery.assert_not_called()

    def test_an_empty_session_records_why_it_heard_nothing(self):
        """The failure that used to leave a log header and no reason at all."""
        d = dictation()
        d.gen = 1
        d.finished = threading.Event()
        d.finished.set()
        with tempfile.TemporaryDirectory() as tmp:
            d.logfile = str(Path(tmp) / 'session.md')
            Path(d.logfile).write_text('## 21:30 - into: Claude' + chr(10), encoding='utf-8')
            d.mic = SimpleNamespace(done=d.finished,
                                    silence_report=lambda: 'it was silent (peak 0.0001)')
            d.clipboard = Mock()
            d.finish_evaluation = Mock()
            d._finish(1)
            written = Path(d.logfile).read_text(encoding='utf-8')
        self.assertIn('it was silent (peak 0.0001)', written)

    def test_a_silent_microphone_is_told_apart_from_a_missing_one(self):
        mic = live.Mic('SteelSeries Sonar - Microphone')
        self.assertIn('no audio arrived', mic.silence_report())
        mic.frames, mic.peak = 300, 0.0
        self.assertIn('digital silence', mic.silence_report())
        mic.peak = 0.4
        self.assertIn('recognised as nothing', mic.silence_report())
        mic.complaint = 'Could not open device'
        self.assertIn('Could not open device', mic.silence_report())

    def test_idle_quit_does_not_erase_previous_recovery(self):
        d = dictation()
        d.ui.state = 'off'
        d.last_anchor = d.last_status = live.time.monotonic()
        d.ready = threading.Event()
        d.clipboard = Mock()
        d.quit_after_finish, d.quit_deadline = True, 0
        with patch.object(live.user32, 'PostQuitMessage') as quit_message:
            d.on_timer()
        d.save_recovery.assert_not_called()
        quit_message.assert_called_once_with(0)

    def test_actual_emit_across_fragments(self):
        d = dictation()
        d.emit('Use cloud')
        d.emit(' code for nemo', joined=True)
        d.emit(' tron.', joined=True)
        self.assertEqual(''.join(d.session), 'Use Claude Code for Nemotron.')

    def test_stop_releases_held_word(self):
        d = dictation()
        d.emit('cloud')
        self.assertEqual(d.session, [])
        d._append_text(d.vocabulary.feed(final=True))
        self.assertEqual(''.join(d.session), 'Cloud')

    def test_other_field_same_window_is_held(self):
        d = dictation()
        d.pending = ['original words']
        d.focus.capture.return_value = (123, 7, (8, 10))
        d.flush()
        d.inject.assert_not_called()
        self.assertEqual(d.pending, ['original words'])

    def test_returning_to_original_field_delivers_once(self):
        d = dictation()
        d.pending = ['saved words']
        d.flush()
        d.flush()
        d.inject.assert_called_once_with('saved words', d.target_field)

    def test_failed_paste_keeps_queue(self):
        d = dictation()
        d.pending = ['first', ' second']
        d.inject.return_value = False
        d.flush()
        self.assertEqual(d.pending, ['first second'])

    def confirmable(self, field_text, clamped=True, readable=True):
        """A dictation whose focused field reports `field_text` left of the caret."""
        d = dictation()
        d.focus.text_left_of_caret = Mock(
            return_value=None if not readable else (field_text, clamped))
        d.unconfirmed, d.unconfirmed_at = ' doing', live.time.monotonic()
        return d

    def test_a_paste_the_field_never_received_rides_with_the_next_one(self):
        """The 2026-09-16 case: " doing" recognised, written down, and never delivered."""
        d = self.confirmable('This is me the dictation')
        d.pending = [' the dictation']
        d.flush()
        d.inject.assert_called_once_with(' doing the dictation', d.target_field)

    def test_a_paste_the_field_did_receive_is_not_sent_twice(self):
        d = self.confirmable('This is me doing the dictation')
        d.pending = [' the dictation']
        d.flush()
        d.inject.assert_called_once_with(' the dictation', d.target_field)

    def test_an_unclamped_read_never_re_sends(self):
        """Claude's page-scoped read is not evidence that the text is missing."""
        d = self.confirmable('Resize sidebar New Artifacts', clamped=False)
        d.pending = [' the dictation']
        d.flush()
        d.inject.assert_called_once_with(' the dictation', d.target_field)

    def test_a_field_that_will_not_say_never_re_sends(self):
        d = self.confirmable('', readable=False)
        d.pending = [' the dictation']
        d.flush()
        d.inject.assert_called_once_with(' the dictation', d.target_field)

    def test_a_fragment_too_short_to_search_for_never_re_sends(self):
        d = self.confirmable('This is me the dictation')
        d.unconfirmed = '.'
        d.pending = [' the dictation']
        d.flush()
        d.inject.assert_called_once_with(' the dictation', d.target_field)

    def test_a_stale_paste_never_re_sends(self):
        d = self.confirmable('This is me the dictation')
        d.unconfirmed_at = live.time.monotonic() - 30
        d.pending = [' the dictation']
        d.flush()
        d.inject.assert_called_once_with(' the dictation', d.target_field)

    def test_a_fragment_is_re_sent_once_and_never_again(self):
        d = self.confirmable('This is me the dictation')
        d.pending = [' the dictation']
        d.flush()
        d.inject.assert_called_once_with(' doing the dictation', d.target_field)
        d.pending = [' and more']
        d.flush()                          # the field still does not show it
        self.assertEqual(d.inject.call_args[0][0], ' and more')

    def test_a_successful_paste_becomes_the_next_thing_to_confirm(self):
        d = self.confirmable('This is me doing the dictation')
        d.pending = [' the dictation']
        d.flush()
        self.assertEqual(d.unconfirmed, ' the dictation')
        self.assertFalse(d.unconfirmed_retried)

    def test_a_capture_error_still_delivers_what_was_recognised(self):
        """An error stops the microphone, never the words already heard.

        Blocking flush on `error` sent finished text to the recovery file instead of to the box that was
        was dictating into, with nothing on screen to say so -- which is the exact failure this
        tool exists to prevent, arriving through the watchdog meant to protect against it.
        """
        d = dictation()
        d.error = 'Microphone stopped delivering audio'
        d.stopping = True
        d.pending = ['the last thing that was said']
        d.flush()
        d.inject.assert_called_once_with('the last thing that was said', d.target_field)
        self.assertEqual(d.pending, [])

    def test_an_audio_stall_restarts_capture_before_failing(self):
        d = dictation()
        d.on, d.ready = True, threading.Event()
        d.ready.set()
        d.mic_restarts, d.heartbeat = 0, live.time.monotonic()
        d.last_anchor = d.last_status = live.time.monotonic()
        d.clipboard, d.fail = Mock(), Mock()
        d.quit_after_finish, d.quit_deadline = False, 0
        d.ui.state = 'listen'
        d.mic = SimpleNamespace(error=None, last_audio=live.time.monotonic() - 9,
                                close=Mock(), start=Mock(), dropped=0, done=threading.Event())
        d.on_timer()
        d.mic.start.assert_called_once()          # a stall is recoverable
        d.fail.assert_not_called()
        d.mic_restarts = 2                        # until it has already been tried twice
        d.on_timer()
        d.fail.assert_called_once()

    def test_quick_restart_waits_for_listener(self):
        d = dictation()
        d.stopping = True
        d.start()
        d.ui.set.assert_called_once_with('work')

    def test_stop_keeps_unread_audio(self):
        m = live.Mic('fake')
        m.q.put('last words')
        m.close()
        self.assertEqual(m.q.get_nowait(), 'last words')

    def test_queue_overflow_drops_the_oldest_hop_and_keeps_capturing(self):
        """A backlog means a decode stalled, not that the session is over.

        Ending capture here used to cost the whole dictation over 32 ms of audio. The newest hop
        must win, the drop must be counted, and no error may be raised: only the EOF and exception
        paths below are real faults.
        """
        m = live.Mic('fake')
        m.q = queue.Queue(maxsize=1)
        first, second = bytes(live.HOP * 2), b'\x01\x02' * live.HOP
        m.proc = SimpleNamespace(stdout=io.BytesIO(first + second))
        m._pump()
        self.assertEqual(m.dropped, 1)
        self.assertNotIn('backlog', m.error or '')   # the stream ended; the backlog is not a fault
        self.assertEqual(m.q.qsize(), 1)
        self.assertNotEqual(float(m.q.get_nowait()[0]), 0.0)   # the newest hop, not the oldest
        self.assertTrue(m.done.is_set())

    def test_capture_eof_is_reported(self):
        m = live.Mic('fake')
        m.proc = SimpleNamespace(stdout=io.BytesIO(b''))
        m._pump()
        self.assertIn('capture stopped', m.error)

    def test_fillers_and_commands(self):
        d = dictation()
        d.emit('Um hello.')
        d.emit('new paragraph')
        d.emit('Yes.')
        self.assertEqual(''.join(d.session), 'Hello.\n\nYes.')


class FocusCompatibilityTests(unittest.TestCase):
    def test_window_mode_works_without_accessibility(self):
        import desktop_delivery as desktop
        f = desktop.FocusTracker.__new__(desktop.FocusTracker)
        f.strict = False
        f.automation = Mock()
        f.automation.GetFocusedElement.side_effect = RuntimeError('UIA unavailable')
        with patch.object(desktop.ui, 'GetForegroundWindow', return_value=123), \
             patch.object(desktop.ui, 'GetWindowThreadProcessId', return_value=1):
            target = f.capture()
            self.assertEqual(target, (123, 0, ()))
            self.assertTrue(f.matches(target))
        f.automation.GetFocusedElement.assert_not_called()

    def test_window_mode_still_holds_when_another_app_is_focused(self):
        import desktop_delivery as desktop
        f = desktop.FocusTracker.__new__(desktop.FocusTracker)
        f.strict = False
        with patch.object(desktop.ui, 'GetForegroundWindow', return_value=456), \
             patch.object(desktop.ui, 'GetWindowThreadProcessId', return_value=1):
            self.assertFalse(f.matches((123, 0, ())))


class EvaluationTests(unittest.TestCase):
    def test_unverified_predictions_are_not_ground_truth(self):
        from evaluate import score
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'sample.json'
            path.write_text(json.dumps({'prediction': 'perfect score', 'reference': 'perfect score',
                                         'verified_reference': False}))
            self.assertIsNone(score(folder)['wer'])
            path.write_text(json.dumps({'prediction': 'hello there', 'reference': 'hello world',
                                         'verified_reference': True}))
            self.assertEqual(score(folder)['wer'], .5)


if __name__ == '__main__':
    unittest.main()
