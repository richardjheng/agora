"""
參與方：Claude Code、Antigravity、Codex 的非互動 CLI 呼叫，以及人類（使用者）。

每個 AI 參與方提供 call(prompt, session_id, opts, work, workspace, timeout, scratch, live=None) -> (回覆, session_id, 附註)：
- 討論模式（work=False）：唯讀，不改檔（Claude 禁用編輯工具、Codex read-only 沙箱、Antigravity 沒有寫檔權限）。
- 工作模式（work=True）：可在工作區內改檔，終端指令受限。
失敗時丟出 CallError，標記是否為額度用盡、是否因權限被拒（可接續原對話重試）。
live：進行中的回覆（Live），三個 CLI 都以串流 JSON 輸出，邊收邊更新：
- Claude：--include-partial-messages 的 text_delta；工具呼叫在 assistant 訊息的 tool_use
- Codex：沒有逐字輸出；item.started（執行指令等）與 item.completed 的 agent_message
- Antigravity：--output-format stream-json 的 step_update（text_delta、工具步驟），最後的 result 與 json 模式相同
"""

import contextlib
import contextvars
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from agoralib import executables, quota, sandbox
from agoralib.atomicfile import atomic_write_text
from agoralib.quota import find_agy

AGORA_ROOT = Path(__file__).resolve().parents[1]


def quote_path(path: str) -> str:
    """指令裡的路徑含空格時加引號（例如 C:/Users/Richard Clayd/.agora/core）"""
    return f'"{path}"' if " " in path else path


def no_space_path(path: Path) -> str:
    """不含空格的路徑（Windows 用 8.3 短路徑）：給不處理引號的地方用，例如 Antigravity 的 hook 指令"""
    text = path.as_posix()
    if " " in text and sys.platform.startswith("win"):
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(32768)
            if ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, len(buf)):
                text = Path(buf.value).as_posix()
        except (OSError, AttributeError):
            pass
    return quote_path(text)   # 仍有空格（例如停用了 8.3 名稱）時只能加引號


LEGACY_CMD = f"python {quote_path(AGORA_ROOT.as_posix() + '/agora.py')}"
SUBAGENTS_ENV = "AGORA_SUBAGENTS"   # 被 Agora 呼叫時為 "0" 表示不允許內建子代理（Antigravity 的 hook 依此擋下）
AGY_SUBAGENT_TOOLS = ("invoke_subagent", "define_subagent", "manage_subagents", "browser_subagent")
NO_SUBAGENT_NOTE = "（使用者設定：這次不要使用你內建的子代理工具（例如 spawn_agent），請自己完成。）\n\n"
DIST_NAME = "agora-cli"
NESTED_ENV = "AGORA_INVOKED"
LOCKED_ENV = "AGORA_LOCKED_COMMANDS"   # 接手方執行 agora build / check 時用的指令（分派當輪開始時的設定）
SCRUBBED_ENV = frozenset({
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "AGORA_GITHUB_APP_CONFIG",
    "AGORA_REPORT_HISTORY",
    "AGORA_REMOTE_PARTIES_CONFIG",
})
# 明確的帳務錯誤優先於額度訊號，例如 insufficient_quota。
QUOTA_ERROR = re.compile(r"quota|exhaust|rate.?limit|usage limit|\b429\b|resource_exhausted|too many requests|resets? (?:at|in)",
                         re.I)
BILLING_ERROR = re.compile(r"out of credits|\bcredits?\b|billing|payment|insufficient_quota|workspace owner",
                           re.I)
SUBSCRIPTION_ERROR = re.compile(r"subscription", re.I)
NOISE_KEYS = re.compile(r"(^|_)id$|Id$|uuid|usage|duration|cost|tokens", re.I)
AUTH_ERROR = re.compile(r"\bauth(?:entication|orization)?\s+(?:failed|failure|timed?\s*out|required)\b|"
                        r"\b(?:not logged in|not authenticated|unauthenticated|invalid[\s_-]?grant)\b|"
                        r"\b(?:missing|invalid|expired|no(?:\s+(?:available|valid))?)\s+credentials?\b|"
                        r"\bcredentials?\s+(?:(?:is|are|were|was|have|has)\s+)?(?:missing|invalid|expired|not found|unavailable|required)\b|"
                        r"\bhttp(?:/\d(?:\.\d)?)?\s+401\b|"
                        r"\bstatus(?:[\s_-]?code)?(?:\\?[\"'])?\s*[:=]?\s*401\b|"
                        r"\b401\s+unauthorized\b|"
                        r"\\?[\"']code\\?[\"']\s*:\s*401\b", re.I)
CONTEXT_LIMIT_ERROR = re.compile(
    r"\bcontext_length_exceeded\b|"
    r"\bprompt\s+is\s+too\s+long\b|"
    r"\binput\s+token\s+count\s+exceeds\s+the\s+maximum\b|"
    r"\bexceeds\s+the\s+maximum\s+number\s+of\s+tokens\b|"
    r"\b(?:exceed(?:s|ed|ing)?|limit|too\s+long)\b[^\n]{0,80}\b(?:context\s+window|maximum\s+context(?:\s+length)?)\b|"
    r"\b(?:context\s+window|maximum\s+context(?:\s+length)?)\b[^\n]{0,80}\b(?:exceed(?:s|ed|ing)?|limit|too\s+long)\b",
    re.I,
)
NETWORK_ERROR = re.compile(r"connection (?:refused|reset|timed out)|connect(?:ion)? timeout|"
                           r"failed to (?:connect|resolve)|could not resolve|name resolution|"
                           r"no such host|dns (?:error|failure)|getaddrinfo|econnrefused|enotfound|"
                           r"network (?:is unreachable|error)|connectex:|"
                           r"(?:dial tcp|https?://)[^\n]*(?:timed out|access permissions|forbidden)", re.I)


def without_telemetry(text: str) -> str:
    """Telemetry shutdown errors are ancillary, never evidence of a required connection failure."""
    return re.sub(r"(?:Failed to (?:shutdown|shut down|flush) telemetry|telemetry[^\n]*(?:shutdown|failed))[^\n]*",
                  "", text, flags=re.I)


def redact(value):
    """Sanitize diagnostics before truncation or persistence; retain event structure."""
    if isinstance(value, dict):
        return {k: "[REDACTED]" if re.search(r"authorization|cookie|token|password|secret|credential|api.?key", str(k), re.I)
                else redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if not isinstance(value, str):
        return value
    value = re.sub(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", r"\1 [REDACTED]", value)
    value = re.sub(r'''(?ix)(["']?(?:authorization|cookie|access_token|refresh_token|id_token|token|password|secret|credentials?|api[_-]?key)["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,;&]+)''',
                   r"\1[REDACTED]", value)
    value = re.sub(r"(https?://)[^\s/@]+:[^\s/@]+@", r"\1[REDACTED]@", value)
    value = re.sub(r"([?&][\w.-]+=)[^\s&#\"']+", r"\1[REDACTED]", value)
    value = re.sub(r"\b(?:sk-[\w-]{12,}|AIza[\w-]{20,}|eyJ[\w-]+\.[\w-]+\.[\w-]+)\b", "[REDACTED]", value)
    value = re.sub(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})(?![A-Za-z0-9_])",
                   "[REDACTED]", value)
    return value

HUMAN = "human"
AI_PARTIES = ("claude", "antigravity", "codex")
NAMES = {"claude": "Claude Code", "antigravity": "Antigravity", "codex": "Codex",
         HUMAN: os.getenv("AGORA_HUMAN_NAME", "Richard")}
ALIASES = {"richard": HUMAN, "user": HUMAN, "agy": "antigravity", "gemini": "antigravity", "openai": "codex"}


def _installed_here(exe: Path) -> bool:
    """exe 是目前這個 Python 以 pip install -e 安裝、指向這份程式的 agora 指令"""
    import sysconfig
    from importlib import metadata
    from urllib.parse import unquote, urlparse
    scripts = {Path(p).resolve() for p in (sysconfig.get_path("scripts"),
                                            sysconfig.get_path("scripts", f"{os.name}_user")) if p}
    if exe.resolve().parent not in scripts:
        return False
    # 從 repo 目錄執行時，setuptools 留在 repo 的 egg-info 也會被找到，所以逐一檢查有安裝紀錄的那份
    for dist in metadata.distributions():
        if (dist.metadata["Name"] or "").lower() != DIST_NAME:
            continue
        try:
            direct = json.loads(dist.read_text("direct_url.json") or "{}")
        except json.JSONDecodeError:
            continue
        if not (direct.get("dir_info") or {}).get("editable"):
            continue   # 一般安裝是複製一份，不一定是這份程式的版本
        url = urlparse(direct.get("url", ""))
        path = unquote(url.path)
        if re.match(r"^/[A-Za-z]:", path):   # file:///D:/github/agora
            path = path[1:]
        if url.scheme == "file" and Path(path).resolve() == AGORA_ROOT:
            return True
    return False


_CMD = None


def find_agora(workspace: Optional[Path] = None) -> Optional[Path]:
    dirs = (workspace,) if workspace is not None else ()
    return executables.resolve_trusted_executable("agora", executables.excluded_roots(*dirs))


def agora_cmd() -> str:
    """給 AI 執行的 Agora 指令（Antigravity 的權限是完整比對，所以要固定）：
    已用 pip install -e 安裝、指向這份程式時為 agora，否則為 python <路徑>/agora.py"""
    global _CMD
    if _CMD is None:
        exe = find_agora()
        _CMD = "agora" if exe and _installed_here(exe) else LEGACY_CMD
    return _CMD


def canonical(name: str) -> str:
    name = name.strip().lower()
    return ALIASES.get(name, name)


def error_kind(result, *texts: str) -> Optional[str]:
    """失敗的種類：auth、billing、context_limit、quota、network 或 None（原因未明）。
    只比對錯誤訊息，略過 result 裡的 ID、用量、耗時等欄位（UUID 與數字常剛好含 429）"""
    def strip(x):
        if isinstance(x, dict):
            return {k: strip(v) for k, v in x.items() if not NOISE_KEYS.search(str(k))}
        if isinstance(x, list):
            return [strip(v) for v in x]
        if isinstance(x, str):
            return without_telemetry(x)
        return x
    text = "\n".join([json.dumps(strip(result), ensure_ascii=False) if result is not None else "",
                       *(without_telemetry(t) for t in texts)])
    # Authentication evidence takes precedence over ancillary warnings and quota-looking IDs.
    if AUTH_ERROR.search(text):
        return "auth"
    if BILLING_ERROR.search(text):
        return "billing"
    if CONTEXT_LIMIT_ERROR.search(text):
        return "context_limit"
    if QUOTA_ERROR.search(text):
        return "quota"
    # 額度錯誤也可能附帶升級訂閱的建議。
    if SUBSCRIPTION_ERROR.search(text):
        return "billing"
    if NETWORK_ERROR.search(text):
        return "network"
    return None


def quota_error(result, *texts: str) -> bool:
    return error_kind(result, *texts) == "quota"


class CallError(RuntimeError):
    def __init__(self, message: str, quota_exhausted: bool = False, denied: bool = False,
                 session_id: Optional[str] = None, denials: Optional[list] = None, blocked: bool = False,
                 kind: Optional[str] = None, diagnostics: Optional[dict] = None):
        super().__init__(message)
        self.kind = kind
        self.diagnostics = diagnostics or {}
        self.quota_exhausted = quota_exhausted   # 速率或週期額度用盡：等重置後再試
        self.blocked = blocked                   # 帳務或權限問題（例如 workspace 沒有 credits）：要人處理，不重試
        # 被權限拒絕的工具呼叫 [{"action": 種類, "target": 網址、指令、路徑或 None}]（agy 非互動模式會因此整輪中斷）
        self.denials = denials or ([{"action": "unknown", "target": None}] if denied else [])
        self.denied = bool(self.denials)
        self.session_id = session_id  # 失敗的那段對話，重試時可以接續


def call_error(message: str, result, *texts: str, **kwargs) -> CallError:
    """依錯誤訊息分類的 CallError"""
    kind = error_kind(result, *texts)
    return CallError(message, quota_exhausted=kind == "quota", blocked=kind in ("billing", "auth"), kind=kind, **kwargs)


# ───────────────────────── 被拒的工具呼叫 ─────────────────────────

CLAUDE_TOOL_ACTIONS = {"Bash": "command", "WebFetch": "read_url", "WebSearch": "web_search", "Read": "read_file",
                       "Edit": "write_file", "Write": "write_file", "MultiEdit": "write_file", "NotebookEdit": "write_file"}
TOOL_KEYS = ("file_path", "path", "Path", "AbsolutePath", "TargetFile", "notebook_path", "command", "CommandLine",
             "pattern", "Query", "query", "url", "Url", "SearchPath")
AGY_ACTION_ALIASES = {
    "command": ("run_command",),
}
_AGY_NON_TOOL_STEPS = {"agent_response", "subagent", "thinking", "thought", "user_input", "user_message", "system"}
_AGY_DENIED_STATES = {"DENIED", "REJECTED", "ERROR", "FAILED", "CANCELLED", "CANCELED"}
_AGY_PENDING_STATES = {"PENDING", "WAITING", "AWAITING_APPROVAL", "REQUIRES_APPROVAL"}
_AGY_COMPLETED_STATES = {"COMPLETE", "COMPLETED", "SUCCESS", "SUCCEEDED", "DONE"}


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _build_agy_alias_groups() -> Dict[str, set]:
    groups: Dict[str, set] = {}
    for canonical_action, aliases in AGY_ACTION_ALIASES.items():
        members = {_norm(canonical_action), *(_norm(a) for a in aliases)} - {""}
        for member in members:
            groups.setdefault(member, set()).update(members)
    return groups


_AGY_ALIAS_GROUPS = _build_agy_alias_groups()


def _agy_action_names(*raw_names: Optional[str]) -> set:
    names = {_norm(n) for n in raw_names if n} - {""}
    expanded = set(names)
    for n in names:
        expanded.update(_AGY_ALIAS_GROUPS.get(n, ()))
    return expanded


def _param_value(params: dict, keys: tuple = TOOL_KEYS) -> str:
    if not isinstance(params, dict) or not params:
        return ""
    lower = {}
    for k, v in params.items():
        if isinstance(k, str) and v and str(v).strip():
            lower.setdefault(k.lower(), v)
    for k in keys:
        if k in params and params[k] and str(params[k]).strip():
            return str(params[k])
        lk = k.lower()
        if lk in lower:
            return str(lower[lk])
    return ""


def tool_target(params: dict, keys: tuple = TOOL_KEYS) -> Optional[str]:
    value = " ".join(_param_value(params, keys).split())
    return (value[:200] + ("…" if len(value) > 200 else "")) or None


def _extract_agy_step_params(step: dict) -> dict:
    """從 step_update 取出工具參數 dict；支援巢狀 parameters/arguments/args/input 或直接掛載的欄位。"""
    tool_info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
    for container in (tool_info, step):
        for field in ("parameters", "arguments", "args", "input"):
            raw = container.get(field)
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except json.JSONDecodeError:
                    raw = None
            if isinstance(raw, dict) and raw:
                return raw
    keys = ("target", *TOOL_KEYS)
    for container in (tool_info, step):
        if container and tool_target(container, keys):
            return container
    return {}


def collect_agy_step(steps: list, e: dict):
    """從 Antigravity 串流事件收集工具步驟（含狀態與 step_id），供被拒時推定目標。"""
    if not isinstance(e, dict) or e.get("event") != "step_update":
        return
    step = e.get("step_update")
    if not isinstance(step, dict):
        return
    step_type = str(step.get("step_type") or "").lower()
    if step_type in _AGY_NON_TOOL_STEPS:
        return
    tool_info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
    name = (step.get("tool_name") or tool_info.get("tool_name") or tool_info.get("name")
            or step.get("name") or step.get("action") or step.get("display_name") or "")
    params = _extract_agy_step_params(step)
    if step_type != "tool" and not (name and (tool_info or params)):
        return
    state = str(step.get("state") or tool_info.get("state") or "").upper()
    step_id = None
    for candidate in (
        step.get("step_id"),
        step.get("id"),
        step.get("step_index"),
        tool_info.get("step_id"),
        tool_info.get("id"),
        tool_info.get("step_index"),
    ):
        if candidate not in (None, ""):
            step_id = candidate
            break
    if not name and not params and step_id in (None, ""):
        return
    steps.append({
        "name": str(name),
        "params": params,
        "state": state,
        "step_id": str(step_id) if step_id not in (None, "") else None,
    })


def _collapse_agy_steps(steps: list) -> list:
    collapsed = []
    by_id: Dict[str, dict] = {}
    for raw in steps or []:
        if isinstance(raw, dict):
            sid = raw.get("step_id")
            entry = {
                "name": str(raw.get("name") or raw.get("tool_name") or ""),
                "params": raw.get("params") if isinstance(raw.get("params"), dict) else {},
                "state": str(raw.get("state") or "").upper(),
                "step_id": str(sid) if sid not in (None, "") else None,
            }
        elif isinstance(raw, (tuple, list)) and len(raw) == 2:
            entry = {
                "name": str(raw[0] or ""),
                "params": raw[1] if isinstance(raw[1], dict) else {},
                "state": "",
                "step_id": None,
            }
        elif isinstance(raw, (tuple, list)) and len(raw) >= 3:
            entry = {
                "name": str(raw[1] or ""),
                "params": raw[2] if isinstance(raw[2], dict) else {},
                "state": str(raw[0] or "").upper(),
                "step_id": None,
            }
        else:
            continue
        sid = entry["step_id"]
        if sid and sid in by_id:
            prev = by_id[sid]
            if entry["name"]:
                prev["name"] = entry["name"]
            if entry["params"]:
                prev["params"] = entry["params"]
            if entry["state"]:
                prev["state"] = entry["state"]
        else:
            collapsed.append(entry)
            if sid:
                by_id[sid] = entry
    return collapsed


def _infer_agy_target(d: dict, collapsed_steps: list, keys: tuple, peer_inferred_count: int) -> Optional[str]:
    denial_step_id = d.get("step_id") or d.get("id")
    if denial_step_id not in (None, ""):
        sid = str(denial_step_id)
        for s in reversed(collapsed_steps):
            if s["step_id"] == sid:
                target = tool_target(redact(s["params"]), keys)
                if target:
                    return target
    names = _agy_action_names(d.get("action"), d.get("display_name"))
    if not names:
        return None
    candidates = []
    for s in collapsed_steps:
        if _norm(s["name"]) not in names or s["state"] in _AGY_COMPLETED_STATES:
            continue
        target = tool_target(redact(s["params"]), keys)
        if target:
            candidates.append((s, target))
    if not candidates:
        return None
    for tier_states in (_AGY_DENIED_STATES, _AGY_PENDING_STATES):
        tier = [(s, t) for s, t in candidates if s["state"] in tier_states]
        if tier:
            targets = {t for _, t in tier}
            return next(iter(targets)) if len(targets) == 1 and peer_inferred_count == 1 else None
    if peer_inferred_count > 1:
        return None
    id_targets = {t for s, t in candidates if s["step_id"]}
    if len(id_targets) > 1:
        return None
    return candidates[-1][1]


def agy_denials(denied: list, steps: list) -> list:
    """優先採用拒絕事件明示的目標，否則在無歧義時從同名／別名工具步驟推定。"""
    keys = ("target", *TOOL_KEYS)
    collapsed = _collapse_agy_steps(steps)
    entries = []
    unexplicit_names = []
    for d in denied or []:
        if not isinstance(d, dict):
            continue
        fields = redact(d)
        target = tool_target(fields, keys) or tool_target(fields.get("parameters"), keys)
        names = frozenset(_agy_action_names(d.get("action"), d.get("display_name")))
        if not target and names:
            unexplicit_names.append(names)
        entries.append((d, fields, target, names))
    out = []
    for d, fields, target, names in entries:
        inferred = False
        if not target:
            peer_count = sum(1 for other in unexplicit_names if other & names) if names else 0
            target = _infer_agy_target(d, collapsed, keys, peer_count)
            inferred = bool(target)
        out.append({"action": fields.get("action") or fields.get("display_name") or "unknown",
                    "target": f"推定目標：{target}" if inferred else target,
                    "target_inferred": inferred})
    return out


def claude_denials(denials: list) -> list:
    out = []
    for d in denials or []:
        if not isinstance(d, dict):
            continue
        name = d.get("tool_name") or "unknown"
        action = "mcp" if name.startswith("mcp__") else CLAUDE_TOOL_ACTIONS.get(name, name)
        out.append({"action": action, "target": name if action == "mcp" else tool_target(d.get("tool_input") or {})})
    return out


# ───────────────────────── 進行中的回覆 ─────────────────────────

class Live:
    """回覆進行中的內容：各 CLI 串流事件裡的文字與工具動作。

    每次整份覆寫 path（不追加，避免重複）；工具動作同時印到 stderr（終端與 VSCode 的進度通知會看到）。
    完成或失敗時由呼叫者 close() 刪除，正式內容只寫進逐字稿一次；被強制停止時由 stop 指令清掉。"""

    def __init__(self, path: Optional[Path], title: str, workspace: Path):
        self.path, self.title, self.workspace = path, title, workspace
        self.text, self.actions, self.written = "", [], 0.0
        self.write(force=True)

    def add_text(self, delta: str):
        if delta:
            self.text += delta
            self.write()

    def add_action(self, desc: str):
        self.actions.append(desc)
        print(f"  · {self.title}：{desc}", file=sys.stderr, flush=True)
        self.write(force=True)

    def write(self, force: bool = False):
        if not self.path or (not force and time.time() - self.written < 1):
            return
        self.written = time.time()
        body = (f"# {self.title} 回覆中…\n\n> 進行中的內容，完成後才會寫進逐字稿；中途停止的回覆不會寫入。\n\n"
                + "".join(f"- {a}\n" for a in self.actions[-30:]) + ("\n" if self.actions else "") + self.text)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.path, body)
        except OSError:
            pass   # 預覽寫入失敗時，保留既有內容並等待下一次更新

    def close(self):
        if self.path:
            for p in (self.path, self.path.with_name(self.path.name + ".tmp")):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass


def describe_tool(name: str, params: dict, workspace: Path) -> str:
    value = _param_value(params, TOOL_KEYS)
    try:
        value = Path(value).resolve().relative_to(workspace.resolve()).as_posix() if Path(value).is_absolute() else value
    except (ValueError, OSError):
        pass
    value = " ".join(value.split())
    return f"{name} {value[:100] + ('…' if len(value) > 100 else '')}".strip()


class _RunTimeout(subprocess.TimeoutExpired):
    def __str__(self):
        detail = super().__str__()
        return detail + (f"\n{self.stderr[-1500:]}" if self.stderr else "")


class _RunEvents(list):
    """Keep the runner's two-value API while preserving exit code and measured wall time."""
    exit_code = None
    elapsed_seconds = None


def _elapsed_seconds(events, started: float) -> float:
    """優先採用 _run 實測的子程序 wall time；測試 mock _run 未附帶時退回呼叫端量測。"""
    elapsed = getattr(events, "elapsed_seconds", None)
    if not isinstance(elapsed, bool) and isinstance(elapsed, (int, float)) and elapsed >= 0:
        return float(elapsed)
    return max(0.0, time.monotonic() - started)


class _AgyTimeout(subprocess.TimeoutExpired):
    """Preserve TimeoutExpired for callers while displaying only sanitized diagnostics."""
    def __init__(self, failure: CallError, timeout):
        super().__init__("agy", timeout, stderr=failure.diagnostics.get("stderr_summary"))
        self.diagnostics = failure.diagnostics
        self.kind = failure.kind
        self.message = str(failure)

    def __str__(self):
        return self.message


_ENV_CALL_CONTEXT: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("_ENV_CALL_CONTEXT", default=None)


def build_subprocess_env(
    base_env: Optional[Dict[str, str]] = None,
    extra_env: Optional[dict] = None,
    passthrough: Optional[Iterable[str]] = None,
) -> Tuple[Dict[str, str], List[str]]:
    """建立 CLI 子程序環境並依 SCRUBBED_ENV 移除機密變數（不分大小寫）；回傳 (env, 已移除鍵名清單)。"""
    env = dict(os.environ if base_env is None else base_env)
    if (extra_env or {}).get("AGORA_WORKTREE"):
        env.pop("PYTHONPATH", None)
        env.pop("PYTHONHOME", None)
    env.pop("AGORA_JOB", None)   # AI 執行的 agora 指令（quota、check）不是背景討論程序
    env.pop(LOCKED_ENV, None)    # 只有接手工作時由呼叫端明確帶入
    env.update(extra_env or {})
    env[NESTED_ENV] = "1"

    allowed_folded = {
        item.strip().casefold()
        for item in (passthrough or ())
        if isinstance(item, str) and item.strip()
    }
    scrubbed_folded = {item.casefold() for item in SCRUBBED_ENV} - allowed_folded
    removed: List[str] = []
    for key in list(env.keys()):
        if key.casefold() in scrubbed_folded:
            env.pop(key, None)
            removed.append(key)
    removed.sort(key=str.casefold)
    return env, removed


def _resolve_env_passthrough(workspace: Path, party: str, opts: Optional[dict]) -> List[str]:
    from agoralib import config

    if isinstance(opts, dict) and "env_passthrough" in opts and opts["env_passthrough"] is not None:
        return config.env_passthrough_setting(opts["env_passthrough"])
    control_root = config.resolve_control_root(workspace)
    settings = config.party_settings(control_root)
    return list((settings.get(party) or {}).get("env_passthrough") or ())


def _record_env_diagnostics(
    party: str,
    removed_keys: List[str],
    workspace: Path,
    scratch: Optional[Path],
    opts: Optional[dict] = None,
) -> None:
    """僅記錄被移除的環境變數鍵名（絕不寫出值）至診斷與進度紀錄。"""
    if not removed_keys:
        return
    if isinstance(opts, dict) and isinstance(opts.get("_stats"), dict):
        opts["_stats"]["scrubbed_env"] = list(removed_keys)
    if scratch is None:
        return
    try:
        if scratch.resolve() == workspace.resolve():
            return
        scratch.mkdir(parents=True, exist_ok=True)
        keys_text = ", ".join(f"`{key}`" for key in removed_keys)
        with (scratch / "progress.md").open("a", encoding="utf-8") as record:
            record.write(
                f"\n## {time.strftime('%Y-%m-%d %H:%M:%S')} · Agora：環境變數過濾診斷\n\n"
                f"已從 {NAMES.get(party, party)} 子程序環境移除敏感變數（僅列鍵名，不含值）：{keys_text}\n"
            )
    except OSError:
        pass


@contextlib.contextmanager
def _env_call_context(party: str, workspace: Path, scratch: Optional[Path], opts: Optional[dict]):
    passthrough = _resolve_env_passthrough(workspace, party, opts)
    token = _ENV_CALL_CONTEXT.set({
        "passthrough": passthrough,
        "on_scrubbed": lambda keys: _record_env_diagnostics(party, keys, workspace, scratch, opts),
    })
    try:
        yield
    finally:
        _ENV_CALL_CONTEXT.reset(token)


def _run(cmd: list, workspace: Path, stdin_text: Optional[str], timeout: int,
         on_event: Optional[Callable[[dict], None]] = None, extra_env: Optional[dict] = None,
         env_passthrough: Optional[Iterable[str]] = None,
         on_scrubbed_env: Optional[Callable[[List[str]], None]] = None) -> Tuple[list, str]:
    """執行 CLI，逐行解析 JSON 事件（on_event 即時處理）；逾時會終止整棵程序樹"""
    ctx = _ENV_CALL_CONTEXT.get()
    effective_passthrough = env_passthrough if env_passthrough is not None else (ctx.get("passthrough") if ctx else ())
    env, removed_keys = build_subprocess_env(os.environ, extra_env=extra_env, passthrough=effective_passthrough)
    if removed_keys:
        callback = on_scrubbed_env if on_scrubbed_env is not None else (ctx.get("on_scrubbed") if ctx else None)
        if callback is not None:
            callback(removed_keys)
    if not cmd or not cmd[0]:
        raise CallError("找不到要執行的 CLI 指令")
    started = time.monotonic()
    try:
        proc = subprocess.Popen(cmd, cwd=workspace, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=env,
                                **quota.NO_WINDOW)
    except FileNotFoundError as exc:
        raise CallError(f"找不到 CLI 執行檔：{cmd[0]}（{exc}）") from exc
    import queue
    from agoralib.jobs import kill_tree

    errors: list = []
    output = queue.Queue()

    def feed():
        try:
            proc.stdin.write(stdin_text or "")
            proc.stdin.close()
        except OSError:
            pass

    def read_stdout():
        try:
            for line in proc.stdout:
                output.put(line)
        finally:
            proc.stdout.close()
            output.put(None)

    def read_stderr():
        try:
            for line in proc.stderr:
                errors.append(line)
        finally:
            proc.stderr.close()

    workers = [threading.Thread(target=feed, daemon=True),
               threading.Thread(target=read_stderr, daemon=True),
               threading.Thread(target=read_stdout, daemon=True)]
    for w in workers:
        w.start()
    events, lines, diagnostics = [], [], []
    deadline = time.monotonic() + max(0, timeout + 60)
    stdout_done, expired = False, False
    try:
        while not (stdout_done and not workers[1].is_alive() and proc.poll() is not None):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                expired = True
                break
            try:
                line = output.get(timeout=min(remaining, 0.1))
            except queue.Empty:
                continue
            if line is None:
                stdout_done = True
                continue
            lines.append(line)
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            events.append(event)
            if on_event:
                try:
                    on_event(event)
                except Exception:
                    pass   # 即時顯示只是輔助，出錯不影響回覆
    finally:
        if expired or proc.poll() is None:
            detail = kill_tree(proc.pid, proc)
            if detail:
                diagnostics.append(detail)
        # 孫程序若仍握著 pipe，只限時等 reader；不可從這裡 close 取得它持有的鎖。
        cleanup_deadline = time.monotonic() + 2
        for w in workers:
            w.join(timeout=max(0, cleanup_deadline - time.monotonic()))
        try:
            proc.wait(timeout=max(0, cleanup_deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            diagnostics.append("終止失敗：根程序仍未結束")
        if any(w.is_alive() for w in workers):
            diagnostics.append("終止失敗：輸入／輸出仍被程序占用，已停止等待")
    elapsed = max(0.0, time.monotonic() - started)
    stdout = "".join(lines)
    stderr = "".join(errors) + ("\n" + "\n".join(diagnostics) if diagnostics else "")
    if expired:
        raise _RunTimeout(cmd, timeout + 60, output=stdout, stderr=stderr)
    if not events:
        try:
            events = [json.loads(stdout)]
        except json.JSONDecodeError:
            detail = f"(exit={proc.returncode})\n{stdout[-1500:]}\n{stderr[-1500:]}"
            error = call_error(f"無法解析輸出 {detail}", None, detail)
            error.diagnostics = {"exit_code": proc.returncode, "stderr": stderr, "output": stdout}
            raise error
    events = _RunEvents(events)
    events.exit_code = proc.returncode
    events.elapsed_seconds = elapsed
    return events, stderr


class _CallStats:
    """每次呼叫的旁路統計；只接受 CLI 證據，不以請求設定冒充觀測值。

    Claude 的 input 不含 cache read/creation；Codex 的 cached input 已包含在 input。
    Antigravity 未宣告快取口徑時不推算 total。最終 usage 取代部分 usage，不能再相加。
    includes_subagents 只接受明確回報，不能從是否看到子代理事件推測。
    """

    def __init__(self, opts: dict, party: str, resumed: Optional[bool] = None):
        target = opts.get("_stats")
        self.data = target if isinstance(target, dict) else {}
        self.party = party
        self.resumed = resumed
        self.agents = {}
        self.messages = {}
        self.message_id = None
        self.data.update(dict.fromkeys(("model", "input_tokens", "output_tokens", "cached_tokens",
                                        "total_tokens", "cached_in_input", "includes_subagents",
                                        "usage_source", "subagents", "wall_seconds",
                                        "provider_duration_seconds", "session_id")))
        self.data["token_scope"] = "unknown"
        self.data["complete"] = False

    @staticmethod
    def number(value):
        return value if type(value) is int and value >= 0 else None

    @staticmethod
    def duration(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value) if value >= 0 else None

    def set_wall_seconds(self, value):
        seconds = self.duration(value)
        if seconds is not None:
            self.data["wall_seconds"] = seconds

    def _resolve_token_scope(self) -> str:
        """有依據時才標 per_call；Antigravity 接續對話標 cumulative；無法判定標 unknown。"""
        if self.party in ("claude", "codex"):
            # Claude（result.usage / message usage）與 Codex（turn.completed / turn.failed）皆回報單輪用量。
            return "per_call"
        if self.party == "antigravity":
            # Antigravity 接續對話（--conversation）時回報整段對話累積值；新對話第一輪可視為單輪。
            if self.resumed is True:
                return "cumulative"
            if self.resumed is False:
                return "per_call"
        return "unknown"

    def model(self, obj):
        model = obj.get("model")
        if isinstance(model, str) and model:
            self.data["model"] = model

    def usage(self, raw, source, final=False):
        if self.data["complete"] and not final:
            return
        if not isinstance(raw, dict) or not raw:
            return
        values = {k: self.number(raw.get(k)) for k in
                  ("input_tokens", "output_tokens", "cached_tokens", "total_tokens")}
        cached_in_input = {"claude": False, "codex": True}.get(self.party)
        if type(raw.get("cached_in_input")) is bool:
            cached_in_input = raw["cached_in_input"]
        if self.party == "claude":
            cache = [self.number(raw.get(k)) for k in ("cache_read_input_tokens", "cache_creation_input_tokens")]
            if any(v is not None for v in cache):
                values["cached_tokens"] = sum(v for v in cache if v is not None)
        elif self.party == "codex" and "cached_input_tokens" in raw:
            values["cached_tokens"] = self.number(raw["cached_input_tokens"])
        if not any(v is not None for v in values.values()):
            return
        if values["total_tokens"] is None and all(values[k] is not None for k in ("input_tokens", "output_tokens")):
            if cached_in_input is True or values["cached_tokens"] == 0:
                values["total_tokens"] = values["input_tokens"] + values["output_tokens"]
            elif cached_in_input is False and values["cached_tokens"] is not None:
                values["total_tokens"] = values["input_tokens"] + values["output_tokens"] + values["cached_tokens"]
        includes = raw.get("includes_subagents")
        self.data.update(values, cached_in_input=cached_in_input,
                         includes_subagents=includes if type(includes) is bool else None,
                         usage_source=source, token_scope=self._resolve_token_scope(), complete=final)

    def observable(self):
        if self.data["subagents"] is None:
            self.data["subagents"] = {"started": 0, "completed": 0, "failed": 0, "ids": []}

    def agent(self, ident, state):
        self.observable()
        if not isinstance(ident, (str, int)) or isinstance(ident, bool) or ident == "":
            return   # 沒有穩定 ID 時不猜測次數
        ident = str(ident)
        states = self.agents.setdefault(ident, set())
        stats = self.data["subagents"]
        if ident not in stats["ids"]:
            stats["ids"].append(ident)
        if state not in states:
            states.add(state)
            stats[state] += 1

    def claude_usage(self, message, source):
        self.model(message)
        ident = message.get("id") or self.message_id
        raw = message.get("usage")
        if not isinstance(raw, dict) or not raw:
            return
        if not ident:
            self.usage(raw, source)
            return
        self.messages.setdefault(ident, {}).update(raw)
        # message_start / message_delta / assistant 會重複報同一則訊息；按 ID 合併後才加總。
        keys = set().union(*(m.keys() for m in self.messages.values()))
        total = {}
        for key in keys:
            values = [self.number(m.get(key)) for m in self.messages.values()]
            if all(v is not None for v in values):
                total[key] = sum(values)
        self.usage(total, source)

    def claude(self, e):
        kind = e.get("type")
        if kind == "system" and e.get("subtype") == "init":
            self.model(e)
            if isinstance(e.get("tools"), list):
                self.observable()
        elif kind == "result":
            self.model(e)
            models = e.get("modelUsage")
            if self.data["model"] is None and isinstance(models, dict) and len(models) == 1:
                self.model({"model": next(iter(models))})
            ms = self.duration(e.get("duration_ms"))
            if ms is not None:
                self.data["provider_duration_seconds"] = ms / 1000.0
            if isinstance(e.get("session_id"), str) and e["session_id"]:
                self.data["session_id"] = e["session_id"]
            self.usage(e.get("usage"), "claude:result.usage", True)
        elif kind == "stream_event":
            event = e.get("event") or {}
            if event.get("type") == "message_start" and not e.get("parent_tool_use_id"):
                message = event.get("message") or {}
                self.message_id = message.get("id")
                self.claude_usage(message, "claude:message_start.usage")
            elif event.get("type") == "message_delta" and not e.get("parent_tool_use_id"):
                self.claude_usage(event, "claude:message_delta.usage")
            elif event.get("type") == "content_block_start":
                self.claude_blocks([event.get("content_block") or {}])
        elif kind in ("assistant", "user"):
            message = e.get("message") or {}
            if kind == "assistant" and not e.get("parent_tool_use_id"):
                self.claude_usage(message, "claude:assistant.usage")
            # 非同步 Task 的 tool_result 只是啟動確認，並不代表子代理完成。
            result = e.get("tool_use_result") or {}
            background = isinstance(result, dict) and result.get("isAsync")
            self.claude_blocks(message.get("content"), background)

    def claude_blocks(self, blocks, background=False):
        if not isinstance(blocks, list):
            return
        self.observable()
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") in ("Task", "Agent"):
                self.agent(block.get("id"), "started")
            elif block.get("type") == "tool_result" and str(block.get("tool_use_id")) in self.agents:
                if block.get("is_error"):
                    self.agent(block["tool_use_id"], "failed")
                elif not background:
                    self.agent(block["tool_use_id"], "completed")

    def antigravity(self, e):
        kind = e.get("event")
        if kind == "result":
            result = e.get("result") or {}
            self.model(result)
            dur = self.duration(result.get("duration_seconds"))
            if dur is not None:
                self.data["provider_duration_seconds"] = dur
            if isinstance(result.get("conversation_id"), str) and result["conversation_id"]:
                self.data["session_id"] = result["conversation_id"]
            self.usage(result.get("usage"), "antigravity:result.usage", True)
        elif kind == "step_update":
            step = e.get("step_update") or {}
            self.observable()
            if step.get("step_type") == "subagent":
                ident = step.get("subagent_id") or step.get("step_id") or step.get("id")
                state = step.get("state")
                if state in ("ACTIVE", "RUNNING"):
                    self.agent(ident, "started")
                elif state in ("COMPLETE", "COMPLETED", "SUCCESS", "DONE"):
                    self.agent(ident, "completed")
                elif state in ("ERROR", "FAILED"):
                    self.agent(ident, "failed")
            else:
                self.model(step)
                self.usage(step.get("usage"), "antigravity:step_update.usage")
        elif kind == "init":
            self.model(e)

    def codex(self, e):
        kind = e.get("type")
        if kind == "thread.started" and isinstance(e.get("thread_id"), str) and e["thread_id"]:
            self.data["session_id"] = e["thread_id"]
        if kind in ("thread.started", "turn.started", "turn.completed", "turn.failed"):
            self.model(e)
            self.usage(e.get("usage"), "codex:" + kind, kind in ("turn.completed", "turn.failed"))
        if kind not in ("item.started", "item.updated", "item.completed"):
            return
        item = e.get("item") or {}
        self.observable()
        if item.get("type") != "collab_tool_call":
            return
        # item.completed 是工具呼叫完成，不是子代理完成；只有 spawn 成功才計啟動。
        states = item.get("agents_states") or {}
        if not isinstance(states, dict):
            states = {}
        if item.get("tool") == "spawn_agent" and item.get("status") == "completed":
            for ident in item.get("receiver_thread_ids") or []:
                self.agent(ident, "started")
        for ident, value in states.items():
            status = value.get("status") if isinstance(value, dict) else value
            if status == "completed":
                self.agent(ident, "completed")
            elif status in ("errored", "failed"):
                self.agent(ident, "failed")

    def event(self, e):
        if isinstance(self.data, dict) and isinstance(e, dict):
            getattr(self, self.party)(e)


# ───────────────────────── Antigravity ─────────────────────────

def antigravity_event(live: Live, e: dict):
    if e.get("event") != "step_update":
        return
    step = e.get("step_update") or {}
    if step.get("step_type") == "agent_response":
        live.add_text(step.get("text_delta") or "")
    elif step.get("step_type") == "subagent" and step.get("state") in ("ACTIVE", "ERROR"):
        live.add_action(f"子代理 {step.get('tool_name') or ''}{'（被擋下）' if step.get('state') == 'ERROR' else ''}".strip())
    elif step.get("step_type") == "tool" and step.get("state") == "ACTIVE":
        live.add_action(describe_tool(step.get("tool_name") or "tool",
                                      (step.get("tool_info") or {}).get("parameters") or {}, live.workspace))


# Antigravity 的連線中斷過一次後（CLI 會自己重試並完成回覆），同一個 conversation 之後每輪都回報
# status ERROR＋"The stream was interrupted…"，回覆卻是完整的（實測 2026-11-10）。這種情況接受回覆並標示，
# 其他 ERROR、空白回覆、有工具被拒的情況照舊判失敗（保留被拒的處理）。非空回覆不能證明完整，所以每輪都標示。
STREAM_INTERRUPTED = "⚠️ CLI 回報串流中斷（連線中斷，原因待查），回覆可能不完整"


def stream_interrupted(result: dict, reply: str) -> bool:
    return (result.get("status") == "ERROR" and "stream was interrupted" in str(result.get("error") or "").lower()
            and bool(reply) and not result.get("denied_actions"))


@lru_cache(maxsize=8)
def agy_version(executable: str) -> str:
    """Local version query only, cached per executable; never send an online prompt probe."""
    try:
        proc = subprocess.run([executable, "--version"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=3, **quota.NO_WINDOW)
        return (redact(proc.stdout.strip())[:200] or "未知") if proc.returncode == 0 else "未知"
    except (OSError, subprocess.TimeoutExpired):
        return "未知"


AGY_ADVICE = {
    "auth": "在一般終端執行 agy 重新登入後，執行 agora quota --unblock antigravity 解除標記再試。",
    "network": "請檢查必要服務的 DNS、代理伺服器與防火牆連線；telemetry 警告不代表必要服務被擋。",
    "timeout": "呼叫已逾時；可用 AGORA_TIMEOUT 調高逾時上限，或縮小要它讀取的範圍（也請檢查 agy 是否能在一般終端回覆及必要連線）。",
    "denied": "請核對被拒工具、工作區與 --add-dir／--mode 權限；推定目標不是確證。",
    "unknown": "原因未明；請依下列診斷在一般終端查證，勿重複送出等價請求。",
    "quota": "請等額度重置或改用其他可用的 AI。",
    "billing": "請檢查帳務或訂閱權限，處理後再解除無法使用標記。",
    "context_limit": "輸入超過模型上限（多半是讀入大檔／PDF 或重試累積），請縮小範圍、PDF 指定頁碼／章節後開新對話再試，勿接續同一 session 重送。",
}


def _is_agy_print_timeout(stderr: str, result_error=None) -> bool:
    """辨識 agy 的結構化 print timeout（AGY_ERROR JSON 或退回比對 print timeout 字樣）。"""
    combined = "\n".join(part for part in (str(result_error or ""), stderr or "") if part)
    for line in combined.splitlines():
        if "AGY_ERROR:" not in line:
            continue
        raw_json = line.split("AGY_ERROR:", 1)[1].strip()
        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and (
            payload.get("reason") == "print_timeout"
            or payload.get("status") == "DEADLINE_EXCEEDED"
        ):
            return True
    return bool(re.search(r"\bprint\s+timeout\b", combined, re.I))


def agy_failure(result: dict, stderr: str, cmd: list, workspace: Path, scratch: Path,
                steps: list, exit_code=None, kind=None,
                timeout_seconds: Optional[int] = None, partial_chars: int = 0) -> CallError:
    denials = agy_denials(result.get("denied_actions"), steps)
    kind = (error_kind({"error": result.get("error")}, stderr)
            or kind
            or ("timeout" if _is_agy_print_timeout(stderr, result.get("error")) else None)
            or ("denied" if denials else "unknown"))
    diagnostics = redact({
        "kind": kind, "agy_version": agy_version(cmd[0]), "exit_code": exit_code,
        "result_error": result.get("error"), "stderr_summary": redact(stderr)[-2000:],
        "denied_actions": result.get("denied_actions") or [], "denials": denials,
        "cwd": str(workspace),
        "args": {flag: [cmd[i + 1] for i, arg in enumerate(cmd[:-1]) if arg == flag]
                 for flag in ("--add-dir", "--mode")},
    })
    if partial_chars > 0:
        diagnostics["partial"] = True
        diagnostics["partial_chars"] = partial_chars
    if kind == "auth":
        if sandbox.is_codex_sandbox():
            diagnostics["sandbox_note"] = sandbox.AUTH_NOTE
        evidence = without_telemetry(str(result.get("error") or "") + "\n" + stderr)
        diagnostics["auth_cause"] = ("原因未明（驗證失敗或逾時，CLI 未區分）" if re.search(r"failed or timed out", evidence, re.I)
                                     else "沒有可用憑證" if re.search(r"(?:no|missing|invalid|expired).*credentials?|credentials?.*(?:missing|invalid|expired|not found|unavailable)", evidence, re.I)
                                     else "驗證逾時" if re.search(r"timed?\s*out", evidence, re.I)
                                     else "驗證失敗，原因未明")
    if "telemetry" in stderr.lower() and stderr != without_telemetry(stderr):
        diagnostics["telemetry_note"] = "telemetry 關閉失敗僅作附註，無法證明必要網路被擋"
    # Keep the event structure, including original denied_actions (with secrets masked),
    # in the existing per-task progress record rather than relocating any handoff files.
    body = json.dumps(diagnostics, ensure_ascii=False, indent=2)
    try:
        if scratch.resolve() == workspace.resolve():
            raise OSError("暫存目錄與工作區相同，未寫入根目錄；診斷保留於例外物件")
        with (scratch / "progress.md").open("a", encoding="utf-8") as record:
            record.write(f"\n## {time.strftime('%Y-%m-%d %H:%M:%S')} · Agora：Antigravity 呼叫診斷\n\n```json\n{body}\n```\n")
    except OSError as exc:
        diagnostics["record_error"] = redact(str(exc))
    advice = AGY_ADVICE[kind]
    if kind == "timeout" and isinstance(timeout_seconds, int) and timeout_seconds > 0:
        if timeout_seconds >= 60 and timeout_seconds % 60 == 0:
            limit_text = f"{timeout_seconds // 60} 分鐘"
        elif timeout_seconds >= 60:
            limit_text = f"{timeout_seconds} 秒（約 {timeout_seconds // 60} 分鐘）"
        else:
            limit_text = f"{timeout_seconds} 秒"
        advice = (f"呼叫逾時（上限 {limit_text}）；可用 AGORA_TIMEOUT 調高上限，"
                  f"或縮小要它讀取的範圍（也請檢查 agy 是否能在一般終端回覆及必要連線）。")
    label = "原因未明" if kind == "unknown" else kind
    message = f"Antigravity 未產生回覆（{label}）：{advice}\n診斷：{json.dumps(diagnostics, ensure_ascii=False)}"
    return CallError(message, kind=kind, diagnostics=diagnostics, blocked=kind in ("auth", "billing"),
                     quota_exhausted=kind == "quota", denials=denials if kind != "auth" else [],
                     session_id=result.get("conversation_id"))


def _format_agy_tokens(stats_data: dict, raw_usage: dict) -> str:
    """依口徑格式化 Antigravity 的 token meta：單輪照舊、累積明標對話累積、未知標本輪 token 未知。"""
    scope = stats_data.get("token_scope")
    total = stats_data.get("total_tokens")
    if total is None and isinstance(raw_usage, dict):
        raw_total = raw_usage.get("total_tokens")
        if type(raw_total) is int and raw_total >= 0:
            total = raw_total
    if scope == "per_call":
        return f"{total} tokens" if total is not None else "本輪 token 未知"
    if scope == "cumulative":
        return f"對話累積 {total} tokens" if total is not None else "本輪 token 未知（口徑：cumulative）"
    if total is not None:
        return f"本輪 token 未知（原始 {total} tokens，口徑未知）"
    return "本輪 token 未知"


def _require_privilege_trust(workspace: Path) -> None:
    from agoralib import trust
    trust.ensure_trusted(trust.control_root_for(workspace), interactive=False)


def call_antigravity(prompt: str, session_id: Optional[str], opts: dict, work: bool, workspace: Path,
                     timeout: int, scratch: Path, live: Optional[Live] = None) -> Tuple[str, str, str]:
    sandbox.require_network()
    if (opts.get("add_dirs") or []) or (work and opts.get("subagents") is True):
        _require_privilege_trust(workspace)
    stats = _CallStats(opts, "antigravity", resumed=bool(session_id))
    if session_id:
        stats.data["session_id"] = session_id
    if not opts.get("subagents", True):
        prompt = NO_SUBAGENT_NOTE + prompt
    overflow = None
    try:
        if len(prompt) > 20000:  # Windows 命令列上限約 32k；agy 只能從參數收訊息
            overflow = scratch / f"long_message_{os.getpid()}.md"
            overflow.write_text(prompt, encoding="utf-8")
            prompt = f"這則訊息較長，完整內容在 {overflow}，請先讀取該檔再照內容回覆。"
        try:
            agy_exe = find_agy(workspace=workspace)
        except FileNotFoundError as exc:
            raise CallError(f"無法執行 Antigravity：{exc}", session_id=session_id, kind="missing_cli") from exc
        cmd = [agy_exe, "-p", prompt, "--output-format", "stream-json", "--print-timeout", f"{timeout}s"]
        add_dirs = []
        if work and opts.get("control_dir"):
            add_dirs.append(opts["control_dir"])
        add_dirs.extend(opts.get("add_dirs") or [])
        if overflow:
            add_dirs.append(overflow.parent)
        seen_dirs = set()
        for directory in add_dirs:
            key = os.path.normcase(os.path.abspath(workspace / directory))
            if key not in seen_dirs:
                cmd += ["--add-dir", str(directory)]
                seen_dirs.add(key)
        if work:
            # 只有接手工作時開放改檔：accept-edits 允許寫工作區內的檔案，工作區外仍會被拒絕。
            # 不在全域權限加 write_file，否則同一個工作區的討論也能改檔。
            cmd += ["--mode", "accept-edits"]
        if session_id:
            cmd += ["--conversation", session_id]
        if opts.get("model"):
            cmd += ["--model", opts["model"]]
        if opts.get("effort"):
            cmd += ["--effort", opts["effort"]]
        steps = []   # 這輪的工具動作（名稱、參數、狀態、step_id），被拒時用來找出目標
        partial_chunks = []

        def on_event(e):
            stats.event(e)
            collect_agy_step(steps, e)
            if isinstance(e, dict) and e.get("event") == "step_update":
                step = e.get("step_update") or {}
                if step.get("step_type") == "agent_response":
                    delta = step.get("text_delta") or ""
                    if delta:
                        partial_chunks.append(delta)
            if live:
                antigravity_event(live, e)

        started = time.monotonic()
        try:
            with _env_call_context("antigravity", workspace, scratch, opts):
                events, stderr = _run(cmd, workspace, None, timeout, on_event,
                                      {**(opts.get("env") or {}), SUBAGENTS_ENV: "1" if opts.get("subagents", True) else "0"})
        except subprocess.TimeoutExpired as exc:
            stats.set_wall_seconds(time.monotonic() - started)
            stderr = exc.stderr or ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            failure = agy_failure({"error": "呼叫逾時"}, stderr, cmd, workspace, scratch, steps,
                                  kind="timeout", timeout_seconds=timeout,
                                  partial_chars=sum(len(c) for c in partial_chunks))
            if failure.blocked:
                raise failure from None
            raise _AgyTimeout(failure, exc.timeout) from None
        except CallError as exc:
            stats.set_wall_seconds(time.monotonic() - started)
            raise agy_failure({"error": exc.diagnostics.get("output") or str(exc)},
                              exc.diagnostics.get("stderr", ""), cmd, workspace, scratch, steps,
                              exit_code=exc.diagnostics.get("exit_code"), timeout_seconds=timeout,
                              partial_chars=sum(len(c) for c in partial_chunks)) from None
        except OSError as exc:
            stats.set_wall_seconds(time.monotonic() - started)
            failure = agy_failure({"error": str(exc)}, "", cmd, workspace, scratch, steps, timeout_seconds=timeout)
            if failure.blocked:
                raise failure from None
            error = type(exc)(str(failure))
            error.diagnostics = failure.diagnostics
            raise error from None
        elapsed = _elapsed_seconds(events, started)
        stats.set_wall_seconds(elapsed)
        collect_from_events = not steps
        collect_partial = not partial_chunks
        for e in events:
            stats.event(e)   # 也支援非串流 JSON fallback；重播不增加計數
            if collect_from_events:
                collect_agy_step(steps, e)
            if collect_partial and isinstance(e, dict) and e.get("event") == "step_update":
                step = e.get("step_update") or {}
                if step.get("step_type") == "agent_response":
                    delta = step.get("text_delta") or ""
                    if delta:
                        partial_chunks.append(delta)
        result = next((e["result"] for e in reversed(events) if e.get("event") == "result" and e.get("result")),
                      events[-1])
        reply = (result.get("response") or "").strip()
        interrupted = stream_interrupted(result, reply)
        if ((result.get("status") != "SUCCESS" or not reply) and not interrupted) or result.get("denied_actions"):
            partial_chars = sum(len(c) for c in partial_chunks)
            if partial_chars == 0 and isinstance(result, dict) and result.get("response"):
                partial_chars = len(str(result.get("response")))
            raise agy_failure(result, stderr, cmd, workspace, scratch, steps, getattr(events, "exit_code", None),
                              timeout_seconds=timeout, partial_chars=partial_chars)
        meta = f"{elapsed:.0f}s, {_format_agy_tokens(stats.data, result.get('usage') or {})}"
        if interrupted:
            meta += f", {STREAM_INTERRUPTED}"
        if stderr != without_telemetry(stderr):
            meta += ", 附註：telemetry 關閉失敗（不影響本次回覆）"
        return reply, result.get("conversation_id") or session_id, meta
    finally:
        if overflow:
            try:
                overflow.unlink(missing_ok=True)
            except OSError:
                pass


# ───────────────────────── Claude Code ─────────────────────────

def claude_event(live: Live, e: dict):
    if e.get("type") == "stream_event":
        event = e.get("event") or {}
        delta = event.get("delta") or {}
        if event.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
            live.add_text(delta.get("text") or "")
        elif event.get("type") == "message_start" and live.text and not live.text.endswith("\n\n"):
            live.add_text("\n\n")
    elif e.get("type") == "assistant":
        for block in (e.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                live.add_action(describe_tool(block.get("name") or "tool", block.get("input") or {}, live.workspace))


def call_claude(prompt: str, session_id: Optional[str], opts: dict, work: bool, workspace: Path,
                timeout: int, scratch: Path, live: Optional[Live] = None) -> Tuple[str, str, str]:
    sandbox.require_network()
    if work and opts.get("subagents") is True:
        _require_privilege_trust(workspace)
    stats = _CallStats(opts, "claude", resumed=bool(session_id))
    if session_id:
        stats.data["session_id"] = session_id
    try:
        claude_exe = quota.find_claude(workspace=workspace)
    except FileNotFoundError as exc:
        raise CallError(f"無法執行 Claude Code：{exc}", session_id=session_id, kind="missing_cli") from exc
    cmd = [claude_exe, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
    if work and opts.get("control_dir"):
        cmd += ["--add-dir", opts["control_dir"]]
    if work:
        # 可改檔；Bash 只開放 Agora 的固定指令與唯讀 git，其餘在非互動模式下會被拒絕
        cmd += ["--permission-mode", "acceptEdits",
                "--allowedTools", f"Bash({agora_cmd()} quota*)", f"Bash({agora_cmd()} check*)",
                f"Bash({agora_cmd()} test*)", f"Bash({agora_cmd()} build*)",
                "Bash(git status*)", "Bash(git diff*)", "Bash(git log*)",
                "--disallowedTools", "Read(./.env)", "Edit(./.env)", "Edit(./.agora/config.json)",
                # hook 與自動執行的設定：改了等於能執行任意指令（另見 cli.guard_files，事後一律還原）
                "Edit(./.claude/**)", "Edit(./.agents/**)", "Edit(./.codex/**)", "Edit(./.git/**)",
                "Edit(./.vscode/tasks.json)"]
    else:
        cmd += ["--disallowedTools", "Edit", "Write", "NotebookEdit"]
    if not opts.get("subagents", True):
        cmd += ["Task", "Agent"]   # 接在 --disallowedTools 之後：禁用內建子代理（新版改名為 Agent）
    if session_id:
        cmd += ["--resume", session_id]
    if opts.get("model"):
        cmd += ["--model", opts["model"]]
    if opts.get("effort"):
        cmd += ["--effort", opts["effort"]]
    def on_event(e):
        stats.event(e)
        if live:
            claude_event(live, e)

    started = time.monotonic()
    try:
        with _env_call_context("claude", workspace, scratch, opts):
            events, stderr = _run(cmd, workspace, prompt, timeout, on_event, opts.get("env"))
    except BaseException:
        stats.set_wall_seconds(time.monotonic() - started)
        raise
    elapsed = _elapsed_seconds(events, started)
    stats.set_wall_seconds(elapsed)
    for e in events:
        stats.event(e)
        if e.get("type") == "rate_limit_event":
            quota.write_claude_snapshot(quota.windows_from_rate_limit_info(e.get("rate_limit_info") or {}), "agora")
    result = next((e for e in reversed(events) if e.get("type") == "result"), events[-1])
    reply = (result.get("result") or "").strip()
    if result.get("is_error") or not reply:
        detail = json.dumps(result, ensure_ascii=False)[:1500] + stderr[-500:]
        raise call_error(f"Claude 未產生回覆：{detail}", result, stderr[-500:],
                         denials=claude_denials(result.get("permission_denials")), session_id=result.get("session_id"))
    meta = f"{elapsed:.0f}s, ${result.get('total_cost_usd', 0):.3f}"
    return reply, result.get("session_id") or session_id, meta


# ───────────────────────── Codex ─────────────────────────

def codex_event(live: Live, e: dict):
    item = e.get("item") or {}
    if e.get("type") == "item.started":
        if item.get("type") == "command_execution":
            command = item.get("command") or ""
            m = re.search(r'-Command\s+"(.*)"\s*$', command, re.S)   # Windows 上包在 powershell -Command "…" 裡
            live.add_action(describe_tool("執行", {"command": m.group(1) if m else command}, live.workspace))
        elif item.get("type") == "collab_tool_call":
            live.add_action(f"子代理 {item.get('tool') or ''}".strip())
        elif item.get("type") not in (None, "agent_message", "reasoning"):
            live.add_action(item["type"])
    elif e.get("type") == "item.completed" and item.get("type") == "agent_message":
        live.add_text((item.get("text") or "").strip() + "\n\n")


def call_codex(prompt: str, session_id: Optional[str], opts: dict, work: bool, workspace: Path,
               timeout: int, scratch: Path, live: Optional[Live] = None) -> Tuple[str, str, str]:
    sandbox.require_network()
    stats = _CallStats(opts, "codex", resumed=bool(session_id))
    if session_id:
        stats.data["session_id"] = session_id
    # 討論與總結一律唯讀；工作模式預設只能寫工作區（Codex 沙箱），可由專案設定改為其他模式
    sandbox_mode = (opts.get("sandbox") or "workspace-write") if work else "read-only"
    if ((work and sandbox_mode not in ("workspace-write", "read-only"))
            or (work and sandbox_mode == "workspace-write" and (opts.get("add_dirs") or []))
            or (work and opts.get("subagents") is True)):
        _require_privilege_trust(workspace)
    try:
        codex_exe = quota.find_codex(workspace=workspace)
    except FileNotFoundError as exc:
        raise CallError(f"無法執行 Codex：{exc}", session_id=session_id, kind="missing_cli") from exc
    cmd = [codex_exe, "exec", "--json", "-s", sandbox_mode, "-C", str(workspace), "--skip-git-repo-check"]
    if work and sandbox_mode == "workspace-write":
        # 專案設定的額外可寫目錄；不存在的略過，不替使用者建立
        for extra in opts.get("add_dirs") or []:
            d = workspace / extra
            if d.is_dir():
                cmd += ["--add-dir", str(d)]
    if opts.get("model"):
        cmd += ["-m", opts["model"]]
    if opts.get("effort"):
        cmd += ["-c", f'model_reasoning_effort="{opts["effort"]}"']
    allow_subagents = opts.get("subagents", True)
    if not allow_subagents:
        # multi_agent 關掉後 spawn_agent 在目前版本仍可用，所以同時在提示中要求，並在附註標記是否用了
        cmd += ["--disable", "multi_agent"]
        prompt = NO_SUBAGENT_NOTE + prompt
    cmd += ["resume", session_id, "-"] if session_id else ["-"]
    def on_event(e):
        stats.event(e)
        if live:
            codex_event(live, e)

    started = time.monotonic()
    try:
        with _env_call_context("codex", workspace, scratch, opts):
            events, stderr = _run(cmd, workspace, prompt, timeout, on_event, opts.get("env"))
    except BaseException:
        stats.set_wall_seconds(time.monotonic() - started)
        raise
    elapsed = _elapsed_seconds(events, started)
    stats.set_wall_seconds(elapsed)
    for e in events:
        stats.event(e)
    thread_id = next((e.get("thread_id") for e in events if e.get("type") == "thread.started"), session_id)
    messages = [e["item"].get("text", "") for e in events
                if e.get("type") == "item.completed" and (e.get("item") or {}).get("type") == "agent_message"]
    failures = [e for e in events if e.get("type") in ("error", "turn.failed")]
    errors = [json.dumps(e, ensure_ascii=False) for e in failures]
    if thread_id:
        quota.update_codex_snapshot_from_session(thread_id)
    reply = (messages[-1] if messages else "").strip()
    if errors or not reply:
        detail = "；".join(errors)[:1500] + stderr[-500:]
        raise call_error(f"Codex 未產生回覆：{detail}", failures, stderr[-500:], session_id=thread_id)
    usage = next((e.get("usage") for e in reversed(events) if e.get("type") == "turn.completed"), {}) or {}
    if stats.data.get("token_scope") == "per_call" and (
        stats.data.get("input_tokens") is not None or stats.data.get("output_tokens") is not None
    ):
        token_part = f"{usage.get('input_tokens', '?')}+{usage.get('output_tokens', '?')} tokens"
    else:
        token_part = "本輪 token 未知"
    meta = f"{elapsed:.0f}s, {token_part}"
    if not allow_subagents and any((e.get("item") or {}).get("type") == "collab_tool_call" for e in events):
        meta += "，⚠ 仍使用了內建子代理（Codex 無法強制關閉）"
    return reply, thread_id, meta


CALLERS: Dict[str, Callable] = {"claude": call_claude, "antigravity": call_antigravity, "codex": call_codex}
