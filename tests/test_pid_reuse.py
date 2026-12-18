"""Regression tests for PID reuse when creation time is unavailable and safe termination."""

import argparse
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agoralib import cli, jobs, merge, worktree  # noqa: E402

try:
    from . import test_merge as merge_fixtures
except ImportError:
    import test_merge as merge_fixtures


class TestPidAliveReuseAndBootTime(unittest.TestCase):
    def test_win_access_denied_before_boot_is_not_alive(self):
        with patch.object(sys, "platform", "win32"), \
                patch.object(jobs, "_win_process", return_value=(True, None)), \
                patch.object(jobs, "_boot_time", return_value=1000.0):
            self.assertFalse(jobs.pid_alive(4852, 900.0))

    def test_win_access_denied_same_boot_with_started_is_not_alive(self):
        # Agora processes run as the same user; OpenProcess error 5 with started means a different owner's PID.
        with patch.object(sys, "platform", "win32"), \
                patch.object(jobs, "_win_process", return_value=(True, None)), \
                patch.object(jobs, "_boot_time", return_value=1000.0):
            self.assertFalse(jobs.pid_alive(4852, 1100.0))

    def test_win_access_denied_without_started_preserves_legacy_behavior(self):
        with patch.object(sys, "platform", "win32"), \
                patch.object(jobs, "_win_process", return_value=(True, None)):
            self.assertTrue(jobs.pid_alive(4852))
            self.assertTrue(jobs.pid_alive(4852, None))

    def test_tasklist_fallback_checks_boot_time(self):
        tasklist_hit = subprocess.CompletedProcess([], 0, "python.exe                    4852 Console                    1     10,000 K\n", "")
        expected_tasklist = Path(r"C:\Windows\System32\tasklist.exe")
        with patch.object(sys, "platform", "win32"), \
                patch.object(jobs, "_win_process", side_effect=OSError("no win32")), \
                patch("agoralib.executables.resolve_windows_system_executable", return_value=expected_tasklist), \
                patch.object(jobs.subprocess, "run", return_value=tasklist_hit) as run, \
                patch.object(jobs, "_boot_time", return_value=1000.0):
            self.assertFalse(jobs.pid_alive(4852, 900.0))
            self.assertTrue(jobs.pid_alive(4852, 1100.0))
            self.assertTrue(jobs.pid_alive(4852, None))
            self.assertEqual(run.call_args.args[0][0], str(expected_tasklist))

    def test_non_windows_boot_time_from_proc_stat_and_uptime(self):
        real_read_text = Path.read_text

        def fake_stat(self, *args, **kwargs):
            if str(self).replace("\\", "/") == "/proc/stat":
                return "cpu  0 0 0 0\nbtime 1000\n"
            return real_read_text(self, *args, **kwargs)

        with patch.object(sys, "platform", "linux"), \
                patch.object(Path, "read_text", fake_stat):
            self.assertEqual(jobs._boot_time(), 1000.0)

        def fake_uptime(self, *args, **kwargs):
            norm = str(self).replace("\\", "/")
            if norm == "/proc/stat":
                raise OSError("no /proc/stat")
            if norm == "/proc/uptime":
                return "250.5 100.0\n"
            return real_read_text(self, *args, **kwargs)

        with patch.object(sys, "platform", "linux"), \
                patch.object(Path, "read_text", fake_uptime), \
                patch.object(jobs.time, "time", return_value=1250.5):
            self.assertAlmostEqual(jobs._boot_time(), 1000.0)

    def test_non_windows_pid_alive_uses_boot_time_when_created_unavailable(self):
        with patch.object(sys, "platform", "linux"), \
                patch.object(jobs.os, "kill", return_value=None), \
                patch.object(jobs, "pid_started", return_value=None), \
                patch.object(jobs, "_boot_time", return_value=1000.0):
            self.assertFalse(jobs.pid_alive(4852, 900.0))
            self.assertTrue(jobs.pid_alive(4852, 1100.0))
            self.assertTrue(jobs.pid_alive(4852, None))


class TestStopIdentityConfirmation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / ".agora").mkdir()
        self.ws = cli.Workspace(self.root)
        self.thread = self.ws.threads / "20261217-120000-test-stop"
        self.thread.mkdir(parents=True)
        cli.save_state(self.thread, {"topic": "stop test", "parties": {}, "messages": []})
        (self.thread / "transcript.md").write_text("# 討論\n", encoding="utf-8")
        os.environ.pop(cli.NESTED_ENV, None)

    def test_cmd_stop_skips_kill_tree_when_identity_unconfirmed(self):
        cases = (
            ("missing_started", {"pid": 4852, "pid_started": None}, None),
            ("unreadable_created", {"pid": 4852, "pid_started": 100.0}, None),
            ("reused_pid", {"pid": 4852, "pid_started": 100.0}, 200.0),
        )
        for name, job_fields, current_created in cases:
            with self.subTest(name=name):
                jobs.update(self.thread, kind="send", status="running", **job_fields)
                job = jobs.read(self.thread)
                with patch.object(jobs, "active", return_value=job), \
                        patch.object(jobs, "pid_started", return_value=current_created), \
                        patch.object(jobs, "kill_tree") as kill_tree, \
                        patch("sys.stderr", new_callable=io.StringIO) as stderr, \
                        patch("sys.stdout", new_callable=io.StringIO):
                    cli.cmd_stop(self.ws, argparse.Namespace(thread=self.thread.name))
                kill_tree.assert_not_called()
                self.assertEqual(jobs.read(self.thread)["status"], "stopped")
                self.assertIn("無法確認 PID 4852", stderr.getvalue())

    def test_cmd_stop_calls_kill_tree_when_identity_matches(self):
        jobs.update(self.thread, kind="send", status="running", pid=4852, pid_started=100.0)
        job = jobs.read(self.thread)
        with patch.object(jobs, "active", return_value=job), \
                patch.object(jobs, "pid_started", return_value=100.5), \
                patch.object(jobs, "kill_tree") as kill_tree, \
                patch("sys.stdout", new_callable=io.StringIO):
            cli.cmd_stop(self.ws, argparse.Namespace(thread=self.thread.name))
        kill_tree.assert_called_once_with(4852)
        self.assertEqual(jobs.read(self.thread)["status"], "stopped")


class TestMergeClearsPreBootAccessDeniedCheck(merge_fixtures.MergeTestBase):
    def test_merge_clears_stale_check_in_progress_when_win_process_access_denied_pre_boot(self):
        ws = cli.Workspace(self.root)
        meta = self.make_committed_dispatch()
        merge.merge_dispatch(ws, self.thread, keep=True, run_check=lambda root: {"exit_code": 1})
        saved = self.read_meta(meta)
        stale = {
            "batch_id": "pre-reboot",
            "integration_sha": saved["merge_record"]["merge_sha"],
            "host": merge.socket.gethostname(),
            "pid": 4852,
            "pid_started": 900.0,
            "started_at": "2026-12-17 11:42:00",
        }
        saved["merge_record"]["check_in_progress"] = stale
        worktree.save(saved)

        with patch.object(sys, "platform", "win32"), \
                patch.object(jobs, "_win_process", return_value=(True, None)), \
                patch.object(jobs, "_boot_time", return_value=1000.0):
            self.assertFalse(merge.integration_check_liveness(stale))
            with patch("sys.stderr", new_callable=io.StringIO) as stderr:
                result = merge.merge_dispatch(ws, self.thread, keep=True, run_check=lambda root: {"exit_code": 0})
        self.assertTrue(result["check_passed"])
        self.assertIn("已清除殘留", stderr.getvalue())
        self.assertNotIn("check_in_progress", self.read_meta(meta)["merge_record"])


if __name__ == "__main__":
    unittest.main()
