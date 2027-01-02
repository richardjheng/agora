import argparse
import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

if __package__:
    from .test_finalize_worker import use_fake_finalize_launcher
else:
    from test_finalize_worker import use_fake_finalize_launcher

from agoralib import cli, config, merge, trust, worktree

try:
    from ._human_env import isolate_human_environment
    from . import test_finalize as fixtures
    from . import test_resume as resume_fixtures
    from . import test_worktree as worktree_fixtures
except ImportError:
    from _human_env import isolate_human_environment
    import test_finalize as fixtures
    import test_resume as resume_fixtures
    import test_worktree as worktree_fixtures


class CommitPolicyTests(unittest.TestCase):
    def setUp(self):
        isolate_human_environment(self)
        fixtures.FinalizeTests.setUp(self)

    task = fixtures.FinalizeTests.task
    message = fixtures.FinalizeTests.message
    modify = fixtures.FinalizeTests.modify
    retained = fixtures.FinalizeTests.retained
    control = fixtures.FinalizeTests.control
    read_meta = fixtures.FinalizeTests.read_meta
    finalize = fixtures.FinalizeTests.finalize
    assign_task = worktree_fixtures.WorktreeTests.assign_task
    resume_call = resume_fixtures.ResumeTests.resume_call

    def pending(self, key="one"):
        config.save(self.root, {"commit_policy": "user_approved"})
        meta = self.retained(key)
        self.finalize(check=lambda _: {"exit_code": 0, "output_tail": "=== 12 passed in 1.00s ==="})
        return self.read_meta(meta)

    def accept(self, meta, *, claim=False):
        args = argparse.Namespace(thread=self.thread.name, dispatch_id=meta["dispatch_id"],
                                  sender="user", instruction="請提交這筆成果", claim=claim)
        cli.cmd_accept(cli.Workspace(self.root), args)
        return self.read_meta(meta)

    def test_waits_for_acceptance_and_merge_then_sees_commit(self):
        meta = self.pending()
        self.assertEqual(meta["commit_status"], "awaiting_acceptance")
        self.assertIsNone(meta["commit_sha"])
        with self.assertRaisesRegex(merge.MergeError, "agora accept"):
            merge.merge_dispatch(cli.Workspace(self.root), self.thread, meta["dispatch_id"])
        accepted = self.accept(meta)
        self.assertEqual(accepted["commit_status"], "committed")
        self.assertEqual(accepted["acceptance"]["instruction"], "請提交這筆成果")
        body = worktree.git(Path(meta["worktree"]), "show", "-s", "--format=%B", "HEAD")
        self.assertIn("Agora-Accepted-By: user", body)
        self.assertIn("Agora-Check-Summary: exit=0；12 passed", body)
        self.assertEqual(cli.current_relay(self.thread)["status"], "done")

    def test_rules_frozen_and_legacy_only_warns(self):
        config.save(self.root, {"commit_doc": {"mode": "enforce"}, "commit_policy": "user_approved"})
        meta = self.retained()
        config.save(self.root, {"commit_doc": {"mode": "off"}, "commit_policy": "auto_on_check"})
        Path(meta["commit_message"]).write_text("Incomplete\n", encoding="utf-8")
        check = Mock(return_value={"exit_code": 0})
        with patch.object(cli, "record_report_event") as report, self.assertRaisesRegex(SystemExit, "提交說明"):
            self.finalize(check=check)
        check.assert_not_called()
        report.assert_not_called()
        self.assertEqual(self.read_meta(meta)["commit_status"], "needs_doc")
        self.message(meta)
        self.finalize()
        self.assertEqual(self.read_meta(meta)["commit_status"], "awaiting_acceptance")

        legacy = self.retained("legacy")
        for key in ("commit_doc", "commit_policy"):
            legacy.pop(key)
        worktree.save(legacy)
        Path(legacy["commit_message"]).write_text("Legacy summary\n", encoding="utf-8")
        with patch("builtins.print") as warning:
            worktree.finalize(legacy, check)
        warning.assert_called_once()
        self.assertEqual(legacy["commit_status"], "committed")

    def test_rejects_changed_tree_message_rules_and_reverification(self):
        meta = self.pending()
        self.modify(meta, text="VALUE = 3\n")
        with self.assertRaisesRegex(SystemExit, "checked_tree"):
            self.accept(meta)
        self.modify(meta)
        Path(meta["commit_message"]).write_text("Incomplete\n", encoding="utf-8")
        with self.assertRaisesRegex(SystemExit, "提交說明"):
            self.accept(meta)
        self.assertEqual(self.read_meta(meta)["commit_status"], "awaiting_acceptance")
        self.message(meta)
        changed = self.read_meta(meta)
        changed["commands"]["check"] = ["other-check"]
        worktree.save(changed)
        with self.assertRaisesRegex(SystemExit, "規則已改變"):
            self.accept(meta)
        self.assertEqual(self.read_meta(meta)["commit_status"], "pending")
        cfg = config.load(self.root)
        cfg["check"] = ["other-check"]
        config.save(self.root, cfg)
        trust.grant(self.root)
        self.finalize()
        cli.invalidate_manual_acceptance(self.read_meta(meta))
        with self.assertRaisesRegex(SystemExit, "awaiting_acceptance"):
            self.accept(meta)

    @use_fake_finalize_launcher
    def test_host_only_guards_and_doc_exemption(self):
        meta = self.pending()
        for env in (
            {cli.NESTED_ENV: "1"},
            {worktree.DISPATCH_ENV: meta["dispatch_id"]},
            {"CLAUDECODE": "1"},
            {"CODEX_THREAD_ID": "test-thread"},
            {"TERM_PROGRAM": "codex"},
        ):
            with self.subTest(marker=next(iter(env))), patch.dict(os.environ, env), \
                    self.assertRaisesRegex(SystemExit, "只有使用者"):
                self.accept(meta)
        config.save(self.root, {"commit_policy": "auto_on_check"})
        meta = self.retained("exempt")
        Path(meta["commit_message"]).write_text("Short explanation\n", encoding="utf-8")
        args = argparse.Namespace(thread=self.thread.name, dispatch_id="exempt", doc_exempt=True, sender="codex")
        with self.assertRaisesRegex(SystemExit, "--reason"):
            cli.cmd_finalize(cli.Workspace(self.root), args)
        args.reason = "已核對這筆例外"
        with patch.dict(os.environ, {worktree.DISPATCH_ENV: "exempt"}), self.assertRaisesRegex(SystemExit, "只有使用者"):
            cli.cmd_finalize(cli.Workspace(self.root), args)
        with patch.object(cli, "run_task_check", return_value={"exit_code": 0}):
            cli.cmd_finalize(cli.Workspace(self.root), args)
        self.assertEqual(self.read_meta(meta)["doc_exemption"]["reason"], args.reason)
        body = worktree.git(Path(meta["worktree"]), "show", "-s", "--format=%B", "HEAD")
        self.assertIn("Agora-Doc-Exempt: " + args.reason, body)

    def test_resume_invalidates_pending_acceptance(self):
        meta = self.pending()
        self.resume_call(cli.Workspace(self.root), meta["dispatch_id"])
        pending = self.read_meta(meta)
        self.assertEqual(pending["commit_status"], "pending")
        self.assertNotIn("checked_rules_sha256", pending)
        with self.assertRaisesRegex(worktree.WorktreeError, "awaiting_acceptance"):
            worktree.accept(pending, sender="user", instruction="請提交")

    def repair_docs(self, *, repair=False, max_rounds=3):
        ws, relay = self.assign_task()
        meta = worktree.load(relay)
        self.modify(meta)
        prompts = []

        def worker(party, prompt, *args, **kwargs):
            prompts.append(prompt)
            if len(prompts) == 2 and repair:
                self.message(meta)
            return "【工作完成】", "session", "ok"

        check = Mock(return_value={"exit_code": 0})
        with patch.object(cli, "MAX_WORK_ROUNDS", max_rounds), \
                patch.object(cli, "party_usage", return_value={"remaining_pct": 80}), \
                patch.object(worktree, "setup_environment"), \
                patch.object(cli.targeted, "resolve_runner"), \
                patch.object(cli, "call_party", side_effect=worker), \
                patch.object(cli, "run_task_check", check), \
                patch.object(cli, "record_report_event") as report:
            cli.cmd_work(ws, argparse.Namespace(thread=self.thread.name, dispatch_id=relay["dispatch_id"]))
        report.assert_not_called()
        return self.read_meta(meta), prompts, check

    def test_worker_has_only_one_document_repair_attempt(self):
        meta, prompts, check = self.repair_docs()
        self.assertEqual(meta["commit_status"], "needs_doc")
        self.assertEqual(len(prompts), 2)
        self.assertIn("提交說明補寫", prompts[1])
        self.assertIn("evidence", prompts[1])
        check.assert_not_called()

    def test_worker_checks_after_successful_document_repair(self):
        meta, prompts, check = self.repair_docs(repair=True)
        self.assertEqual(meta["commit_status"], "committed")
        self.assertEqual(len(prompts), 2)
        check.assert_called_once()

    def test_worker_does_not_repair_beyond_round_limit(self):
        meta, prompts, check = self.repair_docs(max_rounds=1)
        self.assertEqual(meta["commit_status"], "needs_doc")
        self.assertEqual(len(prompts), 1)
        check.assert_not_called()

    def test_claim_requires_matching_parent_tree_branch_and_message(self):
        meta = self.pending()
        target = Path(meta["worktree"])
        worktree.git(target, "add", "app.py")
        worktree.git(target, "commit", "-m", "Incomplete")
        with self.assertRaisesRegex(SystemExit, "提交說明"):
            self.accept(meta, claim=True)
        with self.assertRaisesRegex(worktree.WorktreeError, "HEAD 已改變"):
            worktree.validate(meta)
        worktree.git(target, "commit", "--amend", "-F", meta["commit_message"])
        head = worktree.git(target, "rev-parse", "HEAD")
        worktree.git(target, "checkout", "--detach", head)
        with self.assertRaisesRegex(SystemExit, "branch|symbolic-ref"):
            self.accept(meta, claim=True)
        worktree.git(target, "checkout", meta["branch"])
        self.modify(meta, text="VALUE = 3\n")
        worktree.git(target, "commit", "-am", "Wrong parent")
        with self.assertRaisesRegex(SystemExit, "parent"):
            self.accept(meta, claim=True)
        worktree.git(target, "reset", "--soft", meta["base_sha"])
        worktree.git(target, "commit", "-F", meta["commit_message"])
        with self.assertRaisesRegex(SystemExit, "tree"):
            self.accept(meta, claim=True)
        worktree.git(target, "reset", "--hard", head)
        accepted = self.accept(meta, claim=True)
        self.assertEqual(accepted["commit_sha"], head)
        self.assertTrue(accepted["acceptance"]["claim"])
        self.assertEqual(worktree.validate(accepted), target)
        merged = merge.merge_dispatch(cli.Workspace(self.root), self.thread, meta["dispatch_id"],
                                      keep=True, run_check=lambda _: {"exit_code": 0})
        self.assertTrue(merged["ok"])
        self.assertEqual(merged["commit_sha"], head)
