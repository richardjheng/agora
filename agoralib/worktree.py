"""Dispatch-owned Git resources. Dispatches and finalize never auto-merge;
merging is executed only by `agora merge` when explicitly requested by the user.

The manifest lives in the controller, independently of a thread's latest relay.
Checks fail closed; failed checks leave the branch and worktree for review.
"""

import copy
import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import venv
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path

from agoralib import checkqueue, checksummary, config, jobs, parties, quota, snapshot

try:
    import tomllib
except ImportError:  # Python 3.9 and 3.10
    tomllib = None

CONTROL_ENV = "AGORA_CONTROL_ROOT"
WORK_ENV = "AGORA_WORKTREE"
DISPATCH_ENV = "AGORA_DISPATCH_ID"
MANIFEST_ENV = "AGORA_DISPATCH_MANIFEST"
RECORD_ENV = "AGORA_CHECK_RECORD"
INTEGRATION_CHECK_ENV = "AGORA_INTEGRATION_CHECK"
FIELDS = ("dispatch_id", "source_branch", "base_sha", "branch", "branch_naming_version", "initial_worker",
          "worktree", "control_root", "manifest", "commit_message", "check_result", "check_failure_summary",
          "commit_sha", "commit_status", "environment_status", "baseline_comparison", "baseline_classification",
          "preexisting_approval", "merge_record", "cleanup_record", "report_draft",
          "recovery_command", "check_priority")
AI_BRANCH_PREFIX = {"claude": "claude", "codex": "codex", "antigravity": "agy", "agy": "agy"}
BRANCH_PREFIXES = ("claude", "codex", "agy")
BRANCH_NAMING_VERSION = 2
SLUG_MAX_LEN = 30
SHORT_ID_LEN = 7
_SLUG_DISALLOWED_RE = re.compile(r"[^A-Za-z0-9\u3400-\u4dbf\u4e00-\u9fff]+")
_SLUG_VALID_RE = re.compile(r"[A-Za-z0-9\u3400-\u4dbf\u4e00-\u9fff]+(?:-[A-Za-z0-9\u3400-\u4dbf\u4e00-\u9fff]+)*")


_PROJECT_DECLARATIONS = ("pyproject.toml", "setup.py", "setup.cfg")
_TRANSIENT_PIP_ERROR = re.compile(
    r"winerror\s*32\b|being used by another process|file is in use|sharing violation|另一個程序正在使用|"
    r"timed?\s*out|ReadTimeout|ConnectTimeout|connection (?:was )?(?:reset|aborted)|"
    r"ConnectionResetError|WinError\s*10054\b|"
    r"\bHTTP(?:/\d(?:\.\d)?)?(?:\s+(?:error|status(?: code)?))?[: ]+5\d\d\b|"
    r"\b5\d\d\s+(?:Server Error|Bad Gateway|Service Unavailable|Gateway Timeout)\b|"
    r"\btoo many 5\d\d(?: error)? responses\b|"
    r"Content-Type:\s*Unknown\b",
    re.IGNORECASE,
)


class WorktreeError(RuntimeError):
    pass


def git_environment(env, roots):
    """Trust only the task's two repositories in child processes, never globally."""
    env = dict(env)
    count = int(env.get("GIT_CONFIG_COUNT", "0"))
    existing = {env.get(f"GIT_CONFIG_VALUE_{i}") for i in range(count)
                if env.get(f"GIT_CONFIG_KEY_{i}") == "safe.directory"}
    for root in roots:
        path = Path(root).resolve().as_posix()
        if path not in existing:
            env[f"GIT_CONFIG_KEY_{count}"] = "safe.directory"
            env[f"GIT_CONFIG_VALUE_{count}"] = path
            existing.add(path)
            count += 1
    env["GIT_CONFIG_COUNT"] = str(count)
    return env


def git(root, *args):
    env = dict(os.environ)
    task_roots = [env.get(CONTROL_ENV), env.get(WORK_ENV)]
    if all(task_roots) and Path(root).resolve() in [Path(p).resolve() for p in task_roots]:
        env = git_environment(env, task_roots)
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=300, env=env, **quota.NO_WINDOW)
    if proc.returncode:
        raise WorktreeError(f"git {' '.join(args[:2])}: {(proc.stderr or proc.stdout).strip()[:500]}")
    return proc.stdout if "-z" in args else proc.stdout.strip()


def _literal_path(value):
    return not any(char in value for char in "*?[")


def _check_secret_path(name, allowed):
    pattern = next((pattern for part in name.split("/") for pattern in snapshot.SECRET_PATTERNS
                    if fnmatch.fnmatchcase(part, pattern)), None)
    template = (name in allowed and _literal_path(name)
                and name.rsplit("/", 1)[-1].endswith((".example", ".sample", ".template", ".dist")))
    if pattern and not template:
        raise WorktreeError(f"{name} 符合機密檔規則（{pattern}），Agora 不代為提交")


def scope_patterns(values):
    result = []
    for value in values or []:
        for item in re.split(r"[,\r\n]", value):
            item = item.strip().replace("\\", "/")
            if not item:
                continue
            if item.startswith(("/", ":")) or ":" in item or ".." in item.split("/"):
                raise WorktreeError(f"無效的允許範圍：{item}")
            item = item.rstrip("/")
            if item not in result:
                result.append(item)
    if not result:
        raise WorktreeError("分派必須用 --allow <相對路徑或 glob> 明列允許修改範圍（可重複）。")
    for item in result:
        if _literal_path(item):
            _check_secret_path(item, result)
    return result


def extend_scope(meta, values, reason, by, at=""):
    """Validate and merge additional allowed_paths, record audit entry, and invalidate prior check."""
    reason = (reason or "").strip()
    if not reason:
        raise WorktreeError("擴大範圍（--allow）時必須用 --reason 記錄理由")
    incoming = scope_patterns(values)
    existing = list(meta.get("allowed_paths") or [])
    added = [item for item in incoming if item not in existing]
    if not added:
        return []
    meta["allowed_paths"] = existing + added
    meta.setdefault("scope_extensions", []).append({
        "paths": added,
        "reason": reason,
        "at": at,
        "by": by,
    })
    meta["check_result"] = None
    meta["checked_tree"] = None
    meta.pop("check_failure_summary", None)
    meta.pop("preexisting_approval", None)
    meta.pop("baseline_comparison", None)
    meta.pop("baseline_classification", None)
    meta.pop("report_draft", None)
    meta.pop("recovery_command", None)
    meta["commit_status"] = "pending"
    return added


def save(meta):
    path = Path(meta["manifest"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def branch_prefix(worker):
    key = (worker or "").strip().lower()
    prefix = AI_BRANCH_PREFIX.get(key)
    if not prefix:
        raise WorktreeError(f"無效的分派 AI 名稱：{worker}")
    return prefix


def branch_slug(text):
    """Sanitize a title or --name into a Git branch slug (CJK + ASCII alnum, max 30 chars, fallback 'task')."""
    raw = (text or "").strip()
    slug = _SLUG_DISALLOWED_RE.sub("-", raw).strip("-")
    if len(slug) > SLUG_MAX_LEN:
        slug = slug[:SLUG_MAX_LEN].rstrip("-")
    return slug or "task"


def build_branch_name(root, dispatch_id, worker, title=None, name=None):
    """Construct `<ai>/<slug>-<short_id>`, extending ID on collision and validating with git check-ref-format."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", dispatch_id or ""):
        raise WorktreeError("無效的 dispatch ID")
    prefix = branch_prefix(worker)
    raw_slug = name if name is not None else title
    slug = branch_slug(raw_slug)
    existing = set(git(root, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines())
    if f"refs/heads/{prefix}" in existing:
        raise WorktreeError(f"既有分支 {prefix} 與命名空間 {prefix}/ 衝突，無法建立分支")
    min_len = min(SHORT_ID_LEN, len(dispatch_id))
    chosen = None
    for length in range(min_len, len(dispatch_id) + 1):
        candidate = f"{prefix}/{slug}-{dispatch_id[:length]}"
        full_ref = f"refs/heads/{candidate}"
        if full_ref in existing or any(ref.startswith(full_ref + "/") for ref in existing):
            continue
        chosen = candidate
        break
    if not chosen:
        raise WorktreeError(f"分派資源已存在，不覆蓋：{prefix}/{slug}-{dispatch_id}")
    try:
        git(root, "check-ref-format", "--branch", chosen)
    except WorktreeError as exc:
        raise WorktreeError(f"無效的 branch 名稱（{chosen}）：{exc}") from exc
    return chosen


def is_valid_dispatch_branch(branch, dispatch_id, naming_version=None, initial_worker=None):
    """Verify branch matches either legacy `agora/<full_id>` or new `<ai>/<slug>-<id_prefix>`."""
    if not isinstance(branch, str) or not branch or not isinstance(dispatch_id, str):
        return False
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", dispatch_id):
        return False
    if branch == f"agora/{dispatch_id}":
        return naming_version in (None, 1)
    if naming_version not in (None, BRANCH_NAMING_VERSION):
        return False
    parts = branch.split("/")
    if len(parts) != 2:
        return False
    prefix, rest = parts
    if prefix not in BRANCH_PREFIXES:
        return False
    if initial_worker:
        expected = AI_BRANCH_PREFIX.get(str(initial_worker).strip().lower())
        if not expected or prefix != expected:
            return False
    min_len = min(SHORT_ID_LEN, len(dispatch_id))
    for length in range(min_len, len(dispatch_id) + 1):
        suffix = "-" + dispatch_id[:length]
        if rest.endswith(suffix):
            slug = rest[:-len(suffix)]
            if slug and len(slug) <= SLUG_MAX_LEN and _SLUG_VALID_RE.fullmatch(slug):
                return True
    return False


def validate_branch_ownership(meta):
    """Ensure meta['branch'] matches persisted manifest and conforms to dispatch ownership rules."""
    dispatch_id = meta.get("dispatch_id")
    branch = meta.get("branch")
    manifest_path = meta.get("manifest")
    if manifest_path and Path(manifest_path).is_file():
        try:
            disk = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise WorktreeError(f"無法讀取分派 manifest：{exc}") from exc
        if disk.get("branch") != branch or disk.get("dispatch_id") != dispatch_id:
            raise WorktreeError("dispatch 與 branch 不符")
        if disk.get("initial_worker") and meta.get("initial_worker") and disk.get("initial_worker") != meta.get("initial_worker"):
            raise WorktreeError("dispatch 與 branch 不符")
    if not is_valid_dispatch_branch(
        branch,
        dispatch_id,
        naming_version=meta.get("branch_naming_version"),
        initial_worker=meta.get("initial_worker"),
    ):
        raise WorktreeError("dispatch 與 branch 不符")


def normalize_build_outputs(values):
    """Validate safe relative build-output directory paths recorded in manifest."""
    if not values:
        return []
    if isinstance(values, str):
        values = [values]
    result = []
    for raw in values:
        if not isinstance(raw, str):
            continue
        item = raw.strip().replace("\\", "/").strip("/")
        if not item or item in (".", ".."):
            continue
        parts = item.split("/")
        if (item.startswith(("/", ":")) or ":" in item or ".." in parts
                or any(p in ("", ".", ".git", ".agora") for p in parts)
                or any(ch in item for ch in "*?[")):
            continue
        if item not in result:
            result.append(item)
    return result


def prepare(root, dispatch_id, allowed, thread, *, worker=None, title=None, name=None, build_outputs=None):
    root = root.resolve()
    allowed = scope_patterns(allowed)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", dispatch_id):
        raise WorktreeError("無效的 dispatch ID")
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise WorktreeError("分派工作區必須是 Git repository 根目錄。")
    try:
        source = git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    except WorktreeError as exc:
        raise WorktreeError("detached HEAD：無法分派。") from exc
    if not source:
        raise WorktreeError("detached HEAD：無法分派。")
    base = git(root, "rev-parse", "HEAD")
    if worker is not None:
        branch = build_branch_name(root, dispatch_id, worker, title=title, name=name)
        naming_version = BRANCH_NAMING_VERSION
        initial_worker = "antigravity" if str(worker).strip().lower() == "agy" else str(worker).strip().lower()
    else:
        branch = f"agora/{dispatch_id}"
        naming_version = 1
        initial_worker = None
        refs = git(root, "for-each-ref", "--format=%(refname)", f"refs/heads/{branch}").splitlines()
        if f"refs/heads/{branch}" in refs:
            raise WorktreeError(f"分派資源已存在，不覆蓋：{branch}")
    target = root / ".agora" / "worktrees" / dispatch_id
    control = thread / "dispatches" / dispatch_id
    if target.exists() or target.is_symlink() or control.exists():
        raise WorktreeError(f"分派資源已存在，不覆蓋：{branch} / {target} / {control}")
    dirty = bool(git(root, "status", "--porcelain"))
    meta = dict(dispatch_id=dispatch_id, source_branch=source, base_sha=base, branch=branch,
                branch_naming_version=naming_version, initial_worker=initial_worker,
                worktree=str(target), control_root=str(root), thread=str(thread.resolve()),
                allowed_paths=allowed, source_dirty=dirty, manifest=str(control / "manifest.json"),
                commit_message=str(control / "commit-message.md"), check_result=None,
                commit_sha=None, commit_status="pending", environment_status="pending")
    outputs = normalize_build_outputs(build_outputs)
    if outputs:
        meta["build_outputs"] = outputs
    control.mkdir(parents=True, exist_ok=False)
    save(meta)
    try:
        git(root, "worktree", "add", "-b", branch, str(target), base)
    except BaseException as exc:
        meta.update(commit_status="setup_failed", error=str(exc))
        save(meta)
        raise
    return meta


def load(relay):
    try:
        meta = json.loads(Path(relay["manifest"]).read_text(encoding="utf-8"))
    except (KeyError, OSError, ValueError) as exc:
        raise WorktreeError(f"無法讀取分派 manifest：{exc}") from exc
    for key in ("dispatch_id", "branch", "base_sha", "worktree", "control_root", "manifest", "commit_message", "allowed_paths"):
        if meta.get(key) != relay.get(key):
            raise WorktreeError(f"分派 metadata 不符：{key}")
    return meta


def validate(meta):
    root = Path(meta["control_root"]).resolve()
    target = Path(meta["worktree"]).resolve()
    if target != root / ".agora" / "worktrees" / meta["dispatch_id"]:
        raise WorktreeError("worktree 位置不符")
    validate_branch_ownership(meta)
    if Path(git(target, "rev-parse", "--show-toplevel")).resolve() != target:
        raise WorktreeError("Git worktree 根目錄不符")
    if git(target, "symbolic-ref", "--quiet", "--short", "HEAD") != meta["branch"]:
        raise WorktreeError("worktree branch 不符")
    if git(target, "rev-parse", "--git-common-dir") != git(root, "rev-parse", "--git-common-dir"):
        # --git-common-dir may be relative in the main checkout.
        def common(p):
            return (p / git(p, "rev-parse", "--git-common-dir")).resolve()
        if common(target) != common(root):
            raise WorktreeError("worktree repository 不符")
    expected = meta.get("commit_sha") or meta["base_sha"]
    if git(target, "rev-parse", "HEAD") != expected:
        raise WorktreeError("HEAD 已改變，拒絕提交未核對的歷史")
    return target


def python_path(target):
    return target / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def environment(meta):
    target = Path(meta["worktree"])
    env = dict(os.environ)
    for key in ("PYTHONPATH", "PYTHONHOME", "AGORA_JOB"):
        env.pop(key, None)
    env.update(VIRTUAL_ENV=str(target / ".venv"), PYTHONNOUSERSITE="1",
               PATH=str(python_path(target).parent) + os.pathsep + env.get("PATH", ""),
               AGORA_WORKSPACE=str(target), **{CONTROL_ENV: meta["control_root"], WORK_ENV: str(target),
                                              DISPATCH_ENV: meta["dispatch_id"], MANIFEST_ENV: meta["manifest"]})
    return git_environment(env, (meta["control_root"], target))


def project_environment(env):
    """Keep the project runtime environment and withhold controller state from project code."""
    controller_keys = (RECORD_ENV, parties.LOCKED_ENV, MANIFEST_ENV, CONTROL_ENV, DISPATCH_ENV,
                       jobs.JOB_ENV, INTEGRATION_CHECK_ENV, checkqueue.INTEGRATION_CONTEXT_ENV, quota.PROBE_ENV)
    return {key: value for key, value in env.items() if key not in controller_keys}


@contextmanager
def environment_lock(meta):
    """Serialize setup, rebuild and Agora commands using the same dispatch venv."""
    target = validate(meta)
    lock_key = Path(meta["manifest"]).with_name("environment.json")
    with ExitStack() as stack:
        try:
            stack.enter_context(config._config_lock(lock_key, timeout=0))
        except ValueError as exc:
            raise WorktreeError("分派 .venv 正由另一個 Agora 程序使用，請稍後重試。") from exc
        meta.update(load(meta))
        yield target


def _environment_note(meta, message):
    log = Path(meta["manifest"]).with_name("environment.log")
    with log.open("a", encoding="utf-8") as stream:
        print(f"[{datetime.now().isoformat(timespec='seconds')}] {message}", file=stream)
    print(message, flush=True)


def _dependency_hashes(target):
    files = [target / name for name in _PROJECT_DECLARATIONS]
    default_requirements = [target / "requirements.txt", target / "requirements-dev.txt"]
    files.extend(default_requirements)
    files.extend(path for path in sorted(target.glob("requirements*.txt"))
                 if path not in default_requirements)
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in files if path.is_file()}


def _dependencies_changed(meta, target, hashes):
    if "dependency_hashes" in meta:
        return meta["dependency_hashes"] != hashes
    # Legacy dispatches installed at creation. Check against the dispatch base
    # until an actual reinstall can supply the manifest's first fingerprint.
    paths = [*(f":(top,literal){name}" for name in _PROJECT_DECLARATIONS),
             ":(top,glob)requirements*.txt"]
    if git(target, "diff", "--name-only", meta["base_sha"], "--", *paths):
        return True
    if not hashes:
        return False
    base_files = git(target, "ls-tree", "--name-only", "-z", meta["base_sha"]).split("\0")
    return bool(hashes.keys() - set(base_files))


def _editable_requirement(meta, target):
    path = target / "pyproject.toml"
    if not path.is_file():
        return "."
    if tomllib is None:
        _environment_note(meta, "目前的 Python 缺少 tomllib，這次以 editable 模式安裝基本專案，略過 dev／test／tests extras。")
        return "."
    try:
        with path.open("rb") as stream:
            extras = tomllib.load(stream).get("project", {}).get("optional-dependencies", {})
    except ValueError as exc:
        raise WorktreeError(f"無法解析 pyproject.toml：{exc}") from exc
    names = [name for name in ("dev", "test", "tests") if name in extras]
    return f".[{','.join(names)}]" if names else "."


def _install_dependencies(meta, target, hashes):
    pip = [str(python_path(target)), "-m", "pip", "install"]
    specs = [["-r", name] for name in hashes if name not in _PROJECT_DECLARATIONS]
    if any(name in hashes for name in _PROJECT_DECLARATIONS):
        specs.append(["-e", _editable_requirement(meta, target)])
    if not specs:
        return
    try:
        delay = float(os.getenv("AGORA_PIP_RETRY_DELAY", "2"))
        if not math.isfinite(delay) or delay < 0:
            raise ValueError
    except ValueError as exc:
        raise WorktreeError("AGORA_PIP_RETRY_DELAY 須為非負且有限的秒數。") from exc
    env = project_environment(environment(meta))
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    for spec in specs:
        _run_pip(meta, target, pip + spec, env, delay)


def _run_pip(meta, target, command, env, delay):
    retries = 3
    for attempt in range(retries + 1):
        try:
            proc = subprocess.run(command, cwd=target, env=env, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=600, **quota.NO_WINDOW)
            if proc.returncode == 0:
                return
            output = proc.stdout + proc.stderr
            transient = _TRANSIENT_PIP_ERROR.search(output) is not None
        except (OSError, subprocess.TimeoutExpired) as exc:
            output = str(exc)
            transient = isinstance(exc, subprocess.TimeoutExpired) or getattr(exc, "winerror", None) == 32
        if not transient or attempt == retries:
            raise WorktreeError(f"依賴安裝失敗：{output[-2000:]}")
        wait = delay * (attempt + 1)
        _environment_note(meta, f"pip install {' '.join(command[4:])} 遇到暫時性錯誤，"
                                f"等待 {wait:g} 秒後重試（{attempt + 1}/{retries}）。")
        time.sleep(wait)


def _venv_location(target):
    path = target / ".venv"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if (not stat.S_ISDIR(info.st_mode) or path.resolve() != path
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise WorktreeError("分派 .venv 必須是 worktree 內的實體目錄。")
    return path


def _remove_failed_venv(path):
    # EnvBuilder copies the interpreter by default. On Linux an executable in
    # use can be unlinked, so check for a running copy before deleting it.
    if sys.platform.startswith("linux"):
        for executable in Path("/proc").glob("[0-9]*/exe"):
            try:
                running = executable.readlink()
            except OSError:
                continue  # Process exited or isn't visible to this user.
            if path in running.parents:
                raise WorktreeError(f"分派 .venv 正被程序 {executable.parent.name} 使用，請結束後再續跑。")
    try:
        shutil.rmtree(path)
    except OSError as exc:
        raise WorktreeError(f"無法刪除分派 .venv，請確認使用此環境的程序已結束：{exc}") from exc


def ensure_environment(meta, target, *, refresh=False, recover=False):
    """Verify or install while the caller holds the dispatch environment lock."""
    status = meta.get("environment_status")
    install = status in ("pending", "failed")
    if install and not recover:
        raise WorktreeError("分派環境尚未就緒，請用 agora assign --resume 重新建立。")
    egg_before = {p.name for p in target.glob("*.egg-info")}
    changed = False
    try:
        path = _venv_location(target)
        hashes = _dependency_hashes(target) if install or refresh else None
        if install:
            if path.exists():
                if status != "failed":
                    raise WorktreeError(".venv 已存在，拒絕覆用未驗證的環境")
                _remove_failed_venv(path)
            venv.EnvBuilder(with_pip=True).create(path)
        elif refresh and _dependencies_changed(meta, target, hashes):
            _environment_note(meta, "依賴宣告已變更，重新安裝並驗證分派環境。")
            install = True
        if install:
            _install_dependencies(meta, target, hashes)
        verify_environment(meta)
        if install:
            if _dependency_hashes(target) != hashes:
                raise WorktreeError("安裝期間依賴宣告已變更，請續跑以重建環境。")
            meta.update(environment_status="ready", dependency_hashes=hashes)
            meta.pop("error", None)
            changed = True
    except BaseException as exc:
        meta.update(environment_status="failed", error=str(exc))
        changed = True
        raise
    finally:
        new_eggs = sorted({p.name for p in target.glob("*.egg-info")} - egg_before)
        if new_eggs:
            meta["build_outputs"] = normalize_build_outputs(list(meta.get("build_outputs") or []) + new_eggs)
        if changed or new_eggs:
            save(meta)


def setup_environment(meta):
    with environment_lock(meta) as target:
        ensure_environment(meta, target, recover=True)


def verify_environment(meta):
    target = validate(meta)
    python = python_path(target)
    if not python.is_file():
        raise WorktreeError("缺少分派自己的 .venv，不能降級使用主環境")
    packages = sorted({p.parts[1] if p.parts[0] == "src" else p.parts[0]
                       for p in map(Path, git(target, "ls-files", "*/__init__.py").splitlines())
                       if len(p.parts) == (3 if p.parts[0] == "src" else 2)
                       and p.parts[0] not in ("tests", ".venv", "venv")})
    code = '''import importlib.util, importlib.metadata, json, pathlib, sys
from urllib.parse import unquote, urlparse
root = pathlib.Path(sys.argv[1]).resolve()
assert pathlib.Path(sys.prefix).resolve() == root / '.venv', 'wrong venv'
for dist in importlib.metadata.distributions():
    direct = json.loads(dist.read_text('direct_url.json') or '{}')
    if direct.get('dir_info', {}).get('editable'):
        path = unquote(urlparse(direct.get('url', '')).path)
        if len(path) > 2 and path[0] == '/' and path[2] == ':': path = path[1:]
        assert pathlib.Path(path).resolve() == root, 'editable install outside worktree: ' + path
for name in json.loads(sys.argv[2]):
    spec = importlib.util.find_spec(name)
    assert spec is not None, 'missing module: ' + name
    paths = [spec.origin] if spec.origin else list(spec.submodule_search_locations or [])
    assert paths, 'unresolved module: ' + name
    for path in paths:
        parents = pathlib.Path(path).resolve().parents
        assert root in parents and root / '.venv' not in parents, 'module outside worktree source: ' + str(path)
print('worktree imports verified')
'''
    proc = subprocess.run([str(python), "-c", code, str(target), json.dumps(packages)], cwd=target,
                          env=project_environment(environment(meta)), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=60, **quota.NO_WINDOW)
    if proc.returncode:
        raise WorktreeError(f"載入來源檢查失敗：{proc.stdout}{proc.stderr}")


def rebase_command(spec, meta):
    """Map frozen controller commands into the task's environment and paths."""
    def map_path(text):
        sources = sorted({meta["control_root"], Path(meta["control_root"]).as_posix()}, key=len, reverse=True)
        return re.sub("|".join(re.escape(s) for s in sources), lambda _: meta["worktree"], text)

    if isinstance(spec, dict):
        if "output" in spec and "rerun" in spec:
            return copy.deepcopy(spec)
        return {k: (copy.deepcopy(v) if k == "check_framework" else rebase_command(v, meta)) for k, v in spec.items()}
    if isinstance(spec, list):
        result = [map_path(x) if isinstance(x, str) else rebase_command(x, meta) for x in spec]
        if result and isinstance(result[0], str):
            first = Path(result[0]).name.lower()
            if re.fullmatch(r"python[\d.]*(\.exe)?|py(\.exe)?", first):
                result[0] = str(python_path(Path(meta["worktree"])))
        return result
    if isinstance(spec, str):
        result = map_path(spec)
        first = re.match(r'''\s*(?:"([^"]+)"|'([^']+)'|(\S+))''', result)
        if first:
            program = next(x for x in first.groups() if x is not None)
            if re.fullmatch(r"python[\d.]*(\.exe)?|py(\.exe)?", Path(program).name.lower()):
                result = '"' + str(python_path(Path(meta["worktree"]))) + '"' + result[first.end():]
        return result
    return spec


def rebuildable_directory(name: str) -> bool:
    return name in ("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache") or name.endswith(".egg-info")


def checked_paths(meta):
    target = validate(meta)
    paths = set(filter(None, git(target, "diff", "--name-only", "--no-renames", "-z", meta["base_sha"]).split("\0")))
    staged = git(target, "diff", "--cached", "--name-only", "--no-renames", "-z", meta["base_sha"])
    paths.update(filter(None, staged.split("\0")))
    untracked = git(target, "ls-files", "--others", "--exclude-standard", "--exclude=.venv/", "-z")
    paths.update(name for name in untracked.split("\0")
                 if name and not any(rebuildable_directory(part) for part in name.split("/")[:-1]))
    for name in paths:
        parts = name.split("/")
        forbidden = next((p for p in parts if p in (".git", ".agora", ".venv", "venv")), None)
        if forbidden:
            raise WorktreeError(f"{name} 位於受保護目錄（{forbidden}），Agora 不代為提交")
        _check_secret_path(name, meta["allowed_paths"])
        if not any(fnmatch.fnmatchcase(name, pat) for pat in meta["allowed_paths"]):
            raise WorktreeError(f"超出允許修改範圍：{name}（允許：{', '.join(meta['allowed_paths'])}）")
        resolved = (target / name).resolve()
        if target not in resolved.parents:
            raise WorktreeError(f"變更路徑指向 worktree 外：{name}")
    return sorted(paths)


def task_tree(meta):
    target = validate(meta)
    paths = checked_paths(meta)
    with tempfile.TemporaryDirectory(prefix="agora-task-index-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        snapshot._git(target, "read-tree", meta["base_sha"], env=env)
        if paths:
            snapshot._git(target, "add", "-A", "--", *[f":(literal){p}" for p in paths], env=env)
        return snapshot._git(target, "write-tree", env=env)


def recover_commit(meta):
    """Recover the small interval between updating a ref and saving its SHA."""
    target = Path(meta["worktree"])
    head = git(target, "rev-parse", "HEAD")
    if head != meta["base_sha"] and not meta.get("commit_sha"):
        body = git(target, "show", "-s", "--format=%B", "HEAD")
        parent = git(target, "rev-parse", "HEAD^")
        from agoralib import baseline
        approved = baseline.approval_valid(meta, git(target, "rev-parse", "HEAD^{tree}"))
        if approved:
            approval = meta["preexisting_approval"]
            approved = ("Agora-Preexisting-Failures: " + ", ".join(approval["ids"]) in body.splitlines()
                        and f"Agora-Approval: by={approval['by']} reason={approval['reason']}" in body.splitlines())
        result = meta.get("check_result") or {}
        if (f"Agora-Dispatch: {meta['dispatch_id']}" in body and parent == meta["base_sha"]
                and result.get("status") not in checkqueue.INTERRUPTED
                and (result.get("exit_code") == 0 or approved)
                and meta.get("checked_tree") == git(target, "rev-parse", "HEAD^{tree}")):
            meta.update(commit_sha=head, commit_status="committed")
            save(meta)


def finalize(meta, run_check, can_commit=lambda: True, *, accept_preexisting=False, reason=None, sender="human"):
    """Called only after the CLI process has exited; commit the exact checked tree.

    Failed checks require complete base evidence and explicit host approval.
    A private index binds verification and approval to immutable content.
    """
    from agoralib import baseline
    if accept_preexisting and (not reason or not reason.strip()):
        raise WorktreeError("--accept-preexisting 必須提供非空的 --reason")
    recover_commit(meta)
    target = validate(meta)
    if meta.get("commit_sha"):
        git(target, "read-tree", meta["commit_sha"])
        return meta
    checked_paths(meta)
    message = Path(meta["commit_message"]).read_text(encoding="utf-8").strip()
    if not message:
        raise WorktreeError("缺少提交說明：請交代任務目的與測試範圍")
    tree = task_tree(meta)
    previous_tree = meta.get("checked_tree")
    previous_comparison = meta.get("baseline_comparison")
    meta.pop("preexisting_approval", None)
    meta.pop("baseline_comparison", None)
    meta.pop("baseline_classification", None)
    meta.pop("check_failure_summary", None)
    meta.pop("report_draft", None)
    meta.pop("recovery_command", None)
    meta.update(commit_status="checking", checked_tree=tree)
    save(meta)
    result = run_check(meta)
    meta["check_result"] = result
    retry = f'agora finalize "{Path(meta["thread"]).name}" --dispatch-id {meta["dispatch_id"]}'
    interruption = checkqueue.interruption_summary(result)
    if interruption:
        meta["commit_status"] = "check_" + result["status"]
        meta["recovery_command"] = retry
        save(meta)
        label = checkqueue.relay_interruption_label({"status": meta["commit_status"], "check_result": result}) or interruption
        raise WorktreeError(f"{label}。恢復指令：{retry}")
    meta["commit_status"] = "check_failed" if result.get("exit_code") != 0 else "checked"
    if result.get("exit_code") != 0:
        summary = checksummary.from_check_result(meta, result)
        if summary is not None:
            meta["check_failure_summary"] = summary
        meta["baseline_classification"] = baseline.classification_summary(pending=True)
    save(meta)
    if result.get("exit_code") != 0:
        meta["baseline_comparison"] = baseline.compare(meta, result, can_commit)
        meta["baseline_classification"] = baseline.classification_summary(meta["baseline_comparison"])
        if meta["baseline_comparison"].get("report_draft"):
            meta["report_draft"] = meta["baseline_comparison"]["report_draft"]
        all_preexisting = baseline.eligible(meta["baseline_comparison"])
        meta["commit_status"] = "check_failed_preexisting" if all_preexisting else "check_failed"
        baseline_interrupted = checkqueue.interruption_summary(meta["baseline_comparison"].get("verification"))
        if baseline_interrupted:
            meta["recovery_command"] = retry
        save(meta)
        if baseline_interrupted:
            raise WorktreeError(f"基準比對未完成（主驗證已失敗），成果已保留。重跑指令：{retry}\n" + baseline.describe(meta))
        if not accept_preexisting or not all_preexisting:
            raise WorktreeError("agora check 失敗或未執行，成果保留但不提交\n" + baseline.describe(meta))
        # An approval request made against old content cannot authorize new content,
        # even if its fresh check also fails. The host must review that new result.
        if previous_tree and previous_tree != tree:
            raise WorktreeError("worktree 已改變，舊核准失效；已重新驗證，請審查後再次核准\n" + baseline.describe(meta))
        if previous_comparison and (
                previous_comparison.get("commands") != meta.get("commands")
                or sorted(previous_comparison.get("classifications", {})) != sorted(meta["baseline_comparison"]["classifications"])):
            raise WorktreeError("凍結指令或失敗 ID 集合改變，核准失效；請審查新結果後再次核准\n" + baseline.describe(meta))
    if not can_commit():
        raise WorktreeError("已要求停止，成果保留但不提交")
    checked_paths(meta)
    if task_tree(meta) != tree:
        meta.pop("preexisting_approval", None)
        meta["commit_status"] = "check_failed"
        save(meta)
        raise WorktreeError("check 期間程式碼改變，拒絕提交與驗證不符的內容")
    if result.get("exit_code") != 0:
        comparison = meta["baseline_comparison"]
        approval = {"time": baseline.now(), "by": " ".join(sender.split()), "reason": " ".join(reason.split()),
                    "checked_tree": tree, "commands": meta.get("commands"),
                    "ids": sorted(comparison["classifications"]), "comparison_hash": baseline.digest(comparison),
                    "base": comparison["base"], "dispatch": comparison["dispatch"]}
        meta["preexisting_approval"] = approval
        meta.setdefault("preexisting_approvals", []).append(approval)
        save(meta)
    if tree == git(target, "rev-parse", "HEAD^{tree}"):
        meta["commit_status"] = "no_changes"
        save(meta)
        return meta
    check_hash = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    body = (message + f"\n\nAgora-Dispatch: {meta['dispatch_id']}\nAgora-Base: {meta['base_sha']}"
            + f"\nAgora-Check: exit={result['exit_code']}; record-sha256={check_hash}\n"
            + "\n" + result.get("output_tail", ""))
    if result.get("exit_code") != 0:
        approval = meta["preexisting_approval"]
        body += ("\n\nAgora-Preexisting-Failures: " + ", ".join(approval["ids"])
                 + f"\nAgora-Approval: by={approval['by']} reason={approval['reason']}\n")
    with tempfile.TemporaryDirectory(prefix="agora-commit-") as tmp:
        msg = Path(tmp) / "message.txt"
        msg.write_text(body, encoding="utf-8")
        commit = git(target, "commit-tree", tree, "-p", meta["base_sha"], "-F", str(msg))
    # Compare-and-swap: never overwrite a branch moved by somebody else.
    if not can_commit():
        raise WorktreeError("已要求停止，成果保留但不提交")
    if task_tree(meta) != tree:
        meta.pop("preexisting_approval", None)
        meta["commit_status"] = "check_failed"
        save(meta)
        raise WorktreeError("提交前 worktree 已改變，核准失效，必須重新驗證")
    if not can_commit():
        raise WorktreeError("已要求停止，成果保留但不提交")
    git(target, "update-ref", f"refs/heads/{meta['branch']}", commit, meta["base_sha"])
    meta.update(commit_sha=commit, commit_status="committed")
    save(meta)
    git(target, "read-tree", commit)
    return meta
