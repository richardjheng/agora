"""Workspace completion reports shared by watch and conversation hooks.

Terminal results are archived before a thread can be reused. An OS lock protects
delivery and acknowledgements; it is released even if a watcher is terminated.
These reports are context for the calling CLI, not push messages to another UI.
"""

import hashlib
import json
import os
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from agoralib import checkqueue, jobs
from agoralib.atomicfile import atomic_write_text

RELAY_ACTIVE = ("starting", "running", "waiting", "checking")
TERMINAL = {"done", "failed", "stopped", "interrupted", "blocked", "needs_upgrade", "max_rounds",
            "check_aborted", "check_timeout"}


def read_object(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"完成回報紀錄格式錯誤：{path}")
    return value


def atomic_write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def event(thread, kind, record, topic=""):
    if record.get("status") not in TERMINAL:
        return None
    identity = (record.get("dispatch_id") if kind == "relay" else record.get("job_id"))
    identity = identity or record.get("started_ts") or record.get("started") or record.get("pid") or "legacy"
    if record.get("finalize_id"):
        identity = [identity, record["finalize_id"]]
    elif record.get("resume_id"):
        identity = [identity, record["resume_id"]]
    key = hashlib.sha256(json.dumps([thread.name, kind, identity], ensure_ascii=False).encode()).hexdigest()
    item = {"id": key, "thread": thread.name, "topic": topic, "type": kind,
            **{k: record.get(k) for k in ("dispatch_id", "job_id", "worker", "kind", "status", "branch",
                                         "commit_sha", "commit_status", "error", "blocked_reason",
                                         "check_result", "check_failure_summary", "baseline_comparison",
                                         "baseline_classification", "report_draft",
                                         "finalize_id", "finalize_passed",
                                         "merge_record", "cleanup_record", "targeted_test_offered",
                                         "recovery_command", "check_priority", "handoff_push")}}
    if item["baseline_classification"] is None and item.get("baseline_comparison"):
        from agoralib import baseline
        item["baseline_classification"] = baseline.classification_summary(item["baseline_comparison"])
    if kind == "relay":
        from agoralib import targeted
        dispatch_dir = None
        if record.get("manifest"):
            dispatch_dir = Path(record["manifest"]).parent
        elif record.get("dispatch_id") and isinstance(thread, Path):
            dispatch_dir = thread / "dispatches" / record["dispatch_id"]
        summary = targeted.dispatch_test_summary(record, dispatch_dir=dispatch_dir)
        if summary is not None:
            item["targeted_test"] = summary
        if isinstance(thread, Path) and thread.parent.name == "threads" and thread.parent.parent.name == ".agora":
            from agoralib import timeline
            tl_summary = timeline.summarize_dispatch(
                thread.parent.parent.parent, thread, dispatch_id=record.get("dispatch_id")
            )
            if tl_summary:
                item["timeline_summary"] = tl_summary
    return item


def archive(thread, kind, record, topic=""):
    """Only controller thread paths are eligible; never write beside arbitrary inputs."""
    item = event(thread, kind, record, topic)
    if item and thread.parent.name == "threads" and thread.parent.parent.name == ".agora":
        atomic_write(thread.parent.parent / "completions" / f"{item['id']}.json", item)


def snapshot(root):
    """Read current and archived results, detecting dead workers without editing them."""
    home = root / ".agora"
    completed, active = {}, False
    for path in sorted((home / "completions").glob("*.json")):
        item = read_object(path)
        if item.get("id"):
            completed[item["id"]] = item
    for thread in sorted((home / "threads").glob("*")):
        records = []
        for filename in ("state.json", "job.json"):
            try:
                records.append(read_object(thread / filename))
            except (OSError, ValueError):
                records.append({})  # damage to one record must not hide the other
        state, job = records
        for kind, record in (("relay", state.get("relay") or {}),
                             ("relay", state.get("finalizer") or {}), ("discussion", job)):
            if not isinstance(record, dict):
                continue
            running = RELAY_ACTIVE if kind == "relay" else jobs.RUNNING
            if record.get("status") in running:
                started = record.get("started_ts") or 0
                if not started and record.get("started"):
                    try:
                        started = datetime.strptime(record["started"], "%Y-%m-%d %H:%M:%S").timestamp()
                    except ValueError:
                        pass
                grace = record["status"] == "starting" and time.time() - started < 60
                if grace or jobs.alive(record):
                    active = True
                    continue
                record = {**record, "status": "interrupted"}
            item = event(thread, kind, record, state.get("topic", ""))
            if item:
                completed[item["id"]] = item
    return list(completed.values()), active


@contextmanager
def report_lock(home, wait, *, stop_check=None):
    home.mkdir(parents=True, exist_ok=True)
    with open(home / "completion-report.lock", "a+b") as handle:
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"0")
            handle.flush()
        deadline = time.monotonic() + wait
        while True:
            if stop_check is not None and stop_check():
                raise checkqueue.CheckStopped("已停止等待基準比對鎖。")
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("其他 watch 或 hook 正在回報完成項目，請稍後再試。")
                time.sleep(0.05)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def deliver(root, emit, wait=0.2):
    """Emit unreported results then acknowledge them, under one cross-process lock.

    Returns (number delivered, whether any work is active). A failed emit leaves
    results unreported. Both watch and hooks use this same workspace-wide ledger.
    """
    if not (root / ".agora").is_dir():
        emit([])
        return 0, False
    with report_lock(root / ".agora", wait):
        ledger_path = root / ".agora" / "completion-reported.json"
        ledger = read_object(ledger_path)
        reported = ledger.get("reported", {})
        if not isinstance(reported, dict):
            raise ValueError(f"完成回報紀錄格式錯誤：{ledger_path}")
        items, active = snapshot(root)
        pending = [item for item in items if item["id"] not in reported]
        emit(pending)
        if pending:
            reported.update({item["id"]: time.time() for item in pending})
            atomic_write(ledger_path, {"reported": reported})
        return len(pending), active


def one_line(value):
    return " ".join(str(value or "").split())


def describe(item):
    from agoralib import baseline, checksummary, handoff, merge
    kind = "分派" if item["type"] == "relay" else "討論"
    identity = item.get("dispatch_id") or item.get("job_id") or item["id"][:12]
    status = item["status"]
    check_failure = checksummary.is_check_failure(item)
    finalize_committed = (
        status == "done"
        and item.get("commit_status") == "committed"
        and bool(item.get("commit_sha"))
        and bool(item.get("finalize_passed") or item.get("finalize_id"))
    )
    interrupted_label = checkqueue.relay_interruption_label(item)
    status_display = (
        "已提交（finalize 重驗通過）" if finalize_committed
        else f"{status}：{interrupted_label}" if interrupted_label
        else checksummary.format_check_failure_message(item) if check_failure
        else status
    )
    check_result = item.get("check_result")
    merge_rec = item.get("merge_record") or {}
    merge_progress = merge_rec.get("check_in_progress")
    merge_interrupted = bool(merge_progress) and merge.integration_check_liveness(merge_progress) is False
    baseline_result = (item.get("baseline_comparison") or {}).get("verification")
    check_summary = checkqueue.interruption_summary(check_result)
    if merge_interrupted:
        merge_summary = f"整合驗證程序已中斷（未完成），請重跑：agora merge {item['thread']} --dispatch-id {identity}"
    elif merge_progress:
        merge_summary = f"整合驗證進行中（{checkqueue.integration_progress_details(merge_progress)}）"
    else:
        merge_summary = checkqueue.interruption_summary(merge_rec.get("check_result"))
    thread_arg = f'"{item["thread"]}" --dispatch-id {identity}'
    recovery = item.get("recovery_command")
    if status in checkqueue.RELAY_INTERRUPTED_STATUSES:
        next_step = f"重新執行 {recovery or f'agora finalize {thread_arg}'}"
    elif check_summary or checkqueue.interruption_summary(baseline_result):
        next_step = f"重新執行 {recovery or f'agora finalize {thread_arg}'}"
    elif merge_interrupted:
        next_step = f"重新執行 agora merge {thread_arg}"
    elif merge_progress:
        next_step = f'查看 agora status "{item["thread"]}"'
    elif merge_summary:
        next_step = f"重新執行 {merge_rec.get('recovery_command') or f'agora merge {thread_arg}'}"
    elif status != "done":
        next_step = "查看 progress.md 與錯誤，處理原因後重新分派" if kind == "分派" else "查看逐字稿與 job.err，處理原因後再討論"
        if status == "needs_upgrade":
            next_step = "以較高等級重新分派"
        elif status == "blocked":
            next_step = "處理帳務或權限問題後重新分派"
    elif kind == "討論":
        next_step = "閱讀逐字稿，回報結論與下一步"
    elif item.get("commit_status") == "committed" and item.get("commit_sha"):
        cleanup_rec = item.get("cleanup_record") or {}
        if merge_rec.get("merged"):
            if cleanup_rec.get("status") == "cleaned":
                if cleanup_rec.get("branch_deleted"):
                    next_step = "已合併並清理 worktree 與分支"
                else:
                    next_step = "已合併並清理 worktree，分支保留"
            elif cleanup_rec.get("status") == "kept":
                next_step = "已合併，保留 worktree 與分支"
            else:
                next_step = f"已合併；可用 agora merge {item['thread']} 或 agora prune --merged --yes 完成清理"
        else:
            next_step = f"審查 diff 與測試，使用者同意後可用 agora merge {item['thread']} 整合分支（預設清理 worktree、保留分支）"
    else:
        next_step = "查看 progress.md，確認變更與驗證結果後決定下一步"
    details = (f"branch={item.get('branch') or '無'}，commit={item.get('commit_sha') or '無'}"
               f"（{item.get('commit_status') or '未提交'}）")
    error = item.get("blocked_reason") or item.get("error")
    if check_failure and error and str(error).startswith("agora check 失敗或未執行"):
        error = None
    if interrupted_label and error and (interrupted_label in str(error)):
        error = None
    outcomes = "｜".join(summary for summary in (check_summary, merge_summary)
                        if summary and summary not in (error or "") and not (summary == check_summary and interrupted_label))
    targeted_summary = (item.get("targeted_test") or {}).get("summary")
    report_draft = item.get("report_draft") if isinstance(item.get("report_draft"), dict) else None
    draft_note = (
        f"已起草問題回報 {report_draft['id']}：agora report show {report_draft['id']}"
        if report_draft and report_draft.get("id") else ""
    )
    baseline_text = baseline.describe(item) if (item.get("baseline_comparison") or item.get("baseline_classification")) else ""
    handoff_text = handoff.format_push_status(item.get("handoff_push"), for_completion=True) or ""
    main_line = one_line(f"{kind} {item['thread']} / {identity}｜{item.get('topic') or ''}｜{status_display}｜{details}"
                    + (f"｜{error}" if error else "") + (f"｜{outcomes}" if outcomes else "")
                    + (f"｜{targeted_summary}" if targeted_summary else "")
                    + (f"｜{handoff_text}" if handoff_text else "")
                    + (f"｜{draft_note}" if draft_note else "")
                    + f"｜下一步：{next_step}"
                    + (f"｜{baseline_text}" if baseline_text else ""))
    timeline_summary = item.get("timeline_summary")
    if timeline_summary:
        return f"{main_line}\n  {timeline_summary}"
    return main_line
