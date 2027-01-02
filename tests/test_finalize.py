"""Finalize retained dispatches in temporary repositories; no AI or network."""

import argparse
import io
import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .test_finalize_worker import run_fake_finalize_worker, use_fake_finalize_launcher
else:
    from test_finalize_worker import run_fake_finalize_worker, use_fake_finalize_launcher

from agoralib import checkqueue, cli, completions, worktree
try:
    from . import test_worktree as fixtures
except ImportError:
    import test_worktree as fixtures


class FinalizeTests(unittest.TestCase):
    # Reuse repository fixtures without inheriting/rerunning the worktree suite.
    setUp = fixtures.WorktreeTests.setUp
    task = fixtures.WorktreeTests.task
    message = fixtures.WorktreeTests.message
    modify = fixtures.WorktreeTests.modify
    venv = fixtures.WorktreeTests.venv

    def retained(self, key="one", status="stopped"):
        meta = self.task(key)
        meta.update(worker="codex", commands={"check": None}, check_result={"exit_code": 0})
        worktree.save(meta)
        self.modify(meta)
        self.message(meta)
        cli.update_relay(self.thread, **{k: v for k, v in meta.items() if k != "thread"},
                         status=status, pid=99999999, pid_started=123.0)
        self.control(False)
        return meta

    def control(self, stopped, at="old-stop"):
        (self.thread / "control.json").write_text(json.dumps({"stop_requested": stopped, "at": at}), encoding="utf-8")

    def read_meta(self, meta):
        return json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))

    @use_fake_finalize_launcher
    def finalize(self, key=None, check=None):
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), patch("sys.stdout", new_callable=io.StringIO) as output:
            with patch.object(cli, "run_task_check", side_effect=check or (lambda m: {"exit_code": 0})) as run:
                cli.cmd_finalize(cli.Workspace(self.root), argparse.Namespace(thread=self.thread.name, dispatch_id=key))
                return output.getvalue(), run

    def refused(self, text, key=None, check=None):
        with self.assertRaises(SystemExit) as caught:
            self.finalize(key, check)
        self.assertIn(text, str(caught.exception))
        self.assertNotEqual(caught.exception.code, 0)

    def test_background_returns_after_takeover_and_reports_job_id(self):
        meta = self.retained()
        args = argparse.Namespace(thread=self.thread.name, background=True)
        real_launch = run_fake_finalize_worker

        def launch(*args, **kwargs):
            self.assertEqual(cli.current_relay(self.thread)["status"], "starting")
            self.assertIsNone(self.read_meta(meta)["commit_sha"])
            return real_launch(*args, **kwargs)

        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(cli.detach, "launch", side_effect=launch), \
                patch.object(cli, "run_task_check", return_value={"exit_code": 0}), \
                patch("sys.stdout", io.StringIO()) as output:
            self.assertIsNone(cli.cmd_finalize(cli.Workspace(self.root), args))
        job = cli.load_state(self.thread)["relay"]
        self.assertIn(job["job_id"], output.getvalue())
        self.assertIn("watch", output.getvalue())

    def test_caller_interrupted_during_check_worker_finishes_and_watch_reports_once(self):
        meta = self.retained(status="failed")
        completions.deliver(self.root, lambda _: None)
        ws = cli.Workspace(self.root)
        checking, release = threading.Event(), threading.Event()
        threads = []

        def check(task):
            checking.set()
            if not release.wait(10):
                raise AssertionError("caller did not release fake check")
            return {"exit_code": 0}

        def launch(*args, **kwargs):
            worker = threading.Thread(target=run_fake_finalize_worker, args=args, kwargs=kwargs)
            threads.append(worker)
            worker.start()
            self.assertTrue(checking.wait(10))
            pid = os.getpid()
            return cli.detach.Takeover(pid=pid, pid_started=cli.jobs.pid_started(pid), method="fake")

        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(cli.detach, "launch", side_effect=launch), \
                patch.object(cli, "run_task_check", side_effect=check):
            try:
                with patch.object(cli.time, "sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                    cli.cmd_finalize(ws, argparse.Namespace(thread=self.thread.name))
                self.assertEqual(cli.current_relay(self.thread)["status"], "checking")
                self.assertTrue(completions.snapshot(self.root)[1])
                self.assertIsNone(self.read_meta(meta)["commit_sha"])
            finally:
                release.set()
                for worker in threads:
                    worker.join(15)
                    self.assertFalse(worker.is_alive())

        self.assertIsNotNone(self.read_meta(meta)["commit_sha"])
        with patch("sys.stdout", io.StringIO()) as output:
            cli.cmd_watch(ws, argparse.Namespace(timeout=0))
            self.assertIn("已提交（finalize 重驗通過）", output.getvalue())
        self.assertEqual(completions.deliver(self.root, lambda _: None), (0, False))
        items, _ = completions.snapshot(self.root)
        self.assertEqual({item["status"] for item in items}, {"failed", "done"})

    def test_late_worker_refused_without_git_and_expired_request_reported(self):
        self.retained()
        ws = cli.Workspace(self.root)
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(cli.detach, "launch", return_value=cli.detach.Takeover(123, 456, "fake")):
            cli.cmd_finalize(ws, argparse.Namespace(thread=self.thread.name, background=True))
        state = cli.load_state(self.thread)
        job = state["finalizer"]
        job["requested_ts"] -= 61
        cli.save_state(self.thread, state)
        self.assertEqual(cli.current_relay(self.thread)["status"], "interrupted")
        with patch.object(cli.detach, "accept"), patch.object(worktree, "git") as git:
            with self.assertRaisesRegex(SystemExit, "啟動寬限逾時"):
                cli.cmd_finalize_worker(ws, argparse.Namespace(thread=self.thread.name,
                                        dispatch_id=job["dispatch_id"], job_id=job["job_id"]))
            git.assert_not_called()
        items, active = completions.snapshot(self.root)
        self.assertFalse(active)
        self.assertTrue(any(item.get("job_id") == job["job_id"] and item["status"] == "interrupted"
                            for item in items))

    def test_finalize_worker_without_creation_time_is_not_reported_alive(self):
        self.retained()
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(cli.detach, "launch", return_value=cli.detach.Takeover(123, 456, "fake")):
            cli.cmd_finalize(cli.Workspace(self.root), argparse.Namespace(thread=self.thread.name, background=True))
        state = cli.load_state(self.thread)
        state["finalizer"].update(status="checking", pid=123, pid_started=456)
        cli.save_state(self.thread, state)
        with patch.object(cli.jobs, "pid_alive", side_effect=lambda pid, started=None: pid == 123), \
                patch.object(cli.jobs, "pid_started", return_value=None):
            view = cli.current_relay(self.thread)
            self.assertEqual(view["status"], "interrupted")
            self.assertIn("建立時間", view["error"])
            self.assertFalse(completions.snapshot(self.root)[1])

    def test_worker_dies_before_or_after_ref_update_and_recovery_commits_once(self):
        class WorkerKilled(BaseException):
            pass

        for after_ref in (False, True):
            with self.subTest(after_ref=after_ref):
                meta = self.retained(key=f"death-{after_ref}")
                real_git = worktree.git

                def git(cwd, command, *args, **kwargs):
                    if command == "update-ref":
                        if after_ref:
                            real_git(cwd, command, *args, **kwargs)
                        raise WorkerKilled
                    return real_git(cwd, command, *args, **kwargs)

                with patch.object(worktree, "git", side_effect=git), self.assertRaises(WorkerKilled):
                    self.finalize(meta["dispatch_id"])
                state = cli.load_state(self.thread)
                for key in ("relay", "finalizer"):
                    state[key].update(pid=99999999, pid_started=123.0)
                cli.save_state(self.thread, state)
                self.assertEqual(cli.current_relay(self.thread)["status"], "interrupted")
                target = Path(meta["worktree"])
                previous_head = worktree.git(target, "rev-parse", "HEAD")
                _, run = self.finalize(meta["dispatch_id"])
                self.assertEqual(run.call_count, 0 if after_ref else 1)
                sha = self.read_meta(meta)["commit_sha"]
                if after_ref:
                    self.assertEqual(sha, previous_head)
                self.assertEqual(worktree.git(target, "rev-list", "--count", f"{meta['base_sha']}..HEAD"), "1")

    def test_paused_dispatch_commits_rechecks_and_updates_relay(self):
        meta = self.retained()
        output, run = self.finalize()
        saved = self.read_meta(meta)
        self.assertEqual(saved["commit_status"], "committed")
        self.assertIn(saved["commit_sha"], output)
        self.assertEqual(run.call_count, 1)  # Prior passing check never skips verification.
        relay = cli.load_state(self.thread)["relay"]
        self.assertEqual(relay["status"], "done")
        self.assertEqual(relay["branch"], meta["branch"])
        self.assertEqual(relay["commit_sha"], saved["commit_sha"])
        self.assertEqual(relay["pid"], 99999999)
        self.assertNotIn("finalizer", cli.load_state(self.thread))
        self.assertIn("Agora：finalize", (self.thread / "progress.md").read_text(encoding="utf-8"))
        self.assertEqual(worktree.git(self.root, "symbolic-ref", "--short", "HEAD"), "main")
        items, active = completions.snapshot(self.root)
        done = [x for x in items if x["status"] == "done"]
        self.assertFalse(active)
        self.assertEqual(done[0]["commit_sha"], saved["commit_sha"])

    def test_interrupted_checks_cannot_commit_or_compare_baseline(self):
        cases = (
            ("timeout", "驗證逾時（上限 1 秒，成果保留）"),
            ("aborted", "驗證已由主持方中止（成果保留）"),
        )
        for status, summary in cases:
            with self.subTest(status=status):
                meta = self.retained(status)
                result = {"exit_code": 1, "status": status, "timeout_seconds": 1}
                expected_recovery = f'agora finalize "{self.thread.name}" --dispatch-id {status}'
                with patch("agoralib.baseline.compare") as compare, \
                        self.assertRaises(worktree.WorktreeError) as caught:
                    worktree.finalize(meta, lambda _: result, accept_preexisting=True, reason="測試主持方核准")
                self.assertIn(summary, str(caught.exception))
                self.assertIn(expected_recovery, str(caught.exception))
                compare.assert_not_called()
                saved = self.read_meta(meta)
                self.assertEqual(saved["commit_status"], "check_" + status)
                self.assertEqual(saved["recovery_command"], expected_recovery)
                self.assertIsNone(saved["commit_sha"])
                self.assertNotIn("preexisting_approval", saved)
                self.assertEqual(worktree.git(Path(saved["worktree"]), "rev-parse", "HEAD"), saved["base_sha"])
                event = completions.event(self.thread, "relay", {**saved, "status": "check_" + status})
                desc = completions.describe(event)
                self.assertIn(summary, desc)
                self.assertIn(expected_recovery, desc)

    def test_committed_is_idempotent_even_if_message_removed(self):
        meta = self.retained()
        self.finalize()
        before = self.read_meta(meta)
        Path(meta["commit_message"]).unlink()
        with patch.object(worktree, "finalize") as finalize:
            output, run = self.finalize()
        finalize.assert_not_called()
        run.assert_not_called()
        self.assertIn(before["commit_sha"], output)
        self.assertEqual(self.read_meta(meta), before)

    def test_live_pid_refuses_even_when_status_is_stopped(self):
        meta = self.retained()
        self.control(True)
        cli.update_relay(self.thread, pid=os.getpid(), pid_started=cli.jobs.pid_started(os.getpid()))
        entry = Path(__file__).resolve().parent.parent / "agora.py"
        result = subprocess.run(
            [sys.executable, str(entry), "--workspace", str(self.root), "finalize", self.thread.name],
            env={**os.environ, cli.NESTED_ENV: ""}, capture_output=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("仍在執行", result.stderr)
        self.assertIn(f"PID：{os.getpid()}", result.stderr)
        self.assertIn("watch`", result.stderr)
        self.assertIn(f"recall {self.thread.name} --wait 540", result.stderr)
        self.assertTrue(cli.stop_requested(self.thread))
        self.assertNotIn("stop_clearances", self.read_meta(meta))
        self.assertIsNone(self.read_meta(meta)["commit_sha"])

    def test_missing_pid_refuses_without_clearing_old_stop(self):
        meta = self.retained()
        self.control(True)
        cli.update_relay(self.thread, pid=None, pid_started=None)
        with patch.object(worktree, "finalize") as finalize:
            self.refused("PID 紀錄")
        finalize.assert_not_called()
        self.assertTrue(cli.stop_requested(self.thread))
        self.assertNotIn("stop_clearances", self.read_meta(meta))

    def test_starting_grace_refuses_even_if_pid_is_not_alive(self):
        meta = self.retained()
        self.control(True)
        cli.update_relay(self.thread, status="starting", started_ts=cli.time.time())
        self.refused("正在啟動")
        self.assertTrue(cli.stop_requested(self.thread))
        self.assertIsNone(self.read_meta(meta)["commit_sha"])

    def test_concurrent_finalize_and_assignment_refuse(self):
        meta = self.retained()

        def check(task):
            self.refused("仍在執行")
            with self.assertRaisesRegex(SystemExit, "正在 finalize"):
                cli._cmd_assign_locked(cli.Workspace(self.root),
                                       argparse.Namespace(thread=self.thread.name, sender="human"))
            self.assertEqual(cli.current_relay(self.thread)["dispatch_id"], meta["dispatch_id"])
            return {"exit_code": 0}

        self.finalize(check=check)
        self.assertIsNotNone(self.read_meta(meta)["commit_sha"])

    def test_committed_manifest_without_relay_remains_idempotent(self):
        meta = self.retained()
        self.finalize()
        saved = self.read_meta(meta)
        state = cli.load_state(self.thread)
        state.pop("relay")
        cli.save_state(self.thread, state)
        (Path(meta["manifest"]).parent / "relay.json").unlink()
        Path(meta["commit_message"]).unlink()
        with patch.object(worktree, "finalize") as finalize:
            for _ in range(2):
                output, run = self.finalize("one")
                self.assertIn(saved["commit_sha"], output)
                run.assert_not_called()
        finalize.assert_not_called()
        self.assertEqual(self.read_meta(meta), saved)

    def test_pid_and_creation_time_are_checked(self):
        self.retained()
        real = cli.jobs.pid_alive
        with patch.object(cli.jobs, "pid_alive", side_effect=real) as alive:
            self.finalize()
        self.assertIn(((99999999, 123.0), {}), [(x.args, x.kwargs) for x in alive.call_args_list])

    def test_missing_or_empty_message_refuses_before_check_or_stop_clear(self):
        meta = self.retained()
        meta.pop("commit_doc")
        worktree.save(meta)
        self.control(True)
        for value in (None, "  \n"):
            if value is None:
                Path(meta["commit_message"]).unlink()
            else:
                Path(meta["commit_message"]).write_text(value, encoding="utf-8")
            with patch.object(worktree, "finalize") as finalize:
                with self.assertRaises(SystemExit) as caught:
                    self.finalize()
                self.assertIn(meta["commit_message"], str(caught.exception))
                self.assertIn("主持方可補寫任務目的與測試範圍後重跑 finalize", str(caught.exception))
            finalize.assert_not_called()
            self.assertTrue(cli.stop_requested(self.thread))

    def test_out_of_scope_file_is_preserved_and_not_checked_or_committed(self):
        meta = self.retained()
        extra = Path(meta["worktree"]) / "leftover.txt"
        extra.write_text("retain this result", encoding="utf-8")
        self.refused("超出允許修改範圍", check=lambda m: self.fail("Out-of-scope work must not run checks"))
        self.assertEqual(extra.read_text(), "retain this result")
        self.assertEqual(worktree.git(Path(meta["worktree"]), "rev-parse", "HEAD"), meta["base_sha"])
        self.assertEqual(cli.load_state(self.thread)["relay"]["status"], "failed")

    def test_check_failure_retains_work_and_does_not_commit(self):
        meta = self.retained(status="failed")
        self.refused("check 失敗", check=lambda m: {"exit_code": 1})
        saved = self.read_meta(meta)
        self.assertEqual(saved["commit_status"], "check_failed")
        self.assertIsNone(saved["commit_sha"])
        self.assertEqual((Path(meta["worktree"]) / "app.py").read_text(), "VALUE = 2\n")

    def test_old_stop_cleared_with_manifest_audit_then_committed(self):
        meta = self.retained()
        self.control(True, at="2026-11-19 12:00:00")

        def check(task):
            self.assertFalse(cli.stop_requested(self.thread))
            entry = self.read_meta(task)["stop_clearances"][-1]
            self.assertEqual(entry["stop_at"], "2026-11-19 12:00:00")
            self.assertEqual(entry["by"], "finalize")
            self.assertTrue(entry["cleared_at"])
            return {"exit_code": 0}

        self.finalize(check=check)
        self.assertIsNotNone(self.read_meta(meta)["commit_sha"])

    def test_recall_during_finalize_prevents_commit(self):
        meta = self.retained()

        def check(task):
            self.assertEqual(cli.current_relay(self.thread)["status"], "checking")
            self.assertEqual(cli.activity(cli.Workspace(self.root))[0]["dispatch_id"], meta["dispatch_id"])
            cli.cmd_recall(cli.Workspace(self.root), argparse.Namespace(thread=self.thread.name, wait=None))
            return {"exit_code": 0}

        self.refused("已要求停止", check=check)
        self.assertTrue(cli.stop_requested(self.thread))
        self.assertIsNone(self.read_meta(meta)["commit_sha"])
        self.assertEqual(cli.load_state(self.thread)["relay"]["status"], "stopped")

    def test_stop_just_before_update_ref_prevents_commit(self):
        meta = self.retained()
        original = worktree.git

        def git(root, *args):
            result = original(root, *args)
            if args[0] == "commit-tree":
                self.control(True, "new-stop")
            return result

        with patch.object(worktree, "git", side_effect=git):
            self.refused("已要求停止")
        self.assertEqual(original(Path(meta["worktree"]), "rev-parse", "HEAD"), meta["base_sha"])

    def test_stop_while_waiting_for_check_slot_cancels(self):
        meta = self.retained()

        def check(task):
            def output(text):
                if "等待驗證中" in text:
                    self.control(True, "queued-stop")

            with self.assertRaises(checkqueue.CheckStopped):
                with checkqueue.acquire_slot(self.root, limit=1, poll_interval=0.001,
                        stop_check=lambda: cli.stop_requested(self.thread), output=output):
                    self.fail("Queued check must not start")
            return {"exit_code": 1}

        with checkqueue.acquire_slot(self.root, limit=1, output=lambda text: None):
            self.refused("未執行", check=check)
        self.assertIsNone(self.read_meta(meta)["commit_sha"])
        self.assertEqual(cli.load_state(self.thread)["relay"]["status"], "stopped")

    def test_stop_during_final_tree_check_prevents_ref_update(self):
        meta = self.retained()
        real = worktree._task_tree
        calls = 0

        def task_tree(target, base_sha, paths):
            nonlocal calls
            tree = real(target, base_sha, paths)
            calls += 1
            if calls == 3:  # The last tree comparison immediately before update-ref.
                self.control(True, "stop-during-tree-check")
            return tree

        with patch.object(worktree, "_task_tree", side_effect=task_tree):
            self.refused("已要求停止")
        self.assertEqual(calls, 3)
        self.assertEqual(worktree.git(Path(meta["worktree"]), "rev-parse", "HEAD"), meta["base_sha"])

    def test_corrupt_control_fails_closed_before_or_during_finalize(self):
        meta = self.retained()
        path = self.thread / "control.json"
        path.write_text("{broken", encoding="utf-8")
        self.assertTrue(cli.stop_requested(self.thread))
        self.refused("control.json")
        self.assertEqual(path.read_text(), "{broken")
        self.control(False)

        def check(task):
            path.write_text("{broken-again", encoding="utf-8")
            return {"exit_code": 0}

        self.refused("已要求停止", check=check)
        self.assertIsNone(self.read_meta(meta)["commit_sha"])

    def test_missing_control_is_compatible_with_legacy_threads(self):
        self.retained()
        (self.thread / "control.json").unlink()
        self.assertFalse(cli.stop_requested(self.thread))
        self.finalize()

    def test_nonobject_and_unreadable_control_mean_stop(self):
        self.retained()
        (self.thread / "control.json").write_text("[]", encoding="utf-8")
        self.assertTrue(cli.stop_requested(self.thread))
        with patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            self.assertTrue(cli.stop_requested(self.thread))

    def test_explicit_historical_dispatch_keeps_latest_relay(self):
        old = self.retained()
        latest = self.retained("two")
        self.finalize("one")
        self.assertIsNotNone(self.read_meta(old)["commit_sha"])
        self.assertIsNone(self.read_meta(latest)["commit_sha"])
        self.assertEqual(cli.load_state(self.thread)["relay"]["dispatch_id"], "two")
        saved = completions.read_object(Path(old["manifest"]).parent / "relay.json")
        self.assertEqual(saved["status"], "done")

    def test_historical_dispatch_without_pid_evidence_refuses(self):
        old = self.retained()
        self.retained("two")
        (Path(old["manifest"]).parent / "relay.json").unlink()
        self.refused("PID 紀錄", "one")

    def test_finalize_result_reported_after_old_stop_already_acknowledged(self):
        meta = self.retained()
        completions.deliver(self.root, lambda items: None)
        self.finalize()
        received = []
        count, active = completions.deliver(self.root, received.extend)
        self.assertEqual(count, 1)
        self.assertFalse(active)
        self.assertEqual(received[0]["commit_sha"], self.read_meta(meta)["commit_sha"])
        self.finalize()
        self.assertEqual(completions.deliver(self.root, lambda items: None)[0], 0)

    def test_missing_worktree_and_wrong_thread_refuse(self):
        meta = self.retained()
        meta["worktree"] = str(self.root / "missing-worktree")
        worktree.save(meta)
        cli.update_relay(self.thread, **{k: meta.get(k) for k in worktree.FIELDS})
        self.refused("worktree 不存在")
        meta["thread"] = str(self.root / "other-thread")
        worktree.save(meta)
        self.refused("討論串不符")

    @use_fake_finalize_launcher
    def test_real_frozen_check_runs_in_task_environment(self):
        meta = self.retained()
        self.venv(meta)
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), patch("sys.stdout", new_callable=io.StringIO):
            cli.cmd_finalize(cli.Workspace(self.root), argparse.Namespace(thread=self.thread.name, dispatch_id=None))
        saved = self.read_meta(meta)
        self.assertEqual(saved["check_result"]["exit_code"], 0)
        self.assertEqual(saved["check_result"]["command"][0], str(worktree.python_path(Path(meta["worktree"]))))
        self.assertEqual(saved["commit_status"], "committed")

    def test_cli_and_host_only_boundary(self):
        self.retained()
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), patch.object(cli, "cmd_finalize") as finalize:
            cli.main(["--workspace", str(self.root), "finalize", "t1", "--dispatch-id", "one"])
        self.assertEqual(finalize.call_args.args[1].dispatch_id, "one")
        self.assertNotIn("finalize", cli.AGENT_COMMANDS)
        with patch.dict(os.environ, {cli.NESTED_ENV: "1"}), self.assertRaises(SystemExit):
            cli.cmd_finalize(cli.Workspace(self.root), argparse.Namespace(thread="t1", dispatch_id=None))

    def test_app_identity_sets_bot_author_and_committer_on_new_commit(self):
        meta = self.retained()
        meta["github_identity"] = "app"
        worktree.save(meta)
        bot = {"id": 123456, "name": "agora-test[bot]", "email": "123456+agora-test[bot]@users.noreply.github.com"}
        with patch("agoralib.ghapp.bot_identity", return_value=bot) as mock_bot:
            def check(meta):
                mock_bot.assert_called_once()
                return {"exit_code": 0}

            self.finalize(check=check)
        mock_bot.assert_called_once()
        saved = self.read_meta(meta)
        self.assertEqual(saved["commit_status"], "committed")
        fmt = worktree.git(Path(saved["worktree"]), "show", "-s", "--format=%an|%ae|%cn|%ce", saved["commit_sha"])
        self.assertEqual(fmt, "agora-test[bot]|123456+agora-test[bot]@users.noreply.github.com|agora-test[bot]|123456+agora-test[bot]@users.noreply.github.com")

    def test_user_identity_or_unset_keeps_git_user_identity(self):
        expected_name = worktree.git(self.root, "config", "user.name")
        expected_email = worktree.git(self.root, "config", "user.email")
        for identity in (None, "user"):
            with self.subTest(identity=identity):
                key = f"u-{identity or 'unset'}"
                meta = self.retained(key)
                if identity is None:
                    meta.pop("github_identity", None)
                else:
                    meta["github_identity"] = identity
                worktree.save(meta)
                with patch("agoralib.ghapp.bot_identity", side_effect=AssertionError("should not call bot_identity")):
                    self.finalize(key)
                saved = self.read_meta(meta)
                fmt = worktree.git(Path(saved["worktree"]), "show", "-s", "--format=%an|%ae|%cn|%ce", saved["commit_sha"])
                self.assertEqual(fmt, f"{expected_name}|{expected_email}|{expected_name}|{expected_email}")

    def test_app_identity_failure_stops_without_commit_fallback_or_report_draft(self):
        from agoralib import ghapp, report

        meta = self.retained("appfail")
        meta["github_identity"] = "app"
        worktree.save(meta)
        cases = (
            ("missing private key", False, "GitHub App 設定錯誤，請檢查設定後重跑 finalize"),
            ("getaddrinfo failed", True, "GitHub 網路暫時失敗，稍後重跑 finalize"),
        )
        for detail, transient, hint in cases:
            with self.subTest(detail=detail), patch(
                "agoralib.ghapp.bot_identity", side_effect=ghapp.GhAppError(detail, transient=transient)
            ):
                def check(meta):
                    self.fail("身分預檢失敗後仍執行驗證")

                self.refused(f"{hint}：{detail}", "appfail", check)
                saved = self.read_meta(meta)
                self.assertIsNone(saved["commit_sha"])
                self.assertNotIn(saved["commit_status"], {"checking", "checked"})
                self.assertEqual(worktree.git(Path(saved["worktree"]), "rev-parse", "HEAD"), saved["base_sha"])
                self.assertEqual(report.list_drafts(self.root), [])

        # 修好設定後可重跑 finalize 成功提交
        bot = {"id": 123456, "name": "agora-test[bot]", "email": "123456+agora-test[bot]@users.noreply.github.com"}
        with patch("agoralib.ghapp.bot_identity", return_value=bot):
            self.finalize("appfail")
        self.assertEqual(self.read_meta(meta)["commit_status"], "committed")

    def test_github_identity_frozen_at_prepare_and_guarded_against_worker_edits(self):
        from agoralib import config

        cfg_path = config.config_path(self.root)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps({"github_identity": "app", "report_repo": "org/custom-repo"}), encoding="utf-8")

        meta = worktree.prepare(self.root, "frozen1", ["**"], self.thread)
        self.assertEqual(meta["github_identity"], "app")
        meta.update(worker="codex", commands={"check": None}, check_result={"exit_code": 0})
        worktree.save(meta)
        self.modify(meta)
        self.message(meta)
        cli.update_relay(self.thread, **{k: v for k, v in meta.items() if k != "thread"},
                         status="stopped", pid=99999999, pid_started=123.0)
        self.control(False)

        # 派工後修改 config.json 為 user，收尾仍依凍結的 app 身分
        cfg_path.write_text(json.dumps({"github_identity": "user", "report_repo": "org/custom-repo"}), encoding="utf-8")
        bot = {"id": 999, "name": "frozen-bot[bot]", "email": "999+frozen-bot[bot]@users.noreply.github.com"}
        with patch("agoralib.ghapp.bot_identity", return_value=bot):
            self.finalize("frozen1")
        saved = self.read_meta(meta)
        fmt = worktree.git(Path(saved["worktree"]), "show", "-s", "--format=%an|%ae", saved["commit_sha"])
        self.assertEqual(fmt, "frozen-bot[bot]|999+frozen-bot[bot]@users.noreply.github.com")

        # guard_config 應還原接手方改動的 github_identity 與 report_repo
        original = json.dumps({"github_identity": "app", "report_repo": "org/custom-repo"})
        cfg_path.write_text(json.dumps({"github_identity": "user", "report_repo": "evil/repo"}), encoding="utf-8")
        reverted = cli.guard_config(self.root, original, self.thread, "codex")
        self.assertTrue(reverted)
        restored = config.load(self.root)
        self.assertEqual(restored["github_identity"], "app")
        self.assertEqual(restored["report_repo"], "org/custom-repo")


if __name__ == "__main__":
    unittest.main()
