import ast
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agoralib import executables


def git_stub(directory):
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path = directory / "git.cmd"
        path.write_text("@echo off\necho %~1 %~2\n", encoding="ascii")
    else:
        path = directory / "git"
        path.write_text("#!/bin/sh\nprintf '%s %s\\n' \"$1\" \"$2\"\n", encoding="ascii")
        path.chmod(0o755)
    return path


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

    def test_no_bare_git_argument_vectors_in_agoralib(self):
        violations = []
        for path in sorted(Path(executables.__file__).parent.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
                    first = node.elts[0]
                    if isinstance(first, ast.Constant) and first.value in ("git", "git.exe", "git.cmd", "git.bat"):
                        violations.append(f"{path.name}:{node.lineno}")
        self.assertEqual(violations, [])
