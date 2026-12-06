"""Metadata-only observation must not change the production reader's decisions."""
import io
import json
import queue
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts.test_codex_auto_confirm_recovery import load_module


class ReaderDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.m = load_module()
        self.events = queue.Queue(maxsize=256)
        patch.object(self.m, '_reader_diagnostic_queue', self.events, create=True).start()
        self.clock = patch.object(self.m.time, 'monotonic', return_value=0.0).start()
        self.addCleanup(patch.stopall)

    def reader(self):
        reader = object.__new__(self.m.CodexTerminalReader)
        reader._responses = queue.Queue(maxsize=1)
        reader._process = types.SimpleNamespace(pid=55, poll=lambda: None, stdin=io.StringIO())
        reader._scan_in_flight = True
        reader._scan_sent_at = 0.0
        return reader

    def records(self):
        result = []
        while not self.events.empty():
            result.append(self.events.get_nowait())
        return result

    def test_stale_drop_retains_guard_and_records_age_without_text(self):
        reader = self.reader()
        reader._responses.put(json.dumps([{'class': 'CASCADIA_HOSTING_WINDOW_CLASS',
            'hwnd': 264800, 'title': 'PRIVATE TITLE', 'text': 'PRIVATE COMMAND'}]))
        self.clock.return_value = 0.9
        self.assertIsNone(reader.poll())
        events = self.records()
        self.assertTrue(events, 'stale response has no diagnostic event')
        self.assertEqual(events[-1]['event'], 'stale_response_dropped')
        self.assertAlmostEqual(events[-1]['scan_age_seconds'], 0.9)
        self.assertEqual(events[-1]['hwnds'], [264800])
        self.assertNotIn('PRIVATE', json.dumps(events))
        self.assertFalse(reader._scan_in_flight)

    def test_fresh_and_empty_batches_return_unchanged_with_window_inventory(self):
        for payload in ([{'hwnd': 901, 'text': 'PRIVATE', 'class': 'CASCADIA_HOSTING_WINDOW_CLASS'}], []):
            reader = self.reader()
            reader._responses.put(json.dumps(payload))
            self.clock.return_value = 0.1
            self.assertEqual(reader.poll(), payload)
            events = self.records()
            self.assertTrue(events, 'accepted response has no diagnostic event')
            self.assertEqual(events[-1]['event'], 'response_accepted')
            self.assertEqual(events[-1]['hwnds'], [901] if payload else [])
            self.assertEqual(events[-1]['snapshot_count'], len(payload))
            self.assertNotIn('PRIVATE', json.dumps(events))

    def test_invalid_response_is_distinct_and_keeps_restart_reason(self):
        reader = self.reader()
        reader._responses.put('not json')
        reader.restart = Mock(return_value=True)
        self.assertIsNone(reader.poll())
        reader.restart.assert_called_once_with(force=True, reason='invalid snapshot response')
        self.assertIn('invalid_response', [e['event'] for e in self.records()])

    def test_timeout_and_request_are_distinct_without_changing_protocol(self):
        reader = self.reader()
        self.clock.return_value = 2.0
        self.assertTrue(reader.request_scan())
        self.assertEqual(reader._process.stdin.getvalue(), 'scan\n')
        events = self.records()
        self.assertEqual([e['event'] for e in events], ['scan_timeout', 'scan_requested'])
        self.assertEqual(events[0]['scan_age_seconds'], 2.0)
        self.assertEqual(reader._scan_sent_at, 2.0)

    def test_receipt_timestamp_does_not_change_queue_contents(self):
        reader = self.reader()
        line = '[{"hwnd":901,"text":"PRIVATE"}]\n'
        process = types.SimpleNamespace(pid=55, stdout=io.StringIO(line))
        reader._drain_stdout(process, reader._responses)
        self.assertEqual(reader._responses.get_nowait(), line)
        events = self.records()
        self.assertTrue(events, 'raw receipt is not recorded')
        self.assertEqual(events[0]['event'], 'response_received')
        self.assertEqual(events[0]['helper_pid'], 55)
        self.assertNotIn('PRIVATE', json.dumps(events))

    def test_full_queue_and_disabled_diagnostics_do_not_change_reader(self):
        self.assertTrue(hasattr(self.m, '_record_reader_diagnostic'), 'diagnostic producer missing')
        self.m._reader_diagnostic_queue = queue.Queue(maxsize=1)
        self.m._reader_diagnostic_queue.put({'existing': True})
        self.m._record_reader_diagnostic('scan_requested')
        self.assertEqual(self.m._reader_diagnostic_queue.get_nowait(), {'existing': True})
        self.m._reader_diagnostic_queue = None
        self.m._record_reader_diagnostic('scan_requested')

    def test_writer_uses_bounded_rotation_and_writes_valid_json(self):
        self.assertTrue(hasattr(self.m, '_write_reader_diagnostics'), 'diagnostic writer missing')
        events = queue.Queue()
        events.put({'event': 'response_accepted', 'hwnds': [264800]})
        events.put(None)
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'reader.jsonl')
            real_handler = self.m.logging.handlers.RotatingFileHandler
            with patch.object(self.m.logging.handlers, 'RotatingFileHandler', wraps=real_handler) as handler:
                self.m._write_reader_diagnostics(events, path)
            self.assertEqual(handler.call_args.kwargs['maxBytes'], 2 * 1024 * 1024)
            self.assertEqual(handler.call_args.kwargs['backupCount'], 2)
            self.assertEqual(json.loads(Path(path).read_text(encoding='utf-8')),
                             {'event': 'response_accepted', 'hwnds': [264800]})

    def test_writer_open_failure_cannot_escape_into_monitor(self):
        self.assertTrue(hasattr(self.m, '_write_reader_diagnostics'), 'diagnostic writer missing')
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(self.m.logging.handlers, 'RotatingFileHandler',
                              side_effect=OSError('disk unavailable')) as handler:
                self.m._write_reader_diagnostics(queue.Queue(), str(Path(folder) / 'reader.jsonl'))
            handler.assert_called_once()


if __name__ == '__main__':
    unittest.main()
