"""Tests for agoralib/report.py: classification, whitelist assembly, sanitization,
residual scanning, fingerprinting, draft lifecycle, and GitHub issue submission.

All tests are strictly offline (using injected gh runners) and isolated from real ~/.agora.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agoralib import parties, report  # noqa: E402

try:
    from ._human_env import isolate_human_environment
except ImportError:
    from _human_env import isolate_human_environment


class TestClassify(unittest.TestCase):
    def test_draft_events(self):
        cases = [
            {"type": "call_error", "kind": "unknown", "operation": "send"},
            {"error": parties.CallError("unexpected", kind="unknown"), "operation": "reply"},
            {"error": parties.CallError("no kind set"), "operation": "send"},
            {"type": "call_error", "kind": "protocol", "operation": "send"},
            {"type": "cli_protocol", "operation": "reply"},
            {"type": "internal_exception", "operation": "assign"},
            {"exception": RuntimeError("internal bug"), "operation": "assign"},
            {"type": "merge_failed", "operation": "merge"},
            {"operation": "merge", "status": "failed"},
            {"type": "finalize_failed", "operation": "finalize"},
            {"operation": "finalize", "status": "failed"},
            {"type": "worktree_failed", "operation": "worktree"},
            {"operation": "worktree", "status": "failed"},
            {"type": "check_framework_crash", "operation": "check"},
            {"operation": "check_framework", "kind": "parse_crash"},
            {"type": "call_error", "kind": "denied", "permissions_configured": True},
            {"type": "permission_denied", "permissions_configured": True},
            {"type": "sandbox_blocked", "permissions_configured": True},
            {"type": "call_error", "kind": "sandbox", "permissions_configured": True},
        ]
        for event in cases:
            with self.subTest(event=event):
                self.assertEqual(report.classify(event), "draft")

    def test_record_events(self):
        cases = [
            {"type": "call_error", "kind": "quota"},
            {"error": parties.CallError("rate limit", quota_exhausted=True, kind="quota")},
            {"type": "call_error", "kind": "billing"},
            {"type": "call_error", "kind": "auth"},
            {"type": "call_error", "kind": "context_limit"},
            {"error": parties.CallError("prompt is too long", kind="context_limit")},
            {"type": "call_error", "kind": "network"},
            {"type": "network", "operation": "send"},
            {"type": "user_cancelled", "operation": "assign"},
            {"kind": "cancelled", "operation": "merge"},
            {"type": "project_test_failed", "operation": "finalize"},
            {"operation": "finalize", "kind": "project_test_failed", "status": "failed"},
            {"type": "call_error", "kind": "denied", "permissions_configured": False},
            {"type": "sandbox_blocked", "permissions_configured": False},
        ]
        for event in cases:
            with self.subTest(event=event):
                self.assertEqual(report.classify(event), "record")

    def test_ignored_events_return_none(self):
        for event in (None, {}, "not-a-dict", {"type": "info"}, {"operation": "merge", "status": "ok"}, {"ok": True, "type": "merge_failed"}):
            with self.subTest(event=event):
                self.assertIsNone(report.classify(event))

    def test_context_limit_error_code_and_record_only(self):
        events = [
            {"type": "call_error", "kind": "context_limit", "operation": "send"},
            {"error": parties.CallError("input token count exceeds the maximum", kind="context_limit"), "operation": "send"},
        ]
        for event in events:
            with self.subTest(event=event):
                self.assertEqual(report.classify(event), "record")
                self.assertEqual(report.error_code(event), report.CODE_CALL_CONTEXT_LIMIT)
                self.assertEqual(report.error_code(event), "AGORA-CALL-CONTEXT-LIMIT")
        with tempfile.TemporaryDirectory() as tmp:
            outcome = report.process_event(Path(tmp), events[0], history_file=Path(tmp) / "history.json")
            self.assertEqual(outcome["action"], "record")
            self.assertEqual(report.list_drafts(Path(tmp)), [])
            self.assertIn(report.CODE_CALL_CONTEXT_LIMIT, report._DEFAULT_SUMMARIES)

    def test_agy_print_timeout_is_recorded_not_drafted_as_unknown(self):
        err = parties.CallError(
            "Antigravity 未產生回覆（timeout）：呼叫逾時（上限 10 分鐘）",
            kind="timeout",
            diagnostics={"kind": "timeout", "exit_code": 3},
        )
        event = {"error": err, "operation": "send"}
        self.assertEqual(report.classify(event), "record")
        with tempfile.TemporaryDirectory() as tmp:
            outcome = report.process_event(Path(tmp), event, history_file=Path(tmp) / "history.json")
            self.assertEqual(outcome["action"], "record")
            self.assertEqual(report.list_drafts(Path(tmp)), [])


class TestSanitize(unittest.TestCase):
    def test_removes_paths_home_user_project_sha_email_thread_and_tokens(self):
        ctx = report.build_context(
            workspace=r"C:\Users\Alice Chen\dev\secret-ledger",
            home=r"C:\Users\Alice Chen",
            username="Alice Chen",
            git_remote="git@github.com:acme-finance/secret-ledger.git",
            thread_id="20261203-200756-工作-秘密帳本重構",
            thread_title="秘密帳本重構",
            allowed_hashes=["0123456789abcdef"],
        )
        raw = (
            "Failed in C:\\Users\\Alice Chen\\dev\\secret-ledger\\src\\core.py "
            "and /home/bob/private-app/main.py and /Users/charlie/Desktop/x.txt "
            "and D:/other_drive/secret/run.ps1 and \\\\corp-nas\\finance\\q4.xlsx; "
            "home=C:\\Users\\Alice Chen\\AppData\\Local\\tool "
            "user=Alice Chen project=secret-ledger remote=git@github.com:acme-finance/secret-ledger.git "
            "org=acme-finance email=alice.chen@acme-finance.example "
            "full_sha=f2d213c5ef24a04de5c55edad834352f447124b7 "
            "short_sha=2a6fc27 sha12=f2d213c5ef24 hexword=deadbeef "
            "thread=20261203-200756-工作-秘密帳本重構 title=秘密帳本重構 "
            "auth='Bearer secretBearerToken12345' api_key=sk-1234567890abcdefghij "
            "gh=ghp_1234567890abcdefghij123456 "
            "jwt=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig123456 "
            "public_build=0123456789abcdef date=20261203 word=defaced"
        )
        cleaned = report.sanitize(raw, ctx)

        forbidden = [
            "C:\\Users\\Alice Chen",
            "Alice Chen",
            "secret-ledger",
            "acme-finance",
            "/home/bob",
            "bob",
            "/Users/charlie",
            "D:/other_drive",
            "corp-nas",
            "alice.chen@acme-finance.example",
            "f2d213c5ef24a04de5c55edad834352f447124b7",
            "2a6fc27",
            "f2d213c5ef24",
            "deadbeef",
            "20261203-200756-工作-秘密帳本重構",
            "秘密帳本重構",
            "secretBearerToken12345",
            "sk-1234567890abcdefghij",
            "ghp_1234567890abcdefghij123456",
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
            "core.py",
        ]
        for secret in forbidden:
            with self.subTest(secret=secret):
                self.assertNotIn(secret, cleaned)

        # 公開 BUILD hash、日期與普通英文單字應保留
        self.assertIn("0123456789abcdef", cleaned)
        self.assertIn("20261203", cleaned)
        self.assertIn("defaced", cleaned)
        self.assertIn("<WORKSPACE>", cleaned)
        self.assertIn("<HOME>", cleaned)
        self.assertIn("<EMAIL>", cleaned)
        self.assertIn("<SHA>", cleaned)
        self.assertIn("[REDACTED]", cleaned)
        self.assertEqual(report.residual_findings(cleaned, ctx), [])

    def test_worktree_path_extracts_outer_repo_project_name(self):
        ctx = report.build_context(
            workspace=r"D:\repos\proprietary-engine\.agora\worktrees\2a6fc274c1ad4b24b3b7ee773ccbffaf",
        )
        raw = "Worktree failed inside proprietary-engine at D:\\repos\\proprietary-engine\\lib\\x.py"
        cleaned = report.sanitize(raw, ctx)
        self.assertNotIn("proprietary-engine", cleaned)
        self.assertNotIn("D:\\repos", cleaned)
        self.assertEqual(report.residual_findings(cleaned, ctx), [])

    def test_placeholder_safe_when_username_is_common_word(self):
        ctx = report.build_context(home="/home/user", username="user")
        cleaned = report.sanitize("User path /home/user/app failed for user", ctx)
        self.assertIn("<HOME>", cleaned)
        self.assertIn("<USER>", cleaned)
        self.assertNotIn("<<USER>>", cleaned)

    def test_generic_home_does_not_swallow_following_sentence_and_handles_file_uris_and_ssh_remotes(self):
        raw = (
            r"Home is C:\Users\Bob and the rest of the message remains intact; "
            r"spaced home C:\Users\Jane Doe\secret\doc.txt failed; "
            "uri=file:///Users/bob/private/a.py "
            "win_uri=file:///C:/Users/Jane%20Doe/proj/b.py "
            "ssh=git@gitlab.corp.local:team-x/stealth-core.git"
        )
        cleaned = report.sanitize(raw, {})
        self.assertIn("and the rest of the message remains intact", cleaned)
        for secret in ("Bob", "Jane Doe", "Jane%20Doe", "doc.txt", "private/a.py", "gitlab.corp.local", "stealth-core"):
            self.assertNotIn(secret, cleaned)
        self.assertEqual(report.residual_findings(cleaned, {}), [])


class TestResidualFindings(unittest.TestCase):
    def test_detects_each_sensitive_category(self):
        ctx = report.build_context(
            workspace="/home/alice/my-secret-repo",
            home="/home/alice",
            username="alice",
            project_name="my-secret-repo",
            git_remote="https://github.com/my-org/my-secret-repo.git",
        )
        samples = [
            ("windows_path", r"Error at C:\Work\foo\bar.py"),
            ("windows_path", r"UNC path \\fileserver\private\doc.txt"),
            ("windows_path", "URI file:///C:/Work/secret.py"),
            ("posix_path", "Error at /opt/company/service.py"),
            ("posix_path", "Error at /etc/shadow"),
            ("posix_path", "URI file:///Users/alice/secret.py"),
            ("git_remote", "Push failed for git@github.com:private-org/secret-repo.git"),
            ("home_dir", "Config at ~/secrets/config.json"),
            ("home_dir", "Home /home/alice left behind"),
            ("project_name", "Happened in my-secret-repo while merging"),
            ("email", "Contact dev.ops@private-corp.io for help"),
            ("sha", "Commit f2d213c5ef24a04de5c55edad834352f447124b7 failed"),
            ("sha", "Short commit 2a6fc27 failed"),
            ("token", "Leaked ghp_1234567890abcdefghij123456 in body"),
            ("token", "Header Authorization: Bearer abcdef1234567890"),
            ("token", "Setting api_key=supersecretvalue123"),
            ("thread_id", "See 20261203-200756-工作-內部專案"),
        ]
        for expected_kind, text in samples:
            with self.subTest(expected_kind=expected_kind, text=text):
                findings = report.residual_findings(text, ctx)
                kinds = {item["kind"] for item in findings}
                self.assertIn(expected_kind, kinds, f"Expected {expected_kind} in {findings}")

    def test_clean_public_draft_has_no_false_positives(self):
        ctx = report.build_context(
            workspace="/home/alice/agora",
            home="/home/alice",
            allowed_hashes=["1a2b3c4d5e6f7890"],
        )
        draft_md = report.render_draft_markdown({
            "code": report.CODE_CALL_UNKNOWN,
            "operation": "send",
            "agora_version": "0.2.33",
            "build": "0.2.33 (1a2b3c4d5e6f7890)",
            "os": "Windows 11 (AMD64)",
            "cli_versions": {"claude": "1.0.35", "codex": "0.1.0"},
            "summary": "CLI call failed in <WORKSPACE> with commit <SHA> and token [REDACTED].",
        })
        self.assertEqual(report.residual_findings(draft_md, ctx), [])


class TestPublicWhitelist(unittest.TestCase):
    def test_stderr_cwd_traceback_source_excluded_from_public_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "secret-client-app"
            ws.mkdir()
            hist = Path(tmp) / "history.json"
            event = {
                "type": "call_error",
                "kind": "unknown",
                "operation": "send",
                "summary": f"CLI call failed in {ws} on commit a1b2c3d4",
                "cli_versions": {"claude": "1.0.35", "codex": "0.2.0"},
                "stderr": "UNIQUE_STDERR_SECRET_MARKER_999 /home/bob/secret.py",
                "stdout": "UNIQUE_STDOUT_SECRET_MARKER_888",
                "cwd": str(ws),
                "traceback": "Traceback (most recent call last):\n  File 'secret_mod.py'",
                "source": "def proprietary_formula(): return 42",
                "path": str(ws / "src" / "vault.py"),
                "evidence": {"extra_secret": "EVIDENCE_ONLY_MARKER_777"},
            }

            fields = report.assemble_public_fields(event, report.build_context(ws))
            self.assertEqual(set(fields.keys()), set(report.PUBLIC_FIELDS))

            draft = report.create_draft(ws, event, history_file=hist)
            draft_text = Path(draft["draft_path"]).read_text(encoding="utf-8")

            # 公開稿包含白名單欄位
            self.assertIn("AGORA-CALL-UNKNOWN", draft_text)
            self.assertIn("send", draft_text)
            self.assertIn("1.0.35", draft_text)
            self.assertIn("0.2.0", draft_text)

            # 原始證據絕不出現在公開稿
            for leaked in (
                "UNIQUE_STDERR_SECRET_MARKER_999",
                "UNIQUE_STDOUT_SECRET_MARKER_888",
                "EVIDENCE_ONLY_MARKER_777",
                "proprietary_formula",
                "secret_mod.py",
                "vault.py",
                "secret-client-app",
                str(ws),
                "a1b2c3d4",
            ):
                self.assertNotIn(leaked, draft_text)

            # 殘留掃描為空
            self.assertEqual(report.residual_findings(draft_text, report.build_context(ws)), [])

            # 原始證據完整保留於本機 evidence.json
            evidence = json.loads(Path(draft["evidence_path"]).read_text(encoding="utf-8"))
            self.assertEqual(evidence["event"]["stderr"], event["stderr"])
            self.assertEqual(evidence["event"]["cwd"], str(ws))
            self.assertEqual(evidence["evidence"]["extra_secret"], "EVIDENCE_ONLY_MARKER_777")

    def test_public_build_info_reads_only_version_and_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "BUILD.json").write_text(
                json.dumps({
                    "version": "0.2.33",
                    "hash": "abcdef0123456789",
                    "local_path": r"C:\Users\secret\agora",
                }),
                encoding="utf-8",
            )
            display, build_hash = report.public_build_info(root)
            self.assertEqual(display, "0.2.33 (abcdef0123456789)")
            self.assertEqual(build_hash, "abcdef0123456789")
            self.assertNotIn("secret", display)


class TestFingerprintAndHistory(unittest.TestCase):
    def test_same_fingerprint_increments_count_different_version_creates_new_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "demo-project"
            ws.mkdir()
            hist = Path(tmp) / "report_history.json"

            ev1 = {
                "type": "merge_failed",
                "operation": "merge",
                "agora_version": "0.2.33",
                "summary": f"Merge failed in {ws} at commit a1b2c3d line 12",
            }
            ev2 = {
                "type": "merge_failed",
                "operation": "merge",
                "agora_version": "0.2.33",
                "summary": f"Merge failed in {ws} at commit 9f8e7d6 line 98",
            }
            ev_new_ver = {
                "type": "merge_failed",
                "operation": "merge",
                "agora_version": "0.2.34",
                "summary": f"Merge failed in {ws} at commit 9f8e7d6 line 98",
            }

            d1 = report.create_draft(ws, ev1, history_file=hist)
            self.assertTrue(d1["created"])
            self.assertFalse(d1["deduplicated"])
            self.assertEqual(d1["meta"]["count"], 1)

            d2 = report.create_draft(ws, ev2, history_file=hist)
            self.assertFalse(d2["created"])
            self.assertTrue(d2["deduplicated"])
            self.assertEqual(d2["id"], d1["id"])
            self.assertEqual(d2["count"], 2)

            # 同一版本只保留 1 份草稿，meta 與 history 均累計為 2
            self.assertEqual(len(report.list_drafts(ws)), 1)
            reloaded = report.load_draft(ws, d1["id"])
            self.assertEqual(reloaded["meta"]["count"], 2)
            history = report.load_history(hist)
            self.assertEqual(history["entries"][d1["meta"]["fingerprint"]]["count"], 2)

            # 不同版本重新起草
            d3 = report.create_draft(ws, ev_new_ver, history_file=hist)
            self.assertTrue(d3["created"])
            self.assertNotEqual(d3["id"], d1["id"])
            self.assertNotEqual(d3["meta"]["fingerprint"], d1["meta"]["fingerprint"])
            self.assertEqual(len(report.list_drafts(ws)), 2)

            # 原子寫入不殘留 .tmp 檔
            leftover_tmps = list(Path(tmp).glob("*.tmp"))
            self.assertEqual(leftover_tmps, [])

    def test_history_env_override_and_process_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "env-test-proj"
            ws.mkdir()
            hist = Path(tmp) / "custom_history.json"
            with patch.dict(os.environ, {report.HISTORY_ENV: str(hist)}):
                self.assertEqual(report.history_path(), hist)

                rec = report.process_event(ws, {"type": "call_error", "kind": "quota", "operation": "send"})
                self.assertEqual(rec["action"], "record")
                self.assertEqual(rec["count"], 1)
                self.assertEqual(report.list_drafts(ws), [])

                rec2 = report.process_event(ws, {"type": "call_error", "kind": "quota", "operation": "send"})
                self.assertEqual(rec2["count"], 2)

                drafted = report.process_event(ws, {"type": "check_framework_crash", "operation": "check"})
                self.assertEqual(drafted["action"], "draft")
                self.assertTrue(drafted["draft"]["created"])
                self.assertEqual(len(report.list_drafts(ws)), 1)
                self.assertTrue(hist.is_file())


class TestDraftLifecycle(unittest.TestCase):
    def test_list_load_dismiss_and_traversal_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "life-proj"
            ws.mkdir()
            hist = Path(tmp) / "history.json"

            d1 = report.create_draft(
                ws,
                {"type": "worktree_failed", "operation": "worktree", "summary": "Failed to add worktree"},
                history_file=hist,
            )
            d2 = report.create_draft(
                ws,
                {"type": "cli_protocol", "operation": "send", "summary": "Unexpected stream frame"},
                history_file=hist,
            )

            all_drafts = report.list_drafts(ws)
            self.assertEqual({d["id"] for d in all_drafts}, {d1["id"], d2["id"]})

            dismissed = report.dismiss(ws, d1["id"], history_file=hist)
            self.assertEqual(dismissed["meta"]["status"], "dismissed")
            self.assertEqual([d["id"] for d in report.list_drafts(ws, status="draft")], [d2["id"]])
            self.assertEqual([d["id"] for d in report.list_drafts(ws, status="dismissed")], [d1["id"]])

            history = report.load_history(hist)
            self.assertEqual(history["entries"][d1["meta"]["fingerprint"]]["status"], "dismissed")

            with self.assertRaises(ValueError):
                report.load_draft(ws, "../escape")
            with self.assertRaises(ValueError):
                report.load_draft(ws, "a/b")

    def test_reads_worktree_gitdir_commondir_remotes_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common_git = root / "main-repo" / ".git"
            wt_gitdir = common_git / "worktrees" / "wt1"
            wt_gitdir.mkdir(parents=True)
            (common_git / "config").write_text(
                '[remote "origin"]\n\turl = git@git.internal.corp:quant/alpha-trader.git\n',
                encoding="utf-8",
            )
            (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
            wt_dir = root / "wt-checkout"
            wt_dir.mkdir()
            (wt_dir / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")

            ctx = report.build_context(wt_dir)
            cleaned = report.sanitize("Failed on alpha-trader via git.internal.corp", ctx)
            self.assertNotIn("alpha-trader", cleaned)
            self.assertNotIn("git.internal.corp", cleaned)
            self.assertEqual(report.residual_findings(cleaned, ctx), [])

    def test_reads_local_git_config_remotes_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "local-git-proj"
            (ws / ".git").mkdir(parents=True)
            (ws / ".git" / "config").write_text(
                '[remote "origin"]\n\turl = https://github.com/private-corp/secret-kernel.git\n',
                encoding="utf-8",
            )
            ctx = report.build_context(ws)
            cleaned = report.sanitize(
                "Error pushing to https://github.com/private-corp/secret-kernel.git (private-corp/secret-kernel)",
                ctx,
            )
            self.assertNotIn("private-corp", cleaned)
            self.assertNotIn("secret-kernel", cleaned)
            self.assertEqual(report.residual_findings(cleaned, ctx), [])


class TestSubmitAndFindExisting(unittest.TestCase):
    def test_target_repo_constant(self):
        self.assertEqual(report.TARGET_REPO, "richardjheng/agora")

    def test_find_existing_uses_public_error_code_only(self):
        seen_cmds = []

        def fake_runner(cmd):
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps([
                    {
                        "number": 23,
                        "title": "[AGORA-CALL-UNKNOWN] send 問題回報",
                        "url": "https://github.com/richardjheng/agora/issues/23",
                        "state": "OPEN",
                    }
                ]),
                stderr="",
            )

        found = report.find_existing("AGORA-CALL-UNKNOWN", runner=fake_runner)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["number"], 23)
        self.assertEqual(seen_cmds[0][:3], ["gh", "issue", "list"])
        self.assertIn("--repo", seen_cmds[0])
        self.assertIn("richardjheng/agora", seen_cmds[0])
        self.assertIn("--search", seen_cmds[0])
        self.assertIn("AGORA-CALL-UNKNOWN", seen_cmds[0])

        # 拒絕非公開錯誤碼的任意文字查重，避免私有資訊外洩到搜尋參數
        with self.assertRaises(ValueError):
            report.find_existing("secret-project-name", runner=fake_runner)

    def test_find_existing_returns_empty_when_gh_missing_or_logged_out(self):
        def missing_gh(_cmd):
            raise FileNotFoundError("gh not found")

        def logged_out(cmd):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="You are not logged into any GitHub hosts. Run: gh auth login")

        self.assertEqual(report.find_existing("AGORA-CALL-UNKNOWN", runner=missing_gh), [])
        self.assertEqual(report.find_existing("AGORA-CALL-UNKNOWN", runner=logged_out), [])

    def test_submit_new_issue_updates_meta_and_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "submit-new-proj"
            ws.mkdir()
            hist = Path(tmp) / "history.json"
            draft = report.create_draft(
                ws,
                {
                    "type": "call_error",
                    "kind": "unknown",
                    "operation": "send",
                    "summary": "CLI exited without JSON output",
                    "cli_versions": {"claude": "1.0.35"},
                },
                history_file=hist,
            )

            called = []

            def fake_runner(cmd):
                called.append(list(cmd))
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="https://github.com/richardjheng/agora/issues/42\n", stderr=""
                )

            res = report.submit(draft, "new", runner=fake_runner, history_file=hist)
            self.assertTrue(res["submitted"])
            self.assertEqual(res["method"], "gh_create")
            self.assertEqual(res["url"], "https://github.com/richardjheng/agora/issues/42")
            self.assertEqual(res["issue_number"], 42)
            self.assertEqual(res["status"], "sent")
            self.assertEqual(called[0][:3], ["gh", "issue", "create"])
            self.assertIn("richardjheng/agora", called[0])

            reloaded = report.load_draft(ws, draft["id"])
            self.assertEqual(reloaded["meta"]["status"], "sent")
            self.assertEqual(reloaded["meta"]["issue_url"], "https://github.com/richardjheng/agora/issues/42")

            history = report.load_history(hist)
            entry = history["entries"][draft["meta"]["fingerprint"]]
            self.assertEqual(entry["status"], "sent")
            self.assertEqual(entry["issue_url"], "https://github.com/richardjheng/agora/issues/42")

    def test_submit_comment_on_existing_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "submit-comment-proj"
            ws.mkdir()
            hist = Path(tmp) / "history.json"
            draft = report.create_draft(
                ws,
                {"type": "finalize_failed", "operation": "finalize", "summary": "Finalize failed unexpectedly"},
                history_file=hist,
            )

            called = []

            def fake_runner(cmd):
                called.append(list(cmd))
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="https://github.com/richardjheng/agora/issues/23#issuecomment-999\n", stderr=""
                )

            res = report.submit(draft, {"kind": "comment", "issue": 23}, runner=fake_runner, history_file=hist)
            self.assertTrue(res["submitted"])
            self.assertEqual(res["method"], "gh_comment")
            self.assertEqual(res["url"], "https://github.com/richardjheng/agora/issues/23#issuecomment-999")
            self.assertEqual(res["issue_number"], 23)
            self.assertEqual(called[0][:4], ["gh", "issue", "comment", "23"])

            reloaded = report.load_draft(ws, draft["id"])
            self.assertEqual(reloaded["meta"]["status"], "sent")
            self.assertEqual(reloaded["meta"]["issue_url"], "https://github.com/richardjheng/agora/issues/23#issuecomment-999")

    def test_submit_rejects_draft_with_residual_sensitive_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "my-private-app"
            ws.mkdir()
            hist = Path(tmp) / "history.json"
            draft = report.create_draft(
                ws,
                {"type": "internal_exception", "operation": "assign", "summary": "Internal exception"},
                history_file=hist,
            )

            # 模擬使用者編輯草稿時不小心貼進敏感資訊（路徑、專案名、email）
            draft_file = Path(draft["draft_path"])
            original = draft_file.read_text(encoding="utf-8")
            draft_file.write_text(
                original + "\n補充：發生在 C:\\Users\\alice\\my-private-app，請聯絡 alice@corp.example\n",
                encoding="utf-8",
            )

            called = []

            def should_not_run(cmd):
                called.append(cmd)
                raise AssertionError("gh runner must not be called when residual findings exist")

            with self.assertRaises(report.ResidualSensitiveDataError) as ctx_err:
                report.submit(draft, "new", runner=should_not_run, history_file=hist)

            kinds = {f["kind"] for f in ctx_err.exception.findings}
            self.assertTrue({"windows_path", "project_name", "email"}.issubset(kinds))
            self.assertEqual(called, [])
            # 草稿維持 draft 狀態
            self.assertEqual(report.load_draft(ws, draft["id"])["meta"]["status"], "draft")

    def test_submit_fallback_url_when_gh_missing_or_not_logged_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "fallback-proj"
            ws.mkdir()
            hist = Path(tmp) / "history.json"
            draft = report.create_draft(
                ws,
                {
                    "type": "call_error",
                    "kind": "unknown",
                    "operation": "send",
                    "summary": f"Failed inside {ws} for dev@secret.example",
                    "cli_versions": {"agy": "0.4.1"},
                },
                history_file=hist,
            )

            def missing_gh(_cmd):
                raise FileNotFoundError("gh")

            def unauth_gh(cmd):
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="To get started with GitHub CLI, please run: gh auth login"
                )

            for reason, runner in (("gh_not_found", missing_gh), ("gh_not_authenticated", unauth_gh)):
                with self.subTest(reason=reason):
                    res = report.submit(draft, "new", runner=runner, history_file=hist)
                    self.assertFalse(res["submitted"])
                    self.assertEqual(res["method"], "url_fallback")
                    self.assertEqual(res["reason"], reason)
                    self.assertEqual(res["status"], "draft")
                    self.assertTrue(res["url"].startswith("https://github.com/richardjheng/agora/issues/new?"))

                    parsed = urllib.parse.urlparse(res["url"])
                    qs = urllib.parse.parse_qs(parsed.query)
                    self.assertIn("AGORA-CALL-UNKNOWN", qs["title"][0])
                    self.assertIn("AGORA-CALL-UNKNOWN", qs["body"][0])
                    self.assertNotIn("fallback-proj", res["url"])
                    self.assertNotIn("dev@secret.example", res["url"])
                    self.assertEqual(report.residual_findings(qs["body"][0], report.build_context(ws)), [])

                    # 草稿仍保留為 draft
                    reloaded = report.load_draft(ws, draft["id"])
                    self.assertEqual(reloaded["meta"]["status"], "draft")
                    self.assertIsNone(reloaded["meta"]["issue_url"])

    def test_submit_by_draft_path_sends_user_edits_and_blocks_residual_even_without_gh(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "edit-proj"
            ws.mkdir()
            hist = Path(tmp) / "history.json"
            draft = report.create_draft(
                ws,
                {"type": "cli_protocol", "operation": "reply", "summary": "Protocol frame error"},
                history_file=hist,
            )

            # 使用者做安全編輯，submit(Path) 應重讀最新內容送出
            draft_file = Path(draft["draft_path"])
            draft_file.write_text(
                draft_file.read_text(encoding="utf-8") + "\n補充重現步驟：連續執行兩次 reply。\n",
                encoding="utf-8",
            )
            captured = []

            def fake_runner(cmd):
                captured.append(list(cmd))
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="https://github.com/richardjheng/agora/issues/77\n", stderr=""
                )

            res = report.submit(Path(draft["dir"]), "new", runner=fake_runner, history_file=hist)
            self.assertTrue(res["submitted"])
            self.assertIn("連續執行兩次 reply", " ".join(captured[0]))

            # 若編輯後含殘留敏感資料，即使沒有 gh 也必須拒絕，不回傳預填網址
            draft_file.write_text(
                draft_file.read_text(encoding="utf-8") + "\n不小心貼入 /etc/passwd\n",
                encoding="utf-8",
            )

            def missing_gh(_cmd):
                raise FileNotFoundError("gh")

            with self.assertRaises(report.ResidualSensitiveDataError):
                report.submit(Path(draft["dir"]), "new", runner=missing_gh, history_file=hist)

    def test_submit_raises_on_non_auth_gh_failure_and_preserves_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "err-proj"
            ws.mkdir()
            hist = Path(tmp) / "history.json"
            draft = report.create_draft(
                ws,
                {"type": "merge_failed", "operation": "merge", "summary": "Merge error"},
                history_file=hist,
            )

            def failing_gh(cmd):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 500 Internal Server Error")

            with self.assertRaises(report.ReportSubmitError):
                report.submit(draft, "new", runner=failing_gh, history_file=hist)
            self.assertEqual(report.load_draft(ws, draft["id"])["meta"]["status"], "draft")


class TestReportRepoAndAppIdentity(unittest.TestCase):
    def test_config_validation_for_github_identity_and_report_repo(self):
        from agoralib import config

        self.assertEqual(config.github_identity_setting(None), "user")
        self.assertEqual(config.github_identity_setting("user"), "user")
        self.assertEqual(config.github_identity_setting("app"), "app")
        for bad in ("", "bot", "gh", 123, True):
            with self.subTest(bad_identity=bad):
                with self.assertRaises(ValueError):
                    config.github_identity_setting(bad)

        self.assertEqual(config.report_repo_setting(None), "richardjheng/agora")
        self.assertEqual(config.report_repo_setting("my-org/agora-fork"), "my-org/agora-fork")
        for bad in ("", "noslash", "a/b/c", "/repo", "owner/", "./repo", "owner/..", "owner/bad repo", 123):
            with self.subTest(bad_repo=bad):
                with self.assertRaises(ValueError):
                    config.report_repo_setting(bad)

    def test_self_public_names_derives_from_report_repo(self):
        names = report.self_public_names("custom-org/custom-agora")
        self.assertIn("custom-org/custom-agora", names)
        self.assertIn("custom-agora", names)
        self.assertIn("agora", names)
        self.assertIn("agora-cli", names)
        self.assertNotIn("custom-org", names)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "custom-agora"
            ws.mkdir()
            ctx = report.build_context(ws, report_repo="custom-org/custom-agora")
            cleaned = report.sanitize("Issue in custom-org/custom-agora and agora-cli", ctx)
            self.assertIn("custom-org/custom-agora", cleaned)
            self.assertIn("agora-cli", cleaned)

    def test_find_existing_and_submit_use_configured_repo_in_user_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "repo-proj"
            ws.mkdir()
            hist = Path(tmp) / "history.json"
            draft = report.create_draft(
                ws,
                {"type": "call_error", "kind": "unknown", "operation": "send", "summary": "Unknown CLI error"},
                history_file=hist,
            )

            seen_cmds = []

            def fake_runner(cmd):
                seen_cmds.append(list(cmd))
                if cmd[:3] == ["gh", "issue", "list"]:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps([{"number": 9, "title": "t", "url": "https://github.com/acme/my-agora/issues/9", "state": "OPEN"}]),
                        stderr="",
                    )
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="https://github.com/acme/my-agora/issues/10\n", stderr=""
                )

            existing = report.find_existing("AGORA-CALL-UNKNOWN", repo="acme/my-agora", runner=fake_runner)
            self.assertEqual(len(existing), 1)
            self.assertEqual(seen_cmds[0][seen_cmds[0].index("--repo") + 1], "acme/my-agora")

            res = report.submit(draft, "new", repo="acme/my-agora", runner=fake_runner, history_file=hist)
            self.assertTrue(res["submitted"])
            self.assertEqual(seen_cmds[1][seen_cmds[1].index("--repo") + 1], "acme/my-agora")
            self.assertEqual(res["url"], "https://github.com/acme/my-agora/issues/10")

    def test_app_mode_find_existing_and_submit_use_installation_token_without_gh(self):
        from agoralib import ghapp

        class FakeResp:
            def __init__(self, payload: dict):
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        requests = []

        def fake_opener(req, timeout=30):
            requests.append((req.get_method(), req.full_url, req.headers.get("Authorization"), req.data))
            if "/search/issues" in req.full_url:
                return FakeResp({
                    "items": [{"number": 12, "title": "[AGORA-CALL-UNKNOWN]", "html_url": "https://github.com/acme/my-agora/issues/12", "state": "open"}]
                })
            if req.full_url.endswith("/repos/acme/my-agora/issues"):
                return FakeResp({"number": 55, "html_url": "https://github.com/acme/my-agora/issues/55"})
            if req.full_url.endswith("/repos/acme/my-agora/issues/55/comments"):
                return FakeResp({"html_url": "https://github.com/acme/my-agora/issues/55#issuecomment-777"})
            raise AssertionError(f"unexpected URL: {req.full_url}")

        def forbidden_runner(_cmd):
            raise AssertionError("gh runner must not be called in app mode")

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "app-proj"
            ws.mkdir()
            hist = Path(tmp) / "history.json"
            draft = report.create_draft(
                ws,
                {"type": "call_error", "kind": "unknown", "operation": "send", "summary": "Unknown CLI error"},
                history_file=hist,
            )

            with patch.object(ghapp, "installation_token", return_value="ghs_test_token_123") as mock_tok:
                found = report.find_existing(
                    "AGORA-CALL-UNKNOWN",
                    repo="acme/my-agora",
                    identity="app",
                    workspace=ws,
                    runner=forbidden_runner,
                    opener=fake_opener,
                )
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["number"], 12)
                mock_tok.assert_called_with(
                    "acme",
                    "my-agora",
                    {"metadata": "read", "issues": "write"},
                    config_file=None,
                    workspace=ws,
                    opener=fake_opener,
                )

                res = report.submit(
                    draft,
                    "new",
                    repo="acme/my-agora",
                    identity="app",
                    workspace=ws,
                    runner=forbidden_runner,
                    opener=fake_opener,
                    history_file=hist,
                )
                self.assertTrue(res["submitted"])
                self.assertEqual(res["method"], "gh_app_create")
                self.assertEqual(res["issue_number"], 55)
                self.assertEqual(res["url"], "https://github.com/acme/my-agora/issues/55")

                res_comment = report.submit(
                    draft,
                    55,
                    repo="acme/my-agora",
                    identity="app",
                    workspace=ws,
                    runner=forbidden_runner,
                    opener=fake_opener,
                    history_file=hist,
                )
                self.assertTrue(res_comment["submitted"])
                self.assertEqual(res_comment["method"], "gh_app_comment")
                self.assertEqual(res_comment["url"], "https://github.com/acme/my-agora/issues/55#issuecomment-777")

            self.assertEqual(len(requests), 3)
            for _, _, auth, _ in requests:
                self.assertEqual(auth, "Bearer ghs_test_token_123")

    def test_app_mode_failure_preserves_draft_and_never_falls_back_to_gh(self):
        from agoralib import ghapp

        def forbidden_runner(_cmd):
            raise AssertionError("gh runner must not be called on app failure")

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "app-fail-proj"
            ws.mkdir()
            hist = Path(tmp) / "history.json"
            draft = report.create_draft(
                ws,
                {"type": "finalize_failed", "operation": "finalize", "summary": "Finalize failed"},
                history_file=hist,
            )

            with patch.object(ghapp, "installation_token", side_effect=ghapp.GhAppError("App 未安裝於此 repo")):
                with self.assertRaises(report.ReportSubmitError) as caught:
                    report.find_existing(
                        "AGORA-FINALIZE-FAILED",
                        repo="acme/other-repo",
                        identity="app",
                        workspace=ws,
                        runner=forbidden_runner,
                    )
                self.assertIn("未退回個人 gh 憑證", str(caught.exception))

                with self.assertRaises(report.ReportSubmitError) as caught_sub:
                    report.submit(
                        draft,
                        "new",
                        repo="acme/other-repo",
                        identity="app",
                        workspace=ws,
                        runner=forbidden_runner,
                        history_file=hist,
                    )
                self.assertIn("未退回個人 gh 憑證", str(caught_sub.exception))

            reloaded = report.load_draft(ws, draft["id"])
            self.assertEqual(reloaded["meta"]["status"], "draft")
            self.assertIsNone(reloaded["meta"]["issue_url"])

    def test_cli_cmd_report_submit_passes_configured_repo_and_identity(self):
        import argparse
        import io
        from agoralib import cli, config

        isolate_human_environment(self)
        with tempfile.TemporaryDirectory() as tmp:
            ws_root = Path(tmp) / "cli-report-ws"
            ws_root.mkdir()
            config.save(ws_root, {"github_identity": "app", "report_repo": "acme/my-agora"})
            draft = report.create_draft(
                ws_root,
                {"type": "internal_exception", "operation": "assign", "summary": "Internal bug"},
                history_file=Path(tmp) / "history.json",
            )
            args = argparse.Namespace(report_action="submit", id=draft["id"], comment=None, yes=True)
            with patch("agoralib.report.find_existing", return_value=[]) as mock_find, \
                    patch("agoralib.report.submit", return_value={"submitted": True, "url": "https://github.com/acme/my-agora/issues/1"}) as mock_sub, \
                    patch("sys.stdout", new_callable=io.StringIO) as out:
                cli.cmd_report(cli.Workspace(ws_root), args)

            self.assertIn("acme/my-agora", out.getvalue())
            mock_find.assert_called_once()
            self.assertEqual(mock_find.call_args.kwargs["repo"], "acme/my-agora")
            self.assertEqual(mock_find.call_args.kwargs["identity"], "app")
            mock_sub.assert_called_once()
            self.assertEqual(mock_sub.call_args.kwargs["repo"], "acme/my-agora")
            self.assertEqual(mock_sub.call_args.kwargs["identity"], "app")


if __name__ == "__main__":
    unittest.main()
