"""Unit tests for handoff push formatting, completion description, and missing-origin handling."""

from contextlib import redirect_stdout
from datetime import timedelta
import io
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from agoralib import cli, completions, consent, handoff, report, trust, worktree

try:
    from ._tempdir import ResilientTemporaryDirectory
    from .test_finalize_worker import use_fake_finalize_launcher
except ImportError:
    from _tempdir import ResilientTemporaryDirectory
    from test_finalize_worker import use_fake_finalize_launcher


class HandoffFormattingTests(unittest.TestCase):
    def test_format_push_status_and_completions_describe(self):
        ref = "refs/heads/wip/agy/demo-1234567"
        sha = "a" * 40
        self.assertEqual(
            handoff.format_push_status({"status": "skipped"}),
            "handoff：未啟用 handoff",
        )
        self.assertIsNone(handoff.format_push_status({"status": "skipped"}, for_completion=True))
        self.assertEqual(
            handoff.format_push_status({"status": "pushed", "ref": ref, "sha": sha}),
            f"handoff：已推送 {ref}（{'a' * 12}）",
        )
        self.assertEqual(
            handoff.format_push_status({"status": "already", "ref": ref, "sha": sha}),
            f"handoff：已存在相同提交 {ref}（{'a' * 12}）",
        )
        self.assertIn(
            "handoff：推送衝突",
            handoff.format_push_status({"status": "conflict", "ref": ref, "sha": sha, "error": "diff"}),
        )
        self.assertIn(
            "agora handoff push t1 --dispatch-id d1",
            handoff.format_push_status(
                {"status": "failed", "ref": ref, "sha": sha, "error": "net"},
                thread="t1",
                dispatch_id="d1",
            ),
        )

        skipped_item = completions.event(
            Path("t1"),
            "relay",
            {
                "dispatch_id": "d1",
                "worker": "antigravity",
                "status": "done",
                "branch": "agy/demo-1234567",
                "commit_sha": sha,
                "commit_status": "committed",
                "handoff_push": {"status": "skipped", "ref": ref, "sha": sha, "time": "2026-12-19T00:00:00+00:00", "error": None},
            },
            "topic",
        )
        self.assertNotIn("未啟用 handoff", completions.describe(skipped_item))

        pushed_item = completions.event(
            Path("t1"),
            "relay",
            {
                "dispatch_id": "d1",
                "worker": "antigravity",
                "status": "done",
                "branch": "agy/demo-1234567",
                "commit_sha": sha,
                "commit_status": "committed",
                "handoff_push": {"status": "pushed", "ref": ref, "sha": sha, "time": "2026-12-19T00:00:00+00:00", "error": None},
            },
            "topic",
        )
        self.assertIn(f"handoff：已推送 {ref}", completions.describe(pushed_item))


@unittest.skipUnless(shutil.which("git"), "Git required for offline A7 handoff tests")
class HandoffMissingOriginTests(unittest.TestCase):
    def _git(self, root, *args):
        git = shutil.which("git")
        result = subprocess.run(
            [git, *args], cwd=root, text=True, encoding="utf-8", errors="replace",
            capture_output=True, check=True, timeout=15,
            env={**os.environ, "GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_CONFIG_GLOBAL": os.devnull},
        )
        return result.stdout.strip()

    @use_fake_finalize_launcher
    def test_missing_origin_skips_without_handoff_and_fails_with_handoff(self):
        with ResilientTemporaryDirectory(prefix="agora-a7-noorigin-") as folder:
            base = Path(folder).resolve()
            home = base / "home"
            home.mkdir()
            root = base / "control"
            root.mkdir()
            env = {
                k: v for k, v in os.environ.items()
                if k not in trust._AI_ENV
                and not k.startswith("AGORA_")
                and not k.upper().startswith("GIT_")
            }
            env.update(
                HOME=str(home),
                USERPROFILE=str(home),
                XDG_CONFIG_HOME=str(home),
                TERM_PROGRAM="test-shell",
            )
            env[report.HISTORY_ENV] = str(home / "report_history.json")
            env[consent.STORE_ENV] = str(home / "consents.json")

            with patch.dict(os.environ, env, clear=True), \
                 patch.object(Path, "home", return_value=home), \
                 patch.object(handoff, "_restrict_windows_acl"), \
                 patch.object(cli.sandbox, "network_restricted", return_value=False), \
                 patch.object(cli.sandbox, "is_codex_sandbox", return_value=False):
                self._git(root, "init", "-b", "main", "--template=")
                self._git(root, "config", "user.name", "Local fixture")
                self._git(root, "config", "user.email", "fixture@example.invalid")
                (root / ".gitignore").write_text(".agora/\n.venv/\n__pycache__/\n", encoding="utf-8")
                (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
                self._git(root, "add", ".")
                self._git(root, "commit", "-m", "base")
                self._git(root, "remote", "add", "richardjheng", "https://github.com/sample/main-project.git")

                thread = root / ".agora" / "threads" / "20261220-011500-noorigin"
                thread.mkdir(parents=True)
                cli.save_state(thread, {"topic": "No origin test", "parties": {}, "messages": []})
                (thread / "transcript.md").write_text("", encoding="utf-8")
                (thread / "progress.md").write_text("# 工作進度\n", encoding="utf-8")
                (thread / "control.json").write_text('{"stop_requested": false}\n', encoding="utf-8")
                trust.grant(root)

                meta = worktree.prepare(root, "noorigin123456", ["app.py"], thread, worker="antigravity", title="no origin")
                meta["commit_policy"] = "auto_on_check"
                meta["worker"] = "antigravity"
                worktree.save(meta)
                (Path(meta["worktree"]) / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
                Path(meta["commit_message"]).write_text(
                    "Update app value\n\n## 為什麼\nNeed updated value.\n\n"
                    "## 證據\nRun test_app_value: 1 passed.\n\n## 邊界\nOnly app.py.\n\nAgora-Doc: behavior\n",
                    encoding="utf-8",
                )
                worktree.record_doc_submission(meta)
                relay = {
                    **{k: meta.get(k) for k in worktree.FIELDS},
                    "allowed_paths": meta["allowed_paths"],
                    "from": "claude",
                    "worker": "antigravity",
                    "status": "running",
                    "pid": 999999,
                    "pid_started": None,
                    "dispatch_created": True,
                }
                state = cli.load_state(thread)
                state["relay"] = relay
                cli.save_state(thread, state)
                cli.archive_relay(thread, relay)

                with patch.object(cli, "run_task_check", return_value={"exit_code": 0, "status": "ok"}), \
                     patch.object(cli.jobs, "pid_alive", return_value=False), \
                     redirect_stdout(io.StringIO()):
                    cli.main(["--workspace", str(root), "finalize", thread.name, "--dispatch-id", meta["dispatch_id"]])

                saved = worktree.load(meta)
                self.assertEqual(saved["handoff_push"]["status"], "skipped")

                with redirect_stdout(io.StringIO()) as status_out:
                    cli.main(["--workspace", str(root), "status", thread.name])
                self.assertIn("未啟用 handoff", status_out.getvalue())
                self.assertNotIn("推送失敗", status_out.getvalue())

                with redirect_stdout(io.StringIO()) as watch_out:
                    cli.main(["--workspace", str(root), "watch", "--timeout", "0"])
                self.assertIn(saved["commit_sha"], watch_out.getvalue())
                self.assertNotIn("推送失敗", watch_out.getvalue())
                self.assertNotIn("handoff：", watch_out.getvalue())

                self._git(root, "remote", "add", "handoff", "https://github.com/sample/private-handoff.git")
                self._git(root, "config", "--local", handoff._REPO_ID_KEY, "98765")
                res_unauth = handoff.push_dispatch(saved)
                self.assertEqual(res_unauth["status"], "failed")
                self.assertIn("找不到 origin remote", res_unauth["error"])

                now = handoff._now()
                path = handoff._store_path(root)
                records = handoff._read_store(path)
                records[handoff._key(root)] = {
                    "repo_id": 98765,
                    "full_name": "sample/private-handoff",
                    "private": True,
                    "ref_prefix": handoff.REF_PREFIX,
                    "expires_at": (now + timedelta(days=7)).isoformat(),
                    "created_at": now.isoformat(),
                    "created_by": "test",
                    "origin_url": "https://github.com/sample/main-project.git",
                }
                handoff._write_store(path, records)
                res_auth = handoff.auto_push_dispatch(saved)
                self.assertEqual(res_auth["status"], "failed")
                self.assertIn("找不到 origin remote", res_auth["error"])
