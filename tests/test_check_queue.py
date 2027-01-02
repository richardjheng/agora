"""跨分派 check 排隊與槽位回收測試（含多程序驗證；以事件檔同步，不依賴短秒數斷言）。"""

import argparse
import errno
import io
import json
import multiprocessing
import os
import signal
import sys
import tempfile
import time
import unittest
import venv
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, mock_open, patch

from agoralib import checkqueue, cli, config, jobs, trust, worktree

try:
    from ._tempdir import ResilientTemporaryDirectory
except ImportError:
    from _tempdir import ResilientTemporaryDirectory

try:
    from . import waiting
except ImportError:
    import waiting


def _slot_worker(control_root: str, label: str, entered_file: str, release_file: str,
                 log_file: str, order_file: str = "", poll_interval: float = 0.05,
                 report_interval: float = 0.2):
    """子程序：取得槽位後寫入 entered_file，等到 release_file 出現才釋放。"""
    lines = []

    def emit(msg: str):
        lines.append(msg)
        Path(log_file).write_text("\n".join(lines) + "\n", encoding="utf-8")

    with checkqueue.acquire_slot(
        Path(control_root),
        label=label,
        poll_interval=poll_interval,
        report_interval=report_interval,
        output=emit,
    ):
        if order_file:
            with open(order_file, "a", encoding="utf-8") as f:
                f.write(label + "\n")
                f.flush()
        Path(entered_file).write_text(str(os.getpid()), encoding="utf-8")
        deadline = time.monotonic() + waiting.effective_timeout()
        while not Path(release_file).exists():
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{label} 等待 release 旗標逾時")
            time.sleep(0.05)


def _cmd_check_worker(work_root: str, env_overrides: dict, out_file: str):
    """子程序：執行 cli.cmd_check，將 stdout/stderr 與 exit code 寫入 out_file。"""
    buf = io.StringIO()
    code = 0
    merged_env = {"AGORA_MACHINE_LOCK_PATH": str(Path(work_root) / ".agora" / "machine-test.lock"), **env_overrides}
    with patch.dict(os.environ, merged_env, clear=True), patch("sys.stdout", buf), patch("sys.stderr", buf):
        try:
            ws = cli.Workspace(Path(work_root))
            cli.cmd_check(ws, argparse.Namespace(task=None))
        except SystemExit as exc:
            if isinstance(exc.code, int):
                code = exc.code
            else:
                if exc.code:
                    buf.write(str(exc.code) + "\n")
                code = 1
    Path(out_file).write_text(json.dumps({"code": code, "output": buf.getvalue()}, ensure_ascii=False), encoding="utf-8")


class TestCheckConcurrencyConfig(unittest.TestCase):
    def test_defaults_and_invalid_values_fall_back_to_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(config.check_concurrency(root), 1)
            for valid in (1, 2, 4):
                config.save(root, {"check_concurrency": valid})
                self.assertEqual(config.check_concurrency(root), valid)
            for invalid in (0, -1, -10, True, False, "2", 1.5, None, [], {}):
                with self.subTest(value=invalid):
                    config.save(root, {"check_concurrency": invalid})
                    self.assertEqual(config.check_concurrency(root), 1)


class TestVerificationIdleSleep(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.verification = checkqueue.Verification(self.root, self.root, "check", 60)
        self.verification.interrupted = Mock(return_value=False)
        power = patch.object(jobs, "_set_thread_execution_state", return_value=0x80000000)
        self.set_state = power.start()
        self.addCleanup(power.stop)

    def test_default_requests_awake_state_only_while_command_runs(self):
        result = object()

        def run(command, *, interrupted, **kwargs):
            self.assertEqual(self.set_state.call_args_list, [call(0x80000001)])
            self.assertEqual(command, ["check"])
            self.assertIs(interrupted, self.verification.interrupted)
            self.assertEqual(kwargs, {"capture_output": True})
            return result

        with patch.object(sys, "platform", "win32"), patch.object(jobs, "run_verification_command", run):
            self.assertIs(self.verification.run(["check"], capture_output=True), result)
        self.assertEqual(self.set_state.call_args_list, [call(0x80000001), call(0x80000000)])

    def test_exception_restores_preexisting_state(self):
        self.set_state.return_value = 0x80000002
        with patch.object(sys, "platform", "win32"), \
                patch.object(jobs, "run_verification_command", side_effect=RuntimeError("command failed")):
            with self.assertRaisesRegex(RuntimeError, "command failed"):
                self.verification.run(["check"])
        self.assertEqual(self.set_state.call_args_list, [call(0x80000001), call(0x80000002)])

    def test_explicit_false_skips_power_api_on_windows(self):
        config.save(self.root, {"prevent_sleep_during_check": False})
        with patch.object(sys, "platform", "win32"), patch.object(jobs, "run_verification_command") as run:
            self.assertIs(self.verification.run(["check"]), run.return_value)
        self.set_state.assert_not_called()

    def test_non_windows_skips_power_api(self):
        with patch.object(sys, "platform", "linux"), patch.object(jobs, "run_verification_command") as run:
            self.assertIs(self.verification.run(["check"]), run.return_value)
        self.set_state.assert_not_called()


class TestQueueLock(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / "queue.lock"
        self.open = mock_open()
        self.file = self.open.return_value
        self.file.fileno.return_value = 42
        self.file.writable.return_value = True
        self.file.seek.return_value = 0
        self.platform = SimpleNamespace(name="nt", SEEK_END=os.SEEK_END)
        self.msvcrt = SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=Mock())
        for patcher in (
            patch.object(checkqueue, "os", self.platform),
            patch.object(checkqueue, "open", self.open, create=True),
            patch.dict(sys.modules, {"msvcrt": self.msvcrt}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_windows_read_only_fallback_takes_and_releases_same_lock(self):
        self.open.side_effect = [PermissionError(errno.EACCES, "write denied"), self.file]
        self.file.writable.return_value = False

        with checkqueue._queue_lock(self.directory):
            self.msvcrt.locking.assert_called_once_with(42, self.msvcrt.LK_NBLCK, 1)

        self.assertEqual(self.open.call_args_list, [call(self.path, "a+b"), call(self.path, "rb")])
        self.assertEqual(self.file.seek.call_args_list, [call(0), call(0)])
        self.file.write.assert_not_called()
        self.file.flush.assert_not_called()
        self.assertEqual(self.msvcrt.locking.call_args_list, [
            call(42, self.msvcrt.LK_NBLCK, 1),
            call(42, self.msvcrt.LK_UNLCK, 1),
        ])

    def test_windows_contention_times_out_without_reopening_or_entering(self):
        self.file.seek.return_value = 1
        self.msvcrt.locking.side_effect = PermissionError(errno.EACCES, "lock held")

        with self.assertRaises(TimeoutError):
            with checkqueue._queue_lock(self.directory, wait=0):
                self.fail("entered the critical section without acquiring the lock")

        self.open.assert_called_once_with(self.path, "a+b")
        self.msvcrt.locking.assert_called_once_with(42, self.msvcrt.LK_NBLCK, 1)

    def test_windows_both_opens_denied_reports_lock_path(self):
        denied = PermissionError(errno.EACCES, "access denied")
        self.open.side_effect = [denied, PermissionError(errno.EACCES, "read denied")]

        with self.assertRaises(PermissionError) as error:
            with checkqueue._queue_lock(self.directory):
                self.fail("entered the critical section without opening the lock file")

        self.assertEqual(error.exception.filename, str(self.path))
        self.assertIn(repr(str(self.path)), str(error.exception))
        self.assertIn("權限", str(error.exception))
        self.assertEqual(self.open.call_args_list, [call(self.path, "a+b"), call(self.path, "rb")])
        self.msvcrt.locking.assert_not_called()

    def test_posix_initializes_and_uses_flock(self):
        self.platform.name = "posix"
        fcntl = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=Mock())

        with patch.dict(sys.modules, {"fcntl": fcntl}), checkqueue._queue_lock(self.directory):
            fcntl.flock.assert_called_once_with(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)

        self.open.assert_called_once_with(self.path, "a+b")
        self.file.write.assert_called_once_with(b"0")
        self.file.flush.assert_called_once_with()
        self.assertEqual(fcntl.flock.call_args_list, [
            call(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB),
            call(self.file, fcntl.LOCK_UN),
        ])

    def test_posix_open_denied_does_not_try_read_only(self):
        self.platform.name = "posix"
        self.open.side_effect = PermissionError(errno.EACCES, "access denied")

        with self.assertRaises(PermissionError):
            with checkqueue._queue_lock(self.directory):
                self.fail("entered the critical section without opening the lock file")

        self.open.assert_called_once_with(self.path, "a+b")


class TestCheckQueueUnit(unittest.TestCase):
    def test_timeout_setting_and_guard(self):
        self.assertEqual(config.check_timeout_seconds({}), 7200)
        self.assertEqual(config.check_timeout_seconds({"check_timeout_seconds": 0}), 0)
        for invalid in (-1, True, False, None, "1", 1.0, [], {}):
            with self.subTest(value=invalid), self.assertRaisesRegex(ValueError, "check_timeout_seconds"):
                config.check_timeout_seconds({"check_timeout_seconds": invalid})
        self.assertIn("check_timeout_seconds", cli.GUARDED_KEYS)
        self.assertIn("check_timeout_seconds", cli.LOCKED_KEYS)
        self.assertNotEqual(cli.guarded_settings({}), cli.guarded_settings({"check_timeout_seconds": None}))
        self.assertNotEqual(cli.guarded_settings({"check_timeout_seconds": 1}),
                            cli.guarded_settings({"check_timeout_seconds": True}))

    @unittest.skipIf(os.name == "nt", "POSIX process groups")
    def test_timeout_escalates_for_process_ignoring_sigterm(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as store_dir:
            root = Path(tmp)
            with patch.dict(os.environ, {"HOME": store_dir, "USERPROFILE": store_dir}):
                trust.grant(root)
                verification = checkqueue.Verification(root, root, "check", 1)
                command = [sys.executable, "-c", "import signal, time; "
                           "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"]
                with patch.object(cli.jobs, "CHECK_TERMINATION_GRACE", 0.1), verification.acquire(label="sigkill"):
                    proc = cli.run_configured_command(command, root, verification=verification)
                    verification.finish()
            self.assertEqual(proc.returncode, -signal.SIGKILL)
            self.assertEqual(verification.result()["status"], "timeout")

    def test_releases_slot_on_exception_keyboard_interrupt_and_system_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slots = checkqueue.slots_dir(root)
            for exc in (RuntimeError("boom"), KeyboardInterrupt(), SystemExit(2)):
                with self.subTest(exc=type(exc).__name__):
                    with self.assertRaises(type(exc)):
                        with checkqueue.acquire_slot(root, label="err-test", output=lambda _: None) as info:
                            self.assertTrue(info["slot_path"].exists())
                            raise exc
                    self.assertEqual(list(slots.glob("slot-*.json")), [])
                    self.assertEqual(list(slots.glob("wait-*.json")), [])
            # 釋放後可立刻重新取得
            with checkqueue.acquire_slot(root, label="after-err", output=lambda _: None) as info:
                self.assertTrue(info["slot_path"].exists())
            self.assertEqual(list(slots.glob("slot-*.json")), [])

    def test_reap_never_touches_git_index_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            git_lock = root / ".git" / "index.lock"
            git_lock.parent.mkdir(parents=True)
            git_lock.write_text("locked", encoding="utf-8")
            old = time.time() - 86400
            os.utime(git_lock, (old, old))
            with checkqueue.acquire_slot(root, label="git-safe", output=lambda _: None):
                pass
            self.assertTrue(git_lock.exists())

    def test_prompts_and_skills_warn_not_to_interrupt_check(self):
        self.assertIn("不要中斷", cli.WORK_PREAMBLE)
        self.assertIn("不要中斷", cli.CONTINUE_PROMPT)
        repo_root = Path(__file__).resolve().parent.parent
        for rel in ("skills/claude/agora/SKILL.md", "skills/agents/agora/SKILL.md"):
            text = (repo_root / rel).read_text(encoding="utf-8")
            self.assertIn("check_concurrency", text, rel)
            self.assertIn("不要中斷", text, rel)

    def test_cmd_check_permission_error_reports_clear_message_and_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as store_dir:
            root = Path(tmp).resolve()
            config.save(root, {"check": [sys.executable, "-c", "pass"]})
            slots = checkqueue.slots_dir(root)
            buf = io.StringIO()
            with patch.dict(os.environ, {"HOME": store_dir, "USERPROFILE": store_dir}), \
                    patch("sys.stdout", buf), patch("sys.stderr", buf), \
                    patch.object(checkqueue, "_queue_lock",
                                 side_effect=PermissionError(13, "Permission denied", str(slots / "queue.lock"))):
                trust.grant(root)
                os.environ.pop(worktree.MANIFEST_ENV, None)
                os.environ.pop(worktree.CONTROL_ENV, None)
                os.environ.pop(worktree.WORK_ENV, None)
                os.environ.pop(cli.failure_baseline.RECORD_ENV, None)
                os.environ.pop(cli.LOCKED_ENV, None)
                ws = cli.Workspace(root)
                with self.assertRaises(SystemExit) as ctx:
                    cli.cmd_check(ws, argparse.Namespace(task=None))
            msg = str(ctx.exception.code)
            self.assertNotEqual(ctx.exception.code, 0)
            self.assertIn("驗證槽位目錄不可寫", msg)
            self.assertIn(str(slots), msg)
            self.assertIn("未執行測試", msg)
            self.assertNotIn("驗證結果：exit=", buf.getvalue())


class TestCheckQueueMultiprocess(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.flags = self.root / "flags"
        self.flags.mkdir()
        self.ctx = multiprocessing.get_context("spawn")
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.is_alive():
                p.kill()
            p.join(5)

    def _start_worker(self, label: str, order_file: str = ""):
        entered = self.flags / f"entered-{label}"
        release = self.flags / f"release-{label}"
        log = self.flags / f"log-{label}.txt"
        p = self.ctx.Process(
            target=_slot_worker,
            args=(str(self.root), label, str(entered), str(release), str(log), order_file),
        )
        p.start()
        self.procs.append(p)
        return p, entered, release, log

    def test_concurrency_one_and_strict_fifo_order(self):
        config.save(self.root, {"check_concurrency": 1})
        slots = checkqueue.slots_dir(self.root)
        order_file = self.flags / "order.txt"

        p1, e1, r1, l1 = self._start_worker("w1", str(order_file))
        waiting.wait_until(lambda: e1.exists(), message="w1 未取得槽位", process=p1)

        p2, e2, r2, l2 = self._start_worker("w2", str(order_file))
        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 1, message="w2 未入隊", process=p2)

        p3, e3, r3, l3 = self._start_worker("w3", str(order_file))
        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 2, message="w3 未入隊", process=p3)

        p4, e4, r4, l4 = self._start_worker("w4", str(order_file))
        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 3, message="w4 未入隊", process=p4)

        # 同時最多 1 個在執行
        self.assertEqual(len(list(slots.glob("slot-*.json"))), 1)
        self.assertFalse(e2.exists())
        self.assertFalse(e3.exists())
        self.assertFalse(e4.exists())
        waiting.wait_until(
            lambda: l3.exists() and "等待驗證中（第 2 位，前面：" in l3.read_text(encoding="utf-8"),
            message="w3 未印出等待訊息",
            process=p3,
        )

        r1.write_text("go", encoding="utf-8")
        p1.join(15)
        self.assertEqual(p1.exitcode, 0)
        waiting.wait_until(lambda: e2.exists(), message="w2 未依 FIFO 取得槽位", process=p2)
        self.assertEqual(len(list(slots.glob("slot-*.json"))), 1)
        self.assertFalse(e3.exists())
        self.assertFalse(e4.exists())

        r2.write_text("go", encoding="utf-8")
        p2.join(15)
        self.assertEqual(p2.exitcode, 0)
        waiting.wait_until(lambda: e3.exists(), message="w3 未依 FIFO 取得槽位", process=p3)
        self.assertFalse(e4.exists())

        r3.write_text("go", encoding="utf-8")
        p3.join(15)
        self.assertEqual(p3.exitcode, 0)
        waiting.wait_until(lambda: e4.exists(), message="w4 未依 FIFO 取得槽位", process=p4)

        r4.write_text("go", encoding="utf-8")
        p4.join(15)
        self.assertEqual(p4.exitcode, 0)

        self.assertEqual(order_file.read_text(encoding="utf-8").splitlines(), ["w1", "w2", "w3", "w4"])
        self.assertIn("開始驗證（", l1.read_text(encoding="utf-8"))
        self.assertIn("開始驗證（", l2.read_text(encoding="utf-8"))
        self.assertEqual(list(slots.glob("slot-*.json")), [])
        self.assertEqual(list(slots.glob("wait-*.json")), [])

    def test_concurrency_two_allows_two_and_queues_third(self):
        config.save(self.root, {"check_concurrency": 2})
        slots = checkqueue.slots_dir(self.root)

        p1, e1, r1, _ = self._start_worker("c1")
        p2, e2, r2, _ = self._start_worker("c2")
        waiting.wait_until(lambda: e1.exists() and e2.exists(), message="上限 2 時 c1/c2 應同時執行", process=(p1, p2))
        self.assertEqual(len(list(slots.glob("slot-*.json"))), 2)

        p3, e3, r3, l3 = self._start_worker("c3")
        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 1, message="c3 應排隊等待", process=p3)
        self.assertFalse(e3.exists())
        self.assertEqual(len(list(slots.glob("slot-*.json"))), 2)

        r1.write_text("go", encoding="utf-8")
        p1.join(15)
        self.assertEqual(p1.exitcode, 0)
        waiting.wait_until(lambda: e3.exists(), message="c1 釋放後 c3 應立即接手", process=p3)
        self.assertEqual(len(list(slots.glob("slot-*.json"))), 2)

        r2.write_text("go", encoding="utf-8")
        r3.write_text("go", encoding="utf-8")
        p2.join(15)
        p3.join(15)
        self.assertEqual(p2.exitcode, 0)
        self.assertEqual(p3.exitcode, 0)
        self.assertIn("等待驗證中（第 1 位，前面：", l3.read_text(encoding="utf-8"))
        self.assertEqual(list(slots.glob("slot-*.json")), [])
        self.assertEqual(list(slots.glob("wait-*.json")), [])

    def test_dead_holder_slot_is_reclaimed_after_kill(self):
        config.save(self.root, {"check_concurrency": 1})
        slots = checkqueue.slots_dir(self.root)

        p1, e1, _, _ = self._start_worker("holder")
        waiting.wait_until(lambda: e1.exists(), message="holder 未取得槽位", process=p1)

        p2, e2, r2, _ = self._start_worker("waiter")
        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 1, message="waiter 未入隊", process=p2)
        self.assertFalse(e2.exists())

        p1.kill()
        p1.join(15)

        waiting.wait_until(lambda: e2.exists(), message="holder 被 kill 後槽位未被回收給 waiter", process=p2)
        r2.write_text("go", encoding="utf-8")
        p2.join(15)
        self.assertEqual(p2.exitcode, 0)
        self.assertEqual(list(slots.glob("slot-*.json")), [])
        self.assertEqual(list(slots.glob("wait-*.json")), [])


class TestCheckQueueWorktreeIntegration(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("AGORA_WORKSPACE", worktree.CONTROL_ENV, worktree.WORK_ENV,
                     worktree.DISPATCH_ENV, worktree.MANIFEST_ENV, cli.LOCKED_ENV,
                     cli.failure_baseline.RECORD_ENV, cli.jobs.JOB_ENV):
            os.environ.pop(name, None)
        self.tmp = ResilientTemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self._trust_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._trust_tmp.cleanup)
        os.environ.update(HOME=self._trust_tmp.name, USERPROFILE=self._trust_tmp.name)
        worktree.git(self.root, "init", "-b", "main")
        worktree.git(self.root, "config", "user.email", "test@localhost")
        worktree.git(self.root, "config", "user.name", "Test")
        (self.root / ".gitignore").write_text(".agora/\n.venv/\n__pycache__/\n", encoding="utf-8")
        (self.root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        worktree.git(self.root, "add", ".")
        worktree.git(self.root, "commit", "-m", "base")
        self.thread = self.root / ".agora" / "threads" / "t1"
        self.thread.mkdir(parents=True)
        (self.thread / "control.json").write_text(json.dumps({"stop_requested": False}), encoding="utf-8")
        cli.save_state(self.thread, {"topic": "queue-test", "parties": {}, "messages": []})
        (self.thread / "transcript.md").write_text("", encoding="utf-8")
        trust.grant(self.root)
        self.ctx = multiprocessing.get_context("spawn")
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.is_alive():
                p.kill()
            p.join(5)

    def _prepare_task(self, dispatch_id="task1"):
        meta = worktree.prepare(self.root, dispatch_id, ["app.py"], self.thread)
        venv.EnvBuilder(with_pip=False).create(Path(meta["worktree"]) / ".venv")
        meta["environment_status"] = "ready"
        meta["commands"] = {"check": [sys.executable, "-c", "import app; assert app.VALUE == 1"]}
        worktree.save(meta)
        cfg = config.load(self.root)
        cfg["check"] = meta["commands"]["check"]
        config.save(self.root, cfg)
        trust.grant(self.root)
        return meta

    def test_run_task_check_does_not_deadlock_and_uses_control_root_slots(self):
        config.save(self.root, {"check_concurrency": 1})
        meta = self._prepare_task("no-deadlock")
        result = cli.run_task_check(meta)
        self.assertEqual(result["exit_code"], 0)
        log = Path(result["log"]).read_text(encoding="utf-8")
        self.assertIn("開始驗證（", log)
        slots = checkqueue.slots_dir(self.root)
        self.assertTrue(slots.is_dir())
        self.assertEqual(list(slots.glob("slot-*.json")), [])
        self.assertEqual(list(slots.glob("wait-*.json")), [])
        # worktree 內不應各自建立獨立 check-slots
        self.assertFalse(checkqueue.slots_dir(Path(meta["worktree"])).exists())

    def _start_check(self, meta, name):
        output = self.root / f"{name}.json"
        env = worktree.environment(meta)
        env[cli.LOCKED_ENV] = json.dumps(meta["commands"])
        worker = self.ctx.Process(target=_cmd_check_worker, args=(meta["worktree"], env, str(output)))
        worker.start()
        self.procs.append(worker)
        return worker, output

    def _recall_check(self):
        with patch.dict(os.environ, {cli.NESTED_ENV: "", worktree.MANIFEST_ENV: "", worktree.DISPATCH_ENV: ""}), \
                patch("sys.stdout", new_callable=io.StringIO) as stdout:
            cli.cmd_recall(cli.Workspace(self.root), argparse.Namespace(
                thread=self.thread.name, abort_check=True, wait=None))
            return stdout.getvalue()

    def test_timeout_stops_child_tree_and_releases_slot(self):
        meta = self._prepare_task("timeout-tree")
        child_pid = Path(meta["worktree"]) / "child.pid"
        script = ("from pathlib import Path; import subprocess, sys; "
                  "child = subprocess.Popen([sys.argv[1], '-c', 'import time; time.sleep(60)']); "
                  "Path(sys.argv[2]).write_text(str(child.pid)); "
                  "print('starting child', flush=True); child.wait()")
        meta["commands"] = {"check_timeout_seconds": 8,
                            "check": [sys._base_executable, "-c", script, sys._base_executable, child_pid.name]}
        worktree.save(meta)
        # The live config is deliberately different from the dispatch manifest.
        config.save(self.root, {"check_timeout_seconds": 0, "check": meta["commands"]["check"]})
        trust.grant(self.root)
        result = cli.run_task_check(meta)
        self.assertEqual(result["status"], "timeout", result)
        self.assertEqual(result["timeout_seconds"], 8)
        self.assertNotEqual(result["exit_code"], 0)
        log = Path(result["test_log"]).read_text(encoding="utf-8")
        self.assertTrue(child_pid.is_file(), log)
        pid = int(child_pid.read_text())
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists():
            try:
                self.assertEqual(stat.read_text().rsplit(")", 1)[1].split()[0], "Z")
            except FileNotFoundError:
                pass
        else:
            self.assertFalse(cli.jobs.pid_alive(pid))
        self.assertIn("starting child", log)
        self.assertTrue(log.rstrip().endswith("原因為已達執行時間上限。"))
        with checkqueue.acquire_slot(self.root, output=lambda _: None):
            self.assertEqual(len(list(checkqueue.slots_dir(self.root).glob("slot-*.json"))), 1)

    def test_recall_running_check_and_next_batch_starts_fresh(self):
        meta = self._prepare_task("abort-running")
        ready = Path(meta["worktree"]) / "running"
        script = "from pathlib import Path; import sys, time; Path(sys.argv[1]).touch(); time.sleep(60)"
        meta["commands"] = {"check_timeout_seconds": 0,
                            "check": [sys._base_executable, "-c", script, ready.name]}
        worktree.save(meta)
        config.save(self.root, {"check": meta["commands"]["check"]})
        trust.grant(self.root)
        worker, output = self._start_check(meta, "running-check")
        try:
            waiting.wait_until(ready.is_file, process=worker)
        finally:
            recalled = self._recall_check()
            worker.join(15)
        self.assertIn("已要求中止驗證", recalled)
        self.assertEqual(worker.exitcode, 0)
        self.assertIn("驗證被主持方中止", json.loads(output.read_text(encoding="utf-8"))["output"])
        self.assertFalse(cli.stop_requested(self.thread))
        self.assertIn("目前沒有進行中的驗證", self._recall_check())
        cli.update_relay(self.thread, worker="codex", status="done",
                         **{key: meta.get(key) for key in worktree.FIELDS})
        with patch("sys.stdout", new_callable=io.StringIO) as stdout:
            cli.cmd_status(cli.Workspace(self.root), argparse.Namespace(thread=self.thread.name, wait=None, json=False))
        self.assertIn("手動驗證｜驗證被主持方中止", stdout.getvalue())
        meta["commands"]["check"] = [sys._base_executable, "-c", "pass"]
        worktree.save(meta)
        config.save(self.root, {"check": meta["commands"]["check"]})
        trust.grant(self.root)
        self.assertEqual(cli.run_task_check(meta)["status"], "passed")

    def test_recall_queued_check_exits_before_slot_is_available(self):
        meta = self._prepare_task("abort-queued")
        slots = checkqueue.slots_dir(self.root)
        with checkqueue.acquire_slot(self.root, output=lambda _: None):
            worker, output = self._start_check(meta, "queued-check")
            waiting.wait_until(lambda: bool(list(slots.glob("wait-*.json"))), process=worker)
            self.assertIn("已要求中止驗證", self._recall_check())
            worker.join(15)
            self.assertEqual(worker.exitcode, 0)
            data = json.loads(output.read_text(encoding="utf-8"))
            self.assertIn("已退出排隊", data["output"])
            records = list(Path(meta["manifest"]).parent.glob("manual-check-*.json"))
            record = json.loads(records[0].read_text(encoding="utf-8"))
            self.assertEqual((record["status"], record["run_seconds"]), ("aborted", 0))
            self.assertEqual(list(slots.glob("wait-*.json")), [])
            self.assertIn("目前沒有進行中的驗證", self._recall_check())

    def test_timeout_excludes_time_spent_queued(self):
        limit = 5
        meta = self._prepare_task("queue-does-not-count")
        meta["commands"]["check_timeout_seconds"] = limit
        meta["commands"]["check"] = [sys._base_executable, "-c", "pass"]
        worktree.save(meta)
        config.save(self.root, {"check": meta["commands"]["check"]})
        trust.grant(self.root)
        with checkqueue.acquire_slot(self.root, output=lambda _: None):
            worker, output = self._start_check(meta, "queued-time")
            waiting.wait_until(lambda: any(checkqueue.slots_dir(self.root).glob("wait-*.json")), process=worker)
            time.sleep(limit + 0.2)
        worker.join(limit + 30)
        self.assertEqual(worker.exitcode, 0)
        data = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(data["code"], 0, data["output"])
        record, = Path(meta["manifest"]).parent.glob("manual-check-*.json")
        evidence = json.loads(record.read_text(encoding="utf-8"))
        self.assertGreaterEqual(evidence["wait_seconds"], limit)
        self.assertEqual(evidence["status"], "passed")

    def test_abort_check_is_host_only(self):
        ws = cli.Workspace(self.root)
        args = argparse.Namespace(thread=self.thread.name, abort_check=True, wait=None)
        for key in (cli.NESTED_ENV, worktree.MANIFEST_ENV, worktree.DISPATCH_ENV):
            with self.subTest(key=key), patch.dict(os.environ, {key: "1"}), \
                    patch.object(checkqueue, "matching_verifications") as request:
                with self.assertRaises(SystemExit):
                    cli.cmd_recall(ws, args)
                request.assert_not_called()

    def test_status_reports_elapsed_and_same_workspace_success_median(self):
        ws = cli.Workspace(self.root)
        cli.update_relay(self.thread, worker="codex", status="done", dispatch_id="status-test")
        args = argparse.Namespace(thread=self.thread.name, wait=None, json=False)

        def batch(kind="check"):
            return checkqueue.Verification(self.root, self.root, kind, 0,
                                           thread=self.thread, dispatch_id="status-test")

        def status():
            with patch("sys.stdout", new_callable=io.StringIO) as stdout:
                cli.cmd_status(ws, args)
                return stdout.getvalue()

        first = batch()
        with first.acquire(label="status-test"):
            self.assertIn("完整驗證已執行", status())
            self.assertNotIn("平常約", status())
            first.run_start -= 60
            first.finish(passed=True)
        second = batch()
        with second.acquire(label="status-test"):
            second.run_start -= 180
            second.finish(passed=True)
        with batch("merge").acquire(label="status-test"):
            self.assertNotIn("平常約", status())
        with batch().acquire(label="status-test"):
            self.assertIn("平常約 2:00", status())

    def test_history_aggregates_across_worktrees_and_marks_slow(self):
        config.save(self.root, {"slow_thresholds": {"min_samples": 2, "multiplier": 1.5, "min_extra_seconds": 60}})
        wt1 = self.root / ".agora" / "worktrees" / "disp-a"
        wt2 = self.root / ".agora" / "worktrees" / "disp-b"
        wt3 = self.root / ".agora" / "worktrees" / "disp-c"
        cmd1 = [str(wt1 / ".venv" / "Scripts" / "python.exe"), "-m", "unittest", "discover", "-s", "tests"]
        cmd2 = [str(wt2 / ".venv" / "Scripts" / "python.exe"), "-m", "unittest", "discover", "-s", "tests"]
        cmd3 = [str(wt3 / ".venv" / "Scripts" / "python.exe"), "-m", "unittest", "discover", "-s", "tests"]

        v1 = checkqueue.Verification(self.root, wt1, "check", 0, thread=self.thread, dispatch_id="disp-a", command=cmd1)
        with v1.acquire(label="disp-a"):
            v1.run_start -= 100
            v1.finish(passed=True)

        v2 = checkqueue.Verification(self.root, wt2, "check", 0, thread=self.thread, dispatch_id="disp-b", command=cmd2)
        with v2.acquire(label="disp-b"):
            v2.run_start -= 100
            v2.finish(passed=True)

        v3 = checkqueue.Verification(self.root, wt3, "check", 0, thread=self.thread, dispatch_id="disp-c", command=cmd3)
        with v3.acquire(label="disp-c"):
            # 模擬已執行 200s（> 100 * 1.5 且差 100s >= 60s）
            directory = checkqueue.slots_dir(self.root)
            slot_entry = json.loads(v3.slot_path.read_text(encoding="utf-8"))
            slot_entry["started_ts"] -= 200
            v3.slot_path.write_text(json.dumps(slot_entry), encoding="utf-8")
            matches = checkqueue.matching_verifications(self.root, self.thread)
            self.assertEqual(len(matches), 1)
            self.assertTrue(matches[0].get("slow"))
            self.assertAlmostEqual(matches[0].get("median_seconds"), 100.0, delta=2.0)
            self.assertTrue(checkqueue.activity_summary(matches[0]).startswith("【偏慢】"))
            v3.finish(passed=True)

    def test_manual_check_in_worktree_uses_control_slots_and_preserves_pytest_options(self):
        meta = self._prepare_task("manual")
        target = Path(meta["worktree"])
        (target / "pytest.py").write_text(
            "import os, shlex\n"
            "assert shlex.split(os.environ['PYTEST_ADDOPTS']) == "
            "['-p', 'no:cacheprovider', '-k', 'some tests']\n",
            encoding="utf-8",
        )
        config.save(self.root, {"check": [str(worktree.python_path(target)), "-m", "pytest"]})
        trust.grant(self.root)
        with patch.dict(os.environ, {"PYTEST_ADDOPTS": '-k "some tests"'}), patch.object(Path, "cwd", return_value=target):
            with self.assertRaises(SystemExit) as done:
                cli.cmd_check(cli.Workspace(cli.resolve_workspace(None)), argparse.Namespace(task=None))
            self.assertEqual(os.environ["PYTEST_ADDOPTS"], '-k "some tests"')
        self.assertEqual(done.exception.code, 0)
        self.assertTrue((self.root / ".agora" / "check-slots" / "queue.lock").is_file())
        self.assertFalse((target / ".agora" / "check-slots").exists())

    def test_stop_requested_aborts_waiting_cmd_check_with_distinct_message(self):
        config.save(self.root, {"check_concurrency": 1})
        meta = self._prepare_task("stop-wait")
        slots = checkqueue.slots_dir(self.root)
        flags = self.root / "flags"
        flags.mkdir()
        entered = flags / "entered-blocker"
        release = flags / "release-blocker"
        blocker_log = flags / "blocker.txt"

        blocker = self.ctx.Process(
            target=_slot_worker,
            args=(str(self.root), "blocker", str(entered), str(release), str(blocker_log)),
        )
        blocker.start()
        self.procs.append(blocker)
        waiting.wait_until(lambda: entered.exists(), message="blocker 未取得槽位", process=blocker)

        out_file = flags / "check-out.json"
        env = worktree.environment(meta)
        env[cli.LOCKED_ENV] = json.dumps(meta["commands"], ensure_ascii=False)
        waiter = self.ctx.Process(target=_cmd_check_worker, args=(meta["worktree"], env, str(out_file)))
        waiter.start()
        self.procs.append(waiter)

        waiting.wait_until(lambda: len(list(slots.glob("wait-*.json"))) == 1, message="cmd_check 未進入排隊", process=waiter)

        # 寫入 stop_requested，不釋放 blocker，等待中的 cmd_check 應主動結束
        (self.thread / "control.json").write_text(json.dumps({"stop_requested": True}), encoding="utf-8")
        waiter.join(15)
        self.assertEqual(waiter.exitcode, 0)  # _cmd_check_worker 正常捕獲 SystemExit 並記錄 exit code
        data = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertNotEqual(data["code"], 0)
        self.assertIn("stop_requested", data["output"])
        self.assertIn("未執行測試", data["output"])
        self.assertNotIn("驗證結果：exit=", data["output"])
        self.assertEqual(list(slots.glob("wait-*.json")), [])

        release.write_text("go", encoding="utf-8")
        blocker.join(15)
        self.assertEqual(blocker.exitcode, 0)
        self.assertEqual(list(slots.glob("slot-*.json")), [])


class TestQueueLineStripping(unittest.TestCase):
    def test_strip_queue_lines_removes_checkqueue_messages_only(self):
        raw = (
            "驗證指令：pytest（Python：python；來源：.agora/config.json）\n"
            "語法檢查：10 個檔案，0 個錯誤\n"
            "等待驗證中（第 1 位，前面：task-a (PID 100)）\n"
            "等待驗證中（急件，第 2 位，前面：[急件]task-b (PID 200)、PID 201）\n"
            "已取得驗證槽位，開始驗證（2026-12-07 07:30:00；槽位 1/1）\n"
            "開始驗證（急件；2026-12-07 07:30:01；槽位 1/2）\n"
            "test log mentions 等待驗證中 without queue format\n"
            "test log mentions 開始驗證 without slot format\n"
            "Ran 10 tests in 0.50s\n"
            "OK\n"
        )
        cleaned = checkqueue.strip_queue_lines(raw)
        self.assertNotIn("等待驗證中（", cleaned)
        self.assertNotIn("已取得驗證槽位，開始驗證（", cleaned)
        self.assertNotIn("開始驗證（急件；", cleaned)
        self.assertIn("test log mentions 等待驗證中 without queue format\n", cleaned)
        self.assertIn("test log mentions 開始驗證 without slot format\n", cleaned)
        self.assertIn("語法檢查：10 個檔案，0 個錯誤\n", cleaned)
        self.assertIn("Ran 10 tests in 0.50s\nOK\n", cleaned)

    def test_output_tail_strips_many_queue_lines_and_aligns_to_line_start(self):
        queue_spam = "".join(
            f"等待驗證中（第 1 位，前面：other-dispatch-{i:02d} (PID {1000 + i})）\n"
            for i in range(80)
        )
        diagnostic = (
            "======================================================================\n"
            "FAIL: test_demo (tests.test_app.AppTests.test_demo)\n"
            "----------------------------------------------------------------------\n"
            "AssertionError: 1 != 2\n"
            "----------------------------------------------------------------------\n"
            "Ran 12 tests in 0.42s\n\n"
            "FAILED (failures=1)\n"
        )
        raw = (
            "驗證指令：unittest\n"
            "語法檢查：5 個檔案，0 個錯誤\n"
            + queue_spam
            + "已取得驗證槽位，開始驗證（2026-12-07 07:35:00；槽位 1/1）\n"
            + diagnostic
        )
        tail = checkqueue.output_tail(raw, max_chars=3000)
        self.assertNotIn("等待驗證中", tail)
        self.assertNotIn("已取得驗證槽位", tail)
        self.assertIn("FAIL: test_demo (tests.test_app.AppTests.test_demo)", tail)
        self.assertIn("Ran 12 tests in 0.42s", tail)
        self.assertIn("FAILED (failures=1)", tail)

        # Truncation aligns to line start rather than cutting mid-line
        lines = "".join(f"line-{i:04d}-payload-abcdef\n" for i in range(30))
        aligned = checkqueue.output_tail(lines, max_chars=100)
        self.assertLessEqual(len(aligned), 100)
        self.assertTrue(aligned.startswith("line-"), f"unexpected mid-line cut: {aligned!r}")
        self.assertTrue(aligned.endswith("line-0029-payload-abcdef\n"))

        # Single line longer than max_chars still returns non-empty tail
        single = "z" * 200
        self.assertEqual(checkqueue.output_tail(single, max_chars=50), "z" * 50)


if __name__ == "__main__":
    unittest.main()
