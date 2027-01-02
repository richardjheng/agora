"""Controlled `--no-ff` merge and post-merge cleanup for isolated dispatches.

Dispatches and finalize never auto-merge. Merging happens only when explicitly
requested by the user via `agora merge`. Cleanup removes only verified
rebuildable artifacts (virtualenv, Python caches, egg-info, and manifest-recorded
`build_outputs`), then removes the worktree while keeping the branch by default
(deleting it with `git branch -d` only when `--delete-branch` is specified).
"""

from __future__ import annotations

import copy
import json
import locale
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from agoralib import __version__, baseline, checkqueue, commitdoc, completions, config, detach, executables, jobs, parties, quota, shares, trust, worktree
_check_summary = commitdoc.check_summary

FAILED_TESTS_PREVIEW_LIMIT = 20
ENV_SUMMARY_KEYS = (
    "PYTHONPATH",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
    "VIRTUAL_ENV",
    "PYTHONNOUSERSITE",
    "PYTHONHOME",
)

IN_PROGRESS_FILES = (
    ("MERGE_HEAD", "merge"),
    ("REBASE_HEAD", "rebase"),
    ("rebase-merge", "rebase"),
    ("rebase-apply", "rebase"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
)

MERGE_ACTIVE = ("starting", "running", "merging", "checking", "cleaning")
MERGE_TERMINAL = ("done", "failed", "interrupted", "check_aborted", "check_timeout")
MERGE_START_GRACE = 60
MANIFEST_READ_RETRY_TIMEOUT = 5.0


class MergeError(RuntimeError):
    pass


class MergePreflightError(MergeError):
    """Host-only or argument preflight rejection before loading any dispatch."""


class MergeCheckBusy(MergeError):
    """An existing or replacement integration batch owns the merge record."""


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _git_run(root: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    task_roots = [env.get(worktree.CONTROL_ENV), env.get(worktree.WORK_ENV)]
    if all(task_roots) and Path(root).resolve() in [Path(p).resolve() for p in task_roots]:
        env = worktree.git_environment(env, task_roots)
    return subprocess.run(
        [executables.git(root), *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        env=env,
        **quota.NO_WINDOW,
    )


def ref_exists(root: Path, ref: str) -> bool:
    return _git_run(root, "rev-parse", "--verify", "--quiet", ref).returncode == 0


def is_ancestor(root: Path, ancestor_ref: str, descendant_ref: str) -> bool:
    proc = _git_run(root, "merge-base", "--is-ancestor", ancestor_ref, descendant_ref)
    return proc.returncode == 0


def _git_dir(root: Path) -> Path:
    raw = worktree.git(root, "rev-parse", "--git-dir")
    path = Path(raw)
    return (path if path.is_absolute() else (root / path)).resolve()


def in_progress_git_ops(root: Path) -> List[str]:
    gdir = _git_dir(root)
    ops: List[str] = []
    for marker, label in IN_PROGRESS_FILES:
        if (gdir / marker).exists() and label not in ops:
            ops.append(label)
    return ops


def _tracked_dirty_paths(root: Path) -> List[str]:
    raw = worktree.git(root, "status", "--porcelain", "--untracked-files=no", "-z")
    if not raw:
        return []
    entries = raw.split("\0")
    paths: List[str] = []
    i = 0
    while i < len(entries):
        item = entries[i]
        if not item:
            i += 1
            continue
        status = item[:2]
        path = item[3:]
        if path:
            paths.append(path)
        if "R" in status or "C" in status:
            i += 2
        else:
            i += 1
    return sorted(dict.fromkeys(paths))


def classify_worktree_files(target: Path, meta: dict) -> Dict[str, List[str]]:
    """Classify tracked changes, rebuildable artifacts, and blocking untracked/ignored files."""
    tracked = _tracked_dirty_paths(target)
    args = ("ls-files", "--others", "--exclude-standard", "--directory", "--no-empty-directory", "-z")
    untracked = worktree.git(target, *args).split("\0")
    ignored = worktree.git(target, *args, "--ignored").split("\0")
    target = target.resolve()
    others = sorted(set(untracked + ignored) - {""})
    build_outputs = set(worktree.normalize_build_outputs(meta.get("build_outputs")))
    context_hashes = meta.get("context_files") or {}
    indexed = set(filter(None, worktree.git(target, "ls-files", "--cached", "-z").split("\0")))
    tracked_dirs = {p.as_posix() for name in indexed for p in Path(name).parents}
    rebuildable: List[str] = []
    blocking: List[str] = []

    def classify(entry: str) -> None:
        name = entry.rstrip("/")
        if name in indexed:
            return
        path = target / name
        if path.is_symlink() or target not in path.resolve().parents:
            blocking.append(name)
            return
        directory = entry.endswith("/")
        parts = name.split("/")
        cache_parts = parts if directory else parts[:-1]
        generated = (any(worktree.rebuildable_directory(part) for part in cache_parts)
                     or parts[0] == ".venv"
                     or any(name == output or name.startswith(output + "/") for output in build_outputs)
                     or (not directory and name.endswith(".pyc")))
        context_match = (not directory and name in context_hashes and path.is_file()
                         and worktree._file_sha256(path) == context_hashes[name])
        if (generated or context_match) and name not in tracked_dirs:
            rebuildable.append(entry)
        elif directory:
            # Git can collapse a new or ignored parent containing only caches.
            children = list(path.iterdir())
            if not children and not generated:
                blocking.append(entry)
            for child in children:
                suffix = "/" if child.is_dir() and not child.is_symlink() else ""
                classify(child.relative_to(target).as_posix() + suffix)
        else:
            blocking.append(entry)

    for entry in others:
        classify(entry)
    return {
        "tracked": tracked,
        "rebuildable": sorted(dict.fromkeys(rebuildable)),
        "blocking": sorted(dict.fromkeys(blocking)),
    }


def _record_active(record: Optional[dict]) -> bool:
    if not isinstance(record, dict) or not record:
        return False
    if jobs.pid_alive(record.get("pid"), record.get("pid_started")):
        return True
    if record.get("status") == "starting":
        from agoralib import cli
        return cli.relay_alive(record)
    return False


def _ensure_no_live_process(state: dict, relay: Optional[dict], dispatch_id: str) -> Optional[str]:
    latest = state.get("relay") or {}
    finalizer = state.get("finalizer") or {}
    records = [r for r in (relay, latest if latest.get("dispatch_id") == dispatch_id else None,
                           finalizer if finalizer.get("dispatch_id") == dispatch_id else None) if isinstance(r, dict)]
    for rec in records:
        if jobs.pid_alive(rec.get("pid"), rec.get("pid_started")):
            return "分派接手或收尾程序仍在執行"
        if rec.get("status") == "starting" and _record_active(rec):
            return "分派程序正在啟動，請稍後再試"
    return None


def _verify_worktree_ownership(root: Path, target: Path, meta: dict, branch_exists: bool) -> None:
    expected_target = root.resolve() / ".agora" / "worktrees" / meta["dispatch_id"]
    if target.resolve() != expected_target:
        raise worktree.WorktreeError("worktree 位置不符")
    worktree.validate_branch_ownership(meta)
    if Path(worktree.git(target, "rev-parse", "--show-toplevel")).resolve() != target.resolve():
        raise worktree.WorktreeError("Git worktree 根目錄不符")
    if branch_exists:
        actual = worktree.git(target, "symbolic-ref", "--quiet", "--short", "HEAD")
        if actual != meta["branch"]:
            raise worktree.WorktreeError(f"worktree branch 不符（預期 {meta['branch']}，實際 {actual}）")
    def _common(path: Path) -> Path:
        return (path / worktree.git(path, "rev-parse", "--git-common-dir")).resolve()
    if _common(target) != _common(root):
        raise worktree.WorktreeError("worktree repository 不符")
    expected_sha = meta.get("commit_sha") or meta.get("base_sha")
    if expected_sha and worktree.git(target, "rev-parse", "HEAD") != expected_sha:
        raise worktree.WorktreeError("worktree HEAD 與已驗證提交不符")


def _sync_dispatch_records(thread: Path, meta: dict, *, locked_state: Optional[dict] = None) -> None:
    """Persist manifest and mirror updated merge/cleanup records to relay.json and state.json."""
    from agoralib import cli
    if locked_state is None and (thread / "state.json").is_file():
        with cli.thread_lock(thread, wait=cli.WORKER_LOCK_WAIT):
            _sync_dispatch_records(thread, meta, locked_state=cli.load_state(thread))
        return
    worktree.save(meta)
    dispatch_id = meta["dispatch_id"]
    latest = (locked_state or {}).get("relay") or {}
    if latest.get("dispatch_id") == dispatch_id:
        for key in ("merge_record", "cleanup_record", "report_draft"):
            if key in meta:
                latest[key] = meta[key]
        latest["updated"] = _now_str()
        cli.save_state(thread, locked_state)
        cli.archive_relay(thread, latest)
        completions.archive(thread, "relay", latest, locked_state.get("topic", ""))
        return
    relay_file = thread / "dispatches" / dispatch_id / "relay.json"
    if relay_file.is_file():
        try:
            archived = completions.read_object(relay_file)
            for key in ("merge_record", "cleanup_record", "report_draft"):
                if key in meta:
                    archived[key] = meta[key]
            archived["updated"] = _now_str()
            completions.atomic_write(relay_file, archived)
            completions.archive(thread, "relay", archived, (locked_state or {}).get("topic", ""))
        except (OSError, ValueError):
            pass


def _remove_artifact(target: Path, entry: str) -> None:
    norm = entry.rstrip("/")
    full = (target / norm)
    resolved_target = target.resolve()
    if full.is_symlink():
        raise worktree.WorktreeError(f"拒絕刪除符號連結：{norm}")
    resolved = full.resolve()
    if resolved == resolved_target or resolved_target not in resolved.parents:
        raise worktree.WorktreeError(f"拒絕刪除 worktree 外路徑：{norm}")
    if full.is_dir():
        for item in full.rglob("*"):
            if not item.is_symlink() and item.is_file():
                worktree.set_writable(item)
        shutil.rmtree(full)
    elif full.exists():
        worktree.set_writable(full)
        full.unlink()


def _prune_stale_worktree_metadata(root: Path) -> None:
    _git_run(root, "worktree", "prune")


def _cleanup_error(exc: Exception) -> str:
    detail = str(exc)
    if isinstance(exc, PermissionError) or re.search(
            r"permission denied|access (?:is )?denied|operation not permitted|拒絕存取", detail, re.IGNORECASE):
        return f"權限不足。若為沙箱建立的檔案，需要以較高權限刪除。{detail}"
    return detail


def describe_cleanup(cleanup_rec: Optional[dict]) -> str:
    """Human-readable summary of a cleanup_record for status, notes, and hook reports."""
    if not isinstance(cleanup_rec, dict) or not cleanup_rec.get("status"):
        return ""
    status = cleanup_rec["status"]
    if status == "cleaned":
        if cleanup_rec.get("branch_deleted"):
            return "已清理 worktree 與分支"
        return "已清理 worktree，分支保留"
    if status == "kept":
        return "保留 worktree 與分支"
    if status == "pending_retry":
        return "待重試"
    if status == "blocked":
        return "阻擋（未清理）"
    return str(status)


def _cleanup_evidence_reason(root: Path, meta: dict, relay: Optional[dict], branch_exists: bool) -> Optional[str]:
    """Require recorded completion evidence before treating a dispatch as safe to clean."""
    commit_status = meta.get("commit_status")
    commit_sha = meta.get("commit_sha")
    base_sha = meta.get("base_sha")
    relay = relay or {}
    if commit_status == "no_changes":
        if relay.get("status") != "done" or relay.get("commit_status") != "no_changes":
            return f"no_changes 分派尚未確認結案（狀態：{relay.get('status') or '未知'}）"
        if commit_sha or relay.get("commit_sha") or not base_sha:
            return "no_changes 紀錄與提交或基準 SHA 不一致"
        expected_sha = base_sha
    else:
        if (commit_status != "committed" or not isinstance(commit_sha, str)
                or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit_sha)
                or commit_sha == base_sha):
            return f"缺少有效的分派提交 SHA（狀態：{relay.get('status') or commit_status or '未知'}）"
        expected_sha = commit_sha

    branch_ref = f"refs/heads/{meta['branch']}"
    if branch_exists and worktree.git(root, "rev-parse", branch_ref) != expected_sha:
        return "分支目前 SHA 與分派記錄的提交或基準 SHA 不符"
    if commit_status == "committed":
        if not branch_exists:
            obj = _git_run(root, "cat-file", "-t", commit_sha)
            if obj.returncode != 0 or obj.stdout.strip() != "commit":
                return "分派提交 SHA 未指向 Git commit"
        source_branch = meta.get("source_branch") or ""
        source_ref = f"refs/heads/{source_branch}"
        if not source_branch or not ref_exists(root, source_ref):
            return f"找不到來源分支 {source_branch}"
        if not is_ancestor(root, commit_sha, source_ref):
            return f"分派提交尚未合併到 {source_branch}"
    return None


def cleanup_dispatch(
    root: Path,
    thread: Path,
    meta: dict,
    relay: Optional[dict] = None,
    state: Optional[dict] = None,
    *,
    delete_branch: bool = False,
    active_merge_job_id: Optional[str] = None,
) -> dict:
    """Safely clean a merged or completed no_changes dispatch's worktree."""
    root = root.resolve()
    if state is None:
        state = completions.read_object(thread / "state.json") if (thread / "state.json").is_file() else {}
    dispatch_id = meta.get("dispatch_id") or ""
    branch = meta.get("branch") or ""
    source_branch = meta.get("source_branch") or ""
    now = _now_str()
    merge_rec = meta.get("merge_record") or {}
    if merge_rec.get("check_in_progress"):
        return {"status": "blocked", "reason": "整合驗證進行中"}
    active_job = merge_rec.get("job")
    if (
        isinstance(active_job, dict)
        and active_job.get("status") in MERGE_ACTIVE
        and active_job.get("job_id") != active_merge_job_id
        and merge_job_liveness_status(active_job)[0] is True
    ):
        return {"status": "blocked", "reason": "合併作業進行中"}

    def _blocked(reason: str, tracked: Optional[List[str]] = None, blocking: Optional[List[str]] = None) -> dict:
        br_exists = ref_exists(root, f"refs/heads/{branch}") if branch else False
        rec = {
            "status": "blocked",
            "at": now,
            "worktree_removed": not Path(meta["worktree"]).exists() if meta.get("worktree") else True,
            "branch_deleted": not br_exists,
            "branch_kept": br_exists,
            "branch": branch,
            "commit_sha": meta.get("commit_sha"),
            "merge_sha": (meta.get("merge_record") or {}).get("merge_sha"),
            "reason": reason,
            "tracked_changes": list(tracked or []),
            "blocking_files": list(blocking or []),
        }
        if isinstance(meta.get("merge_record"), dict):
            meta["merge_record"]["branch_kept"] = br_exists
        meta["cleanup_record"] = rec
        _sync_dispatch_records(thread, meta)
        return rec

    def _pending_retry(error: str, wt_removed: bool, br_deleted: bool) -> dict:
        rec = {
            "status": "pending_retry",
            "at": now,
            "worktree_removed": wt_removed,
            "branch_deleted": br_deleted,
            "branch_kept": not br_deleted,
            "branch": branch,
            "commit_sha": meta.get("commit_sha"),
            "merge_sha": (meta.get("merge_record") or {}).get("merge_sha"),
            "error": error,
            "retryable": True,
        }
        if isinstance(meta.get("merge_record"), dict):
            meta["merge_record"]["branch_kept"] = not br_deleted
        meta["cleanup_record"] = rec
        _sync_dispatch_records(thread, meta)
        return rec

    # 1. Ownership & live-process checks
    try:
        worktree.validate_branch_ownership(meta)
    except worktree.WorktreeError as exc:
        return _blocked(str(exc))

    target = Path(meta["worktree"])
    expected_target = root / ".agora" / "worktrees" / dispatch_id
    if target.resolve() != expected_target.resolve():
        return _blocked("worktree 位置不符")

    active_reason = _ensure_no_live_process(state, relay, dispatch_id)
    if active_reason:
        return _blocked(active_reason)

    # 2. Re-check the recorded completion evidence before touching any files.
    branch_exists = ref_exists(root, f"refs/heads/{branch}")
    latest = state.get("relay") or {}
    if latest.get("dispatch_id") == dispatch_id:
        relay = latest
    if reason := _cleanup_evidence_reason(root, meta, relay, branch_exists):
        return _blocked(reason)
    merged = meta.get("commit_status") == "committed"

    # 3. Already cleaned?
    wt_exists = target.exists() or target.is_symlink()
    if not wt_exists and (not branch_exists or not delete_branch):
        branch_deleted = not branch_exists
        branch_kept = branch_exists
        rec = {
            "status": "cleaned",
            "at": (meta.get("cleanup_record") or {}).get("at") or now,
            "worktree_removed": True,
            "branch_deleted": branch_deleted,
            "branch_kept": branch_kept,
            "branch": branch,
            "commit_sha": meta.get("commit_sha"),
            "merge_sha": (meta.get("merge_record") or {}).get("merge_sha"),
            "merged": merged,
        }
        if merged and not (meta.get("merge_record") or {}).get("merged"):
            meta["merge_record"] = {
                "merged": True,
                "already_merged": True,
                "source_branch": source_branch,
                "branch": branch,
                "commit_sha": meta.get("commit_sha"),
                "detected_at": now,
                "branch_kept": branch_kept,
            }
        elif merged:
            meta["merge_record"]["branch_kept"] = branch_kept
        meta["cleanup_record"] = rec
        _sync_dispatch_records(thread, meta)
        return rec

    # 4. Worktree validation, conservative artifact check, and worktree removal first
    removed_artifacts: List[str] = []
    if wt_exists:
        if target.is_symlink():
            return _blocked("worktree 為符號連結，拒絕自動清理")
        try:
            _verify_worktree_ownership(root, target, meta, branch_exists)
        except worktree.WorktreeError as exc:
            return _blocked(str(exc))
        try:
            files = classify_worktree_files(target, meta)
        except (worktree.WorktreeError, OSError) as exc:
            return _blocked(f"無法檢查 worktree 檔案狀態：{_cleanup_error(exc)}")
        if files["tracked"] or files["blocking"]:
            parts = []
            if files["tracked"]:
                parts.append("未提交的已追蹤變更：" + ", ".join(files["tracked"]))
            if files["blocking"]:
                parts.append("未知的未追蹤或被忽略檔案：" + ", ".join(files["blocking"]))
            return _blocked("；".join(parts), tracked=files["tracked"], blocking=files["blocking"])
        for entry in files["rebuildable"]:
            try:
                _remove_artifact(target, entry)
                removed_artifacts.append(entry)
            except (OSError, worktree.WorktreeError) as exc:
                return _pending_retry(f"移除可重建產物 {entry} 失敗（待重試）：{_cleanup_error(exc)}",
                                      False, not branch_exists)
        # Re-check before removing worktree (no --force).
        try:
            remaining = classify_worktree_files(target, meta)
        except (worktree.WorktreeError, OSError) as exc:
            return _pending_retry(f"移除產物後重檢 worktree 失敗（待重試）：{_cleanup_error(exc)}",
                                  False, not branch_exists)
        if remaining["tracked"] or remaining["blocking"] or remaining["rebuildable"]:
            leftover = remaining["tracked"] + remaining["blocking"] + remaining["rebuildable"]
            return _pending_retry(f"移除可重建產物後仍有殘留檔案（待重試）：{', '.join(leftover)}", False, not branch_exists)
        try:
            worktree.git(root, "worktree", "remove", str(target))
        except (PermissionError, OSError, worktree.WorktreeError) as exc:
            return _pending_retry(f"移除 worktree 失敗（待重試）：{_cleanup_error(exc)}",
                                  not target.exists(), not branch_exists)
    else:
        _prune_stale_worktree_metadata(root)

    # 5. Delete branch using safe `git branch -d` only when requested (after worktree is removed)
    branch_deleted = not branch_exists
    if delete_branch and branch_exists:
        try:
            worktree.git(root, "branch", "-d", branch)
            branch_deleted = True
        except (PermissionError, OSError, worktree.WorktreeError) as exc:
            return _pending_retry(f"刪除分支 {branch} 失敗（待重試）：{exc}", True, False)
    branch_kept = not branch_deleted

    # 6. Persist final cleaned record while preserving all control records
    if merged and not (meta.get("merge_record") or {}).get("merged"):
        meta["merge_record"] = {
            "merged": True,
            "already_merged": True,
            "source_branch": source_branch,
            "branch": branch,
            "commit_sha": meta.get("commit_sha"),
            "detected_at": now,
            "branch_kept": branch_kept,
        }
    elif merged:
        meta["merge_record"]["branch_kept"] = branch_kept
    rec = {
        "status": "cleaned",
        "at": now,
        "worktree_removed": True,
        "branch_deleted": branch_deleted,
        "branch_kept": branch_kept,
        "branch": branch,
        "commit_sha": meta.get("commit_sha"),
        "merge_sha": (meta.get("merge_record") or {}).get("merge_sha"),
        "merged": merged,
        "removed_artifacts": removed_artifacts,
    }
    meta["cleanup_record"] = rec
    _sync_dispatch_records(thread, meta)
    return rec


def build_merge_message(topic: str, worker: Optional[str], thread_name: str, meta: dict, *, root: Optional[Path] = None) -> str:
    ai_label = parties.NAMES.get(worker or "", worker or "未知")
    title = (topic or thread_name).strip()
    header = f"合併：{title}（{ai_label}）"
    commit_sha = meta.get("commit_sha") or ""
    repo_root = Path(root) if root is not None else (Path(meta["control_root"]) if meta.get("control_root") else None)
    commit_msg = ""
    tree_sha = ""
    if repo_root is not None and commit_sha:
        msg_proc = _git_run(repo_root, "log", "-1", "--format=%B", commit_sha)
        if msg_proc.returncode == 0:
            commit_msg = msg_proc.stdout
        tree_proc = _git_run(repo_root, "rev-parse", f"{commit_sha}^{{tree}}")
        if tree_proc.returncode == 0:
            tree_sha = tree_proc.stdout.strip()

    parsed = commitdoc.parse(commit_msg)
    sections = parsed["sections"]
    has_sections = all(sections.get(field) for field in ("why", "evidence", "boundaries"))
    doc_trailers = parsed["doc_trailers"]
    doc_kind = "behavior"
    if len(doc_trailers) == 1 and doc_trailers[0] in ("behavior", "docs-only"):
        doc_kind = doc_trailers[0]

    meta_lines = [
        f"討論串：{thread_name}",
        f"原分支：{meta['branch']}",
    ]

    evidence_notes = [
        f"分派驗證對象：commit {commit_sha or '無'}／tree {tree_sha or '無'}",
        f"驗證結果摘要：{_check_summary(meta)}",
    ]
    preexisting = meta.get("preexisting_approval")
    if isinstance(preexisting, dict) and preexisting:
        by = preexisting.get("by") or "未知"
        reason = preexisting.get("reason") or "已核准"
        evidence_notes.append(f"已核准既有失敗：{reason}（核准者：{by}）")
    doc_exemption = meta.get("doc_exemption")
    if isinstance(doc_exemption, dict) and doc_exemption:
        by = doc_exemption.get("by") or "未知"
        reason = doc_exemption.get("reason") or "已核准"
        evidence_notes.append(f"提交說明例外：{reason}（核准者：{by}）")
    doc_edit = meta.get("doc_edit") if isinstance(meta.get("doc_edit"), dict) else {}
    doc_conf = meta.get("doc_confirmation") if isinstance(meta.get("doc_confirmation"), dict) else {}
    doc_edited_by = doc_edit.get("by") if (doc_edit.get("by") and doc_conf.get("status") == "confirmed") else None
    doc_confirmed = (
        ("user-adopted" if doc_conf.get("method") == "user_adopted" else "worker")
        if doc_edited_by else None
    )
    if not doc_edited_by and commit_msg:
        for line in commit_msg.splitlines():
            if line.startswith("Agora-Doc-Edited-By:"):
                doc_edited_by = line.split(":", 1)[1].strip() or None
            elif line.startswith("Agora-Doc-Confirmed:"):
                doc_confirmed = line.split(":", 1)[1].strip() or None
    if doc_edited_by:
        conf_label = doc_confirmed or "worker"
        reason_part = f"；理由：{doc_conf['reason']}" if doc_conf.get("reason") else ""
        evidence_notes.append(f"提交說明補寫：{doc_edited_by}（確認：{conf_label}{reason_part}）")
    evidence_notes.append("整合驗證：整合驗證將在合併結果上執行，結果記錄於分派 manifest 的 merge_record")

    summary = parsed["summary"]
    evidence_body = "\n".join(f"- {note}" for note in evidence_notes)
    if has_sections:
        meta_lines.append(f"原提交摘要：{summary}")
        why_body = sections["why"]
        evidence_body = sections["evidence"] + "\n\n" + evidence_body
        boundaries_body = sections["boundaries"]
    else:
        why_body = f"合併分派「{title}」。原提交未採用三段格式。\n原提交摘要：{summary or '無法取得'}"
        boundaries_body = "範圍為原分支相對分派 base 的變更。回滾時以此合併 commit 的第一父提交為主線執行 revert。"

    body_text = "\n\n".join([
        "\n".join(meta_lines),
        f"## 為什麼\n{why_body}",
        f"## 證據\n{evidence_body}",
        f"## 邊界\n{boundaries_body}",
    ])

    trailers = [
        f"Agora-Dispatch: {meta['dispatch_id']}",
        f"Agora-Branch: {meta['branch']}",
    ]
    if commit_sha:
        trailers.append(f"Agora-Commit: {commit_sha}")
    trailers.append(f"Agora-Doc: {doc_kind}")
    if doc_edited_by:
        trailers.append(f"Agora-Doc-Edited-By: {doc_edited_by}")
    if doc_confirmed:
        trailers.append(f"Agora-Doc-Confirmed: {doc_confirmed}")
    paragraphs = [header, body_text]
    if parsed["issue_references"]:
        paragraphs.append("\n".join(parsed["issue_references"]))
    paragraphs.append("\n".join(trailers))
    return "\n\n".join(paragraphs) + "\n"


def _collect_environment_summary(python: str, command, cwd: Path, env: dict) -> dict:
    return parties.redact({
        "agora_version": __version__,
        "python": python,
        "command": command,
        "cwd": str(cwd),
        "stdout_encoding": getattr(sys.stdout, "encoding", None) or "<未知>",
        "locale_encoding": locale.getpreferredencoding(False) or "<未知>",
        "env": {
            key: (env[key] if key in env else "<未設定>")
            for key in ENV_SUMMARY_KEYS
        },
    })


def _extract_failed_tests(output: str, check_command, exit_code: Optional[int], check_framework=None, *, workspace: Optional[Path] = None) -> Tuple[List[str], bool, Optional[str]]:
    if not output:
        return [], False, None
    code = 1 if exit_code is None else exit_code
    if check_framework is not None:
        if isinstance(check_framework, dict) and check_framework.get("output") in config.CHECK_FRAMEWORK_OUTPUTS:
            fw = check_framework["output"]
            try:
                parsed = baseline.parse(output, fw, code)
            except Exception as exc:
                if workspace is not None:
                    try:
                        from agoralib import cli
                        cli.record_report_event(
                            workspace,
                            {
                                "type": "check_framework_crash",
                                "operation": "check_framework",
                                "kind": "parse_crash",
                                "error": exc,
                                "summary": f"merge 整合驗證的 check_framework 輸出解析崩潰（{type(exc).__name__}）。",
                                "feature": f"merge_check_framework_parse:{fw}:{type(exc).__name__}",
                                "evidence": {"error": str(exc), "framework": fw},
                            },
                        )
                    except Exception:
                        pass
                return [], False, None
            ids = parsed["ids"] if parsed["complete"] else [t for t in parsed["ids"] if baseline.valid_test_id(t, fw)]
            return ids, parsed["complete"], (fw if parsed["complete"] or ids else None)
        return [], False, None
    frameworks: List[str] = []
    if check_command:
        try:
            selected = baseline.plan(check_command)
            frameworks.append(selected["framework"])
        except ValueError:
            label = check_command if isinstance(check_command, str) else " ".join(str(x) for x in check_command)
            if "pytest" in label.lower():
                frameworks.append("pytest")
            if "unittest" in label.lower():
                frameworks.append("unittest")
    for fw in ("unittest", "pytest"):
        if fw not in frameworks:
            frameworks.append(fw)
    best: Tuple[List[str], bool, Optional[str]] = ([], False, None)
    for fw in frameworks:
        parsed = baseline.parse(output, fw, code)
        if parsed["complete"]:
            return parsed["ids"], True, fw
        if parsed["ids"] and not best[0]:
            best = (parsed["ids"], False, fw)
    return best


def _format_check_evidence(check_result: dict) -> List[str]:
    lines: List[str] = []
    failed = check_result.get("failed_tests") or []
    if failed:
        total = len(failed)
        shown = failed[:FAILED_TESTS_PREVIEW_LIMIT]
        if total > FAILED_TESTS_PREVIEW_LIMIT:
            lines.append(f"失敗／錯誤測試（共 {total} 項，列出前 {FAILED_TESTS_PREVIEW_LIMIT} 項）：")
        else:
            lines.append(f"失敗／錯誤測試（共 {total} 項）：")
        for test_id in shown:
            lines.append(f"  - {test_id}")
        if total > FAILED_TESTS_PREVIEW_LIMIT:
            log_path = check_result.get("test_log") or check_result.get("log") or ""
            suffix = f"：{log_path}" if log_path else ""
            lines.append(f"  …其餘 {total - FAILED_TESTS_PREVIEW_LIMIT} 項請見完整紀錄{suffix}")
    log_path = check_result.get("log")
    test_log_path = check_result.get("test_log")
    if log_path and test_log_path:
        lines.append(f"完整紀錄：{log_path}｜測試輸出：{test_log_path}")
    elif log_path:
        lines.append(f"完整紀錄：{log_path}")
    elif test_log_path:
        lines.append(f"測試輸出：{test_log_path}")
    timing = check_result.get("timing") or {}
    if timing.get("wait_seconds") is not None or timing.get("run_seconds") is not None:
        parts = []
        if timing.get("wait_seconds") is not None:
            parts.append(f"等待槽位 {timing['wait_seconds']:.2f}s")
        if timing.get("run_seconds") is not None:
            parts.append(f"實際執行 {timing['run_seconds']:.2f}s")
        if timing.get("total_seconds") is not None:
            parts.append(f"總計 {timing['total_seconds']:.2f}s")
        lines.append("驗證耗時：" + "，".join(parts))
    return lines


def _main_check_environment(root: Path, record_path: Optional[Path] = None) -> Tuple[str, dict]:
    env = dict(os.environ)

    def in_dispatch(path: str) -> bool:
        if not path:
            return False
        absolute = Path(path).absolute()
        return config.resolve_control_root(absolute) != absolute

    python = sys.executable
    if in_dispatch(python):
        python = sys._base_executable
    for key in ("PATH", "PYTHONPATH"):
        if key in env:
            env[key] = os.pathsep.join(path for path in env[key].split(os.pathsep) if not in_dispatch(path))
    if in_dispatch(env.get("VIRTUAL_ENV", "")):
        env.pop("VIRTUAL_ENV")
        env.pop("PYTHONNOUSERSITE", None)
    for key in (
        worktree.WORK_ENV,
        worktree.CONTROL_ENV,
        worktree.DISPATCH_ENV,
        worktree.MANIFEST_ENV,
        parties.LOCKED_ENV,
        parties.NESTED_ENV,
        baseline.RECORD_ENV,
        checkqueue.INTEGRATION_CONTEXT_ENV,
    ):
        env.pop(key, None)
    env["AGORA_WORKSPACE"] = str(root)
    env[worktree.INTEGRATION_CHECK_ENV] = "1"
    if record_path is not None:
        env[baseline.RECORD_ENV] = str(record_path)
    return python, env


def run_main_check(
    root: Path,
    record_dir: Optional[Path] = None,
    *,
    dispatch=None,
    batch_id=None,
    priority: Optional[str] = None,
) -> dict:
    """Run `agora check` once in the main workspace as post-merge integration verification."""
    try:
        approval = trust.ensure_trusted(root)
    except trust.TrustError as exc:
        raise MergePreflightError(str(exc)) from exc
    target_dir = Path(record_dir) if record_dir is not None else (root / ".agora" / "integration-checks")
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = f"integration-check-{stamp}-{uuid.uuid4().hex[:8]}"
    record = target_dir / f"{stem}.json"
    log = target_dir / f"{stem}.log"
    test_log = target_dir / f"{stem}.tests.log"

    python, env = _main_check_environment(root, record_path=record)
    batch_id = batch_id or uuid.uuid4().hex
    effective_priority = (
        checkqueue.normalize_priority(priority) if priority is not None else checkqueue.record_priority(dispatch)
    )
    context = {"batch_id": batch_id, "priority": effective_priority}
    if dispatch:
        context.update({
            "thread": dispatch["thread"], "dispatch_id": dispatch["dispatch_id"],
            "check_timeout_seconds": config.check_timeout_seconds(dispatch.get("commands") or {}),
        })
    env[checkqueue.INTEGRATION_CONTEXT_ENV] = json.dumps(context)
    command = [python, str(parties.AGORA_ROOT / "agora.py"), "--workspace", str(root), "check"]
    try:
        trust.ensure_trusted(root, expected_fingerprint=approval["fingerprint"])
    except trust.TrustError as exc:
        raise MergePreflightError(str(exc)) from exc
    outer_start = time.monotonic()
    proc = subprocess.run(
        command,
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        **quota.NO_WINDOW,
    )
    total_seconds = round(max(0.0, time.monotonic() - outer_start), 3)
    output = proc.stdout + proc.stderr
    evidence = completions.read_object(record)
    raw = evidence.get("output", output)
    log.write_text(output, encoding="utf-8")
    test_log.write_text(raw, encoding="utf-8")

    check_command = evidence.get("check_command")
    check_framework = evidence.get("check_framework")
    if check_framework is None:
        check_framework = config.load(root).get("check_framework")
    test_exit_code = evidence.get("exit_code")
    if evidence.get("status") in checkqueue.INTERRUPTED:
        failed_tests, failed_complete, failed_framework = [], False, None
    else:
        failed_tests, failed_complete, failed_framework = _extract_failed_tests(
            raw, check_command, test_exit_code if test_exit_code is not None else proc.returncode,
            check_framework=check_framework, workspace=root,
        )

    env_summary = evidence.get("environment")
    if not isinstance(env_summary, dict):
        env_summary = _collect_environment_summary(python, check_command or command, root, env)
    else:
        env_summary = parties.redact(env_summary)

    timing = {
        "wait_seconds": evidence.get("wait_seconds"),
        "run_seconds": evidence.get("run_seconds"),
        "total_seconds": total_seconds,
    }
    return {
        "exit_code": proc.returncode,
        "batch_id": batch_id,
        **{key: evidence.get(key) for key in ("status", "timeout_seconds")},
        "command": parties.redact(command),
        "check_command": parties.redact(check_command) if check_command is not None else None,
        "time": _now_str(),
        "log": str(log),
        "test_log": str(test_log),
        "record": str(record) if record.is_file() else None,
        "output_tail": checkqueue.output_tail(output),
        "complete": evidence.get("complete", False),
        "syntax_errors": evidence.get("syntax_errors"),
        "test_exit_code": test_exit_code,
        "failed_tests": failed_tests,
        "failed_tests_complete": failed_complete,
        "failed_tests_framework": failed_framework,
        "environment": env_summary,
        "timing": timing,
    }


def _load_target_dispatch(ws, thread: Path, state: dict, dispatch_id: Optional[str]) -> Tuple[str, dict, dict, dict]:
    latest = state.get("relay") or {}
    key = dispatch_id or latest.get("dispatch_id")
    if not key or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key):
        raise MergeError("沒有有效的隔離分派 ID，請確認討論串或 --dispatch-id")
    directory = thread / "dispatches" / key
    meta = completions.read_object(directory / "manifest.json")
    if (
        meta.get("dispatch_id") != key
        or meta.get("control_root") != str(ws.control_root.resolve())
        or meta.get("thread") != str(thread.resolve())
        or meta.get("manifest") != str(directory / "manifest.json")
        or meta.get("commit_message") != str(directory / "commit-message.md")
    ):
        raise MergeError("隔離分派紀錄與工作區／討論串不符，請檢查 manifest")
    relay = latest if latest.get("dispatch_id") == key else completions.read_object(directory / "relay.json")
    if relay:
        try:
            meta = worktree.load(relay)
        except worktree.WorktreeError as exc:
            raise MergeError(str(exc)) from exc
    return key, meta, relay, latest


def _unmerged_files(root: Path) -> List[str]:
    proc = _git_run(root, "diff", "--name-only", "--diff-filter=U", "-z")
    if proc.returncode != 0 or not proc.stdout:
        return []
    return sorted(p for p in proc.stdout.split("\0") if p)


def _merged_tree_preview(root: Path, commit_sha: str) -> Tuple[Optional[str], Optional[str], bool]:
    """Compute merged tree via `git merge-tree --write-tree HEAD <commit_sha>`.

    Returns `(tree_sha, unsupported_reason, has_conflict)`.
    """
    try:
        proc = _git_run(root, "merge-tree", "--write-tree", "HEAD", commit_sha)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"無法執行 git merge-tree（{exc}）", False
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    first = lines[0] if lines else ""
    is_oid = bool(re.fullmatch(r"[0-9a-fA-F]{40,64}", first))
    if proc.returncode == 0 and is_oid:
        return first, None, False
    combined = (stdout + "\n" + stderr).strip()
    if proc.returncode == 1 and (is_oid or "CONFLICT" in combined):
        return None, None, True
    detail = [line.strip() for line in (stderr or stdout).splitlines() if line.strip()]
    reason = detail[0][:200] if detail else f"exit={proc.returncode}"
    return None, f"git merge-tree --write-tree 無法使用（{reason}）", False


def _read_tree_blob(root: Path, tree_sha: str, rel_path: str) -> Optional[str]:
    """Read a blob file from a git tree object; return None if missing or not a blob."""
    proc = _git_run(root, "cat-file", "blob", f"{tree_sha}:{rel_path}")
    return proc.stdout if proc.returncode == 0 else None


def integration_check_liveness(progress: Optional[dict], *, host: Optional[str] = None) -> Optional[bool]:
    """判斷 merge_record.check_in_progress 的程序存活狀態（唯讀，不修改紀錄）。

    回傳 True（存活）、False（確認已不在或 PID 重用）、None（不同主機或缺少身分資訊，無法確認）。
    """
    if not isinstance(progress, dict) or not progress:
        return None
    current_host = host if host is not None else socket.gethostname()
    same_host = (progress.get("host") or "").casefold() == current_host.casefold()
    pid = progress.get("pid")
    pid_started = progress.get("pid_started")
    if same_host and pid and pid_started is not None:
        return jobs.pid_alive(pid, pid_started)
    return None


def merge_worker_liveness(job: Optional[dict], *, host: Optional[str] = None) -> Optional[bool]:
    """判斷 merge_record.job 的背景 worker 存活狀態（唯讀）。

    必須能讀取系統程序建立時間並與 pid_started 吻合才判定為 True；
    讀不到建立時間或不同主機時回傳 None，絕不依開機時間後備判定為存活。
    """
    if not isinstance(job, dict) or not job:
        return None
    current_host = host if host is not None else socket.gethostname()
    same_host = (job.get("host") or "").casefold() == current_host.casefold()
    pid = job.get("pid")
    pid_started = job.get("pid_started")
    if not same_host or not pid or pid_started is None:
        return None
    if not jobs.pid_alive(pid, pid_started):
        return False
    created = jobs.pid_started(pid)
    if created is None:
        return None
    try:
        return abs(float(created) - float(pid_started)) < 2
    except (TypeError, ValueError):
        return None


def merge_job_is_starting_grace(job: Optional[dict], *, now: Optional[float] = None) -> bool:
    """剛寫入合併請求、尚未記下 worker PID 且仍在 60 秒啟動寬限內。"""
    if not isinstance(job, dict) or job.get("status") != "starting":
        return False
    if job.get("pid"):
        return False
    requested_ts = job.get("requested_ts") or job.get("started_ts") or 0
    try:
        elapsed = (time.time() if now is None else now) - float(requested_ts)
    except (TypeError, ValueError):
        return False
    return elapsed < MERGE_START_GRACE


def merge_job_liveness_status(
    job: Optional[dict], *, host: Optional[str] = None, now: Optional[float] = None
) -> Tuple[Optional[bool], str]:
    """回傳 (存活狀態 True/False/None, 原因碼)。"""
    if not isinstance(job, dict) or not job:
        return None, "missing"
    if job.get("status") == "starting" and not job.get("pid"):
        if merge_job_is_starting_grace(job, now=now):
            return True, "starting_grace"
        return False, "start_timeout"
    alive = merge_worker_liveness(job, host=host)
    if alive is True:
        return True, "alive"
    if alive is False:
        return False, "dead"
    return None, "unknown"


def _default_merge_recovery_command(thread: Path, dispatch_id: str, job: Optional[dict] = None) -> str:
    return f'agora merge "{thread.name}" --dispatch-id {dispatch_id}'


def merge_jobs_in_thread(thread: Path, relay: Optional[dict] = None) -> Dict[str, dict]:
    """讀取討論串內所有分派的 merge_record.job。"""
    return {
        did: job
        for did, meta, _ in _thread_dispatches(thread, {"relay": relay or {}})
        if isinstance((meta.get("merge_record") or {}).get("job"), dict)
        and (job := meta["merge_record"]["job"]).get("job_id")
    }


def merge_completion_record(
    thread: Path,
    meta: dict,
    job: dict,
    *,
    status_override: Optional[str] = None,
    error_override: Optional[str] = None,
) -> dict:
    """組裝供 completions.event / completions.archive 使用的 merge 紀錄（以 job_id 去重）。"""
    did = meta.get("dispatch_id") or job.get("dispatch_id") or ""
    mr = meta.get("merge_record") or {}
    status = status_override or job.get("status")
    rec_cmd = job.get("recovery_command") or mr.get("recovery_command") or meta.get("recovery_command")
    if status in ("interrupted", "check_aborted", "check_timeout", "failed") and not rec_cmd and did:
        rec_cmd = _default_merge_recovery_command(thread, did, job)
    cr = mr.get("check_result") if isinstance(mr.get("check_result"), dict) else None
    batch_id = (
        (mr.get("check_in_progress") or {}).get("batch_id")
        or (cr or {}).get("batch_id")
        or job.get("batch_id")
    )
    return {
        "job_id": job.get("job_id"),
        "dispatch_id": did,
        "batch_id": batch_id,
        "status": status,
        "branch": meta.get("branch") or job.get("source_branch"),
        "target_branch": meta.get("source_branch") or job.get("target_branch"),
        "commit_sha": meta.get("commit_sha") or job.get("source_commit"),
        "merge_sha": mr.get("merge_sha"),
        "already_merged": mr.get("already_merged"),
        "error": error_override if error_override is not None else job.get("error"),
        "check_result": cr,
        "check_passed": mr.get("check_passed"),
        "merge_record": mr,
        "cleanup_record": meta.get("cleanup_record"),
        "recovery_command": rec_cmd,
        "check_priority": meta.get("check_priority") or mr.get("check_priority"),
        "target_moved": bool(mr.get("target_moved") or job.get("target_moved")),
        "started_ts": job.get("started_ts") or job.get("requested_ts"),
    }


def _owned_merge_job(meta: dict, job_id: Optional[str]) -> bool:
    if job_id is None:
        return True
    job = (meta.get("merge_record") or {}).get("job")
    return isinstance(job, dict) and job.get("job_id") == job_id


def _check_job_replacement(root: Path, thread: Path, job: dict, progress: Optional[dict], host: str, force: bool) -> str:
    """檢查進行中的 merge worker 是否可接手；仍在執行或身分不明時丟出 MergeCheckBusy。"""
    alive, reason_code = merge_job_liveness_status(job, host=host)
    same_host = (job.get("host") or "").casefold() == host.casefold()
    pid = job.get("pid")
    batch_id = (progress or {}).get("batch_id") or job.get("batch_id")
    identity = (
        f"作業 {job.get('job_id')}、主機 {job.get('host') or '未知'}、"
        f"PID {pid or '未知'}、請求時間 {job.get('requested_at') or '未知'}"
    )
    if force:
        if same_host and alive is not False:
            print(f'舊作業可能仍在本機執行，可先用 agora recall "{thread.name}" --abort-check 中止驗證。',
                  file=sys.stderr)
        return f"主持方以 --force-recheck 接手合併作業（{identity}）。"
    if alive is False:
        label = "啟動寬限已逾時" if reason_code == "start_timeout" else "原程序已結束或 PID 已被重用"
        return f"已清除殘留的合併作業登記（{identity}，{label}），將重新執行。"
    if alive is None:
        raise MergeCheckBusy(
            f"無法確認合併作業程序身分（{identity}）。"
            f'請用 agora status "{thread.name}" 查看。主持方可加 --force-recheck 接手。'
        )
    if reason_code == "starting_grace":
        raise MergeCheckBusy(
            f'合併作業正在啟動中（作業 {job.get("job_id")}）。請用 agora status "{thread.name}" 查看。'
        )
    verification = None
    if batch_id:
        try:
            verification = next(
                (entry for entry in checkqueue.matching_verifications(root, thread)
                 if entry.get("kind") == "merge" and entry.get("batch_id") == batch_id),
                None,
            )
        except (OSError, TimeoutError):
            pass
    progress_view = progress if isinstance(progress, dict) and progress else {
        "batch_id": batch_id or job.get("job_id"),
        "pid": pid,
        "started_at": job.get("accepted_at") or job.get("requested_at") or "",
        "priority": job.get("priority") or "normal",
    }
    details = checkqueue.integration_progress_details(progress_view, verification)
    raise MergeCheckBusy(f'合併作業已在進行（{details}）。請用 agora status "{thread.name}" 查看。')


def _check_batch_replacement(root: Path, thread: Path, progress: dict, host: str, force: bool) -> str:
    """Explain a replacement or raise if the existing batch still has ownership."""
    same_host = (progress.get("host") or "").casefold() == host.casefold()
    pid = progress.get("pid")
    alive = integration_check_liveness(progress, host=host)
    identity = (f"批次 {progress['batch_id']}、主機 {progress.get('host') or '未知'}、"
                f"PID {pid or '未知'}、開始時間 {progress.get('started_at') or '未知'}")
    if force:
        if same_host and alive is not False:
            print(f'舊批次可能仍在本機驗證，可先用 agora recall "{thread.name}" --abort-check 中止它。',
                  file=sys.stderr)
        return f"主持方以 --force-recheck 接手整合驗證（{identity}）。"
    if alive is False:
        return f"已清除殘留的整合驗證登記（{identity}）。原程序已結束或 PID 已被重用，將重新驗證。"
    if alive is None:
        raise MergeCheckBusy(
            f"無法確認整合驗證程序身分（{identity}）。"
            f'請用 agora status "{thread.name}" 查看。主持方可加 --force-recheck 接手。'
        )
    verification = None
    try:
        verification = next((entry for entry in checkqueue.matching_verifications(root, thread)
                             if entry.get("kind") == "merge" and entry.get("batch_id") == progress["batch_id"]), None)
    except (OSError, TimeoutError):
        pass
    details = checkqueue.integration_progress_details(progress, verification)
    raise MergeCheckBusy(f'整合驗證已在進行（{details}）。請用 agora status "{thread.name}" 查看。')


def _owned_check_record(meta: dict, batch_id: str) -> Optional[dict]:
    record = meta.get("merge_record") or {}
    if (record.get("check_in_progress") or {}).get("batch_id") == batch_id:
        return record
    return None


def _clear_check_batch(thread: Path, manifest: Path, batch_id: str, state: dict) -> None:
    """Clear a reservation left by an exception while the merge locks are held."""
    current = completions.read_object(manifest)
    record = _owned_check_record(current, batch_id)
    if record is not None:
        del record["check_in_progress"]
        _sync_dispatch_records(thread, current, locked_state=state)


def _preflight_merge_environment(
    ws,
    root: Path,
    meta: dict,
    commit_sha: str,
) -> List[str]:
    from agoralib import cli

    main_ws = cli.Workspace(root)
    incoming = {}
    if not main_ws.config().get("check"):
        changed = worktree.git(root, "diff", "--name-only", "--no-renames", "-z",
                               meta["base_sha"], commit_sha, "--", *cli.PYTEST_CONFIG_FILES)
        for path in filter(None, changed.split("\0")):
            before = _git_run(root, "show", f"{meta['base_sha']}:{path}")
            after = _git_run(root, "show", f"{commit_sha}:{path}")
            # A dispatch that changes an unrelated pyproject section
            # must not mask a pytest section already added on main.
            marker = cli.PYTEST_CONFIG_FILES[path]
            if marker is None or ((marker in before.stdout) != (marker in after.stdout)):
                incoming[path] = after.stdout if after.returncode == 0 else None
    tree_sha, tree_error, _tree_conflict = _merged_tree_preview(root, commit_sha)
    tree_reader = (lambda rel_path, _t=tree_sha: _read_tree_blob(root, _t, rel_path)) if tree_sha else None
    python, env = _main_check_environment(root)
    try:
        return cli.preflight_integration_check(
            main_ws,
            python,
            env,
            incoming,
            Path(meta["worktree"]),
            merged_tree_reader=tree_reader,
            merged_tree_error=tree_error,
        ) or []
    except ValueError as exc:
        raise MergeError(str(exc)) from exc


def _validate_merge_preconditions(
    ws,
    root: Path,
    thread: Path,
    state: dict,
    dispatch_id: Optional[str],
    *,
    force_recheck: bool = False,
    job_id: Optional[str] = None,
) -> dict:
    """Validate dispatch, ownership, active merge/check state, and main repo cleanliness."""
    from agoralib import cli

    key, meta, relay, latest = _load_target_dispatch(ws, thread, state, dispatch_id)

    # 1. Verify relay finished and no live process
    active_reason = _ensure_no_live_process(state, relay, key)
    if active_reason:
        raise MergeError(f"{active_reason}，請等程序結束或先 recall 後再合併")
    if relay and relay.get("status") in cli.RELAY_ACTIVE:
        raise MergeError(f"分派尚未結束（狀態：{relay.get('status')}），拒絕合併")
    if latest.get("dispatch_id") == key and latest.get("status") in cli.RELAY_ACTIVE:
        raise MergeError(f"分派尚未結束（狀態：{latest.get('status')}），拒絕合併")

    # 2. Verify commit_status=committed, branch ownership, and branch SHA == commit_sha
    if meta.get("commit_status") == "awaiting_acceptance":
        raise MergeError(f'分派仍待使用者核准。請使用 agora accept "{thread.name}" --dispatch-id {key}'
                         ' --from user --instruction "<使用者原話>"')
    if meta.get("commit_status") != "committed" or not meta.get("commit_sha"):
        raise MergeError(
            f"此分派尚未完成驗證與提交（commit_status={meta.get('commit_status') or '未提交'}），不可合併"
        )
    try:
        trust.ensure_trusted(root, interactive=False)
    except trust.TrustError as exc:
        raise MergePreflightError(str(exc)) from exc
    try:
        worktree.validate_branch_ownership(meta)
    except worktree.WorktreeError as exc:
        raise MergeError(str(exc)) from exc

    branch = meta["branch"]
    commit_sha = meta["commit_sha"]
    source_branch = meta.get("source_branch") or ""

    # Report existing worker/verification even if the main workspace has changed.
    prior_merge = meta.get("merge_record") or {}
    progress = prior_merge.get("check_in_progress")
    existing_job = prior_merge.get("job")
    host = socket.gethostname()
    replacement_note = ""
    if (
        isinstance(existing_job, dict)
        and existing_job.get("status") in MERGE_ACTIVE
        and existing_job.get("job_id") != job_id
    ):
        replacement_note = _check_job_replacement(root, thread, existing_job, progress, host, force_recheck)
    elif progress:
        replacement_note = _check_batch_replacement(root, thread, progress, host, force_recheck)

    # 3. Verify main workspace branch == source_branch
    try:
        current_branch = worktree.git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    except worktree.WorktreeError as exc:
        raise MergeError(f"主工作區目前為 detached HEAD，請先切回 {source_branch} 再合併") from exc
    if not current_branch or current_branch != source_branch:
        raise MergeError(f"主工作區目前分支為 {current_branch or '(detached)'}，與分派來源分支 {source_branch} 不符")

    # 4. Verify no in-progress merge / rebase / cherry-pick
    ops = in_progress_git_ops(root)
    if ops:
        raise MergeError(f"主工作區有進行中的 Git 操作（{'／'.join(ops)}），請先完成或中止後再合併")

    # 5. Verify main workspace has no uncommitted tracked changes
    dirty = _tracked_dirty_paths(root)
    if dirty:
        raise MergeError("主工作區有未提交的已追蹤變更，請先提交或處理後再合併：" + ", ".join(dirty))

    # 6. Verify branch ref SHA matches committed commit_sha (unless already merged & deleted)
    branch_ref = f"refs/heads/{branch}"
    branch_exists = ref_exists(root, branch_ref)
    if branch_exists:
        branch_sha = worktree.git(root, "rev-parse", branch_ref)
        if branch_sha != commit_sha:
            raise MergeError(
                f"分支 {branch} 目前 SHA（{branch_sha[:12]}）與已驗證提交的 commit_sha（{commit_sha[:12]}）不符，拒絕合併"
            )
    else:
        if not is_ancestor(root, commit_sha, "HEAD"):
            raise MergeError(f"找不到分派分支 {branch}，無法合併")

    already_merged = is_ancestor(root, commit_sha, "HEAD")
    return {
        "key": key,
        "meta": meta,
        "relay": relay,
        "latest": latest,
        "branch": branch,
        "branch_ref": branch_ref,
        "commit_sha": commit_sha,
        "source_branch": source_branch,
        "prior_merge": prior_merge,
        "progress": progress,
        "host": host,
        "replacement_note": replacement_note,
        "already_merged": already_merged,
    }


def _check_merge_args_and_trust(ws, *, keep: bool, delete_branch: bool, force_recheck: bool,
                                 priority: Optional[str], priority_reason: Optional[str]) -> Tuple[Path, Optional[str], str]:
    from agoralib import cli

    if keep and delete_branch:
        raise MergePreflightError("--keep 與 --delete-branch 不能同時使用")
    if force_recheck and (os.getenv(worktree.MANIFEST_ENV) or os.getenv(worktree.DISPATCH_ENV)):
        raise MergePreflightError("只有主持方可用 merge --force-recheck。")
    if priority is not None or priority_reason is not None:
        if (os.getenv(worktree.MANIFEST_ENV) or os.getenv(worktree.DISPATCH_ENV)
                or os.getenv(worktree.WORK_ENV) or os.getenv(parties.NESTED_ENV)):
            raise MergePreflightError("只有主持方可用 merge --priority。")
        try:
            priority, priority_reason = cli.validate_priority_args(priority, priority_reason)
        except ValueError as exc:
            raise MergePreflightError(str(exc)) from exc
    if os.getenv(worktree.WORK_ENV) or ws.root.resolve() != ws.control_root.resolve():
        raise MergePreflightError("agora merge 必須在主工作區執行，不能在分派 worktree 內執行")
    root = ws.control_root.resolve()
    try:
        trust.ensure_trusted(
            root,
            interactive=trust.is_interactive_session(is_ai_or_dispatch=cli.is_agora_or_dispatch_env(ws)),
        )
    except trust.TrustError as exc:
        raise MergePreflightError(str(exc)) from exc
    return root, priority, priority_reason or ""


def merge_dispatch(
    ws,
    thread: Path,
    dispatch_id: Optional[str] = None,
    *,
    keep: bool = False,
    delete_branch: bool = False,
    force_recheck: bool = False,
    priority: Optional[str] = None,
    priority_reason: Optional[str] = None,
    sender: Optional[str] = None,
    run_check: Optional[Callable[[Path], dict]] = None,
    job_id: Optional[str] = None,
) -> dict:
    """Validate preconditions, merge with `--no-ff`, run integration check, and clean up worktree."""
    from agoralib import cli

    root, priority, priority_reason = _check_merge_args_and_trust(
        ws, keep=keep, delete_branch=delete_branch, force_recheck=force_recheck,
        priority=priority, priority_reason=priority_reason,
    )

    batch_pending = False
    priority_note = None
    effective_priority = "normal"
    target_moved_reason = None
    interruption = ""
    try:
        with shares.dispatch_lock(root), cli.thread_lock(thread, wait=cli.WORKER_LOCK_WAIT):
            state = cli.load_state(thread)
            ctx = _validate_merge_preconditions(
                ws, root, thread, state, dispatch_id, force_recheck=force_recheck, job_id=job_id,
            )
            key = ctx["key"]
            meta = ctx["meta"]
            relay = ctx["relay"]
            branch = ctx["branch"]
            branch_ref = ctx["branch_ref"]
            commit_sha = ctx["commit_sha"]
            source_branch = ctx["source_branch"]
            prior_merge = ctx["prior_merge"]
            progress = ctx["progress"]
            host = ctx["host"]
            replacement_note = ctx["replacement_note"]
            already_merged = ctx["already_merged"]
            existing_job = prior_merge.get("job") if isinstance(prior_merge.get("job"), dict) else None
            need_check = (force_recheck or not already_merged or bool(progress)
                          or prior_merge.get("check_passed") is not True)
            batch_id = uuid.uuid4().hex if need_check else None
            merge_sha: Optional[str] = prior_merge.get("merge_sha")
            topic = state.get("topic") or thread.name
            worker = meta.get("worker") or (relay or {}).get("worker") or meta.get("initial_worker")

            # 7. Perform `git merge --no-ff` only if not already merged.
            preflight_warnings: List[str] = []
            if not already_merged:
                preflight_warnings = _preflight_merge_environment(ws, root, meta, commit_sha)
                msg = build_merge_message(topic, worker, thread.name, meta, root=root)
                with tempfile.TemporaryDirectory(prefix="agora-merge-") as tmp:
                    msg_file = Path(tmp) / "merge-message.txt"
                    msg_file.write_text(msg, encoding="utf-8")
                    proc = _git_run(root, "merge", "--no-ff", "-F", str(msg_file), branch)
                if proc.returncode != 0:
                    conflicts = _unmerged_files(root)
                    gdir = _git_dir(root)
                    aborted = False
                    if (gdir / "MERGE_HEAD").exists():
                        abort_proc = _git_run(root, "merge", "--abort")
                        aborted = abort_proc.returncode == 0
                    detail = (proc.stderr or proc.stdout).strip()[:500]
                    if conflicts:
                        raise MergeError(
                            f"合併發生衝突，已執行 git merge --abort（不清理 worktree／分支）：{', '.join(conflicts)}"
                            + (f"\n{detail}" if detail else "")
                        )
                    raise MergeError(
                        f"git merge --no-ff 失敗"
                        + ("（已中止合併）" if aborted else "")
                        + f"（不清理 worktree／分支）：{detail}"
                    )
                merge_sha = worktree.git(root, "rev-parse", "HEAD")
                merge_tree_sha = worktree.git(root, "rev-parse", f"{merge_sha}^{{tree}}")
                meta["merge_record"] = {
                    "merged": True,
                    "already_merged": False,
                    "at": _now_str(),
                    "source_branch": source_branch,
                    "branch": branch,
                    "commit_sha": commit_sha,
                    "merge_sha": merge_sha,
                    "merge_tree_sha": merge_tree_sha,
                    "worker": worker,
                    "check_result": None,
                    "check_passed": None,
                    "preflight_warnings": preflight_warnings,
                    **({"job": existing_job} if existing_job is not None else {}),
                }
            elif not prior_merge.get("merged"):
                head_sha = merge_sha or worktree.git(root, "rev-parse", "HEAD")
                head_tree_sha = worktree.git(root, "rev-parse", f"{head_sha}^{{tree}}")
                meta["merge_record"] = {
                    "merged": True,
                    "already_merged": True,
                    "at": _now_str(),
                    "source_branch": source_branch,
                    "branch": branch,
                    "commit_sha": commit_sha,
                    "merge_sha": head_sha,
                    "merge_tree_sha": head_tree_sha,
                    "worker": worker,
                    "check_result": prior_merge.get("check_result"),
                    "check_passed": prior_merge.get("check_passed"),
                    **({"job": existing_job} if existing_job is not None else {}),
                }
                if batch_id is None:
                    _sync_dispatch_records(thread, meta, locked_state=state)
            manifest = Path(meta["manifest"])
            if priority is not None:
                by = cli.canonical(sender) if sender else ((relay or {}).get("from") or parties.HUMAN)
                cp = {"level": priority, "reason": priority_reason or "", "by": by, "time": _now_str()}
                meta["check_priority"] = cp
                effective_priority = priority
                priority_note = cli.format_priority_progress_line(key, cp, source="merge")
            else:
                cp = meta.get("check_priority")
                effective_priority = checkqueue.record_priority(meta)
            if batch_id is not None:
                integration_sha = merge_sha if not already_merged else worktree.git(root, "rev-parse", "HEAD")
                integration_tree_sha = worktree.git(root, "rev-parse", f"{integration_sha}^{{tree}}")
                pid = os.getpid()
                meta["merge_record"].pop("target_moved", None)
                meta["merge_record"].pop("target_moved_error", None)
                if job_id is not None and isinstance(meta["merge_record"].get("job"), dict):
                    meta["merge_record"]["job"]["status"] = "checking"
                    meta["merge_record"]["job"]["batch_id"] = batch_id
                meta["merge_record"].update({
                    "check_result": None,
                    "check_passed": None,
                    **({"check_priority": cp} if isinstance(cp, dict) else {}),
                    "check_in_progress": {
                        "batch_id": batch_id,
                        "integration_sha": integration_sha,
                        "integration_tree_sha": integration_tree_sha,
                        "host": host,
                        "pid": pid,
                        "pid_started": jobs.pid_started(pid),
                        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "priority": effective_priority,
                    },
                })
                batch_pending = True
                _sync_dispatch_records(thread, meta, locked_state=state)
            elif priority is not None:
                meta.setdefault("merge_record", {})["check_priority"] = cp
                _sync_dispatch_records(thread, meta, locked_state=state)

        if priority_note:
            cli.append_progress(thread, "驗證優先序", priority_note)

        # 8. Run the integration check outside both locks so queue and recall can operate.
        if batch_pending:
            if replacement_note:
                print(replacement_note, file=sys.stderr)
                cli.add_system_note(thread, replacement_note)
                cli.append_progress(thread, "agora merge 整合驗證", replacement_note)
            try:
                check_result = (run_check(root) if run_check is not None
                                else run_main_check(root, record_dir=manifest.parent, dispatch=meta,
                                                    batch_id=batch_id, priority=effective_priority))
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                check_result = {"exit_code": 1, "output_tail": f"無法執行整合檢查：{exc}"}
            check_result = {**check_result, "batch_id": batch_id}
            interruption = checkqueue.interruption_summary(check_result)
            check_passed = not interruption and check_result.get("exit_code") == 0

        with shares.dispatch_lock(root):
            with cli.thread_lock(thread, wait=cli.WORKER_LOCK_WAIT):
                state = cli.load_state(thread)
                _, meta, relay, _ = _load_target_dispatch(ws, thread, state, key)
                if not _owned_merge_job(meta, job_id):
                    batch_pending = False
                    raise MergeCheckBusy(f"合併作業 {job_id} 已被接手，結果已忽略。")
                if batch_pending:
                    record = _owned_check_record(meta, batch_id)
                    if record is None:
                        batch_pending = False
                        raise MergeCheckBusy(f"整合驗證批次 {batch_id} 已被接手，結果已忽略。")
                    progress = record.get("check_in_progress") or {}
                    if not record.get("merge_sha") and progress.get("integration_sha"):
                        record["merge_sha"] = progress["integration_sha"]
                    if not record.get("merge_tree_sha"):
                        tree = progress.get("integration_tree_sha")
                        if not tree and record.get("merge_sha"):
                            tree = worktree.git(root, "rev-parse", f"{record['merge_sha']}^{{tree}}")
                        if tree:
                            record["merge_tree_sha"] = tree
                    del record["check_in_progress"]
                    # Re-check target branch & HEAD before committing pass status or cleaning up.
                    target_ref = f"refs/heads/{source_branch}"
                    actual_target_sha = worktree.git(root, "rev-parse", target_ref) if ref_exists(root, target_ref) else None
                    try:
                        actual_branch = worktree.git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
                    except worktree.WorktreeError:
                        actual_branch = None
                    actual_head = worktree.git(root, "rev-parse", "HEAD") if ref_exists(root, "HEAD") else None
                    if actual_target_sha != integration_sha:
                        target_moved_reason = (
                            f"目標分支 {source_branch} 在排隊或驗證期間已移動"
                            f"（驗證對象：{integration_sha[:12]}，目前：{actual_target_sha[:12] if actual_target_sha else '分支不存在'}）"
                        )
                    elif actual_branch != source_branch or actual_head != integration_sha:
                        target_moved_reason = (
                            f"主工作區 HEAD 在排隊或驗證期間已變動"
                            f"（預期 {source_branch}@{integration_sha[:12]}，目前 {actual_branch or '(detached)'}@{(actual_head or '')[:12]}）"
                        )
                    record["check_result"] = check_result
                    if target_moved_reason:
                        check_passed = False
                        record["check_passed"] = False
                        record["target_moved"] = True
                        record["target_moved_error"] = target_moved_reason
                        record["branch_kept"] = ref_exists(root, branch_ref)
                        recovery_cmd = _default_merge_recovery_command(thread, key)
                        record["recovery_command"] = recovery_cmd
                        meta["recovery_command"] = recovery_cmd
                    else:
                        record["check_passed"] = check_passed
                        if not check_passed:
                            record["branch_kept"] = ref_exists(root, branch_ref)
                            if interruption:
                                recovery_cmd = _default_merge_recovery_command(thread, key)
                                record["recovery_command"] = recovery_cmd
                                meta["recovery_command"] = recovery_cmd
                        else:
                            record.pop("recovery_command", None)
                            meta.pop("recovery_command", None)
                    _sync_dispatch_records(thread, meta, locked_state=state)
                    batch_pending = False
                else:
                    record = meta.get("merge_record") or {}
                    progress = record.get("check_in_progress")
                    if progress:
                        _check_batch_replacement(root, thread, progress, host, force=False)
                        raise MergeError("整合驗證登記已變更，請再次執行 agora merge。")
                    check_result = record.get("check_result")
                    check_passed = record.get("check_passed") is True
                    if not check_passed:
                        raise MergeError("整合驗證結果已變更，請再次執行 agora merge。")
                if check_passed and job_id is not None and isinstance((meta.get("merge_record") or {}).get("job"), dict):
                    meta["merge_record"]["job"]["status"] = "cleaning"
                    _sync_dispatch_records(thread, meta, locked_state=state)
            if check_passed:
                cleanup_rec = _cleanup_after_merge(
                    root, thread, meta, relay, keep=keep, delete_branch=delete_branch,
                    active_merge_job_id=job_id,
                )
    finally:
        if batch_pending:
            with shares.dispatch_lock(root), cli.thread_lock(thread, wait=cli.WORKER_LOCK_WAIT):
                _clear_check_batch(thread, manifest, batch_id, cli.load_state(thread))

    if target_moved_reason:
        recovery_cmd = _default_merge_recovery_command(thread, key)
        note_text = (
            f"⚠️ {target_moved_reason}。已保留 worktree 與分支，不執行清理也不回報成功。\n"
            f"重跑指令：{recovery_cmd}"
        )
        cli.add_system_note(thread, note_text)
        cli.append_progress(thread, "agora merge 目標分支變動", note_text)
        return {
            "ok": False,
            "dispatch_id": key,
            "branch": branch,
            "source_branch": source_branch,
            "commit_sha": commit_sha,
            "merge_sha": merge_sha,
            "integration_sha": integration_sha,
            "already_merged": already_merged,
            "check_result": check_result,
            "check_passed": False,
            "check_ran": True,
            "target_moved": True,
            "target_moved_reason": target_moved_reason,
            "recovery_command": recovery_cmd,
            "preflight_warnings": preflight_warnings,
            "cleanup": {"status": "skipped_target_moved", "reason": target_moved_reason},
        }

    if need_check:
        note_lines = [
            f"{'✅' if check_passed else '⚠️'} agora merge 整合驗證"
            f"（分派 {key}｜branch：{branch}｜merge：{merge_sha or '已合併'}｜exit={check_result.get('exit_code')}）"
        ]
        if not check_passed:
            outcome = interruption or "只有整合檢查失敗"
            note_lines.insert(0, f"合併已完成（SHA：{integration_sha}），{outcome}。")
            note_lines.append("已完成的合併不回滾。已保留 worktree 與分支，處理原因後只需重跑驗證。")
            note_lines.append(f'重跑指令：agora merge "{thread.name}" --dispatch-id {key}')
        note_lines.extend(_format_check_evidence(check_result))
        tail = (check_result.get("output_tail") or "").strip()
        if tail:
            note_lines.append("\n".join(tail.splitlines()[-10:]))
        note_text = "\n".join(note_lines)
        cli.add_system_note(thread, note_text)
        cli.append_progress(thread, "agora merge 整合驗證", note_text)

        if not check_passed:
            return {
                "ok": False,
                "dispatch_id": key,
                "branch": branch,
                "source_branch": source_branch,
                "commit_sha": commit_sha,
                "merge_sha": merge_sha,
                "integration_sha": integration_sha,
                "already_merged": already_merged,
                "check_result": check_result,
                "check_passed": False,
                "check_ran": True,
                "recovery_command": f'agora merge "{thread.name}" --dispatch-id {key}' if interruption else None,
                "preflight_warnings": preflight_warnings,
                "cleanup": {"status": "skipped_check_failed", "reason": interruption or "整合驗證失敗，不回滾合併且不清理"},
            }
    summary_note = (
        f"🔀 agora merge 完成：分派 {key}（branch：{branch} → {source_branch}，"
        + ("已合併，未建立空節點" if already_merged else f"merge SHA：{(merge_sha or '')[:12]}")
        + f"；清理狀態：{describe_cleanup(cleanup_rec) or cleanup_rec.get('status')}）"
    )
    if preflight_warnings:
        summary_note += "\n" + "\n".join(preflight_warnings)
    cli.add_system_note(thread, summary_note)
    cli.append_progress(thread, "agora merge", summary_note)

    return {
        "ok": True,
        "dispatch_id": key,
        "branch": branch,
        "source_branch": source_branch,
        "commit_sha": commit_sha,
        "merge_sha": merge_sha,
        "already_merged": already_merged,
        "check_result": check_result,
        "check_passed": check_passed,
        "check_ran": need_check,
        "preflight_warnings": preflight_warnings,
        "cleanup": cleanup_rec,
    }


def _cleanup_after_merge(root, thread, meta, relay, *, keep, delete_branch, active_merge_job_id=None):
    if not keep:
        return cleanup_dispatch(
            root, thread, meta, relay=relay, delete_branch=delete_branch,
            active_merge_job_id=active_merge_job_id,
        )
    branch = meta["branch"]
    branch_exists = ref_exists(root, f"refs/heads/{branch}")
    merge_record = meta["merge_record"]
    merge_record["branch_kept"] = branch_exists
    cleanup_record = {
        "status": "kept",
        "at": _now_str(),
        "worktree_removed": not Path(meta["worktree"]).exists(),
        "branch_deleted": not branch_exists,
        "branch_kept": branch_exists,
        "branch": branch,
        "commit_sha": meta["commit_sha"],
        "merge_sha": merge_record.get("merge_sha"),
        "reason": "--keep",
    }
    meta["cleanup_record"] = cleanup_record
    _sync_dispatch_records(thread, meta)
    return cleanup_record


def _thread_dispatches(thread: Path, state: dict) -> List[Tuple[str, dict, Optional[dict]]]:
    """Return all recorded isolated dispatches in a thread: [(dispatch_id, meta, relay)]."""
    found: Dict[str, Tuple[dict, Optional[dict]]] = {}
    latest = state.get("relay") or {}
    dispatches_dir = thread / "dispatches"
    if dispatches_dir.is_dir():
        for manifest_path in sorted(dispatches_dir.glob("*/manifest.json")):
            try:
                meta = completions.read_object(manifest_path)
            except (OSError, ValueError):
                continue
            did = meta.get("dispatch_id")
            if not did:
                continue
            relay = latest if latest.get("dispatch_id") == did else None
            if relay is None:
                relay_path = manifest_path.parent / "relay.json"
                if relay_path.is_file():
                    try:
                        relay = completions.read_object(relay_path)
                    except (OSError, ValueError):
                        relay = None
            found[did] = (meta, relay)
    if latest.get("worktree") and latest.get("dispatch_id") and latest["dispatch_id"] not in found:
        found[latest["dispatch_id"]] = (latest, latest)
    return [(did, pair[0], pair[1]) for did, pair in found.items()]


def _dispatch_is_merged_and_cleaned(meta: dict) -> bool:
    """True when a dispatch has been confirmed merged and its worktree is gone (branch may be kept)."""
    cleanup = meta.get("cleanup_record") or {}
    merge_rec = meta.get("merge_record") or {}
    if cleanup.get("status") != "cleaned":
        return False
    if not (merge_rec.get("merged") or cleanup.get("merged")):
        return False
    wt = meta.get("worktree")
    if wt and (Path(wt).exists() or Path(wt).is_symlink()):
        return False
    return True


def integration_checks_in_progress(thread: Path, relay: dict) -> Dict[str, dict]:
    """Read integration reservations for both the latest dispatch and archived dispatches."""
    return {
        did: progress
        for did, meta, _ in _thread_dispatches(thread, {"relay": relay})
        if (progress := (meta.get("merge_record") or {}).get("check_in_progress"))
    }


def thread_dispatch_keep_reason(thread: Path, state: dict) -> Optional[str]:
    """Return keep reason for `prune.why_keep`, or None if no uncleaned/active isolated dispatch blocks."""
    finalizer = state.get("finalizer") or {}
    if jobs.alive(finalizer):
        return "分派程序尚未退出"
    dispatches = _thread_dispatches(thread, state)
    if not dispatches:
        relay = state.get("relay") or {}
        if relay.get("worktree"):
            return "保留隔離分派成果與控制紀錄；merge／清理須另行指派"
        return None
    for did, meta, relay in dispatches:
        if _ensure_no_live_process(state, relay, did):
            return "分派程序尚未退出"
        merge_rec = meta.get("merge_record") or {}
        if merge_rec.get("check_in_progress"):
            return "整合驗證進行中"
        merge_job = merge_rec.get("job")
        if (
            isinstance(merge_job, dict)
            and merge_job.get("status") in MERGE_ACTIVE
            and merge_job_liveness_status(merge_job)[0] is True
        ):
            return "合併作業進行中"
        if not _dispatch_is_merged_and_cleaned(meta):
            return "保留隔離分派成果與控制紀錄；merge／清理須另行指派"
    return None


def scan_merged_dispatches(ws, threads: List[Path], *, delete_branch: bool = False) -> Tuple[List[dict], List[dict]]:
    """Inspect all historical dispatches across threads for `agora prune --merged`."""
    root = ws.control_root.resolve()
    candidates: List[dict] = []
    kept: List[dict] = []
    for thread in threads:
        try:
            state = completions.read_object(thread / "state.json")
        except (OSError, ValueError):
            continue
        topic = state.get("topic", "")
        for did, meta, relay in _thread_dispatches(thread, state):
            if not meta.get("worktree") or not meta.get("branch"):
                continue
            if meta.get("control_root") and Path(meta["control_root"]).resolve() != root:
                continue
            target = Path(meta["worktree"])
            branch = meta["branch"]
            source_branch = meta.get("source_branch") or ""
            wt_exists = target.exists() or target.is_symlink()
            br_exists = ref_exists(root, f"refs/heads/{branch}")
            if not wt_exists and (not br_exists or not delete_branch):
                continue  # Already cleaned; nothing to prune.
            info = {
                "thread": thread.name,
                "topic": topic,
                "dispatch_id": did,
                "branch": branch,
                "source_branch": source_branch,
                "worktree": str(target),
                "worktree_exists": wt_exists,
                "branch_exists": br_exists,
                "commit_sha": meta.get("commit_sha"),
            }
            merge_rec = meta.get("merge_record") or {}
            if merge_rec.get("check_in_progress"):
                kept.append({**info, "reason": "整合驗證進行中"})
                continue
            merge_job = merge_rec.get("job")
            if (
                isinstance(merge_job, dict)
                and merge_job.get("status") in MERGE_ACTIVE
                and merge_job_liveness_status(merge_job)[0] is True
            ):
                kept.append({**info, "reason": "合併作業進行中"})
                continue
            active_reason = _ensure_no_live_process(state, relay, did)
            if active_reason:
                kept.append({**info, "reason": active_reason})
                continue
            try:
                worktree.validate_branch_ownership(meta)
            except worktree.WorktreeError as exc:
                kept.append({**info, "reason": str(exc)})
                continue
            if target.resolve() != (root / ".agora" / "worktrees" / did).resolve():
                kept.append({**info, "reason": "worktree 位置不符"})
                continue
            if reason := _cleanup_evidence_reason(root, meta, relay, br_exists):
                kept.append({**info, "reason": reason})
                continue
            if wt_exists:
                if target.is_symlink():
                    kept.append({**info, "reason": "worktree 為符號連結"})
                    continue
                try:
                    _verify_worktree_ownership(root, target, meta, br_exists)
                    files = classify_worktree_files(target, meta)
                except (worktree.WorktreeError, OSError) as exc:
                    kept.append({**info, "reason": _cleanup_error(exc)})
                    continue
                if files["tracked"] or files["blocking"]:
                    parts = []
                    if files["tracked"]:
                        parts.append("未提交的已追蹤變更：" + ", ".join(files["tracked"]))
                    if files["blocking"]:
                        parts.append("未知的未追蹤或被忽略檔案：" + ", ".join(files["blocking"]))
                    kept.append({
                        **info,
                        "reason": "；".join(parts),
                        "tracked_changes": files["tracked"],
                        "blocking_files": files["blocking"],
                    })
                    continue
                info["rebuildable_artifacts"] = files["rebuildable"]
            candidates.append(info)
    return candidates, kept


def prune_merged_dispatches(ws, threads: List[Path], *, yes: bool = False, delete_branch: bool = False) -> dict:
    """List or clean resources for merged or completed no_changes dispatches."""
    candidates, kept = scan_merged_dispatches(ws, threads, delete_branch=delete_branch)
    result = {
        "mode": "merged",
        "delete_branch": delete_branch,
        "candidates": candidates,
        "kept": kept,
        "cleaned": [],
        "pending_retry": [],
        "blocked": [],
        "errors": [],
        "dry_run": not yes,
    }
    if not yes:
        return result
    root = ws.control_root.resolve()
    for info in candidates:
        thread = ws.threads / info["thread"]
        manifest_path = thread / "dispatches" / info["dispatch_id"] / "manifest.json"
        with shares.dispatch_lock(root):
            try:
                meta = completions.read_object(manifest_path)
            except (OSError, ValueError) as exc:
                result["errors"].append(f"{info['thread']} / {info['dispatch_id']}：無法讀取 manifest：{exc}")
                continue
            state = completions.read_object(thread / "state.json") if (thread / "state.json").is_file() else {}
            relay_path = manifest_path.parent / "relay.json"
            relay = (state.get("relay") if (state.get("relay") or {}).get("dispatch_id") == info["dispatch_id"]
                     else (completions.read_object(relay_path) if relay_path.is_file() else None))
            outcome = cleanup_dispatch(root, thread, meta, relay=relay, state=state, delete_branch=delete_branch)
        entry = {**info, "cleanup": outcome}
        if outcome["status"] == "cleaned":
            result["cleaned"].append(entry)
        elif outcome["status"] == "pending_retry":
            result["pending_retry"].append(entry)
            result["errors"].append(f"{info['thread']} / {info['dispatch_id']}：{outcome.get('error')}")
        else:
            result["blocked"].append(entry)
            result["errors"].append(f"{info['thread']} / {info['dispatch_id']}：{outcome.get('reason')}")
    return result


def _record_merge_report_draft(ws, thread: Path, dispatch_id: Optional[str], exc: Exception) -> Optional[dict]:
    from agoralib import cli

    draft_info = cli.record_report_event(
        ws.control_root,
        {
            "type": "merge_failed",
            "operation": "merge",
            "status": "failed",
            "error": exc,
            "summary": f"merge 流程失敗（{type(exc).__name__}）。",
            "feature": f"merge:{type(exc).__name__}",
            "evidence": {"error": str(exc)},
        },
        thread=thread,
    )
    if draft_info and not (os.getenv(worktree.MANIFEST_ENV) or os.getenv(worktree.DISPATCH_ENV) or os.getenv(worktree.WORK_ENV)):
        try:
            state = cli.load_state(thread)
            _, meta, _, _ = _load_target_dispatch(ws, thread, state, dispatch_id)
            meta["report_draft"] = draft_info
            _sync_dispatch_records(thread, meta)
        except Exception:
            pass
    return draft_info


def start_merge_worker(
    ws,
    thread: Path,
    dispatch_id: Optional[str] = None,
    *,
    keep: bool = False,
    delete_branch: bool = False,
    force_recheck: bool = False,
    priority: Optional[str] = None,
    priority_reason: Optional[str] = None,
    sender: Optional[str] = None,
) -> dict:
    """Run fast foreground preflight, persist the merge request, and launch the detached worker."""
    from agoralib import cli

    root, priority, priority_reason = _check_merge_args_and_trust(
        ws, keep=keep, delete_branch=delete_branch, force_recheck=force_recheck,
        priority=priority, priority_reason=priority_reason,
    )

    priority_note = None
    with shares.dispatch_lock(root), cli.thread_lock(thread, wait=cli.WORKER_LOCK_WAIT):
        state = cli.load_state(thread)
        ctx = _validate_merge_preconditions(
            ws, root, thread, state, dispatch_id, force_recheck=force_recheck,
        )
        key = ctx["key"]
        meta = ctx["meta"]
        relay = ctx["relay"]
        branch = ctx["branch"]
        commit_sha = ctx["commit_sha"]
        source_branch = ctx["source_branch"]
        prior_merge = ctx["prior_merge"]
        already_merged = ctx["already_merged"]
        host = ctx["host"]

        if not already_merged:
            _preflight_merge_environment(ws, root, meta, commit_sha)

        if priority is not None:
            by = cli.canonical(sender) if sender else ((relay or {}).get("from") or parties.HUMAN)
            cp = {"level": priority, "reason": priority_reason or "", "by": by, "time": _now_str()}
            meta["check_priority"] = cp
            effective_priority = priority
            priority_note = cli.format_priority_progress_line(key, cp, source="merge")
        else:
            cp = meta.get("check_priority")
            effective_priority = checkqueue.record_priority(meta)

        target_ref = f"refs/heads/{source_branch}"
        target_sha = worktree.git(root, "rev-parse", target_ref)
        job_id = uuid.uuid4().hex
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
        now_ts = time.time()
        dispatch_dir = Path(meta["manifest"]).parent
        worker_log = dispatch_dir / f"merge-worker-{job_id[:8]}.log"

        prior_merge_copy = copy.deepcopy(prior_merge)
        job_record = {
            "job_id": job_id,
            "dispatch_id": key,
            "status": "starting",
            "requested_at": now_iso,
            "requested_ts": now_ts,
            "started_ts": now_ts,
            "host": host,
            "pid": None,
            "pid_started": None,
            "detach_method": None,
            "target_branch": source_branch,
            "target_ref": target_ref,
            "target_sha": target_sha,
            "source_branch": branch,
            "source_commit": commit_sha,
            "keep": bool(keep),
            "delete_branch": bool(delete_branch),
            "force_recheck": bool(force_recheck),
            "priority": effective_priority,
            "priority_reason": priority_reason if priority is not None else None,
            "sender": cli.canonical(sender) if sender else None,
            "log": str(worker_log),
            "batch_id": None,
            "result": None,
            "error": None,
            "exit_code": None,
            "finished_at": None,
        }
        updated_merge = dict(prior_merge) if isinstance(prior_merge, dict) else {}
        if force_recheck or (ctx["progress"] and integration_check_liveness(ctx["progress"], host=host) is False):
            updated_merge.pop("check_in_progress", None)
        updated_merge["job"] = job_record
        if isinstance(cp, dict):
            updated_merge["check_priority"] = cp
        meta["merge_record"] = updated_merge
        _sync_dispatch_records(thread, meta, locked_state=state)

    if priority_note:
        cli.append_progress(thread, "驗證優先序", priority_note)

    worker_log.parent.mkdir(parents=True, exist_ok=True)
    entry = parties.AGORA_ROOT / "agora.py"
    argv = [
        sys.executable, str(entry), "--workspace", str(root),
        "_merge-worker", thread.name, "--dispatch-id", key, "--job-id", job_id,
    ]
    env = {"AGORA_WORKSPACE": str(root)}
    try:
        takeover = detach.launch(argv, root, worker_log, worker_log, append=True, env=env, timeout=MERGE_START_GRACE)
    except (detach.DetachError, OSError, ValueError) as exc:
        with shares.dispatch_lock(root), cli.thread_lock(thread, wait=cli.WORKER_LOCK_WAIT):
            state = cli.load_state(thread)
            _, current_meta, _, _ = _load_target_dispatch(ws, thread, state, key)
            if _owned_merge_job(current_meta, job_id):
                if prior_merge_copy:
                    current_meta["merge_record"] = prior_merge_copy
                else:
                    current_meta.pop("merge_record", None)
                _sync_dispatch_records(thread, current_meta, locked_state=state)
        raise MergePreflightError(f"無法啟動背景 merge worker：{exc}") from exc

    with shares.dispatch_lock(root), cli.thread_lock(thread, wait=cli.WORKER_LOCK_WAIT):
        state = cli.load_state(thread)
        _, current_meta, _, _ = _load_target_dispatch(ws, thread, state, key)
        if _owned_merge_job(current_meta, job_id):
            job_ref = current_meta["merge_record"]["job"]
            job_ref["pid"] = takeover.pid
            job_ref["pid_started"] = takeover.pid_started
            job_ref["detach_method"] = takeover.method
            _sync_dispatch_records(thread, current_meta, locked_state=state)
            job_status = job_ref.get("status", "starting")
        else:
            job_status = "starting"

    return {
        "ok": True,
        "background": True,
        "job_id": job_id,
        "dispatch_id": key,
        "thread": thread.name,
        "pid": takeover.pid,
        "pid_started": takeover.pid_started,
        "detach_method": takeover.method,
        "log": str(worker_log),
        "status": job_status,
    }


def run_merge_worker(
    ws,
    thread: Path,
    *,
    dispatch_id: str,
    job_id: str,
    accept_takeover: bool = True,
    run_check: Optional[Callable[[Path], dict]] = None,
) -> int:
    """Detached merge worker entry point. Calls detach.accept() before touching Git."""
    from agoralib import cli

    if accept_takeover:
        try:
            detach.accept()
        except detach.DetachError as exc:
            print(f"merge worker 接手失敗（未動 Git）：{exc}", file=sys.stderr, flush=True)
            return 1

    root = ws.control_root.resolve()
    job_opts: Optional[dict] = None
    with shares.dispatch_lock(root), cli.thread_lock(thread, wait=cli.WORKER_LOCK_WAIT):
        state = cli.load_state(thread)
        try:
            key, meta, _, _ = _load_target_dispatch(ws, thread, state, dispatch_id)
        except MergeError as exc:
            print(f"merge worker 找不到分派紀錄：{exc}", file=sys.stderr, flush=True)
            return 1
        merge_rec = meta.get("merge_record") or {}
        job = merge_rec.get("job")
        if not isinstance(job, dict) or job.get("job_id") != job_id:
            print(f"merge worker 作業 ID 不符或已被取代（{job_id}），拒絕執行。", file=sys.stderr, flush=True)
            return 1
        if job.get("status") != "starting":
            print(f"merge worker 作業狀態非 starting（{job.get('status')}），拒絕執行。", file=sys.stderr, flush=True)
            return 1
        requested_ts = float(job.get("requested_ts") or job.get("started_ts") or 0)
        if time.time() - requested_ts >= MERGE_START_GRACE:
            err = "啟動寬限逾時（超過 60 秒未接手），已拒絕遲到的 merge worker。"
            rec_cmd = _default_merge_recovery_command(thread, key, job)
            job.update({
                "status": "interrupted",
                "error": err,
                "exit_code": 1,
                "recovery_command": rec_cmd,
                "finished_at": _now_str(),
            })
            merge_rec["recovery_command"] = rec_cmd
            meta["recovery_command"] = rec_cmd
            completions.archive(thread, "merge", merge_completion_record(thread, meta, job), state.get("topic", ""))
            _sync_dispatch_records(thread, meta, locked_state=state)
            cli.append_progress(thread, "agora merge 中斷", f"分派 {key}：{err}\n恢復指令：{rec_cmd}")
            print(err, file=sys.stderr, flush=True)
            return 1

        target_ref = job.get("target_ref") or f"refs/heads/{job.get('target_branch') or meta.get('source_branch') or ''}"
        expected_target_sha = job.get("target_sha")
        actual_target_sha = worktree.git(root, "rev-parse", target_ref) if ref_exists(root, target_ref) else None
        if expected_target_sha and actual_target_sha != expected_target_sha:
            err = (
                f"目標分支 {job.get('target_branch') or ''} 在等待 worker 接手期間已移動"
                f"（預期：{expected_target_sha[:12]}，目前：{actual_target_sha[:12] if actual_target_sha else '不存在'}），未執行合併。"
            )
            rec_cmd = _default_merge_recovery_command(thread, key, job)
            job.update({
                "status": "failed",
                "error": err,
                "exit_code": 1,
                "target_moved": True,
                "recovery_command": rec_cmd,
                "finished_at": _now_str(),
            })
            completions.archive(thread, "merge", merge_completion_record(thread, meta, job), state.get("topic", ""))
            _sync_dispatch_records(thread, meta, locked_state=state)
            cli.append_progress(thread, "agora merge 拒絕", f"分派 {key}：{err}")
            print(err, file=sys.stderr, flush=True)
            return 1

        pid = os.getpid()
        job.update({
            "status": "merging",
            "pid": pid,
            "pid_started": job.get("pid_started") or jobs.pid_started(pid),
            "accepted_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        })
        _sync_dispatch_records(thread, meta, locked_state=state)
        job_opts = dict(job)

    try:
        result = merge_dispatch(
            ws,
            thread,
            dispatch_id=key,
            keep=bool(job_opts.get("keep")),
            delete_branch=bool(job_opts.get("delete_branch")),
            force_recheck=bool(job_opts.get("force_recheck")),
            sender=job_opts.get("sender"),
            run_check=run_check,
            job_id=job_id,
        )
    except MergeCheckBusy as exc:
        print(exc, file=sys.stderr, flush=True)
        return 2
    except MergePreflightError as exc:
        with shares.dispatch_lock(root), cli.thread_lock(thread, wait=cli.WORKER_LOCK_WAIT):
            state = cli.load_state(thread)
            _, meta, _, _ = _load_target_dispatch(ws, thread, state, key)
            if _owned_merge_job(meta, job_id):
                job = meta["merge_record"]["job"]
                rec_cmd = _default_merge_recovery_command(thread, key, job)
                job.update({
                    "status": "failed",
                    "error": str(exc),
                    "exit_code": 1,
                    "recovery_command": rec_cmd,
                    "finished_at": _now_str(),
                })
                completions.archive(thread, "merge", merge_completion_record(thread, meta, job), state.get("topic", ""))
                _sync_dispatch_records(thread, meta, locked_state=state)
        print(f"merge 拒絕或失敗：{exc}", file=sys.stderr, flush=True)
        return 1
    except (MergeError, worktree.WorktreeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        draft_info = _record_merge_report_draft(ws, thread, key, exc)
        with shares.dispatch_lock(root), cli.thread_lock(thread, wait=cli.WORKER_LOCK_WAIT):
            state = cli.load_state(thread)
            _, meta, _, _ = _load_target_dispatch(ws, thread, state, key)
            if _owned_merge_job(meta, job_id):
                job = meta["merge_record"]["job"]
                rec_cmd = _default_merge_recovery_command(thread, key, job)
                job.update({
                    "status": "failed",
                    "error": str(exc),
                    "exit_code": 1,
                    "recovery_command": rec_cmd,
                    "finished_at": _now_str(),
                })
                if draft_info:
                    meta["report_draft"] = draft_info
                completions.archive(thread, "merge", merge_completion_record(thread, meta, job), state.get("topic", ""))
                _sync_dispatch_records(thread, meta, locked_state=state)
        print(f"merge 拒絕或失敗：{exc}", file=sys.stderr, flush=True)
        return 1

    with shares.dispatch_lock(root), cli.thread_lock(thread, wait=cli.WORKER_LOCK_WAIT):
        state = cli.load_state(thread)
        _, meta, _, _ = _load_target_dispatch(ws, thread, state, key)
        if not _owned_merge_job(meta, job_id):
            return 2
        job = meta["merge_record"]["job"]
        if result.get("ok"):
            job.update({
                "status": "done",
                "error": None,
                "exit_code": 0,
                "result": result,
                "finished_at": _now_str(),
            })
        else:
            cr = result.get("check_result") or {}
            if cr.get("status") == "aborted":
                final_status = "check_aborted"
            elif cr.get("status") == "timeout":
                final_status = "check_timeout"
            else:
                final_status = "failed"
            rec_cmd = result.get("recovery_command") or _default_merge_recovery_command(thread, key, job)
            err = (
                result.get("target_moved_reason")
                or result.get("error")
                or checkqueue.interruption_summary(cr)
                or f"整合檢查失敗（exit={cr.get('exit_code')}）"
            )
            job.update({
                "status": final_status,
                "error": err,
                "exit_code": 1,
                "target_moved": bool(result.get("target_moved")),
                "recovery_command": rec_cmd,
                "result": result,
                "finished_at": _now_str(),
            })
        completions.archive(thread, "merge", merge_completion_record(thread, meta, job), state.get("topic", ""))
        _sync_dispatch_records(thread, meta, locked_state=state)
    return 0 if result.get("ok") else 1


def wait_merge_worker(
    ws,
    thread: Path,
    dispatch_id: str,
    job_id: str,
    *,
    poll_interval: float = 0.1,
    read_retry_timeout: float = MANIFEST_READ_RETRY_TIMEOUT,
) -> dict:
    """Poll a launched merge worker until completion, takeover, or interruption."""
    from agoralib import cli

    root = ws.control_root.resolve()
    manifest_path = thread / "dispatches" / dispatch_id / "manifest.json"
    read_failed_since: Optional[float] = None
    while True:
        try:
            meta = completions.read_object(manifest_path)
        except (OSError, ValueError):
            now = time.monotonic()
            if read_failed_since is None:
                read_failed_since = now
            if now - read_failed_since >= read_retry_timeout:
                raise
            time.sleep(poll_interval)
            continue
        read_failed_since = None
        merge_rec = meta.get("merge_record") or {}
        job = merge_rec.get("job")
        if not isinstance(job, dict) or job.get("job_id") != job_id:
            raise MergeCheckBusy(f"合併作業 {job_id} 已被接手。")
        status = job.get("status")
        if status in MERGE_TERMINAL:
            return job
        alive, reason_code = merge_job_liveness_status(job)
        if alive is False or (alive is None and reason_code == "unknown"):
            err = (
                "合併 worker 啟動寬限逾時（60 秒內未接手）"
                if reason_code == "start_timeout"
                else "合併背景 worker 程序身分不明（無法確認建立時間）"
                if alive is None
                else "合併背景 worker 程序已中斷（未完成）"
            )
            rec_cmd = _default_merge_recovery_command(thread, dispatch_id, job)
            with shares.dispatch_lock(root), cli.thread_lock(thread, wait=cli.WORKER_LOCK_WAIT):
                state = cli.load_state(thread)
                _, current_meta, _, _ = _load_target_dispatch(ws, thread, state, dispatch_id)
                if not _owned_merge_job(current_meta, job_id):
                    raise MergeCheckBusy(f"合併作業 {job_id} 已被接手。")
                cur_job = current_meta["merge_record"]["job"]
                if cur_job.get("status") in MERGE_TERMINAL:
                    return cur_job
                cur_job.update({
                    "status": "interrupted",
                    "error": err,
                    "exit_code": 1,
                    "recovery_command": rec_cmd,
                    "finished_at": _now_str(),
                })
                current_meta["merge_record"]["recovery_command"] = rec_cmd
                current_meta["recovery_command"] = rec_cmd
                completions.archive(
                    thread, "merge", merge_completion_record(thread, current_meta, cur_job), state.get("topic", ""),
                )
                _sync_dispatch_records(thread, current_meta, locked_state=state)
                return dict(cur_job)
        time.sleep(poll_interval)


def _emit_merge_result(args, thread: Path, result: dict, delete_branch: bool) -> None:
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result.get("ok"):
            sys.exit(1)
        return

    if not result.get("ok"):
        for warning in result.get("preflight_warnings") or []:
            print(f"⚠️ {warning}")
        if result.get("target_moved"):
            print(f"⚠️ {result.get('target_moved_reason')}")
            print("已保留 worktree 與分支，不執行清理也不回報成功。")
            print(f"重跑指令：{result.get('recovery_command') or _default_merge_recovery_command(thread, result['dispatch_id'])}")
            sys.exit(1)
        cr = result.get("check_result") or {}
        outcome = checkqueue.interruption_summary(cr) or f"只有整合檢查失敗（exit={cr.get('exit_code')}）"
        print(f"⚠️ 合併已完成（SHA：{result['integration_sha']}），{outcome}。")
        print("已完成的合併不回滾。已保留 worktree 與分支，處理原因後只需重跑驗證。")
        print(f'重跑指令：agora merge "{args.thread}" --dispatch-id {result["dispatch_id"]}')
        for line in _format_check_evidence(cr):
            print(line)
        tail = (cr.get("output_tail") or "").strip()
        if tail:
            print(tail)
        sys.exit(1)

    for warning in result.get("preflight_warnings") or []:
        print(f"⚠️ {warning}")
    if result["already_merged"]:
        print(f"分支 {result['branch']} 已是 {result['source_branch']} 的祖先，略過建立合併節點。")
    else:
        print(f"已以 --no-ff 合併：{result['branch']} → {result['source_branch']}（merge SHA：{result['merge_sha']}）")
    if result.get("check_result") is not None and (result.get("check_ran") or not result["already_merged"]):
        cr = result["check_result"]
        timing = cr.get("timing") or {}
        timing_str = ""
        if timing.get("wait_seconds") is not None or timing.get("run_seconds") is not None:
            parts = []
            if timing.get("wait_seconds") is not None:
                parts.append(f"等待槽位 {timing['wait_seconds']:.2f}s")
            if timing.get("run_seconds") is not None:
                parts.append(f"實際執行 {timing['run_seconds']:.2f}s")
            timing_str = f"（{'，'.join(parts)}）"
        print(f"整合驗證通過（exit={cr.get('exit_code')}）{timing_str}。")
        if cr.get("log"):
            print(f"完整紀錄：{cr['log']}")

    cleanup = result.get("cleanup") or {}
    c_status = cleanup.get("status")
    if c_status == "cleaned":
        if cleanup.get("branch_deleted"):
            print(f"已清理 worktree 與分支 {result['branch']}（控制紀錄保留）。")
        else:
            print(f"已清理 worktree，分支 {result['branch']} 保留（控制紀錄保留）。")
    elif c_status == "kept":
        print(f"依 --keep 保留 worktree 與分支 {result['branch']}。")
    elif c_status == "pending_retry":
        print(f"⚠️ 清理未完成（待重試）：{cleanup.get('error')}")
        flag = " --delete-branch" if delete_branch else ""
        print(f"已完成的合併不回滾；解除檔案鎖定後可重新執行 agora merge {thread.name}{flag} 或 agora prune --merged{flag} --yes 重試。")
    elif c_status == "blocked":
        target_label = "worktree／分支" if delete_branch else "worktree"
        print(f"⚠️ 未清理 {target_label}：{cleanup.get('reason')}")
        for p in cleanup.get("tracked_changes") or []:
            print(f"  [已追蹤變更] {p}")
        for p in cleanup.get("blocking_files") or []:
            print(f"  [未追蹤／忽略] {p}")


def cmd_merge(ws, args) -> None:
    """Merge a verified dispatch in a detached worker; wait by default or return after takeover with --background."""
    from agoralib import cli

    cli.guard_nested()
    thread = ws.resolve_thread(args.thread)
    delete_branch = bool(getattr(args, "delete_branch", False))
    background = bool(getattr(args, "background", False))
    try:
        launch_info = start_merge_worker(
            ws,
            thread,
            dispatch_id=getattr(args, "dispatch_id", None),
            keep=bool(getattr(args, "keep", False)),
            delete_branch=delete_branch,
            force_recheck=bool(getattr(args, "force_recheck", False)),
            priority=getattr(args, "priority", None),
            priority_reason=getattr(args, "priority_reason", None),
            sender=getattr(args, "sender", None),
        )
    except MergeCheckBusy as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc), "exit_code": 2}, ensure_ascii=False, indent=2))
        else:
            print(exc, file=sys.stderr)
        sys.exit(2)
    except MergePreflightError as exc:
        sys.exit(f"merge 拒絕或失敗：{exc}")
    except (MergeError, worktree.WorktreeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        _record_merge_report_draft(ws, thread, getattr(args, "dispatch_id", None), exc)
        sys.exit(f"merge 拒絕或失敗：{exc}")

    if background:
        if getattr(args, "json", False):
            print(json.dumps(launch_info, ensure_ascii=False, indent=2))
            return
        print(
            f"已啟動背景 merge worker（作業 ID：{launch_info['job_id']}｜分派：{launch_info['dispatch_id']}"
            f"｜PID：{launch_info['pid']}｜脫鉤：{launch_info['detach_method']}）。"
        )
        print(f"記錄：{launch_info['log']}")
        print(f'查詢：{cli.agora_cmd()} status "{thread.name}"｜{cli.agora_cmd()} activity｜{cli.agora_cmd()} watch')
        return

    try:
        job = wait_merge_worker(ws, thread, launch_info["dispatch_id"], launch_info["job_id"])
    except MergeCheckBusy as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc), "exit_code": 2}, ensure_ascii=False, indent=2))
        else:
            print(exc, file=sys.stderr)
        sys.exit(2)

    if job.get("result") is not None:
        _emit_merge_result(args, thread, job["result"], delete_branch)
        return

    if job.get("exit_code") == 2:
        err = job.get("error") or "整合驗證已被接手。"
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": err, "exit_code": 2}, ensure_ascii=False, indent=2))
        else:
            print(err, file=sys.stderr)
        sys.exit(2)

    err = job.get("error") or f"合併作業未完成（狀態：{job.get('status')}）"
    rec_cmd = job.get("recovery_command")
    if getattr(args, "json", False):
        print(json.dumps({
            "ok": False,
            "job_id": job.get("job_id"),
            "dispatch_id": launch_info["dispatch_id"],
            "status": job.get("status"),
            "error": err,
            "recovery_command": rec_cmd,
            "exit_code": 1,
        }, ensure_ascii=False, indent=2))
        sys.exit(1)
    suffix = f"\n重跑指令：{rec_cmd}" if rec_cmd else ""
    sys.exit(f"merge 拒絕或失敗：{err}{suffix}")


def cmd_merge_worker(ws, args) -> None:
    """Internal hidden entry point for detached merge worker."""
    thread = ws.resolve_thread(args.thread)
    code = run_merge_worker(
        ws,
        thread,
        dispatch_id=args.dispatch_id,
        job_id=args.job_id,
        accept_takeover=True,
    )
    sys.exit(code)


def cmd_prune_merged(ws, args) -> None:
    """CLI handler for pruning completed dispatch resources."""
    from agoralib import cli

    if getattr(args, "yes", False):
        cli.guard_nested()
    if getattr(args, "thread", None):
        threads = [ws.resolve_thread(t) for t in args.thread]
    else:
        threads = sorted(p for p in ws.threads.glob("*") if (p / "state.json").exists()) if ws.threads.exists() else []
    delete_branch = bool(getattr(args, "delete_branch", False))
    result = prune_merged_dispatches(ws, threads, yes=bool(getattr(args, "yes", False)), delete_branch=delete_branch)
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    candidates = result["candidates"]
    kept = result["kept"]
    if not candidates:
        print("沒有可清理的分派資源（不會刪除討論串與控制紀錄）。")
    elif args.yes:
        if delete_branch:
            print(f"已清理 {len(result['cleaned'])} 個分派資源（含刪除分支；討論串與控制紀錄已保留）：")
        else:
            print(f"已清理 {len(result['cleaned'])} 個分派的 worktree（分支、討論串與控制紀錄已保留）：")
        for info in result["cleaned"]:
            print(f"  • {info['thread']} / {info['dispatch_id']}｜branch：{info['branch']}｜{describe_cleanup(info['cleanup'])}")
        for info in result["pending_retry"]:
            print(f"  ⏳ 待重試：{info['thread']} / {info['dispatch_id']}｜{info['cleanup'].get('error')}")
        for info in result["blocked"]:
            print(f"  ⚠️ 阻擋：{info['thread']} / {info['dispatch_id']}｜{info['cleanup'].get('reason')}")
    else:
        scope_desc = "移除 worktree 與分支" if delete_branch else "僅移除 worktree，分支保留"
        print(f"以下 {len(candidates)} 個分派資源可以清理（{scope_desc}，不刪除討論串）：")
        for info in candidates:
            print(f"  • {info['thread']} / {info['dispatch_id']}｜branch：{info['branch']}｜source：{info['source_branch']}")
        print("\n確認後加上 --yes 清理以上分派資源。")
    for e in result["errors"]:
        print(f"⚠️ {e}")
    if kept and (not getattr(args, "yes", False) or getattr(args, "verbose", False)):
        print("\n保留（不清理）：")
        for info in kept:
            print(f"  • {info['thread']} / {info['dispatch_id']}｜branch：{info['branch']}｜{info['reason']}")
    elif kept:
        print(f"（另有 {len(kept)} 個分派資源保留，加 --verbose 查看原因）")
