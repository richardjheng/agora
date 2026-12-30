"""Takeover protocol and process launch tests."""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agoralib import detach, jobs

try:
    from . import waiting
    from ._tempdir import ResilientTemporaryDirectory
except ImportError:
    import waiting
    from _tempdir import ResilientTemporaryDirectory


class TestDetach(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.offer = self.root / "offer"
        self.offer.mkdir()
        self.local = self.mock_detach("_launch_local")
        self.local.return_value.poll.return_value = None
        self.local.return_value.wait.return_value = 0
        self.wmi = self.mock_detach("_launch_wmi")
        self.verify = self.mock_detach("_verify_windows_process")
        temp = patch.object(detach.tempfile, "mkdtemp", return_value=str(self.offer))
        temp.start()
        self.addCleanup(temp.stop)

    def mock_detach(self, name):
        substitute = patch.object(detach, name)
        self.addCleanup(substitute.stop)
        return substitute.start()

    def launch_windows(self, timeout=10):
        with patch.object(detach.sys, "platform", "win32"):
            return detach.launch(["worker"], self.root, self.root / "out", self.root / "err",
                                 timeout=timeout)

    def ready(self):
        (self.offer / "ready").write_text(json.dumps([321, 1234.5]), encoding="utf-8")
        (self.offer / "launcher-done").touch()

    def test_breakaway_returns_verified_identity_and_releases_worker(self):
        self.ready()
        self.assertEqual(self.launch_windows(), detach.Takeover(321, 1234.5, "breakaway"))
        self.verify.assert_called_once_with(321, 1234.5)
        self.assertTrue((self.offer / "release").exists())
        self.wmi.assert_not_called()

    def test_breakaway_rejected_uses_wmi(self):
        self.local.side_effect = PermissionError("BREAKAWAY denied")
        self.wmi.side_effect = lambda *args: self.ready()
        self.assertEqual(self.launch_windows(), detach.Takeover(321, 1234.5, "wmi"))
        self.local.assert_called_once()
        self.wmi.assert_called_once()
        self.verify.assert_called_once_with(321, 1234.5)

    def test_wmi_failure_reports_both_failures_and_does_not_launch_again(self):
        self.local.side_effect = PermissionError("BREAKAWAY denied")
        self.wmi.side_effect = OSError("Win32_Process.Create returned 2")
        with self.assertRaisesRegex(detach.DetachError, r"BREAKAWAY denied.*returned 2.*regular terminal"):
            self.launch_windows()
        self.local.assert_called_once()
        self.wmi.assert_called_once()
        self.assertFalse(self.offer.exists())

    def test_unverified_job_membership_rejects_takeover(self):
        self.local.side_effect = PermissionError("BREAKAWAY denied")
        self.wmi.side_effect = lambda *args: self.ready()
        self.verify.side_effect = OSError("worker is still in the caller's Windows Job")
        with self.assertRaisesRegex(detach.DetachError, "wmi worker detachment could not be verified.*Windows Job"):
            self.launch_windows()
        self.verify.assert_called_once_with(321, 1234.5)
        self.assertFalse(self.offer.exists())

    def job_rejected(self):
        (self.offer / "job-rejected").write_text("launcher is still in a Windows Job", encoding="utf-8")

    def test_breakaway_launcher_still_in_job_uses_wmi_before_worker_starts(self):
        self.job_rejected()
        self.wmi.side_effect = lambda *args: self.ready()
        self.assertEqual(self.launch_windows(), detach.Takeover(321, 1234.5, "wmi"))
        self.wmi.assert_called_once()
        self.verify.assert_called_once_with(321, 1234.5)

    def test_unverified_identity_rejects_takeover(self):
        self.ready()
        self.verify.side_effect = OSError("worker creation time could not be verified")
        with self.assertRaisesRegex(detach.DetachError, "detachment could not be verified.*creation time"):
            self.launch_windows()
        self.assertFalse(self.offer.exists())

    def test_no_takeover_has_a_bounded_wait(self):
        clock = Mock()
        clock.monotonic.side_effect = [0, 0, 0, 0.05]
        clock.time.return_value = 1000
        with patch.object(detach, "time", clock), \
                self.assertRaisesRegex(detach.DetachError, "takeover timed out.*regular terminal"):
            self.launch_windows(timeout=0.05)
        clock.sleep.assert_called_once_with(0.05)
        self.verify.assert_not_called()
        self.assertFalse(self.offer.exists())

    def test_revoked_offer_cannot_be_accepted(self):
        self.offer.rmdir()
        offer = json.dumps([str(self.offer), time.time() + 10, 10])
        with patch.dict(os.environ, {detach._OFFER: offer}), \
                patch.object(detach, "_pid_started", return_value=1234.5), \
                self.assertRaisesRegex(detach.DetachError, "expired or was revoked"):
            detach.accept()


class TestWmiRequest(unittest.TestCase):
    def test_wmi_uses_hidden_noninteractive_start_and_sends_environment_via_stdin(self):
        with patch.object(detach.executables, "resolve_windows_system_executable", return_value="powershell.exe"), \
                patch.object(subprocess, "CREATE_NO_WINDOW", 0x08000000, create=True), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "321\n", "")) as run:
            detach._launch_wmi(["worker path", "arg with spaces"], {"TEST": "非 ASCII"}, 3)
        command, = run.call_args.args
        self.assertIn("-NonInteractive", command)
        self.assertIn("ShowWindow = 0", command[-1])
        self.assertIn("0x09000400", command[-1])
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000000)
        self.assertEqual(run.call_args.kwargs["timeout"], 3)
        request = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(request["environment"], ["TEST=非 ASCII"])
        self.assertEqual(request["command"], '"worker path" "arg with spaces"')


class TestDetachProcess(unittest.TestCase):
    def test_worker_takes_over_with_redirected_io_and_environment(self):
        self.exercise_worker(sys.executable)

    @unittest.skipUnless(sys.platform == "win32", "Windows Job membership")
    def test_native_worker_is_outside_the_callers_windows_job(self):
        self.exercise_worker(sys._base_executable)

    def exercise_worker(self, interpreter):
        with ResilientTemporaryDirectory(prefix="agora 測試 ") as tmp:
            root = Path(tmp)
            out = root / "worker.log"
            err = root / "worker.err"
            report = root / "report"
            finish = root / "finish"
            out.write_text("previous\n", encoding="utf-8")
            # Use the checked-out code even when agora test supplies a different Python.
            source = str(Path(detach.__file__).resolve().parents[1])
            code = textwrap.dedent(f"""\
                import json, os, signal, sys, time
                from pathlib import Path
                sys.path.insert(0, {source!r})
                from agoralib import detach
                from agoralib.atomicfile import atomic_write_text
                detach.accept()
                print(os.environ["AGORA_DETACH_TEST"], flush=True)
                print("redirected", file=sys.stderr, flush=True)
                details = [os.getpid(), os.getcwd(), os.environ["PYTHONUNBUFFERED"]]
                if sys.platform != "win32":
                    details += [os.getsid(0), signal.getsignal(signal.SIGHUP) == signal.SIG_IGN]
                    os.kill(os.getpid(), signal.SIGHUP)
                atomic_write_text(Path("report"), json.dumps(details))
                deadline = time.monotonic() + 30
                while not Path("finish").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                """)
            worker = detach.launch([interpreter, "-c", code], root, out, err, append=True,
                                   env={"AGORA_DETACH_TEST": "inherited override"})
            try:
                waiting.wait_until(report.is_file, timeout=10, message="worker did not finish takeover")
                details = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(details[0], worker.pid)
                self.assertEqual(Path(details[1]).resolve(), root.resolve())
                self.assertEqual(details[2], "1")
                self.assertEqual(out.read_text(encoding="utf-8"), "previous\ninherited override\n")
                self.assertEqual(err.read_text(encoding="utf-8"), "redirected\n")
                if sys.platform == "win32":
                    self.assertIn(worker.method, ("breakaway", "wmi"))
                    detach._verify_windows_process(worker.pid, worker.pid_started)
                else:
                    self.assertEqual(worker.method, "posix")
                    self.assertNotEqual(details[3], os.getsid(0))
                    self.assertTrue(details[4])
            finally:
                finish.touch()
                waiting.wait_until(lambda: not jobs.pid_alive(worker.pid), timeout=10,
                                   message="detached test worker did not exit")
