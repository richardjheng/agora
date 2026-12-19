"""Dispatch environment regressions with pip subprocess calls mocked."""

import argparse
import hashlib
import io
import json
import multiprocessing
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from agoralib import cli, config, trust, worktree

try:
    from . import test_worktree as fixtures
except ImportError:
    import test_worktree as fixtures


class EnvironmentTests(unittest.TestCase):
    task = fixtures.WorktreeTests.task

    def setUp(self):
        fixtures.WorktreeTests.setUp(self)
        self.meta = self.task()
        self.target = Path(self.meta["worktree"])
        self.log = Path(self.meta["manifest"]).with_name("environment.log")

    def mock_pip(self, *results):
        real_run = subprocess.run
        pip_run = Mock(side_effect=results or None,
                       return_value=subprocess.CompletedProcess([], 0, "", ""))

        def run(command, **kwargs):
            if command[1:4] == ["-m", "pip", "install"]:
                return pip_run(command, **kwargs)
            return real_run(command, **kwargs)

        runner = patch.object(worktree.subprocess, "run", side_effect=run)
        runner.start()
        self.addCleanup(runner.stop)
        return pip_run

    def write(self, filename, content):
        (self.target / filename).write_text(content, encoding="utf-8")

    def setup(self):
        with patch.object(worktree.venv.EnvBuilder, "create", side_effect=lambda path: path.mkdir()), \
                patch.object(worktree, "verify_environment") as verify, patch("sys.stdout", io.StringIO()):
            worktree.setup_environment(self.meta)
        verify.assert_called_once_with(self.meta)

    @unittest.skipIf(worktree.tomllib is None, "requires the standard TOML parser")
    def test_only_declared_development_and_test_extras_are_installed(self):
        self.write("pyproject.toml", "[project.optional-dependencies]\ntests = []\ndocs = []\ndev = []\n")
        self.write("requirements.txt", "# base\n")
        self.write("requirements-dev.txt", "# dev\n")
        pip = self.mock_pip()
        self.setup()
        self.assertEqual([args[0][4:] for args, _ in pip.call_args_list],
                         [["-r", "requirements.txt"], ["-r", "requirements-dev.txt"], ["-e", ".[dev,tests]"]])
        self.assertEqual(set(worktree.load(self.meta)["dependency_hashes"]),
                         {"pyproject.toml", "requirements.txt", "requirements-dev.txt"})
        for _, options in pip.call_args_list:
            self.assertEqual(options["encoding"], "utf-8")
            self.assertEqual(options["env"]["PYTHONUTF8"], "1")
            self.assertEqual(options["env"]["PYTHONIOENCODING"], "utf-8")

    def test_missing_tomllib_installs_basic_project_and_logs_fallback(self):
        self.write("pyproject.toml", "[project.optional-dependencies]\ntest = []\n")
        pip = self.mock_pip()
        with patch.object(worktree, "tomllib", None):
            self.setup()
        self.assertEqual(pip.call_args.args[0][4:], ["-e", "."])
        self.assertIn("略過 dev／test／tests extras", self.log.read_text(encoding="utf-8"))

    def test_transient_errors_retry_with_increasing_delay_and_log_then_succeed(self):
        self.write("requirements.txt", "# fixture\n")
        errors = ["[WinError 32] 檔案被占用", "HTTP 503 Service Unavailable",
                  "Content-Type: Unknown\nERROR: from versions: none"]
        pip = self.mock_pip(*(subprocess.CompletedProcess([], 1, "", error) for error in errors),
                            subprocess.CompletedProcess([], 0, "", ""))
        with patch.dict(os.environ, {"AGORA_PIP_RETRY_DELAY": "0.5"}), patch.object(worktree.time, "sleep") as sleep:
            self.setup()
        self.assertEqual(pip.call_count, 4)
        self.assertEqual(sleep.call_args_list, [call(0.5), call(1), call(1.5)])
        self.assertEqual(self.log.read_text(encoding="utf-8").count("暫時性錯誤"), 3)
        self.assertEqual(worktree.load(self.meta)["environment_status"], "ready")

    def test_permanent_errors_and_versions_none_alone_fail_immediately(self):
        self.write("requirements.txt", "# fixture\n")
        for error in ("ERROR: invalid requirement", "ERROR: no matching distribution found (from versions: none)"):
            with self.subTest(error=error):
                with patch.object(worktree.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", error)) as run, \
                        patch.object(worktree.time, "sleep") as sleep:
                    with self.assertRaisesRegex(worktree.WorktreeError, "依賴安裝失敗"):
                        worktree._install_dependencies(self.meta, self.target, {"requirements.txt": "hash"})
                run.assert_called_once()
                sleep.assert_not_called()
        self.assertFalse(self.log.exists())

    def test_check_reinstalls_new_and_changed_declarations_before_verification_and_tests(self):
        self.setup()
        pip = self.mock_pip()
        ws = cli.Workspace(self.target)
        config.save(self.root, {"check": ["fake-test"]})
        trust.grant(self.root)
        events = []
        pip.side_effect = lambda *args, **kwargs: events.append("pip") or subprocess.CompletedProcess([], 0, "", "")

        def check():
            with self.assertRaises(SystemExit) as exit_code:
                cli.cmd_check(ws, argparse.Namespace(task=None))
            self.assertEqual(exit_code.exception.code, 0)

        with patch.dict(os.environ, worktree.environment(self.meta)), patch("sys.stdout", io.StringIO()), \
                patch.object(worktree, "verify_environment", side_effect=lambda meta: events.append("verify")), \
                patch.object(cli, "command_config", return_value={"check": ["fake-test"]}), \
                patch.object(cli, "run_configured_command",
                             side_effect=lambda *args, **kwargs: events.append("test") or subprocess.CompletedProcess([], 0, "", "")):
            self.write("requirements-test.txt", "# added\n")
            check()
            self.assertEqual(events, ["pip", "verify", "test"])
            events.clear()
            check()
            self.assertEqual(events, ["verify", "test"])
            events.clear()
            self.write("requirements-test.txt", "# edited\n")
            check()
            self.assertEqual(events, ["pip", "verify", "test"])

        contents = (self.target / "requirements-test.txt").read_bytes()
        self.assertEqual(worktree.load(self.meta)["dependency_hashes"],
                         {"requirements-test.txt": hashlib.sha256(contents).hexdigest()})
        self.assertEqual(pip.call_count, 2)

    def test_project_process_cannot_see_verification_record(self):
        record = self.root / "outer-check.json"
        record.write_bytes(b'{"complete": false}')
        key = cli.failure_baseline.RECORD_ENV
        command = [sys.executable, "-c", f"import os; assert {key!r} not in os.environ"]
        with patch.dict(os.environ, {key: str(record)}):
            proc = cli.run_configured_command(command, self.target)
            self.assertEqual(os.environ[key], str(record))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(record.read_bytes(), b'{"complete": false}')

    def test_frozen_check_keeps_control_metadata_in_the_parent(self):
        self.setup()
        worktree.venv.EnvBuilder(with_pip=False).create(self.target / ".venv")
        record = self.root / "check.json"
        hidden = (cli.failure_baseline.RECORD_ENV, cli.LOCKED_ENV, worktree.MANIFEST_ENV,
                  worktree.CONTROL_ENV, worktree.DISPATCH_ENV, cli.jobs.JOB_ENV)
        env = worktree.environment(self.meta)
        command = [sys.executable, "-c",
                   f"import os; assert not set({hidden!r}) & os.environ.keys(); "
                   f"assert os.environ['VIRTUAL_ENV'] == {env['VIRTUAL_ENV']!r}; "
                   f"assert os.environ['PATH'].split(os.pathsep)[0] == {env['PATH'].split(os.pathsep)[0]!r}"]
        config.save(self.root, {"check": command})
        trust.grant(self.root)
        env.update({cli.failure_baseline.RECORD_ENV: str(record),
                    cli.LOCKED_ENV: json.dumps({"check": command}),
                    cli.jobs.JOB_ENV: str(self.thread),
                    "HOME": os.environ["HOME"], "USERPROFILE": os.environ["USERPROFILE"]})
        with patch.dict(os.environ, env, clear=True), \
                patch("sys.stdout", io.StringIO()) as out, self.assertRaises(SystemExit) as exit_code:
            cli.cmd_check(cli.Workspace(self.target), argparse.Namespace(task=None))
        self.assertEqual(exit_code.exception.code, 0, out.getvalue())
        evidence = json.loads(record.read_text(encoding="utf-8"))
        self.assertEqual(evidence["check_command"], worktree.rebase_command(command, self.meta))
        self.assertEqual(evidence["exit_code"], 0)
        self.assertTrue(evidence["complete"])

    def test_lock_conflict_refuses_setup_and_preserves_metadata(self):
        with worktree.environment_lock(self.meta), patch.object(worktree.venv.EnvBuilder, "create") as create:
            with self.assertRaisesRegex(worktree.WorktreeError, "另一個 Agora 程序"):
                worktree.setup_environment(self.meta)
            create.assert_not_called()
        self.assertEqual(worktree.load(self.meta)["environment_status"], "pending")
        self.setup()

    def test_failed_recovery_reports_busy_directory_without_reusing_it(self):
        self.setup()
        self.meta["environment_status"] = "failed"
        worktree.save(self.meta)
        with patch.object(worktree.shutil, "rmtree", side_effect=PermissionError("sharing violation")), \
                patch.object(worktree.venv.EnvBuilder, "create") as create:
            with self.assertRaisesRegex(worktree.WorktreeError, "無法刪除分派 .venv"):
                worktree.setup_environment(self.meta)
        create.assert_not_called()
        self.assertEqual(worktree.load(self.meta)["environment_status"], "failed")

    def test_failed_recovery_refuses_a_venv_link_to_another_directory(self):
        outside = self.root / "keep-venv"
        outside.mkdir()
        try:
            (self.target / ".venv").symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"directory symlinks unavailable: {exc}")
        self.meta["environment_status"] = "failed"
        worktree.save(self.meta)
        with patch.object(worktree.shutil, "rmtree") as remove:
            with self.assertRaisesRegex(worktree.WorktreeError, "實體目錄"):
                worktree.setup_environment(self.meta)
        remove.assert_not_called()
        self.assertTrue(outside.is_dir())


def _build_wheelhouse_in_process(meta, target_str, hashes, key, cache_hours, started, release, result_file):
    built = []

    def fake_run(command, **kwargs):
        if command[1:4] == ["-m", "pip", "freeze"]:
            return subprocess.CompletedProcess(command, 0, "demo-pkg==1.2.3\n", "")
        if command[1:4] == ["-m", "pip", "wheel"]:
            built.append(True)
            if started is not None:
                started.set()
            if release is not None and not release.wait(15):
                raise TimeoutError("wheelhouse test worker was not released")
            out_dir = Path(command[command.index("-w") + 1])
            (out_dir / "demo_pkg-1.2.3-py3-none-any.whl").write_bytes(b"wheel-bytes")
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    with patch.object(worktree.subprocess, "run", side_effect=fake_run), patch("sys.stdout", io.StringIO()):
        worktree._build_wheelhouse_snapshot(meta, Path(target_str), hashes, key, cache_hours)
    Path(result_file).write_text("built" if built else "skipped", encoding="utf-8")


class WheelhouseCacheTests(unittest.TestCase):
    task = fixtures.WorktreeTests.task

    def setUp(self):
        fixtures.WorktreeTests.setUp(self)

    def _mock_pip_suite(self, *, freeze_output=None, install_handler=None, wheel_handler=None):
        real_run = subprocess.run
        calls = []

        def run(command, **kwargs):
            if len(command) >= 4 and command[1:3] == ["-m", "pip"]:
                subcmd = command[3]
                calls.append(list(command[3:]))
                if subcmd == "install":
                    if install_handler is not None:
                        return install_handler(command, **kwargs)
                    return subprocess.CompletedProcess(command, 0, "", "")
                if subcmd == "freeze":
                    out = freeze_output if freeze_output is not None else "alpha==1.0.0\nbeta==2.0.0\n"
                    if callable(out):
                        return out(command, **kwargs)
                    return subprocess.CompletedProcess(command, 0, out, "")
                if subcmd == "wheel":
                    if wheel_handler is not None:
                        return wheel_handler(command, **kwargs)
                    out_dir = Path(command[command.index("-w") + 1])
                    (out_dir / "alpha-1.0.0-py3-none-any.whl").write_bytes(b"whl-a")
                    (out_dir / "beta-2.0.0-py3-none-any.whl").write_bytes(b"whl-b")
                    return subprocess.CompletedProcess(command, 0, "", "")
            return real_run(command, **kwargs)

        runner = patch.object(worktree.subprocess, "run", side_effect=run)
        runner.start()
        self.addCleanup(runner.stop)
        return calls

    def _run_setup(self, meta):
        with patch.object(worktree.venv.EnvBuilder, "create", side_effect=lambda p: p.mkdir(parents=True, exist_ok=True)), \
                patch.object(worktree, "verify_environment") as verify, patch("sys.stdout", io.StringIO()):
            worktree.setup_environment(meta)
        verify.assert_called_once_with(meta)

    def test_first_dispatch_builds_snapshot_and_second_uses_offline_cache(self):
        one = self.task("one")
        two = self.task("two")
        for m in (one, two):
            t = Path(m["worktree"])
            (t / "requirements.txt").write_text("alpha==1.0.0\n", encoding="utf-8")
            (t / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
        target_one = Path(one["worktree"]).resolve()
        freeze_out = f"-e {target_one}\ndemo @ {target_one.as_uri()}\nalpha==1.0.0\n# comment\n"
        calls = self._mock_pip_suite(freeze_output=freeze_out)

        # First dispatch: cache miss -> online install -> verify -> build wheelhouse snapshot.
        self._run_setup(one)
        log_one = Path(one["manifest"]).with_name("environment.log").read_text(encoding="utf-8")
        self.assertIn("快取未命中／過期，線上安裝", log_one)
        self.assertEqual(calls[0], ["install", "-r", "requirements.txt"])
        self.assertEqual(calls[1], ["install", "-e", "."])
        self.assertEqual(calls[2][:2], ["freeze", "--exclude-editable"])
        self.assertEqual(calls[3][:3], ["wheel", "--no-deps", "-r"])

        hashes = worktree._dependency_hashes(target_one)
        key = worktree._wheelhouse_key(hashes)
        cache_dir = self.root / ".agora" / "wheelhouse" / key
        self.assertTrue((cache_dir / "snapshot.json").is_file())
        self.assertEqual((cache_dir / "requirements.lock").read_text(encoding="utf-8"), "alpha==1.0.0\n")
        self.assertTrue((cache_dir / "alpha-1.0.0-py3-none-any.whl").is_file())

        # Second dispatch with same key: offline install from wheelhouse, no freeze/wheel rebuild.
        calls.clear()
        self._run_setup(two)
        log_two = Path(two["manifest"]).with_name("environment.log").read_text(encoding="utf-8")
        self.assertIn("採用 ", log_two)
        self.assertIn("建立的依賴快照", log_two)
        self.assertEqual(calls, [
            ["install", "--no-index", "--find-links", str(cache_dir), "-r", str(cache_dir / "requirements.lock")],
            ["install", "--find-links", str(cache_dir), "-e", "."],
        ])

    def test_declaration_change_or_expiry_uses_online_and_cleans_stale_keys(self):
        one = self.task("one")
        two = self.task("two")
        three = self.task("three")
        for m in (one, two):
            (Path(m["worktree"]) / "requirements.txt").write_text("alpha==1.0.0\n", encoding="utf-8")
        (Path(three["worktree"]) / "requirements.txt").write_text("alpha==2.0.0\n", encoding="utf-8")

        calls = self._mock_pip_suite()
        self._run_setup(one)
        key_one = worktree._wheelhouse_key(worktree._dependency_hashes(Path(one["worktree"])))
        cache_one = self.root / ".agora" / "wheelhouse" / key_one

        # Create a very old sibling key (> 7 * 24h old) and a recent sibling key.
        ancient = self.root / ".agora" / "wheelhouse" / "ancient-key"
        ancient.mkdir(parents=True)
        (ancient / "snapshot.json").write_text(
            json.dumps({"created_ts": time.time() - 8 * 24 * 3600, "created_at": "2020-01-01T00:00:00"}),
            encoding="utf-8",
        )
        recent = self.root / ".agora" / "wheelhouse" / "recent-key"
        recent.mkdir(parents=True)
        (recent / "snapshot.json").write_text(
            json.dumps({"created_ts": time.time() - 2 * 24 * 3600, "created_at": "2026-12-02T00:00:00"}),
            encoding="utf-8",
        )

        # Declaration change -> different key -> online install -> cleans ancient (>7x TTL) but keeps recent.
        calls.clear()
        self._run_setup(three)
        self.assertEqual(calls[0], ["install", "-r", "requirements.txt"])
        self.assertFalse(ancient.exists())
        self.assertTrue(recent.exists())

        # Expire cache_one (> 24h) -> second dispatch with same key goes online and refreshes snapshot.
        snap = json.loads((cache_one / "snapshot.json").read_text(encoding="utf-8"))
        snap["created_ts"] = time.time() - 25 * 3600
        (cache_one / "snapshot.json").write_text(json.dumps(snap), encoding="utf-8")
        calls.clear()
        self._run_setup(two)
        log_two = Path(two["manifest"]).with_name("environment.log").read_text(encoding="utf-8")
        self.assertIn("快取未命中／過期，線上安裝", log_two)
        self.assertEqual(calls[0], ["install", "-r", "requirements.txt"])
        refreshed = json.loads((cache_one / "snapshot.json").read_text(encoding="utf-8"))
        self.assertGreater(refreshed["created_ts"], snap["created_ts"])

    def test_offline_install_failure_rebuilds_venv_and_falls_back_to_online_with_retry(self):
        one = self.task("one")
        two = self.task("two")
        for m in (one, two):
            (Path(m["worktree"]) / "requirements.txt").write_text("alpha==1.0.0\n", encoding="utf-8")
        self._mock_pip_suite()
        self._run_setup(one)

        target_two = Path(two["worktree"])
        marker = target_two / ".venv" / "stale-from-offline.txt"
        online_attempts = [0]

        def install_handler(command, **kwargs):
            if "--no-index" in command:
                marker.write_text("corrupted offline state", encoding="utf-8")
                return subprocess.CompletedProcess(command, 1, "", "ERROR: Could not find a version")
            online_attempts[0] += 1
            if online_attempts[0] == 1:
                return subprocess.CompletedProcess(command, 1, "", "HTTP 503 Service Unavailable")
            return subprocess.CompletedProcess(command, 0, "", "")

        calls = self._mock_pip_suite(install_handler=install_handler)
        with patch.dict(os.environ, {"AGORA_PIP_RETRY_DELAY": "0"}), patch.object(worktree.time, "sleep"):
            self._run_setup(two)

        self.assertFalse(marker.exists(), "Failed offline .venv must be removed and recreated")
        self.assertEqual(online_attempts[0], 2)
        self.assertTrue(any("--no-index" in c for c in calls))
        self.assertEqual(worktree.load(two)["environment_status"], "ready")
        log_two = Path(two["manifest"]).with_name("environment.log").read_text(encoding="utf-8")
        self.assertIn("離線依賴快照安裝失敗", log_two)
        self.assertIn("暫時性錯誤", log_two)

    def test_snapshot_build_failure_logs_only_and_does_not_fail_dispatch(self):
        meta = self.task("buildfail")
        (Path(meta["worktree"]) / "requirements.txt").write_text("alpha==1.0.0\n", encoding="utf-8")
        self._mock_pip_suite(wheel_handler=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "wheel error"))
        self._run_setup(meta)
        self.assertEqual(worktree.load(meta)["environment_status"], "ready")
        log = Path(meta["manifest"]).with_name("environment.log").read_text(encoding="utf-8")
        self.assertIn("建立依賴快照失敗", log)
        key = worktree._wheelhouse_key(worktree._dependency_hashes(Path(meta["worktree"])))
        self.assertFalse((self.root / ".agora" / "wheelhouse" / key).exists())

    def test_dependency_cache_hours_zero_disables_reading_and_writing(self):
        config.save(self.root, {"dependency_cache_hours": 0})
        meta = self.task("nocache")
        (Path(meta["worktree"]) / "requirements.txt").write_text("alpha==1.0.0\n", encoding="utf-8")
        calls = self._mock_pip_suite()
        self._run_setup(meta)
        self.assertEqual(calls, [["install", "-r", "requirements.txt"]])
        self.assertFalse((self.root / ".agora" / "wheelhouse").exists())

    def test_nested_requirements_and_constraints_affect_key_and_ignore_unsafe_paths(self):
        meta = self.task("nested")
        target = Path(meta["worktree"])
        (target / "reqs").mkdir()
        (target / "reqs" / "base.txt").write_text("alpha==1.0.0\n-c ../constraints.txt\n-r cycle.txt\n", encoding="utf-8")
        (target / "reqs" / "cycle.txt").write_text("-r base.txt\n", encoding="utf-8")
        (target / "constraints.txt").write_text("alpha<2\n", encoding="utf-8")
        outside = self.root / "outside.txt"
        outside.write_text("secret==1.0\n", encoding="utf-8")
        (target / "requirements.txt").write_text(
            "-r reqs/base.txt  # nested include\n"
            "-r https://example.com/remote.txt\n"
            "-r ../../../../outside.txt\n"
            "-r /abs/path.txt\n",
            encoding="utf-8",
        )

        hashes_before = worktree._dependency_hashes(target)
        self.assertEqual(set(hashes_before), {"requirements.txt", "reqs/base.txt", "reqs/cycle.txt", "constraints.txt"})
        key_before = worktree._wheelhouse_key(hashes_before)

        # Online install must only pass top-level requirements.txt to pip -r, not constraints/nested files.
        calls = self._mock_pip_suite()
        worktree._install_dependencies(meta, target, hashes_before)
        self.assertEqual(calls, [["install", "-r", "requirements.txt"]])

        # Editing nested -r file changes hashes and cache key.
        (target / "reqs" / "base.txt").write_text("alpha==1.1.0\n-c ../constraints.txt\n-r cycle.txt\n", encoding="utf-8")
        hashes_after = worktree._dependency_hashes(target)
        key_after = worktree._wheelhouse_key(hashes_after)
        self.assertNotEqual(key_before, key_after)

    def test_legacy_manifest_compatibility_with_nested_requirements(self):
        # Commit requirements.txt + nested reqs/base.txt into base_sha.
        (self.root / "reqs").mkdir()
        (self.root / "reqs" / "base.txt").write_text("alpha==1.0.0\n", encoding="utf-8")
        (self.root / "requirements.txt").write_text("-r reqs/base.txt\n", encoding="utf-8")
        worktree.git(self.root, "add", "reqs/base.txt", "requirements.txt")
        worktree.git(self.root, "commit", "-m", "add nested reqs")

        meta = self.task("legacy")
        target = Path(meta["worktree"])
        hashes = worktree._dependency_hashes(target)
        self.assertEqual(set(hashes), {"requirements.txt", "reqs/base.txt"})

        # Case 1: Oldest legacy manifest without dependency_hashes at all.
        self.assertNotIn("dependency_hashes", meta)
        self.assertFalse(worktree._dependencies_changed(meta, target, hashes))

        # Case 2: Legacy manifest with only top-level dependency_hashes recorded.
        meta_top_only = {**meta, "dependency_hashes": {"requirements.txt": hashes["requirements.txt"]}}
        self.assertFalse(worktree._dependencies_changed(meta_top_only, target, hashes))

        # Modifying the nested -r file must be detected by both legacy manifest formats.
        (target / "reqs" / "base.txt").write_text("alpha==2.0.0\n", encoding="utf-8")
        new_hashes = worktree._dependency_hashes(target)
        self.assertTrue(worktree._dependencies_changed(meta, target, new_hashes))
        self.assertTrue(worktree._dependencies_changed(meta_top_only, target, new_hashes))

    def test_concurrent_processes_and_busy_lock_publish_only_once_without_blocking(self):
        meta = self.task("concurrent")
        target = Path(meta["worktree"])
        (target / "requirements.txt").write_text("alpha==1.0.0\n", encoding="utf-8")
        hashes = worktree._dependency_hashes(target)
        key = worktree._wheelhouse_key(hashes)

        ctx = multiprocessing.get_context("spawn")
        started, release = ctx.Event(), ctx.Event()
        r1 = self.root / "wh_r1.txt"
        r2 = self.root / "wh_r2.txt"
        p1 = ctx.Process(
            target=_build_wheelhouse_in_process,
            args=(meta, str(target), hashes, key, 24, started, release, str(r1)),
        )
        p2 = ctx.Process(
            target=_build_wheelhouse_in_process,
            args=(meta, str(target), hashes, key, 24, None, None, str(r2)),
        )
        p1.start()
        try:
            self.assertTrue(started.wait(15), "First builder did not acquire lock in time")
            # Second process runs while first holds the lock -> must not block and must skip.
            t0 = time.monotonic()
            p2.start()
            p2.join(15)
            elapsed = time.monotonic() - t0
            self.assertEqual(p2.exitcode, 0)
            self.assertLess(elapsed, 10)
            self.assertEqual(r2.read_text(encoding="utf-8"), "skipped")

            # Direct call in current process while lock is held also skips immediately.
            with patch.object(worktree.subprocess, "run") as run_mock, patch("sys.stdout", io.StringIO()):
                worktree._build_wheelhouse_snapshot(meta, target, hashes, key, 24)
            run_mock.assert_not_called()
            log = Path(meta["manifest"]).with_name("environment.log").read_text(encoding="utf-8")
            self.assertIn("略過建立快取", log)

            release.set()
            p1.join(15)
            self.assertEqual(p1.exitcode, 0)
            self.assertEqual(r1.read_text(encoding="utf-8"), "built")
        finally:
            release.set()
            for proc in (p1, p2):
                if proc.pid is not None:
                    if proc.is_alive():
                        proc.terminate()
                    proc.join(5)
                    proc.close()

        cache_dir = self.root / ".agora" / "wheelhouse" / key
        self.assertTrue((cache_dir / "snapshot.json").is_file())
        self.assertTrue((cache_dir / "demo_pkg-1.2.3-py3-none-any.whl").is_file())
        self.assertEqual(list((self.root / ".agora" / "wheelhouse").glob(".*.tmp")), [])

