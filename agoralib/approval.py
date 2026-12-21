"""GitHub 唯讀核准核對與單機單次消耗帳本（A5 首批實作）。

設計重點與邊界：
1. 第一批僅實作本機請求登錄、操作者去敏感摘要、唯讀 GitHub 核對、單次消耗狀態持久化與狀態查詢；
   絕不執行 merge、accept、push 或任何 Git／GitHub 寫入操作，也不佔用 check/test 驗證槽位。
2. 獨立使用者層設定與帳本（預設 ~/.agora/approval-app.json、~/.agora/approval.json、
   ~/.agora/approval-ledger.json），強制驗證位於工作區與控制根目錄之外，防 symlink 繞過。
3. 透過 ghapp 簽發單一 repo（固定數字 repo_id）且嚴格唯讀（issues: read、metadata: read）的
   installation token；拒絕 HTTP 3xx 重導向、非 api.github.com 網域、非 private repo 或 repo_id 變動。
4. 分頁掃描指定 issue 的全部留言，再以單則留言 API 讀回驗證；拒絕錯誤 issue／作者、代轉／引文、
   編輯（updated_at != created_at）、刪除、超時或出現不同 payload 的回覆。
5. 驗證前後均以可測時間來源檢查 UTC 有效期與明確時差邊界（CLOCK_SKEW_SECONDS）；
   任何查核失敗或無法確認結果均保留工作單與狀態證據，絕不消耗核准。
6. GitHub 帳號 ID 無法單獨證明本人操作，核准者憑證須與執行主機 AI 環境隔離；
   本機制與外送同意紀錄（consent）、平台審核各自獨立生效。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import urllib.parse
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from agoralib import bridge, config, executables, ghapp, parties, quota
from agoralib.atomicfile import atomic_write_text

SCHEMA_VERSION = 1
ALLOWED_ACTIONS: FrozenSet[str] = frozenset({"merge", "accept", "push"})
CLOCK_SKEW_SECONDS = 60
MAX_CLOCK_SKEW_SECONDS = 300

SETTINGS_ENV = "AGORA_APPROVAL_CONFIG"
DEFAULT_SETTINGS_FILENAME = "approval.json"
LEDGER_ENV = "AGORA_APPROVAL_LEDGER"
DEFAULT_LEDGER_FILENAME = "approval-ledger.json"

APPROVAL_SUMMARY_HEADER = "AGORA-APPROVAL-REQUEST v1"
APPROVAL_REPLY_HEADER = "AGORA-APPROVAL v1"

RETRYABLE_STATUSES: FrozenSet[str] = frozenset({"pending", "uncertain"})
TERMINAL_STATUSES: FrozenSet[str] = frozenset({"consumed", "expired", "rejected"})
ALL_STATUSES: FrozenSet[str] = RETRYABLE_STATUSES | TERMINAL_STATUSES

_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_DISPATCH_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_FORWARDING_MARKER_RE = re.compile(
    r"(?:^\s*>|\bforwarded\b|\bon behalf of\b|\breposted\b|代轉|轉貼|轉寄|代為回覆)",
    re.IGNORECASE | re.MULTILINE,
)
_PROTOCOL_HINT_RE = re.compile(
    r"(?:AGORA-APPROVAL|^\s*(?:request_id|fingerprint|repo_id|source_commit|source_tree|target_sha)\s*:|\b(?:APPROVE|REJECT|DENY)\b)",
    re.IGNORECASE | re.MULTILINE,
)
_REPLY_FIELDS = (
    "request_id",
    "fingerprint",
    "repo_id",
    "issue",
    "action",
    "dispatch_id",
    "source_commit",
    "source_tree",
    "target_ref",
    "target_sha",
    "expires_at",
)


class ApprovalError(RuntimeError):
    """核准登錄、設定或唯讀核對失敗（所有訊息皆經去敏處理）。"""

    def __init__(self, message: str, *, code: str = "approval_error", status: Optional[str] = None):
        self.code = code
        self.status = status
        super().__init__(ghapp._sanitize_message(message))


@dataclass(frozen=True)
class ApprovalSettings:
    """使用者層核准目標設定（~/.agora/approval.json，位於工作區外）。"""

    repo: str
    owner: str
    repo_name: str
    repo_id: int
    issue: int
    approver_id: int
    approver_login: Optional[str]
    allowed_actions: FrozenSet[str]


ClockInput = Union[datetime, int, float, Callable[[], Union[datetime, int, float]]]


def _read_clock(now: Optional[ClockInput] = None) -> datetime:
    raw = now() if callable(now) else now
    if raw is None:
        return datetime.now(timezone.utc)
    if isinstance(raw, datetime):
        if raw.utcoffset() is None:
            raise ApprovalError("時間來源必須包含時區資訊（UTC）", code="invalid_time")
        return raw.astimezone(timezone.utc)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ApprovalError("時間來源必須是含時區的 datetime 或數值時間戳", code="invalid_time")
    return datetime.fromtimestamp(float(raw), tz=timezone.utc)


def _parse_utc_timestamp(value: Any, field: str) -> datetime:
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ApprovalError(f"{field} 必須明確包含時區（UTC）", code="invalid_time")
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise ApprovalError(f"{field} 必須明確提供且為含時區的 UTC ISO 8601 時間字串", code="invalid_time")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ApprovalError(f"{field} 時間格式無效（須為 UTC ISO 8601）：{value!r}", code="invalid_time") from exc
    if dt.utcoffset() is None:
        raise ApprovalError(f"{field} 必須明確包含時區（例如 Z 或 +00:00）", code="invalid_time")
    return dt.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _control_root(workspace: Union[str, Path]) -> Path:
    raw = os.fspath(workspace)
    if not isinstance(raw, str) or not raw.strip() or _CONTROL_RE.search(raw):
        raise ApprovalError("workspace 路徑無效", code="invalid_request")
    path = Path(raw).expanduser().absolute()
    return config.resolve_control_root(path).resolve()


def _workspace_key(workspace: Union[str, Path]) -> str:
    return os.path.normcase(str(_control_root(workspace)))


def _validate_external_user_path(
    raw_path: Path,
    *,
    label: str,
    workspace: Optional[Union[str, Path]] = None,
) -> Path:
    expanded = raw_path.expanduser()
    if not expanded.is_absolute():
        raise ApprovalError(f"{label} 必須是絕對路徑：{expanded}", code="config_error")
    if expanded.is_symlink():
        raise ApprovalError(f"{label} 不可為符號連結：{expanded}", code="config_error")
    lock_path = expanded.with_suffix(".lock")
    if lock_path.is_symlink():
        raise ApprovalError(f"{label} 的鎖檔不可為符號連結：{lock_path}", code="config_error")
    if expanded == lock_path:
        raise ApprovalError(f"{label} 與鎖檔必須使用不同路徑", code="config_error")

    resolved = expanded.resolve()
    resolved_lock = lock_path.resolve()
    if workspace is not None:
        ws_abs = Path(os.fspath(workspace)).expanduser().resolve()
        ctrl_root = _control_root(workspace)
        for boundary in (ws_abs, ctrl_root):
            if (
                executables.is_within(expanded, boundary)
                or executables.is_within(resolved, boundary)
                or executables.is_within(lock_path, boundary)
                or executables.is_within(resolved_lock, boundary)
            ):
                raise ApprovalError(
                    f"{label} 及其鎖檔必須位於工作區外（請放在 ~/.agora/）",
                    code="config_error",
                )
    return resolved


def settings_file_path(
    path: Optional[Union[str, Path]] = None,
    *,
    workspace: Optional[Union[str, Path]] = None,
) -> Path:
    """回傳使用者層核准設定檔路徑（明確參數 > AGORA_APPROVAL_CONFIG > ~/.agora/approval.json）。"""
    if path is not None:
        raw = Path(os.fspath(path))
    elif os.environ.get(SETTINGS_ENV):
        raw = Path(os.environ[SETTINGS_ENV])
    else:
        raw = Path.home() / ".agora" / DEFAULT_SETTINGS_FILENAME
    return _validate_external_user_path(raw, label="核准設定檔", workspace=workspace)


def ledger_file_path(
    path: Optional[Union[str, Path]] = None,
    *,
    workspace: Optional[Union[str, Path]] = None,
) -> Path:
    """回傳使用者層單次核准帳本路徑（明確參數 > AGORA_APPROVAL_LEDGER > ~/.agora/approval-ledger.json）。"""
    if path is not None:
        raw = Path(os.fspath(path))
    elif os.environ.get(LEDGER_ENV):
        raw = Path(os.environ[LEDGER_ENV])
    else:
        raw = Path.home() / ".agora" / DEFAULT_LEDGER_FILENAME
    return _validate_external_user_path(raw, label="核准帳本", workspace=workspace)


def _validate_positive_int(value: Any, field: str) -> int:
    if type(value) is not int or value <= 0:
        raise ApprovalError(f"{field} 必須是正整數", code="config_error")
    return value


def _validate_nonempty_line(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or _CONTROL_RE.search(value):
        raise ApprovalError(f"{field} 必須是非空單行字串且不含控制字元", code="invalid_request")
    return value.strip()


def _validate_sha(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value.strip()):
        raise ApprovalError(f"{field} 必須是完整 40 或 64 碼小寫十六進位 SHA", code="invalid_request")
    return value.strip()


def _validate_target_ref(value: Any) -> str:
    ref = _validate_nonempty_line(value, "target_ref")
    if not ref.startswith("refs/") or len(ref) <= len("refs/") or any(ch.isspace() for ch in ref) or ".." in ref:
        raise ApprovalError(f"target_ref 格式無效（須以 refs/ 開頭且不含空白或 '..'）：{value!r}", code="invalid_request")
    return ref


def _validate_action(value: Any) -> str:
    if not isinstance(value, str):
        raise ApprovalError("action 必須是字串", code="invalid_request")
    cleaned = value.strip().lower()
    if cleaned not in ALLOWED_ACTIONS:
        allowed = ", ".join(sorted(ALLOWED_ACTIONS))
        raise ApprovalError(f"不支援的核准操作：{value!r}（僅允許：{allowed}）", code="invalid_request")
    return cleaned


def _validate_clock_skew(seconds: int) -> int:
    if type(seconds) is not int or not (0 <= seconds <= MAX_CLOCK_SKEW_SECONDS):
        raise ApprovalError(
            f"max_clock_skew_seconds 必須是 0 到 {MAX_CLOCK_SKEW_SECONDS} 的整數",
            code="invalid_request",
        )
    return seconds


def load_approval_settings(
    workspace: Union[str, Path],
    *,
    settings_path: Optional[Union[str, Path]] = None,
) -> ApprovalSettings:
    """從工作區外的使用者層設定載入核准目標與核准人設定。"""
    ws_key = _workspace_key(workspace)
    cfg_path = settings_file_path(settings_path, workspace=workspace)
    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ApprovalError(
            f"找不到使用者層核准設定檔：{cfg_path}（請建立設定檔或設定 {SETTINGS_ENV}）",
            code="config_error",
        ) from exc
    except OSError as exc:
        raise ApprovalError(f"無法讀取核准設定檔 {cfg_path}：{exc}", code="config_error") from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ApprovalError(f"核准設定檔 JSON 格式錯誤（{cfg_path}）：{exc}", code="config_error") from exc

    if not isinstance(data, dict):
        raise ApprovalError(f"核准設定檔必須是 JSON 物件：{cfg_path}", code="config_error")

    entry: Optional[Mapping[str, Any]] = None
    workspaces_map = data.get("workspaces")
    if isinstance(workspaces_map, dict):
        for raw_key, candidate in workspaces_map.items():
            if not isinstance(raw_key, str):
                continue
            try:
                norm_key = os.path.normcase(str(Path(raw_key).expanduser().resolve()))
            except (OSError, RuntimeError, ValueError):
                continue
            if norm_key == ws_key:
                entry = candidate if isinstance(candidate, dict) else None
                break
    elif any(isinstance(k, str) and ("/" in k or "\\" in k) for k in data):
        for raw_key, candidate in data.items():
            if not isinstance(raw_key, str):
                continue
            try:
                norm_key = os.path.normcase(str(Path(raw_key).expanduser().resolve()))
            except (OSError, RuntimeError, ValueError):
                continue
            if norm_key == ws_key:
                entry = candidate if isinstance(candidate, dict) else None
                break
    elif "repo_id" in data or "approver_id" in data:
        entry = data

    if not isinstance(entry, dict):
        raise ApprovalError(
            f"核准設定檔（{cfg_path}）缺少此工作區（{ws_key}）的有效設定",
            code="config_error",
        )

    for required in ("repo", "repo_id", "issue", "approver_id"):
        if required not in entry:
            raise ApprovalError(f"核准設定缺少必要欄位：{required}", code="config_error")

    try:
        owner, repo_name = bridge.parse_repo(entry["repo"])
    except bridge.BridgeError as exc:
        raise ApprovalError(f"核准設定的 repo 無效：{exc}", code="config_error") from exc
    repo_id = _validate_positive_int(entry["repo_id"], "repo_id")
    try:
        issue = bridge.validate_issue_number(entry["issue"])
    except bridge.BridgeError as exc:
        raise ApprovalError(f"核准設定的 issue 無效：{exc}", code="config_error") from exc
    approver_id = _validate_positive_int(entry["approver_id"], "approver_id")

    raw_login = entry.get("approver_login")
    approver_login: Optional[str] = None
    if raw_login is not None:
        approver_login = _validate_nonempty_line(raw_login, "approver_login")

    raw_actions = entry.get("allowed_actions")
    if raw_actions is None:
        allowed_actions = ALLOWED_ACTIONS
    else:
        if not isinstance(raw_actions, list) or not raw_actions:
            raise ApprovalError("allowed_actions 必須是非空清單", code="config_error")
        allowed_actions = frozenset(_validate_action(a) for a in raw_actions)

    return ApprovalSettings(
        repo=f"{owner}/{repo_name}",
        owner=owner,
        repo_name=repo_name,
        repo_id=repo_id,
        issue=issue,
        approver_id=approver_id,
        approver_login=approver_login,
        allowed_actions=allowed_actions,
    )


def _normalize_rules_and_digest(
    rules_digest: Optional[str],
    rules: Optional[Mapping[str, Any]] = None,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    normalized_rules: Optional[Dict[str, Any]] = None
    computed_digest: Optional[str] = None
    if rules is not None:
        if not isinstance(rules, Mapping) or not rules:
            raise ApprovalError("rules 必須是非空對應表（dict）", code="invalid_request")
        normalized_rules = copy.deepcopy(dict(rules))
        serialized_rules = json.dumps(normalized_rules, sort_keys=True, ensure_ascii=False)
        if parties.redact(serialized_rules) != serialized_rules:
            raise ApprovalError("rules 疑似包含敏感憑證，已拒絕登錄", code="unsafe_output")
        encoded = json.dumps(normalized_rules, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        computed_digest = hashlib.sha256(encoded).hexdigest()

    if rules_digest is not None:
        digest = _validate_nonempty_line(rules_digest, "rules_digest")
        if computed_digest is not None and digest != computed_digest:
            raise ApprovalError("rules_digest 與 rules 內容計算出的雜湊不符", code="invalid_request")
        return digest, normalized_rules

    if computed_digest is not None:
        return computed_digest, normalized_rules

    raise ApprovalError("必須提供 rules_digest（或 rules）", code="invalid_request")


def _normalize_evidence(verification_evidence: Union[Mapping[str, Any], str]) -> Union[Dict[str, Any], str]:
    if isinstance(verification_evidence, str):
        cleaned = verification_evidence.strip()
        if not cleaned:
            raise ApprovalError("verification_evidence 不可為空", code="invalid_request")
        if parties.redact(cleaned) != cleaned:
            raise ApprovalError("verification_evidence 疑似包含敏感憑證，已拒絕登錄", code="unsafe_output")
        return cleaned
    if isinstance(verification_evidence, Mapping) and verification_evidence:
        copied = copy.deepcopy(dict(verification_evidence))
        serialized = json.dumps(copied, sort_keys=True, ensure_ascii=False)
        if parties.redact(serialized) != serialized:
            raise ApprovalError("verification_evidence 疑似包含敏感憑證，已拒絕登錄", code="unsafe_output")
        return copied
    raise ApprovalError("verification_evidence 必須是非空物件或非空字串", code="invalid_request")


def compute_fingerprint(binding: Mapping[str, Any]) -> str:
    """依固定版本與完整核准綁定欄位計算正規化 SHA-256 指紋。"""
    payload = {
        "version": binding["version"],
        "request_id": binding["request_id"],
        "repo": binding["repo"],
        "repo_id": binding["repo_id"],
        "issue": binding["issue"],
        "approver_id": binding["approver_id"],
        "workspace": binding["workspace"],
        "thread_id": binding.get("thread_id"),
        "dispatch_id": binding.get("dispatch_id"),
        "action": binding["action"],
        "source_commit": binding["source_commit"],
        "source_tree": binding["source_tree"],
        "target_ref": binding["target_ref"],
        "target_sha": binding["target_sha"],
        "rules_digest": binding["rules_digest"],
        "verification_evidence": binding["verification_evidence"],
        "expires_at": binding["expires_at"],
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _empty_ledger() -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "requests": {},
        "consumed_comment_ids": {},
    }


def _read_ledger(path: Path) -> Dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_ledger()
    except OSError as exc:
        raise ApprovalError(f"無法讀取核准帳本 {path}：{exc}", code="ledger_error") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ApprovalError(f"核准帳本 JSON 格式錯誤（{path}）：{exc}", code="ledger_error") from exc
    if not isinstance(data, dict) or not isinstance(data.get("requests"), dict):
        raise ApprovalError(f"核准帳本結構無效（{path}）", code="ledger_error")
    data.setdefault("schema_version", SCHEMA_VERSION)
    if not isinstance(data.get("consumed_comment_ids"), dict):
        data["consumed_comment_ids"] = {}
    return data


def _write_ledger(path: Path, data: Mapping[str, Any]) -> None:
    content = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, content, fsync=True, mode=0o600)


def _verify_record_integrity(record: Mapping[str, Any]) -> bool:
    if not isinstance(record, Mapping):
        return False
    if record.get("version") != SCHEMA_VERSION:
        return False
    try:
        expected = compute_fingerprint(record)
    except (KeyError, TypeError, ValueError):
        return False
    return record.get("fingerprint") == expected


def register_request(
    *,
    workspace: Union[str, Path],
    action: str,
    source_commit: str,
    source_tree: str,
    target_ref: str,
    target_sha: str,
    expires_at: Union[str, datetime],
    rules_digest: Optional[str] = None,
    rules: Optional[Mapping[str, Any]] = None,
    verification_evidence: Union[Mapping[str, Any], str],
    dispatch_id: Optional[str] = None,
    thread_id: Optional[str] = None,
    repo: Optional[str] = None,
    repo_id: Optional[int] = None,
    issue: Optional[int] = None,
    approver_id: Optional[int] = None,
    request_id: Optional[str] = None,
    now: Optional[ClockInput] = None,
    settings_path: Optional[Union[str, Path]] = None,
    ledger_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """在本機帳本登錄一筆唯讀核准請求（不執行任何 Git 操作、不連線 GitHub）。"""
    settings = load_approval_settings(workspace, settings_path=settings_path)
    ws_key = _workspace_key(workspace)

    norm_action = _validate_action(action)
    if norm_action not in settings.allowed_actions:
        raise ApprovalError(f"設定不允許操作 {norm_action!r}", code="invalid_request")

    if repo is not None:
        owner_arg, name_arg = bridge.parse_repo(repo)
        if f"{owner_arg}/{name_arg}".casefold() != settings.repo.casefold():
            raise ApprovalError(
                f"指定的 repo（{owner_arg}/{name_arg}）與使用者設定（{settings.repo}）不符",
                code="invalid_request",
            )
    if repo_id is not None and _validate_positive_int(repo_id, "repo_id") != settings.repo_id:
        raise ApprovalError(
            f"指定的 repo_id（{repo_id}）與使用者設定（{settings.repo_id}）不符",
            code="invalid_request",
        )
    if issue is not None and bridge.validate_issue_number(issue) != settings.issue:
        raise ApprovalError(
            f"指定的 issue（#{issue}）與使用者設定（#{settings.issue}）不符",
            code="invalid_request",
        )
    if approver_id is not None and _validate_positive_int(approver_id, "approver_id") != settings.approver_id:
        raise ApprovalError(
            f"指定的 approver_id（{approver_id}）與使用者設定（{settings.approver_id}）不符",
            code="invalid_request",
        )

    src_commit = _validate_sha(source_commit, "source_commit")
    src_tree = _validate_sha(source_tree, "source_tree")
    tgt_ref = _validate_target_ref(target_ref)
    tgt_sha = _validate_sha(target_sha, "target_sha")

    digest, normalized_rules = _normalize_rules_and_digest(rules_digest, rules)
    evidence = _normalize_evidence(verification_evidence)

    clean_dispatch: Optional[str] = None
    if dispatch_id is not None:
        clean_dispatch = _validate_nonempty_line(dispatch_id, "dispatch_id")
        if not _DISPATCH_ID_RE.fullmatch(clean_dispatch):
            raise ApprovalError("dispatch_id 格式無效", code="invalid_request")

    clean_thread: Optional[str] = None
    if thread_id is not None:
        clean_thread = _validate_nonempty_line(thread_id, "thread_id")

    if request_id is None:
        clean_req_id = f"apr_{uuid.uuid4().hex[:16]}"
    else:
        clean_req_id = _validate_nonempty_line(request_id, "request_id")
        if not _REQUEST_ID_RE.fullmatch(clean_req_id):
            raise ApprovalError("request_id 格式無效（須為 8~64 碼英數字、底線或連字號）", code="invalid_request")

    created_dt = _read_clock(now)
    expires_dt = _parse_utc_timestamp(expires_at, "expires_at")
    if expires_dt <= created_dt:
        raise ApprovalError("expires_at 必須晚於目前 UTC 時間", code="expired")

    record: Dict[str, Any] = {
        "version": SCHEMA_VERSION,
        "request_id": clean_req_id,
        "repo": settings.repo,
        "repo_id": settings.repo_id,
        "issue": settings.issue,
        "approver_id": settings.approver_id,
        "workspace": ws_key,
        "thread_id": clean_thread,
        "dispatch_id": clean_dispatch,
        "action": norm_action,
        "source_commit": src_commit,
        "source_tree": src_tree,
        "target_ref": tgt_ref,
        "target_sha": tgt_sha,
        "rules_digest": digest,
        "verification_evidence": evidence,
        "created_at": _iso_utc(created_dt),
        "expires_at": _iso_utc(expires_dt),
    }
    if normalized_rules is not None:
        record["rules"] = normalized_rules
    record["fingerprint"] = compute_fingerprint(record)
    record.update({
        "status": "pending",
        "consumed_at": None,
        "consumed_comment_id": None,
        "consumed_comment_url": None,
        "consumed_comment_created_at": None,
        "consumed_by_user_id": None,
        "last_outcome": None,
        "last_error": None,
        "last_checked_at": None,
        "attempts": [],
    })

    lpath = ledger_file_path(ledger_path, workspace=workspace)
    with config._config_lock(lpath):
        ledger = _read_ledger(lpath)
        if clean_req_id in ledger["requests"]:
            raise ApprovalError(f"request_id {clean_req_id!r} 已存在於核准帳本，不可覆寫", code="conflict")
        ledger["requests"][clean_req_id] = record
        _write_ledger(lpath, ledger)

    return copy.deepcopy(record)


def _compact_evidence_text(evidence: Any) -> str:
    if isinstance(evidence, str):
        return " ".join(evidence.split())[:240]
    if isinstance(evidence, Mapping):
        parts = []
        for key in sorted(evidence):
            val = evidence[key]
            text = json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else str(val)
            parts.append(f"{key}={text}")
        return "; ".join(parts)[:240]
    return str(evidence)[:240]


def format_operator_summary(
    record: Mapping[str, Any],
    *,
    workspace: Optional[Union[str, Path]] = None,
) -> str:
    """產生供操作者手動貼至指定私有 issue 的去敏感摘要（絕不主動寫入 GitHub）。"""
    if not _verify_record_integrity(record):
        raise ApprovalError("核准請求指紋或結構無效，拒絕產生摘要", code="integrity_error")

    ws_name = Path(str(record["workspace"])).name or str(record["workspace"])
    dispatch_label = record.get("dispatch_id") or "none"
    thread_label = record.get("thread_id") or "none"
    evidence_text = _compact_evidence_text(record["verification_evidence"])

    lines = [
        APPROVAL_SUMMARY_HEADER,
        f"目標私有 issue：{record['repo']}#{record['issue']} (repo_id={record['repo_id']})",
        f"核准人數字 ID：{record['approver_id']}",
        f"工作區／分派：{ws_name} / thread={thread_label} / dispatch={dispatch_label}",
        f"操作：{record['action']}",
        f"來源 commit / tree：{record['source_commit']} / {record['source_tree']}",
        f"目標 ref / 目前 SHA：{record['target_ref']} @ {record['target_sha']}",
        f"規則摘要：{record['rules_digest']}",
        f"驗證證據：{evidence_text}",
        f"UTC 有效期：{record['expires_at']}",
        f"正規化指紋：{record['fingerprint']}",
        "",
        "請核准人確認後，於此私有 issue 直接回覆以下完整內容（不可編輯、不可加引言 `>`、不可代轉）：",
        "",
        APPROVAL_REPLY_HEADER,
        f"request_id: {record['request_id']}",
        f"fingerprint: {record['fingerprint']}",
        f"repo_id: {record['repo_id']}",
        f"issue: {record['issue']}",
        f"action: {record['action']}",
        f"dispatch_id: {dispatch_label}",
        f"source_commit: {record['source_commit']}",
        f"source_tree: {record['source_tree']}",
        f"target_ref: {record['target_ref']}",
        f"target_sha: {record['target_sha']}",
        f"expires_at: {record['expires_at']}",
    ]
    summary = "\n".join(lines) + "\n"

    ws_path = Path(workspace) if workspace is not None else None
    try:
        bridge.check_outbound_safety(summary, workspace=ws_path)
    except bridge.BridgeError as exc:
        raise ApprovalError(f"核准摘要未通過外送安全檢查：{exc}", code="unsafe_output") from exc
    return summary


def _normalize_lines(body: str) -> List[str]:
    text = body.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    return text.splitlines()


def _is_request_summary(body: str) -> bool:
    for line in _normalize_lines(body):
        stripped = line.strip()
        if stripped:
            return stripped == APPROVAL_SUMMARY_HEADER
    return False


def _is_protocol_candidate(body: str, request_id: str) -> bool:
    if not isinstance(body, str) or not body.strip():
        return False
    if bridge.parse_outbound_delivery_id(body) is not None:
        return False
    if _is_request_summary(body):
        return False
    if APPROVAL_REPLY_HEADER in body:
        return True
    if request_id in body and _PROTOCOL_HINT_RE.search(body):
        return True
    return False


def _parse_approval_payload(body: str, record: Mapping[str, Any]) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """嚴格解析核准回覆內容；回傳 (parsed_fields, error_reason)。"""
    lines = _normalize_lines(body)
    nonempty = [ln.strip() for ln in lines if ln.strip()]
    if not nonempty:
        return None, "核准回覆內容為空"
    if _FORWARDING_MARKER_RE.search(body):
        return None, "偵測到引言或代轉標記，拒絕非本人直接回覆"
    if nonempty[0] != APPROVAL_REPLY_HEADER:
        return None, f"核准回覆第一行必須為 {APPROVAL_REPLY_HEADER!r}"

    parsed: Dict[str, str] = {}
    for line in nonempty[1:]:
        if ":" not in line:
            return None, f"核准回覆包含非預期的格式行：{line[:60]!r}"
        key, raw_val = line.split(":", 1)
        key_clean = key.strip()
        val_clean = raw_val.strip()
        if key_clean not in _REPLY_FIELDS:
            return None, f"核准回覆包含未知欄位：{key_clean!r}"
        if key_clean in parsed:
            return None, f"核准回覆包含重複欄位：{key_clean!r}"
        parsed[key_clean] = val_clean

    missing = [field for field in _REPLY_FIELDS if field not in parsed]
    if missing:
        return None, f"核准回覆缺少必要欄位：{', '.join(missing)}"

    expected_dispatch = record.get("dispatch_id") or "none"
    expected_values = {
        "request_id": str(record["request_id"]),
        "fingerprint": str(record["fingerprint"]),
        "repo_id": str(record["repo_id"]),
        "issue": str(record["issue"]),
        "action": str(record["action"]),
        "dispatch_id": str(expected_dispatch),
        "source_commit": str(record["source_commit"]),
        "source_tree": str(record["source_tree"]),
        "target_ref": str(record["target_ref"]),
        "target_sha": str(record["target_sha"]),
        "expires_at": str(record["expires_at"]),
    }

    mismatches = []
    for field, expected_val in expected_values.items():
        actual_val = parsed[field]
        if field == "expires_at":
            try:
                if _parse_utc_timestamp(actual_val, "expires_at") != _parse_utc_timestamp(expected_val, "expires_at"):
                    mismatches.append(field)
            except ApprovalError:
                mismatches.append(field)
        elif actual_val != expected_val:
            mismatches.append(field)

    if mismatches:
        return None, f"核准回覆的 payload 欄位與登錄請求不符：{', '.join(mismatches)}"
    return parsed, None


def _expected_issue_api_urls(owner: str, repo: str, issue: int) -> str:
    owner_q = urllib.parse.quote(owner, safe="")
    repo_q = urllib.parse.quote(repo, safe="")
    return f"{ghapp.API_BASE}/repos/{owner_q}/{repo_q}/issues/{issue}".casefold()


def _check_comment_issue_binding(comment: Mapping[str, Any], owner: str, repo: str, issue: int) -> Optional[str]:
    expected_api = _expected_issue_api_urls(owner, repo, issue)
    issue_url = comment.get("issue_url")
    if issue_url is not None:
        try:
            validated = ghapp.validate_api_url(str(issue_url))
        except ghapp.GhAppError:
            return "留言的 issue_url 不屬於 api.github.com"
        if validated.casefold() != expected_api:
            return f"留言屬於錯誤 issue（issue_url={validated}）"
    html_url = comment.get("html_url")
    if html_url is not None:
        if not isinstance(html_url, str):
            return "留言 html_url 格式無效"
        parsed = urllib.parse.urlsplit(html_url)
        expected_prefix = f"/{owner}/{repo}/issues/{issue}".casefold()
        if parsed.scheme != "https" or parsed.netloc.lower() != "github.com" or not parsed.path.casefold().startswith(expected_prefix):
            return f"留言 html_url 與目標 {owner}/{repo}#{issue} 不符"
    return None


def _check_comment_timestamps(
    comment: Mapping[str, Any],
    *,
    request_created_dt: datetime,
    expires_dt: datetime,
    reference_now: datetime,
    max_skew_seconds: int,
) -> Tuple[Optional[datetime], Optional[str], str]:
    """檢查留言建立／更新時間，回傳 (created_dt, error_msg, error_code)。"""
    raw_created = comment.get("created_at")
    raw_updated = comment.get("updated_at")
    try:
        created_dt = _parse_utc_timestamp(raw_created, "comment.created_at")
    except ApprovalError as exc:
        return None, f"留言缺少有效的 created_at：{exc}", "uncertain"
    if raw_updated is None:
        return None, "留言缺少 updated_at，無法排除編輯風險", "uncertain"
    try:
        updated_dt = _parse_utc_timestamp(raw_updated, "comment.updated_at")
    except ApprovalError as exc:
        return None, f"留言缺少有效的 updated_at：{exc}", "uncertain"

    if updated_dt != created_dt:
        return None, "核准留言曾被編輯（updated_at != created_at），已拒絕", "rejected"
    if created_dt >= expires_dt:
        return None, "核准留言建立時間已超過有效期", "expired"
    if created_dt < request_created_dt - timedelta(seconds=max_skew_seconds):
        return None, "核准留言建立時間早於請求登錄時間且超出時差邊界", "rejected"
    if created_dt > reference_now + timedelta(seconds=max_skew_seconds):
        return None, "核准留言建立時間晚於目前時間且超出時差邊界", "rejected"
    return created_dt, None, ""


def _record_verification_outcome(
    lpath: Path,
    request_id: str,
    *,
    outcome: str,
    error_message: str,
    checked_at: datetime,
    new_status: Optional[str] = None,
    details: Optional[Mapping[str, Any]] = None,
) -> None:
    try:
        with config._config_lock(lpath):
            ledger = _read_ledger(lpath)
            rec = ledger["requests"].get(request_id)
            if not isinstance(rec, dict):
                return
            if rec.get("status") == "consumed":
                return
            if new_status is not None and rec.get("status") not in TERMINAL_STATUSES:
                rec["status"] = new_status
            rec["last_outcome"] = outcome
            rec["last_error"] = ghapp._sanitize_message(error_message)
            rec["last_checked_at"] = _iso_utc(checked_at)
            attempt = {
                "at": _iso_utc(checked_at),
                "outcome": outcome,
                "error": rec["last_error"],
            }
            if details:
                attempt["details"] = copy.deepcopy(dict(details))
            rec.setdefault("attempts", []).append(attempt)
            _write_ledger(lpath, ledger)
    except (ApprovalError, OSError, ValueError):
        pass


def _classify_ghapp_or_bridge_error(exc: Exception) -> Tuple[str, str]:
    status_code = getattr(exc, "status_code", None)
    transient = bool(getattr(exc, "transient", False))
    msg = str(exc)
    if status_code in (301, 302, 303, 307, 308):
        return "rejected", "rejected"
    if transient or status_code is None or (isinstance(status_code, int) and status_code >= 500):
        return "uncertain", "uncertain"
    if status_code in (401, 403, 404, 410):
        return "rejected", "rejected"
    return "uncertain", "uncertain"


def verify_approval(
    *,
    workspace: Union[str, Path],
    request_id: str,
    comment_id: Optional[int] = None,
    now: Optional[ClockInput] = None,
    max_clock_skew_seconds: int = CLOCK_SKEW_SECONDS,
    settings_path: Optional[Union[str, Path]] = None,
    app_config_path: Optional[Union[str, Path]] = None,
    ledger_path: Optional[Union[str, Path]] = None,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = ghapp.DEFAULT_TIMEOUT,
    openssl_path: Optional[str] = None,
) -> Dict[str, Any]:
    """唯讀核對指定核准請求與 GitHub 私有 issue 留言，通過後原子寫入單次消耗狀態。

    第一批不連接或執行任何 Git merge/accept/push 操作，也不佔用驗證槽位。
    """
    skew = _validate_clock_skew(max_clock_skew_seconds)
    clean_req_id = _validate_nonempty_line(request_id, "request_id")
    if comment_id is not None and _validate_positive_int(comment_id, "comment_id") <= 0:
        raise ApprovalError("comment_id 必須是正整數", code="invalid_request")

    settings = load_approval_settings(workspace, settings_path=settings_path)
    ctrl_root = _control_root(workspace)
    ws_key = _workspace_key(ctrl_root)
    lpath = ledger_file_path(ledger_path, workspace=ctrl_root)

    # 先從本機帳本讀取並確認狀態與指紋（絕不覆寫已消耗／終止紀錄）
    with config._config_lock(lpath):
        ledger = _read_ledger(lpath)
        rec = ledger["requests"].get(clean_req_id)
        if not isinstance(rec, dict):
            raise ApprovalError(f"找不到核准請求：{clean_req_id}", code="not_found")
        if not _verify_record_integrity(rec):
            raise ApprovalError(f"核准請求 {clean_req_id} 帳本指紋驗證失敗", code="integrity_error")
        if rec.get("workspace") != ws_key:
            raise ApprovalError("核准請求不屬於目前工作區", code="rejected")
        cur_status = rec.get("status")
        if cur_status == "consumed":
            raise ApprovalError(
                f"核准請求 {clean_req_id} 已於 {rec.get('consumed_at')} 消耗"
                f"（comment #{rec.get('consumed_comment_id')}），不可重複核准。",
                code="already_consumed",
                status="consumed",
            )
        if cur_status in TERMINAL_STATUSES:
            raise ApprovalError(
                f"核准請求 {clean_req_id} 已處於終止狀態（{cur_status}）：{rec.get('last_error') or ''}".rstrip(),
                code=cur_status,
                status=cur_status,
            )
        snapshot_rec = copy.deepcopy(rec)

    if (
        snapshot_rec["repo"].casefold() != settings.repo.casefold()
        or snapshot_rec["repo_id"] != settings.repo_id
        or snapshot_rec["issue"] != settings.issue
        or snapshot_rec["approver_id"] != settings.approver_id
        or snapshot_rec["action"] not in settings.allowed_actions
    ):
        msg = "核准請求綁定目標與目前使用者層核准設定不符，已拒絕"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="rejected", error_message=msg,
            checked_at=_read_clock(now), new_status="rejected",
        )
        raise ApprovalError(msg, code="rejected", status="rejected")

    request_created_dt = _parse_utc_timestamp(snapshot_rec["created_at"], "created_at")
    expires_dt = _parse_utc_timestamp(snapshot_rec["expires_at"], "expires_at")

    t_before = _read_clock(now)
    if t_before >= expires_dt:
        msg = f"核准請求 {clean_req_id} 已於 {snapshot_rec['expires_at']} 過期"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="expired", error_message=msg,
            checked_at=t_before, new_status="expired",
        )
        raise ApprovalError(msg, code="expired", status="expired")

    owner, repo_name = settings.owner, settings.repo_name
    issue_num = settings.issue

    # 1. 取得固定 repo_id 且嚴格唯讀的 installation token
    try:
        token = ghapp.approval_installation_token(
            owner,
            repo_name,
            settings.repo_id,
            workspace=ctrl_root,
            config_file=app_config_path,
            now=t_before,
            opener=opener,
            timeout=timeout,
            openssl_path=openssl_path,
        )
    except ghapp.GhAppError as exc:
        code, new_st = _classify_ghapp_or_bridge_error(exc)
        _record_verification_outcome(
            lpath, clean_req_id, outcome=code, error_message=str(exc),
            checked_at=t_before, new_status=new_st,
        )
        raise ApprovalError(str(exc), code=code, status=new_st) from exc

    # 2. 即時驗證 repository ID、strict private、full_name
    try:
        repo_info = ghapp.approval_repository(
            owner, repo_name, token, opener=opener, timeout=timeout
        )
    except ghapp.GhAppError as exc:
        code, new_st = _classify_ghapp_or_bridge_error(exc)
        _record_verification_outcome(
            lpath, clean_req_id, outcome=code, error_message=str(exc),
            checked_at=t_before, new_status=new_st,
        )
        raise ApprovalError(str(exc), code=code, status=new_st) from exc

    live_repo_id = repo_info.get("id")
    live_private = repo_info.get("private")
    live_visibility = repo_info.get("visibility", "private")
    live_full_name = repo_info.get("full_name")
    if type(live_repo_id) is not int or live_repo_id != settings.repo_id:
        msg = f"GitHub repository ID 變更或與固定設定不符（預期 {settings.repo_id}，實際 {live_repo_id!r}）"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="rejected", error_message=msg,
            checked_at=t_before, new_status="rejected",
        )
        raise ApprovalError(msg, code="rejected", status="rejected")
    if live_private is not True or live_visibility != "private":
        msg = f"核准 repository 必須嚴格為 private（目前 private={live_private!r}, visibility={live_visibility!r}）"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="rejected", error_message=msg,
            checked_at=t_before, new_status="rejected",
        )
        raise ApprovalError(msg, code="rejected", status="rejected")
    if not isinstance(live_full_name, str) or live_full_name.casefold() != settings.repo.casefold():
        msg = f"GitHub repository 名稱不符（預期 {settings.repo}，實際 {live_full_name!r}）"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="rejected", error_message=msg,
            checked_at=t_before, new_status="rejected",
        )
        raise ApprovalError(msg, code="rejected", status="rejected")

    # 3. 驗證指定 issue 存在且非 pull request
    try:
        issue_info = ghapp.approval_issue(
            owner, repo_name, issue_num, token, opener=opener, timeout=timeout
        )
    except ghapp.GhAppError as exc:
        code, new_st = _classify_ghapp_or_bridge_error(exc)
        _record_verification_outcome(
            lpath, clean_req_id, outcome=code, error_message=str(exc),
            checked_at=t_before, new_status=new_st,
        )
        raise ApprovalError(str(exc), code=code, status=new_st) from exc

    if type(issue_info.get("number")) is not int or issue_info["number"] != issue_num or "pull_request" in issue_info:
        msg = f"目標 #{issue_num} 不是有效的 GitHub issue"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="rejected", error_message=msg,
            checked_at=t_before, new_status="rejected",
        )
        raise ApprovalError(msg, code="rejected", status="rejected")
    if "url" in issue_info:
        try:
            validated_issue_url = ghapp.validate_api_url(str(issue_info["url"]))
        except ghapp.GhAppError:
            validated_issue_url = ""
        if validated_issue_url.casefold() != _expected_issue_api_urls(owner, repo_name, issue_num):
            msg = f"issue API 網址與目標 {settings.repo}#{issue_num} 不符"
            _record_verification_outcome(
                lpath, clean_req_id, outcome="rejected", error_message=msg,
                checked_at=t_before, new_status="rejected",
            )
            raise ApprovalError(msg, code="rejected", status="rejected")

    # 4. 處理分頁讀取指定 issue 全部留言，並掃描所有與本請求相關的回覆
    try:
        comments = bridge.fetch_issue_comments(
            owner,
            repo_name,
            issue_num,
            bearer_token=token,
            opener=opener if opener is not None else ghapp._no_redirect_opener(),
            timeout=timeout,
            reject_redirects=True,
        )
    except bridge.BridgeError as exc:
        code, new_st = _classify_ghapp_or_bridge_error(exc)
        _record_verification_outcome(
            lpath, clean_req_id, outcome=code, error_message=str(exc),
            checked_at=t_before, new_status=new_st,
        )
        raise ApprovalError(str(exc), code=code, status=new_st) from exc

    valid_matches: List[Tuple[Dict[str, Any], datetime]] = []
    violations: List[Tuple[str, str]] = []

    for item in comments:
        cid = item.get("id")
        body = item.get("body")
        if not isinstance(body, str) or not _is_protocol_candidate(body, clean_req_id):
            continue

        # 與此 request_id 無關的其他請求之 AGORA-APPROVAL 留言不應干擾本請求
        lines = _normalize_lines(body)
        nonempty = [ln.strip() for ln in lines if ln.strip()]
        req_line = next((ln for ln in nonempty if ln.startswith("request_id:")), None)
        if req_line is not None and req_line.split(":", 1)[1].strip() != clean_req_id:
            continue
        if clean_req_id not in body:
            continue

        if type(cid) is not int or cid <= 0:
            violations.append(("uncertain", "候選留言缺少有效的留言 ID"))
            continue

        issue_err = _check_comment_issue_binding(item, owner, repo_name, issue_num)
        if issue_err:
            violations.append(("rejected", issue_err))
            continue

        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        uid = user.get("id")
        if type(uid) is not int or uid != settings.approver_id or user.get("type") == "Bot":
            violations.append(("rejected", f"留言 #{cid} 作者（user_id={uid!r}）與設定核准人 {settings.approver_id} 不符"))
            continue

        parsed_payload, payload_err = _parse_approval_payload(body, snapshot_rec)
        if payload_err or parsed_payload is None:
            violations.append(("rejected", f"留言 #{cid}：{payload_err}"))
            continue

        created_dt, ts_err, ts_code = _check_comment_timestamps(
            item,
            request_created_dt=request_created_dt,
            expires_dt=expires_dt,
            reference_now=t_before,
            max_skew_seconds=skew,
        )
        if ts_err or created_dt is None:
            violations.append((ts_code or "rejected", f"留言 #{cid}：{ts_err}"))
            continue

        if comment_id is not None and cid != comment_id:
            violations.append(("rejected", f"存在其他核准留言 #{cid}（與指定 comment_id=#{comment_id} 不符）"))
            continue

        valid_matches.append((item, created_dt))

    if violations:
        priority = {"rejected": 0, "expired": 1, "uncertain": 2}
        chosen_code, chosen_msg = min(violations, key=lambda pair: priority.get(pair[0], 9))
        _record_verification_outcome(
            lpath, clean_req_id, outcome=chosen_code, error_message=chosen_msg,
            checked_at=t_before, new_status=chosen_code,
            details={"violations": [m for _, m in violations[:5]]},
        )
        raise ApprovalError(chosen_msg, code=chosen_code, status=chosen_code)

    if len(valid_matches) > 1:
        ids_text = ", ".join(f"#{c.get('id')}" for c, _ in valid_matches)
        msg = f"同一核准請求出現多則重複核准留言（{ids_text}），已拒絕"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="rejected", error_message=msg,
            checked_at=t_before, new_status="rejected",
        )
        raise ApprovalError(msg, code="rejected", status="rejected")

    if not valid_matches:
        msg = f"尚未在 {settings.repo}#{issue_num} 找到來自核准人 {settings.approver_id} 的有效核准回覆"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="not_found", error_message=msg,
            checked_at=t_before, new_status=None,
        )
        raise ApprovalError(msg, code="not_found", status="pending")

    matched_comment, matched_created_dt = valid_matches[0]
    matched_id = matched_comment["id"]

    # 5. 讀回單則留言（偵測列表與讀回之間是否被刪除、編輯或內容變動）
    try:
        readback = ghapp.approval_issue_comment(
            owner, repo_name, matched_id, token, opener=opener, timeout=timeout
        )
    except ghapp.GhAppError as exc:
        if exc.status_code in (404, 410):
            msg = f"核准留言 #{matched_id} 於讀回驗證時已遭刪除（HTTP {exc.status_code}）"
            _record_verification_outcome(
                lpath, clean_req_id, outcome="rejected", error_message=msg,
                checked_at=t_before, new_status="rejected",
            )
            raise ApprovalError(msg, code="rejected", status="rejected") from exc
        code, new_st = _classify_ghapp_or_bridge_error(exc)
        _record_verification_outcome(
            lpath, clean_req_id, outcome=code, error_message=str(exc),
            checked_at=t_before, new_status=new_st,
        )
        raise ApprovalError(str(exc), code=code, status=new_st) from exc

    if readback.get("id") != matched_id:
        msg = f"讀回單則留言 ID 不符（預期 #{matched_id}，實際 {readback.get('id')!r}）"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="rejected", error_message=msg,
            checked_at=t_before, new_status="rejected",
        )
        raise ApprovalError(msg, code="rejected", status="rejected")

    rb_issue_err = _check_comment_issue_binding(readback, owner, repo_name, issue_num)
    if rb_issue_err:
        _record_verification_outcome(
            lpath, clean_req_id, outcome="rejected", error_message=rb_issue_err,
            checked_at=t_before, new_status="rejected",
        )
        raise ApprovalError(rb_issue_err, code="rejected", status="rejected")

    rb_user = readback.get("user") if isinstance(readback.get("user"), dict) else {}
    rb_uid = rb_user.get("id")
    if type(rb_uid) is not int or rb_uid != settings.approver_id or rb_user.get("type") == "Bot":
        msg = f"讀回留言 #{matched_id} 的作者（user_id={rb_uid!r}）不符"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="rejected", error_message=msg,
            checked_at=t_before, new_status="rejected",
        )
        raise ApprovalError(msg, code="rejected", status="rejected")

    if readback.get("body") != matched_comment.get("body"):
        msg = f"讀回留言 #{matched_id} 內容與列表讀取結果不同（疑似出現不同 payload 或編輯）"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="rejected", error_message=msg,
            checked_at=t_before, new_status="rejected",
        )
        raise ApprovalError(msg, code="rejected", status="rejected")

    # 6. 驗證完成後再次檢查時間來源與時差邊界
    t_after = _read_clock(now)
    if t_after < t_before - timedelta(seconds=skew):
        msg = "驗證期間系統時間發生異常回退，結果無法確認，拒絕消耗核准"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="uncertain", error_message=msg,
            checked_at=t_before, new_status="uncertain",
        )
        raise ApprovalError(msg, code="uncertain", status="uncertain")

    if t_after >= expires_dt:
        msg = f"核准請求 {clean_req_id} 於驗證期間過期（expires_at={snapshot_rec['expires_at']}）"
        _record_verification_outcome(
            lpath, clean_req_id, outcome="expired", error_message=msg,
            checked_at=t_after, new_status="expired",
        )
        raise ApprovalError(msg, code="expired", status="expired")

    rb_created_dt, rb_ts_err, rb_ts_code = _check_comment_timestamps(
        readback,
        request_created_dt=request_created_dt,
        expires_dt=expires_dt,
        reference_now=t_after,
        max_skew_seconds=skew,
    )
    if rb_ts_err or rb_created_dt is None or rb_created_dt != matched_created_dt:
        err_msg = rb_ts_err or f"讀回留言 #{matched_id} 建立時間與列表不一致"
        code = rb_ts_code or "rejected"
        _record_verification_outcome(
            lpath, clean_req_id, outcome=code, error_message=err_msg,
            checked_at=t_after, new_status=code,
        )
        raise ApprovalError(err_msg, code=code, status=code)

    # 7. 原子寫入單次消耗狀態並記下 comment ID（處理競爭）
    consumed_at_iso = _iso_utc(t_after)
    comment_url = str(readback.get("html_url") or matched_comment.get("html_url") or "")
    verification_record = {
        "repo_id": live_repo_id,
        "private": True,
        "visibility": live_visibility,
        "issue": issue_num,
        "approver_id": settings.approver_id,
        "comment_id": matched_id,
        "t_before": _iso_utc(t_before),
        "t_after": consumed_at_iso,
        "clock_skew_seconds": skew,
        "readback_verified": True,
    }

    with config._config_lock(lpath):
        ledger = _read_ledger(lpath)
        fresh = ledger["requests"].get(clean_req_id)
        if not isinstance(fresh, dict) or not _verify_record_integrity(fresh):
            raise ApprovalError(f"寫入消耗狀態前核准請求 {clean_req_id} 已失效", code="integrity_error")
        if fresh.get("status") == "consumed":
            raise ApprovalError(
                f"核准請求 {clean_req_id} 已被另一個並發程序消耗（comment #{fresh.get('consumed_comment_id')}），不可重複核准。",
                code="already_consumed",
                status="consumed",
            )
        if fresh.get("status") in TERMINAL_STATUSES:
            st = str(fresh.get("status"))
            raise ApprovalError(f"核准請求 {clean_req_id} 已終止（{st}）", code=st, status=st)
        prev_req = ledger["consumed_comment_ids"].get(str(matched_id))
        if prev_req is not None:
            raise ApprovalError(
                f"留言 #{matched_id} 已被請求 {prev_req} 消耗，拒絕重放。",
                code="already_consumed",
                status="rejected",
            )

        fresh["status"] = "consumed"
        fresh["consumed_at"] = consumed_at_iso
        fresh["consumed_comment_id"] = matched_id
        fresh["consumed_comment_url"] = comment_url
        fresh["consumed_comment_created_at"] = _iso_utc(rb_created_dt)
        fresh["consumed_by_user_id"] = settings.approver_id
        fresh["last_outcome"] = "consumed"
        fresh["last_error"] = None
        fresh["last_checked_at"] = consumed_at_iso
        fresh["verification"] = verification_record
        fresh.setdefault("attempts", []).append({
            "at": consumed_at_iso,
            "outcome": "consumed",
            "comment_id": matched_id,
            "error": None,
        })
        ledger["consumed_comment_ids"][str(matched_id)] = clean_req_id
        _write_ledger(lpath, ledger)
        result = copy.deepcopy(fresh)

    return result


def get_status(
    *,
    workspace: Union[str, Path],
    request_id: str,
    now: Optional[ClockInput] = None,
    ledger_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """唯讀查詢單筆核准請求的帳本狀態與完整性檢查結果。"""
    clean_req_id = _validate_nonempty_line(request_id, "request_id")
    ctrl_root = _control_root(workspace)
    ws_key = _workspace_key(ctrl_root)
    lpath = ledger_file_path(ledger_path, workspace=ctrl_root)
    ledger = _read_ledger(lpath)
    rec = ledger["requests"].get(clean_req_id)
    if not isinstance(rec, dict):
        raise ApprovalError(f"找不到核准請求：{clean_req_id}", code="not_found")
    if rec.get("workspace") != ws_key:
        raise ApprovalError("核准請求不屬於目前工作區", code="rejected")

    current_dt = _read_clock(now)
    integrity_ok = _verify_record_integrity(rec)
    expires_dt = _parse_utc_timestamp(rec["expires_at"], "expires_at")
    is_expired = current_dt >= expires_dt
    status = str(rec.get("status") or "unknown")
    effective_status = "expired" if (status in RETRYABLE_STATUSES and is_expired) else status
    remaining = max(0, int((expires_dt - current_dt).total_seconds()))

    return {
        "request": copy.deepcopy(rec),
        "request_id": clean_req_id,
        "status": status,
        "effective_status": effective_status,
        "integrity_ok": integrity_ok,
        "is_expired": is_expired,
        "remaining_seconds": remaining,
        "ledger_path": str(lpath),
    }


def list_requests(
    *,
    workspace: Optional[Union[str, Path]] = None,
    now: Optional[ClockInput] = None,
    ledger_path: Optional[Union[str, Path]] = None,
) -> List[Dict[str, Any]]:
    """唯讀列出帳本中的核准請求（指定 workspace 時僅列該控制根目錄的紀錄）。"""
    ws_key = _workspace_key(workspace) if workspace is not None else None
    lpath = ledger_file_path(ledger_path, workspace=workspace)
    ledger = _read_ledger(lpath)
    current_dt = _read_clock(now)

    items: List[Dict[str, Any]] = []
    for req_id, rec in ledger["requests"].items():
        if not isinstance(rec, dict):
            continue
        if ws_key is not None and rec.get("workspace") != ws_key:
            continue
        integrity_ok = _verify_record_integrity(rec)
        status = str(rec.get("status") or "unknown")
        is_expired = False
        remaining = 0
        try:
            expires_dt = _parse_utc_timestamp(rec.get("expires_at"), "expires_at")
            is_expired = current_dt >= expires_dt
            remaining = max(0, int((expires_dt - current_dt).total_seconds()))
        except ApprovalError:
            pass
        effective_status = "expired" if (status in RETRYABLE_STATUSES and is_expired) else status
        items.append({
            "request_id": req_id,
            "action": rec.get("action"),
            "repo": rec.get("repo"),
            "repo_id": rec.get("repo_id"),
            "issue": rec.get("issue"),
            "dispatch_id": rec.get("dispatch_id"),
            "status": status,
            "effective_status": effective_status,
            "integrity_ok": integrity_ok,
            "is_expired": is_expired,
            "remaining_seconds": remaining,
            "created_at": rec.get("created_at"),
            "expires_at": rec.get("expires_at"),
            "consumed_comment_id": rec.get("consumed_comment_id"),
            "last_error": rec.get("last_error"),
            "request": copy.deepcopy(rec),
        })

    items.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return items


def read_only_git_binding(
    control_root: Path,
    *,
    source_ref: Optional[str] = None,
    target_ref: Optional[str] = None,
) -> Dict[str, str]:
    """唯讀查詢本機 Git commit/tree 與目標 ref/SHA（絕不執行任何寫入 Git 指令）。"""
    root = _control_root(control_root)
    git_exe = executables.git(root)

    def _git_ro(*args: str) -> str:
        proc = subprocess.run(
            [git_exe, *args],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            stdin=subprocess.DEVNULL,
            **quota.NO_WINDOW,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise ApprovalError(f"唯讀 Git 查詢失敗（git {' '.join(args[:2])}）：{detail[:200]}", code="git_error")
        return proc.stdout.strip()

    src_spec = source_ref or "HEAD"
    src_commit = _git_ro("rev-parse", "--verify", f"{src_spec}^{{commit}}")
    src_tree = _git_ro("rev-parse", "--verify", f"{src_commit}^{{tree}}")

    if target_ref is None:
        tgt_ref = _git_ro("symbolic-ref", "--quiet", "HEAD")
    else:
        tgt_ref = _validate_target_ref(target_ref)
    tgt_sha = _git_ro("rev-parse", "--verify", f"{tgt_ref}^{{commit}}")

    return {
        "source_commit": src_commit,
        "source_tree": src_tree,
        "target_ref": tgt_ref,
        "target_sha": tgt_sha,
    }
