"""Dispatch-side snapshot publishing, SSH submission, status polling, and result fetch."""

from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agoralib import executables, nodes, quota
from agoralib.atomicfile import atomic_write_text


EXCLUDED = (".venv", "venv", ".agora")
TERMINAL_STATES = {"passed", "failed", "interrupted", "rejected", "timeout", "environment_insufficient"}
GIT_REPO_ENV = {
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX",
}
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"(?i)\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
)


class DispatchError(RuntimeError):
    """Raised when routing, snapshot publishing, SSH transport, or verification fails."""


class SSHTimeout(DispatchError):
    """A timeout on the selected SSH connection."""


class DispatchTimeout(DispatchError):
    """Raised when waiting for a node task times out, preserving recovery info."""

    def __init__(self, message, *, recovery=None):
        super().__init__(message)
        self.recovery = recovery


@dataclass(frozen=True)
class Snapshot:
    bundle_path: Path
    commit_sha: str
    tree_sha: str


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _git(args, cwd, env=None, *, input_data=None, hooks_path=None):
    git_exe = executables.git(cwd)
    argv = [git_exe]
    if hooks_path is not None:
        argv.extend(("-c", f"core.hooksPath={hooks_path}"))
    result = subprocess.run(
        [*argv, *args],
        cwd=cwd,
        env=env,
        input=input_data,
        stdin=subprocess.DEVNULL if input_data is None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **quota.NO_WINDOW,
    )
    if result.returncode:
        reason = result.stderr.decode("utf-8", errors="replace").strip()
        raise DispatchError(f"git {args[0]} 執行失敗（結束碼 {result.returncode}）：{reason}")
    return result.stdout.rstrip(b"\r\n")


def create_snapshot(workspace, scratch, task_id, *, timestamp=None):
    """Create a Git bundle of the working tree (tracked + untracked non-ignored, excluding .venv/venv/.agora)."""
    workspace = Path(workspace).resolve()
    scratch = Path(scratch).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    source_env = {key: value for key, value in os.environ.items() if key not in GIT_REPO_ENV}
    if _git(["rev-parse", "--show-prefix"], workspace, source_env):
        raise DispatchError("快照必須在 Git worktree 根目錄建立")
    source_objects = os.fsdecode(_git(
        ["rev-parse", "--path-format=absolute", "--git-path", "objects"],
        workspace, source_env,
    ))
    object_format = _git(["rev-parse", "--show-object-format"], workspace, source_env).decode("ascii")
    bare = scratch / "snapshot.git"
    _git(
        ["init", "--bare", "--quiet", "--template=", f"--object-format={object_format}", str(bare)],
        scratch, source_env,
    )
    object_dir = str(bare / "objects")
    env = dict(
        source_env,
        GIT_INDEX_FILE=str(scratch / "index"),
        GIT_OBJECT_DIRECTORY=object_dir,
        GIT_ALTERNATE_OBJECT_DIRECTORIES=source_objects,
        GIT_AUTHOR_NAME="Agora Node Dispatch",
        GIT_AUTHOR_EMAIL="agora-dispatch@example.invalid",
        GIT_COMMITTER_NAME="Agora Node Dispatch",
        GIT_COMMITTER_EMAIL="agora-dispatch@example.invalid",
    )
    if timestamp is not None:
        env.update(GIT_AUTHOR_DATE=timestamp, GIT_COMMITTER_DATE=timestamp)

    def snapshot_git(args, cwd=workspace, **kwargs):
        return _git(args, cwd, env, hooks_path=scratch / "disabled-hooks", **kwargs)

    excluded = [f"**/{name}{suffix}" for name in EXCLUDED for suffix in ("", "/**")]
    included = [".", *(f":(exclude,glob,icase){path}" for path in excluded)]
    staged_additions = _git(
        ["diff", "--cached", "--no-renames", "--diff-filter=A", "--name-only", "-z",
         "HEAD", "--", *included],
        workspace, source_env,
    )
    snapshot_git(["read-tree", "HEAD"])
    snapshot_git([
        "rm", "--quiet", "--cached", "-r", "-f", "--ignore-unmatch", "--",
        *(f":(glob,icase){path}" for path in excluded),
    ])
    snapshot_git(["add", "--all", "--", *included])
    added_paths = []
    for path in staged_additions.split(b"\0"):
        if path:
            working_path = workspace / os.fsdecode(path)
            if working_path.is_file() or working_path.is_symlink():
                added_paths.append(path + b"\0")
    if added_paths:
        snapshot_git(
            ["--literal-pathspecs", "add", "--force", "--pathspec-from-file=-", "--pathspec-file-nul"],
            input_data=b"".join(added_paths),
        )
    tree_sha = snapshot_git(["write-tree"]).decode("ascii")
    commit_sha = snapshot_git(
        ["commit-tree", tree_sha, "--no-gpg-sign", "-m", f"Agora node dispatch {task_id}"]
    ).decode("ascii")
    ref = "refs/agora-node-dispatch/snapshot"
    bundle = scratch / "snapshot.bundle"
    try:
        snapshot_git(["update-ref", ref, commit_sha], bare)
        snapshot_git(["bundle", "create", str(bundle), ref], bare)
    finally:
        snapshot_git(["update-ref", "-d", ref], bare)
    return Snapshot(bundle_path=bundle, commit_sha=commit_sha, tree_sha=tree_sha)


def select_ssh_path(registry, project, node_id, *, path_id=None):
    """Select an approved SSH path using D2a routing; never reroute."""
    state = registry.snapshot()
    node = state["nodes"].get(node_id)
    if node is None:
        raise DispatchError(f"找不到節點：{node_id}")
    decision = nodes.route(project, node, state["projects"].get(project))
    if decision["status"] != "allowed":
        details = "; ".join(
            f"{item['path'] or '<node>'}: {', '.join(item['reasons'])}"
            for item in decision["reasons"]
        )
        raise DispatchError(f"路由拒絕派工至節點 {node_id}（不自動改派）：{details}")
    ssh_candidates = [item for item in decision["candidates"] if item["type"] == "ssh"]
    if node["mode"] == "manual":
        ssh_candidates = [item for item in ssh_candidates if item["network"] == "lan"]
        if not ssh_candidates:
            raise DispatchError(f"手動節點 {node_id} 需要合規的 LAN SSH 路徑")
    if not ssh_candidates:
        raise DispatchError(f"節點 {node_id} 沒有可用的 ssh 路徑（D2b 只支援 ssh 類型，不自動改派）")
    if path_id is not None:
        selected = next((item for item in ssh_candidates if item["id"] == path_id), None)
        if selected is None:
            raise DispatchError(f"路徑 {path_id} 不在節點 {node_id} 的合規 ssh 候選清單中")
    else:
        selected = ssh_candidates[0]
    return state["version"], node, selected


def run_ssh_json(path, remote_argv, *, stdin_data=None, timeout=30):
    """Execute a remote node CLI command over strict SSH and parse its JSON stdout."""
    key, failure = nodes.lookup_host_key(path)
    if failure:
        raise DispatchError(f"SSH 連線前檢查失敗（不自動改派）：{nodes._failure_text(failure)}")
    with tempfile.TemporaryDirectory() as directory:
        pinned = Path(directory) / "known_hosts"
        pinned.write_text(f"{nodes._host_key_name(path)} {key[0]} {key[1]}\n", encoding="utf-8")
        command = nodes.ssh_command(path, pinned, remote_argv)
        try:
            response = subprocess.run(
                command,
                input=stdin_data,
                stdin=subprocess.DEVNULL if stdin_data is None else None,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                **quota.NO_WINDOW,
            )
        except subprocess.TimeoutExpired as exc:
            diag = nodes.classify_probe(255, "timed out")
            raise SSHTimeout(f"SSH 連線逾時（不自動改派）：{nodes._failure_text(diag)}") from exc
        except OSError as exc:
            raise DispatchError(f"SSH 執行失敗（不自動改派）：{exc}") from exc
    if response.returncode == 255:
        diag = nodes.classify_probe(response.returncode, response.stderr or response.stdout)
        error = SSHTimeout if diag["code"] == "timeout" else DispatchError
        raise error(f"SSH 連線失敗（不自動改派）：{nodes._failure_text(diag)}")
    if response.returncode:
        detail = (response.stderr or response.stdout).strip()
        raise DispatchError(f"節點端指令失敗（結束碼 {response.returncode}）：{detail}")
    try:
        return json.loads(response.stdout)
    except ValueError as exc:
        raise DispatchError(f"節點端回傳無效 JSON：{exc}") from exc


def _request(node, path, argv, *, timeout, stdin_data=None):
    request = dict(timeout=timeout, stdin_data=stdin_data)
    if node["mode"] == "manual":
        try:
            return run_ssh_json(path, argv, **request)
        except SSHTimeout:
            pass
        try:
            return run_ssh_json(path, argv, **request)
        except SSHTimeout:
            raise DispatchError("同一 LAN SSH 路徑重試後仍逾時，可能受公司 VPN 阻擋本地網路") from None
    return run_ssh_json(path, argv, **request)


def _submit(node, path, remote_agora, task, bundle, token, timeout):
    argv = [remote_agora, "node", "accept", "--stdin"]
    payload = {"task": task, "bundle_b64": bundle}
    if node["mode"] == "manual":
        argv.append("--manual")
        if token is not None:
            payload["token"] = token
    return _request(node, path, argv, stdin_data=json.dumps(payload, ensure_ascii=False), timeout=timeout)


def _assert_no_secrets(record):
    serialized = json.dumps(record, ensure_ascii=False)
    for pattern in _SECRET_PATTERNS:
        if pattern.search(serialized):
            raise ValueError("派工紀錄不可包含金鑰內容或權杖")


class DispatchStore:
    """Persist dispatch records outside the project repository without secrets."""

    def __init__(self, home=None):
        override = home or os.getenv("AGORA_NODE_DISPATCHES_HOME")
        self.home = Path(override).expanduser() if override else Path.home() / ".agora" / "node-dispatches"

    def _path(self, task_id):
        key = hashlib.sha256(task_id.encode("ascii")).hexdigest()
        return self.home / f"{key}.json"

    def get(self, task_id):
        try:
            return json.loads(self._path(task_id).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def save(self, record):
        _assert_no_secrets(record)
        self.home.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self._path(record["task_id"]), json.dumps(record, ensure_ascii=False, indent=2) + "\n", fsync=True)
        return record


def _make_task_payload(task_id, project, commit_sha, checks, submitted_at, submitter):
    return {
        "id": task_id,
        "project": project,
        "sha": commit_sha,
        "checks": list(checks),
        "submitted_at": submitted_at,
        "submitter": submitter,
        "version": 1,
    }


def _update_from_remote(record, remote_record):
    updated = dict(
        record,
        status=remote_record.get("status", record.get("status")),
        sequence=remote_record.get("sequence", record.get("sequence")),
        exit_code=remote_record.get("exit_code"),
        actual_sha=remote_record.get("actual_sha"),
        updated_at=_now_iso(),
    )
    for key in ("node_trust", "node_project", "error", "recovery"):
        if key in remote_record and remote_record[key] is not None:
            updated[key] = remote_record[key]
    return updated


def submit_dispatch(
    workspace,
    project,
    node_id,
    checks,
    *,
    task_id=None,
    path_id=None,
    submitter=None,
    registry=None,
    store=None,
    remote_agora="agora",
    timeout=60,
    token=None,
):
    """Publish a snapshot and submit a validation task to an SSH node."""
    registry = registry or nodes.Registry()
    store = store or DispatchStore()
    task_id = task_id or f"dispatch-{uuid.uuid4().hex[:12]}"
    submitter = submitter or getpass.getuser()

    existing = store.get(task_id)
    if existing is not None:
        if (existing.get("node_mode") == "manual"
                and (existing["node_id"] != node_id or existing["project"] != project
                     or existing["checks"] != list(checks) or existing["submitter"] != submitter
                     or (path_id is not None and existing["path_id"] != path_id))):
            raise DispatchError("重送須使用原節點、路徑、專案、檢查項目與送件者")
        return resubmit_dispatch(
            task_id,
            workspace,
            registry=registry,
            store=store,
            remote_agora=remote_agora,
            timeout=timeout,
            token=token,
        )

    reg_version, node, selected_path = select_ssh_path(registry, project, node_id, path_id=path_id)
    if node["mode"] == "manual" and token is None:
        raise DispatchError("首次手動派工需要公司端一次性權杖")
    submitted_at = _now_iso()

    with tempfile.TemporaryDirectory(prefix="agora-node-snap-") as scratch:
        snapshot_options = {"timestamp": submitted_at} if node["mode"] == "manual" else {}
        snap = create_snapshot(workspace, Path(scratch), task_id, **snapshot_options)
        bundle_b64 = base64.b64encode(snap.bundle_path.read_bytes()).decode("ascii")

    record = {
        "task_id": task_id,
        "registry_version": reg_version,
        "node_id": node_id,
        "node_mode": node["mode"],
        "path_id": selected_path["id"],
        "project": project,
        "sha": snap.commit_sha,
        "tree_sha": snap.tree_sha,
        "checks": list(checks),
        "submitter": submitter,
        "submitted_at": submitted_at,
        "status": "submitting",
        "sequence": None,
        "exit_code": None,
        "actual_sha": None,
        "node_trust": None,
        "node_project": None,
        "created_at": submitted_at,
        "updated_at": submitted_at,
    }
    store.save(record)

    task_payload = _make_task_payload(task_id, project, snap.commit_sha, checks, submitted_at, submitter)
    remote_record = _submit(node, selected_path, remote_agora, task_payload, bundle_b64, token, timeout)
    updated = _update_from_remote(record, remote_record)
    store.save(updated)
    return updated


def resubmit_dispatch(
    task_id,
    workspace,
    *,
    registry=None,
    store=None,
    remote_agora="agora",
    timeout=60,
    token=None,
):
    """Retry submitting an existing dispatch with identical ID and content (idempotent)."""
    registry = registry or nodes.Registry()
    store = store or DispatchStore()
    record = store.get(task_id)
    if record is None:
        raise DispatchError(f"找不到派工紀錄：{task_id}")
    _reg_version, node, selected_path = select_ssh_path(
        registry, record["project"], record["node_id"], path_id=record["path_id"],
    )
    if node["mode"] != record.get("node_mode", "resident"):
        raise DispatchError("節點模式已變更，不能重送原派工")
    with tempfile.TemporaryDirectory(prefix="agora-node-resnap-") as scratch:
        snapshot_options = {"timestamp": record["submitted_at"]} if node["mode"] == "manual" else {}
        snap = create_snapshot(workspace, Path(scratch), task_id, **snapshot_options)
        if node["mode"] == "manual" and snap.commit_sha != record["sha"]:
            raise DispatchError("工作區內容已變更，請還原至原派工快照再重送")
        bundle_b64 = base64.b64encode(snap.bundle_path.read_bytes()).decode("ascii")

    task_payload = _make_task_payload(
        task_id, record["project"], record["sha"], record["checks"],
        record["submitted_at"], record["submitter"],
    )
    remote_record = _submit(node, selected_path, remote_agora, task_payload, bundle_b64, token, timeout)
    updated = _update_from_remote(record, remote_record)
    store.save(updated)
    return updated


def query_status(
    node_id,
    task_id,
    *,
    project=None,
    path_id=None,
    registry=None,
    store=None,
    remote_agora="agora",
    timeout=30,
):
    """Query the current status of a task on the node without acknowledging result."""
    registry = registry or nodes.Registry()
    store = store or DispatchStore()
    record = store.get(task_id)
    if record is not None:
        project = project or record["project"]
        path_id = path_id or record["path_id"]
    if not project:
        raise DispatchError(f"查詢狀態需要專案名稱或既有的派工紀錄（{task_id}）")
    _reg_version, node, selected_path = select_ssh_path(registry, project, node_id, path_id=path_id)
    remote_record = _request(node, selected_path, [remote_agora, "node", "status", task_id], timeout=timeout)
    if record is not None:
        updated = _update_from_remote(record, remote_record)
        store.save(updated)
        return updated
    return remote_record


def fetch_result(
    node_id,
    task_id,
    *,
    expected_sha=None,
    ack=True,
    project=None,
    path_id=None,
    registry=None,
    store=None,
    remote_agora="agora",
    timeout=30,
):
    """Fetch a completed task's result and unittest output, verifying the SHA matches."""
    registry = registry or nodes.Registry()
    store = store or DispatchStore()
    record = store.get(task_id)
    if record is not None:
        project = project or record["project"]
        path_id = path_id or record["path_id"]
        expected_sha = expected_sha or record["sha"]
    if not project or not expected_sha:
        raise DispatchError(f"取回結果需要專案名稱與預期 SHA（或既有的派工紀錄 {task_id}）")
    _reg_version, node, selected_path = select_ssh_path(registry, project, node_id, path_id=path_id)
    argv = [remote_agora, "node", "fetch", task_id]
    if ack:
        argv.append("--ack")
    payload = _request(node, selected_path, argv, timeout=timeout)
    remote_record = payload["record"]
    log_text = payload.get("log", "")

    task_sha = remote_record.get("task", {}).get("sha", "")
    if task_sha.lower() != expected_sha.lower():
        raise DispatchError(f"取回結果 SHA 不符：預期 {expected_sha}，節點任務紀錄為 {task_sha}")
    if remote_record.get("status") in ("passed", "failed"):
        actual_sha = remote_record.get("actual_sha") or ""
        if actual_sha.lower() != expected_sha.lower():
            raise DispatchError(f"取回結果實際驗證 SHA 不符：預期 {expected_sha}，實際 {actual_sha or '<missing>'}")

    if record is not None:
        updated = _update_from_remote(record, remote_record)
        store.save(updated)
    else:
        updated = remote_record

    return {
        "record": updated,
        "remote_record": remote_record,
        "output": log_text,
        "exit_code": remote_record.get("exit_code"),
        "status": remote_record.get("status"),
    }


def wait_and_fetch(
    node_id,
    task_id,
    *,
    wait_timeout=300,
    poll_interval=2.0,
    expected_sha=None,
    ack=True,
    project=None,
    path_id=None,
    registry=None,
    store=None,
    remote_agora="agora",
):
    """Poll until the remote task reaches a terminal state, then fetch and verify its result."""
    deadline = time.monotonic() + wait_timeout
    while True:
        status_record = query_status(
            node_id, task_id, project=project, path_id=path_id,
            registry=registry, store=store, remote_agora=remote_agora,
        )
        state = status_record.get("status")
        if state in TERMINAL_STATES:
            return fetch_result(
                node_id, task_id, expected_sha=expected_sha, ack=ack,
                project=project, path_id=path_id, registry=registry, store=store,
                remote_agora=remote_agora,
            )
        if time.monotonic() >= deadline:
            recovery = f"agora nodes task-status {node_id} {task_id} / agora nodes fetch {node_id} {task_id}"
            raise DispatchTimeout(
                f"等待節點 {node_id} 任務 {task_id} 逾時（{wait_timeout} 秒，目前狀態：{state}）；"
                f"恢復指令：{recovery}",
                recovery=recovery,
            )
        time.sleep(poll_interval)
