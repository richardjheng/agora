"""Tests for Issue #22: check_failure_summary extraction, display, isolation, model_label, and resume adoption."""

import argparse
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
import venv
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .test_finalize_worker import use_fake_finalize_launcher
else:
    from test_finalize_worker import use_fake_finalize_launcher

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agoralib import baseline, checkqueue, checksummary, cli, completions, config, trust, worktree  # noqa: E402

try:
    from . import test_worktree as fixtures
except ImportError:
    import test_worktree as fixtures


SEP = "=" * 70
DASH = "-" * 70


class TestExtractUnittest(unittest.TestCase):
    def test_extracts_ran_counts_ids_and_strips_ansi(self):
        output = (
            f"\x1b[31m{SEP}\x1b[0m\n"
            "\x1b[31mERROR: test_build_card (test_bear_signals.SchedulerTests.test_build_card)\x1b[0m\n"
            f"{DASH}\n"
            "Traceback (most recent call last):\n"
            "  File 'a.py', line 1\n"
            "RuntimeError: boom\n\n"
            f"{DASH}\n"
            "Ran 3314 tests in 41.234s\n\n"
            "FAILED (errors=1, skipped=17)\n"
        )
        summary = checksummary.extract(output, 1, log="/abs/check-1.log")
        self.assertIsNotNone(summary)
        self.assertEqual(summary["framework"], "unittest")
        self.assertEqual(summary["ran"], 3314)
        self.assertEqual(summary["counts"], {"failures": 0, "errors": 1, "skipped": 17})
        self.assertEqual(summary["ids"], ["test_bear_signals.SchedulerTests.test_build_card"])
        self.assertFalse(summary["ids_truncated"])
        self.assertEqual(summary["syntax_errors"], 0)
        self.assertEqual(summary["log"], "/abs/check-1.log")
        self.assertEqual(
            summary["text"],
            "完整驗證失敗：3314 項中 1 個錯誤（test_bear_signals.SchedulerTests.test_build_card）",
        )

    def test_ignores_fake_error_without_separator_and_mid_output_ran(self):
        noise = "\n".join(f"log line {i}" for i in range(60))
        output = (
            "ERROR: test_fake_no_sep (fake.Mod.test_fake_no_sep)\n"
            "FAIL: test_fake_short_sep (fake.Mod.test_fake_short_sep)\n"
            "Ran 999 tests in 0.01s\n"
            "FAILED (failures=99)\n"
            f"{noise}\n"
            "===\n"
            "ERROR: test_short_sep (fake.Mod.test_short_sep)\n"
            f"{SEP}\n"
            "FAIL: test_real (pkg.RealTest.test_real)\n"
            f"{DASH}\n"
            "AssertionError: 1 != 2\n\n"
            f"{DASH}\n"
            "Ran 5 tests in 0.12s\n\n"
            "FAILED (failures=1)\n"
        )
        summary = checksummary.extract(output, 1, log="/abs/check.log")
        self.assertEqual(summary["framework"], "unittest")
        self.assertEqual(summary["ran"], 5)
        self.assertEqual(summary["counts"], {"failures": 1, "errors": 0, "skipped": 0})
        self.assertEqual(summary["ids"], ["pkg.RealTest.test_real"])

    def test_mid_output_fake_ran_with_no_tail_settlement_falls_back(self):
        noise = "\n".join(f"stdout line {i}" for i in range(60))
        output = (
            f"{SEP}\n"
            "ERROR: test_fake (fake.T.test_fake)\n"
            "Ran 10 tests in 0.1s\n\n"
            "FAILED (errors=1)\n"
            f"{noise}\n"
            "Process crashed unexpectedly\n"
        )
        summary = checksummary.extract(output, 2, log="/abs/check.log")
        self.assertIsNone(summary["framework"])
        self.assertIsNone(summary["ran"])
        self.assertEqual(summary["ids"], [])
        self.assertEqual(summary["text"], "完整驗證失敗（exit=2），詳見紀錄")

    def test_counts_only_when_ids_lack_separator_anchor(self):
        output = (
            "ERROR: test_unanchored (pkg.T.test_unanchored)\n"
            "Ran 12 tests in 0.5s\n\n"
            "FAILED (errors=1, failures=2)\n"
        )
        summary = checksummary.extract(output, 1, log="/abs/check.log")
        self.assertEqual(summary["framework"], "unittest")
        self.assertEqual(summary["ran"], 12)
        self.assertEqual(summary["counts"], {"failures": 2, "errors": 1, "skipped": 0})
        self.assertEqual(summary["ids"], [])
        self.assertEqual(summary["text"], "完整驗證失敗：12 項中 2 個失敗、1 個錯誤")

    def test_truncates_more_than_10_unittest_ids(self):
        blocks = []
        for i in range(12):
            blocks.append(f"{SEP}\nFAIL: test_{i} (mod.Suite.test_{i})\n{DASH}\nAssertionError\n")
        output = "\n".join(blocks) + f"\n{DASH}\nRan 20 tests in 1.0s\n\nFAILED (failures=12)\n"
        summary = checksummary.extract(output, 1, log="/abs/check.log")
        self.assertEqual(len(summary["ids"]), 10)
        self.assertTrue(summary["ids_truncated"])
        self.assertEqual(summary["ids"][0], "mod.Suite.test_0")
        self.assertEqual(summary["ids"][9], "mod.Suite.test_9")


class TestExtractPytest(unittest.TestCase):
    def test_extracts_from_short_test_summary_and_ignores_printed_failed_before_it(self):
        output = (
            "FAILED tests/fake.py::test_printed_by_test - not real\n"
            "ERROR tests/fake.py::test_printed_err - not real\n"
            "=========================== short test summary info ===========================\n"
            "FAILED tests/test_a.py::TestA::test_one - AssertionError: 1 != 2\n"
            "ERROR tests/test_b.py::test_two - RuntimeError: boom\n"
            "========================= 1 failed, 1 error, 3 passed, 2 skipped in 0.42s =========================\n"
        )
        summary = checksummary.extract(output, 1, log="/abs/check.log")
        self.assertEqual(summary["framework"], "pytest")
        self.assertEqual(summary["ran"], 7)
        self.assertEqual(summary["counts"], {"failures": 1, "errors": 1, "skipped": 2})
        self.assertEqual(summary["ids"], ["tests/test_a.py::TestA::test_one", "tests/test_b.py::test_two"])
        self.assertFalse(summary["ids_truncated"])
        self.assertIn("7 項中 1 個失敗、1 個錯誤", summary["text"])

    def test_pytest_without_short_summary_header_extracts_counts_only(self):
        output = (
            "FAILED tests/fake.py::test_printed - printed in stdout\n"
            "1 failed, 4 passed in 0.10s\n"
        )
        summary = checksummary.extract(output, 1, log="/abs/check.log")
        self.assertEqual(summary["framework"], "pytest")
        self.assertEqual(summary["ran"], 5)
        self.assertEqual(summary["counts"], {"failures": 1, "errors": 0, "skipped": 0})
        self.assertEqual(summary["ids"], [])
        self.assertEqual(summary["text"], "完整驗證失敗：5 項中 1 個失敗")

    def test_truncates_more_than_10_pytest_ids(self):
        items = "\n".join(f"FAILED tests/test_many.py::test_{i} - assert False" for i in range(13))
        output = (
            "=========================== short test summary info ===========================\n"
            f"{items}\n"
            "========================= 13 failed, 2 passed in 0.88s =========================\n"
        )
        summary = checksummary.extract(output, 1, log="/abs/check.log")
        self.assertEqual(len(summary["ids"]), 10)
        self.assertTrue(summary["ids_truncated"])
        self.assertEqual(summary["ids"][-1], "tests/test_many.py::test_9")


class TestExtractEdgeCases(unittest.TestCase):
    def test_exit_zero_returns_none(self):
        self.assertIsNone(checksummary.extract("Ran 5 tests in 0.1s\nOK\n", 0, log="/abs/check.log"))
        self.assertIsNone(checksummary.extract("", None, log="/abs/check.log"))

    def test_unknown_output_and_syntax_errors(self):
        no_settlement = checksummary.extract("some custom error happened\n", 3, log="/abs/check-3.log")
        self.assertIsNone(no_settlement["framework"])
        self.assertIsNone(no_settlement["ran"])
        self.assertEqual(no_settlement["counts"], {"failures": 0, "errors": 0, "skipped": 0})
        self.assertEqual(no_settlement["ids"], [])
        self.assertFalse(no_settlement["ids_truncated"])
        self.assertEqual(no_settlement["syntax_errors"], 0)
        self.assertEqual(no_settlement["log"], "/abs/check-3.log")
        self.assertEqual(no_settlement["text"], "完整驗證失敗（exit=3），詳見紀錄")

        syntax_only = checksummary.extract("語法檢查：10 個檔案，2 個錯誤\nbad.py: SyntaxError\n", 1, syntax_errors=2, log="/abs/check-syn.log")
        self.assertEqual(syntax_only["syntax_errors"], 2)
        self.assertEqual(syntax_only["text"], "完整驗證失敗：2 個語法錯誤")

        syntax_and_test = checksummary.extract(
            f"{SEP}\nFAIL: test_x (m.T.test_x)\n{DASH}\nerr\nRan 4 tests in 0.1s\n\nFAILED (failures=1)\n",
            1,
            syntax_errors=1,
            log="/abs/check-both.log",
        )
        self.assertEqual(syntax_and_test["syntax_errors"], 1)
        self.assertIn("1 個語法錯誤", syntax_and_test["text"])
        self.assertIn("4 項中 1 個失敗（m.T.test_x）", syntax_and_test["text"])

    def test_resolve_log_prefers_immutable_check_result_log(self):
        meta = {"manifest": "/repo/.agora/threads/t1/dispatches/d1/manifest.json"}
        self.assertEqual(
            checksummary.resolve_log_path(meta, {"log": "/repo/.agora/threads/t1/dispatches/d1/check-abc.log"}),
            "/repo/.agora/threads/t1/dispatches/d1/check-abc.log",
        )
        self.assertEqual(
            Path(checksummary.resolve_log_path(meta, {})),
            Path("/repo/.agora/threads/t1/dispatches/d1/check.log"),
        )

    def test_extract_and_from_check_result_preserve_errors_with_many_queue_lines(self):
        queue_spam = "".join(
            f"等待驗證中（第 1 位，前面：job-{i:02d} (PID {3000 + i})）\n"
            for i in range(80)
        )
        unittest_failure = (
            f"{SEP}\n"
            "FAIL: test_broken (pkg.Suite.test_broken)\n"
            f"{DASH}\n"
            "AssertionError: boom\n\n"
            f"{DASH}\n"
            "Ran 18 tests in 0.55s\n\n"
            "FAILED (failures=1)\n"
        )
        # Even if queue lines appear before or after test output, extract() still finds the settlement
        raw_with_spam = (
            queue_spam
            + "已取得驗證槽位，開始驗證（2026-12-07 07:45:00；槽位 1/1）\n"
            + unittest_failure
            + queue_spam
        )
        summary = checksummary.extract(raw_with_spam, 1, log="/abs/check.log")
        self.assertEqual(summary["framework"], "unittest")
        self.assertEqual(summary["ran"], 18)
        self.assertEqual(summary["counts"], {"failures": 1, "errors": 0, "skipped": 0})
        self.assertEqual(summary["ids"], ["pkg.Suite.test_broken"])

        # Fallback path in from_check_result using cleaned output_tail also preserves failure summary
        tail = checkqueue.output_tail(
            queue_spam
            + "已取得驗證槽位，開始驗證（2026-12-07 07:45:00；槽位 1/1）\n"
            + unittest_failure
        )
        fallback_summary = checksummary.from_check_result({}, {"exit_code": 1, "output_tail": tail})
        self.assertEqual(fallback_summary["framework"], "unittest")
        self.assertEqual(fallback_summary["ran"], 18)
        self.assertEqual(fallback_summary["ids"], ["pkg.Suite.test_broken"])


class TestDisplayAndBaseline(unittest.TestCase):
    def test_status_and_completions_describe_distinguish_check_failure_from_other_failures(self):
        summary = {
            "framework": "unittest",
            "ran": 3314,
            "counts": {"failures": 0, "errors": 1, "skipped": 17},
            "ids": ["mod.Class.test_x"],
            "ids_truncated": False,
            "syntax_errors": 0,
            "log": "/abs/dispatches/d1/check-abc.log",
            "text": "完整驗證失敗：3314 項中 1 個錯誤（mod.Class.test_x）",
        }
        check_failed_item = {
            "id": "e" * 64,
            "thread": "t1",
            "topic": "CD2",
            "type": "relay",
            "dispatch_id": "d1",
            "worker": "codex",
            "status": "failed",
            "branch": "codex/cd2-d1",
            "commit_sha": None,
            "commit_status": "check_failed",
            "check_result": {"exit_code": 1, "log": "/abs/dispatches/d1/check-abc.log"},
            "check_failure_summary": summary,
            "error": "agora check 失敗或未執行，成果保留但不提交",
            "baseline_comparison": {
                "classifications": {"<unparsed>": "unknown"},
                "error": "未知測試框架",
            },
        }
        desc = completions.describe(check_failed_item)
        self.assertIn("收尾驗證失敗：完整驗證失敗：3314 項中 1 個錯誤（mod.Class.test_x）；成果保留未提交", desc)
        self.assertIn("/abs/dispatches/d1/check-abc.log", desc)
        self.assertIn("以下僅供參考，未經基準比對", desc)
        self.assertIn("mod.Class.test_x", desc)
        self.assertNotIn("<unparsed>", desc)

        # check_failed caused by files changing during check (exit_code == 0): NOT check failure text
        mutated_item = {
            "id": "f" * 64,
            "thread": "t1",
            "topic": "CD2",
            "type": "relay",
            "dispatch_id": "d2",
            "worker": "codex",
            "status": "failed",
            "branch": "codex/cd2-d2",
            "commit_sha": None,
            "commit_status": "check_failed",
            "check_result": {"exit_code": 0, "log": "/abs/check.log"},
            "error": "check 期間程式碼改變，拒絕提交與驗證不符的內容",
        }
        mutated_desc = completions.describe(mutated_item)
        self.assertNotIn("收尾驗證失敗：", mutated_desc)
        self.assertIn("｜failed｜", mutated_desc)
        self.assertIn("check 期間程式碼改變", mutated_desc)

        # General worker failure: unchanged
        general_item = {
            "id": "g" * 64,
            "thread": "t1",
            "topic": "CD2",
            "type": "relay",
            "dispatch_id": "d3",
            "worker": "codex",
            "status": "failed",
            "branch": "codex/cd2-d3",
            "commit_sha": None,
            "commit_status": "failed",
            "error": "Codex 未產生回覆",
        }
        general_desc = completions.describe(general_item)
        self.assertNotIn("收尾驗證失敗：", general_desc)
        self.assertIn("｜failed｜", general_desc)
        self.assertIn("Codex 未產生回覆", general_desc)

    def test_status_cli_shows_check_failure_summary_and_keeps_status_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            summary = {
                "framework": "unittest",
                "ran": 3314,
                "counts": {"failures": 0, "errors": 1, "skipped": 17},
                "ids": ["mod.Class.test_x"],
                "ids_truncated": False,
                "syntax_errors": 0,
                "log": str(thread / "check-abc.log"),
                "text": "完整驗證失敗：3314 項中 1 個錯誤（mod.Class.test_x）",
            }
            relay = {
                "worker": "codex",
                "from": "claude",
                "handoff": "工作",
                "rounds": 1,
                "status": "failed",
                "dispatch_id": "d1",
                "branch": "codex/work-d1",
                "worktree": str(ws.root),
                "control_root": str(ws.root),
                "commit_status": "check_failed",
                "check_result": {"exit_code": 1, "log": str(thread / "check-abc.log")},
                "check_failure_summary": summary,
                "baseline_comparison": {
                    "classifications": {"<unparsed>": "unknown"},
                    "error": "未知測試框架",
                },
                "error": "agora check 失敗或未執行，成果保留但不提交",
                "last_model_requested": "gpt-6.2-astra",
                "last_model_reported": None,
            }
            cli.save_state(thread, {"topic": "t", "parties": {}, "messages": [], "relay": relay})

            out_text = io.StringIO()
            with patch("sys.stdout", out_text):
                cli.cmd_status(ws, argparse.Namespace(thread="t1", wait=None, json=False))
            text = out_text.getvalue()
            self.assertIn("狀態：failed", text)
            self.assertIn("收尾驗證失敗：完整驗證失敗：3314 項中 1 個錯誤（mod.Class.test_x）；成果保留未提交", text)
            self.assertIn(str(thread / "check-abc.log"), text)
            self.assertIn("以下僅供參考，未經基準比對", text)
            self.assertNotIn("<unparsed>", text)
            self.assertIn("請求 gpt-6.2-astra（實際模型未回報）", text)

            out_json = io.StringIO()
            with patch("sys.stdout", out_json):
                cli.cmd_status(ws, argparse.Namespace(thread="t1", wait=None, json=True))
            data = json.loads(out_json.getvalue())
            self.assertEqual(data["status"], "failed")
            self.assertEqual(data["check_failure_summary"], summary)
            self.assertIn("以下僅供參考，未經基準比對", data["failure_summary"])
            self.assertNotIn("check_failure_summary", data["check_result"])

    def test_baseline_describe_unparsed_with_summary_and_conditional_resume_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "ops").mkdir()
            (root / "ops" / "run_tests.py").write_text("print('ok')\n", encoding="utf-8")
            thread = root / ".agora" / "threads" / "t1"
            thread.mkdir(parents=True)

            base_record = {
                "dispatch_id": "disp123",
                "thread": str(thread),
                "control_root": str(root),
                "worktree": str(root),
                "commands": {"check": ["python", "-c", "pass"]},
                "check_failure_summary": {
                    "framework": "unittest",
                    "ran": 100,
                    "counts": {"failures": 1, "errors": 0, "skipped": 0},
                    "ids": ["test_a.T.test_fail"],
                    "ids_truncated": False,
                    "syntax_errors": 0,
                    "log": str(thread / "check.log"),
                    "text": "完整驗證失敗：100 項中 1 個失敗（test_a.T.test_fail）",
                },
                "baseline_comparison": {
                    "classifications": {"<unparsed>": "unknown"},
                    "error": "未知測試框架",
                    "commands": {"check": ["python", "-c", "pass"]},
                },
            }

            # Main workspace has NO check_framework -> no resume hint
            desc_no_cfg = baseline.describe(base_record)
            self.assertIn("以下僅供參考，未經基準比對", desc_no_cfg)
            self.assertIn("test_a.T.test_fail", desc_no_cfg)
            self.assertNotIn("<unparsed>", desc_no_cfg)
            self.assertNotIn("--resume disp123", desc_no_cfg)
            self.assertIn("宣告 check_framework", desc_no_cfg)

            # Main workspace has INVALID check_framework -> no resume hint
            config.save(root, {"check_framework": {"output": "unittest", "rerun": ["ops/missing.py", "{ids}"]}})
            self.assertNotIn("--resume disp123", baseline.describe(base_record))

            # Main workspace has VALID check_framework (even without target_format) and frozen has none -> hint appears!
            config.save(root, {"check_framework": {"output": "unittest", "rerun": ["ops/run_tests.py", "{ids}"]}})
            desc_with_cfg = baseline.describe(base_record)
            self.assertIn(
                "本分派使用建立時的設定；可用 `agora assign t1 --resume disp123` 帶入主工作區的 check_framework",
                desc_with_cfg,
            )

            # Frozen already has complete check_framework (with target_format) -> NO hint even if main workspace differs!
            complete_record = {
                **base_record,
                "commands": {
                    "check": ["python", "-c", "pass"],
                    "check_framework": {"output": "unittest", "rerun": ["ops/run_tests.py", "{ids}"], "target_format": "module"},
                },
            }
            config.save(root, {
                "check_framework": {"output": "pytest", "rerun": ["ops/run_tests.py", "{ids}"], "target_format": "path"}
            })
            self.assertNotIn("--resume disp123", baseline.describe(complete_record))


class TestIsolationFinalizeTranscriptAndResume(unittest.TestCase):
    setUp = fixtures.WorktreeTests.setUp
    task = fixtures.WorktreeTests.task
    message = fixtures.WorktreeTests.message
    modify = fixtures.WorktreeTests.modify

    def _prepare_failing_repo(self):
        (self.root / "ops").mkdir(exist_ok=True)
        (self.root / "ops" / "run_tests.py").write_text(
            "import sys, unittest\n"
            "suite = unittest.defaultTestLoader.discover('tests')\n"
            "res = unittest.TextTestRunner(verbosity=1).run(suite)\n"
            "sys.exit(0 if res.wasSuccessful() else 1)\n",
            encoding="utf-8",
        )
        (self.root / "tests").mkdir(exist_ok=True)
        (self.root / "tests" / "test_demo.py").write_text(
            "import unittest, app\n"
            "class T(unittest.TestCase):\n"
            "    def test_old(self):\n"
            "        self.assertEqual(app.VALUE, -1)\n",
            encoding="utf-8",
        )
        worktree.git(self.root, "add", "ops", "tests")
        worktree.git(self.root, "commit", "-m", "fixture")
        meta = self.task(allowed=["app.py", "tests/*", "ops/*"])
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

    def _run_check(self, meta):
        with patch.object(cli, "AGORA_ROOT_DIR", Path(cli.__file__).resolve().parents[1]):
            return cli.run_task_check(meta)

    @use_fake_finalize_launcher
    def test_field_isolation_record_sha256_and_finish_finalize_transcript(self):
        meta = self._prepare_failing_repo()
        cli.update_relay(
            self.thread,
            **{k: v for k, v in meta.items() if k != "thread"},
            status="stopped",
            worker="codex",
            pid=99999999,
            pid_started=123.0,
        )
        (self.thread / "transcript.md").write_text("", encoding="utf-8")

        # Finalize fails -> check_failure_summary stored outside check_result, transcript updated
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(cli, "AGORA_ROOT_DIR", Path(cli.__file__).resolve().parents[1]):
            with self.assertRaises(SystemExit):
                cli.cmd_finalize(cli.Workspace(self.root), argparse.Namespace(thread="t1", dispatch_id=None))

        saved = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
        self.assertIn("check_failure_summary", saved)
        self.assertNotIn("check_failure_summary", saved["check_result"])
        self.assertEqual(saved["check_failure_summary"]["framework"], "unittest")
        self.assertEqual(saved["check_failure_summary"]["ids"], ["test_demo.T.test_old"])
        self.assertEqual(saved["check_failure_summary"]["log"], saved["check_result"]["log"])

        # Relay & completions.event carry check_failure_summary
        relay = cli.load_state(self.thread)["relay"]
        self.assertEqual(relay["check_failure_summary"], saved["check_failure_summary"])
        events, _ = completions.snapshot(self.root)
        matching = [e for e in events if e.get("dispatch_id") == meta["dispatch_id"] and e.get("check_failure_summary")]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["check_failure_summary"], saved["check_failure_summary"])

        # Transcript contains summary text and log path
        transcript = (self.thread / "transcript.md").read_text(encoding="utf-8")
        self.assertIn("收尾驗證失敗：", transcript)
        self.assertIn(saved["check_failure_summary"]["text"], transcript)
        self.assertIn(saved["check_failure_summary"]["log"], transcript)

        # Approving preexisting commits and record-sha256 hashes ONLY check_result (unaffected by check_failure_summary)
        expected_hash_before = hashlib.sha256(json.dumps(saved["check_result"], sort_keys=True).encode()).hexdigest()
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                patch.object(cli, "AGORA_ROOT_DIR", Path(cli.__file__).resolve().parents[1]):
            cli.main(["--workspace", str(self.root), "finalize", "t1", "--accept-preexisting",
                      "--reason", "reviewed", "--from", "claude"])
        committed = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(committed["commit_status"], "committed")
        self.assertNotIn("check_failure_summary", committed["check_result"])
        actual_hash = hashlib.sha256(json.dumps(committed["check_result"], sort_keys=True).encode()).hexdigest()
        commit_msg = worktree.git(Path(meta["worktree"]), "show", "-s", "--format=%B", "HEAD")
        self.assertIn(f"record-sha256={actual_hash}", commit_msg)
        self.assertNotEqual(expected_hash_before, "")  # sanity check

    def test_cmd_work_completion_check_failure_writes_transcript_and_summary(self):
        meta = self._prepare_failing_repo()
        # Use custom unparsed check command so baseline is unknown while summary still extracts unittest counts & ID!
        meta["commands"] = {
            "build": None,
            "check": ["python", "-c", "import runpy,sys;sys.argv=['ops/run_tests.py'];runpy.run_path('ops/run_tests.py',run_name='__main__')"],
        }
        worktree.save(meta)
        cfg = config.load(self.root)
        cfg["check"] = meta["commands"]["check"]
        config.save(self.root, cfg)
        trust.grant(self.root)
        cli.save_state(self.thread, {
            "topic": "work-check-fail",
            "parties": {"claude": {"session_id": None, "seen": 0, "model": None},
                        "codex": {"session_id": None, "seen": 0, "model": None}},
            "messages": [],
            "relay": {
                "worker": "codex", "from": "claude", "handoff": "工作單", "rounds": 0,
                "status": "starting", "dispatch_created": True,
                **{k: meta.get(k) for k in worktree.FIELDS},
                "allowed_paths": meta["allowed_paths"],
            },
        })
        (self.thread / "transcript.md").write_text("", encoding="utf-8")
        (self.thread / "progress.md").write_text("# 進度\n", encoding="utf-8")
        (self.thread / "control.json").write_text('{"stop_requested": false}', encoding="utf-8")

        def fake_codex(prompt, session_id, opts, work, workspace, timeout, scratch, live=None):
            return "已完成修改\n【工作完成】", "s1", "1s"

        ws = cli.Workspace(self.root)
        with patch.dict(cli.CALLERS, {"codex": fake_codex}), \
                patch.object(cli, "AGORA_ROOT_DIR", Path(cli.__file__).resolve().parents[1]), \
                patch.object(cli, "party_usage", return_value={"remaining_pct": 80, "resets_at": time.time() + 3600, "updated_at": time.time()}), \
                patch.object(cli, "git_status", return_value=""), \
                patch.object(cli.quota, "refresh"), \
                patch.object(worktree, "setup_environment"), \
                patch.object(cli.shares, "dispatch_state", return_value={"dispatches": {meta["dispatch_id"]: {}}}), \
                patch.object(cli.shares, "recover_dispatch", return_value={"dispatches": {meta["dispatch_id"]: {}}}), \
                patch("sys.stdout", io.StringIO()):
            cli.cmd_work(ws, argparse.Namespace(thread="t1", dispatch_id=meta["dispatch_id"], run_id=None))

        relay = cli.load_state(self.thread)["relay"]
        self.assertEqual(relay["status"], "failed")
        self.assertEqual(relay["commit_status"], "check_failed")
        self.assertIsNotNone(relay["check_failure_summary"])
        self.assertEqual(relay["check_failure_summary"]["ids"], ["test_demo.T.test_old"])
        self.assertNotIn("check_failure_summary", relay["check_result"])

        transcript = (self.thread / "transcript.md").read_text(encoding="utf-8")
        self.assertIn("收尾驗證失敗：", transcript)
        self.assertIn("test_demo.T.test_old", transcript)
        self.assertIn(relay["check_failure_summary"]["log"], transcript)

    def test_resume_adopts_check_framework_when_missing_or_lacking_target_format_and_keeps_complete(self):
        (self.root / "ops").mkdir(exist_ok=True)
        (self.root / "ops" / "run_tests.py").write_text("print('ok')\n", encoding="utf-8")
        worktree.git(self.root, "add", "ops")
        worktree.git(self.root, "commit", "-m", "runner")

        config.save(self.root, {
            "parties": {"claude": {"enabled": True, "share": 0}, "codex": {"enabled": True, "share": 10}},
            "check": [sys.executable, "-c", "pass"],
        })
        trust.grant(self.root)
        ws = cli.Workspace(self.root)

        def make_paused_dispatch(did, frozen_cf):
            meta = worktree.prepare(self.root, did, ["app.py"], self.thread, worker="codex", title="resume-cf")
            cmds = {"build": None, "check": [sys.executable, "-c", "pass"]}
            if frozen_cf is not None:
                cmds["check_framework"] = frozen_cf
            meta["commands"] = cmds
            meta["check_failure_summary"] = {"text": "old"}
            worktree.save(meta)
            relay = {
                "worker": "codex", "from": "claude", "handoff": "工作", "rounds": 1,
                "status": "failed", "commit_status": "check_failed",
                "pid": 99999999, "pid_started": 123.0,
                **{k: meta.get(k) for k in worktree.FIELDS},
                "allowed_paths": meta["allowed_paths"],
            }
            cli.save_state(self.thread, {"topic": "t", "parties": {}, "messages": [], "relay": relay})
            (self.thread / "transcript.md").write_text("", encoding="utf-8")
            (self.thread / "control.json").write_text('{"stop_requested": false}', encoding="utf-8")
            return meta

        def do_resume(did):
            args = argparse.Namespace(
                thread="t1", sender="claude", to=None, message=None, file=None,
                session=None, from_summary=False, yes=False, tier=None, model=None, effort=None,
                subagents=None, trigger=None, allow=None, reason=None, user_override=False,
                dispatch_id=None, resume=did, name=None,
            )
            with patch.dict(os.environ, {cli.NESTED_ENV: ""}), patch("sys.stdout", io.StringIO()), \
                    patch.object(cli, "missing_agy_commands", return_value=()), \
                    patch.object(cli, "party_usage", return_value={"remaining_pct": 80, "updated_at": time.time()}), \
                    patch.object(cli.quota, "blocked", return_value=None), \
                    patch.object(cli.models, "CACHE", self.root / "models.json"), \
                    patch.object(cli.jobs, "spawn", return_value=99999999), \
                    patch.object(cli.jobs, "pid_started", return_value=None):
                cli.cmd_assign(ws, args)

        # Case 1: Frozen has NO check_framework; main workspace configures one (even without target_format) -> adopted!
        meta1 = make_paused_dispatch("rcf1", None)
        cf_no_target = {"output": "unittest", "rerun": ["ops/run_tests.py", "{ids}"]}
        cfg = config.load(self.root)
        cfg["check_framework"] = cf_no_target
        config.save(self.root, cfg)
        trust.grant(self.root)
        do_resume("rcf1")
        saved1 = json.loads(Path(meta1["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(saved1["commands"]["check_framework"], cf_no_target)
        self.assertNotIn("check_failure_summary", saved1)

        # Case 2: Frozen has check_framework WITHOUT target_format; main workspace adds target_format -> adopted!
        meta2 = make_paused_dispatch("rcf2", cf_no_target)
        cf_with_target = {"output": "unittest", "rerun": ["ops/run_tests.py", "{ids}"], "target_format": "module"}
        cfg["check_framework"] = cf_with_target
        config.save(self.root, cfg)
        trust.grant(self.root)
        do_resume("rcf2")
        saved2 = json.loads(Path(meta2["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(saved2["commands"]["check_framework"], cf_with_target)

        # An incompatible complete framework stays frozen and the resume cannot start.
        meta3 = make_paused_dispatch("rcf3", cf_with_target)
        cfg["check_framework"] = {"output": "pytest", "rerun": ["ops/run_tests.py", "{ids}"], "target_format": "path"}
        config.save(self.root, cfg)
        trust.grant(self.root)
        with self.assertRaisesRegex(SystemExit, "凍結的 check_framework"):
            do_resume("rcf3")
        saved3 = json.loads(Path(meta3["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(saved3["commands"]["check_framework"], cf_with_target)


if __name__ == "__main__":
    unittest.main()
