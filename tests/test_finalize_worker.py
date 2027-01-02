"""Use the real finalize worker entry point without launching an OS process."""

import argparse
import io
import json
import os
import socket
import tempfile
import time
import unittest
from contextlib import nullcontext
from functools import wraps
from pathlib import Path
from unittest.mock import Mock, patch

from agoralib import cli, detach, jobs


def run_fake_finalize_worker(argv, cwd, stdout, stderr, **kwargs):
    args = argparse.Namespace(
        thread=argv[argv.index("_finalize-worker") + 1],
        dispatch_id=argv[argv.index("--dispatch-id") + 1],
        job_id=argv[argv.index("--job-id") + 1],
    )
    with patch.object(detach, "accept"):
        try:
            cli.cmd_finalize_worker(cli.Workspace(cwd), args)
        except SystemExit:
            # The foreground reads the recorded worker result independently.
            pass
    return detach.Takeover(pid=os.getpid(), pid_started=jobs.pid_started(os.getpid()), method="fake")


def use_fake_finalize_launcher(test):
    @wraps(test)
    def wrapped(*args, **kwargs):
        with patch.object(detach, "launch", side_effect=run_fake_finalize_worker):
            return test(*args, **kwargs)

    return wrapped


class FinalizeWorkerEntryTests(unittest.TestCase):
    def test_takeover_rejection_precedes_thread_or_git_access(self):
        ws = Mock(spec=cli.Workspace)
        with patch.object(detach, "accept", side_effect=detach.DetachError("expired")), \
                patch.object(cli.worktree, "git") as git:
            with self.assertRaisesRegex(SystemExit, "expired"):
                cli.cmd_finalize_worker(ws, argparse.Namespace(thread="t", dispatch_id="d", job_id="f" * 32))
        ws.resolve_thread.assert_not_called()
        git.assert_not_called()


class FinalizeWaitLoopTests(unittest.TestCase):
    def _make_args(self) -> argparse.Namespace:
        return argparse.Namespace(
            thread="t1",
            dispatch_id="d1",
            background=False,
            accept_preexisting=False,
            doc_exempt=False,
            doc_edited_by=None,
            doc_adopt=False,
            reason=None,
            priority=None,
            priority_reason=None,
            sender=None,
        )

    def test_cmd_finalize_wait_loop_retries_transient_read_errors(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            thread = root / ".agora" / "threads" / "t1"
            (thread / "dispatches" / "d1").mkdir(parents=True, exist_ok=True)
            manifest_path = thread / "dispatches" / "d1" / "manifest.json"
            ws = Mock(spec=cli.Workspace)
            ws.root = root
            ws.control_root = root
            ws.resolve_thread.return_value = thread

            pid = os.getpid()
            pid_started = jobs.pid_started(pid)
            saved_states: list[dict] = []

            def _save_state(_thread, state):
                saved_states.append(json.loads(json.dumps(state)))

            state_calls = 0

            def _flaky_load_state(_thread):
                nonlocal state_calls
                state_calls += 1
                if state_calls == 1:
                    return {}
                if state_calls == 2:
                    raise OSError("state.json sharing violation")
                return {
                    "finalizer": {
                        "job_id": saved_states[-1]["finalizer"]["job_id"],
                        "dispatch_id": "d1",
                        "finalize_job": True,
                        "status": "checking",
                        "host": socket.gethostname(),
                        "pid": pid,
                        "pid_started": pid_started,
                        "requested_ts": time.time(),
                    }
                }

            read_responses = [
                PermissionError("sharing violation"),
                json.JSONDecodeError("Expecting value", "", 0),
                {},
                {},
                {"exit_code": 0, "stdout": "finalize ok\n"},
            ]
            read_calls = 0

            def _flaky_read_object(_path):
                nonlocal read_calls
                item = read_responses[read_calls]
                read_calls += 1
                if isinstance(item, BaseException):
                    raise item
                return item

            out = io.StringIO()
            with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                    patch.object(cli, "require_workspace_trust"), \
                    patch.object(cli.shares, "dispatch_lock", return_value=nullcontext()), \
                    patch.object(cli, "thread_lock", return_value=nullcontext()), \
                    patch.object(cli, "load_state", side_effect=_flaky_load_state), \
                    patch.object(cli, "save_state", side_effect=_save_state), \
                    patch.object(cli, "read_control_for_recovery", return_value={"stop_requested": False}), \
                    patch.object(cli, "_finalize_target", return_value=("d1", {"manifest": str(manifest_path)}, {}, {})), \
                    patch.object(cli.completions, "atomic_write"), \
                    patch.object(cli.completions, "read_object", side_effect=_flaky_read_object), \
                    patch.object(
                        cli.detach,
                        "launch",
                        return_value=detach.Takeover(pid=pid, pid_started=pid_started, method="fake"),
                    ), \
                    patch.object(cli.time, "sleep"), \
                    patch("sys.stdout", out):
                cli.cmd_finalize(ws, self._make_args())

            self.assertEqual(read_calls, 5)
            self.assertEqual(state_calls, 3)
            self.assertEqual(out.getvalue(), "finalize ok\n")

    def test_cmd_finalize_wait_loop_exits_when_read_errors_exceed_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            thread = root / ".agora" / "threads" / "t1"
            (thread / "dispatches" / "d1").mkdir(parents=True, exist_ok=True)
            manifest_path = thread / "dispatches" / "d1" / "manifest.json"
            ws = Mock(spec=cli.Workspace)
            ws.root = root
            ws.control_root = root
            ws.resolve_thread.return_value = thread
            pid = os.getpid()
            pid_started = jobs.pid_started(pid)

            with patch.dict(os.environ, {cli.NESTED_ENV: ""}), \
                    patch.object(cli, "require_workspace_trust"), \
                    patch.object(cli.shares, "dispatch_lock", return_value=nullcontext()), \
                    patch.object(cli, "thread_lock", return_value=nullcontext()), \
                    patch.object(cli, "load_state", return_value={}), \
                    patch.object(cli, "save_state"), \
                    patch.object(cli, "read_control_for_recovery", return_value={"stop_requested": False}), \
                    patch.object(cli, "_finalize_target", return_value=("d1", {"manifest": str(manifest_path)}, {}, {})), \
                    patch.object(cli.completions, "atomic_write"), \
                    patch.object(cli.completions, "read_object", side_effect=OSError("locked")), \
                    patch.object(
                        cli.detach,
                        "launch",
                        return_value=detach.Takeover(pid=pid, pid_started=pid_started, method="fake"),
                    ), \
                    patch.object(cli.merge, "MANIFEST_READ_RETRY_TIMEOUT", 0.02), \
                    patch.object(cli.time, "sleep"):
                with self.assertRaisesRegex(SystemExit, "finalize 未提交：locked"):
                    cli.cmd_finalize(ws, self._make_args())
