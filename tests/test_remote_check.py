"""Offline checks for the temporary remote verification entry point."""

from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

from tools import remote_check as check


RUN_ID = "a" * 32
CONFIG = {"host": "test-machine", "root": r"C:\Remote Check", "python": r"C:\Python\python.exe"}
UNITTEST_OUTPUT = (
    b"..F\r\n======================================================================\r\n"
    b"FAIL: test_example (test_example.Example.test_example)\r\n"
    b"----------------------------------------------------------------------\r\n"
    b"Ran 3 tests in 0.1s\r\n\r\nFAILED (failures=1)\r\n"
)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        directory = resources.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        self.repo = self.root / "local"
        self.scratch = self.root / "scratch"
        self.repo.mkdir()
        self.scratch.mkdir()
        self.git("init", "--quiet")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.write(".gitignore", "ignored.txt\nforced.txt\n")
        self.write("tracked.txt", "HEAD\n")
        self.write("deleted.txt", "delete me\n")
        self.write(".agora/placed-in-head.txt", "exclude even if tracked\n")
        self.write("nested/venv/placed-in-head.txt", "exclude even if nested\n")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "Fixture")
        self.write("tracked.txt", "staged\n")
        self.git("add", "tracked.txt")
        self.write("tracked.txt", "working copy\n")
        (self.repo / "deleted.txt").unlink()
        self.write("untracked.txt", "untracked\n")
        self.write("ignored.txt", "leave out\n")
        self.write("forced.txt", "staged\n")
        self.git("add", "--force", "forced.txt")
        self.write("forced.txt", "force-added working copy\n")
        self.write(".venv/new.txt", "leave out\n")
        self.write("venv/new.txt", "leave out\n")
        self.write(".agora/new.txt", "leave out\n")

    def write(self, relative, content):
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())

    def git(self, *args, cwd=None):
        return check.git(args, cwd or self.repo)

    def assert_no_refs(self):
        self.assertEqual(self.git("for-each-ref", "refs/agora-remote-check"), b"")
        bare = self.scratch / "snapshot.git"
        self.assertEqual(self.git("for-each-ref", "refs/agora-remote-check", cwd=bare), b"")

    def test_snapshot_preserves_source_and_excludes_ignored_and_control_files(self):
        head = self.git("rev-parse", "HEAD")
        branch = self.git("symbolic-ref", "HEAD")
        index = self.repo / ".git" / "index"
        index_bytes = index.read_bytes()
        files = {
            path: path.read_bytes() for path in self.repo.rglob("*")
            if path.is_file() and ".git" not in path.relative_to(self.repo).parts
        }
        bundle = check.create_bundle(self.repo, self.scratch, RUN_ID)
        self.assert_no_refs()
        received = self.root / "received"
        received.mkdir()
        self.git("init", "--quiet", cwd=received)
        self.git("fetch", str(bundle), f"refs/agora-remote-check/{RUN_ID}", cwd=received)
        self.assertEqual(
            self.git("ls-tree", "-r", "--name-only", "FETCH_HEAD", cwd=received).splitlines(),
            [b".gitignore", b"forced.txt", b"tracked.txt", b"untracked.txt"],
        )
        self.assertEqual(self.git("show", "FETCH_HEAD:forced.txt", cwd=received), b"force-added working copy")
        self.assertEqual(self.git("show", "FETCH_HEAD:tracked.txt", cwd=received), b"working copy")
        self.assertEqual(self.git("show", "FETCH_HEAD:untracked.txt", cwd=received), b"untracked")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("symbolic-ref", "HEAD"), branch)
        self.assertEqual(index.read_bytes(), index_bytes)
        self.assertEqual({
            path: path.read_bytes() for path in self.repo.rglob("*")
            if path.is_file() and ".git" not in path.relative_to(self.repo).parts
        }, files)

    def check_ref_cleanup(self, failure):
        git = check.git

        def fail_bundle(args, cwd, env=None, **kwargs):
            if args[0] == "bundle":
                self.assertEqual(
                    git(["for-each-ref", "--format=%(refname)"], cwd, env),
                    f"refs/agora-remote-check/{RUN_ID}".encode(),
                )
                raise failure
            return git(args, cwd, env, **kwargs)

        with patch.object(check, "git", side_effect=fail_bundle):
            with self.assertRaises(type(failure)):
                check.create_bundle(self.repo, self.scratch, RUN_ID)
        self.assert_no_refs()

    def test_ref_is_deleted_on_git_failure(self):
        self.check_ref_cleanup(check.CheckError("bundle failed"))

    def test_ref_is_deleted_on_interrupt(self):
        self.check_ref_cleanup(KeyboardInterrupt())


class FakeSSH:
    def __init__(self, code, startup_ok=True):
        self.input = []
        self.stdin = self
        self.stdout = io.BytesIO(
            b"Agora remote check: waiting for the node lock\n" + check.READY + b"\r\n" + UNITTEST_OUTPUT
            if startup_ok else b"",
        )
        self.returncode = None if startup_ok else code
        self.code = code
        self.eof_code = None

    def write(self, data):
        self.input.append(data)
        if data == b"uploaded\n":
            self.returncode = self.code

    def flush(self):
        pass

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None and timeout is not None:
            raise subprocess.TimeoutExpired("ssh", timeout)
        return self.returncode

    def close(self):
        if self.returncode is None and self.eof_code is not None:
            self.returncode = self.eof_code

    def kill(self):
        self.returncode = 255


class TransportTests(unittest.TestCase):
    def run_fake_ssh(self, code, *, startup_ok=True, scp_code=0, ids=()):
        resources = ExitStack()
        self.addCleanup(resources.close)
        ssh = FakeSSH(code, startup_ok=startup_ok)
        output = io.BytesIO()
        stdout = type("Stdout", (), {"buffer": output})()
        resources.enter_context(redirect_stdout(stdout))
        popen = resources.enter_context(patch.object(check.subprocess, "Popen", return_value=ssh))
        scp = resources.enter_context(patch.object(
            check.subprocess, "run", return_value=subprocess.CompletedProcess([], scp_code),
        ))

        def call():
            return check.run_remote(CONFIG, Path("snapshot.bundle"), RUN_ID, ids)

        return call, ssh, output, popen, scp

    def test_forwards_success_and_failure_codes_and_unittest_bytes(self):
        for wire_code, expected in ((64, 0), (65, 1), (66, 2), (69, 5)):
            with self.subTest(wire_code=wire_code):
                call, ssh, output, popen, scp = self.run_fake_ssh(wire_code)
                self.assertEqual(call(), expected)
                self.assertEqual(
                    output.getvalue(),
                    b"Agora remote check: waiting for the node lock\n" + UNITTEST_OUTPUT,
                )
                self.assertEqual(json.loads(ssh.input[0])["run_id"], RUN_ID)
                self.assertEqual(ssh.input[-1], b"uploaded\n")
                self.assertEqual(popen.call_args.args[0][0], "ssh")
                if os.name == "nt":
                    self.assertEqual(popen.call_args.kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)
                self.assertEqual(scp.call_args.args[0][0], "scp")
                self.assertEqual(scp.call_args.args[0][-1],
                                 f"test-machine:/C:/Remote Check/runs/{RUN_ID}/snapshot.bundle")

    def test_ssh_failure_does_not_start_scp(self):
        call, _, _, _, scp = self.run_fake_ssh(255, startup_ok=False)
        with self.assertRaisesRegex(check.CheckError, "startup failed"):
            call()
        scp.assert_not_called()

    def test_targeted_run_sends_ids_and_bounds_upload_time(self):
        ids = ("test_example", "test_other.Case.test_failure")
        execute, ssh, _, _, scp = self.run_fake_ssh(65, ids=ids)
        self.assertEqual(execute(), 1)
        self.assertEqual(json.loads(ssh.input[0])["ids"], list(ids))
        self.assertEqual(scp.call_args.kwargs["timeout"], check.TARGET_UPLOAD_SECONDS)

    def test_scp_failure_closes_ssh_without_signaling_upload(self):
        call, ssh, _, _, _ = self.run_fake_ssh(64, scp_code=1)
        with self.assertRaisesRegex(check.CheckError, "scp transfer failed"):
            call()
        self.assertEqual(ssh.returncode, 255)
        self.assertNotIn(b"uploaded\n", ssh.input)

    def test_scp_failure_allows_remote_supervisor_to_cancel_on_eof(self):
        call, ssh, _, _, _ = self.run_fake_ssh(64, scp_code=1)
        ssh.eof_code = check.INFRA_FAILURE
        with self.assertRaisesRegex(check.CheckError, "scp transfer failed"):
            call()
        self.assertEqual(ssh.returncode, check.INFRA_FAILURE)
        self.assertNotIn(b"uploaded\n", ssh.input)

    def test_remote_setup_failure_is_not_a_test_result(self):
        call, _, _, _, _ = self.run_fake_ssh(125)
        with self.assertRaisesRegex(check.CheckError, "remote environment failed"):
            call()

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell bootstrap")
    def test_powershell_bootstrap_preserves_stdin_and_exit_status(self):
        command = check.ssh_command(dict(CONFIG, python=sys.executable))
        powershell = command[command.index("powershell.exe"):]
        source = (
            "import sys\n"
            "def remote_main(job):\n"
            "    print(sys.stdin.buffer.readline().decode().strip(), flush=True)\n"
            "    return 65\n"
        )
        result = subprocess.run(
            powershell, input=json.dumps({"source": source}).encode() + b"\nuploaded\n",
            capture_output=True, timeout=15, **check.NO_WINDOW,
        )
        self.assertEqual(result.returncode, 65, result.stderr.decode(errors="replace"))
        self.assertEqual(result.stdout.strip(), b"uploaded")


class EntryPointTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        directory = resources.enter_context(tempfile.TemporaryDirectory())
        self.config = Path(directory) / "remote-check.json"
        self.stdout = resources.enter_context(redirect_stdout(io.StringIO()))
        self.stderr = resources.enter_context(redirect_stderr(io.StringIO()))

    def test_missing_config_uses_current_python_locally(self):
        with patch.object(check.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)) as run:
            self.assertEqual(check.main(self.config), 1)
        run.assert_called_once_with([sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                                    **check.NO_WINDOW)
        self.assertIn("running unittest locally", self.stdout.getvalue())

    def test_configured_ssh_failure_does_not_fall_back(self):
        self.config.write_text(json.dumps(CONFIG), encoding="utf-8")
        with patch.object(check, "create_bundle", return_value=Path("snapshot.bundle")), \
                patch.object(check, "run_remote", side_effect=OSError("ssh unavailable")), \
                patch.object(check.subprocess, "run") as run:
            self.assertEqual(check.main(self.config, ids=("test_example",)), check.INFRA_FAILURE)
        run.assert_not_called()
        self.assertIn("ssh unavailable", self.stderr.getvalue())
        self.assertEqual(self.stdout.getvalue(), "")

    def test_targeted_run_without_configuration_never_runs_locally(self):
        with patch.object(check.subprocess, "run") as run:
            self.assertEqual(check.main(self.config, ids=("test_example",)), check.INFRA_FAILURE)
        run.assert_not_called()
        self.assertIn("requires ~/.agora/remote-check.json", self.stderr.getvalue())

    def test_invalid_configuration_never_runs_local_tests(self):
        self.config.write_text("{}", encoding="utf-8")
        with patch.object(check.subprocess, "run") as run:
            self.assertEqual(check.main(self.config), check.INFRA_FAILURE)
        run.assert_not_called()
        self.assertIn("SSH alias", self.stderr.getvalue())

    def test_local_snapshot_directory_cleans_readonly_files(self):
        self.config.write_text(json.dumps(CONFIG), encoding="utf-8")

        def create_bundle(workspace, scratch, run_id):
            pack = scratch / "snapshot.git" / "objects" / "pack" / "sample.idx"
            pack.parent.mkdir(parents=True)
            pack.touch()
            pack.chmod(stat.S_IREAD)
            return scratch / "snapshot.bundle"

        with patch.object(check, "create_bundle", side_effect=create_bundle) as create, \
                patch.object(check, "run_remote", return_value=0):
            self.assertEqual(check.main(self.config), 0)
        self.assertFalse(create.call_args.args[1].exists())

    def test_local_rerun_accepts_an_unittest_failure_id(self):
        root = Path(check.__file__).resolve().parents[1]
        result = subprocess.run(
            [sys.executable, str(root / "tools" / "run_unittest.py"),
             "--", "test_remote_check.LeaseTests.test_heartbeat_expiry"],
            cwd=root, capture_output=True, timeout=15, **check.NO_WINDOW,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertIn(b"Ran 1 test ", result.stderr)


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        self.root = Path(resources.enter_context(tempfile.TemporaryDirectory()))
        self.lease = unittest.mock.Mock()
        self.job = {"root": str(self.root), "source": "# fixture\n", "run_id": RUN_ID}
        self.stderr = resources.enter_context(redirect_stderr(io.StringIO()))
        resources.enter_context(redirect_stdout(io.StringIO()))
        resources.enter_context(patch.object(check, "schtasks", return_value=""))

    def test_cleans_runs_and_retains_five_logs_after_worker(self):
        abandoned = self.root / "runs" / ("b" * 32)
        self.write_readonly_pack(abandoned, "sample.idx")
        unrelated = self.root / "runs" / "unrelated"
        unrelated.mkdir()
        logs = self.root / "logs"
        logs.mkdir()
        for timestamp in range(10, 16):
            (logs / f"{timestamp}-{'b' * 32}.log").touch()

        def worker(run, lease, log):
            self.assertEqual(run.name, RUN_ID)
            self.assertFalse(abandoned.exists())
            self.assertIs(lease, self.lease)
            self.write_readonly_pack(run, "sample.pack")
            log.write(UNITTEST_OUTPUT)
            return 65

        with patch.object(check.time, "time_ns", return_value=16), \
                patch.object(check, "ClientLease", return_value=self.lease), \
                patch.object(check, "node_lock", return_value=nullcontext()), \
                patch.object(check, "run_worker", side_effect=worker):
            self.assertEqual(check.remote_main(self.job), 65)
        self.assertEqual(list((self.root / "runs").iterdir()), [unrelated])
        logs = sorted(logs.iterdir(), key=lambda path: int(path.name.split("-", 1)[0]))
        self.assertEqual(len(logs), 5)
        self.assertTrue(logs[0].name.startswith("12-"))
        self.assertEqual(logs[-1].read_bytes(), UNITTEST_OUTPUT)

    def test_targeted_run_records_ids_and_maps_interactive_login_failure(self):
        ids = ["test_example.Case.test_failure"]

        def worker(run, lease, log):
            self.assertEqual(json.loads((run / "ids.json").read_text(encoding="utf-8")), ids)
            raise check.CheckError(check.LOGIN_REQUIRED)

        with patch.object(check, "ClientLease", return_value=self.lease), \
                patch.object(check, "node_lock", return_value=nullcontext()) as lock, \
                patch.object(check, "run_worker", side_effect=worker):
            self.assertEqual(check.remote_main(dict(self.job, ids=ids)), check.INFRA_FAILURE)
        lock.assert_called_once_with(self.root, self.lease, timeout=check.TARGET_LOCK_SECONDS)
        self.assertIn(check.LOGIN_REQUIRED, self.stderr.getvalue())
        self.assertEqual(list((self.root / "runs").iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "Windows byte-range lock")
    def test_targeted_run_reports_busy_node_as_infrastructure_failure(self):
        import msvcrt

        with patch.object(check, "ClientLease", return_value=self.lease), \
                patch.object(msvcrt, "locking", side_effect=PermissionError(check.errno.EACCES, "busy")), \
                patch.object(check.time, "monotonic", side_effect=(0, check.TARGET_LOCK_SECONDS)):
            self.assertEqual(check.remote_main(dict(self.job, ids=["test_example"])), check.INFRA_FAILURE)
        self.assertIn("test machine busy", self.stderr.getvalue())
        self.assertFalse((self.root / "runs").exists())

    def write_readonly_pack(self, run, filename):
        pack = run / "checkout" / ".git" / "objects" / "pack" / filename
        pack.parent.mkdir(parents=True)
        pack.touch()
        pack.chmod(stat.S_IREAD)

    def test_abandoned_cleanup_failure_warns_and_runs_tests(self):
        old = self.root / "runs" / ("b" * 32)
        old.mkdir(parents=True)
        remove_run = check.remove_run

        def remove(path):
            if path == old:
                raise PermissionError("still in use")
            remove_run(path)

        with patch.object(check, "ClientLease", return_value=self.lease), \
                patch.object(check, "node_lock", return_value=nullcontext()), \
                patch.object(check, "remove_run", side_effect=remove), \
                patch.object(check, "run_worker", return_value=64) as worker:
            self.assertEqual(check.remote_main(self.job), 64)
        worker.assert_called_once()
        self.assertEqual(list(old.parent.iterdir()), [old])
        self.assertIn(f"could not remove abandoned run {old}: still in use", self.stderr.getvalue())

    def test_current_cleanup_failure_reports_infrastructure_error(self):
        current = self.root / "runs" / RUN_ID
        with patch.object(check, "ClientLease", return_value=self.lease), \
                patch.object(check, "node_lock", return_value=nullcontext()), \
                patch.object(check, "remove_run", side_effect=PermissionError("still in use")), \
                patch.object(check, "run_worker", return_value=64):
            self.assertEqual(check.remote_main(self.job), check.INFRA_FAILURE)
        self.assertIn(f"could not remove current run {current}: still in use", self.stderr.getvalue())

    def test_retains_run_until_interactive_task_can_be_stopped(self):
        current = self.root / "runs" / RUN_ID
        with patch.object(check, "ClientLease", return_value=self.lease), \
                patch.object(check, "node_lock", return_value=nullcontext()), \
                patch.object(check, "run_worker", side_effect=check.RunCleanupError("task still active")):
            self.assertEqual(check.remote_main(self.job), check.INFRA_FAILURE)
        self.assertTrue(current.is_dir())
        self.assertIn("task still active", self.stderr.getvalue())
        self.assertIn(b"task still active", next((self.root / "logs").iterdir()).read_bytes())

    def test_removes_run_if_ssh_lease_expires_before_upload(self):
        self.lease.uploaded.wait.return_value = False
        self.lease.check.side_effect = check.CheckError("heartbeat expired")
        with patch.object(check, "ClientLease", return_value=self.lease), \
                patch.object(check, "node_lock", return_value=nullcontext()), \
                patch.object(check, "run_worker") as worker:
            self.assertEqual(check.remote_main(self.job), check.INFRA_FAILURE)
        worker.assert_not_called()
        self.assertEqual(list((self.root / "runs").iterdir()), [])
        self.assertIn("heartbeat expired", self.stderr.getvalue())

    @unittest.skipUnless(os.name == "nt", "Windows byte-range lock")
    def test_node_lock_waits_and_recovers_when_owner_dies(self):
        fixture = (
            "from pathlib import Path; import sys,time; from unittest.mock import Mock; "
            "from tools.remote_check import node_lock; "
            "exec('with node_lock(Path(sys.argv[1]), Mock()):\\n print(\"locked\",flush=True)\\n time.sleep(30)')"
        )
        with subprocess.Popen([sys.executable, "-c", fixture, str(self.root)],
                              stdout=subprocess.PIPE, **check.NO_WINDOW) as owner:
            sleep = time.sleep
            deadline = time.monotonic() + 5

            def kill_owner_then_poll(seconds):
                if owner.poll() is None:
                    owner.kill()
                    owner.wait(timeout=5)
                self.assertLess(time.monotonic(), deadline, "Windows did not release the dead owner's lock")
                sleep(seconds)

            try:
                self.assertEqual(owner.stdout.readline().strip(), b"locked")
                with patch.object(check.time, "sleep", side_effect=kill_owner_then_poll) as wait:
                    with check.node_lock(self.root, self.lease):
                        wait.assert_called()
            finally:
                if owner.poll() is None:
                    owner.kill()


class RemoteWorkerTests(unittest.TestCase):
    def test_worker_runs_only_requested_modules_and_failure_ids(self):
        ids = ["test_example", "test_other.Case.test_failure"]
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory) / "runs" / RUN_ID
            run.mkdir(parents=True)
            (run / "ids.json").write_text(json.dumps(ids), encoding="utf-8")
            python = run / "checkout" / ".venv" / "Scripts" / "python.exe"
            stdin = Mock(buffer=io.BytesIO(b"\x01"))
            with patch.object(sys, "stdin", stdin), patch.object(check, "git"), \
                    patch.object(check, "prepare_venv", return_value=python), \
                    patch.object(check.subprocess, "run", return_value=Mock(returncode=1)) as command, \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(check.remote_worker(run), 65)
            argv = command.call_args.args[0]
            self.assertEqual(argv, [str(python), "tools/run_unittest.py", "--", *ids])
            self.assertEqual(command.call_args.kwargs["cwd"], run / "checkout")

    def test_venv_seed_is_reused_invalidated_and_isolated_from_each_checkout(self):
        def create_venv(argv, **kwargs):
            packages = Path(argv[-1]) / "Lib" / "site-packages"
            packages.mkdir(parents=True)
            if "--without-pip" not in argv:
                (packages / "pip-fixture").write_text("bootstrap", encoding="utf-8")

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(check.subprocess, "run", side_effect=create_venv) as command, \
                redirect_stdout(io.StringIO()) as stdout:
            root = Path(directory)
            for index, manifest in enumerate(("original", "original", "changed")):
                run = root / "runs" / str(index)
                checkout = run / "checkout"
                checkout.mkdir(parents=True)
                (checkout / "pyproject.toml").write_text(manifest, encoding="utf-8")
                check.prepare_venv(run, checkout, {})
                packages = checkout / ".venv" / "Lib" / "site-packages"
                fixture = packages / "pip-fixture"
                self.assertEqual(fixture.read_text(encoding="utf-8"), "bootstrap")
                self.assertFalse((packages / "prior-editable.pth").exists())
                fixture.write_text("mutated by test", encoding="utf-8")
                (packages / "prior-editable.pth").touch()
            self.assertEqual(command.call_count, 5)  # Three private venvs, two seeds.
            self.assertEqual(len(list((root / "venv-seeds").iterdir())), 2)
            self.assertEqual(stdout.getvalue().count("cache hit"), 1)

    def test_failed_venv_creation_does_not_publish_a_seed(self):
        def fail_after_creating_packages(argv, **kwargs):
            (Path(argv[-1]) / "Lib" / "site-packages").mkdir(parents=True)
            raise subprocess.CalledProcessError(1, argv)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "runs" / RUN_ID
            checkout = run / "checkout"
            checkout.mkdir(parents=True)
            with patch.object(check.subprocess, "run", side_effect=fail_after_creating_packages):
                with self.assertRaises(subprocess.CalledProcessError):
                    check.prepare_venv(run, checkout, {})
            self.assertEqual(list((root / "venv-seeds").iterdir()), [])


class ScheduledWorkerTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        self.root = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="remote test ")))
        self.run_dir = self.root / RUN_ID
        self.run_dir.mkdir()
        python = self.root / "python.exe"
        python.with_name("pythonw.exe").touch()
        resources.enter_context(patch.object(check.sys, "executable", str(python)))
        resources.enter_context(patch.object(check, "task_start_date", return_value="2030/01/01"))
        self.scheduler = resources.enter_context(patch.object(check, "schtasks", return_value=""))
        self.stop_job = resources.enter_context(patch.object(check, "stop_remaining_job"))
        self.stdout = io.BytesIO()
        resources.enter_context(redirect_stdout(Mock(buffer=self.stdout)))
        self.log = io.BytesIO()
        self.lease = Mock()
        self.task = check.TASK_PREFIX + RUN_ID

    def run_worker(self):
        return check.run_worker(self.run_dir, self.lease, self.log)

    def test_creates_runs_and_deletes_windowless_task_and_drains_log(self):
        output = UNITTEST_OUTPUT * 300

        def schedule(op, *_):
            if op == "/run":
                self.assertTrue((self.run_dir / "lease").is_file())
                (self.run_dir / "worker.log").write_bytes(output)
                (self.run_dir / "exit.code").write_text("65", encoding="ascii")

        self.scheduler.side_effect = schedule
        self.assertEqual(self.run_worker(), 65)
        create, start, delete = self.scheduler.call_args_list
        self.assertEqual(create.args[:4], ("/create", "/tn", self.task, "/tr"))
        pythonw = self.root / "pythonw.exe"
        self.assertIn(f'"{pythonw}"', create.args[4])
        self.assertIn(f'"{self.run_dir / "runner.py"}"', create.args[4])
        self.assertTrue(create.args[4].endswith(" --interactive"))
        self.assertEqual(create.args[5:], ("/sc", "once", "/st", "00:00", "/sd", "2030/01/01", "/it", "/f"))
        self.assertEqual(start, call("/run", "/tn", self.task))
        self.assertEqual(delete, call("/delete", "/tn", self.task, "/f"))
        self.assertEqual(self.stdout.getvalue(), output)
        self.assertEqual(self.log.getvalue(), output)
        self.stop_job.assert_not_called()

    def test_cancellation_waits_for_launcher_then_ends_and_deletes_task(self):
        def schedule(op, *_):
            if op == "/run":
                (self.run_dir / "started").touch()
                self.lease.check.side_effect = check.CheckError("SSH client disconnected")
            elif op == "/end":
                self.assertTrue((self.run_dir / "exit.code").exists())

        def finish(_):
            self.assertTrue((self.run_dir / "cancel").exists())
            (self.run_dir / "exit.code").write_text("125", encoding="ascii")

        self.scheduler.side_effect = schedule
        with patch.object(check.time, "sleep", side_effect=finish), \
                self.assertRaisesRegex(check.CheckError, "SSH client disconnected"):
            self.run_worker()
        self.assertEqual(self.scheduler.call_args_list[-2:], [
            call("/end", "/tn", self.task), call("/delete", "/tn", self.task, "/f"),
        ])
        self.stop_job.assert_not_called()

    def test_forced_end_drains_job_before_deleting_task(self):
        def schedule(op, *_):
            if op == "/run":
                (self.run_dir / "started").touch()
                self.lease.check.side_effect = OSError("SSH failed")
            elif op == "/end":
                self.assertTrue((self.run_dir / "cancel").exists())
                self.stop_job.assert_not_called()
            elif op == "/delete":
                self.stop_job.assert_called_once_with(RUN_ID)

        self.scheduler.side_effect = schedule
        with patch.object(check, "TASK_STOP_SECONDS", 0), self.assertRaisesRegex(OSError, "SSH failed"):
            self.run_worker()

    def test_cancel_marker_failure_still_ends_task_and_drains_job(self):
        with patch.object(Path, "touch", side_effect=PermissionError("disk denied")), \
                self.assertRaisesRegex(PermissionError, "disk denied"):
            check.stop_task(self.run_dir, self.task)
        self.scheduler.assert_called_once_with("/end", "/tn", self.task)
        self.stop_job.assert_called_once_with(RUN_ID)

    def test_scheduler_start_failure_reports_login_requirement(self):
        def schedule(op, *_):
            if op == "/run":
                raise check.CheckError("no interactive session")

        self.scheduler.side_effect = schedule
        with self.assertRaisesRegex(check.CheckError, "Richard 保持登入"):
            self.run_worker()
        self.assertEqual(self.scheduler.call_args_list[-2:], [
            call("/end", "/tn", self.task), call("/delete", "/tn", self.task, "/f"),
        ])

    def test_missing_launcher_heartbeat_reports_login_requirement(self):
        with patch.object(check, "TASK_START_SECONDS", 0), \
                self.assertRaisesRegex(check.CheckError, "Richard 保持登入"):
            self.run_worker()
        self.stop_job.assert_called_once_with(RUN_ID)
        self.assertEqual(self.scheduler.call_args, call("/delete", "/tn", self.task, "/f"))

    def test_exited_launcher_heartbeat_uses_job_cleanup(self):
        def schedule(op, *_):
            if op == "/run":
                (self.run_dir / "started").touch()

        self.scheduler.side_effect = schedule
        with patch.object(check, "heartbeat_age", return_value=check.LEASE_SECONDS), \
                patch.object(check, "TASK_STOP_SECONDS", 0), \
                self.assertRaisesRegex(check.CheckError, "interactive worker heartbeat expired"):
            self.run_worker()
        self.stop_job.assert_called_once_with(RUN_ID)

    def test_abandoned_tasks_are_filtered_stopped_and_deleted(self):
        finished = "b" * 32
        unrelated = "unrelated"
        (self.root / finished).mkdir()
        (self.root / finished / "exit.code").touch()
        (self.root / unrelated).mkdir()
        self.scheduler.return_value = (
            f'"\\{self.task}","N/A","Ready"\n'
            f'"\\{check.TASK_PREFIX}{finished}","N/A","Ready"\n'
            f'"\\{unrelated}","N/A","Ready"\n'
        )
        self.assertEqual(check.clean_abandoned_tasks(self.root), set())
        self.assertTrue((self.run_dir / "cancel").exists())
        self.stop_job.assert_called_once_with(RUN_ID)
        self.assertEqual(self.scheduler.call_args_list, [
            call("/query", "/fo", "CSV", "/nh"),
            call("/end", "/tn", "\\" + self.task),
            call("/delete", "/tn", "\\" + self.task, "/f"),
            call("/delete", "/tn", f"\\{check.TASK_PREFIX}{finished}", "/f"),
        ])

    def test_abandoned_task_cleanup_failure_warns_and_retains_run(self):
        def schedule(op, *_):
            if op == "/query":
                return f'"\\{self.task}","N/A","Running"\n'
            if op == "/delete":
                raise check.CheckError("access denied")

        self.scheduler.side_effect = schedule
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertEqual(check.clean_abandoned_tasks(self.root), {RUN_ID})
        self.assertIn("could not clean abandoned task", stderr.getvalue())

    def test_launcher_ends_job_before_publishing_expired_lease(self):
        (self.run_dir / "lease").touch()
        (self.run_dir / "python.txt").write_text(sys.executable, encoding="utf-8")
        proc = Mock(stdin=io.BytesIO(), returncode=None)
        proc.poll.return_value = None

        @contextmanager
        def job(name):
            self.assertEqual(name, check.job_name(RUN_ID))
            attach = Mock()
            try:
                yield attach
            finally:
                attach.assert_called_once_with(proc)
                self.assertFalse((self.run_dir / "exit.code").exists())
                self.assertTrue(proc.stdin.closed)
                proc.poll.return_value = check.INFRA_FAILURE

        with patch.object(check, "heartbeat_age", side_effect=[0, 0, check.LEASE_SECONDS]), \
                patch.object(check, "process_job", side_effect=job), \
                patch.object(check.subprocess, "Popen", return_value=proc):
            check.launch_worker(self.run_dir)
        self.assertTrue((self.run_dir / "started").exists())
        self.assertEqual((self.run_dir / "exit.code").read_text(), "125")
        self.assertIn("heartbeat expired", (self.run_dir / "error.txt").read_text())
        self.assertFalse((self.run_dir / "exit.tmp").exists())
        self.scheduler.assert_called_once_with("/delete", "/tn", self.task, "/f")
        self.assertTrue((self.run_dir / "task.deleted").exists())

    def test_cancel_before_launcher_starts_never_launches_worker(self):
        (self.run_dir / "cancel").touch()
        with patch.object(check.subprocess, "Popen") as popen:
            check.launch_worker(self.run_dir)
        popen.assert_not_called()
        self.assertEqual((self.run_dir / "exit.code").read_text(), "125")
        self.assertIn("cancelled", (self.run_dir / "error.txt").read_text())


class LeaseTests(unittest.TestCase):
    def test_upload_notification_and_eof(self):
        with patch.object(threading.Thread, "start"):
            lease = check.ClientLease(io.BytesIO())
        lease.read(io.BytesIO(b"heartbeat\nuploaded\n"))
        self.assertTrue(lease.uploaded.is_set())
        with self.assertRaisesRegex(check.CheckError, "disconnected"):
            lease.check()

    def test_heartbeat_expiry(self):
        with patch.object(threading.Thread, "start"):
            lease = check.ClientLease(io.BytesIO())
        with patch.object(check.time, "monotonic", return_value=lease.last_seen + check.LEASE_SECONDS):
            with self.assertRaisesRegex(check.CheckError, "heartbeat expired"):
                lease.check()

    @unittest.skipUnless(os.name == "nt", "Windows Job Object")
    def test_job_closes_over_a_grandchild(self):
        self.assert_job_stops_grandchild()

    @unittest.skipUnless(os.name == "nt", "Windows Job Object")
    def test_supervisor_drains_a_named_job_with_a_grandchild(self):
        self.assert_job_stops_grandchild(run_id=os.urandom(16).hex())

    def assert_job_stops_grandchild(self, run_id=None):
        import ctypes
        from ctypes import wintypes as win

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (win.DWORD, win.BOOL, win.DWORD)
        kernel.OpenProcess.restype = win.HANDLE
        kernel.WaitForSingleObject.argtypes = (win.HANDLE, win.DWORD)
        kernel.WaitForSingleObject.restype = win.DWORD
        kernel.CloseHandle.argtypes = (win.HANDLE,)
        worker = (
            "import subprocess,sys,time; sys.stdin.buffer.read(1); "
            "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],"
            "creationflags=subprocess.CREATE_NO_WINDOW); print(child.pid,flush=True); time.sleep(30)"
        )
        with subprocess.Popen([sys.executable, "-c", worker], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, **check.NO_WINDOW) as proc:
            handle = None
            try:
                name = check.job_name(run_id) if run_id is not None else None
                with check.process_job(name) as attach:
                    attach(proc)
                    proc.stdin.write(b"\x01")
                    proc.stdin.flush()
                    pid = int(proc.stdout.readline())
                    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
                    self.assertTrue(handle)
                    if run_id is not None:
                        check.stop_remaining_job(run_id)
                        self.assertEqual(kernel.WaitForSingleObject(handle, 0), 0)
                self.assertEqual(kernel.WaitForSingleObject(handle, 5000), 0)
                proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                if handle:
                    kernel.CloseHandle(handle)
