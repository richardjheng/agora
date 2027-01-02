"""Regression tests for integration check ownership across repeated merges."""

import argparse
import io
import json
import os
from pathlib import Path
from unittest.mock import patch

from agoralib import cli, completions, merge, worktree

try:
    from . import test_merge as fixtures
except ImportError:
    import test_merge as fixtures


class TestMergeIntegrationOwnership(fixtures.MergeTestBase):
    def test_registers_and_clears_batch_around_integration_check(self):
        ws = cli.Workspace(self.root)
        meta = self.make_committed_dispatch()

        def check(root, *, record_dir, dispatch, batch_id, priority=None):
            record = self.read_meta(meta)["merge_record"]
            progress = record["check_in_progress"]
            self.assertEqual(progress["batch_id"], batch_id)
            self.assertEqual(progress["integration_sha"], worktree.git(root, "rev-parse", "HEAD"))
            self.assertEqual(progress["host"], merge.socket.gethostname())
            self.assertEqual(progress["pid"], os.getpid())
            self.assertEqual(progress["pid_started"], 123.0)
            self.assertTrue(progress["started_at"])
            self.assertIsNone(record["check_result"])
            self.assertEqual(cli.load_state(self.thread)["relay"]["merge_record"], record)
            return {"exit_code": 0}

        with patch.object(merge.jobs, "pid_started", return_value=123.0), \
                patch.object(merge, "run_main_check", side_effect=check) as runner:
            result = merge.merge_dispatch(ws, self.thread, keep=True)
        record = self.read_meta(meta)["merge_record"]
        self.assertNotIn("check_in_progress", record)
        self.assertTrue(record["check_passed"])
        self.assertEqual(record["check_result"]["batch_id"], runner.call_args.kwargs["batch_id"])
        self.assertEqual(result["check_result"], record["check_result"])

    def test_clears_batch_when_verification_raises(self):
        ws = cli.Workspace(self.root)
        meta = self.make_committed_dispatch()
        for error in (KeyboardInterrupt, RuntimeError):
            with self.subTest(error=error), patch.object(merge, "run_main_check", side_effect=error):
                with self.assertRaises(error):
                    merge.merge_dispatch(ws, self.thread, keep=True)
                self.assertNotIn("check_in_progress", self.read_meta(meta)["merge_record"])
                self.assertNotIn("check_in_progress", cli.load_state(self.thread)["relay"]["merge_record"])

    def test_repeat_merge_reports_live_batch_before_queueing_and_during_verification(self):
        ws = cli.Workspace(self.root)
        meta = self.make_committed_dispatch()
        args = argparse.Namespace(thread=self.thread.name, keep=True, json=False)

        def check_in_progress(root):
            progress = self.read_meta(meta)["merge_record"]["check_in_progress"]
            batch_id = progress["batch_id"]
            owner = progress["pid"], progress["pid_started"]
            entry = {"kind": "merge", "batch_id": batch_id}
            other_entry = {"kind": "merge", "batch_id": "other", "elapsed_seconds": 99}
            running = {**entry, "elapsed_seconds": 125, "median_seconds": 180}
            for entries, expected in (([], "已經過"), ([entry], "排隊中"),
                                      ([running], "已執行 2:05（平常約 3:00）")):
                with self.subTest(expected=expected), \
                        patch.object(merge.jobs, "pid_alive", side_effect=lambda *identity: identity == owner) as alive, \
                        patch.object(merge.checkqueue, "matching_verifications", return_value=[other_entry, *entries]), \
                        patch.object(merge, "run_main_check") as duplicate, \
                        patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    with self.assertRaises(SystemExit) as exit_status:
                        cli.cmd_merge(ws, args)
                    self.assertEqual(exit_status.exception.code, 2)
                    text = stderr.getvalue()
                    self.assertIn("整合驗證已在進行", text)
                    self.assertIn(batch_id, text)
                    self.assertIn(f"PID {owner[0]}", text)
                    self.assertIn(expected, text)
                    self.assertNotIn("1:39", text)
                    self.assertIn("agora status", text)
                    alive.assert_any_call(*owner)
                    duplicate.assert_not_called()
            with patch.object(merge.jobs, "pid_alive", side_effect=lambda *identity: identity == owner), \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout:
                cli.cmd_status(ws, argparse.Namespace(thread=self.thread.name, wait=None, json=False))
            self.assertIn("整合驗證進行中", stdout.getvalue())
            self.assertIn(batch_id, stdout.getvalue())
            self.assertIn("已經過", stdout.getvalue())
            with patch.object(merge.jobs, "pid_alive", side_effect=lambda *identity: identity == owner), \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout:
                cli.cmd_status(ws, argparse.Namespace(thread=self.thread.name, wait=None, json=True))
            self.assertEqual(json.loads(stdout.getvalue())["integration_checks_in_progress"], {
                meta["dispatch_id"]: progress,
            })
            cleanup = merge.prune_merged_dispatches(ws, [self.thread], yes=True)
            self.assertEqual(cleanup["kept"][0]["reason"], "整合驗證進行中")
            self.assertEqual(cleanup["cleaned"], [])
            return {"exit_code": 0}

        with patch.object(merge.jobs, "pid_started", return_value=123.0):
            self.assertTrue(merge.merge_dispatch(ws, self.thread, keep=True, run_check=check_in_progress)["ok"])

    def test_repeat_merge_replaces_stale_or_reused_pid(self):
        ws = cli.Workspace(self.root)
        meta = self.make_committed_dispatch()
        merge.merge_dispatch(ws, self.thread, keep=True, run_check=lambda root: {"exit_code": 1})
        for current_started in (None, 456.0):
            with self.subTest(current_started=current_started):
                saved = self.read_meta(meta)
                old = {
                    "batch_id": "stale", "integration_sha": saved["merge_record"]["merge_sha"],
                    "host": merge.socket.gethostname(), "pid": 1234, "pid_started": 123.0,
                    "started_at": "2026-11-19 10:00:00",
                }
                saved["merge_record"]["check_in_progress"] = old
                worktree.save(saved)

                def pid_alive(pid, started):
                    return pid == old["pid"] and current_started is not None and started == current_started

                def retry(root):
                    new = self.read_meta(meta)["merge_record"]["check_in_progress"]
                    self.assertNotEqual(new["batch_id"], old["batch_id"])
                    return {"exit_code": 0}

                with patch.object(merge.jobs, "pid_alive", side_effect=pid_alive) as alive, \
                        patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    result = merge.merge_dispatch(ws, self.thread, keep=True, run_check=retry)
                alive.assert_any_call(old["pid"], old["pid_started"])
                self.assertTrue(result["check_passed"])
                self.assertIn("已清除殘留", stderr.getvalue())
                self.assertNotIn("check_in_progress", self.read_meta(meta)["merge_record"])

    def test_uncertain_owner_requires_host_takeover_and_ignores_old_result(self):
        ws = cli.Workspace(self.root)
        meta = self.make_committed_dispatch()
        args = argparse.Namespace(thread=self.thread.name, keep=True, json=True)

        def original_check(root):
            old = self.read_meta(meta)["merge_record"]["check_in_progress"]
            for host in ("second-host", old["host"]):
                with self.subTest(host=host), patch.object(merge.socket, "gethostname", return_value=host), \
                        patch.object(merge, "run_main_check") as duplicate, \
                        patch("sys.stdout", new_callable=io.StringIO) as stdout:
                    with self.assertRaises(SystemExit) as exit_status:
                        cli.cmd_merge(ws, args)
                    self.assertEqual(exit_status.exception.code, 2)
                    error = json.loads(stdout.getvalue())["error"]
                    for value in (old["batch_id"], old["host"], str(old["pid"]), old["started_at"], "--force-recheck"):
                        self.assertIn(value, error)
                    duplicate.assert_not_called()

            with patch.object(merge.socket, "gethostname", return_value="second-host"), \
                    patch.object(merge.jobs, "pid_started", return_value=real_pid_started), \
                    patch.object(merge, "run_main_check", return_value={"exit_code": 0, "output_tail": "replacement"}) as check, \
                    patch.object(merge.detach, "launch", side_effect=self.fake_merge_launch(ws)), \
                    patch("sys.stdout", new_callable=io.StringIO) as stdout:
                cli.cmd_merge(ws, argparse.Namespace(**vars(args), force_recheck=True))
            batch_id = check.call_args.kwargs["batch_id"]
            self.assertNotEqual(batch_id, old["batch_id"])
            self.assertEqual(json.loads(stdout.getvalue())["check_result"]["batch_id"], batch_id)
            return {"exit_code": 0, "output_tail": "original"}

        real_pid_started = merge.jobs.pid_started(os.getpid())
        with patch.object(merge.socket, "gethostname", return_value="first-host"), \
                patch.object(merge.jobs, "pid_started", return_value=None):
            with self.assertRaisesRegex(merge.MergeCheckBusy, "已被接手，結果已忽略"):
                merge.merge_dispatch(ws, self.thread, run_check=original_check)
        record = self.read_meta(meta)["merge_record"]
        self.assertNotIn("check_in_progress", record)
        self.assertEqual(record["check_result"]["output_tail"], "replacement")
        self.assertTrue(Path(meta["worktree"]).is_dir())

    def test_force_recheck_is_host_only(self):
        ws = cli.Workspace(self.root)
        args = argparse.Namespace(thread=self.thread.name, force_recheck=True)
        for name in (worktree.MANIFEST_ENV, worktree.DISPATCH_ENV):
            with self.subTest(name=name), patch.dict(os.environ, {name: "set"}), \
                    patch.object(merge, "_load_target_dispatch") as load:
                with self.assertRaisesRegex(SystemExit, "只有主持方可用 merge --force-recheck"):
                    cli.cmd_merge(ws, args)
                load.assert_not_called()

    def test_historical_dispatch_recheck_appears_in_status_and_completion_summary(self):
        ws = cli.Workspace(self.root)
        first = self.make_committed_dispatch()
        merge.merge_dispatch(ws, self.thread, keep=True, run_check=lambda root: {"exit_code": 0})
        self.make_committed_dispatch(dispatch_id="1234abcd", allowed=["other.py"], edit_file="other.py")

        def completion():
            return next(item for item in completions.snapshot(self.root)[0] if item["dispatch_id"] == first["dispatch_id"])

        def recheck(root):
            progress = self.read_meta(first)["merge_record"]["check_in_progress"]
            with patch("sys.stdout", new_callable=io.StringIO) as stdout:
                cli.cmd_status(ws, argparse.Namespace(thread=self.thread.name, wait=None, json=True))
            self.assertEqual(json.loads(stdout.getvalue())["integration_checks_in_progress"], {
                first["dispatch_id"]: progress,
            })
            self.assertIn("整合驗證進行中", completions.describe(completion()))
            return {"exit_code": 0}

        result = merge.merge_dispatch(ws, self.thread, dispatch_id=first["dispatch_id"],
                                      keep=True, force_recheck=True, run_check=recheck)
        self.assertTrue(result["check_passed"])
        self.assertNotIn("check_in_progress", completion()["merge_record"])
