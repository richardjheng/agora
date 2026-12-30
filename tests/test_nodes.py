import argparse
import base64
import hashlib
import io
import json
import multiprocessing
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agoralib import cli, nodes


KEY = base64.b64encode(b"fixture public host key").decode()
FINGERPRINT = "SHA256:" + base64.b64encode(
    hashlib.sha256(b"fixture public host key").digest()
).decode().rstrip("=")


def ssh(path_id="lan", network="lan", **overrides):
    return dict({"id": path_id, "type": "ssh", "network": network, "host": "board.example",
                 "user": "reviewer", "port": 2222, "fingerprint": FINGERPRINT}, **overrides)


def node(node_id="board", **overrides):
    return dict({"id": node_id, "name": "Review board", "platform": "windows", "mode": "manual"},
                **overrides)


def add_many(home, prefix, ready):
    if not ready.wait(15):
        raise RuntimeError("writers did not start together")
    registry = nodes.Registry(home)
    for index in range(5):
        registry.add(node(f"{prefix}-{index}"))


class RouteTest(unittest.TestCase):
    def test_route_matrix(self):
        relay = {"id": "relay", "type": "relay-repo"}
        tailscale = ssh("tail", "tailscale")
        company = {"types": ["ssh"], "networks": ["lan"]}
        cases = [
            ("taixu denied", "taixu", {"deny": ["taixu"], "paths": [ssh(), relay]}, {},
             [], {"lan": ["禁止清單"], "relay": ["禁止清單"]}),
            ("company LAN disabled", "company", {"paths": [ssh(enabled=False), tailscale, relay]}, company,
             [], {"lan": ["已停用"], "tail": ["禁止此 SSH 網路"], "relay": ["禁止此路徑類型"]}),
            ("company LAN absent", "company", {"paths": [tailscale, relay]}, company,
             [], {"tail": ["禁止此 SSH 網路"], "relay": ["禁止此路徑類型"]}),
            ("company LAN allowed", "company", {"paths": [relay, ssh(), tailscale]}, company,
             ["lan"], {"relay": ["禁止此路徑類型"], "tail": ["禁止此 SSH 網路"]}),
            ("channel disabled", "agora", {"paths": [ssh(enabled=False), tailscale]}, {},
             ["tail"], {"lan": ["已停用"]}),
            ("priority then ID", "agora", {"paths": [ssh("z"), ssh("a"), ssh("first", priority=1)]}, {},
             ["first", "a", "z"], {}),
            ("deny wins", "taixu", {"allow": ["taixu"], "deny": ["taixu"], "paths": [ssh()]}, {},
             [], {"lan": ["禁止清單"]}),
            ("node disabled", "agora", {"enabled": False, "paths": [ssh()]}, {},
             [], {"lan": ["節點已停用"]}),
            ("project outside allow list", "taixu", {"allow": ["agora"], "paths": [ssh()]}, {},
             [], {"lan": ["允許清單"]}),
            ("no routes", "agora", {}, {}, [], {None: ["沒有路徑"]}),
            ("multiple exclusion reasons", "company", {"enabled": False, "paths": [dict(tailscale, enabled=False)]},
             company, [], {"tail": ["節點已停用", "路徑已停用", "禁止此 SSH 網路"]}),
        ]
        for name, project, fields, policy, expected, excluded in cases:
            with self.subTest(name=name):
                config = nodes._node(node(**fields))
                before = json.dumps(config)
                result = nodes.route(project, config, policy)
                self.assertEqual(result["node"], "board")
                self.assertEqual(result["status"], "allowed" if expected else "denied")
                self.assertEqual([path["id"] for path in result["candidates"]], expected)
                reasons = {item["path"]: item["reasons"] for item in result["reasons"]}
                self.assertEqual(reasons.keys(), excluded.keys())
                for path, fragments in excluded.items():
                    for fragment in fragments:
                        self.assertTrue(any(fragment in reason for reason in reasons[path]))
                self.assertEqual(json.dumps(config), before)


class RegistryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.registry = nodes.Registry(self.home / "nodes")

    def test_versioned_audit_never_reads_key(self):
        secret = "-----BEGIN OPENSSH PRIVATE KEY-----\nprivate fixture\n"
        identity = self.home / "identity"
        identity.write_text(secret, encoding="utf-8")
        paths = [ssh(identity_files=[str(identity)])]
        with patch.object(nodes.getpass, "getuser", return_value="reviewer"):
            self.registry.add(node(paths=paths))
            self.registry.change("nodes", "board", "set", lambda before: dict(before, enabled=False))
            self.registry.change("nodes", "board", "set", lambda before: before)
            self.registry.change("projects", "company", "policy", lambda _: {"types": ["ssh"]})
            with self.assertRaises(ValueError):
                self.registry.add(node("invalid", paths=[ssh(identity_files=[secret])]))
            with self.assertRaises(ValueError):
                self.registry.add(node("invalid", paths=[ssh(token="secret")]))
        history = self.registry.history()
        self.assertEqual([event["version"] for event in history], [1, 2, 3])
        self.assertEqual(history[1]["before"], history[0]["after"])
        self.assertEqual(history[1]["actor"], "reviewer")
        self.assertEqual(history[1]["target"], {"collection": "nodes", "id": "board"})
        self.assertEqual(history[1]["after"]["paths"][0]["identity_files"], [str(identity)])
        self.assertNotIn("private fixture", self.registry.log.read_text(encoding="utf-8"))
        self.assertNotIn("private fixture", self.registry.settings.read_text(encoding="utf-8"))
        self.assertEqual(self.registry.snapshot()["version"], 3)

    def test_two_writers_preserve_all_versions(self):
        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        processes = [context.Process(target=add_many, args=(str(self.registry.home), prefix, ready))
                     for prefix in ("pc-a", "pc-b")]
        for process in processes:
            process.start()
        try:
            ready.set()
            for process in processes:
                process.join(25)
                self.assertEqual(process.exitcode, 0)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join()
                process.close()
        state = self.registry.snapshot()
        self.assertEqual(set(state["nodes"]), {f"pc-{pc}-{index}" for pc in "ab" for index in range(5)})
        self.assertEqual(state["version"], 10)
        self.assertEqual([event["version"] for event in self.registry.history()], list(range(1, 11)))

    def test_recovers_interrupted_write_without_duplicate_history(self):
        original = nodes._write

        def fail_settings(path, text):
            if path == self.registry.settings:
                raise OSError("interrupted settings replacement")
            original(path, text)

        with patch.object(nodes, "_write", side_effect=fail_settings), self.assertRaises(OSError):
            self.registry.add(node())
        self.assertTrue(self.registry.pending.exists())
        self.assertEqual(self.registry.snapshot()["version"], 1)
        self.assertFalse(self.registry.pending.exists())
        self.assertEqual(len(self.registry.history()), 1)

    def test_cli_dispatch_and_version(self):
        def run(*args, status=None):
            output = io.StringIO()
            with redirect_stdout(output):
                if status is None:
                    cli.main(["nodes", *args])
                else:
                    with self.assertRaises(SystemExit) as raised:
                        cli.main(["nodes", *args])
                    self.assertEqual(raised.exception.code, status)
            return json.loads(output.getvalue())

        with patch.dict(os.environ, {"AGORA_NODES_HOME": str(self.registry.home)}):
            with patch.object(cli, "resolve_workspace", side_effect=AssertionError("user-level command")):
                self.assertEqual(run("add", "board", "--name", "Board", "--platform", "linux", "--mode",
                                     "manual", "--path-json", json.dumps(ssh()))["version"], 1)
                self.assertEqual(run("list")["nodes"][0]["id"], "board")
                self.assertEqual(run("policy", "company", "--types", "ssh", "--networks", "lan")["version"], 2)
                self.assertEqual(run("policy", "company", "--types", "ssh")["version"], 2)
                self.assertEqual(self.registry.snapshot()["projects"]["company"]["networks"], ["lan"])
                self.assertEqual(run("route", "company", "--node", "board")["candidates"][0]["id"], "lan")
                self.assertEqual(run("set", "board", "--path-enabled", "lan", "no")["version"], 3)
                self.assertEqual(run("route", "company", "--node", "board", status=1)["status"], "denied")
                self.assertEqual(run("show", "board")["version"], 3)
                self.assertEqual(run("remove", "board")["version"], 4)
                self.assertEqual(len(run("history")), 4)


class SSHTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.ssh_home = self.home / ".ssh"
        self.ssh_home.mkdir()
        self.known_hosts = self.ssh_home / "known_hosts"
        self.known_hosts.write_text("known hosts fixture\n", encoding="utf-8")
        self.config = self.ssh_home / "config"
        self.config.write_text("Host board-alias\n  HostName board.example\n", encoding="utf-8")
        (self.ssh_home / "id_fixture").write_text("never copy private fixture", encoding="utf-8")
        self.registry = nodes.Registry(self.home / "nodes")
        home = patch.object(Path, "home", return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        environment = patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        self.key_result = subprocess.CompletedProcess([], 0, f"[board.example]:2222 ssh-ed25519 {KEY}\n", "")
        self.probe_result = subprocess.CompletedProcess([], 0, "", "")
        ssh_process = patch.object(nodes.subprocess, "run", side_effect=self.fake_command)
        self.process = ssh_process.start()
        self.addCleanup(ssh_process.stop)
        self.commands = []

    def fake_command(self, command, **kwargs):
        self.commands.append(command)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        for flag, value in nodes.quota.NO_WINDOW.items():
            self.assertEqual(kwargs[flag], value)
        if command[:2] == ["ssh", "-G"]:
            self.assertEqual(command[-1], "board-alias")
            self.assertEqual(Path(command[command.index("-F") + 1]).read_bytes(), self.config.read_bytes())
            return subprocess.CompletedProcess([], 0, "hostname board.example\nuser reviewer\nport 2222\n"
                                               "identityfile ~/.ssh/id_fixture\n"
                                               "userknownhostsfile ~/.ssh/known_hosts\n"
                                               "globalknownhostsfile none\n", "")
        if command[:2] == ["ssh-keygen", "-F"]:
            self.assertEqual(command[2:], ["[board.example]:2222", "-f", str(self.known_hosts)])
            return self.key_result
        self.assertEqual(command[:4], ["ssh", "-F", "none", "-T"])
        self.assertEqual(command[-3:], ["--", "board.example", "exit"])
        for option in ("BatchMode=yes", "StrictHostKeyChecking=yes", "UpdateHostKeys=no", "ConnectTimeout=5"):
            self.assertIn(option, command)
        pinned = next(option.split('"')[1] for option in command if option.startswith("UserKnownHostsFile="))
        self.assertEqual(Path(pinned).read_text(encoding="utf-8"), f"[board.example]:2222 ssh-ed25519 {KEY}\n")
        if isinstance(self.probe_result, BaseException):
            raise self.probe_result
        return self.probe_result

    def test_import_probes_and_keeps_ssh_files_byte_identical(self):
        before = {path.name: path.read_bytes() for path in self.ssh_home.iterdir()}
        result = nodes.import_ssh(self.registry, "board-alias", node(), "lan")
        path = result["node"]["paths"][0]
        self.assertEqual(result["version"], 1)
        self.assertEqual(path["fingerprint"], FINGERPRINT)
        self.assertEqual(path["alias"], "board-alias")
        self.assertEqual(path["identity_files"], ["~/.ssh/id_fixture"])
        self.assertTrue(path["verified"])
        self.assertEqual(len(self.commands), 3)
        self.assertEqual({path.name: path.read_bytes() for path in self.ssh_home.iterdir()}, before)
        self.assertNotIn(KEY, self.registry.log.read_text(encoding="utf-8"))

    def test_missing_known_host_is_rejected_even_if_unverified_is_allowed(self):
        self.key_result = subprocess.CompletedProcess([], 1, "", "")
        with self.assertRaisesRegex(ValueError, "ssh-keygen -F.*主機金鑰不明"):
            nodes.import_ssh(self.registry, "board-alias", node(), "lan", allow_unverified=True)
        self.assertEqual(len(self.commands), 2)
        self.assertEqual(self.registry.snapshot()["version"], 0)

    def test_dynamic_config_is_rejected_before_openssh(self):
        self.config.write_text("Match exec \"echo forbidden\"\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "ssh -G.*Match"):
            nodes.import_ssh(self.registry, "board-alias", node(), "lan")
        self.assertFalse(self.commands)

    def test_unverified_requires_opt_in_and_keeps_security_failures_blocked(self):
        self.probe_result = subprocess.CompletedProcess([], 255, "", "Permission denied (publickey).")
        with self.assertRaisesRegex(ValueError, "ssh exit.*認證失敗.*--allow-unverified"):
            nodes.import_ssh(self.registry, "board-alias", node(), "lan")
        self.assertEqual(self.registry.snapshot()["version"], 0)
        result = nodes.import_ssh(self.registry, "board-alias", node(), "lan", allow_unverified=True)
        self.assertFalse(result["node"]["paths"][0]["verified"])
        self.probe_result = subprocess.CompletedProcess([], 255, "", "REMOTE HOST IDENTIFICATION HAS CHANGED!")
        with self.assertRaisesRegex(ValueError, "安全警告"):
            nodes.import_ssh(self.registry, "board-alias", node("other"), "lan", allow_unverified=True)
        self.assertEqual(self.registry.snapshot()["version"], 1)

    def test_diagnostic_matrix_and_step(self):
        cases = [
            ("No ED25519 host key is known", "unknown_host_key", "比對指紋"),
            ("WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!", "changed_host_key", "【安全警告】"),
            ("WARNING: REVOKED HOST KEY DETECTED!", "changed_host_key", "【安全警告】"),
            ("Permission denied (publickey).", "authentication_failed", "administrators_authorized_keys"),
            ("ssh: connect to host board port 2222: Connection refused", "connection_refused", "董事長"),
            ("ssh: connect to host board port 2222: Connection timed out", "timeout", "VPN"),
            ("ssh: Could not resolve hostname board: Name or service not known", "name_resolution_failed", "主機名稱"),
            ("first\nsecond\nthird\nfourth\nfifth", "other", "其他錯誤"),
        ]
        for output, code, hint in cases:
            with self.subTest(code=code):
                self.probe_result = subprocess.CompletedProcess([], 255, "", output)
                result = nodes.probe(ssh(known_hosts_files=[str(self.known_hosts)]))
                self.assertEqual(result["step"], "ssh exit")
                self.assertEqual(result["returncode"], 255)
                self.assertEqual(result["code"], code)
                self.assertIn(hint, result["message"])
                if code == "other":
                    self.assertEqual(result["output"], ["second", "third", "fourth", "fifth"])

    def test_probe_retries_same_route_and_honors_limit(self):
        self.probe_result = subprocess.TimeoutExpired("ssh", 10)
        path = ssh(known_hosts_files=[str(self.known_hosts)])
        args = argparse.Namespace(path="lan", attempts=3)
        config = nodes._node(node(paths=[path, ssh("other", host="other.example")]))
        self.assertEqual(nodes._test_node(config, args)["code"], "timeout")
        self.assertEqual(len(self.commands), 4)
        self.assertEqual(self.commands[1:], [self.commands[1]] * 3)
        with self.assertRaises(ValueError):
            nodes.probe(path, attempts=4)
        with self.assertRaisesRegex(ValueError, "--path"):
            nodes._test_node(config, argparse.Namespace(path=None, attempts=1))

    def test_local_pin_mismatch_stops_before_connecting(self):
        alternate = base64.b64encode(b"different public key").decode()
        self.key_result = subprocess.CompletedProcess([], 0,
                                                      f"[board.example]:2222 ssh-ed25519 {alternate}\n", "")
        result = nodes.probe(ssh(known_hosts_files=[str(self.known_hosts)]))
        self.assertEqual(result["code"], "changed_host_key")
        self.assertEqual(result["step"], "ssh-keygen -F")
        self.assertEqual(len(self.commands), 1)
