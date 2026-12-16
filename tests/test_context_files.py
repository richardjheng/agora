"""Tests for protected `context_files` snapshot copy, preflight, finalize restoration, and merge cleanup."""

import argparse
import hashlib
import json
import os
import stat
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from agoralib import cli, config, merge, worktree

try:
    from . import test_worktree as fixtures
except ImportError:
    import test_worktree as fixtures


class ContextFilesConfigTests(unittest.TestCase):
    def test_locked_keys_includes_context_files(self):
        self.assertIn("context_files", cli.LOCKED_KEYS)
        self.assertIn("context_files", cli.GUARDED_KEYS)

    def test_rejects_absolute_dotdot_forbidden_dirs_and_secrets(self):
        invalid = [
            (["/etc/passwd"], "絕對路徑"),
            (["C:/temp/a.md"], "絕對路徑"),
            (["\\\\server\\share\\a.md"], "絕對路徑"),
            (["../outside.md"], "'..'"),
            (["docs/../../outside.md"], "'..'"),
            ([".git/config"], ".git"),
            ([".agora/config.json"], ".agora"),
            ([".venv/pyvenv.cfg"], ".venv"),
            (["venv/pyvenv.cfg"], "venv"),
            ([".env"], "機密檔"),
            (["config/.env.local"], "機密檔"),
            (["secret.key"], "機密檔"),
            (["docs/*.md"], "萬用字元"),
        ]
        for value, pattern in invalid:
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, pattern):
                    config.context_files_setting(value)

    def test_normalizes_valid_relative_paths(self):
        result = config.context_files_setting(["./TODO.md", "skills\\zhanlu\\", "TODO.md", "docs/context-index.md"])
        self.assertEqual(result, ["TODO.md", "skills/zhanlu", "docs/context-index.md"])


class ContextFilesWorktreeTests(unittest.TestCase):
    setUp = fixtures.WorktreeTests.setUp
    task = fixtures.WorktreeTests.task
    message = fixtures.WorktreeTests.message
    modify = fixtures.WorktreeTests.modify
    venv = fixtures.WorktreeTests.venv

    def _configure_context(self, entries):
        data = config.load(self.root)
        data["context_files"] = entries
        config.save(self.root, data)

    def _add_gitignore(self, *lines):
        gi = self.root / ".gitignore"
        existing = gi.read_text(encoding="utf-8")
        gi.write_text(existing + "\n".join(lines) + "\n", encoding="utf-8")
        worktree.git(self.root, "add", ".gitignore")
        worktree.git(self.root, "commit", "-m", "update gitignore")

    def _create_ignored_context(self):
        self._add_gitignore("TODO.md", "context-index.md", "skills/")
        (self.root / "TODO.md").write_text("- [ ] item 1\n", encoding="utf-8")
        (self.root / "context-index.md").write_text("# Index\n", encoding="utf-8")
        (self.root / "skills" / "sub").mkdir(parents=True)
        (self.root / "skills" / "sub" / "guide.md").write_text("See ../../context-index.md\n", encoding="utf-8")

    def test_preflight_rejects_missing_tracked_unignored_and_allow_overlap(self):
        self._add_gitignore("missing.md", "tracked.md", "ignored.md", "skills/")
        (self.root / "tracked.md").write_text("tracked\n", encoding="utf-8")
        worktree.git(self.root, "add", "-f", "tracked.md")
        worktree.git(self.root, "commit", "-m", "track file")
        (self.root / "unignored.md").write_text("unignored\n", encoding="utf-8")
        (self.root / "ignored.md").write_text("ignored\n", encoding="utf-8")
        (self.root / "skills").mkdir()
        (self.root / "skills" / "a.md").write_text("skill\n", encoding="utf-8")

        with self.assertRaisesRegex(worktree.WorktreeError, r"missing\.md.*不存在"):
            worktree.preflight_context_files(self.root, ["missing.md"], ["app.py"])

        with self.assertRaisesRegex(worktree.WorktreeError, r"tracked\.md.*已被 git 追蹤"):
            worktree.preflight_context_files(self.root, ["tracked.md"], ["app.py"])

        with self.assertRaisesRegex(worktree.WorktreeError, r"unignored\.md.*未被 git 忽略"):
            worktree.preflight_context_files(self.root, ["unignored.md"], ["app.py"])

        with self.assertRaisesRegex(worktree.WorktreeError, r"ignored\.md.*重疊"):
            worktree.preflight_context_files(self.root, ["ignored.md"], ["ignored.md"])

        with self.assertRaisesRegex(worktree.WorktreeError, r"skills.*重疊"):
            worktree.preflight_context_files(self.root, ["skills"], ["skills/**"])

    def test_copy_preserves_structure_readonly_relative_paths_and_rules_digest(self):
        self._create_ignored_context()
        self._configure_context(["TODO.md", "context-index.md", "skills"])

        meta = self.task("ctx-copy")
        target = Path(meta["worktree"])
        guide = target / "skills" / "sub" / "guide.md"
        index = target / "context-index.md"
        todo = target / "TODO.md"

        self.assertTrue(guide.is_file())
        self.assertTrue(index.is_file())
        self.assertTrue(todo.is_file())
        # Relative reference from skills/sub/guide.md -> ../../context-index.md resolves inside worktree.
        self.assertEqual((guide.parent / "../../context-index.md").resolve(), index.resolve())

        for copied in (todo, index, guide):
            self.assertFalse(copied.stat().st_mode & stat.S_IWRITE)

        expected_sha = hashlib.sha256((self.root / "TODO.md").read_bytes()).hexdigest()
        self.assertEqual(meta["context_files"]["TODO.md"], expected_sha)
        self.assertIn("skills/sub/guide.md", meta["context_files"])

        digest_before = worktree.rules_digest(meta)
        meta["context_files"]["TODO.md"] = "0" * 64
        digest_after = worktree.rules_digest(meta)
        self.assertNotEqual(digest_before, digest_after)

        # Invalidation of awaiting_acceptance when context snapshot changes.
        meta["context_files"]["TODO.md"] = expected_sha
        meta["commit_policy"] = "user_approved"
        meta["commit_status"] = "awaiting_acceptance"
        meta["checked_tree"] = "dummy"
        meta["checked_rules_sha256"] = worktree.rules_digest(meta)
        meta["context_files"]["TODO.md"] = "0" * 64
        with self.assertRaisesRegex(worktree.WorktreeError, "凍結的提交或驗證規則已改變"):
            worktree.accept(meta, sender="user", instruction="ok")

    def test_context_files_excluded_from_checked_paths_and_commit(self):
        self._create_ignored_context()
        self._configure_context(["TODO.md", "context-index.md", "skills"])

        meta = self.task("ctx-commit")
        target = Path(meta["worktree"])
        self.modify(meta, "app.py", "VALUE = 2\n")
        # Even if a worker force-stages a context file, checked_paths / task_tree must exclude it.
        worktree.git(target, "add", "-f", "TODO.md")
        paths = worktree.checked_paths(meta)
        self.assertEqual(paths, ["app.py"])
        self.message(meta)
        self.venv(meta)
        meta = worktree.finalize(meta, lambda m: {"exit_code": 0})
        self.assertEqual(meta["commit_status"], "committed")
        committed = set(worktree.git(target, "ls-tree", "-r", "--name-only", meta["commit_sha"]).splitlines())
        self.assertIn("app.py", committed)
        self.assertNotIn("TODO.md", committed)
        self.assertNotIn("skills/sub/guide.md", committed)

    def test_finalize_restores_modified_and_deleted_context_files_and_records(self):
        self._create_ignored_context()
        self._configure_context(["TODO.md", "context-index.md", "skills"])
        (self.thread / "progress.md").write_text("# Progress\n", encoding="utf-8")

        meta = self.task("ctx-restore")
        target = Path(meta["worktree"])
        orig_todo = (self.root / "TODO.md").read_bytes()
        orig_guide = (self.root / "skills" / "sub" / "guide.md").read_bytes()

        # Modify TODO.md and delete skills/sub/guide.md inside worktree.
        todo = target / "TODO.md"
        worktree.set_writable(todo)
        todo.write_text("tampered\n", encoding="utf-8")
        guide = target / "skills" / "sub" / "guide.md"
        worktree.set_writable(guide)
        guide.unlink()

        self.modify(meta, "app.py", "VALUE = 2\n")
        self.message(meta)
        self.venv(meta)
        meta = worktree.finalize(meta, lambda m: {"exit_code": 0})

        self.assertEqual(meta["commit_status"], "committed")
        self.assertEqual(todo.read_bytes(), orig_todo)
        self.assertEqual(guide.read_bytes(), orig_guide)
        self.assertFalse(todo.stat().st_mode & stat.S_IWRITE)
        self.assertFalse(guide.stat().st_mode & stat.S_IWRITE)

        restored_paths = {item["path"]: item["status"] for item in meta.get("context_restorations") or []}
        self.assertEqual(restored_paths, {"TODO.md": "modified", "skills/sub/guide.md": "deleted"})
        progress_text = (self.thread / "progress.md").read_text(encoding="utf-8")
        self.assertIn("TODO.md", progress_text)
        self.assertIn("skills/sub/guide.md", progress_text)

    def test_merge_classify_allows_matching_context_files_and_blocks_mismatched(self):
        self._create_ignored_context()
        self._configure_context(["TODO.md", "context-index.md", "skills"])

        meta = self.task("ctx-merge")
        target = Path(meta["worktree"])
        classified = merge.classify_worktree_files(target, meta)
        self.assertEqual(classified["blocking"], [])
        self.assertEqual(
            sorted(classified["rebuildable"]),
            ["TODO.md", "context-index.md", "skills/sub/guide.md"],
        )

        # Cleanup removes read-only context files without PermissionError on Windows.
        self.modify(meta, "app.py", "VALUE = 2\n")
        self.message(meta)
        self.venv(meta)
        meta = worktree.finalize(meta, lambda m: {"exit_code": 0})
        worktree.git(self.root, "merge", "--no-ff", "-m", "merge", meta["branch"])
        rec = merge.cleanup_dispatch(self.root, self.thread, meta)
        self.assertEqual(rec["status"], "cleaned")
        self.assertFalse(target.exists())

    def test_merge_classify_blocks_mismatched_context_file(self):
        self._create_ignored_context()
        self._configure_context(["TODO.md"])
        meta = self.task("ctx-mismatch")
        target = Path(meta["worktree"])
        todo = target / "TODO.md"
        worktree.set_writable(todo)
        todo.write_text("tampered\n", encoding="utf-8")
        classified = merge.classify_worktree_files(target, meta)
        self.assertEqual(classified["blocking"], ["TODO.md"])

    def test_resume_re_preflights_and_recopies_context_files(self):
        self._create_ignored_context()
        config.save(self.root, {
            "parties": {"claude": {"enabled": True, "share": 1}, "codex": {"enabled": True, "share": 1}},
            "context_files": ["TODO.md", "skills"],
        })
        meta = worktree.prepare(
            self.root, "ctx-resume", ["app.py"], self.thread,
            worker="codex", commands={"context_files": ["TODO.md", "skills"]},
        )
        meta["worker"] = "codex"
        worktree.save(meta)
        state = cli.load_state(self.thread)
        state["relay"] = {
            "dispatch_id": meta["dispatch_id"],
            "worker": "codex",
            "from": "claude",
            "status": "stopped",
            "rounds": 1,
            "worktree": meta["worktree"],
            "control_root": meta["control_root"],
            "manifest": meta["manifest"],
            "commit_message": meta["commit_message"],
            "branch": meta["branch"],
            "base_sha": meta["base_sha"],
            "allowed_paths": meta["allowed_paths"],
            "pid": 999999,
            "pid_started": 1.0,
            "frozen": True,
        }
        cli.save_state(self.thread, state)
        (self.thread / "control.json").write_text('{"stop_requested": false}', encoding="utf-8")

        # 1. Resume with --allow overlapping context_files must fail preflight.
        ws = cli.Workspace(self.root)
        bad_args = argparse.Namespace(
            thread=self.thread.name, sender="claude", resume=meta["dispatch_id"],
            allow=["TODO.md"], reason="expand", to=None, message=None, file=None,
            user_override=False, subagents=None, priority=None, priority_reason=None,
            dispatch_id=None, name=None, from_summary=False, session=None,
            tier=None, model=None, effort=None,
        )
        with patch.object(cli.jobs, "pid_alive", return_value=False):
            with self.assertRaises(SystemExit) as caught:
                cli._cmd_resume_locked(ws, bad_args)
        self.assertIn("TODO.md", str(caught.exception))

        # 2. Update TODO.md in main workspace and resume -> worktree gets updated read-only copy.
        (self.root / "TODO.md").write_bytes(b"- [x] updated\n")
        good_args = argparse.Namespace(
            thread=self.thread.name, sender="claude", resume=meta["dispatch_id"],
            allow=None, reason="", to=None, message="continue", file=None,
            user_override=False, subagents=None, priority=None, priority_reason=None,
            dispatch_id=None, name=None, from_summary=False, session=None,
            tier=None, model=None, effort=None,
        )
        with patch.object(cli.jobs, "pid_alive", return_value=False), \
             patch.object(cli, "party_usage", return_value={"remaining": 90}), \
             patch.object(cli.shares, "eligible", return_value=True), \
             patch.object(cli.jobs, "spawn", return_value=12345), \
             patch.object(cli.jobs, "pid_started", return_value=1.0):
            cli._cmd_resume_locked(ws, good_args)

        target_todo = Path(meta["worktree"]) / "TODO.md"
        self.assertEqual(target_todo.read_text(encoding="utf-8"), "- [x] updated\n")
        self.assertFalse(target_todo.stat().st_mode & stat.S_IWRITE)
        reloaded = worktree.load({"manifest": meta["manifest"], **{k: meta[k] for k in ("dispatch_id", "branch", "base_sha", "worktree", "control_root", "commit_message", "allowed_paths")}})
        self.assertEqual(
            reloaded["context_files"]["TODO.md"],
            hashlib.sha256(b"- [x] updated\n").hexdigest(),
        )


if __name__ == "__main__":
    unittest.main()
