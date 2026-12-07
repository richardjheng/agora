"""Antigravity 額度查詢與顯示回歸測試。"""

import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agoralib import models, quota, sandbox, shares  # noqa: E402


SAMPLE_USAGE = {"command": {"data": {"groups": [
    {
        "name": "Gemini Models",
        "description": ("Models within this group: Gemini 4 Neon, Gemini 4 Carbon, Gemini 4 Hydrogen, "
                        "Orchestrator (Neon), Orchestrator (Carbon), Orchestrator (Argon)"),
        "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.7527,
             "reset_time": "2026-12-13T11:39:28Z"},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.9699,
             "reset_time": "2026-12-07T04:22:32Z"},
        ],
    },
    {
        "name": "Claude and GPT models",
        "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
        "buckets": [
            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1,
             "reset_time": "1970-01-01T00:00:00Z"},
            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1,
             "reset_time": "1970-01-01T00:00:00Z"},
        ],
    },
]}}}


class TestAgyUsage(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        temp = stack.enter_context(tempfile.TemporaryDirectory())
        root = Path(temp)
        self.cache = root / "antigravity_quota.json"
        stack.enter_context(patch.dict(os.environ, {}, clear=False))
        os.environ.pop("AGORA_INVOKED", None)
        os.environ.pop("AGORA_AGY_POOL", None)
        stack.enter_context(patch.object(quota, "AGY_CACHE", self.cache))
        stack.enter_context(patch.object(quota, "REFRESH_LOCK", root / "refresh.lock"))
        stack.enter_context(patch.object(quota, "BLOCKED_FILE", root / "blocked.json"))
        stack.enter_context(patch.object(quota, "_configured_agy_model", return_value=None))
        stack.enter_context(patch.object(quota, "find_agy", return_value="mock-agy"))
        stack.enter_context(patch.object(quota, "_LAST_AGY_ERROR", None))
        stack.enter_context(patch.object(quota, "update_codex_snapshot_from_session"))
        stack.enter_context(patch.object(quota, "probe_claude"))
        stack.enter_context(patch.object(models, "CACHE", root / "models.json"))
        self.restricted = stack.enter_context(patch.object(sandbox, "network_restricted", return_value=False))
        self.now = stack.enter_context(patch.object(quota.time, "time", return_value=1796601600))
        self.run = stack.enter_context(patch.object(quota.subprocess, "run"))

    def _reply(self, payload=SAMPLE_USAGE):
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(payload), stderr="")

    def _refresh(self, payload=SAMPLE_USAGE):
        self._reply(payload)
        quota.refresh(force=True)
        return quota._read_json(self.cache)

    def test_usage_command_and_snapshot(self):
        saved = self._refresh()
        self.run.assert_called_once_with(["mock-agy", "usage", "--json"], capture_output=True, text=True,
                                         encoding="utf-8", timeout=20, stdin=subprocess.DEVNULL, **quota.NO_WINDOW)
        self.assertEqual((saved["schema"], saved["source"], saved["updated_at"]), (3, "agy-usage", self.now.return_value))
        self.assertNotIn("default_model", saved)
        self.assertEqual(set(saved["pools"]), {"gemini", "3p"})
        usage = quota.antigravity_usage()
        self.assertEqual((usage["pool"], usage["window"]), ("gemini", "weekly"))
        self.assertAlmostEqual(usage["remaining_pct"], 75.27)
        self.assertAlmostEqual(usage["windows"]["5h"]["remaining_pct"], 96.99)
        self.assertEqual(usage["resets_at"], usage["windows"]["weekly"]["resets_at"])
        text = quota.describe("Antigravity", usage)
        self.assertIn("Gemini 每週", text)
        self.assertIn("5 小時 剩 97%", text)
        self.assertEqual(text.count("75%"), 1)

    def test_equal_remaining_uses_later_reset_and_epoch_is_absent(self):
        payload = copy.deepcopy(SAMPLE_USAGE)
        group = payload["command"]["data"]["groups"][0]
        group["buckets"][1]["remaining_fraction"] = group["buckets"][0]["remaining_fraction"]
        group["buckets"].reverse()
        saved = self._refresh(payload)
        gemini = saved["pools"]["gemini"]
        self.assertEqual((gemini["window"], gemini["resets_at"]), ("weekly", gemini["windows"]["weekly"]["resets_at"]))
        third_party = quota.antigravity_usage("Claude Opus 5.5")
        self.assertEqual(third_party["remaining_pct"], 100)
        self.assertIsNone(third_party["resets_at"])
        self.assertTrue(all(w["resets_at"] is None for w in third_party["windows"].values()))
        self.assertIn("剩 100%", quota.describe("Antigravity", third_party))

    def test_model_ids_and_labels(self):
        self._refresh()
        aliases = {"gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
                   "gemini-pro-orchestrator": "Orchestrator (Carbon)",
                   "gemini-pro-orchestrator-argon": "Orchestrator (Argon)"}
        quota._write_json(models.CACHE, {"antigravity": {
            "models": [{"id": key, "label": value} for key, value in aliases.items()]}})
        expected = {model: "gemini" for model in aliases}
        for family in ("neon", "carbon", "hydrogen"):
            for effort in ("low", "medium", "high"):
                expected[f"gemini-4-{family}-{effort}"] = "gemini"
        expected.update({"Gemini 4 Neon (High)": "gemini", "Orchestrator (Argon)": "gemini",
                         "claude-opus-5-5-high": "3p", "Claude Sonnet 5.5 (Medium)": "3p",
                         "claude-sonnet-5-5-medium": "3p", "gpt-oss-120b": "3p"})
        for model, pool in expected.items():
            with self.subTest(model=model):
                usage = quota.usage_for("antigravity", model)
                self.assertEqual(usage["pool"], pool)
                self.assertEqual(usage["windows"], usage["pools"][pool]["windows"])
        self.assertIsNone(quota.usage_for("antigravity", "Neon"))
        self.assertIsNone(quota.usage_for("antigravity", "unlisted-model"))

    def test_exact_catalog_match_precedes_family_and_detects_ambiguity(self):
        payload = copy.deepcopy(SAMPLE_USAGE)
        groups = payload["command"]["data"]["groups"]
        groups[1]["description"] += ", Orchestrator (Carbon)"
        quota._write_json(models.CACHE, {"antigravity": {"models": [
            {"id": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)"},
            {"id": "gemini-odd-id", "label": "Claude Opus 5.5 (High)"},
        ]}})
        self._refresh(payload)
        self.assertIsNone(quota.usage_for("antigravity", "Orchestrator (Carbon)"))
        self.assertIsNone(quota.usage_for("antigravity", "gemini-pro-orchestrator"))
        self.assertEqual(quota.usage_for("antigravity", "gemini-odd-id")["pool"], "3p")

    def test_changed_description_uses_family_aliases(self):
        payload = copy.deepcopy(SAMPLE_USAGE)
        for group in payload["command"]["data"]["groups"]:
            group["description"] = "New format: " + group["description"]
        self._refresh(payload)
        for model, pool in (("orchestrator-neon", "gemini"), ("gemini-4-hydrogen", "gemini"),
                            ("claude-opus-5-5-high", "3p"), ("gpt-oss", "3p")):
            with self.subTest(model=model):
                self.assertEqual(quota.usage_for("antigravity", model)["pool"], pool)
        self.assertIsNone(quota.usage_for("antigravity", "other-gemini"))
        self.assertIsNone(quota.usage_for("antigravity", "neon"))

    def test_earlier_reset_does_not_restore_whole_pool(self):
        payload = copy.deepcopy(SAMPLE_USAGE)
        weekly, five_hour = payload["command"]["data"]["groups"][0]["buckets"]
        weekly["remaining_fraction"] = 0.03
        five_hour["remaining_fraction"] = 0
        self._refresh(payload)
        self.now.return_value = quota.antigravity_usage()["windows"]["5h"]["resets_at"] + 1
        usage = quota.usage_for("antigravity", "gemini-4-neon-high")
        self.assertEqual((usage["window"], usage["remaining_pct"]), ("weekly", 3))
        self.assertEqual(shares.quota_info(usage)["effective_remaining_pct"], 3)
        self.assertEqual(quota.antigravity_usage()["remaining_pct"], 0)

    def test_failures_keep_snapshot_and_record_error(self):
        saved = self._refresh()
        self.now.return_value += quota.STALE_AFTER + 1
        broken = {
            "exit": subprocess.CompletedProcess([], 1, json.dumps(SAMPLE_USAGE), "private details"),
            "timeout": subprocess.TimeoutExpired("mock-agy", 20),
            "missing binary": FileNotFoundError(),
            "not JSON": subprocess.CompletedProcess([], 0, "Sign in to get usage", ""),
            "no groups": subprocess.CompletedProcess([], 0, '{"command":{"data":{}}}', ""),
            "no buckets": subprocess.CompletedProcess([], 0, '{"command":{"data":{"groups":[{}]}}}', ""),
            "one bucket": subprocess.CompletedProcess([], 0, json.dumps({"command": {"data": {"groups": [
                {"buckets": [SAMPLE_USAGE["command"]["data"]["groups"][0]["buckets"][0]]}
            ]}}}), ""),
        }
        for name, response in broken.items():
            with self.subTest(name=name):
                self.run.side_effect = response if isinstance(response, Exception) else None
                self.run.return_value = response
                quota.refresh(force=True)
                cached = quota._read_json(self.cache)
                self.assertEqual({k: cached[k] for k in saved}, saved)
                self.assertTrue(cached["last_error"])
                self.assertNotIn("private details", cached["last_error"])
                self.assertEqual(cached["last_error_at"], self.now.return_value)
                self.assertIn("額度未知（上次 75%", quota.describe("Antigravity", quota.antigravity_usage()))
        self._refresh()
        self.assertNotIn("last_error", quota._read_json(self.cache))

    def test_guards_keep_cache_and_skip_query(self):
        self._refresh()
        before = self.cache.read_bytes()
        self.run.reset_mock()
        for restricted, invoked in ((True, ""), (False, "1")):
            with self.subTest(restricted=restricted, invoked=invoked), patch.dict(os.environ, {"AGORA_INVOKED": invoked}):
                self.restricted.return_value = restricted
                self.assertIsNone(quota.query_antigravity())
                quota.refresh(force=True)
                self.assertEqual(self.cache.read_bytes(), before)
                self.assertEqual(quota.antigravity_usage()["pool"], "gemini")
        self.run.assert_not_called()

    def test_schema_two_is_display_only_and_does_not_supply_a_default(self):
        quota._write_json(self.cache, {"schema": 2, "default_model": "claude", "updated_at": self.now.return_value,
                                      "pools": {"claude": {"remaining_pct": 90}, "gemini": {"remaining_pct": 75}}})
        usage = quota.antigravity_usage()
        self.assertTrue(quota.is_stale(usage, 600))
        self.assertEqual((usage["pool"], usage["remaining_pct"]), ("gemini", 75))
        self.assertNotIn("default_model", usage)
        self.assertIn("額度未知", quota.describe("Antigravity", usage))
        self.assertIsNone(quota.usage_for("antigravity", "gemini-4-neon-high"))

    def test_quiet_and_json_modes_do_not_print_diagnostic_lines(self):
        with patch.object(quota, "refresh"), patch.object(quota, "_LAST_AGY_ERROR", "agy usage 逾時"), \
                patch.object(quota, "all_usage", return_value={"claude": None, "antigravity": None, "codex": None}):
            with patch("sys.stdout", io.StringIO()) as out:
                quota.main(["--refresh", "--quiet"])
                self.assertEqual(out.getvalue(), "")
            with patch("sys.stdout", io.StringIO()) as out:
                quota.main(["--refresh", "--json"])
                self.assertIn("antigravity", json.loads(out.getvalue()))
            with patch("sys.stdout", io.StringIO()) as out:
                quota.main(["--refresh"])
                self.assertIn("更新失敗", out.getvalue())


class TestDescribeStale(unittest.TestCase):
    def test_describe_shows_unknown_when_older_than_stale_after(self):
        now = time.time()
        u = {
            "remaining_pct": 100.0,
            "resets_at": None,
            "window": "gemini-4-neon",
            "window_label": "Neon",
            "updated_at": now - (quota.STALE_AFTER + 3600),
        }
        text = quota.describe("Antigravity", u)
        self.assertTrue(text.startswith("Antigravity：額度未知（上次 100%，"))
        self.assertIn("小時前", text)
        self.assertNotIn("剩 100%", text)

    def test_describe_shows_unknown_when_resets_at_passed(self):
        now = time.time()
        u = {
            "remaining_pct": 42.0,
            "resets_at": now - 60,
            "window": "gemini-4-neon",
            "window_label": "Neon",
            "updated_at": now - 600,
        }
        text = quota.describe("Antigravity", u)
        self.assertEqual(text, "Antigravity：額度未知（上次 42%，10 分鐘前）")

    def test_describe_fresh_usage_unchanged(self):
        now = time.time()
        u = {
            "remaining_pct": 89.2,
            "resets_at": now + 3600,
            "window": "gemini-4-neon",
            "window_label": "Neon",
            "updated_at": now - 120,
        }
        text = quota.describe("Antigravity", u)
        self.assertTrue(text.startswith("Antigravity 剩 89%（Neon，"))
        self.assertNotIn("額度未知", text)


if __name__ == "__main__":
    unittest.main()
