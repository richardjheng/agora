"""跨分派的 check 驗證槽位（FIFO 排隊）。

槽位與排隊檔放在控制根目錄的 `.agora/check-slots/`：
- `queue.lock`：短暫持有的 OS 檔案鎖，只包住檢查／回收／入隊／升格／釋放。
- `seq`：單調遞增序號，保證嚴格 FIFO。
- `wait-<seq>-<pid>-<token>.json`：排隊中項目（記 PID 與程序建立時間）。
- `slot-<seq>-<pid>-<token>.json`：執行中槽位（記 PID 與程序建立時間）。

回收只看 `jobs.pid_alive(pid, pid_started)`，程序不在就回收；絕不依逾時刪除任何 Git `index.lock`。
"""

import hashlib
import json
import os
import statistics
import subprocess
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from agoralib import config, jobs

SLOTS_DIRNAME = "check-slots"
TEST_SLOTS_DIRNAME = "test-slots"
INTEGRATION_CONTEXT_ENV = "AGORA_INTEGRATION_CHECK_CONTEXT"
DEFAULT_POLL_INTERVAL = 0.25
DEFAULT_REPORT_INTERVAL = 15.0
INTERRUPTED = ("timeout", "aborted")


class CheckStopped(Exception):
    """等待驗證槽位期間收到 stop_requested，取消驗證（非測試失敗）。"""


def interruption_summary(result):
    status = (result or {}).get("status")
    if status == "timeout":
        return f"驗證逾時（上限 {result['timeout_seconds']} 秒）"
    if status == "aborted":
        return "驗證被主持方中止"
    return ""


def _duration(seconds):
    hours, rest = divmod(int(seconds), 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def activity_summary(entry, *, include_kind=True):
    kind = {"check": "完整驗證", "merge": "整合驗證", "baseline": "基準重跑"}[entry["kind"]] if include_kind else ""
    if "elapsed_seconds" not in entry:
        return f"{kind}等待槽位"
    summary = f"{kind}已執行 {_duration(entry['elapsed_seconds'])}"
    if entry.get("median_seconds") is not None:
        summary += f"（平常約 {_duration(entry['median_seconds'])}）"
    return summary


def integration_progress_details(progress, verification=None):
    details = [f"批次 {progress['batch_id']}", f"PID {progress.get('pid') or '未知'}"]
    try:
        elapsed = max(0, time.time() - datetime.fromisoformat(progress["started_at"]).timestamp())
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        elapsed = None
    if elapsed is not None:
        details.append(f"已經過 {_duration(elapsed)}")
    if verification is not None:
        activity = activity_summary(verification, include_kind=False)
        details.append(activity if "elapsed_seconds" in verification else f"排隊中，{activity}")
    return "、".join(details)


def slots_dir(control_root: Path, dirname: str = SLOTS_DIRNAME) -> Path:
    return Path(control_root) / ".agora" / dirname


@contextmanager
def _queue_lock(directory: Path, wait: float = 60.0):
    """短暫持有的跨程序排隊鎖；程序結束時由 OS 自動釋放。"""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "queue.lock"
    with open(path, "a+b") as f:
        if f.seek(0, os.SEEK_END) == 0:
            f.write(b"0")
            f.flush()
        deadline = time.monotonic() + wait
        while True:
            try:
                f.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("驗證排隊鎖逾時，請稍後重試。")
                time.sleep(0.02)
        try:
            yield
        finally:
            try:
                f.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f, fcntl.LOCK_UN)
            except OSError:
                pass


def _read_entry(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_entry(path: Path, data: dict):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _next_seq(directory: Path) -> int:
    seq_file = directory / "seq"
    current = 0
    try:
        current = int(seq_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        current = 0
    for pattern in ("slot-*.json", "wait-*.json"):
        for p in directory.glob(pattern):
            entry = _read_entry(p)
            if entry and isinstance(entry.get("seq"), int) and entry["seq"] > current:
                current = entry["seq"]
    nxt = current + 1
    tmp = directory / "seq.tmp"
    tmp.write_text(str(nxt), encoding="utf-8")
    tmp.replace(seq_file)
    return nxt


def _reap_locked(directory: Path) -> Tuple[List[Tuple[Path, dict]], List[Tuple[Path, dict]]]:
    """在持有 queue.lock 時回收已結束程序的槽位與排隊檔，回傳依序排列的 (slots, waiters)。"""
    slots: List[Tuple[Path, dict]] = []
    waiters: List[Tuple[Path, dict]] = []
    for pattern, bucket in (("slot-*.json", slots), ("wait-*.json", waiters)):
        for path in sorted(directory.glob(pattern)):
            entry = _read_entry(path)
            if entry is None or not jobs.pid_alive(entry.get("pid"), entry.get("pid_started")):
                path.unlink(missing_ok=True)
                continue
            bucket.append((path, entry))
    return slots, waiters


def _format_ahead(entries: List[dict]) -> str:
    parts = []
    for entry in entries[:5]:
        pid = entry.get("pid")
        label = (entry.get("label") or "").strip()
        if label and label != f"PID {pid}":
            parts.append(f"{label} (PID {pid})")
        elif pid:
            parts.append(f"PID {pid}")
        elif label:
            parts.append(label)
    text = "、".join(parts)
    if len(entries) > 5:
        text += f"…等 {len(entries)} 個"
    return text


def _cleanup(directory: Path, *paths: Path):
    """釋放槽位與排隊檔；即使再次遭遇中斷也盡力刪除。"""
    try:
        with _queue_lock(directory, wait=5.0):
            for p in paths:
                p.unlink(missing_ok=True)
    except BaseException:
        for p in paths:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def _normalize_limit(control_root: Path, limit: Optional[int]) -> int:
    if limit is None:
        return config.check_concurrency(control_root)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return 1
    return limit


def _path_key(path):
    return os.path.normcase(str(Path(path).resolve()))


def _history_path(directory, workspace, kind):
    key = hashlib.sha256(json.dumps([workspace, kind]).encode()).hexdigest()
    return directory / f"history-{key}.json"


def matching_verifications(control_root, thread, *, request_abort=False):
    """Read or mark the live queue entries for a thread under the FIFO lock."""
    directory = slots_dir(control_root)
    if not directory.is_dir():
        return []
    thread_key = _path_key(thread)
    matches = []
    with _queue_lock(directory):
        slots, waiters = _reap_locked(directory)
        for path, entry in slots + waiters:
            if entry.get("thread") != thread_key or not entry.get("batch_id") or entry.get("finished"):
                continue
            if request_abort and not entry.get("abort_check"):
                _write_entry(path, {**entry, "abort_check": jobs.now_str()})
            if "started_ts" in entry:
                entry["elapsed_seconds"] = max(0.0, time.time() - entry["started_ts"])
                if not request_abort:
                    history = _read_entry(_history_path(directory, entry["workspace"], entry["kind"])) or {}
                    durations = history.get("success_seconds") or []
                    if durations:
                        entry["median_seconds"] = statistics.median(durations)
            matches.append(entry)
    return matches


class Verification:
    """One full check or baseline batch, with a timeout budget shared by its commands."""

    def __init__(self, control_root, workspace, kind, timeout_seconds, *, thread=None, dispatch_id=None, batch_id=None):
        self.control_root = control_root
        self.timeout_seconds = timeout_seconds
        self.identity = {"batch_id": batch_id or uuid.uuid4().hex, "workspace": _path_key(workspace), "kind": kind,
                         "thread": _path_key(thread) if thread else None, "dispatch_id": dispatch_id}
        self.status = None
        self.run_start = None
        self.wait_seconds = None
        self.run_seconds = None
        self.slot_path = None

    @contextmanager
    def acquire(self, *, label, stop_check=None):
        wait_start = time.monotonic()
        try:
            with acquire_slot(self.control_root, label=label, stop_check=stop_check, verification=self) as slot:
                self.slot_path = slot["slot_path"]
                self.run_start = slot["started_monotonic"]
                self.wait_seconds = round(self.run_start - wait_start, 3)
                yield
        except CheckStopped:
            if self.run_start is None:
                self.wait_seconds = round(time.monotonic() - wait_start, 3)
                self.run_seconds = 0.0
            raise

    def _interrupted(self, entry):
        if self.status in INTERRUPTED:
            return True
        if entry.get("abort_check"):
            self.status = "aborted"
        elif self.timeout_seconds and time.monotonic() - self.run_start >= self.timeout_seconds:
            self.status = "timeout"
        return self.status in INTERRUPTED

    def interrupted(self):
        with _queue_lock(self.slot_path.parent):
            return self._interrupted(_read_entry(self.slot_path) or {})

    def run(self, command, **kwargs):
        if self.interrupted():
            return subprocess.CompletedProcess(command, 1, "", "")
        return jobs.run_verification_command(command, interrupted=self.interrupted, **kwargs)

    def finish(self, *, passed=False):
        """Close the abort window once the process tree has exited."""
        self.run_seconds = round(time.monotonic() - self.run_start, 3)
        directory = self.slot_path.parent
        with _queue_lock(directory):
            entry = _read_entry(self.slot_path) or {}
            if entry.get("abort_check") and self.status not in INTERRUPTED:
                self.status = "aborted"
            if self.status not in INTERRUPTED:
                self.status = "passed" if passed else "failed"
            entry.pop("abort_check", None)
            _write_entry(self.slot_path, {**entry, "finished": True})
            if self.status == "passed":
                path = _history_path(directory, self.identity["workspace"], self.identity["kind"])
                history = _read_entry(path) or {}
                durations = (history.get("success_seconds") or [])[-4:]
                _write_entry(path, {"success_seconds": [*durations, self.run_seconds]})

    def result(self):
        return {"batch_id": self.identity["batch_id"], "status": self.status,
                "timeout_seconds": self.timeout_seconds, "wait_seconds": self.wait_seconds,
                "run_seconds": self.run_seconds}

    def note(self):
        summary = interruption_summary(self.result())
        if not summary:
            return ""
        reason = ("主持方要求中止" if self.status == "aborted" else "已達執行時間上限")
        return f"{summary}，已執行 {self.run_seconds or 0:g} 秒，原因為{reason}。"


@contextmanager
def acquire_slot(
    control_root: Path,
    limit: Optional[int] = None,
    label: str = "",
    stop_check: Optional[Callable[[], bool]] = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    report_interval: float = DEFAULT_REPORT_INTERVAL,
    output: Optional[Callable[[str], None]] = None,
    dirname: str = SLOTS_DIRNAME,
    verification: Optional[Verification] = None,
):
    """取得跨分派驗證槽位（嚴格 FIFO），離開（含例外／KeyboardInterrupt／SystemExit）時必釋放。"""
    control_root = Path(control_root).resolve()
    directory = slots_dir(control_root, dirname=dirname)
    effective_limit = _normalize_limit(control_root, limit)
    emit = output or (lambda msg: print(msg, flush=True))

    if stop_check is not None and stop_check():
        raise CheckStopped("已要求停止（stop_requested），取消等待驗證，未執行測試。")

    pid = os.getpid()
    started = jobs.pid_started(pid)
    token = uuid.uuid4().hex[:8]

    with _queue_lock(directory):
        _reap_locked(directory)
        seq = _next_seq(directory)
        wait_path = directory / f"wait-{seq:012d}-{pid}-{token}.json"
        slot_path = directory / f"slot-{seq:012d}-{pid}-{token}.json"
        entry = {
            "seq": seq,
            "pid": pid,
            "pid_started": started,
            "label": label or control_root.name,
            "enqueued_at": jobs.now_str(),
            "enqueued_ts": time.time(),
            **(verification.identity if verification else {}),
        }
        _write_entry(wait_path, entry)

    try:
        last_report: Optional[float] = None
        last_pos: Optional[int] = None
        waited = False
        started_at = ""
        while True:
            if verification is None and stop_check is not None and stop_check():
                raise CheckStopped("已要求停止（stop_requested），結束等待驗證，未執行測試。")

            acquired = False
            pos = 0
            ahead_text = ""
            active_count = 0
            with _queue_lock(directory):
                slots, waiters = _reap_locked(directory)
                wait_paths = [p for p, _ in waiters]
                if wait_path not in wait_paths:
                    _write_entry(wait_path, entry)
                    slots, waiters = _reap_locked(directory)
                    wait_paths = [p for p, _ in waiters]
                entry = _read_entry(wait_path) or entry
                if verification and entry.get("abort_check"):
                    verification.status = "aborted"
                    raise CheckStopped("驗證被主持方中止，已退出排隊。")
                if verification and stop_check is not None and stop_check():
                    raise CheckStopped("已要求停止（stop_requested），結束等待驗證，未執行測試。")
                idx = wait_paths.index(wait_path)
                free = effective_limit - len(slots)
                if idx < free:
                    started_at = jobs.now_str()
                    started_monotonic = time.monotonic()
                    slot_entry = {**entry, "started_at": started_at, "started_ts": time.time()}
                    _write_entry(slot_path, slot_entry)
                    wait_path.unlink(missing_ok=True)
                    acquired = True
                    active_count = len(slots) + 1
                else:
                    pos = idx + 1
                    ahead = [e for _, e in slots] + [e for _, e in waiters[:idx]]
                    ahead_text = _format_ahead(ahead)

            if acquired:
                prefix = "已取得驗證槽位，開始驗證" if waited else "開始驗證"
                emit(f"{prefix}（{started_at}；槽位 {active_count}/{effective_limit}）")
                break

            waited = True
            now_mono = time.monotonic()
            if last_report is None or pos != last_pos or (now_mono - last_report) >= report_interval:
                emit(f"等待驗證中（第 {pos} 位，前面：{ahead_text or '其他程序'}）")
                last_report = now_mono
                last_pos = pos
            time.sleep(poll_interval)

        yield {
            "seq": seq,
            "pid": pid,
            "slot_path": slot_path,
            "started_at": started_at,
            "started_monotonic": started_monotonic,
            "limit": effective_limit,
        }
    finally:
        _cleanup(directory, slot_path, wait_path)
