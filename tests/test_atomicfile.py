import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Lock
from unittest.mock import call, patch

from agoralib import atomicfile, worktree


class AtomicWriteTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "manifest.json"
        self.path.write_text("original", encoding="utf-8")

    def assert_contents(self, text):
        self.assertEqual(self.path.read_text(encoding="utf-8"), text)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_retries_permission_and_sharing_errors_before_success(self):
        sharing = OSError("sharing violation")
        sharing.winerror = 32
        replace = os.replace
        with patch.object(atomicfile, "_WINDOWS", True), \
                patch.object(atomicfile.time, "sleep") as sleep, \
                patch.object(os, "replace") as attempt:
            def replace_after_failures(source, destination):
                if attempt.call_count == 1:
                    raise PermissionError("access denied")
                if attempt.call_count == 2:
                    raise sharing
                replace(source, destination)

            attempt.side_effect = replace_after_failures
            atomicfile.atomic_write_text(self.path, "更新")
        self.assertEqual(attempt.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(0.05), call(0.1)])
        self.assert_contents("更新")

    def test_exhausted_retries_raise_original_error_and_remove_temp_file(self):
        error = PermissionError("access denied")
        with patch.object(atomicfile, "_WINDOWS", True), \
                patch.object(atomicfile.time, "sleep") as sleep, \
                patch.object(os, "replace", side_effect=error) as replace:
            with self.assertRaises(PermissionError) as caught:
                atomicfile.atomic_write_text(self.path, "new")
        self.assertIs(caught.exception, error)
        self.assertEqual(replace.call_count, sleep.call_count + 1)
        self.assertAlmostEqual(sum(args.args[0] for args in sleep.call_args_list), 2.75)
        self.assert_contents("original")

    def test_non_windows_permission_error_does_not_back_off(self):
        with patch.object(atomicfile, "_WINDOWS", False), \
                patch.object(atomicfile.time, "sleep") as sleep, \
                patch.object(os, "replace", side_effect=PermissionError) as replace:
            with self.assertRaises(PermissionError):
                atomicfile.atomic_write_text(self.path, "new")
        replace.assert_called_once()
        sleep.assert_not_called()
        self.assert_contents("original")

    def test_concurrent_manifest_saves_use_separate_temp_files(self):
        manifests = [{"manifest": str(self.path), "payload": char * 2048} for char in ("甲", "乙")]
        replace = os.replace
        ready = Barrier(2)
        sources = set()
        lock = Lock()

        def replace_together(source, destination):
            with lock:
                first_attempt = source not in sources
                sources.add(source)
            if first_attempt:
                ready.wait(timeout=5)
            replace(source, destination)

        with patch.object(os, "replace", side_effect=replace_together), ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(worktree.save, manifest) for manifest in manifests]
            for future in futures:
                future.result(timeout=10)
        self.assertEqual(len(sources), 2)
        self.assertIn(json.loads(self.path.read_text(encoding="utf-8")), manifests)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    @unittest.skipUnless(os.name == "nt", "Windows reader sharing semantics")
    def test_real_windows_read_handle_blocks_replace_until_closed(self):
        with self.path.open(encoding="utf-8") as reader:
            def release_reader(delay):
                self.assertEqual(reader.read(), "original")
                reader.close()

            with patch.object(atomicfile.time, "sleep", side_effect=release_reader) as sleep:
                atomicfile.atomic_write_text(self.path, "new")
        sleep.assert_called_once_with(0.05)
        self.assert_contents("new")
