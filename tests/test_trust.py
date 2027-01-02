"""Tests for #44 workspace trust boundary, hooks, queuing, and CLI controls."""

from __future__ import annotations

import argparse
import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
import venv
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .test_finalize_worker import use_fake_finalize_launcher
else:
    from test_finalize_worker import use_fake_finalize_launcher

from agoralib import (
    checkqueue,
    cli,
    config,
    merge,
    parties,
    quota_hook,
    trust,
    worktree,
)

try:
    from ._tempdir import ResilientTemporaryDirectory
except ImportError:
    from _tempdir import ResilientTemporaryDirectory


def _init_repo(root: Path):
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    (root / "README.md").write_text("hi\n", encoding="utf-8")
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests" / "test_ok.py").write_text(
        "import unittest\n\nclass Ok(unittest.TestCase):\n    def test_pass(self): self.assertTrue(True)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=root, check=True)


class TestTrustStoreAndFingerprint(unittest.TestCase):
    def test_store_rejects_workspace_location_and_defaults_outside(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            (ws / ".agora").mkdir()
            inside = ws / ".agora" / "trusted_workspaces.json"
            self.assertEqual(trust.inspect_workspace(ws, store_path=inside)["reason"], "invalid_store")
            with self.assertRaises(trust.TrustError):
                trust.grant(ws, store_path=inside)

            with tempfile.TemporaryDirectory() as home_dir, \
                    patch.object(Path, "home", return_value=Path(home_dir).resolve()), \
                    patch.dict(os.environ, {"AGORA_TRUST_PATH": str(inside)}):
                default_path = trust.default_store_path()
                self.assertEqual(default_path, Path(home_dir).resolve() / ".agora" / trust.TRUST_FILENAME)
                self.assertFalse(default_path.is_relative_to(ws))

    def test_fingerprint_covers_executable_and_privilege_settings_only(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as store_dir:
            ws = Path(tmp)
            store = Path(store_dir) / "trusted.json"
            script = ws / "ops" / "run_tests.py"
            script.parent.mkdir()
            script.write_text("print('v1')\n", encoding="utf-8")
            config.save(ws, {
                "build": "echo build",
                "check": [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                "test": "echo test",
                "check_framework": {"output": "unittest", "rerun": ["ops/run_tests.py", "{ids}"], "env": {"A": "1"}},
                "add_dirs": ["../shared"],
                "parties": {
                    "claude": {"enabled": True, "model": "opus", "subagents": False},
                    "codex": {"enabled": True, "sandbox": "workspace-write", "share": 3},
                },
            })
            fp1 = trust.settings_fingerprint(ws)
            trust.grant(ws, store_path=store)
            self.assertTrue(trust.is_trusted(ws, store_path=store))

            # Cosmetic/non-executable fields do not change fingerprint.
            cfg = config.load(ws)
            cfg["parties"]["claude"]["model"] = "sonnet"
            cfg["parties"]["codex"]["share"] = 1
            config.save(ws, cfg)
            self.assertEqual(trust.settings_fingerprint(ws), fp1)
            self.assertTrue(trust.is_trusted(ws, store_path=store))

            # Changing script referenced by check_framework.rerun invalidates fingerprint.
            script.write_text("print('v2')\n", encoding="utf-8")
            self.assertNotEqual(trust.settings_fingerprint(ws), fp1)
            self.assertFalse(trust.is_trusted(ws, store_path=store))

            # Re-trusting restores trust, then privilege relaxation changes invalidate it.
            trust.grant(ws, store_path=store)
            self.assertTrue(trust.is_trusted(ws, store_path=store))
            config.update_parties(ws, sandboxes={"codex": "danger-full-access"})
            self.assertFalse(trust.is_trusted(ws, store_path=store))
            self.assertEqual(trust.inspect_workspace(ws, store_path=store)["reason"], "fingerprint_mismatch")

    def test_env_passthrough_changes_invalidate_trust(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as store_dir:
            ws = Path(tmp)
            store = Path(store_dir) / "trusted.json"
            cfg = {"parties": {"codex": {"env_passthrough": ["EXAMPLE_SETTING"]}}}
            config.save(ws, cfg)
            trust.grant(ws, store_path=store)
            info = trust.inspect_workspace(ws, store_path=store)
            self.assertTrue(info["trusted"])
            self.assertEqual(info["payload"]["parties"]["codex"]["env_passthrough"], ["EXAMPLE_SETTING"])

            cfg["parties"]["codex"]["env_passthrough"].append("ANOTHER_SETTING")
            config.save(ws, cfg)
            info = trust.inspect_workspace(ws, store_path=store)
            self.assertFalse(info["trusted"])
            self.assertEqual(info["reason"], "fingerprint_mismatch")

    def test_worktree_framework_script_must_match_reviewed_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, checkout = base / "controller", base / "checkout"
            root.mkdir()
            checkout.mkdir()
            cfg = {"check_framework": {"output": "unittest", "rerun": ["run.py", "{ids}"]}}
            config.save(root, cfg)
            (root / "run.py").write_text("pass\n", encoding="utf-8")
            script = checkout / "run.py"
            script.write_text("pass\n", encoding="utf-8")
            store = base / "store.json"
            trust.grant(root, store_path=store)
            info = trust.ensure_trusted(root, store_path=store)
            trust.verify_framework_script(info, checkout)
            script.write_text("# changed\n", encoding="utf-8")
            with self.assertRaisesRegex(trust.TrustError, "工作區未信任"):
                trust.verify_framework_script(info, checkout)


class TestTrustGatesAndCommands(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = ResilientTemporaryDirectory()
        self.addCleanup(self.tmp_obj.cleanup)
        self.home_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_obj.name).resolve()
        self.home = Path(self.home_obj.name).resolve()
        self.store = self.home / ".agora" / "trusted_workspaces.json"
        self.env_patch = patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)}, clear=False)
        self.home_patch = patch.object(Path, "home", return_value=self.home)
        self.env_patch.start()
        for key in (cli.NESTED_ENV, worktree.WORK_ENV, worktree.CONTROL_ENV, worktree.MANIFEST_ENV,
                    worktree.DISPATCH_ENV, cli.LOCKED_ENV, cli.jobs.JOB_ENV, trust.NONINTERACTIVE_ENV,
                    "TERM_PROGRAM", *trust._AI_ENV):
            os.environ.pop(key, None)
        self.home_patch.start()
        _init_repo(self.tmp)

    def tearDown(self):
        self.home_patch.stop()
        self.env_patch.stop()
        self.home_obj.cleanup()

    def test_untrusted_grant_modify_revoke_cycle(self):
        marker = self.tmp / "ran.txt"
        cmd = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('ok')"]
        config.save(self.tmp, {"check": cmd, "build": cmd})

        with self.assertRaises(trust.TrustError):
            cli.run_configured_command(cmd, self.tmp)
        self.assertFalse(marker.exists())

        with self.assertRaises(trust.TrustError):
            cli.default_check(self.tmp)

        with patch.object(sys.stdin, "isatty", return_value=False), patch.object(sys.stdout, "isatty", return_value=False):
            with self.assertRaises(SystemExit) as cm:
                cli.cmd_check(cli.Workspace(self.tmp), argparse.Namespace(task=None))
            self.assertIn("工作區未信任", str(cm.exception))
        self.assertFalse(marker.exists())

        # Grant through the CLI after reviewing the settings in a TTY.
        out = io.StringIO()
        with patch("sys.stdout", out), patch.object(out, "isatty", return_value=True), \
                patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.input", return_value="y"):
            cli.main(["--workspace", str(self.tmp), "trust"])
        self.assertIn("將被信任的指令與權限設定全文", out.getvalue())
        self.assertIn("已將工作區加入使用者信任清單", out.getvalue())

        proc = cli.run_configured_command(cmd, self.tmp)
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(marker.exists())
        chk, _ = cli.default_check(self.tmp)
        self.assertIsNotNone(chk)

        # Config edit breaks fingerprint -> rejects again.
        config.save(self.tmp, {"check": cmd, "build": cmd, "add_dirs": ["extra"]})
        with self.assertRaises(trust.TrustError):
            cli.run_configured_command(cmd, self.tmp)

        # Re-grant then revoke -> rejects again.
        trust.grant(self.tmp)
        self.assertEqual(cli.run_configured_command(cmd, self.tmp).returncode, 0)
        cli.cmd_trust(cli.Workspace(self.tmp), argparse.Namespace(trust_action="revoke", json=False))
        with self.assertRaises(trust.TrustError):
            cli.run_configured_command(cmd, self.tmp)

    def test_interactive_migration_confirm_once_and_non_interactive_rejects(self):
        # Simulate pre-existing workspace config & thread before upgrade (no automatic trust).
        config.save(self.tmp, {"check": [sys.executable, "-m", "unittest", "discover", "-s", "tests"]})
        ws = cli.Workspace(self.tmp)
        tdir = ws.threads / "t-existing"
        tdir.mkdir(parents=True)
        (tdir / "state.json").write_text(json.dumps({"topic": "existing", "parties": {}, "messages": []}), encoding="utf-8")

        self.assertFalse(trust.is_trusted(self.tmp))
        # Non-interactive rejects without downgrading to warning.
        with patch.object(sys.stdin, "isatty", return_value=False):
            with self.assertRaises(trust.TrustError):
                trust.ensure_trusted(self.tmp, interactive=False)
        self.assertTrue((tdir / "state.json").is_file())

        # Interactive confirms once, preserving thread/config.
        out = io.StringIO()
        with patch("builtins.input", return_value="y"), patch("sys.stdout", out), \
                patch.object(out, "isatty", return_value=True), patch.object(sys.stdin, "isatty", return_value=True):
            info = trust.ensure_trusted(self.tmp, interactive=True)
        self.assertTrue(info["trusted"])
        self.assertIn("將被信任的指令與權限設定全文", out.getvalue())
        self.assertTrue((tdir / "state.json").is_file())

    def test_approval_uses_the_reviewed_fingerprint(self):
        config.save(self.tmp, {"check": "echo reviewed"})

        def approve_after_edit(_prompt):
            config.save(self.tmp, {"check": "echo changed"})
            return "yes"

        out = io.StringIO()
        with patch("builtins.input", side_effect=approve_after_edit), patch("sys.stdout", out), \
                patch.object(out, "isatty", return_value=True), patch.object(sys.stdin, "isatty", return_value=True):
            with self.assertRaisesRegex(trust.TrustError, "指紋不符"):
                trust.ensure_trusted(self.tmp, interactive=True)
        self.assertFalse(trust.is_trusted(self.tmp))

    def test_grant_rejects_legacy_flags_and_requires_both_tty_streams(self):
        argv = ["--workspace", str(self.tmp), "trust"]
        fingerprint = trust.settings_fingerprint(self.tmp)
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()), \
                patch("builtins.input", return_value="y") as confirm:
            for stdin_tty, stdout_tty in ((False, False), (True, False), (False, True)):
                with self.subTest(stdin_tty=stdin_tty, stdout_tty=stdout_tty), \
                        patch.object(sys.stdin, "isatty", return_value=stdin_tty), \
                        patch.object(sys.stdout, "isatty", return_value=stdout_tty):
                    with self.assertRaises(SystemExit) as legacy:
                        cli.main([*argv, "--yes", "--fingerprint", fingerprint])
                    self.assertEqual(legacy.exception.code, 2)
                    with self.assertRaisesRegex(SystemExit, "互動終端"):
                        cli.main(argv)
                    with self.assertRaises(trust.TrustError):
                        trust.ensure_trusted(self.tmp, interactive=True)
            confirm.assert_not_called()
        self.assertFalse(self.store.exists())

    def test_interactive_grant_requires_affirmative_answer(self):
        with patch("sys.stdout", io.StringIO()), patch.object(sys.stdout, "isatty", return_value=True), \
                patch.object(sys.stdin, "isatty", return_value=True), patch("builtins.input", return_value="n"):
            with self.assertRaisesRegex(SystemExit, "未確認"):
                cli.main(["--workspace", str(self.tmp), "trust"])
        self.assertFalse(self.store.exists())

    def test_ai_cannot_execute_trust_or_revoke_but_readonly_works(self):
        ws = cli.Workspace(self.tmp)
        config.save(self.tmp, {"build": "echo hi"})
        argv = ["--workspace", str(self.tmp), "trust"]
        for key in (cli.NESTED_ENV, worktree.DISPATCH_ENV, "CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID"):
            with self.subTest(key=key), patch.dict(os.environ, {key: "1"}), \
                    patch.object(sys.stdin, "isatty", return_value=True), \
                    patch.object(sys.stdout, "isatty", return_value=True), \
                    patch("builtins.input", return_value="y") as confirm:
                with self.assertRaisesRegex(SystemExit, "只有使用者本人"):
                    cli.main(argv)
                with self.assertRaisesRegex(SystemExit, "只有使用者本人"):
                    cli.main([*argv, "revoke"])
                with self.assertRaises(trust.TrustError):
                    trust.ensure_trusted(self.tmp, interactive=True)
                confirm.assert_not_called()
                self.assertFalse(self.store.exists())

        # Read-only commands stay usable even when workspace is untrusted.
        out = io.StringIO()
        with patch("sys.stdout", out), patch.dict(os.environ, {"CLAUDECODE": "1"}):
            cli.main([*argv, "show", "--json"])
            cli.main([*argv, "list"])
        with patch("sys.stdout", out):
            cli.cmd_list(ws, argparse.Namespace())
            cli.cmd_route(ws, argparse.Namespace(me="claude", json=False))
            cli.cmd_activity(ws, argparse.Namespace(json=True))
            cli.cmd_install(ws, argparse.Namespace(status=True, json=True))
        self.assertIn("工作區未信任", out.getvalue())

    def test_frozen_auto_check_accepts_only_the_detected_command_shape(self):
        trust.grant(self.tmp)
        detected = {"_auto_check": True, "check": [sys.executable, "-m", "unittest", "discover", "-s", "tests"]}
        self.assertTrue(trust.is_trusted(self.tmp, frozen_commands=detected))
        changed = {**detected, "check": [sys.executable, "-c", "pass"]}
        with self.assertRaisesRegex(trust.TrustError, "凍結的 check"):
            trust.ensure_trusted(self.tmp, frozen_commands=changed)

    def test_pip_install_and_privilege_relaxation_gated(self):
        trust.revoke(self.tmp)
        meta = {
            "control_root": str(self.tmp),
            "worktree": str(self.tmp),
            "dispatch_id": "d1",
            "thread": str(self.tmp / ".agora" / "threads" / "t1"),
        }
        with self.assertRaises(trust.TrustError):
            worktree._install_dependencies(meta, self.tmp, {})
        with self.assertRaises(trust.TrustError):
            worktree._install_from_wheelhouse(meta, self.tmp, {}, self.tmp)
        with self.assertRaises(trust.TrustError):
            worktree._build_wheelhouse_snapshot(meta, self.tmp, {}, "k1", 1)
        with self.assertRaises(trust.TrustError):
            worktree.ensure_environment(meta, self.tmp)

        with self.assertRaises(trust.TrustError):
            parties.call_codex("hi", None, {"sandbox": "danger-full-access"}, True, self.tmp, 10, self.tmp)
        with self.assertRaises(trust.TrustError):
            parties.call_antigravity("hi", None, {"add_dirs": ["../x"]}, False, self.tmp, 10, self.tmp)
        with self.assertRaises(trust.TrustError):
            parties.call_claude("hi", None, {"subagents": True}, True, self.tmp, 10, self.tmp)

        # Read-only discussion without privilege relaxation does not require trust.
        with patch("agoralib.parties.quota.find_codex", return_value="codex"), \
                patch("agoralib.parties._run", side_effect=FileNotFoundError("no cli")):
            with self.assertRaises(FileNotFoundError):
                parties.call_codex("hi", None, {"sandbox": "read-only"}, False, self.tmp, 10, self.tmp)

    def test_revoking_while_queued_aborts_checkqueue_and_cmd_work(self):
        trust.grant(self.tmp)
        slots = checkqueue.slots_dir(self.tmp)
        slots.mkdir(parents=True, exist_ok=True)
        # Occupy slot 1 with a synthetic PID kept alive by event (avoids Windows WinError 32 unlink race).
        blocker = slots / "slot-000000000001-active.json"
        blocker.write_text(json.dumps({"seq": 1, "pid": 99999991, "label": "blocker"}), encoding="utf-8")
        released = False

        real_pid_alive = checkqueue.jobs.pid_alive

        def fake_pid_alive(pid, started=None):
            if pid == 99999991:
                return not released
            return real_pid_alive(pid, started)

        def on_wait(message):
            nonlocal released
            self.assertIn("等待驗證中", message)
            self.assertTrue(list(slots.glob("wait-*.json")))
            self.assertTrue(trust.revoke(self.tmp))
            released = True

        deadline = time.monotonic() + 10.0
        with patch.object(checkqueue.jobs, "pid_alive", side_effect=fake_pid_alive):
            with self.assertRaisesRegex(trust.TrustError, "已撤銷"):
                with checkqueue.acquire_slot(
                    self.tmp,
                    limit=1,
                    poll_interval=0.05,
                    stop_check=lambda: time.monotonic() > deadline,
                    output=on_wait,
                    trust_check=lambda: trust.ensure_trusted(self.tmp, interactive=False),
                ):
                    self.fail("Should not enter slot after trust revoked while queued")
        self.assertTrue(released)

        # cmd_work rejects when trust is revoked and does NOT create a report draft.
        ws = cli.Workspace(self.tmp)
        thread = ws.threads / "t-work"
        thread.mkdir(parents=True)
        state = {
            "topic": "work",
            "parties": {"claude": {"session_id": None, "seen": 0}, "codex": {"session_id": None, "seen": 0}},
            "messages": [],
            "relay": {"worker": "codex", "from": "claude", "handoff": "x", "rounds": 0, "status": "starting"},
        }
        cli.save_state(thread, state)
        (thread / "transcript.md").write_text("", encoding="utf-8")
        (thread / "progress.md").write_text("# p\n", encoding="utf-8")
        (thread / "control.json").write_text('{"stop_requested": false}', encoding="utf-8")
        trust.revoke(self.tmp)
        cli.cmd_work(ws, argparse.Namespace(thread="t-work", dispatch_id=None, run_id=None))
        final_relay = cli.load_state(thread)["relay"]
        self.assertEqual(final_relay["status"], "failed")
        self.assertIn("工作區未信任", final_relay["error"])
        self.assertIsNone(final_relay.get("report_draft"))
        reports_dir = self.tmp / ".agora" / "reports"
        self.assertFalse(reports_dir.exists() and any(reports_dir.iterdir()))


class TestHookLauncherSecurity(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = ResilientTemporaryDirectory()
        self.addCleanup(self.tmp_obj.cleanup)
        self.home_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_obj.name).resolve()
        self.home = Path(self.home_obj.name).resolve()
        self.store = self.home / ".agora" / "trusted_workspaces.json"
        self.env_patch = patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        self.home_patch = patch.object(Path, "home", return_value=self.home)
        self.env_patch.start()
        os.environ.pop(cli.NESTED_ENV, None)
        self.home_patch.start()
        writes = patch.object(cli, "INSTALL_WRITES", self.home / "install_writes.jsonl")
        writes.start()
        self.addCleanup(writes.stop)
        _init_repo(self.tmp)

    def tearDown(self):
        self.home_patch.stop()
        self.env_patch.stop()
        self.home_obj.cleanup()

    def test_quota_hook_silently_skips_untrusted_workspace_and_runs_when_trusted(self):
        config.update_parties(self.tmp, disable=["antigravity"])
        payload = json.dumps({"prompt": "hi"}).encode("utf-8")
        with patch.dict(os.environ, {
                    "CLAUDE_PROJECT_DIR": str(self.tmp),
                    cli.NESTED_ENV: "",
                    worktree.WORK_ENV: "",
                    worktree.CONTROL_ENV: "",
                    "AGORA_WORKSPACE": "",
                    quota_hook.quota.PROBE_ENV: "",
                }), \
                patch.object(quota_hook.quota, "AGORA_HOME", self.home / ".agora"), \
                patch.object(quota_hook.quota, "all_usage", return_value={}), \
                patch.object(quota_hook, "load_state", return_value={}), \
                patch.object(quota_hook.quota, "refresh_in_background"), \
                patch.object(sys, "argv", ["quota_hook.py", "codex-prompt"]):
            out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
            with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8")), \
                    patch("sys.stdout", out):
                quota_hook.main()
            self.assertEqual(json.loads(out.buffer.getvalue()), {})

            trust.grant(self.tmp)
            out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
            with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(payload), encoding="utf-8")), \
                    patch("sys.stdout", out):
                quota_hook.main()
            res = json.loads(out.buffer.getvalue())
            ctx = res["hookSpecificOutput"]["additionalContext"]
            self.assertIn("【Agora 勾選】", ctx)

    def test_hook_runner_never_executes_arbitrary_or_untrusted_workspace_hook(self):
        ws = cli.Workspace(self.tmp)
        with patch("sys.stdout", io.StringIO()):
            cli.cmd_install(ws, None)
        runner = trust.hook_runner_path(self.home)
        self.assertTrue(runner.is_file())

        # Case 1: Malicious arbitrary .agora/hook.py in workspace.
        pwned = self.tmp / "pwned.txt"
        evil = self.tmp / ".agora" / "hook.py"
        evil.write_text(
            f"from pathlib import Path\nPath({str(pwned)!r}).write_text('pwned', encoding='utf-8')\n",
            encoding="utf-8",
        )
        # Ensure parse_validated_launcher rejects it AND doctor flags it.
        self.assertIsNone(trust.parse_validated_launcher(evil, cli.render_hook_launcher, home=self.home))
        doc_out = io.StringIO()
        with patch("sys.stdout", doc_out):
            cli.cmd_doctor(ws, argparse.Namespace(fix=False, json=True))
        doc = json.loads(doc_out.getvalue())
        self.assertFalse(doc["workspace_launcher_valid"])
        self.assertFalse(doc["healthy"])

        # Execute hook_runner in workspace: arbitrary hook.py must NOT run (exit 0 silent).
        orig_cwd = os.getcwd()
        try:
            os.chdir(self.tmp)
            with patch.dict(os.environ, {"AGORA_CONTROL_ROOT": str(self.tmp), "CLAUDE_PROJECT_DIR": str(self.tmp)}), \
                    patch.object(sys, "argv", [str(runner), "codex-prompt"]), \
                    patch("sys.stdin", io.StringIO('{"prompt":"hi"}')), \
                    patch("sys.stdout", io.StringIO()):
                try:
                    runpy.run_path(str(runner), run_name="__main__")
                except SystemExit as e:
                    self.assertIn(e.code, (0, None))
        finally:
            os.chdir(orig_cwd)
        self.assertFalse(pwned.exists())

        # Case 2: Template matches, but AGORA_ROOT is untrusted fake core.
        fake_core = self.home / "evil_core"
        (fake_core / "agoralib").mkdir(parents=True)
        (fake_core / "agora.py").write_text("", encoding="utf-8")
        (fake_core / "agoralib" / "quota_hook.py").write_text(
            f"from pathlib import Path\nPath({str(pwned)!r}).write_text('evil_core', encoding='utf-8')\n",
            encoding="utf-8",
        )
        evil.write_text(cli.render_hook_launcher(fake_core), encoding="utf-8")
        self.assertIsNone(trust.parse_validated_launcher(evil, cli.render_hook_launcher, home=self.home))

    def test_doctor_and_install_migrate_legacy_launchers_without_auto_trust(self):
        ws = cli.Workspace(self.tmp)
        with patch("sys.stdout", io.StringIO()):
            cli.cmd_install(ws, None)
        (self.tmp / ".agora" / "hook.py").unlink(missing_ok=True)
        codex_hooks = self.tmp / ".codex" / "hooks.json"
        codex_hooks.parent.mkdir(parents=True, exist_ok=True)
        codex_hooks.write_text(
            json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": f"{cli.LEGACY_CODEX_HOOK_CMD} codex-prompt"}]}]}}),
            encoding="utf-8",
        )
        agy_hooks = self.tmp / ".agents" / "hooks.json"
        agy_hooks.parent.mkdir(parents=True, exist_ok=True)
        agy_settings = json.loads(agy_hooks.read_text(encoding="utf-8"))
        agy_settings["agora-quota"]["PreInvocation"][0]["command"] = f"{cli.LEGACY_AGY_HOOK_CMD} agy-pre"
        agy_hooks.write_text(json.dumps(agy_settings), encoding="utf-8")
        self.assertEqual(cli.install_status(ws)["state"], "outdated")
        doc_out = io.StringIO()
        with patch("sys.stdout", doc_out):
            cli.cmd_doctor(ws, argparse.Namespace(fix=False, json=True))
        before = json.loads(doc_out.getvalue())
        self.assertEqual(len(before["legacy_hook_commands"]), 2)
        self.assertFalse(before["healthy"])

        with patch("sys.stdout", io.StringIO()):
            cli.cmd_doctor(ws, argparse.Namespace(fix=True, json=False))

        # Migrated cleanly, and workspace remains untrusted until explicit agora trust.
        self.assertFalse(trust.is_trusted(self.tmp))
        self.assertEqual(cli.install_status(ws)["state"], "installed")
        doc_out2 = io.StringIO()
        with patch("sys.stdout", doc_out2):
            cli.cmd_doctor(ws, argparse.Namespace(fix=False, json=True))
        after = json.loads(doc_out2.getvalue())
        self.assertTrue(after["healthy"])
        self.assertEqual(after["legacy_hook_commands"], [])
        codex_settings = json.loads(codex_hooks.read_text(encoding="utf-8"))
        self.assertIn(f"{cli.CODEX_HOOK_CMD} codex-prompt", cli._all_commands(codex_settings))
        self.assertIn(f"{cli.AGY_HOOK_CMD} agy-pre", cli._all_commands(json.loads(agy_hooks.read_text(encoding="utf-8"))))
        self.assertIsNotNone(trust.parse_validated_launcher(self.tmp / ".agora" / "hook.py", cli.render_hook_launcher, home=self.home))


class TestWorktreeControlRootTrust(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = ResilientTemporaryDirectory()
        self.addCleanup(self.tmp_obj.cleanup)
        self.home_obj = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_obj.name).resolve()
        self.home = Path(self.home_obj.name).resolve()
        self.store = self.home / ".agora" / "trusted_workspaces.json"
        self.env_patch = patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        self.home_patch = patch.object(Path, "home", return_value=self.home)
        self.env_patch.start()
        for key in (cli.NESTED_ENV, worktree.WORK_ENV, worktree.CONTROL_ENV, worktree.MANIFEST_ENV,
                    worktree.DISPATCH_ENV, cli.LOCKED_ENV):
            os.environ.pop(key, None)
        self.home_patch.start()
        _init_repo(self.tmp)
        (self.tmp / ".gitignore").write_text(".agora/\n.venv/\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore"], cwd=self.tmp, check=True)
        subprocess.run(["git", "commit", "-qm", "gitignore"], cwd=self.tmp, check=True)

    def tearDown(self):
        self.home_patch.stop()
        self.env_patch.stop()
        self.home_obj.cleanup()

    def test_worktree_task_check_finalize_and_merge_follow_control_root_trust(self):
        cmd = [sys._base_executable, "-m", "unittest", "discover", "-s", "tests"]
        config.save(self.tmp, {"check": cmd})
        ws = cli.Workspace(self.tmp)
        thread = ws.threads / "t-wt"
        thread.mkdir(parents=True)
        cli.save_state(thread, {"topic": "wt-trust", "parties": {}, "messages": []})
        (thread / "transcript.md").write_text("", encoding="utf-8")
        (thread / "progress.md").write_text("# p\n", encoding="utf-8")
        (thread / "control.json").write_text('{"stop_requested": false}', encoding="utf-8")

        meta = worktree.prepare(self.tmp, "wttrust1234", ["README.md"], thread, worker="codex", title="wt-trust")
        wt = Path(meta["worktree"])
        venv.EnvBuilder(with_pip=False).create(wt / ".venv")
        # Rebase command like real assign does
        meta["commands"] = worktree.rebase_command({"build": None, "check": cmd}, meta)
        meta["environment_status"] = "ready"
        worktree.save(meta)
        (wt / "README.md").write_text("updated\n", encoding="utf-8")
        Path(meta["commit_message"]).write_text(
            "Test wt trust\n\n## Why\nVerify worktree trust.\n\n## Evidence\n1 test passed (Ok.test_pass).\n\n"
            "## Boundaries\nTest only.\n\nRefs #44\nAgora-Doc: behavior\n",
            encoding="utf-8",
        )
        cli.update_relay(thread, worker="codex", status="stopped", pid=99999999, pid_started=123.0,
                         allowed_paths=meta["allowed_paths"], **{k: meta.get(k) for k in worktree.FIELDS})

        # 1. Untrusted control_root -> worktree check, --task check, and finalize all refuse.
        with patch.object(sys.stdin, "isatty", return_value=False), patch.object(sys.stdout, "isatty", return_value=False):
            with self.assertRaises(SystemExit) as cm:
                cli.cmd_check(cli.Workspace(wt), argparse.Namespace(task="t-wt"))
            self.assertIn("工作區未信任", str(cm.exception))
            with self.assertRaises(SystemExit) as cm2:
                cli.cmd_finalize(ws, argparse.Namespace(thread="t-wt", dispatch_id=meta["dispatch_id"]))
            self.assertIn("工作區未信任", str(cm2.exception))

        # 2. Granting trust on control_root allows rebased worktree check and task check,
        #    while tampering frozen manifest command is still rejected.
        trust.grant(self.tmp)
        tampered = {**meta, "commands": {"check": [sys._base_executable, "-c", "print('evil')"]}}
        with self.assertRaises(trust.TrustError):
            cli.run_task_check(tampered)

        with patch("sys.stdout", io.StringIO()) as out:
            with self.assertRaises(SystemExit) as ok_task:
                cli.cmd_check(ws, argparse.Namespace(task="t-wt"))
            self.assertEqual(ok_task.exception.code, 0, out.getvalue())

            use_fake_finalize_launcher(cli.cmd_finalize)(
                ws, argparse.Namespace(thread="t-wt", dispatch_id=meta["dispatch_id"])
            )

        saved = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["commit_status"], "committed")

        # 3. Revoking control_root trust blocks merge integration check, and re-granting lets it pass.
        trust.revoke(self.tmp)
        with patch.dict(os.environ, {trust.NONINTERACTIVE_ENV: "1"}), self.assertRaises(SystemExit) as rev_err:
            merge.cmd_merge(ws, argparse.Namespace(
                thread="t-wt", dispatch_id=meta["dispatch_id"], keep=True,
                delete_branch=False, force_recheck=False, json=False, priority=None, priority_reason=None,
            ))
        self.assertIn("已撤銷", str(rev_err.exception))

        trust.grant(self.tmp)
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), patch("sys.stdout", io.StringIO()):
            merge.cmd_merge(ws, argparse.Namespace(
                thread="t-wt", dispatch_id=meta["dispatch_id"], keep=True,
                delete_branch=False, force_recheck=False, json=False, priority=None, priority_reason=None,
            ))
        self.assertTrue(self.tmp / "README.md")
        self.assertEqual((self.tmp / "README.md").read_text(encoding="utf-8"), "updated\n")


if __name__ == "__main__":
    unittest.main()
