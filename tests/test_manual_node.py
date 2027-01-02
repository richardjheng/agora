import json
import os
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from agoralib import manualnode, node


class ManualNodeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        env = patch.dict(os.environ, {"AGORA_NODE_HOME": str(home)})
        env.start()
        self.addCleanup(env.stop)
        self.node = node.Node()
        (home / "config.json").write_text('{"mode":"manual"}', encoding="utf-8")
        project = self.node.project_config_path("Agora")
        project.parent.mkdir(parents=True)
        project.write_text("{}", encoding="utf-8")
        self.task = {"id": "test-id", "project": "Agora", "sha": "a" * 40, "checks": ["unit"],
                     "submitter": "operator", "submitted_at": node._now().isoformat(), "version": 1}

    def open(self, task_id="test-id"):
        with patch.object(manualnode, "require_console"):
            return manualnode.open_once(self.node, "Agora", task_id, 60)

    def test_reject_without_local_authorization(self):
        with self.assertRaisesRegex(node.TaskRejected, "尚未開啟"):
            self.node.accept_snapshot(self.task, b"bundle", manual=True)
        with self.assertRaisesRegex(node.TaskRejected, "模式"):
            self.node.accept_snapshot(self.task, b"bundle")
        with self.assertRaisesRegex(node.TaskRejected, "只受理"):
            self.node.accept(self.task)
        with patch.dict(os.environ, {"SSH_CONNECTION": "fixture"}):
            with self.assertRaisesRegex(node.TaskRejected, "本機互動主控台"):
                manualnode.open_once(self.node, "Agora", self.task["id"], 60)
        self.assertEqual(self.node.list_queue(), [])

    def test_expiry_scope_consumption_and_replay_identity(self):
        token = self.open()["token"]
        other = self.open("other")["token"]
        for task in (dict(self.task, id="other"), dict(self.task, project="Other")):
            with self.assertRaisesRegex(node.TaskRejected, "專案或任務不符"):
                self.node.accept_snapshot(task, b"bundle", manual=True, token=token)
        with patch.object(manualnode, "_now", return_value=node._now() + timedelta(seconds=61)):
            with self.assertRaisesRegex(node.TaskRejected, "已過期"):
                self.node.accept_snapshot(self.task, b"bundle", manual=True, token=token)
        record = self.node.accept_snapshot(self.task, b"bundle", manual=True, token=token)
        for changed in (dict(self.task, submitter="other"), dict(self.task, checks=["different"])):
            with self.assertRaisesRegex(node.TaskRejected, "different content"):
                self.node.accept_snapshot(changed, b"bundle", manual=True, token=token)
        self.assertEqual(self.node.accept_snapshot(self.task, b"bundle", manual=True, token=other), record)
        self.assertEqual(self.node.accept_snapshot(dict(self.task, id="other"), b"bundle",
                                                   manual=True, token=other)["sequence"], 2)
        with self.assertRaisesRegex(node.TaskRejected, "已經受理"):
            self.open()
        for path in self.node.home.rglob("*.json"):
            self.assertNotIn(token, path.read_text(encoding="utf-8"))

    def test_launch_from_console_hands_off_without_passing_token(self):
        grant = self.open()
        with patch.object(manualnode, "require_console") as console:
            with patch.object(manualnode.detach, "launch") as launch:
                manualnode.launch_once(self.node, self.task["id"])
        console.assert_called_once()
        argv = launch.call_args.args[0]
        self.assertEqual(argv[1:4], ["-m", "agoralib.manualnode", self.task["id"]])
        self.assertNotIn(grant["token"], str(launch.call_args))

    def test_audit_uses_only_queries_and_redacts_addresses(self):
        result = Mock(returncode=0, stdout=json.dumps({
            "listeners": ["0.0.0.0", "::1", "192.0.2.8"], "ipv4_forwarding": 0,
            "ipv6_forwarding": 1, "bridge_bindings": 0, "ics_connections": 0,
        }))
        with patch.object(manualnode.sys, "platform", "win32"), patch.object(
            manualnode.executables, "resolve_windows_system_executable", return_value="powershell.exe"
        ), patch.object(manualnode.subprocess, "run", return_value=result) as run:
            report = manualnode.audit_windows(2222)
        script = run.call_args.args[0][-1]
        for query in ("Get-NetTCPConnection", "Get-NetIPInterface", "Get-NetAdapterBinding",
                      "SharingEnabled"):
            self.assertIn(query, script)
        for change in ("Set-", "EnableSharing", "DisableSharing", "schtasks", "netsh"):
            self.assertNotIn(change, script)
        self.assertEqual([item["scope"] for item in report["listeners"]], ["wildcard", "loopback", "specific"])
        self.assertNotIn("192.0.2.8", json.dumps(report))

    def test_personal_tcp_checks_use_numeric_endpoints(self):
        with patch.object(manualnode.socket, "socket") as factory:
            connection = factory.return_value.__enter__.return_value
            connection.connect.side_effect = [TimeoutError, None]
            report = manualnode.probe_endpoints(["192.0.2.8:443", "[2001:db8::1]:443"])
        self.assertEqual([item["status"] for item in report["endpoints"]], ["timeout", "reachable"])
        self.assertEqual(report["code"], "unsafe_or_inconclusive")
