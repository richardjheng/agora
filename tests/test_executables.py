import ast
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agoralib import executables


def executable_stub(directory, name="git"):
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path = directory / f"{name}.cmd"
        path.write_text("@echo off\necho %~1 %~2\n", encoding="ascii")
    else:
        path = directory / name
        path.write_text("#!/bin/sh\nprintf '%s %s\\n' \"$1\" \"$2\"\n", encoding="ascii")
        path.chmod(0o755)
    return path


def git_stub(directory):
    return executable_stub(directory, "git")


class TrustedGitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.trusted = git_stub(self.base / "host tools")
        self.addCleanup(os.chdir, Path.cwd())

    def test_skips_process_cwd_target_and_other_agora_directories(self):
        process = git_stub(self.base / "process")
        control = self.base / "control"
        worktrees = control / ".agora" / "worktrees"
        target = git_stub(worktrees / "target")
        other = git_stub(worktrees / "other" / "bin")
        main = git_stub(control / "bin")
        os.chdir(process.parent)

        paths = ["", ".", *(str(p.parent) for p in (process, target, other, main, self.trusted))]
        with patch.dict(os.environ, {"PATH": os.pathsep.join(paths), "PATHEXT": ".CMD"}):
            self.assertEqual(executables.git(target.parent), str(self.trusted))

    def test_ignores_relative_entries_and_fails_without_trusted_git(self):
        stub = git_stub(self.base / "project" / "bin")
        os.chdir(stub.parent.parent)
        with patch.dict(os.environ, {"PATH": os.pathsep.join(["", ".", "bin"]), "PATHEXT": ".CMD"}):
            with self.assertRaisesRegex(RuntimeError, "Git.*PATH"):
                executables.git(Path.cwd())

    def test_resolves_again_for_each_target(self):
        other = git_stub(self.base / "other tools")
        paths = os.pathsep.join([str(self.trusted.parent), str(other.parent)])
        with patch.dict(os.environ, {"PATH": paths, "PATHEXT": ".CMD"}):
            self.assertEqual(executables.git(other.parent), str(self.trusted))
            self.assertEqual(executables.git(self.trusted.parent), str(other))

    def test_rejects_candidate_that_resolves_into_target(self):
        candidate = git_stub(self.base / "alias")
        target = git_stub(self.base / "target")
        real_resolve = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == candidate:
                return target
            return real_resolve(path, *args, **kwargs)

        paths = os.pathsep.join([str(candidate.parent), str(self.trusted.parent)])
        with patch.dict(os.environ, {"PATH": paths, "PATHEXT": ".CMD"}), \
                patch.object(Path, "resolve", resolve):
            self.assertEqual(executables.git(target.parent), str(self.trusted))

    @unittest.skipUnless(os.name == "nt", "requires Windows batch execution")
    def test_windows_cmd_with_spaces_and_pathext_order(self):
        self.trusted.with_suffix(".exe").touch()
        target = self.base / "target"
        target.mkdir()
        with patch.dict(os.environ, {"PATH": str(self.trusted.parent), "PATHEXT": ".CMD;.EXE"}):
            program = executables.git(target)
            self.assertEqual(Path(program), self.trusted)
            proc = subprocess.run([program, "one", "two words"], cwd=target,
                                  capture_output=True, text=True, check=True)
        self.assertEqual(proc.stdout.strip(), "one two words")

    def test_no_bare_executable_argument_vectors_in_agoralib(self):
        git_names = ("git", "git.exe", "git.cmd", "git.bat")
        cli_names = set()
        for cmd in ("claude", "codex", "agy", "agora"):
            cli_names.update((cmd, f"{cmd}.exe", f"{cmd}.cmd", f"{cmd}.bat"))
        sys_names = set()
        for cmd in (
            "tasklist", "taskkill", "cmd", "where", "powershell", "pwsh", "wmic",
            "net", "sc", "reg", "findstr", "xcopy", "robocopy", "whoami",
            "hostname", "ipconfig", "systeminfo", "schtasks", "icacls", "attrib",
            "cscript", "wscript", "mshta", "rundll32",
        ):
            sys_names.update((cmd, f"{cmd}.exe", f"{cmd}.cmd", f"{cmd}.bat"))
        # 非 subprocess 參數的既有名稱清單（各附明確理由）
        non_argv_whitelist = {
            ("cli.py", ("agora", "relay")),                   # install 檢查/安裝的 skill 名稱
            ("cli.py", ("claude", "codex", "agy", "user")),   # accept --from 的參數選項
            ("config.py", ("codex",)),                        # SANDBOX_PARTIES 設定清單位址
            ("parties.py", ("claude", "antigravity", "codex")),  # AI_PARTIES 參與方常數
            ("parties.py", ("claude", "codex")),              # _resolve_token_scope 類型判斷
            ("quota.py", ("claude", "antigravity")),          # main() 過期刷新對象
            ("quota_hook.py", ("claude", "antigravity")),     # hook 過期刷新對象
            ("worktree.py", ("claude", "codex", "agy")),      # BRANCH_PREFIXES 分支前綴
            ("worktree.py", ("claude", "codex", "agy", "user")),  # DOC_EDITORS 補寫者代號
        }
        subprocess_callees = {
            "run", "Popen", "call", "check_call", "check_output",
            "run_verification_command", "spawn", "_run",
        }
        violations = []
        for path in sorted(Path(executables.__file__).parent.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and node.args:
                    callee = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                    arg0 = node.args[0]
                    if callee in subprocess_callees and isinstance(arg0, (ast.List, ast.Tuple)) and arg0.elts:
                        first = arg0.elts[0]
                        if isinstance(first, ast.Constant) and first.value in (*git_names, *cli_names, *sys_names):
                            violations.append(f"{path.name}:{node.lineno}:call({first.value})")
                if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
                    first = node.elts[0]
                    if not isinstance(first, ast.Constant):
                        continue
                    if first.value in git_names or first.value in sys_names:
                        violations.append(f"{path.name}:{node.lineno}:{first.value}")
                    elif first.value in cli_names:
                        if (all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts)
                                and (path.name, tuple(e.value for e in node.elts)) in non_argv_whitelist):
                            continue
                        # SKILL_DIRS: (("claude", Path(...)), ("agents", Path(...)))
                        if (path.name == "cli.py" and len(node.elts) == 2
                                and isinstance(node.elts[1], ast.BinOp)):
                            continue
                        violations.append(f"{path.name}:{node.lineno}:{first.value}")
        self.assertEqual(violations, [])


class TrustedCliResolverTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.host = self.base / "host-bin"
        self.host.mkdir()
        self.workspace = self.base / "workspace"
        (self.workspace / ".agora").mkdir(parents=True)
        self.worktree = self.workspace / ".agora" / "worktrees" / "slot"
        self.worktree.mkdir(parents=True)
        self.cwd_dir = self.base / "cwd-dir"
        self.cwd_dir.mkdir()
        self.fake_home = self.base / "home"
        self.fake_home.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.cwd_dir)

    def _clean_env(self, path_entries):
        env = {
            "PATH": os.pathsep.join(str(p) for p in path_entries),
            "PATHEXT": ".CMD;.EXE",
            "CLAUDE_PATH": "",
            "CODEX_PATH": "",
            "AGY_PATH": "",
            "AGORA_WORKSPACE": "",
            "AGORA_WORKTREE": "",
            "AGORA_CONTROL_ROOT": "",
        }
        return env

    def _make_known_exe(self, rel_path: str) -> Path:
        target = self.fake_home / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("#!/bin/sh\nexit 0\n" if os.name != "nt" else "MZ", encoding="ascii")
        if os.name != "nt":
            target.chmod(0o755)
        return target

    def test_ignores_workspace_worktree_and_cwd_fakes_even_when_listed_on_path(self):
        from agoralib import parties, quota

        resolvers = (
            ("claude", quota.find_claude),
            ("codex", quota.find_codex),
            ("agy", quota.find_agy),
            ("agora", lambda workspace=None: str(parties.find_agora(workspace=workspace))),
        )
        for name, resolver in resolvers:
            with self.subTest(name=name):
                for bad_dir in (self.cwd_dir, self.workspace, self.worktree):
                    executable_stub(bad_dir, name)
                trusted = executable_stub(self.host, name)
                env = self._clean_env([self.cwd_dir, self.workspace, self.worktree, self.host])
                with patch.dict(os.environ, env), patch.object(Path, "home", return_value=self.fake_home):
                    self.assertEqual(Path(resolver(workspace=self.workspace)), trusted)

    def test_known_install_locations_take_precedence_and_reject_workspace_symlinks(self):
        from agoralib import quota

        exe_suffix = ".exe" if os.name == "nt" else ""
        known = {
            "claude": (
                self._make_known_exe(f".vscode/extensions/anthropic.claude-code-2.1.0/resources/native-binary/claude{exe_suffix}"),
                quota.find_claude,
            ),
            "codex": (
                self._make_known_exe(f".vscode/extensions/openai.chatgpt-1.5.0/bin/windows-x86_64/codex{exe_suffix}"),
                quota.find_codex,
            ),
            "agy": (
                self._make_known_exe(f".gemini/bin/agy{exe_suffix}"),
                quota.find_agy,
            ),
        }
        host_bins = {name: executable_stub(self.host, name) for name in known}
        env = self._clean_env([self.host])
        for name, (expected, resolver) in known.items():
            with self.subTest(name=name, case="preferred"), \
                    patch.dict(os.environ, env), patch.object(Path, "home", return_value=self.fake_home):
                self.assertEqual(Path(resolver(workspace=self.workspace)), expected)

            real_resolve = Path.resolve

            def resolve_into_workspace(path, *args, _bad=expected, _ws=self.workspace, **kwargs):
                if path == _bad:
                    return _ws / _bad.name
                return real_resolve(path, *args, **kwargs)

            with self.subTest(name=name, case="symlink-to-workspace-falls-back-to-trusted-path"), \
                    patch.dict(os.environ, env), \
                    patch.object(Path, "home", return_value=self.fake_home), \
                    patch.object(Path, "resolve", resolve_into_workspace):
                self.assertEqual(Path(resolver(workspace=self.workspace)), host_bins[name])

    def test_missing_executables_never_fall_back_to_bare_names(self):
        from agoralib import parties, quota

        for name in ("claude", "codex", "agy", "agora"):
            executable_stub(self.workspace, name)
            executable_stub(self.worktree, name)
        env = self._clean_env([self.workspace, self.worktree])
        with patch.dict(os.environ, env), patch.object(Path, "home", return_value=self.fake_home):
            with self.assertRaisesRegex(FileNotFoundError, "找不到 claude CLI"):
                quota.find_claude(workspace=self.workspace)
            with self.assertRaisesRegex(FileNotFoundError, "找不到 codex CLI"):
                quota.find_codex(workspace=self.workspace)
            with self.assertRaisesRegex(FileNotFoundError, "找不到 agy CLI"):
                quota.find_agy(workspace=self.workspace)
            self.assertIsNone(parties.find_agora(workspace=self.workspace))

    def test_env_overrides_require_existing_absolute_non_excluded_path(self):
        from agoralib import quota

        for env_var, resolver in (("CLAUDE_PATH", quota.find_claude),
                                  ("CODEX_PATH", quota.find_codex),
                                  ("AGY_PATH", quota.find_agy)):
            valid = executable_stub(self.host, env_var.lower())
            in_ws = executable_stub(self.workspace, env_var.lower())
            in_wt = executable_stub(self.worktree, env_var.lower())
            with self.subTest(env_var=env_var, case="valid"), \
                    patch.dict(os.environ, self._clean_env([]) | {env_var: str(valid)}):
                self.assertEqual(Path(resolver(workspace=self.workspace)), valid)
            for bad, pattern in (
                ("relative/tool", "相對路徑"),
                (str(self.host / "missing-binary"), "不存在"),
                (str(in_ws), "工作區或受控目錄內"),
                (str(in_wt), "工作區或受控目錄內"),
            ):
                with self.subTest(env_var=env_var, bad=bad), \
                        patch.dict(os.environ, self._clean_env([]) | {env_var: bad}):
                    with self.assertRaisesRegex(FileNotFoundError, pattern):
                        resolver(workspace=self.workspace)

    def test_quota_paths_report_missing_cli_without_crashing(self):
        import io
        import json
        from agoralib import quota, sandbox

        cache = self.base / "agy_quota.json"
        env = self._clean_env([self.workspace])
        with patch.dict(os.environ, env), \
                patch.object(Path, "home", return_value=self.fake_home), \
                patch.object(sandbox, "network_restricted", return_value=False), \
                patch.object(quota, "AGY_CACHE", cache), \
                patch.object(quota, "REFRESH_LOCK", self.base / "refresh.lock"), \
                patch.object(quota, "update_codex_snapshot_from_session"), \
                patch.object(quota, "all_usage", return_value={"claude": None, "antigravity": None, "codex": None}):
            os.environ.pop("AGORA_INVOKED", None)
            self.assertIsNone(quota.query_antigravity(workspace=self.workspace))
            self.assertIn("找不到 agy CLI", quota._LAST_AGY_ERROR or "")
            self.assertFalse(quota.probe_claude(workspace=self.workspace))
            self.assertIn("找不到 claude CLI", quota._LAST_CLAUDE_ERROR or "")
            out = io.StringIO()
            with patch("sys.stdout", out):
                quota.main(["--refresh"], workspace=self.workspace)
            self.assertIn("找不到 agy CLI", out.getvalue())
            self.assertIn("找不到 claude CLI", out.getvalue())
            json_out = io.StringIO()
            with patch("sys.stdout", json_out):
                quota.main(["--refresh", "--json"], workspace=self.workspace)
            self.assertIn("antigravity", json.loads(json_out.getvalue()))

    def test_parties_calls_raise_call_error_when_cli_missing(self):
        from agoralib import parties, sandbox

        env = self._clean_env([self.workspace, self.worktree])
        scratch = self.base / "scratch"
        scratch.mkdir()
        with patch.dict(os.environ, env), \
                patch.object(Path, "home", return_value=self.fake_home), \
                patch.object(sandbox, "require_network"):
            for fn in (parties.call_antigravity, parties.call_claude, parties.call_codex):
                with self.subTest(fn=fn.__name__), self.assertRaisesRegex(parties.CallError, "找不到"):
                    fn("hello", None, {}, False, self.workspace, 5, scratch)
            with self.assertRaisesRegex(parties.CallError, "找不到"):
                parties._run([""], self.workspace, None, 5)
            with self.assertRaisesRegex(parties.CallError, "找不到 CLI 執行檔"):
                parties._run([str(self.host / "does-not-exist-cli")], self.workspace, None, 5)

    def test_agora_cmd_and_install_plan_ignore_workspace_agora_and_preserve_format(self):
        from agoralib import cli, parties

        executable_stub(self.cwd_dir, "agora")
        executable_stub(self.workspace, "agora")
        executable_stub(self.worktree, "agora")
        env = self._clean_env([self.cwd_dir, self.workspace, self.worktree])
        env["AGORA_WORKSPACE"] = str(self.workspace)
        with patch.dict(os.environ, env), patch.object(parties, "_CMD", None):
            self.assertEqual(parties.agora_cmd(), parties.LEGACY_CMD)
            self.assertEqual(cli.install_plan()["cmd"], cli.install_plan()["legacy"])
            self.assertEqual(cli.install_plan(self.workspace)["cmd"], cli.install_plan(self.workspace)["legacy"])
        env_without_ws = self._clean_env([self.cwd_dir, self.workspace, self.worktree])
        with patch.dict(os.environ, env_without_ws), patch.object(parties, "_CMD", None):
            self.assertEqual(cli.install_plan(self.workspace)["cmd"], cli.install_plan(self.workspace)["legacy"])
        trusted = executable_stub(self.host, "agora")
        with patch.dict(os.environ, self._clean_env([self.cwd_dir, self.host])), \
                patch.object(parties, "_CMD", None), \
                patch.object(parties, "_installed_here", return_value=True):
            self.assertEqual(parties.agora_cmd(), "agora")
            self.assertEqual(cli.install_plan(self.workspace)["cmd"], "agora")
            self.assertEqual(parties.find_agora(workspace=self.workspace), trusted)

    def test_cwd_excludes_exact_directory_only_and_allows_home_subdirectories(self):
        from agoralib import quota

        exe_suffix = ".exe" if os.name == "nt" else ""
        home_agora = self.fake_home / ".agora"
        home_agora.mkdir(exist_ok=True)
        tools_dir = self.fake_home / "tools"
        outside_dir = self.base / "unrelated-target"
        outside_dir.mkdir(exist_ok=True)

        # cwd 本身（家目錄）與 cwd 子目錄（tools）同時存在可執行檔
        bad_cwd_git = executable_stub(self.fake_home, "git")
        tools_git = executable_stub(tools_dir, "git")
        executable_stub(self.fake_home, "claude")
        tools_claude = executable_stub(tools_dir, "claude")

        known_claude = self._make_known_exe(
            f".vscode/extensions/anthropic.claude-code-2.1.0/resources/native-binary/claude{exe_suffix}"
        )
        known_codex = self._make_known_exe(
            f".vscode/extensions/openai.chatgpt-1.5.0/bin/windows-x86_64/codex{exe_suffix}"
        )
        known_agy = self._make_known_exe(f".gemini/bin/agy{exe_suffix}")

        os.chdir(self.fake_home)
        env = self._clean_env([self.fake_home, tools_dir])
        with patch.dict(os.environ, env), patch.object(Path, "home", return_value=self.fake_home):
            # ~/.agora 不會導致 ~ 被遞迴排除
            self.assertNotIn(self.fake_home, executables.excluded_roots(home_agora))
            self.assertEqual(Path(executables.git(home_agora)), tools_git)
            self.assertEqual(Path(executables.git(outside_dir)), tools_git)
            self.assertNotEqual(Path(executables.git(outside_dir)), bad_cwd_git)
            # 家目錄作為 cwd 時，~/.vscode/extensions 與 ~/.gemini/bin 仍可找到
            self.assertEqual(Path(quota.find_claude()), known_claude)
            self.assertEqual(Path(quota.find_codex()), known_codex)
            self.assertEqual(Path(quota.find_agy()), known_agy)
            # 即使傳入 ~/.agora（如 AGORA_HOME），也不排除家目錄底下的安裝位置
            self.assertEqual(Path(quota.find_claude(workspace=home_agora)), known_claude)

        # 移除 known install 後，仍應在 cwd 子目錄 tools 找到 claude，而跳過 cwd 本身的 claude.cmd
        known_claude.unlink()
        with patch.dict(os.environ, env), patch.object(Path, "home", return_value=self.fake_home):
            self.assertEqual(Path(quota.find_claude()), tools_claude)

        # 若 PATH 只有 cwd 本身（沒有子目錄 tools），仍不得選中 cwd 本身的假檔
        only_cwd_env = self._clean_env([self.fake_home])
        with patch.dict(os.environ, only_cwd_env), patch.object(Path, "home", return_value=self.fake_home):
            with self.assertRaises(RuntimeError):
                executables.git(outside_dir)
            with self.assertRaises(FileNotFoundError):
                quota.find_claude()
            self.assertIsNone(executables.resolve_executable(bad_cwd_git, executables.excluded_roots(outside_dir)))

    def test_real_home_directory_as_cwd_resolves_installed_tools(self):
        from agoralib import quota

        real_home = Path.home()
        os.chdir(real_home)
        clean = {k: "" for k in ("AGORA_WORKSPACE", "AGORA_WORKTREE", "AGORA_CONTROL_ROOT",
                                 "CLAUDE_PATH", "CODEX_PATH", "AGY_PATH")}
        with patch.dict(os.environ, clean):
            for resolver in (quota.find_claude, quota.find_codex, quota.find_agy, lambda: executables.git(real_home)):
                try:
                    resolved = Path(resolver())
                except (FileNotFoundError, RuntimeError):
                    continue
                self.assertTrue(resolved.is_absolute())
                self.assertNotEqual(os.path.normcase(str(resolved.parent)),
                                    os.path.normcase(os.path.abspath(real_home)))


class WindowsSystemExecutableTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.cwd_dir = self.base / "cwd"
        self.cwd_dir.mkdir()
        self.sysroot = self.base / "Windows"
        self.system32 = self.sysroot / "System32"
        self.system32.mkdir(parents=True)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.cwd_dir)

    def test_resolves_system32_and_ignores_cwd_and_path_fakes(self):
        for name in ("tasklist", "taskkill"):
            executable_stub(self.cwd_dir, name)
            (self.cwd_dir / f"{name}.exe").write_text("MZ", encoding="ascii")
            expected = self.system32 / f"{name}.exe"
            expected.write_text("MZ", encoding="ascii")
            with patch.dict(os.environ, {"SystemRoot": str(self.sysroot), "PATH": str(self.cwd_dir)}):
                resolved = executables.resolve_windows_system_executable(name)
            self.assertEqual(resolved, expected.resolve())
            self.assertTrue(resolved.is_absolute())
            self.assertEqual(resolved.parent.name.lower(), "system32")

    @unittest.skipUnless(os.name == "nt", "requires Windows System32 executables")
    def test_missing_system_root_falls_back_to_windows_api_or_c_windows(self):
        with patch.dict(os.environ, {"SystemRoot": "", "SYSTEMROOT": ""}):
            for name in ("tasklist", "taskkill"):
                resolved = executables.resolve_windows_system_executable(name)
                self.assertIsNotNone(resolved)
                self.assertTrue(resolved.is_absolute())
                self.assertTrue(resolved.is_file())
                self.assertEqual(resolved.parent.name.lower(), "system32")
                self.assertEqual(resolved.name.lower(), f"{name}.exe")

        with patch.dict(os.environ, {"SystemRoot": "", "SYSTEMROOT": ""}), \
                patch("ctypes.windll", None, create=True):
            # ctypes.windll.kernel32.GetSystemDirectoryW 不可用時應退回 C:\Windows\System32
            self.assertEqual(
                os.path.normcase(str(executables._windows_system32_dir())),
                os.path.normcase(r"C:\Windows\System32"),
            )

    def test_returns_none_when_system_executable_missing(self):
        with patch.dict(os.environ, {"SystemRoot": str(self.sysroot)}):
            self.assertIsNone(executables.resolve_windows_system_executable("taskkill"))

    def test_prune_delete_codex_passes_workspace_and_preserves_one_arg_signature(self):
        from agoralib import prune, quota

        ws = self.base / "ws"
        thread = ws / ".agora" / "threads" / "20261218-000000-test"
        thread.mkdir(parents=True)
        (thread / "state.json").write_text('{"topic": "t", "parties": {}, "messages": []}', encoding="utf-8")

        fake_codex = str(self.base / "host" / "codex.exe")
        with patch.object(quota, "find_codex", return_value=fake_codex) as find_codex, \
                patch.object(prune.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                patch.object(prune.snapshot, "delete"):
            self.assertEqual(prune.delete_codex("sid-1"), "codex delete")
            find_codex.assert_called_once_with(workspace=None)

            find_codex.reset_mock()
            res = prune.delete_thread(
                thread,
                {"sessions": [{"party": "codex", "id": "sid-2"}]},
                with_sessions=True,
            )
            self.assertEqual(res["errors"], [])
            find_codex.assert_called_once_with(workspace=ws)
