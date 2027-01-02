"""Dispatch-side node registry, routing policy, and direct OpenSSH diagnostics."""

import base64
import binascii
import errno
import getpass
import sys
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from agoralib import quota
from agoralib.atomicfile import atomic_write_text


PLATFORMS = ("windows", "macos", "linux")
MODES = ("resident", "manual")
TYPES = ("ssh", "relay-repo")
NETWORKS = ("lan", "tailscale")
SCHEMA_VERSION = 1
CONNECT_TIMEOUT = 5
MAX_ATTEMPTS = 3
TOKEN = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
HOST = r"(?!-)[A-Za-z0-9_:][A-Za-z0-9_.:%-]*"


def _match(value, pattern, field):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"{field} 格式無效")
    return value


def _choice(value, choices, field):
    if value not in choices:
        raise ValueError(f"{field} 必須是 {' / '.join(choices)}")
    return value


def _fields(value, fields):
    if not isinstance(value, dict) or value.keys() - set(fields.split()):
        raise ValueError(f"只接受以下欄位：{fields}")


def _sequence(value, field):
    if not isinstance(value, list):
        raise ValueError(f"{field} 必須是清單")
    return value


def _projects(values, field):
    return [_match(value, TOKEN, field) for value in _sequence(values, field)]


def _boolean(value, field):
    if type(value) is not bool:
        raise ValueError(f"{field} 必須是布林值")
    return value


def _file_path(value):
    value = _match(value, r'[^\x00-\x1f\x7f"%<>|?*]+', "檔案路徑")
    if not (value.startswith(("~/", "~\\")) or Path(value).is_absolute()):
        raise ValueError("檔案路徑必須是絕對路徑或以 ~/ 開頭")
    return value


def _route_path(value):
    _fields(value, "id type enabled priority network host alias user port identity_files "
                   "fingerprint verified known_hosts_files host_key_alias")
    kind = _choice(value.get("type"), TYPES, "路徑類型")
    path = {
        "id": _match(value.get("id"), TOKEN, "路徑 ID"),
        "type": kind,
        "enabled": _boolean(value.get("enabled", True), "enabled"),
        "priority": value.get("priority", 100),
    }
    if type(path["priority"]) is not int:
        raise ValueError("priority 必須是整數")
    if kind == "relay-repo":
        _fields(value, "id type enabled priority")
        return path
    port = value.get("port", 22)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("port 必須是 1–65535 的整數")
    path.update(
        network=_choice(value.get("network"), NETWORKS, "網路"),
        host=_match(value.get("host"), HOST, "SSH 主機"),
        user=_match(value.get("user"), r"[A-Za-z0-9_][A-Za-z0-9_.@\\-]*", "SSH 使用者"),
        port=port,
        identity_files=[_file_path(x) for x in _sequence(value.get("identity_files", []), "identity_files")],
        fingerprint=_match(value.get("fingerprint"), r"SHA256:[A-Za-z0-9+/]{43}", "主機金鑰指紋"),
        verified=_boolean(value.get("verified", False), "verified"),
    )
    for field in ("alias", "host_key_alias"):
        if field in value:
            path[field] = _match(value[field], HOST, field)
    if "known_hosts_files" in value:
        path["known_hosts_files"] = [
            _file_path(x) for x in _sequence(value["known_hosts_files"], "known_hosts_files")
        ]
    return path


def _node(value):
    _fields(value, "id name platform mode allow deny enabled paths")
    paths = [_route_path(path) for path in _sequence(value.get("paths", []), "paths")]
    if len({path["id"] for path in paths}) != len(paths):
        raise ValueError("路徑 ID 重複")
    return {
        "id": _match(value.get("id"), TOKEN, "節點 ID"),
        "name": _match(value.get("name"), r"[^\x00-\x1f\x7f]{1,120}", "顯示名稱"),
        "platform": _choice(value.get("platform"), PLATFORMS, "平台"),
        "mode": _choice(value.get("mode"), MODES, "模式"),
        "allow": _projects(value.get("allow", []), "allow"),
        "deny": _projects(value.get("deny", []), "deny"),
        "enabled": _boolean(value.get("enabled", True), "enabled"),
        "paths": paths,
    }


def _policy(value):
    _fields(value, "types networks")
    return {
        field: [_choice(item, choices, field) for item in _sequence(value[field], field)]
        for field, choices in (("types", TYPES), ("networks", NETWORKS)) if field in value
    }


def route(project, node, policy=None):
    """Return candidates and exclusion reasons for exactly one node."""
    policy = policy or {}
    denied = []
    if not node["enabled"]:
        denied.append("節點已停用")
    if project in node["deny"]:
        denied.append("專案在節點禁止清單")
    elif node["allow"] and project not in node["allow"]:
        denied.append("專案不在節點允許清單")
    reasons = []
    candidates = []
    for path in node["paths"]:
        excluded = denied.copy()
        if not path["enabled"]:
            excluded.append("路徑已停用")
        if "types" in policy and path["type"] not in policy["types"]:
            excluded.append("專案禁止此路徑類型")
        if path["type"] == "ssh" and "networks" in policy and path["network"] not in policy["networks"]:
            excluded.append("專案禁止此 SSH 網路")
        if excluded:
            reasons.append({"path": path["id"], "reasons": excluded})
        else:
            candidates.append(path)
    if not node["paths"]:
        reasons.append({"path": None, "reasons": denied + ["節點沒有路徑"]})
    candidates.sort(key=lambda path: (path["priority"], path["id"]))
    return {"status": "allowed" if candidates else "denied", "node": node["id"],
            "candidates": candidates, "reasons": reasons}


@contextmanager
def _lock(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a+b") as handle:
        deadline = time.monotonic() + 10
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise ValueError("等待節點登錄檔鎖逾時") from exc
                time.sleep(0.05)
        yield


def _read(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _json(value):
    return json.dumps(value, ensure_ascii=False)


def _write(path, text):
    atomic_write_text(path, text, fsync=True, mode=0o600)


class Registry:
    def __init__(self, home=None):
        self.home = Path(home or os.getenv("AGORA_NODES_HOME") or Path.home() / ".agora" / "nodes")
        self.settings = self.home / "registry.json"
        self.log = self.home / "history.jsonl"
        self.pending = self.home / "pending.json"
        self.lock = self.home / "registry.lock"

    def _state(self):
        state = _read(self.settings, {"schema_version": SCHEMA_VERSION, "version": 0,
                                      "nodes": {}, "projects": {}})
        if not isinstance(state, dict) or state.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("節點登錄檔格式版本不受支援")
        if (type(state.get("version")) is not int or state["version"] < 0
                or not isinstance(state.get("nodes"), dict) or not isinstance(state.get("projects"), dict)):
            raise ValueError("節點登錄檔格式無效")
        for node_id, value in state["nodes"].items():
            if _node(value)["id"] != node_id:
                raise ValueError("節點登錄檔的節點 ID 不一致")
        for project, policy in state["projects"].items():
            _match(project, TOKEN, "專案")
            _policy(policy)
        return state

    def _history_text(self):
        try:
            return self.log.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def _recover(self):
        transaction = _read(self.pending, None)
        if transaction is None:
            return
        state, event = transaction["state"], transaction["event"]
        history = self._history_text()
        last = json.loads(history.splitlines()[-1]) if history else {"version": 0}
        if last["version"] == event["version"] - 1:
            _write(self.log, history + _json(event) + "\n")
        elif last != event:
            raise ValueError("節點登錄的設定與變更紀錄版本不一致")
        _write(self.settings, _json(state) + "\n")
        self.pending.unlink()

    def snapshot(self):
        with _lock(self.lock):
            self._recover()
            return self._state()

    def history(self):
        with _lock(self.lock):
            self._recover()
            return [json.loads(line) for line in self._history_text().splitlines()]

    def change(self, collection, target, operation, edit):
        validator = {"nodes": _node, "projects": _policy}[collection]
        _match(target, TOKEN, "對象 ID")
        with _lock(self.lock):
            self._recover()
            state = self._state()
            items = state[collection]
            before = items.get(target)
            after = edit(before)
            if after is not None:
                after = validator(after)
                if collection == "nodes" and after["id"] != target:
                    raise ValueError("不可修改節點 ID")
            if before == after:
                return state
            if after is None:
                del items[target]
            else:
                items[target] = after
            state["version"] += 1
            event = {
                "version": state["version"], "time": datetime.now(timezone.utc).isoformat(),
                "actor": getpass.getuser(), "operation": operation,
                "target": {"collection": collection, "id": target},
                "before": before, "after": after,
            }
            # A durable pending record lets the next reader finish either replacement once.
            _write(self.pending, _json({"state": state, "event": event}) + "\n")
            self._recover()
            return state

    def add(self, node, operation="add"):
        def insert(before):
            if before is not None:
                raise ValueError("節點 ID 已存在")
            return node

        return self.change("nodes", node["id"], operation, insert)


MESSAGES = {
    "ok": "SSH 探活成功",
    "unknown_host_key": "主機金鑰不明。請先手動連線並向目標電腦維護者比對指紋",
    "changed_host_key": "【安全警告】主機金鑰已變更或遭撤銷，可能有安全問題。請先比對指紋",
    "authentication_failed": "SSH 認證失敗。請在目標電腦檢查公鑰檔與權限；"
                             "Windows 的系統管理員帳號請檢查 administrators_authorized_keys",
    "connection_refused": "目標拒絕連線。請由董事長在目標電腦確認 SSH 服務是否開啟",
    "timeout": "SSH 探活逾時。如果個人電腦連著公司 VPN，可能擋住本地網路",
    "name_resolution_failed": "SSH 名稱解析失敗。請檢查已登錄的主機名稱",
    "other": "SSH 探活發生其他錯誤",
}


def _diagnosis(code, step, returncode=None, output=""):
    result = {"code": code, "step": step, "message": MESSAGES[code], "returncode": returncode}
    if code == "other":
        result["output"] = output.splitlines()[-4:]
    return result


def classify_probe(returncode, output):
    if returncode == 0:
        return _diagnosis("ok", "ssh exit", returncode)
    output_lower = re.sub(r"\bno [\w@.+-]+ host key is known\b", "no host key is known", output.lower())
    patterns = (
        ("changed_host_key", ("remote host identification has changed", "host key has changed",
                              "revoked host key", "host key verification failed: revoked")),
        ("unknown_host_key", ("no host key is known", "host key verification failed")),
        ("authentication_failed", ("permission denied", "authentication failed",
                                   "too many authentication failures", "no supported authentication")),
        ("connection_refused", ("connection refused",)),
        ("timeout", ("timed out", "operation timeout", "connection timeout")),
        ("name_resolution_failed", ("could not resolve hostname", "name or service not known",
                                    "temporary failure in name resolution", "no such host is known")),
    )
    for code, messages in patterns:
        if any(message in output_lower for message in messages):
            return _diagnosis(code, "ssh exit", returncode)
    return _diagnosis("other", "ssh exit", returncode, output)


def _run(command, timeout=10):
    return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          env={**os.environ, "LC_ALL": "C"}, **quota.NO_WINDOW)


def _resolve(alias):
    _match(alias, HOST, "SSH 別名")
    config = Path.home() / ".ssh" / "config"
    try:
        source = config.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        source = ""
    # Resolve a stable, declarative snapshot. Match exec can run commands even under ssh -G.
    for line in source.splitlines():
        content = line.lstrip()
        if not content or content.startswith("#"):
            continue
        keyword = re.match(r"([A-Za-z][A-Za-z0-9]*)(?=[\s=]|$)", content)
        if not keyword or keyword[1].lower() in ("match", "include"):
            raise ValueError("ssh -G：匯入僅支援沒有 Match 或 Include 的宣告式使用者 SSH 設定")
    with tempfile.TemporaryDirectory() as directory:
        snapshot = Path(directory) / "ssh_config"
        _write(snapshot, source)
        try:
            result = _run(["ssh", "-G", "-F", str(snapshot), "-o", "CanonicalizeHostname=no", "--", alias])
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError(f"ssh -G：無法執行或已逾時（{type(exc).__name__}）") from exc
    if result.returncode:
        raise ValueError(f"ssh -G：解析 SSH 別名失敗（結束碼 {result.returncode}）")
    options = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        options.setdefault(key.lower(), []).append(value.strip())
    return options


def _default_known_hosts():
    system = Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "ssh" if os.name == "nt" else Path("/etc/ssh")
    return ["~/.ssh/known_hosts", "~/.ssh/known_hosts2",
            str(system / "ssh_known_hosts"), str(system / "ssh_known_hosts2")]


def _known_hosts_options(options):
    defaults = _default_known_hosts()
    files = []
    for option, fallback in (("userknownhostsfile", defaults[:2]), ("globalknownhostsfile", defaults[2:])):
        if option not in options:
            files.extend(fallback)
            continue
        for value in options[option]:
            # OpenSSH's effective file list is space-separated.
            fields = re.findall(r'"[^"]*"|\S+', value)
            for field in fields:
                filename = field.strip('"')
                if filename.lower() == "none":
                    continue
                if os.name == "nt" and filename.startswith("__PROGRAMDATA__/"):
                    filename = str(Path(defaults[2]).parent.parent / filename.split("/", 1)[1])
                files.append(_file_path(filename))
    return list(dict.fromkeys(files))


def _host_key_name(path):
    if "host_key_alias" in path:
        return path["host_key_alias"]
    host = path["host"].lower()
    return host if path["port"] == 22 else f"[{host}]:{path['port']}"


def _known_keys(path):
    name = _host_key_name(path)
    keys = {}
    revoked = set()
    for filename in path.get("known_hosts_files", _default_known_hosts()):
        location = Path(filename).expanduser()
        if not location.exists():
            continue
        result = _run(["ssh-keygen", "-F", name, "-f", str(location)])
        if result.returncode not in (0, 1) or (result.returncode == 1 and result.stderr.strip()):
            raise OSError(f"ssh-keygen -F 結束碼 {result.returncode}")
        for line in result.stdout.splitlines():
            fields = line.split()
            if not fields or fields[0].startswith("#"):
                continue
            marker = fields.pop(0) if fields[0].startswith("@") else ""
            if marker not in ("", "@revoked") or len(fields) < 3:
                continue
            _, kind, blob = fields[:3]
            try:
                raw = base64.b64decode(blob, validate=True)
            except binascii.Error:
                continue
            fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
            if marker == "@revoked":
                revoked.add(fingerprint)
            elif re.fullmatch(r"[A-Za-z0-9@._+-]+", kind):
                keys[fingerprint] = (kind, blob)
    return keys, revoked


def _lookup(path):
    try:
        keys, revoked = _known_keys(path)
    except subprocess.TimeoutExpired:
        return {}, _diagnosis("timeout", "ssh-keygen -F")
    except (OSError, RuntimeError) as exc:
        return {}, _diagnosis("other", "ssh-keygen -F", output=str(exc))
    fingerprint = path.get("fingerprint")
    if fingerprint in revoked or (revoked and not (keys.keys() - revoked)):
        return {}, _diagnosis("changed_host_key", "ssh-keygen -F")
    if not keys:
        return {}, _diagnosis("unknown_host_key", "ssh-keygen -F")
    if fingerprint and fingerprint not in keys:
        return {}, _diagnosis("changed_host_key", "ssh-keygen -F")
    return {key: value for key, value in keys.items() if key not in revoked}, None


def ssh_command(path, pinned_known_hosts, remote_argv, *, connect_timeout=CONNECT_TIMEOUT):
    """Build a strict, non-interactive OpenSSH command for a validated ssh path."""
    command = [
        "ssh", "-F", "none", "-T",
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", f"ConnectTimeout={connect_timeout}", "-o", "ConnectionAttempts=1",
        "-o", "UpdateHostKeys=no", "-o", "GlobalKnownHostsFile=none",
        "-o", f'UserKnownHostsFile="{Path(pinned_known_hosts).as_posix()}"',
        "-o", "ClearAllForwardings=yes", "-o", "AddKeysToAgent=no",
        "-l", path["user"], "-p", str(path["port"]),
    ]
    if "host_key_alias" in path:
        command += ["-o", f"HostKeyAlias={path['host_key_alias']}"]
    for identity in path["identity_files"]:
        command += ["-i", str(Path(identity).expanduser())]
    command += ["--", path["host"], *remote_argv]
    return command


def lookup_host_key(path):
    """Return (key_tuple, None) or (None, diagnosis_dict) for an ssh path."""
    path = _route_path(path)
    keys, failure = _lookup(path)
    if failure:
        return None, failure
    return keys[path["fingerprint"]], None


def _probe(path, key, attempts):
    with tempfile.TemporaryDirectory() as directory:
        pinned = Path(directory) / "known_hosts"
        _write(pinned, f"{_host_key_name(path)} {key[0]} {key[1]}\n")
        command = ssh_command(path, pinned, ["exit"])
        for _ in range(attempts):
            try:
                response = _run(command, timeout=CONNECT_TIMEOUT + 5)
                result = classify_probe(response.returncode, response.stderr or response.stdout)
            except subprocess.TimeoutExpired:
                result = _diagnosis("timeout", "ssh exit")
            except OSError as exc:
                return _diagnosis("other", "ssh exit", output=str(exc))
            if result["code"] not in ("timeout", "connection_refused"):
                break
    return result


def probe(path, attempts=1):
    if type(attempts) is not int or not 1 <= attempts <= MAX_ATTEMPTS:
        raise ValueError(f"探活次數必須介於 1 和 {MAX_ATTEMPTS}")
    path = _route_path(path)
    if path["type"] != "ssh" or not path["enabled"]:
        raise ValueError("探活需要已啟用的 SSH 路徑")
    keys, failure = _lookup(path)
    return failure or _probe(path, keys[path["fingerprint"]], attempts)


def _failure_text(result):
    fields = [result["step"], result["message"]]
    if result["returncode"] is not None:
        fields.append(f"結束碼 {result['returncode']}")
    fields.extend(result.get("output", []))
    return "：".join(fields)


def import_ssh(registry, alias, node, network, *, allow_unverified=False):
    node = _node(node)
    _choice(network, NETWORKS, "網路")
    options = _resolve(alias)
    for option in ("proxycommand", "proxyjump", "knownhostscommand", "revokedhostkeys",
                   "certificatefile", "pkcs11provider"):
        if any(value.lower() != "none" for value in options.get(option, [])):
            raise ValueError(f"ssh -G：直接 SSH 匯入不支援 {option}")
    try:
        path = {
            "id": "ssh", "type": "ssh", "network": network, "alias": alias,
            "host": _match(options["hostname"][0], HOST, "SSH 主機"),
            "user": options["user"][0], "port": int(options["port"][0]),
            "identity_files": [value for value in options.get("identityfile", []) if value != "none"],
            "known_hosts_files": _known_hosts_options(options),
        }
    except (KeyError, ValueError) as exc:
        raise ValueError(f"ssh -G：有效設定不完整或無效（{exc}）") from exc
    if options.get("hostkeyalias", ["none"])[0] != "none":
        path["host_key_alias"] = _match(options["hostkeyalias"][0], HOST, "host_key_alias")
    if not 1 <= path["port"] <= 65535:
        raise ValueError("ssh -G：port 必須介於 1 和 65535")
    keys, failure = _lookup(path)
    if failure:
        raise ValueError(_failure_text(failure))
    fingerprint = next(iter(keys))
    path = _route_path(dict(path, fingerprint=fingerprint))
    result = _probe(path, keys[fingerprint], 1)
    if result["code"] != "ok":
        text = _failure_text(result)
        if result["code"] in ("unknown_host_key", "changed_host_key"):
            raise ValueError(text)
        if not allow_unverified:
            raise ValueError(text + "。可使用 --allow-unverified 登錄為未驗證")
    path["verified"] = result["code"] == "ok"
    state = registry.add(dict(node, paths=[path]), "import-ssh")
    return {"version": state["version"], "node": state["nodes"][node["id"]], "diagnosis": result}


def _node_arguments(parser, required=False):
    parser.add_argument("--name", required=required)
    parser.add_argument("--platform", choices=PLATFORMS, required=required)
    parser.add_argument("--mode", choices=MODES, required=required)
    parser.add_argument("--allow", nargs="*", metavar="PROJECT")
    parser.add_argument("--deny", nargs="*", metavar="PROJECT")


def register_cli(subparsers):
    parser = subparsers.add_parser("nodes", help="派工端節點登錄、路由和 SSH 診斷")
    commands = parser.add_subparsers(dest="nodes_action", required=True)
    commands.add_parser("list", help="列出已登錄的節點")
    commands.add_parser("show", help="顯示節點設定").add_argument("id")
    commands.add_parser("history", help="顯示版本化變更紀錄")
    add = commands.add_parser("add", help="新增節點")
    add.add_argument("id")
    _node_arguments(add, required=True)
    add.add_argument("--path-json", type=json.loads, action="append", metavar="JSON")
    edit = commands.add_parser("set", help="修改節點或路徑")
    edit.add_argument("id")
    _node_arguments(edit)
    edit.add_argument("--enabled", choices=("yes", "no"))
    path_action = edit.add_mutually_exclusive_group()
    path_action.add_argument("--path-json", type=json.loads, metavar="JSON")
    path_action.add_argument("--remove-path", metavar="PATH")
    path_action.add_argument("--path-enabled", nargs=2, metavar=("PATH", "YES_OR_NO"))
    commands.add_parser("remove", help="移除節點").add_argument("id")
    importer = commands.add_parser("import-ssh", help="匯入既有 OpenSSH 別名")
    importer.add_argument("alias")
    importer.add_argument("--id", required=True)
    _node_arguments(importer, required=True)
    importer.add_argument("--network", choices=NETWORKS, required=True)
    importer.add_argument("--allow-unverified", action="store_true")
    test = commands.add_parser("test", help="探活指定的 SSH 路徑")
    test.add_argument("id")
    test.add_argument("--path")
    test.add_argument("--attempts", type=int, choices=range(1, MAX_ATTEMPTS + 1), default=1)
    planner = commands.add_parser("route", help="判斷指定節點的合規路徑")
    planner.add_argument("project")
    planner.add_argument("--node", dest="id", required=True)
    policy = commands.add_parser("policy", help="設定或清除專案的路由限制")
    policy.add_argument("project")
    policy.add_argument("--types", nargs="*", choices=TYPES)
    policy.add_argument("--networks", nargs="*", choices=NETWORKS)
    policy.add_argument("--clear", action="store_true")
    disp = commands.add_parser("dispatch", help="發布快照並派工至 SSH 節點")
    disp.add_argument("id")
    disp.add_argument("--project", required=True)
    disp.add_argument("--checks", nargs="+", required=True)
    disp.add_argument("--task-id")
    disp.add_argument("--token-stdin", action="store_true", help="輸入公司端一次性權杖，互動輸入時不回顯")
    disp.add_argument("--path")
    disp.add_argument("--workspace")
    disp.add_argument("--wait", action="store_true")
    disp.add_argument("--wait-timeout", type=int, default=300)
    tstatus = commands.add_parser("task-status", help="查詢派工任務在節點上的狀態")
    tstatus.add_argument("id")
    tstatus.add_argument("task_id")
    tstatus.add_argument("--project")
    tstatus.add_argument("--path")
    tfetch = commands.add_parser("fetch", help="取回派工任務結果與輸出並核對 SHA")
    tfetch.add_argument("id")
    tfetch.add_argument("task_id")
    tfetch.add_argument("--project")
    tfetch.add_argument("--path")
    tfetch.add_argument("--sha")
    tfetch.add_argument("--no-ack", action="store_true")
    audit = commands.add_parser("check-company-lan", help="測試公司網段代表性 TCP 端點")
    audit.add_argument("--endpoint", required=True, action="append", help="IPv4:port 或 [IPv6]:port，可重複指定")


def _required(value, label):
    if value is None:
        raise ValueError(f"找不到{label}")
    return value


def _node_values(args):
    return {field: getattr(args, field) for field in ("name", "platform", "mode", "allow", "deny")
            if getattr(args, field) is not None}


def _edit_node(before, args):
    before = _required(before, "節點")
    updated = dict(before, **_node_values(args))
    if args.enabled is not None:
        updated["enabled"] = args.enabled == "yes"
    paths = {path["id"]: path for path in before["paths"]}
    if args.path_json is not None:
        path = _route_path(args.path_json)
        paths[path["id"]] = path
    if args.remove_path is not None:
        _required(paths.pop(args.remove_path, None), "路徑")
    if args.path_enabled is not None:
        path_id, enabled = args.path_enabled
        path = _required(paths.get(path_id), "路徑")
        paths[path_id] = dict(path, enabled=_choice(enabled, ("yes", "no"), "路徑狀態") == "yes")
    return dict(updated, paths=list(paths.values()))


def _remove(before):
    _required(before, "節點")
    return None


def _test_node(node, args):
    if not node["enabled"]:
        raise ValueError("節點已停用")
    if args.path is not None:
        path = _required(next((path for path in node["paths"] if path["id"] == args.path), None), "路徑")
    else:
        paths = [path for path in node["paths"] if path["enabled"] and path["type"] == "ssh"]
        if len(paths) != 1:
            raise ValueError("須有唯一已啟用的 SSH 路徑，或以 --path 指定一條")
        path = paths[0]
    return {"node": node["id"], "path": path["id"], **probe(path, args.attempts)}


def _dispatch(registry, args):
    action = args.nodes_action
    if action == "check-company-lan":
        from agoralib.manualnode import probe_endpoints

        return probe_endpoints(args.endpoint)
    if action == "history":
        return registry.history()
    if action == "add":
        value = dict(_node_values(args), id=args.id, paths=args.path_json or [])
        return registry.add(value)["version"]
    if action == "set":
        return registry.change("nodes", args.id, action, lambda before: _edit_node(before, args))["version"]
    if action == "remove":
        return registry.change("nodes", args.id, action, _remove)["version"]
    if action == "policy":
        fields = {key: getattr(args, key) for key in ("types", "networks") if getattr(args, key) is not None}
        if args.clear == bool(fields):
            raise ValueError("請指定 --clear，或提供 --types / --networks")
        return registry.change("projects", args.project, action,
                               lambda before: None if args.clear else dict(before or {}, **fields))["version"]
    if action == "import-ssh":
        value = dict(_node_values(args), id=args.id)
        return import_ssh(registry, args.alias, value, args.network, allow_unverified=args.allow_unverified)
    if action in ("dispatch", "task-status", "fetch"):
        from agoralib import dispatchnode

        if action == "dispatch":
            workspace = Path(args.workspace) if args.workspace else Path.cwd()
            token = None
            if args.token_stdin:
                if not args.task_id:
                    raise ValueError("使用一次性權杖時須指定公司端核准的 --task-id")
                token = (getpass.getpass("一次性權杖：") if sys.stdin.isatty()
                         else sys.stdin.readline()).strip()
                if not token:
                    raise ValueError("未收到一次性權杖")
            submitted = dispatchnode.submit_dispatch(
                workspace, args.project, args.id, args.checks,
                task_id=args.task_id, path_id=args.path, registry=registry, token=token,
            )
            if args.wait:
                return dispatchnode.wait_and_fetch(
                    args.id, submitted["task_id"], wait_timeout=args.wait_timeout,
                    project=args.project, path_id=args.path, registry=registry,
                )
            return submitted
        if action == "task-status":
            return dispatchnode.query_status(
                args.id, args.task_id, project=args.project, path_id=args.path, registry=registry,
            )
        return dispatchnode.fetch_result(
            args.id, args.task_id, expected_sha=args.sha, ack=not args.no_ack,
            project=args.project, path_id=args.path, registry=registry,
        )
    state = registry.snapshot()
    if action == "list":
        return {"version": state["version"], "nodes": [state["nodes"][key] for key in sorted(state["nodes"])]}
    node = _required(state["nodes"].get(args.id), "節點")
    if action == "show":
        return {"version": state["version"], "node": node}
    if action == "route":
        project = _match(args.project, TOKEN, "專案")
        return {"version": state["version"], **route(project, node, state["projects"].get(project))}
    return _test_node(node, args)


def run_cli(args):
    try:
        result = _dispatch(Registry(), args)
    except (ValueError, OSError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps({"version": result} if type(result) is int else result, ensure_ascii=False, indent=2))
    if isinstance(result, dict):
        if result.get("status") in ("denied", "rejected", "timeout", "interrupted", "environment_insufficient"):
            raise SystemExit(1)
        if result.get("status") == "failed":
            raise SystemExit(result.get("exit_code") or 1)
        if result.get("code", "ok") != "ok":
            raise SystemExit(1)
