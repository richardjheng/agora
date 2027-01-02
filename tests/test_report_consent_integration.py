"""Offline integration tests for I1-P: report & consent CLI, failure-point drafting,
Codex consent hook injection, and notification improvements E1-E3.

All tests run strictly offline in temporary directories with AGORA_REPORT_HISTORY
and AGORA_CONSENTS_PATH pointed to temporary paths.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import venv
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .test_finalize_worker import use_fake_finalize_launcher
else:
    from test_finalize_worker import use_fake_finalize_launcher

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agoralib import (  # noqa: E402
    baseline,
    cli,
    completions,
    config,
    consent,
    jobs,
    merge,
    parties,
    quota_hook,
    report,
    sandbox,
    trust,
    worktree,
)

try:
    from ._human_env import isolate_human_environment
    from . import test_worktree as fixtures
except ImportError:
    from _human_env import isolate_human_environment
    import test_worktree as fixtures


class IsolatedIntegrationBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / "workspace"
        self.root.mkdir()
        self.outside = self.base / "outside"
        self.outside.mkdir()
        self.history_file = self.outside / "report_history.json"
        self.consents_file = self.outside / "consents.json"

        isolate_human_environment(self)
        for key in (
            "AGORA_WORKSPACE",
            parties.LOCKED_ENV,
            worktree.CONTROL_ENV,
            baseline.RECORD_ENV,
            worktree.INTEGRATION_CHECK_ENV,
        ):
            os.environ.pop(key, None)
        os.environ[report.HISTORY_ENV] = str(self.history_file)
        os.environ[consent.STORE_ENV] = str(self.consents_file)
        os.environ.update(HOME=str(self.outside), USERPROFILE=str(self.outside))
        trust.grant(self.root)

        for patcher in (
            patch.object(sandbox, "network_restricted", return_value=False),
            patch.object(sandbox, "is_codex_sandbox", return_value=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        self.ws = cli.Workspace(self.root)

    def run_cli(self, *argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        code = 0
        with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            try:
                cli.main(["--workspace", str(self.root), *argv])
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()


class TestReportSubcommands(IsolatedIntegrationBase):
    def _create_clean_draft(self, operation="send", code="AGORA-CALL-UNKNOWN", summary="CLI 呼叫異常測試摘要。"):
        return report.create_draft(
            self.root,
            {"type": "call_error", "kind": "unknown", "code": code, "operation": operation, "summary": summary},
            history_file=self.history_file,
        )

    def test_list_show_edit_dismiss_and_json_contract(self):
        code, out, _ = self.run_cli("report", "list", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), [])

        draft = self._create_clean_draft()
        draft_id = draft["id"]

        code, out, _ = self.run_cli("report", "list", "--json")
        self.assertEqual(code, 0)
        items = json.loads(out)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(
            set(item.keys()),
            {"id", "code", "operation", "title", "status", "count", "created_at", "path"},
        )
        self.assertEqual(item["id"], draft_id)
        self.assertEqual(item["code"], "AGORA-CALL-UNKNOWN")
        self.assertEqual(item["operation"], "send")
        self.assertEqual(item["status"], "draft")
        self.assertEqual(item["count"], 1)
        self.assertEqual(Path(item["path"]).resolve(), Path(draft["draft_path"]).resolve())

        code, out, _ = self.run_cli("report", "list")
        self.assertEqual(code, 0)
        self.assertIn(draft_id, out)
        self.assertIn("AGORA-CALL-UNKNOWN", out)

        code, out, _ = self.run_cli("report", "show", draft_id)
        self.assertEqual(code, 0)
        self.assertIn(draft_id, out)
        self.assertIn("CLI 呼叫異常測試摘要。", out)

        code, out, _ = self.run_cli("report", "edit", draft_id)
        self.assertEqual(code, 0)
        self.assertEqual(Path(out.strip()).resolve(), Path(draft["draft_path"]).resolve())

        code, out, _ = self.run_cli("report", "dismiss", draft_id)
        self.assertEqual(code, 0)
        self.assertIn("已略過", out)
        reloaded = report.load_draft(self.root, draft_id)
        self.assertEqual(reloaded["meta"]["status"], "dismissed")

    def test_submit_requires_yes_shows_preview_and_existing_hint(self):
        draft = self._create_clean_draft()
        draft_id = draft["id"]
        calls = []

        def fake_gh(cmd):
            calls.append(list(cmd))
            if cmd[:3] == ["gh", "issue", "list"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps([{"number": 42, "title": "[AGORA-CALL-UNKNOWN] existing", "url": "https://github.com/richardjheng/agora/issues/42", "state": "OPEN"}]),
                    "",
                )
            if cmd[:3] == ["gh", "issue", "create"]:
                return subprocess.CompletedProcess(cmd, 0, "https://github.com/richardjheng/agora/issues/99\n", "")
            if cmd[:3] == ["gh", "issue", "comment"]:
                return subprocess.CompletedProcess(cmd, 0, "https://github.com/richardjheng/agora/issues/42#issuecomment-1\n", "")
            raise AssertionError(f"unexpected gh cmd: {cmd}")

        with patch.object(report, "_default_gh_runner", side_effect=fake_gh):
            # Without --yes: shows preview, target, existing issue hint, does NOT submit
            code, out, err = self.run_cli("report", "submit", draft_id)
            self.assertEqual(code, 0, err)
            self.assertIn("建立新 issue", out)
            self.assertIn("CLI 呼叫異常測試摘要。", out)
            self.assertIn("#42", out)
            self.assertIn("--comment 42", out)
            self.assertIn("--yes", out)
            self.assertEqual([c[:3] for c in calls], [["gh", "issue", "list"]])

            # With --comment 42 --yes: submits comment
            calls.clear()
            code, out, err = self.run_cli("report", "submit", draft_id, "--comment", "42", "--yes")
            self.assertEqual(code, 0, err)
            self.assertIn("#42 補充留言", out)
            self.assertIn("已送出問題回報", out)
            self.assertIn("https://github.com/richardjheng/agora/issues/42#issuecomment-1", out)
            self.assertTrue(any(c[:4] == ["gh", "issue", "comment", "42"] for c in calls))
            self.assertEqual(report.load_draft(self.root, draft_id)["meta"]["status"], "sent")

    def test_submit_rejects_residual_sensitive_data(self):
        draft = self._create_clean_draft()
        draft_id = draft["id"]
        Path(draft["draft_path"]).write_text(
            draft["content"] + "\n外洩路徑：C:\\Users\\SecretPerson\\private-repo\\main.py\nemail=secret@corp.example\n",
            encoding="utf-8",
        )
        with patch.object(report, "_default_gh_runner") as gh_mock:
            code, out, err = self.run_cli("report", "submit", draft_id, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("殘留敏感資訊", err)
        self.assertIn("email", err)
        gh_mock.assert_not_called()
        self.assertEqual(report.load_draft(self.root, draft_id)["meta"]["status"], "draft")

    def test_submit_rejected_in_agora_invoked_or_dispatch_env(self):
        draft = self._create_clean_draft()
        draft_id = draft["id"]
        for env_key, env_val in (
            (parties.NESTED_ENV, "1"),
            (worktree.DISPATCH_ENV, "disp123"),
            (worktree.MANIFEST_ENV, str(self.root / "manifest.json")),
            (worktree.WORK_ENV, str(self.root)),
        ):
            with self.subTest(env_key=env_key), patch.dict(os.environ, {env_key: env_val}):
                with patch.object(report, "_default_gh_runner") as gh_mock:
                    code, _, _ = self.run_cli("report", "submit", draft_id, "--yes")
                self.assertNotEqual(code, 0)
                self.assertIn("只有使用者本人", str(code))
                gh_mock.assert_not_called()

    def test_submit_url_fallback_when_gh_missing_or_unauthenticated(self):
        draft = self._create_clean_draft()
        draft_id = draft["id"]

        with patch.object(report, "_default_gh_runner", side_effect=FileNotFoundError("gh")):
            code, out, err = self.run_cli("report", "submit", draft_id, "--yes")
        self.assertEqual(code, 0, err)
        self.assertIn("https://github.com/richardjheng/agora/issues/new?", out)
        self.assertEqual(report.load_draft(self.root, draft_id)["meta"]["status"], "draft")

        def unauth_gh(cmd):
            return subprocess.CompletedProcess(cmd, 1, "", "To get started with GitHub CLI, please run: gh auth login")

        with patch.object(report, "_default_gh_runner", side_effect=unauth_gh):
            code, out, err = self.run_cli("report", "submit", draft_id, "--yes")
        self.assertEqual(code, 0, err)
        self.assertIn("https://github.com/richardjheng/agora/issues/new?", out)
        self.assertEqual(report.load_draft(self.root, draft_id)["meta"]["status"], "draft")


class TestConsentSubcommands(IsolatedIntegrationBase):
    def test_grant_show_json_and_revoke_lifecycle(self):
        code, out, _ = self.run_cli("consent", "show", "--json")
        self.assertEqual(code, 0)
        self.assertIsNone(json.loads(out))

        code, out, _ = self.run_cli("consent", "show")
        self.assertEqual(code, 0)
        self.assertIn("沒有有效的外送同意紀錄", out)
        self.assertIn("預設排除規則", out)
        self.assertIn("平台審核仍可能拒絕", out)

        code, out, err = self.run_cli(
            "consent", "grant",
            "--to", "claude", "codex",
            "--purpose", "程式碼審查與討論",
            "--data-classes", "原始碼", "測試摘要",
            "--allow", "src/**", "tests/**",
            "--deny", "src/private/**",
            "--expires", "7d",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("已建立外送同意紀錄", out)

        code, out, _ = self.run_cli("consent", "show", "--json")
        self.assertEqual(code, 0)
        active = json.loads(out)
        self.assertEqual(active, consent.active(self.root))
        self.assertEqual(active["recipients"], ["claude", "codex"])
        self.assertEqual(active["allow_paths"], ["src/**", "tests/**"])
        self.assertIn("src/private/**", active["deny_paths"])
        self.assertTrue(set(consent.DEFAULT_DENY_PATHS) <= set(active["deny_paths"]))

        code, out, _ = self.run_cli("consent", "show")
        self.assertEqual(code, 0)
        self.assertIn("程式碼審查與討論", out)
        self.assertIn("預設排除規則", out)
        self.assertIn("剩餘效期", out)
        self.assertIn("平台審核仍可能拒絕", out)

        code, out, _ = self.run_cli("consent", "revoke")
        self.assertEqual(code, 0)
        self.assertIn("已撤銷", out)

        code, out, _ = self.run_cli("consent", "show", "--json")
        self.assertEqual(code, 0)
        self.assertIsNone(json.loads(out))

    def test_consent_rejected_in_agora_invoked_and_dispatch_env(self):
        for env_key, env_val in ((parties.NESTED_ENV, "1"), (worktree.DISPATCH_ENV, "disp1")):
            for subcmd in (
                ["consent", "show"],
                ["consent", "revoke"],
                ["consent", "grant", "--to", "codex", "--purpose", "test", "--data-classes", "code", "--allow", "src/**", "--expires", "1d"],
            ):
                with self.subTest(env_key=env_key, subcmd=subcmd[1]), patch.dict(os.environ, {env_key: env_val}):
                    code, _, _ = self.run_cli(*subcmd)
                    self.assertNotEqual(code, 0)
                    self.assertIn("只有使用者本人", str(code))


class TestQuotaHookConsentInjection(IsolatedIntegrationBase):
    def _run_hook(self, mode, *, invoked=False):
        stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps({"invocationNum": 1}).encode()), encoding="utf-8")
        with patch("sys.stdout", stdout), patch("sys.stdin", stdin), patch("sys.stderr", io.StringIO()), \
                patch("sys.argv", ["quota_hook.py", mode]), \
                patch.dict(os.environ, {"AGORA_INVOKED": "1" if invoked else "", quota_hook.quota.PROBE_ENV: ""}), \
                patch.object(quota_hook, "project_root", return_value=self.root), \
                patch.object(quota_hook.quota, "AGORA_HOME", self.outside), \
                patch.object(quota_hook.quota, "all_usage", return_value={}), \
                patch.object(quota_hook, "load_state", return_value={}), \
                patch.object(quota_hook, "routing_line", return_value=None), \
                patch.object(quota_hook.quota, "refresh_in_background"):
            quota_hook.main()
        return json.loads(stdout.buffer.getvalue())

    def test_codex_hook_includes_summary_only_when_active_and_not_for_claude_or_agy(self):
        # No consent yet -> Codex hook does not attach summary
        out = self._run_hook("codex-prompt")
        self.assertNotIn("使用者同意將工作區資料提供給", json.dumps(out, ensure_ascii=False))

        # Grant active consent
        now = datetime.now(timezone.utc)
        rec = consent.grant(
            self.root,
            recipients=["claude", "codex"],
            purpose="跨 AI 審查",
            data_classes=["原始碼"],
            allow_paths=["agoralib/**"],
            granted_by="Richard",
            expires_at=now + timedelta(days=3),
            now=now,
        )
        expected_summary = consent.summary(rec, now=now)

        # Codex gets the summary
        codex_out = self._run_hook("codex-prompt")
        codex_ctx = codex_out["hookSpecificOutput"]["additionalContext"]
        self.assertIn(expected_summary, codex_ctx)

        # Invoked Codex does not
        invoked_out = self._run_hook("codex-prompt", invoked=True)
        self.assertNotIn(expected_summary, json.dumps(invoked_out, ensure_ascii=False))

        # Claude and Antigravity never get the summary
        for mode in ("claude-prompt", "claude-tool", "agy-pre"):
            other_out = self._run_hook(mode)
            self.assertNotIn(expected_summary, json.dumps(other_out, ensure_ascii=False))

        # After revoke -> Codex no longer gets the summary
        consent.revoke(self.root)
        revoked_out = self._run_hook("codex-prompt")
        self.assertNotIn("使用者同意將工作區資料提供給", json.dumps(revoked_out, ensure_ascii=False))


class TestFailurePointDrafting(IsolatedIntegrationBase):
    def _make_thread(self, name="20261204-090000-test"):
        thread = self.ws.threads / name
        thread.mkdir(parents=True, exist_ok=True)
        cli.save_state(
            thread,
            {
                "topic": "測試討論串",
                "created": "2026-12-04 09:00:00",
                "parties": {
                    "claude": cli.new_party(),
                    "codex": cli.new_party(),
                    "antigravity": cli.new_party(),
                },
                "messages": [{"speaker": "human", "text": "hi", "time": "2026-12-04 09:00:00", "via_cli": False}],
            },
        )
        (thread / "transcript.md").write_text("", encoding="utf-8")
        return thread

    def test_call_error_draft_vs_record_and_stderr_notice(self):
        thread = self._make_thread("t-call")

        # 1) record-class event (quota) -> no draft created
        stderr = io.StringIO()
        with patch.object(cli, "call_party", side_effect=parties.CallError("rate limit 429", quota_exhausted=True, kind="quota")), \
                patch("sys.stderr", stderr):
            with self.assertRaises(cli.CallFailed):
                cli.invoke(self.ws, thread, "codex")
        self.assertEqual(report.list_drafts(self.root), [])
        self.assertNotIn("已起草問題回報", stderr.getvalue())

        # 2) draft-class event (unknown) -> draft created + stderr notice
        stderr = io.StringIO()
        with patch.object(cli, "call_party", side_effect=parties.CallError("mystery cli failure", kind="unknown")), \
                patch("sys.stderr", stderr):
            with self.assertRaises(cli.CallFailed):
                cli.invoke(self.ws, thread, "codex")
        drafts = report.list_drafts(self.root)
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["meta"]["code"], "AGORA-CALL-UNKNOWN")
        self.assertIn(f"已起草問題回報 {drafts[0]['id']}：agora report show {drafts[0]['id']}", stderr.getvalue())

    def test_main_unexpected_exception_drafts_and_preserves_exception(self):
        stderr = io.StringIO()
        with patch.object(cli, "cmd_list", side_effect=RuntimeError("boom internal bug")), \
                patch("sys.stderr", stderr):
            with self.assertRaisesRegex(RuntimeError, "boom internal bug"):
                cli.main(["--workspace", str(self.root), "list"])
        drafts = report.list_drafts(self.root)
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["meta"]["code"], "AGORA-INTERNAL-ERROR")
        self.assertIn(f"已起草問題回報 {drafts[0]['id']}：agora report show {drafts[0]['id']}", stderr.getvalue())

    def test_drafting_failure_never_alters_original_error_or_exit_code(self):
        thread = self._make_thread("t-broken-draft")
        stderr = io.StringIO()
        with patch.object(cli, "call_party", side_effect=parties.CallError("orig failure", kind="unknown")), \
                patch.object(report, "process_event", side_effect=PermissionError("cannot write draft")), \
                patch("sys.stderr", stderr):
            with self.assertRaises(cli.CallFailed) as caught:
                cli.invoke(self.ws, thread, "codex")
        self.assertIn("orig failure", str(caught.exception))

        # Also check top-level main unexpected exception still re-raises original exception
        with patch.object(cli, "cmd_list", side_effect=ValueError("top boom")), \
                patch.object(report, "process_event", side_effect=OSError("disk full")), \
                patch("sys.stderr", io.StringIO()):
            with self.assertRaisesRegex(ValueError, "top boom"):
                cli.main(["--workspace", str(self.root), "list"])


class TestDispatchDraftingAndNotificationsE1E2E3(unittest.TestCase):
    task = fixtures.WorktreeTests.task
    message = fixtures.WorktreeTests.message
    modify = fixtures.WorktreeTests.modify

    def setUp(self):
        fixtures.WorktreeTests.setUp(self)
        self.outside = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.outside, ignore_errors=True))
        os.environ[report.HISTORY_ENV] = str(self.outside / "report_history.json")
        os.environ[consent.STORE_ENV] = str(self.outside / "consents.json")
        os.environ.pop(parties.NESTED_ENV, None)

    def _prepare_test_repo(self, test_source):
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests" / "test_demo.py").write_text(test_source, encoding="utf-8")
        worktree.git(self.root, "add", "tests")
        worktree.git(self.root, "commit", "-m", "add tests")
        meta = self.task(allowed=["app.py", "tests/*"])
        target = Path(meta["worktree"])
        venv.EnvBuilder(with_pip=False).create(target / ".venv")
        meta.update(
            environment_status="ready",
            commands={"build": None, "check": ["python", "-m", "unittest", "discover", "-s", "tests"]},
        )
        worktree.save(meta)
        cfg = config.load(self.root)
        cfg["check"] = meta["commands"]["check"]
        config.save(self.root, cfg)
        trust.grant(self.root)
        self.modify(meta)
        self.message(meta)
        return meta

    @use_fake_finalize_launcher
    def test_e1_flaky_only_and_pending_baseline_classification(self):
        # Flaky test: fails on first run, passes on second run
        flaky_source = (
            "import pathlib, unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_flaky(self):\n"
            "        marker = pathlib.Path('.agora-flaky-once')\n"
            "        seen = marker.exists()\n"
            "        marker.write_text('seen')\n"
            "        self.assertTrue(seen)\n"
        )
        meta = self._prepare_test_repo(flaky_source)
        worktree.git(Path(meta["worktree"]), "config", "core.excludesFile", str(self.root / "runtime-ignore"))
        (self.root / "runtime-ignore").write_text(".agora-flaky-once\n", encoding="utf-8")

        cli.update_relay(
            self.thread,
            **{k: v for k, v in meta.items() if k != "thread"},
            status="stopped",
            worker="codex",
            pid=99999999,
            pid_started=123.0,
        )
        (self.thread / "transcript.md").write_text("", encoding="utf-8")
        ws = cli.Workspace(self.root)

        # 1) Check pending state display in baseline.describe & status
        pending_record = {
            **cli.load_state(self.thread)["relay"],
            "thread": str(self.thread),
            "baseline_classification": baseline.classification_summary(pending=True),
        }
        self.assertEqual(baseline.describe(pending_record), "基準比對進行中")
        pending_item = completions.event(self.thread, "relay", {**pending_record, "status": "failed"}, "test")
        self.assertIn("基準比對進行中", completions.describe(pending_item))

        # 2) Run real finalize -> fails with all-flaky classification
        with patch.object(cli, "AGORA_ROOT_DIR", Path(cli.__file__).resolve().parents[1]):
            with self.assertRaises(SystemExit):
                cli.cmd_finalize(ws, argparse.Namespace(thread="t1", dispatch_id=None))

        saved_meta = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
        saved_relay = cli.load_state(self.thread)["relay"]
        expected_bc = {
            "pending": False,
            "new": [],
            "preexisting": [],
            "flaky": ["test_demo.T.test_flaky"],
            "unparsed": [],
        }
        self.assertEqual(saved_meta["baseline_classification"], expected_bc)
        self.assertEqual(saved_relay["baseline_classification"], expected_bc)

        expected_hint = f"唯一失敗為不穩定項目，可用 `agora finalize t1 --dispatch-id {meta['dispatch_id']}` 重跑完整驗證"

        # completions.event & describe
        events, _ = completions.snapshot(self.root)
        failed_events = [e for e in events if e.get("dispatch_id") == meta["dispatch_id"] and e.get("status") == "failed"]
        self.assertEqual(len(failed_events), 1)
        self.assertEqual(failed_events[0]["baseline_classification"], expected_bc)
        self.assertIn(expected_hint, completions.describe(failed_events[0]))

        # status text & json
        out = io.StringIO()
        with patch("sys.stdout", out):
            cli.cmd_status(ws, argparse.Namespace(thread="t1", wait=None, json=False))
        self.assertIn(expected_hint, out.getvalue())

        out_json = io.StringIO()
        with patch("sys.stdout", out_json):
            cli.cmd_status(ws, argparse.Namespace(thread="t1", wait=None, json=True))
        status_data = json.loads(out_json.getvalue())
        self.assertEqual(status_data["baseline_classification"], expected_bc)

        # transcript system note
        transcript = (self.thread / "transcript.md").read_text(encoding="utf-8")
        self.assertIn(expected_hint, transcript)

        # Project test failure did NOT draft an Agora bug report
        self.assertEqual(report.list_drafts(self.root), [])

    @use_fake_finalize_launcher
    def test_e2_finalize_success_emits_new_completion_report_for_watch_and_hook(self):
        # First check fails, second check (via finalize) passes!
        source = (
            "import pathlib, unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertTrue(True)\n"
        )
        meta = self._prepare_test_repo(source)
        cli.update_relay(
            self.thread,
            **{
                **{k: v for k, v in meta.items() if k != "thread"},
                "status": "failed",
                "commit_status": "check_failed",
                "check_result": {"exit_code": 1, "output_tail": "FAILED"},
                "worker": "codex",
                "pid": 99999999,
                "pid_started": 123.0,
            },
        )
        ws = cli.Workspace(self.root)

        # Step 1: Watch consumes initial failed completion
        out1 = io.StringIO()
        with patch("sys.stdout", out1):
            cli.cmd_watch(ws, argparse.Namespace(timeout=0))
        self.assertIn("收尾驗證失敗", out1.getvalue())

        # Watch now reports nothing pending
        out_idle = io.StringIO()
        with patch("sys.stdout", out_idle):
            cli.cmd_watch(ws, argparse.Namespace(timeout=0))
        self.assertIn("沒有尚未回報", out_idle.getvalue())

        # Step 2: Host runs finalize -> passes & commits
        with patch.object(cli, "AGORA_ROOT_DIR", Path(cli.__file__).resolve().parents[1]), \
                patch("sys.stdout", io.StringIO()):
            cli.cmd_finalize(ws, argparse.Namespace(thread="t1", dispatch_id=None))

        # Step 3: Watch reports AGAIN with "已提交（finalize 重驗通過）"
        out2 = io.StringIO()
        with patch("sys.stdout", out2):
            cli.cmd_watch(ws, argparse.Namespace(timeout=0))
        self.assertIn("已提交（finalize 重驗通過）", out2.getvalue())

        # Step 4: Repeat with hook補報 for a second dispatch
        meta2 = self.task("two", allowed=["app.py"])
        venv.EnvBuilder(with_pip=False).create(Path(meta2["worktree"]) / ".venv")
        meta2.update(environment_status="ready", commands={"build": None, "check": ["python", "-m", "unittest", "discover", "-s", "tests"]})
        worktree.save(meta2)
        cfg = config.load(self.root)
        cfg["check"] = meta2["commands"]["check"]
        config.save(self.root, cfg)
        trust.grant(self.root)
        self.modify(meta2, text="VALUE = 5\n")
        self.message(meta2)
        cli.update_relay(
            self.thread,
            **{
                **{k: v for k, v in meta2.items() if k != "thread"},
                "status": "failed",
                "commit_status": "check_failed",
                "check_result": {"exit_code": 1, "output_tail": "FAILED"},
                "worker": "codex",
                "pid": 99999999,
                "pid_started": 123.0,
            },
        )
        # Consume initial failure via watch
        with patch("sys.stdout", io.StringIO()):
            cli.cmd_watch(ws, argparse.Namespace(timeout=0))
        # Finalize succeeds
        with patch.object(cli, "AGORA_ROOT_DIR", Path(cli.__file__).resolve().parents[1]), \
                patch("sys.stdout", io.StringIO()):
            cli.cmd_finalize(ws, argparse.Namespace(thread="t1", dispatch_id="two"))
        # Hook picks up the new finalize-passed report!
        stdout_buf = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        stdin_buf = io.TextIOWrapper(io.BytesIO(b"{}"), encoding="utf-8")
        with patch("sys.stdout", stdout_buf), patch("sys.stdin", stdin_buf), patch("sys.stderr", io.StringIO()), \
                patch("sys.argv", ["quota_hook.py", "claude-prompt"]), \
                patch.dict(os.environ, {"AGORA_INVOKED": "", quota_hook.quota.PROBE_ENV: ""}), \
                patch.object(quota_hook, "project_root", return_value=self.root), \
                patch.object(quota_hook.quota, "AGORA_HOME", self.outside), \
                patch.object(quota_hook.quota, "all_usage", return_value={}), \
                patch.object(quota_hook, "load_state", return_value={}), \
                patch.object(quota_hook, "routing_line", return_value=None), \
                patch.object(quota_hook.quota, "refresh_in_background"):
            quota_hook.main()
        hook_out = json.loads(stdout_buf.buffer.getvalue())
        self.assertIn("已提交（finalize 重驗通過）", hook_out["hookSpecificOutput"]["additionalContext"])

    def test_e3_dead_merge_check_displays_interrupted_without_modifying_manifest(self):
        meta = self.task("mcheck1", allowed=["app.py"])
        self.modify(meta)
        self.message(meta)
        worktree.finalize(meta, lambda m: {"exit_code": 0})
        meta["merge_record"] = {
            "merged": True,
            "branch": meta["branch"],
            "commit_sha": meta["commit_sha"],
            "check_in_progress": {
                "batch_id": "deadbatch1",
                "host": socket.gethostname(),
                "pid": 99999998,
                "pid_started": 100.0,
                "started_at": "2026-12-04T01:00:00+08:00",
            },
        }
        worktree.save(meta)
        cli.update_relay(
            self.thread,
            **{k: meta.get(k) for k in worktree.FIELDS},
            worker="codex",
            status="done",
            pid=99999999,
            pid_started=123.0,
        )
        manifest_path = Path(meta["manifest"])
        state_path = self.thread / "state.json"
        manifest_before = manifest_path.read_bytes()
        state_before = state_path.read_bytes()

        ws = cli.Workspace(self.root)
        expected_msg = f"整合驗證程序已中斷（未完成），請重跑：agora merge t1 --dispatch-id {meta['dispatch_id']}"

        with patch.object(jobs, "pid_alive", return_value=False):
            out_status = io.StringIO()
            with patch("sys.stdout", out_status):
                cli.cmd_status(ws, argparse.Namespace(thread="t1", wait=None, json=False))
            self.assertIn(expected_msg, out_status.getvalue())
            self.assertNotIn("整合驗證進行中", out_status.getvalue())

            out_act = io.StringIO()
            with patch("sys.stdout", out_act):
                cli.cmd_activity(ws, argparse.Namespace(json=False))
            self.assertIn(expected_msg, out_act.getvalue())

            out_act_json = io.StringIO()
            with patch("sys.stdout", out_act_json):
                cli.cmd_activity(ws, argparse.Namespace(json=True))
            act_items = json.loads(out_act_json.getvalue())
            merge_items = [it for it in act_items if it.get("type") == "merge_check"]
            self.assertEqual(len(merge_items), 1)
            self.assertTrue(merge_items[0]["check_interrupted"])

        # Manifest and state must NOT be mutated by status/activity
        self.assertEqual(manifest_path.read_bytes(), manifest_before)
        self.assertEqual(state_path.read_bytes(), state_before)

        # When PID IS alive, shows in-progress and check_interrupted=False
        with patch.object(jobs, "pid_alive", side_effect=lambda pid, started=None: pid == 99999998):
            out_live = io.StringIO()
            with patch("sys.stdout", out_live):
                cli.cmd_status(ws, argparse.Namespace(thread="t1", wait=None, json=False))
            self.assertIn("整合驗證進行中", out_live.getvalue())
            out_act_live = io.StringIO()
            with patch("sys.stdout", out_act_live):
                cli.cmd_activity(ws, argparse.Namespace(json=True))
            act_live = json.loads(out_act_live.getvalue())
            merge_live = [it for it in act_live if it.get("type") == "merge_check"]
            self.assertEqual(len(merge_live), 1)
            self.assertFalse(merge_live[0]["check_interrupted"])

    @use_fake_finalize_launcher
    def test_check_framework_parse_crash_and_dispatch_report_draft_propagation(self):
        source = (
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_fail(self):\n"
            "        self.fail('boom')\n"
        )
        meta = self._prepare_test_repo(source)
        cli.update_relay(
            self.thread,
            **{k: v for k, v in meta.items() if k != "thread"},
            status="stopped",
            worker="codex",
            pid=99999999,
            pid_started=123.0,
        )
        ws = cli.Workspace(self.root)
        stderr = io.StringIO()
        with patch.object(cli, "AGORA_ROOT_DIR", Path(cli.__file__).resolve().parents[1]), \
                patch.object(baseline, "parse", side_effect=RuntimeError("parser exploded")), \
                patch("sys.stderr", stderr):
            with self.assertRaises(SystemExit):
                cli.cmd_finalize(ws, argparse.Namespace(thread="t1", dispatch_id=None))

        saved_meta = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
        saved_relay = cli.load_state(self.thread)["relay"]
        rd = saved_meta.get("report_draft")
        self.assertIsInstance(rd, dict)
        self.assertEqual(set(rd.keys()), {"id", "code", "title", "path"})
        self.assertEqual(rd["code"], "AGORA-CHECK-FRAMEWORK-CRASH")
        self.assertTrue(Path(rd["path"]).is_file())
        self.assertEqual(saved_relay["report_draft"], rd)
        self.assertIn(f"已起草問題回報 {rd['id']}：agora report show {rd['id']}", stderr.getvalue())

        # Shared field also present in completions.event
        events, _ = completions.snapshot(self.root)
        matched = [e for e in events if e.get("report_draft") == rd]
        self.assertEqual(len(matched), 1)

    def test_work_permission_denied_when_configured_drafts_to_manifest_relay_and_event(self):
        meta = self.task("perm1", allowed=["app.py"])
        venv.EnvBuilder(with_pip=False).create(Path(meta["worktree"]) / ".venv")
        meta.update(environment_status="ready", commands={"build": None, "check": [sys.executable, "-c", "pass"]})
        worktree.save(meta)
        cfg = config.load(self.root)
        cfg["check"] = meta["commands"]["check"]
        config.save(self.root, cfg)
        trust.grant(self.root)
        cli.save_state(self.thread, {
            "topic": "perm-test",
            "parties": {"claude": cli.new_party(), "codex": cli.new_party()},
            "messages": [],
            "relay": {
                "worker": "codex", "from": "claude", "handoff": "工作單", "rounds": 0,
                "status": "starting", "dispatch_created": True,
                **{k: meta.get(k) for k in worktree.FIELDS},
                "allowed_paths": meta["allowed_paths"],
            },
        })
        (self.thread / "progress.md").write_text("# 進度\n", encoding="utf-8")
        (self.thread / "control.json").write_text('{"stop_requested": false}', encoding="utf-8")

        denied_err = parties.CallError(
            "command denied",
            denied=True,
            denials=[{"action": "command", "target": "agora check"}],
            kind="denied",
        )
        ws = cli.Workspace(self.root)
        stderr = io.StringIO()
        with patch.object(cli, "call_party", side_effect=denied_err), \
                patch.object(cli, "party_usage", return_value={"remaining_pct": 80, "resets_at": time.time() + 3600, "updated_at": time.time()}), \
                patch.object(cli, "git_status", return_value=""), \
                patch.object(cli.quota, "refresh"), \
                patch.object(worktree, "setup_environment"), \
                patch.object(cli.shares, "dispatch_state", return_value={"dispatches": {meta["dispatch_id"]: {}}}), \
                patch.object(cli.shares, "recover_dispatch", return_value={"dispatches": {meta["dispatch_id"]: {}}}), \
                patch("sys.stdout", io.StringIO()), patch("sys.stderr", stderr):
            cli.cmd_work(ws, argparse.Namespace(thread="t1", dispatch_id=meta["dispatch_id"], run_id=None))

        saved_meta = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
        saved_relay = cli.load_state(self.thread)["relay"]
        rd = saved_relay.get("report_draft")
        self.assertIsInstance(rd, dict)
        self.assertEqual(rd["code"], "AGORA-PERMISSION-DENIED")
        self.assertEqual(saved_meta.get("report_draft"), rd)
        self.assertIn(f"已起草問題回報 {rd['id']}：agora report show {rd['id']}", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
