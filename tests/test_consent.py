"""Outbound consent tests with a temporary home and store."""

import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from agoralib import consent, snapshot


class ConsentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name).resolve()
        self.root = base / "work space"
        self.other = base / "work space-other"
        self.root.mkdir()
        self.other.mkdir()
        self.home = base / "home"
        self.store = self.home / ".agora" / "consents.json"
        self.now = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
        self.expires = self.now + timedelta(hours=2)
        self._patch(Path, "home", return_value=self.home)
        self._patch(os, "environ", os.environ.copy())
        os.environ.pop(consent.STORE_ENV, None)

    def _patch(self, obj, name, *args, **kwargs):
        change = patch.object(obj, name, *args, **kwargs)
        change.start()
        self.addCleanup(change.stop)

    def grant(self, workspace=None, **overrides):
        options = {
            "recipients": ["claude", "codex"],
            "purpose": "審查變更",
            "data_classes": ["原始碼", "測試摘要"],
            "allow_paths": ["src/**", "README.md"],
            "deny_paths": ["src/private/"],
            "granted_by": "Richard",
            "now": self.now,
            "expires_at": self.expires,
            "store_path": self.store,
        }
        return consent.grant(workspace or self.root, **{**options, **overrides})

    def test_default_location_and_lifecycle(self):
        before = self.now - timedelta(seconds=1)
        self.assertIsNone(consent.active(self.root, self.now))
        self.assertFalse(self.store.exists())
        record = self.grant(store_path=None)
        self.assertEqual(consent.active(self.root / "src" / "..", self.now), record)
        self.assertEqual(json.loads(self.store.read_text(encoding="utf-8")), {record["workspace"]: record})
        self.assertEqual(record["workspace"], os.path.normcase(str(self.root)))
        self.assertIsNone(consent.active(self.root, before))
        self.assertIsNone(consent.active(self.root, self.expires))
        self.assertEqual(consent.active(self.root, self.expires - timedelta(microseconds=1)), record)

        revoked = self.now + timedelta(minutes=1)
        self.assertTrue(consent.revoke(self.root, now=revoked))
        self.assertFalse(consent.revoke(self.root, now=self.expires))
        self.assertFalse(consent.revoke(self.other, now=revoked))
        self.assertIsNone(consent.active(self.root, revoked))
        stored = json.loads(self.store.read_text(encoding="utf-8"))[record["workspace"]]
        self.assertEqual(stored["revoked_at"], revoked.isoformat())
        self.assertEqual(self.grant(now=revoked), consent.active(self.root, revoked))

    def test_store_override_and_workspace_isolation(self):
        alternate = self.home / "tests" / "ledger.json"
        os.environ[consent.STORE_ENV] = str(alternate)
        first = self.grant(store_path=None)
        second = self.grant(self.other, store_path=None, recipients=["antigravity"])
        self.assertEqual(consent.active(self.root, self.now), first)
        self.assertEqual(consent.active(self.other, self.now), second)
        self.assertIsNone(consent.active(self.root, self.now, store_path=self.store))
        self.assertTrue(consent.revoke(self.root, now=self.now))
        self.assertEqual(consent.active(self.other, self.now), second)
        self.assertFalse(self.store.exists())

    def test_refuses_store_inside_workspace(self):
        inside = self.root / "consents.json"
        with self.assertRaises(ValueError):
            self.grant(store_path=inside)
        self.assertIsNone(consent.active(self.root, self.now, store_path=inside))
        self.assertFalse(inside.exists())

    def test_concurrent_writers_keep_separate_workspace_records(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.grant, self.root)
            second = pool.submit(self.grant, self.other)
            first_grant, second_grant = first.result(), second.result()
        self.assertEqual(consent.active(self.root, self.now), first_grant)
        self.assertEqual(consent.active(self.other, self.now), second_grant)

    def test_failed_replace_preserves_existing_record(self):
        record = self.grant()
        with patch.object(os, "replace", side_effect=OSError("test replacement failure")):
            with self.assertRaises(OSError):
                self.grant(purpose="新的用途")
        self.assertEqual(consent.active(self.root, self.now), record)
        self.assertEqual(list(self.store.parent.glob("*.tmp")), [])

    def test_validation_rejects_missing_invalid_or_ambiguous_fields(self):
        record = self.grant()
        consent.validate(record)
        for key in record:
            with self.subTest(key=key), self.assertRaises(ValueError):
                consent.validate({k: v for k, v in record.items() if k != key})
        for overrides in (
            {"recipients": ["unknown"]}, {"recipients": "codex"}, {"recipients": []},
            {"purpose": " "}, {"data_classes": []}, {"granted_by": ""}, {"allow_paths": []},
            {"allow_paths": ["../**"]}, {"deny_paths": ["/outside/**"]},
            {"expires_at": self.now}, {"expires_at": self.now.replace(tzinfo=None)},
        ):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.grant(**overrides)
        self.assertEqual(consent.active(self.root, self.now), record)

    def test_invalid_or_miskeyed_store_fails_closed(self):
        record = self.grant(self.other)
        key = os.path.normcase(str(self.root))
        self.store.write_text(json.dumps({key: record}), encoding="utf-8")
        self.assertIsNone(consent.active(self.root, self.now))
        self.store.write_text("{", encoding="utf-8")
        self.assertIsNone(consent.active(self.root, self.now))
        with self.assertRaises(ValueError):
            self.grant()
        self.assertEqual(self.store.read_text(encoding="utf-8"), "{")

    def test_denial_precedes_allow_and_defaults_cannot_be_removed(self):
        record = self.grant(allow_paths=["**"], deny_paths=["src/private"])
        self.assertTrue({f"**/{pattern}" for pattern in snapshot.SECRET_PATTERNS} <= set(record["deny_paths"]))
        for path in (".env", "src/.ENVrc", "src/.env.example", "src/key.PEM", "src/cert.cer", "id_rsa.pub",
                     "src/id_ecdsa", "src/signing.keystore",
                     "src/.git", "src/.GIT/config", ".agora/topics/note.md", "src/.agora", "src/private/x.py"):
            with self.subTest(path=path):
                ok, reasons = consent.check(record, ["codex"], [path], self.now)
                self.assertFalse(ok)
                self.assertIn("排除規則", reasons[0])
        record["deny_paths"].remove("**/.env*")
        ok, reasons = consent.check(record, ["codex"], ["src/ok.py"], self.now)
        self.assertFalse(ok)
        self.assertIn("缺少必要", reasons[0])

    def test_checks_all_recipients_paths_and_inactive_states(self):
        record = self.grant(allow_paths=["src/*.py", "tests/**/test_?.py", "README.md"])
        ok, reasons = consent.check(record, ["codex", "claude"],
                                    [self.root / "src" / "ok.py", "tests/test_a.py",
                                     r"tests\unit\test_b.py", "README.md"], self.now)
        self.assertEqual((ok, reasons), (True, []))
        ok, reasons = consent.check(record, ["codex", "antigravity"],
                                    ["src/sub/hidden.py", "outside.py", self.other / "other.py"], self.now)
        self.assertFalse(ok)
        self.assertEqual(len(reasons), 4)
        self.assertIn("antigravity", reasons[0])
        self.assertFalse(consent.check(record, [], [], self.now)[0])
        self.assertFalse(consent.check(record, ["codex"], "README.md", self.now)[0])
        self.assertTrue(consent.check(record, ["codex"], [], self.now)[0])

        revoked = {**record, "revoked_at": self.now.isoformat()}
        for value, now, reason in ((None, self.now, "沒有同意紀錄"), (revoked, self.now, "已撤銷"),
                                   (record, self.expires, "已過期"),
                                   (record, self.now - timedelta(seconds=1), "尚未生效")):
            with self.subTest(reason=reason):
                ok, reasons = consent.check(value, ["codex"], ["README.md"], now)
                self.assertFalse(ok)
                self.assertIn(reason, reasons[0])

    def test_traversal_and_alternate_streams_are_rejected(self):
        record = self.grant(allow_paths=["**"])
        for path in ("../outside.py", "src/../ok.py", "src/ok.py:extra", "C:ok.py", ".", "src/*"):
            with self.subTest(path=path):
                self.assertFalse(consent.check(record, ["codex"], [path], self.now)[0])
        if os.name == "nt":
            extended_root = "\\\\?\\" + str(self.root)
            self.assertTrue(consent.check(record, ["codex"], [extended_root + r"\src\ok.py"], self.now)[0])
            self.assertFalse(consent.check(record, ["codex"], [extended_root + r"\src\.env"], self.now)[0])

    def test_scope_applies_to_resolved_path_even_with_allowed_alias(self):
        targets = {
            self.root / "src" / "outside.py": self.other / "outside.py",
            self.root / "src" / "excluded.py": self.root / "src" / "keys.pem",
            self.root / "src" / "unlisted.py": self.root / "docs" / "other.md",
        }
        record = self.grant()
        original_resolve = Path.resolve

        def resolve(path):
            if path in targets:
                return targets[path]
            return original_resolve(path)

        with patch.object(Path, "resolve", resolve):
            for path, reason in zip(targets, ("位於工作區外", "排除規則", "超出允許範圍")):
                with self.subTest(path=path):
                    ok, reasons = consent.check(record, ["codex"], [path], self.now)
                    self.assertFalse(ok)
                    self.assertIn(reason, reasons[0])

    def test_symlink_paths_require_permission_for_entry_and_target(self):
        (self.root / "src").mkdir()
        for name, target in (("external.py", self.other), ("secret.py", self.root / ".git"),
                             ("unlisted.py", self.root / "docs"), ("ok.py", self.root / "src" / "target.py")):
            try:
                (self.root / "src" / name).symlink_to(target, target_is_directory=target == self.other)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink creation unavailable: {exc}")
        record = self.grant()
        text = "`src/external.py`, `src/secret.py`, `src/unlisted.py`, `src/ok.py`"
        paths = consent.referenced_paths(text, self.root)
        self.assertEqual(paths, ["src/external.py", "src/secret.py", "src/unlisted.py", "src/ok.py"])
        for path in paths[:-1]:
            self.assertFalse(consent.check(record, ["codex"], [path], self.now)[0], path)
        self.assertTrue(consent.check(record, ["codex"], paths[-1:], self.now)[0])

    def test_referenced_paths_include_history_and_ignore_external_paths(self):
        (self.root / "Makefile").touch()
        outside = self.other / "outside.py"
        local_uri = (self.root / "docs" / "使用 手冊.md").as_uri()
        text = (f'讀過 `{self.root / "src" / "a file.py"}`、"{outside}"，接著讀 src/new.py.\n'
                f'[說明](<{local_uri}>) 與 `{self.root / "old.txt"}`，以及 {outside.as_uri()}。\n'
                '歷史有 `src\\new.py`、`README.md`、Makefile 和 [設定](./src/.env)。\n'
                '忽略 https://example.invalid/source/test.py 和 ../outside.py。')
        self.assertEqual(consent.referenced_paths(text, self.root),
                         ["src/a file.py", "src/new.py", "docs/使用 手冊.md", "old.txt",
                          "README.md", "Makefile", "src/.env"])

    def test_markdown_paths_decode_before_scope_check(self):
        text = "[原始碼](src/old%20name.py#L17) 與 [舊設定](./src/%2eenv?view=raw)，另見 [外站](https://test.invalid/src/hide.py)。"
        paths = consent.referenced_paths(text, self.root)
        self.assertEqual(paths, ["src/old name.py", "src/.env"])
        ok, reasons = consent.check(self.grant(), ["codex"], paths, self.now)
        self.assertFalse(ok)
        self.assertEqual(len(reasons), 1)
        self.assertIn("排除規則", reasons[0])

    def test_summary_includes_scope_and_platform_review(self):
        record = self.grant()
        message = consent.summary(record, now=self.now)
        for value in ("claude、codex", "審查變更", "原始碼、測試摘要", "src/**", "README.md", "**/.env*",
                      "src/private", self.expires.isoformat(), "平台審核仍可能拒絕；超出範圍請另行取得使用者核准"):
            self.assertIn(value, message)
        self.assertNotIn("\n", message)
        self.assertIsNone(consent.summary(record, now=self.expires))
        self.assertIsNone(consent.summary({**record, "revoked_at": self.now.isoformat()}, now=self.now))
        self.assertIsNone(consent.summary(None))
