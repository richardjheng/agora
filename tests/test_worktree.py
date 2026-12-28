"""Worktree integration tests: temporary repos only; no AI, pip, or network."""

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import venv
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from agoralib import cli, config, consent, parties, prune, report, snapshot, trust, worktree

try:
    from ._tempdir import ResilientTemporaryDirectory
except ImportError:
    from _tempdir import ResilientTemporaryDirectory


@contextmanager
def capture_manifest_at_ref_update(meta):
    """Capture the persisted state a restart sees if the final save never runs."""
    recorded = {}
    git = worktree.git

    def capture(root, *args):
        result = git(root, *args)
        if args[0] == "update-ref":
            recorded.update(json.loads(Path(meta["manifest"]).read_text(encoding="utf-8")))
        return result

    with patch.object(worktree, "git", side_effect=capture):
        yield recorded


class TestGitEnvironment(unittest.TestCase):
    def test_scoped_trust_preserves_existing_options_without_changing_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            control, task = Path(tmp) / "control", Path(tmp) / "task"
            original = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.quotepath", "GIT_CONFIG_VALUE_0": "false"}
            result = worktree.git_environment(original, (control, task))
            self.assertEqual(original["GIT_CONFIG_COUNT"], "1")
            self.assertEqual(result["GIT_CONFIG_COUNT"], "3")
            self.assertEqual(result["GIT_CONFIG_VALUE_0"], "false")
            self.assertEqual({result["GIT_CONFIG_VALUE_1"], result["GIT_CONFIG_VALUE_2"]},
                             {control.resolve().as_posix(), task.resolve().as_posix()})
            self.assertEqual(worktree.git_environment(result, (control, task)), result)

    def test_git_trust_is_only_injected_for_task_or_controller(self):
        with tempfile.TemporaryDirectory() as tmp:
            control, task, other = Path(tmp) / "control", Path(tmp) / "task", Path(tmp) / "other"
            env = {worktree.CONTROL_ENV: str(control), worktree.WORK_ENV: str(task)}
            git_executable = str(Path(tmp).resolve() / "host" / "git")
            with patch.dict(os.environ, env, clear=True), \
                    patch.object(worktree.executables, "git", return_value=git_executable), \
                    patch.object(worktree.subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, "ok", "")
                worktree.git(control, "status")
                self.assertEqual(run.call_args.args[0], [git_executable, "status"])
                self.assertEqual(run.call_args.kwargs["env"]["GIT_CONFIG_COUNT"], "2")
                worktree.git(other, "status")
                self.assertEqual(run.call_args.args[0], [git_executable, "status"])
                self.assertNotIn("GIT_CONFIG_COUNT", run.call_args.kwargs["env"])
                self.assertNotIn("GIT_CONFIG_COUNT", os.environ)


class TestScopePatterns(unittest.TestCase):
    def test_comma_newline_repeated_and_mixed_scopes(self):
        cases = (["app.py,demo/*"], ["app.py", "demo/*"],
                 [" app.py, ,demo/*, ", "\napp.py\r\ndemo/*\n"],
                 ["app.py\ndemo/*"], ["app.py", "demo\\*, app.py"])
        for values in cases:
            with self.subTest(values=values):
                self.assertEqual(worktree.scope_patterns(values), ["app.py", "demo/*"])

    def test_empty_lists_keep_required_scope_error(self):
        for values in (None, [], [""], [" , \n\r, ", "  "]):
            with self.subTest(values=values), self.assertRaisesRegex(worktree.WorktreeError, "分派必須用 --allow"):
                worktree.scope_patterns(values)

    def test_each_split_item_still_requires_safe_relative_path(self):
        for value in ("app.py, ../bad.py", "app.py\nC:/bad.py", "app.py, /bad.py", "app.py, :bad"):
            with self.subTest(value=value), self.assertRaisesRegex(worktree.WorktreeError, "無效的允許範圍"):
                worktree.scope_patterns([value])

    def test_secret_literals_rejected_before_git_or_resource_creation(self):
        for name, pattern in ((".env", ".env"), (".env.local", ".env.*"),
                              ("config/.env.local", ".env.*"), ("server.pem", "*.pem"),
                              ("private.key", "*.key"), ("bundle.p12", "*.p12"),
                              ("bundle.pfx", "*.pfx"), ("id_rsa", "id_rsa*"),
                              ("id_ed25519.pub", "id_ed25519*"), (".env.example.pem", ".env.*")):
            with self.subTest(name=name), patch.object(worktree, "git") as git:
                with self.assertRaises(worktree.WorktreeError) as caught:
                    worktree.prepare(Path.cwd(), "blocked", [f"app.py, {name}"], Path.cwd())
                self.assertIn(f"{name} 符合機密檔規則（{pattern}），Agora 不代為提交", str(caught.exception))
                git.assert_not_called()


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        # Offline fixtures model a normal caller, including when reused by resume tests.
        for patcher in (patch.object(cli.sandbox, "network_restricted", return_value=False),
                        patch.object(cli.sandbox, "is_codex_sandbox", return_value=False)):
            patcher.start()
            self.addCleanup(patcher.stop)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("AGORA_WORKSPACE", worktree.CONTROL_ENV, worktree.WORK_ENV,
                     worktree.DISPATCH_ENV, worktree.MANIFEST_ENV, cli.LOCKED_ENV,
                     cli.failure_baseline.RECORD_ENV, cli.jobs.JOB_ENV):
            os.environ.pop(name, None)
        self.tmp = ResilientTemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self._agora_home_tmp = ResilientTemporaryDirectory()
        self.addCleanup(self._agora_home_tmp.cleanup)
        os.environ[report.HISTORY_ENV] = str(Path(self._agora_home_tmp.name).resolve() / "report_history.json")
        os.environ[consent.STORE_ENV] = str(Path(self._agora_home_tmp.name).resolve() / "consents.json")
        os.environ.update(HOME=self._agora_home_tmp.name, USERPROFILE=self._agora_home_tmp.name)
        worktree.git(self.root, "init", "-b", "main")
        worktree.git(self.root, "config", "user.email", "test@localhost")
        worktree.git(self.root, "config", "user.name", "Test")
        (self.root / ".gitignore").write_text(".agora/\n.venv/\n__pycache__/\n", encoding="utf-8")
        (self.root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.root / "other.py").write_text("VALUE = 9\n", encoding="utf-8")
        (self.root / "demo").mkdir()
        (self.root / "demo" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
        worktree.git(self.root, "add", ".")
        worktree.git(self.root, "commit", "-m", "base")
        self.thread = self.root / ".agora" / "threads" / "t1"
        self.thread.mkdir(parents=True)
        cli.save_state(self.thread, {"topic": "test", "parties": {}, "messages": []})
        (self.thread / "transcript.md").write_text("", encoding="utf-8")
        trust.grant(self.root)

    def task(self, key="one", allowed=None):
        return worktree.prepare(self.root, key, allowed or ["app.py", "demo/*"], self.thread)

    def test_prepare_freezes_zhanlu_commit_spec_from_control_root(self):
        project = self.root / ".agents" / "project.md"
        project.parent.mkdir()
        project.write_text("## 專案限制\n- Commit 規範：公司提交手冊\n", encoding="utf-8")
        with patch("builtins.print") as output:
            meta = self.task()
        output.assert_any_call("偵測到 zhanlu Commit 規範「公司提交手冊」，commit_doc 降為提醒（warn）。")
        self.assertFalse((Path(meta["worktree"]) / ".agents").exists())

        project.write_text("## 專案限制\n- Commit 規範：無\n", encoding="utf-8")
        rules = worktree.load(meta)["commit_doc"]
        self.assertEqual(rules["mode"], "warn")
        self.assertEqual(rules["source"], "zhanlu-project")
        self.assertEqual(rules["zhanlu_commit_spec"], "公司提交手冊")

    def message(self, meta):
        Path(meta["commit_message"]).write_text(
            "Fix app value\n\n## Why\nExercise the changed app value.\n"
            "\n## Evidence\nRun test_app_value.\n\n## Boundaries\nKeep the edit within the dispatch scope.\n"
            "\nAgora-Doc: behavior\n", encoding="utf-8",
        )

    def modify(self, meta, name="app.py", text="VALUE = 2\n"):
        (Path(meta["worktree"]) / name).write_text(text, encoding="utf-8")

    def venv(self, meta):
        venv.EnvBuilder(with_pip=False).create(Path(meta["worktree"]) / ".venv")
        meta["environment_status"] = "ready"
        py = getattr(sys, "_base_executable", sys.executable) or sys.executable
        meta["commands"] = {"check": [py, "-c",
            "import app, demo, pathlib; assert app.VALUE == 2; assert pathlib.Path(demo.__file__).is_relative_to(pathlib.Path.cwd())"]}
        worktree.save(meta)
        cfg = config.load(self.root)
        cfg["check"] = meta["commands"]["check"]
        config.save(self.root, cfg)
        trust.grant(self.root)

    def test_two_tasks_same_ai_and_repeated_thread_have_independent_resources(self):
        one, two = self.task(), self.task("two")
        self.modify(one)
        self.assertEqual((Path(two["worktree"]) / "app.py").read_text(), "VALUE = 1\n")
        self.assertEqual(one["base_sha"], two["base_sha"])
        self.assertNotEqual(one["manifest"], two["manifest"])
        self.assertEqual(worktree.git(self.root, "symbolic-ref", "--short", "HEAD"), "main")

    def test_dirty_source_staged_and_untracked_stay_in_source(self):
        (self.root / "app.py").write_text("SOURCE EDIT\n", encoding="utf-8")
        worktree.git(self.root, "add", "app.py")
        (self.root / "new.txt").write_text("source only", encoding="utf-8")
        before = worktree.git(self.root, "status", "--porcelain")
        meta = self.task()
        self.assertTrue(meta["source_dirty"])
        self.assertEqual((Path(meta["worktree"]) / "app.py").read_text(), "VALUE = 1\n")
        self.assertEqual(worktree.git(self.root, "status", "--porcelain"), before)
        self.assertFalse((Path(meta["worktree"]) / "new.txt").exists())

    def test_detached_head_refuses(self):
        worktree.git(self.root, "checkout", "--detach")
        with self.assertRaisesRegex(worktree.WorktreeError, "detached HEAD"):
            self.task()

    def test_branch_directory_and_manifest_collisions_are_not_overwritten(self):
        worktree.git(self.root, "branch", "agora/branch")
        with self.assertRaisesRegex(worktree.WorktreeError, "已存在"):
            self.task("branch")
        target = self.root / ".agora" / "worktrees" / "folder"
        target.mkdir(parents=True)
        (target / "keep").write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(worktree.WorktreeError, "已存在"):
            self.task("folder")
        self.assertEqual((target / "keep").read_text(), "keep")
        self.task()
        with self.assertRaisesRegex(worktree.WorktreeError, "已存在"):
            self.task()

    def test_requires_explicit_safe_scope(self):
        for values in (None, ["../app.py"], ["C:/app.py"], ["/app.py"]):
            with self.subTest(values=values), self.assertRaises(worktree.WorktreeError):
                worktree.prepare(self.root, "one", values, self.thread)

    def test_comma_scope_matches_tracked_and_untracked_changes(self):
        meta = self.task(allowed=[" app.py, demo/*, ", "new file.txt, app.py\n"])
        self.modify(meta)
        self.modify(meta, "demo/new.py")
        self.modify(meta, "new file.txt", "synthetic fixture\n")
        self.assertEqual(meta["allowed_paths"], ["app.py", "demo/*", "new file.txt"])
        self.assertEqual(worktree.checked_paths(meta), ["app.py", "demo/new.py", "new file.txt"])

    def test_out_of_scope_error_shows_effective_allowed_paths(self):
        meta = self.task(allowed=["app.py, demo/*", " app.py "])
        self.modify(meta, "other.py")
        with self.assertRaises(worktree.WorktreeError) as caught:
            worktree.checked_paths(meta)
        self.assertEqual(str(caught.exception), "超出允許修改範圍：other.py（允許：app.py, demo/*）")

    def test_literal_secret_templates_reach_task_tree_and_commit(self):
        names = [".env.example", "config/.env.sample", ".env.template", ".env.dist", "id_rsa.example"]
        meta = self.task(allowed=[", ".join(names), "**"])
        target = Path(meta["worktree"])
        (target / "config").mkdir()
        for name in names:
            self.modify(meta, name, "SYNTHETIC_TEMPLATE=replace-me\n")
        self.message(meta)
        tree = worktree.task_tree(meta)
        self.assertEqual(worktree.git(target, "ls-tree", "-r", "--name-only", tree).splitlines(),
                         sorted([".gitignore", "app.py", "other.py", "demo/__init__.py", *names]))
        result = worktree.finalize(meta, lambda m: {"exit_code": 0})
        self.assertEqual(result["commit_status"], "committed")
        self.assertEqual(worktree.git(target, "rev-parse", "HEAD^{tree}"), tree)
        for name in names:
            self.assertEqual(worktree.git(target, "show", f"HEAD:{name}"), "SYNTHETIC_TEMPLATE=replace-me")

    def test_globs_never_exempt_secret_templates(self):
        for i, pattern in enumerate((".env.*", "**", ".env.?xample", ".env.[e]xample", "config/*")):
            with self.subTest(pattern=pattern):
                meta = self.task(f"glob{i}", [pattern])
                name = "config/.env.example" if pattern == "config/*" else ".env.example"
                (Path(meta["worktree"]) / name).parent.mkdir(parents=True, exist_ok=True)
                self.modify(meta, name, "SYNTHETIC_TEMPLATE=replace-me\n")
                with self.assertRaises(worktree.WorktreeError) as caught:
                    worktree.checked_paths(meta)
                self.assertEqual(str(caught.exception),
                                 f"{name} 符合機密檔規則（.env.*），Agora 不代為提交")

    def test_protected_directories_cannot_use_template_exception(self):
        meta = self.task(allowed=["**"])
        for directory in (".git", ".agora", ".venv", "venv"):
            name = f"nested/{directory}/.env.example"
            def status_path(_target, command, *args):
                return name + "\0" if command == "diff" and "--cached" not in args else ""

            with self.subTest(directory=directory), patch.object(worktree, "git", side_effect=status_path):
                with patch.object(worktree, "validate", return_value=Path(meta["worktree"])):
                    with self.assertRaises(worktree.WorktreeError) as caught:
                        worktree.checked_paths({**meta, "allowed_paths": [name]})
                self.assertEqual(str(caught.exception),
                                 f"{name} 位於受保護目錄（{directory}），Agora 不代為提交")

    def test_commit_includes_real_check_result_and_only_task_files(self):
        meta, other = self.task(), self.task("other")
        self.modify(meta)
        self.modify(other, text="VALUE = 3\n")
        self.message(meta)
        self.venv(meta)
        result = worktree.finalize(meta, cli.run_task_check)
        self.assertEqual(result["check_result"]["exit_code"], 0)
        self.assertEqual(result["commit_status"], "committed")
        self.assertTrue(Path(result["check_result"]["log"]).exists())
        self.assertIn("Agora-Check: exit=0", worktree.git(Path(meta["worktree"]), "show", "-s", "--format=%B"))
        self.assertEqual(snapshot.branch_changes(self.root, meta["base_sha"], meta["branch"]), [{"status": "M", "path": "app.py"}])
        self.assertEqual(snapshot.branch_changes(self.root, other["base_sha"], other["branch"]), [])
        self.assertEqual((self.root / "app.py").read_text(), "VALUE = 1\n")
        self.assertEqual(worktree.git(Path(meta["worktree"]), "status", "--porcelain"), "")
        with patch.object(cli, "run_task_check") as check:
            worktree.finalize(meta, check)
            check.assert_not_called()

    def test_generated_directories_do_not_block_finalize_but_tracked_changes_do(self):
        meta = self.task(allowed=["app.py"])
        target = Path(meta["worktree"])
        names = ("pkg.egg-info", ".pytest_cache", ".ruff_cache", ".mypy_cache", "__pycache__")
        for directory in names:
            cache = target / "nested" / directory / "generated"
            cache.parent.mkdir(parents=True)
            cache.write_text("generated", encoding="utf-8")
        staged = "nested/.pytest_cache/generated"
        worktree.git(target, "add", "-f", staged)
        with self.assertRaisesRegex(worktree.WorktreeError, "超出允許修改範圍"):
            worktree.checked_paths(meta)
        worktree.git(target, "rm", "--cached", staged)
        self.modify(meta)
        self.message(meta)
        result = worktree.finalize(meta, lambda _: {"exit_code": 0})
        self.assertEqual(worktree.git(target, "diff", "--name-only", meta["base_sha"], result["commit_sha"]), "app.py")

    def test_out_of_scope_and_secret_changes_refuse_before_check(self):
        for i, (name, reason) in enumerate((("other.py", "超出允許修改範圍"),
                                            (".env", "符合機密檔規則"),
                                            (".agora/data.json", "位於受保護目錄"))):
            meta = self.task(f"out{i}", ["**"] if name != "other.py" else ["app.py"])
            target = Path(meta["worktree"]) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("blocked", encoding="utf-8")
            if name.startswith(".agora"):
                worktree.git(Path(meta["worktree"]), "add", "-f", name)
            self.message(meta)
            with patch.object(cli, "run_task_check") as check, self.assertRaisesRegex(worktree.WorktreeError, reason):
                worktree.finalize(meta, check)
            check.assert_not_called()

    def test_wrong_dispatch_branch_worktree_and_head_refuse(self):
        meta = self.task()
        for key, value in (("dispatch_id", "wrong"), ("branch", "main"), ("worktree", str(self.root))):
            with self.subTest(key=key), self.assertRaises(worktree.WorktreeError):
                worktree.load({**meta, key: value})
        worktree.git(Path(meta["worktree"]), "checkout", "--detach")
        with self.assertRaises(worktree.WorktreeError):
            worktree.validate(meta)

    def test_missing_message_and_failed_check_do_not_commit(self):
        meta = self.task()
        self.modify(meta)
        for use_template in (True, False):
            if not use_template:
                Path(meta["commit_message"]).unlink()
            with patch.object(cli, "run_task_check") as check:
                with self.assertRaises(worktree.CommitDocError):
                    worktree.finalize(meta, check)
                check.assert_not_called()
            self.assertEqual(meta["commit_status"], "needs_doc")
            self.assertIsNone(meta["commit_sha"])
        self.message(meta)
        for result in ({"exit_code": 1}, {"exit_code": None}):
            with self.assertRaisesRegex(worktree.WorktreeError, "check 失敗"):
                worktree.finalize(meta, lambda m: result)
            self.assertEqual(worktree.git(Path(meta["worktree"]), "rev-parse", "HEAD"), meta["base_sha"])
            self.assertEqual(meta["check_result"], result)

    def test_check_mutation_cannot_commit_unchecked_content(self):
        meta = self.task()
        self.modify(meta)
        self.message(meta)
        def check(_):
            self.modify(meta, text="VALUE = 7\n")
            return {"exit_code": 0}
        with self.assertRaisesRegex(worktree.WorktreeError, "check 期間"):
            worktree.finalize(meta, check)
        self.assertEqual(worktree.git(Path(meta["worktree"]), "rev-parse", "HEAD"), meta["base_sha"])

    def test_recovery_after_ref_update_does_not_duplicate_commit(self):
        meta = self.task()
        self.modify(meta)
        self.message(meta)
        original = worktree.save
        def crash(m):
            if m.get("commit_sha"):
                raise OSError("simulated crash")
            original(m)
        with patch.object(worktree, "save", side_effect=crash), self.assertRaises(OSError):
            worktree.finalize(meta, lambda m: {"exit_code": 0})
        persisted = json.loads(Path(meta["manifest"]).read_text(encoding="utf-8"))
        head = worktree.git(Path(meta["worktree"]), "rev-parse", "HEAD")
        with patch.object(cli, "run_task_check") as check:
            worktree.finalize(persisted, check)
            check.assert_not_called()
        self.assertEqual(persisted["commit_sha"], head)
        self.assertEqual(worktree.git(Path(meta["worktree"]), "rev-list", "--count", f"{meta['base_sha']}..HEAD"), "1")

    def test_own_venv_imports_and_stale_editable_are_detected(self):
        meta = self.task()
        with self.assertRaisesRegex(worktree.WorktreeError, "缺少"):
            worktree.verify_environment(meta)
        self.venv(meta)
        with patch.dict(os.environ, {"PYTHONPATH": str(self.root)}):
            worktree.verify_environment(meta)
            self.assertNotIn("PYTHONPATH", worktree.environment(meta))
        target = Path(meta["worktree"])
        site = target / ".venv" / ("Lib/site-packages" if os.name == "nt" else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages")
        dist = site / "bad-1.0.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text("Name: bad\nVersion: 1.0\n", encoding="utf-8")
        (dist / "direct_url.json").write_text(json.dumps({"url": self.root.as_uri(), "dir_info": {"editable": True}}), encoding="utf-8")
        with self.assertRaisesRegex(worktree.WorktreeError, "editable install outside"):
            worktree.verify_environment(meta)

    def test_stale_package_copy_inside_venv_cannot_replace_worktree_source(self):
        meta = self.task()
        self.venv(meta)
        target = Path(meta["worktree"])
        site = target / ".venv" / ("Lib/site-packages" if os.name == "nt" else f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages")
        stale = site / "demo"
        stale.mkdir()
        (stale / "__init__.py").write_text("VALUE = 0\n", encoding="utf-8")
        (target / "demo" / "__init__.py").unlink()
        with self.assertRaisesRegex(worktree.WorktreeError, "module outside worktree source"):
            worktree.verify_environment(meta)

    def test_control_config_and_progress_remain_at_controller(self):
        meta = self.task()
        config.save(self.root, {"check": ["python", "-c", "pass"]})
        with patch.dict(os.environ, worktree.environment(meta)):
            ws = cli.Workspace(cli.resolve_workspace(None))
            self.assertEqual(ws.root, Path(meta["worktree"]))
            self.assertEqual(ws.threads, self.root / ".agora" / "threads")
            self.assertEqual(ws.config(), config.load(self.root))

    def test_prune_preserves_unmerged_and_running_completed_tasks(self):
        meta = self.task()
        state = {"relay": {**meta, "status": "done"}}
        with patch.object(prune.jobs, "alive", return_value=True):
            self.assertIn("尚未退出", prune.why_keep(self.thread, state, None))
        with patch.object(prune.jobs, "alive", return_value=False):
            self.assertIn("保留", prune.why_keep(self.thread, state, None))
        cli.save_state(self.thread, state)
        self.assertTrue(prune.delete_thread(self.thread, {"sessions": []}, False)["errors"])
        self.assertTrue(self.thread.exists())

    def test_environment_creation_failure_keeps_resources(self):
        meta = self.task()
        with patch.object(worktree.venv.EnvBuilder, "create", side_effect=OSError("locked")):
            with self.assertRaisesRegex(OSError, "locked"):
                worktree.setup_environment(meta)
        self.assertEqual(meta["environment_status"], "failed")
        self.assertTrue(Path(meta["worktree"]).exists())
        self.assertTrue(Path(meta["manifest"]).exists())

    def assign_task(self, subagents=None, fail_spawn=False, allowed=None):
        config.save(self.root, {"parties": {"codex": {"subagents": True}, "antigravity": {"enabled": False}}})
        trust.grant(self.root)
        args = argparse.Namespace(thread="t1", sender="claude", to=None, message="Fix app", file=None,
            session=None, from_summary=False, yes=False, tier=None, model=None, effort=None,
            subagents=subagents, trigger=None, allow=allowed if allowed is not None else ["app.py"], dispatch_id="worker")
        ws = cli.Workspace(self.root)
        with patch.dict(os.environ, {cli.NESTED_ENV: ""}), patch("sys.stdout", io.StringIO()), \
                patch.object(cli, "party_usage", return_value={"remaining_pct": 80}), \
                patch.object(cli.quota, "blocked", return_value=None), \
                patch.object(cli.models, "CACHE", self.root / "models.json"), \
                patch.object(cli.jobs, "spawn", return_value=99999999,
                             side_effect=OSError("locked") if fail_spawn else None), \
                patch.object(cli.jobs, "pid_started", return_value=None):
            cli.cmd_assign(ws, args)
        return ws, cli.load_state(self.thread)["relay"]

    def test_assign_rejects_secret_literals_without_branch_worktree_or_worker(self):
        for name in (".env", ".env.local"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(SystemExit, "符合機密檔規則"):
                    self.assign_task(allowed=[name])
                self.assertIsNone(cli.load_state(self.thread).get("relay"))
                self.assertEqual(worktree.git(self.root, "branch", "--list", "agora/*", "codex/*"), "")
                self.assertFalse((self.root / ".agora" / "worktrees" / "worker").exists())
                self.assertFalse((self.thread / "dispatches" / "worker").exists())

    def test_worker_runs_in_task_but_controls_in_main_and_commits_after_return(self):
        ws, relay = self.assign_task()
        meta = worktree.load(relay)
        self.venv(meta)
        seen = {}
        def worker(party, prompt, session, opts, is_work, cwd, timeout, scratch, live=None):
            seen.update(opts=opts, cwd=cwd, scratch=scratch, prompt=prompt)
            self.assertEqual(worktree.git(cwd, "rev-parse", "HEAD"), relay["base_sha"])
            self.modify(meta)
            self.message(meta)
            return "Done\n【工作完成】", "session", "ok"
        with patch.object(cli, "party_usage", return_value={"remaining_pct": 80}), \
                patch.object(cli, "call_party", side_effect=worker), patch("sys.stdout", io.StringIO()):
            cli.cmd_work(ws, argparse.Namespace(thread="t1", dispatch_id="worker"))
        self.assertEqual(seen["cwd"], Path(relay["worktree"]))
        self.assertEqual(seen["scratch"], self.thread)
        self.assertEqual(seen["opts"]["control_dir"], str(self.thread))
        self.assertFalse(seen["opts"]["subagents"])
        self.assertNotIn("能獨立進行的子工作", seen["prompt"])
        done = cli.load_state(self.thread)["relay"]
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["commit_status"], "committed")
        self.assertEqual(done["check_result"]["exit_code"], 0)
        out = io.StringIO()
        with patch("sys.stdout", out):
            cli.cmd_status(ws, argparse.Namespace(thread="t1", wait=None, json=True))
        status = json.loads(out.getvalue())
        self.assertEqual(status["commit_sha"], done["commit_sha"])
        self.assertEqual(status["branch"], "codex/test-worker")

    def test_explicit_subagents_adds_guidance_and_stop_prevents_commit(self):
        ws, relay = self.assign_task("on")
        meta = worktree.load(relay)
        self.venv(meta)
        def worker(party, prompt, session, opts, *args, **kw):
            self.assertTrue(opts["subagents"])
            self.assertIn("能獨立進行的子工作（大量搜尋、讀檔、互不重疊的修改）用子代理並行，小工作自己做", prompt)
            self.modify(meta)
            self.message(meta)
            (self.thread / "control.json").write_text('{"stop_requested":true}', encoding="utf-8")
            return "Done\n【工作完成】", "session", "ok"
        with patch.object(cli, "party_usage", return_value={"remaining_pct": 80}), \
                patch.object(cli, "call_party", side_effect=worker), patch("sys.stdout", io.StringIO()):
            cli.cmd_work(ws, argparse.Namespace(thread="t1", dispatch_id="worker"))
        self.assertEqual(cli.load_state(self.thread)["relay"]["status"], "stopped")
        self.assertEqual(worktree.git(Path(meta["worktree"]), "rev-parse", "HEAD"), meta["base_sha"])

    def test_stop_arriving_during_check_blocks_commit(self):
        meta = self.task()
        self.modify(meta)
        self.message(meta)
        with self.assertRaisesRegex(worktree.WorktreeError, "要求停止"):
            worktree.finalize(meta, lambda m: {"exit_code": 0}, lambda: False)
        self.assertIsNone(meta["commit_sha"])

    def test_frozen_command_paths_map_once_and_use_task_python(self):
        meta = self.task()
        command = worktree.rebase_command({"check": [sys.executable, str(self.root / "app.py")]}, meta)
        self.assertEqual(command["check"], [str(worktree.python_path(Path(meta["worktree"]))),
                                            str(Path(meta["worktree"]) / "app.py")])
        shell = worktree.rebase_command('"' + sys.executable + '" -m unittest', meta)
        self.assertEqual(shell, '"' + str(worktree.python_path(Path(meta["worktree"]))) + '" -m unittest')

    def test_cli_control_directory_is_added_to_each_party(self):
        meta = self.task()
        opts = {"control_dir": str(self.thread), "add_dirs": [str(self.thread)], "subagents": False}
        for caller in (parties.call_codex, parties.call_claude, parties.call_antigravity):
            with self.subTest(caller=caller.__name__), patch.object(parties, "_run", return_value=([
                    {"type": "result", "result": "done", "session_id": "s"},
                    {"event": "result", "result": {"status": "SUCCESS", "response": "done", "conversation_id": "s"}},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}], "")) as run, \
                    patch.object(parties.quota, "find_codex", return_value="codex"), \
                    patch.object(parties, "find_agy", return_value="mock-agy"), \
                    patch.object(parties.quota, "find_claude", return_value="claude"):
                caller("test", None, opts, True, Path(meta["worktree"]), 10, self.thread)
            self.assertIn(str(self.thread), run.call_args.args[0])

    def test_changes_can_select_previous_dispatch_on_same_thread(self):
        one = self.task()
        self.modify(one)
        self.message(one)
        worktree.finalize(one, lambda m: {"exit_code": 0})
        two = self.task("two")
        cli.save_state(self.thread, {"relay": two})
        out = io.StringIO()
        with patch("sys.stdout", out):
            cli.cmd_changes(cli.Workspace(self.root), argparse.Namespace(thread="t1", json=True, dispatch_id="one"))
        result = json.loads(out.getvalue())
        self.assertEqual(result["branch"], one["branch"])
        self.assertEqual([f["path"] for f in result["files"]], ["app.py"])

    def test_spawn_failure_keeps_resources_and_same_name_cannot_be_reused(self):
        with self.assertRaisesRegex(SystemExit, "無法啟動"):
            self.assign_task(fail_spawn=True)
        relay = cli.load_state(self.thread)["relay"]
        meta = worktree.load(relay)
        self.assertEqual(relay["status"], "failed")
        with self.assertRaisesRegex(worktree.WorktreeError, "已存在"):
            self.task("worker")
        self.assertTrue(Path(meta["worktree"]).is_dir())

    def test_worker_recovers_published_commit_without_calling_ai(self):
        ws, relay = self.assign_task()
        meta = worktree.load(relay)
        self.modify(meta)
        self.message(meta)
        worktree.finalize(meta, lambda m: {"exit_code": 0})
        expected = meta["commit_sha"]
        meta.update(commit_sha=None, commit_status="checked",
                    commit_intent={"sha": expected, "rules_sha256": worktree.rules_digest(meta)})
        worktree.save(meta)   # simulate a crash between update-ref and saving its SHA
        with patch.object(cli, "call_party") as call:
            cli.cmd_work(ws, argparse.Namespace(thread="t1", dispatch_id="worker"))
        call.assert_not_called()
        self.assertEqual(cli.load_state(self.thread)["relay"]["commit_sha"], expected)
        self.assertEqual(cli.load_state(self.thread)["relay"]["status"], "done")

    def test_base_excluded_files_are_preserved_without_being_read_or_restaged(self):
        (self.root / "baseline.key").write_text("synthetic test fixture", encoding="utf-8")
        worktree.git(self.root, "add", "baseline.key")
        worktree.git(self.root, "commit", "-m", "fixture")
        meta = self.task()
        self.modify(meta)
        self.message(meta)
        worktree.finalize(meta, lambda m: {"exit_code": 0})
        self.assertEqual(worktree.git(Path(meta["worktree"]), "diff", "--name-only", meta["base_sha"], meta["commit_sha"]), "app.py")

    def test_syntax_check_skips_worktree_venv_and_handles_spaces(self):
        name = "module with spaces.py"
        (self.root / name).write_text("VALUE = 1\n", encoding="utf-8")
        ignored = self.root / ".venv"
        ignored.mkdir()
        (ignored / "broken.py").write_text("not valid python !", encoding="utf-8")
        config.save(self.root, {"check": [sys.executable, "-c", "pass"]})
        trust.grant(self.root)
        with patch("sys.stdout", io.StringIO()) as out, self.assertRaises(SystemExit) as exit:
            cli.cmd_check(cli.Workspace(self.root), argparse.Namespace())
        self.assertEqual(exit.exception.code, 0)
        self.assertIn("0 個錯誤", out.getvalue())

    def test_worker_environment_keeps_nested_guard_and_removes_pythonpath(self):
        meta = self.task()
        with patch.dict(os.environ, {cli.NESTED_ENV: "", "PYTHONPATH": str(self.root)}):
            events, _ = parties._run([sys.executable, "-c",
                "import os,json; print(json.dumps({'invoked':os.getenv('AGORA_INVOKED'), 'path':os.getenv('PYTHONPATH')}))"],
                Path(meta["worktree"]), None, 5, extra_env=worktree.environment(meta))
        self.assertEqual(events[-1], {"invoked": "1", "path": None})

    def test_commit_message_trailers_parse_cleanly_on_success_and_accept_preexisting(self):
        def parse_trailers(commit_body: str) -> list[str]:
            proc = subprocess.run(
                ["git", "interpret-trailers", "--parse"],
                input=commit_body,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            return [line for line in proc.stdout.splitlines() if line.strip()]

        # 1. Success path: keep the concise test result in its own trailer.
        meta_ok = self.task("ok-trailers")
        self.modify(meta_ok)
        self.message(meta_ok)
        message_path = Path(meta_ok["commit_message"])
        message = message_path.read_text(encoding="utf-8")
        message_path.write_text(message.replace("Agora-Doc:", "Refs #42\nAgora-Doc:"), encoding="utf-8")
        check_res = {
            "exit_code": 0,
            "output_tail": "等待驗證中（第 1 位，前面：other (PID 1)）\nRan 3 tests in 0.10s\nOK\n",
        }
        worktree.finalize(meta_ok, lambda m: check_res)
        body_ok = worktree.git(Path(meta_ok["worktree"]), "show", "-s", "--format=%B")
        self.assertIn("Refs #42\n\nAgora-Doc: behavior\nAgora-Dispatch:", body_ok)
        self.assertNotIn("等待驗證中", body_ok)
        self.assertIn("Agora-Check-Summary: exit=0；Ran 3 tests in 0.10s / OK", body_ok)
        trailers_ok = parse_trailers(body_ok)
        keys_ok = [t.split(":", 1)[0] for t in trailers_ok]
        self.assertEqual(keys_ok, ["Agora-Doc", "Agora-Dispatch", "Agora-Base", "Agora-Check", "Agora-Check-Summary"])

        # 2. Approval and check evidence remain in the same trailer paragraph.
        meta_pre = self.task("pre-trailers")
        self.modify(meta_pre)
        self.message(meta_pre)
        fake_comparison = {
            "commands": meta_pre.get("commands"),
            "classifications": {"tests.test_old.OldTest.test_known": "preexisting"},
            "base": {"exit_code": 1},
            "dispatch": {"exit_code": 1},
        }
        fail_res = {
            "exit_code": 1,
            "output_tail": "等待驗證中（第 2 位，前面：other (PID 2)）\nFAILED (failures=1)\n",
        }
        with patch("agoralib.baseline.compare", return_value=fake_comparison), \
                patch("agoralib.baseline.eligible", return_value=True), \
                patch("agoralib.baseline.classification_summary", return_value={"preexisting": 1}):
            worktree.finalize(
                meta_pre,
                lambda m: fail_res,
                accept_preexisting=True,
                reason="known baseline failure",
                sender="richard",
            )
        body_pre = worktree.git(Path(meta_pre["worktree"]), "show", "-s", "--format=%B")
        self.assertNotIn("等待驗證中", body_pre)
        self.assertIn("Agora-Check-Summary: exit=1（已核准既有失敗）；FAILED (failures=1)", body_pre)
        trailers_pre = parse_trailers(body_pre)
        keys_pre = [t.split(":", 1)[0] for t in trailers_pre]
        self.assertEqual(
            keys_pre,
            ["Agora-Doc", "Agora-Dispatch", "Agora-Base", "Agora-Check", "Agora-Check-Summary",
             "Agora-Preexisting-Failures", "Agora-Approval"],
        )

    def test_run_task_check_strips_queue_lines_from_output_tail_but_keeps_raw_log(self):
        meta = self.task("queue-tail")
        meta["commands"] = {}
        worktree.save(meta)
        queue_lines = "".join(
            f"等待驗證中（第 1 位，前面：busy-{i:02d} (PID {2000 + i})）\n"
            for i in range(80)
        )
        fake_stdout = (
            "驗證指令：unittest\n"
            "語法檢查：3 個檔案，0 個錯誤\n"
            + queue_lines
            + "已取得驗證槽位，開始驗證（2026-12-07 07:40:00；槽位 1/1）\n"
            + "驗證結果：exit=1\n"
            + "Ran 5 tests in 0.20s\n\n"
            + "FAILED (failures=1)\n"
        )
        fake_proc = subprocess.CompletedProcess(["python", "agora.py", "check"], 1, fake_stdout, "")
        with patch.object(cli.subprocess, "run", return_value=fake_proc):
            result = cli.run_task_check(meta)
        self.assertNotIn("等待驗證中", result["output_tail"])
        self.assertNotIn("已取得驗證槽位", result["output_tail"])
        self.assertIn("Ran 5 tests in 0.20s", result["output_tail"])
        self.assertIn("FAILED (failures=1)", result["output_tail"])
        raw_log = Path(result["log"]).read_text(encoding="utf-8")
        self.assertIn("等待驗證中（第 1 位，前面：busy-00 (PID 2000)）", raw_log)


if __name__ == "__main__":
    unittest.main()


class TestCheckTask(unittest.TestCase):
    def test_check_task_requires_worktree_dispatch(self):
        import tempfile
        from agoralib import cli
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            cli.save_state(thread, {"topic": "t", "parties": {}, "messages": [], "relay": {"worker": "codex"}})
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_check(ws, type("Args", (), {"task": "t1"})())
            self.assertIn("不是隔離 worktree 分派", str(ctx.exception.code))
