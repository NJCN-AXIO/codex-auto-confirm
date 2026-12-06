"""Reader lifecycle regressions; fake pipes never read or write desktop input."""
import io
import json
import queue
import types
import unittest
from unittest.mock import Mock, patch

from scripts.test_codex_auto_confirm_recovery import load_module


class ReaderStartupTests(unittest.TestCase):
    def setUp(self):
        self.m = load_module()
        self.clock = patch.object(self.m.time, "monotonic", return_value=0.0).start()
        patch.object(self.m.threading, "Thread").start()
        self.processes = [types.SimpleNamespace(
            stdin=io.StringIO(), stdout=io.StringIO(), poll=lambda: None,
            terminate=Mock(), wait=Mock(), kill=Mock(), pid=100 + i,
        ) for i in range(3)]
        self.spawn = patch.object(self.m.subprocess, "Popen", side_effect=self.processes).start()
        self.addCleanup(patch.stopall)
        self.reader = self.m.CodexTerminalReader(helper_path="fixture.ps1")
        self.addCleanup(self.reader.close)

    def respond(self, payload, at):
        self.clock.return_value = at
        self.reader._responses.put_nowait(json.dumps(payload))
        return self.reader.poll()

    def test_slow_first_response_survives_startup_but_stays_stale(self):
        frame = {"hwnd": 901, "text": "fixture", "class": "CASCADIA_HOSTING_WINDOW_CLASS"}
        self.assertTrue(self.reader.request_scan())
        self.clock.return_value = 2.0
        self.assertFalse(self.reader.request_scan(), "initialization must not recycle a new helper at 1.5s")
        self.processes[0].terminate.assert_not_called()
        self.assertIsNone(self.respond([frame], 2.2), "startup grace must not authorize stale text")
        self.assertTrue(self.reader.request_scan())
        self.assertEqual(self.respond([frame], 2.3), [frame])
        self.assertEqual(self.spawn.call_count, 1)

    def test_startup_wait_is_bounded_and_repeated_failures_keep_backoff(self):
        self.assertTrue(self.reader.request_scan())
        self.clock.return_value = 4.9
        self.assertFalse(self.reader.request_scan())
        self.clock.return_value = 5.1
        self.assertTrue(self.reader.request_scan())
        self.processes[0].terminate.assert_called_once()
        self.clock.return_value = 10.2
        self.assertFalse(self.reader.request_scan())
        self.assertIsNone(self.reader._process)
        self.assertEqual(self.spawn.call_count, 2)
        self.clock.return_value = 10.9
        self.assertFalse(self.reader.request_scan())
        self.clock.return_value = 11.3
        self.assertTrue(self.reader.request_scan())
        self.assertEqual(self.spawn.call_count, 3)

    def test_empty_first_response_does_not_extend_later_scan_timeout(self):
        self.set_first_scan([])
        self.clock.return_value = 3.8
        self.assertTrue(self.reader.request_scan())
        self.processes[0].terminate.assert_called_once()

    def set_first_scan(self, payload):
        self.assertTrue(self.reader.request_scan())
        self.respond(payload, 2.2)
        self.assertTrue(self.reader.request_scan())

    def test_stale_first_response_does_not_extend_later_scan_timeout(self):
        self.set_first_scan([{"hwnd": 901, "text": "fixture"}])
        self.clock.return_value = 3.8
        self.assertTrue(self.reader.request_scan())
        self.processes[0].terminate.assert_called_once()

    def test_replacement_scan_clock_excludes_retired_process_wait(self):
        self.assertTrue(self.reader.request_scan())
        self.assertEqual(self.respond([], 0.1), [])
        self.assertTrue(self.reader.request_scan())
        self.clock.return_value = 2.0
        self.processes[0].wait.side_effect = lambda **_: setattr(self.clock, "return_value", 9.0)
        events = queue.Queue()
        with patch.object(self.m, "_reader_diagnostic_queue", events):
            self.assertTrue(self.reader.request_scan())
        self.assertEqual(self.reader._scan_sent_at, 9.0)
        records = list(events.queue)
        requested = next(event for event in records if event["event"] == "scan_requested")
        self.assertEqual(requested["scan_age_seconds"], 0.0)
        frame = {"hwnd": 901, "text": "fixture"}
        self.assertEqual(self.respond([frame], 9.1), [frame])

    def test_invalid_startup_response_still_replaces_helper(self):
        self.assertTrue(self.reader.request_scan())
        self.reader._responses.put_nowait("invalid")
        self.clock.return_value = 0.2
        self.assertIsNone(self.reader.poll())
        self.processes[0].terminate.assert_called_once()
        self.assertEqual(self.reader._helper_failures, 1)
        self.assertTrue(self.reader.request_scan())
        self.clock.return_value = 2.0
        self.assertFalse(self.reader.request_scan())
        self.assertEqual(self.spawn.call_count, 2)

    def test_slow_pipe_flush_still_counts_toward_snapshot_age(self):
        pipe = Mock()
        pipe.flush.side_effect = lambda: setattr(self.clock, "return_value", 0.8)
        self.processes[0].stdin = pipe
        self.assertTrue(self.reader.request_scan())
        self.assertEqual(self.reader._scan_sent_at, 0.0)
        self.assertIsNone(self.respond([{"hwnd": 901, "text": "fixture"}], 0.8))
        self.assertFalse(self.reader._helper_warming_up)


if __name__ == "__main__":
    unittest.main()
