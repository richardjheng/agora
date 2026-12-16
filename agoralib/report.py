"""Agora 問題回報核心模組（GitHub issue 本機起草、去識別、殘留掃描、指紋歷史與送出）。

本模組獨立於 CLI / VS Code 入口，供上層整合呼叫：
1. 事件分類（classify）：區分疑似 Agora 缺陷（"draft"）、僅本機記錄（"record"）或略過（None）。
2. 白名單公開稿組裝（assemble_public_fields / render_draft_markdown）：
   公開稿僅允許固定錯誤碼、操作、Agora 版本、公開 BUILD、OS、呼叫端傳入的三方 CLI 版本，
   以及去識別後的摘要；原始例外、stderr、cwd、路徑與原始碼一律只存本機 evidence.json。
3. 去識別（sanitize）與送出前殘留掃描（residual_findings）：
   沿用 parties.redact 清理憑證與 token，並替換／偵測工作區路徑、家目錄、使用者名稱、
   專案名（repo 根目錄與 git remote）、40 碼與 7～12 碼 SHA、email、討論串 ID 與標題。
4. 指紋與原子化歷史（fingerprint / load_history / save_history）：
   以 (錯誤碼, 操作, 正規化特徵, Agora 版本) 雜湊去重，同指紋僅累計次數不重複起草。
5. 草稿讀寫（create_draft / list_drafts / load_draft / dismiss）：
   存於 <工作區>/.agora/reports/<id>/（draft.md、meta.json、evidence.json）。
6. 查重與送出（find_existing / submit）：
   僅以公開錯誤碼查重，送出前強制重跑殘留掃描，無 gh 或未登入時回傳預填公開稿網址並保留草稿。

事件 dict 欄位說明（供 classify / create_draft / process_event 使用）：
- type (str, 選填): 事件來源或類別，例如：
  - draft 類：
    "call_error"（依 kind 判斷）、"cli_protocol"、"protocol_error"、
    "internal_exception"、"unexpected_exception"、"exception"、
    "merge_failed"、"finalize_failed"、"worktree_failed"、
    "check_framework_crash"、"permission_denied"、"sandbox_blocked"
  - record 類：
    "quota"、"billing"、"auth"、"context_limit"、"network"、"user_cancelled"、"cancelled"、
    "project_test_failed"、"test_failed"
- kind (str, 選填): 細分原因，對應 CallError.kind 或錯誤種類，例如：
  "unknown"、"protocol"、"denied"、"sandbox"、"quota"、"billing"、"auth"、"context_limit"、"network"、
  "cancelled"、"project_test_failed"、"parse_crash"
- operation (str, 選填): 執行中的操作，例如 "send"、"reply"、"assign"、"merge"、
  "finalize"、"worktree"、"check"、"check_framework"
- permissions_configured (bool, 選填): 是否已完成權限／沙箱設定（用於判斷 denied / sandbox 是否為疑似缺陷）
- status (str, 選填): 流程狀態，例如 "failed"、"error"、"ok"、"done"
- error / exception (BaseException | str, 選填): 可傳入 CallError 或其他例外物件供分類與本機存證（不會進入公開稿）
- code (str, 選填): 明確指定公開錯誤碼（須符合 AGORA-... 格式；省略時依事件自動推導）
- summary (str, 選填): 簡短摘要（進入公開稿前會經 sanitize 處理）
- feature (str, 選填): 用於指紋的正規化特徵來源（省略時退回 summary 或錯誤碼）
- cli_versions (dict[str, str], 選填): 呼叫端傳入的三方 CLI 版本對照
- agora_version (str, 選填): 覆寫 Agora 版本（預設 agoralib.__version__）
- build (str | dict, 選填): 覆寫公開 BUILD（預設讀取 AGORA_ROOT/BUILD.json）
- os (str, 選填): 覆寫作業系統資訊（預設使用不含主機名稱的 platform 摘要）
- evidence (dict, 選填) 及其他原始診斷鍵（如 stderr、stdout、cwd、traceback、path、source）：
  僅保存於本機 evidence.json，絕不寫入公開稿。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import platform
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple, Union

from agoralib import __version__, config, ghapp, parties, quota

TARGET_REPO = config.DEFAULT_REPORT_REPO
HISTORY_ENV = "AGORA_REPORT_HISTORY"
REPORTS_DIRNAME = "reports"
DRAFT_STATUSES = ("draft", "sent", "dismissed")
PUBLIC_FIELDS = ("code", "operation", "agora_version", "build", "os", "cli_versions", "summary")

CODE_CALL_UNKNOWN = "AGORA-CALL-UNKNOWN"
CODE_CALL_CONTEXT_LIMIT = "AGORA-CALL-CONTEXT-LIMIT"
CODE_CLI_PROTOCOL = "AGORA-CLI-PROTOCOL"
CODE_INTERNAL_ERROR = "AGORA-INTERNAL-ERROR"
CODE_MERGE_FAILED = "AGORA-MERGE-FAILED"
CODE_FINALIZE_FAILED = "AGORA-FINALIZE-FAILED"
CODE_WORKTREE_FAILED = "AGORA-WORKTREE-FAILED"
CODE_CHECK_FRAMEWORK_CRASH = "AGORA-CHECK-FRAMEWORK-CRASH"
CODE_PERMISSION_DENIED = "AGORA-PERMISSION-DENIED"
CODE_SANDBOX_BLOCKED = "AGORA-SANDBOX-BLOCKED"
CODE_GENERIC_DEFECT = "AGORA-UNEXPECTED-FAILURE"

_PUBLIC_CODE_RE = re.compile(r"^AGORA-[A-Z0-9]+(?:-[A-Z0-9]+)*$")
_SAFE_OP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
_SAFE_DRAFT_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

_RECORD_TYPES = frozenset({
    "quota", "billing", "auth", "context_limit", "network", "transient_network",
    "cancelled", "canceled", "user_cancelled", "user_canceled",
    "project_test_failed", "test_failed", "tests_failed",
})
_RECORD_KINDS = frozenset({
    "quota", "billing", "auth", "context_limit", "network", "transient_network",
    "cancelled", "canceled", "user_cancelled", "user_canceled",
    "project_test_failed", "test_failed", "tests_failed",
})
_DRAFT_TYPES = frozenset({
    "cli_protocol", "protocol_error", "protocol",
    "internal_exception", "unexpected_exception", "exception", "internal_error",
    "merge_failed", "finalize_failed", "worktree_failed",
    "check_framework_crash", "check_framework_error",
})
_WORKFLOW_OPS = frozenset({"merge", "finalize", "worktree"})
_FAILED_STATUSES = frozenset({"failed", "error", "crashed", "crash"})
_OK_STATUSES = frozenset({"ok", "done", "success", "succeeded", "passed"})

_DEFAULT_SUMMARIES = {
    CODE_CALL_UNKNOWN: "CLI 呼叫失敗且原因未明（kind=unknown）。",
    CODE_CALL_CONTEXT_LIMIT: "輸入內容超過模型 context 上限（kind=context_limit）。",
    CODE_CLI_PROTOCOL: "三方 CLI 協定或輸出解析發生異常。",
    CODE_INTERNAL_ERROR: "Agora 內部發生未預期例外。",
    CODE_MERGE_FAILED: "merge 流程執行失敗。",
    CODE_FINALIZE_FAILED: "finalize 收尾流程執行失敗。",
    CODE_WORKTREE_FAILED: "worktree 建立或管理流程失敗。",
    CODE_CHECK_FRAMEWORK_CRASH: "check_framework 測試結果解析發生崩潰。",
    CODE_PERMISSION_DENIED: "已完成權限設定，但執行仍遭權限拒絕。",
    CODE_SANDBOX_BLOCKED: "已完成權限設定，但執行仍遭沙箱攔截。",
    CODE_GENERIC_DEFECT: "Agora 偵測到疑似內部缺陷。",
}

# 額外 token 規則（在 parties.redact 之外補充，避免 GitHub / 雲端金鑰外洩）
_EXTRA_TOKEN_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("private_key_header", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b")),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b")),
    ("pypi_token", re.compile(r"\bpypi-[A-Za-z0-9_-]{20,}\b")),
    ("openai_anthropic_key", re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")),
    ("google_api_key", re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")),
)

_RESIDUAL_CREDENTIAL_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"(?i)\b(?:Bearer|Basic)\s+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(
        r'''(?ix)(["']?(?:authorization|cookie|access_token|refresh_token|id_token|token|password|secret|credentials?|api[_-]?key)["']?\s*[:=]\s*)'''
        r'''(?!\[REDACTED\])("[^"\r\n]+"|'[^'\r\n]+'|[^\s,;&"']+)'''
    ),
    re.compile(r"https?://(?!\[REDACTED\]@)[^\s/@]+:[^\s/@]+@"),
)

_PLACEHOLDER_SPLIT_RE = re.compile(r"(<(?:WORKSPACE|HOME|PATH|USER|PROJECT|EMAIL|SHA|THREAD_ID|THREAD_TITLE|GIT_REMOTE|N)>|\[REDACTED\])")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_THREAD_ID_RE = re.compile(r"\b\d{8}-\d{6}-[^\s\"'`<>()\[\]{},;]+")
_PATH_STOP = r"\s\"'`<>|;,)\]\u3000-\u303f\uff01-\uff1f\uff3b-\uff3d"
_FILE_URI_RE = re.compile(rf"(?i)\bfile:///[^{_PATH_STOP}]+")
_GENERIC_GIT_SSH_RE = re.compile(rf"(?<![A-Za-z0-9._-])(?:(?:ssh|git)://[^{_PATH_STOP}]+|git@[A-Za-z0-9._-]+:[^{_PATH_STOP}]+)")
_WIN_DRIVE_PATH_RE = re.compile(rf"(?<![A-Za-z0-9_])[A-Za-z]:[/\\][^{_PATH_STOP}]+")
_WIN_UNC_PATH_RE = re.compile(rf"(?<![A-Za-z0-9_:])\\\\[A-Za-z0-9._-]+\\[^{_PATH_STOP}]+")
_GENERIC_WIN_HOME_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9_])[A-Za-z]:[/\\]Users[/\\](?:[^/\\{_PATH_STOP}]+(?:\s[^/\\{_PATH_STOP}]+){{0,2}}(?=[/\\])|[^/\\{_PATH_STOP}]+)"
)
_GENERIC_WIN_HOME_FULL_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9_])[A-Za-z]:[/\\]Users[/\\](?:[^/\\{_PATH_STOP}]+(?:\s[^/\\{_PATH_STOP}]+){{0,2}}[/\\]+[^{_PATH_STOP}]*|[^/\\{_PATH_STOP}]+)"
)
_GENERIC_POSIX_HOME_RE = re.compile(rf"(?<![A-Za-z0-9_.:/\\>-])/(?:Users|home)/[^/{_PATH_STOP}]+")
_GENERIC_POSIX_HOME_FULL_RE = re.compile(rf"(?<![A-Za-z0-9_.:/\\>-])/(?:Users|home)/[^/{_PATH_STOP}]+(?:/[^{_PATH_STOP}]*)?")
_TILDE_HOME_RE = re.compile(rf"(?<![A-Za-z0-9_.:/\\>-])~[/\\][^{_PATH_STOP}]+")
_POSIX_KNOWN_ROOT_RE = re.compile(
    rf"(?<![A-Za-z0-9_.:/\\>-])/(?:Users|home|root|etc|var|tmp|opt|usr|srv|mnt|Volumes|"
    rf"private|Applications|Library|System|bin|sbin|proc|dev|workspace|workspaces|repo|repos|projects?)"
    rf"/[^{_PATH_STOP}]*"
)
_POSIX_MULTI_SEG_RE = re.compile(
    rf"(?<![A-Za-z0-9_.:/\\>-])/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+"
)
_HEX_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])[0-9a-fA-F]{7,64}(?![A-Za-z0-9_])")
_HEX_ENGLISH_WORDS = frozenset({"acceded", "deceded", "defaced", "effaced"})
_GENERIC_USERNAMES = frozenset({
    "root", "user", "users", "admin", "administrator", "runner",
    "builder", "ci", "guest", "default", "test", "owner",
})
_PUBLIC_HOSTS = frozenset({"github.com", "gitlab.com", "bitbucket.org", "ssh.github.com"})
_BASE_PUBLIC_NAMES = frozenset({"agora", "agora-cli"})
_SELF_PUBLIC_NAMES = frozenset({"agora", "richardjheng/agora", "agora-cli"})


def self_public_names(repo: Optional[str] = None) -> FrozenSet[str]:
    """依設定的 report_repo 推導公開識別名（保留 agora 與 agora-cli）。"""
    names = set(_BASE_PUBLIC_NAMES)
    target = repo or TARGET_REPO
    try:
        validated = config.report_repo_setting(target)
    except ValueError:
        validated = TARGET_REPO
    names.add(validated.lower())
    _, repo_name = validated.split("/", 1)
    names.add(repo_name.lower())
    return frozenset(names)

_GH_AUTH_ERROR_RE = re.compile(
    r"not logged in|gh auth login|to get started with github cli|"
    r"authentication failed|not authenticated|http 401|\b401\b.*unauthorized|"
    r"no oauth token|missing.*token|gh_token|github_token",
    re.I,
)
_GITHUB_URL_RE = re.compile(r"https://github\.com/[^\s<>\"']+")


class ReportError(RuntimeError):
    """問題回報模組基礎錯誤。"""


class ResidualSensitiveDataError(ReportError, ValueError):
    """公開稿殘留敏感資訊，拒絕送出。"""

    def __init__(self, findings: List[dict]):
        self.findings = list(findings)
        kinds = sorted({str(item.get("kind") or "unknown") for item in self.findings})
        super().__init__(f"公開稿仍殘留敏感資訊（{', '.join(kinds)}），已拒絕送出。")


class ReportSubmitError(ReportError):
    """透過 gh 送出 issue 或留言時發生非登入類錯誤。"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(6):
            try:
                os.replace(temp_path, path)
                return
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32, 33) or attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


@contextmanager
def _file_lock(path: Path, timeout: float = 5.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a+b") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ReportError(f"等待檔案鎖逾時：{path}") from exc
                time.sleep(min(0.05, remaining))
        yield


def _json_safe(value: Any, _depth: int = 0) -> Any:
    if _depth > 8:
        return repr(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, BaseException):
        out: Dict[str, Any] = {
            "type": type(value).__name__,
            "message": str(value),
        }
        if isinstance(value, parties.CallError):
            out["kind"] = value.kind
            out["denied"] = value.denied
            out["quota_exhausted"] = value.quota_exhausted
            out["blocked"] = value.blocked
            if value.diagnostics:
                out["diagnostics"] = _json_safe(value.diagnostics, _depth + 1)
        return out
    if isinstance(value, dict):
        return {str(k): _json_safe(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v, _depth + 1) for v in value]
    return repr(value)


def _norm_str(value: Any) -> str:
    return str(value).strip().lower() if value not in (None, "") else ""


def _as_str_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (str, Path)):
        text = str(value).strip()
        return [text] if text else []
    if isinstance(value, Iterable):
        out: List[str] = []
        for item in value:
            if item not in (None, ""):
                text = str(item).strip()
                if text:
                    out.append(text)
        return out
    return []


# ───────────────────────── 1. 事件分類 ─────────────────────────

def _extract_event_error(event: dict) -> Optional[BaseException]:
    for key in ("error", "exception"):
        val = event.get(key)
        if isinstance(val, BaseException):
            return val
    return None


def classify(event: Any) -> Optional[str]:
    """將事件分類為 "draft"（起草 issue）、"record"（只記錄）或 None（忽略）。

    規則：
    - record（優先排除非 Agora 缺陷）：
      quota、billing、auth、短暫 network、使用者取消、專案測試失敗；
      以及未設定權限時的 denied / sandbox。
    - draft（疑似 Agora 自身缺陷）：
      CallError(kind="unknown") 或 CLI 協定異常、Agora 內部未預期例外、
      merge / finalize / worktree 流程失敗、check_framework 解析崩潰、
      已設定權限仍被 denied 或 sandbox 攔截。
    - None：非 dict、成功事件或無法歸類事件。
    """
    if not isinstance(event, dict) or not event:
        return None

    status = _norm_str(event.get("status"))
    if event.get("ok") is True or status in _OK_STATUSES:
        return None

    ev_type = _norm_str(event.get("type"))
    kind = _norm_str(event.get("kind"))
    operation = _norm_str(event.get("operation"))
    permissions_configured = bool(event.get("permissions_configured"))
    err = _extract_event_error(event)

    # 先從 CallError 物件補齊 kind（若 dict 未顯式覆寫）
    if isinstance(err, parties.CallError):
        if not ev_type:
            ev_type = "call_error"
        if not kind:
            if err.kind:
                kind = _norm_str(err.kind)
            elif err.quota_exhausted:
                kind = "quota"
            elif err.denied:
                kind = "denied"
            elif err.blocked:
                kind = "auth"
            else:
                kind = "unknown"

    # 1) 明確屬於 record 的事件或 kind（優先於操作名稱，例如 finalize 遇專案測試失敗只記錄）
    if ev_type in _RECORD_TYPES or kind in _RECORD_KINDS:
        return "record"
    if kind == "timeout" and ev_type == "call_error":
        # 非明確缺陷之網路／呼叫逾時視為短暫外部問題
        return "record"

    # 2) denied / sandbox：已設定權限仍被攔截 -> draft；否則 -> record
    if ev_type in ("permission_denied", "denied", "sandbox_blocked", "sandbox") or kind in (
        "denied", "permission_denied", "sandbox", "sandbox_blocked"
    ):
        return "draft" if permissions_configured else "record"

    # 3) CallError：kind 為 unknown / protocol -> draft
    if ev_type in ("call_error", "call"):
        if kind in ("", "unknown", "protocol", "cli_protocol", "protocol_error"):
            return "draft"
        return None

    # 4) 明確屬於 draft 的事件類型
    if ev_type in _DRAFT_TYPES:
        return "draft"

    # 5) check_framework 解析崩潰
    if operation == "check_framework" and (
        kind in ("crash", "parse_crash", "parse_error", "exception")
        or status in _FAILED_STATUSES
        or err is not None
    ):
        return "draft"

    # 6) merge / finalize / worktree 流程失敗
    if operation in _WORKFLOW_OPS and (
        ev_type in ("workflow_error", "workflow_failed", "failure", "error", "")
        and (status in _FAILED_STATUSES or kind not in ("",) or err is not None or ev_type in ("workflow_error", "workflow_failed"))
    ):
        return "draft"

    # 7) 任意未預期的內部 Python 例外（非 KeyboardInterrupt / SystemExit）
    if isinstance(err, Exception):
        return "draft"

    return None


def error_code(event: dict) -> str:
    """從事件推導穩定的公開錯誤碼（固定格式 AGORA-...）。"""
    if isinstance(event, dict):
        explicit = event.get("code")
        if isinstance(explicit, str):
            cand = explicit.strip().upper()
            if _PUBLIC_CODE_RE.match(cand):
                return cand

        ev_type = _norm_str(event.get("type"))
        kind = _norm_str(event.get("kind"))
        operation = _norm_str(event.get("operation"))
        err = _extract_event_error(event)

        if isinstance(err, parties.CallError) and not kind:
            kind = _norm_str(err.kind) or ("denied" if err.denied else "unknown")

        if ev_type in ("sandbox_blocked", "sandbox") or kind in ("sandbox", "sandbox_blocked"):
            return CODE_SANDBOX_BLOCKED
        if ev_type in ("permission_denied", "denied") or kind in ("denied", "permission_denied"):
            return CODE_PERMISSION_DENIED
        if ev_type in ("cli_protocol", "protocol_error", "protocol") or kind in ("protocol", "cli_protocol", "protocol_error"):
            return CODE_CLI_PROTOCOL
        if ev_type in ("check_framework_crash", "check_framework_error") or operation == "check_framework":
            return CODE_CHECK_FRAMEWORK_CRASH
        if ev_type == "merge_failed" or (operation == "merge" and ev_type not in ("call_error", "internal_exception")):
            return CODE_MERGE_FAILED
        if ev_type == "finalize_failed" or (operation == "finalize" and ev_type not in ("call_error", "internal_exception")):
            return CODE_FINALIZE_FAILED
        if ev_type == "worktree_failed" or (operation == "worktree" and ev_type not in ("call_error", "internal_exception")):
            return CODE_WORKTREE_FAILED
        if ev_type == "context_limit" or kind == "context_limit":
            return CODE_CALL_CONTEXT_LIMIT
        if ev_type in ("call_error", "call") or isinstance(err, parties.CallError):
            return CODE_CALL_UNKNOWN
        if ev_type in ("internal_exception", "unexpected_exception", "exception", "internal_error") or isinstance(err, Exception):
            return CODE_INTERNAL_ERROR

    return CODE_GENERIC_DEFECT


# ───────────────────────── 2. 去識別與殘留掃描 ─────────────────────────

def _read_git_remotes_from_workspace(workspace: Path) -> List[str]:
    """純本機讀取 .git/config（含 worktree gitdir 指標）中的 remote URL，不呼叫外部指令或網路。"""
    remotes: List[str] = []
    try:
        git_entry = workspace / ".git"
        config_file: Optional[Path] = None
        if git_entry.is_dir():
            config_file = git_entry / "config"
        elif git_entry.is_file():
            raw = git_entry.read_text(encoding="utf-8", errors="replace").strip()
            if raw.lower().startswith("gitdir:"):
                gitdir = Path(raw.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (workspace / gitdir).resolve()
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    common = Path(commondir_file.read_text(encoding="utf-8", errors="replace").strip())
                    if not common.is_absolute():
                        common = (gitdir / common).resolve()
                    config_file = common / "config"
                else:
                    config_file = gitdir / "config"
        if config_file and config_file.is_file():
            in_remote = False
            for line in config_file.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if stripped.startswith("["):
                    in_remote = stripped.lower().startswith("[remote ")
                    continue
                if in_remote:
                    m = re.match(r"^url\s*=\s*(.+)$", stripped, re.I)
                    if m:
                        url = m.group(1).strip()
                        if url:
                            remotes.append(url)
    except OSError:
        return []
    return remotes


def _extract_remote_terms(
    remote_url: str,
    *,
    public_names: Optional[FrozenSet[str]] = None,
) -> Tuple[List[str], List[str]]:
    """從 git remote URL 抽出 (完整 URL 形式清單, 專案／組織名稱清單)。"""
    known_public = public_names if public_names is not None else _SELF_PUBLIC_NAMES
    raw = remote_url.strip()
    if not raw:
        return [], []
    url_variants: List[str] = []
    project_terms: List[str] = []

    # 去除內嵌帳密後也列入比對（因應 parties.redact 先把 user:pass@ 換成 [REDACTED]@）
    cleaned = re.sub(r"^(https?://)[^\s/@]+:[^\s/@]+@", r"\1", raw)
    for variant in (raw, cleaned):
        if variant:
            url_variants.append(variant)
            if variant.endswith(".git"):
                url_variants.append(variant[:-4])

    path_part = ""
    host = ""
    # SSH 格式：git@github.com:owner/repo.git
    ssh_match = re.match(r"^(?:[^@\s]+@)?([^:/\s]+):(.+)$", cleaned)
    if ssh_match and "://" not in cleaned:
        host = ssh_match.group(1).strip().lower()
        path_part = ssh_match.group(2).strip()
    else:
        parsed = urllib.parse.urlparse(cleaned)
        host = (parsed.hostname or "").strip().lower()
        path_part = parsed.path.strip()

    if path_part.endswith(".git"):
        path_part = path_part[:-4]
    path_part = path_part.strip("/")

    if path_part.lower() in known_public:
        return [], []

    if path_part:
        project_terms.append(path_part)
        parts = [p for p in path_part.split("/") if p]
        for seg in parts:
            if len(seg) >= 2 and seg.lower() not in known_public:
                project_terms.append(seg)
    if host and host not in _PUBLIC_HOSTS and "." in host:
        project_terms.append(host)

    return list(dict.fromkeys(url_variants)), list(dict.fromkeys(project_terms))


def _path_variants(raw_path: str) -> List[str]:
    text = str(raw_path).strip().rstrip("/\\")
    if not text:
        return []
    fwd = text.replace("\\", "/")
    bwd = text.replace("/", "\\")
    esc = bwd.replace("\\", "\\\\")
    variants = [text, fwd, bwd, esc]
    if re.match(r"^[A-Za-z]:/", fwd):
        variants.append("file:///" + fwd)
        if " " in fwd:
            variants.append("file:///" + urllib.parse.quote(fwd, safe="/:"))
    elif fwd.startswith("/"):
        variants.append("file://" + fwd)
        if " " in fwd:
            variants.append("file://" + urllib.parse.quote(fwd, safe="/"))
    return list(dict.fromkeys(v for v in variants if v))


def _derive_repo_root_names(
    workspace_str: str,
    *,
    public_names: Optional[FrozenSet[str]] = None,
) -> Tuple[List[str], List[str]]:
    """從工作區路徑抽出 (工作區路徑清單, 推導的專案名清單)；支援 .agora/worktrees/<id> 結構。"""
    known_public = public_names if public_names is not None else _SELF_PUBLIC_NAMES
    norm = str(workspace_str).strip().rstrip("/\\")
    if not norm:
        return [], []
    paths = [norm]
    names: List[str] = []
    parts = [p for p in re.split(r"[/\\]+", norm) if p]

    # 若在 <repo>/.agora/worktrees/<id>，同時把外層 <repo> 加入工作區路徑與專案名
    wt_match = re.search(r"[/\\]\.agora[/\\]worktrees(?:[/\\]|$)", norm, re.I)
    if wt_match:
        prefix = norm[: wt_match.start()]
        if prefix:
            paths.append(prefix)
            prefix_parts = [p for p in re.split(r"[/\\]+", prefix) if p]
            if prefix_parts and not re.match(r"^[A-Za-z]:$", prefix_parts[-1]):
                if prefix_parts[-1].lower() not in known_public:
                    names.append(prefix_parts[-1])
    elif parts:
        tail = parts[-1]
        if not re.match(r"^[A-Za-z]:$", tail) and tail.lower() not in known_public:
            names.append(tail)
    return list(dict.fromkeys(paths)), list(dict.fromkeys(names))


def build_context(
    workspace: Optional[Union[str, Path]] = None,
    *,
    home: Optional[Union[str, Path]] = None,
    username: Optional[str] = None,
    project_name: Optional[Union[str, Sequence[str]]] = None,
    git_remote: Optional[Union[str, Sequence[str]]] = None,
    thread_id: Optional[Union[str, Sequence[str]]] = None,
    thread_title: Optional[Union[str, Sequence[str]]] = None,
    allowed_hashes: Optional[Iterable[str]] = None,
    report_repo: Optional[str] = None,
    extra: Optional[dict] = None,
) -> dict:
    """建立供 sanitize 與 residual_findings 使用的去識別上下文。"""
    ctx: Dict[str, Any] = dict(extra or {})
    if workspace is not None and not ctx.get("workspace"):
        ctx["workspace"] = str(workspace)
    if home is not None and not ctx.get("home"):
        ctx["home"] = str(home)
    if username is not None and not ctx.get("username"):
        ctx["username"] = username
    if project_name is not None:
        existing = _as_str_list(ctx.get("project_names")) + _as_str_list(ctx.get("project_name"))
        ctx["project_names"] = list(dict.fromkeys(existing + _as_str_list(project_name)))
    if git_remote is not None:
        existing = _as_str_list(ctx.get("git_remotes")) + _as_str_list(ctx.get("git_remote"))
        ctx["git_remotes"] = list(dict.fromkeys(existing + _as_str_list(git_remote)))
    if thread_id is not None:
        existing = _as_str_list(ctx.get("thread_ids")) + _as_str_list(ctx.get("thread_id"))
        ctx["thread_ids"] = list(dict.fromkeys(existing + _as_str_list(thread_id)))
    if thread_title is not None:
        existing = _as_str_list(ctx.get("thread_titles")) + _as_str_list(ctx.get("thread_title")) + _as_str_list(ctx.get("topic"))
        ctx["thread_titles"] = list(dict.fromkeys(existing + _as_str_list(thread_title)))
    if allowed_hashes is not None:
        existing = _as_str_list(ctx.get("allowed_hashes"))
        ctx["allowed_hashes"] = list(dict.fromkeys(existing + _as_str_list(allowed_hashes)))
    if report_repo is not None and not ctx.get("report_repo"):
        ctx["report_repo"] = config.report_repo_setting(report_repo)

    # 若指定工作區且未手動提供 git_remote，本機讀取 .git/config
    if ctx.get("workspace"):
        ws_path = Path(str(ctx["workspace"]))
        if not ctx.get("git_remote") and not ctx.get("git_remotes"):
            remotes = _read_git_remotes_from_workspace(ws_path)
            if remotes:
                ctx["git_remotes"] = remotes
        if not ctx.get("report_repo"):
            try:
                cfg_data = config.load(config.resolve_control_root(ws_path))
                if isinstance(cfg_data, dict) and cfg_data.get("report_repo") is not None:
                    ctx["report_repo"] = config.report_repo_setting(cfg_data.get("report_repo"))
            except Exception:
                pass
    return ctx


def _normalized_context(context: Optional[dict]) -> dict:
    ctx = dict(context or {})
    public_names = self_public_names(ctx.get("report_repo"))
    workspaces: List[str] = []
    explicit_project_names = _as_str_list(ctx.get("project_name")) + _as_str_list(ctx.get("project_names"))
    derived_project_names: List[str] = []

    for ws in _as_str_list(ctx.get("workspace")) + _as_str_list(ctx.get("workspaces")):
        ws_paths, ws_names = _derive_repo_root_names(ws, public_names=public_names)
        workspaces.extend(ws_paths)
        derived_project_names.extend(ws_names)

    # 家目錄：包含明確傳入與系統真實家目錄（縱深防禦）
    explicit_homes = _as_str_list(ctx.get("home")) + _as_str_list(ctx.get("homes"))
    homes = list(explicit_homes)
    try:
        real_home = str(Path.home())
        if real_home and real_home not in homes:
            homes.append(real_home)
    except Exception:
        pass

    # 使用者名稱：明確指定者無條件啟用；由家目錄推導者略過過於泛用的系統名稱
    explicit_users = _as_str_list(ctx.get("username")) + _as_str_list(ctx.get("usernames"))
    users = list(explicit_users)
    for h in homes:
        parts = [p for p in re.split(r"[/\\]+", h.rstrip("/\\")) if p]
        if parts:
            cand = parts[-1]
            if len(cand) >= 3 and cand.lower() not in _GENERIC_USERNAMES and cand not in users:
                users.append(cand)
    if not explicit_users and not explicit_homes:
        for env_key in ("USERNAME", "USER"):
            val = (os.getenv(env_key) or "").strip()
            if len(val) >= 3 and val.lower() not in _GENERIC_USERNAMES and val not in users:
                users.append(val)

    # git remote 與從中解析出的專案名
    remote_urls: List[str] = []
    for r in _as_str_list(ctx.get("git_remote")) + _as_str_list(ctx.get("git_remotes")):
        urls, pterms = _extract_remote_terms(r, public_names=public_names)
        remote_urls.extend(urls)
        derived_project_names.extend(pterms)

    project_names = list(dict.fromkeys(explicit_project_names + derived_project_names))
    thread_ids = list(dict.fromkeys(_as_str_list(ctx.get("thread_id")) + _as_str_list(ctx.get("thread_ids"))))
    thread_titles = list(dict.fromkeys(
        _as_str_list(ctx.get("thread_title")) + _as_str_list(ctx.get("thread_titles")) + _as_str_list(ctx.get("topic"))
    ))
    allowed_hashes = {h.lower() for h in _as_str_list(ctx.get("allowed_hashes"))}

    return {
        "workspaces": sorted(set(workspaces), key=len, reverse=True),
        "homes": sorted(set(homes), key=len, reverse=True),
        "users": sorted(set(users), key=len, reverse=True),
        "remote_urls": sorted(set(remote_urls), key=len, reverse=True),
        "project_names": sorted(set(project_names), key=len, reverse=True),
        "thread_ids": sorted(set(thread_ids), key=len, reverse=True),
        "thread_titles": sorted(set(thread_titles), key=len, reverse=True),
        "allowed_hashes": allowed_hashes,
    }


def _sub_outside_placeholders(text: str, replacer: Callable[[str], str]) -> str:
    """只對非佔位符片段套用替換，避免使用者名稱為 user 等字時破壞 <USER> 或 [REDACTED]。"""
    parts = _PLACEHOLDER_SPLIT_RE.split(text)
    for idx in range(0, len(parts), 2):
        if parts[idx]:
            parts[idx] = replacer(parts[idx])
    return "".join(parts)


def _is_sha_like(token: str, allowed_hashes: set) -> bool:
    low = token.lower()
    if low in allowed_hashes:
        return False
    length = len(token)
    has_digit = any("0" <= c <= "9" for c in token)
    has_alpha = any("a" <= c <= "f" or "A" <= c <= "F" for c in token)
    if length == 40:
        return True
    if length in (32, 64):
        return has_digit and has_alpha
    if 7 <= length <= 12:
        if has_digit and has_alpha:
            return True
        # 純小寫 7~12 碼 hex（例如 deadbeef / cafebabe），排除極少數真實英文單字
        if token.islower() and has_alpha and not has_digit and low not in _HEX_ENGLISH_WORDS:
            return True
    return False


def _replace_path_prefix(text: str, raw_path: str, placeholder: str) -> str:
    """替換已知的工作區或家目錄路徑（含其下的相對子路徑，避免外洩私有檔名）。"""
    variants = _path_variants(raw_path)
    if not variants:
        return text
    is_win = bool(re.match(r"^(?:file:///)?[A-Za-z]:[/\\]", raw_path))
    flags = re.IGNORECASE if is_win else 0
    for variant in sorted(variants, key=len, reverse=True):
        # 匹配路徑本身，以及若緊接 / 或 \ 則連同其後非空白子路徑一併收斂為佔位符
        pattern = re.compile(
            re.escape(variant) + rf"(?:[/\\]+[^{_PATH_STOP}]*)?",
            flags,
        )
        text = _sub_outside_placeholders(text, lambda seg, p=pattern: p.sub(placeholder, seg))
    return text


def sanitize(text: Any, context: Optional[dict] = None) -> str:
    """對文字做去識別處理，供公開稿摘要與正規化特徵使用。

    依序處理：
    1. parties.redact 與常見金鑰／token 規則；
    2. git remote URL；
    3. 工作區路徑（<WORKSPACE>）與家目錄路徑（<HOME>）；
    4. 其餘殘留之 Windows / POSIX 絕對路徑（<PATH>）；
    5. 討論串 ID（<THREAD_ID>）與標題（<THREAD_TITLE>）；
    6. email（<EMAIL>）；
    7. 專案名稱（<PROJECT>）與使用者名稱（<USER>）；
    8. 40 碼與 7～12 碼（及 32／64 碼）SHA（<SHA>），略過公開 BUILD hash。
    """
    if text is None:
        return ""
    out = str(text)
    if not out:
        return ""

    norm = _normalized_context(context)

    # 1. Token / credential 清理（先沿用 parties.redact，再補額外雲端／GitHub token）
    out = parties.redact(out)
    for _, pat in _EXTRA_TOKEN_PATTERNS:
        out = pat.sub("[REDACTED]", out)

    # 2. 明確的 git remote URL 與泛用 SSH / git:// remote
    for remote_url in norm["remote_urls"]:
        pat = re.compile(re.escape(remote_url), re.IGNORECASE)
        out = _sub_outside_placeholders(out, lambda seg, p=pat: p.sub("<GIT_REMOTE>", seg))
    out = _sub_outside_placeholders(
        out,
        lambda seg: _GENERIC_GIT_SSH_RE.sub(
            lambda m: m.group(0) if TARGET_REPO in m.group(0).lower() else "<GIT_REMOTE>",
            seg,
        ),
    )

    # 3. 工作區路徑（最長優先，先於家目錄，避免家目錄截斷工作區）
    for ws in norm["workspaces"]:
        out = _replace_path_prefix(out, ws, "<WORKSPACE>")

    # 4. 家目錄路徑
    for home in norm["homes"]:
        out = _replace_path_prefix(out, home, "<HOME>")

    # 5. 泛用家目錄與其他絕對路徑
    out = _sub_outside_placeholders(
        out, lambda seg: _GENERIC_WIN_HOME_FULL_RE.sub("<HOME>", seg)
    )
    out = _sub_outside_placeholders(
        out, lambda seg: _GENERIC_POSIX_HOME_FULL_RE.sub("<HOME>", seg)
    )
    out = _sub_outside_placeholders(
        out, lambda seg: _TILDE_HOME_RE.sub("<HOME>", seg)
    )
    out = _sub_outside_placeholders(
        out, lambda seg: _FILE_URI_RE.sub("<PATH>", seg)
    )
    out = _sub_outside_placeholders(
        out, lambda seg: _WIN_UNC_PATH_RE.sub("<PATH>", seg)
    )
    out = _sub_outside_placeholders(
        out, lambda seg: _WIN_DRIVE_PATH_RE.sub("<PATH>", seg)
    )
    out = _sub_outside_placeholders(
        out, lambda seg: _POSIX_KNOWN_ROOT_RE.sub("<PATH>", seg)
    )
    out = _sub_outside_placeholders(
        out, lambda seg: _POSIX_MULTI_SEG_RE.sub("<PATH>", seg)
    )

    # 6. 討論串 ID 與標題
    for tid in norm["thread_ids"]:
        pat = re.compile(re.escape(tid), re.IGNORECASE)
        out = _sub_outside_placeholders(out, lambda seg, p=pat: p.sub("<THREAD_ID>", seg))
    for title in norm["thread_titles"]:
        if len(title) >= 2:
            pat = re.compile(re.escape(title), re.IGNORECASE)
            out = _sub_outside_placeholders(out, lambda seg, p=pat: p.sub("<THREAD_TITLE>", seg))
    out = _sub_outside_placeholders(out, lambda seg: _THREAD_ID_RE.sub("<THREAD_ID>", seg))

    # 7. Email
    out = _sub_outside_placeholders(out, lambda seg: _EMAIL_RE.sub("<EMAIL>", seg))

    # 8. 專案名稱（repo 根目錄名稱與 git remote 名稱）
    for proj in norm["project_names"]:
        if len(proj) >= 2:
            pat = re.compile(re.escape(proj), re.IGNORECASE)
            out = _sub_outside_placeholders(out, lambda seg, p=pat: p.sub("<PROJECT>", seg))

    # 9. 使用者名稱
    for user in norm["users"]:
        if len(user) >= 2:
            pat = re.compile(re.escape(user), re.IGNORECASE)
            out = _sub_outside_placeholders(out, lambda seg, p=pat: p.sub("<USER>", seg))

    # 10. SHA（40 碼、7～12 碼、32／64 碼）
    allowed = norm["allowed_hashes"]
    out = _sub_outside_placeholders(
        out,
        lambda seg: _HEX_TOKEN_RE.sub(
            lambda m: "<SHA>" if _is_sha_like(m.group(0), allowed) else m.group(0),
            seg,
        ),
    )

    return out


def _mask_secret_preview(value: str) -> str:
    if len(value) <= 8:
        return "***"
    return value[:4] + "***" + value[-2:]


def residual_findings(text: Any, context: Optional[dict] = None) -> List[dict]:
    """送出前殘留掃描：偵測絕對路徑（Windows/POSIX）、家目錄、專案名、email、SHA、token 等。

    有任何命中即回傳非空清單（每筆為 {"kind": ..., "detail": ...}）；無命中回傳 []。
    呼叫端在清單非空時必須拒絕送出。
    """
    if not text:
        return []
    raw = str(text)
    norm = _normalized_context(context)
    findings: List[dict] = []
    seen: set = set()

    def add(kind: str, detail: str) -> None:
        key = (kind, detail)
        if key not in seen:
            seen.add(key)
            findings.append({"kind": kind, "detail": detail})

    # 只掃描非佔位符片段，避免 <HOME> / <USER> 等佔位符被誤判
    non_placeholder_segments = _PLACEHOLDER_SPLIT_RE.split(raw)[0::2]
    joined_clean = "\n".join(non_placeholder_segments)

    # 1. Token / 憑證
    for token_kind, pat in _EXTRA_TOKEN_PATTERNS:
        for m in pat.finditer(raw):
            add("token", f"{token_kind}:{_mask_secret_preview(m.group(0))}")
    for pat in _RESIDUAL_CREDENTIAL_PATTERNS:
        for m in pat.finditer(raw):
            add("token", f"credential:{_mask_secret_preview(m.group(0))}")

    # 2. 家目錄（明確設定、系統家目錄、泛用家目錄模式與 ~/）
    for home in norm["homes"]:
        for variant in _path_variants(home):
            flags = re.IGNORECASE if re.match(r"^(?:file:///)?[A-Za-z]:[/\\]", variant) else 0
            if re.search(re.escape(variant), joined_clean, flags):
                add("home_dir", variant)
                break
    for m in _GENERIC_WIN_HOME_RE.finditer(joined_clean):
        add("home_dir", m.group(0))
    for m in _GENERIC_POSIX_HOME_RE.finditer(joined_clean):
        add("home_dir", m.group(0))
    for m in _TILDE_HOME_RE.finditer(joined_clean):
        add("home_dir", m.group(0))

    # 3. 絕對路徑（Windows、POSIX 與 file:/// URI）
    for m in _FILE_URI_RE.finditer(joined_clean):
        val = m.group(0)
        kind = "windows_path" if re.match(r"(?i)^file:///[A-Za-z]:", val) else "posix_path"
        add(kind, val)
    for m in _WIN_UNC_PATH_RE.finditer(joined_clean):
        add("windows_path", m.group(0))
    for m in _WIN_DRIVE_PATH_RE.finditer(joined_clean):
        add("windows_path", m.group(0))
    for m in _POSIX_KNOWN_ROOT_RE.finditer(joined_clean):
        add("posix_path", m.group(0))
    for m in _POSIX_MULTI_SEG_RE.finditer(joined_clean):
        add("posix_path", m.group(0))

    # 4. 工作區路徑（萬一為相對或非常規形式仍檢出）
    for ws in norm["workspaces"]:
        for variant in _path_variants(ws):
            flags = re.IGNORECASE if re.match(r"^(?:file:///)?[A-Za-z]:[/\\]", variant) else 0
            if re.search(re.escape(variant), joined_clean, flags):
                add("workspace_path", variant)
                break

    # 5. Git remote 與專案名
    for remote_url in norm["remote_urls"]:
        if re.search(re.escape(remote_url), joined_clean, re.IGNORECASE):
            add("git_remote", remote_url)
    for m in _GENERIC_GIT_SSH_RE.finditer(joined_clean):
        if TARGET_REPO not in m.group(0).lower():
            add("git_remote", m.group(0))
    for proj in norm["project_names"]:
        if len(proj) >= 2 and re.search(re.escape(proj), joined_clean, re.IGNORECASE):
            add("project_name", proj)

    # 6. 使用者名稱
    for user in norm["users"]:
        if len(user) >= 2 and re.search(re.escape(user), joined_clean, re.IGNORECASE):
            add("username", user)

    # 7. Email
    for m in _EMAIL_RE.finditer(joined_clean):
        add("email", m.group(0))

    # 8. 討論串 ID 與標題
    for tid in norm["thread_ids"]:
        if re.search(re.escape(tid), joined_clean, re.IGNORECASE):
            add("thread_id", tid)
    for m in _THREAD_ID_RE.finditer(joined_clean):
        add("thread_id", m.group(0))
    for title in norm["thread_titles"]:
        if len(title) >= 2 and re.search(re.escape(title), joined_clean, re.IGNORECASE):
            add("thread_title", title)

    # 9. 看起來像 SHA 的字串（略過公開 BUILD hash）
    allowed = norm["allowed_hashes"]
    for m in _HEX_TOKEN_RE.finditer(joined_clean):
        token = m.group(0)
        if _is_sha_like(token, allowed):
            add("sha", token)

    return findings


# ───────────────────────── 3. 公開稿白名單組裝 ─────────────────────────

def public_build_info(agora_root: Optional[Path] = None) -> Tuple[str, Optional[str]]:
    """讀取公開的 BUILD.json（只取 version 與 hash）；不存在時回傳 ("dev", None)。"""
    root = Path(agora_root) if agora_root is not None else parties.AGORA_ROOT
    build_file = root / "BUILD.json"
    try:
        data = json.loads(build_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "dev", None
    if not isinstance(data, dict):
        return "dev", None
    version = str(data.get("version") or "").strip()
    build_hash = str(data.get("hash") or "").strip()
    if build_hash and not re.fullmatch(r"[0-9a-fA-F]{8,64}", build_hash):
        build_hash = ""
    if version and build_hash:
        return f"{version} ({build_hash})", build_hash
    if build_hash:
        return build_hash, build_hash
    if version:
        return version, None
    return "dev", None


def public_os_info() -> str:
    """回傳不含主機名稱的公開作業系統摘要。"""
    system = platform.system() or "unknown"
    release = platform.release() or ""
    machine = platform.machine() or ""
    parts = [p for p in (system, release) if p]
    base = " ".join(parts)
    return f"{base} ({machine})" if machine else base


def _sanitize_operation(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "unknown"
    if _SAFE_OP_RE.match(raw):
        return raw
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("_")[:48]
    return cleaned or "unknown"


def _extract_public_build(raw_build: Any, context: Optional[dict]) -> Tuple[str, Optional[str]]:
    if raw_build is None:
        return public_build_info()
    if isinstance(raw_build, dict):
        ver = sanitize(raw_build.get("version") or "", context).strip()
        h = str(raw_build.get("hash") or "").strip()
        if h and not re.fullmatch(r"[0-9a-fA-F]{8,64}", h):
            h = ""
        if ver and h:
            return f"{ver} ({h})", h
        if h:
            return h, h
        if ver:
            return ver, None
        return "dev", None
    text = str(raw_build).strip()
    if not text:
        return "dev", None
    # 若直接傳入純 16 碼等公開 BUILD hash，保留它以便加入 allowed_hashes
    m = re.search(r"\b([0-9a-fA-F]{12,64})\b", text)
    build_hash = m.group(1) if m else None
    ctx = dict(context or {})
    if build_hash:
        ctx["allowed_hashes"] = list(ctx.get("allowed_hashes") or []) + [build_hash]
    return sanitize(text, ctx).strip() or "dev", build_hash


def _sanitize_cli_versions(raw: Any, context: Optional[dict]) -> Dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, str] = {}
    for k, v in raw.items():
        key = re.sub(r"[^A-Za-z0-9._-]+", "", str(k or "").strip())[:32]
        if not key or v in (None, ""):
            continue
        val = sanitize(str(v).strip(), context)
        val = " ".join(val.split())[:120]
        if val:
            out[key] = val
    return out


def _assemble_public_with_hash(event: dict, context: Optional[dict] = None) -> Tuple[dict, Optional[str]]:
    """嚴格白名單組裝公開欄位，不讀取任何原始 stderr / cwd / 路徑 / 例外堆疊 / 原始碼。"""
    ev = event if isinstance(event, dict) else {}
    code = error_code(ev)
    operation = _sanitize_operation(ev.get("operation"))
    agora_version = sanitize(str(ev.get("agora_version") or __version__).strip(), context) or __version__
    build_display, build_hash = _extract_public_build(ev.get("build"), context)

    scan_ctx = dict(context or {})
    if build_hash:
        scan_ctx["allowed_hashes"] = list(scan_ctx.get("allowed_hashes") or []) + [build_hash]

    os_val = sanitize(str(ev.get("os") or public_os_info()).strip(), scan_ctx)
    cli_versions = _sanitize_cli_versions(ev.get("cli_versions"), scan_ctx)

    raw_summary = ev.get("summary")
    if isinstance(raw_summary, str) and raw_summary.strip():
        summary = sanitize(raw_summary.strip(), scan_ctx)
    else:
        summary = _DEFAULT_SUMMARIES.get(code, _DEFAULT_SUMMARIES[CODE_GENERIC_DEFECT])

    fields = {
        "code": code,
        "operation": operation,
        "agora_version": agora_version,
        "build": build_display,
        "os": os_val,
        "cli_versions": cli_versions,
        "summary": summary,
    }
    return fields, build_hash


def assemble_public_fields(event: dict, context: Optional[dict] = None) -> dict:
    """以嚴格白名單組裝公開欄位，只包含 PUBLIC_FIELDS。"""
    fields, _ = _assemble_public_with_hash(event, context)
    return fields


def render_draft_markdown(fields: dict) -> str:
    """將白名單公開欄位渲染成可供使用者編輯的 draft.md。"""
    code = str(fields.get("code") or CODE_GENERIC_DEFECT)
    operation = str(fields.get("operation") or "unknown")
    agora_version = str(fields.get("agora_version") or __version__)
    build = str(fields.get("build") or "dev")
    os_str = str(fields.get("os") or public_os_info())
    summary = str(fields.get("summary") or _DEFAULT_SUMMARIES[CODE_GENERIC_DEFECT]).strip()
    cli_versions = fields.get("cli_versions") if isinstance(fields.get("cli_versions"), dict) else {}

    lines = [
        f"# [{code}] {operation} 問題回報",
        "",
        "## 摘要",
        summary,
        "",
        "## 環境與診斷欄位",
        f"- 錯誤碼：`{code}`",
        f"- 操作：`{operation}`",
        f"- Agora 版本：`{agora_version}`",
        f"- BUILD：`{build}`",
        f"- 作業系統：`{os_str}`",
    ]
    if cli_versions:
        lines.append("- 三方 CLI 版本：")
        for name in sorted(cli_versions):
            lines.append(f"  - {name}：`{cli_versions[name]}`")
    else:
        lines.append("- 三方 CLI 版本：未提供")
    lines.append("")
    return "\n".join(lines)


def parse_draft_markdown(text: str, *, fallback_title: str = "") -> Tuple[str, str]:
    """從 draft.md 解析出 (issue title, issue body)。"""
    lines = (text or "").splitlines()
    title = ""
    body_start = 0
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            body_start = idx + 1
        break
    if title:
        body = "\n".join(lines[body_start:]).strip()
    else:
        title = fallback_title.strip() or "[AGORA] 問題回報"
        body = (text or "").strip()
    return title, body


# ───────────────────────── 4. 指紋與歷史 ─────────────────────────

def normalize_feature(text: Any, context: Optional[dict] = None) -> str:
    """正規化特徵文字以供指紋雜湊：先去識別，再正規化數字與空白。"""
    cleaned = sanitize(text or "", context).lower()
    cleaned = re.sub(r"\b\d{2,}\b", "<n>", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .:;,-")
    return cleaned[:200]


def fingerprint(
    code: str,
    operation: str,
    feature: str,
    agora_version: Optional[str] = None,
) -> str:
    """計算 (錯誤碼, 操作, 正規化特徵, Agora 版本) 的 SHA-256 指紋。"""
    ver = str(agora_version or __version__).strip()
    payload = [
        str(code or CODE_GENERIC_DEFECT).strip().upper(),
        _sanitize_operation(operation),
        normalize_feature(feature),
        ver,
    ]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def history_path(path: Optional[Union[str, Path]] = None) -> Path:
    """回傳本機回報歷史路徑；可用參數或 AGORA_REPORT_HISTORY 環境變數覆寫。"""
    if path is not None:
        return Path(path)
    env_override = os.getenv(HISTORY_ENV)
    if env_override and env_override.strip():
        return Path(env_override.strip())
    return Path.home() / ".agora" / "report_history.json"


def _empty_history() -> dict:
    return {"version": 1, "entries": {}}


def load_history(path: Optional[Union[str, Path]] = None) -> dict:
    target = history_path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty_history()
    except (OSError, json.JSONDecodeError):
        return _empty_history()
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        return _empty_history()
    return data


def save_history(data: dict, path: Optional[Union[str, Path]] = None) -> Path:
    """原子化寫入回報歷史檔（先寫暫存檔再 os.replace）。"""
    target = history_path(path)
    payload = {
        "version": int(data.get("version") or 1),
        "entries": dict(data.get("entries") or {}),
    }
    _atomic_write_json(target, payload)
    return target


# ───────────────────────── 5. 草稿讀寫與管理 ─────────────────────────

def reports_dir(workspace: Union[str, Path]) -> Path:
    return Path(workspace) / ".agora" / REPORTS_DIRNAME


def _validate_draft_id(draft_id: str) -> str:
    if not isinstance(draft_id, str) or not draft_id or not _SAFE_DRAFT_ID_RE.match(draft_id) or ".." in draft_id:
        raise ValueError(f"無效的草稿 ID：{draft_id!r}")
    return draft_id


def _new_draft_id() -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{uuid.uuid4().hex[:8]}"


def _build_draft_record(workspace: Path, draft_dir: Path, meta: dict, content: str) -> dict:
    fallback_title = f"[{meta.get('code', CODE_GENERIC_DEFECT)}] {meta.get('operation', 'unknown')} 問題回報"
    title, body = parse_draft_markdown(content, fallback_title=fallback_title)
    return {
        "id": str(meta.get("id") or draft_dir.name),
        "workspace": str(workspace),
        "dir": str(draft_dir),
        "draft_path": str(draft_dir / "draft.md"),
        "meta_path": str(draft_dir / "meta.json"),
        "evidence_path": str(draft_dir / "evidence.json"),
        "meta": meta,
        "content": content,
        "title": title,
        "body": body,
    }


def load_draft(workspace: Union[str, Path], draft_id: str) -> dict:
    """讀取單一草稿（含最新的 draft.md 與 meta.json）。"""
    ws = Path(workspace)
    safe_id = _validate_draft_id(draft_id)
    draft_dir = reports_dir(ws) / safe_id
    meta_file = draft_dir / "meta.json"
    draft_file = draft_dir / "draft.md"
    if not meta_file.is_file() or not draft_file.is_file():
        raise FileNotFoundError(f"找不到草稿：{safe_id}")
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    content = draft_file.read_text(encoding="utf-8")
    return _build_draft_record(ws, draft_dir, meta, content)


def list_drafts(
    workspace: Union[str, Path],
    *,
    status: Optional[Union[str, Iterable[str]]] = None,
) -> List[dict]:
    """列出工作區下所有問題回報草稿（依建立時間由新到舊排序）。"""
    ws = Path(workspace)
    root = reports_dir(ws)
    if not root.is_dir():
        return []
    allowed_statuses: Optional[set] = None
    if isinstance(status, str):
        allowed_statuses = {status}
    elif status is not None:
        allowed_statuses = set(status)

    items: List[dict] = []
    for entry in sorted(root.iterdir(), reverse=True):
        if not entry.is_dir():
            continue
        meta_file = entry / "meta.json"
        draft_file = entry / "draft.md"
        if not meta_file.is_file() or not draft_file.is_file():
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                continue
            if allowed_statuses is not None and meta.get("status") not in allowed_statuses:
                continue
            content = draft_file.read_text(encoding="utf-8")
            items.append(_build_draft_record(ws, entry, meta, content))
        except (OSError, json.JSONDecodeError):
            continue
    items.sort(key=lambda d: (str(d["meta"].get("created_at") or ""), d["id"]), reverse=True)
    return items


def create_draft(
    workspace: Union[str, Path],
    event: dict,
    context: Optional[dict] = None,
    *,
    history_file: Optional[Union[str, Path]] = None,
) -> dict:
    """依事件建立或去重累計草稿。

    - 若相同指紋（錯誤碼、操作、正規化特徵、Agora 版本）已存在於 report_history.json：
      僅原子累計次數，不建立新草稿，回傳既有草稿資訊並標記 created=False、deduplicated=True。
    - 否則在 <workspace>/.agora/reports/<id>/ 建立 draft.md、meta.json、evidence.json，
      並原子更新 report_history.json，回傳 created=True、deduplicated=False。
    """
    ws = Path(workspace)
    ctx = build_context(ws, extra=context)
    fields, build_hash = _assemble_public_with_hash(event, ctx)

    raw_feature = event.get("feature") if isinstance(event, dict) and event.get("feature") else fields["summary"]
    norm_feature = normalize_feature(raw_feature, ctx)
    fp = fingerprint(fields["code"], fields["operation"], norm_feature, fields["agora_version"])
    now = _utc_now()
    hist_target = history_path(history_file)

    with _file_lock(hist_target):
        history = load_history(hist_target)
        entries = history.setdefault("entries", {})
        existing = entries.get(fp)

        if isinstance(existing, dict):
            existing["count"] = int(existing.get("count") or 1) + 1
            existing["last_seen"] = now
            save_history(history, hist_target)

            existing_id = existing.get("draft_id")
            if isinstance(existing_id, str) and existing_id:
                draft_dir = reports_dir(ws) / existing_id
                meta_file = draft_dir / "meta.json"
                draft_file = draft_dir / "draft.md"
                if meta_file.is_file() and draft_file.is_file():
                    try:
                        meta = json.loads(meta_file.read_text(encoding="utf-8"))
                        meta["count"] = existing["count"]
                        meta["last_seen"] = now
                        meta["updated_at"] = now
                        _atomic_write_json(meta_file, meta)
                        content = draft_file.read_text(encoding="utf-8")
                        rec = _build_draft_record(ws, draft_dir, meta, content)
                        rec["created"] = False
                        rec["deduplicated"] = True
                        rec["count"] = existing["count"]
                        return rec
                    except (OSError, json.JSONDecodeError):
                        pass

            return {
                "id": existing.get("draft_id"),
                "workspace": str(ws),
                "dir": str(reports_dir(ws) / existing["draft_id"]) if existing.get("draft_id") else None,
                "meta": dict(existing),
                "content": None,
                "created": False,
                "deduplicated": True,
                "count": existing["count"],
            }

        draft_id = _new_draft_id()
        draft_dir = reports_dir(ws) / draft_id
        draft_dir.mkdir(parents=True, exist_ok=True)

        content = render_draft_markdown(fields)
        meta = {
            "id": draft_id,
            "fingerprint": fp,
            "code": fields["code"],
            "operation": fields["operation"],
            "feature": norm_feature,
            "agora_version": fields["agora_version"],
            "build": fields["build"],
            "build_hash": build_hash,
            "status": "draft",
            "count": 1,
            "issue_url": None,
            "issue_number": None,
            "created_at": now,
            "updated_at": now,
            "last_seen": now,
        }
        evidence_payload = {
            "id": draft_id,
            "fingerprint": fp,
            "recorded_at": now,
            "event": _json_safe(event),
            "evidence": _json_safe(event.get("evidence")) if isinstance(event, dict) and "evidence" in event else None,
        }

        _atomic_write_text(draft_dir / "draft.md", content)
        _atomic_write_json(draft_dir / "meta.json", meta)
        _atomic_write_json(draft_dir / "evidence.json", evidence_payload)

        entries[fp] = {
            "fingerprint": fp,
            "code": fields["code"],
            "operation": fields["operation"],
            "feature": norm_feature,
            "agora_version": fields["agora_version"],
            "count": 1,
            "first_seen": now,
            "last_seen": now,
            "draft_id": draft_id,
            "status": "draft",
            "issue_url": None,
        }
        save_history(history, hist_target)

    rec = _build_draft_record(ws, draft_dir, meta, content)
    rec["created"] = True
    rec["deduplicated"] = False
    rec["count"] = 1
    return rec


def process_event(
    workspace: Union[str, Path],
    event: dict,
    context: Optional[dict] = None,
    *,
    history_file: Optional[Union[str, Path]] = None,
) -> dict:
    """依 classify(event) 執行對應動作：draft 起草、record 只記歷史、None 略過。"""
    decision = classify(event)
    if decision is None:
        return {"action": None}
    if decision == "draft":
        draft = create_draft(workspace, event, context, history_file=history_file)
        return {"action": "draft", "draft": draft}

    ws = Path(workspace)
    ctx = build_context(ws, extra=context)
    ev = event if isinstance(event, dict) else {}
    ev_type = _norm_str(ev.get("type") or ev.get("kind") or "recorded")
    code = f"AGORA-RECORD-{re.sub(r'[^A-Z0-9]+', '-', ev_type.upper()).strip('-') or 'EVENT'}"
    operation = _sanitize_operation(ev.get("operation"))
    agora_version = str(ev.get("agora_version") or __version__).strip()
    feature = normalize_feature(ev.get("feature") or ev.get("summary") or ev_type, ctx)
    fp = fingerprint(code, operation, feature, agora_version)
    now = _utc_now()
    hist_target = history_path(history_file)

    with _file_lock(hist_target):
        history = load_history(hist_target)
        entries = history.setdefault("entries", {})
        entry = entries.get(fp)
        if isinstance(entry, dict):
            entry["count"] = int(entry.get("count") or 1) + 1
            entry["last_seen"] = now
        else:
            entry = {
                "fingerprint": fp,
                "code": code,
                "operation": operation,
                "feature": feature,
                "agora_version": agora_version,
                "count": 1,
                "first_seen": now,
                "last_seen": now,
                "draft_id": None,
                "status": "recorded",
                "issue_url": None,
            }
            entries[fp] = entry
        save_history(history, hist_target)
    return {"action": "record", "fingerprint": fp, "count": entry["count"]}


def dismiss(
    workspace: Union[str, Path],
    draft_id: str,
    *,
    history_file: Optional[Union[str, Path]] = None,
) -> dict:
    """將草稿標記為 dismissed，並同步更新本機歷史狀態。"""
    rec = load_draft(workspace, draft_id)
    now = _utc_now()
    meta = dict(rec["meta"])
    meta["status"] = "dismissed"
    meta["updated_at"] = now
    _atomic_write_json(Path(rec["meta_path"]), meta)

    fp = meta.get("fingerprint")
    if fp:
        hist_target = history_path(history_file)
        with _file_lock(hist_target):
            history = load_history(hist_target)
            entry = history.get("entries", {}).get(fp)
            if isinstance(entry, dict):
                entry["status"] = "dismissed"
                entry["last_seen"] = now
                save_history(history, hist_target)

    return _build_draft_record(Path(workspace), Path(rec["dir"]), meta, rec["content"])


# ───────────────────────── 6. 查重與送出 ─────────────────────────

def _default_gh_runner(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        **quota.NO_WINDOW,
    )


def _is_gh_auth_error(proc: Any) -> bool:
    stderr = str(getattr(proc, "stderr", "") or "")
    stdout = str(getattr(proc, "stdout", "") or "")
    return bool(_GH_AUTH_ERROR_RE.search(stderr + "\n" + stdout))


def _github_app_request(
    method: str,
    path: str,
    *,
    token: str,
    body: Optional[dict] = None,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = 30,
) -> Any:
    """使用 GitHub App installation token 呼叫 GitHub REST API（僅駐留記憶體，不落地、不退回個人憑證）。"""
    url = path if path.startswith("https://") else f"{ghapp.API_BASE}{path}"
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": ghapp.USER_AGENT,
        "X-GitHub-Api-Version": ghapp.API_VERSION,
    }
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        detail = ghapp._sanitize_message(err_body or str(exc), token)
        raise ReportSubmitError(f"GitHub App API 失敗（HTTP {exc.code}）：{detail}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        detail = ghapp._sanitize_message(str(exc), token)
        raise ReportSubmitError(f"GitHub App API 連線失敗：{detail}") from exc

    text = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, (bytes, bytearray)) else str(raw or "").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReportSubmitError(f"無法解析 GitHub API 回應：{exc}") from exc


def _app_installation_token(
    repo: str,
    *,
    workspace: Optional[Union[str, Path]] = None,
    opener: Optional[Callable[..., Any]] = None,
    config_file: Optional[Union[str, Path]] = None,
) -> Tuple[str, str, str]:
    """依目標 repo 簽發縮權 installation token（metadata: read、issues: write）。"""
    validated_repo = config.report_repo_setting(repo)
    owner, repo_name = validated_repo.split("/", 1)
    try:
        token = ghapp.installation_token(
            owner,
            repo_name,
            {"metadata": "read", "issues": "write"},
            config_file=config_file,
            workspace=workspace,
            opener=opener,
        )
    except ghapp.GhAppError as exc:
        raise ReportSubmitError(f"GitHub App 認證失敗（未退回個人 gh 憑證）：{exc}") from exc
    return owner, repo_name, token


def build_issue_url(title: str, body: str, *, repo: str = TARGET_REPO) -> str:
    """組裝預填 title 與 body 的 GitHub 新建 issue 網址。"""
    target_repo = config.report_repo_setting(repo)
    params = urllib.parse.urlencode({"title": title, "body": body})
    return f"https://github.com/{target_repo}/issues/new?{params}"


def find_existing(
    code: str,
    *,
    repo: str = TARGET_REPO,
    limit: int = 10,
    runner: Optional[Callable[[Sequence[str]], Any]] = None,
    identity: str = config.DEFAULT_GITHUB_IDENTITY,
    workspace: Optional[Union[str, Path]] = None,
    opener: Optional[Callable[..., Any]] = None,
    config_file: Optional[Union[str, Path]] = None,
) -> List[dict]:
    """僅以公開錯誤碼搜尋既有 issue（user 模式用 gh CLI，app 模式用 App installation token REST API）。"""
    if not isinstance(code, str) or not _PUBLIC_CODE_RE.match(code.strip().upper()):
        raise ValueError(f"查重僅允許公開錯誤碼（AGORA-...），收到：{code!r}")
    public_code = code.strip().upper()
    target_repo = config.report_repo_setting(repo)
    identity_mode = config.github_identity_setting(identity)
    per_page = max(1, int(limit))

    if identity_mode == "app":
        owner, repo_name, token = _app_installation_token(
            target_repo,
            workspace=workspace,
            opener=opener,
            config_file=config_file,
        )
        query = urllib.parse.quote(f"{public_code} repo:{owner}/{repo_name} is:issue", safe="")
        data = _github_app_request(
            "GET",
            f"/search/issues?q={query}&per_page={min(100, per_page)}",
            token=token,
            opener=opener,
        )
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        results: List[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            results.append({
                "number": item.get("number"),
                "title": item.get("title"),
                "url": item.get("html_url"),
                "state": item.get("state"),
            })
        return results

    run = runner or _default_gh_runner
    cmd = [
        "gh", "issue", "list",
        "--repo", target_repo,
        "--search", public_code,
        "--state", "all",
        "--limit", str(per_page),
        "--json", "number,title,url,state",
    ]
    try:
        proc = run(cmd)
    except FileNotFoundError:
        return []
    returncode = getattr(proc, "returncode", 1)
    if returncode != 0:
        if _is_gh_auth_error(proc):
            return []
        detail = (str(getattr(proc, "stderr", "") or "") or str(getattr(proc, "stdout", "") or "")).strip()
        raise ReportSubmitError(f"查詢既有 issue 失敗：{detail or f'exit={returncode}'}")

    raw_out = str(getattr(proc, "stdout", "") or "").strip()
    if not raw_out:
        return []
    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        raise ReportSubmitError(f"無法解析 gh issue list 輸出：{exc}") from exc
    if not isinstance(parsed, list):
        return []
    results: List[dict] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        results.append({
            "number": item.get("number"),
            "title": item.get("title"),
            "url": item.get("url"),
            "state": item.get("state"),
        })
    return results


def _parse_submit_target(target: Union[str, int, dict, None]) -> Tuple[str, Optional[int]]:
    """解析送出目標：回傳 ("new", None) 或 ("comment", issue_number)。"""
    if target is None or target == "new":
        return "new", None
    if isinstance(target, bool):
        raise ValueError(f"無效的送出目標：{target!r}")
    if isinstance(target, int):
        if target <= 0:
            raise ValueError(f"無效的 issue 編號：{target}")
        return "comment", target
    if isinstance(target, str):
        text = target.strip()
        if not text or text.lower() == "new":
            return "new", None
        m = re.fullmatch(r"#?(\d+)", text)
        if m:
            num = int(m.group(1))
            if num <= 0:
                raise ValueError(f"無效的 issue 編號：{target!r}")
            return "comment", num
        url_m = re.search(r"/issues/(\d+)(?:[/?#]|$)", text)
        if url_m:
            return "comment", int(url_m.group(1))
        raise ValueError(f"無效的送出目標：{target!r}")
    if isinstance(target, dict):
        kind = _norm_str(target.get("kind") or target.get("mode") or "")
        if kind == "new":
            return "new", None
        issue = target.get("issue") or target.get("number") or target.get("issue_number")
        if issue is not None:
            return _parse_submit_target(issue)
        if not kind:
            return "new", None
        raise ValueError(f"無效的送出目標：{target!r}")
    raise ValueError(f"無效的送出目標：{target!r}")


def _resolve_draft_for_submit(
    draft: Union[dict, str, Path],
) -> Tuple[Optional[Path], Optional[Path], dict, str, Optional[Path]]:
    """解析 submit 的 draft 參數，永遠優先重讀磁碟上最新的 draft.md（反映使用者編輯）。"""
    if isinstance(draft, (str, Path)):
        draft_dir = Path(draft)
        meta_path = draft_dir / "meta.json"
        draft_path = draft_dir / "draft.md"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
        content = draft_path.read_text(encoding="utf-8")
    elif isinstance(draft, dict):
        draft_dir = Path(draft["dir"]) if draft.get("dir") else None
        draft_path = Path(draft["draft_path"]) if draft.get("draft_path") else (draft_dir / "draft.md" if draft_dir else None)
        meta_path = Path(draft["meta_path"]) if draft.get("meta_path") else (draft_dir / "meta.json" if draft_dir else None)
        meta = dict(draft.get("meta") or {})
        if meta_path and meta_path.is_file():
            try:
                disk_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(disk_meta, dict):
                    meta = disk_meta
            except (OSError, json.JSONDecodeError):
                pass
        if draft_path and draft_path.is_file():
            content = draft_path.read_text(encoding="utf-8")
        else:
            content = str(draft.get("content") or "")
    else:
        raise TypeError(f"draft 須為 dict 或路徑，收到：{type(draft).__name__}")

    inferred_ws: Optional[Path] = None
    if isinstance(draft, dict) and draft.get("workspace"):
        inferred_ws = Path(str(draft["workspace"]))
    elif draft_dir and draft_dir.parent.name == REPORTS_DIRNAME and draft_dir.parent.parent.name == ".agora":
        inferred_ws = draft_dir.parent.parent.parent

    return draft_dir, meta_path, meta, content, inferred_ws


def _extract_issue_url(stdout: str, repo: str, issue_number: Optional[int]) -> Optional[str]:
    matches = _GITHUB_URL_RE.findall(stdout or "")
    if matches:
        return matches[-1].rstrip(").,;\"'")
    if issue_number is not None:
        return f"https://github.com/{repo}/issues/{issue_number}"
    return None


def _extract_issue_number_from_url(url: Optional[str]) -> Optional[int]:
    if not url:
        return None
    m = re.search(r"/issues/(\d+)", url)
    return int(m.group(1)) if m else None


def submit(
    draft: Union[dict, str, Path],
    target: Union[str, int, dict, None] = "new",
    *,
    context: Optional[dict] = None,
    runner: Optional[Callable[[Sequence[str]], Any]] = None,
    history_file: Optional[Union[str, Path]] = None,
    repo: str = TARGET_REPO,
    identity: str = config.DEFAULT_GITHUB_IDENTITY,
    workspace: Optional[Union[str, Path]] = None,
    opener: Optional[Callable[..., Any]] = None,
    config_file: Optional[Union[str, Path]] = None,
) -> dict:
    """送出已確認的草稿至公開 repo（開新 issue 或在既有 issue 補充留言）。

    安全流程：
    1. 重讀最新的 draft.md（包含使用者手動編輯的內容）；
    2. 強制重新執行 residual_findings 殘留掃描，有任何命中立即丟出 ResidualSensitiveDataError 拒絕送出；
    3. user 模式透過 gh subprocess 送出（無 gh 或未登入時回傳預填網址並保留草稿）；
       app 模式使用 GitHub App installation token（metadata:read、issues:write）透過 REST API 送出，
       失敗時直接停止並保留草稿，絕不退回個人 gh 憑證；
    4. 成功送出後原子更新 meta.json（status="sent"、issue_url）與 report_history.json。
    """
    target_repo = config.report_repo_setting(repo)
    identity_mode = config.github_identity_setting(identity)
    mode, issue_number = _parse_submit_target(target)
    draft_dir, meta_path, meta, content, inferred_ws = _resolve_draft_for_submit(draft)
    effective_ws = workspace if workspace is not None else inferred_ws

    fallback_title = f"[{meta.get('code', CODE_GENERIC_DEFECT)}] {meta.get('operation', 'unknown')} 問題回報"
    title, body = parse_draft_markdown(content, fallback_title=fallback_title)

    allowed_hashes = _as_str_list((context or {}).get("allowed_hashes"))
    if meta.get("build_hash"):
        allowed_hashes.append(str(meta["build_hash"]))
    scan_ctx = build_context(
        effective_ws,
        allowed_hashes=allowed_hashes or None,
        report_repo=target_repo,
        extra=context,
    )

    findings = residual_findings(content, scan_ctx)
    if not findings:
        findings = residual_findings(f"{title}\n{body}", scan_ctx)
    if findings:
        raise ResidualSensitiveDataError(findings)

    if identity_mode == "app":
        owner, repo_name, token = _app_installation_token(
            target_repo,
            workspace=effective_ws,
            opener=opener,
            config_file=config_file,
        )
        owner_q = urllib.parse.quote(owner, safe="")
        repo_q = urllib.parse.quote(repo_name, safe="")
        if mode == "new":
            data = _github_app_request(
                "POST",
                f"/repos/{owner_q}/{repo_q}/issues",
                token=token,
                body={"title": title, "body": body},
                opener=opener,
            )
            method = "gh_app_create"
            url = str(data.get("html_url") or "") if isinstance(data, dict) else ""
            raw_num = data.get("number") if isinstance(data, dict) else None
            resolved_number = raw_num if isinstance(raw_num, int) and not isinstance(raw_num, bool) else _extract_issue_number_from_url(url)
            if not url:
                url = f"https://github.com/{target_repo}/issues/{resolved_number}" if resolved_number else None
        else:
            comment_body = content.strip() or body
            data = _github_app_request(
                "POST",
                f"/repos/{owner_q}/{repo_q}/issues/{issue_number}/comments",
                token=token,
                body={"body": comment_body},
                opener=opener,
            )
            method = "gh_app_comment"
            url = str(data.get("html_url") or "") if isinstance(data, dict) else ""
            if not url:
                url = f"https://github.com/{target_repo}/issues/{issue_number}"
            resolved_number = issue_number
    else:
        run = runner or _default_gh_runner
        if mode == "new":
            cmd = ["gh", "issue", "create", "--repo", target_repo, "--title", title, "--body", body]
            method = "gh_create"
        else:
            comment_body = content.strip() or body
            cmd = ["gh", "issue", "comment", str(issue_number), "--repo", target_repo, "--body", comment_body]
            method = "gh_comment"

        try:
            proc = run(cmd)
        except FileNotFoundError:
            return {
                "submitted": False,
                "method": "url_fallback",
                "reason": "gh_not_found",
                "url": build_issue_url(title, body, repo=target_repo),
                "draft_id": meta.get("id") or (draft_dir.name if draft_dir else None),
                "status": meta.get("status", "draft"),
            }

        returncode = getattr(proc, "returncode", 1)
        if returncode != 0:
            if _is_gh_auth_error(proc):
                return {
                    "submitted": False,
                    "method": "url_fallback",
                    "reason": "gh_not_authenticated",
                    "url": build_issue_url(title, body, repo=target_repo),
                    "draft_id": meta.get("id") or (draft_dir.name if draft_dir else None),
                    "status": meta.get("status", "draft"),
                }
            detail = (str(getattr(proc, "stderr", "") or "") or str(getattr(proc, "stdout", "") or "")).strip()
            raise ReportSubmitError(f"gh 送出失敗：{detail or f'exit={returncode}'}")

        url = _extract_issue_url(str(getattr(proc, "stdout", "") or ""), target_repo, issue_number)
        resolved_number = issue_number or _extract_issue_number_from_url(url)
    now = _utc_now()

    meta = dict(meta)
    meta["status"] = "sent"
    meta["issue_url"] = url
    if resolved_number is not None:
        meta["issue_number"] = resolved_number
    meta["updated_at"] = now
    if meta_path is not None:
        _atomic_write_json(meta_path, meta)

    fp = meta.get("fingerprint")
    if fp:
        hist_target = history_path(history_file)
        with _file_lock(hist_target):
            history = load_history(hist_target)
            entry = history.get("entries", {}).get(fp)
            if isinstance(entry, dict):
                entry["status"] = "sent"
                entry["issue_url"] = url
                entry["last_seen"] = now
                save_history(history, hist_target)

    return {
        "submitted": True,
        "method": method,
        "url": url,
        "issue_number": resolved_number,
        "draft_id": meta.get("id") or (draft_dir.name if draft_dir else None),
        "status": "sent",
    }
