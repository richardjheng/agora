import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agoralib import config, parties


class _FakeProcess:
    def __init__(self, stdout_lines, stderr_lines=None, returncode=0):
        self.pid = 43210
        self.returncode = returncode
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("".join(stdout_lines))
        self.stderr = io.StringIO("".join(stderr_lines or ()))

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


class EnvPassthroughConfigTests(unittest.TestCase):
    def test_party_settings_reads_and_deduplicates_env_passthrough(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config.save(root, {
                "parties": {
                    "claude": {"env_passthrough": ["GH_TOKEN", "gh_token", "AGORA_REPORT_HISTORY"]},
                }
            })
            settings = config.party_settings(root)
            self.assertEqual(settings["claude"]["env_passthrough"], ["GH_TOKEN", "AGORA_REPORT_HISTORY"])
            self.assertEqual(settings["codex"]["env_passthrough"], [])
            self.assertEqual(settings["antigravity"]["env_passthrough"], [])

    def test_invalid_env_passthrough_raises_value_error(self):
        for bad in ("GH_TOKEN", [123], [""], ["BAD=KEY"], ["BAD KEY"], ["1ABC"], ["LINE1\nLINE2"]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    config.env_passthrough_setting(bad)


class EnvScrubTests(unittest.TestCase):
    def test_scrubbed_env_contains_github_and_agora_app_vars(self):
        expected = {
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GH_ENTERPRISE_TOKEN",
            "GITHUB_ENTERPRISE_TOKEN",
            "AGORA_GITHUB_APP_CONFIG",
            "AGORA_REPORT_HISTORY",
            "AGORA_REMOTE_PARTIES_CONFIG",
        }
        self.assertTrue(expected.issubset(parties.SCRUBBED_ENV))

    def test_build_subprocess_env_scrubs_case_insensitively_and_keeps_cli_proxy_system(self):
        base = {
            "GH_TOKEN": "ghp_secret_1",
            "github_token": "ghp_secret_2",
            "Gh_Enterprise_Token": "ghe_secret_3",
            "GITHUB_ENTERPRISE_TOKEN": "ghe_secret_4",
            "agora_github_app_config": "/tmp/app.json",
            "AGORA_REPORT_HISTORY": "/tmp/history.json",
            "Agora_Remote_Parties_Config": "/tmp/remote.json",
            "ANTHROPIC_API_KEY": "sk-ant-keep",
            "OPENAI_API_KEY": "sk-openai-keep",
            "GEMINI_API_KEY": "AIza-keep",
            "HTTP_PROXY": "http://127.0.0.1:8080",
            "HTTPS_PROXY": "http://127.0.0.1:8443",
            "NO_PROXY": "localhost,127.0.0.1",
            "PATH": "/usr/bin",
            "SYSTEMROOT": "C:\\Windows",
        }
        env, removed = parties.build_subprocess_env(base)
        self.assertEqual(
            set(removed),
            {
                "GH_TOKEN",
                "github_token",
                "Gh_Enterprise_Token",
                "GITHUB_ENTERPRISE_TOKEN",
                "agora_github_app_config",
                "AGORA_REPORT_HISTORY",
                "Agora_Remote_Parties_Config",
            },
        )
        for key in removed:
            self.assertNotIn(key, env)
        for kept_key in (
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "GEMINI_API_KEY",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "PATH",
            "SYSTEMROOT",
        ):
            self.assertEqual(env[kept_key], base[kept_key])
        self.assertEqual(env[parties.NESTED_ENV], "1")

    def test_passthrough_allows_selected_vars_case_insensitively(self):
        base = {
            "gh_token": "secret-gh-token",
            "GITHUB_TOKEN": "secret-github-token",
            "AGORA_GITHUB_APP_CONFIG": "/tmp/app.json",
            "ANTHROPIC_API_KEY": "sk-ant-keep",
        }
        env, removed = parties.build_subprocess_env(base, passthrough=["GH_TOKEN"])
        self.assertEqual(env["gh_token"], "secret-gh-token")
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("AGORA_GITHUB_APP_CONFIG", env)
        self.assertEqual(set(removed), {"AGORA_GITHUB_APP_CONFIG", "GITHUB_TOKEN"})

    def test_callers_scrub_env_apply_config_passthrough_and_log_keys_only(self):
        secret_gh = "SECRET_GH_VALUE_DO_NOT_LOG"
        secret_app = "SECRET_APP_CFG_DO_NOT_LOG"
        secret_report = "SECRET_REPORT_DO_NOT_LOG"

        cases = [
            (
                "claude",
                parties.call_claude,
                "agoralib.quota.find_claude",
                ['{"type":"result","result":"ok","session_id":"s1","total_cost_usd":0}\n'],
            ),
            (
                "codex",
                parties.call_codex,
                "agoralib.quota.find_codex",
                [
                    '{"type":"thread.started","thread_id":"t1"}\n',
                    '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n',
                ],
            ),
            (
                "antigravity",
                parties.call_antigravity,
                "agoralib.parties.find_agy",
                ['{"event":"result","result":{"status":"SUCCESS","response":"ok","conversation_id":"c1"}}\n'],
            ),
        ]

        for party_name, caller, finder_target, stdout_lines in cases:
            with self.subTest(party=party_name):
                with tempfile.TemporaryDirectory() as tmp:
                    workspace = Path(tmp) / "ws"
                    scratch = Path(tmp) / "thread"
                    workspace.mkdir()
                    scratch.mkdir()
                    config.save(workspace, {
                        "parties": {
                            party_name: {"env_passthrough": ["gh_token"]},
                        }
                    })

                    captured_env = {}

                    def fake_popen(cmd, **kwargs):
                        captured_env.update(kwargs["env"])
                        return _FakeProcess(stdout_lines)

                    fake_environ = {
                        "PATH": os.environ.get("PATH", ""),
                        "gh_token": secret_gh,
                        "GITHUB_TOKEN": secret_gh,
                        "AGORA_GITHUB_APP_CONFIG": secret_app,
                        "AGORA_REPORT_HISTORY": secret_report,
                        "OPENAI_API_KEY": "sk-keep-me",
                        "HTTPS_PROXY": "http://127.0.0.1:8888",
                    }
                    opts = {"_stats": {}}

                    with patch.dict(os.environ, fake_environ, clear=True), \
                            patch(finder_target, return_value="fake-cli"), \
                            patch("agoralib.parties.subprocess.Popen", side_effect=fake_popen), \
                            patch("agoralib.sandbox.require_network"):
                        reply, _, _ = caller("hello", None, opts, False, workspace, 30, scratch)

                    self.assertEqual(reply, "ok")
                    captured_folded = {k.casefold(): v for k, v in captured_env.items()}
                    # passthrough 生效，其餘黑名單移除，CLI/proxy 保留
                    self.assertEqual(captured_folded.get("gh_token"), secret_gh)
                    self.assertNotIn("github_token", captured_folded)
                    self.assertNotIn("agora_github_app_config", captured_folded)
                    self.assertNotIn("agora_report_history", captured_folded)
                    self.assertEqual(captured_folded.get("openai_api_key"), "sk-keep-me")
                    self.assertEqual(captured_folded.get("https_proxy"), "http://127.0.0.1:8888")

                    # 診斷紀錄只列被移除的鍵名，絕不含值，也不含通過 passthrough 的 gh_token/GH_TOKEN
                    self.assertEqual(
                        opts["_stats"]["scrubbed_env"],
                        ["AGORA_GITHUB_APP_CONFIG", "AGORA_REPORT_HISTORY", "GITHUB_TOKEN"],
                    )
                    progress_text = (scratch / "progress.md").read_text(encoding="utf-8")
                    self.assertIn("GITHUB_TOKEN", progress_text)
                    self.assertIn("AGORA_GITHUB_APP_CONFIG", progress_text)
                    self.assertIn("AGORA_REPORT_HISTORY", progress_text)
                    self.assertNotIn("gh_token", progress_text.casefold())
                    self.assertNotIn(secret_gh, progress_text)
                    self.assertNotIn(secret_app, progress_text)
                    self.assertNotIn(secret_report, progress_text)

    def test_no_diagnostics_written_when_nothing_scrubbed_or_scratch_equals_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            scratch = Path(tmp) / "thread"
            workspace.mkdir()
            scratch.mkdir()

            def fake_popen(cmd, **kwargs):
                return _FakeProcess(['{"type":"result","result":"ok","session_id":"s1","total_cost_usd":0}\n'])

            opts = {"_stats": {}}
            with patch.dict(os.environ, {"PATH": "/usr/bin", "ANTHROPIC_API_KEY": "sk-ok"}, clear=True), \
                    patch("agoralib.quota.find_claude", return_value="fake-claude"), \
                    patch("agoralib.parties.subprocess.Popen", side_effect=fake_popen), \
                    patch("agoralib.sandbox.require_network"):
                parties.call_claude("hello", None, opts, False, workspace, 30, scratch)

            self.assertNotIn("scrubbed_env", opts["_stats"])
            self.assertFalse((scratch / "progress.md").exists())

            with patch.dict(os.environ, {"PATH": "/usr/bin", "GH_TOKEN": "secret"}, clear=True), \
                    patch("agoralib.quota.find_claude", return_value="fake-claude"), \
                    patch("agoralib.parties.subprocess.Popen", side_effect=fake_popen), \
                    patch("agoralib.sandbox.require_network"):
                parties.call_claude("hello", None, opts, False, workspace, 30, workspace)

            self.assertFalse((workspace / "progress.md").exists())
