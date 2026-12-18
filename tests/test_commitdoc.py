import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from agoralib import cli, commitdoc, config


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
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._git("init")
        self._git("config", "user.name", "Test")
        self._git("config", "user.email", "test@example.com")
        (self.root / "README.md").write_text("init\n", encoding="utf-8")
        self._git("add", "README.md")
        self._git("commit", "-m", "init")

    def tearDown(self):
        self._tmp.cleanup()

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
