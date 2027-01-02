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
import sysconfig
import tempfile
import time
import venv
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

from agoralib import checkqueue, checksummary, commitdoc, config, executables, ghapp, jobs, parties, quota, snapshot, trust
from agoralib.atomicfile import atomic_write_text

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
          "recovery_command", "check_priority", "doc_defects", "acceptance", "doc_exemption",
          "doc_submitted_sha", "doc_edit", "doc_confirmation",
          "context_files", "context_restorations", "handoff_push")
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


class CommitDocError(WorktreeError):
    pass


class DocEditError(WorktreeError):
    pass


class DocConfirmationRequired(WorktreeError):
    pass


class AppIdentityError(WorktreeError):
    """GitHub App bot 身分取得失敗（不應起草 Agora 缺陷回報）。"""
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


def git(root, *args, extra_env=None):
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    task_roots = [env.get(CONTROL_ENV), env.get(WORK_ENV)]
    if all(task_roots) and Path(root).resolve() in [Path(p).resolve() for p in task_roots]:
        env = git_environment(env, task_roots)
    proc = subprocess.run([executables.git(root), *args], cwd=root, capture_output=True, text=True, encoding="utf-8",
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
    invalidate_acceptance(meta)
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
    atomic_write_text(path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")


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


def set_readonly(path: Path) -> None:
    mode = path.stat().st_mode
    os.chmod(path, mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def set_writable(path: Path) -> None:
    mode = path.stat().st_mode
    os.chmod(path, mode | stat.S_IWRITE | stat.S_IREAD)


def _context_backup_dir(meta: dict) -> Path:
    return Path(meta["manifest"]).parent / "context"


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _check_context_overlap(entry: str, entry_files: list, allowed_patterns) -> None:
    for pat in allowed_patterns or ():
        if (pat == entry
                or pat.startswith(entry + "/")
                or fnmatch.fnmatchcase(entry, pat)
                or any(fnmatch.fnmatchcase(rel, pat) for rel in entry_files)):
            raise WorktreeError(
                f"context_files 預檢失敗：{entry} 與 --allow 範圍「{pat}」重疊（context_files 為唯讀快照，不可與可修改範圍重疊）"
            )


def _git_check_ignored(root: Path, paths: list) -> set:
    if not paths:
        return set()
    proc = subprocess.run(
        [executables.git(root), "check-ignore", "--stdin", "-z"],
        cwd=root,
        input="\0".join(paths) + "\0",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        **quota.NO_WINDOW,
    )
    if proc.returncode not in (0, 1):
        raise WorktreeError(f"git check-ignore 失敗：{(proc.stderr or proc.stdout).strip()[:300]}")
    return set(filter(None, proc.stdout.split("\0")))


def preflight_context_files(root: Path, context_entries, allowed_patterns) -> list:
    """Validate that every context_files entry exists, is untracked & git-ignored, and does not overlap --allow."""
    try:
        entries = config.context_files_setting(context_entries)
    except ValueError as exc:
        raise WorktreeError(str(exc)) from exc
    if not entries:
        return []
    root_resolved = Path(root).resolve()
    resolved_files: list = []
    for entry in entries:
        src = root_resolved / entry
        if src.is_symlink():
            raise WorktreeError(f"context_files 預檢失敗：{entry} 不可為符號連結")
        if not src.exists():
            raise WorktreeError(f"context_files 預檢失敗：{entry} 不存在於主工作區")
        try:
            resolved = src.resolve()
        except OSError as exc:
            raise WorktreeError(f"context_files 預檢失敗：{entry} 無法解析路徑（{exc}）") from exc
        if resolved == root_resolved or root_resolved not in resolved.parents:
            raise WorktreeError(f"context_files 預檢失敗：{entry} 指向主工作區外")

        entry_files: list = []
        if src.is_file():
            entry_files.append(entry)
        elif src.is_dir():
            for child in sorted(src.rglob("*")):
                rel = child.relative_to(root_resolved).as_posix()
                if child.is_symlink():
                    raise WorktreeError(f"context_files 預檢失敗：{entry} 內包含符號連結（{rel}）")
                if child.is_file():
                    try:
                        config.context_files_setting([rel])
                    except ValueError as exc:
                        raise WorktreeError(f"context_files 預檢失敗：{entry} 內含不合法路徑 {rel}（{exc}）") from exc
                    entry_files.append(rel)
        else:
            raise WorktreeError(f"context_files 預檢失敗：{entry} 不是一般檔案或目錄")

        _check_context_overlap(entry, entry_files, allowed_patterns)

        tracked = git(root_resolved, "ls-files", "-z", "--", f":(literal){entry}")
        if tracked:
            raise WorktreeError(
                f"context_files 預檢失敗：{entry} 已被 git 追蹤（僅允許未追蹤且已被 git 忽略的路徑）"
            )

        if entry_files:
            ignored = _git_check_ignored(root_resolved, entry_files)
            unignored = [f for f in entry_files if f not in ignored]
            if unignored:
                raise WorktreeError(
                    f"context_files 預檢失敗：{entry} 未被 git 忽略（{unignored[0]}）"
                )
        else:
            if entry not in _git_check_ignored(root_resolved, [entry]):
                raise WorktreeError(f"context_files 預檢失敗：{entry} 未被 git 忽略")

        for rel in entry_files:
            if rel not in resolved_files:
                resolved_files.append(rel)
    return resolved_files


def sync_context_files(meta: dict) -> dict:
    """Copy preflighted context_files from control_root into worktree as read-only and record SHA-256."""
    commands = meta.get("commands") or {}
    context_entries = commands.get("context_files")
    root = Path(meta["control_root"]).resolve()
    target = Path(meta["worktree"]).resolve()
    rel_files = preflight_context_files(root, context_entries, meta.get("allowed_paths"))

    old_hashes = dict(meta.get("context_files") or {})
    new_set = set(rel_files)
    for old_rel in old_hashes:
        if old_rel not in new_set:
            old_dst = target / old_rel
            if old_dst.is_file() and not old_dst.is_symlink():
                set_writable(old_dst)
                old_dst.unlink()

    backup_dir = _context_backup_dir(meta)
    if backup_dir.exists():
        shutil.rmtree(backup_dir)

    hashes: dict = {}
    for rel in rel_files:
        src = root / rel
        dst = target / rel
        bak = backup_dir / rel
        if dst.is_symlink():
            dst.unlink()
        elif dst.exists():
            set_writable(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        set_readonly(dst)
        bak.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, bak)
        hashes[rel] = _file_sha256(dst)

    if hashes:
        meta["context_files"] = hashes
    else:
        meta.pop("context_files", None)
    return hashes


def restore_context_files(meta: dict) -> list:
    """Verify context_files in worktree against manifest hashes; restore any modified or deleted files."""
    expected = meta.get("context_files") or {}
    if not expected:
        return []
    target = Path(meta["worktree"]).resolve()
    backup_dir = _context_backup_dir(meta)
    restored = []
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for rel, expected_sha in sorted(expected.items()):
        dst = target / rel
        status = None
        if dst.is_symlink() or dst.is_dir():
            status = "modified"
        elif not dst.exists():
            status = "deleted"
        elif _file_sha256(dst) != expected_sha:
            status = "modified"
        if status is None:
            continue
        backup = backup_dir / rel
        if not backup.is_file():
            raise WorktreeError(f"缺少 context 備份檔，無法還原：{rel}")
        if dst.is_symlink():
            dst.unlink()
        elif dst.is_dir():
            shutil.rmtree(dst)
        elif dst.exists():
            set_writable(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(backup, dst)
        set_readonly(dst)
        restored.append({"path": rel, "status": status, "at": now})

    if restored:
        meta.setdefault("context_restorations", []).extend(restored)
        save(meta)
        thread_raw = meta.get("thread")
        if thread_raw:
            progress = Path(thread_raw) / "progress.md"
            if progress.parent.is_dir():
                labels = {"modified": "已修改", "deleted": "已刪除"}
                lines = [f"- `{item['path']}`（{labels.get(item['status'], item['status'])}，已還原為原快照）"
                         for item in restored]
                with progress.open("a", encoding="utf-8") as stream:
                    stream.write(f"\n## {now} · Agora：還原唯讀 context 檔\n\n" + "\n".join(lines) + "\n")
    return restored


def prepare(root, dispatch_id, allowed, thread, *, worker=None, title=None, name=None, build_outputs=None,
            commands=None):
    root = root.resolve()
    allowed = scope_patterns(allowed)
    settings = config.load(root, strict=True) if commands is None else commands
    context_entries = config.context_files_setting(settings.get("context_files"))
    preflight_context_files(root, context_entries, allowed)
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
    meta["commit_doc"], doc_notices = config.effective_commit_doc_settings(root, settings.get("commit_doc"))
    meta["commit_policy"] = config.commit_policy_setting(settings.get("commit_policy"))
    meta["github_identity"] = config.github_identity_setting(settings.get("github_identity"))
    if commands is not None:
        meta["commands"] = copy.deepcopy(commands)
    control.mkdir(parents=True, exist_ok=False)
    Path(meta["commit_message"]).write_text(commitdoc.template(meta["commit_doc"]), encoding="utf-8")
    save(meta)
    try:
        git(root, "worktree", "add", "-b", branch, str(target), base)
        if context_entries:
            if "commands" not in meta:
                meta["commands"] = {"context_files": context_entries}
            elif "context_files" not in meta["commands"]:
                meta["commands"]["context_files"] = context_entries
            sync_context_files(meta)
            save(meta)
    except BaseException as exc:
        meta.update(commit_status="setup_failed", error=str(exc))
        save(meta)
        raise
    for notice in doc_notices:
        print(notice)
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


def validate(meta, *, claim_head=None):
    root = Path(meta["control_root"]).resolve()
    target = Path(meta["worktree"]).resolve()
    if target != root / ".agora" / "worktrees" / meta["dispatch_id"]:
        raise WorktreeError("worktree 位置不符")
    validate_branch_ownership(meta)
    if Path(git(target, "rev-parse", "--show-toplevel")).resolve() != target:
        raise WorktreeError("Git worktree 根目錄不符")
    if git(target, "symbolic-ref", "--quiet", "--short", "HEAD") != meta["branch"]:
        raise WorktreeError("worktree branch 不符")
    target_common = git(target, "rev-parse", "--git-common-dir")
    root_common = git(root, "rev-parse", "--git-common-dir")
    if target_common != root_common:
        # --git-common-dir may be relative in the main checkout.
        if (target / target_common).resolve() != (root / root_common).resolve():
            raise WorktreeError("worktree repository 不符")
    expected = claim_head or meta.get("commit_sha") or meta["base_sha"]
    if git(target, "rev-parse", "HEAD") != expected:
        raise WorktreeError("HEAD 已改變，拒絕提交未核對的歷史")
    return target


def python_path(target):
    return target / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def environment(meta):
    target = Path(meta["worktree"])
    env = dict(os.environ)
    for key in ("PYTHONPATH", "PYTHONHOME", "AGORA_JOB", parties.NESTED_ENV):
        env.pop(key, None)
    env.update(VIRTUAL_ENV=str(target / ".venv"), PYTHONNOUSERSITE="1",
               PATH=str(python_path(target).parent) + os.pathsep + env.get("PATH", ""),
               AGORA_WORKSPACE=str(target), **{CONTROL_ENV: meta["control_root"], WORK_ENV: str(target),
                                              DISPATCH_ENV: meta["dispatch_id"], MANIFEST_ENV: meta["manifest"]})
    return git_environment(env, (meta["control_root"], target))


def project_environment(env):
    """Keep the project runtime environment and withhold controller state from project code."""
    controller_keys = (RECORD_ENV, parties.LOCKED_ENV, MANIFEST_ENV, CONTROL_ENV, DISPATCH_ENV,
                       jobs.JOB_ENV, INTEGRATION_CHECK_ENV, checkqueue.INTEGRATION_CONTEXT_ENV,
                       quota.PROBE_ENV, parties.NESTED_ENV)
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


_REQ_INCLUDE_RE = re.compile(
    r"^(?:-(?:r|c)|--(?:requirement|constraint))(?:=|\s+)(.+)$"
)


def _top_level_requirement(name):
    return "/" not in name and "\\" not in name and fnmatch.fnmatchcase(name, "requirements*.txt")


def _strip_req_comment(line):
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return ""
    match = re.search(r"\s+#", stripped)
    if match:
        stripped = stripped[:match.start()].rstrip()
    return stripped


def _iter_nested_requirement_paths(req_file, root_resolved):
    try:
        text = req_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    logical_lines = []
    buf = ""
    for raw in text.splitlines():
        if raw.endswith("\\"):
            buf += raw[:-1]
            continue
        logical_lines.append(buf + raw)
        buf = ""
    if buf:
        logical_lines.append(buf)
    for raw in logical_lines:
        line = _strip_req_comment(raw)
        if not line:
            continue
        match = _REQ_INCLUDE_RE.match(line)
        if not match:
            continue
        ref = match.group(1).strip()
        if len(ref) >= 2 and ref[0] == ref[-1] and ref[0] in ("'", '"'):
            ref = ref[1:-1].strip()
        if not ref or "://" in ref or ref.lower().startswith(("http:", "https:", "file:")):
            continue
        if ref.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", ref) or Path(ref).is_absolute():
            continue
        candidate = req_file.parent / ref
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if root_resolved not in resolved.parents or not resolved.is_file():
            continue
        yield resolved


def _dependency_hashes(target):
    root_resolved = Path(target).resolve()
    files = [root_resolved / name for name in _PROJECT_DECLARATIONS]
    default_requirements = [root_resolved / "requirements.txt", root_resolved / "requirements-dev.txt"]
    req_files = list(default_requirements)
    req_files.extend(path for path in sorted(root_resolved.glob("requirements*.txt"))
                     if path not in default_requirements)
    files.extend(req_files)
    hashes = {}
    visited_reqs = set()
    queue = []
    for path in files:
        if path.is_file():
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if root_resolved not in resolved.parents:
                continue
            rel = resolved.relative_to(root_resolved).as_posix()
            hashes[rel] = hashlib.sha256(resolved.read_bytes()).hexdigest()
            if path in req_files and resolved not in visited_reqs:
                visited_reqs.add(resolved)
                queue.append(resolved)
    while queue:
        current = queue.pop(0)
        for nested in _iter_nested_requirement_paths(current, root_resolved):
            if nested not in visited_reqs:
                visited_reqs.add(nested)
                rel = nested.relative_to(root_resolved).as_posix()
                hashes[rel] = hashlib.sha256(nested.read_bytes()).hexdigest()
                queue.append(nested)
    return hashes


def _dependencies_changed(meta, target, hashes):
    if "dependency_hashes" in meta:
        recorded = meta["dependency_hashes"]
        if recorded == hashes:
            return False
        for key, digest in recorded.items():
            if hashes.get(key) != digest:
                return True
        extra = set(hashes) - set(recorded)
        if any(name in _PROJECT_DECLARATIONS or _top_level_requirement(name) for name in extra):
            return True
        # Legacy manifest recorded only top-level declarations/requirements*.txt;
        # treat newly discovered nested -r/-c files as changed only if modified or added since base_sha.
        extra_paths = [f":(literal){name}" for name in sorted(extra)]
        if git(target, "diff", "--name-only", meta["base_sha"], "--", *extra_paths):
            return True
        base_files = set(git(target, "ls-tree", "-r", "--name-only", "-z", meta["base_sha"]).split("\0"))
        return bool(extra - base_files)
    # Legacy dispatches installed at creation. Check against the dispatch base
    # until an actual reinstall can supply the manifest's first fingerprint.
    paths = [*(f":(top,literal){name}" for name in _PROJECT_DECLARATIONS),
             ":(top,glob)requirements*.txt",
             *(f":(literal){name}" for name in sorted(hashes)
               if name not in _PROJECT_DECLARATIONS and not _top_level_requirement(name))]
    if git(target, "diff", "--name-only", meta["base_sha"], "--", *paths):
        return True
    if not hashes:
        return False
    base_files = git(target, "ls-tree", "-r", "--name-only", "-z", meta["base_sha"]).split("\0")
    return bool(hashes.keys() - set(base_files))


def _python_abi():
    if sys.implementation.name == "cpython":
        abiflags = getattr(sys, "abiflags", "")
        return f"cp{sys.version_info.major}{sys.version_info.minor}{abiflags}"
    return sys.implementation.cache_tag or f"{sys.implementation.name}{sys.version_info.major}{sys.version_info.minor}"


def _wheelhouse_key(hashes):
    abi = _python_abi()
    platform = sysconfig.get_platform()
    payload = json.dumps({
        "hashes": dict(sorted(hashes.items())),
        "abi": abi,
        "platform": platform,
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:16]
    safe_platform = re.sub(r"[^A-Za-z0-9._-]+", "-", platform)
    return f"{abi}-{safe_platform}-{digest}"


def _wheelhouse_root(meta):
    return Path(meta["control_root"]).resolve() / ".agora" / "wheelhouse"


def _wheelhouse_dir(meta, key):
    return _wheelhouse_root(meta) / key


def _load_fresh_snapshot(cache_dir, cache_hours):
    snap_path = cache_dir / "snapshot.json"
    lock_path = cache_dir / "requirements.lock"
    if not snap_path.is_file() or not lock_path.is_file():
        return None
    try:
        data = json.loads(snap_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    created_ts = data.get("created_ts")
    created_at = data.get("created_at")
    if (isinstance(created_ts, bool) or not isinstance(created_ts, (int, float))
            or not math.isfinite(created_ts) or not isinstance(created_at, str) or not created_at):
        return None
    if time.time() - created_ts > cache_hours * 3600:
        return None
    return data


def _is_worktree_requirement(line, target):
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return True
    if stripped.startswith(("-e ", "--editable ", "-e=", "--editable=")):
        return True
    if " @ " in stripped:
        _, _, url = stripped.partition(" @ ")
        url = url.strip()
        if url.lower().startswith("file:"):
            parsed = urlparse(url)
            path_str = unquote(parsed.path)
            if len(path_str) > 2 and path_str[0] == "/" and path_str[2] == ":":
                path_str = path_str[1:]
            try:
                resolved = Path(path_str).resolve()
                root = Path(target).resolve()
                if resolved == root or root in resolved.parents:
                    return True
            except OSError:
                pass
    return False


def _filter_freeze_lines(output, target):
    return [line.strip() for line in (output or "").splitlines()
            if not _is_worktree_requirement(line, target)]


def _pip_env(meta):
    env = project_environment(environment(meta))
    env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    return env


def _pip_retry_delay():
    try:
        delay = float(os.getenv("AGORA_PIP_RETRY_DELAY", "2"))
        if not math.isfinite(delay) or delay < 0:
            raise ValueError
    except ValueError as exc:
        raise WorktreeError("AGORA_PIP_RETRY_DELAY 須為非負且有限的秒數。") from exc
    return delay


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
    trust.ensure_trusted(Path(meta["control_root"]), interactive=False)
    pip = [str(python_path(target)), "-m", "pip", "install"]
    specs = [["-r", name] for name in hashes if _top_level_requirement(name)]
    if any(name in hashes for name in _PROJECT_DECLARATIONS):
        specs.append(["-e", _editable_requirement(meta, target)])
    if not specs:
        return
    delay = _pip_retry_delay()
    env = _pip_env(meta)
    for spec in specs:
        _run_pip(meta, target, pip + spec, env, delay)


def _install_from_wheelhouse(meta, target, hashes, cache_dir):
    trust.ensure_trusted(Path(meta["control_root"]), interactive=False)
    lock_path = cache_dir / "requirements.lock"
    lock_lines = [line.strip() for line in lock_path.read_text(encoding="utf-8").splitlines()
                  if line.strip() and not line.strip().startswith("#")]
    pip = [str(python_path(target)), "-m", "pip", "install"]
    specs = []
    if lock_lines:
        specs.append(["--no-index", "--find-links", str(cache_dir), "-r", str(lock_path)])
    if any(name in hashes for name in _PROJECT_DECLARATIONS):
        specs.append(["--find-links", str(cache_dir), "-e", _editable_requirement(meta, target)])
    if not specs:
        return
    env = _pip_env(meta)
    for spec in specs:
        proc = subprocess.run(pip + spec, cwd=target, env=env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=600, **quota.NO_WINDOW)
        if proc.returncode != 0:
            output = proc.stdout + proc.stderr
            raise WorktreeError(f"離線依賴安裝失敗：{output[-2000:]}")


def _publish_wheelhouse_dir(tmp_dir, dest):
    old_dir = None
    if dest.exists():
        old_dir = dest.parent / f".{dest.name}.old.{os.getpid()}.{time.time_ns()}"
        os.replace(dest, old_dir)
    try:
        os.replace(tmp_dir, dest)
    except BaseException:
        if old_dir is not None and old_dir.exists() and not dest.exists():
            try:
                os.replace(old_dir, dest)
            except OSError:
                pass
        raise
    if old_dir is not None:
        shutil.rmtree(old_dir, ignore_errors=True)


def _cleanup_stale_wheelhouse(wheelhouse_root, current_key, cache_hours):
    cutoff = time.time() - cache_hours * 3600 * 7
    tmp_cutoff = time.time() - 3600
    try:
        entries = list(wheelhouse_root.iterdir())
    except OSError:
        return
    for entry in entries:
        name = entry.name
        if name == current_key or not entry.is_dir():
            continue
        if name.startswith("."):
            try:
                if entry.stat().st_mtime < tmp_cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass
            continue
        created_ts = None
        snap_path = entry / "snapshot.json"
        if snap_path.is_file():
            try:
                data = json.loads(snap_path.read_text(encoding="utf-8"))
                ts = data.get("created_ts")
                if not isinstance(ts, bool) and isinstance(ts, (int, float)) and math.isfinite(ts):
                    created_ts = ts
            except (OSError, ValueError):
                pass
        if created_ts is None:
            try:
                created_ts = entry.stat().st_mtime
            except OSError:
                continue
        if created_ts >= cutoff:
            continue
        try:
            with config._config_lock(wheelhouse_root / f"{name}.json", timeout=0):
                shutil.rmtree(entry, ignore_errors=True)
        except (ValueError, OSError):
            continue


def _build_wheelhouse_snapshot(meta, target, hashes, key, cache_hours, *, force=False):
    trust.ensure_trusted(Path(meta["control_root"]), interactive=False)
    wheelhouse_root = _wheelhouse_root(meta)
    dest = wheelhouse_root / key
    try:
        wheelhouse_root.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            try:
                stack.enter_context(config._config_lock(wheelhouse_root / f"{key}.json", timeout=0))
            except ValueError:
                _environment_note(meta, f"依賴快照鎖正被其他程序使用，略過建立快取（{key}）。")
                return
            if not force and _load_fresh_snapshot(dest, cache_hours) is not None:
                return
            env = _pip_env(meta)
            freeze = subprocess.run(
                [str(python_path(target)), "-m", "pip", "freeze", "--exclude-editable"],
                cwd=target, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=300, **quota.NO_WINDOW,
            )
            if freeze.returncode != 0:
                output = freeze.stdout + freeze.stderr
                raise WorktreeError(f"pip freeze 失敗：{output[-1000:]}")
            lock_lines = _filter_freeze_lines(freeze.stdout, target)
            tmp_dir = Path(tempfile.mkdtemp(prefix=f".{key}.", suffix=".tmp", dir=wheelhouse_root))
            try:
                lock_file = tmp_dir / "requirements.lock"
                lock_file.write_text("\n".join(lock_lines) + ("\n" if lock_lines else ""), encoding="utf-8")
                if lock_lines:
                    wheel = subprocess.run(
                        [str(python_path(target)), "-m", "pip", "wheel", "--no-deps",
                         "-r", str(lock_file), "-w", str(tmp_dir)],
                        cwd=target, env=env, capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=600, **quota.NO_WINDOW,
                    )
                    if wheel.returncode != 0:
                        output = wheel.stdout + wheel.stderr
                        raise WorktreeError(f"pip wheel 失敗：{output[-1000:]}")
                now_ts = time.time()
                snap_data = {
                    "key": key,
                    "created_at": datetime.fromtimestamp(now_ts).isoformat(timespec="seconds"),
                    "created_ts": now_ts,
                    "abi": _python_abi(),
                    "platform": sysconfig.get_platform(),
                    "dependency_hashes": hashes,
                    "requirements_lock": "requirements.lock",
                }
                (tmp_dir / "snapshot.json").write_text(
                    json.dumps(snap_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                _publish_wheelhouse_dir(tmp_dir, dest)
            finally:
                if tmp_dir.exists():
                    shutil.rmtree(tmp_dir, ignore_errors=True)
        _cleanup_stale_wheelhouse(wheelhouse_root, key, cache_hours)
    except Exception as exc:
        _environment_note(meta, f"建立依賴快照失敗（不影響分派）：{exc}")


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
    trust.ensure_trusted(Path(meta["control_root"]), interactive=False)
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
        cache_hours = 0
        cache_key = None
        used_cache = False
        offline_failed = False
        if install and hashes:
            cache_hours = config.dependency_cache_hours(Path(meta["control_root"]))
            if cache_hours > 0:
                cache_key = _wheelhouse_key(hashes)
                cache_dir = _wheelhouse_dir(meta, cache_key)
                snap = _load_fresh_snapshot(cache_dir, cache_hours)
                if snap is not None:
                    _environment_note(meta, f"採用 {snap['created_at']} 建立的依賴快照（{cache_key}）。")
                    try:
                        _install_from_wheelhouse(meta, target, hashes, cache_dir)
                        used_cache = True
                    except (WorktreeError, OSError, subprocess.TimeoutExpired) as exc:
                        _environment_note(meta, f"離線依賴快照安裝失敗，刪除 .venv 重建並改為線上安裝：{exc}")
                        _remove_failed_venv(path)
                        venv.EnvBuilder(with_pip=True).create(path)
                        offline_failed = True
                        _install_dependencies(meta, target, hashes)
                else:
                    _environment_note(meta, f"快取未命中／過期，線上安裝（{cache_key}）。")
                    _install_dependencies(meta, target, hashes)
            else:
                _install_dependencies(meta, target, hashes)
        verify_environment(meta)
        if install:
            if _dependency_hashes(target) != hashes:
                raise WorktreeError("安裝期間依賴宣告已變更，請續跑以重建環境。")
            if cache_key and not used_cache:
                _build_wheelhouse_snapshot(meta, target, hashes, cache_key, cache_hours, force=offline_failed)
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


def _checked_paths(target, meta):
    paths = set(filter(None, git(target, "diff", "--name-only", "--no-renames", "-z", meta["base_sha"]).split("\0")))
    staged = git(target, "diff", "--cached", "--name-only", "--no-renames", "-z", meta["base_sha"])
    paths.update(filter(None, staged.split("\0")))
    untracked = git(target, "ls-files", "--others", "--exclude-standard", "--exclude=.venv/", "-z")
    paths.update(name for name in untracked.split("\0")
                 if name and not any(rebuildable_directory(part) for part in name.split("/")[:-1]))
    context_paths = set((meta.get("context_files") or {}).keys())
    if context_paths:
        paths -= context_paths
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


def checked_paths(meta, *, claim_head=None):
    target = validate(meta, claim_head=claim_head)
    return _checked_paths(target, meta)


def _task_tree(target, base_sha, paths):
    with tempfile.TemporaryDirectory(prefix="agora-task-index-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        snapshot._git(target, "read-tree", base_sha, env=env)
        if paths:
            snapshot._git(target, "add", "-A", "--", *[f":(literal){p}" for p in paths], env=env)
        return snapshot._git(target, "write-tree", env=env)


def task_tree(meta, *, claim_head=None):
    target = validate(meta, claim_head=claim_head)
    paths = _checked_paths(target, meta)
    return _task_tree(target, meta["base_sha"], paths)


def recover_commit(meta, *, persist=True):
    """Recover the small interval between updating a ref and saving its SHA."""
    from agoralib import baseline

    target = Path(meta["worktree"])
    head = git(target, "rev-parse", "HEAD")
    if head == meta["base_sha"] or meta.get("commit_sha"):
        return
    modern = "commit_policy" in meta
    intent = meta.get("commit_intent") or {}
    if modern:
        if intent.get("sha") != head or intent.get("rules_sha256") != rules_digest(meta):
            return
        if meta["commit_policy"] == "user_approved" and (
                meta.get("commit_status") != "awaiting_acceptance"
                or meta.get("checked_rules_sha256") != intent["rules_sha256"]
                or not intent.get("acceptance")):
            return
        validate(meta, claim_head=head)
    if git(target, "rev-list", "--parents", "-n", "1", head).split() != [head, meta["base_sha"]]:
        return
    tree = git(target, "rev-parse", "HEAD^{tree}")
    result = meta.get("check_result") or {}
    if meta.get("checked_tree") != tree or result.get("status") in checkqueue.INTERRUPTED:
        return
    body = git(target, "show", "-s", "--format=%B", head).splitlines()
    if f"Agora-Dispatch: {meta['dispatch_id']}" not in body:
        return
    if result.get("exit_code") != 0:
        if not baseline.approval_valid(meta, tree):
            return
        approval = meta["preexisting_approval"]
        if ("Agora-Preexisting-Failures: " + ", ".join(approval["ids"]) not in body
                or f"Agora-Approval: by={approval['by']} reason={approval['reason']}" not in body):
            return
    meta.update(commit_sha=head, commit_status="committed")
    if modern and intent.get("acceptance"):
        meta["acceptance"] = intent["acceptance"]
    meta.pop("commit_intent", None)
    if persist:
        save(meta)


def rules_digest(meta):
    snapshot = {key: meta.get(key) for key in ("commit_doc", "commit_policy", "commands", "doc_exemption")}
    if "github_identity" in meta:
        snapshot["github_identity"] = meta.get("github_identity")
    if meta.get("context_files") is not None:
        snapshot["context_files"] = meta["context_files"]
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def invalidate_acceptance(meta):
    if meta.get("commit_status") == "awaiting_acceptance":
        meta["commit_status"] = "pending"
    meta.pop("checked_rules_sha256", None)
    meta.pop("commit_intent", None)


def _enforce_doc(meta, message, paths, *, record=True):
    rules = meta.get("commit_doc") or config.commit_doc_settings(None, default_mode="warn")
    if rules["mode"] == "off":
        return
    defects = commitdoc.check(message, paths, rules)
    if not defects:
        meta.pop("doc_defects", None)
        return
    detail = f"提交說明需補寫（{meta['commit_message']}）：\n" + "\n".join(
        f"- {item['field']}：{item['reason']}" for item in defects
    )
    if rules["mode"] == "warn":
        print(f"⚠️ {detail}")
        return
    if record:
        meta.update(commit_status="needs_doc", doc_defects=defects)
        meta.pop("report_draft", None)
        save(meta)
    raise CommitDocError(detail)


def _read_commit_message(meta):
    path = Path(meta["commit_message"])
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def _commit_identity_env(meta, target, *, retry_command):
    if config.github_identity_setting(meta.get("github_identity")) != "app":
        return None
    try:
        identity = ghapp.bot_identity(workspace=meta.get("control_root") or target)
        bot_name = identity["name"]
        bot_email = identity["email"]
        if not all(isinstance(value, str) and value.strip() for value in (bot_name, bot_email)):
            raise ghapp.GhAppError("GitHub App bot 身分缺少有效的 name 或 email")
    except (ghapp.GhAppError, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ghapp.GhAppError) and exc.transient:
            hint = f"GitHub 網路暫時失敗，稍後重跑 {retry_command}"
        else:
            hint = f"GitHub App 設定錯誤，請檢查設定後重跑 {retry_command}"
        raise AppIdentityError(f"取得 GitHub App bot 身分失敗，成果已保留。{hint}：{exc}") from exc
    return {
        "GIT_AUTHOR_NAME": bot_name,
        "GIT_AUTHOR_EMAIL": bot_email,
        "GIT_COMMITTER_NAME": bot_name,
        "GIT_COMMITTER_EMAIL": bot_email,
    }


DOC_EDITORS = ("claude", "codex", "agy", "user")


def normalize_doc_editor(value):
    if not isinstance(value, str):
        return None
    key = value.strip().lower()
    if key == "antigravity":
        return "agy"
    if key in ("human", "richard"):
        return "user"
    return key if key in DOC_EDITORS else None


def commit_message_sha(meta):
    text = _read_commit_message(meta).replace("\r\n", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record_doc_submission(meta):
    meta["doc_submitted_sha"] = commit_message_sha(meta)
    meta.pop("doc_edit", None)
    meta.pop("doc_confirmation", None)
    save(meta)
    return meta["doc_submitted_sha"]


def _check_doc_edit_and_confirmation(meta, message, paths, *, doc_edited_by=None, doc_adopt=False,
                                     reason=None, sender="human"):
    from agoralib import baseline

    submitted_sha = meta.get("doc_submitted_sha")
    if submitted_sha is None:
        if doc_edited_by is not None or doc_adopt:
            print("ℹ️ 舊分派未記錄提交說明原稿雜湊（doc_submitted_sha），略過補寫具名與確認檢查。")
        _enforce_doc(meta, message, paths)
        return
    current_sha = commit_message_sha(meta)
    if current_sha == submitted_sha:
        meta.pop("doc_edit", None)
        meta.pop("doc_confirmation", None)
        _enforce_doc(meta, message, paths)
        return
    editor = normalize_doc_editor(doc_edited_by) if doc_edited_by is not None else None
    if doc_edited_by is not None and not editor:
        raise DocEditError(f"無效的補寫者身分：{doc_edited_by}（可用：{', '.join(DOC_EDITORS)}）")
    existing_edit = meta.get("doc_edit") if isinstance(meta.get("doc_edit"), dict) else {}
    if not editor:
        if existing_edit.get("edited_sha") == current_sha and normalize_doc_editor(existing_edit.get("by")):
            editor = normalize_doc_editor(existing_edit.get("by"))
        else:
            thread_name = Path(meta["thread"]).name if meta.get("thread") else "<討論串>"
            raise DocEditError(
                f"提交說明已被修改（與接手方原稿不符），請加上 --doc-edited-by <claude|codex|agy|user> 具名補寫者。\n"
                f"用法：agora finalize \"{thread_name}\" --dispatch-id {meta['dispatch_id']} "
                "--doc-edited-by <claude|codex|agy|user>"
            )
    if existing_edit.get("edited_sha") != current_sha or existing_edit.get("by") != editor:
        meta["doc_edit"] = {
            "by": editor,
            "original_sha": submitted_sha,
            "edited_sha": current_sha,
            "time": baseline.now(),
        }
        existing_conf = meta.get("doc_confirmation") if isinstance(meta.get("doc_confirmation"), dict) else {}
        if existing_conf.get("edited_sha") != current_sha:
            meta.pop("doc_confirmation", None)
    _enforce_doc(meta, message, paths)
    conf = meta.get("doc_confirmation") if isinstance(meta.get("doc_confirmation"), dict) else {}
    if doc_adopt:
        norm_sender = (sender or "").strip().lower()
        if norm_sender not in ("user", "human", "richard"):
            raise DocEditError("只有使用者（--from user）可以採認補寫的提交說明，AI 不能代替使用者採認。")
        if not reason or not reason.strip():
            raise DocEditError("--doc-adopt 必須提供非空的 --reason（使用者原話或理由）")
        meta["doc_confirmation"] = {
            "method": "user_adopted",
            "status": "confirmed",
            "by": "user",
            "reason": " ".join(reason.split()),
            "time": baseline.now(),
            "original_sha": submitted_sha,
            "edited_sha": current_sha,
        }
        meta.pop("error", None)
        save(meta)
        return
    if (conf.get("status") == "confirmed"
            and conf.get("edited_sha") == current_sha
            and conf.get("original_sha") == submitted_sha):
        return
    meta["commit_status"] = "needs_doc_confirmation"
    meta.pop("report_draft", None)
    save(meta)
    thread_name = Path(meta["thread"]).name if meta.get("thread") else "<討論串>"
    raise DocConfirmationRequired(
        f"提交說明已由 {editor} 補寫，需由原接手方確認技術主張（或由使用者執行 "
        f'agora finalize "{thread_name}" --dispatch-id {meta["dispatch_id"]} '
        f'--doc-edited-by {editor} --doc-adopt --reason "<使用者原話或理由>"）。'
    )


def finalize(meta, run_check, can_commit=lambda: True, *, accept_preexisting=False, reason=None, sender="human",
             doc_exempt=False, doc_edited_by=None, doc_adopt=False):
    """Called only after the CLI process has exited; commit the exact checked tree.

    Failed checks require complete base evidence and explicit host approval.
    A private index binds verification and approval to immutable content.
    """
    from agoralib import baseline
    if accept_preexisting and (not reason or not reason.strip()):
        raise WorktreeError("--accept-preexisting 必須提供非空的 --reason")
    if doc_exempt and (not reason or not reason.strip()):
        raise WorktreeError("--doc-exempt 必須提供非空的 --reason")
    if doc_adopt and (not reason or not reason.strip()):
        raise DocEditError("--doc-adopt 必須提供非空的 --reason（使用者原話或理由）")
    recover_commit(meta)
    target = validate(meta)
    if meta.get("commit_sha"):
        git(target, "read-tree", meta["commit_sha"])
        return meta
    if meta.get("commit_status") == "awaiting_acceptance":
        invalidate_acceptance(meta)
        save(meta)
    restore_context_files(meta)
    paths = _checked_paths(target, meta)
    message = _read_commit_message(meta)
    meta.pop("doc_exemption", None)
    if doc_exempt:
        meta["doc_exemption"] = {"by": sender, "reason": " ".join(reason.split()), "time": baseline.now()}
        meta.pop("doc_defects", None)
    else:
        _check_doc_edit_and_confirmation(
            meta, message, paths,
            doc_edited_by=doc_edited_by, doc_adopt=doc_adopt, reason=reason, sender=sender,
        )
    if not message:
        raise WorktreeError("缺少提交說明：請交代任務目的與測試範圍")
    tree = _task_tree(target, meta["base_sha"], paths)
    commit_env = _commit_identity_env(meta, target, retry_command="finalize")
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
    post_paths = checked_paths(meta)
    if _task_tree(target, meta["base_sha"], post_paths) != tree:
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
    if meta.get("commit_policy") == "user_approved":
        meta.update(commit_status="awaiting_acceptance", checked_rules_sha256=rules_digest(meta))
        save(meta)
        return meta
    return _commit_checked(meta, target, tree, message, can_commit, commit_env=commit_env)


def _commit_checked(meta, target, tree, message, can_commit, *, commit_env, acceptance=None):
    result = meta["check_result"]
    check_hash = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    trailers = [
        f"Agora-Dispatch: {meta['dispatch_id']}",
        f"Agora-Base: {meta['base_sha']}",
        f"Agora-Check: exit={result['exit_code']}; record-sha256={check_hash}",
        f"Agora-Check-Summary: {commitdoc.check_summary(meta, include_pytest=True)}",
    ]
    if result.get("exit_code") != 0:
        approval = meta["preexisting_approval"]
        trailers.extend([
            "Agora-Preexisting-Failures: " + ", ".join(approval["ids"]),
            f"Agora-Approval: by={approval['by']} reason={approval['reason']}",
        ])
    if meta.get("doc_exemption"):
        trailers.append(f"Agora-Doc-Exempt: {meta['doc_exemption']['reason']}")
    doc_edit = meta.get("doc_edit") if isinstance(meta.get("doc_edit"), dict) else {}
    doc_conf = meta.get("doc_confirmation") if isinstance(meta.get("doc_confirmation"), dict) else {}
    if doc_edit.get("by") and doc_conf.get("status") == "confirmed" and not meta.get("doc_exemption"):
        confirmed_val = "user-adopted" if doc_conf.get("method") == "user_adopted" else "worker"
        trailers.extend([
            f"Agora-Doc-Edited-By: {doc_edit['by']}",
            f"Agora-Doc-Confirmed: {confirmed_val}",
        ])
    if acceptance:
        trailers.append(f"Agora-Accepted-By: {acceptance['by']}")
    body = commitdoc.append_trailers(message, trailers)
    with tempfile.TemporaryDirectory(prefix="agora-commit-") as tmp:
        msg = Path(tmp) / "message.txt"
        msg.write_text(body, encoding="utf-8")
        git_kwargs = {"extra_env": commit_env} if commit_env else {}
        commit = git(target, "commit-tree", tree, "-p", meta["base_sha"], "-F", str(msg), **git_kwargs)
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
    if "commit_policy" in meta:
        meta["commit_intent"] = {"sha": commit, "rules_sha256": rules_digest(meta)}
        if acceptance:
            meta["commit_intent"]["acceptance"] = {**acceptance, "sha": commit}
        save(meta)
    if not can_commit():
        raise WorktreeError("已要求停止，成果保留但不提交")
    git(target, "update-ref", f"refs/heads/{meta['branch']}", commit, meta["base_sha"])
    if acceptance:
        meta["acceptance"] = {**acceptance, "sha": commit}
    meta.pop("commit_intent", None)
    meta.update(commit_sha=commit, commit_status="committed")
    save(meta)
    git(target, "read-tree", commit)
    return meta


def accept(meta, *, sender, instruction, claim=False, can_commit=lambda: True):
    from agoralib import baseline

    if not instruction or not instruction.strip():
        raise WorktreeError("--instruction 必須提供使用者原話")
    recover_commit(meta)
    if meta.get("commit_status") != "awaiting_acceptance":
        raise WorktreeError("分派不在 awaiting_acceptance 狀態")
    if meta.get("commit_policy") != "user_approved" or meta.get("checked_rules_sha256") != rules_digest(meta):
        invalidate_acceptance(meta)
        save(meta)
        raise WorktreeError("凍結的提交或驗證規則已改變，請重新驗證")
    target = Path(meta["worktree"])
    tree = meta["checked_tree"]
    head = git(target, "rev-parse", "HEAD") if claim else None
    validate(meta, claim_head=head)
    if claim:
        if git(target, "rev-list", "--parents", "-n", "1", head).split() != [head, meta["base_sha"]]:
            raise WorktreeError("認領的提交必須只有一個 parent 且等於 base_sha")
        if git(target, "rev-parse", f"{head}^{{tree}}") != tree:
            raise WorktreeError("認領的提交 tree 與 checked_tree 不符")
    if task_tree(meta, claim_head=head) != tree:
        raise WorktreeError("目前的 worktree tree 與 checked_tree 不符")
    result = meta.get("check_result") or {}
    if (result.get("status") in checkqueue.INTERRUPTED
            or (result.get("exit_code") != 0 and not baseline.approval_valid(meta, tree))):
        raise WorktreeError("缺少符合 checked_tree 的驗證證據")
    message = git(target, "show", "-s", "--format=%B", head).strip() if claim else _read_commit_message(meta)
    if claim or not meta.get("doc_exemption"):
        _enforce_doc(meta, message, checked_paths(meta, claim_head=head), record=False)
    if not message:
        raise WorktreeError("缺少非空的提交說明")
    acceptance = {"by": sender, "instruction": instruction, "time": baseline.now(), "claim": claim}
    if not can_commit():
        raise WorktreeError("已要求停止，請重新收尾")
    if not claim:
        commit_env = _commit_identity_env(meta, target, retry_command="accept")
        return _commit_checked(meta, target, tree, message, can_commit, commit_env=commit_env, acceptance=acceptance)
    validate(meta, claim_head=head)
    meta.update(commit_sha=head, commit_status="committed", acceptance={**acceptance, "sha": head})
    save(meta)
    return meta
