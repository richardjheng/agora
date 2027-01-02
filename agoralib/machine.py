"""單機重負載准入（machine admission）：跨專案、跨工具、跨帳號的本機 OS 鎖與 FIFO 排隊。

設計重點：
1. 每台機器一把 OS 檔案鎖（Windows 預設 C:\\ProgramData\\agora\\machine\\heavy.lock，
   POSIX 預設 /tmp/agora/machine/heavy.lock；可用 AGORA_MACHINE_LOCK_PATH / AGORA_MACHINE_DIR 覆寫）。
2. 持有者存活與否只看 OS 鎖是否仍被持有；旁邊的 heavy.json 只供顯示，不用來判斷存活。
   跨帳號讀不到 PID 建立時間時顯示「未知」，絕不當成已死搶鎖。
3. 排隊採帶 OS 鎖的票檔（queue/wait-<seq>-<pid>-<token>.json），票號分配與票檔發布／上鎖
   在同一把 queue.lock 內完成，依序號嚴格 FIFO 取鎖；票檔持有者死亡時 OS 鎖自動釋放並由後續者清理。
4. `agora machine run` 以 Windows Job Object（POSIX 以 process group）包住整棵程序樹，
   整棵程序樹退出後才釋放准入；若前一任監督程序被強殺，下一任須等前一棵程序樹清空才開始。
5. 取得准入後設定 AGORA_MACHINE_ADMISSION=<token>（綁定機器識別、鎖檔路徑、准入序號、持有者 PID）；
   子層確認「同一台機器、准入仍有效、呼叫者在該程序樹內」三者皆成立才沿用，否則忽略並照常排隊。
"""

from __future__ import annotations

import argparse
import base64
import errno
import json
import os
import platform
import socket
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

from agoralib import jobs
from agoralib.atomicfile import atomic_write_text

MACHINE_LOCK_ENV = "AGORA_MACHINE_LOCK_PATH"
MACHINE_DIR_ENV = "AGORA_MACHINE_DIR"
ADMISSION_ENV = "AGORA_MACHINE_ADMISSION"
DEFAULT_CLASS = "heavy"
DEFAULT_POLL_INTERVAL = 0.2
DEFAULT_REPORT_INTERVAL = 15.0

# 在 Windows 上將票檔鎖定於 1 GiB 偏移，避免其他程序讀取票檔開頭的 JSON 時觸發 ERROR_LOCK_VIOLATION。
_TICKET_LOCK_OFFSET = 0x40000000
_CREATE_SUSPENDED = 0x4


class MachineAdmissionError(RuntimeError):
    """機器准入相關錯誤的基底類別。"""


class MachinePermissionError(MachineAdmissionError, PermissionError):
    """共用目錄或鎖檔無法建立／權限不足（須由系統管理員建立目錄並設定 ACL）。"""


class MachineQueueTimeout(MachineAdmissionError, TimeoutError):
    """排隊等待機器准入逾時，附帶目前持有者資訊。"""

    def __init__(self, message: str, *, holder: Optional[dict] = None, waited_seconds: float = 0.0):
        super().__init__(message)
        self.holder = holder
        self.waited_seconds = waited_seconds


class MachineAdmissionAborted(MachineAdmissionError):
    """排隊等待機器准入期間被要求停止或中止。"""


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


def get_machine_id() -> str:
    """回傳本機識別名稱（小寫主機名稱）。"""
    host = socket.gethostname() or platform.node() or "unknown"
    return host.strip().lower() or "unknown"


def default_machine_dir() -> Path:
    if sys.platform.startswith("win"):
        return Path(r"C:\ProgramData\agora\machine")
    return Path("/tmp/agora/machine")


def resolve_lock_path(lock_path: Optional[Path] = None) -> Path:
    """解析機器准入鎖檔路徑（參數 > AGORA_MACHINE_LOCK_PATH > AGORA_MACHINE_DIR > 系統預設）。"""
    if lock_path is not None:
        return Path(lock_path).resolve()
    env_lock = os.getenv(MACHINE_LOCK_ENV)
    if env_lock:
        return Path(env_lock).resolve()
    env_dir = os.getenv(MACHINE_DIR_ENV)
    if env_dir:
        return (Path(env_dir) / "heavy.lock").resolve()
    return default_machine_dir() / "heavy.lock"


def status_path_for(lock_path: Path) -> Path:
    return lock_path.with_suffix(".json")


def queue_dir_for(lock_path: Path) -> Path:
    return lock_path.parent / "queue"


def _acl_guidance(directory: Path) -> str:
    if sys.platform.startswith("win"):
        return (
            f"無法建立或存取機器准入共用目錄或鎖檔：{directory}。"
            f"請以系統管理員身分建立目錄並設定 ACL（例如："
            f'mkdir "{directory}" && icacls "{directory}" /grant "*S-1-5-32-545:(OI)(CI)M" /grant "Users:(OI)(CI)M"'
            f"），不可略過鎖定。"
        )
    return (
        f"無法建立或存取機器准入共用目錄或鎖檔：{directory}。"
        f"請以管理員權限建立目錄並開放共用讀寫權限（例如 chmod 1777 或適當群組 ACL），不可略過鎖定。"
    )


def ensure_machine_dir(directory: Path) -> None:
    """確保共用目錄存在且可寫；失敗時明確報錯，絕不靜默改為不鎖。"""
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise MachinePermissionError(f"{_acl_guidance(directory)}（原因：{exc}）") from exc


def _norm_path(path: Path | str) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def _try_lock_fd(fd: int, offset: int = 0) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, offset, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise


def _unlock_fd(fd: int, offset: int = 0) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, offset, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _open_rw_create(path: Path, *, directory_for_error: Optional[Path] = None) -> int:
    ensure_machine_dir(path.parent)
    try:
        return os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    except PermissionError as exc:
        raise MachinePermissionError(
            f"{_acl_guidance(directory_for_error or path.parent)}（開啟 {path} 失敗：{exc}）"
        ) from exc
    except OSError as exc:
        raise MachineAdmissionError(f"無法開啟機器准入檔案 {path}：{exc}") from exc


def _is_lock_held(path: Path, offset: int = 0) -> bool:
    """只透過 OS 鎖檢查檔案是否仍被持有（不看 JSON 或 PID）。"""
    if not path.exists():
        return False
    fd = None
    try:
        try:
            fd = os.open(path, os.O_RDWR)
        except PermissionError as write_err:
            if os.name != "nt":
                raise MachinePermissionError(
                    f"{_acl_guidance(path.parent)}（探測 {path} 失敗：{write_err}）"
                ) from write_err
            try:
                fd = os.open(path, os.O_RDONLY)
            except OSError as read_err:
                raise MachinePermissionError(
                    f"{_acl_guidance(path.parent)}（探測 {path} 失敗：{read_err}）"
                ) from read_err
        if _try_lock_fd(fd, offset=offset):
            _unlock_fd(fd, offset=offset)
            return False
        return True
    except FileNotFoundError:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_json(path: Path, data: dict) -> None:
    try:
        atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    except PermissionError as exc:
        raise MachinePermissionError(f"{_acl_guidance(path.parent)}（寫入 {path} 失敗：{exc}）") from exc


def process_liveness_label(pid: Optional[int], pid_started: Optional[float]) -> str:
    """僅供狀態顯示：檢查 PID 建立時間；跨帳號讀不到建立時間時一律回傳「未知」。"""
    if not pid:
        return "未知"
    if sys.platform.startswith("win"):
        try:
            exists, created = jobs._win_process(int(pid))
        except (OSError, AttributeError):
            return "未知"
        if not exists:
            return "已結束"
        if created is None or pid_started is None:
            return "未知"
        return "存活" if abs(float(created) - float(pid_started)) < 2.0 else "未知"
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return "已結束"
    except PermissionError:
        return "未知"
    except OSError:
        return "未知"
    created = jobs.pid_started(int(pid))
    if created is None or pid_started is None:
        return "未知"
    return "存活" if abs(float(created) - float(pid_started)) < 2.0 else "未知"


@contextmanager
def _queue_lock(queue_dir: Path, wait: float = 30.0):
    """短暫持有的佇列鎖，包住票號分配與票檔發布／上鎖。"""
    ensure_machine_dir(queue_dir)
    q_lock_path = queue_dir / "queue.lock"
    fd = _open_rw_create(q_lock_path, directory_for_error=queue_dir.parent)
    try:
        deadline = time.monotonic() + wait
        while not _try_lock_fd(fd, offset=0):
            if time.monotonic() >= deadline:
                raise MachineAdmissionError("等待機器准入佇列鎖逾時，請稍後重試。")
            time.sleep(0.02)
        try:
            yield
        finally:
            _unlock_fd(fd, offset=0)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _next_seq(queue_dir: Path) -> int:
    seq_file = queue_dir / "seq"
    current = 0
    try:
        current = int(seq_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        current = 0
    for p in queue_dir.glob("wait-*.json"):
        entry = _read_json(p)
        if entry and isinstance(entry.get("seq"), int) and entry["seq"] > current:
            current = entry["seq"]
    nxt = current + 1
    _write_json_raw(seq_file, str(nxt))
    return nxt


def _write_json_raw(path: Path, text: str) -> None:
    try:
        atomic_write_text(path, text)
    except PermissionError as exc:
        raise MachinePermissionError(f"{_acl_guidance(path.parent)}（寫入 {path} 失敗：{exc}）") from exc


def _reap_dead_tickets_locked(queue_dir: Path) -> List[tuple[Path, dict]]:
    """在持有 queue.lock 時清理已失去 OS 鎖的票檔，回傳依 seq 排序的存活票檔。"""
    live: List[tuple[Path, dict]] = []
    for path in sorted(queue_dir.glob("wait-*.json")):
        if not _is_lock_held(path, offset=_TICKET_LOCK_OFFSET):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        entry = _read_json(path)
        if entry is None:
            continue
        live.append((path, entry))
    live.sort(key=lambda item: (item[1].get("seq", 0), item[0].name))
    return live


def _create_and_lock_ticket_locked(
    queue_dir: Path,
    *,
    source: str,
    job_class: str,
    pid: int,
    pid_started: Optional[float],
    machine_id: str,
) -> tuple[int, Path, int, dict]:
    """在 queue.lock 內分配票號、建立票檔、取得票檔 OS 鎖並寫入內容。"""
    seq = _next_seq(queue_dir)
    token = uuid.uuid4().hex[:8]
    wait_path = queue_dir / f"wait-{seq:012d}-{pid}-{token}.json"
    fd = _open_rw_create(wait_path, directory_for_error=queue_dir.parent)
    try:
        if not _try_lock_fd(fd, offset=_TICKET_LOCK_OFFSET):
            raise MachineAdmissionError(f"無法鎖定新建的排隊票檔：{wait_path}")
        entry = {
            "seq": seq,
            "pid": pid,
            "pid_started": pid_started,
            "source": source,
            "class": job_class,
            "machine_id": machine_id,
            "enqueued_at": now_str(),
            "enqueued_ts": time.time(),
        }
        payload = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, payload)
        if hasattr(os, "fsync"):
            try:
                os.fsync(fd)
            except OSError:
                pass
        return seq, wait_path, fd, entry
    except BaseException:
        _unlock_fd(fd, offset=_TICKET_LOCK_OFFSET)
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            wait_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _close_and_remove_ticket(wait_path: Path, fd: Optional[int]) -> Optional[int]:
    if fd is not None:
        _unlock_fd(fd, offset=_TICKET_LOCK_OFFSET)
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        wait_path.unlink(missing_ok=True)
    except OSError:
        pass
    return None


def _windows_parent_map() -> Dict[int, int]:
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD),
            ("usage", wintypes.DWORD),
            ("pid", wintypes.DWORD),
            ("heap", ctypes.c_size_t),
            ("module", wintypes.DWORD),
            ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD),
            ("priority", wintypes.LONG),
            ("flags", wintypes.DWORD),
            ("exe", wintypes.WCHAR * 260),
        ]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]

    parents: Dict[int, int] = {}
    snap = k.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snap == ctypes.c_void_p(-1).value:
        return parents
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(entry)
        found = k.Process32FirstW(snap, ctypes.byref(entry))
        while found:
            parents[int(entry.pid)] = int(entry.parent)
            found = k.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k.CloseHandle(snap)
    return parents


def _posix_parent_pid(pid: int) -> Optional[int]:
    if sys.platform.startswith("linux"):
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            rest = stat_text.rsplit(")", 1)[1].split()
            return int(rest[1])
        except (OSError, ValueError, IndexError):
            return None
    try:
        out = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
        return int(out) if out else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def is_in_process_tree(pid: int, ancestor_pid: int, ancestor_started: Optional[float] = None) -> bool:
    """確認 pid 是否為 ancestor_pid 本身或在其程序樹內的後代。"""
    if not pid or not ancestor_pid:
        return False
    if pid == ancestor_pid:
        if ancestor_started is None:
            return True
        return jobs.pid_matches(ancestor_pid, ancestor_started)

    if sys.platform.startswith("win"):
        parents = _windows_parent_map()
        cur = pid
        seen = {cur}
        while cur in parents:
            parent = parents[cur]
            if parent == ancestor_pid:
                child_created = jobs.pid_started(cur)
                anc_created = jobs.pid_started(ancestor_pid)
                if ancestor_started is not None:
                    if anc_created is None or abs(anc_created - ancestor_started) >= 2.0:
                        return False
                if child_created is not None and anc_created is not None and child_created < anc_created - 2.0:
                    return False
                return True
            if not parent or parent in seen:
                break
            seen.add(parent)
            cur = parent
        return False

    cur = pid
    seen = {cur}
    while True:
        parent = _posix_parent_pid(cur)
        if not parent or parent in seen:
            return False
        if parent == ancestor_pid:
            if ancestor_started is not None:
                anc_created = jobs.pid_started(ancestor_pid)
                if anc_created is not None and abs(anc_created - ancestor_started) >= 2.0:
                    return False
            return True
        seen.add(parent)
        cur = parent


def encode_admission_token(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_admission_token(token: Optional[str]) -> Optional[dict]:
    if not token or not isinstance(token, str):
        return None
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or data.get("v") != 1:
        return None
    required = ("machine_id", "lock_path", "admission_id", "holder_pid")
    if not all(data.get(k) for k in required):
        return None
    return data


def check_nested_admission(lock_path: Optional[Path] = None, token: Optional[str] = None) -> Optional[dict]:
    """檢查 AGORA_MACHINE_ADMISSION 是否有效（同機器、同鎖路徑、准入仍有效、呼叫者在該程序樹內）。"""
    resolved_lock = resolve_lock_path(lock_path)
    raw_token = token if token is not None else os.getenv(ADMISSION_ENV)
    payload = decode_admission_token(raw_token)
    if payload is None:
        return None
    if payload.get("machine_id") != get_machine_id():
        return None
    if _norm_path(payload["lock_path"]) != _norm_path(resolved_lock):
        return None
    if not _is_lock_held(resolved_lock, offset=0):
        return None
    holder = _read_json(status_path_for(resolved_lock))
    if not holder:
        return None
    if holder.get("admission_id") != payload.get("admission_id"):
        return None
    if holder.get("pid") != payload.get("holder_pid"):
        return None
    if not is_in_process_tree(os.getpid(), int(payload["holder_pid"]), payload.get("holder_pid_started")):
        return None
    return payload


def _drain_previous_tree(
    prev_status: Optional[dict],
    *,
    poll_interval: float,
    stop_check: Optional[Callable[[], bool]],
    deadline: Optional[float],
) -> None:
    """若前一任持有者被強殺、殘留 heavy.json，等待其程序樹完全退出後才繼續。"""
    if not prev_status:
        return
    child_pid = prev_status.get("child_pid")
    child_started = prev_status.get("child_pid_started")
    pgid = prev_status.get("pgid")

    def tree_still_active() -> bool:
        if sys.platform.startswith("win"):
            if child_pid and jobs.pid_alive(child_pid, child_started):
                return True
            return False
        if pgid and jobs._posix_group_active(int(pgid)):
            return True
        if child_pid and jobs.pid_alive(child_pid, child_started):
            return True
        return False

    while tree_still_active():
        if stop_check is not None and stop_check():
            raise MachineAdmissionAborted("等待前一工作程序樹清空期間收到中止要求。")
        if deadline is not None and time.monotonic() >= deadline:
            raise MachineQueueTimeout(
                format_timeout_message(prev_status, 0.0),
                holder=prev_status,
                waited_seconds=0.0,
            )
        time.sleep(min(0.05, poll_interval))


def format_holder_brief(holder: Optional[dict]) -> str:
    if not holder:
        return "未知持有者"
    source = holder.get("source") or "未知來源"
    job_class = holder.get("class") or DEFAULT_CLASS
    started_ts = holder.get("started_ts")
    if isinstance(started_ts, (int, float)) and not isinstance(started_ts, bool):
        elapsed = format_duration(max(0.0, time.time() - started_ts))
    else:
        elapsed = "未知"
    return f"來源 {source}、類別 {job_class}、已執行 {elapsed}"


def format_timeout_message(holder: Optional[dict], timeout_seconds: float) -> str:
    limit_str = f"{int(timeout_seconds)} 秒" if timeout_seconds else "預設上限"
    return f"等待機器准入逾時（上限 {limit_str}）；目前持有者：{format_holder_brief(holder)}"


def get_status(lock_path: Optional[Path] = None) -> dict:
    """唯讀查詢目前機器准入的持有者與排隊者。"""
    resolved_lock = resolve_lock_path(lock_path)
    s_path = status_path_for(resolved_lock)
    q_dir = queue_dir_for(resolved_lock)
    held = _is_lock_held(resolved_lock, offset=0)

    holder_out = None
    if held:
        raw_holder = _read_json(s_path) or {}
        started_ts = raw_holder.get("started_ts")
        elapsed = (
            round(max(0.0, time.time() - float(started_ts)), 1)
            if isinstance(started_ts, (int, float)) and not isinstance(started_ts, bool)
            else None
        )
        pid = raw_holder.get("pid")
        pid_started = raw_holder.get("pid_started")
        holder_out = {
            "source": raw_holder.get("source") or "未知",
            "class": raw_holder.get("class") or DEFAULT_CLASS,
            "pid": pid,
            "pid_status": process_liveness_label(pid, pid_started),
            "started_at": raw_holder.get("started_at"),
            "started_ts": started_ts,
            "elapsed_seconds": elapsed,
            "machine_id": raw_holder.get("machine_id") or get_machine_id(),
            "admission_id": raw_holder.get("admission_id"),
        }

    waiters_out: List[dict] = []
    if q_dir.is_dir():
        try:
            with _queue_lock(q_dir, wait=5.0):
                live_waiters = _reap_dead_tickets_locked(q_dir)
        except MachineAdmissionError:
            live_waiters = []
        for idx, (_, entry) in enumerate(live_waiters, start=1):
            enqueued_ts = entry.get("enqueued_ts")
            waited = (
                round(max(0.0, time.time() - float(enqueued_ts)), 1)
                if isinstance(enqueued_ts, (int, float)) and not isinstance(enqueued_ts, bool)
                else None
            )
            pid = entry.get("pid")
            pid_started = entry.get("pid_started")
            waiters_out.append({
                "position": idx,
                "seq": entry.get("seq"),
                "source": entry.get("source") or "未知",
                "class": entry.get("class") or DEFAULT_CLASS,
                "pid": pid,
                "pid_status": process_liveness_label(pid, pid_started),
                "enqueued_at": entry.get("enqueued_at"),
                "enqueued_ts": enqueued_ts,
                "waited_seconds": waited,
            })

    return {
        "machine_id": get_machine_id(),
        "lock_path": str(resolved_lock),
        "held": held,
        "holder": holder_out,
        "waiters": waiters_out,
    }


def format_status_lines(status: dict) -> List[str]:
    lines: List[str] = [f"機器：{status['machine_id']}（鎖檔：{status['lock_path']}）"]
    holder = status.get("holder")
    if status.get("held") and holder:
        elapsed = format_duration(holder["elapsed_seconds"]) if holder.get("elapsed_seconds") is not None else "未知"
        lines.append(
            f"持有者：{holder['source']}｜類別 {holder['class']}｜PID {holder.get('pid') or '未知'}"
            f"（{holder.get('pid_status', '未知')}）｜開始 {holder.get('started_at') or '未知'}｜已執行 {elapsed}"
        )
    elif status.get("held"):
        lines.append("持有者：OS 鎖已被佔用（狀態檔尚未寫入或無法讀取）")
    else:
        lines.append("持有者：無（空閒）")

    waiters = status.get("waiters") or []
    if not waiters:
        lines.append("排隊中：無")
    else:
        lines.append(f"排隊中（共 {len(waiters)} 項）：")
        for w in waiters:
            waited = format_duration(w["waited_seconds"]) if w.get("waited_seconds") is not None else "未知"
            lines.append(
                f"  {w['position']}. [#{w.get('seq')}] {w['source']}｜類別 {w['class']}｜"
                f"PID {w.get('pid') or '未知'}（{w.get('pid_status', '未知')}）｜已等 {waited}"
            )
    return lines


@contextmanager
def acquire_admission(
    *,
    source: str = "agora",
    job_class: str = DEFAULT_CLASS,
    queue_timeout: Optional[float] = None,
    lock_path: Optional[Path] = None,
    stop_check: Optional[Callable[[], bool]] = None,
    on_wait: Optional[Callable[[dict], None]] = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    report_interval: float = DEFAULT_REPORT_INTERVAL,
):
    """取得單機獨占准入（含 FIFO 票檔排隊、巢狀沿用、前任程序樹清空等待），離開時必釋放。"""
    resolved_lock = resolve_lock_path(lock_path)
    ensure_machine_dir(resolved_lock.parent)
    q_dir = queue_dir_for(resolved_lock)
    s_path = status_path_for(resolved_lock)

    nested = check_nested_admission(resolved_lock)
    if nested is not None:
        yield {
            "nested": True,
            "token": os.getenv(ADMISSION_ENV),
            "admission_id": nested.get("admission_id"),
            "lock_path": str(resolved_lock),
            "update_status": lambda **fields: None,
        }
        return

    if stop_check is not None and stop_check():
        raise MachineAdmissionAborted("在排隊前即收到中止要求，未取得機器准入。")

    pid = os.getpid()
    pid_started = jobs.pid_started(pid)
    machine_id = get_machine_id()

    wait_start = time.monotonic()
    deadline = None if (queue_timeout is None or queue_timeout <= 0) else wait_start + float(queue_timeout)

    with _queue_lock(q_dir):
        _reap_dead_tickets_locked(q_dir)
        seq, wait_path, wait_fd, _ = _create_and_lock_ticket_locked(
            q_dir,
            source=source,
            job_class=job_class,
            pid=pid,
            pid_started=pid_started,
            machine_id=machine_id,
        )

    lock_fd: Optional[int] = None
    admission_id = uuid.uuid4().hex
    prev_env = os.getenv(ADMISSION_ENV)
    env_set = False

    try:
        last_report: Optional[float] = None
        last_pos: Optional[int] = None
        while True:
            if stop_check is not None and stop_check():
                raise MachineAdmissionAborted("等待機器准入期間收到中止要求，已退出排隊。")

            now_mono = time.monotonic()
            if deadline is not None and now_mono >= deadline:
                holder = _read_json(s_path) if _is_lock_held(resolved_lock, offset=0) else None
                raise MachineQueueTimeout(
                    format_timeout_message(holder, float(queue_timeout)),
                    holder=holder,
                    waited_seconds=round(now_mono - wait_start, 3),
                )

            acquired = False
            pos = 1
            prev_status = None
            with _queue_lock(q_dir):
                live = _reap_dead_tickets_locked(q_dir)
                wait_paths = [p for p, _ in live]
                pos = (wait_paths.index(wait_path) + 1) if wait_path in wait_paths else 1
                if pos == 1:
                    candidate_fd = _open_rw_create(resolved_lock, directory_for_error=resolved_lock.parent)
                    if _try_lock_fd(candidate_fd, offset=0):
                        lock_fd = candidate_fd
                        prev_status = _read_json(s_path)
                        acquired = True
                    else:
                        try:
                            os.close(candidate_fd)
                        except OSError:
                            pass

            if acquired:
                _drain_previous_tree(
                    prev_status,
                    poll_interval=poll_interval,
                    stop_check=stop_check,
                    deadline=deadline,
                )
                holder_record = {
                    "admission_id": admission_id,
                    "seq": seq,
                    "source": source,
                    "class": job_class,
                    "pid": pid,
                    "pid_started": pid_started,
                    "machine_id": machine_id,
                    "started_at": now_str(),
                    "started_ts": time.time(),
                }
                _write_json(s_path, holder_record)
                with _queue_lock(q_dir):
                    wait_fd = _close_and_remove_ticket(wait_path, wait_fd)
                break

            if on_wait is not None and (
                last_report is None or pos != last_pos or (now_mono - last_report) >= report_interval
            ):
                holder = _read_json(s_path) if _is_lock_held(resolved_lock, offset=0) else None
                on_wait({
                    "position": pos,
                    "seq": seq,
                    "waited_seconds": round(now_mono - wait_start, 1),
                    "holder": holder,
                })
                last_report = now_mono
                last_pos = pos

            sleep_for = poll_interval
            if deadline is not None:
                sleep_for = min(sleep_for, max(0.01, deadline - time.monotonic()))
            time.sleep(sleep_for)

        token_payload = {
            "v": 1,
            "machine_id": machine_id,
            "lock_path": str(resolved_lock),
            "admission_id": admission_id,
            "holder_pid": pid,
            "holder_pid_started": pid_started,
        }
        token_str = encode_admission_token(token_payload)
        os.environ[ADMISSION_ENV] = token_str
        env_set = True

        def update_status(**fields):
            cur = _read_json(s_path) or {}
            if cur.get("admission_id") == admission_id:
                _write_json(s_path, {**cur, **fields})

        yield {
            "nested": False,
            "token": token_str,
            "admission_id": admission_id,
            "seq": seq,
            "lock_path": str(resolved_lock),
            "wait_seconds": round(time.monotonic() - wait_start, 3),
            "update_status": update_status,
        }
    finally:
        if env_set:
            if prev_env is None:
                os.environ.pop(ADMISSION_ENV, None)
            else:
                os.environ[ADMISSION_ENV] = prev_env
        if wait_fd is not None or wait_path.exists():
            try:
                with _queue_lock(q_dir, wait=5.0):
                    wait_fd = _close_and_remove_ticket(wait_path, wait_fd)
            except BaseException:
                wait_fd = _close_and_remove_ticket(wait_path, wait_fd)
        if lock_fd is not None:
            try:
                cur = _read_json(s_path)
                if cur and cur.get("admission_id") == admission_id:
                    s_path.unlink(missing_ok=True)
            except OSError:
                pass
            _unlock_fd(lock_fd, offset=0)
            try:
                os.close(lock_fd)
            except OSError:
                pass


def run_command(
    command: List[str],
    *,
    source: str = "agora",
    job_class: str = DEFAULT_CLASS,
    queue_timeout: Optional[float] = None,
    lock_path: Optional[Path] = None,
) -> int:
    """取得機器准入後以 Job Object / process group 執行命令，整棵程序樹退出後才釋放准入。"""
    if not command:
        raise ValueError("缺少要執行的命令。")

    windows = sys.platform.startswith("win")
    with acquire_admission(
        source=source,
        job_class=job_class,
        queue_timeout=queue_timeout,
        lock_path=lock_path,
    ) as admission:
        env = dict(os.environ)
        env[ADMISSION_ENV] = admission["token"]
        kwargs: dict = {"env": env}
        if windows:
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW | _CREATE_SUSPENDED
            )
            job = jobs._WindowsCheckJob()
        else:
            kwargs["start_new_session"] = True
            job = None

        proc = None
        try:
            proc = subprocess.Popen(command, **kwargs)
            if job is not None:
                try:
                    job.attach_and_resume(proc)
                except BaseException:
                    proc.kill()
                    proc.wait()
                    raise
            admission["update_status"](
                child_pid=proc.pid,
                child_pid_started=jobs.pid_started(proc.pid),
                pgid=proc.pid,
            )
            active = job.active if job is not None else lambda: jobs._posix_group_active(proc.pid)
            while proc.poll() is None or active():
                time.sleep(0.05)
            return int(proc.returncode or 0)
        except BaseException:
            if proc is not None and (proc.poll() is None or (job.active() if job else jobs._posix_group_active(proc.pid))):
                jobs.kill_tree(proc.pid, proc, process_group=not windows, windows_job=job)
            raise
        finally:
            if job is not None:
                job.close()


def register_cli(sub) -> None:
    """註冊 `agora machine` 子指令（run / status）。"""
    p = sub.add_parser("machine", help="單機重負載准入（排隊、執行與狀態查詢）")
    msub = p.add_subparsers(dest="machine_action", required=True)

    mp = msub.add_parser("run", help="取得機器准入後執行命令，整棵程序樹退出後才釋放")
    mp.add_argument("--class", dest="job_class", default=DEFAULT_CLASS, help="工作類別（預設 heavy）")
    mp.add_argument("--source", default="manual", help="來源專案或工具名稱")
    mp.add_argument("--queue-timeout", type=float, default=None, help="排隊等待上限（秒）")
    mp.add_argument("cmd", nargs=argparse.REMAINDER, help="要執行的命令（以 -- 分隔）")

    mp = msub.add_parser("status", help="顯示目前機器准入的持有者與排隊者")
    mp.add_argument("--json", action="store_true")


def run_cli(args) -> None:
    """執行 `agora machine` 子指令。"""
    action = getattr(args, "machine_action", None)
    if action == "status":
        try:
            st = get_status()
        except MachineAdmissionError as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(1)
        if getattr(args, "json", False):
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return
        for line in format_status_lines(st):
            print(line)
        return

    if action == "run":
        cmd = list(getattr(args, "cmd", None) or [])
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            print("請提供要執行的命令，例如：agora machine run --source myproj -- python test.py", file=sys.stderr)
            sys.exit(2)
        q_timeout = getattr(args, "queue_timeout", None)
        if q_timeout is None:
            from agoralib import config

            try:
                root = config.resolve_control_root(config.resolve_root(getattr(args, "workspace", None)))
                q_timeout = config.machine_queue_timeout_seconds(root)
            except Exception:
                q_timeout = config.DEFAULT_MACHINE_QUEUE_TIMEOUT_SECONDS
        try:
            code = run_command(
                cmd,
                source=args.source,
                job_class=args.job_class,
                queue_timeout=q_timeout,
            )
        except MachineAdmissionError as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(1)
        sys.exit(code)

    sys.exit(f"未知的 machine 子指令：{action}")
