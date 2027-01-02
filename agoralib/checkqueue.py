"""跨分派的 check 驗證槽位（支援 normal／urgent 兩級優先序，同級嚴格 FIFO）。

槽位與排隊檔放在控制根目錄的 `.agora/check-slots/`：
- `queue.lock`：短暫持有的 OS 檔案鎖，只包住檢查／回收／入隊／升格／釋放。
- `seq`：單調遞增序號，保證同級嚴格 FIFO。
- `wait-<seq>-<pid>-<token>.json`：排隊中項目（記 PID、程序建立時間與優先序）。
- `slot-<seq>-<pid>-<token>.json`：執行中槽位（記 PID 與程序建立時間）。

回收只看 `jobs.pid_alive(pid, pid_started)`，程序不在就回收；絕不依逾時刪除任何 Git `index.lock`。
"""

import hashlib
import json
import os
import re
import statistics
import subprocess
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from agoralib import config, jobs, machine
from agoralib.atomicfile import atomic_write_text

SLOTS_DIRNAME = "check-slots"
TEST_SLOTS_DIRNAME = "test-slots"
INTEGRATION_CONTEXT_ENV = "AGORA_INTEGRATION_CHECK_CONTEXT"
DEFAULT_POLL_INTERVAL = 0.25
DEFAULT_REPORT_INTERVAL = 15.0
INTERRUPTED = ("timeout", "aborted")
RELAY_INTERRUPTED_STATUSES = ("check_aborted", "check_timeout")
PRIORITIES = ("normal", "urgent")
PRIORITY_RANK = {"normal": 0, "urgent": 1}
DEFAULT_OUTPUT_TAIL_CHARS = 3000
_QUEUE_LINE_PATTERNS = (
    re.compile(r"^等待驗證中（(?:急件，)?第 \d+ 位，前面：.+）$"),
    re.compile(r"^等待機器准入中（第 \d+ 位，目前持有者：.+）$"),
    re.compile(r"^(?:已取得驗證槽位，|已取得機器准入，)?開始驗證（(?:急件；)?[^；]+；槽位 \d+/\d+）$"),
)


def strip_queue_lines(text: Optional[str]) -> str:
    """濾掉 checkqueue emit 的排隊與取得槽位訊息，保留其餘輸出。"""
    if not text:
        return ""
    kept: List[str] = []
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if any(pattern.match(stripped) for pattern in _QUEUE_LINE_PATTERNS):
            continue
        kept.append(line)
    return "".join(kept)


def output_tail(text: Optional[str], max_chars: int = DEFAULT_OUTPUT_TAIL_CHARS) -> str:
    """排除排隊行後截取結尾最多 max_chars 字，盡量對齊到行首避免從字中間截斷。"""
    if max_chars <= 0:
        return ""
    cleaned = strip_queue_lines(text)
    if len(cleaned) <= max_chars:
        return cleaned
    start = len(cleaned) - max_chars
    if cleaned[start - 1] == "\n":
        return cleaned[start:]
    newline = cleaned.find("\n", start)
    if newline != -1 and newline + 1 < len(cleaned):
        return cleaned[newline + 1:]
    return cleaned[start:]


def normalize_priority(value: Optional[str]) -> str:
    if value is None or value == "":
        return "normal"
    if value in PRIORITIES:
        return value
    raise ValueError(f"無效的驗證優先序：{value}（可用：normal、urgent）")


def record_priority(record: Optional[dict]) -> str:
    if not isinstance(record, dict):
        return "normal"
    cp = record.get("check_priority")
    if isinstance(cp, dict) and cp.get("level") in PRIORITIES:
        return cp["level"]
    raw = record.get("priority")
    if raw in PRIORITIES:
        return raw
    return "normal"


def relay_interruption_label(record: Optional[dict]) -> str:
    """回傳 check_aborted／check_timeout 的終態顯示文字；非中止或逾時回傳空字串。"""
    if not isinstance(record, dict):
        return ""
    status = record.get("status")
    if status == "check_aborted":
        return "驗證已由主持方中止（成果保留）"
    if status == "check_timeout":
        cr = record.get("check_result") if isinstance(record.get("check_result"), dict) else {}
        timeout = cr.get("timeout_seconds")
        if isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0:
            return f"驗證逾時（上限 {timeout} 秒，成果保留）"
        return "驗證逾時（成果保留）"
    return ""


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
    urgent = "【急件】" if entry.get("priority") == "urgent" else ""
    slow = "【偏慢】" if entry.get("slow") else ""
    if entry.get("waiting_machine"):
        mw = entry.get("machine_wait") or {}
        parts = []
        pos = mw.get("position")
        if isinstance(pos, int) and pos > 0:
            parts.append(f"第 {pos} 位")
        holder_brief = mw.get("holder_brief")
        if holder_brief:
            parts.append(f"佔用者：{holder_brief}")
        detail = f"（{'，'.join(parts)}）" if parts else ""
        return f"{urgent}{kind}等待機器准入{detail}"
    if "elapsed_seconds" not in entry:
        pos = entry.get("queue_position")
        waited = entry.get("waited_seconds")
        wait_parts = []
        if isinstance(pos, int) and pos > 0:
            wait_parts.append(f"第 {pos} 位")
        if isinstance(waited, (int, float)) and not isinstance(waited, bool):
            wait_parts.append(f"已等 {_duration(waited)}")
        pos_str = f"（{'，'.join(wait_parts)}）" if wait_parts else ""
        return f"{urgent}{kind}等待槽位{pos_str}"
    summary = f"{slow}{urgent}{kind}已執行 {_duration(entry['elapsed_seconds'])}"
    if entry.get("median_seconds") is not None:
        summary += f"（平常約 {_duration(entry['median_seconds'])}）"
    return summary


def integration_progress_details(progress, verification=None):
    details = [f"批次 {progress['batch_id']}", f"PID {progress.get('pid') or '未知'}"]
    is_urgent = (progress.get("priority") == "urgent") or (
        isinstance(verification, dict) and verification.get("priority") == "urgent"
    )
    if is_urgent:
        details.insert(0, "急件")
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
    try:
        lock_file = open(path, "a+b")
    except PermissionError as write_error:
        if os.name != "nt":
            raise
        # Windows can lock the same byte through a read-only handle.
        try:
            lock_file = open(path, "rb")
        except OSError as read_error:
            raise PermissionError(
                write_error.errno, "驗證排隊鎖檔權限不足，無法開啟", str(path)
            ) from read_error
    with lock_file as f:
        if f.writable() and f.seek(0, os.SEEK_END) == 0:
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
    atomic_write_text(path, json.dumps(data, ensure_ascii=False))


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
    atomic_write_text(seq_file, str(nxt))
    return nxt


def _reap_locked(directory: Path) -> Tuple[List[Tuple[Path, dict]], List[Tuple[Path, dict]]]:
    """在持有 queue.lock 時回收已結束程序的槽位與排隊檔，回傳依序排列的 (slots, waiters)。
    waiters 依 (urgent 優先, seq 遞增) 排序，同級維持 FIFO；不動執行中的 slots。"""
    slots: List[Tuple[Path, dict]] = []
    waiters: List[Tuple[Path, dict]] = []
    for pattern, bucket in (("slot-*.json", slots), ("wait-*.json", waiters)):
        for path in sorted(directory.glob(pattern)):
            entry = _read_entry(path)
            if entry is None or not jobs.pid_alive(entry.get("pid"), entry.get("pid_started")):
                path.unlink(missing_ok=True)
                continue
            bucket.append((path, entry))
    waiters.sort(key=lambda item: (-PRIORITY_RANK.get(item[1].get("priority"), 0), item[1].get("seq", 0), item[0].name))
    return slots, waiters


def _format_ahead(entries: List[dict]) -> str:
    parts = []
    for entry in entries[:5]:
        pid = entry.get("pid")
        label = (entry.get("label") or "").strip()
        urgent = "[急件]" if entry.get("priority") == "urgent" else ""
        if label and label != f"PID {pid}":
            parts.append(f"{urgent}{label} (PID {pid})")
        elif pid:
            parts.append(f"{urgent}PID {pid}")
        elif label:
            parts.append(f"{urgent}{label}")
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


_VENV_PYTHON_RE = re.compile(
    r"(?:[A-Za-z]:)?(?:[^\"'\s]*?[/\\])?(?:\.agora[/\\]worktrees[/\\][^/\\\"'\s]+[/\\])?\.venv[/\\](?:Scripts|bin)[/\\]python[\d.]*(?:\.exe)?",
    re.IGNORECASE,
)
_WORKTREE_PREFIX_RE = re.compile(
    r"(?:[A-Za-z]:)?[^\"'\s]*?[/\\]\.agora[/\\]worktrees[/\\][^/\\\"'\s]+",
    re.IGNORECASE,
)


def normalize_command(spec):
    """將驗證指令中的 worktree 與控制區 .venv Python 路徑換成固定佔位符，只保留實際驗證參數。"""
    if spec is None:
        return None
    if isinstance(spec, str):
        text = _VENV_PYTHON_RE.sub("<venv-python>", spec)
        return _WORKTREE_PREFIX_RE.sub("<worktree>", text)
    if isinstance(spec, list):
        return [normalize_command(item) for item in spec]
    if isinstance(spec, dict):
        return {k: normalize_command(v) for k, v in spec.items()}
    return spec


def command_key(spec) -> Optional[str]:
    if spec is None:
        return None
    normalized = normalize_command(spec)
    try:
        return json.dumps(normalized, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(normalized)


def _history_path(directory, control_root_key, kind, cmd_key=None):
    key = hashlib.sha256(json.dumps([control_root_key, kind, cmd_key]).encode()).hexdigest()
    return directory / f"history-{key}.json"


def matching_verifications(control_root, thread, *, request_abort=False):
    """Read or mark the live queue entries for a thread under the FIFO lock."""
    directory = slots_dir(control_root)
    if not directory.is_dir():
        return []
    thread_key = _path_key(thread)
    ctrl_key = _path_key(control_root)
    matches = []
    with _queue_lock(directory):
        slots, waiters = _reap_locked(directory)
        wait_positions = {path: idx + 1 for idx, (path, _) in enumerate(waiters)}
        for path, entry in slots + waiters:
            if entry.get("thread") != thread_key or not entry.get("batch_id") or entry.get("finished"):
                continue
            if request_abort and not entry.get("abort_check"):
                _write_entry(path, {**entry, "abort_check": jobs.now_str()})
            if "started_ts" in entry:
                entry["elapsed_seconds"] = max(0.0, time.time() - entry["started_ts"])
                if not request_abort:
                    entry_ctrl = entry.get("control_root") or ctrl_key
                    history = _read_entry(
                        _history_path(directory, entry_ctrl, entry["kind"], entry.get("command_key"))
                    ) or {}
                    durations = history.get("success_seconds") or []
                    if durations:
                        median = statistics.median(durations)
                        entry["median_seconds"] = median
                        thresholds = config.slow_thresholds(control_root)
                        if (len(durations) >= thresholds["min_samples"]
                                and entry["elapsed_seconds"] > median * thresholds["multiplier"]
                                and (entry["elapsed_seconds"] - median) >= thresholds["min_extra_seconds"]):
                            entry["slow"] = True
            elif path in wait_positions:
                entry["queue_position"] = wait_positions[path]
                enqueued_ts = entry.get("enqueued_ts")
                if isinstance(enqueued_ts, (int, float)) and not isinstance(enqueued_ts, bool):
                    entry["waited_seconds"] = max(0.0, time.time() - enqueued_ts)
            matches.append(entry)
    return matches


def update_queued_priority(
    control_root,
    thread,
    priority: str,
    *,
    dispatch_id: Optional[str] = None,
    reason: Optional[str] = None,
) -> dict:
    """在排隊鎖內原地調整等待中驗證項目的優先序；不中斷執行中槽位。"""
    level = normalize_priority(priority)
    directory = slots_dir(control_root)
    if not directory.is_dir():
        return {"updated": [], "running": []}
    thread_key = _path_key(thread)
    updated: List[dict] = []
    running: List[dict] = []
    with _queue_lock(directory):
        slots, waiters = _reap_locked(directory)
        for _, entry in slots:
            if entry.get("thread") != thread_key or entry.get("finished"):
                continue
            if dispatch_id and entry.get("dispatch_id") != dispatch_id:
                continue
            running.append(entry)
        for path, entry in waiters:
            if entry.get("thread") != thread_key or entry.get("finished"):
                continue
            if dispatch_id and entry.get("dispatch_id") != dispatch_id:
                continue
            new_entry = {**entry, "priority": level}
            if reason is not None:
                new_entry["priority_reason"] = reason
            _write_entry(path, new_entry)
            updated.append(new_entry)
    return {"updated": updated, "running": running}


class Verification:
    """One full check or baseline batch, with a timeout budget shared by its commands."""

    def __init__(self, control_root, workspace, kind, timeout_seconds, *, thread=None, dispatch_id=None,
                 batch_id=None, priority="normal", command=None):
        self.control_root = control_root
        self.timeout_seconds = timeout_seconds
        self.priority = normalize_priority(priority)
        self.identity = {"batch_id": batch_id or uuid.uuid4().hex, "control_root": _path_key(control_root),
                         "workspace": _path_key(workspace), "kind": kind,
                         "command_key": command_key(command),
                         "thread": _path_key(thread) if thread else None, "dispatch_id": dispatch_id,
                         "priority": self.priority}
        self.status = None
        self.run_start = None
        self.wait_seconds = None
        self.run_seconds = None
        self.slot_path = None

    @contextmanager
    def acquire(self, *, label, stop_check=None, trust_check=None):
        wait_start = time.monotonic()
        try:
            with acquire_slot(self.control_root, label=label, stop_check=stop_check,
                              verification=self, trust_check=trust_check) as slot:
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
        with jobs.prevent_idle_sleep(config.prevent_sleep_during_check(self.control_root)):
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
                ctrl_key = self.identity.get("control_root") or _path_key(self.control_root)
                path = _history_path(directory, ctrl_key, self.identity["kind"], self.identity.get("command_key"))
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
    priority: str = "normal",
    trust_check: Optional[Callable[[], None]] = None,
    machine_admission: Optional[bool] = None,
):
    """取得跨分派驗證槽位（支援 normal／urgent 優先序，同級 FIFO），離開（含例外／KeyboardInterrupt／SystemExit）時必釋放。"""
    control_root = Path(control_root).resolve()
    directory = slots_dir(control_root, dirname=dirname)
    effective_limit = _normalize_limit(control_root, limit)
    effective_priority = verification.priority if verification is not None else normalize_priority(priority)
    use_machine = (
        machine_admission if machine_admission is not None
        else (verification is not None and dirname == SLOTS_DIRNAME)
    )
    emit = output or (lambda msg: print(msg, flush=True))

    if stop_check is not None and stop_check():
        raise CheckStopped("已要求停止（stop_requested），取消等待驗證，未執行測試。")
    if trust_check is not None:
        trust_check()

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
            "priority": effective_priority,
            "enqueued_at": jobs.now_str(),
            "enqueued_ts": time.time(),
            **(verification.identity if verification else {}),
        }
        _write_entry(wait_path, entry)

    try:
        last_report: Optional[float] = None
        last_pos: Optional[int] = None
        last_priority: Optional[str] = None
        waited = False
        started_at = ""
        while True:
            if verification is None and stop_check is not None and stop_check():
                raise CheckStopped("已要求停止（stop_requested），結束等待驗證，未執行測試。")

            acquired = False
            pos = 0
            ahead_text = ""
            active_count = 0
            cur_priority = effective_priority
            with _queue_lock(directory):
                slots, waiters = _reap_locked(directory)
                wait_paths = [p for p, _ in waiters]
                if wait_path not in wait_paths:
                    _write_entry(wait_path, entry)
                    slots, waiters = _reap_locked(directory)
                    wait_paths = [p for p, _ in waiters]
                entry = _read_entry(wait_path) or entry
                cur_priority = entry.get("priority") or "normal"
                if verification:
                    verification.priority = cur_priority
                    verification.identity["priority"] = cur_priority
                if verification and entry.get("abort_check"):
                    verification.status = "aborted"
                    raise CheckStopped("驗證被主持方中止，已退出排隊。")
                if verification and stop_check is not None and stop_check():
                    raise CheckStopped("已要求停止（stop_requested），結束等待驗證，未執行測試。")
                idx = wait_paths.index(wait_path)
                free = effective_limit - len(slots)
                if idx < free:
                    if trust_check is not None:
                        trust_check()
                    started_at = jobs.now_str()
                    started_monotonic = time.monotonic()
                    slot_entry = (
                        {**entry, "waiting_machine": True}
                        if use_machine
                        else {**entry, "started_at": started_at, "started_ts": time.time()}
                    )
                    _write_entry(slot_path, slot_entry)
                    wait_path.unlink(missing_ok=True)
                    acquired = True
                    active_count = len(slots) + 1
                else:
                    pos = idx + 1
                    ahead = [e for _, e in slots] + [e for _, e in waiters[:idx]]
                    ahead_text = _format_ahead(ahead)

            if acquired:
                break

            waited = True
            now_mono = time.monotonic()
            if (last_report is None or pos != last_pos or cur_priority != last_priority
                    or (now_mono - last_report) >= report_interval):
                priority_tag = "急件，" if cur_priority == "urgent" else ""
                emit(f"等待驗證中（{priority_tag}第 {pos} 位，前面：{ahead_text or '其他程序'}）")
                last_report = now_mono
                last_pos = pos
                last_priority = cur_priority
            time.sleep(poll_interval)

        priority_tag = "急件；" if cur_priority == "urgent" else ""
        if not use_machine:
            prefix = "已取得驗證槽位，開始驗證" if waited else "開始驗證"
            emit(f"{prefix}（{priority_tag}{started_at}；槽位 {active_count}/{effective_limit}）")
            yield {
                "seq": seq,
                "pid": pid,
                "slot_path": slot_path,
                "started_at": started_at,
                "started_monotonic": started_monotonic,
                "limit": effective_limit,
            }
        else:
            machine_waited = False
            source_label = f"{control_root.name}/{label}" if label and label != control_root.name else (label or control_root.name)
            q_timeout = config.machine_queue_timeout_seconds(control_root)

            def _machine_stop() -> bool:
                if stop_check is not None and stop_check():
                    return True
                if verification is not None:
                    with _queue_lock(directory):
                        cur = _read_entry(slot_path) or {}
                        if cur.get("abort_check"):
                            verification.status = "aborted"
                            return True
                return False

            def _on_machine_wait(info: dict) -> None:
                nonlocal machine_waited
                machine_waited = True
                holder_brief = machine.format_holder_brief(info.get("holder"))
                with _queue_lock(directory):
                    cur = _read_entry(slot_path) or slot_entry
                    _write_entry(slot_path, {
                        **cur,
                        "waiting_machine": True,
                        "machine_wait": {"position": info.get("position"), "holder_brief": holder_brief},
                    })
                emit(f"等待機器准入中（第 {info.get('position')} 位，目前持有者：{holder_brief}）")

            try:
                with machine.acquire_admission(
                    source=source_label,
                    job_class=machine.DEFAULT_CLASS,
                    queue_timeout=q_timeout,
                    stop_check=_machine_stop,
                    on_wait=_on_machine_wait,
                    poll_interval=poll_interval,
                    report_interval=report_interval,
                ):
                    started_at = jobs.now_str()
                    started_monotonic = time.monotonic()
                    with _queue_lock(directory):
                        cur = _read_entry(slot_path) or slot_entry
                        cur.pop("waiting_machine", None)
                        cur.pop("machine_wait", None)
                        _write_entry(slot_path, {**cur, "started_at": started_at, "started_ts": time.time()})
                    prefix = (
                        "已取得機器准入，開始驗證" if machine_waited
                        else ("已取得驗證槽位，開始驗證" if waited else "開始驗證")
                    )
                    emit(f"{prefix}（{priority_tag}{started_at}；槽位 {active_count}/{effective_limit}）")
                    yield {
                        "seq": seq,
                        "pid": pid,
                        "slot_path": slot_path,
                        "started_at": started_at,
                        "started_monotonic": started_monotonic,
                        "limit": effective_limit,
                    }
            except machine.MachineAdmissionAborted as exc:
                raise CheckStopped(str(exc)) from None
    finally:
        _cleanup(directory, slot_path, wait_path)
