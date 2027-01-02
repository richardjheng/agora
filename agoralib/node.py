"""Local validation queue and worker for an Agora node."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from agoralib import executables, jobs, quota, trust
from agoralib.atomicfile import atomic_write_text


_TASK_FIELDS = {"id", "project", "sha", "checks", "submitted_at", "submitter", "version"}
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_SHA = re.compile(r"[0-9a-fA-F]{40}")
_CLEANUP_STATES = {"passed", "failed", "environment_insufficient"}
_GIT_REPO_ENV = {
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX",
}
DEFAULT_TIMEOUT_SECONDS = 3600


class TaskRejected(ValueError):
    status = "rejected"


class NodeBusy(RuntimeError):
    """Another worker owns the node or a recorded executor is still alive."""


def _now():
    return datetime.now(timezone.utc)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _read(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _key(task_id):
    if not _matches(_NAME, task_id):
        raise TaskRejected("id must be an identifier using letters, digits, dots, hyphens or underscores")
    return hashlib.sha256(task_id.encode("ascii")).hexdigest()


def _normalize(task):
    if not isinstance(task, dict) or task.keys() != _TASK_FIELDS:
        raise TaskRejected("a version 1 task must have these fields: " + ", ".join(sorted(_TASK_FIELDS)))
    if type(task["version"]) is not int or task["version"] != 1:
        raise TaskRejected("version must be 1")
    _key(task["id"])
    if not _matches(_SHA, task["sha"]):
        raise TaskRejected("sha must be a full 40-character hexadecimal commit SHA")
    checks = task["checks"]
    if not isinstance(checks, list) or not checks or not all(_matches(_NAME, name) for name in checks):
        raise TaskRejected("checks must be a nonempty list of check names")
    for field in ("project", "submitter"):
        value = task[field]
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise TaskRejected(f"{field} must be a nonempty name")
    try:
        submitted = datetime.fromisoformat(task["submitted_at"].replace("Z", "+00:00"))
        if submitted.utcoffset() is None:
            raise ValueError
        submitted_at = submitted.astimezone(timezone.utc).isoformat()
    except (AttributeError, ValueError, OverflowError):
        raise TaskRejected("submitted_at must be an ISO 8601 timestamp with a timezone") from None
    normalized = dict(task, sha=task["sha"].lower(), submitted_at=submitted_at, checks=list(checks))
    try:
        content = _json(normalized).encode("utf-8")
    except UnicodeError:
        raise TaskRejected("task text must be valid UTF-8") from None
    return dict(normalized, content_hash=hashlib.sha256(content).hexdigest())


def pid_status(record):
    """Return 'alive', 'dead', or 'unknown' for a recorded task executor.

    When process creation time cannot be read (or was not recorded), return
    'unknown' and never treat the process as alive.
    """
    pid = record.get("pid")
    if not pid or not jobs.pid_alive(pid):
        return "dead"
    created = jobs.pid_started(pid)
    recorded = record.get("pid_started")
    if created is None or recorded is None:
        return "unknown"
    return "alive" if created == recorded else "dead"


def _owner_alive(record):
    return pid_status(record) == "alive"


@contextmanager
def _lock(path, *, wait, owner=None):
    """Use an OS lock so a crashed process cannot leave an exclusive claim behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        if os.name == "nt":
            import msvcrt

            def claim():
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            def claim():
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        while True:
            try:
                claim()
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if not wait:
                    raise NodeBusy("another worker owns the node lock") from None
                time.sleep(0.05)
        if owner is not None:
            handle.write((_json(owner) + "\n").encode("utf-8"))
            handle.truncate()
            handle.flush()
        yield


@dataclass(frozen=True)
class ExecutionResult:
    status: str
    exit_code: int | None = None
    actual_sha: str | None = None
    error: str | None = None
    recovery: str | None = None
    node_trust: dict | None = None
    node_project: dict | None = None

    def __post_init__(self):
        if self.status not in _CLEANUP_STATES | {"interrupted", "rejected", "timeout"}:
            raise ValueError(f"invalid execution status: {self.status}")
        if self.actual_sha is not None and not _matches(_SHA, self.actual_sha):
            raise ValueError("actual_sha must be a full 40-character hexadecimal commit SHA")


Executor = Callable[[dict, Path, Path], ExecutionResult]


class LocalExecutor:
    """Run node-configured argv lists in the workspace supplied by the worker."""

    def __init__(self, checks, *, timeout_seconds=None):
        if not isinstance(checks, dict):
            raise ValueError("node config checks must be an object")
        for name, argv in checks.items():
            if not _matches(_NAME, name) or not isinstance(argv, list) or not argv or not all(
                isinstance(arg, str) and "\0" not in arg for arg in argv
            ) or not argv[0].strip():
                raise ValueError(f"node config check {name!r} must have an executable and argv strings")
        self.checks = checks
        self.timeout_seconds = timeout_seconds

    def __call__(self, task, work_dir, log_path):
        with log_path.open("a", encoding="utf-8") as log:
            missing = [name for name in task["checks"] if name not in self.checks]
            if missing:
                print("Unapproved checks: " + ", ".join(missing), file=log)
                return ExecutionResult("rejected", error="Unapproved checks: " + ", ".join(missing))
            deadline = time.monotonic() + self.timeout_seconds if self.timeout_seconds else None
            for name in task["checks"]:
                print(f"Running check {name}", file=log, flush=True)
                timed_out = False

                def is_interrupted():
                    nonlocal timed_out
                    if deadline is not None and time.monotonic() >= deadline:
                        timed_out = True
                        return True
                    return False

                try:
                    result = jobs.run_verification_command(
                        self.checks[name], cwd=work_dir, stdin=subprocess.DEVNULL,
                        capture_output=True, text=True, encoding="utf-8", errors="replace",
                        shell=False, interrupted=is_interrupted,
                    )
                except OSError as exc:
                    print(f"Could not run {name}: {exc}", file=log)
                    return ExecutionResult("environment_insufficient", error=f"Could not run {name}: {exc}")
                print(result.stdout, end="", file=log)
                print(result.stderr, end="", file=log)
                if timed_out:
                    msg = f"Verification timed out after {self.timeout_seconds}s on check {name}"
                    print(msg, file=log)
                    return ExecutionResult(
                        "timeout",
                        error=f"驗證逾時（上限 {self.timeout_seconds} 秒，項目 {name}）",
                        recovery="檢查節點日誌後可調整逾時設定並以新任務 ID 重新派工",
                    )
                if result.returncode:
                    return ExecutionResult("failed", result.returncode)
        return ExecutionResult("passed", 0)


def _retry_readonly_remove(operation, path, exc_info):
    import stat

    error = exc_info[1]
    if (os.name != "nt" or not isinstance(error, PermissionError)
            or operation not in (os.unlink, os.rmdir)):
        raise error
    entry = os.lstat(path)
    if (entry.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or entry.st_mode & stat.S_IWRITE):
        raise error
    os.chmod(path, stat.S_IWRITE)
    operation(path)


def _node_git(args, cwd):
    git_exe = executables.git(cwd)
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REPO_ENV}
    result = subprocess.run(
        [git_exe, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **quota.NO_WINDOW,
    )
    if result.returncode:
        reason = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {args[0]} exited with {result.returncode}: {reason}")
    return result.stdout.decode("utf-8", errors="replace").strip()


class SnapshotExecutor:
    """Verify snapshot SHA, node-project.json, and agora trust before running checks."""

    def __init__(self, node_store, checks, *, timeout_seconds=None, trust_store_path=None):
        self.node_store = node_store
        self.local = LocalExecutor(checks, timeout_seconds=timeout_seconds)
        self.trust_store_path = trust_store_path

    def __call__(self, task, work_dir, log_path):
        bundle = self.node_store.bundle_path(task["id"])
        with log_path.open("a", encoding="utf-8") as log:
            if not bundle.is_file():
                msg = f"SHA 不符：找不到快照 bundle 檔 ({bundle})"
                print(msg, file=log)
                return ExecutionResult("rejected", error=msg)
            try:
                _node_git(["init", "--quiet"], work_dir)
                _node_git(["config", "--local", "core.autocrlf", "false"], work_dir)
                _node_git(["config", "--local", "core.longpaths", "true"], work_dir)
                ref = "refs/agora-node-dispatch/snapshot"
                _node_git(["fetch", "--quiet", str(bundle), ref], work_dir)
                _node_git(["switch", "--quiet", "--detach", "FETCH_HEAD"], work_dir)
                actual_sha = _node_git(["rev-parse", "HEAD"], work_dir)
            except (OSError, RuntimeError) as exc:
                msg = f"SHA 不符：解開快照失敗（{exc}）"
                print(msg, file=log)
                return ExecutionResult("rejected", error=msg)

            valid_sha = actual_sha if _matches(_SHA, actual_sha) else None
            if actual_sha.lower() != task["sha"].lower():
                msg = f"SHA 不符：預期 {task['sha']}，實際 {actual_sha}"
                print(msg, file=log)
                return ExecutionResult("rejected", actual_sha=valid_sha, error=msg)

            proj_path = self.node_store.project_config_path(task["project"])
            proj_data = _read(proj_path)
            if not isinstance(proj_data, dict):
                msg = f"node-project.json 不符：找不到或無法讀取專案設定 ({proj_path})"
                print(msg, file=log)
                return ExecutionResult(
                    "rejected", actual_sha=valid_sha, error=msg,
                    node_project={"valid": False, "reason": "missing_or_invalid"},
                )
            if proj_data.get("project") != task["project"]:
                msg = (f"node-project.json 不符：專案名稱預期 {task['project']!r}，"
                       f"實際 {proj_data.get('project')!r}")
                print(msg, file=log)
                return ExecutionResult(
                    "rejected", actual_sha=valid_sha, error=msg,
                    node_project={"valid": False, "reason": "project_mismatch"},
                )
            workspace_str = proj_data.get("workspace")
            if not isinstance(workspace_str, str) or not workspace_str.strip():
                msg = "node-project.json 不符：缺少 workspace 路徑"
                print(msg, file=log)
                return ExecutionResult(
                    "rejected", actual_sha=valid_sha, error=msg,
                    node_project={"valid": False, "reason": "missing_workspace"},
                )
            if isinstance(proj_data.get("repo_id"), dict):
                actual_repo = trust.repo_identity(workspace_str)
                if actual_repo is not None and trust._repo_identity_conflict(proj_data["repo_id"], actual_repo):
                    msg = "node-project.json 不符：Git 倉庫身分 (repo_id) 與專案工作區不相符"
                    print(msg, file=log)
                    return ExecutionResult(
                        "rejected", actual_sha=valid_sha, error=msg,
                        node_project={"valid": False, "reason": "repo_id_mismatch"},
                    )
            node_project_info = {"valid": True, "project": task["project"], "workspace": workspace_str}

            info = trust.inspect_workspace(workspace_str, store_path=self.trust_store_path)
            if not info.get("trusted"):
                msg = f"agora trust 不符（{info.get('reason')}）：{info.get('message')}"
                print(msg, file=log)
                return ExecutionResult(
                    "rejected", actual_sha=valid_sha, error=msg,
                    node_project=node_project_info,
                    node_trust={
                        "trusted": False,
                        "reason": info.get("reason"),
                        "fingerprint": info.get("fingerprint"),
                    },
                )
            node_trust_info = {"trusted": True, "fingerprint": info.get("fingerprint")}

        result = self.local(task, work_dir, log_path)
        return ExecutionResult(
            status=result.status,
            exit_code=result.exit_code,
            actual_sha=valid_sha,
            error=result.error,
            recovery=result.recovery,
            node_trust=node_trust_info,
            node_project=node_project_info,
        )


class Node:
    """Store each queue entry and its result in one atomically replaced record."""

    def __init__(self):
        override = os.environ.get("AGORA_NODE_HOME")
        self.home = (Path(override).expanduser() if override else Path.home() / ".agora" / "node").resolve()
        self.tasks = self.home / "tasks"
        self.logs = self.home / "logs"
        self.work = self.home / "work"
        self.locks = self.home / "locks"
        self.bundles = self.home / "bundles"
        self.projects = self.home / "projects"

    def bundle_path(self, task_id):
        return self.bundles / f"{_key(task_id)}.bundle"

    def project_config_path(self, project):
        if not _matches(_NAME, project):
            raise TaskRejected("project must be a valid identifier")
        return self.projects / project / "node-project.json"

    def register_project(self, project, workspace):
        """Write node-project.json for a trusted project workspace on this node."""
        if not _matches(_NAME, project):
            raise ValueError("project must be a valid identifier")
        root = Path(workspace).expanduser().resolve()
        info = {
            "version": 1,
            "project": project,
            "workspace": str(root),
            "repo_id": trust.repo_identity(root),
        }
        path = self.project_config_path(project)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, _json(info) + "\n", fsync=True)
        return info

    def _write(self, record):
        atomic_write_text(self.tasks / f"{_key(record['task']['id'])}.json", _json(record) + "\n", fsync=True)

    def _queue_lock(self):
        return _lock(self.locks / "queue.lock", wait=True)

    def _config(self):
        config = _read(self.home / "config.json", {})
        if not isinstance(config, dict):
            raise ValueError("node config must be an object")
        return config

    def _retention(self):
        days = self._config().get("retention_days", 7)
        if type(days) is not int or not 0 <= days <= timedelta.max.days:
            raise ValueError("node config retention_days must be a nonnegative number of days")
        return timedelta(days=days)

    def work_dir(self, task_id):
        return self.work / _key(task_id)

    def get_task(self, task_id):
        """Read one record without marking the result as collected."""
        return _read(self.tasks / f"{_key(task_id)}.json")

    def list_queue(self):
        """Read records in acceptance order, including completed entries."""
        records = [_read(path) for path in self.tasks.glob("*.json")]
        return sorted(records, key=lambda record: record["sequence"])

    def accept(self, task):
        """Persist a validated task before returning its acceptance record."""
        if self._config().get("mode") == "manual":
            raise TaskRejected("手動節點只受理帶快照的一次性任務")
        normalized = _normalize(task)
        task_id = normalized["id"]
        with self._queue_lock():
            previous = self.get_task(task_id)
            if previous is not None:
                if previous["task"] != normalized:
                    raise TaskRejected(f"task {task_id!r} already exists with different content")
                return previous
            return self._enqueue(normalized)

    def _enqueue(self, normalized, **metadata):
        self.tasks.mkdir(parents=True, exist_ok=True)
        task_id = normalized["id"]
        sequence = max((entry["sequence"] for entry in self.list_queue()), default=0) + 1
        record = {
            "task": normalized, "sequence": sequence, "status": "queued", "exit_code": None,
            "started_at": None, "finished_at": None, "actual_sha": None, "result_read_at": None,
            "log_path": str(self.logs / f"{_key(task_id)}.log"),
            **metadata,
        }
        self._write(record)
        return record

    def accept_snapshot(self, task, bundle_bytes, *, manual=False, token=None):
        """Persist snapshot bundle and accept the task atomically."""
        from agoralib import manualnode

        manual_node = self._config().get("mode") == "manual"
        if manual != manual_node:
            raise TaskRejected("派工模式與節點設定不符，請核對 mode: manual")
        normalized = _normalize(task)
        task_id = normalized["id"]
        with self._queue_lock():
            previous = self.get_task(task_id)
            if previous is not None:
                if previous["task"] != normalized or ("manual_grant" in previous) != manual:
                    raise TaskRejected(f"task {task_id!r} already exists with different content")
                return previous
            metadata = {}
            if manual:
                metadata["manual_grant"] = manualnode.authorize(self, normalized, token)
                if token in _json(normalized):
                    raise TaskRejected("任務內容不可包含一次性權杖")
            bundle = self.bundle_path(task_id)
            bundle.parent.mkdir(parents=True, exist_ok=True)
            tmp = bundle.with_suffix(".bundle.tmp")
            with tmp.open("wb") as stream:
                stream.write(bundle_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            tmp.replace(bundle)
            return self._enqueue(normalized, **metadata)

    def acknowledge_result(self, task_id):
        """Mark a completed result collected after the caller has received it."""
        with self._queue_lock():
            record = self.get_task(task_id)
            if record is None or record["status"] in ("queued", "running"):
                raise ValueError(f"task {task_id!r} has no completed result")
            if record["result_read_at"] is None:
                record["result_read_at"] = _now().isoformat()
                self._write(record)
            return record

    def _recover(self):
        with self._queue_lock():
            for record in self.list_queue():
                if record["status"] != "running":
                    continue
                if _owner_alive(record):
                    raise NodeBusy(f"task {record['task']['id']!r} still has a live executor")
                self._finish(record, ExecutionResult("interrupted"))

    def _finish(self, record, result):
        record.update(status=result.status, exit_code=result.exit_code, actual_sha=result.actual_sha,
                      finished_at=_now().isoformat())
        if result.error is not None:
            record["error"] = result.error
        if result.recovery is not None:
            record["recovery"] = result.recovery
        if result.node_trust is not None:
            record["node_trust"] = result.node_trust
        if result.node_project is not None:
            record["node_project"] = result.node_project
        self._write(record)

    def _execute(self, record, executor):
        task = record["task"]
        work_dir = self.work_dir(task["id"])
        log_path = Path(record["log_path"])
        try:
            self.logs.mkdir(parents=True, exist_ok=True)
            log_path.touch(exist_ok=True)
            work_dir.mkdir(parents=True, exist_ok=True)
            result = executor(task, work_dir, log_path)
            if not isinstance(result, ExecutionResult):
                raise TypeError("executor must return ExecutionResult")
        except (KeyboardInterrupt, SystemExit):
            with self._queue_lock():
                self._finish(record, ExecutionResult("interrupted"))
            raise
        except Exception as exc:
            self._record_error(log_path, f"Executor error: {exc}")
            result = ExecutionResult("failed")
        with self._queue_lock():
            self._finish(record, result)

    def serve(self, *, once=False, executor: Executor | None = None, task_id=None):
        """Own the node until exit. In once mode, drain the startup queue snapshot."""
        manual = self._config().get("mode") == "manual"
        if manual != (once and task_id is not None):
            raise TaskRejected("手動節點只允許為指定任務執行 serve --once")
        pid = os.getpid()
        owner = {"pid": pid, "pid_started": jobs.pid_started(pid)}
        with _lock(self.locks / "serve.lock", wait=False, owner=owner):
            self._recover()
            retention = self._retention()
            if executor is None:
                cfg = self._config()
                timeout_seconds = cfg.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
                local_exec = LocalExecutor(cfg.get("checks", {}), timeout_seconds=timeout_seconds)
                snapshot_exec = SnapshotExecutor(self, cfg.get("checks", {}), timeout_seconds=timeout_seconds)

                def _default_executor(task, work_dir, log_path):
                    if self.bundle_path(task["id"]).exists():
                        return snapshot_exec(task, work_dir, log_path)
                    return local_exec(task, work_dir, log_path)

                executor = _default_executor
            queued = [record for record in self.list_queue()
                      if record["status"] == "queued"
                      and ("manual_grant" in record) == manual
                      and (task_id is None or record["task"]["id"] == task_id)]
            next_cleanup = 0.0
            while True:
                if time.monotonic() >= next_cleanup:
                    self._prune(retention, yes=True)
                    next_cleanup = time.monotonic() + 30
                for record in queued:
                    with self._queue_lock():
                        record.update(owner, status="running", started_at=_now().isoformat())
                        self._write(record)
                    self._execute(record, executor)
                if once:
                    if queued:
                        self._prune(retention, yes=True)
                    return
                time.sleep(0.5)
                queued = [record for record in self.list_queue()
                          if record["status"] == "queued" and "manual_grant" not in record]

    def prune(self, *, yes=False):
        """Preview or remove eligible work directories, preserving their records and logs."""
        return self._prune(self._retention(), yes=yes)

    def _prune(self, retention, *, yes):
        actions = []
        for record in self.list_queue():
            if record["status"] not in _CLEANUP_STATES:
                continue
            finished = datetime.fromisoformat(record["finished_at"])
            if record["result_read_at"] is None and _now() - finished < retention:
                continue
            work_dir = self.work_dir(record["task"]["id"])
            action = {"id": record["task"]["id"], "path": str(work_dir), "action": "eligible"}
            try:
                work_dir.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                action.update(action="retry", error=str(exc))
            else:
                if yes:
                    try:
                        shutil.rmtree(work_dir, onerror=_retry_readonly_remove)
                    except OSError as exc:
                        action.update(action="retry", error=str(exc))
                    else:
                        action["action"] = "removed"
            if yes and action["action"] == "retry":
                self._record_error(self.logs / "prune.log", f"Could not remove {work_dir}: {action['error']}")
            actions.append(action)
        return actions

    @staticmethod
    def _record_error(log_path, message):
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as log:
                print(f"{_now().isoformat()} {message}", file=log)
        except OSError:
            logging.getLogger(__name__).warning("%s", message)


def register_cli(subparsers):
    """Register node commands without initializing a project workspace."""
    parser = subparsers.add_parser("node", help="管理本機驗證節點")
    commands = parser.add_subparsers(dest="node_action", required=True)
    serve_p = commands.add_parser("serve", help="執行節點佇列")
    serve_p.add_argument("--once", action="store_true")
    serve_p.add_argument("--task-id", help="手動節點的單次任務 ID")
    audit_p = commands.add_parser("audit-lan", help="唯讀查核公司端網路設定")
    audit_p.add_argument("--ssh-port", type=int, default=22)
    commands.add_parser("queue", help="顯示節點佇列與狀態")
    commands.add_parser("prune", help="預覽或刪除可清理的工作目錄").add_argument("--yes", action="store_true")
    commands.add_parser("status", help="查詢單筆任務狀態").add_argument("id")
    fetch_p = commands.add_parser("fetch", help="取回單筆任務紀錄與日誌")
    fetch_p.add_argument("id")
    fetch_p.add_argument("--ack", action="store_true", help="標記結果已取回")
    reg_p = commands.add_parser("register-project", help="在節點登記專案身分 (node-project.json)")
    reg_p.add_argument("project")
    reg_p.add_argument("--workspace", required=True)
    accept_p = commands.add_parser("accept", help="從標準輸入受理任務與快照")
    source = accept_p.add_mutually_exclusive_group(required=True)
    source.add_argument("--stdin", action="store_true")
    source.add_argument("--once", action="store_true")
    accept_p.add_argument("--manual", action="store_true", help="從 stdin 收件時要求一次性受理")
    accept_p.add_argument("--project")
    accept_p.add_argument("--task-id")
    accept_p.add_argument("--ttl", type=int, default=600)


def run_cli(args):
    import base64
    from agoralib import detach, manualnode

    node = Node()
    try:
        if args.node_action == "serve":
            if args.task_id is not None:
                if not args.once or node._config().get("mode") != "manual":
                    raise TaskRejected("--task-id 只適用於手動節點的 serve --once")
                worker = manualnode.launch_once(node, args.task_id)
                print(json.dumps({"task_id": args.task_id, "pid": worker.pid}))
            else:
                node.serve(once=args.once)
        elif args.node_action == "audit-lan":
            print(json.dumps(manualnode.audit_windows(args.ssh_port), indent=2))
        elif args.node_action == "queue":
            print(json.dumps(node.list_queue(), ensure_ascii=False, indent=2))
        elif args.node_action == "accept":
            if args.once:
                if args.manual or not args.project or not args.task_id:
                    raise TaskRejected("accept --once 需要 --project 與 --task-id")
                print(json.dumps(manualnode.open_once(node, args.project, args.task_id, args.ttl)))
                return
            payload = json.loads(sys.stdin.read())
            if not isinstance(payload, dict) or "task" not in payload:
                raise TaskRejected("缺少任務內容")
            task_data = payload["task"]
            bundle_b64 = payload.get("bundle_b64")
            if isinstance(bundle_b64, str):
                record = node.accept_snapshot(task_data, base64.b64decode(bundle_b64, validate=True),
                                              manual=args.manual, token=payload.get("token"))
            elif args.manual or bundle_b64 is not None:
                raise TaskRejected("缺少有效的任務快照")
            else:
                record = node.accept(task_data)
            print(json.dumps(record, ensure_ascii=False, indent=2))
        elif args.node_action == "status":
            record = node.get_task(args.id)
            if record is None:
                sys.exit(f"task {args.id!r} not found")
            print(json.dumps(record, ensure_ascii=False, indent=2))
        elif args.node_action == "fetch":
            record = node.acknowledge_result(args.id) if args.ack else node.get_task(args.id)
            if record is None:
                sys.exit(f"task {args.id!r} not found")
            log_text = ""
            log_path = Path(record["log_path"])
            if log_path.is_file():
                log_text = log_path.read_text(encoding="utf-8", errors="replace")
            print(json.dumps({"record": record, "log": log_text}, ensure_ascii=False, indent=2))
        elif args.node_action == "register-project":
            info = node.register_project(args.project, args.workspace)
            print(json.dumps(info, ensure_ascii=False, indent=2))
        else:
            actions = node.prune(yes=args.yes)
            print(json.dumps(actions, ensure_ascii=False, indent=2))
            if any(action["action"] == "retry" for action in actions):
                sys.exit(1)
    except (NodeBusy, ValueError, OSError, detach.DetachError) as exc:
        sys.exit(str(exc))
