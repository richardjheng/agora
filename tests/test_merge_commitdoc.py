"""Focused tests for merge commit message consolidation and merge_record tree SHA."""

from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from agoralib import cli, commitdoc, config, merge, worktree

try:
    from . import test_merge as merge_fixtures
except ImportError:
    import test_merge as merge_fixtures


class MergeCommitDocTests(merge_fixtures.MergeTestBase):
    def assert_merge_document(self, message, meta, paths, kind):
        rules = config.commit_doc_settings({"mode": "enforce"})
        self.assertEqual(commitdoc.check(message, paths, rules), [])
        parsed = commitdoc.parse(message)
        self.assertEqual(parsed["doc_trailers"], [kind])
        self.assertEqual(
            message.strip().rsplit("\n\n", 1)[-1].splitlines(),
            [
                f"Agora-Dispatch: {meta['dispatch_id']}",
                f"Agora-Branch: {meta['branch']}",
                f"Agora-Commit: {meta['commit_sha']}",
                f"Agora-Doc: {kind}",
            ],
        )
        return parsed["sections"]

    def test_merge_message_consolidates_english_sections_and_records_tree(self):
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
        self.assert_merge_document(merge_msg, meta2, ["app.py"], "behavior")

        updated = self.read_meta(meta2)
        mr = updated["merge_record"]
        self.assertEqual(mr["merge_sha"], merge_sha)
        expected_merge_tree = worktree.git(self.root, "rev-parse", f"{merge_sha}^{{tree}}")
        self.assertEqual(mr["merge_tree_sha"], expected_merge_tree)
        self.assertTrue(mr["check_passed"])

        approval_msg = merge.build_merge_message(
            "既有失敗與提交說明例外",
            "claude",
            self.thread.name,
            {
                **meta,
                "preexisting_approval": {"by": "claude", "reason": "既有 flaky"},
                "doc_exemption": {"by": "claude", "reason": "緊急修補"},
            },
            root=self.root,
        )
        sections = self.assert_merge_document(approval_msg, meta, ["app.py"], "behavior")
        self.assertIn("已核准既有失敗：既有 flaky（核准者：claude）", sections["evidence"])
        self.assertIn("提交說明例外：緊急修補（核准者：claude）", sections["evidence"])

    def test_merge_message_preserves_chinese_sections_and_normalizes_doc_trailer(self):
        meta = {
            "dispatch_id": "dd11223344556677889900aabbccddee",
            "branch": "codex/update-docs",
            "commit_sha": "a" * 40,
        }
        source_body = (
            "補充操作手冊\n\n"
            "## 為什麼\n讓維護者知道回滾方式。\n\n"
            "## 證據\n已核對操作手冊中的回滾步驟。\n\n"
            "## 邊界\nRollback: 還原手冊的變更。\n"
        )
        for source_trailers, expected in (
            ("Agora-Doc: docs-only\n", "docs-only"),
            ("Agora-Doc: invalid\n", "behavior"),
            ("Agora-Doc: docs-only\nAgora-Doc: docs-only\n", "behavior"),
        ):
            with self.subTest(source_trailers=source_trailers):
                git_results = [
                    CompletedProcess([], 0, source_body + "\n" + source_trailers),
                    CompletedProcess([], 0, "b" * 40 + "\n"),
                ]
                with patch.object(merge, "_git_run", side_effect=git_results):
                    message = merge.build_merge_message(
                        "補充操作手冊", "codex", "docs-thread", meta, root=self.root,
                    )
                sections = self.assert_merge_document(message, meta, ["docs/guide.md"], expected)
                self.assertEqual(sections["why"], "讓維護者知道回滾方式。")
                self.assertTrue(sections["evidence"].startswith("已核對操作手冊中的回滾步驟。"))
                self.assertEqual(sections["boundaries"], "Rollback: 還原手冊的變更。")

    def test_legacy_dispatch_without_three_sections_does_not_block_merge(self):
        self.configure_parties()
        cli.save_state(self.thread, {"topic": "舊格式相容", "parties": {}, "messages": []})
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
        sections = self.assert_merge_document(merge_msg, meta, ["app.py"], "behavior")
        self.assertIn("舊格式相容", sections["why"])
        self.assertIn("原提交未採用三段格式", sections["why"])
        self.assertIn("Legacy single-line summary", sections["why"])
        commit_sha = meta["commit_sha"]
        commit_tree = worktree.git(self.root, "rev-parse", f"{commit_sha}^{{tree}}")
        self.assertIn(f"commit {commit_sha}／tree {commit_tree}", sections["evidence"])
        self.assertIn("驗證結果摘要：exit=0", sections["evidence"])
        self.assertIn("merge_record", sections["evidence"])
        self.assertIn("原分支相對分派 base 的變更", sections["boundaries"])
        self.assertIn("revert", sections["boundaries"])
