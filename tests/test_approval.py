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
import tempfile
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
    SRC_COMMIT = "a" * 40
    SRC_TREE = "b" * 40
    TGT_REF = "refs/heads/main"
    TGT_SHA = "c" * 40
    RULES_DIGEST = "d" * 64

    def setUp(self):
        ghapp.clear_cache()
        self.addCleanup(ghapp.clear_cache)

        self._tmp = tempfile.TemporaryDirectory(prefix="agora-a5-test-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / "home"
        self.workspace = self.base / "workspace"
        (self.home / ".agora" / "github-app").mkdir(parents=True)
        (self.workspace / ".agora").mkdir(parents=True)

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
            dispatch_id="disp12345678",
            thread_id="20261221-100000-sample",
            now=self.base_now,
        )
        kwargs.update(overrides)
        return approval.register_request(**kwargs)

    def _mock_openssl(self):
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=b"fake-sig-bytes", stderr=b"")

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


if __name__ == "__main__":
    unittest.main()
