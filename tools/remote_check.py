"""Run Agora's unittest checks on a configured Windows SSH host."""

import argparse
import base64
from contextlib import ExitStack, contextmanager
import csv
import datetime
import errno
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid


NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
DISCOVER = ("-m", "unittest", "discover", "-s", "tests")
INFRA_FAILURE = 125
TEST_CODES = {64 + code: code for code in (0, 1, 2, 5)}
HEARTBEAT_SECONDS = 5
LEASE_SECONDS = 30
POLL_SECONDS = 0.25
TASK_START_SECONDS = 20
TASK_STOP_SECONDS = 5
TARGET_LOCK_SECONDS = 60
TARGET_READY_SECONDS = 100
TARGET_UPLOAD_SECONDS = 60
TASK_PREFIX = "agora-remote-check-"
LOGIN_REQUIRED = "測試機需要 Richard 保持登入（螢幕可鎖定）"
READY = b"AGORA_REMOTE_CHECK_READY"
SSH_OPTIONS = (
    "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
    "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=10",
    "-o", "ServerAliveCountMax=3",
)
EXCLUDED = (".venv", "venv", ".agora")
GIT_REPO_ENV = {
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX",
}
BOOTSTRAP = (
    "import json,os,sys; "
    "job=json.loads(sys.stdin.buffer.readline()); "
    "ns={'__name__':'remote_check_bootstrap'}; exec(job['source'],ns); "
    "os._exit(ns['remote_main'](job))"
)


class CheckError(Exception):
    """A verification infrastructure failure."""


class RunCleanupError(CheckError):
    """The run must be retained for the next node-lock owner to clean up."""


class LeaseExpired(CheckError):
    """The interactive launcher has lost its SSH supervisor."""


def load_config(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise CheckError("remote-check.json must contain a JSON object")
    host = data.get("host")
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", host):
        raise CheckError("remote-check.json host must be an SSH alias")
    for key in ("root", "python"):
        value = data.get(key)
        if not isinstance(value, str) or not re.match(r"^[A-Za-z]:[/\\]", value):
            raise CheckError(f"remote-check.json {key} must be an absolute Windows drive path")
        path = PureWindowsPath(value)
        if (not path.name or ".." in path.parts
                or any(ord(char) < 32 or char in '<>:"|?*' for char in value[2:])):
            raise CheckError(f"remote-check.json {key} has an invalid path")
        data[key] = str(path)
    return data


def git(args, cwd, env=None, *, input_data=None, hooks_path=None):
    argv = ["git"]
    if hooks_path is not None:
        argv.extend(("-c", f"core.hooksPath={hooks_path}"))
    result = subprocess.run(
        [*argv, *args], cwd=cwd, env=env, input=input_data,
        stdin=subprocess.DEVNULL if input_data is None else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **NO_WINDOW,
    )
    if result.returncode:
        reason = result.stderr.decode("utf-8", errors="replace").strip()
        raise CheckError(f"git {args[0]} exited with {result.returncode}: {reason}")
    return result.stdout.rstrip(b"\r\n")


def create_bundle(workspace, scratch, run_id):
    """Use an isolated index and a private ref in a temporary bare repository."""
    source_env = {key: value for key, value in os.environ.items() if key not in GIT_REPO_ENV}
    if git(["rev-parse", "--show-prefix"], workspace, source_env):
        raise CheckError("remote check must run at the Git worktree root")
    source_objects = os.fsdecode(git(
        ["rev-parse", "--path-format=absolute", "--git-path", "objects"],
        workspace, source_env,
    ))
    object_format = git(["rev-parse", "--show-object-format"], workspace, source_env).decode("ascii")
    bare = scratch / "snapshot.git"
    git(["init", "--bare", "--quiet", "--template=", f"--object-format={object_format}", str(bare)],
        scratch, source_env)
    object_dir = str(bare / "objects")
    env = dict(
        source_env, GIT_INDEX_FILE=str(scratch / "index"),
        GIT_OBJECT_DIRECTORY=object_dir, GIT_ALTERNATE_OBJECT_DIRECTORIES=source_objects,
        GIT_AUTHOR_NAME="Agora Remote Check", GIT_AUTHOR_EMAIL="agora-check@example.invalid",
        GIT_COMMITTER_NAME="Agora Remote Check", GIT_COMMITTER_EMAIL="agora-check@example.invalid",
    )

    def snapshot_git(args, cwd=workspace, **kwargs):
        return git(args, cwd, env, hooks_path=scratch / "disabled-hooks", **kwargs)

    excluded = [f"**/{name}{suffix}" for name in EXCLUDED for suffix in ("", "/**")]
    included = [".", *(f":(exclude,glob,icase){path}" for path in excluded)]
    staged_additions = git(
        ["diff", "--cached", "--no-renames", "--diff-filter=A", "--name-only", "-z",
         "HEAD", "--", *included],
        workspace, source_env,
    )
    snapshot_git(["read-tree", "HEAD"])
    snapshot_git(["rm", "--quiet", "--cached", "-r", "-f", "--ignore-unmatch", "--",
                  *(f":(glob,icase){path}" for path in excluded)])
    snapshot_git(["add", "--all", "--", *included])
    # A force-added path may be tracked in the real index but ignored by the
    # HEAD-seeded index. Add its current working copy as well.
    added_paths = []
    for path in staged_additions.split(b"\0"):
        if path:
            working_path = workspace / os.fsdecode(path)
            if working_path.is_file() or working_path.is_symlink():
                added_paths.append(path + b"\0")
    if added_paths:
        snapshot_git(["--literal-pathspecs", "add", "--force", "--pathspec-from-file=-", "--pathspec-file-nul"],
                     input_data=b"".join(added_paths))
    tree = snapshot_git(["write-tree"]).decode("ascii")
    commit = snapshot_git(["commit-tree", tree, "--no-gpg-sign", "-m", "Agora remote check snapshot"])
    ref = f"refs/agora-remote-check/{run_id}"
    bundle = scratch / "snapshot.bundle"
    try:
        snapshot_git(["update-ref", ref, commit.decode("ascii")], bare)
        snapshot_git(["bundle", "create", str(bundle), ref], bare)
    finally:
        snapshot_git(["update-ref", "-d", ref], bare)
    return bundle


def ssh_command(config):
    python = config["python"].replace("'", "''")
    bootstrap = BOOTSTRAP.replace("'", "''")
    script = f"& '{python}' -I -u -c '{bootstrap}'; exit $LASTEXITCODE"
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return [
        "ssh", "-T", *SSH_OPTIONS, config["host"],
        "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
        "-EncodedCommand", encoded,
    ]


def forward_output(source, destination, *, log=None, ready=None):
    """Remove the SSH readiness line and stream all other bytes unchanged."""
    if ready is not None:
        for line in source:
            if line.rstrip(b"\r\n") == READY:
                ready.set()
                break
            destination.write(line)
            destination.flush()
    while chunk := source.read1(65536):
        if log is not None:
            log.write(chunk)
            log.flush()
        destination.write(chunk)
        destination.flush()


def send_bundle(config, bundle, run_id, *, timeout=300):
    path = (PureWindowsPath(config["root"]) / "runs" / run_id / "snapshot.bundle").as_posix()
    result = subprocess.run(
        ["scp", "-q", *SSH_OPTIONS, bundle.name, f"{config['host']}:/{path}"],
        cwd=bundle.parent, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        timeout=timeout, **NO_WINDOW,
    )
    if result.returncode:
        raise CheckError(f"scp transfer failed (exit {result.returncode})")


def run_remote(config, bundle, run_id, ids=()):
    job = json.dumps({
        "root": config["root"], "run_id": run_id, "ids": list(ids),
        "source": Path(__file__).read_text(encoding="utf-8"),
    }).encode("ascii")
    proc = subprocess.Popen(
        ssh_command(config), stdin=subprocess.PIPE, stdout=subprocess.PIPE, **NO_WINDOW,
    )
    ready = threading.Event()
    stop = threading.Event()
    write_lock = threading.Lock()
    output_errors = []

    def send(line):
        with write_lock:
            proc.stdin.write(line + b"\n")
            proc.stdin.flush()

    def heartbeat():
        while not stop.wait(HEARTBEAT_SECONDS):
            try:
                send(b"heartbeat")
            except (OSError, ValueError):
                return

    def relay():
        try:
            forward_output(proc.stdout, sys.stdout.buffer, ready=ready)
        except OSError as exc:
            output_errors.append(exc)

    reader = threading.Thread(target=relay, daemon=True)
    sender = threading.Thread(target=heartbeat, daemon=True)
    try:
        deadline = time.monotonic() + TARGET_READY_SECONDS if ids else None
        send(job)
        reader.start()
        sender.start()
        while not ready.wait(0.25):
            if proc.poll() is not None:
                raise CheckError(f"SSH or remote startup failed (exit {proc.returncode})")
            if output_errors:
                raise CheckError(f"forwarding SSH output failed: {output_errors[0]}")
            if deadline is not None and time.monotonic() >= deadline:
                raise CheckError("timed out waiting for the test machine to accept the snapshot")
        send_bundle(config, bundle, run_id, timeout=TARGET_UPLOAD_SECONDS if ids else 300)
        send(b"uploaded")
        while proc.poll() is None:
            if output_errors:
                raise CheckError(f"forwarding SSH output failed: {output_errors[0]}")
            time.sleep(0.25)
        reader.join()
        if output_errors:
            raise CheckError(f"forwarding SSH output failed: {output_errors[0]}")
        if proc.returncode not in TEST_CODES:
            raise CheckError(f"SSH or remote environment failed (exit {proc.returncode}; see remote stderr)")
        return TEST_CODES[proc.returncode]
    finally:
        stop.set()
        # Send EOF first so a live SSH supervisor can cancel and remove its task.
        # Keep the relay active until SSH exits so it can still flush diagnostics.
        if proc.poll() is None:
            try:
                proc.stdin.close()
                proc.wait(timeout=2 * TASK_STOP_SECONDS)
            except (OSError, subprocess.TimeoutExpired):
                if proc.poll() is None:
                    proc.kill()
        proc.wait()
        if sender.ident is not None:
            sender.join()
        proc.stdin.close()
        if reader.ident is not None:
            reader.join()
        proc.stdout.close()


class ClientLease:
    """Expire on EOF or when the controlling SSH client stops sending heartbeats."""

    def __init__(self, stream):
        self.last_seen = time.monotonic()
        self.disconnected = False
        self.uploaded = threading.Event()
        threading.Thread(target=self.read, args=(stream,), daemon=True).start()

    def read(self, stream):
        try:
            for line in stream:
                if line in (b"heartbeat\n", b"uploaded\n"):
                    self.last_seen = time.monotonic()
                if line == b"uploaded\n":
                    self.uploaded.set()
        except OSError:
            pass
        finally:
            self.disconnected = True

    def check(self):
        if self.disconnected or time.monotonic() - self.last_seen >= LEASE_SECONDS:
            raise CheckError("SSH client disconnected or its heartbeat expired")


@contextmanager
def node_lock(root, lease, *, timeout=None):
    import msvcrt

    # Keep this file in place. Windows releases its byte-range lock when the
    # owning handle closes, including when the supervisor process dies.
    with (root / "check.lock").open("a+b") as lock:
        waiting = False
        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            lease.check()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if deadline is not None and time.monotonic() >= deadline:
                    raise CheckError(f"test machine busy: node lock still held after {timeout:g} seconds")
                if not waiting:
                    print("Agora remote check: waiting for the node lock", flush=True)
                    waiting = True
                time.sleep(0.25)
        yield


def terminate_job(kernel, handle):
    import ctypes
    from ctypes import wintypes as win

    terminate = kernel.TerminateJobObject
    terminate.argtypes = (win.HANDLE, win.UINT)
    terminate.restype = win.BOOL
    query = kernel.QueryInformationJobObject
    query.argtypes = (win.HANDLE, ctypes.c_int, ctypes.c_void_p, win.DWORD, ctypes.c_void_p)
    query.restype = win.BOOL
    open_process = kernel.OpenProcess
    open_process.argtypes = (win.DWORD, win.BOOL, win.DWORD)
    open_process.restype = win.HANDLE
    in_job = kernel.IsProcessInJob
    in_job.argtypes = (win.HANDLE, win.HANDLE, ctypes.POINTER(win.BOOL))
    in_job.restype = win.BOOL
    wait = kernel.WaitForSingleObject
    wait.argtypes = (win.HANDLE, win.DWORD)
    wait.restype = win.DWORD
    close = kernel.CloseHandle
    close.argtypes = (win.HANDLE,)
    close.restype = win.BOOL

    capacity = 16
    while True:
        class ProcessIDs(ctypes.Structure):
            _fields_ = [
                ("assigned", win.DWORD), ("listed", win.DWORD),
                ("pids", ctypes.c_size_t * capacity),
            ]

        processes = ProcessIDs()
        if query(handle, 3, ctypes.byref(processes), ctypes.sizeof(processes), None):
            break
        error = ctypes.get_last_error()
        if error not in (122, 234):  # ERROR_INSUFFICIENT_BUFFER, ERROR_MORE_DATA
            raise ctypes.WinError(error)
        capacity = max(processes.assigned, capacity * 2)

    # Job accounting can drop processes before shutdown signals their handles.
    # Keep handles to current members so cleanup waits for actual process exit.
    with ExitStack() as resources:
        members = []
        for pid in processes.pids[:processes.listed]:
            process = open_process(0x00101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
            if not process:
                error = ctypes.get_last_error()
                if error == 87:  # ERROR_INVALID_PARAMETER: the process is gone
                    continue
                raise ctypes.WinError(error)
            resources.callback(close, process)
            belongs = win.BOOL()
            if not in_job(process, handle, ctypes.byref(belongs)):
                raise ctypes.WinError(ctypes.get_last_error())
            if belongs.value:
                members.append(process)
        if not terminate(handle, INFRA_FAILURE):
            raise ctypes.WinError(ctypes.get_last_error())
        deadline = time.monotonic() + TASK_STOP_SECONDS
        for process in members:
            status = wait(process, max(0, int((deadline - time.monotonic()) * 1000)))
            if status == 258:  # WAIT_TIMEOUT
                raise CheckError("timed out waiting for the worker Job to empty")
            if status != 0:
                raise ctypes.WinError(ctypes.get_last_error())


def job_name(run_id):
    return "Global\\" + TASK_PREFIX + run_id


def stop_remaining_job(run_id):
    import ctypes
    from ctypes import wintypes as win

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_job = kernel.OpenJobObjectW
    open_job.argtypes = (win.DWORD, win.BOOL, win.LPCWSTR)
    open_job.restype = win.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (win.HANDLE,)
    close.restype = win.BOOL
    handle = open_job(0x000c, False, job_name(run_id))  # QUERY | TERMINATE
    if not handle:
        error = ctypes.get_last_error()
        if error != 2:  # ERROR_FILE_NOT_FOUND
            raise ctypes.WinError(error)
        return
    try:
        terminate_job(kernel, handle)
    finally:
        close(handle)


@contextmanager
def process_job(name=None):
    """Close the job handle to kill the worker and all its descendants."""
    import ctypes
    from ctypes import wintypes as win

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
            ("flags", win.DWORD), ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t), ("active_processes", win.DWORD),
            ("affinity", ctypes.c_size_t), ("priority", win.DWORD), ("scheduling", win.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("basic", BasicLimits), ("io_counters", ctypes.c_ulonglong * 6),
            ("memory_limits_and_peaks", ctypes.c_size_t * 4),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateJobObjectW
    create.argtypes = (win.LPVOID, win.LPCWSTR)
    create.restype = win.HANDLE
    configure = kernel.SetInformationJobObject
    configure.argtypes = (win.HANDLE, ctypes.c_int, win.LPVOID, win.DWORD)
    assign = kernel.AssignProcessToJobObject
    assign.argtypes = (win.HANDLE, win.HANDLE)
    close = kernel.CloseHandle
    close.argtypes = (win.HANDLE,)
    handle = create(None, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not configure(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())

        def attach(proc):
            # Popen already owns a process handle with the necessary rights.
            if not assign(handle, int(proc._handle)):
                raise ctypes.WinError(ctypes.get_last_error())

        try:
            yield attach
        finally:
            if name is not None:
                terminate_job(kernel, handle)
    finally:
        close(handle)


def prepare_venv(run, checkout, env):
    """Seed a private venv with a cached copy of Python's bundled pip."""
    executable = Path(sys.executable).resolve()
    identity = [str(executable), executable.stat().st_mtime_ns, sys.version]
    digest = hashlib.sha256(json.dumps(identity).encode("utf-8"))
    for name in ("pyproject.toml", "setup.cfg", "setup.py"):
        manifest = checkout / name
        if manifest.is_file():
            digest.update(name.encode("ascii") + b"\0" + hashlib.sha256(manifest.read_bytes()).digest())
    cache = run.parent.parent / "venv-seeds"
    cache.mkdir(exist_ok=True)
    seed = cache / digest.hexdigest()
    hit = seed.is_dir()
    if not hit:
        # Publish only after ensurepip succeeds. A cancelled Job leaves its
        # staging files inside the run, where the supervisor already cleans up.
        staging = run / "venv-seed"
        subprocess.run([sys.executable, "-m", "venv", str(staging)],
                       cwd=checkout, env=env, check=True, **NO_WINDOW)
        packages = staging / "Lib" / "site-packages"
        try:
            packages.rename(seed)
        except FileExistsError:
            if not seed.is_dir():
                raise
    venv = checkout / ".venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)],
                   cwd=checkout, env=env, check=True, **NO_WINDOW)
    shutil.copytree(seed, venv / "Lib" / "site-packages", dirs_exist_ok=True)
    print(f"Agora remote check: venv seed cache {'hit' if hit else 'miss'}", flush=True)
    return venv / "Scripts" / "python.exe"


def remote_worker(run):
    # No commands or descendants can be started before the job is assigned.
    if sys.stdin.buffer.read(1) != b"\x01":
        return INFRA_FAILURE
    root = run.parent.parent
    env = dict(os.environ)
    for key in GIT_REPO_ENV | {"VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "GIT_CONFIG",
                              "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"}:
        env.pop(key, None)
    global_config = root / "test.gitconfig"
    env.update(GIT_CONFIG_GLOBAL=str(global_config), PYTHONUTF8="1", PYTHONUNBUFFERED="1")
    checkout = run / "checkout"
    checkout.mkdir()
    ref = f"refs/agora-remote-check/{run.name}"
    step = "initializing remote Git repository"
    try:
        for key, value in (("user.name", "Agora Remote Check"),
                           ("user.email", "agora-check@example.invalid")):
            git(["config", "--file", str(global_config), key, value], checkout, env)
        git(["init", "--quiet"], checkout, env)
        git(["config", "--local", "core.autocrlf", "false"], checkout, env)
        git(["config", "--local", "core.longpaths", "true"], checkout, env)
        step = "fetching and checking out the snapshot"
        git(["fetch", "--quiet", str(run / "snapshot.bundle"), ref], checkout, env)
        git(["switch", "--quiet", "--detach", "FETCH_HEAD"], checkout, env)
        step = "creating the remote virtual environment"
        python = prepare_venv(run, checkout, env)
        env.update(VIRTUAL_ENV=str(python.parent.parent),
                   PATH=str(python.parent) + os.pathsep + env.get("PATH", ""))
        step = "installing the remote editable package"
        subprocess.run([str(python), "-m", "pip", "install", "-e", "."],
                       cwd=checkout, env=env, check=True, **NO_WINDOW)
        step = "running remote unittest"
        ids = json.loads((run / "ids.json").read_text(encoding="utf-8"))
        args = ("tools/run_unittest.py", "--", *ids) if ids else DISCOVER
        started = time.monotonic()
        code = subprocess.run([str(python), *args], cwd=checkout, env=env,
                              stdin=subprocess.DEVNULL, **NO_WINDOW).returncode
        if ids:
            print(f"Agora remote check: unittest process {time.monotonic() - started:.2f}s", flush=True)
        if code in TEST_CODES.values():
            return 64 + code
        raise CheckError(f"unittest exited abnormally ({code})")
    except (CheckError, OSError, subprocess.SubprocessError) as exc:
        (run / "error.txt").write_text(f"{step}: {exc}", encoding="utf-8")
        return INFRA_FAILURE


def schtasks(*args):
    try:
        result = subprocess.run(
            ["schtasks.exe", *args], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, **NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CheckError(f"schtasks {args[0]} failed: {exc}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).decode("oem", errors="replace").strip()
        raise CheckError(f"schtasks {args[0]} failed ({result.returncode}): {detail}")
    return result.stdout.decode("oem", errors="replace")


def task_start_date():
    """Use the account's date order for a future trigger used only for registration."""
    import ctypes
    from ctypes import wintypes as win

    get_locale = ctypes.WinDLL("kernel32", use_last_error=True).GetLocaleInfoEx
    get_locale.argtypes = (win.LPCWSTR, win.DWORD, win.LPWSTR, ctypes.c_int)
    get_locale.restype = ctypes.c_int
    order = ctypes.create_unicode_buffer(2)
    if not get_locale(None, 0x21, order, len(order)):  # LOCALE_IDATE
        raise ctypes.WinError(ctypes.get_last_error())
    year = datetime.date.today().year + 1
    return f"{year}/01/01" if order.value == "2" else f"01/01/{year}"


def heartbeat_age(path):
    return (time.time_ns() - path.stat().st_mtime_ns) / 10**9


def check_task_lease(run):
    if (run / "cancel").exists():
        raise CheckError("remote check was cancelled by the SSH supervisor")
    try:
        age = heartbeat_age(run / "lease")
    except FileNotFoundError as exc:
        raise LeaseExpired("SSH supervisor heartbeat is missing") from exc
    if age >= LEASE_SECONDS:
        raise LeaseExpired("SSH supervisor heartbeat expired")


def delete_task(run, task):
    deleted = run / "task.deleted"
    if not deleted.exists():
        try:
            schtasks("/delete", "/tn", task, "/f")
        except CheckError:
            if not deleted.exists():
                raise


def launch_worker(run):
    """Run inside the interactive task and publish a result after draining its Job."""
    code = INFRA_FAILURE
    proc = None
    supervisor_lost = False
    started = run / "started"
    try:
        check_task_lease(run)
        started.touch()
        python = (run / "python.txt").read_text(encoding="utf-8")
        with (run / "worker.log").open("wb") as output:
            with process_job(job_name(run.name)) as attach:
                proc = subprocess.Popen(
                    [python, "-I", "-u", str(run / "runner.py"), "--worker", str(run)],
                    stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT,
                    cwd=run, **NO_WINDOW,
                )
                try:
                    attach(proc)
                    check_task_lease(run)
                    proc.stdin.write(b"\x01")
                finally:
                    proc.stdin.close()
                while proc.poll() is None:
                    check_task_lease(run)
                    os.utime(started)
                    time.sleep(POLL_SECONDS)
                code = proc.returncode
    except (CheckError, OSError, subprocess.SubprocessError) as exc:
        supervisor_lost = isinstance(exc, LeaseExpired)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        (run / "error.txt").write_text(f"interactive worker: {exc}", encoding="utf-8")
        code = INFRA_FAILURE
    if code == INFRA_FAILURE:
        stop_remaining_job(run.name)
    if supervisor_lost:
        # SSH may have died before it could unregister the task. Deleting the
        # registration leaves this running launcher free to publish its result.
        try:
            delete_task(run, TASK_PREFIX + run.name)
        except CheckError as exc:
            with (run / "error.txt").open("a", encoding="utf-8") as error:
                error.write(f"\nCould not remove expired task: {exc}")
        else:
            (run / "task.deleted").touch()
    pending = run / "exit.tmp"
    pending.write_text(str(code), encoding="ascii")
    pending.replace(run / "exit.code")


def stop_task(run, task):
    """Request cooperative shutdown, with Task Scheduler and Job cleanup as fallback."""
    result = run / "exit.code"
    try:
        if run.is_dir():
            (run / "cancel").touch()
        started = run / "started"
        deadline = time.monotonic() + TASK_STOP_SECONDS
        while started.exists() and not result.exists() and time.monotonic() < deadline:
            time.sleep(POLL_SECONDS)
    finally:
        end_error = None
        try:
            schtasks("/end", "/tn", task)
        except CheckError as exc:
            # /end can fail when the task has already stopped or never started.
            end_error = exc
        if not result.exists():
            stop_remaining_job(run.name)
            if end_error is not None and (run / "started").exists():
                raise CheckError(f"could not confirm task stopped: {end_error}") from end_error


def run_worker(run, lease, log):
    task = TASK_PREFIX + run.name
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    if not pythonw.is_file():
        raise CheckError(f"interactive task requires {pythonw}")
    (run / "python.txt").write_text(str(python), encoding="utf-8")
    action = subprocess.list2cmdline(
        [str(pythonw), "-I", "-u", str(run / "runner.py"), "--interactive"],
    )
    heartbeat = run / "lease"
    started = run / "started"
    result = run / "exit.code"
    output = run / "worker.log"
    offset = 0
    created = False
    registration_attempted = False
    completed = False
    try:
        lease.check()
        start_date = task_start_date()
        registration_attempted = True
        schtasks("/create", "/tn", task, "/tr", action, "/sc", "once",
                 "/st", "00:00", "/sd", start_date, "/it", "/f")
        created = True
        lease.check()
        heartbeat.touch()
        try:
            schtasks("/run", "/tn", task)
        except CheckError as exc:
            raise CheckError(f"{LOGIN_REQUIRED}: {exc}") from exc
        deadline = time.monotonic() + TASK_START_SECONDS
        read_result = False
        code = None
        while True:
            lease.check()
            os.utime(heartbeat)
            if not read_result and result.exists():
                read_result = True
                try:
                    code = int(result.read_text(encoding="ascii"))
                except ValueError as exc:
                    raise CheckError("invalid interactive worker exit code") from exc
            if output.exists():
                with output.open("rb") as stream:
                    stream.seek(offset)
                    chunk = stream.read(65536)
                if chunk:
                    offset += len(chunk)
                    log.write(chunk)
                    log.flush()
                    sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
                    continue
            if read_result:
                completed = True
                return code
            if started.exists():
                if heartbeat_age(started) >= LEASE_SECONDS:
                    raise CheckError("interactive worker heartbeat expired")
            elif time.monotonic() >= deadline:
                raise CheckError(f"{LOGIN_REQUIRED}: interactive worker did not start")
            time.sleep(POLL_SECONDS)
    finally:
        if registration_attempted:
            try:
                if created and not completed:
                    try:
                        stop_task(run, task)
                    except (CheckError, OSError) as exc:
                        raise RunCleanupError(f"{exc}; retained {run} for cleanup") from exc
            finally:
                try:
                    delete_task(run, task)
                except CheckError as exc:
                    if completed:
                        raise RunCleanupError(f"{exc}; retained {run} for cleanup") from exc
                    print(f"Agora remote check warning: {exc}", file=sys.stderr, flush=True)


def clean_abandoned_tasks(runs):
    """Return run IDs whose scheduled processes could not be safely stopped."""
    try:
        rows = csv.reader(schtasks("/query", "/fo", "CSV", "/nh").splitlines())
        tasks = {row[0] for row in rows if row and
                 re.fullmatch(r"\\?" + TASK_PREFIX + r"[0-9a-f]{32}", row[0])}
    except (CheckError, csv.Error) as exc:
        print(f"Agora remote check warning: could not list abandoned tasks: {exc}", file=sys.stderr, flush=True)
        # Any run that reached task registration must be retained.
        return {run.name for run in runs.iterdir() if (run / "python.txt").is_file()}
    retained = set()
    for task in sorted(tasks):
        run = runs / task[-32:]
        try:
            try:
                if not (run / "exit.code").exists():
                    stop_task(run, task)
            finally:
                delete_task(run, task)
        except (CheckError, OSError) as exc:
            retained.add(run.name)
            print(f"Agora remote check warning: could not clean abandoned task {task}: {exc}",
                  file=sys.stderr, flush=True)
    registered = {task[-32:] for task in tasks}
    for run in runs.iterdir():
        if (re.fullmatch(r"[0-9a-f]{32}", run.name) and run.name not in registered
                and (run / "python.txt").is_file() and not (run / "exit.code").exists()):
            try:
                (run / "cancel").touch()
                stop_remaining_job(run.name)
            except (CheckError, OSError) as exc:
                retained.add(run.name)
                print(f"Agora remote check warning: could not stop abandoned worker {run}: {exc}",
                      file=sys.stderr, flush=True)
    return retained


def retry_readonly_remove(operation, path, exc_info):
    error = exc_info[1]
    if (os.name != "nt" or not isinstance(error, PermissionError)
            or operation not in (os.unlink, os.rmdir)):
        raise error
    entry = os.lstat(path)
    # Never change attributes through a link or junction.
    if (entry.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or entry.st_mode & stat.S_IWRITE):
        raise error
    os.chmod(path, stat.S_IWRITE)
    operation(path)


def remove_run(run):
    # OpenSSH's SFTP handler or a just-terminated job may still hold files briefly.
    for retry in range(20):
        try:
            shutil.rmtree(run, onerror=retry_readonly_remove)
            return
        except FileNotFoundError:
            if not run.exists():
                return
            if retry == 19:
                raise
        except PermissionError:
            if retry == 19:
                raise
        time.sleep(0.25)


def remote_main(job):
    lease = ClientLease(sys.stdin.buffer)
    root = Path(job["root"])
    run_id = job["run_id"]
    try:
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise CheckError("invalid remote run ID")
        ids = job.get("ids", [])
        if not isinstance(ids, list) or any(not valid_test_name(name) for name in ids):
            raise CheckError("invalid unittest module or test ID")
        root.mkdir(parents=True, exist_ok=True)
        with node_lock(root, lease, timeout=TARGET_LOCK_SECONDS if ids else None):
            runs = root / "runs"
            logs = root / "logs"
            runs.mkdir(exist_ok=True)
            logs.mkdir(exist_ok=True)
            retained = clean_abandoned_tasks(runs)
            for abandoned in runs.iterdir():
                if (re.fullmatch(r"[0-9a-f]{32}", abandoned.name)
                        and abandoned.name not in retained and abandoned.is_dir()):
                    try:
                        remove_run(abandoned)
                    except OSError as exc:
                        print(f"Agora remote check warning: could not remove abandoned run {abandoned}: {exc}",
                              file=sys.stderr, flush=True)
            run = runs / run_id
            run.mkdir()
            remove_current = True
            try:
                (run / "runner.py").write_text(job["source"], encoding="utf-8")
                (run / "ids.json").write_text(json.dumps(ids), encoding="utf-8")
                print(READY.decode("ascii"), flush=True)
                while not lease.uploaded.wait(0.25):
                    lease.check()
                lease.check()
                with (logs / f"{time.time_ns()}-{run_id}.log").open("wb") as log:
                    try:
                        code = run_worker(run, lease, log)
                        if code not in TEST_CODES:
                            error = run / "error.txt"
                            detail = (error.read_text(encoding="utf-8") if error.is_file()
                                      else f"remote worker exited with {code}")
                            raise CheckError(detail)
                    except (CheckError, OSError) as exc:
                        log.write(f"\nAgora remote check: {exc}\n".encode("utf-8"))
                        raise
                return code
            except RunCleanupError:
                remove_current = False
                raise
            finally:
                if remove_current:
                    try:
                        remove_run(run)
                    except OSError as exc:
                        raise CheckError(f"could not remove current run {run}: {exc}") from exc
                history = sorted(logs.glob("[0-9]*-????????????????????????????????.log"))
                for expired in history[:-5]:
                    expired.unlink()
    except (CheckError, OSError) as exc:
        print(f"Agora remote check: {exc}", file=sys.stderr, flush=True)
        return INFRA_FAILURE


def valid_test_name(name):
    return isinstance(name, str) and all(part.isidentifier() for part in name.split("."))


def main(config_path=None, *, ids=()):
    try:
        started = time.monotonic()
        if any(not valid_test_name(name) for name in ids):
            raise CheckError("expected dotted unittest module names or test IDs")
        if config_path is None:
            config_path = Path.home() / ".agora" / "remote-check.json"
        config = load_config(config_path)
        if config is None:
            if ids:
                raise CheckError("targeted unittest requires ~/.agora/remote-check.json")
            print("Agora remote check: no remote-check.json; running unittest locally", flush=True)
            return subprocess.run([sys.executable, *DISCOVER], **NO_WINDOW).returncode
        run_id = uuid.uuid4().hex
        with tempfile.TemporaryDirectory(prefix="agora-remote-check-") as directory:
            bundle = create_bundle(Path.cwd(), Path(directory), run_id)
            code = run_remote(config, bundle, run_id, ids)
        if ids:
            print(f"Agora remote check: end-to-end {time.monotonic() - started:.2f}s", flush=True)
        return code
    except (CheckError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Agora remote check infrastructure error: {exc}", file=sys.stderr, flush=True)
        return INFRA_FAILURE


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        sys.exit(remote_worker(Path(sys.argv[2])))
    if sys.argv[1:] == ["--interactive"]:
        launch_worker(Path(__file__).resolve().parent)
        sys.exit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", nargs="+", default=(), metavar="ID",
                        help="run only the given unittest module names or test IDs")
    sys.exit(main(ids=parser.parse_args().ids))
