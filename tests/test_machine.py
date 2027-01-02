"""單機機器准入（machine admission）與 Agora 完整驗證接入測試。

所有測試皆以暫存目錄覆寫 AGORA_MACHINE_LOCK_PATH，絕不觸碰系統 C:\\ProgramData。
"""

import argparse
import io
import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agoralib import checkqueue, cli, config, jobs, machine


def _machine_worker(lock_path: str, source: str, entered_file: str, release_file: str,
                    order_file: str = "", poll_interval: float = 0.03):
    """子程序：取得機器准入後寫入 order_file 與 entered_file，等到 release_file 出現才釋放。"""
    with machine.acquire_admission(
        source=source,
        job_class="heavy",
        lock_path=Path(lock_path),
        poll_interval=poll_interval,
    ):
        if order_file:
            with open(order_file, "a", encoding="utf-8") as f:
                f.write(source + "\n")
                f.flush()
        Path(entered_file).write_text(str(os.getpid()), encoding="utf-8")
        deadline = time.monotonic() + 30.0
        while not Path(release_file).exists():
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{source} 等待 release 旗標逾時")
            time.sleep(0.03)


def _run_command_worker(lock_path: str, source: str, child_started_file: str,
                        child_release_file: str, result_file: str):
    """子程序：透過 machine.run_command 啟動子程序樹並等待其結束。"""
    child_code = (
        "import os, pathlib, time\n"
        f"pathlib.Path({child_started_file!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "deadline = time.monotonic() + 30.0\n"
        f"while not pathlib.Path({child_release_file!r}).exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.03)\n"
    )
    code = machine.run_command(
        [sys.executable, "-c", child_code],
        source=source,
        lock_path=Path(lock_path),
    )
    Path(result_file).write_text(str(code), encoding="utf-8")


def _nested_check_worker(lock_path: str, token: str, out_file: str):
    """子程序：驗證 check_nested_admission 的結果。"""
    res = machine.check_nested_admission(Path(lock_path), token=token)
    Path(out_file).write_text(json.dumps({"reused": res is not None}), encoding="utf-8")


class MachineAdmissionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.lock_path = self.root / "machine" / "heavy.lock"
        self.env_patch = patch.dict(os.environ, {machine.MACHINE_LOCK_ENV: str(self.lock_path)})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _wait_file(self, path: Path, timeout: float = 15.0):
        deadline = time.monotonic() + timeout
        while not path.exists():
            if time.monotonic() >= deadline:
                self.fail(f"等待檔案逾時：{path}")
            time.sleep(0.03)

    def test_fifo_queue_order_across_processes(self):
        ctx = multiprocessing.get_context("spawn")
        order_file = self.root / "order.txt"
        rel1, rel2, rel3 = self.root / "rel1", self.root / "rel2", self.root / "rel3"
        ent1, ent2, ent3 = self.root / "ent1", self.root / "ent2", self.root / "ent3"

        p1 = ctx.Process(target=_machine_worker, args=(str(self.lock_path), "job-1", str(ent1), str(rel1), str(order_file)))
        p1.start()
        self.addCleanup(lambda: p1.terminate() if p1.is_alive() else None)
        self._wait_file(ent1)

        # job-2 先排隊，等票檔建立後再啟動 job-3，確保明確的票號順序
        p2 = ctx.Process(target=_machine_worker, args=(str(self.lock_path), "job-2", str(ent2), str(rel2), str(order_file)))
        p2.start()
        self.addCleanup(lambda: p2.terminate() if p2.is_alive() else None)

        q_dir = machine.queue_dir_for(self.lock_path)
        deadline = time.monotonic() + 10.0
        while len(list(q_dir.glob("wait-*.json"))) < 1:
            if time.monotonic() >= deadline:
                self.fail("job-2 票檔未出現")
            time.sleep(0.03)

        p3 = ctx.Process(target=_machine_worker, args=(str(self.lock_path), "job-3", str(ent3), str(rel3), str(order_file)))
        p3.start()
        self.addCleanup(lambda: p3.terminate() if p3.is_alive() else None)

        deadline = time.monotonic() + 10.0
        while len(list(q_dir.glob("wait-*.json"))) < 2:
            if time.monotonic() >= deadline:
                self.fail("job-3 票檔未出現")
            time.sleep(0.03)

        st = machine.get_status(self.lock_path)
        self.assertTrue(st["held"])
        self.assertEqual(st["holder"]["source"], "job-1")
        self.assertEqual([w["source"] for w in st["waiters"]], ["job-2", "job-3"])

        rel1.write_text("go", encoding="utf-8")
        p1.join(timeout=10)
        self._wait_file(ent2)
        self.assertFalse(ent3.exists())

        rel2.write_text("go", encoding="utf-8")
        p2.join(timeout=10)
        self._wait_file(ent3)

        rel3.write_text("go", encoding="utf-8")
        p3.join(timeout=10)

        self.assertEqual(order_file.read_text(encoding="utf-8").splitlines(), ["job-1", "job-2", "job-3"])

    def test_next_job_waits_for_process_tree_drain_after_holder_killed(self):
        # 情境 A：實際強殺 run_command 監督程序後，確認子程序樹被清空且下一份能順利接手
        ctx = multiprocessing.get_context("spawn")
        child_started = self.root / "child_started"
        child_release = self.root / "child_release"
        result_file = self.root / "res1"

        p1 = ctx.Process(
            target=_run_command_worker,
            args=(str(self.lock_path), "killed-holder", str(child_started), str(child_release), str(result_file)),
        )
        p1.start()
        self._wait_file(child_started)
        child_pid = int(child_started.read_text(encoding="utf-8").strip())

        p1.kill()
        p1.join(timeout=10)

        with machine.acquire_admission(source="next-job", lock_path=self.lock_path, poll_interval=0.03):
            self.assertFalse(jobs.pid_alive(child_pid))

        # 情境 B：若前一任殘留程序樹尚未結束，下一份必須等到該程序樹退出後才能拿到准入
        sleeper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(0.6)"],
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform.startswith("win") else 0,
        )
        self.addCleanup(lambda: sleeper.kill() if sleeper.poll() is None else None)
        machine.ensure_machine_dir(self.lock_path.parent)
        machine.status_path_for(self.lock_path).write_text(json.dumps({
            "admission_id": "crashed-prev",
            "source": "prev-job",
            "class": "heavy",
            "pid": 999999,
            "child_pid": sleeper.pid,
            "child_pid_started": jobs.pid_started(sleeper.pid),
            "pgid": sleeper.pid,
        }), encoding="utf-8")

        entered_at = None
        with machine.acquire_admission(source="wait-drain", lock_path=self.lock_path, poll_interval=0.03):
            entered_at = time.monotonic()
            self.assertIsNotNone(sleeper.poll())
        self.assertIsNotNone(entered_at)

    def test_nested_admission_reuses_valid_token_and_ignores_stale_or_foreign(self):
        with machine.acquire_admission(source="parent-job", lock_path=self.lock_path) as adm:
            token = adm["token"]
            # 同程序內巢狀呼叫應沿用而不自鎖
            with machine.acquire_admission(source="child-in-same-proc", lock_path=self.lock_path) as nested:
                self.assertTrue(nested["nested"])
                self.assertEqual(nested["admission_id"], adm["admission_id"])

            # 子程序在程序樹內應沿用
            out_valid = self.root / "nested_valid.json"
            ctx = multiprocessing.get_context("spawn")
            child = ctx.Process(target=_nested_check_worker, args=(str(self.lock_path), token, str(out_valid)))
            child.start()
            child.join(timeout=10)
            self.assertTrue(json.loads(out_valid.read_text(encoding="utf-8"))["reused"])

            # 別台機器的 token 應被忽略
            payload = machine.decode_admission_token(token)
            foreign_token = machine.encode_admission_token({**payload, "machine_id": "other-machine-xyz"})
            self.assertIsNone(machine.check_nested_admission(self.lock_path, token=foreign_token))

            # 非該程序樹（假造其他 holder_pid）應被忽略
            wrong_tree_token = machine.encode_admission_token({**payload, "holder_pid": 999999, "holder_pid_started": None})
            self.assertIsNone(machine.check_nested_admission(self.lock_path, token=wrong_tree_token))

        # 准入釋放後，原本的 token 已過期，應被忽略
        self.assertIsNone(machine.check_nested_admission(self.lock_path, token=token))

    def test_unreadable_pid_creation_time_shows_unknown_and_does_not_steal_lock(self):
        ctx = multiprocessing.get_context("spawn")
        ent1 = self.root / "ent1"
        rel1 = self.root / "rel1"
        p1 = ctx.Process(target=_machine_worker, args=(str(self.lock_path), "admin-job", str(ent1), str(rel1)))
        p1.start()
        self.addCleanup(lambda: p1.terminate() if p1.is_alive() else None)
        self._wait_file(ent1)

        try:
            with patch.object(jobs, "_win_process", return_value=(True, None)), \
                 patch.object(jobs, "pid_started", return_value=None):
                st = machine.get_status(self.lock_path)
                self.assertTrue(st["held"])
                self.assertEqual(st["holder"]["pid_status"], "未知")
                rendered = "\n".join(machine.format_status_lines(st))
                self.assertIn("未知", rendered)

                # 即使讀不到建立時間，第二個請求者絕不能把持有者當成已死而搶走鎖
                with self.assertRaises(machine.MachineQueueTimeout):
                    with machine.acquire_admission(
                        source="contender",
                        lock_path=self.lock_path,
                        queue_timeout=0.15,
                        poll_interval=0.03,
                    ):
                        pass
        finally:
            rel1.write_text("go", encoding="utf-8")
            p1.join(timeout=10)

    def test_queue_timeout_displays_holder_info(self):
        ctx = multiprocessing.get_context("spawn")
        ent1 = self.root / "ent1"
        rel1 = self.root / "rel1"
        p1 = ctx.Process(target=_machine_worker, args=(str(self.lock_path), "dlb4_web/stress", str(ent1), str(rel1)))
        p1.start()
        self.addCleanup(lambda: p1.terminate() if p1.is_alive() else None)
        self._wait_file(ent1)

        try:
            with self.assertRaises(machine.MachineQueueTimeout) as cm:
                with machine.acquire_admission(
                    source="agora/check",
                    lock_path=self.lock_path,
                    queue_timeout=0.15,
                    poll_interval=0.03,
                ):
                    pass
            msg = str(cm.exception)
            self.assertIn("dlb4_web/stress", msg)
            self.assertIn("heavy", msg)
            self.assertIn("已執行", msg)
        finally:
            rel1.write_text("go", encoding="utf-8")
            p1.join(timeout=10)

    def test_shared_dir_creation_failure_raises_explicit_error(self):
        bad_dir = self.root / "blocked_parent"
        with patch.object(Path, "mkdir", side_effect=PermissionError(5, "Access is denied")):
            with self.assertRaises(machine.MachinePermissionError) as cm:
                machine.ensure_machine_dir(bad_dir)
        self.assertIn("系統管理員", str(cm.exception))
        self.assertIn("ACL", str(cm.exception))

    def test_verification_execution_timeout_starts_after_machine_admission(self):
        ctrl_root = self.root / "proj"
        ctrl_root.mkdir()
        ctx = multiprocessing.get_context("spawn")
        ent1 = self.root / "ent1"
        rel1 = self.root / "rel1"
        p1 = ctx.Process(target=_machine_worker, args=(str(self.lock_path), "other-proj", str(ent1), str(rel1)))
        p1.start()
        self.addCleanup(lambda: p1.terminate() if p1.is_alive() else None)
        self._wait_file(ent1)

        def release_later():
            time.sleep(0.35)
            rel1.write_text("go", encoding="utf-8")

        import threading
        t = threading.Thread(target=release_later, daemon=True)
        t.start()

        verif = checkqueue.Verification(ctrl_root, ctrl_root, "check", timeout_seconds=0.5)
        with verif.acquire(label="test-task"):
            # 雖然排隊等了 >= 0.35 秒，但執行逾時從拿到准入才起算，此時不應逾時
            self.assertGreaterEqual(verif.wait_seconds, 0.25)
            self.assertFalse(verif.interrupted())
        p1.join(timeout=10)

    def test_abort_check_exits_machine_admission_queue(self):
        ctrl_root = self.root / "proj_abort"
        thread_dir = ctrl_root / ".agora" / "threads" / "t1"
        thread_dir.mkdir(parents=True)

        ctx = multiprocessing.get_context("spawn")
        ent1 = self.root / "ent1"
        rel1 = self.root / "rel1"
        p1 = ctx.Process(target=_machine_worker, args=(str(self.lock_path), "holder-proj", str(ent1), str(rel1)))
        p1.start()
        self.addCleanup(lambda: p1.terminate() if p1.is_alive() else None)
        self._wait_file(ent1)

        verif = checkqueue.Verification(ctrl_root, ctrl_root, "check", timeout_seconds=60, thread=thread_dir, dispatch_id="d1")

        def trigger_abort():
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                matches = checkqueue.matching_verifications(ctrl_root, thread_dir)
                if matches and matches[0].get("waiting_machine"):
                    checkqueue.matching_verifications(ctrl_root, thread_dir, request_abort=True)
                    return
                time.sleep(0.03)

        import threading
        t = threading.Thread(target=trigger_abort, daemon=True)
        t.start()

        try:
            with self.assertRaises(checkqueue.CheckStopped):
                with verif.acquire(label="d1"):
                    self.fail("不應進入執行階段")
            self.assertEqual(verif.status, "aborted")
        finally:
            rel1.write_text("go", encoding="utf-8")
            p1.join(timeout=10)

    def test_machine_cli_status_and_run(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            cli.main(["machine", "status", "--json"])
        st = json.loads(out.getvalue())
        self.assertFalse(st["held"])
        self.assertEqual(st["waiters"], [])

        with self.assertRaises(SystemExit) as cm:
            cli.main(["machine", "run", "--source", "cli-test", "--", sys.executable, "-c", "import sys; sys.exit(7)"])
        self.assertEqual(cm.exception.code, 7)


if __name__ == "__main__":
    unittest.main()
