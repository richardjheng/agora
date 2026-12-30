"""Start a cooperative background worker and verify its takeover."""

import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agoralib import executables, jobs
from agoralib.atomicfile import atomic_write_text

_OFFER = "AGORA_DETACHED_OFFER"
_POLL = 0.05
_POWERSHELL_CREATE = r"""
$ErrorActionPreference = 'Stop'
$request = [Console]::In.ReadToEnd() | ConvertFrom-Json
$startup = ([wmiclass]'\\.\root\cimv2:Win32_ProcessStartup').CreateInstance()
$startup.ShowWindow = 0
$startup.CreateFlags = 0x09000400  # CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB | CREATE_UNICODE_ENVIRONMENT
$startup.EnvironmentVariables = [string[]]$request.environment
$result = ([wmiclass]'\\.\root\cimv2:Win32_Process').Create(
    [string]$request.command, [string]$request.directory, $startup
)
if ($result.ReturnValue -ne 0) {
    throw "Win32_Process.Create returned $($result.ReturnValue)"
}
[Console]::WriteLine($result.ProcessId)
"""


class DetachError(RuntimeError):
    def __init__(self, reason):
        super().__init__(f"{reason}. Run from a regular terminal and retry.")


class _JobRejected(OSError):
    """The launcher stayed in a Job and has not started the worker."""


@dataclass(frozen=True)
class Takeover:
    pid: int
    pid_started: float
    method: str


def _launch_local(command, environment, *, windows):
    options = {"creationflags": jobs.FLAGS | jobs.BREAKAWAY} if windows else {"start_new_session": True}
    # The launcher reports the worker PID through the offer, not through a terminal pipe.
    return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env=environment, **options)


def _launch_wmi(command, environment, timeout):
    powershell = executables.resolve_windows_system_executable("WindowsPowerShell/v1.0/powershell.exe")
    if powershell is None:
        raise OSError("Windows PowerShell was not found in System32")
    request = json.dumps({
        "command": subprocess.list2cmdline(command),
        "directory": os.getcwd(),
        "environment": [f"{key}={value}" for key, value in environment.items()],
    })
    result = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", _POWERSHELL_CREATE],
        input=request, capture_output=True, text=True, errors="replace", timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode or not result.stdout.strip().isascii() or not result.stdout.strip().isdigit():
        detail = result.stderr.strip() or "Win32_Process.Create did not return a PID"
        raise OSError(detail)


def _pid_started(pid, timeout):
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(errors="replace")
            ticks = int(stat.rsplit(")", 1)[1].split()[19])  # field 22, after pid and comm
            boot = jobs._boot_time()
            return boot + ticks / os.sysconf("SC_CLK_TCK") if boot is not None else None
        except (OSError, ValueError, IndexError):
            return None
    if sys.platform != "darwin":
        return jobs.pid_started(pid)
    # macOS has no /proc. Use the C locale and UTC to make ps's start time comparable.
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True,
        env={**os.environ, "LC_ALL": "C", "TZ": "UTC"}, timeout=timeout,
    )
    if result.returncode:
        return None
    _, month, day, clock, year = result.stdout.split()
    month_number = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split().index(month) + 1
    hour, minute, second = map(int, clock.split(":"))
    return datetime(int(year), month_number, int(day), hour, minute, second, tzinfo=timezone.utc).timestamp()


def _in_caller_job(kernel, pid):
    import ctypes
    from ctypes import wintypes

    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    in_job = wintypes.BOOL()
    if not kernel.IsProcessInJob(kernel.GetCurrentProcess(), None, ctypes.byref(in_job)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not in_job.value:
        return False
    query = kernel.QueryInformationJobObject
    query.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.c_void_p)
    # NULL selects the caller's immediate Job; the list also includes its child Jobs.
    for capacity in (64, 1024, 16384, 262144):
        class ProcessIds(ctypes.Structure):
            _fields_ = [
                ("assigned", wintypes.DWORD),
                ("listed", wintypes.DWORD),
                ("pids", ctypes.c_size_t * capacity),
            ]

        info = ProcessIds()
        if query(None, 3, ctypes.byref(info), ctypes.sizeof(info), None):  # JobObjectBasicProcessIdList
            if info.listed >= info.assigned:
                return pid in info.pids[:info.listed]
        elif ctypes.get_last_error() != 234:  # ERROR_MORE_DATA
            raise ctypes.WinError(ctypes.get_last_error())
    raise OSError("could not obtain a complete process list for the caller's Windows Job")


def _verify_windows_process(pid, started, *, require_no_job=False):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        if code.value != 259:  # STILL_ACTIVE
            raise OSError("worker has already exited")
        if jobs._handle_created(kernel, handle) != started:
            raise OSError("worker creation time could not be verified")
        if require_no_job:
            in_job = wintypes.BOOL()
            if not kernel.IsProcessInJob(handle, None, ctypes.byref(in_job)):
                raise ctypes.WinError(ctypes.get_last_error())
            if in_job.value:
                raise _JobRejected("launcher is still in a Windows Job")
        elif _in_caller_job(kernel, pid):
            raise OSError("worker is still in the caller's Windows Job")
    finally:
        kernel.CloseHandle(handle)


def launch(argv, cwd: Path, stdout: Path, stderr: Path, append=False, env=None, *, timeout=60) -> Takeover:
    """Launch argv with jobs.spawn's I/O and env semantics. The worker must call accept()."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("takeover timeout must be finite and positive")
    deadline = time.monotonic() + timeout
    offer = Path(tempfile.mkdtemp(prefix="agora-detach-"))
    released = False
    try:
        (offer / "pending").touch()
        paths = [str(path.absolute()) for path in (cwd, stdout, stderr)]
        # Python 3.9 on macOS does not share its monotonic clock origin between processes.
        expires_at = time.time() + max(0, deadline - time.monotonic())
        spec = json.dumps([argv, paths, append, str(offer), expires_at, timeout])
        windows = sys.platform == "win32"
        interpreter = sys._base_executable if windows else sys.executable
        command = [
            interpreter, "-I", "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); from agoralib.detach import _bootstrap; _bootstrap()",
            str(Path(__file__).resolve().parents[1]), spec,
        ]
        environment = {**os.environ, "PYTHONUNBUFFERED": "1", **(env or {})}
        method = "breakaway" if windows else "posix"
        try:
            try:
                launcher = _launch_local(command, environment, windows=windows)
            except OSError as exc:
                if windows:
                    raise _JobRejected(str(exc)) from exc
                raise DetachError(f"POSIX launcher failed: {exc}") from exc
            takeover = _wait_for_worker(offer, launcher, method, deadline)
        except _JobRejected as exc:
            method = "wmi"
            (offer / "job-rejected").unlink(missing_ok=True)
            try:
                _launch_wmi([*command, "wmi"], environment, max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired as wmi_error:
                raise DetachError(f"BREAKAWAY failed ({exc}); WMI launch timed out") from wmi_error
            except OSError as wmi_error:
                raise DetachError(f"BREAKAWAY failed ({exc}); WMI launch failed ({wmi_error})") from wmi_error
            takeover = _wait_for_worker(offer, None, method, deadline)
        try:
            (offer / "pending").rename(offer / "release")
        except OSError as exc:
            raise DetachError(f"{method} worker takeover could not be released: {exc}") from exc
        released = True
        return takeover
    finally:
        if not released:
            shutil.rmtree(offer, ignore_errors=True)


def _wait_for_worker(offer, launcher, method, deadline):
    ready = offer / "ready"
    launcher_done = offer / "launcher-done"
    error = offer / "error"
    job_rejected = offer / "job-rejected"
    while (remaining := deadline - time.monotonic()) > 0:
        if ready.exists() and launcher_done.exists():
            try:
                pid, started = json.loads(ready.read_text(encoding="utf-8"))
                if type(pid) is not int or pid <= 0 or not math.isfinite(started):
                    raise ValueError("invalid takeover identity")
                if method in ("breakaway", "wmi"):
                    _verify_windows_process(pid, started)
                elif _pid_started(pid, remaining) != started:
                    raise OSError("worker creation time could not be verified")
                # On the direct path, let the intermediary exit before the worker
                # starts. The worker then survives caller-side process tree cleanup.
                if launcher is not None and launcher.wait(timeout=max(0, deadline - time.monotonic())):
                    raise OSError(f"launcher exited with status {launcher.returncode}")
            except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as exc:
                raise DetachError(f"{method} worker detachment could not be verified: {exc}") from exc
            if time.monotonic() < deadline:
                return Takeover(pid, started, method)
            break
        if error.exists():
            raise DetachError(f"{method} worker launch failed: {error.read_text(encoding='utf-8')}")
        if job_rejected.exists():
            reason = job_rejected.read_text(encoding="utf-8")
            if method == "breakaway":
                raise _JobRejected(reason)
            raise DetachError(f"{method} worker detachment could not be verified: {reason}")
        if launcher is not None and launcher.poll() is not None:
            if error.exists() or launcher_done.exists() or job_rejected.exists():
                continue
            raise DetachError(f"{method} launcher exited before worker takeover (exit {launcher.returncode})")
        time.sleep(min(_POLL, remaining))
    raise DetachError(f"{method} worker takeover timed out")


def accept():
    """Worker entry point. Call after setup and before taking any side effects."""
    payload = os.environ.pop(_OFFER, None)
    if payload is None:
        raise DetachError("worker was not given a takeover offer")
    offer_path, expires_at, timeout = json.loads(payload)
    deadline = time.monotonic() + min(timeout, max(0, expires_at - time.time()))
    offer = Path(offer_path)
    pid = os.getpid()
    try:
        started = _pid_started(pid, max(0, deadline - time.monotonic()))
        if started is None or time.monotonic() >= deadline:
            raise DetachError("worker could not establish its identity before takeover expired")
        atomic_write_text(offer / "ready", json.dumps([pid, started]))
        while offer.is_dir():
            if (offer / "release").exists():
                shutil.rmtree(offer, ignore_errors=True)
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # The caller and worker race for one file. Once either rename wins,
                # a late release cannot revive an expired worker.
                try:
                    (offer / "pending").rename(offer / "expired")
                except FileNotFoundError:
                    if (offer / "release").exists():
                        continue
                break
            time.sleep(min(remaining, _POLL))
    except FileNotFoundError:
        pass  # The caller revoked the offer.
    shutil.rmtree(offer, ignore_errors=True)
    raise DetachError("worker takeover offer expired or was revoked")


def _bootstrap():
    argv, (cwd, stdout, stderr), append, offer_path, expires_at, timeout = json.loads(sys.argv[2])
    deadline = time.monotonic() + min(timeout, max(0, expires_at - time.time()))
    offer = Path(offer_path)
    if not offer.is_dir() or time.monotonic() >= deadline:
        return
    windows = sys.platform == "win32"
    options = {}
    if windows:
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = subprocess.SW_HIDE
        options = {"creationflags": jobs.FLAGS, "startupinfo": startup}
    else:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    proc = None
    handed_over = False
    ready = offer / "ready"
    try:
        if windows and sys.argv[3:] != ["wmi"]:
            # Prove the direct launcher left even enclosing Jobs. WMI starts
            # through a separate provider, whose Jobs are independent of the caller.
            pid = os.getpid()
            _verify_windows_process(pid, _pid_started(pid, 0), require_no_job=True)
        mode = "a" if append else "w"
        with ExitStack() as stack:
            out = stack.enter_context(open(stdout, mode, encoding="utf-8"))
            err = out if stderr == stdout else stack.enter_context(open(stderr, mode, encoding="utf-8"))
            proc = subprocess.Popen(
                argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                env={**os.environ, _OFFER: json.dumps([offer_path, expires_at, timeout])},
                **options,
            )
        while offer.is_dir():
            if ready.exists():
                (offer / "launcher-done").touch()
                handed_over = True
                return
            if proc.poll() is not None:
                raise OSError(f"worker exited during startup (exit {proc.returncode})")
            if time.monotonic() >= deadline:
                break
            time.sleep(_POLL)
    except _JobRejected as exc:
        if offer.is_dir():
            atomic_write_text(offer / "job-rejected", str(exc))
    except (OSError, ValueError) as exc:
        if offer.is_dir():
            atomic_write_text(offer / "error", str(exc))
    finally:
        # After readiness the worker owns its lifetime and waits for release.
        if proc is not None and not handed_over and proc.poll() is None:
            if windows:
                jobs.kill_tree(proc.pid, proc)
            else:
                proc.kill()
                proc.wait()
        if time.monotonic() >= deadline and not handed_over:
            shutil.rmtree(offer, ignore_errors=True)
