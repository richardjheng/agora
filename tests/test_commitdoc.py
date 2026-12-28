import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from agoralib import cli, commitdoc, config

try:
    from ._tempdir import ResilientTemporaryDirectory
except ImportError:
    from _tempdir import ResilientTemporaryDirectory


BEHAVIOR = (
    "Preserve check evidence\n\n## Why\nBind approval to the checked tree.\n\n"
    "## Evidence\nRan test_commit_policy.\n\n## Boundaries\nOnly dispatch commits.\n\nAgora-Doc: behavior\n"
)
DOCS = (
    "更新派工說明\n\n## 為什麼\n補上主持方的操作方式。\n\n"
    "## 證據\n不適用，這次只補充操作說明。\n\n## 邊界\n僅改操作手冊。\n\nAgora-Doc: docs-only\n"
)


class CommitDocTests(unittest.TestCase):
    def test_issue_references_before_trailers(self):
        rules = config.commit_doc_settings(None)
        for original, references, kind, path in (
            (BEHAVIOR, "Refs #42", "behavior", "app.py"),
            (DOCS, "Fixes #40\nCloses #41", "docs-only", "README.md"),
            (BEHAVIOR, "Resolves owner/repo#3", "behavior", "app.py"),
            (BEHAVIOR, "pArT Of Owner/repo-name#3\nSEE #42", "behavior", "app.py"),
        ):
            with self.subTest(references=references):
                message = original.replace("Agora-Doc:", references + "\nAgora-Doc:")
                parsed = commitdoc.parse(message)
                self.assertEqual(parsed["doc_trailers"], [kind])
                self.assertEqual(parsed["issue_references"], references.splitlines())
                self.assertEqual(parsed["sections"], commitdoc.parse(original)["sections"])
                self.assertEqual(commitdoc.check(message, [path], rules), [])

    def test_misplaced_trailer_explains_required_blank_line(self):
        rules = config.commit_doc_settings(None)
        for body in ("Ordinary text", "Refs #42 with commentary", "Refs owner#42",
                     "Ordinary text\nRefs #42"):
            with self.subTest(body=body):
                message = BEHAVIOR.replace("Agora-Doc:", body + "\nAgora-Doc:")
                self.assertEqual(commitdoc.parse(message)["doc_trailers"], [])
                defects = commitdoc.check(message, ["app.py"], rules)
                self.assertEqual([defect["field"] for defect in defects], ["Agora-Doc"])
                self.assertIn("最後一段", defects[0]["reason"])
                self.assertIn("空一行", defects[0]["reason"])

    def test_append_trailers_preserves_existing_issue_reference_paragraph(self):
        message = BEHAVIOR.replace("Agora-Doc:", "Refs #42\n\nAgora-Doc:")
        trailer = "Agora-Dispatch: sample"
        self.assertEqual(commitdoc.append_trailers(message, [trailer]), message + trailer + "\n")
        parsed = commitdoc.parse(message)
        self.assertEqual(parsed["issue_references"], ["Refs #42"])
        self.assertEqual(parsed["sections"], commitdoc.parse(BEHAVIOR)["sections"])

    def test_bilingual_and_path_rules(self):
        rules = config.commit_doc_settings({"docs_paths": ["handbook/*.txt"],
                                            "behavior_doc_paths": ["handbook/automation.txt"]})
        self.assertEqual(commitdoc.check(BEHAVIOR, ["app.py"], rules), [])
        self.assertEqual(commitdoc.check(DOCS, ["README.md", "docs/example.txt", "handbook/intro.txt"], rules), [])
        paths = ["app.py", "skills/one/readme.md", "nested/SKILL.md", "AGENTS.md",
                 ".claude/guide.md", "handbook/automation.txt"]
        self.assertEqual([defect["path"] for defect in commitdoc.check(DOCS, paths, rules)], paths)

    def test_structural_defects_and_project_evidence(self):
        rules = config.commit_doc_settings({"extra_evidence": ["回測區間"]})
        for replacement in ("", "N/A", "TBD", "[請填寫]", "測試通過"):
            with self.subTest(replacement=replacement):
                message = BEHAVIOR.replace("Ran test_commit_policy.", replacement)
                defects = commitdoc.check(message, ["app.py"], rules)
                self.assertGreaterEqual(sum(item["field"] == "evidence" for item in defects), 2)
        self.assertEqual(commitdoc.check(
            BEHAVIOR.replace("Ran test_commit_policy.", "Ran test_commit_policy. 回測區間為 2020–2024。"),
            ["app.py"], rules), [])
        self.assertTrue(commitdoc.check(DOCS.replace("不適用，這次只補充操作說明。", "不適用"), ["README.md"],
                                        config.commit_doc_settings(None)))
        for lang in ("zh", "en"):
            rules = config.commit_doc_settings({"lang": lang, "extra_evidence": ["回測區間"]})
            message = commitdoc.template(rules)
            self.assertIn("回測區間", message)
            self.assertTrue(commitdoc.check(message, ["app.py"], rules))

    def test_summary_preserves_merge_format_and_counts_pytest_for_dispatch(self):
        meta = {"check_result": {"exit_code": 0, "output_tail": "語法檢查通過\n=== 12 passed in 0.50s ==="}}
        self.assertEqual(commitdoc.check_summary(meta), "exit=0；語法檢查通過")
        self.assertEqual(commitdoc.check_summary(meta, include_pytest=True), "exit=0；語法檢查通過 / 12 passed in 0.50s")

    def test_parse_extracts_bilingual_sections(self):
        parsed_en = commitdoc.parse(BEHAVIOR)
        self.assertEqual(parsed_en["summary"], "Preserve check evidence")
        self.assertEqual(parsed_en["sections"]["why"], "Bind approval to the checked tree.")
        self.assertEqual(parsed_en["sections"]["evidence"], "Ran test_commit_policy.")
        self.assertEqual(parsed_en["sections"]["boundaries"], "Only dispatch commits.")
        self.assertEqual(parsed_en["doc_trailers"], ["behavior"])

        parsed_zh = commitdoc.parse(DOCS)
        self.assertEqual(parsed_zh["summary"], "更新派工說明")
        self.assertEqual(parsed_zh["sections"]["why"], "補上主持方的操作方式。")
        self.assertEqual(parsed_zh["doc_trailers"], ["docs-only"])


class CommitCheckCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = ResilientTemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._git("init")
        self._git("config", "user.name", "Test")
        self._git("config", "user.email", "test@example.com")
        (self.root / "README.md").write_text("init\n", encoding="utf-8")
        self._git("add", "README.md")
        self._git("commit", "-m", "init")

    def _git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        ).stdout.strip()

    def _run_cli(self, *args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                cli.main(["--workspace", str(self.root), *args])
        return ctx.exception.code, buf.getvalue()

    def test_commit_check_not_in_agent_commands(self):
        self.assertNotIn("commit-check", cli.AGENT_COMMANDS)

    def test_commit_check_records_and_aggregates_results_in_control_root(self):
        worktree = self.root / ".agora" / "worktrees" / "stats-test"
        self._git("worktree", "add", "--detach", str(worktree))
        log = self.root / ".agora" / "commit-check.jsonl"
        msg_file = worktree / "COMMIT_MSG"
        private_message = (
            "Private commit summary\n\n## Why\nPrivate reason\n\n## Why\nPrivate detail\n\n"
            "## Evidence\n\n## Evidence\nTBD\n"
        )
        msg_file.write_text(private_message, encoding="utf-8")
        config.save(self.root, {"commit_doc": {"mode": "warn"}})
        with patch.object(commitdoc.time, "time", return_value=datetime(2026, 12, 18, 23, 59).timestamp()):
            code, out = self._run_cli("--workspace", str(worktree), "commit-check", str(msg_file))
        self.assertEqual(code, 0)
        self.assertIn("- why:", out)
        self.assertEqual(out.count("- evidence:"), 2)
        self.assertIn("本工作區累計警告 1 次", out.splitlines()[-1])
        self.assertFalse((worktree / ".agora" / log.name).exists())

        config.save(self.root, {"commit_doc": {"mode": "enforce"}})
        with patch.object(commitdoc.time, "time", return_value=datetime(2026, 12, 19).timestamp()):
            code, _ = self._run_cli("commit-check", "--rev", "HEAD")
            self.assertEqual(code, 1)
            msg_file.write_text(BEHAVIOR, encoding="utf-8")
            code, _ = self._run_cli("commit-check", str(msg_file))
            self.assertEqual(code, 0)

        contents = log.read_text(encoding="utf-8")
        self.assertNotIn("Private", contents)
        self.assertNotIn("COMMIT_MSG", contents)
        entries = [json.loads(line) for line in contents.splitlines()]
        self.assertEqual(
            [(entry["mode"], entry["source"], entry["result"]) for entry in entries],
            [("warn", "message_file", "warned"), ("enforce", "rev", "blocked"),
             ("enforce", "message_file", "passed")],
        )
        self.assertEqual(entries[0]["message_sha256"], hashlib.sha256(
            (private_message.rstrip() + "\n").encode("utf-8")).hexdigest())
        self.assertEqual(entries[0]["missing_fields"], ["Agora-Doc", "boundaries", "evidence", "why"])
        self.assertEqual(entries[2]["missing_fields"], [])
        code, out = self._run_cli("commit-check", "--stats", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {
            "total": 3, "passed": 1, "warned": 1, "blocked": 1,
            "missing_fields": {"summary": 0, "why": 2, "evidence": 2, "boundaries": 2, "Agora-Doc": 2},
        })
        code, out = self._run_cli("--workspace", str(worktree), "commit-check", "--stats", "--since", "2026-12-19")
        self.assertEqual(code, 0)
        self.assertIn("總次數 2（passed 1／warned 0／blocked 1）", out)
        self.assertIn("- why 1", out)
        self.assertEqual(log.read_text(encoding="utf-8"), contents)

    def test_commit_check_write_failure_preserves_exit_status(self):
        msg_file = self.root / "COMMIT_MSG"
        for mode, message, expected in (("warn", "bad", 0), ("enforce", "bad", 1), ("enforce", BEHAVIOR, 0)):
            with self.subTest(mode=mode, expected=expected):
                config.save(self.root, {"commit_doc": {"mode": mode}})
                msg_file.write_text(message, encoding="utf-8")
                log = self.root / ".agora" / "commit-check.jsonl"
                log.mkdir(exist_ok=True)
                err = io.StringIO()
                with redirect_stderr(err):
                    code, _ = self._run_cli("commit-check", str(msg_file))
                self.assertEqual(code, expected)
                self.assertEqual(len(err.getvalue().splitlines()), 1)
                self.assertIn("統計紀錄無法更新", err.getvalue())

    def test_commit_check_stats_empty_and_invalid_options(self):
        config.save(self.root, {"commit_doc": {"mode": "off"}})
        code, _ = self._run_cli("commit-check", "--rev", "HEAD")
        self.assertEqual(code, 0)
        code, out = self._run_cli("commit-check", "--stats", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["total"], 0)
        self.assertFalse((self.root / ".agora" / "commit-check.jsonl").exists())
        for args, expected in (
            (("--stats", "--since", "2026-02-30"), "--since 請使用有效的"),
            (("--stats", "--rev", "HEAD"), "--stats 不可與"),
            (("--stats", "COMMIT_MSG"), "--stats 不可與"),
            (("--rev", "HEAD", "--json"), "只能搭配 --stats"),
            (("--rev", "HEAD", "--since", "2026-12-19"), "只能搭配 --stats"),
        ):
            with self.subTest(args=args):
                code, out = self._run_cli("commit-check", *args)
                self.assertIsInstance(code, str)
                self.assertIn(expected, code)
                self.assertEqual(out, "")

    def test_commit_check_recovers_after_partial_record(self):
        config.save(self.root, {"commit_doc": {"mode": "warn"}})
        log = self.root / ".agora" / "commit-check.jsonl"
        log.write_bytes(b'{"time":')
        code, out = self._run_cli("commit-check", "--rev", "HEAD")
        self.assertEqual(code, 0)
        self.assertIn("本工作區累計警告 1 次", out.splitlines()[-1])
        code, out = self._run_cli("commit-check", "--stats", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["total"], 1)

    def test_zhanlu_commit_spec_and_explicit_mode_precedence(self):
        msg_file = self.root / "COMMIT_MSG"
        msg_file.write_text("Incomplete\n", encoding="utf-8")
        project = self.root / ".agents" / "project.md"
        code, out = self._run_cli("commit-check", str(msg_file))
        self.assertEqual(code, 1)
        self.assertNotIn("zhanlu", out)

        project.parent.mkdir()
        for field in ("", "- Commit 規範：無\n", "- Commit 規範：  \n"):
            with self.subTest(field=field):
                project.write_text(
                    f"## 專案限制\n{field}\n### 欄位說明\n- Commit 規範：填寫方式\n",
                    encoding="utf-8",
                )
                code, out = self._run_cli("commit-check", str(msg_file))
                self.assertEqual(code, 1)
                self.assertNotIn("zhanlu", out)

        project.write_text("## 專案限制\n- Commit 規範： 公司提交手冊  \n", encoding="utf-8-sig")
        config.save(self.root, {"commit_doc": {"lang": "en"}})
        code, out = self._run_cli("commit-check", str(msg_file))
        self.assertEqual(code, 0)
        self.assertIn("偵測到 zhanlu Commit 規範「公司提交手冊」", out)
        self.assertIn("mode=warn", out)

        msg_file.write_text(BEHAVIOR, encoding="utf-8")
        code, out = self._run_cli("commit-check", str(msg_file))
        self.assertEqual(code, 0)
        self.assertIn("偵測到 zhanlu Commit 規範「公司提交手冊」", out)

        msg_file.write_text("Incomplete\n", encoding="utf-8")
        for mode, expected in (("enforce", 1), ("warn", 0), ("off", 0)):
            with self.subTest(mode=mode):
                config.save(self.root, {"commit_doc": {"mode": mode}})
                code, out = self._run_cli("commit-check", str(msg_file))
                self.assertEqual(code, expected)
                self.assertNotIn("zhanlu", out)

    def test_zhanlu_project_read_errors_keep_enforce(self):
        msg_file = self.root / "COMMIT_MSG"
        msg_file.write_text("Incomplete\n", encoding="utf-8")
        project = self.root / ".agents" / "project.md"
        project.parent.mkdir()
        project.mkdir()
        for invalid_encoding in (False, True):
            with self.subTest(invalid_encoding=invalid_encoding):
                if invalid_encoding:
                    project.rmdir()
                    project.write_bytes(b"\xff")
                code, out = self._run_cli("commit-check", str(msg_file))
                self.assertEqual(code, 1)
                self.assertIn("無法讀取 zhanlu .agents/project.md", out)
                self.assertIn("mode=enforce", out)

    def test_message_file_modes_and_docs_only_blocks_skills(self):
        msg_file = self.root / "COMMIT_MSG"
        (self.root / "app.py").write_text("print(1)\n", encoding="utf-8")
        self._git("add", "app.py")

        msg_file.write_text("bad summary\n", encoding="utf-8")
        code, out = self._run_cli("commit-check", str(msg_file))
        self.assertEqual(code, 1)
        self.assertIn("Agora-Doc", out)
        self.assertIn("參考範本", out)

        config.save(self.root, {"commit_doc": {"mode": "warn"}})
        code, out = self._run_cli("commit-check", str(msg_file))
        self.assertEqual(code, 0)
        self.assertIn("warn", out)

        config.save(self.root, {"commit_doc": {"mode": "off"}})
        code, out = self._run_cli("commit-check", str(msg_file))
        self.assertEqual(code, 0)
        self.assertIn("off", out)

        config.save(self.root, {"commit_doc": {"mode": "enforce"}})
        msg_file.write_text(BEHAVIOR + "\n# Please enter the commit message\n", encoding="utf-8")
        code, _ = self._run_cli("commit-check", str(msg_file))
        self.assertEqual(code, 0)

        (self.root / "skills" / "demo").mkdir(parents=True)
        (self.root / "skills" / "demo" / "SKILL.md").write_text("# skill\n", encoding="utf-8")
        self._git("add", "skills/demo/SKILL.md")
        msg_file.write_text(DOCS, encoding="utf-8")
        code, out = self._run_cli("commit-check", str(msg_file))
        self.assertEqual(code, 1)
        self.assertIn("skills/demo/SKILL.md", out)

    def test_rev_mode_including_merge_first_parent(self):
        (self.root / "app.py").write_text("x = 1\n", encoding="utf-8")
        self._git("add", "app.py")
        self._git("commit", "-m", BEHAVIOR)
        good_sha = self._git("rev-parse", "HEAD")

        code, _ = self._run_cli("commit-check", "--rev", good_sha)
        self.assertEqual(code, 0)

        self._git("checkout", "-b", "side")
        (self.root / "side.py").write_text("y = 2\n", encoding="utf-8")
        self._git("add", "side.py")
        self._git("commit", "-m", "side change")
        self._git("checkout", "-")
        self._git("merge", "--no-ff", "side", "-m", DOCS)
        merge_sha = self._git("rev-parse", "HEAD")

        # Merge commit changed side.py vs first parent, so docs-only must fail.
        code, out = self._run_cli("commit-check", "--rev", merge_sha)
        self.assertEqual(code, 1)
        self.assertIn("side.py", out)
