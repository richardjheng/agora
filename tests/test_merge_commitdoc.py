"""Focused tests for merge commit message consolidation and merge_record tree SHA."""

import json
import unittest
from pathlib import Path

from agoralib import cli, merge, worktree

try:
    from . import test_merge as merge_fixtures
except ImportError:
    import test_merge as merge_fixtures


class MergeCommitDocTests(merge_fixtures.MergeTestBase):
    def test_merge_message_consolidates_zh_and_en_sections_and_records_tree(self):
        self.configure_parties()
        en_msg = (
            "Implement commit-check\n\n"
            "## Why\nAdd standalone check.\n\n"
            "## Evidence\nRan test_commitdoc.\n\n"
            "## Boundaries\nCLI and commitdoc only.\n\n"
            "Agora-Doc: behavior\n"
        )
        meta = self.make_committed_dispatch(
            dispatch_id="aa11223344556677889900aabbccddee",
            title="英語三段測試",
        )
        # Replace commit message with English three-section message via a fresh dispatch
        meta2 = worktree.prepare(
            self.root,
            "bb11223344556677889900aabbccddee",
            ["app.py"],
            self.thread,
            worker="codex",
            title="英語三段彙整",
        )
        meta2["worker"] = "codex"
        worktree.save(meta2)
        self.modify(meta2, "app.py", "VALUE = 3\n")
        Path(meta2["commit_message"]).write_text(en_msg, encoding="utf-8")
        worktree.finalize(meta2, lambda m: {"exit_code": 0, "output_tail": "Ran 2 tests in 0.01s\nOK"})
        meta2 = self.read_meta(meta2)
        commit_sha = meta2["commit_sha"]
        commit_tree = worktree.git(self.root, "rev-parse", f"{commit_sha}^{{tree}}")

        result = merge.merge_dispatch(
            cli.Workspace(self.root),
            self.thread,
            dispatch_id=meta2["dispatch_id"],
            run_check=lambda r: {"exit_code": 0, "output_tail": "Ran 3 tests in 0.01s\nOK"},
        )
        self.assertTrue(result["ok"])
        merge_sha = result["merge_sha"]
        self.assertEqual(worktree.git(self.root, "rev-parse", "HEAD"), merge_sha)

        merge_msg = worktree.git(self.root, "log", "-1", "--format=%B", merge_sha)
        self.assertIn("合併：英語三段測試（Codex）", merge_msg)
        self.assertIn("## 為什麼\nAdd standalone check.", merge_msg)
        self.assertIn("## 證據\nRan test_commitdoc.", merge_msg)
        self.assertIn("## 邊界\nCLI and commitdoc only.", merge_msg)
        self.assertIn(f"commit {commit_sha}／tree {commit_tree}", merge_msg)
        self.assertIn("整合驗證將在合併結果上執行，結果記錄於分派 manifest 的 merge_record", merge_msg)
        self.assertIn(f"Agora-Commit: {commit_sha}", merge_msg)

        updated = self.read_meta(meta2)
        mr = updated["merge_record"]
        self.assertEqual(mr["merge_sha"], merge_sha)
        expected_merge_tree = worktree.git(self.root, "rev-parse", f"{merge_sha}^{{tree}}")
        self.assertEqual(mr["merge_tree_sha"], expected_merge_tree)
        self.assertTrue(mr["check_passed"])

        # Also verify Chinese dispatch message + preexisting/doc_exemption formatting
        zh_msg = merge.build_merge_message(
            "中文三段",
            "claude",
            self.thread.name,
            {
                **meta,
                "preexisting_approval": {"by": "claude", "reason": "既有 flaky"},
                "doc_exemption": {"by": "claude", "reason": "緊急修補"},
            },
            root=self.root,
        )
        self.assertIn("## 為什麼", zh_msg)
        self.assertIn("已核准既有失敗：既有 flaky（核准者：claude）", zh_msg)
        self.assertIn("提交說明例外：緊急修補（核准者：claude）", zh_msg)
        self.assertIn(f"Agora-Commit: {meta['commit_sha']}", zh_msg)

    def test_legacy_dispatch_without_three_sections_does_not_block_merge(self):
        self.configure_parties()
        meta = worktree.prepare(
            self.root,
            "cc11223344556677889900aabbccddee",
            ["app.py"],
            self.thread,
            worker="antigravity",
            title="舊格式相容",
        )
        meta["worker"] = "antigravity"
        worktree.save(meta)
        self.modify(meta, "app.py", "VALUE = 4\n")
        Path(meta["commit_message"]).write_text("Legacy single-line summary\n", encoding="utf-8")
        # Legacy manifest without commit_doc -> only warns, still commits
        meta.pop("commit_doc", None)
        worktree.save(meta)
        worktree.finalize(meta, lambda m: {"exit_code": 0, "output_tail": "Ran 1 test in 0.01s\nOK"})
        meta = self.read_meta(meta)

        result = merge.merge_dispatch(
            cli.Workspace(self.root),
            self.thread,
            dispatch_id=meta["dispatch_id"],
            run_check=lambda r: {"exit_code": 0, "output_tail": "Ran 1 test in 0.01s\nOK"},
        )
        self.assertTrue(result["ok"])
        merge_msg = worktree.git(self.root, "log", "-1", "--format=%B", result["merge_sha"])
        self.assertIn("原提交未採用三段格式", merge_msg)
        self.assertIn("驗證結果摘要：exit=0", merge_msg)
        self.assertIn(f"Agora-Commit: {meta['commit_sha']}", merge_msg)
