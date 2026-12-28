"""隔離分派局部測試（`agora test` / `agoralib.targeted`）測試。"""

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agoralib import checkqueue, cli, config, jobs, parties, targeted, trust, worktree  # noqa: E402

try:
    from ._tempdir import ResilientTemporaryDirectory
except ImportError:
    from _tempdir import ResilientTemporaryDirectory

def setUpModule():
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    env = patch.dict(os.environ, {"HOME": home.name, "USERPROFILE": home.name})
    env.start()
    unittest.addModuleCleanup(env.stop)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()


def _make_repo(tmp: str) -> Path:
    root = Path(tmp).resolve()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "user.email", "t@t")
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "alpha.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "pkg" / "lonely.py").write_text("X = 1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_alpha.py").write_text(
        "import unittest\n"
        "from pkg.alpha import VALUE\n\n"
        "class TestAlpha(unittest.TestCase):\n"
        "    def test_value(self):\n"
        "        self.assertEqual(VALUE, 1)\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_beta.py").write_text(
        "import unittest\n\n"
        "class TestBeta(unittest.TestCase):\n"
        "    def test_ok(self):\n"
        "        self.assertTrue(True)\n",
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return root


def _make_isolated_dispatch(root: Path, dispatch_id: str = "disp-test-1"):
    thread = root / ".agora" / "threads" / "t1"
    thread.mkdir(parents=True, exist_ok=True)
    meta = worktree.prepare(root, dispatch_id, ["**"], thread, worker="antigravity", title="targeted")
    meta["commands"] = {"build": None, "check": [sys.executable, "-m", "unittest", "discover", "-s", "tests"]}
    worktree.save(meta)
    cfg = config.load(root)
    cfg["check"] = meta["commands"]["check"]
    config.save(root, cfg)
    trust.grant(root)
    return thread, meta


class TestParseTargetsFile(unittest.TestCase):
    def test_ignores_comments_and_blank_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test-targets.txt"
            self.assertEqual(targeted.parse_targets_file(path), [])
            path.write_text(
                "\n"
                "# 這是註解\n"
                "   # 縮排註解\n"
                "  tests/test_alpha.py  \n"
                "\n"
                "tests/test_beta.py::TestBeta::test_ok\n"
                "   \n",
                encoding="utf-8",
            )
            self.assertEqual(
                targeted.parse_targets_file(path),
                ["tests/test_alpha.py", "tests/test_beta.py::TestBeta::test_ok"],
            )


class TestValidateTargets(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_ok.py").write_text("x = 1\n", encoding="utf-8")
        (self.root / "tests" / "note.txt").write_text("hi\n", encoding="utf-8")
        (self.root / "outside.py").write_text("x = 1\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_accepts_valid_paths_and_pytest_node_ids(self):
        self.assertEqual(
            targeted.validate_targets(["tests/test_ok.py"], self.root, "unittest"),
            ["tests/test_ok.py"],
        )
        self.assertEqual(
            targeted.validate_targets(
                ["tests/test_ok.py", "tests/test_ok.py::TestA::test_case[1]"],
                self.root,
                "pytest",
            ),
            ["tests/test_ok.py", "tests/test_ok.py::TestA::test_case[1]"],
        )

    def test_rejects_invalid_targets_as_batch_with_reasons(self):
        bad_cases = [
            "-k",
            "--maxfail=1",
            "tests/test_ok.py -v",
            "tests/../outside.py",
            "../outside.py",
            "/etc/passwd.py",
            "C:/tests/test_ok.py",
            "tests/test_*.py",
            "tests/test_?.py",
            "tests/test_[ab].py",
            "outside.py",
            "tests/note.txt",
            "tests/test_missing.py",
        ]
        # 即使混有合法目標，整批都必須拒絕並逐項列出原因
        with self.assertRaises(targeted.TargetValidationError) as ctx:
            targeted.validate_targets(["tests/test_ok.py", *bad_cases], self.root, "pytest")
        msg = str(ctx.exception)
        self.assertEqual(len(ctx.exception.errors), len(bad_cases))
        for item in bad_cases:
            self.assertIn(item, msg)

    def test_rejects_pytest_node_id_with_bad_chars_or_under_unittest(self):
        with self.assertRaises(targeted.TargetValidationError):
            targeted.validate_targets(["tests/test_ok.py::test_a"], self.root, "unittest")
        for bad in (
            "tests/test_ok.py::",
            "tests/test_ok.py::test_a;rm",
            "tests/test_ok.py::test_*",
            "tests/test_ok.py::test_a[x-y]",
            "tests/test_ok.py::TestA::::test_b",
        ):
            with self.assertRaises(targeted.TargetValidationError, msg=bad):
                targeted.validate_targets([bad], self.root, "pytest")

    def test_rejects_symlink_escaping_test_root(self):
        outside = self.root / "outside.py"
        link = self.root / "tests" / "test_escape.py"
        created_real_symlink = False
        try:
            os.symlink(outside, link)
            created_real_symlink = True
        except OSError:
            # Windows 未開啟開發人員模式時無法建立實體 symlink，改以 resolve mock 驗證
            link.write_text("x = 1\n", encoding="utf-8")

        if created_real_symlink:
            with self.assertRaises(targeted.TargetValidationError) as ctx:
                targeted.validate_targets(["tests/test_escape.py"], self.root, "unittest")
            self.assertIn("超出測試根目錄", str(ctx.exception))
        else:
            real_resolve = Path.resolve

            def fake_resolve(path_self, *args, **kwargs):
                if path_self.name == "test_escape.py":
                    return outside
                return real_resolve(path_self, *args, **kwargs)

            with patch.object(Path, "resolve", fake_resolve):
                with self.assertRaises(targeted.TargetValidationError) as ctx:
                    targeted.validate_targets(["tests/test_escape.py"], self.root, "unittest")
                self.assertIn("超出測試根目錄", str(ctx.exception))

    def test_rejects_over_max_targets(self):
        targets = []
        for i in range(targeted.MAX_TARGETS + 1):
            p = self.root / "tests" / f"test_n{i}.py"
            p.write_text("x = 1\n", encoding="utf-8")
            targets.append(f"tests/test_n{i}.py")
        with self.assertRaises(targeted.TargetValidationError) as ctx:
            targeted.validate_targets(targets, self.root, "unittest")
        self.assertIn("超過上限", str(ctx.exception))


class TestAutoPickTargets(unittest.TestCase):
    def test_picks_changed_test_and_mapped_source_test_and_untracked(self):
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            base_sha = _git(root, "rev-parse", "HEAD")
            # 1. 改動 pkg/alpha.py → 對應到 tests/test_alpha.py
            (root / "pkg" / "alpha.py").write_text("VALUE = 2\n", encoding="utf-8")
            self.assertEqual(targeted.auto_pick_targets(root, base_sha), ["tests/test_alpha.py"])
            # 2. 改動測試檔本身 + 新增未追蹤測試檔
            (root / "tests" / "test_beta.py").write_text("# changed\n", encoding="utf-8")
            (root / "tests" / "test_gamma.py").write_text("# new\n", encoding="utf-8")
            self.assertEqual(
                targeted.auto_pick_targets(root, base_sha),
                ["tests/test_alpha.py", "tests/test_beta.py", "tests/test_gamma.py"],
            )

    def test_returns_empty_when_no_matching_test_exists(self):
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            base_sha = _git(root, "rev-parse", "HEAD")
            (root / "pkg" / "lonely.py").write_text("X = 2\n", encoding="utf-8")
            self.assertEqual(targeted.auto_pick_targets(root, base_sha), [])


class TestBuildCommandsAndExecution(unittest.TestCase):
    def test_pytest_and_unittest_argv_building(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "tests").mkdir()
            (root / "tests" / "test_a.py").write_text("", encoding="utf-8")
            (root / "tests" / "test_b.py").write_text("", encoding="utf-8")

            # pytest
            pytest_cmds = targeted.build_commands(
                "/py", "pytest", ["tests/test_a.py", "tests/test_b.py::test_x"], root
            )
            self.assertEqual(
                pytest_cmds,
                [["/py", "-m", "pytest", "-p", "no:cacheprovider", "tests/test_a.py", "tests/test_b.py::test_x"]],
            )

            # unittest without tests/__init__.py (must omit -t <root> so discover works)
            unit_cmds_no_init = targeted.build_commands(
                "/py", "unittest", ["tests/test_a.py", "tests/test_b.py"], root
            )
            self.assertEqual(
                unit_cmds_no_init,
                [
                    ["/py", "-m", "unittest", "discover", "-s", "tests", "-p", "test_a.py"],
                    ["/py", "-m", "unittest", "discover", "-s", "tests", "-p", "test_b.py"],
                ],
            )

            # unittest with tests/__init__.py (includes -t <root>)
            (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
            unit_cmds_with_init = targeted.build_commands(
                "/py", "unittest", ["tests/test_a.py"], root
            )
            self.assertEqual(
                unit_cmds_with_init,
                [["/py", "-m", "unittest", "discover", "-s", "tests", "-p", "test_a.py", "-t", str(root)]],
            )

    def test_unittest_runs_with_and_without_init_py(self):
        for with_init in (False, True):
            with self.subTest(with_init=with_init), ResilientTemporaryDirectory() as tmp:
                root = _make_repo(tmp)
                if with_init:
                    (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
                cmds = targeted.build_commands(sys.executable, "unittest", ["tests/test_alpha.py"], root)
                res = targeted.execute_commands(cmds, root, "unittest", timeout=30)
                self.assertEqual(res["exit_code"], 0, res["output"])
                self.assertIn("Ran 1 test", res["output"])

    def test_timeout_kills_process_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "tests").mkdir()
            (root / "tests" / "test_slow.py").write_text(
                "import time, unittest\n\n"
                "class TestSlow(unittest.TestCase):\n"
                "    def test_hang(self):\n"
                "        time.sleep(30)\n",
                encoding="utf-8",
            )
            cmds = targeted.build_commands(sys.executable, "unittest", ["tests/test_slow.py"], root)
            start = time.monotonic()
            res = targeted.execute_commands(cmds, root, "unittest", timeout=0.5)
            elapsed = time.monotonic() - start
            self.assertTrue(res["timed_out"])
            self.assertNotEqual(res["exit_code"], 0)
            self.assertIn("逾時", res["output"])
            self.assertLess(elapsed, 15.0)

    def test_zero_tests_collected_is_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "tests").mkdir()
            (root / "tests" / "test_empty.py").write_text("X = 1\n", encoding="utf-8")
            cmds = targeted.build_commands(sys.executable, "unittest", ["tests/test_empty.py"], root)
            res = targeted.execute_commands(cmds, root, "unittest", timeout=30)
            self.assertNotEqual(res["exit_code"], 0)
            self.assertIn("零個測試", res["output"])

    def test_subprocess_does_not_inherit_agora_controller_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "tests").mkdir()
            (root / "tests" / "test_env.py").write_text(
                "import os, unittest\n\n"
                "class TestEnv(unittest.TestCase):\n"
                "    def test_clean_env(self):\n"
                "        for k in ('AGORA_CHECK_RECORD', 'AGORA_LOCKED_COMMANDS', 'AGORA_DISPATCH_MANIFEST', 'AGORA_DISPATCH_ID'):\n"
                "            self.assertNotIn(k, os.environ)\n",
                encoding="utf-8",
            )
            cmds = targeted.build_commands(sys.executable, "unittest", ["tests/test_env.py"], root)
            dirty_env = {
                **os.environ,
                worktree.RECORD_ENV: "record.json",
                parties.LOCKED_ENV: "{}",
                worktree.MANIFEST_ENV: "manifest.json",
                worktree.DISPATCH_ENV: "d1",
            }
            res = targeted.execute_commands(cmds, root, "unittest", env=dirty_env, timeout=30)
            self.assertEqual(res["exit_code"], 0, res["output"])


class TestIsolatedWorkflowAndSlots(unittest.TestCase):
    def test_refuses_outside_isolated_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop(worktree.MANIFEST_ENV, None)
                with self.assertRaises(SystemExit) as ctx:
                    targeted.cmd_test(ws, argparse.Namespace())
            self.assertIn("只能在隔離分派中使用", str(ctx.exception.code))
            self.assertIn("agora check", str(ctx.exception.code))

    def test_auto_pick_empty_exits_nonzero_with_targets_path(self):
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            _, meta = _make_isolated_dispatch(root)
            wt = Path(meta["worktree"])
            (wt / "pkg" / "lonely.py").write_text("X = 99\n", encoding="utf-8")
            env = worktree.environment(meta)
            with patch.dict(os.environ, env):
                ws = cli.Workspace(wt)
                with self.assertRaises(SystemExit) as ctx:
                    targeted.cmd_test(ws, argparse.Namespace())
            msg = str(ctx.exception.code)
            self.assertIn(str(targeted.targets_file_path(meta)), msg)

    def test_runner_inference_failure_adds_guidance_but_invalid_target_does_not(self):
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            _, meta = _make_isolated_dispatch(root)
            wt = Path(meta["worktree"])
            targeted.targets_file_path(meta).write_text("tests/missing.py\n", encoding="utf-8")
            for check in (["python", "-c", "pass"], meta["commands"]["check"]):
                cfg = config.load(root)
                cfg["check"] = check
                config.save(root, cfg)
                meta["commands"]["check"] = check
                worktree.save(meta)
                trust.grant(root)
                with self.subTest(check=check), \
                        patch.dict(os.environ, worktree.environment(meta)), \
                        patch.dict(os.environ, {parties.LOCKED_ENV: json.dumps({"check": check})}), \
                        patch.object(cli, "checked_task_environment", lambda ws, refresh=False: _noop_ctx()), \
                        patch.object(targeted, "auto_pick_targets") as auto_pick, \
                        patch.object(worktree, "python_path", return_value=Path(sys.executable)):
                    with self.assertRaises(SystemExit) as caught:
                        targeted.run_targeted_tests(cli.Workspace(wt))
                    message = str(caught.exception.code)
                    auto_pick.assert_not_called()
                    if "-c" in check:
                        self.assertIn("無法推導測試框架", message)
                        self.assertTrue(message.endswith(targeted.UNAVAILABLE_GUIDANCE))
                    else:
                        with self.assertRaises(targeted.TargetValidationError) as expected:
                            targeted.validate_targets(["tests/missing.py"], wt, "unittest")
                        self.assertEqual(message, str(expected.exception))

    def test_end_to_end_isolated_test_writes_log_and_never_touches_check_result(self):
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            _, meta = _make_isolated_dispatch(root)
            wt = Path(meta["worktree"])
            targets_file = targeted.targets_file_path(meta)
            (wt / "pkg" / "alpha.py").write_text("VALUE = 1  # changed\n", encoding="utf-8")
            with (wt / "tests" / "test_beta.py").open("a", encoding="utf-8") as stream:
                stream.write("# changed\n")
            (wt / "tests" / "test_first.py").write_text(
                (wt / "tests" / "test_beta.py").read_text(encoding="utf-8"), encoding="utf-8",
            )
            targets_file.write_text("# comment\ntests/test_first.py\ntests/test_beta.py\n", encoding="utf-8")
            env = worktree.environment(meta)
            env[parties.LOCKED_ENV] = json.dumps(meta["commands"], ensure_ascii=False)
            out = io.StringIO()
            with patch.dict(os.environ, env), \
                    patch.object(cli, "checked_task_environment", lambda ws, refresh=False: _noop_ctx()), \
                    patch.object(worktree, "python_path", return_value=Path(sys.executable)), \
                    patch("sys.stdout", out):
                ws = cli.Workspace(wt)
                code = targeted.run_targeted_tests(ws, timeout=30)
            self.assertEqual(code, 0, out.getvalue())
            lines = [line for line in out.getvalue().splitlines() if line.strip()]
            self.assertEqual(lines[0], "測試目標（目標檔 2 個＋依變更補上 1 個，共 3 個）："
                                       "tests/test_first.py, tests/test_beta.py, tests/test_alpha.py")
            self.assertIn("本次依變更推導的候選均已納入", lines[1])
            self.assertIn("局部測試，不作為提交依據", lines[-1])
            self.assertIn("exit=0", lines[-1])
            logs = list(Path(meta["manifest"]).parent.glob("test-*.log"))
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].read_text(encoding="utf-8").count("Ran 1 test"), 3)
            # 寫入小型 test-last.json 供 status／結案摘要輕量讀取
            last_json = Path(meta["manifest"]).parent / targeted.LAST_RESULT_FILENAME
            self.assertTrue(last_json.is_file())
            last_data = json.loads(last_json.read_text(encoding="utf-8"))
            self.assertEqual(last_data["exit_code"], 0)
            self.assertTrue(last_data["passed"])
            self.assertEqual(last_data["tests_count"], 3)
            self.assertEqual(last_data["targets_count"], 3)
            self.assertEqual(last_data["auto_added"], ["tests/test_alpha.py"])
            self.assertEqual(last_data["auto_skipped"], [])
            self.assertEqual(last_data["partial_nodes"], [])
            self.assertEqual(last_data["log"], logs[0].name)
            # 不寫 meta.check_result
            fresh_meta = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
            self.assertIsNone(fresh_meta.get("check_result"))

    def test_auto_candidates_respect_limit_module_format_and_pytest_nodes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            paths = [f"tests/test_{i}.py" for i in range(21)]
            invalid_module = "tests/test_bad-name.py"
            for path in [*paths, invalid_module]:
                (root / path).touch()

            explicit = targeted.validate_targets(paths[:18], root, "unittest")
            added, skipped, partial = targeted._merge_auto_targets(explicit, paths[18:], root, "unittest", None)
            self.assertEqual(added, paths[18:20])
            self.assertEqual(skipped, [{"target": paths[20], "reason": "超過上限 20 個"}])
            self.assertEqual(partial, [])

            explicit = targeted.validate_targets(paths[:1], root, "unittest", target_format="module")
            added, skipped, _ = targeted._merge_auto_targets(
                explicit, [invalid_module, paths[1]], root, "unittest", "module",
            )
            self.assertEqual(added, [paths[1]])
            self.assertEqual(skipped[0]["target"], invalid_module)
            self.assertIn("有效 Python 模組名", skipped[0]["reason"])

            node = f"{paths[0]}::test_a"
            explicit = targeted.validate_targets([node], root, "pytest")
            added, skipped, partial = targeted._merge_auto_targets(explicit, paths[:2], root, "pytest", None)
            self.assertEqual(added, [paths[1]])
            self.assertEqual(partial, [paths[0]])
            self.assertEqual(skipped, [{"target": paths[0], "reason": "目標檔已指定節點，僅跑指定節點"}])
            self.assertEqual(targeted.build_commands("python", "pytest", explicit + added, root)[0][-2:],
                             [node, paths[1]])

    def test_empty_targets_file_runs_discovered_targets(self):
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            _, meta = _make_isolated_dispatch(root)
            wt = Path(meta["worktree"])
            (wt / "pkg" / "alpha.py").write_text("VALUE = 1  # changed\n", encoding="utf-8")
            targeted.targets_file_path(meta).write_text("# no explicit targets\n", encoding="utf-8")
            env = worktree.environment(meta)
            env[parties.LOCKED_ENV] = json.dumps(meta["commands"])
            out = io.StringIO()
            with patch.dict(os.environ, env), \
                    patch.object(cli, "checked_task_environment", lambda ws, refresh=False: _noop_ctx()), \
                    patch.object(worktree, "python_path", return_value=Path(sys.executable)), \
                    patch("sys.stdout", out):
                self.assertEqual(targeted.run_targeted_tests(cli.Workspace(wt), timeout=30), 0, out.getvalue())
            self.assertIn("目標檔 0 個＋依變更補上 1 個，共 1 個", out.getvalue().splitlines()[0])
            record = targeted.latest_test_record(Path(meta["manifest"]).parent)
            self.assertEqual(record["targets"], ["tests/test_alpha.py"])
            self.assertEqual(record["tests_count"], 1)

    def test_test_slots_and_check_slots_do_not_block_each_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            entered = threading.Event()
            release = threading.Event()

            def hold_check_slot():
                with checkqueue.acquire_slot(root, limit=1, label="full-check", output=lambda _: None):
                    entered.set()
                    release.wait(timeout=10)

            t = threading.Thread(target=hold_check_slot)
            t.start()
            try:
                self.assertTrue(entered.wait(timeout=5))
                # check-slots 已滿（1/1），但 test-slots 互不佔用，應立即取得
                start = time.monotonic()
                with checkqueue.acquire_slot(
                    root,
                    limit=targeted.TEST_CONCURRENCY,
                    label="targeted",
                    dirname=checkqueue.TEST_SLOTS_DIRNAME,
                    output=lambda _: None,
                ) as slot:
                    self.assertEqual(slot["slot_path"].parent.name, checkqueue.TEST_SLOTS_DIRNAME)
                self.assertLess(time.monotonic() - start, 3.0)
            finally:
                release.set()
                t.join(timeout=5)

    def test_same_dispatch_cannot_run_targeted_test_concurrently(self):
        with tempfile.TemporaryDirectory() as tmp:
            dispatch_dir = Path(tmp)
            with targeted.dispatch_test_lock(dispatch_dir):
                with self.assertRaises(targeted.TargetedError) as ctx:
                    with targeted.dispatch_test_lock(dispatch_dir):
                        pass
            self.assertIn("同時只能執行一次", str(ctx.exception))


class TestPermissionsAndPrompts(unittest.TestCase):
    def test_agent_commands_antigravity_permissions_and_outdated_status(self):
        self.assertIn("test", cli.AGENT_COMMANDS)
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            ws = cli.Workspace(Path(tmp))
            with patch.dict(os.environ, {parties.NESTED_ENV: ""}), \
                    patch.object(Path, "home", return_value=Path(home)), \
                    patch.object(cli, "INSTALL_WRITES", Path(home) / "install_writes.jsonl"), \
                    patch("sys.stdout", io.StringIO()):
                cli.cmd_install(ws, None)
                settings_path = Path(home) / ".gemini" / "antigravity-cli" / "settings.json"
                data = json.loads(settings_path.read_text(encoding="utf-8"))
                allow = data["permissions"]["allow"]
                plan = cli.install_plan(ws.root)
                expected_rule = f"command({plan['cmd']} test)"
                self.assertIn(expected_rule, allow)
                self.assertEqual(cli.install_status(ws)["state"], "installed")

                # 模擬舊安裝（不含 test）：install_status 應判為 outdated
                data["permissions"]["allow"] = [r for r in allow if not r.endswith(" test)")]
                settings_path.write_text(json.dumps(data), encoding="utf-8")
                status = cli.install_status(ws)
                self.assertEqual(status["state"], "outdated")
                self.assertIn("Antigravity 指令權限", status["outdated"])

    def test_claude_allowed_tools_includes_test(self):
        seen = {}

        def fake_run(cmd, *args, **kwargs):
            seen["cmd"] = cmd
            return [{"type": "result", "result": "ok", "session_id": "s"}], ""

        with tempfile.TemporaryDirectory() as tmp, patch.object(parties, "_run", fake_run), \
                patch.object(parties.quota, "find_claude", return_value="mock-claude"), \
                patch.object(parties.sandbox, "require_network"):
            parties.call_claude("做事", None, {}, True, Path(tmp), 60, Path(tmp))
        self.assertIn(f"Bash({parties.agora_cmd()} test*)", seen["cmd"])

    def test_codex_and_antigravity_receive_test_slots_in_add_dirs(self):
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            thread, meta = _make_isolated_dispatch(root)
            test_slots = checkqueue.slots_dir(root, dirname=checkqueue.TEST_SLOTS_DIRNAME)
            test_slots.mkdir(parents=True, exist_ok=True)
            seen_codex = {}

            def fake_run_codex(cmd, *args, **kwargs):
                seen_codex["cmd"] = cmd
                return [{"type": "thread.started", "thread_id": "th1"},
                        {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}], ""

            with patch.object(parties, "_run", fake_run_codex), \
                    patch.object(parties.quota, "find_codex", return_value="mock-codex"), \
                    patch.object(parties.sandbox, "require_network"), \
                    patch.object(parties.quota, "update_codex_snapshot_from_session"):
                parties.call_codex(
                    "hi", None, {"add_dirs": [str(thread), str(test_slots)]},
                    True, Path(meta["worktree"]), 30, thread,
                )
            add_dirs = [seen_codex["cmd"][i + 1] for i, x in enumerate(seen_codex["cmd"]) if x == "--add-dir"]
            self.assertIn(str(test_slots), add_dirs)

    def test_resolve_runner_errors_on_unknown_framework_or_missing_pytest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with self.assertRaises(targeted.TargetedError) as ctx:
                targeted.resolve_runner(root, ["npm", "test"])
            self.assertIn("無法推導測試框架", str(ctx.exception))
            self.assertIn(".agora/config.json", str(ctx.exception))
            self.assertIn("check_framework", str(ctx.exception))
            self.assertIn("target_format", str(ctx.exception))

            with self.assertRaises(targeted.TargetedError) as ctx_multi:
                targeted.resolve_runner(root, [["python", "-V"], ["npm", "test"]])
            self.assertIn(".agora/config.json", str(ctx_multi.exception))
            self.assertIn("check_framework", str(ctx_multi.exception))
            self.assertIn("target_format", str(ctx_multi.exception))

            with patch.object(cli, "has_module", return_value=False):
                with self.assertRaises(targeted.TargetedError) as ctx:
                    targeted.resolve_runner(root, [sys.executable, "-m", "pytest", "-q"])
                self.assertIn("缺少測試套件", str(ctx.exception))

            with patch.object(cli, "has_module", return_value=True):
                info = targeted.resolve_runner(root, [sys.executable, "-m", "pytest", "-q"])
                self.assertEqual(info["framework"], "pytest")
                self.assertEqual(info["python"], os.path.abspath(sys.executable))

    def test_cmd_work_prompt_and_add_dirs_for_isolated_vs_non_isolated(self):
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            ws = cli.Workspace(root)
            thread, meta = _make_isolated_dispatch(root, "disp-prompt-1")
            state = {
                "topic": "t",
                "parties": {"claude": {"session_id": None, "seen": 0, "model": None},
                            "codex": {"session_id": None, "seen": 0, "model": None}},
                "messages": [],
                "relay": {
                    "worker": "codex", "from": "claude", "handoff": "工作單", "rounds": 0,
                    "status": "starting", "dispatch_created": True,
                    **{k: meta.get(k) for k in worktree.FIELDS},
                    "allowed_paths": meta["allowed_paths"],
                },
            }
            cli.save_state(thread, state)
            (thread / "transcript.md").write_text("", encoding="utf-8")
            (thread / "progress.md").write_text("# 進度\n", encoding="utf-8")
            (thread / "control.json").write_text('{"stop_requested": false}', encoding="utf-8")

            seen = {}

            def fake_codex(prompt, session_id, opts, work, workspace, timeout, scratch, live=None):
                seen["prompt"] = prompt
                seen["add_dirs"] = list(opts.get("add_dirs") or [])
                return "完成一步\n【已暫停】", "s1", "1s"

            with patch.dict(cli.CALLERS, {"codex": fake_codex}), \
                    patch.object(cli.sandbox, "network_restricted", return_value=False), \
                    patch.object(cli.sandbox, "is_codex_sandbox", return_value=False), \
                    patch.object(cli, "party_usage", return_value={"remaining_pct": 80, "resets_at": time.time() + 3600, "updated_at": time.time()}), \
                    patch.object(cli, "git_status", return_value=""), \
                    patch.object(cli.quota, "refresh"), \
                    patch.object(worktree, "setup_environment"), \
                    patch.object(worktree, "python_path", return_value=Path(sys.executable)), \
                    patch.object(cli.shares, "dispatch_state", return_value={"dispatches": {"disp-prompt-1": {}}}), \
                    patch.object(cli.shares, "recover_dispatch", return_value={"dispatches": {"disp-prompt-1": {}}}), \
                    patch("sys.stdout", io.StringIO()):
                cli.cmd_work(ws, argparse.Namespace(thread="t1", dispatch_id="disp-prompt-1", run_id=None))

            self.assertIn("agora test", seen["prompt"].replace(cli.agora_cmd(), "agora"))
            self.assertIn(str(targeted.targets_file_path(meta)), seen["prompt"])
            expected_test_slots = str(checkqueue.slots_dir(root, dirname=checkqueue.TEST_SLOTS_DIRNAME))
            self.assertIn(expected_test_slots, seen["add_dirs"])

            # 非隔離分派不提 agora test
            state_non_iso = {
                "topic": "t",
                "parties": {"claude": {"session_id": None, "seen": 0, "model": None},
                            "codex": {"session_id": None, "seen": 0, "model": None}},
                "messages": [],
                "relay": {"worker": "codex", "from": "claude", "handoff": "工作單", "rounds": 0, "status": "starting"},
            }
            cli.save_state(thread, state_non_iso)
            seen_non_iso = {}

            def fake_codex_non_iso(prompt, session_id, opts, work, workspace, timeout, scratch, live=None):
                seen_non_iso["prompt"] = prompt
                return "完成一步\n【已暫停】", "s1", "1s"

            with patch.dict(cli.CALLERS, {"codex": fake_codex_non_iso}), \
                    patch.object(cli.sandbox, "network_restricted", return_value=False), \
                    patch.object(cli.sandbox, "is_codex_sandbox", return_value=False), \
                    patch.object(cli, "party_usage", return_value=None), \
                    patch.object(cli, "git_status", return_value=""), \
                    patch.object(cli.quota, "refresh"), \
                    patch("sys.stdout", io.StringIO()):
                cli.cmd_work(ws, argparse.Namespace(thread="t1"))

            self.assertNotIn("agora test", seen_non_iso["prompt"].replace(cli.agora_cmd(), "agora"))


class TestUntestedFlagAndSummaries(unittest.TestCase):
    def _run_status(self, ws, thread_name, *, as_json=False):
        out = io.StringIO()
        with patch("sys.stdout", out), patch.object(cli.checkqueue, "matching_verifications", return_value=[]):
            cli.cmd_status(ws, argparse.Namespace(thread=thread_name, wait=None, json=as_json))
        return json.loads(out.getvalue()) if as_json else out.getvalue()

    def _run_work_once(self, root, thread, meta, *, worker="codex", reply="完成\n【工作完成】",
                       missing_agy_cmds=(), resume_count=0, resume_added_paths=(), prompts=None):
        ws = cli.Workspace(root)
        cfg = config.load(root)
        for key in ("build", "check", "test", "check_framework"):
            if key in (meta.get("commands") or {}):
                cfg[key] = meta["commands"][key]
        config.save(root, cfg)
        trust.grant(root)
        did = meta["dispatch_id"]
        python = worktree.python_path(Path(meta["worktree"]))
        python.parent.mkdir(parents=True, exist_ok=True)
        python.touch()
        state = {
            "topic": "untested-flag",
            "parties": {"claude": {"session_id": None, "seen": 0, "model": None},
                        worker: {"session_id": None, "seen": 0, "model": None}},
            "messages": [],
            "relay": {
                "worker": worker, "from": "claude", "handoff": "工作單", "rounds": 0,
                "status": "starting", "dispatch_created": True,
                "resume_count": resume_count,
                "resume_added_paths": resume_added_paths,
                **{k: meta.get(k) for k in worktree.FIELDS},
                "allowed_paths": meta["allowed_paths"],
            },
        }
        cli.save_state(thread, state)
        (thread / "transcript.md").write_text("", encoding="utf-8")
        (thread / "progress.md").write_text("# 進度\n", encoding="utf-8")
        (thread / "control.json").write_text('{"stop_requested": false}', encoding="utf-8")

        def fake_worker(prompt, session_id, opts, work, workspace, timeout, scratch, live=None):
            if prompts is not None:
                prompts.append(prompt.replace(cli.agora_cmd(), "agora"))
            return reply, "s1", "1s"

        def fake_finalize(task_meta, run_check, can_commit=lambda: True):
            task_meta.update(commit_status="committed", commit_sha="a" * 40)
            worktree.save(task_meta)
            return task_meta

        with patch.dict(cli.CALLERS, {worker: fake_worker}), \
                patch.object(cli.sandbox, "network_restricted", return_value=False), \
                patch.object(cli.sandbox, "is_codex_sandbox", return_value=False), \
                patch.object(cli, "missing_agy_commands", return_value=tuple(missing_agy_cmds)), \
                patch.object(cli, "party_usage", return_value={"remaining_pct": 80, "resets_at": time.time() + 3600, "updated_at": time.time()}), \
                patch.object(cli, "git_status", return_value=""), \
                patch.object(cli.quota, "refresh"), \
                patch.object(worktree, "setup_environment"), \
                patch.object(worktree, "finalize", side_effect=fake_finalize), \
                patch.object(cli.shares, "dispatch_state", return_value={"dispatches": {did: {}}}), \
                patch.object(cli.shares, "recover_dispatch", return_value={"dispatches": {did: {}}}), \
                patch("sys.stdout", io.StringIO()):
            cli.cmd_work(ws, argparse.Namespace(thread=thread.name, dispatch_id=did, run_id=None))
        return ws, cli.load_state(thread)["relay"]

    def test_resume_scope_reminder_requires_targeted_test_offered(self):
        for added_paths, missing_test in ((["pkg/alpha.py"], False), (["pkg/alpha.py"], True), ([], False)):
            with self.subTest(added_paths=added_paths, missing_test=missing_test), \
                    ResilientTemporaryDirectory() as tmp:
                root = _make_repo(tmp)
                thread, meta = _make_isolated_dispatch(root)
                prompts = []
                _, relay = self._run_work_once(
                    root, thread, meta, worker="antigravity", resume_count=1,
                    resume_added_paths=added_paths, missing_agy_cmds=("test",) if missing_test else (),
                    prompts=prompts,
                )
                self.assertEqual(relay["targeted_test_offered"], not missing_test)
                self.assertEqual("再補上依變更推導的有效候選" in prompts[0], not missing_test)
                self.assertEqual("請依擴大的範圍更新 `test-targets.txt`" in prompts[0],
                                 bool(added_paths) and not missing_test)

    def test_test_summary_includes_selection_and_accepts_legacy_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            dispatch_dir = Path(tmp)
            relay = {"targeted_test_offered": True}
            legacy = {"passed": True, "tests_count": 4, "targets_count": 2}
            targeted._write_last_result(dispatch_dir, legacy)
            summary = targeted.dispatch_test_summary(relay, dispatch_dir=dispatch_dir)
            self.assertEqual(summary["summary"], "最後一次 agora test：通過（4 項）｜共 2 個目標")
            self.assertEqual(summary["auto_added"], [])
            self.assertEqual(summary["auto_skipped"], [])
            self.assertEqual(summary["partial_nodes"], [])

            record = dict(legacy, auto_added=["tests/test_alpha.py"], auto_skipped=[], partial_nodes=[])
            self.assertIn("本次依變更推導的候選均已納入", targeted.format_test_result(record))
            record["partial_nodes"] = ["tests/test_beta.py"]
            record["auto_skipped"] = [{"target": "tests/test_beta.py", "reason": "目標檔已指定節點，僅跑指定節點"}]
            targeted._write_last_result(dispatch_dir, record)
            summary = targeted.dispatch_test_summary(relay, dispatch_dir=dispatch_dir)
            self.assertEqual(summary["summary"], targeted.format_test_result(record))
            self.assertIn("共 2 個目標｜依變更補上 1 個", summary["summary"])
            self.assertIn("依變更推導略過 1 個：tests/test_beta.py（目標檔已指定節點，僅跑指定節點）", summary["summary"])
            self.assertIn("僅跑指定節點：tests/test_beta.py", summary["summary"])
            self.assertEqual(summary["auto_added"], record["auto_added"])
            self.assertEqual(summary["auto_skipped"], record["auto_skipped"])
            self.assertEqual(summary["partial_nodes"], record["partial_nodes"])

    def test_offered_without_record_warns_in_status_completions_and_system_note(self):
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            thread, meta = _make_isolated_dispatch(root, "disp-untested-1")
            ws, relay = self._run_work_once(root, thread, meta)
            self.assertTrue(relay.get("targeted_test_offered"))

            status_text = self._run_status(ws, thread.name)
            self.assertIn(targeted.UNTESTED_WARNING, status_text)
            status_json = self._run_status(ws, thread.name, as_json=True)
            self.assertFalse(status_json["targeted_test"]["executed"])
            self.assertEqual(status_json["targeted_test"]["warning"], targeted.UNTESTED_WARNING)

            transcript = (thread / "transcript.md").read_text(encoding="utf-8")
            self.assertIn(targeted.UNTESTED_WARNING, transcript)

            from agoralib import completions
            items, _ = completions.snapshot(root)
            item = next(it for it in items if it.get("dispatch_id") == "disp-untested-1")
            self.assertIn(targeted.UNTESTED_WARNING, completions.describe(item))

    def test_offered_with_pass_or_fail_record_shows_last_result(self):
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            thread, meta = _make_isolated_dispatch(root, "disp-tested-pass")
            dispatch_dir = Path(meta["manifest"]).parent
            targeted._write_last_result(dispatch_dir, {
                "exit_code": 0, "passed": True, "timed_out": False,
                "tests_count": 3, "targets_count": 1, "time": "2026-11-28 12:00:00",
                "log": "test-20261128-120000.log",
            })
            ws, relay = self._run_work_once(root, thread, meta)
            self.assertTrue(relay.get("targeted_test_offered"))

            status_text = self._run_status(ws, thread.name)
            self.assertIn("最後一次 agora test：通過（3 項）", status_text)
            self.assertNotIn(targeted.UNTESTED_WARNING, status_text)
            self.assertIn("最後一次 agora test：通過（3 項）", (thread / "transcript.md").read_text(encoding="utf-8"))

            from agoralib import completions
            items, _ = completions.snapshot(root)
            item = next(it for it in items if it.get("dispatch_id") == "disp-tested-pass")
            desc = completions.describe(item)
            self.assertIn("最後一次 agora test：通過（3 項）", desc)
            self.assertNotIn(targeted.UNTESTED_WARNING, desc)

            # 改成失敗紀錄
            targeted._write_last_result(dispatch_dir, {
                "exit_code": 1, "passed": False, "timed_out": False,
                "tests_count": 2, "targets_count": 1, "time": "2026-11-28 12:05:00",
                "log": "test-20261128-120500.log",
            })
            fail_text = self._run_status(ws, thread.name)
            self.assertIn("最後一次 agora test：失敗", fail_text)
            self.assertNotIn(targeted.UNTESTED_WARNING, fail_text)

    def test_omitted_due_to_missing_permission_or_target_format_never_warns(self):
        from agoralib import completions
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            # 1) 權限不足（Antigravity 缺少 agora test 權限）
            thread1, meta1 = _make_isolated_dispatch(root, "disp-no-perm")
            prompts = []
            ws, relay1 = self._run_work_once(root, thread1, meta1, worker="antigravity", missing_agy_cmds=("test",),
                                             prompts=prompts)
            self.assertEqual(prompts[0].count("本輪缺少局部測試指令的權限"), 1)
            self.assertNotIn("沒有局部測試方式", prompts[0])
            self.assertFalse(relay1.get("targeted_test_offered"))
            self.assertNotIn(targeted.UNTESTED_WARNING, self._run_status(ws, thread1.name))
            self.assertIsNone(self._run_status(ws, thread1.name, as_json=True)["targeted_test"])
            self.assertNotIn(targeted.UNTESTED_WARNING, (thread1 / "transcript.md").read_text(encoding="utf-8"))
            items, _ = completions.snapshot(root)
            item1 = next(it for it in items if it.get("dispatch_id") == "disp-no-perm")
            self.assertNotIn(targeted.UNTESTED_WARNING, completions.describe(item1))

            # 2) 自訂入口未宣告 target_format
            (root / "ops").mkdir(exist_ok=True)
            (root / "ops" / "run_tests.py").write_text("print('ok')\n", encoding="utf-8")
            thread2, meta2 = _make_isolated_dispatch(root, "disp-no-fmt")
            meta2["commands"]["check_framework"] = {"output": "unittest", "rerun": ["ops/run_tests.py", "{ids}"]}
            worktree.save(meta2)
            ws, relay2 = self._run_work_once(root, thread2, meta2, worker="codex")
            self.assertFalse(relay2.get("targeted_test_offered"))
            self.assertNotIn(targeted.UNTESTED_WARNING, self._run_status(ws, thread2.name))
            self.assertIsNone(self._run_status(ws, thread2.name, as_json=True)["targeted_test"])
            self.assertNotIn(targeted.UNTESTED_WARNING, (thread2 / "transcript.md").read_text(encoding="utf-8"))
            items2, _ = completions.snapshot(root)
            item2 = next(it for it in items2 if it.get("dispatch_id") == "disp-no-fmt")
            self.assertNotIn(targeted.UNTESTED_WARNING, completions.describe(item2))

    def test_unavailable_runner_is_explained_and_not_offered(self):
        for worker, check, reason in (
            ("codex", ["python", "-c", "pass"], "無法推導測試框架"),
            ("antigravity", ["python", "-m", "pytest", "-q"], "未安裝 pytest"),
        ):
            with self.subTest(worker=worker), ResilientTemporaryDirectory() as tmp:
                root = _make_repo(tmp)
                thread, meta = _make_isolated_dispatch(root, "disp-unavailable")
                meta["commands"]["check"] = check
                worktree.save(meta)
                prompts = []
                with patch.object(cli, "has_module", return_value=False) as probe:
                    ws, relay = self._run_work_once(root, thread, meta, worker=worker, prompts=prompts)
                self.assertIs(relay["targeted_test_offered"], False)
                self.assertIn("沒有局部測試方式", prompts[0])
                self.assertIn(reason, prompts[0])
                self.assertIn(targeted.UNAVAILABLE_GUIDANCE, prompts[0])
                self.assertNotIn("agora test", prompts[0])
                if worker == "antigravity":
                    wt = Path(meta["worktree"]).resolve()
                    self.assertEqual(probe.call_args.args, (str(worktree.python_path(wt)), "pytest"))
                    self.assertEqual(probe.call_args.kwargs["root"], wt)
                    self.assertEqual(probe.call_args.kwargs["env"]["VIRTUAL_ENV"], str(wt / ".venv"))
                else:
                    probe.assert_not_called()
                self.assertNotIn(targeted.UNTESTED_WARNING, self._run_status(ws, thread.name))

    def test_resume_preserves_prior_test_record_without_warning(self):
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            thread, meta = _make_isolated_dispatch(root, "disp-resume-tested")
            dispatch_dir = Path(meta["manifest"]).parent
            # 續跑前已留下舊版 test-*.log（無 test-last.json 也算有執行紀錄，不重讀 log 檔）
            (dispatch_dir / "test-20261128-110000.log").write_text("Ran 1 test\nOK\n", encoding="utf-8")
            ws, relay = self._run_work_once(root, thread, meta, resume_count=1)
            self.assertTrue(relay.get("targeted_test_offered"))
            status_text = self._run_status(ws, thread.name)
            self.assertNotIn(targeted.UNTESTED_WARNING, status_text)
            self.assertIn("最後一次 agora test：已有紀錄", status_text)

    def test_checking_status_warns_early_and_pytest_count_and_timeout_format(self):
        self.assertEqual(targeted._parse_tests_count("pytest", "=== 7 passed, 1 skipped in 0.12s ===\n"), 7)
        self.assertEqual(targeted._parse_tests_count("unittest", "Ran 4 tests in 0.1s\nRan 1 test in 0.01s\n"), 5)
        self.assertEqual(
            targeted.format_test_result({"passed": False, "timed_out": True}),
            "最後一次 agora test：失敗（逾時）",
        )
        with ResilientTemporaryDirectory() as tmp:
            root = _make_repo(tmp)
            ws = cli.Workspace(root)
            thread, meta = _make_isolated_dispatch(root, "disp-checking-1")
            for status_name, expect_warn in (("running", False), ("checking", True)):
                cli.save_state(thread, {
                    "topic": "t", "parties": {}, "messages": [],
                    "relay": {
                        "worker": "codex", "from": "claude", "status": status_name, "rounds": 1,
                        "pid": 999999, "targeted_test_offered": True,
                        **{k: meta.get(k) for k in worktree.FIELDS},
                    },
                })
                with patch.object(cli, "relay_alive", return_value=True):
                    out = self._run_status(ws, thread.name)
                if expect_warn:
                    self.assertIn(targeted.UNTESTED_WARNING, out)
                else:
                    self.assertNotIn(targeted.UNTESTED_WARNING, out)


class _noop_ctx:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


if __name__ == "__main__":
    unittest.main()
