"""Offline tests for agoralib/approval.py and `agora approval` CLI commands (A5 Phase 1).

All tests run strictly offline using fake credentials, mocked GitHub API responses,
and an isolated temporary directory without touching user home configs, real repos,
or verification slots.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agoralib import approval, bridge, cli, config, ghapp, handoff, jobs, merge, parties, sandbox, worktree  # noqa: E402

try:
    from ._tempdir import ResilientTemporaryDirectory
except ImportError:
    from _tempdir import ResilientTemporaryDirectory


class _FakeResponse:
    def __init__(self, payload, status: int = 200, headers: dict | None = None):
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.status = status
        self.headers = dict(headers or {})

    def read(self) -> bytes:
        return self._raw

    def getcode(self) -> int:
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _http_error(url: str, code: int, body: str = "{}") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs={},
        fp=io.BytesIO(body.encode("utf-8")),
    )


def _valid_reply_body(record: dict) -> str:
    dispatch_label = record.get("dispatch_id") or "none"
    return "\n".join([
        approval.APPROVAL_REPLY_HEADER,
        f"request_id: {record['request_id']}",
        f"fingerprint: {record['fingerprint']}",
        f"repo_id: {record['repo_id']}",
        f"issue: {record['issue']}",
        f"action: {record['action']}",
        f"dispatch_id: {dispatch_label}",
        f"source_commit: {record['source_commit']}",
        f"source_tree: {record['source_tree']}",
        f"target_ref: {record['target_ref']}",
        f"target_sha: {record['target_sha']}",
        f"expires_at: {record['expires_at']}",
    ])


class ApprovalTestBase(unittest.TestCase):
    REPO = "example/private-approval"
    REPO_ID = 246810
    ISSUE = 77
    APPROVER_ID = 135790
    OTHER_USER_ID = 999888
    TGT_REF = "refs/heads/main"
    RULES_DIGEST = "d" * 64

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._template_tmp = ResilientTemporaryDirectory(prefix="agora-a5-git-tpl-")
        cls.addClassCleanup(cls._template_tmp.cleanup)
        cls._template_repo = Path(cls._template_tmp.name).resolve() / "repo"
        cls._template_repo.mkdir()
        git_bin = shutil.which("git")
        if not git_bin:
            raise unittest.SkipTest("Git required for approval tests")

        def _git(*args: str) -> str:
            return subprocess.run(
                [git_bin, *args],
                cwd=cls._template_repo,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
            ).stdout.strip()

        _git("init", "-b", "main", "--template=")
        _git("config", "user.name", "Test")
        _git("config", "user.email", "test@example.invalid")
        (cls._template_repo / "README.md").write_text("init\n", encoding="utf-8")
        _git("add", "README.md")
        _git("commit", "-m", "init main")
        cls._TPL_TGT_SHA = _git("rev-parse", "HEAD")

        _git("checkout", "-b", "feature/test")
        (cls._template_repo / "feature.txt").write_text("feature change\n", encoding="utf-8")
        _git("add", "feature.txt")
        _git("commit", "-m", "feature commit")
        cls._TPL_SRC_COMMIT = _git("rev-parse", "HEAD")
        cls._TPL_SRC_TREE = _git("rev-parse", "HEAD^{tree}")
        _git("checkout", "main")

    def _run_git(self, repo_dir: Path, *args: str) -> str:
        git_bin = shutil.which("git")
        if not git_bin:
            self.skipTest("Git required for approval tests")
        return subprocess.run(
            [git_bin, *args],
            cwd=repo_dir,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout.strip()

    def _init_git_workspace(self, ws_dir: Path) -> tuple[str, str, str]:
        shutil.copytree(self._template_repo, ws_dir, dirs_exist_ok=True)
        return self._TPL_SRC_COMMIT, self._TPL_SRC_TREE, self._TPL_TGT_SHA

    def _setup_dispatch(
        self,
        *,
        thread_id: str = "20261221-100000-sample",
        dispatch_id: str = "disp12345678",
        commit_sha: str | None = None,
        checked_tree: str | None = None,
        commit_status: str = "committed",
        branch: str | None = None,
        allowed_paths: list[str] | None = None,
        check_result: dict | None = None,
        create_git_branch: bool = True,
    ) -> dict:
        commit_sha = commit_sha or self.SRC_COMMIT
        checked_tree = checked_tree or self.SRC_TREE
        branch = branch or f"codex/sample-{dispatch_id[:7]}"
        if create_git_branch:
            self._run_git(self.workspace, "branch", "-f", branch, commit_sha)

        thread_dir = self.workspace / ".agora" / "threads" / thread_id
        disp_dir = thread_dir / "dispatches" / dispatch_id
        disp_dir.mkdir(parents=True, exist_ok=True)
        wt_dir = self.workspace / ".agora" / "worktrees" / dispatch_id
        msg_path = disp_dir / "commit-message.md"
        msg_path.write_text("Sample commit\n\n## 為什麼\nwhy\n\n## 證據\nran 12\n\n## 邊界\nbounds\n\nAgora-Doc: behavior\n", encoding="utf-8")
        manifest_path = disp_dir / "manifest.json"
        meta = {
            "dispatch_id": dispatch_id,
            "source_branch": "main",
            "base_sha": self.TGT_SHA,
            "branch": branch,
            "branch_naming_version": worktree.BRANCH_NAMING_VERSION,
            "initial_worker": "codex",
            "worktree": str(wt_dir),
            "control_root": str(self.workspace),
            "thread": str(thread_dir),
            "allowed_paths": allowed_paths if allowed_paths is not None else ["feature.txt"],
            "manifest": str(manifest_path),
            "commit_message": str(msg_path),
            "commit_doc": config.commit_doc_settings(None),
            "commit_policy": "auto_on_check",
            "commands": {"check": ["python", "-m", "unittest", "discover", "-s", "tests"]},
            "check_result": check_result if check_result is not None else {
                "exit_code": 0,
                "status": "passed",
                "output_tail": "Ran 12 tests in 0.1s\nOK",
            },
            "checked_tree": checked_tree,
            "commit_sha": commit_sha,
            "commit_status": commit_status,
        }
        manifest_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        relay = {
            "dispatch_id": dispatch_id,
            "source_branch": "main",
            "base_sha": self.TGT_SHA,
            "branch": branch,
            "branch_naming_version": worktree.BRANCH_NAMING_VERSION,
            "initial_worker": "codex",
            "worktree": str(wt_dir),
            "control_root": str(self.workspace),
            "manifest": str(manifest_path),
            "commit_message": str(msg_path),
            "allowed_paths": list(meta["allowed_paths"]),
            "commit_sha": commit_sha,
            "commit_status": commit_status,
            "status": "done",
        }
        (disp_dir / "relay.json").write_text(json.dumps(relay, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        state = {
            "topic": "sample",
            "parties": {"codex": {"session_id": None, "seen": 0}},
            "messages": [],
            "relay": relay,
        }
        (thread_dir / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return meta

    def setUp(self):
        ghapp.clear_cache()
        self.addCleanup(ghapp.clear_cache)

        self._tmp = ResilientTemporaryDirectory(prefix="agora-a5-test-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / "home"
        self.workspace = self.base / "workspace"
        (self.home / ".agora" / "github-app").mkdir(parents=True)
        (self.workspace / ".agora").mkdir(parents=True)

        self.SRC_COMMIT, self.SRC_TREE, self.TGT_SHA = self._init_git_workspace(self.workspace)

        self.key_path = self.home / ".agora" / "github-app" / "approval.pem"
        self.key_path.write_text("DUMMY-TEST-KEY-NEVER-READ", encoding="utf-8")
        self.app_cfg_path = self.home / ".agora" / "approval-app.json"
        self.app_cfg_path.write_text(
            json.dumps({
                "app_id": 778899,
                "slug": "agora-approval-ro",
                "private_key_path": str(self.key_path),
            }),
            encoding="utf-8",
        )
        self.settings_path = self.home / ".agora" / "approval.json"
        self.settings_path.write_text(
            json.dumps({
                "workspaces": {
                    str(self.workspace): {
                        "repo": self.REPO,
                        "repo_id": self.REPO_ID,
                        "issue": self.ISSUE,
                        "approver_id": self.APPROVER_ID,
                        "approver_login": "fake-approver",
                    }
                }
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.ledger_path = self.home / ".agora" / "approval-ledger.json"

        config.save(self.workspace, {"parties": {p: {"enabled": True} for p in parties.AI_PARTIES}})

        self._patch(Path, "home", return_value=self.home)
        clean_env = os.environ.copy()
        for key in (
            approval.SETTINGS_ENV,
            approval.LEDGER_ENV,
            ghapp.APPROVAL_CONFIG_ENV,
            ghapp.CONFIG_ENV,
            bridge.REMOTE_PARTIES_ENV,
            parties.NESTED_ENV,
            parties.LOCKED_ENV,
            worktree.CONTROL_ENV,
            worktree.DISPATCH_ENV,
            worktree.MANIFEST_ENV,
            worktree.WORK_ENV,
            worktree.INTEGRATION_CHECK_ENV,
            jobs.JOB_ENV,
            sandbox.NETWORK_DISABLED_ENV,
            "AGORA_WORKSPACE",
        ):
            clean_env.pop(key, None)
        self._patch(os, "environ", clean_env)
        self._patch(sandbox, "require_network", return_value=None)

        self.fake_openssl = str((self.base / "bin" / "openssl").resolve())
        self.base_now = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
        self.expires_at = (self.base_now + timedelta(hours=2)).isoformat().replace("+00:00", "Z")

    def _patch(self, obj, name, *args, **kwargs):
        patcher = patch.object(obj, name, *args, **kwargs)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def _register_sample(self, **overrides) -> dict:
        kwargs = dict(
            workspace=self.workspace,
            action="merge",
            source_commit=self.SRC_COMMIT,
            source_tree=self.SRC_TREE,
            target_ref=self.TGT_REF,
            target_sha=self.TGT_SHA,
            expires_at=self.expires_at,
            rules_digest=self.RULES_DIGEST,
            verification_evidence={"check_status": "passed", "exit_code": 0, "ran": 12},
            dispatch_id=None,
            thread_id=None,
            now=self.base_now,
        )
        kwargs.update(overrides)
        return approval.register_request(**kwargs)

    def _mock_openssl(self):
        real_run = subprocess.run

        def fake_run(cmd, **kwargs):
            if cmd and str(cmd[0]) == self.fake_openssl:
                return subprocess.CompletedProcess(cmd, 0, stdout=b"fake-sig-bytes", stderr=b"")
            return real_run(cmd, **kwargs)

        return (
            patch.object(ghapp, "find_openssl", return_value=self.fake_openssl),
            patch.object(ghapp.subprocess, "run", side_effect=fake_run),
        )

    def _make_github_opener(
        self,
        *,
        record: dict,
        repo_override: dict | None = None,
        issue_override: dict | None = None,
        token_override: dict | None = None,
        comments_pages: list | None = None,
        readback_map: dict | None = None,
        requests_log: list | None = None,
    ):
        token_val = "ghs_FakeApprovalReadOnlyToken_1234567890"
        repo_payload = {
            "id": self.REPO_ID,
            "full_name": self.REPO,
            "private": True,
            "visibility": "private",
        }
        if repo_override:
            repo_payload.update(repo_override)

        issue_payload = {
            "id": 90001,
            "number": self.ISSUE,
            "url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
        }
        if issue_override:
            issue_payload.update(issue_override)

        token_payload = {
            "token": token_val,
            "expires_at": (self.base_now + timedelta(hours=6)).isoformat().replace("+00:00", "Z"),
            "repository_selection": "selected",
            "permissions": {"issues": "read", "metadata": "read"},
            "repositories": [{"id": self.REPO_ID, "private": True}],
        }
        if token_override:
            token_payload.update(token_override)

        if comments_pages is None:
            created_iso = (self.base_now + timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
            comments_pages = [
                [
                    {
                        "id": 5001,
                        "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                        "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                        "html_url": f"https://github.com/{self.REPO}/issues/{self.ISSUE}#issuecomment-5001",
                        "created_at": created_iso,
                        "updated_at": created_iso,
                        "body": _valid_reply_body(record),
                    }
                ]
            ]

        def opener(req, timeout=None):
            method = req.get_method()
            url = req.full_url
            if requests_log is not None:
                requests_log.append((method, url, req.data))

            if method == "GET" and url == f"https://api.github.com/repos/{self.REPO}/installation":
                return _FakeResponse({"id": 31337})
            if method == "POST" and url == "https://api.github.com/app/installations/31337/access_tokens":
                return _FakeResponse(token_payload)
            if method == "GET" and url == f"https://api.github.com/repos/{self.REPO}":
                return _FakeResponse(repo_payload)
            if method == "GET" and url == f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}":
                return _FakeResponse(issue_payload)
            if method == "GET" and url.startswith(f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}/comments"):
                query_params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                page_vals = query_params.get("page")
                page_idx = int(page_vals[0]) - 1 if page_vals else 0
                page = comments_pages[page_idx]
                headers = {}
                if page_idx + 1 < len(comments_pages):
                    next_url = f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}/comments?per_page=100&page={page_idx + 2}"
                    headers["Link"] = f'<{next_url}>; rel="next"'
                return _FakeResponse(page, headers=headers)
            if method == "GET" and f"/repos/{self.REPO}/issues/comments/" in url:
                cid = int(url.rsplit("/", 1)[-1])
                if readback_map is not None:
                    val = readback_map.get(cid)
                    if isinstance(val, BaseException):
                        raise val
                    if val is None:
                        raise _http_error(url, 404, '{"message":"Not Found"}')
                    return _FakeResponse(val)
                for page in comments_pages:
                    for item in page:
                        if item.get("id") == cid:
                            return _FakeResponse(item)
                raise _http_error(url, 404, '{"message":"Not Found"}')
            raise AssertionError(f"Unexpected HTTP request: {method} {url}")

        return opener


class TestPositiveFlowAndLedger(ApprovalTestBase):
    def test_positive_flow_register_summary_verify_consume_and_status(self):
        rec = self._register_sample()
        self.assertEqual(rec["version"], approval.SCHEMA_VERSION)
        self.assertEqual(rec["repo_id"], self.REPO_ID)
        self.assertEqual(rec["issue"], self.ISSUE)
        self.assertEqual(rec["approver_id"], self.APPROVER_ID)
        self.assertEqual(rec["status"], "pending")
        self.assertTrue(approval._verify_record_integrity(rec))

        # Ledger and settings live outside workspace; check/test slots are untouched
        self.assertTrue(self.ledger_path.is_file())
        self.assertFalse((self.workspace / ".agora" / "check-slots").exists())
        self.assertFalse((self.workspace / ".agora" / "test-slots").exists())

        summary = approval.format_operator_summary(rec, workspace=self.workspace)
        self.assertTrue(summary.startswith(approval.APPROVAL_SUMMARY_HEADER))
        self.assertIn(f"{self.REPO}#{self.ISSUE}", summary)
        self.assertIn(rec["fingerprint"], summary)
        self.assertIn(rec["expires_at"], summary)

        # Page 1 has operator summary posted by the SAME approver + unrelated comment;
        # Page 2 has the valid approval reply!
        created_iso = (self.base_now + timedelta(minutes=3)).isoformat().replace("+00:00", "Z")
        pages = [
            [
                {
                    "id": 4001,
                    "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                    "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                    "html_url": f"https://github.com/{self.REPO}/issues/{self.ISSUE}#issuecomment-4001",
                    "created_at": (self.base_now + timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
                    "updated_at": (self.base_now + timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
                    "body": summary,
                },
                {
                    "id": 4002,
                    "user": {"id": self.OTHER_USER_ID, "login": "colleague", "type": "User"},
                    "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                    "created_at": (self.base_now + timedelta(minutes=2)).isoformat().replace("+00:00", "Z"),
                    "updated_at": (self.base_now + timedelta(minutes=2)).isoformat().replace("+00:00", "Z"),
                    "body": "請確認邊界條件即可。",
                },
            ],
            [
                {
                    "id": 4003,
                    "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                    "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                    "html_url": f"https://github.com/{self.REPO}/issues/{self.ISSUE}#issuecomment-4003",
                    "created_at": created_iso,
                    "updated_at": created_iso,
                    "body": _valid_reply_body(rec),
                }
            ],
        ]

        requests_log = []
        opener = self._make_github_opener(record=rec, comments_pages=pages, requests_log=requests_log)
        verify_time = self.base_now + timedelta(minutes=5)

        p1, p2 = self._mock_openssl()
        with p1, p2:
            consumed = approval.verify_approval(
                workspace=self.workspace,
                request_id=rec["request_id"],
                now=verify_time,
                opener=opener,
            )

        self.assertEqual(consumed["status"], "consumed")
        self.assertEqual(consumed["consumed_comment_id"], 4003)
        self.assertEqual(consumed["consumed_by_user_id"], self.APPROVER_ID)
        self.assertTrue(consumed["verification"]["readback_verified"])

        # Phase 1: ONLY read-only GitHub API calls + token minting; zero issue/comment/repo writes
        write_calls = [
            (m, u) for m, u, _ in requests_log
            if m != "GET" and not u.endswith("/access_tokens")
        ]
        self.assertEqual(write_calls, [])
        self.assertTrue(any(u.endswith("/issues/comments/4003") for _, u, _ in requests_log))

        # Status & list reflect single-use consumed state; slots still untouched
        status_info = approval.get_status(workspace=self.workspace, request_id=rec["request_id"], now=verify_time)
        self.assertEqual(status_info["effective_status"], "consumed")
        self.assertTrue(status_info["integrity_ok"])
        listed = approval.list_requests(workspace=self.workspace, now=verify_time)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["consumed_comment_id"], 4003)
        self.assertFalse((self.workspace / ".agora" / "check-slots").exists())
        self.assertFalse((self.workspace / ".agora" / "test-slots").exists())

    def test_requires_explicit_expiration_and_external_paths(self):
        for bad_exp in ("", None, "2026-12-21T12:00:00", self.base_now.isoformat()):
            with self.subTest(bad_exp=bad_exp), self.assertRaises(approval.ApprovalError):
                self._register_sample(expires_at=bad_exp)

        # Paths inside workspace must be rejected
        inside_settings = self.workspace / "approval.json"
        inside_settings.write_text(self.settings_path.read_text(encoding="utf-8"), encoding="utf-8")
        with self.assertRaises(approval.ApprovalError):
            approval.load_approval_settings(self.workspace, settings_path=inside_settings)

        inside_ledger = self.workspace / "ledger.json"
        with self.assertRaises(approval.ApprovalError):
            self._register_sample(ledger_path=inside_ledger)

    def test_operator_summary_redacts_or_blocks_secrets(self):
        with self.assertRaises(approval.ApprovalError):
            self._register_sample(verification_evidence="token ghp_1234567890abcdefghijklmnopqrstuvwxyz")

        rec = self._register_sample(verification_evidence={"note": "checked secrets/.env path"})
        with self.assertRaises(approval.ApprovalError) as ctx:
            approval.format_operator_summary(rec, workspace=self.workspace)
        self.assertEqual(ctx.exception.code, "unsafe_output")


class TestSecurityAndTamperRejections(ApprovalTestBase):
    def test_rejects_repo_id_or_visibility_change_and_preserves_evidence(self):
        for label, repo_override in (
            ("repo_id_changed", {"id": self.REPO_ID + 1}),
            ("visibility_public", {"private": False, "visibility": "public"}),
            ("visibility_internal", {"private": True, "visibility": "internal"}),
            ("full_name_changed", {"full_name": "example/other-repo"}),
        ):
            with self.subTest(case=label):
                rec = self._register_sample(request_id=f"apr_{label}_001")
                opener = self._make_github_opener(record=rec, repo_override=repo_override)
                p1, p2 = self._mock_openssl()
                with p1, p2, self.assertRaises(approval.ApprovalError) as ctx:
                    approval.verify_approval(
                        workspace=self.workspace,
                        request_id=rec["request_id"],
                        now=self.base_now + timedelta(minutes=5),
                        opener=opener,
                    )
                self.assertEqual(ctx.exception.code, "rejected")
                st = approval.get_status(workspace=self.workspace, request_id=rec["request_id"], now=self.base_now)
                self.assertEqual(st["status"], "rejected")
                self.assertIsNone(st["request"]["consumed_comment_id"])
                self.assertEqual(len(st["request"]["attempts"]), 1)

    def test_rejects_token_scope_mismatch(self):
        bad_tokens = [
            {"permissions": {"issues": "write", "metadata": "read"}},
            {"permissions": {"contents": "read", "issues": "read", "metadata": "read"}},
            {"permissions": {"metadata": "read"}},
            {"repositories": [{"id": self.REPO_ID + 99, "private": True}]},
            {"repositories": [{"id": self.REPO_ID, "private": False}]},
            {"repository_selection": "all"},
            {"expires_at": (self.base_now - timedelta(seconds=1)).isoformat().replace("+00:00", "Z")},
        ]
        for idx, tok_override in enumerate(bad_tokens):
            with self.subTest(tok_override=tok_override):
                rec = self._register_sample(request_id=f"apr_scope_{idx:03d}")
                opener = self._make_github_opener(record=rec, token_override=tok_override)
                p1, p2 = self._mock_openssl()
                with p1, p2, self.assertRaises(approval.ApprovalError):
                    approval.verify_approval(
                        workspace=self.workspace,
                        request_id=rec["request_id"],
                        now=self.base_now + timedelta(minutes=5),
                        opener=opener,
                    )
                st = approval.get_status(workspace=self.workspace, request_id=rec["request_id"], now=self.base_now)
                self.assertNotEqual(st["status"], "consumed")

    def test_rejects_redirects_and_bad_pagination_links(self):
        rec = self._register_sample(request_id="apr_redirect_001")

        def redirect_repo_opener(req, timeout=None):
            if req.full_url.endswith(f"/repos/{self.REPO}"):
                return _FakeResponse({}, status=302)
            return self._make_github_opener(record=rec)(req, timeout=timeout)

        p1, p2 = self._mock_openssl()
        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=rec["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=redirect_repo_opener,
            )
        self.assertEqual(ctx.exception.code, "rejected")

        rec2 = self._register_sample(request_id="apr_badlink_001")
        base_opener = self._make_github_opener(record=rec2)

        def evil_link_opener(req, timeout=None):
            if "/issues/" in req.full_url and "/comments" in req.full_url and not req.full_url.rsplit("/", 1)[-1].isdigit():
                return _FakeResponse(
                    [],
                    headers={"Link": '<https://evil.example/comments?page=2>; rel="next"'},
                )
            return base_opener(req, timeout=timeout)

        with p1, p2, self.assertRaises(approval.ApprovalError):
            approval.verify_approval(
                workspace=self.workspace,
                request_id=rec2["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=evil_link_opener,
            )

    def test_rejects_wrong_author_wrong_issue_forwarded_edited_deleted_and_conflicting_payloads(self):
        created_iso = (self.base_now + timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
        edited_iso = (self.base_now + timedelta(minutes=3)).isoformat().replace("+00:00", "Z")

        rec_base = self._register_sample(request_id="apr_msg_checks_001")
        valid_body = _valid_reply_body(rec_base)
        bad_cases = [
            ("wrong_author", {
                "id": 5101,
                "user": {"id": self.OTHER_USER_ID, "login": "wrong-person", "type": "User"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                "created_at": created_iso,
                "updated_at": created_iso,
                "body": valid_body,
            }, None),
            ("bot_author", {
                "id": 5102,
                "user": {"id": self.APPROVER_ID, "login": "bot[bot]", "type": "Bot"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                "created_at": created_iso,
                "updated_at": created_iso,
                "body": valid_body,
            }, None),
            ("wrong_issue_url", {
                "id": 5103,
                "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE + 1}",
                "created_at": created_iso,
                "updated_at": created_iso,
                "body": valid_body,
            }, None),
            ("forwarded_quote", {
                "id": 5104,
                "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                "created_at": created_iso,
                "updated_at": created_iso,
                "body": "\n".join(f"> {ln}" for ln in valid_body.splitlines()),
            }, None),
            ("forwarded_preamble", {
                "id": 5105,
                "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                "created_at": created_iso,
                "updated_at": created_iso,
                "body": "代轉核准：\n" + valid_body,
            }, None),
            ("edited_comment", {
                "id": 5106,
                "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                "created_at": created_iso,
                "updated_at": edited_iso,
                "body": valid_body,
            }, None),
            ("deleted_on_readback", {
                "id": 5107,
                "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                "created_at": created_iso,
                "updated_at": created_iso,
                "body": valid_body,
            }, {5107: None}),
            ("changed_on_readback", {
                "id": 5108,
                "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                "created_at": created_iso,
                "updated_at": created_iso,
                "body": valid_body,
            }, {5108: {
                "id": 5108,
                "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                "created_at": created_iso,
                "updated_at": edited_iso,
                "body": valid_body.replace("action: merge", "action: push"),
            }}),
            ("predated_beyond_skew", {
                "id": 5109,
                "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                "created_at": (self.base_now - timedelta(seconds=approval.CLOCK_SKEW_SECONDS + 5)).isoformat().replace("+00:00", "Z"),
                "updated_at": (self.base_now - timedelta(seconds=approval.CLOCK_SKEW_SECONDS + 5)).isoformat().replace("+00:00", "Z"),
                "body": valid_body,
            }, None),
            ("future_beyond_skew", {
                "id": 5110,
                "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                "created_at": (self.base_now + timedelta(minutes=15)).isoformat().replace("+00:00", "Z"),
                "updated_at": (self.base_now + timedelta(minutes=15)).isoformat().replace("+00:00", "Z"),
                "body": valid_body,
            }, None),
        ]

        for idx, (label, comment, rb_map) in enumerate(bad_cases):
            with self.subTest(case=label):
                req = self._register_sample(request_id=f"apr_bad_{idx:03d}")
                c_copy = dict(comment)
                c_copy["body"] = c_copy["body"].replace(rec_base["request_id"], req["request_id"]).replace(
                    rec_base["fingerprint"], req["fingerprint"]
                )
                if rb_map and isinstance(rb_map.get(comment["id"]), dict):
                    rb_copy = dict(rb_map[comment["id"]])
                    rb_copy["body"] = rb_copy["body"].replace(rec_base["request_id"], req["request_id"]).replace(
                        rec_base["fingerprint"], req["fingerprint"]
                    )
                    rb_map_use = {comment["id"]: rb_copy}
                else:
                    rb_map_use = rb_map
                opener = self._make_github_opener(record=req, comments_pages=[[c_copy]], readback_map=rb_map_use)
                p1, p2 = self._mock_openssl()
                with p1, p2, self.assertRaises(approval.ApprovalError):
                    approval.verify_approval(
                        workspace=self.workspace,
                        request_id=req["request_id"],
                        now=self.base_now + timedelta(minutes=5),
                        opener=opener,
                    )
                st = approval.get_status(workspace=self.workspace, request_id=req["request_id"], now=self.base_now)
                self.assertEqual(st["status"], "rejected")

        # Conflicting payloads across pages must reject even if page 1 had a valid reply
        req_conf = self._register_sample(request_id="apr_conflict_pages_001")
        pages_conflict = [
            [{
                "id": 5201,
                "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                "created_at": created_iso,
                "updated_at": created_iso,
                "body": _valid_reply_body(req_conf),
            }],
            [{
                "id": 5202,
                "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                "created_at": edited_iso,
                "updated_at": edited_iso,
                "body": _valid_reply_body(req_conf).replace("action: merge", "action: push"),
            }],
        ]
        opener_conf = self._make_github_opener(record=req_conf, comments_pages=pages_conflict)
        p1, p2 = self._mock_openssl()
        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=req_conf["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=opener_conf,
            )
        self.assertEqual(ctx.exception.code, "rejected")

    def test_clock_skew_boundary_and_expiration_during_verification(self):
        # Within CLOCK_SKEW_SECONDS before request created_at succeeds
        rec_skew = self._register_sample(request_id="apr_skew_ok_001")
        slightly_early = (self.base_now - timedelta(seconds=approval.CLOCK_SKEW_SECONDS - 5)).isoformat().replace("+00:00", "Z")
        pages_skew = [[{
            "id": 5301,
            "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
            "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
            "created_at": slightly_early,
            "updated_at": slightly_early,
            "body": _valid_reply_body(rec_skew),
        }]]
        p1, p2 = self._mock_openssl()
        with p1, p2:
            res = approval.verify_approval(
                workspace=self.workspace,
                request_id=rec_skew["request_id"],
                now=self.base_now + timedelta(minutes=1),
                opener=self._make_github_opener(record=rec_skew, comments_pages=pages_skew),
            )
        self.assertEqual(res["status"], "consumed")

        # Clock advances past expires_at between t_before and t_after
        rec_exp = self._register_sample(request_id="apr_exp_mid_001")
        clocks = iter([
            self.base_now + timedelta(hours=1, minutes=59),
            self.base_now + timedelta(hours=2, seconds=1),
        ])
        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=rec_exp["request_id"],
                now=lambda: next(clocks),
                opener=self._make_github_opener(record=rec_exp),
            )
        self.assertEqual(ctx.exception.code, "expired")
        self.assertEqual(
            approval.get_status(workspace=self.workspace, request_id=rec_exp["request_id"], now=self.base_now)["status"],
            "expired",
        )

        # Backward clock jump -> uncertain, not consumed
        rec_back = self._register_sample(request_id="apr_clock_back_001")
        back_clocks = iter([
            self.base_now + timedelta(minutes=10),
            self.base_now + timedelta(minutes=5),
        ])
        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx2:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=rec_back["request_id"],
                now=lambda: next(back_clocks),
                opener=self._make_github_opener(record=rec_back),
            )
        self.assertEqual(ctx2.exception.code, "uncertain")
        self.assertEqual(
            approval.get_status(workspace=self.workspace, request_id=rec_back["request_id"], now=self.base_now)["status"],
            "uncertain",
        )


class TestDuplicatesConcurrencyAbortAndGuards(ApprovalTestBase):
    def test_duplicate_approval_and_comment_replay_rejected(self):
        rec = self._register_sample(request_id="apr_dup_001")
        requests_log = []
        opener = self._make_github_opener(record=rec, requests_log=requests_log)
        p1, p2 = self._mock_openssl()
        with p1, p2:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=rec["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=opener,
            )

        count_before = len(requests_log)
        with self.assertRaises(approval.ApprovalError) as ctx:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=rec["request_id"],
                now=self.base_now + timedelta(minutes=6),
                opener=opener,
            )
        self.assertEqual(ctx.exception.code, "already_consumed")
        self.assertEqual(len(requests_log), count_before)

        # Even if a second request points to the same comment_id 5001, replay is blocked
        rec2 = self._register_sample(request_id="apr_dup_002")
        created_iso = (self.base_now + timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
        pages_replay = [[{
            "id": 5001,
            "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
            "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
            "created_at": created_iso,
            "updated_at": created_iso,
            "body": _valid_reply_body(rec2),
        }]]
        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx2:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=rec2["request_id"],
                now=self.base_now + timedelta(minutes=6),
                opener=self._make_github_opener(record=rec2, comments_pages=pages_replay),
            )
        self.assertEqual(ctx2.exception.code, "already_consumed")

    def test_concurrent_verification_race_consumes_exactly_once(self):
        rec = self._register_sample(request_id="apr_race_001")
        barrier = threading.Barrier(2)

        base_opener = self._make_github_opener(record=rec)

        def slow_opener(req, timeout=None):
            if f"/issues/comments/" in req.full_url:
                barrier.wait(timeout=5)
                time.sleep(0.02)
            return base_opener(req, timeout=timeout)

        outcomes = []
        lock = threading.Lock()

        def worker():
            try:
                res = approval.verify_approval(
                    workspace=self.workspace,
                    request_id=rec["request_id"],
                    now=self.base_now + timedelta(minutes=5),
                    opener=slow_opener,
                )
                with lock:
                    outcomes.append(("ok", res["consumed_comment_id"]))
            except approval.ApprovalError as exc:
                with lock:
                    outcomes.append(("err", exc.code))

        p1, p2 = self._mock_openssl()
        with p1, p2:
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

        self.assertEqual(sorted(outcomes), [("err", "already_consumed"), ("ok", 5001)])

    def test_abort_recovery_and_uncertain_timeout_preserve_ledger_and_allow_retry(self):
        rec = self._register_sample(request_id="apr_abort_001")
        p1, p2 = self._mock_openssl()

        # Timeout on first attempt -> uncertain, ledger preserved, not consumed
        def timeout_opener(req, timeout=None):
            if "/issues/comments/" in req.full_url:
                raise TimeoutError("readback timed out")
            return self._make_github_opener(record=rec)(req, timeout=timeout)

        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx_to:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=rec["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=timeout_opener,
            )
        self.assertEqual(ctx_to.exception.code, "uncertain")
        st_uncertain = approval.get_status(workspace=self.workspace, request_id=rec["request_id"], now=self.base_now)
        self.assertEqual(st_uncertain["status"], "uncertain")
        self.assertIsNone(st_uncertain["request"]["consumed_comment_id"])

        # Simulated abort during ledger atomic write -> previous state preserved, retry recovers and succeeds
        with p1, p2, patch.object(approval, "atomic_write_text", side_effect=KeyboardInterrupt("simulated abort")):
            with self.assertRaises(KeyboardInterrupt):
                approval.verify_approval(
                    workspace=self.workspace,
                    request_id=rec["request_id"],
                    now=self.base_now + timedelta(minutes=6),
                    opener=self._make_github_opener(record=rec),
                )
        st_after_abort = approval.get_status(workspace=self.workspace, request_id=rec["request_id"], now=self.base_now)
        self.assertEqual(st_after_abort["status"], "uncertain")
        self.assertIsNone(st_after_abort["request"]["consumed_comment_id"])

        with p1, p2:
            recovered = approval.verify_approval(
                workspace=self.workspace,
                request_id=rec["request_id"],
                now=self.base_now + timedelta(minutes=7),
                opener=self._make_github_opener(record=rec),
            )
        self.assertEqual(recovered["status"], "consumed")
        self.assertEqual(recovered["consumed_comment_id"], 5001)

    def test_cli_entry_points_no_git_write_no_executors_and_env_guards(self):
        # Verify CLI register -> summary -> status -> list -> verify works with zero Git write / executor calls
        def _run_cli(argv):
            out, err = io.StringIO(), io.StringIO()
            code = 0
            exit_msg = None
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    cli.main(["--workspace", str(self.workspace), *argv])
                except SystemExit as exc:
                    if isinstance(exc.code, int):
                        code = exc.code
                    elif exc.code is None:
                        code = 0
                    else:
                        code = 1
                        exit_msg = str(exc.code)
            return code, out.getvalue(), err.getvalue() + (f"\n{exit_msg}" if exit_msg else "")

        fixed_now = self.base_now
        future_exp = (fixed_now + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
        with patch.object(approval, "_read_clock", return_value=fixed_now), \
                patch.object(cli.merge, "run_main_check", side_effect=AssertionError("must not run merge")), \
                patch.object(cli.worktree, "finalize", side_effect=AssertionError("must not run finalize")), \
                patch.object(handoff, "push_dispatch", side_effect=AssertionError("must not run handoff push")):
            c_reg, out_reg, err_reg = _run_cli([
                "approval", "register",
                "--action", "merge",
                "--expires-at", future_exp,
                "--source-commit", self.SRC_COMMIT,
                "--source-tree", self.SRC_TREE,
                "--target-ref", self.TGT_REF,
                "--target-sha", self.TGT_SHA,
                "--rules-digest", self.RULES_DIGEST,
                "--evidence", '{"check_status":"passed"}',
                "--request-id", "apr_cli_test_001",
                "--json",
            ])
            self.assertEqual(c_reg, 0, msg=err_reg)
            reg_data = json.loads(out_reg)
            self.assertEqual(reg_data["request"]["request_id"], "apr_cli_test_001")

            c_sum, out_sum, err_sum = _run_cli(["approval", "summary", "apr_cli_test_001"])
            self.assertEqual(c_sum, 0, msg=err_sum)
            self.assertIn(approval.APPROVAL_SUMMARY_HEADER, out_sum)

            c_st, out_st, err_st = _run_cli(["approval", "status", "apr_cli_test_001", "--json"])
            self.assertEqual(c_st, 0, msg=err_st)
            self.assertEqual(json.loads(out_st)["effective_status"], "pending")

            c_ls, out_ls, err_ls = _run_cli(["approval", "list", "--json"])
            self.assertEqual(c_ls, 0, msg=err_ls)
            self.assertEqual(len(json.loads(out_ls)), 1)

            opener = self._make_github_opener(record=reg_data["request"])
            p1, p2 = self._mock_openssl()
            with p1, p2, patch.object(ghapp, "_no_redirect_opener", return_value=opener), \
                    patch.object(approval, "_read_clock", return_value=fixed_now + timedelta(minutes=5)):
                c_ver, out_ver, err_ver = _run_cli(["approval", "verify", "apr_cli_test_001", "--json"])
            self.assertEqual(c_ver, 0, msg=err_ver)
            ver_data = json.loads(out_ver)
            self.assertEqual(ver_data["status"], "consumed")
            self.assertEqual(ver_data["consumed_comment_id"], 5001)

        # Blocked in AGORA_INVOKED=1 / dispatch env and offline network sandbox
        for env_patch in (
            {parties.NESTED_ENV: "1"},
            {worktree.DISPATCH_ENV: "disp-x"},
            {worktree.MANIFEST_ENV: str(self.base / "m.json")},
            {worktree.WORK_ENV: str(self.workspace)},
        ):
            with self.subTest(env=env_patch), patch.dict(os.environ, env_patch, clear=False):
                for argv in (
                    ["approval", "register", "--action", "merge", "--expires-at", future_exp,
                     "--source-commit", self.SRC_COMMIT, "--source-tree", self.SRC_TREE,
                     "--target-ref", self.TGT_REF, "--target-sha", self.TGT_SHA,
                     "--rules-digest", self.RULES_DIGEST, "--evidence", "ok"],
                    ["approval", "verify", "apr_cli_test_001"],
                ):
                    code, _, err = _run_cli(argv)
                    self.assertNotEqual(code, 0)
                    self.assertTrue("主持方" in err or "Agora 呼叫" in err, msg=err)

        with patch.object(sandbox, "require_network", side_effect=parties.CallError("網路受限", kind="sandbox")):
            code, _, err = _run_cli(["approval", "verify", "apr_cli_test_001"])
            self.assertNotEqual(code, 0)
            self.assertIn("網路受限", err)

    @unittest.skipUnless(shutil.which("git"), "Git required for read-only git binding test")
    def test_read_only_git_binding_has_no_git_write_side_effects(self):
        repo_dir = self.base / "gitrepo"
        repo_dir.mkdir()
        git_bin = shutil.which("git")

        def run_git(*args):
            return subprocess.run(
                [git_bin, *args], cwd=repo_dir, check=True, capture_output=True, text=True, encoding="utf-8",
            ).stdout.strip()

        run_git("init", "-b", "main", "--template=")
        run_git("config", "user.name", "Test")
        run_git("config", "user.email", "test@example.invalid")
        (repo_dir / "a.txt").write_text("hello\n", encoding="utf-8")
        run_git("add", "a.txt")
        run_git("commit", "-m", "init")
        head_before = run_git("rev-parse", "HEAD")
        tree_before = run_git("rev-parse", "HEAD^{tree}")

        info = approval.read_only_git_binding(repo_dir)
        self.assertEqual(info["source_commit"], head_before)
        self.assertEqual(info["source_tree"], tree_before)
        self.assertEqual(info["target_ref"], "refs/heads/main")
        self.assertEqual(info["target_sha"], head_before)
        self.assertEqual(run_git("status", "--porcelain"), "")
        self.assertEqual(run_git("rev-parse", "HEAD"), head_before)


class TestGitAndDispatchReverification(ApprovalTestBase):
    def test_register_compares_manual_fields_against_git_and_dispatch(self):
        # Manual Git mismatches rejected when git repo is obtainable
        for label, overrides in (
            ("wrong_commit", {"source_commit": "f" * 40}),
            ("wrong_tree", {"source_tree": "f" * 40}),
            ("wrong_target_ref", {"target_ref": "refs/heads/nonexistent"}),
            ("wrong_target_sha", {"target_sha": "f" * 40}),
        ):
            with self.subTest(case=label), self.assertRaises(approval.ApprovalError) as ctx:
                self._register_sample(**overrides)
            self.assertEqual(ctx.exception.code, "invalid_request")

        # Dispatch-bound registration derives canonical rules & evidence and rejects manual conflicts
        meta = self._setup_dispatch()
        expected_digest, expected_rules = approval.derive_dispatch_rules_digest(meta)
        expected_evidence = approval.derive_dispatch_verification_evidence(meta)

        rec = approval.register_request(
            workspace=self.workspace,
            action="merge",
            thread_id="20261221-100000-sample",
            dispatch_id="disp12345678",
            expires_at=self.expires_at,
            now=self.base_now,
        )
        self.assertEqual(rec["rules_digest"], expected_digest)
        self.assertEqual(rec["rules"], expected_rules)
        self.assertEqual(rec["verification_evidence"], expected_evidence)
        self.assertEqual(rec["source_commit"], meta["commit_sha"])
        self.assertEqual(rec["source_tree"], self.SRC_TREE)
        self.assertEqual(rec["target_ref"], "refs/heads/main")
        self.assertEqual(rec["target_sha"], self.TGT_SHA)

        # Manual overrides matching derived dispatch values succeed; mismatches fail
        for bad_kw in (
            {"rules_digest": "e" * 64},
            {"verification_evidence": {"commit_status": "committed", "check_status": "failed", "exit_code": 1, "summary": "x"}},
            {"source_commit": self.TGT_SHA},
            {"target_ref": "refs/heads/feature/test"},
        ):
            with self.subTest(bad_kw=bad_kw), self.assertRaises(approval.ApprovalError) as ctx:
                approval.register_request(
                    workspace=self.workspace,
                    action="merge",
                    thread_id="20261221-100000-sample",
                    dispatch_id="disp12345678",
                    expires_at=self.expires_at,
                    now=self.base_now,
                    **bad_kw,
                )
            self.assertEqual(ctx.exception.code, "invalid_request")

    def test_verify_rechecks_git_state_before_verify_and_consume(self):
        # 1. target_ref moves after registration -> rejected, not consumed
        rec_moved = self._register_sample(request_id="apr_git_moved_001")
        (self.workspace / "main_move.txt").write_text("moved\n", encoding="utf-8")
        self._run_git(self.workspace, "add", "main_move.txt")
        self._run_git(self.workspace, "commit", "-m", "move main")

        p1, p2 = self._mock_openssl()
        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=rec_moved["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=self._make_github_opener(record=rec_moved),
            )
        self.assertEqual(ctx.exception.code, "rejected")
        st = approval.get_status(workspace=self.workspace, request_id=rec_moved["request_id"], now=self.base_now)
        self.assertEqual(st["status"], "rejected")
        self.assertIsNone(st["request"]["consumed_comment_id"])

        # 2. target_ref moves DURING GitHub verification (between pre-check and final consume) -> rejected, not consumed
        cur_main = self._run_git(self.workspace, "rev-parse", "HEAD")
        rec_mid = self._register_sample(request_id="apr_git_mid_001", target_sha=cur_main)
        base_opener = self._make_github_opener(record=rec_mid)

        def move_ref_on_readback(req, timeout=None):
            if "/issues/comments/" in req.full_url:
                (self.workspace / "mid_move.txt").write_text("mid\n", encoding="utf-8")
                self._run_git(self.workspace, "add", "mid_move.txt")
                self._run_git(self.workspace, "commit", "-m", "mid move")
            return base_opener(req, timeout=timeout)

        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx_mid:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=rec_mid["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=move_ref_on_readback,
            )
        self.assertEqual(ctx_mid.exception.code, "rejected")
        st_mid = approval.get_status(workspace=self.workspace, request_id=rec_mid["request_id"], now=self.base_now)
        self.assertEqual(st_mid["status"], "rejected")
        self.assertIsNone(st_mid["request"]["consumed_comment_id"])

        # 3. Git repo becomes unobtainable -> uncertain, not consumed
        rec_nogit = self._register_sample(
            request_id="apr_git_unavail_001",
            target_sha=self._run_git(self.workspace, "rev-parse", "HEAD"),
        )
        with p1, p2, patch.object(approval, "_git_ro_exec", return_value=(-1, "", "git unavailable")):
            with self.assertRaises(approval.ApprovalError) as ctx_un:
                approval.verify_approval(
                    workspace=self.workspace,
                    request_id=rec_nogit["request_id"],
                    now=self.base_now + timedelta(minutes=5),
                    opener=self._make_github_opener(record=rec_nogit),
                )
        self.assertEqual(ctx_un.exception.code, "uncertain")
        st_un = approval.get_status(workspace=self.workspace, request_id=rec_nogit["request_id"], now=self.base_now)
        self.assertEqual(st_un["status"], "uncertain")
        self.assertIsNone(st_un["request"]["consumed_comment_id"])

    def test_dispatch_bound_request_revalidates_rules_evidence_and_identity(self):
        meta = self._setup_dispatch()
        manifest_path = Path(meta["manifest"])
        p1, p2 = self._mock_openssl()

        # Positive dispatch-bound flow via CLI --thread
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf), \
                patch.object(approval, "_read_clock", return_value=self.base_now):
            cli.main([
                "--workspace", str(self.workspace),
                "approval", "register",
                "--action", "merge",
                "--thread", "20261221-100000-sample",
                "--expires-at", self.expires_at,
                "--request-id", "apr_disp_ok_001",
                "--json",
            ])
        reg_cli = json.loads(out_buf.getvalue())["request"]
        self.assertEqual(reg_cli["rules_digest"], approval.derive_dispatch_rules_digest(meta)[0])
        self.assertEqual(reg_cli["verification_evidence"], approval.derive_dispatch_verification_evidence(meta))

        with p1, p2:
            consumed = approval.verify_approval(
                workspace=self.workspace,
                request_id="apr_disp_ok_001",
                now=self.base_now + timedelta(minutes=5),
                opener=self._make_github_opener(record=reg_cli),
            )
        self.assertEqual(consumed["status"], "consumed")

        # Tamper scenarios on dispatch manifest after registration -> rejected / uncertain, never consumed
        tamper_cases = [
            ("rules_changed", {"allowed_paths": ["other.py"]}, "rejected"),
            ("evidence_changed", {"check_result": {"exit_code": 1, "status": "failed", "output_tail": "FAILED"}}, "rejected"),
            ("identity_changed", {"branch": "codex/hijacked-disp123"}, "rejected"),
            ("commit_changed", {"commit_sha": self.TGT_SHA}, "rejected"),
        ]
        for idx, (label, patch_fields, expected_code) in enumerate(tamper_cases):
            with self.subTest(case=label):
                # Restore clean manifest before registering
                clean_meta = self._setup_dispatch(dispatch_id=f"disp_case_{idx}")
                req = approval.register_request(
                    workspace=self.workspace,
                    action="merge",
                    thread_id="20261221-100000-sample",
                    dispatch_id=f"disp_case_{idx}",
                    expires_at=self.expires_at,
                    request_id=f"apr_disp_tamper_{idx}",
                    now=self.base_now,
                )
                mutated = dict(clean_meta)
                mutated.update(patch_fields)
                Path(clean_meta["manifest"]).write_text(json.dumps(mutated, ensure_ascii=False, indent=2), encoding="utf-8")

                with p1, p2, self.assertRaises(approval.ApprovalError) as ctx:
                    approval.verify_approval(
                        workspace=self.workspace,
                        request_id=req["request_id"],
                        now=self.base_now + timedelta(minutes=5),
                        opener=self._make_github_opener(record=req),
                    )
                self.assertEqual(ctx.exception.code, expected_code)
                st = approval.get_status(workspace=self.workspace, request_id=req["request_id"], now=self.base_now)
                self.assertEqual(st["status"], expected_code)
                self.assertIsNone(st["request"]["consumed_comment_id"])

        # Missing dispatch manifest -> uncertain, not consumed
        clean_meta = self._setup_dispatch(dispatch_id="disp_missing_case")
        req_miss = approval.register_request(
            workspace=self.workspace,
            action="merge",
            thread_id="20261221-100000-sample",
            dispatch_id="disp_missing_case",
            expires_at=self.expires_at,
            request_id="apr_disp_missing_001",
            now=self.base_now,
        )
        Path(clean_meta["manifest"]).unlink()
        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx_miss:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=req_miss["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=self._make_github_opener(record=req_miss),
            )
        self.assertEqual(ctx_miss.exception.code, "uncertain")
        st_miss = approval.get_status(workspace=self.workspace, request_id=req_miss["request_id"], now=self.base_now)
        self.assertEqual(st_miss["status"], "uncertain")
        self.assertIsNone(st_miss["request"]["consumed_comment_id"])


class TestLockTimeConsistencyAndLedgerIndex(ApprovalTestBase):
    def test_waiting_for_ledger_lock_across_expiration_preserves_expired_evidence(self):
        rec = self._register_sample(request_id="apr_lock_exp_001")
        opener = self._make_github_opener(record=rec)
        p1, p2 = self._mock_openssl()

        current_clock = [self.base_now + timedelta(hours=1, minutes=59, seconds=30)]
        start_lock_holder = threading.Event()
        lock_acquired_by_holder = threading.Event()

        def hold_lock():
            if not start_lock_holder.wait(timeout=10):
                return
            with config._config_lock(self.ledger_path):
                lock_acquired_by_holder.set()
                # Advance clock past expires_at while verifier waits for the final ledger lock
                time.sleep(0.15)
                current_clock[0] = self.base_now + timedelta(hours=2, seconds=5)

        base_opener = opener

        def sync_opener(req, timeout=None):
            resp = base_opener(req, timeout=timeout)
            if "/issues/comments/" in req.full_url:
                start_lock_holder.set()
                self.assertTrue(lock_acquired_by_holder.wait(timeout=10))
            return resp

        t = threading.Thread(target=hold_lock)
        t.start()
        try:
            with p1, p2, self.assertRaises(approval.ApprovalError) as ctx:
                approval.verify_approval(
                    workspace=self.workspace,
                    request_id=rec["request_id"],
                    now=lambda: current_clock[0],
                    opener=sync_opener,
                )
            self.assertEqual(ctx.exception.code, "expired")
        finally:
            start_lock_holder.set()
            t.join(timeout=10)

        st = approval.get_status(workspace=self.workspace, request_id=rec["request_id"], now=self.base_now)
        self.assertEqual(st["status"], "expired")
        self.assertIsNone(st["request"]["consumed_comment_id"])
        self.assertTrue(st["request"]["attempts"])
        last_attempt = st["request"]["attempts"][-1]
        self.assertEqual(last_attempt["outcome"], "expired")
        self.assertTrue(last_attempt["details"]["waiting_lock_expired"])
        self.assertEqual(last_attempt["details"]["comment_id"], 5001)

    def test_snapshot_change_before_final_lock_rejects_without_consuming(self):
        rec = self._register_sample(request_id="apr_snap_change_001")
        base_opener = self._make_github_opener(record=rec)
        p1, p2 = self._mock_openssl()

        def mutate_ledger_on_readback(req, timeout=None):
            resp = base_opener(req, timeout=timeout)
            if "/issues/comments/" in req.full_url:
                with config._config_lock(self.ledger_path):
                    ledger = json.loads(self.ledger_path.read_text(encoding="utf-8"))
                    target_rec = ledger["requests"][rec["request_id"]]
                    # Replace with another valid-fingerprint snapshot whose target_sha changed
                    target_rec["target_sha"] = self.SRC_COMMIT
                    target_rec["fingerprint"] = approval.compute_fingerprint(target_rec)
                    self.ledger_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
            return resp

        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=rec["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=mutate_ledger_on_readback,
            )
        self.assertEqual(ctx.exception.code, "rejected")
        st = approval.get_status(workspace=self.workspace, request_id=rec["request_id"], now=self.base_now)
        self.assertEqual(st["status"], "rejected")
        self.assertIsNone(st["request"]["consumed_comment_id"])

    def test_corrupted_or_missing_comment_index_in_existing_ledger_is_not_treated_as_empty(self):
        rec = self._register_sample(request_id="apr_idx_001")
        p1, p2 = self._mock_openssl()
        with p1, p2:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=rec["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=self._make_github_opener(record=rec),
            )
        original_ledger = json.loads(self.ledger_path.read_text(encoding="utf-8"))

        corrupt_variants = [
            lambda d: d.pop("consumed_comment_ids", None),
            lambda d: d.__setitem__("consumed_comment_ids", None),
            lambda d: d.__setitem__("consumed_comment_ids", ["5001"]),
            lambda d: d.__setitem__("consumed_comment_ids", {"not-an-int": "apr_idx_001"}),
            lambda d: d.__setitem__("consumed_comment_ids", {}),  # missing index for consumed request
        ]
        for idx, mutator in enumerate(corrupt_variants):
            with self.subTest(variant=idx):
                broken = json.loads(json.dumps(original_ledger))
                mutator(broken)
                self.ledger_path.write_text(json.dumps(broken, ensure_ascii=False, indent=2), encoding="utf-8")

                with self.assertRaises(approval.ApprovalError) as ctx_list:
                    approval.list_requests(workspace=self.workspace)
                self.assertEqual(ctx_list.exception.code, "ledger_error")

                with self.assertRaises(approval.ApprovalError) as ctx_reg:
                    self._register_sample(request_id=f"apr_new_{idx:03d}")
                self.assertEqual(ctx_reg.exception.code, "ledger_error")


class TestApproverTypeDelegationAndIssueBinding(ApprovalTestBase):
    def test_rejects_unexpected_approver_type_or_github_app_delegation_on_list_and_readback(self):
        created_iso = (self.base_now + timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
        p1, p2 = self._mock_openssl()

        cases = [
            ("missing_user_type_list", {"user": {"id": self.APPROVER_ID, "login": "fake-approver"}}, None),
            ("org_user_type_list", {"user": {"id": self.APPROVER_ID, "login": "org", "type": "Organization"}}, None),
            ("bot_login_suffix_list", {"user": {"id": self.APPROVER_ID, "login": "app[bot]", "type": "User"}}, None),
            ("performed_via_github_app_list", {"performed_via_github_app": {"id": 99, "slug": "helper-app"}}, None),
            ("missing_user_type_readback", {}, {"user": {"id": self.APPROVER_ID, "login": "fake-approver"}}),
            ("performed_via_github_app_readback", {}, {"performed_via_github_app": {"id": 99, "slug": "helper-app"}}),
        ]

        for idx, (label, list_patch, rb_patch) in enumerate(cases):
            with self.subTest(case=label):
                req = self._register_sample(request_id=f"apr_actor_{idx:03d}")
                base_comment = {
                    "id": 6100 + idx,
                    "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                    "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                    "html_url": f"https://github.com/{self.REPO}/issues/{self.ISSUE}#issuecomment-{6100 + idx}",
                    "created_at": created_iso,
                    "updated_at": created_iso,
                    "body": _valid_reply_body(req),
                }
                list_comment = {**base_comment, **list_patch}
                rb_map = {base_comment["id"]: {**base_comment, **rb_patch}} if rb_patch is not None else None
                opener = self._make_github_opener(record=req, comments_pages=[[list_comment]], readback_map=rb_map)
                with p1, p2, self.assertRaises(approval.ApprovalError) as ctx:
                    approval.verify_approval(
                        workspace=self.workspace,
                        request_id=req["request_id"],
                        now=self.base_now + timedelta(minutes=5),
                        opener=opener,
                    )
                self.assertEqual(ctx.exception.code, "rejected")
                st = approval.get_status(workspace=self.workspace, request_id=req["request_id"], now=self.base_now)
                self.assertEqual(st["status"], "rejected")
                self.assertIsNone(st["request"]["consumed_comment_id"])

    def test_strict_issue_binding_and_conservative_missing_ambiguous_responses(self):
        created_iso = (self.base_now + timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
        p1, p2 = self._mock_openssl()

        # Comment binding cases (both list & readback)
        cases = [
            ("missing_issue_url_list", lambda c: c.pop("issue_url", None), None, "uncertain"),
            ("ambiguous_issue_url_query_list", lambda c: c.__setitem__("issue_url", f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}?foo=bar"), None, "uncertain"),
            ("html_url_prefix_collision_list", lambda c: c.__setitem__("html_url", f"https://github.com/{self.REPO}/issues/{self.ISSUE}0#issuecomment-{c['id']}"), None, "rejected"),
            ("missing_issue_url_readback", None, lambda c: c.pop("issue_url", None), "uncertain"),
            ("wrong_issue_url_readback", None, lambda c: c.__setitem__("issue_url", f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE + 1}"), "rejected"),
            ("html_url_prefix_collision_readback", None, lambda c: c.__setitem__("html_url", f"https://github.com/{self.REPO}/issues/{self.ISSUE}0#issuecomment-{c['id']}"), "rejected"),
        ]
        for idx, (label, list_mut, rb_mut, expected_code) in enumerate(cases):
            with self.subTest(case=label):
                req = self._register_sample(request_id=f"apr_bind_{idx:03d}")
                cid = 6200 + idx
                base_comment = {
                    "id": cid,
                    "user": {"id": self.APPROVER_ID, "login": "fake-approver", "type": "User"},
                    "issue_url": f"https://api.github.com/repos/{self.REPO}/issues/{self.ISSUE}",
                    "html_url": f"https://github.com/{self.REPO}/issues/{self.ISSUE}#issuecomment-{cid}",
                    "created_at": created_iso,
                    "updated_at": created_iso,
                    "body": _valid_reply_body(req),
                }
                list_c = dict(base_comment)
                if list_mut:
                    list_mut(list_c)
                rb_map = None
                if rb_mut:
                    rb_c = dict(base_comment)
                    rb_mut(rb_c)
                    rb_map = {cid: rb_c}
                opener = self._make_github_opener(record=req, comments_pages=[[list_c]], readback_map=rb_map)
                with p1, p2, self.assertRaises(approval.ApprovalError) as ctx:
                    approval.verify_approval(
                        workspace=self.workspace,
                        request_id=req["request_id"],
                        now=self.base_now + timedelta(minutes=5),
                        opener=opener,
                    )
                self.assertEqual(ctx.exception.code, expected_code)
                st = approval.get_status(workspace=self.workspace, request_id=req["request_id"], now=self.base_now)
                self.assertEqual(st["status"], expected_code)
                self.assertIsNone(st["request"]["consumed_comment_id"])

        # Missing issue.url on issue metadata endpoint -> conservative uncertain
        req_issue = self._register_sample(request_id="apr_issue_missing_url")
        opener_missing_url = self._make_github_opener(record=req_issue, issue_override={"url": None})
        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx_iu:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=req_issue["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=opener_missing_url,
            )
        self.assertEqual(ctx_iu.exception.code, "uncertain")


class TestLedgerQueryPermissionsAndCLI(ApprovalTestBase):
    def _run_cli(self, ws: Path, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = 0
        exit_msg = None
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(["--workspace", str(ws), *argv])
            except SystemExit as exc:
                if isinstance(exc.code, int):
                    code = exc.code
                elif exc.code is None:
                    code = 0
                else:
                    code = 1
                    exit_msg = str(exc.code)
        return code, out.getvalue(), err.getvalue() + (f"\n{exit_msg}" if exit_msg else "")

    def test_cross_workspace_isolation_and_allowed_vs_dispatch_cli_queries(self):
        # Create second isolated git workspace sharing the same user-level settings & ledger
        ws_other = self.base / "workspace_other"
        (ws_other / ".agora").mkdir(parents=True)
        other_commit, other_tree, other_tgt_sha = self._init_git_workspace(ws_other)
        config.save(ws_other, {"parties": {p: {"enabled": True} for p in parties.AI_PARTIES}})

        cfg_data = json.loads(self.settings_path.read_text(encoding="utf-8"))
        cfg_data["workspaces"][str(ws_other)] = {
            "repo": "example/other-private",
            "repo_id": 998877,
            "issue": 12,
            "approver_id": self.APPROVER_ID,
        }
        self.settings_path.write_text(json.dumps(cfg_data, ensure_ascii=False, indent=2), encoding="utf-8")

        req_a = self._register_sample(request_id="apr_ws_a_001")
        req_b = approval.register_request(
            workspace=ws_other,
            action="push",
            source_commit=other_commit,
            source_tree=other_tree,
            target_ref="refs/heads/main",
            target_sha=other_tgt_sha,
            expires_at=self.expires_at,
            rules_digest="e" * 64,
            verification_evidence={"check_status": "passed", "secret_note": "ws_b_evidence"},
            request_id="apr_ws_b_001",
            now=self.base_now,
        )

        # Allowed host context: scoped list, status, and list --all work cleanly
        with patch.object(approval, "_read_clock", return_value=self.base_now):
            c_ls, out_ls, err_ls = self._run_cli(self.workspace, ["approval", "list", "--json"])
            self.assertEqual(c_ls, 0, msg=err_ls)
            items_a = json.loads(out_ls)
            self.assertEqual([i["request_id"] for i in items_a], ["apr_ws_a_001"])

            c_all, out_all, err_all = self._run_cli(self.workspace, ["approval", "list", "--all", "--json"])
            self.assertEqual(c_all, 0, msg=err_all)
            all_ids = {i["request_id"] for i in json.loads(out_all)}
            self.assertEqual(all_ids, {"apr_ws_a_001", "apr_ws_b_001"})

            c_st, out_st, err_st = self._run_cli(self.workspace, ["approval", "status", "apr_ws_a_001", "--json"])
            self.assertEqual(c_st, 0, msg=err_st)
            self.assertEqual(json.loads(out_st)["request_id"], "apr_ws_a_001")

            # Cross-workspace status query rejected even in host context
            c_cross, _, err_cross = self._run_cli(self.workspace, ["approval", "status", "apr_ws_b_001"])
            self.assertNotEqual(c_cross, 0)
            self.assertIn("不屬於目前工作區", err_cross)

        # Dispatch / AGORA_INVOKED / worktree environments MUST block all ledger queries (especially list --all)
        for env_patch in (
            {parties.NESTED_ENV: "1"},
            {worktree.DISPATCH_ENV: "disp-x"},
            {worktree.MANIFEST_ENV: str(self.base / "m.json")},
            {worktree.WORK_ENV: str(self.workspace)},
        ):
            with self.subTest(env=env_patch), patch.dict(os.environ, env_patch, clear=False):
                for argv in (
                    ["approval", "list", "--all", "--json"],
                    ["approval", "list", "--json"],
                    ["approval", "status", "apr_ws_a_001", "--json"],
                    ["approval", "summary", "apr_ws_a_001"],
                ):
                    code, out, err = self._run_cli(self.workspace, argv)
                    self.assertNotEqual(code, 0)
                    self.assertEqual(out, "")
                    self.assertNotIn("apr_ws_b_001", err)
                    self.assertNotIn("ws_b_evidence", err)

                with self.assertRaises(approval.ApprovalError) as ctx_api:
                    approval.list_requests(workspace=None)
                self.assertEqual(ctx_api.exception.code, "forbidden")

        # Worktree workspace path must also be blocked from querying host or full ledger
        wt_dir = self.workspace / ".agora" / "worktrees" / "disp-wt-test"
        self._run_git(self.workspace, "worktree", "add", "-b", "codex/wt-test-disp", str(wt_dir), self.TGT_SHA)
        for argv in (
            ["approval", "list", "--all", "--json"],
            ["approval", "list", "--json"],
            ["approval", "status", "apr_ws_a_001", "--json"],
            ["approval", "summary", "apr_ws_a_001"],
        ):
            code, out, err = self._run_cli(wt_dir, argv)
            self.assertNotEqual(code, 0)
            self.assertEqual(out, "")
            self.assertIn("主持方", err)

        with self.assertRaises(approval.ApprovalError) as ctx_wt:
            approval.get_status(workspace=wt_dir, request_id="apr_ws_a_001")
        self.assertEqual(ctx_wt.exception.code, "forbidden")

        # Ensure req_a and req_b were never mutated
        self.assertEqual(req_a["status"], "pending")
        self.assertEqual(req_b["status"], "pending")


class TestFailClosedPreMergeFixes(ApprovalTestBase):
    def test_deleted_dispatch_branch_rejects_verify_and_never_consumes(self):
        # 1. Committed dispatch whose branch is deleted before verify -> rejected, not consumed
        meta = self._setup_dispatch(dispatch_id="disp_br_del_001")
        req = approval.register_request(
            workspace=self.workspace,
            action="merge",
            thread_id="20261221-100000-sample",
            dispatch_id="disp_br_del_001",
            expires_at=self.expires_at,
            request_id="apr_br_del_001",
            now=self.base_now,
        )
        # Keep commit reachable via feature/test so source_commit remains valid,
        # while deleting the dispatch branch itself.
        self._run_git(self.workspace, "branch", "-D", meta["branch"])

        p1, p2 = self._mock_openssl()
        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=req["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=self._make_github_opener(record=req),
            )
        self.assertEqual(ctx.exception.code, "rejected")
        st = approval.get_status(workspace=self.workspace, request_id=req["request_id"], now=self.base_now)
        self.assertEqual(st["status"], "rejected")
        self.assertIsNone(st["request"]["consumed_comment_id"])
        self.assertIn(meta["branch"], st["request"]["last_error"])

        # 2. Uncommitted dispatch (action="accept", commit_sha=None) whose branch is deleted -> rejected
        meta_uncomm = self._setup_dispatch(
            dispatch_id="disp_br_del_002",
            commit_status="pending",
        )
        mutated_uncomm = dict(meta_uncomm)
        mutated_uncomm["commit_sha"] = None
        Path(meta_uncomm["manifest"]).write_text(json.dumps(mutated_uncomm, ensure_ascii=False, indent=2), encoding="utf-8")
        # Keep relay.json consistent with commit_sha=None
        relay_path = Path(meta_uncomm["manifest"]).with_name("relay.json")
        relay_data = json.loads(relay_path.read_text(encoding="utf-8"))
        relay_data["commit_sha"] = None
        relay_path.write_text(json.dumps(relay_data, ensure_ascii=False, indent=2), encoding="utf-8")

        req_acc = approval.register_request(
            workspace=self.workspace,
            action="accept",
            thread_id="20261221-100000-sample",
            dispatch_id="disp_br_del_002",
            source_commit=self.SRC_COMMIT,
            source_tree=self.SRC_TREE,
            target_ref=self.TGT_REF,
            target_sha=self.TGT_SHA,
            expires_at=self.expires_at,
            request_id="apr_br_del_002",
            now=self.base_now,
        )
        self._run_git(self.workspace, "branch", "-D", meta_uncomm["branch"])

        with p1, p2, self.assertRaises(approval.ApprovalError) as ctx_acc:
            approval.verify_approval(
                workspace=self.workspace,
                request_id=req_acc["request_id"],
                now=self.base_now + timedelta(minutes=5),
                opener=self._make_github_opener(record=req_acc),
            )
        self.assertEqual(ctx_acc.exception.code, "rejected")
        st_acc = approval.get_status(workspace=self.workspace, request_id=req_acc["request_id"], now=self.base_now)
        self.assertEqual(st_acc["status"], "rejected")
        self.assertIsNone(st_acc["request"]["consumed_comment_id"])

        # 3. Execution failure (rc < 0) when checking dispatch branch -> uncertain, not consumed
        meta_unc = self._setup_dispatch(dispatch_id="disp_br_unc_001")
        req_unc = approval.register_request(
            workspace=self.workspace,
            action="merge",
            thread_id="20261221-100000-sample",
            dispatch_id="disp_br_unc_001",
            expires_at=self.expires_at,
            request_id="apr_br_unc_001",
            now=self.base_now,
        )
        real_git_ro = approval._git_ro_exec

        def fail_branch_lookup(root, *args):
            if args[:3] == ("rev-parse", "--verify", "--quiet") and f"refs/heads/{meta_unc['branch']}" in (args[3] if len(args) > 3 else ""):
                return -1, "", "simulated git failure"
            return real_git_ro(root, *args)

        with p1, p2, patch.object(approval, "_git_ro_exec", side_effect=fail_branch_lookup):
            with self.assertRaises(approval.ApprovalError) as ctx_unc:
                approval.verify_approval(
                    workspace=self.workspace,
                    request_id=req_unc["request_id"],
                    now=self.base_now + timedelta(minutes=5),
                    opener=self._make_github_opener(record=req_unc),
                )
        self.assertEqual(ctx_unc.exception.code, "uncertain")
        st_unc = approval.get_status(workspace=self.workspace, request_id=req_unc["request_id"], now=self.base_now)
        self.assertEqual(st_unc["status"], "uncertain")
        self.assertIsNone(st_unc["request"]["consumed_comment_id"])

    def test_clock_crossing_expires_at_during_final_reverification_records_expired(self):
        # 1. Clock advances past expires_at DURING final _verify_local_bindings inside lock
        rec_exp = self._register_sample(request_id="apr_reverify_exp_001")
        current_clock = [self.base_now + timedelta(hours=1, minutes=59, seconds=50)]
        real_verify_local = approval._verify_local_bindings
        calls = [0]

        def advance_past_expiry_on_final_reverify(ctrl_root, record):
            calls[0] += 1
            res = real_verify_local(ctrl_root, record)
            if calls[0] == 2:
                current_clock[0] = self.base_now + timedelta(hours=2, seconds=5)
            return res

        p1, p2 = self._mock_openssl()
        with p1, p2, patch.object(approval, "_verify_local_bindings", side_effect=advance_past_expiry_on_final_reverify):
            with self.assertRaises(approval.ApprovalError) as ctx:
                approval.verify_approval(
                    workspace=self.workspace,
                    request_id=rec_exp["request_id"],
                    now=lambda: current_clock[0],
                    opener=self._make_github_opener(record=rec_exp),
                )
        self.assertEqual(calls[0], 2)
        self.assertEqual(ctx.exception.code, "expired")
        st = approval.get_status(workspace=self.workspace, request_id=rec_exp["request_id"], now=self.base_now)
        self.assertEqual(st["status"], "expired")
        self.assertIsNone(st["request"]["consumed_comment_id"])
        last_attempt = st["request"]["attempts"][-1]
        self.assertEqual(last_attempt["outcome"], "expired")
        self.assertTrue(last_attempt["details"]["waiting_lock_expired"])
        self.assertEqual(last_attempt["details"]["comment_id"], 5001)

        # 2. Clock advances slightly (still valid) during final _verify_local_bindings -> consumed_at uses post-reverify time
        rec_ok = self._register_sample(request_id="apr_reverify_time_001")
        pre_time = self.base_now + timedelta(minutes=10)
        post_time = self.base_now + timedelta(minutes=12)
        clock_ok = [pre_time]
        calls_ok = [0]

        def advance_within_validity_on_final_reverify(ctrl_root, record):
            calls_ok[0] += 1
            res = real_verify_local(ctrl_root, record)
            if calls_ok[0] == 2:
                clock_ok[0] = post_time
            return res

        with p1, p2, patch.object(approval, "_verify_local_bindings", side_effect=advance_within_validity_on_final_reverify):
            consumed = approval.verify_approval(
                workspace=self.workspace,
                request_id=rec_ok["request_id"],
                now=lambda: clock_ok[0],
                opener=self._make_github_opener(record=rec_ok),
            )
        self.assertEqual(calls_ok[0], 2)
        self.assertEqual(consumed["status"], "consumed")
        self.assertEqual(consumed["consumed_at"], post_time.isoformat().replace("+00:00", "Z"))
        self.assertEqual(consumed["verification"]["t_after"], post_time.isoformat().replace("+00:00", "Z"))

    def test_repo_response_missing_visibility_or_private_is_rejected(self):
        p1, p2 = self._mock_openssl()
        missing_cases = (
            ("missing_visibility", {"id": self.REPO_ID, "full_name": self.REPO, "private": True}),
            ("none_visibility", {"id": self.REPO_ID, "full_name": self.REPO, "private": True, "visibility": None}),
            ("missing_private", {"id": self.REPO_ID, "full_name": self.REPO, "visibility": "private"}),
        )
        for label, repo_payload in missing_cases:
            with self.subTest(case=label):
                req = self._register_sample(request_id=f"apr_{label}_001")
                base_opener = self._make_github_opener(record=req)

                def missing_field_opener(req_obj, timeout=None, _base=base_opener, _payload=repo_payload):
                    if req_obj.get_method() == "GET" and req_obj.full_url == f"https://api.github.com/repos/{self.REPO}":
                        return _FakeResponse(_payload)
                    return _base(req_obj, timeout=timeout)

                with p1, p2, self.assertRaises(approval.ApprovalError) as ctx:
                    approval.verify_approval(
                        workspace=self.workspace,
                        request_id=req["request_id"],
                        now=self.base_now + timedelta(minutes=5),
                        opener=missing_field_opener,
                    )
                self.assertEqual(ctx.exception.code, "rejected")
                st = approval.get_status(workspace=self.workspace, request_id=req["request_id"], now=self.base_now)
                self.assertEqual(st["status"], "rejected")
                self.assertIsNone(st["request"]["consumed_comment_id"])


if __name__ == "__main__":
    unittest.main()
