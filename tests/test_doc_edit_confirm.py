"""Tests for host-edited commit-message.md attribution, worker confirmation, user adoption, and merge preservation."""

import argparse
import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .test_finalize_worker import use_fake_finalize_launcher
else:
    from test_finalize_worker import use_fake_finalize_launcher

from agoralib import cli, config, merge, trust, worktree

try:
    from ._human_env import isolate_human_environment
    from . import test_worktree as fixtures
except ImportError:
    from _human_env import isolate_human_environment
    import test_worktree as fixtures


class DocEditAndConfirmationTests(unittest.TestCase):
    def setUp(self):
        isolate_human_environment(self)
        fixtures.WorktreeTests.setUp(self)

    task = fixtures.WorktreeTests.task
    message = fixtures.WorktreeTests.message
    modify = fixtures.WorktreeTests.modify

    def _setup_dispatch(self, key="doc1", worker="codex", with_submitted_sha=True):
        config.save(self.root, {
            "parties": {
                "claude": {"enabled": True, "share": 1},
                "codex": {"enabled": True, "share": 1},
                "antigravity": {"enabled": True, "share": 1},
            },
            "check": None,
        })
        trust.grant(self.root)
        cli.save_state(self.thread, {
            "topic": "補寫提交說明測試",
            "parties": {worker: cli.new_party()},
            "messages": [],
        })
        meta = self.task(key)
        meta.update(worker=worker, commands={"check": None}, check_result={"exit_code": 0})
        self.modify(meta)
        self.message(meta)
        if with_submitted_sha:
            worktree.record_doc_submission(meta)
        else:
            worktree.save(meta)
        cli.update_relay(
            self.thread,
            **{k: meta.get(k) for k in worktree.FIELDS},
            allowed_paths=meta["allowed_paths"],
            worker=worker,
            status="stopped",
            rounds=0,
            pid=99999999,
            pid_started=123.0,
        )
        (self.thread / "control.json").write_text(json.dumps({"stop_requested": False}), encoding="utf-8")
        (self.thread / "progress.md").write_text("# 工作進度\n", encoding="utf-8")
        return meta

    def _edit_commit_message(self, meta, new_summary="主持方補寫的摘要"):
        path = Path(meta["commit_message"])
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        lines[0] = new_summary
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _read_meta(self, meta):
        return json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))

    @use_fake_finalize_launcher
    def _finalize_cli(self, key="doc1", **kwargs):
        ns = argparse.Namespace(
            thread=self.thread.name,
            dispatch_id=key,
            accept_preexisting=kwargs.get("accept_preexisting", False),
            doc_exempt=kwargs.get("doc_exempt", False),
            doc_edited_by=kwargs.get("doc_edited_by"),
            doc_adopt=kwargs.get("doc_adopt", False),
            reason=kwargs.get("reason"),
            priority=None,
            priority_reason=None,
            sender=kwargs.get("sender"),
        )
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), patch("sys.stdout", new_callable=io.StringIO) as out:
            with patch.object(cli, "run_task_check", return_value={"exit_code": 0, "output_tail": "OK"}):
                cli.cmd_finalize(cli.Workspace(self.root), ns)
                return out.getvalue()

    def test_unedited_commit_message_commits_normally_without_edit_trailers(self):
        meta = self._setup_dispatch("unedited")
        self._finalize_cli("unedited")
        saved = self._read_meta(meta)
        self.assertEqual(saved["commit_status"], "committed")
        body = worktree.git(Path(saved["worktree"]), "show", "-s", "--format=%B", saved["commit_sha"])
        self.assertNotIn("Agora-Doc-Edited-By:", body)
        self.assertNotIn("Agora-Doc-Confirmed:", body)

    @unittest.skipUnless(os.name == "nt", "requires Windows file sharing")
    def test_dispatch_fixture_cleans_up_after_venv_cache_file_is_unlocked(self):
        meta = self.task("locked_cache")
        cache = Path(meta["worktree"]) / ".venv" / "Lib" / "site-packages" / "__pycache__"
        cache.mkdir(parents=True)
        bytecode = cache / "fixture.pyc"
        bytecode.write_bytes(b"test cache")

        with bytecode.open("rb") as held_file, patch("time.sleep", side_effect=lambda delay: held_file.close()) as sleep:
            self.tmp.cleanup()

        sleep.assert_called()
        self.assertFalse(self.root.exists())

    def test_edited_without_doc_edited_by_is_rejected(self):
        meta = self._setup_dispatch("missing_author")
        self._edit_commit_message(meta)
        with self.assertRaises(SystemExit) as caught:
            self._finalize_cli("missing_author")
        self.assertIn("--doc-edited-by", str(caught.exception))
        saved = self._read_meta(meta)
        self.assertIsNone(saved.get("commit_sha"))

    def test_edited_triggers_worker_confirmation_and_commits_with_trailers(self):
        meta = self._setup_dispatch("confirm_ok", worker="codex")
        self._edit_commit_message(meta, "主持方補寫：修復邊界條件")

        with patch.object(cli, "party_usage", return_value={"remaining_pct": 80.0}), \
                patch.object(cli.sandbox, "network_restricted", return_value=False), \
                patch.object(cli.jobs, "spawn", return_value=54321) as spawn, \
                patch.object(cli.jobs, "pid_started", return_value=999.0):
            out = self._finalize_cli("confirm_ok", doc_edited_by="claude")
        self.assertIn("已續跑原接手方", out)
        spawn.assert_called_once()
        saved = self._read_meta(meta)
        self.assertEqual(saved["commit_status"], "needs_doc_confirmation")
        self.assertEqual(saved["doc_edit"]["by"], "claude")
        self.assertEqual(saved["doc_edit"]["original_sha"], saved["doc_submitted_sha"])

        # Worker runs 1 round and replies 【確認提交說明】
        relay = cli.load_state(self.thread)["relay"]
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(cli, "party_usage", return_value={"remaining_pct": 80.0}), \
                patch.object(cli, "call_party", return_value=("技術主張與測試範圍相符。\n【確認提交說明】", "sess-1", "")), \
                patch.object(cli, "run_task_check", return_value={"exit_code": 0, "output_tail": "OK"}):
            cli.cmd_work(
                cli.Workspace(self.root),
                argparse.Namespace(thread=self.thread.name, dispatch_id="confirm_ok", run_id=relay["run_id"]),
            )
        saved = self._read_meta(meta)
        self.assertEqual(saved["commit_status"], "committed")
        self.assertEqual(saved["doc_confirmation"]["method"], "worker_confirmed")
        self.assertEqual(saved["doc_confirmation"]["status"], "confirmed")
        self.assertEqual(saved["doc_confirmation"]["by"], "codex")
        body = worktree.git(Path(saved["worktree"]), "show", "-s", "--format=%B", saved["commit_sha"])
        self.assertIn("Agora-Doc-Edited-By: claude", body)
        self.assertIn("Agora-Doc-Confirmed: worker", body)

    def test_worker_dispute_stops_without_commit(self):
        meta = self._setup_dispatch("disputed", worker="codex")
        self._edit_commit_message(meta, "主持方補寫：聲稱已跑完整 E2E")

        with patch.object(cli, "party_usage", return_value={"remaining_pct": 80.0}), \
                patch.object(cli.sandbox, "network_restricted", return_value=False), \
                patch.object(cli.jobs, "spawn", return_value=54321), \
                patch.object(cli.jobs, "pid_started", return_value=999.0):
            self._finalize_cli("disputed", doc_edited_by="claude")

        relay = cli.load_state(self.thread)["relay"]
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(cli, "party_usage", return_value={"remaining_pct": 80.0}), \
                patch.object(cli, "call_party", return_value=("【異議】並未執行 E2E，只有單元測試。", "sess-2", "")):
            cli.cmd_work(
                cli.Workspace(self.root),
                argparse.Namespace(thread=self.thread.name, dispatch_id="disputed", run_id=relay["run_id"]),
            )
        saved = self._read_meta(meta)
        self.assertIsNone(saved.get("commit_sha"))
        self.assertEqual(saved["commit_status"], "doc_disputed")
        self.assertEqual(saved["doc_confirmation"]["status"], "disputed")
        self.assertIn("並未執行 E2E", saved["doc_confirmation"]["reason"])
        self.assertEqual(cli.load_state(self.thread)["relay"]["status"], "doc_disputed")

    def test_user_adoption_succeeds_and_ai_adoption_is_rejected(self):
        meta = self._setup_dispatch("adopt1", worker="codex")
        self._edit_commit_message(meta, "主持方補寫：使用者核可版本")

        # AI cannot adopt (--from claude)
        with self.assertRaises(SystemExit) as caught_ai:
            self._finalize_cli("adopt1", doc_edited_by="claude", doc_adopt=True, reason="Claude 代採認", sender="claude")
        self.assertIn("只有使用者", str(caught_ai.exception))

        # AI in AGORA_INVOKED=1 or dispatch env cannot adopt even with --from user
        with patch.dict(os.environ, {cli.NESTED_ENV: "1"}), self.assertRaises(SystemExit) as caught_nested:
            cli.cmd_finalize(
                cli.Workspace(self.root),
                argparse.Namespace(
                    thread=self.thread.name, dispatch_id="adopt1", accept_preexisting=False,
                    doc_exempt=False, doc_edited_by="claude", doc_adopt=True, reason="假冒使用者",
                    priority=None, priority_reason=None, sender="user",
                ),
            )
        self.assertIn("你是被 Agora 呼叫來的", str(caught_nested.exception))

        with patch.dict(os.environ, {cli.NESTED_ENV: "", worktree.DISPATCH_ENV: "adopt1"}), self.assertRaises(SystemExit) as caught_dispatch:
            cli.cmd_finalize(
                cli.Workspace(self.root),
                argparse.Namespace(
                    thread=self.thread.name, dispatch_id="adopt1", accept_preexisting=False,
                    doc_exempt=False, doc_edited_by="claude", doc_adopt=True, reason="假冒使用者",
                    priority=None, priority_reason=None, sender="user",
                ),
            )
        self.assertIn("只有使用者本人", str(caught_dispatch.exception))

        # User adoption succeeds
        self._finalize_cli("adopt1", doc_edited_by="claude", doc_adopt=True, reason="Richard 確認採認", sender="user")
        saved = self._read_meta(meta)
        self.assertEqual(saved["commit_status"], "committed")
        self.assertEqual(saved["doc_confirmation"]["method"], "user_adopted")
        self.assertEqual(saved["doc_confirmation"]["by"], "user")
        self.assertEqual(saved["doc_confirmation"]["reason"], "Richard 確認採認")
        body = worktree.git(Path(saved["worktree"]), "show", "-s", "--format=%B", saved["commit_sha"])
        self.assertIn("Agora-Doc-Edited-By: claude", body)
        self.assertIn("Agora-Doc-Confirmed: user-adopted", body)

    def test_re_editing_after_confirmation_invalidates_old_confirmation(self):
        meta = self._setup_dispatch("reedit", worker="codex")
        self._edit_commit_message(meta, "第一次補寫")
        first_sha = worktree.commit_message_sha(meta)
        meta["doc_edit"] = {
            "by": "claude",
            "original_sha": meta["doc_submitted_sha"],
            "edited_sha": first_sha,
            "time": "2026-12-18 08:00:00",
        }
        meta["doc_confirmation"] = {
            "method": "worker_confirmed",
            "status": "confirmed",
            "by": "codex",
            "reason": "",
            "time": "2026-12-18 08:01:00",
            "original_sha": meta["doc_submitted_sha"],
            "edited_sha": first_sha,
        }
        worktree.save(meta)

        # Edit commit-message.md again after confirmation
        self._edit_commit_message(meta, "確認後又改寫的摘要")
        with self.assertRaises(worktree.DocEditError):
            worktree.finalize(meta, lambda m: {"exit_code": 0})
        with self.assertRaises(worktree.DocConfirmationRequired):
            worktree.finalize(meta, lambda m: {"exit_code": 0}, doc_edited_by="agy")
        saved = self._read_meta(meta)
        self.assertNotIn("doc_confirmation", saved)
        self.assertEqual(saved["commit_status"], "needs_doc_confirmation")
        self.assertEqual(saved["doc_edit"]["by"], "agy")

    def test_legacy_dispatch_without_submitted_sha_and_doc_exempt(self):
        meta = self.setup_legacy = self._setup_dispatch("legacy1", with_submitted_sha=False)
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            worktree.finalize(meta, lambda m: {"exit_code": 0})
        self.assertEqual(out.getvalue(), "")
        saved = self._read_meta(meta)
        self.assertEqual(saved["commit_status"], "committed")

        meta_with_flag = self._setup_dispatch("legacy2", with_submitted_sha=False)
        with patch("sys.stdout", new_callable=io.StringIO) as out2:
            worktree.finalize(meta_with_flag, lambda m: {"exit_code": 0}, doc_edited_by="claude")
        self.assertIn("舊分派未記錄", out2.getvalue())
        self.assertEqual(self._read_meta(meta_with_flag)["commit_status"], "committed")

        meta2 = self._setup_dispatch("exempt1")
        Path(meta2["commit_message"]).write_text("incomplete", encoding="utf-8")
        self._finalize_cli("exempt1", doc_exempt=True, reason="緊急例外")
        saved2 = self._read_meta(meta2)
        self.assertEqual(saved2["commit_status"], "committed")
        body2 = worktree.git(Path(saved2["worktree"]), "show", "-s", "--format=%B", saved2["commit_sha"])
        self.assertIn("Agora-Doc-Exempt: 緊急例外", body2)

    def test_merge_preserves_doc_edited_by_and_confirmed_trailers(self):
        meta = self._setup_dispatch("merge1", worker="codex")
        self._edit_commit_message(meta, "主持方補寫：合併保留測試")
        self._finalize_cli("merge1", doc_edited_by="claude", doc_adopt=True, reason="使用者採認", sender="user")
        saved = self._read_meta(meta)
        cli.update_relay(
            self.thread,
            **{k: saved.get(k) for k in worktree.FIELDS},
            allowed_paths=saved["allowed_paths"],
            worker="codex",
            status="done",
            pid=99999999,
            pid_started=123.0,
        )
        res = merge.merge_dispatch(
            cli.Workspace(self.root),
            self.thread,
            dispatch_id="merge1",
            run_check=lambda root: {"exit_code": 0, "output_tail": "OK"},
        )
        self.assertTrue(res["ok"])
        merge_msg = worktree.git(self.root, "log", "-1", "--format=%B", res["merge_sha"])
        self.assertIn("Agora-Doc-Edited-By: claude", merge_msg)
        self.assertIn("Agora-Doc-Confirmed: user-adopted", merge_msg)
        self.assertIn("提交說明補寫：claude（確認：user-adopted；理由：使用者採認）", merge_msg)


if __name__ == "__main__":
    unittest.main()
