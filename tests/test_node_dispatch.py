import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from agoralib import cli, dispatchnode, manualnode, node, nodes, trust


KEY = base64.b64encode(b"fixture public host key").decode()
FINGERPRINT = "SHA256:" + base64.b64encode(
    hashlib.sha256(b"fixture public host key").digest()
).decode().rstrip("=")


class NodeDispatchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.nodes_home = self.base / "nodes"
        self.node_home = self.base / "node"
        self.dispatch_home = self.base / "dispatches"
        self.ssh_home = self.base / ".ssh"
        self.ssh_home.mkdir()
        self.known_hosts = self.ssh_home / "known_hosts"
        self.known_hosts.write_text(f"worker.local ssh-ed25519 {KEY}\n", encoding="utf-8")
        self.identity = self.ssh_home / "id_ed25519"
        self.identity.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nSECRET_KEY_MATERIAL\n", encoding="utf-8")

        env = patch.dict(os.environ, {
            "AGORA_NODES_HOME": str(self.nodes_home),
            "AGORA_NODE_HOME": str(self.node_home),
            "AGORA_NODE_DISPATCHES_HOME": str(self.dispatch_home),
        })
        env.start()
        self.addCleanup(env.stop)

        self.registry = nodes.Registry(self.nodes_home)
        self.store = dispatchnode.DispatchStore(self.dispatch_home)
        self.node = node.Node()

        self.ssh_path = {
            "id": "lan",
            "type": "ssh",
            "network": "lan",
            "host": "worker.local",
            "user": "richard",
            "port": 22,
            "identity_files": [str(self.identity)],
            "fingerprint": FINGERPRINT,
            "verified": True,
            "known_hosts_files": [str(self.known_hosts)],
        }
        self.registry.add({
            "id": "pc-b",
            "name": "Personal Node B",
            "platform": "windows",
            "mode": "resident",
            "paths": [self.ssh_path],
        })

        # Create a sample git workspace
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        subprocess.run(["git", "init", "--quiet"], cwd=self.workspace, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.workspace, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=self.workspace, check=True)
        (self.workspace / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
        (self.workspace / "tracked.py").write_text("VALUE = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore", "tracked.py"], cwd=self.workspace, check=True)
        subprocess.run(["git", "commit", "--quiet", "-m", "initial"], cwd=self.workspace, check=True)
        # Untracked non-ignored file + excluded directories
        (self.workspace / "untracked.py").write_text("EXTRA = 2\n", encoding="utf-8")
        (self.workspace / "skip.ignored").write_text("ignored\n", encoding="utf-8")
        (self.workspace / ".venv").mkdir()
        (self.workspace / ".venv" / "marker.txt").write_text("no", encoding="utf-8")
        (self.workspace / "venv").mkdir()
        (self.workspace / "venv" / "marker.txt").write_text("no", encoding="utf-8")
        (self.workspace / ".agora").mkdir()
        (self.workspace / ".agora" / "config.json").write_text("{}", encoding="utf-8")

        # Register project & trust on node side
        self.trust_store = self.base / "trusted_workspaces.json"
        self.node_project_ws = self.base / "node_project_ws"
        self.node_project_ws.mkdir()
        (self.node_project_ws / ".agora").mkdir()
        (self.node_project_ws / ".agora" / "config.json").write_text("{}", encoding="utf-8")
        trust.grant(self.node_project_ws, store_path=self.trust_store)
        self.node.project_config_path("Agora").parent.mkdir(parents=True, exist_ok=True)
        self.node.project_config_path("Agora").write_text(
            json.dumps({
                "version": 1,
                "project": "Agora",
                "workspace": str(self.node_project_ws),
                "repo_id": trust.repo_identity(self.workspace),
            }),
            encoding="utf-8",
        )
        self.node_checks = {"unit": [sys.executable, "-c", "from pathlib import Path; "
                                     "assert Path('untracked.py').is_file(); "
                                     "assert not Path('.venv').exists(); "
                                     "assert not Path('venv').exists(); "
                                     "assert not Path('.agora').exists(); "
                                     "print('Ran 1 test\\nOK')"]}

        self.ssh_calls = []
        self.drop_next_accept_reply = False
        self.ssh_override = None

    def _fake_ssh_run(self, command, **kwargs):
        if command and command[0] == "ssh":
            self.ssh_calls.append(command)
            for flag, val in nodes.quota.NO_WINDOW.items():
                self.assertEqual(kwargs.get(flag), val)
            if self.ssh_override is not None:
                return self.ssh_override(command, **kwargs)
            idx = command.index("--")
            remote_argv = command[idx + 2:]
            if remote_argv[:4] == ["agora", "node", "accept", "--stdin"]:
                payload = json.loads(kwargs["input"])
                try:
                    rec = self.node.accept_snapshot(
                        payload["task"], base64.b64decode(payload["bundle_b64"]),
                        manual="--manual" in remote_argv, token=payload.get("token"),
                    )
                except node.TaskRejected as exc:
                    return subprocess.CompletedProcess(command, 1, "", str(exc))
                if self.drop_next_accept_reply:
                    self.drop_next_accept_reply = False
                    return subprocess.CompletedProcess(command, 255, "", "Connection timed out")
                return subprocess.CompletedProcess(command, 0, json.dumps(rec), "")
            if remote_argv[:3] == ["agora", "node", "status"]:
                rec = self.node.get_task(remote_argv[3])
                return subprocess.CompletedProcess(command, 0, json.dumps(rec), "")
            if remote_argv[:3] == ["agora", "node", "fetch"]:
                task_id = remote_argv[3]
                rec = self.node.acknowledge_result(task_id) if "--ack" in remote_argv else self.node.get_task(task_id)
                log_text = Path(rec["log_path"]).read_text(encoding="utf-8") if Path(rec["log_path"]).is_file() else ""
                return subprocess.CompletedProcess(command, 0, json.dumps({"record": rec, "log": log_text}), "")
        return subprocess.run(command, **kwargs)

    def test_end_to_end_publish_submit_serve_status_fetch_and_no_secrets(self):
        real_run = subprocess.run
        with patch.object(dispatchnode.subprocess, "run", side_effect=lambda cmd, **kw: (
            self._fake_ssh_run(cmd, **kw) if cmd and cmd[0] == "ssh" else real_run(cmd, **kw)
        )):
            rec = dispatchnode.submit_dispatch(
                self.workspace, "Agora", "pc-b", ["unit"],
                task_id="job-e2e", registry=self.registry, store=self.store,
            )
            self.assertEqual(rec["status"], "queued")
            self.assertEqual(rec["registry_version"], 1)
            self.assertEqual(rec["path_id"], "lan")

            # Run node worker
            executor = node.SnapshotExecutor(self.node, self.node_checks, trust_store_path=self.trust_store)
            self.node.serve(once=True, executor=executor)

            status_rec = dispatchnode.query_status("pc-b", "job-e2e", registry=self.registry, store=self.store)
            self.assertEqual(status_rec["status"], "passed")
            self.assertTrue(status_rec["node_trust"]["trusted"])
            self.assertTrue(status_rec["node_project"]["valid"])

            fetched = dispatchnode.fetch_result("pc-b", "job-e2e", registry=self.registry, store=self.store)
            self.assertEqual(fetched["exit_code"], 0)
            self.assertEqual(fetched["remote_record"]["actual_sha"], rec["sha"])
            self.assertIn("Ran 1 test", fetched["output"])

        # Dispatch record must not contain private key material or tokens
        saved_text = self.store._path("job-e2e").read_text(encoding="utf-8")
        self.assertNotIn("SECRET_KEY_MATERIAL", saved_text)
        self.assertNotIn("BEGIN OPENSSH PRIVATE KEY", saved_text)

    def test_routing_denied_and_ssh_failure_never_reroute(self):
        # Add a second node pc-c that WOULD be allowed, plus a relay-repo path on pc-b
        self.registry.add({
            "id": "pc-c",
            "name": "Other Node",
            "platform": "linux",
            "mode": "resident",
            "paths": [dict(self.ssh_path, id="lan-c", host="other.local")],
        })
        self.registry.change("nodes", "pc-b", "set", lambda b: dict(b, deny=["secret-proj"]))
        with self.assertRaisesRegex(dispatchnode.DispatchError, "不自動改派"):
            dispatchnode.submit_dispatch(
                self.workspace, "secret-proj", "pc-b", ["unit"],
                registry=self.registry, store=self.store,
            )
        self.assertEqual(self.ssh_calls, [])

        # Allow project, disable ssh path, add relay-repo path -> must reject (D2b only ssh)
        self.registry.change("nodes", "pc-b", "set", lambda b: dict(
            b, deny=[], paths=[dict(self.ssh_path, enabled=False), {"id": "relay", "type": "relay-repo"}],
        ))
        with self.assertRaisesRegex(dispatchnode.DispatchError, "不自動改派"):
            dispatchnode.submit_dispatch(
                self.workspace, "Agora", "pc-b", ["unit"],
                registry=self.registry, store=self.store,
            )
        self.assertEqual(self.ssh_calls, [])

        # Re-enable ssh, simulate SSH connection refused -> must not reroute to pc-c
        self.registry.change("nodes", "pc-b", "set", lambda b: dict(b, paths=[self.ssh_path]))
        self.ssh_override = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 255, "", "Connection refused")
        real_run = subprocess.run
        with patch.object(dispatchnode.subprocess, "run", side_effect=lambda cmd, **kw: (
            self._fake_ssh_run(cmd, **kw) if cmd and cmd[0] == "ssh" else real_run(cmd, **kw)
        )):
            with self.assertRaisesRegex(dispatchnode.DispatchError, "不自動改派"):
                dispatchnode.submit_dispatch(
                    self.workspace, "Agora", "pc-b", ["unit"],
                    registry=self.registry, store=self.store,
                )
        self.assertEqual(len(self.ssh_calls), 1)
        self.assertIn("worker.local", self.ssh_calls[0])

    def test_disconnect_resubmit_returns_original_without_reexecution(self):
        self.drop_next_accept_reply = True
        real_run = subprocess.run
        with patch.object(dispatchnode.subprocess, "run", side_effect=lambda cmd, **kw: (
            self._fake_ssh_run(cmd, **kw) if cmd and cmd[0] == "ssh" else real_run(cmd, **kw)
        )):
            with self.assertRaisesRegex(dispatchnode.DispatchError, "SSH 連線失敗"):
                dispatchnode.submit_dispatch(
                    self.workspace, "Agora", "pc-b", ["unit"],
                    task_id="job-dedup", registry=self.registry, store=self.store,
                )
            # Task was already persisted on the node!
            self.assertEqual(self.node.get_task("job-dedup")["sequence"], 1)

            # Retry with same ID -> gets original acceptance record, queue length stays 1
            retried = dispatchnode.submit_dispatch(
                self.workspace, "Agora", "pc-b", ["unit"],
                task_id="job-dedup", registry=self.registry, store=self.store,
            )
            self.assertEqual(retried["sequence"], 1)
            self.assertEqual(len(self.node.list_queue()), 1)

    def test_fetch_rejects_sha_mismatch(self):
        real_run = subprocess.run
        with patch.object(dispatchnode.subprocess, "run", side_effect=lambda cmd, **kw: (
            self._fake_ssh_run(cmd, **kw) if cmd and cmd[0] == "ssh" else real_run(cmd, **kw)
        )):
            dispatchnode.submit_dispatch(
                self.workspace, "Agora", "pc-b", ["unit"],
                task_id="job-badsha", registry=self.registry, store=self.store,
            )
            executor = node.SnapshotExecutor(self.node, self.node_checks, trust_store_path=self.trust_store)
            self.node.serve(once=True, executor=executor)
            with self.assertRaisesRegex(dispatchnode.DispatchError, "SHA 不符"):
                dispatchnode.fetch_result(
                    "pc-b", "job-badsha", expected_sha="f" * 40,
                    registry=self.registry, store=self.store,
                )

    def test_wait_timeout_raises_with_recovery(self):
        real_run = subprocess.run
        with patch.object(dispatchnode.subprocess, "run", side_effect=lambda cmd, **kw: (
            self._fake_ssh_run(cmd, **kw) if cmd and cmd[0] == "ssh" else real_run(cmd, **kw)
        )):
            dispatchnode.submit_dispatch(
                self.workspace, "Agora", "pc-b", ["unit"],
                task_id="job-wait", registry=self.registry, store=self.store,
            )
            with self.assertRaises(dispatchnode.DispatchTimeout) as raised:
                dispatchnode.wait_and_fetch(
                    "pc-b", "job-wait", wait_timeout=0, poll_interval=0,
                    registry=self.registry, store=self.store,
                )
            self.assertIn("agora nodes task-status pc-b job-wait", raised.exception.recovery)

    def test_dispatch_store_rejects_secrets(self):
        with self.assertRaises(ValueError):
            self.store.save({"task_id": "bad", "token": "ghp_1234567890123456789012345"})
        with self.assertRaises(ValueError):
            self.store.save({"task_id": "bad2", "key": "-----BEGIN OPENSSH PRIVATE KEY-----"})

    def _manual_dispatch(self, task_id, token=None):
        return dispatchnode.submit_dispatch(
            self.workspace, "Agora", "pc-b", ["unit"], task_id=task_id,
            registry=self.registry, store=self.store, token=token,
        )

    def test_manual_disconnect_and_resubmit_after_worker_finishes(self):
        self.registry.change("nodes", "pc-b", "set", lambda before: dict(before, mode="manual"))
        (self.node_home / "config.json").write_text('{"mode":"manual"}', encoding="utf-8")
        task_id = "company-once"
        with patch.object(manualnode, "require_console"):
            grant = manualnode.open_once(self.node, "Agora", task_id, 60)
            later = manualnode.open_once(self.node, "Agora", "other-task", 60)
        token = grant["token"]
        argv_calls = []
        running = Event()
        disconnected = Event()
        executor = node.SnapshotExecutor(self.node, self.node_checks, trust_store_path=self.trust_store)

        def execute_after_disconnect(*args):
            running.set()
            if not disconnected.wait(10):
                raise RuntimeError("fake SSH did not disconnect")
            return executor(*args)

        execute = Mock(side_effect=execute_after_disconnect)

        def disconnect(cmd, **kwargs):
            argv_calls.append(cmd[-4:])
            payload = json.loads(kwargs["input"])
            if len(argv_calls) == 1:
                self.node.accept_snapshot(payload["task"], base64.b64decode(payload["bundle_b64"]),
                                          manual=True, token=payload["token"])
                self.assertTrue(running.wait(10))
            return subprocess.CompletedProcess(cmd, 255, "", "Connection timed out")

        self.ssh_override = disconnect
        real_run = subprocess.run
        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(
            dispatchnode.subprocess, "run", side_effect=lambda cmd, **kw: (
            self._fake_ssh_run(cmd, **kw) if cmd and cmd[0] == "ssh" else real_run(cmd, **kw)
        )):
            digest = manualnode._digest(token)
            worker = pool.submit(manualnode.serve_once, self.node, task_id, digest,
                                 grant["expires_at"], executor=execute)
            try:
                with self.assertRaisesRegex(dispatchnode.DispatchError, "可能受公司 VPN 阻擋本地網路"):
                    self._manual_dispatch(task_id, token)
            finally:
                disconnected.set()
            self.assertEqual(len(self.ssh_calls), 2)
            self.assertEqual(argv_calls[0], argv_calls[1])
            self.assertNotIn(token, str(self.ssh_calls))

            worker.result(timeout=20)
            manualnode.serve_once(self.node, task_id, digest, grant["expires_at"], executor=execute)
            self.assertEqual(execute.call_count, 1)
            self.ssh_override = None
            retried = self._manual_dispatch(task_id)
            self.assertEqual((retried["status"], retried["sequence"]), ("passed", 1))
            fetched = dispatchnode.fetch_result("pc-b", task_id, registry=self.registry, store=self.store)
            self.assertIn("Ran 1 test", fetched["output"])
            self.assertEqual(self._manual_dispatch("other-task", later["token"])["sequence"], 2)
        for path in [*self.node_home.rglob("*.json"), *self.node_home.rglob("*.log"),
                     *self.dispatch_home.rglob("*.json")]:
            self.assertNotIn(token, path.read_text(encoding="utf-8"))

    def test_cli_nodes_dispatch_status_fetch(self):
        real_run = subprocess.run
        with patch.object(dispatchnode.subprocess, "run", side_effect=lambda cmd, **kw: (
            self._fake_ssh_run(cmd, **kw) if cmd and cmd[0] == "ssh" else real_run(cmd, **kw)
        )):
            out = io.StringIO()
            with redirect_stdout(out):
                cli.main([
                    "nodes", "dispatch", "pc-b", "--project", "Agora",
                    "--checks", "unit", "--task-id", "job-cli", "--workspace", str(self.workspace),
                ])
            self.assertEqual(json.loads(out.getvalue())["status"], "queued")

            executor = node.SnapshotExecutor(self.node, self.node_checks, trust_store_path=self.trust_store)
            self.node.serve(once=True, executor=executor)

            out = io.StringIO()
            with redirect_stdout(out):
                cli.main(["nodes", "task-status", "pc-b", "job-cli"])
            self.assertEqual(json.loads(out.getvalue())["status"], "passed")

            out = io.StringIO()
            with redirect_stdout(out):
                cli.main(["nodes", "fetch", "pc-b", "job-cli"])
            self.assertEqual(json.loads(out.getvalue())["exit_code"], 0)
