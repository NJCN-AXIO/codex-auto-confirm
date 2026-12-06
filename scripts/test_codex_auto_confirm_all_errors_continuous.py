"""Regression coverage for continuous recovery across every recognized error."""
import unittest
from unittest.mock import patch

from scripts.test_codex_auto_confirm_recovery import load_module


def snapshot(text, hwnd=960):
    return {
        "class": "CASCADIA_HOSTING_WINDOW_CLASS",
        "hwnd": hwnd,
        "title": "Windows Terminal",
        "text": text,
    }


class AllRecognizedErrorsContinuousRecoveryTests(unittest.TestCase):
    def test_http_429_retries_until_working(self):
        mod = load_module()
        tracker = mod.ErrorRecoveryTracker()
        tracker.semantic_retry_seconds = 3.0
        calls = []
        error = snapshot("OpenAI Codex\n429 Too Many Requests")
        working = snapshot("OpenAI Codex\nWorking (12s • esc to interrupt)\n429 Too Many Requests")
        sender = lambda hwnd: calls.append(hwnd) or True

        for now in (0.0, 3.0, 6.0):
            with patch.object(mod.time, "monotonic", return_value=now):
                self.assertEqual(
                    mod.process_codex_recovery_snapshots([error], tracker, sender),
                    (True, "http-429", True),
                )
        with patch.object(mod.time, "monotonic", return_value=7.0):
            self.assertEqual(
                mod.process_codex_recovery_snapshots([working], tracker, sender),
                (False, None, None),
            )
        self.assertEqual(calls, [960, 960, 960])

    def test_visible_error_retries_until_working(self):
        mod = load_module()
        tracker = mod.ErrorRecoveryTracker()
        tracker.semantic_retry_seconds = 3.0
        calls = []
        error = snapshot("OpenAI Codex\n■ provider failed unexpectedly")
        sender = lambda hwnd: calls.append(hwnd) or True

        for now in (0.0, 3.0, 6.0):
            with patch.object(mod.time, "monotonic", return_value=now):
                self.assertEqual(
                    mod.process_codex_recovery_snapshots([error], tracker, sender),
                    (True, "visible-error", True),
                )
        self.assertEqual(calls, [960, 960, 960])

    def test_failed_delivery_keeps_retrying_past_legacy_attempt_cap(self):
        mod = load_module()
        tracker = mod.ErrorRecoveryTracker()
        tracker.delivery_retry_seconds = 0.0
        tracker.max_delivery_attempts = 1
        calls = []
        error = snapshot("OpenAI Codex\n■ provider failed unexpectedly")
        working = snapshot("OpenAI Codex\nWorking (12s • esc to interrupt)\n■ provider failed unexpectedly")
        sender = lambda hwnd: calls.append(hwnd) or False

        for now in (0.0, 1.0, 2.0):
            with patch.object(mod.time, "monotonic", return_value=now):
                self.assertEqual(
                    mod.process_codex_recovery_snapshots([error], tracker, sender),
                    (True, "visible-error", False),
                )
        with patch.object(mod.time, "monotonic", return_value=3.0):
            self.assertEqual(
                mod.process_codex_recovery_snapshots([working], tracker, sender),
                (False, None, None),
            )
        self.assertEqual(calls, [960, 960, 960])

    def test_working_or_user_interrupt_stops_all_error_retries(self):
        mod = load_module()
        tracker = mod.ErrorRecoveryTracker()
        tracker.semantic_retry_seconds = 0.0
        calls = []
        error = snapshot("OpenAI Codex\n■ provider failed unexpectedly")
        working = snapshot("OpenAI Codex\nWorking (12s • esc to interrupt)\n■ provider failed unexpectedly")
        interrupted = snapshot("OpenAI Codex\nConversation interrupted\n■ provider failed unexpectedly")
        sender = lambda hwnd: calls.append(hwnd) or True

        with patch.object(mod.time, "monotonic", return_value=0.0):
            self.assertEqual(
                mod.process_codex_recovery_snapshots([error], tracker, sender),
                (True, "visible-error", True),
            )
        with patch.object(mod.time, "monotonic", return_value=1.0):
            self.assertEqual(
                mod.process_codex_recovery_snapshots([working], tracker, sender),
                (False, None, None),
            )
        with patch.object(mod.time, "monotonic", return_value=2.0):
            self.assertEqual(
                mod.process_codex_recovery_snapshots([interrupted], tracker, sender),
                (False, None, None),
            )
        with patch.object(mod.time, "monotonic", return_value=3.0):
            self.assertEqual(
                mod.process_codex_recovery_snapshots([error], tracker, sender),
                (False, "visible-error", None),
            )
        self.assertEqual(calls, [960])

    def test_worked_for_duration_stops_all_error_retries(self):
        mod = load_module()
        tracker = mod.ErrorRecoveryTracker()
        tracker.semantic_retry_seconds = 0.0
        calls = []
        error = snapshot("OpenAI Codex\n■ provider failed unexpectedly")
        completed = snapshot("OpenAI Codex\nWorked for 2m 27s\n■ provider failed unexpectedly")
        sender = lambda hwnd: calls.append(hwnd) or True

        with patch.object(mod.time, "monotonic", return_value=0.0):
            self.assertEqual(
                mod.process_codex_recovery_snapshots([error], tracker, sender),
                (True, "visible-error", True),
            )
        with patch.object(mod.time, "monotonic", return_value=1.0):
            self.assertEqual(
                mod.process_codex_recovery_snapshots([completed], tracker, sender),
                (False, None, None),
            )
        with patch.object(mod.time, "monotonic", return_value=2.0):
            self.assertEqual(
                mod.process_codex_recovery_snapshots([error], tracker, sender),
                (False, "visible-error", None),
            )
        self.assertEqual(calls, [960])


if __name__ == "__main__":
    unittest.main()
