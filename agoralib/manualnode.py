"""One-time local authorization and network diagnostics for Windows LAN nodes."""

import ctypes
import hashlib
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from agoralib import detach, executables, quota
from agoralib.atomicfile import atomic_write_text
from agoralib.node import Node, NodeBusy, TaskRejected, _json, _key, _now, _read


def _powershell(script):
    executable = executables.resolve_windows_system_executable("WindowsPowerShell/v1.0/powershell.exe")
    if executable is None:
        raise ValueError("需要 Windows PowerShell 執行公司端查核")
    try:
        result = subprocess.run(
            [str(executable), "-NoProfile", "-NonInteractive", "-Command",
             "$ErrorActionPreference = 'Stop'; " + script],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
            timeout=30, **quota.NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("公司端查核逾時") from None
    if result.returncode:
        raise ValueError("無法完成公司端查核，請由公司端人員核對系統狀態")
    return json.loads(result.stdout)


def require_console():
    message = "一次性受理須由公司端人員在本機互動主控台操作，SSH 或網路登入不可開啟"
    if (sys.platform != "win32" or not sys.stdin.isatty() or not sys.stdout.isatty()
            or any(name in os.environ for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"))):
        raise TaskRejected(message)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    session = ctypes.c_ulong()
    if (not kernel.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
            or session.value != kernel.WTSGetActiveConsoleSessionId()):
        raise TaskRejected(message)
    interactive = _powershell(r"""
$groups = [Security.Principal.WindowsIdentity]::GetCurrent().Groups.Value
ConvertTo-Json -InputObject ([bool](($groups -contains 'S-1-5-4') -and ($groups -notcontains 'S-1-5-2')))
""")
    if interactive is not True:
        raise TaskRejected(message)


def _grant_path(node, task_id):
    return node.home / "manual" / f"{_key(task_id)}.json"


def _digest(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def open_once(node, project, task_id, ttl):
    require_console()
    if node._config().get("mode") != "manual":
        raise TaskRejected("公司節點須設定 mode: manual")
    if not node.project_config_path(project).is_file():
        raise TaskRejected("請先在公司節點登錄專案")
    if not 1 <= ttl <= 3600:
        raise TaskRejected("受理期限須介於 1 到 3600 秒")
    path = _grant_path(node, task_id)
    with node._queue_lock():
        if node.get_task(task_id) is not None:
            raise TaskRejected("任務已經受理，請查詢原紀錄")
        previous = _read(path)
        if previous and _now() < datetime.fromisoformat(previous["expires_at"]):
            raise TaskRejected("此任務仍有有效受理，請等候受理到期")
        token = secrets.token_urlsafe(32)
        grant = {"project": project, "expires_at": (_now() + timedelta(seconds=ttl)).isoformat(),
                 "digest": _digest(token)}
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, _json(grant) + "\n", fsync=True)
    return {"project": project, "task_id": task_id, "expires_at": grant["expires_at"], "token": token}


def authorize(node, task, token):
    grant = _read(_grant_path(node, task["id"]))
    if grant is None:
        raise TaskRejected("公司端尚未開啟此任務的一次性受理")
    if _now() >= datetime.fromisoformat(grant["expires_at"]):
        raise TaskRejected("一次性權杖已過期")
    if (grant["project"] != task["project"] or not isinstance(token, str)
            or not token.isascii() or len(token) != 43
            or not secrets.compare_digest(grant["digest"], _digest(token))):
        raise TaskRejected("一次性權杖與指定專案或任務不符")
    return grant["digest"]


def launch_once(node, task_id):
    require_console()
    grant = _read(_grant_path(node, task_id))
    if grant is None:
        raise TaskRejected("公司端尚未開啟此任務的一次性受理")
    log = node.logs / f"{_key(task_id)}-serve.log"
    node.logs.mkdir(parents=True, exist_ok=True)
    return detach.launch(
        [sys.executable, "-m", "agoralib.manualnode", task_id, grant["digest"], grant["expires_at"]],
        Path.cwd(), log, log, append=True, env={"AGORA_NODE_HOME": str(node.home)},
    )


def serve_once(node, task_id, digest, expires_at, *, executor=None):
    deadline = datetime.fromisoformat(expires_at)
    while True:
        with node._queue_lock():
            record = node.get_task(task_id)
            if record and record.get("manual_grant") == digest:
                break
            if _now() >= deadline:
                return
        time.sleep(0.25)
    while True:
        try:
            node.serve(once=True, task_id=task_id, executor=executor)
            return
        except NodeBusy:
            # Another one-shot worker may be finishing a different task.
            if node.get_task(task_id)["status"] != "queued":
                return
            time.sleep(0.25)


def audit_windows(ssh_port=22):
    if sys.platform != "win32" or not 1 <= ssh_port <= 65535:
        raise ValueError("公司端網路查核需要 Windows 與有效的 SSH TCP 埠")
    result = _powershell(r"""
$ProgressPreference = 'SilentlyContinue'
$listeners = @(Get-NetTCPConnection -State Listen | Where-Object LocalPort -eq """ + str(ssh_port) + r""")
$sharing = New-Object -ComObject HNetCfg.HNetShare
$shared = @($sharing.EnumEveryConnection | Where-Object {
    $sharing.INetSharingConfigurationForINetConnection($_).SharingEnabled
})
[ordered]@{
    listeners = @($listeners | ForEach-Object { $_.LocalAddress })
    ipv4_forwarding = @(Get-NetIPInterface -AddressFamily IPv4 |
        Where-Object Forwarding -eq Enabled).Count
    ipv6_forwarding = @(Get-NetIPInterface -AddressFamily IPv6 |
        Where-Object Forwarding -eq Enabled).Count
    bridge_bindings = @(Get-NetAdapterBinding -AllBindings -IncludeHidden |
        Where-Object { $_.Enabled -and $_.ComponentID -eq 'ms_bridge' }).Count
    ics_connections = $shared.Count
} | ConvertTo-Json -Compress
""")
    summary = []
    for address in map(ipaddress.ip_address, result["listeners"]):
        scope = ("wildcard" if address.is_unspecified else "loopback" if address.is_loopback
                 else "link-local" if address.is_link_local else "specific")
        summary.append({"family": address.version, "scope": scope})
    return dict(result, listeners=summary)


def probe_endpoints(endpoints):
    parsed = []
    for endpoint in endpoints:
        host, separator, port = endpoint.rpartition(":")
        try:
            address = ipaddress.ip_address(host[1:-1] if host.startswith("[") and host.endswith("]") else host)
            if address.version == 6 and not (host.startswith("[") and host.endswith("]")):
                raise ValueError
            if not separator or not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
                raise ValueError
        except ValueError:
            raise ValueError("端點須使用 IPv4:port 或 [IPv6]:port 的數字位址") from None
        parsed.append((address, int(port)))
    results = []
    for index, (address, port) in enumerate(parsed, 1):
        family = socket.AF_INET if address.version == 4 else socket.AF_INET6
        try:
            with socket.socket(family, socket.SOCK_STREAM) as connection:
                connection.settimeout(2)
                connection.connect((str(address), port))
            status = "reachable"
        except TimeoutError:
            status = "timeout"
        except OSError:
            status = "inconclusive"
        results.append({"endpoint": index, "family": address.version, "status": status})
    return {"endpoints": results, "code": "unsafe_or_inconclusive"
            if any(item["status"] != "timeout" for item in results) else "ok"}


if __name__ == "__main__":
    detach.accept()
    serve_once(Node(), *sys.argv[1:])
