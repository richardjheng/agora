"""從完整驗證輸出保守抽取失敗摘要（純顯示用，不參與基準比對或核准）。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from agoralib import checkqueue

MAX_IDS = 10
TAIL_LINES = 50

_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_UNITTEST_RAN_RE = re.compile(r"^Ran (\d+) tests? in [\d.]+s\s*$")
_UNITTEST_FAILED_RE = re.compile(r"^FAILED \(([^)\r\n]+)\)\s*$")
_UNITTEST_SEP_RE = re.compile(r"^={70,}\s*$")
_UNITTEST_HEADER_RE = re.compile(r"^(?:ERROR|FAIL): \S+ \(([^()\s]+)\)(?:\s.*|\s*)$")

_PYTEST_SUMMARY_RE = re.compile(
    r"^(?:(=+)[ \t]*)?((?:\d+\s+[a-z]+(?:,\s*)?)+)\s+in\s+\d+(?:\.\d+)?s(?:\s+\([^)\r\n]*\))?(?(1)[ \t]*=+|)[ \t]*$"
)
_PYTEST_COUNT_KEYS = frozenset({
    "passed", "failed", "error", "errors", "skipped",
    "xfailed", "xpassed", "deselected", "warning", "warnings", "rerun", "reruns",
})
_PYTEST_SHORT_SUMMARY_RE = re.compile(r"^=+\s*short test summary info\s*=+\s*$", re.I)
_PYTEST_ITEM_RE = re.compile(r"^(?:FAILED|ERROR)\s+(.+?)(?:\s+-\s+.*|\s*)$")
_SYNTAX_HEADER_RE = re.compile(r"^語法檢查：\d+ 個檔案，(\d+) 個錯誤\s*$", re.M)


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text or "")


def _dedupe_limit(items: List[str], limit: int = MAX_IDS) -> Tuple[List[str], bool]:
    seen = set()
    unique: List[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique[:limit], len(unique) > limit


def _find_settlement(lines: List[str]) -> Optional[Tuple[int, str, int, int, Dict[str, int]]]:
    """只在最後 TAIL_LINES 行尋找最後一組完整結算。
    回傳 (end_idx, framework, anchor_idx, ran, counts) 或 None。"""
    tail_start = max(0, len(lines) - TAIL_LINES)
    best: Optional[Tuple[int, str, int, int, Dict[str, int]]] = None

    for idx in range(tail_start, len(lines)):
        line = lines[idx]
        ran_match = _UNITTEST_RAN_RE.match(line)
        if ran_match:
            j = idx + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines):
                fail_match = _UNITTEST_FAILED_RE.match(lines[j])
                if fail_match:
                    kv = {k: int(v) for k, v in re.findall(r"\b(failures|errors|skipped)=(\d+)", fail_match.group(1))}
                    counts = {
                        "failures": kv.get("failures", 0),
                        "errors": kv.get("errors", 0),
                        "skipped": kv.get("skipped", 0),
                    }
                    candidate = (j, "unittest", idx, int(ran_match.group(1)), counts)
                    if best is None or candidate[0] >= best[0]:
                        best = candidate
            continue

        pytest_match = _PYTEST_SUMMARY_RE.match(line)
        if pytest_match:
            pairs = re.findall(r"(\d+)\s+([a-z]+)", pytest_match.group(2))
            if not pairs or not all(k in _PYTEST_COUNT_KEYS for _, k in pairs):
                continue
            counts_map: Dict[str, int] = {}
            for val, key in pairs:
                counts_map[key] = counts_map.get(key, 0) + int(val)
            failures = counts_map.get("failed", 0)
            errors = counts_map.get("error", 0) + counts_map.get("errors", 0)
            skipped = counts_map.get("skipped", 0)
            if failures > 0 or errors > 0:
                ran = sum(
                    counts_map.get(k, 0)
                    for k in ("passed", "failed", "error", "errors", "skipped", "xfailed", "xpassed")
                )
                counts = {"failures": failures, "errors": errors, "skipped": skipped}
                candidate = (idx, "pytest", idx, ran, counts)
                if best is None or candidate[0] >= best[0]:
                    best = candidate

    return best


def _extract_unittest_ids(lines: List[str], ran_idx: int, expected: int) -> Tuple[List[str], bool]:
    if expected <= 0:
        return [], False
    found: List[str] = []
    for idx in range(1, ran_idx):
        if _UNITTEST_SEP_RE.match(lines[idx - 1]):
            match = _UNITTEST_HEADER_RE.match(lines[idx])
            if match:
                found.append(match.group(1))
    if len(found) > expected:
        found = found[-expected:]
    return _dedupe_limit(found, MAX_IDS)


def _extract_pytest_ids(lines: List[str], summary_idx: int) -> Tuple[List[str], bool]:
    short_idx: Optional[int] = None
    for idx in range(summary_idx - 1, -1, -1):
        if _PYTEST_SHORT_SUMMARY_RE.match(lines[idx]):
            short_idx = idx
            break
    if short_idx is None:
        return [], False
    found: List[str] = []
    for line in lines[short_idx + 1 : summary_idx]:
        match = _PYTEST_ITEM_RE.match(line)
        if match:
            test_id = match.group(1).strip()
            if test_id:
                found.append(test_id)
    return _dedupe_limit(found, MAX_IDS)


def format_counts_text(ran: Optional[int], counts: Dict[str, int], *, framework: Optional[str] = None) -> str:
    parts: List[str] = []
    if counts.get("failures"):
        parts.append(f"{counts['failures']} 個失敗")
    if counts.get("errors"):
        parts.append(f"{counts['errors']} 個錯誤")
    count_str = "、".join(parts)
    if count_str:
        return f"{ran} 項中 {count_str}" if ran is not None else count_str
    if framework == "unittest" and ran is not None:
        return f"{ran} 項未通過"
    return ""


def _format_ids_parenthetical(ids: List[str], ids_truncated: bool) -> str:
    if not ids:
        return ""
    if len(ids) <= 3 and not ids_truncated:
        return f"（{'、'.join(ids)}）"
    return f"（{'、'.join(ids[:3])} 等）"


def extract(
    output: str,
    exit_code: Optional[int],
    *,
    syntax_errors: Optional[int] = 0,
    log: Optional[str] = None,
) -> Optional[dict]:
    """從完整原始驗證輸出抽取 `check_failure_summary`（僅非零結束碼時產生）。"""
    if not isinstance(exit_code, int) or isinstance(exit_code, bool) or exit_code == 0:
        return None

    clean = checkqueue.strip_queue_lines(strip_ansi(output or ""))
    lines = clean.splitlines()

    if syntax_errors is None:
        syn_match = _SYNTAX_HEADER_RE.search(clean)
        syn_count = int(syn_match.group(1)) if syn_match else 0
    else:
        syn_count = max(0, int(syntax_errors))

    settlement = _find_settlement(lines)
    framework: Optional[str] = None
    ran: Optional[int] = None
    counts: Dict[str, int] = {"failures": 0, "errors": 0, "skipped": 0}
    ids: List[str] = []
    ids_truncated = False

    if settlement is not None:
        _, framework, anchor_idx, ran, counts = settlement
        if framework == "unittest":
            ids, ids_truncated = _extract_unittest_ids(lines, anchor_idx, counts["failures"] + counts["errors"])
        elif framework == "pytest":
            ids, ids_truncated = _extract_pytest_ids(lines, anchor_idx)

    segments: List[str] = []
    if syn_count > 0:
        segments.append(f"{syn_count} 個語法錯誤")
    if framework is not None:
        detail = format_counts_text(ran, counts, framework=framework)
        if detail:
            segments.append(detail + _format_ids_parenthetical(ids, ids_truncated))

    if segments:
        text = "完整驗證失敗：" + "；".join(segments)
    else:
        text = f"完整驗證失敗（exit={exit_code}），詳見紀錄"

    return {
        "framework": framework,
        "ran": ran,
        "counts": counts,
        "ids": ids,
        "ids_truncated": ids_truncated,
        "syntax_errors": syn_count,
        "log": str(log) if log else None,
        "text": text,
    }


def resolve_log_path(meta: Optional[dict], result: Optional[dict]) -> Optional[str]:
    """紀錄路徑優先使用不可變的 check_result.log，沒有時才退回 check.log。"""
    if isinstance(result, dict) and result.get("log"):
        return str(result["log"])
    if isinstance(meta, dict) and meta.get("manifest"):
        return str(Path(meta["manifest"]).parent / "check.log")
    return None


def from_check_result(meta: Optional[dict], result: Optional[dict]) -> Optional[dict]:
    """從 run_task_check 產生的完整原始紀錄檔抽取 check_failure_summary。"""
    if not isinstance(result, dict):
        return None
    exit_code = result.get("exit_code")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool) or exit_code == 0:
        return None
    raw = ""
    for key in ("test_log", "log"):
        candidate = result.get(key)
        if candidate:
            path = Path(candidate)
            if path.is_file():
                try:
                    content = path.read_text(encoding="utf-8", errors="replace")
                    if content:
                        raw = content
                        break
                except OSError:
                    pass
    if not raw:
        raw = str(result.get("output_tail") or "")
    return extract(
        raw,
        exit_code,
        syntax_errors=result.get("syntax_errors"),
        log=resolve_log_path(meta, result),
    )


def is_check_failure(record: Optional[dict]) -> bool:
    """判斷是否為「接手方完成、收尾驗證失敗」（維持 status=failed）；不含中止與逾時。"""
    if not isinstance(record, dict):
        return False
    if record.get("status") != "failed":
        return False
    if record.get("commit_status") not in ("check_failed", "check_failed_preexisting"):
        return False
    check_result = record.get("check_result")
    if not isinstance(check_result, dict):
        return False
    if check_result.get("status") in ("aborted", "timeout"):
        return False
    exit_code = check_result.get("exit_code")
    return isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0


def summary_log_path(record: Optional[dict]) -> Optional[str]:
    if not isinstance(record, dict):
        return None
    summary = record.get("check_failure_summary")
    if isinstance(summary, dict) and summary.get("log"):
        return str(summary["log"])
    return resolve_log_path(record, record.get("check_result"))


def format_check_failure_message(record: Optional[dict]) -> str:
    """產生「收尾驗證失敗：…；成果保留未提交（紀錄：…）」訊息。"""
    summary = (record or {}).get("check_failure_summary")
    text = summary.get("text") if isinstance(summary, dict) else None
    if not text:
        exit_code = ((record or {}).get("check_result") or {}).get("exit_code")
        text = f"完整驗證失敗（exit={exit_code}），詳見紀錄" if exit_code is not None else "完整驗證失敗，詳見紀錄"
    log = summary_log_path(record)
    msg = f"收尾驗證失敗：{text}；成果保留未提交"
    if log:
        msg += f"（紀錄：{log}）"
    return msg


def format_reference_lines(summary: Optional[dict]) -> List[str]:
    """無法比對時，將 check_failure_summary 格式化為附註免責說明的參考摘要。"""
    if not isinstance(summary, dict):
        return []
    parts: List[str] = []
    if summary.get("syntax_errors"):
        parts.append(f"{summary['syntax_errors']} 個語法錯誤")
    counts = summary.get("counts") if isinstance(summary.get("counts"), dict) else {}
    if summary.get("framework") is not None:
        count_text = format_counts_text(summary.get("ran"), counts, framework=summary.get("framework"))
        if count_text:
            parts.append(count_text)
    ids = summary.get("ids") if isinstance(summary.get("ids"), list) else []
    if ids:
        id_str = ", ".join(str(x) for x in ids) + (" 等" if summary.get("ids_truncated") else "")
        parts.append(f"失敗項目：{id_str}")
    if parts:
        return ["以下僅供參考，未經基準比對：" + "；".join(parts)]
    if summary.get("text"):
        return ["以下僅供參考，未經基準比對：" + str(summary["text"])]
    return []
