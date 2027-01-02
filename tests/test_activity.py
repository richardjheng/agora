"""Tests for `agora activity` distinguishing queued vs running merge integration checks."""

import argparse
import io
import json
import os
import socket
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agoralib import checkqueue, cli, jobs, machine, worktree

try:
    from . import test_worktree as fixtures
except ImportError:
    import test_worktree as fixtures


class ActivityMergeCheckTests(unittest.TestCase):
    setUp = fixtures.WorktreeTests.setUp
    task = fixtures.WorktreeTests.task
    message = fixtures.WorktreeTests.message
    modify = fixtures.WorktreeTests.modify

    def test_finalize_job_visible_in_activity_and_status(self):
        ws = cli.Workspace(self.root)
        state = cli.load_state(self.thread)
        state["finalizer"] = {"dispatch_id": "retained", "job_id": "manual", "finalize_id": "manual",
                              "finalize_job": True, "worker": "codex", "status": "starting",
                              "host": socket.gethostname(), "requested_ts": time.time()}
        cli.save_state(self.thread, state)
        active = [item for item in cli.activity(ws) if item.get("job_id") == "manual"]
        self.assertEqual([item["status"] for item in active], ["starting"])
        with patch("sys.stdout", io.StringIO()) as output:
            cli.cmd_status(ws, argparse.Namespace(thread=self.thread.name, wait=None, json=True))
        self.assertEqual(json.loads(output.getvalue())["finalize_job"]["job_id"], "manual")
        state["finalizer"]["requested_ts"] -= 61
        cli.save_state(self.thread, state)
        interrupted = [item for item in cli.activity(ws) if item.get("job_id") == "manual"]
        self.assertEqual([item["type"] for item in interrupted], ["check_interrupted"])
        self.assertIn("--dispatch-id retained", interrupted[0]["recovery_command"])

    def _prepare_merge_in_progress(self, batch_id="batch-merge-001", dispatch_id="d001"):
        pid = os.getpid()
        pid_started = jobs.pid_started(pid)
        host = socket.gethostname()
        meta = self.task(key=dispatch_id, allowed=["app.py"])
        meta["merge_record"] = {
            "check_in_progress": {
                "batch_id": batch_id,
                "host": host,
                "pid": pid,
                "pid_started": pid_started,
                "started_at": "2026-12-19T10:00:00+08:00",
                "priority": "normal",
            }
        }
        worktree.save(meta)
        cli.save_state(self.thread, {
            "topic": "整合驗證排隊顯示測試",
            "parties": {},
            "messages": [],
            "relay": {
                "dispatch_id": dispatch_id,
                "manifest": meta["manifest"],
                "worker": "antigravity",
                "status": "done",
            },
        })
        return pid, pid_started, dispatch_id, batch_id

    def test_activity_distinguishes_queued_and_running_merge_checks(self):
        pid, pid_started, dispatch_id, batch_id = self._prepare_merge_in_progress()
        ws = cli.Workspace(self.root)
        slots_path = checkqueue.slots_dir(self.root)
        slots_path.mkdir(parents=True, exist_ok=True)

        # Hold the single slot with another live process entry, and enqueue our merge check at position 2
        other_thread = str((self.root / ".agora" / "threads" / "other").resolve())
        (slots_path / f"slot-000000000001-{pid}-holder.json").write_text(json.dumps({
            "seq": 1, "pid": pid, "pid_started": pid_started,
            "batch_id": "batch-holder", "workspace": str(self.root.resolve()),
            "kind": "check", "thread": other_thread, "priority": "normal",
            "started_ts": time.time() - 5.0,
        }), encoding="utf-8")
        (slots_path / f"wait-000000000002-{pid}-ahead.json").write_text(json.dumps({
            "seq": 2, "pid": pid, "pid_started": pid_started,
            "batch_id": "batch-ahead", "workspace": str(self.root.resolve()),
            "kind": "check", "thread": other_thread, "priority": "normal",
        }), encoding="utf-8")
        wait_file = slots_path / f"wait-000000000003-{pid}-merge.json"
        wait_file.write_text(json.dumps({
            "seq": 3, "pid": pid, "pid_started": pid_started,
            "batch_id": batch_id, "workspace": str(self.root.resolve()),
            "kind": "merge", "thread": checkqueue._path_key(self.thread),
            "dispatch_id": dispatch_id, "priority": "normal",
        }), encoding="utf-8")

        # Queued state
        with patch.dict(os.environ, {machine.MACHINE_LOCK_ENV: str(self.root / "no-such-machine" / "heavy.lock")}):
            items = cli.activity(ws)
            merge_items = [it for it in items if it["type"] == "merge_check"]
            self.assertEqual(len(merge_items), 1)
            self.assertEqual(merge_items[0]["status"], "queued")
            self.assertEqual(merge_items[0]["queue_position"], 2)

            out_text = io.StringIO()
            with patch("sys.stdout", out_text):
                cli.cmd_activity(ws, argparse.Namespace(json=False))
            rendered = out_text.getvalue()
            self.assertIn("整合驗證排隊中（第 2 位）", rendered)
            self.assertIn("排隊中，等待槽位（第 2 位）", rendered)
            self.assertNotIn("整合驗證進行中", rendered)

            out_json = io.StringIO()
            with patch("sys.stdout", out_json):
                cli.cmd_activity(ws, argparse.Namespace(json=True))
            parsed = json.loads(out_json.getvalue())
            self.assertEqual(parsed[0]["status"], "queued")
            self.assertEqual(parsed[0]["queue_position"], 2)

            # Promote merge check to running slot
            wait_file.unlink()
            (slots_path / f"slot-000000000003-{pid}-merge.json").write_text(json.dumps({
                "seq": 3, "pid": pid, "pid_started": pid_started,
                "batch_id": batch_id, "workspace": str(self.root.resolve()),
                "kind": "merge", "thread": checkqueue._path_key(self.thread),
                "dispatch_id": dispatch_id, "priority": "normal",
                "started_ts": time.time() - 12.0,
            }), encoding="utf-8")

            items = cli.activity(ws)
            merge_items = [it for it in items if it["type"] == "merge_check"]
            self.assertEqual(len(merge_items), 1)
            self.assertEqual(merge_items[0]["status"], "checking")
            self.assertIsNone(merge_items[0]["queue_position"])

            out_text = io.StringIO()
            with patch("sys.stdout", out_text):
                cli.cmd_activity(ws, argparse.Namespace(json=False))
            rendered = out_text.getvalue()
            self.assertIn("整合驗證進行中", rendered)
            self.assertIn("已執行", rendered)
            self.assertNotIn("整合驗證排隊中", rendered)

            out_json = io.StringIO()
            with patch("sys.stdout", out_json):
                cli.cmd_activity(ws, argparse.Namespace(json=True))
            parsed = json.loads(out_json.getvalue())
            self.assertEqual(parsed[0]["status"], "checking")
            self.assertIsNone(parsed[0]["queue_position"])

    def test_activity_displays_machine_holder_and_waiter(self):
        ws = cli.Workspace(self.root)
        lock_path = self.root / "machine" / "heavy.lock"
        fake_status = {
            "machine_id": "test-host",
            "lock_path": str(lock_path),
            "held": True,
            "holder": {
                "source": "dlb4_web/stress",
                "class": "heavy",
                "pid": os.getpid(),
                "pid_status": "存活",
                "started_at": "2026-12-31 12:00:00",
                "elapsed_seconds": 45.0,
            },
            "waiters": [
                {
                    "position": 1,
                    "seq": 2,
                    "source": "agora/check",
                    "class": "heavy",
                    "pid": os.getpid(),
                    "pid_status": "未知",
                    "waited_seconds": 12.0,
                }
            ],
        }
        with patch.object(machine, "get_status", return_value=fake_status):
            items = cli.activity(ws)
            types = [it["type"] for it in items]
            self.assertIn("machine_holder", types)
            self.assertIn("machine_waiter", types)

            out_text = io.StringIO()
            with patch("sys.stdout", out_text):
                cli.cmd_activity(ws, argparse.Namespace(json=False))
            rendered = out_text.getvalue()
            self.assertIn("機器准入持有者｜dlb4_web/stress", rendered)
            self.assertIn("機器准入排隊第 1 位｜agora/check", rendered)
            self.assertIn("未知", rendered)


if __name__ == "__main__":
    unittest.main()
