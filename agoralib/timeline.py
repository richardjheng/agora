"""唯讀彙整流程步驟耗時、偏慢與異常標示（不新增執行路徑寫入或輪詢）。

資料來源（只讀現有紀錄）：
- 環境準備：dispatches/<id>/environment.log
- AI 各輪：.agora/work_log.jsonl（wall_seconds）與 state.json（備援）
- 局部測試：dispatches/<id>/test-last.json 與 test-*.log
- 收尾／手動完整驗證：dispatches/<id>/check-*.json、manual-check-*.json
- 基準重跑：manifest.json 的 baseline_comparison
- 整合驗證：dispatches/<id>/integration-check-*.json 與 manifest.json 的 merge_record.check_result（依 batch_id 去重）
- 人工等待：commit 到 merge、merge 到 handoff_push（標為「等待人」，不計入偏慢判定）
"""

from __future__ import annotations

import json
import os
import re
import statistics
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agoralib import checkqueue, config, trust

UNKNOWN = "未知"
_ENV_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:\d{2})?)\]")
_TEST_LOG_TS_RE = re.compile(r"^test-(\d{8}-\d{6})")


def _safe_read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _safe_read_jsonl(path: Path) -> List[dict]:
    out: List[dict] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _parse_ts(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y%m%d-%H%M%S"):
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError:
            continue
    return None


def _fmt_ts(ts: Optional[float]) -> str:
    if ts is None:
        return UNKNOWN
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return UNKNOWN


def format_duration(seconds: Optional[float]) -> str:
    """格式化秒數為可讀字串；缺資料時回傳「未知」。"""
    if seconds is None or isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return UNKNOWN
    secs = max(0.0, float(seconds))
    if secs < 60:
        return f"{secs:.1f}s"
    total_int = int(secs)
    hours, rest = divmod(total_int, 3600)
    minutes, rem = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02}:{rem:02}"
    return f"{minutes}:{rem:02}"


def _command_key(spec: Any) -> Optional[str]:
    return checkqueue.command_key(spec)


def _file_mtime(path: Path) -> Optional[float]:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _rel_evidence(control_root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(control_root.resolve()).as_posix()
    except (OSError, ValueError):
        return str(path)


def is_slow_duration(run_seconds: Optional[float], median_seconds: Optional[float], thresholds: dict) -> bool:
    """偏慢判定：超過中位數 multiplier 倍（預設 1.5），且多出至少 min_extra_seconds（預設 60 秒）。"""
    if run_seconds is None or median_seconds is None:
        return False
    if isinstance(run_seconds, bool) or isinstance(median_seconds, bool):
        return False
    mult = thresholds.get("multiplier", 1.5)
    min_extra = thresholds.get("min_extra_seconds", 60.0)
    return run_seconds > median_seconds * mult and (run_seconds - median_seconds) >= min_extra


def is_queue_too_long(wait_seconds: Optional[float], run_seconds: Optional[float], thresholds: dict) -> bool:
    """排隊過久：等待超過 queue_wait_seconds（預設 300s），且佔該次驗證總時間 queue_wait_ratio（預設 40%）以上。"""
    if wait_seconds is None or isinstance(wait_seconds, bool):
        return False
    if wait_seconds <= thresholds.get("queue_wait_seconds", 300.0):
        return False
    run_val = float(run_seconds) if isinstance(run_seconds, (int, float)) and not isinstance(run_seconds, bool) and run_seconds >= 0 else 0.0
    total = float(wait_seconds) + run_val
    if total <= 0:
        return False
    return (float(wait_seconds) / total) >= thresholds.get("queue_wait_ratio", 0.4)


def _resolve_dispatch(thread: Path, dispatch_id: Optional[str]) -> Tuple[Optional[str], Optional[Path], dict, dict]:
    state = _safe_read_json(thread / "state.json") or {}
    latest = state.get("relay") if isinstance(state.get("relay"), dict) else {}
    did = dispatch_id or latest.get("dispatch_id")
    dispatches_dir = thread / "dispatches"
    if not did and dispatches_dir.is_dir():
        candidates = sorted((p for p in dispatches_dir.iterdir() if p.is_dir()), key=lambda p: _file_mtime(p) or 0.0)
        if candidates:
            did = candidates[-1].name
    if not did:
        return None, None, state, {}
    dispatch_dir = dispatches_dir / did
    meta = _safe_read_json(dispatch_dir / "manifest.json") or {}
    relay = latest if latest.get("dispatch_id") == did else (_safe_read_json(dispatch_dir / "relay.json") or {})
    if not meta and relay:
        meta = dict(relay)
    return did, (dispatch_dir if dispatch_dir.is_dir() else None), state, meta


def _collect_project_check_records(control_root: Path) -> List[dict]:
    """掃描同控制工作區所有歷史 check-*.json 與 integration-check-*.json（只讀、去重）。"""
    threads_dir = control_root / ".agora" / "threads"
    records: List[dict] = []
    seen_batches = set()

    def add_record(path: Path, data: dict, kind: str, thread_name: str, did: str):
        batch_id = data.get("batch_id")
        if batch_id:
            if batch_id in seen_batches:
                return
            seen_batches.add(batch_id)
        timing = data.get("timing") if isinstance(data.get("timing"), dict) else {}
        run_s = timing.get("run_seconds")
        wait_s = timing.get("wait_seconds")
        end_ts = _parse_ts(data.get("time")) or _file_mtime(path)
        start_ts = None
        if end_ts is not None and isinstance(run_s, (int, float)):
            wait_val = float(wait_s) if isinstance(wait_s, (int, float)) else 0.0
            start_ts = end_ts - float(run_s) - wait_val
        records.append({
            "path": path,
            "kind": kind,
            "batch_id": batch_id,
            "thread": thread_name,
            "dispatch_id": did,
            "status": data.get("status"),
            "exit_code": data.get("exit_code"),
            "complete": data.get("complete"),
            "check_command": data.get("check_command"),
            "command_key": _command_key(data.get("check_command")),
            "wait_seconds": float(wait_s) if isinstance(wait_s, (int, float)) and not isinstance(wait_s, bool) else None,
            "run_seconds": float(run_s) if isinstance(run_s, (int, float)) and not isinstance(run_s, bool) else None,
            "end_ts": end_ts,
            "start_ts": start_ts,
        })

    if threads_dir.is_dir():
        for thread_dir in sorted(threads_dir.iterdir()):
            disp_root = thread_dir / "dispatches"
            if not disp_root.is_dir():
                continue
            for ddir in sorted(disp_root.iterdir()):
                if not ddir.is_dir():
                    continue
                for pattern, kind in (("check-*.json", "check"), ("manual-check-*.json", "check"), ("integration-check-*.json", "merge")):
                    for path in sorted(ddir.glob(pattern)):
                        data = _safe_read_json(path)
                        if data is not None:
                            add_record(path, data, kind, thread_dir.name, ddir.name)
                meta = _safe_read_json(ddir / "manifest.json")
                if meta:
                    merge_rec = meta.get("merge_record") if isinstance(meta.get("merge_record"), dict) else {}
                    cr = merge_rec.get("check_result") if isinstance(merge_rec.get("check_result"), dict) else None
                    if cr:
                        rec_path = Path(cr["record"]) if cr.get("record") else (ddir / "manifest.json")
                        add_record(rec_path, cr, "merge", thread_dir.name, ddir.name)

    int_dir = control_root / ".agora" / "integration-checks"
    if int_dir.is_dir():
        for path in sorted(int_dir.glob("integration-check-*.json")):
            data = _safe_read_json(path)
            if data is not None:
                add_record(path, data, "merge", "", "")
    return records


def _baseline_for_check(
    all_records: List[dict],
    *,
    kind: str,
    command_key: Optional[str],
    current_batch_id: Optional[str],
    current_end_ts: Optional[float],
    thresholds: dict,
) -> dict:
    """比對同專案、同類型、同驗證指令，在本次之前的最近 N 筆成功紀錄（排除本次）。"""
    min_samples = thresholds.get("min_samples", 5)
    if not command_key:
        return {"sample_count": 0, "min_samples": min_samples, "median_seconds": None, "insufficient": True}
    candidates = []
    for rec in all_records:
        if rec["kind"] != kind:
            continue
        if rec["command_key"] != command_key:
            continue
        if current_batch_id and rec["batch_id"] == current_batch_id:
            continue
        passed = (rec["status"] == "passed") or (rec["exit_code"] == 0 and rec["complete"] is True)
        if not passed or rec["run_seconds"] is None:
            continue
        if current_end_ts is not None and rec["end_ts"] is not None and rec["end_ts"] > current_end_ts:
            continue
        candidates.append(rec)
    candidates.sort(key=lambda r: r["end_ts"] or 0.0)
    recent = candidates[-min_samples:]
    durations = [r["run_seconds"] for r in recent if r["run_seconds"] is not None]
    if len(durations) < min_samples:
        return {
            "sample_count": len(durations),
            "min_samples": min_samples,
            "median_seconds": statistics.median(durations) if durations else None,
            "insufficient": True,
        }
    return {
        "sample_count": len(durations),
        "min_samples": min_samples,
        "median_seconds": float(statistics.median(durations)),
        "insufficient": False,
    }


def _overlapping_facts(
    control_root: Path,
    all_records: List[dict],
    *,
    start_ts: Optional[float],
    end_ts: Optional[float],
    current_batch_id: Optional[str],
) -> List[str]:
    """只列出紀錄能證明的時間重疊事實，不寫因果推論。"""
    if start_ts is None or end_ts is None:
        return []
    facts: List[str] = []
    seen = set()
    for rec in all_records:
        if current_batch_id and rec["batch_id"] == current_batch_id:
            continue
        r_start, r_end = rec["start_ts"], rec["end_ts"]
        if r_start is None or r_end is None:
            continue
        if r_start <= end_ts and r_end >= start_ts:
            label = f"{rec['thread']}/{rec['dispatch_id']}".strip("/") or (rec["batch_id"] or "其他批次")
            fact = f"同專案同時段批次：{label}"
            if fact not in seen:
                seen.add(fact)
                facts.append(fact)

    # 檢查其他已信任專案的 check-slots 歷史時間重疊
    try:
        trusted = trust.list_records()
    except Exception:
        trusted = []
    cur_resolved = str(control_root.resolve())
    for item in trusted:
        ws_str = item.get("workspace")
        if not ws_str or item.get("revoked_at"):
            continue
        try:
            other_root = Path(ws_str).resolve()
        except OSError:
            continue
        if str(other_root) == cur_resolved:
            continue
        slots_path = other_root / ".agora" / "check-slots"
        if not slots_path.is_dir():
            continue
        try:
            slot_files = list(slots_path.glob("history-*.json")) + list(slots_path.glob("slot-*.json"))
        except OSError:
            continue
        for sf in slot_files:
            mtime = _file_mtime(sf)
            if mtime is not None and start_ts <= mtime <= end_ts:
                fact = f"同時段其他專案驗證：{other_root.name}"
                if fact not in seen:
                    seen.add(fact)
                    facts.append(fact)
                break
    return facts


def _collect_env_step(control_root: Path, dispatch_dir: Optional[Path], meta: dict) -> Optional[dict]:
    if not dispatch_dir:
        return None
    env_log = dispatch_dir / "environment.log"
    status = meta.get("environment_status")
    if not env_log.is_file() and not status:
        return None
    timestamps: List[float] = []
    if env_log.is_file():
        try:
            for line in env_log.read_text(encoding="utf-8", errors="replace").splitlines():
                m = _ENV_TS_RE.match(line)
                if m:
                    ts = _parse_ts(m.group(1))
                    if ts is not None:
                        timestamps.append(ts)
        except OSError:
            pass
    start_ts = timestamps[0] if timestamps else None
    duration = round(max(0.0, timestamps[-1] - timestamps[0]), 3) if len(timestamps) >= 2 else None
    flags = [UNKNOWN] if duration is None else []
    return {
        "name": "環境準備",
        "kind": "env_setup",
        "started_ts": start_ts,
        "started_at": _fmt_ts(start_ts),
        "duration_seconds": duration,
        "duration_display": format_duration(duration),
        "flags": flags,
        "reasons": [],
        "evidence": _rel_evidence(control_root, env_log) if env_log.is_file() else _rel_evidence(control_root, dispatch_dir / "manifest.json"),
        "baseline": None,
    }


def _collect_ai_steps(control_root: Path, thread: Path, state: dict, meta: dict, relay: dict) -> List[dict]:
    work_log = control_root / ".agora" / "work_log.jsonl"
    entries = _safe_read_jsonl(work_log)
    work_timeout = int(os.getenv("AGORA_WORK_TIMEOUT", "7200"))

    # 優先使用 manifest.json 的原始 started（assign --resume 會覆寫 relay.started）
    start_bound = _parse_ts((meta or {}).get("started")) or _parse_ts((relay or {}).get("started"))
    cur_did = (meta or {}).get("dispatch_id") or (relay or {}).get("dispatch_id")
    end_bound: Optional[float] = None
    if start_bound is not None:
        for e in entries:
            if e.get("kind") == "dispatch" and e.get("thread") == thread.name:
                if cur_did and e.get("dispatch_id") == cur_did:
                    continue
                dts = _parse_ts(e.get("time"))
                if dts is not None and dts > start_bound + 5.0:
                    if end_bound is None or dts < end_bound:
                        end_bound = dts

    calls = []
    for e in entries:
        if e.get("kind") != "call" or e.get("thread") != thread.name or e.get("call_kind") != "work":
            continue
        ts = _parse_ts(e.get("time"))
        if start_bound is not None and (ts is None or ts < start_bound - 5.0):
            continue
        if end_bound is not None and (ts is None or ts >= end_bound):
            continue
        calls.append(e)

    steps: List[dict] = []
    if calls:
        for idx, entry in enumerate(calls, 1):
            wall = entry.get("wall_seconds")
            dur = float(wall) if isinstance(wall, (int, float)) and not isinstance(wall, bool) else None
            end_ts = _parse_ts(entry.get("time"))
            start_ts = (end_ts - dur) if (end_ts is not None and dur is not None) else end_ts
            flags: List[str] = []
            reasons: List[str] = []
            if dur is None:
                flags.append(UNKNOWN)
            if entry.get("ok") is False and dur is not None and dur >= work_timeout:
                flags.append("逾時")
                reasons.append(f"AI 呼叫達上限（{work_timeout}s）")
            party = entry.get("party") or "AI"
            steps.append({
                "name": f"AI 第 {idx} 輪（{party}）",
                "kind": "ai_round",
                "started_ts": start_ts,
                "started_at": _fmt_ts(start_ts),
                "duration_seconds": dur,
                "duration_display": format_duration(dur),
                "flags": flags,
                "reasons": reasons,
                "evidence": ".agora/work_log.jsonl",
                "baseline": None,
            })
        return steps

    # 備援：從 state.json 讀取（若無 work_log.jsonl）
    idx = 0
    for msg in state.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        stats = msg.get("stats") if isinstance(msg.get("stats"), dict) else None
        if not stats or stats.get("call_kind") != "work":
            continue
        end_ts = _parse_ts(msg.get("time"))
        if start_bound is not None and (end_ts is None or end_ts < start_bound - 5.0):
            continue
        if end_bound is not None and (end_ts is None or end_ts >= end_bound):
            continue
        idx += 1
        wall = stats.get("wall_seconds")
        dur = float(wall) if isinstance(wall, (int, float)) and not isinstance(wall, bool) else None
        start_ts = (end_ts - dur) if (end_ts is not None and dur is not None) else end_ts
        steps.append({
            "name": f"AI 第 {idx} 輪（{msg.get('speaker') or 'AI'}）",
            "kind": "ai_round",
            "started_ts": start_ts,
            "started_at": _fmt_ts(start_ts),
            "duration_seconds": dur,
            "duration_display": format_duration(dur),
            "flags": [UNKNOWN] if dur is None else [],
            "reasons": [],
            "evidence": _rel_evidence(control_root, thread / "state.json"),
            "baseline": None,
        })
    return steps


_UNITTEST_RAN_RE = re.compile(r"^Ran\s+\d+\s+tests?\s+in\s+(\d+(?:\.\d+)?)s\s*$", re.M)
_PYTEST_SUMMARY_RE = re.compile(
    r"^=*\s*\d+\s+(?:passed|failed|error|errors|skipped|xfailed|xpassed|warnings?|deselected).*?\bin\s+(\d+(?:\.\d+)?)s\b",
    re.M | re.I,
)


def _parse_test_log_duration(log_path: Path) -> Optional[float]:
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    matches = _UNITTEST_RAN_RE.findall(text) or _PYTEST_SUMMARY_RE.findall(text)
    if not matches:
        return None
    return round(sum(float(m) for m in matches), 3)


def _collect_targeted_steps(control_root: Path, dispatch_dir: Optional[Path]) -> List[dict]:
    if not dispatch_dir:
        return []
    last_path = dispatch_dir / "test-last.json"
    last_data = _safe_read_json(last_path) or {}
    last_log_name = last_data.get("log")
    logs = sorted(dispatch_dir.glob("test-*.log"), key=lambda p: (_file_mtime(p) or 0.0, p.name))
    steps: List[dict] = []
    if not logs and last_data:
        elapsed = last_data.get("elapsed")
        dur = float(elapsed) if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool) else None
        end_ts = _parse_ts(last_data.get("time"))
        start_ts = (end_ts - dur) if (end_ts is not None and dur is not None) else end_ts
        flags = []
        reasons = []
        if dur is None:
            flags.append(UNKNOWN)
        if last_data.get("timed_out") or last_data.get("exit_code") == 124:
            flags.append("逾時")
            reasons.append("局部測試撞上限")
        steps.append({
            "name": "局部測試 #1",
            "kind": "targeted_test",
            "started_ts": start_ts,
            "started_at": _fmt_ts(start_ts),
            "duration_seconds": dur,
            "duration_display": format_duration(dur),
            "flags": flags,
            "reasons": reasons,
            "evidence": _rel_evidence(control_root, last_path),
            "baseline": None,
        })
        return steps

    for idx, log_path in enumerate(logs, 1):
        is_last = (last_log_name == log_path.name) or (idx == len(logs) and not last_log_name and bool(last_data))
        flags: List[str] = []
        reasons: List[str] = []
        dur: Optional[float] = None
        end_ts = _file_mtime(log_path)
        m = _TEST_LOG_TS_RE.match(log_path.name)
        if end_ts is None and m:
            end_ts = _parse_ts(m.group(1))
        evidence = _rel_evidence(control_root, log_path)
        if is_last and last_data:
            elapsed = last_data.get("elapsed")
            if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
                dur = float(elapsed)
            end_ts = _parse_ts(last_data.get("time")) or end_ts
            if last_data.get("timed_out") or last_data.get("exit_code") == 124:
                flags.append("逾時")
                reasons.append("局部測試撞上限")
            evidence = f"{_rel_evidence(control_root, last_path)} ({log_path.name})"
        if dur is None:
            dur = _parse_test_log_duration(log_path)
        if dur is None:
            flags.append(UNKNOWN)
        start_ts = (end_ts - dur) if (end_ts is not None and dur is not None) else end_ts
        steps.append({
            "name": f"局部測試 #{idx}",
            "kind": "targeted_test",
            "started_ts": start_ts,
            "started_at": _fmt_ts(start_ts),
            "duration_seconds": dur,
            "duration_display": format_duration(dur),
            "flags": flags,
            "reasons": reasons,
            "evidence": evidence,
            "baseline": None,
        })
    return steps


def _add_verification_steps(
    steps: List[dict],
    control_root: Path,
    all_records: List[dict],
    *,
    label_prefix: str,
    queue_kind: str,
    run_kind: str,
    baseline_kind: str,
    rec: dict,
    thresholds: dict,
    prior_failed: bool,
):
    wait_s = rec["wait_seconds"]
    run_s = rec["run_seconds"]
    end_ts = rec["end_ts"]
    run_start_ts = (end_ts - run_s) if (end_ts is not None and run_s is not None) else None
    queue_start_ts = (run_start_ts - wait_s) if (run_start_ts is not None and wait_s is not None) else rec["start_ts"]
    ev_rel = _rel_evidence(control_root, rec["path"])

    q_flags: List[str] = []
    q_reasons: List[str] = []
    if wait_s is None:
        q_flags.append(UNKNOWN)
    elif is_queue_too_long(wait_s, run_s, thresholds):
        q_flags.append("排隊過久")
        q_reasons.extend(_overlapping_facts(
            control_root, all_records, start_ts=queue_start_ts, end_ts=run_start_ts or end_ts,
            current_batch_id=rec["batch_id"],
        ))
    steps.append({
        "name": f"{label_prefix}（排隊）",
        "kind": queue_kind,
        "started_ts": queue_start_ts,
        "started_at": _fmt_ts(queue_start_ts),
        "duration_seconds": wait_s,
        "duration_display": format_duration(wait_s),
        "flags": q_flags,
        "reasons": q_reasons,
        "evidence": ev_rel,
        "baseline": None,
    })

    r_flags: List[str] = []
    r_reasons: List[str] = []
    baseline_info = None
    if run_s is None:
        r_flags.append(UNKNOWN)
    else:
        baseline_info = _baseline_for_check(
            all_records,
            kind=baseline_kind,
            command_key=rec["command_key"],
            current_batch_id=rec["batch_id"],
            current_end_ts=end_ts,
            thresholds=thresholds,
        )
        if baseline_info["insufficient"]:
            r_flags.append("基準不足")
        elif is_slow_duration(run_s, baseline_info["median_seconds"], thresholds):
            r_flags.append("偏慢")
            r_reasons.extend(_overlapping_facts(
                control_root, all_records, start_ts=run_start_ts, end_ts=end_ts,
                current_batch_id=rec["batch_id"],
            ))
    if rec["status"] == "timeout":
        r_flags.append("逾時")
    if prior_failed:
        r_reasons.append("驗證失敗後重跑")
    steps.append({
        "name": f"{label_prefix}（執行）",
        "kind": run_kind,
        "started_ts": run_start_ts,
        "started_at": _fmt_ts(run_start_ts),
        "duration_seconds": run_s,
        "duration_display": format_duration(run_s),
        "flags": r_flags,
        "reasons": r_reasons,
        "evidence": ev_rel,
        "baseline": baseline_info,
    })


def _collect_check_and_merge_steps(
    control_root: Path,
    dispatch_dir: Optional[Path],
    meta: dict,
    all_records: List[dict],
    thresholds: dict,
) -> List[dict]:
    steps: List[dict] = []
    seen_batches = set()

    def parse_local(path: Path, kind: str) -> Optional[dict]:
        data = _safe_read_json(path)
        if not data:
            return None
        bid = data.get("batch_id")
        if bid and bid in seen_batches:
            return None
        if bid:
            seen_batches.add(bid)
        timing = data.get("timing") if isinstance(data.get("timing"), dict) else {}
        run_s = timing.get("run_seconds")
        wait_s = timing.get("wait_seconds")
        end_ts = _parse_ts(data.get("time")) or _file_mtime(path)
        start_ts = None
        if end_ts is not None and isinstance(run_s, (int, float)):
            start_ts = end_ts - float(run_s) - (float(wait_s) if isinstance(wait_s, (int, float)) else 0.0)
        return {
            "path": path,
            "kind": kind,
            "batch_id": bid,
            "status": data.get("status"),
            "exit_code": data.get("exit_code"),
            "complete": data.get("complete"),
            "check_command": data.get("check_command"),
            "command_key": _command_key(data.get("check_command")),
            "wait_seconds": float(wait_s) if isinstance(wait_s, (int, float)) and not isinstance(wait_s, bool) else None,
            "run_seconds": float(run_s) if isinstance(run_s, (int, float)) and not isinstance(run_s, bool) else None,
            "end_ts": end_ts,
            "start_ts": start_ts,
        }

    # 1. 收尾完整驗證 & 手動驗證
    check_recs: List[dict] = []
    if dispatch_dir:
        for pattern, label in (("check-*.json", "收尾完整驗證"), ("manual-check-*.json", "手動完整驗證")):
            for p in sorted(dispatch_dir.glob(pattern), key=lambda x: (_file_mtime(x) or 0.0, x.name)):
                rec = parse_local(p, "check")
                if rec:
                    rec["_label"] = label
                    check_recs.append(rec)
    if not check_recs and isinstance(meta.get("check_result"), dict):
        cr = meta["check_result"]
        bid = cr.get("batch_id")
        if not bid or bid not in seen_batches:
            if bid:
                seen_batches.add(bid)
            timing = cr.get("timing") if isinstance(cr.get("timing"), dict) else {}
            run_s = timing.get("run_seconds")
            wait_s = timing.get("wait_seconds")
            end_ts = _parse_ts(cr.get("time"))
            check_recs.append({
                "path": (dispatch_dir / "manifest.json") if dispatch_dir else Path("manifest.json"),
                "kind": "check",
                "batch_id": bid,
                "status": cr.get("status"),
                "exit_code": cr.get("exit_code"),
                "complete": cr.get("complete"),
                "check_command": cr.get("check_command"),
                "command_key": _command_key(cr.get("check_command")),
                "wait_seconds": float(wait_s) if isinstance(wait_s, (int, float)) and not isinstance(wait_s, bool) else None,
                "run_seconds": float(run_s) if isinstance(run_s, (int, float)) and not isinstance(run_s, bool) else None,
                "end_ts": end_ts,
                "start_ts": None,
                "_label": "收尾完整驗證",
            })

    prior_failed = False
    for idx, rec in enumerate(check_recs, 1):
        suffix = f" #{idx}" if len(check_recs) > 1 else ""
        _add_verification_steps(
            steps,
            control_root,
            all_records,
            label_prefix=f"{rec['_label']}{suffix}",
            queue_kind="finalize_check_queue",
            run_kind="finalize_check_run",
            baseline_kind="check",
            rec=rec,
            thresholds=thresholds,
            prior_failed=prior_failed,
        )
        if rec.get("exit_code") not in (None, 0) or rec.get("status") in ("failed", "timeout", "aborted"):
            prior_failed = True

    # 2. 基準重跑
    bc = meta.get("baseline_comparison") if isinstance(meta.get("baseline_comparison"), dict) else None
    if bc:
        verif = bc.get("verification") if isinstance(bc.get("verification"), dict) else {}
        run_s = verif.get("run_seconds")
        wait_s = verif.get("wait_seconds")
        dur = (float(wait_s or 0) + float(run_s)) if isinstance(run_s, (int, float)) and not isinstance(run_s, bool) else None
        b_flags = [UNKNOWN] if dur is None else []
        if verif.get("status") == "timeout":
            b_flags.append("逾時")
        steps.append({
            "name": "基準重跑",
            "kind": "baseline_rerun",
            "started_ts": _parse_ts(bc.get("time")),
            "started_at": _fmt_ts(_parse_ts(bc.get("time"))),
            "duration_seconds": dur,
            "duration_display": format_duration(dur),
            "flags": b_flags,
            "reasons": [],
            "evidence": _rel_evidence(control_root, (dispatch_dir / "manifest.json") if dispatch_dir else Path("manifest.json")),
            "baseline": None,
        })

    # 3. 整合驗證（依 batch_id 去重：可能同時存在於 integration-check-*.json 與 merge_record.check_result）
    merge_recs: List[dict] = []
    if dispatch_dir:
        for p in sorted(dispatch_dir.glob("integration-check-*.json"), key=lambda x: (_file_mtime(x) or 0.0, x.name)):
            rec = parse_local(p, "merge")
            if rec:
                merge_recs.append(rec)
    merge_rec = meta.get("merge_record") if isinstance(meta.get("merge_record"), dict) else {}
    m_cr = merge_rec.get("check_result") if isinstance(merge_rec.get("check_result"), dict) else None
    if m_cr:
        bid = m_cr.get("batch_id")
        if not bid or bid not in seen_batches:
            if bid:
                seen_batches.add(bid)
            timing = m_cr.get("timing") if isinstance(m_cr.get("timing"), dict) else {}
            run_s = timing.get("run_seconds")
            wait_s = timing.get("wait_seconds")
            end_ts = _parse_ts(m_cr.get("time"))
            rec_path = Path(m_cr["record"]) if m_cr.get("record") else ((dispatch_dir / "manifest.json") if dispatch_dir else Path("manifest.json"))
            merge_recs.append({
                "path": rec_path,
                "kind": "merge",
                "batch_id": bid,
                "status": m_cr.get("status"),
                "exit_code": m_cr.get("exit_code"),
                "complete": m_cr.get("complete"),
                "check_command": m_cr.get("check_command"),
                "command_key": _command_key(m_cr.get("check_command")),
                "wait_seconds": float(wait_s) if isinstance(wait_s, (int, float)) and not isinstance(wait_s, bool) else None,
                "run_seconds": float(run_s) if isinstance(run_s, (int, float)) and not isinstance(run_s, bool) else None,
                "end_ts": end_ts,
                "start_ts": (end_ts - float(run_s) - float(wait_s or 0.0)) if (end_ts is not None and isinstance(run_s, (int, float))) else None,
            })

    prior_merge_failed = False
    for idx, rec in enumerate(merge_recs, 1):
        suffix = f" #{idx}" if len(merge_recs) > 1 else ""
        _add_verification_steps(
            steps,
            control_root,
            all_records,
            label_prefix=f"整合驗證{suffix}",
            queue_kind="integration_check_queue",
            run_kind="integration_check_run",
            baseline_kind="merge",
            rec=rec,
            thresholds=thresholds,
            prior_failed=prior_merge_failed,
        )
        if rec.get("exit_code") not in (None, 0) or rec.get("status") in ("failed", "timeout", "aborted"):
            prior_merge_failed = True

    return steps


def _collect_human_wait_steps(control_root: Path, dispatch_dir: Optional[Path], meta: dict) -> List[dict]:
    steps: List[dict] = []
    merge_rec = meta.get("merge_record") if isinstance(meta.get("merge_record"), dict) else {}
    commit_ts = None
    if isinstance(meta.get("check_result"), dict):
        commit_ts = _parse_ts(meta["check_result"].get("time"))
    merge_ts = _parse_ts(merge_rec.get("at"))
    if meta.get("commit_sha") and merge_ts is not None:
        dur = round(max(0.0, merge_ts - commit_ts), 3) if commit_ts is not None else None
        flags = ["等待人"] + ([UNKNOWN] if dur is None else [])
        steps.append({
            "name": "等待合併（commit → merge）",
            "kind": "human_wait",
            "started_ts": commit_ts,
            "started_at": _fmt_ts(commit_ts),
            "duration_seconds": dur,
            "duration_display": format_duration(dur),
            "flags": flags,
            "reasons": [],
            "evidence": _rel_evidence(control_root, (dispatch_dir / "manifest.json") if dispatch_dir else Path("manifest.json")),
            "baseline": None,
        })
    push = meta.get("handoff_push") if isinstance(meta.get("handoff_push"), dict) else {}
    push_ts = _parse_ts(push.get("at"))
    if merge_ts is not None and push_ts is not None:
        dur = round(max(0.0, push_ts - merge_ts), 3)
        steps.append({
            "name": "等待推送（merge → push）",
            "kind": "human_wait",
            "started_ts": merge_ts,
            "started_at": _fmt_ts(merge_ts),
            "duration_seconds": dur,
            "duration_display": format_duration(dur),
            "flags": ["等待人"],
            "reasons": [],
            "evidence": _rel_evidence(control_root, (dispatch_dir / "manifest.json") if dispatch_dir else Path("manifest.json")),
            "baseline": None,
        })
    return steps


_RERUN_LABELS = {
    "finalize_check_run": "收尾完整驗證",
    "integration_check_run": "整合驗證",
    "baseline_rerun": "基準重跑",
}


def _mark_reruns(steps: List[dict]) -> List[dict]:
    """統計可重跑步驟（局部測試屬正常開發迭代，不算重跑）；重跑 >= 2 次時僅於摘要標示一次。"""
    counts: Dict[str, int] = {}
    for step in steps:
        kind = step["kind"]
        if kind in _RERUN_LABELS:
            counts[kind] = counts.get(kind, 0) + 1
    rerun_anomalies: List[dict] = []
    for kind, label in _RERUN_LABELS.items():
        rerun_count = counts.get(kind, 0) - 1
        if rerun_count >= 2:
            rerun_anomalies.append({
                "name": label,
                "flags": [f"重跑 {rerun_count} 次"],
                "duration_display": "",
            })
    return rerun_anomalies


def build_timeline(control_root: Path, thread: Path, *, dispatch_id: Optional[str] = None) -> dict:
    """唯讀彙整指定討論串／分派的流程步驟耗時與異常標示。絕不拋出例外。"""
    try:
        did, dispatch_dir, state, meta = _resolve_dispatch(thread, dispatch_id)
        relay = (state.get("relay") if isinstance(state.get("relay"), dict) else {})
        thresholds = config.slow_thresholds(control_root)
        all_records = _collect_project_check_records(control_root)

        steps: List[dict] = []
        env_step = _collect_env_step(control_root, dispatch_dir, meta)
        if env_step:
            steps.append(env_step)
        steps.extend(_collect_ai_steps(control_root, thread, state, meta, relay))
        steps.extend(_collect_targeted_steps(control_root, dispatch_dir))
        steps.extend(_collect_check_and_merge_steps(control_root, dispatch_dir, meta, all_records, thresholds))
        steps.extend(_collect_human_wait_steps(control_root, dispatch_dir, meta))
        rerun_anomalies = _mark_reruns(steps)

        process_steps = [s for s in steps if s["kind"] != "human_wait" and s["duration_seconds"] is not None]
        slowest = max(process_steps, key=lambda s: s["duration_seconds"]) if process_steps else None
        anomalies = [
            {"name": s["name"], "flags": [f for f in s["flags"] if f not in ("基準不足", "等待人", UNKNOWN)], "duration_display": s["duration_display"]}
            for s in steps
            if any(f not in ("基準不足", "等待人", UNKNOWN) for f in s["flags"])
        ] + rerun_anomalies
        return {
            "thread": thread.name,
            "dispatch_id": did,
            "steps": steps,
            "slowest_step": {
                "name": slowest["name"],
                "kind": slowest["kind"],
                "duration_seconds": slowest["duration_seconds"],
                "duration_display": slowest["duration_display"],
            } if slowest else None,
            "anomalies": anomalies,
            "thresholds": thresholds,
        }
    except Exception:
        return {
            "thread": thread.name if isinstance(thread, Path) else str(thread),
            "dispatch_id": dispatch_id,
            "steps": [],
            "slowest_step": None,
            "anomalies": [],
            "thresholds": dict(config.DEFAULT_SLOW_THRESHOLDS),
        }


def summarize_dispatch(control_root: Path, thread: Path, dispatch_id: Optional[str] = None) -> Optional[str]:
    """供 watch 與 hook 結案摘要使用的單行耗時摘要。"""
    data = build_timeline(control_root, thread, dispatch_id=dispatch_id)
    slowest = data.get("slowest_step")
    anomalies = data.get("anomalies") or []
    if not slowest and not anomalies:
        return None
    parts: List[str] = []
    if slowest:
        parts.append(f"最慢步驟：{slowest['name']} {slowest['duration_display']}")
    if anomalies:
        anom_str = "、".join(f"{a['name']}（{'／'.join(a['flags'])}）" for a in anomalies)
        parts.append(f"偏慢／異常：{anom_str}")
    return "｜".join(parts)


def format_timeline(data: dict) -> str:
    """格式化 `agora timeline` 的人類可讀輸出。"""
    lines = [f"時間軸：{data['thread']}" + (f" / {data['dispatch_id']}" if data.get("dispatch_id") else "")]
    steps = data.get("steps") or []
    if not steps:
        lines.append("  （目前沒有可彙整的步驟紀錄）")
        return "\n".join(lines)
    for step in steps:
        flags_str = f" [{'、'.join(step['flags'])}]" if step.get("flags") else ""
        lines.append(
            f"- {step['started_at']} | {step['name']} | {step['duration_display']}{flags_str} | 來源：{step['evidence']}"
        )
        for reason in step.get("reasons") or []:
            lines.append(f"    原因（紀錄事實）：{reason}")
    parts = []
    if data.get("slowest_step"):
        s = data["slowest_step"]
        parts.append(f"最慢步驟：{s['name']} {s['duration_display']}")
    if data.get("anomalies"):
        parts.append("偏慢／異常：" + "、".join(f"{a['name']}（{'／'.join(a['flags'])}）" for a in data["anomalies"]))
    if parts:
        lines.append("摘要：" + "｜".join(parts))
    return "\n".join(lines)
