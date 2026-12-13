"""Tests for tests/waiting.py helper."""

import os
import time
import unittest
from unittest.mock import patch

try:
    from . import waiting
except ImportError:
    import waiting


class _FakeProcess:
    def __init__(self, *, alive=True, exitcode=None, pid=1234, name="worker"):
        self._alive = alive
        self.exitcode = exitcode
        self.pid = pid
        self.name = name

    def is_alive(self):
        return self._alive


class TestWaitingHelper(unittest.TestCase):
    def test_default_timeout_and_scale_env(self):
        self.assertEqual(waiting.DEFAULT_TIMEOUT, 120.0)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(waiting.WAIT_SCALE_ENV, None)
            self.assertEqual(waiting.wait_scale(), 1.0)
            self.assertEqual(waiting.effective_timeout(), 120.0)

        for raw, expected in (("2", 2.0), ("0.5", 0.5), (" 1.25 ", 1.25)):
            with self.subTest(valid=raw), patch.dict(os.environ, {waiting.WAIT_SCALE_ENV: raw}):
                self.assertEqual(waiting.wait_scale(), expected)
                self.assertAlmostEqual(waiting.effective_timeout(10.0), 10.0 * expected)

        for raw in ("", "   ", "0", "-1", "-0.5", "abc", "nan", "inf", "-inf"):
            with self.subTest(invalid=raw), patch.dict(os.environ, {waiting.WAIT_SCALE_ENV: raw}):
                self.assertEqual(waiting.wait_scale(), 1.0)
                self.assertEqual(waiting.effective_timeout(10.0), 10.0)

    def test_returns_immediately_when_condition_is_already_true(self):
        with patch.object(waiting.time, "sleep") as sleep_mock:
            waiting.wait_until(lambda: True, timeout=120.0, interval=0.5)
        sleep_mock.assert_not_called()

    def test_returns_once_condition_becomes_true(self):
        checks = iter([False, False, True])
        waiting.wait_until(lambda: next(checks), timeout=5.0, interval=0.005)

    def test_timeout_message_includes_elapsed_seconds_and_optional_process_status(self):
        with patch.dict(os.environ, {waiting.WAIT_SCALE_ENV: "1"}):
            with self.assertRaises(AssertionError) as caught:
                waiting.wait_until(lambda: False, timeout=0.05, interval=0.01, message="自訂逾時訊息")
        msg = str(caught.exception)
        self.assertIn("自訂逾時訊息", msg)
        self.assertIn("已等待", msg)
        self.assertRegex(msg, r"\d+\.\d{2}s")
        self.assertIn("上限 0.05s", msg)

        alive_proc = _FakeProcess(alive=True, exitcode=None, pid=4321, name="p-alive")
        with patch.dict(os.environ, {waiting.WAIT_SCALE_ENV: "1"}):
            with self.assertRaises(AssertionError) as caught_proc:
                waiting.wait_until(
                    lambda: False,
                    timeout=0.05,
                    interval=0.01,
                    message="子程序卡住",
                    process=alive_proc,
                )
        msg_proc = str(caught_proc.exception)
        self.assertIn("子程序卡住", msg_proc)
        self.assertIn("is_alive=True", msg_proc)
        self.assertIn("exitcode=None", msg_proc)

    def test_exited_process_fails_early_without_waiting_for_timeout(self):
        dead_proc = _FakeProcess(alive=False, exitcode=1, pid=9876, name="p-dead")
        start = time.monotonic()
        with patch.dict(os.environ, {waiting.WAIT_SCALE_ENV: "1"}):
            with self.assertRaises(AssertionError) as caught:
                waiting.wait_until(
                    lambda: False,
                    timeout=60.0,
                    interval=0.05,
                    message="等待子程序就緒",
                    process=dead_proc,
                )
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.0)
        msg = str(caught.exception)
        self.assertIn("等待子程序就緒", msg)
        self.assertIn("已等待", msg)
        self.assertIn("is_alive=False", msg)
        self.assertIn("exitcode=1", msg)

    def test_multiple_processes_fails_early_when_any_exits(self):
        alive_proc = _FakeProcess(alive=True, exitcode=None, pid=1001, name="p1")
        dead_proc = _FakeProcess(alive=False, exitcode=2, pid=1002, name="p2")
        start = time.monotonic()
        with self.assertRaises(AssertionError) as caught:
            waiting.wait_until(
                lambda: False,
                timeout=60.0,
                interval=0.05,
                message="雙槽位啟動",
                process=(alive_proc, dead_proc),
            )
        self.assertLess(time.monotonic() - start, 1.0)
        msg = str(caught.exception)
        self.assertIn("is_alive=True", msg)
        self.assertIn("is_alive=False", msg)
        self.assertIn("exitcode=2", msg)

    def test_predicate_turning_true_as_process_exits_does_not_fail(self):
        state = {"ready": False}
        proc = _FakeProcess(alive=True, exitcode=None)

        def check():
            return state["ready"]

        def is_alive_flip():
            state["ready"] = True
            proc.exitcode = 0
            return False

        proc.is_alive = is_alive_flip
        waiting.wait_until(check, timeout=5.0, interval=0.01, process=proc)

    def test_wait_until_applies_wait_scale_env(self):
        start = time.monotonic()
        with patch.dict(os.environ, {waiting.WAIT_SCALE_ENV: "0.01"}):
            with self.assertRaises(AssertionError) as caught:
                waiting.wait_until(lambda: False, timeout=5.0, interval=0.01, message="縮放逾時")
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertIn("上限 0.05s", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
