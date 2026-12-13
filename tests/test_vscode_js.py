"""Run the VS Code extension's JavaScript tests during unittest discovery."""

import shutil
import unittest
from pathlib import Path
from time import monotonic

from agoralib.jobs import run_verification_command


VSCODE_DIR = Path(__file__).resolve().parents[1] / "vscode"
TIMEOUT_SECONDS = 300


class VSCodeJavaScriptTests(unittest.TestCase):
    def test_node_suite(self):
        # Agora's baseline comparison cannot approve a failed subtest.
        with self.subTest("VS Code JavaScript suite"):
            node = shutil.which("node")
            self.assertIsNotNone(node, "Node.js is required on PATH to run the VS Code tests.")
            files = sorted(path for path in VSCODE_DIR.glob("test/*.test.js") if path.is_file())
            self.assertTrue(files, f"No tests matched {VSCODE_DIR / 'test/*.test.js'}.")
            command = [node, "--test", *(path.relative_to(VSCODE_DIR).as_posix() for path in files)]

            deadline = monotonic() + TIMEOUT_SECONDS
            timed_out = False

            def interrupted():
                nonlocal timed_out
                timed_out = monotonic() >= deadline
                return timed_out

            # The runner terminates and waits for Node and its test workers.
            try:
                result = run_verification_command(
                    command, cwd=VSCODE_DIR, interrupted=interrupted, capture_output=True
                )
            except OSError as exc:
                self.fail(f"Could not run or clean up the VS Code JavaScript suite: {exc}")

            if timed_out or result.returncode != 0:
                reason = (
                    f"timed out after {TIMEOUT_SECONDS}s" if timed_out
                    else f"exited with code {result.returncode}"
                )
                # Keep TAP failure names even if later test output pushes them out of the tail.
                failures = "\n".join(
                    line for line in result.stdout.splitlines() if line.lstrip().startswith("not ok ")
                )
                self.fail(
                    f"Node.js {reason}.\n{failures}\n"
                    f"stdout tail:\n{result.stdout[-12000:]}\nstderr tail:\n{result.stderr[-4000:]}"
                )

            summary = "\n".join(result.stdout.strip().splitlines()[-8:])
            print(f"VS Code JavaScript suite passed ({len(files)} files).\n{summary}", flush=True)
