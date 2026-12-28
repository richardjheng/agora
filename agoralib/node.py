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

from agoralib import jobs
from agoralib.atomicfile import atomic_write_text


_TASK_FIELDS = {"id", "project", "sha", "checks", "submitted_at", "submitter", "version"}
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_SHA = re.compile(r"[0-9a-fA-F]{40}")
_CLEANUP_STATES = {"passed", "failed", "environment_insufficient"}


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


def _owner_alive(record):
    pid = record.get("pid")
    if not jobs.pid_alive(pid):
        return False
    created = jobs.pid_started(pid)
    recorded = record.get("pid_started")
    return created is None or recorded is None or created == recorded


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

    def __post_init__(self):
        if self.status not in _CLEANUP_STATES | {"interrupted", "rejected"}:
            raise ValueError(f"invalid execution status: {self.status}")
        if self.actual_sha is not None and not _matches(_SHA, self.actual_sha):
            raise ValueError("actual_sha must be a full 40-character hexadecimal commit SHA")


Executor = Callable[[dict, Path, Path], ExecutionResult]


class LocalExecutor:
    """Run node-configured argv lists in the workspace supplied by the worker."""

    def __init__(self, checks):
        if not isinstance(checks, dict):
            raise ValueError("node config checks must be an object")
        for name, argv in checks.items():
            if not _matches(_NAME, name) or not isinstance(argv, list) or not argv or not all(
                isinstance(arg, str) and "\0" not in arg for arg in argv
            ) or not argv[0].strip():
                raise ValueError(f"node config check {name!r} must have an executable and argv strings")
        self.checks = checks

    def __call__(self, task, work_dir, log_path):
        with log_path.open("a", encoding="utf-8") as log:
            missing = [name for name in task["checks"] if name not in self.checks]
            if missing:
                print("Unapproved checks: " + ", ".join(missing), file=log)
                return ExecutionResult("rejected")
            for name in task["checks"]:
                print(f"Running check {name}", file=log, flush=True)
                try:
                    result = jobs.run_verification_command(
                        self.checks[name], cwd=work_dir, stdin=subprocess.DEVNULL,
                        capture_output=True, text=True, encoding="utf-8", errors="replace",
                        shell=False, interrupted=lambda: False,
                    )
                except OSError as exc:
                    print(f"Could not run {name}: {exc}", file=log)
                    return ExecutionResult("environment_insufficient")
                print(result.stdout, end="", file=log)
                print(result.stderr, end="", file=log)
                if result.returncode:
                    return ExecutionResult("failed", result.returncode)
        return ExecutionResult("passed", 0)


class Node:
    """Store each queue entry and its result in one atomically replaced record."""

    def __init__(self):
        override = os.environ.get("AGORA_NODE_HOME")
        self.home = (Path(override).expanduser() if override else Path.home() / ".agora" / "node").resolve()
        self.tasks = self.home / "tasks"
        self.logs = self.home / "logs"
        self.work = self.home / "work"
        self.locks = self.home / "locks"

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
        normalized = _normalize(task)
        task_id = normalized["id"]
        with self._queue_lock():
            previous = self.get_task(task_id)
            if previous is not None:
                if previous["task"] != normalized:
                    raise TaskRejected(f"task {task_id!r} already exists with different content")
                return previous
            self.tasks.mkdir(parents=True, exist_ok=True)
            sequence = max((entry["sequence"] for entry in self.list_queue()), default=0) + 1
            record = {
                "task": normalized, "sequence": sequence, "status": "queued", "exit_code": None,
                "started_at": None, "finished_at": None, "actual_sha": None, "result_read_at": None,
                "log_path": str(self.logs / f"{_key(task_id)}.log"),
            }
            self._write(record)
            return record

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

    def serve(self, *, once=False, executor: Executor | None = None):
        """Own the node until exit. In once mode, drain the startup queue snapshot."""
        pid = os.getpid()
        owner = {"pid": pid, "pid_started": jobs.pid_started(pid)}
        with _lock(self.locks / "serve.lock", wait=False, owner=owner):
            self._recover()
            retention = self._retention()
            if executor is None:
                executor = LocalExecutor(self._config().get("checks", {}))
            queued = [record for record in self.list_queue() if record["status"] == "queued"]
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
                queued = [record for record in self.list_queue() if record["status"] == "queued"]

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
                        shutil.rmtree(work_dir)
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
    commands.add_parser("serve", help="執行節點佇列").add_argument("--once", action="store_true")
    commands.add_parser("queue", help="顯示節點佇列與狀態")
    commands.add_parser("prune", help="預覽或刪除可清理的工作目錄").add_argument("--yes", action="store_true")


def run_cli(args):
    node = Node()
    try:
        if args.node_action == "serve":
            node.serve(once=args.once)
        elif args.node_action == "queue":
            print(json.dumps(node.list_queue(), ensure_ascii=False, indent=2))
        else:
            actions = node.prune(yes=args.yes)
            print(json.dumps(actions, ensure_ascii=False, indent=2))
            if any(action["action"] == "retry" for action in actions):
                sys.exit(1)
    except (NodeBusy, ValueError, OSError) as exc:
        sys.exit(str(exc))
