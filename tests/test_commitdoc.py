import unittest

from agoralib import commitdoc, config


BEHAVIOR = (
    "Preserve check evidence\n\n## Why\nBind approval to the checked tree.\n\n"
    "## Evidence\nRan test_commit_policy.\n\n## Boundaries\nOnly dispatch commits.\n\nAgora-Doc: behavior\n"
)
DOCS = (
    "更新派工說明\n\n## 為什麼\n補上主持方的操作方式。\n\n"
    "## 證據\n不適用，這次只補充操作說明。\n\n## 邊界\n僅改操作手冊。\n\nAgora-Doc: docs-only\n"
)


class CommitDocTests(unittest.TestCase):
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
