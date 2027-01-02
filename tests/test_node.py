import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from agoralib import cli, node


SHA = "0123456789abcdef" * 2 + "01234567"


def task(task_id="job-1", **overrides):
    return dict({
        "id": task_id, "project": "Agora", "sha": SHA, "checks": ["unit"],
        "submitted_at": "2026-12-28T15:56:30+08:00", "submitter": "dispatch-pc", "version": 1,
    }, **overrides)


def pass_task(payload, _work_dir, _log):
    return node.ExecutionResult("passed", 0, payload["sha"])


class NodeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name) / "node"
        environment = patch.dict(os.environ, {"AGORA_NODE_HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        self.node = node.Node()

    def configure(self, **settings):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "config.json").write_text(json.dumps(settings), encoding="utf-8")

    def test_accept_is_idempotent_and_persisted_in_order(self):
        first = self.node.accept(task())
        same = task(sha=SHA.upper(), submitted_at="2026-12-28T07:56:30Z")
        self.assertEqual(first, node.Node().accept(same))
        self.assertEqual(first, node.Node().get_task("job-1"))
        self.assertEqual(first["status"], "queued")
        self.assertRegex(first["task"]["content_hash"], re.compile(r"^[0-9a-f]{64}$"))
        self.assertEqual(self.node.accept(task("JOB-1"))["sequence"], 2)
        self.assertEqual([entry["sequence"] for entry in self.node.list_queue()], [1, 2])

    def test_same_id_with_different_content_is_rejected(self):
        first = self.node.accept(task())
        with self.assertRaisesRegex(node.TaskRejected, "job-1.*different content"):
            self.node.accept(task(checks=["lint"]))
        self.assertEqual(self.node.list_queue(), [first])

    def test_invalid_tasks_and_empty_queries_write_nothing(self):
        self.assertIsNone(self.node.get_task("job-1"))
        self.assertEqual(self.node.list_queue(), [])
        invalid = [
            task(sha="main"), task(sha="g" * 40), task(sha=SHA[:-1]),
            task(checks="unit"), task(checks=["python -m pytest"]),
            task(checks=["unit;other"]), task(checks=["../unit"]),
            task(checks=[]), task("../job"), task(submitted_at="2026-12-28"),
            task(version=True), task(command="anything"),
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                with self.assertRaises(node.TaskRejected):
                    self.node.accept(payload)
                self.assertFalse(self.home.exists())

    def test_concurrent_accepts_share_one_sequence(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            entries = list(pool.map(lambda name: node.Node().accept(task(name)),
                                    ["job-1", "job-2", "job-1", "job-3"]))
        self.assertEqual(entries[0], entries[2])
        self.assertEqual([entry["sequence"] for entry in self.node.list_queue()], [1, 2, 3])

    def test_fifo_and_live_worker_lock_across_projects(self):
        self.node.accept(task("first"))
        self.node.accept(task("second", project="other"))
        started = threading.Event()
        release = threading.Event()
        calls = []
        running_counts = []

        def execute(payload, work_dir, log):
            calls.append(payload["id"])
            running = [entry for entry in self.node.list_queue() if entry["status"] == "running"]
            running_counts.append(len(running))
            self.assertTrue(work_dir.is_dir())
            if payload["id"] == "first":
                started.set()
                self.assertTrue(release.wait(10))
            return pass_task(payload, work_dir, log)

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(self.node.serve, once=True, executor=execute)
            try:
                self.assertTrue(started.wait(10))
                with self.assertRaises(node.NodeBusy):
                    node.Node().serve(once=True, executor=execute)
                owner = self.node.get_task("first")
                self.assertEqual(owner["pid"], os.getpid())
                self.assertIsNotNone(owner["pid_started"])
                self.node.accept(task("late"))
            finally:
                release.set()
            worker.result(timeout=10)
        lock = json.loads((self.home / "locks" / "serve.lock").read_text(encoding="utf-8"))
        self.assertEqual(lock, {key: owner[key] for key in ("pid", "pid_started")})
        self.assertEqual(calls, ["first", "second"])
        self.assertEqual(running_counts, [1, 1])
        self.assertEqual([entry["status"] for entry in self.node.list_queue()], ["passed", "passed", "queued"])
        result = self.node.get_task("first")
        self.assertEqual((result["actual_sha"], result["exit_code"]), (SHA, 0))
        self.assertLessEqual(result["started_at"], result["finished_at"])
        self.assertTrue(Path(result["log_path"]).is_file())

    def test_dead_worker_releases_lock_and_running_task_is_interrupted(self):
        self.node.accept(task("crash"))
        self.node.accept(task("next"))
        worker = subprocess.run(
            [sys.executable, "-c", "import os; from agoralib.node import Node; "
             "Node().serve(once=True, executor=lambda *args: os._exit(23))"],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(worker.returncode, 23, worker.stderr)
        running = self.node.get_task("crash")
        self.assertEqual(running["status"], "running")
        self.assertEqual(self.node.prune(yes=True), [])
        self.node.serve(once=True, executor=pass_task)
        self.assertEqual(self.node.get_task("crash")["status"], "interrupted")
        self.assertEqual(self.node.get_task("next")["status"], "passed")
        self.assertTrue(self.node.work_dir("crash").is_dir())

    def test_reused_pid_does_not_keep_running_task_alive(self):
        record = self.node.accept(task())
        record.update(status="running", pid=os.getpid(), pid_started=node.jobs.pid_started(os.getpid()) - 1,
                      started_at=node._now().isoformat())
        self.node._write(record)
        self.node.serve(once=True, executor=pass_task)
        self.assertEqual(self.node.get_task("job-1")["status"], "interrupted")

    def test_cleanup_requires_acknowledgment_or_retention_expiry(self):
        self.node.accept(task("collected"))
        self.node.accept(task("expired"))
        self.node.accept(task("recent"))
        self.node.accept(task("interrupted"))
        self.node.serve(once=True, executor=lambda payload, *args: node.ExecutionResult(
            "interrupted" if payload["id"] == "interrupted" else "passed", 0))
        self.node.get_task("collected")
        self.assertEqual(self.node.prune(yes=True), [])
        self.node.acknowledge_result("collected")
        old = self.node.get_task("expired")
        old["finished_at"] = (node._now() - timedelta(days=8)).isoformat()
        self.node._write(old)
        self.assertEqual([item["action"] for item in self.node.prune()], ["eligible", "eligible"])
        self.assertTrue(self.node.work_dir("collected").is_dir())
        self.assertEqual([item["action"] for item in self.node.prune(yes=True)], ["removed", "removed"])
        self.assertFalse(self.node.work_dir("collected").exists())
        self.assertFalse(self.node.work_dir("expired").exists())
        self.assertTrue(self.node.work_dir("recent").is_dir())
        self.assertTrue(self.node.work_dir("interrupted").is_dir())
        self.assertTrue(Path(self.node.get_task("collected")["log_path"]).is_file())

    def test_cleanup_records_sharing_failure_and_worker_retries(self):
        self.configure(retention_days=0)
        self.node.accept(task())
        with patch.object(node.shutil, "rmtree", side_effect=PermissionError("work directory is locked")):
            self.node.serve(once=True, executor=pass_task)
        self.assertTrue(self.node.work_dir("job-1").is_dir())
        self.assertIn("work directory is locked", (self.home / "logs" / "prune.log").read_text(encoding="utf-8"))
        self.node.serve(once=True, executor=pass_task)
        self.assertFalse(self.node.work_dir("job-1").exists())
        self.assertEqual(self.node.get_task("job-1")["status"], "passed")

    def test_local_executor_validates_all_names_before_launch(self):
        self.configure(checks={"unit": [sys.executable, "-c", "raise SystemExit(1)"]})
        self.node.accept(task(checks=["unit", "unknown"]))
        with patch.object(node.jobs, "run_verification_command") as run:
            self.node.serve(once=True)
        run.assert_not_called()
        record = self.node.get_task("job-1")
        self.assertEqual(record["status"], "rejected")
        self.assertIn("unknown", Path(record["log_path"]).read_text(encoding="utf-8"))

    def test_local_executor_runs_configured_argv_in_task_directory(self):
        self.configure(checks={"unit": [sys.executable, "-c", "from pathlib import Path; "
                                        "Path('marker').touch(); print('result'); raise SystemExit(4)"]})
        self.node.accept(task())
        self.node.serve(once=True)
        record = self.node.get_task("job-1")
        self.assertEqual((record["status"], record["exit_code"], record["actual_sha"]), ("failed", 4, None))
        self.assertTrue((self.node.work_dir("job-1") / "marker").is_file())
        self.assertIn("result", Path(record["log_path"]).read_text(encoding="utf-8"))

    def test_cli_serve_once_queue_and_prune_do_not_require_project_workspace(self):
        self.configure(checks={"unit": [sys.executable, "-c", "print('ok')"]})
        self.node.accept(task())
        with patch.object(cli, "resolve_workspace", side_effect=AssertionError("requires workspace")):
            cli.main(["node", "serve", "--once"])
            with redirect_stdout(io.StringIO()) as output:
                cli.main(["node", "queue"])
            self.assertEqual(json.loads(output.getvalue())[0]["status"], "passed")
            self.node.acknowledge_result("job-1")
            with redirect_stdout(io.StringIO()) as output:
                cli.main(["node", "prune"])
            self.assertEqual(json.loads(output.getvalue())[0]["action"], "eligible")
            self.assertTrue(self.node.work_dir("job-1").is_dir())
            with redirect_stdout(io.StringIO()) as output:
                cli.main(["node", "prune", "--yes"])
            self.assertEqual(json.loads(output.getvalue())[0]["action"], "removed")

    def test_unknown_pid_created_time_is_not_alive(self):
        record = self.node.accept(task())
        record.update(status="running", pid=99999, pid_started=None, started_at=node._now().isoformat())
        self.node._write(record)
        with patch.object(node.jobs, "pid_alive", return_value=True), \
                patch.object(node.jobs, "pid_started", return_value=None):
            self.assertEqual(node.pid_status(record), "unknown")
            self.assertFalse(node._owner_alive(record))
            self.node.serve(once=True, executor=pass_task)
        self.assertEqual(self.node.get_task("job-1")["status"], "interrupted")

    def test_local_executor_timeout_sets_timeout_status_and_recovery(self):
        self.configure(
            checks={"unit": [sys.executable, "-c", "import time; time.sleep(5)"]},
            timeout_seconds=0.2,
        )
        self.node.accept(task())
        self.node.serve(once=True)
        record = self.node.get_task("job-1")
        self.assertEqual(record["status"], "timeout")
        self.assertIn("驗證逾時", record["error"])
        self.assertTrue(record.get("recovery"))

    def test_snapshot_executor_rejects_sha_project_and_trust_mismatches(self):
        from agoralib import dispatchnode, trust

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        repo = base / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
        (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "--quiet", "-m", "init"], cwd=repo, check=True)

        snap = dispatchnode.create_snapshot(repo, base / "scratch", "snap-1")
        bundle_bytes = snap.bundle_path.read_bytes()
        trust_store = base / "trusted_workspaces.json"
        trusted_ws = base / "node-ws"
        trusted_ws.mkdir()
        (trusted_ws / ".agora").mkdir()
        (trusted_ws / ".agora" / "config.json").write_text("{}", encoding="utf-8")

        checks = {"unit": [sys.executable, "-c", "print('snap-ok')"]}
        executor = node.SnapshotExecutor(self.node, checks, trust_store_path=trust_store)

        # 1. SHA mismatch
        self.node.accept_snapshot(task("job-sha", project="Agora", sha="0" * 40), bundle_bytes)
        self.node.serve(once=True, executor=executor)
        rec = self.node.get_task("job-sha")
        self.assertEqual(rec["status"], "rejected")
        self.assertIn("SHA 不符", rec["error"])

        # 2. node-project.json missing / mismatch
        self.node.accept_snapshot(task("job-proj", project="Agora", sha=snap.commit_sha), bundle_bytes)
        self.node.serve(once=True, executor=executor)
        rec = self.node.get_task("job-proj")
        self.assertEqual(rec["status"], "rejected")
        self.assertIn("node-project.json 不符", rec["error"])

        # Register node-project.json with matching workspace, but untrusted
        self.node.project_config_path("Agora").parent.mkdir(parents=True, exist_ok=True)
        self.node.project_config_path("Agora").write_text(
            json.dumps({
                "version": 1,
                "project": "Agora",
                "workspace": str(trusted_ws),
                "repo_id": trust.repo_identity(repo),
            }),
            encoding="utf-8",
        )

        # 3. agora trust mismatch
        self.node.accept_snapshot(task("job-trust", project="Agora", sha=snap.commit_sha), bundle_bytes)
        self.node.serve(once=True, executor=executor)
        rec = self.node.get_task("job-trust")
        self.assertEqual(rec["status"], "rejected")
        self.assertIn("agora trust 不符", rec["error"])

        # 4. Grant trust -> passes
        trust.grant(trusted_ws, store_path=trust_store)
        self.node.accept_snapshot(task("job-ok", project="Agora", sha=snap.commit_sha), bundle_bytes)
        self.node.serve(once=True, executor=executor)
        rec = self.node.get_task("job-ok")
        self.assertEqual(rec["status"], "passed")
        self.assertEqual(rec["actual_sha"], snap.commit_sha)
        self.assertTrue(rec["node_trust"]["trusted"])
        self.assertTrue(rec["node_project"]["valid"])
