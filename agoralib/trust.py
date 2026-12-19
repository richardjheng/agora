"""使用者層工作區信任清單與可執行設定指紋驗證。

`.agora` 設定視同程式碼：所有會執行程式或放寬權限的設定集中產生正規化 SHA-256 指紋，
核准紀錄存放在 `~/.agora/trusted_workspaces.json`（工作區外），設定變更或撤銷即視為未信任。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from agoralib import config, executables, quota
from agoralib.parties import AI_PARTIES, NESTED_ENV

NONINTERACTIVE_ENV = "AGORA_NONINTERACTIVE"
TRUST_FILENAME = "trusted_workspaces.json"
KNOWN_CORES_FILENAME = "known_cores.json"
HOOK_RUNNER_FILENAME = "hook_runner.py"
UNTRUSTED_TAG = "工作區未信任"

# Claude Code documents CLAUDECODE. Codex injects thread and session IDs into shell commands.
# Keep the remaining markers for compatibility with the existing handoff guard.
_AI_ENV = (
    "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID",
    "CODEX_CI", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_SANDBOX",
    "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
    "ANTIGRAVITY", "ANTIGRAVITY_AGENT", "ANTIGRAVITY_SESSION_ID", "ANTIGRAVITY_CLI",
    "AGY_AGENT", "AGY_SESSION_ID",
)

# 日後新增任何會執行程式或放寬權限的頂層設定欄位，只需加到此 tuple 即可一併納入指紋
EXTRA_TRUSTED_KEYS: tuple[str, ...] = ()

class TrustError(RuntimeError):
    """工作區未信任、指紋不符或信任紀錄無法驗證。"""

    def __init__(self, message: str, *, reason: str = "untrusted", workspace: Optional[Path] = None):
        super().__init__(message)
        self.reason = reason
        self.workspace = workspace


def workspace_key(workspace: Path | str) -> str:
    """正規化工作區根路徑（若傳入分派 worktree，解析為其控制根目錄）。"""
    return os.path.normcase(str(_workspace_root(workspace)))


def _workspace_root(workspace: Path | str) -> Path:
    path = Path(workspace).expanduser().absolute()
    return config.resolve_control_root(path).resolve()


def control_root_for(path: Path | str) -> Path:
    """從任意路徑（工作區、子目錄、worktree）推導應檢查信任的控制根目錄。"""
    p = Path(os.fspath(path)).expanduser().absolute()
    resolved = config.resolve_control_root(p).resolve()
    if resolved != p.resolve():
        return resolved
    return config.find_root(resolved) or config._git_root(resolved) or resolved


def _store_path(workspace: Path | str, store_path: Optional[Path | str] = None) -> Path:
    path = default_store_path(store_path)
    lock_path = path.with_suffix(".lock").resolve()
    if path == lock_path:
        raise TrustError("工作區信任清單與鎖檔必須使用不同檔案。", reason="invalid_store")
    root = Path(workspace_key(workspace))
    norm_path = Path(os.path.normcase(str(path)))
    norm_lock = Path(os.path.normcase(str(lock_path)))
    if norm_path.is_relative_to(root) or norm_lock.is_relative_to(root):
        raise TrustError("工作區信任清單及其鎖檔必須位於工作區外。", reason="invalid_store")
    return path


def default_store_path(store_path: Optional[Path | str] = None) -> Path:
    path = Path.home() / ".agora" / TRUST_FILENAME if store_path is None else Path(store_path).expanduser()
    if not path.is_absolute():
        raise TrustError("工作區信任清單路徑必須是絕對路徑。", reason="invalid_store")
    return path.resolve()


def _read_store(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise TrustError(f"無法讀取工作區信任清單（{path}）：{exc}", reason="invalid_store") from exc
    if not isinstance(data, dict):
        raise TrustError(f"工作區信任清單格式無效（{path}）：必須為 JSON 物件。", reason="invalid_store")
    return data


def _check_framework_script_sha256(root: Path, rerun: Any) -> Optional[str]:
    if not isinstance(rerun, list) or not rerun:
        return None
    item = rerun[0]
    if not isinstance(item, str) or not item.endswith(".py") or item.startswith("-"):
        return None
    raw = item.replace("\\", "/")
    candidate = Path(raw)
    if raw.startswith("/") or ":" in raw or ".." in candidate.parts:
        return "unsafe_path"
    try:
        resolved = (root / candidate).resolve()
        if root.resolve() not in resolved.parents:
            return "outside_root"
        return hashlib.sha256(resolved.read_bytes()).hexdigest()
    except FileNotFoundError:
        return "missing"
    except (OSError, RuntimeError):
        return "unreadable"


def verify_framework_script(info: dict, execution_root: Path) -> None:
    """Confirm the framework script about to run matches the approved bytes."""
    framework = info["payload"].get("check_framework")
    if not isinstance(framework, dict):
        return
    expected = framework.get("script_sha256")
    actual = _check_framework_script_sha256(execution_root, framework.get("rerun"))
    if expected != actual or not isinstance(actual, str) or not re.fullmatch("[0-9a-f]{64}", actual):
        key = info["workspace"]
        raise TrustError(
            _untrusted_message(key, "frozen_mismatch", "執行位置的 check_framework 腳本與已信任內容不符"),
            reason="frozen_mismatch", workspace=Path(key),
        )


def _normalize_check_framework(value: Any, *, root: Optional[Path] = None) -> Any:
    if value is None:
        return None
    if not isinstance(value, dict):
        return copy.deepcopy(value)
    out: Dict[str, Any] = {}
    for key in sorted(value):
        if key == "script_sha256" and root is None:
            continue
        if key == "env" and isinstance(value[key], dict):
            out["env"] = {str(k): value[key][k] for k in sorted(value[key])}
        else:
            out[key] = copy.deepcopy(value[key])
    if root is not None:
        script_hash = _check_framework_script_sha256(root, value.get("rerun"))
        if script_hash is not None:
            out["script_sha256"] = script_hash
    return out


def _normalize_party_privileges(raw_parties: Any) -> Dict[str, Dict[str, Any]]:
    if raw_parties is None:
        raw_parties = {}
    if not isinstance(raw_parties, dict):
        return {"_raw": copy.deepcopy(raw_parties)}
    names = sorted(set(AI_PARTIES) | {str(k) for k in raw_parties})
    out: Dict[str, Dict[str, Any]] = {}
    for party in names:
        item = raw_parties.get(party)
        if not isinstance(item, dict):
            out[party] = {"_raw": copy.deepcopy(item)} if item is not None else {"sandbox": None, "subagents": False}
            continue
        raw_sandbox = item.get("sandbox")
        if party in config.SANDBOX_PARTIES and raw_sandbox in (None, "", "workspace-write"):
            sandbox_val: Any = None
        else:
            sandbox_val = copy.deepcopy(raw_sandbox)
        raw_sub = item.get("subagents")
        if raw_sub in (None, False):
            sub_val: Any = False
        elif raw_sub is True:
            sub_val = True
        else:
            sub_val = copy.deepcopy(raw_sub)
        entry: Dict[str, Any] = {"sandbox": sandbox_val, "subagents": sub_val}
        if "env_passthrough" in item:
            entry["env_passthrough"] = copy.deepcopy(item["env_passthrough"])
        for extra_key in sorted(set(item) - {
            "enabled", "model", "effort", "share", "tiers", "sandbox", "subagents", "env_passthrough",
        }):
            # 保留未知的權限／執行相關欄位，避免新增欄位悄悄繞過指紋
            if any(token in extra_key.lower() for token in {"exec", "cmd", "command", "dir", "path", "sandbox", "hook", "env", "perm", "allow"}):
                entry[extra_key] = copy.deepcopy(item[extra_key])
        out[party] = entry
    return out


def executable_settings_payload(workspace: Path | str, data: Optional[dict] = None) -> Dict[str, Any]:
    """集中產生所有會執行程式或放寬權限的有效設定（供計算指紋與審閱顯示）。"""
    root = Path(workspace_key(workspace))
    if data is None:
        try:
            data = config.load(root, strict=True)
        except (OSError, ValueError) as exc:
            raise TrustError(
                f"無法解析 {config.config_path(root)}（{exc}），視為未信任。",
                reason="invalid_config",
                workspace=root,
            ) from exc
    if not isinstance(data, dict):
        raise TrustError(
            f"{config.config_path(root)} 內容必須為 JSON 物件，視為未信任。",
            reason="invalid_config",
            workspace=root,
        )

    raw_add_dirs = data.get("add_dirs")
    if raw_add_dirs is None:
        add_dirs: Any = []
    elif isinstance(raw_add_dirs, list):
        add_dirs = [copy.deepcopy(x) for x in raw_add_dirs]
    else:
        add_dirs = copy.deepcopy(raw_add_dirs)

    payload: Dict[str, Any] = {
        "schema": 1,
        "build": copy.deepcopy(data.get("build")),
        "check": copy.deepcopy(data.get("check")),
        "test": copy.deepcopy(data.get("test")),
        "check_framework": _normalize_check_framework(data.get("check_framework"), root=root),
        "add_dirs": add_dirs,
        "parties": _normalize_party_privileges(data.get("parties")),
    }
    for key in EXTRA_TRUSTED_KEYS:
        payload[key] = copy.deepcopy(data.get(key))
    return payload


def _payload_fingerprint(payload: dict) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def settings_fingerprint(workspace: Path | str, data: Optional[dict] = None) -> str:
    """回傳工作區可執行設定與權限設定的正規化 SHA-256 指紋。"""
    return _payload_fingerprint(executable_settings_payload(workspace, data=data))


def _git_stdout(git_exe: str, args: List[str], cwd: Path) -> Optional[str]:
    # 使用 Popen 而非 subprocess.run，避免測試 patch subprocess.run／worktree.subprocess.run 時被 trust 檢查干擾
    try:
        with subprocess.Popen(
            [git_exe, *args],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            **quota.NO_WINDOW,
        ) as proc:
            try:
                stdout, _ = proc.communicate(timeout=10)
            except subprocess.SubprocessError:
                proc.kill()
                proc.communicate()
                return None
            return stdout if proc.returncode == 0 else None
    except OSError:
        return None


def repo_identity(workspace: Path | str) -> Optional[Dict[str, Any]]:
    """取得 Git repository 的 root commits，非 git 目錄時回傳 None。"""
    root = Path(workspace_key(workspace))
    if not any((p / ".git").exists() for p in (root, *root.parents)):
        return None
    try:
        git_exe = executables.git(root)
    except RuntimeError:
        return None
    inside = _git_stdout(git_exe, ["rev-parse", "--is-inside-work-tree"], root)
    if inside is None or inside.strip() != "true":
        return None
    roots_out = _git_stdout(git_exe, ["rev-list", "--max-parents=0", "HEAD"], root)
    root_commits = sorted(line.strip() for line in roots_out.splitlines() if line.strip()) if roots_out is not None else []
    return {"root_commits": root_commits} if root_commits else None


def _repo_identity_conflict(recorded: Optional[dict], current: Optional[dict]) -> bool:
    if not isinstance(recorded, dict) or not isinstance(current, dict):
        return False
    rec_roots = recorded.get("root_commits") or []
    cur_roots = current.get("root_commits") or []
    if rec_roots and cur_roots and set(rec_roots).isdisjoint(set(cur_roots)):
        return True
    return False


def _matches_expected_command(frozen_val: Any, expected_val: Any, root: Optional[Path]) -> bool:
    if frozen_val == expected_val:
        return True
    if root is None or expected_val is None or frozen_val is None:
        return False
    wt_parent = root / ".agora" / "worktrees"
    if not wt_parent.is_dir():
        return False
    from agoralib import worktree
    flat = json.dumps(frozen_val, ensure_ascii=False)
    for cand in wt_parent.iterdir():
        if cand.is_dir() and cand.name in flat:
            if worktree.rebase_command(expected_val, {"control_root": str(root), "worktree": str(cand.resolve())}) == frozen_val:
                return True
    return False


def _frozen_commands_conflict(
    payload: Dict[str, Any],
    frozen_commands: dict,
    *,
    root: Optional[Path] = None,
) -> Optional[str]:
    for key in ("build", "test"):
        if key in frozen_commands and not _matches_expected_command(frozen_commands.get(key), payload.get(key), root):
            return f"凍結的 {key} 指令與已信任設定不符"
    if "check_framework" in frozen_commands:
        if _normalize_check_framework(frozen_commands.get("check_framework")) != _normalize_check_framework(payload.get("check_framework")):
            return "凍結的 check_framework 與已信任設定不符"
    if "check" in frozen_commands:
        frozen_check = frozen_commands.get("check")
        expected_check = payload.get("check")
        if expected_check is None:
            if frozen_check is None:
                return None
            auto_check = (
                frozen_commands.get("_auto_check") is True
                and isinstance(frozen_check, list)
                and bool(frozen_check)
                and isinstance(frozen_check[0], str)
                and frozen_check[1:] in (["-m", "pytest", "-q"], ["-m", "unittest", "discover", "-s", "tests"])
            )
            if not auto_check:
                return "凍結的 check 指令與已信任設定不符"
        elif not _matches_expected_command(frozen_check, expected_check, root):
            return "凍結的 check 指令與已信任設定不符"
    return None


def _untrusted_message(key: str, reason: str, detail: str = "") -> str:
    prefix = {
        "not_trusted": f"{UNTRUSTED_TAG}（{key}），拒絕執行專案設定或自動偵測程式碼。",
        "revoked": f"{UNTRUSTED_TAG}（已撤銷：{key}），拒絕執行專案設定或自動偵測程式碼。",
        "fingerprint_mismatch": f"{UNTRUSTED_TAG}：工作區設定已變更、指紋不符（{key}），須重新核准。",
        "frozen_mismatch": f"{UNTRUSTED_TAG}：{detail or '分派凍結設定與目前信任指紋不符'}（{key}）。",
        "repo_changed": f"{UNTRUSTED_TAG}：此路徑的 Git 倉庫身分已變更（{key}），須重新核准。",
    }.get(reason, detail or f"{UNTRUSTED_TAG}（{key}）。")
    return f"{prefix}\n請由使用者本人在一般終端執行 `agora trust` 審閱並核准後再試。"


def inspect_workspace(
    workspace: Path | str,
    *,
    store_path: Optional[Path | str] = None,
    frozen_commands: Optional[dict] = None,
) -> Dict[str, Any]:
    """檢查工作區的信任狀態、當前指紋與儲存紀錄（不修改任何檔案）。"""
    root = _workspace_root(workspace)
    key = os.path.normcase(str(root))
    config_exists = config.config_path(root).is_file()
    try:
        payload = executable_settings_payload(root)
        fingerprint = _payload_fingerprint(payload)
    except TrustError as exc:
        return {
            "workspace": key,
            "trusted": False,
            "reason": exc.reason,
            "message": str(exc),
            "fingerprint": None,
            "payload": None,
            "record": None,
            "config_exists": config_exists,
        }

    try:
        path = _store_path(root, store_path)
        records = _read_store(path)
    except TrustError as exc:
        return {
            "workspace": key,
            "trusted": False,
            "reason": exc.reason,
            "message": str(exc),
            "fingerprint": fingerprint,
            "payload": payload,
            "record": None,
            "config_exists": config_exists,
        }

    record = records.get(key)
    if not isinstance(record, dict):
        reason = "not_trusted"
        return {
            "workspace": key,
            "trusted": False,
            "reason": reason,
            "message": _untrusted_message(key, reason),
            "fingerprint": fingerprint,
            "payload": payload,
            "record": None,
            "config_exists": config_exists,
        }

    if record.get("revoked_at") is not None:
        reason = "revoked"
        return {
            "workspace": key,
            "trusted": False,
            "reason": reason,
            "message": _untrusted_message(key, reason),
            "fingerprint": fingerprint,
            "payload": payload,
            "record": record,
            "config_exists": config_exists,
        }

    if record.get("workspace") != key or record.get("fingerprint") != fingerprint:
        reason = "fingerprint_mismatch"
        return {
            "workspace": key,
            "trusted": False,
            "reason": reason,
            "message": _untrusted_message(key, reason),
            "fingerprint": fingerprint,
            "payload": payload,
            "record": record,
            "config_exists": config_exists,
        }

    stored_repo = record.get("repo_id")
    if isinstance(stored_repo, dict):
        current_repo = repo_identity(root)
        if _repo_identity_conflict(stored_repo, current_repo):
            reason = "repo_changed"
            return {
                "workspace": key,
                "trusted": False,
                "reason": reason,
                "message": _untrusted_message(key, reason),
                "fingerprint": fingerprint,
                "payload": payload,
                "record": record,
                "config_exists": config_exists,
            }

    if frozen_commands is not None:
        conflict = _frozen_commands_conflict(payload, frozen_commands, root=root)
        if conflict:
            reason = "frozen_mismatch"
            return {
                "workspace": key,
                "trusted": False,
                "reason": reason,
                "message": _untrusted_message(key, reason, conflict),
                "fingerprint": fingerprint,
                "payload": payload,
                "record": record,
                "config_exists": config_exists,
            }

    return {
        "workspace": key,
        "trusted": True,
        "reason": None,
        "message": f"工作區已受信任（{key}）",
        "fingerprint": fingerprint,
        "payload": payload,
        "record": record,
        "config_exists": config_exists,
    }


def is_trusted(
    workspace: Path | str,
    *,
    store_path: Optional[Path | str] = None,
    frozen_commands: Optional[dict] = None,
) -> bool:
    try:
        return bool(inspect_workspace(workspace, store_path=store_path, frozen_commands=frozen_commands)["trusted"])
    except Exception:
        return False


def grant(
    workspace: Path | str,
    *,
    approved_by: str = "user",
    now: Optional[datetime] = None,
    store_path: Optional[Path | str] = None,
    expected_fingerprint: Optional[str] = None,
) -> Dict[str, Any]:
    """核准工作區並寫入使用者層信任清單。"""
    key = workspace_key(workspace)
    root = Path(key)
    payload = executable_settings_payload(root)
    fingerprint = _payload_fingerprint(payload)
    if expected_fingerprint is not None and fingerprint != expected_fingerprint:
        raise TrustError(
            _untrusted_message(key, "fingerprint_mismatch"), reason="fingerprint_mismatch", workspace=root,
        )
    ts = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    record = {
        "workspace": key,
        "fingerprint": fingerprint,
        "approved_at": ts,
        "approved_by": approved_by,
        "repo_id": repo_identity(root),
        "settings": payload,
        "revoked_at": None,
    }
    path = _store_path(root, store_path)
    with config._config_lock(path):
        records = _read_store(path)
        records[key] = record
        config._write_config(path, records)
    return record


def revoke(
    workspace: Path | str,
    *,
    now: Optional[datetime] = None,
    store_path: Optional[Path | str] = None,
) -> bool:
    """撤銷工作區的信任紀錄；若有實際變更回傳 True。"""
    key = workspace_key(workspace)
    path = _store_path(key, store_path)
    ts = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
    with config._config_lock(path):
        records = _read_store(path)
        record = records.get(key)
        if not isinstance(record, dict) or record.get("revoked_at") is not None:
            return False
        record["revoked_at"] = ts
        config._write_config(path, records)
    return True


def list_records(*, store_path: Optional[Path | str] = None) -> List[Dict[str, Any]]:
    """列出使用者層信任清單中的全部工作區紀錄（唯讀）。"""
    path = default_store_path(store_path)
    records = _read_store(path)
    out: List[Dict[str, Any]] = []
    for key in sorted(records):
        item = records[key]
        if isinstance(item, dict):
            out.append(item)
    return out


def _detect_auto_behaviors(root: Path) -> List[str]:
    notes: List[str] = []
    if (root / ".venv").is_dir() or (root / "venv").is_dir():
        notes.append("偵測到工作區虛擬環境（.venv／venv）")
    if (root / "tests").is_dir():
        notes.append("偵測到 tests/ 目錄（未設定 check 時可能執行自動測試）")
    dep_files = [name for name in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "requirements-dev.txt")
                 if (root / name).is_file()]
    if dep_files:
        notes.append(f"偵測到依賴／建置宣告：{', '.join(dep_files)}（隔離分派建立環境時可能執行 pip install）")
    return notes


def format_preview(workspace: Path | str, info: Optional[Dict[str, Any]] = None) -> str:
    """格式化將被信任的指令與權限設定全文，供使用者審閱。"""
    if info is None:
        info = inspect_workspace(workspace)
    key = info["workspace"]
    root = Path(key)
    payload = info.get("payload") or {}
    status_map = {
        None: "已信任",
        "not_trusted": "尚未信任",
        "revoked": "已撤銷",
        "fingerprint_mismatch": "設定已變更（指紋不符，須重新核准）",
        "repo_changed": "Git 倉庫身分已變更（須重新核准）",
        "invalid_config": "設定檔無效",
        "invalid_store": "信任清單無法讀取",
    }
    status_label = "已信任" if info.get("trusted") else status_map.get(info.get("reason"), "未信任")
    lines = [
        "⚠️ `.agora` 設定視同程式碼；只信任你確認來源安全的工作區。",
        f"工作區：{key}",
        f"設定檔：{config.config_path(root)}" + ("（存在）" if info.get("config_exists") else "（不存在，將以預設行為生效）"),
        f"目前狀態：{status_label}",
    ]
    if info.get("fingerprint"):
        lines.append(f"設定指紋（SHA-256）：{info['fingerprint']}")
    if info.get("record") and info["record"].get("approved_at"):
        lines.append(f"上次核准時間：{info['record']['approved_at']}")
        if info["record"].get("revoked_at"):
            lines.append(f"撤銷時間：{info['record']['revoked_at']}")
    lines.append("")
    lines.append("【將被信任的指令與權限設定全文】")
    lines.append(json.dumps(payload, ensure_ascii=False, indent=2))
    auto_notes = _detect_auto_behaviors(root)
    if auto_notes:
        lines.append("")
        lines.append("【偵測到的工作區執行環境】")
        for note in auto_notes:
            lines.append(f"  - {note}")
    return "\n".join(lines)


def is_agora_invocation() -> bool:
    from agoralib import jobs, worktree

    return any(os.getenv(key) for key in (
        NESTED_ENV, worktree.DISPATCH_ENV, worktree.MANIFEST_ENV, worktree.WORK_ENV, jobs.JOB_ENV,
    ))


def is_ai_cli_session() -> bool:
    terminal = os.environ.get("TERM_PROGRAM", "").casefold()
    return any(os.getenv(key) for key in _AI_ENV) or terminal in {"antigravity", "claude-code", "codex"}


def is_interactive_session(*, is_ai_or_dispatch: bool = False) -> bool:
    """是否允許在終端互動詢問使用者確認（AI、分派環境、非 TTY 或 AGORA_NONINTERACTIVE=1 一律為 False）。"""
    if (is_ai_or_dispatch or is_agora_invocation() or is_ai_cli_session()
            or os.environ.get(NONINTERACTIVE_ENV) == "1"):
        return False
    try:
        return bool(sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def require_human_terminal(action: str) -> None:
    if is_agora_invocation() or is_ai_cli_session():
        raise TrustError(f"只有使用者本人可以執行 {action}；AI 或分派環境禁止操作。")
    if not is_interactive_session():
        raise TrustError(f"請由使用者本人在互動終端執行 {action} 並確認。")


def require_human_confirmation(action: str, prompt: str, expected_text: Optional[str] = None) -> bool:
    """在使用者的互動終端確認。指定確認文字時必須完全相符。"""
    require_human_terminal(action)
    try:
        answer = input(prompt)
    except (EOFError, KeyboardInterrupt):
        return False
    if expected_text is not None:
        return answer == expected_text
    return answer.strip().lower() in ("y", "yes")


def ensure_trusted(
    workspace: Path | str,
    *,
    interactive: bool = False,
    frozen_commands: Optional[dict] = None,
    store_path: Optional[Path | str] = None,
    expected_fingerprint: Optional[str] = None,
) -> Dict[str, Any]:
    """生效前查核工作區信任；互動模式允許本人當場審閱並確認一次，非互動一律拒絕。"""
    info = inspect_workspace(workspace, store_path=store_path, frozen_commands=frozen_commands)
    if info["trusted"]:
        if expected_fingerprint is not None and info["fingerprint"] != expected_fingerprint:
            raise TrustError(
                _untrusted_message(info["workspace"], "fingerprint_mismatch"),
                reason="fingerprint_mismatch", workspace=Path(info["workspace"]),
            )
        return info
    reason = info.get("reason")
    if expected_fingerprint is None and interactive and is_interactive_session() and reason in (
        "not_trusted", "revoked", "fingerprint_mismatch", "repo_changed",
    ):
        print(format_preview(workspace, info), flush=True)
        if require_human_confirmation("agora trust", "確認信任以上設定並寫入使用者信任清單？[y/N] "):
            grant(workspace, store_path=store_path, expected_fingerprint=info["fingerprint"])
            updated = inspect_workspace(workspace, store_path=store_path, frozen_commands=frozen_commands)
            if updated["trusted"]:
                print(f"已信任工作區：{updated['workspace']}", flush=True)
                return updated
            raise TrustError(updated["message"], reason=updated.get("reason") or "untrusted", workspace=Path(info["workspace"]))
        raise TrustError(
            f"使用者未確認信任（{info['workspace']}），已取消操作。請執行 `agora trust` 核准後再試。",
            reason=reason or "untrusted",
            workspace=Path(info["workspace"]),
        )
    raise TrustError(info["message"], reason=reason or "untrusted", workspace=Path(info["workspace"]))


# ───────────────────────── 使用者層 Hook 核心與啟動器驗證 ─────────────────────────

def known_cores_path(home: Optional[Path] = None) -> Path:
    base = home if home is not None else Path.home()
    return base / ".agora" / KNOWN_CORES_FILENAME


def hook_runner_path(home: Optional[Path] = None) -> Path:
    base = home if home is not None else Path.home()
    return base / ".agora" / HOOK_RUNNER_FILENAME


def _is_valid_core_dir(core_dir: Path) -> bool:
    return (core_dir / "agoralib" / "quota_hook.py").is_file()


def register_core(core_root: Path | str, *, home: Optional[Path] = None) -> Path:
    """將已安裝的 Agora 核心位置登記到 ~/.agora/known_cores.json。"""
    resolved = str(Path(core_root).expanduser().resolve())
    path = known_cores_path(home)
    with config._config_lock(path):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {}
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        cores = [str(x) for x in (raw.get("cores") or []) if isinstance(x, str) and x]
        norm_existing = {os.path.normcase(c): c for c in cores}
        if os.path.normcase(resolved) not in norm_existing:
            cores.append(resolved)
        raw["cores"] = cores
        raw["default"] = resolved
        config._write_config(path, raw)
    return path


def is_trusted_core(core_root: Path | str, *, home: Optional[Path] = None) -> bool:
    """確認 AGORA_ROOT 屬於可信來源（使用者層 ~/.agora/core 或曾由 install 登記於 known_cores.json）。"""
    try:
        candidate = Path(core_root)
        if not candidate.is_absolute():
            return False
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return False
    if not _is_valid_core_dir(resolved):
        return False
    base_home = home if home is not None else Path.home()
    bundled = (base_home / ".agora" / "core").resolve()
    if os.path.normcase(str(resolved)) == os.path.normcase(str(bundled)):
        return True
    path = known_cores_path(home)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    known = {os.path.normcase(str(Path(c).resolve())) for c in (raw.get("cores") or []) if isinstance(c, str) and c}
    return os.path.normcase(str(resolved)) in known


def parse_validated_launcher(launcher_path: Path, render_fn, *, home: Optional[Path] = None) -> Optional[Path]:
    """驗證工作區 .agora/hook.py：內容須完全符合範本，且 AGORA_ROOT 須有可信來源（不執行該檔）。"""
    try:
        text = launcher_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    m = re.search(r'^AGORA_ROOT\s*=\s*Path\((.+)\)\s*$', text, re.M)
    if not m:
        return None
    try:
        raw_root = json.loads(m.group(1))
    except ValueError:
        return None
    if not isinstance(raw_root, str) or not raw_root:
        return None
    candidate = Path(raw_root)
    if not candidate.is_absolute():
        return None
    expected = render_fn(candidate)
    norm_actual = "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").strip().split("\n"))
    norm_expected = "\n".join(line.rstrip() for line in expected.replace("\r\n", "\n").strip().split("\n"))
    if norm_actual != norm_expected:
        return None
    if not is_trusted_core(candidate, home=home):
        return None
    return candidate.resolve()


def render_hook_runner() -> str:
    """產生使用者層 ~/.agora/hook_runner.py：固定從使用者層執行 quota_hook.py，絕不執行任意工作區 hook.py。"""
    return '''# Generated by agora install; user-level hook runner under ~/.agora/.
from __future__ import annotations

import json
import os
import re
import runpy
import sys
from pathlib import Path
from typing import List, Optional, Tuple

HOME_AGORA = Path.home() / ".agora"
KNOWN_CORES = HOME_AGORA / "known_cores.json"
LAUNCHER_ROOT_RE = re.compile(r"^AGORA_ROOT\\s*=\\s*Path\\((.+)\\)\\s*$", re.M)


def _norm_lines(text: str) -> str:
    return "\\n".join(line.rstrip() for line in text.replace("\\r\\n", "\\n").strip().split("\\n"))


def _expected_launcher(root: Path) -> str:
    return (
        "# Generated by agora install; machine-local launcher (ignored under .agora/).\\n"
        "import runpy\\n"
        "import sys\\n"
        "from pathlib import Path\\n"
        "\\n"
        f"AGORA_ROOT = Path({json.dumps(root.as_posix(), ensure_ascii=False)})\\n"
        "HOOK = AGORA_ROOT / 'agoralib' / 'quota_hook.py'\\n"
        "if not HOOK.is_file():\\n"
        "    sys.exit(0)\\n"
        "sys.argv[0] = str(HOOK)\\n"
        "runpy.run_path(str(HOOK), run_name='__main__')\\n"
    )


def _known_cores() -> Tuple[List[str], Optional[str]]:
    try:
        data = json.loads(KNOWN_CORES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], None
    if not isinstance(data, dict):
        return [], None
    cores = [str(c) for c in (data.get("cores") or []) if isinstance(c, str) and c]
    default = data.get("default") if isinstance(data.get("default"), str) else None
    return cores, default


def _is_trusted_core(candidate: Path, known: List[str]) -> bool:
    if not candidate.is_absolute():
        return False
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    if not ((resolved / "agora.py").is_file() and (resolved / "agoralib" / "quota_hook.py").is_file()):
        return False
    bundled = (HOME_AGORA / "core").resolve()
    allowed = {os.path.normcase(str(bundled))}
    for entry in known:
        try:
            allowed.add(os.path.normcase(str(Path(entry).resolve())))
        except OSError:
            pass
    return os.path.normcase(str(resolved)) in allowed


def _find_launcher() -> Optional[Path]:
    cwd = Path.cwd().resolve()
    env_ctrl = os.getenv("AGORA_CONTROL_ROOT")
    dirs = ([Path(env_ctrl)] if env_ctrl else []) + [cwd, *cwd.parents]
    for d in dirs:
        candidate = d / ".agora" / "hook.py"
        if candidate.is_file():
            return candidate
    return None


def _validated_core_from_launcher(launcher: Path, known: List[str]) -> Optional[Path]:
    try:
        text = launcher.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    m = LAUNCHER_ROOT_RE.search(text)
    if not m:
        return None
    try:
        raw = json.loads(m.group(1))
    except ValueError:
        return None
    if not isinstance(raw, str) or not raw:
        return None
    cand = Path(raw)
    if _norm_lines(text) != _norm_lines(_expected_launcher(cand)):
        return None
    if not _is_trusted_core(cand, known):
        return None
    return cand.resolve()


def main():
    known, _ = _known_cores()
    hook_file = None
    bundled_hook = HOME_AGORA / "core" / "agoralib" / "quota_hook.py"
    launcher = _find_launcher()
    if launcher is not None:
        core = _validated_core_from_launcher(launcher, known)
        if core is not None:
            hook_file = core / "agoralib" / "quota_hook.py"
    elif bundled_hook.is_file():
        hook_file = bundled_hook
    if hook_file is None or not hook_file.is_file():
        sys.exit(0)
    sys.argv[0] = str(hook_file)
    runpy.run_path(str(hook_file), run_name="__main__")


if __name__ == "__main__":
    main()
'''
