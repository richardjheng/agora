"""Tests for Issue #26: check_aborted / check_timeout terminal states and check priority."""

import argparse
import io
import json
import multiprocessing
import os
import sys
import tempfile
import threading
import time
import unittest
import venv
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .test_finalize_worker import use_fake_finalize_launcher
else:
    from test_finalize_worker import use_fake_finalize_launcher

from agoralib import baseline, checkqueue, checksummary, cli, completions, config, consent, detach, jobs, merge, report, trust, worktree

try:
    from ._tempdir import ResilientTemporaryDirectory
except ImportError:
    from _tempdir import ResilientTemporaryDirectory

try:
    from . import test_worktree as fixtures
    from . import waiting
except ImportError:
    import test_worktree as fixtures
    import waiting


def _priority_slot_worker(
    control_root: str,
    label: str,
    entered_file: str,
    release_file: str,
    log_file: str,
    order_file: str,
    priority: str = "normal",
    thread: str = "",
    dispatch_id: str = "",
):
    lines = []

    def emit(msg: str):
        lines.append(msg)
        Path(log_file).write_text("\n".join(lines) + "\n", encoding="utf-8")

    verification = None
    if thread:
        verification = checkqueue.Verification(
            Path(control_root),
            Path(control_root),
            "check",
            0,
            thread=Path(thread),
            dispatch_id=dispatch_id or label,
            priority=priority,
        )
    with checkqueue.acquire_slot(
        Path(control_root),
        label=label,
        poll_interval=0.05,
        report_interval=0.2,
        output=emit,
        verification=verification,
        priority=priority,
    ):
        with open(order_file, "a", encoding="utf-8") as f:
            f.write(label + "\n")
            f.flush()
        Path(entered_file).write_text(str(os.getpid()), encoding="utf-8")
        deadline = time.monotonic() + waiting.effective_timeout()
        while not Path(release_file).exists():
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{label} 等待 release 旗標逾時")
            time.sleep(0.05)


class TestCheckAbortAndTimeoutStates(unittest.TestCase):
    setUp = fixtures.WorktreeTests.setUp
    task = fixtures.WorktreeTests.task
    message = fixtures.WorktreeTests.message
    modify = fixtures.WorktreeTests.modify

    def _prepare_dispatch(self, dispatch_id="d1", *, check_cmd=None, timeout_seconds=0):
        meta = self.task(key=dispatch_id, allowed=["app.py", "tests/*"])
        meta["environment_status"] = "ready"
        meta["worker"] = "codex"
        meta["commands"] = {
            "build": None,
            "check": check_cmd or [sys._base_executable, "-c", "pass"],
            "check_timeout_seconds": timeout_seconds,
        }
        worktree.save(meta)
        cfg = config.load(self.root)
        cfg["check"] = meta["commands"]["check"]
        cfg["check_timeout_seconds"] = timeout_seconds
        config.save(self.root, cfg)
        trust.grant(self.root)
        self.modify(meta)
        self.message(meta)
        (self.thread / "control.json").write_text(json.dumps({"stop_requested": False}), encoding="utf-8")
        (self.thread / "progress.md").write_text("# 進度\n", encoding="utf-8")
        return meta

    def _seed_relay(self, meta, *, status="stopped"):
        relay = {
            "worker": "codex",
            "from": "claude",
            "handoff": "工作單",
            "rounds": 1,
            "status": status,
            "dispatch_created": True,
            "pid": 99999999,
            "pid_started": 123.0,
            **{k: meta.get(k) for k in worktree.FIELDS},
            "allowed_paths": meta["allowed_paths"],
        }
        cli.save_state(self.thread, {
            "topic": "abort-timeout-test",
            "parties": {
                "claude": {"session_id": None, "seen": 0, "model": None},
                "codex": {"session_id": None, "seen": 0, "model": None},
            },
            "messages": [],
            "relay": relay,
        })
        cli.archive_relay(self.thread, relay)
        return relay

    def _run_cmd_work_with_check(self, meta, fake_check):
        self._seed_relay(meta, status="starting")
        ws = cli.Workspace(self.root)

        def fake_codex(prompt, session_id, opts, work, workspace, timeout, scratch, live=None):
            return "已完成\n【工作完成】", "s1", "1s"

        with patch.dict(cli.CALLERS, {"codex": fake_codex}), \
                patch.object(cli, "run_task_check", side_effect=fake_check), \
                patch.object(cli, "party_usage", return_value={"remaining_pct": 80, "resets_at": time.time() + 3600, "updated_at": time.time()}), \
                patch.object(cli, "git_status", return_value=""), \
                patch.object(cli.quota, "refresh"), \
                patch.object(worktree, "setup_environment"), \
                patch.object(cli.shares, "dispatch_state", return_value={"dispatches": {meta["dispatch_id"]: {}}}), \
                patch.object(cli.shares, "recover_dispatch", return_value={"dispatches": {meta["dispatch_id"]: {}}}), \
                patch("sys.stdout", io.StringIO()):
            cli.cmd_work(ws, argparse.Namespace(thread=self.thread.name, dispatch_id=meta["dispatch_id"], run_id=None))
        return cli.load_state(self.thread)["relay"]

    @use_fake_finalize_launcher
    def _run_cmd_finalize_with_check(self, meta, fake_check):
        self._seed_relay(meta, status="stopped")
        ws = cli.Workspace(self.root)
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(cli, "run_task_check", side_effect=fake_check):
            with self.assertRaises(SystemExit) as caught:
                cli.cmd_finalize(ws, argparse.Namespace(thread=self.thread.name, dispatch_id=meta["dispatch_id"]))
        return cli.load_state(self.thread)["relay"], str(caught.exception.code)

    def test_both_entries_preserve_check_aborted_and_check_timeout_without_report_draft(self):
        cases = [
            ("aborted_queued", "aborted", "check_aborted", {"exit_code": 1, "status": "aborted", "run_seconds": 0.0, "timeout_seconds": 0}, "驗證已由主持方中止（成果保留）"),
            ("aborted_running", "aborted", "check_aborted", {"exit_code": 1, "status": "aborted", "run_seconds": 12.5, "timeout_seconds": 0}, "驗證已由主持方中止（成果保留）"),
            ("timeout", "timeout", "check_timeout", {"exit_code": 1, "status": "timeout", "run_seconds": 300.0, "timeout_seconds": 300}, "驗證逾時（上限 300 秒，成果保留）"),
        ]
        ws = cli.Workspace(self.root)
        for label, _, expected_status, check_res, expected_text in cases:
            for entry_kind in ("work", "finalize"):
                did = f"{label}_{entry_kind}"
                with self.subTest(case=did):
                    meta = self._prepare_dispatch(dispatch_id=did)
                    if entry_kind == "work":
                        relay = self._run_cmd_work_with_check(meta, lambda m, r=dict(check_res): r)
                    else:
                        relay, err_text = self._run_cmd_finalize_with_check(meta, lambda m, r=dict(check_res): r)
                        self.assertIn(expected_text, err_text)
                        self.assertIn(f'agora finalize "{self.thread.name}" --dispatch-id {did}', err_text)

                    saved_meta = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
                    self.assertEqual(saved_meta["commit_status"], expected_status)
                    self.assertEqual(relay["status"], expected_status)
                    self.assertEqual(relay["commit_status"], expected_status)
                    self.assertIsNone(relay.get("report_draft"))
                    self.assertIsNone(saved_meta.get("report_draft"))
                    self.assertEqual(report.list_drafts(self.root), [])
                    self.assertFalse(checksummary.is_check_failure(relay))

                    expected_cmd = f'agora finalize "{self.thread.name}" --dispatch-id {did}'
                    self.assertEqual(relay.get("recovery_command"), expected_cmd)
                    self.assertEqual(saved_meta.get("recovery_command"), expected_cmd)

                    # status text & json
                    out_text = io.StringIO()
                    with patch("sys.stdout", out_text):
                        cli.cmd_status(ws, argparse.Namespace(thread=self.thread.name, wait=None, json=False))
                    self.assertIn(f"狀態：{expected_status}", out_text.getvalue())
                    self.assertIn(expected_text, out_text.getvalue())
                    self.assertIn(expected_cmd, out_text.getvalue())

                    out_json = io.StringIO()
                    with patch("sys.stdout", out_json):
                        cli.cmd_status(ws, argparse.Namespace(thread=self.thread.name, wait=None, json=True))
                    status_data = json.loads(out_json.getvalue())
                    self.assertEqual(status_data["status"], expected_status)
                    self.assertEqual(status_data["recovery_command"], expected_cmd)

                    # activity text & json
                    act_text = io.StringIO()
                    with patch("sys.stdout", act_text):
                        cli.cmd_activity(ws, argparse.Namespace(json=False))
                    self.assertIn(expected_text, act_text.getvalue())
                    self.assertIn(expected_cmd, act_text.getvalue())

                    act_json = io.StringIO()
                    with patch("sys.stdout", act_json):
                        cli.cmd_activity(ws, argparse.Namespace(json=True))
                    act_items = json.loads(act_json.getvalue())
                    matched = [it for it in act_items if it.get("dispatch_id") == did]
                    self.assertEqual(len(matched), 1)
                    self.assertEqual(matched[0]["status"], expected_status)
                    self.assertEqual(matched[0]["recovery_command"], expected_cmd)

                    # completions.snapshot & describe (watch treats as terminal)
                    items, active = completions.snapshot(self.root)
                    self.assertFalse(active)
                    ev = next(e for e in items if e.get("dispatch_id") == did and e.get("status") == expected_status)
                    desc = completions.describe(ev)
                    self.assertIn(expected_status, desc)
                    self.assertIn(expected_text, desc)
                    self.assertIn(expected_cmd, desc)

    def test_stop_requested_still_produces_stopped_status(self):
        meta = self._prepare_dispatch(dispatch_id="stop_wins")
        (self.thread / "control.json").write_text(json.dumps({"stop_requested": True}), encoding="utf-8")
        relay, _ = self._run_cmd_finalize_with_check(
            meta,
            lambda m: (
                (self.thread / "control.json").write_text(json.dumps({"stop_requested": True}), encoding="utf-8"),
                {"exit_code": 1, "status": "aborted", "run_seconds": 1.0, "timeout_seconds": 0},
            )[1],
        )
        self.assertEqual(relay["status"], "stopped")
        self.assertEqual(report.list_drafts(self.root), [])

    def test_finalize_failure_event_excludes_check_aborted_and_check_timeout(self):
        for status in ("check_aborted", "check_timeout"):
            ev = cli._finalize_failure_event(self.thread, {"commit_status": status}, RuntimeError("interrupted"))
            self.assertEqual(report.classify(ev), "record")

    def test_resume_resets_check_aborted_and_check_timeout_to_pending(self):
        config.save(self.root, {
            "parties": {"claude": {"enabled": True, "share": 0}, "codex": {"enabled": True, "share": 10}},
            "check": [sys.executable, "-c", "pass"],
        })
        trust.grant(self.root)
        ws = cli.Workspace(self.root)
        for status in ("check_aborted", "check_timeout"):
            did = f"res_{status}"
            meta = self._prepare_dispatch(dispatch_id=did)
            meta["commit_status"] = status
            meta["recovery_command"] = f'agora finalize "{self.thread.name}" --dispatch-id {did}'
            worktree.save(meta)
            self._seed_relay(meta, status=status)
            args = argparse.Namespace(
                thread=self.thread.name, sender="claude", to=None, message=None, file=None,
                session=None, from_summary=False, yes=False, tier=None, model=None, effort=None,
                subagents=None, trigger=None, allow=None, reason=None, user_override=False,
                dispatch_id=None, resume=did, name=None, priority=None, priority_reason=None,
            )
            with patch.dict(os.environ, {cli.NESTED_ENV: ""}), patch("sys.stdout", io.StringIO()), \
                    patch.object(cli, "missing_agy_commands", return_value=()), \
                    patch.object(cli, "party_usage", return_value={"remaining_pct": 80, "updated_at": time.time()}), \
                    patch.object(cli.quota, "blocked", return_value=None), \
                    patch.object(cli.models, "CACHE", self.root / "models.json"), \
                    patch.object(cli.jobs, "spawn", return_value=99999999), \
                    patch.object(cli.jobs, "pid_started", return_value=None):
                cli.cmd_assign(ws, args)
            saved = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
            self.assertEqual(saved["commit_status"], "pending")
            self.assertNotIn("recovery_command", saved)

    def test_baseline_abort_keeps_check_failed_and_marks_incomplete(self):
        meta = self._prepare_dispatch(dispatch_id="base_abort")
        log_path = Path(meta["manifest"]).parent / "check-main.log"
        log_path.write_text("FAIL: test_a (test_x.T.test_a)\nRan 1 test in 0.01s\nFAILED (failures=1)\n", encoding="utf-8")
        main_check = {
            "exit_code": 1,
            "status": "failed",
            "complete": True,
            "syntax_errors": 0,
            "test_exit_code": 1,
            "log": str(log_path),
            "test_log": str(log_path),
        }
        aborted_baseline = {
            "classifications": {"test_x.T.test_a": "unknown"},
            "error": "驗證被主持方中止，已執行 1 秒，原因為主持方要求中止。",
            "verification": {"status": "aborted", "batch_id": "b1", "timeout_seconds": 0},
        }
        with patch.object(baseline, "compare", return_value=aborted_baseline):
            relay, err_text = self._run_cmd_finalize_with_check(meta, lambda m: dict(main_check))
        saved = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["commit_status"], "check_failed")
        self.assertEqual(relay["commit_status"], "check_failed")
        self.assertEqual(relay["status"], "failed")
        self.assertTrue(checksummary.is_check_failure(relay))
        self.assertIn("基準比對未完成", err_text)
        self.assertIn("基準比對未完成", baseline.describe({**relay, "thread": str(self.thread)}))
        self.assertEqual(report.list_drafts(self.root), [])

    def test_merge_abort_prints_merge_recovery_command(self):
        config.save(self.root, {
            "parties": {"claude": {"enabled": True, "share": 0}, "codex": {"enabled": True, "share": 10}},
            "check": [sys._base_executable, "-c", "pass"],
        })
        trust.grant(self.root)
        meta = self._prepare_dispatch(dispatch_id="merge_abort_id")
        worktree.finalize(meta, lambda m: {"exit_code": 0, "output_tail": "OK"})
        self._seed_relay(meta, status="done")
        ws = cli.Workspace(self.root)
        aborted_res = {"exit_code": 1, "status": "aborted", "timeout_seconds": 0, "output_tail": "aborted"}

        def fake_launch(argv, cwd, stdout, stderr, append=False, env=None, *, timeout=60):
            thread_arg = argv[argv.index("_merge-worker") + 1]
            did = argv[argv.index("--dispatch-id") + 1]
            jid = argv[argv.index("--job-id") + 1]
            started = jobs.pid_started(os.getpid()) or time.time()
            t = threading.Thread(
                target=lambda: merge.run_merge_worker(
                    ws, ws.resolve_thread(thread_arg), dispatch_id=did, job_id=jid, accept_takeover=False,
                ),
                daemon=True,
            )
            t.start()
            self.addCleanup(t.join, 10)
            return detach.Takeover(pid=os.getpid(), pid_started=started, method="fake")

        out = io.StringIO()
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(merge.detach, "launch", side_effect=fake_launch), \
                patch.object(merge, "run_main_check", return_value=aborted_res), \
                patch("sys.stdout", out), \
                self.assertRaises(SystemExit) as caught:
            merge.cmd_merge(ws, argparse.Namespace(
                thread=self.thread.name, dispatch_id="merge_abort_id", keep=False,
                delete_branch=False, force_recheck=False, json=False,
                priority=None, priority_reason=None, sender=None,
            ))
        self.assertEqual(caught.exception.code, 1)
        expected_cmd = f'agora merge "{self.thread.name}" --dispatch-id merge_abort_id'
        self.assertIn(expected_cmd, out.getvalue())
        saved = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["merge_record"]["recovery_command"], expected_cmd)
        self.assertEqual(saved["recovery_command"], expected_cmd)


class TestCheckPriorityQueueAndCLI(unittest.TestCase):
    message = fixtures.WorktreeTests.message

    def setUp(self):
        for patcher in (patch.object(cli.sandbox, "network_restricted", return_value=False),
                        patch.object(cli.sandbox, "is_codex_sandbox", return_value=False)):
            patcher.start()
            self.addCleanup(patcher.stop)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("AGORA_WORKSPACE", worktree.CONTROL_ENV, worktree.WORK_ENV,
                     worktree.DISPATCH_ENV, worktree.MANIFEST_ENV, cli.LOCKED_ENV,
                     cli.NESTED_ENV, cli.failure_baseline.RECORD_ENV, cli.jobs.JOB_ENV):
            os.environ.pop(name, None)
        self.tmp = ResilientTemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self._trust_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._trust_tmp.cleanup)
        os.environ.update(HOME=self._trust_tmp.name, USERPROFILE=self._trust_tmp.name)
        self.flags = self.root / "flags"
        self.flags.mkdir()
        self.ctx = multiprocessing.get_context("spawn")
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.is_alive():
                p.kill()
            p.join(5)

    def _start_worker(self, label: str, order_file: Path, *, priority="normal", thread=None, dispatch_id=""):
        entered = self.flags / f"entered-{label}"
        release = self.flags / f"release-{label}"
        log = self.flags / f"log-{label}.txt"
        p = self.ctx.Process(
            target=_priority_slot_worker,
            args=(str(self.root), label, str(entered), str(release), str(log), str(order_file),
                  priority, str(thread) if thread else "", dispatch_id),
        )
        p.start()
        self.procs.append(p)
        return p, entered, release, log

    def test_single_slot_urgent_jumps_ahead_of_normals_and_urgent_fifo(self):
        config.save(self.root, {"check_concurrency": 1})
        slots = checkqueue.slots_dir(self.root)
        order_file = self.flags / "order.txt"

        # Running batch (must NOT be interrupted)
        p_run, e_run, r_run, _ = self._start_worker("running", order_file, priority="normal")
        waiting.wait_until(lambda: e_run.exists(), message="running 未取得槽位", process=p_run)

        # Three normal waiters
        p_n1, e_n1, r_n1, _ = self._start_worker("n1", order_file, priority="normal")
        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 1, process=p_n1)
        p_n2, e_n2, r_n2, _ = self._start_worker("n2", order_file, priority="normal")
        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 2, process=p_n2)
        p_n3, e_n3, r_n3, _ = self._start_worker("n3", order_file, priority="normal")
        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 3, process=p_n3)

        # Two urgent waiters: u1 then u2 -> both jump ahead of n1/n2/n3, and u1 runs before u2 (FIFO)
        p_u1, e_u1, r_u1, l_u1 = self._start_worker("u1", order_file, priority="urgent")
        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 4, process=p_u1)
        p_u2, e_u2, r_u2, l_u2 = self._start_worker("u2", order_file, priority="urgent")
        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 5, process=p_u2)

        # Running batch is still the sole active slot
        self.assertEqual(len(list(slots.glob("slot-*.json"))), 1)
        self.assertFalse(e_u1.exists())
        waiting.wait_until(lambda: l_u1.exists() and "急件" in l_u1.read_text(encoding="utf-8"), message="u1 未標示急件", process=p_u1)
        waiting.wait_until(lambda: l_u2.exists() and "[急件]u1" in l_u2.read_text(encoding="utf-8"), message="u2 未顯示前面急件", process=p_u2)

        # Release one by one and verify strict promotion order: running -> u1 -> u2 -> n1 -> n2 -> n3
        for proc, entered, release, next_proc, next_entered in (
            (p_run, e_run, r_run, p_u1, e_u1),
            (p_u1, e_u1, r_u1, p_u2, e_u2),
            (p_u2, e_u2, r_u2, p_n1, e_n1),
            (p_n1, e_n1, r_n1, p_n2, e_n2),
            (p_n2, e_n2, r_n2, p_n3, e_n3),
            (p_n3, e_n3, r_n3, None, None),
        ):
            release.write_text("go", encoding="utf-8")
            proc.join(15)
            self.assertEqual(proc.exitcode, 0)
            if next_entered is not None:
                waiting.wait_until(
                    lambda e=next_entered: e.exists(),
                    message=f"下一個等待者未升格：{next_entered.name}",
                    process=next_proc,
                )

        self.assertEqual(order_file.read_text(encoding="utf-8").splitlines(), ["running", "u1", "u2", "n1", "n2", "n3"])

    def test_check_priority_in_place_promotion_updates_queue_and_records(self):
        config.save(self.root, {"check_concurrency": 1})
        slots = checkqueue.slots_dir(self.root)
        order_file = self.flags / "order-inplace.txt"

        # Prepare two threads/dispatches
        worktree.git(self.root, "init", "-b", "main")
        worktree.git(self.root, "config", "user.email", "test@localhost")
        worktree.git(self.root, "config", "user.name", "Test")
        (self.root / ".gitignore").write_text(".agora/\n.venv/\n", encoding="utf-8")
        (self.root / "app.py").write_text("X = 1\n", encoding="utf-8")
        worktree.git(self.root, "add", ".")
        worktree.git(self.root, "commit", "-m", "base")

        t1 = self.root / ".agora" / "threads" / "t1"
        t2 = self.root / ".agora" / "threads" / "t2"
        for t in (t1, t2):
            t.mkdir(parents=True)
            cli.save_state(t, {"topic": t.name, "parties": {}, "messages": []})
            (t / "progress.md").write_text("# 進度\n", encoding="utf-8")
        meta2 = worktree.prepare(self.root, "disp2", ["app.py"], t2)
        cli.update_relay(t2, worker="codex", status="checking", pid=os.getpid(),
                         pid_started=cli.jobs.pid_started(os.getpid()),
                         allowed_paths=meta2["allowed_paths"],
                         **{"from": "claude", **{k: meta2.get(k) for k in worktree.FIELDS}})

        p_run, e_run, r_run, _ = self._start_worker("run0", order_file, priority="normal")
        waiting.wait_until(lambda: e_run.exists(), process=p_run)

        p_n1, e_n1, r_n1, _ = self._start_worker("n1", order_file, priority="normal", thread=t1, dispatch_id="disp1")
        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 1, process=p_n1)
        p_n2, e_n2, r_n2, _ = self._start_worker("n2", order_file, priority="normal", thread=t2, dispatch_id="disp2")
        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 2, process=p_n2)

        # Promote t2/disp2 in-place to urgent!
        ws = cli.Workspace(self.root)
        out = io.StringIO()
        with patch("sys.stdout", out):
            cli.main([
                "--workspace", str(self.root),
                "check-priority", "t2", "--dispatch-id", "disp2", "urgent",
                "--priority-reason", "盤中緊急熱修", "--from", "claude",
            ])
        self.assertIn("急件（urgent）", out.getvalue())
        self.assertIn("已原地更新 1 批排隊中項目", out.getvalue())

        # Manifest, relay, progress.md and activity all reflect urgent
        saved_meta2 = json.loads(Path(meta2["manifest"]).read_text(encoding="utf-8"))
        cp = saved_meta2["check_priority"]
        self.assertEqual(cp["level"], "urgent")
        self.assertEqual(cp["reason"], "盤中緊急熱修")
        self.assertEqual(cp["by"], "claude")
        self.assertTrue(cp["time"])
        self.assertEqual(cli.load_state(t2)["relay"]["check_priority"], cp)
        self.assertIn("盤中緊急熱修", (t2 / "progress.md").read_text(encoding="utf-8"))

        act_out = io.StringIO()
        with patch("sys.stdout", act_out):
            cli.cmd_activity(ws, argparse.Namespace(json=False))
        self.assertIn("急件", act_out.getvalue())

        # Release running -> n2 (promoted) MUST run before n1!
        r_run.write_text("go", encoding="utf-8")
        p_run.join(15)
        waiting.wait_until(lambda: e_n2.exists(), message="原地提權的 n2 應先於 n1 取得槽位", process=p_n2)
        self.assertFalse(e_n1.exists())

        r_n2.write_text("go", encoding="utf-8")
        p_n2.join(15)
        waiting.wait_until(lambda: e_n1.exists(), process=p_n1)
        r_n1.write_text("go", encoding="utf-8")
        p_n1.join(15)
        self.assertEqual(order_file.read_text(encoding="utf-8").splitlines(), ["run0", "n2", "n1"])

    def test_host_only_and_urgent_reason_validation(self):
        worktree.git(self.root, "init", "-b", "main")
        worktree.git(self.root, "config", "user.email", "test@localhost")
        worktree.git(self.root, "config", "user.name", "Test")
        (self.root / "app.py").write_text("X = 1\n", encoding="utf-8")
        worktree.git(self.root, "add", ".")
        worktree.git(self.root, "commit", "-m", "base")
        t1 = self.root / ".agora" / "threads" / "t1"
        t1.mkdir(parents=True)
        cli.save_state(t1, {"topic": "t1", "parties": {}, "messages": []})
        ws = cli.Workspace(self.root)

        # Dispatch env / AGORA_INVOKED rejected for check-priority, assign --priority, finalize --priority, merge --priority
        for env_key in (cli.NESTED_ENV, worktree.MANIFEST_ENV, worktree.DISPATCH_ENV, worktree.WORK_ENV):
            with self.subTest(env_key=env_key), patch.dict(os.environ, {env_key: "1"}):
                with self.assertRaises(SystemExit):
                    cli.cmd_check_priority(ws, argparse.Namespace(
                        thread="t1", priority="urgent", priority_reason="r", dispatch_id=None, sender=None,
                    ))
                with self.assertRaises(SystemExit):
                    cli.cmd_finalize(ws, argparse.Namespace(
                        thread="t1", dispatch_id=None, accept_preexisting=False, reason=None,
                        priority="urgent", priority_reason="r", sender=None,
                    ))
                with self.assertRaises((SystemExit, merge.MergePreflightError)):
                    merge.merge_dispatch(ws, t1, priority="urgent", priority_reason="r")
                with self.assertRaises(SystemExit):
                    cli.cmd_assign(ws, argparse.Namespace(
                        thread="t1", sender="claude", to=None, message="work", file=None, session=None,
                        from_summary=False, yes=False, tier=None, model=None, effort=None, subagents=None,
                        trigger=None, allow=["app.py"], reason=None, user_override=False, dispatch_id=None,
                        resume=None, name=None, priority="urgent", priority_reason="r",
                    ))

        # Urgent without reason rejected everywhere
        for bad_reason in (None, "", "   "):
            with self.subTest(bad_reason=bad_reason):
                with self.assertRaisesRegex(ValueError, "priority-reason"):
                    cli.validate_priority_args("urgent", bad_reason)
                with self.assertRaises(SystemExit):
                    cli.cmd_check_priority(ws, argparse.Namespace(
                        thread="t1", priority="urgent", priority_reason=bad_reason, dispatch_id=None, sender=None,
                    ))
                with self.assertRaises(SystemExit):
                    cli.cmd_finalize(ws, argparse.Namespace(
                        thread="t1", dispatch_id=None, accept_preexisting=False, reason=None,
                        priority="urgent", priority_reason=bad_reason, sender=None,
                    ))
                with self.assertRaises(merge.MergePreflightError):
                    merge.merge_dispatch(ws, t1, priority="urgent", priority_reason=bad_reason)

        # --priority-reason without --priority rejected
        with self.assertRaisesRegex(ValueError, "--priority"):
            cli.validate_priority_args(None, "orphan reason")

    def test_baseline_and_merge_inherit_priority_and_merge_can_override(self):
        worktree.git(self.root, "init", "-b", "main")
        worktree.git(self.root, "config", "user.email", "test@localhost")
        worktree.git(self.root, "config", "user.name", "Test")
        (self.root / ".gitignore").write_text(".agora/\n.venv/\n", encoding="utf-8")
        (self.root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_demo.py").write_text(
            "import unittest, app\nclass T(unittest.TestCase):\n"
            "    def test_fail(self): self.assertEqual(app.VALUE, -1)\n",
            encoding="utf-8",
        )
        worktree.git(self.root, "add", ".")
        worktree.git(self.root, "commit", "-m", "base")

        t1 = self.root / ".agora" / "threads" / "t1"
        t1.mkdir(parents=True)
        cli.save_state(t1, {"topic": "inherit-test", "parties": {}, "messages": []})
        (t1 / "transcript.md").write_text("", encoding="utf-8")
        (t1 / "progress.md").write_text("# 進度\n", encoding="utf-8")
        (t1 / "control.json").write_text('{"stop_requested": false}', encoding="utf-8")

        meta = worktree.prepare(self.root, "inh1", ["app.py"], t1, worker="codex", title="inherit")
        venv.EnvBuilder(with_pip=False).create(Path(meta["worktree"]) / ".venv")
        meta["environment_status"] = "ready"
        meta["commands"] = {"check": ["python", "-m", "unittest", "discover", "-s", "tests"]}
        meta["check_priority"] = {"level": "urgent", "reason": "盤中熱修", "by": "claude", "time": "2026-12-04 21:00:00"}
        worktree.save(meta)
        config.save(self.root, {"check": meta["commands"]["check"]})
        trust.grant(self.root)
        (Path(meta["worktree"]) / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.message(meta)

        # 1) Baseline inherits urgent priority from meta
        seen_priorities = []
        orig_verif = checkqueue.Verification

        def spy_verif(*args, **kwargs):
            v = orig_verif(*args, **kwargs)
            if args[2] == "baseline":
                seen_priorities.append(v.priority)
            return v

        log_path = Path(meta["manifest"]).parent / "check-fail.log"
        log_path.write_text("FAIL: test_fail (test_demo.T.test_fail)\nRan 1 test in 0.01s\nFAILED (failures=1)\n", encoding="utf-8")
        with patch.object(checkqueue, "Verification", side_effect=spy_verif):
            baseline.compare(meta, {
                "exit_code": 1, "test_exit_code": 1, "complete": True, "syntax_errors": 0,
                "log": str(log_path), "test_log": str(log_path),
            })
        self.assertEqual(seen_priorities, ["urgent"])

        # 2) Merge inherits dispatch priority (urgent), and --priority normal overrides it
        worktree.finalize(meta, lambda m: {"exit_code": 0, "output_tail": "OK"})
        cli.update_relay(t1, worker="codex", status="done", pid=99999999, pid_started=123.0,
                         allowed_paths=meta["allowed_paths"],
                         **{k: meta.get(k) for k in worktree.FIELDS})
        config.save(self.root, {"check": [sys._base_executable, "-c", "pass"]})
        trust.grant(self.root)
        ws = cli.Workspace(self.root)

        captured_merge_priorities = []

        def fake_main_check(root, record_dir=None, *, dispatch=None, batch_id=None, priority=None):
            captured_merge_priorities.append(priority)
            return {"exit_code": 1, "status": "aborted", "timeout_seconds": 0}

        with patch.object(merge, "run_main_check", side_effect=fake_main_check):
            res1 = merge.merge_dispatch(ws, t1, dispatch_id="inh1", keep=True)
            self.assertFalse(res1["ok"])
            res2 = merge.merge_dispatch(ws, t1, dispatch_id="inh1", keep=True, priority="normal", priority_reason="改為一般")
            self.assertFalse(res2["ok"])
        self.assertEqual(captured_merge_priorities, ["urgent", "normal"])
        self.assertIn("改為一般", (t1 / "progress.md").read_text(encoding="utf-8"))

    def test_assign_resume_finalize_record_priority_and_cli_parsing(self):
        worktree.git(self.root, "init", "-b", "main")
        worktree.git(self.root, "config", "user.email", "test@localhost")
        worktree.git(self.root, "config", "user.name", "Test")
        (self.root / ".gitignore").write_text(".agora/\n.venv/\n", encoding="utf-8")
        (self.root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        worktree.git(self.root, "add", ".")
        worktree.git(self.root, "commit", "-m", "base")
        config.save(self.root, {
            "parties": {"claude": {"enabled": True, "share": 0}, "codex": {"enabled": True, "share": 10}},
            "check": [sys._base_executable, "-c", "pass"],
        })
        trust.grant(self.root)
        t1 = self.root / ".agora" / "threads" / "t1"
        t1.mkdir(parents=True)
        cli.save_state(t1, {"topic": "cli-prio", "parties": {}, "messages": []})
        (t1 / "transcript.md").write_text("", encoding="utf-8")

        with patch("sys.stdout", io.StringIO()), \
                patch.object(cli, "party_usage", return_value={"remaining_pct": 80, "updated_at": time.time()}), \
                patch.object(cli.quota, "blocked", return_value=None), \
                patch.object(cli.models, "CACHE", self.root / "models.json"), \
                patch.object(cli.jobs, "spawn", return_value=99999999), \
                patch.object(cli.jobs, "pid_started", return_value=None):
            cli.main([
                "--workspace", str(self.root), "assign", "t1", "--from", "claude",
                "--allow", "app.py", "--dispatch-id", "prio1",
                "--priority", "urgent", "--priority-reason", "盤中緊急修復",
                "--message", "修 app.py",
            ])

        relay = cli.load_state(t1)["relay"]
        meta = json.loads(Path(relay["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(meta["check_priority"]["level"], "urgent")
        self.assertEqual(meta["check_priority"]["reason"], "盤中緊急修復")
        self.assertEqual(meta["check_priority"]["by"], "claude")
        self.assertTrue(meta["check_priority"]["time"])
        self.assertEqual(relay["check_priority"], meta["check_priority"])
        self.assertIn("盤中緊急修復", (t1 / "progress.md").read_text(encoding="utf-8"))

        # Test assign --resume --priority urgent overrides priority and logs to progress.md
        cli.update_relay(t1, status="check_aborted", pid=99999999, pid_started=123.0)
        meta["commit_status"] = "check_aborted"
        worktree.save(meta)
        with patch("sys.stdout", io.StringIO()), \
                patch.object(cli, "party_usage", return_value={"remaining_pct": 80, "updated_at": time.time()}), \
                patch.object(cli.quota, "blocked", return_value=None), \
                patch.object(cli.models, "CACHE", self.root / "models.json"), \
                patch.object(cli.jobs, "spawn", return_value=99999999), \
                patch.object(cli.jobs, "pid_started", return_value=None):
            cli.main([
                "--workspace", str(self.root), "assign", "t1", "--resume", "prio1", "--from", "claude",
                "--priority", "urgent", "--priority-reason", "續跑加急",
            ])
        resumed_meta = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(resumed_meta["check_priority"]["level"], "urgent")
        self.assertEqual(resumed_meta["check_priority"]["reason"], "續跑加急")
        self.assertIn("續跑加急", (t1 / "progress.md").read_text(encoding="utf-8"))

        # Mark inactive & test finalize --priority normal
        cli.update_relay(t1, status="check_aborted", pid=99999999, pid_started=123.0)
        self.message(meta)
        (Path(meta["worktree"]) / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        with patch("sys.stdout", io.StringIO()), \
                patch.object(cli, "run_task_check", return_value={"exit_code": 0, "output_tail": "OK"}):
            use_fake_finalize_launcher(cli.main)([
                "--workspace", str(self.root), "finalize", "t1", "--dispatch-id", "prio1",
                "--priority", "normal", "--priority-reason", "改為一般件", "--from", "claude",
            ])
        saved = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["commit_status"], "committed")
        self.assertEqual(saved["check_priority"]["level"], "normal")
        self.assertEqual(saved["check_priority"]["reason"], "改為一般件")
        self.assertIn("改為一般件", (t1 / "progress.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
