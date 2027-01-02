from __future__ import annotations

import argparse
import io
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agoralib import cli, completions, config, consent, detach, jobs, merge, report, trust, worktree  # noqa: E402


def _no_window_kwargs() -> dict:
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        **_no_window_kwargs(),
    )
    return proc.stdout.strip()


def _write_json(path: Path, data: dict) -> None:
    cli.atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _install_fake_launch(ws, *, run_check=None, background_hold=None, launched=None):
    """Return a detach.launch replacement that runs merge_worker inside this process."""
    threads: list[threading.Thread] = []

    def _fake_launch(argv, cwd, stdout, stderr, append=False, env=None, *, timeout=60):
        thread_arg = argv[argv.index("_merge-worker") + 1]
        did = argv[argv.index("--dispatch-id") + 1]
        jid = argv[argv.index("--job-id") + 1]
        if launched is not None:
            launched.append({"argv": list(argv), "dispatch_id": did, "job_id": jid, "cwd": str(cwd)})
        started = jobs.pid_started(os.getpid()) or time.time()

        def _body():
            if background_hold is not None:
                background_hold.wait(timeout=10)
            thread_dir = ws.resolve_thread(thread_arg)
            merge.run_merge_worker(
                ws,
                thread_dir,
                dispatch_id=did,
                job_id=jid,
                accept_takeover=False,
                run_check=run_check,
            )

        t = threading.Thread(target=_body, daemon=True)
        t.start()
        threads.append(t)
        return detach.Takeover(pid=os.getpid(), pid_started=started, method="fake")

    return _fake_launch, threads


class MergeWorkerTestBase(unittest.TestCase):
    def setUp(self):
        saved_env = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved_env)))
        for name in (
            cli.NESTED_ENV,
            "AGORA_WORKSPACE",
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            worktree.MANIFEST_ENV,
            worktree.DISPATCH_ENV,
            worktree.CONTROL_ENV,
            worktree.WORK_ENV,
            cli.jobs.JOB_ENV,
        ):
            os.environ.pop(name, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup_tmp, self.tmp)
        self.root = Path(self.tmp.name).resolve()
        self._home_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._cleanup_tmp, self._home_tmp)
        home_path = Path(self._home_tmp.name).resolve()
        os.environ[report.HISTORY_ENV] = str(home_path / "report_history.json")
        os.environ[consent.STORE_ENV] = str(home_path / "consents.json")
        os.environ.update(HOME=str(home_path), USERPROFILE=str(home_path))

        _run_git(self.root, "init", "-b", "main")
        _run_git(self.root, "config", "user.name", "Test")
        _run_git(self.root, "config", "user.email", "test@example.com")
        (self.root / ".gitignore").write_text(".agora/\n.venv/\n__pycache__/\n", encoding="utf-8")
        (self.root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        _run_git(self.root, "add", ".gitignore", "app.py")
        _run_git(self.root, "commit", "-m", "init")
        config.save(self.root, {
            "check": [sys._base_executable, "-c", "print('fake ok')"],
            "main_branch": "main",
        })
        trust.grant(self.root)
        self.ws = cli.Workspace(self.root)
        self.thread = self.root / ".agora" / "threads" / "20261230-120000-50-merge-worker"
        self.thread.mkdir(parents=True, exist_ok=True)
        cli.save_state(self.thread, {"topic": "merge-worker-test", "parties": {}, "messages": []})
        (self.thread / "transcript.md").write_text("", encoding="utf-8")

    @staticmethod
    def _cleanup_tmp(td: tempfile.TemporaryDirectory) -> None:
        for _ in range(5):
            try:
                td.cleanup()
                return
            except PermissionError:
                time.sleep(0.1)

    def tearDown(self):
        pass

    def make_committed_dispatch(self, did: str = "d1", *, text: str = "VALUE = 2\n") -> dict:
        branch = f"codex/topic-{did}"
        wt_dir = self.root / ".agora" / "worktrees" / did
        _run_git(self.root, "worktree", "add", "-b", branch, str(wt_dir), "main")
        (wt_dir / "app.py").write_text(text, encoding="utf-8")
        _run_git(wt_dir, "add", "app.py")
        _run_git(wt_dir, "commit", "-m", f"change {did}")
        sha = _run_git(wt_dir, "rev-parse", "HEAD")
        d_dir = self.thread / "dispatches" / did
        d_dir.mkdir(parents=True, exist_ok=True)
        cm_path = d_dir / "commit-message.md"
        cm_path.write_text(
            "Test merge worker dispatch\n\n## Why\nTest.\n\n## Evidence\nUnit test.\n\n## Boundaries\nTest.\n\nAgora-Doc: behavior\n",
            encoding="utf-8",
        )
        manifest = {
            "dispatch_id": did,
            "ai": "codex",
            "worker": "codex",
            "title": "merge-worker-test",
            "mode": "worktree",
            "status": "done",
            "commit_status": "committed",
            "allowed_files": ["app.py"],
            "branch": branch,
            "source_branch": "main",
            "base_sha": _run_git(self.root, "rev-parse", "main"),
            "commit_sha": sha,
            "worktree": str(wt_dir),
            "control_root": str(self.root.resolve()),
            "thread": str(self.thread.resolve()),
            "manifest": str(d_dir / "manifest.json"),
            "relay": str(d_dir / "relay.json"),
            "commit_message": str(cm_path),
            "finished_at": "2026-12-30 12:00:00",
            "merge_ready": True,
        }
        _write_json(d_dir / "manifest.json", manifest)
        _write_json(d_dir / "relay.json", manifest)
        state = cli.load_state(self.thread)
        state["relay"] = manifest
        cli.save_state(self.thread, state)
        return manifest


class TestMergeWorkerSubprocessDetach(MergeWorkerTestBase):
    def test_caller_killed_mid_check_worker_completes_and_reports_once(self):
        self.make_committed_dispatch("d1")
        # Drain coding-dispatch completion so deliver assertions isolate the merge event.
        completions.deliver(self.root, lambda _: None, wait=0.05)
        started_flag = self.root / "check_started.flag"
        release_flag = self.root / "check_release.flag"
        check_script = (
            "import pathlib, time\n"
            f"s = pathlib.Path({repr(str(started_flag))})\n"
            f"r = pathlib.Path({repr(str(release_flag))})\n"
            "s.write_text('started', encoding='utf-8')\n"
            "deadline = time.time() + 120\n"
            "while not r.exists() and time.time() < deadline:\n"
            "    time.sleep(0.05)\n"
            "print('fake check passed')\n"
        )
        (self.root / ".agora" / "config.json").write_text(
            json.dumps({
                "check": [sys._base_executable, "-c", check_script],
                "main_branch": "main",
            }),
            encoding="utf-8",
        )
        trust.grant(self.root)
        env = dict(os.environ)
        env.pop(cli.NESTED_ENV, None)
        caller = subprocess.Popen(
            [sys._base_executable, str(ROOT / "agora.py"), "--workspace", str(self.root), "merge", self.thread.name],
            cwd=str(self.root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_no_window_kwargs(),
        )
        try:
            # Must exceed detach.launch(timeout=60) + multi-stage Python/Git worker startup under heavy CPU load.
            deadline = time.time() + 120
            while not started_flag.exists():
                if caller.poll() is not None:
                    out, err = caller.communicate()
                    self.fail(f"caller exited early ({caller.returncode}):\nOUT:{out}\nERR:{err}")
                if time.time() > deadline:
                    logs = list((self.thread / "dispatches" / "d1").glob("*.log"))
                    log_text = "\n".join(f"--- {p.name} ---\n{p.read_text(encoding='utf-8', errors='replace')}" for p in logs)
                    manifest_text = ""
                    mpath = self.thread / "dispatches" / "d1" / "manifest.json"
                    if mpath.is_file():
                        try:
                            manifest_text = f"\n--- manifest.job ---\n{json.dumps((completions.read_object(mpath).get('merge_record') or {}).get('job'), ensure_ascii=False)}"
                        except (OSError, ValueError):
                            pass
                    self.fail(f"fake check never started in detached worker\n{log_text}{manifest_text}")
                time.sleep(0.05)

            # Active while check is blocked: watch snapshot must NOT report idle
            manifest_path = self.thread / "dispatches" / "d1" / "manifest.json"
            active_meta = json.loads(manifest_path.read_text(encoding="utf-8"))
            job = active_meta["merge_record"]["job"]
            worker_pid = job["pid"]
            worker_started = job["pid_started"]
            self.assertIsNotNone(worker_pid)
            self.assertIsNotNone(worker_started)
            self.assertIn(job["status"], merge.MERGE_ACTIVE)

            items, has_active = completions.snapshot(self.root)
            self.assertTrue(has_active)
            act_items = cli.activity(self.ws)
            merge_workers = [x for x in act_items if x["type"] == "merge_worker"]
            self.assertEqual(len(merge_workers), 1)
            self.assertEqual(merge_workers[0]["pid"], worker_pid)
            # Deduplicated against merge_check for same dispatch
            self.assertFalse(any(x["type"] == "merge_check" and x.get("dispatch_id") == "d1" for x in act_items))

            status_out = io.StringIO()
            with patch("sys.stdout", status_out):
                cli.cmd_status(self.ws, argparse.Namespace(thread=self.thread.name, wait=None, json=True))
            status_payload = json.loads(status_out.getvalue())
            self.assertEqual(len(status_payload["merge_jobs"]), 1)
            self.assertEqual(status_payload["merge_jobs"]["d1"]["pid"], worker_pid)

            # Kill caller mid-check
            caller.kill()
            caller.wait(timeout=5)
            self.assertTrue(jobs.pid_alive(worker_pid, worker_started))

            # Release fake check and let detached worker finish
            release_flag.write_text("go", encoding="utf-8")
            deadline = time.time() + 60
            while time.time() < deadline:
                try:
                    cur_meta = completions.read_object(manifest_path)
                except (OSError, ValueError):
                    cur_meta = {}
                cur_job = (cur_meta.get("merge_record") or {}).get("job") or {}
                if cur_job.get("status") in merge.MERGE_TERMINAL:
                    break
                time.sleep(0.05)
            else:
                self.fail("detached worker did not reach terminal state after check release")

            cur_meta = completions.read_object(manifest_path)
            self.assertTrue(cur_meta["merge_record"]["merged"])
            self.assertEqual(cur_meta["merge_record"]["job"]["status"], "done")
            self.assertEqual(cur_meta["cleanup_record"]["status"], "cleaned")
            self.assertFalse(Path(cur_meta["worktree"]).exists())

            # watch / quota_hook reports strictly once and then shows no remaining active work
            emitted_first: list[dict] = []
            count1, active1 = completions.deliver(self.root, emitted_first.extend, wait=0.05)
            self.assertEqual(count1, 1)
            self.assertFalse(active1)
            self.assertEqual(emitted_first[0]["type"], "merge")
            self.assertEqual(emitted_first[0]["status"], "done")
            desc = completions.describe(emitted_first[0])
            self.assertIn("整合驗證通過", desc)
            self.assertIn("已清理 worktree", desc)

            emitted_second: list[dict] = []
            count2, active2 = completions.deliver(self.root, emitted_second.extend, wait=0.05)
            self.assertEqual(count2, 0)
            self.assertFalse(active2)
            self.assertEqual(emitted_second, [])
        finally:
            release_flag.write_text("go", encoding="utf-8")
            if caller.poll() is None:
                caller.kill()
                caller.wait(timeout=5)
            for pipe in (caller.stdout, caller.stderr):
                if pipe is not None:
                    pipe.close()
            # Ensure detached worker has exited before TemporaryDirectory cleanup
            manifest_path = self.thread / "dispatches" / "d1" / "manifest.json"
            if manifest_path.is_file():
                try:
                    j = (completions.read_object(manifest_path).get("merge_record") or {}).get("job") or {}
                except (OSError, ValueError):
                    j = {}
                if j.get("pid") and jobs.pid_alive(j["pid"], j.get("pid_started")):
                    deadline = time.time() + 10
                    while time.time() < deadline and jobs.pid_alive(j["pid"], j.get("pid_started")):
                        time.sleep(0.05)


class TestMergeWorkerModesAndExitCodes(MergeWorkerTestBase):
    def test_background_mode_returns_zero_after_takeover_and_finishes_in_bg(self):
        self.make_committed_dispatch("d1")
        hold = threading.Event()
        fake_launch, threads = _install_fake_launch(
            self.ws,
            run_check=lambda r: {"exit_code": 0, "output_tail": "bg ok"},
            background_hold=hold,
        )
        out_text = io.StringIO()
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(merge.detach, "launch", side_effect=fake_launch), \
                patch("sys.stdout", out_text):
            merge.cmd_merge(
                self.ws,
                argparse.Namespace(
                    thread=self.thread.name,
                    dispatch_id="d1",
                    keep=False,
                    delete_branch=False,
                    force_recheck=False,
                    background=True,
                    json=False,
                ),
            )
        rendered = out_text.getvalue()
        self.assertIn("已啟動背景 merge worker", rendered)
        self.assertIn("作業 ID：", rendered)
        self.assertIn("PID：", rendered)
        self.assertIn("watch", rendered)
        hold.set()
        for t in threads:
            t.join(timeout=30)
        meta = json.loads((self.thread / "dispatches" / "d1" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["merge_record"]["job"]["status"], "done")
        self.assertTrue(meta["merge_record"]["merged"])

    def test_background_json_output_and_wait_exit_codes(self):
        # 1. --background --json
        self.make_committed_dispatch("d_bg")
        fake_launch, threads = _install_fake_launch(
            self.ws, run_check=lambda r: {"exit_code": 0, "output_tail": "ok"},
        )
        out_json = io.StringIO()
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(merge.detach, "launch", side_effect=fake_launch), \
                patch("sys.stdout", out_json):
            merge.cmd_merge(
                self.ws,
                argparse.Namespace(
                    thread=self.thread.name, dispatch_id="d_bg",
                    keep=False, delete_branch=False, background=True, json=True,
                ),
            )
        payload = json.loads(out_json.getvalue())
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["background"])
        self.assertEqual(payload["dispatch_id"], "d_bg")
        self.assertIn("job_id", payload)
        for t in threads:
            t.join(timeout=30)

        # 2. Default wait exit codes: check fail -> 1, timeout -> 1, aborted -> 1 + recovery cmd, conflict -> 1, busy -> 2
        for did, cr_payload, code_val in [
            ("d_fail", {"exit_code": 1, "status": "failed", "output_tail": "failed"}, 1),
            ("d_to", {"exit_code": None, "status": "timeout", "timeout_seconds": 300, "output_tail": "timeout"}, 1),
            ("d_abort", {"exit_code": 1, "status": "aborted", "timeout_seconds": 0, "output_tail": "aborted"}, 1),
        ]:
            self.make_committed_dispatch(did, text=f"VALUE = '{did}'\n")
            fake_l, ts = _install_fake_launch(
                self.ws,
                run_check=lambda r, p=cr_payload: dict(p),
            )
            out_wait = io.StringIO()
            with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                    patch.object(merge.detach, "launch", side_effect=fake_l), \
                    patch("sys.stdout", out_wait):
                with self.assertRaises(SystemExit) as exc:
                    merge.cmd_merge(
                        self.ws,
                        argparse.Namespace(
                            thread=self.thread.name, dispatch_id=did,
                            keep=False, delete_branch=False, background=False, json=False,
                        ),
                    )
            self.assertEqual(exc.exception.code, code_val)
            for t in ts:
                t.join(timeout=30)
            if did == "d_abort":
                expected_cmd = f'agora merge "{self.thread.name}" --dispatch-id d_abort'
                self.assertIn(expected_cmd, out_wait.getvalue())
                saved_abort = json.loads((self.thread / "dispatches" / "d_abort" / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(saved_abort["merge_record"]["recovery_command"], expected_cmd)
                self.assertEqual(saved_abort["recovery_command"], expected_cmd)

        # Conflict case -> exit 1
        meta_conf = self.make_committed_dispatch("d_conf", text="CONFLICT_WT = 1\n")
        (self.root / "app.py").write_text("CONFLICT_MAIN = 1\n", encoding="utf-8")
        _run_git(self.root, "add", "app.py")
        _run_git(self.root, "commit", "-m", "main conflict")
        fake_c, ts = _install_fake_launch(self.ws, run_check=lambda r: {"exit_code": 0})
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(merge.detach, "launch", side_effect=fake_c), \
                patch("sys.stdout", io.StringIO()), \
                patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as exc:
                merge.cmd_merge(
                    self.ws,
                    argparse.Namespace(
                        thread=self.thread.name, dispatch_id="d_conf",
                        keep=False, delete_branch=False, background=False, json=False,
                    ),
                )
        self.assertIsInstance(exc.exception.code, str)
        self.assertIn("合併發生衝突", exc.exception.code)
        for t in ts:
            t.join(timeout=30)
        self.assertTrue(Path(meta_conf["worktree"]).is_dir())

        # Busy case -> exit 2 when active job alive
        self.make_committed_dispatch("d_busy", text="VALUE = 'd_busy'\n")
        mpath = self.thread / "dispatches" / "d_busy" / "manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["merge_record"] = {
            "job": {
                "job_id": "merge-busy-1",
                "dispatch_id": "d_busy",
                "status": "checking",
                "pid": os.getpid(),
                "pid_started": jobs.pid_started(os.getpid()),
                "host": socket.gethostname(),
                "requested_ts": time.time(),
            }
        }
        _write_json(mpath, m)
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as exc:
                merge.cmd_merge(
                    self.ws,
                    argparse.Namespace(
                        thread=self.thread.name, dispatch_id="d_busy",
                        keep=False, delete_branch=False, background=False, json=False,
                    ),
                )
        self.assertEqual(exc.exception.code, 2)


class TestMergeWorkerInterruptionRecoveryAndGuards(MergeWorkerTestBase):
    def test_interrupted_after_merge_commit_recovers_without_duplicate_merge(self):
        meta = self.make_committed_dispatch("d1")
        _run_git(self.root, "merge", "--no-ff", "-m", "merge d1", meta["branch"])
        merge_sha = _run_git(self.root, "rev-parse", "HEAD")
        mpath = self.thread / "dispatches" / "d1" / "manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["merge_record"] = {
            "merged": True,
            "already_merged": False,
            "merge_sha": merge_sha,
            "integration_sha": merge_sha,
            "source_branch": "main",
            "branch": meta["branch"],
            "commit_sha": meta["commit_sha"],
            "check_passed": None,
            "job": {
                "job_id": "merge-dead-1",
                "dispatch_id": "d1",
                "status": "checking",
                "pid": 999999,
                "pid_started": 1.0,
                "host": socket.gethostname(),
                "requested_at": "2026-12-30 12:01:00",
                "requested_ts": time.time() - 30,
                "target_branch": "main",
                "target_sha": merge_sha,
                "recovery_command": f'agora merge "{self.thread.name}" --dispatch-id d1',
            },
        }
        _write_json(mpath, m)

        # Snapshot, activity, status all detect interruption with recovery command
        snap_items, has_active = completions.snapshot(self.root)
        self.assertFalse(has_active)
        merge_snaps = [x for x in snap_items if x["type"] == "merge"]
        self.assertEqual(len(merge_snaps), 1)
        self.assertEqual(merge_snaps[0]["status"], "interrupted")
        self.assertIn("--dispatch-id d1", merge_snaps[0]["recovery_command"])

        act_items = cli.activity(self.ws)
        self.assertEqual(len(act_items), 1)
        self.assertEqual(act_items[0]["status"], "interrupted")
        self.assertIn("--dispatch-id d1", act_items[0]["recovery_command"])

        status_out = io.StringIO()
        with patch("sys.stdout", status_out):
            cli.cmd_status(self.ws, argparse.Namespace(thread=self.thread.name, wait=None, json=True))
        sdata = json.loads(status_out.getvalue())
        self.assertEqual(sdata["merge_jobs"]["d1"]["status"], "interrupted")

        # Recovery re-run skips duplicate merge commit and finishes verification + cleanup
        fake_launch, threads = _install_fake_launch(
            self.ws, run_check=lambda r: {"exit_code": 0, "output_tail": "recovered ok"},
        )
        out = io.StringIO()
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(merge.detach, "launch", side_effect=fake_launch), \
                patch("sys.stdout", out):
            merge.cmd_merge(
                self.ws,
                argparse.Namespace(
                    thread=self.thread.name, dispatch_id="d1",
                    keep=False, delete_branch=False, background=False, json=False,
                ),
            )
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(_run_git(self.root, "rev-parse", "HEAD"), merge_sha)
        self.assertIn("略過建立合併節點", out.getvalue())
        updated = json.loads(mpath.read_text(encoding="utf-8"))
        self.assertEqual(updated["merge_record"]["job"]["status"], "done")
        self.assertEqual(updated["cleanup_record"]["status"], "cleaned")

    def test_startup_grace_timeout_and_late_worker_rejection_touch_no_git(self):
        self.make_committed_dispatch("d1")
        initial_head = _run_git(self.root, "rev-parse", "HEAD")
        mpath = self.thread / "dispatches" / "d1" / "manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["merge_record"] = {
            "job": {
                "job_id": "merge-grace-expired",
                "dispatch_id": "d1",
                "status": "starting",
                "pid": None,
                "pid_started": None,
                "host": socket.gethostname(),
                "requested_at": "2026-12-30 12:00:00",
                "requested_ts": time.time() - merge.MERGE_START_GRACE - 10,
                "target_branch": "main",
                "target_sha": initial_head,
                "recovery_command": f'agora merge "{self.thread.name}" --dispatch-id d1',
            }
        }
        _write_json(mpath, m)

        alive, reason = merge.merge_job_liveness_status(m["merge_record"]["job"])
        self.assertIs(alive, False)
        self.assertEqual(reason, "start_timeout")

        snap_items, has_active = completions.snapshot(self.root)
        self.assertFalse(has_active)
        merge_snaps = [x for x in snap_items if x["type"] == "merge"]
        self.assertEqual(merge_snaps[0]["status"], "interrupted")

        # Late worker rejected cleanly without touching Git
        exit_code = merge.run_merge_worker(
            self.ws,
            self.thread,
            dispatch_id="d1",
            job_id="merge-grace-expired",
            accept_takeover=False,
            run_check=lambda r: self.fail("late worker must not run check"),
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(_run_git(self.root, "rev-parse", "HEAD"), initial_head)
        after = json.loads(mpath.read_text(encoding="utf-8"))
        self.assertEqual(after["merge_record"]["job"]["status"], "interrupted")

        # detach.accept() failure also exits without touching Git
        with patch.object(merge.detach, "accept", side_effect=detach.DetachError("expired offer")):
            with patch("sys.stderr", io.StringIO()):
                code2 = merge.run_merge_worker(
                    self.ws, self.thread, dispatch_id="d1", job_id="merge-grace-expired", accept_takeover=True,
                )
        self.assertEqual(code2, 1)
        self.assertEqual(_run_git(self.root, "rev-parse", "HEAD"), initial_head)

    def test_target_branch_moved_during_verification_blocks_cleanup_and_reports_failure(self):
        meta = self.make_committed_dispatch("d1")

        def _check_that_moves_main(root):
            (self.root / "other.py").write_text("MOVED = 1\n", encoding="utf-8")
            _run_git(self.root, "add", "other.py")
            _run_git(self.root, "commit", "-m", "concurrent advance on main")
            return {"exit_code": 0, "output_tail": "check ok"}

        fake_launch, threads = _install_fake_launch(self.ws, run_check=_check_that_moves_main)
        out = io.StringIO()
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(merge.detach, "launch", side_effect=fake_launch), \
                patch("sys.stdout", out):
            with self.assertRaises(SystemExit) as exc:
                merge.cmd_merge(
                    self.ws,
                    argparse.Namespace(
                        thread=self.thread.name, dispatch_id="d1",
                        keep=False, delete_branch=False, background=False, json=False,
                    ),
                )
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(exc.exception.code, 1)
        self.assertIn("目標分支", out.getvalue())
        self.assertIn("不執行清理", out.getvalue())
        self.assertTrue(Path(meta["worktree"]).is_dir())
        m = json.loads((self.thread / "dispatches" / "d1" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["merge_record"]["job"]["status"], "failed")
        self.assertTrue(m["merge_record"]["job"]["target_moved"])

    def test_unreadable_pid_started_never_judged_alive(self):
        self.make_committed_dispatch("d1")
        # Even when jobs.pid_alive falls back to _boot_time and returns True (tasklist / Linux),
        # merge_worker_liveness MUST NOT judge a merge worker alive when creation time is unreadable.
        with patch.object(jobs, "pid_started", return_value=None), \
                patch.object(jobs, "pid_alive", return_value=True):
            self.assertIsNot(
                merge.merge_worker_liveness({"pid": os.getpid(), "pid_started": 12345.0, "host": socket.gethostname()}),
                True,
            )
            self.assertIsNone(
                merge.merge_worker_liveness({"pid": os.getpid(), "pid_started": 12345.0, "host": socket.gethostname()})
            )

        # Missing pid_started in running job -> unknown, NOT active
        mpath = self.thread / "dispatches" / "d1" / "manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        m["merge_record"] = {
            "job": {
                "job_id": "merge-unknown-1",
                "dispatch_id": "d1",
                "status": "running",
                "pid": os.getpid(),
                "pid_started": None,
                "host": socket.gethostname(),
                "requested_ts": time.time() - 5,
            }
        }
        _write_json(mpath, m)

        alive, reason = merge.merge_job_liveness_status(m["merge_record"]["job"])
        self.assertIsNone(alive)
        self.assertEqual(reason, "unknown")

        items, has_active = completions.snapshot(self.root)
        self.assertFalse(has_active)
        merge_items = [x for x in items if x["type"] == "merge"]
        self.assertEqual(merge_items[0]["status"], "interrupted")

        act = cli.activity(self.ws)
        self.assertIn(act[0]["status"], ("unknown", "interrupted"))

    def test_watch_waits_for_legacy_merge_check_in_progress_and_activity_shows_queue_position(self):
        self.make_committed_dispatch("d1")
        mpath = self.thread / "dispatches" / "d1" / "manifest.json"
        m = json.loads(mpath.read_text(encoding="utf-8"))
        # Legacy check_in_progress without merge_record.job
        m["merge_record"] = {
            "check_in_progress": {
                "batch_id": "chk-legacy-1",
                "pid": os.getpid(),
                "pid_started": jobs.pid_started(os.getpid()),
                "host": socket.gethostname(),
                "started_at": "2026-12-30 12:00:00",
                "integration_sha": "abc12345",
            }
        }
        _write_json(mpath, m)
        items, has_active = completions.snapshot(self.root)
        self.assertTrue(has_active)
        self.assertEqual([x for x in items if x["type"] == "merge"], [])

        # With merge_record.job + checkqueue queued status -> activity/status include queue_position
        m["merge_record"]["job"] = {
            "job_id": "merge-q-1",
            "dispatch_id": "d1",
            "status": "checking",
            "pid": os.getpid(),
            "pid_started": jobs.pid_started(os.getpid()),
            "host": socket.gethostname(),
            "started_ts": time.time() - 12,
        }
        _write_json(mpath, m)
        fake_q = {
            "kind": "merge",
            "batch_id": "chk-legacy-1",
            "queue_position": 2,
            "priority": "urgent",
            "holder": {"thread": "other-thread"},
        }
        with patch.object(cli.checkqueue, "matching_verifications", return_value=[fake_q]):
            act = cli.activity(self.ws)
            self.assertEqual(len(act), 1)
            self.assertEqual(act[0]["type"], "merge_worker")
            self.assertEqual(act[0]["queue_position"], 2)
            self.assertEqual(act[0]["pid"], os.getpid())

            out = io.StringIO()
            with patch("sys.stdout", out):
                cli.cmd_activity(self.ws, argparse.Namespace(json=False))
            rendered = out.getvalue()
            self.assertIn(f"PID {os.getpid()}", rendered)
            self.assertIn("整合驗證排隊中（第 2 位）", rendered)

            sout = io.StringIO()
            with patch("sys.stdout", sout):
                cli.cmd_status(self.ws, argparse.Namespace(thread=self.thread.name, wait=None, json=False))
            srendered = sout.getvalue()
            self.assertIn(f"PID {os.getpid()}", srendered)
            self.assertIn("第 2 位", srendered)

    def test_wait_merge_worker_retries_transient_manifest_read_errors(self):
        self.make_committed_dispatch("d1")
        mpath = self.thread / "dispatches" / "d1" / "manifest.json"
        active_meta = json.loads(mpath.read_text(encoding="utf-8"))
        active_meta["merge_record"] = {
            "job": {
                "job_id": "merge-retry-1",
                "dispatch_id": "d1",
                "status": "checking",
                "pid": os.getpid(),
                "pid_started": jobs.pid_started(os.getpid()),
                "host": socket.gethostname(),
                "requested_ts": time.time(),
            }
        }
        done_meta = {
            **active_meta,
            "merge_record": {
                "job": {
                    **active_meta["merge_record"]["job"],
                    "status": "done",
                    "exit_code": 0,
                }
            },
        }
        responses = [
            PermissionError("sharing violation"),
            json.JSONDecodeError("Expecting value", "", 0),
            active_meta,
            OSError("transient read failure"),
            done_meta,
        ]
        calls = 0

        def _flaky_read(path):
            nonlocal calls
            item = responses[calls]
            calls += 1
            if isinstance(item, BaseException):
                raise item
            return item

        with patch.object(merge.completions, "read_object", side_effect=_flaky_read):
            job = merge.wait_merge_worker(
                self.ws, self.thread, "d1", "merge-retry-1", poll_interval=0.01,
            )
        self.assertEqual(calls, 5)
        self.assertEqual(job["status"], "done")

    def test_wait_merge_worker_raises_when_manifest_read_errors_exceed_timeout(self):
        self.make_committed_dispatch("d1")
        with patch.object(merge.completions, "read_object", side_effect=OSError("locked")):
            with self.assertRaises(OSError):
                merge.wait_merge_worker(
                    self.ws,
                    self.thread,
                    "d1",
                    "merge-retry-timeout",
                    poll_interval=0.01,
                    read_retry_timeout=0.03,
                )

    def test_wait_merge_worker_raises_busy_on_actual_takeover_or_missing_job(self):
        self.make_committed_dispatch("d1")
        with patch.object(
            merge.completions,
            "read_object",
            return_value={"merge_record": {"job": {"job_id": "other-job", "status": "checking"}}},
        ):
            with self.assertRaises(merge.MergeCheckBusy):
                merge.wait_merge_worker(self.ws, self.thread, "d1", "merge-job-1", poll_interval=0.01)

        with patch.object(merge.completions, "read_object", return_value={}):
            with self.assertRaises(merge.MergeCheckBusy):
                merge.wait_merge_worker(self.ws, self.thread, "d1", "merge-job-1", poll_interval=0.01)


if __name__ == "__main__":
    unittest.main()
