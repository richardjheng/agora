"""
Claude Code、Antigravity、Codex 剩餘額度查詢

- Claude：快照 ~/.claude/usage_snapshot.json。來源有三個：
  status line（tools/usage/statusline.py）、Agora 呼叫背景 Claude 時的 rate_limit_event、
  以及 refresh 時用 Haiku 發一個極短請求取得的 rate_limit_event。
- Antigravity：用 agy usage --json 取得每週與 5 小時額度，快取在 ~/.agora/antigravity_quota.json。
- Codex：Codex 每次執行都把 rate_limits 寫進 ~/.codex/sessions/**/rollout-*.jsonl，讀最近一筆即可，不需額外請求。

用法（透過 agora.py）：
  python agora.py quota [--refresh] [--json]
"""

from __future__ import annotations   # 支援 Python 3.9（型別標註用到 X | None）

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

# quota.py is also launched directly by refresh_in_background.
if __package__:
    from agoralib import executables, sandbox
else:
    import executables, sandbox

if sys.platform.startswith("win"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

AGORA_HOME = Path.home() / ".agora"
CLAUDE_SNAPSHOT = Path.home() / ".claude" / "usage_snapshot.json"
AGY_CACHE = AGORA_HOME / "antigravity_quota.json"
REFRESH_LOCK = AGORA_HOME / "refresh.lock"

THRESHOLD_PCT = float(os.getenv("AGORA_QUOTA_THRESHOLD", "5"))
STALE_AFTER = int(os.getenv("AGORA_QUOTA_STALE", "7200"))   # 額度資料超過這麼久沒更新就標示可能過期（秒）
BLOCKED_FILE = AGORA_HOME / "blocked.json"   # 呼叫失敗判定為帳務或權限問題的一方：{party: {reason, message, at}}
PROBE_ENV = "AGORA_PROBE"


def _no_window() -> dict:
    """Windows：目前程序沒有主控台時（GetConsoleCP 為 0，例如被 DETACHED_PROCESS 或 GUI 程式啟動），
    主控台子程序會各開一個新視窗（Windows Terminal 會多出一個分頁），所以加 CREATE_NO_WINDOW 給它隱藏主控台；
    有主控台（含隱藏主控台）時子程序直接沿用，在終端機裡執行的行為（例如 Ctrl+C）不變"""
    if not sys.platform.startswith("win"):
        return {}
    try:
        import ctypes
        if ctypes.windll.kernel32.GetConsoleCP():
            return {}
    except (OSError, AttributeError):
        pass
    return {"creationflags": subprocess.CREATE_NO_WINDOW}


NO_WINDOW = _no_window()   # 每個 subprocess 呼叫都帶上：subprocess.run(..., **quota.NO_WINDOW)

try:
    AGORA_HOME.mkdir(exist_ok=True)
except OSError:  # 沙箱內的接手方可能無權建立
    pass


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            json.dump(data, handle, ensure_ascii=False)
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


def _try_write_json(path: Path, data: dict) -> bool:
    try:
        _write_json(path, data)
    except OSError as exc:
        summary = " ".join(str(exc).splitlines())
        print(f"警告：無法寫入快取 {path.name}（{summary}）", file=sys.stderr)
        return False
    return True


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _cli_excluded_roots(workspace=None) -> tuple[Path, ...]:
    dirs = (Path(workspace),) if workspace is not None else ()
    return executables.excluded_roots(*dirs)


def _resolve_cli(name: str, env_var: str, candidates: list[Path], workspace=None) -> str:
    excluded = _cli_excluded_roots(workspace)
    override = os.environ.get(env_var)
    if override:
        return str(executables.resolve_configured_executable(override, excluded, env_name=env_var))
    for candidate in candidates:
        resolved = executables.resolve_executable(candidate, excluded)
        if resolved is not None:
            return str(resolved)
    found = executables.resolve_trusted_executable(name, excluded)
    if found is not None:
        return str(found)
    raise FileNotFoundError(f"找不到 {name} CLI（已排除工作區與受控目錄）")


def find_claude(workspace=None) -> str:
    target_name = "claude.exe" if sys.platform.startswith("win") else "claude"
    ext_dir = Path.home() / ".vscode" / "extensions"
    candidates = [p for p in ext_dir.glob("anthropic.claude-code-*/resources/native-binary/*") if p.name == target_name]

    def version(p: Path):
        m = re.search(r"claude-code-([\d.]+)", str(p))
        return tuple(int(x) for x in m.group(1).split(".")) if m else ()

    candidates.sort(key=version, reverse=True)
    return _resolve_cli("claude", "CLAUDE_PATH", candidates, workspace=workspace)


# ───────────────────────── Claude ─────────────────────────

def windows_from_rate_limit_info(info: dict) -> dict:
    """stream-json 的 rate_limit_info → 快照格式（utilization 是 0~1 的比例）"""
    windows = {}
    for key, w in (info.get("unifiedWindows") or {}).items():
        if key in ("five_hour", "seven_day") and isinstance(w, dict) and "utilization" in w:
            windows[key] = {"used_percentage": round(w["utilization"] * 100, 1), "resets_at": w.get("resetsAt")}
    if not windows and info.get("rateLimitType") in ("five_hour", "seven_day") and "utilization" in info:
        windows[info["rateLimitType"]] = {
            "used_percentage": round(info["utilization"] * 100, 1), "resets_at": info.get("resetsAt")}
    return windows


def write_claude_snapshot(windows: dict, source: str) -> bool:
    if windows:
        return _try_write_json(CLAUDE_SNAPSHOT, {"updated_at": int(time.time()), "source": source, **windows})
    return True


_LAST_CLAUDE_ERROR: str | None = None


def probe_claude(timeout: int = 90, workspace=None) -> bool:
    """用 Haiku 發一個不帶工具的極短請求，從 rate_limit_event 取得用量"""
    global _LAST_CLAUDE_ERROR
    _LAST_CLAUDE_ERROR = None
    if sandbox.network_restricted():
        return False
    try:
        claude_bin = find_claude(workspace=workspace) if workspace is not None else find_claude()
        cmd = [claude_bin, "-p", "ok", "--model", "haiku", "--output-format", "stream-json",
               "--verbose", "--tools", "", "--no-session-persistence", "--settings", '{"disableAllHooks": true}']
        proc = subprocess.run(cmd, cwd=AGORA_HOME, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, env={**os.environ, PROBE_ENV: "1"}, **NO_WINDOW)
    except FileNotFoundError as exc:
        _LAST_CLAUDE_ERROR = str(exc) or "找不到 claude CLI"
        return False
    except Exception:
        return False
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "rate_limit_event":
            return write_claude_snapshot(windows_from_rate_limit_info(event.get("rate_limit_info") or {}), "probe")
    return False


CLAUDE_WINDOW_LABELS = {
    "five_hour": "5 小時",
    "seven_day": "7 天",
}


def claude_usage() -> dict | None:
    """回傳最緊的視窗：{remaining_pct, resets_at, window, window_label, windows, updated_at}"""
    snap = _read_json(CLAUDE_SNAPSHOT)
    if not snap:
        return None
    now = time.time()
    candidates = []
    windows = {}
    for key in ("five_hour", "seven_day"):
        w = snap.get(key)
        if not isinstance(w, dict) or w.get("used_percentage") is None:
            continue
        label = CLAUDE_WINDOW_LABELS.get(key, key)
        if w.get("resets_at") and w["resets_at"] < now:
            win_data = {"window": key, "label": label, "remaining_pct": 100.0, "resets_at": None}
        else:
            win_data = {"window": key, "label": label, "remaining_pct": round(100 - w["used_percentage"], 1),
                        "resets_at": w.get("resets_at")}
            candidates.append(win_data)
        windows[key] = win_data
    if candidates:
        result = dict(min(candidates, key=lambda c: c["remaining_pct"]))
    else:
        result = {"window": None, "label": None, "remaining_pct": 100.0, "resets_at": None}
    result["window_label"] = result.get("label")
    result["windows"] = windows
    result["updated_at"] = snap.get("updated_at")
    return result


# ───────────────────────── Codex ─────────────────────────

CODEX_SESSIONS = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "sessions"
CODEX_SNAPSHOT = AGORA_HOME / "codex_quota.json"


def find_codex(workspace=None) -> str:
    target_name = "codex.exe" if sys.platform.startswith("win") else "codex"
    ext_dir = Path.home() / ".vscode" / "extensions"
    candidates = [p for p in ext_dir.glob("openai.chatgpt-*/bin/*/codex*") if p.name == target_name]

    def version(p: Path):
        m = re.search(r"chatgpt-([\d.]+)", str(p))
        return tuple(int(x) for x in m.group(1).split(".") if x.isdigit()) if m else ()

    candidates.sort(key=version, reverse=True)
    return _resolve_cli("codex", "CODEX_PATH", candidates, workspace=workspace)


def _codex_limits_from_file(path: Path) -> dict | None:
    """讀一個 Codex 工作階段檔裡最後一筆 rate_limits"""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return None
    for line in reversed(lines):
        if '"rate_limits"' not in line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        stack = [obj]
        while stack:  # rate_limits 的巢狀位置隨版本不同，遞迴尋找
            cur = stack.pop()
            if isinstance(cur, dict):
                if isinstance(cur.get("rate_limits"), dict):
                    return cur["rate_limits"]
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
    return None


def _codex_snapshot_from_session(thread_id: str | None = None) -> dict | None:
    if not CODEX_SESSIONS.exists():
        return None
    pattern = f"*/*/*/rollout-*{thread_id}.jsonl" if thread_id else "*/*/*/rollout-*.jsonl"
    files = sorted(CODEX_SESSIONS.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)[:5]
    for f in files:
        limits = _codex_limits_from_file(f)
        if limits:
            windows = {}
            for key in ("primary", "secondary"):
                w = limits.get(key)
                if isinstance(w, dict) and w.get("used_percent") is not None:
                    windows[key] = {"used_percentage": float(w["used_percent"]), "resets_at": w.get("resets_at"),
                                    "window_minutes": w.get("window_minutes")}
            if windows:
                return {"updated_at": int(f.stat().st_mtime), "plan": limits.get("plan_type"), **windows}
    return None


def update_codex_snapshot_from_session(thread_id: str | None = None) -> bool:
    """從指定（或最近一次）的 Codex 工作階段讀出額度並快取"""
    snapshot = _codex_snapshot_from_session(thread_id)
    if snapshot is None:
        return False
    return _try_write_json(CODEX_SNAPSHOT, snapshot)


def codex_window_label(key: str, minutes: int | None) -> str:
    if minutes:
        if minutes == 300:
            return "5 小時"
        if minutes == 10080:
            return "7 天"
        if minutes % 1440 == 0:
            return f"{minutes // 1440} 天"
        if minutes % 60 == 0:
            return f"{minutes // 60} 小時"
        return f"{minutes} 分鐘"
    return "主要" if key == "primary" else "次要"


def codex_usage() -> dict | None:
    """回傳最緊的視窗：{remaining_pct, resets_at, window, window_label, windows, plan, updated_at}"""
    snap = _read_json(CODEX_SNAPSHOT)
    if not snap:
        snap = _codex_snapshot_from_session()
        if snap:
            try:
                _write_json(CODEX_SNAPSHOT, snap)
            except OSError:
                pass
    if not snap:
        return None
    now = time.time()
    candidates = []
    windows = {}
    for key in ("primary", "secondary"):
        w = snap.get(key)
        if not isinstance(w, dict) or w.get("used_percentage") is None:
            continue
        minutes = w.get("window_minutes")
        label = codex_window_label(key, minutes)
        if w.get("resets_at") and w["resets_at"] < now:
            win_data = {"window": key, "label": label, "remaining_pct": 100.0, "resets_at": None, "window_minutes": minutes}
        else:
            win_data = {"window": key, "label": label, "remaining_pct": round(100 - w["used_percentage"], 1),
                        "resets_at": w.get("resets_at"), "window_minutes": minutes}
            candidates.append(win_data)
        windows[key] = win_data
    if candidates:
        result = dict(min(candidates, key=lambda c: c["remaining_pct"]))
    else:
        result = {"window": None, "label": None, "remaining_pct": 100.0, "resets_at": None}
    result["window_label"] = result.get("label")
    result["windows"] = windows
    result["plan"] = snap.get("plan")
    result["updated_at"] = snap.get("updated_at")
    return result


# ───────────────────────── Antigravity ─────────────────────────

AGY_SCHEMA = 3
AGY_WINDOW_LABELS = {"weekly": "每週", "5h": "5 小時"}
AGY_POOL_LABELS = {"gemini": "Gemini", "3p": "Claude / GPT"}
AGY_FAMILY_POOLS = {"gemini": "gemini", "orchestrator": "gemini", "claude": "3p", "gpt": "3p"}
_AGY_DESCRIPTION_PREFIX = "Models within this group:"
_AGY_EFFORT_SUFFIX = re.compile(
    r"(?:\s*\((?:low|medium|high|minimal|max|xhigh|thinking)\)|"
    r"[-\s]+(?:low|medium|high|minimal|max|xhigh|thinking))\s*$", re.I
)
_LAST_AGY_ERROR: str | None = None


def _agy_model_name(value: str) -> str:
    base = _AGY_EFFORT_SUFFIX.sub("", value.strip())
    return " ".join(re.findall(r"[^\W_]+", base.casefold()))


def _match_agy_pool(pools: dict, target: str) -> str | None:
    name = _agy_model_name(target)
    if not name:
        return None
    names = {name}

    def matches():
        return [key for key, pool in pools.items()
                if names.intersection(_agy_model_name(label) for label in pool.get("models", []))]

    matched = matches()
    if not matched:
        from agoralib import models
        catalog = (models.read_cache() or {}).get("antigravity") or {}
        for entry in catalog.get("models") or []:
            if _agy_model_name(entry["id"]) == name:
                names.add(_agy_model_name(entry["label"]))
        matched = matches()
    if matched:
        return matched[0] if len(matched) == 1 else None
    aliases = {AGY_FAMILY_POOLS.get(candidate.split()[0]) for candidate in names if candidate}
    aliases.discard(None)
    if len(aliases) == 1:
        key = aliases.pop()
        return key if key in pools else None
    return None


def _tightest_agy_window(windows) -> dict:
    return min(windows, key=lambda w: (w["remaining_pct"], -(w["resets_at"] or 0)))


def _agy_bucket_window(bucket: dict) -> dict:
    window = bucket["window"]
    fraction = bucket["remaining_fraction"]
    if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
        raise ValueError("invalid remaining_fraction")
    reset_time = bucket.get("reset_time")
    reset = None
    if reset_time is not None:
        dt = datetime.fromisoformat(reset_time.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = dt.timestamp()
        reset = int(ts) if ts > 0 else None
    return {"window": window, "label": AGY_WINDOW_LABELS[window],
            "remaining_pct": fraction * 100, "resets_at": reset}


def _parse_agy_pools(payload: dict) -> dict:
    groups = payload["command"]["data"]["groups"]
    if not isinstance(groups, list) or not groups:
        raise ValueError("missing groups")
    pools = {}
    for group in groups:
        buckets = group["buckets"]
        if not isinstance(buckets, list):
            raise ValueError("invalid buckets")
        windows = {}
        keys = set()
        for bucket in buckets:
            window = bucket["window"]
            key, sep, suffix = bucket["id"].rpartition("-")
            if not key or not sep or suffix != window or window in windows:
                raise ValueError("invalid bucket id")
            keys.add(key)
            windows[window] = _agy_bucket_window(bucket)
        if len(keys) != 1 or windows.keys() != AGY_WINDOW_LABELS.keys():
            raise ValueError("expected weekly and five-hour buckets for one pool")
        key = keys.pop()
        if key in pools:
            raise ValueError("duplicate quota pool")
        label = group.get("name") or key
        description = group.get("description") or ""
        models = []
        if description.startswith(_AGY_DESCRIPTION_PREFIX):
            models = [name.strip() for name in description[len(_AGY_DESCRIPTION_PREFIX):].split(",") if name.strip()]
        tightest = _tightest_agy_window(windows.values())
        pools[key] = {**tightest, "label": label, "short_label": AGY_POOL_LABELS.get(key, label),
                      "models": models, "windows": windows}
    return pools


def _configured_agy_model() -> str | None:
    """目前工作區設定的 Antigravity 模型（沒設定時回傳 None）"""
    try:
        from agoralib import config
        start = Path(os.getenv("AGORA_WORKSPACE") or os.getcwd()).resolve()
        root = config.find_root(start)
        if root:
            return (config.party_settings(root).get("antigravity") or {}).get("model")
    except Exception:
        pass
    return None


def query_antigravity(workspace=None) -> dict | None:
    """以 agy usage 查詢雙視窗額度。"""
    global _LAST_AGY_ERROR
    _LAST_AGY_ERROR = None
    if sandbox.network_restricted() or os.getenv("AGORA_INVOKED"):
        return None
    try:
        agy_bin = find_agy(workspace=workspace) if workspace is not None else find_agy()
        proc = subprocess.run([agy_bin, "usage", "--json"], capture_output=True, text=True,
                              encoding="utf-8", timeout=20, stdin=subprocess.DEVNULL, **NO_WINDOW)
        if proc.returncode:
            _LAST_AGY_ERROR = f"agy usage 失敗（exit {proc.returncode}）"
            return None
        pools = _parse_agy_pools(json.loads(proc.stdout))
    except subprocess.TimeoutExpired:
        _LAST_AGY_ERROR = "agy usage 逾時"
    except FileNotFoundError as exc:
        _LAST_AGY_ERROR = str(exc) or "找不到 agy CLI"
    except OSError:
        _LAST_AGY_ERROR = "無法執行 agy usage"
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        _LAST_AGY_ERROR = "agy usage 的 JSON 格式不符預期"
    else:
        return {"schema": AGY_SCHEMA, "source": "agy-usage", "updated_at": int(time.time()), "pools": pools}
    return None


def find_agy(workspace=None) -> str:
    name = "agy.exe" if sys.platform.startswith("win") else "agy"
    default = Path.home() / ".gemini" / "bin" / name
    return _resolve_cli("agy", "AGY_PATH", [default], workspace=workspace)


def _agy_pool_usage(usage: dict, key: str, *, for_dispatch: bool = False) -> dict:
    pool = usage["pools"][key]
    windows = pool.get("windows", {})
    tightest = pool
    if for_dispatch and windows:
        now = time.time()
        unexpired = [w for w in windows.values() if not w["resets_at"] or w["resets_at"] > now]
        if unexpired:
            tightest = _tightest_agy_window(unexpired)
    window = tightest.get("window")
    label = pool.get("short_label") or pool.get("label") or key
    return {**usage, "pool": key, "remaining_pct": tightest["remaining_pct"], "resets_at": tightest.get("resets_at"),
            "window": window, "window_label": f"{label} {windows[window]['label']}" if window else label,
            "windows": windows}


def antigravity_usage(model: str | None = None) -> dict | None:
    """讀取快取並選出顯示用額度池。"""
    cache = _read_json(AGY_CACHE)
    if not isinstance(cache, dict) or not isinstance(cache.get("pools"), dict):
        return None
    pools = {key: pool for key, pool in cache["pools"].items()
             if isinstance(pool, dict) and isinstance(pool.get("remaining_pct"), (int, float))}
    if not pools:
        return None
    configured = model or _configured_agy_model()
    key = _match_agy_pool(pools, configured) if configured and cache.get("schema") == AGY_SCHEMA else None
    if model and not key:
        return None
    if not key:
        preferred = os.getenv("AGORA_AGY_POOL") or "gemini"
        key = (preferred if preferred in pools else _match_agy_pool(pools, preferred))
        key = key or min(pools, key=lambda k: pools[k]["remaining_pct"])
    meta = {name: cache.get(name) for name in ("schema", "source", "updated_at", "last_error", "last_error_at")}
    return _agy_pool_usage({**meta, "pools": pools, "configured_model": configured}, key)


# ───────────────────────── 更新與摘要 ─────────────────────────

def _record_agy_error(error: str) -> None:
    """更新失敗時將診斷資訊寫入快取（保留既有 pools 與 updated_at）"""
    cache = _read_json(AGY_CACHE)
    if not isinstance(cache, dict):
        cache = {}
    cache["last_error"] = error
    cache["last_error_at"] = int(time.time())
    _try_write_json(AGY_CACHE, cache)


def refresh(force: bool = False, min_interval: int = 60, workspace=None) -> None:
    """重新查詢兩方並寫入快取；多個呼叫者同時觸發時只跑一次"""
    if sandbox.network_restricted():
        return
    if os.getenv("AGORA_INVOKED"):
        return  # 接手方常在沙箱裡（如 Codex workspace-write），寫不到 ~/.agora；只讀快取，由主程序負責更新
    if not force and REFRESH_LOCK.exists() and time.time() - REFRESH_LOCK.stat().st_mtime < min_interval:
        return
    try:
        REFRESH_LOCK.write_text(str(os.getpid()))
    except OSError:
        return
    agy = query_antigravity(workspace=workspace) if workspace is not None else query_antigravity()
    if agy:
        _try_write_json(AGY_CACHE, agy)
    elif _LAST_AGY_ERROR:
        _record_agy_error(_LAST_AGY_ERROR)
    update_codex_snapshot_from_session()
    if workspace is not None:
        probe_claude(workspace=workspace)
    else:
        probe_claude()


def is_stale(usage: dict | None, max_age: int) -> bool:
    if not usage or time.time() - (usage.get("updated_at") or 0) > max_age:
        return True
    return "pools" in usage and usage.get("schema") != AGY_SCHEMA


def wanted_max_age(*usages) -> int:
    """額度越低更新越頻繁"""
    low = min((u["remaining_pct"] for u in usages if u), default=100)
    return 180 if low < 20 else 600


def refresh_in_background():
    """丟到背景執行 refresh，不阻塞呼叫者（hook 用）"""
    if sandbox.network_restricted() or os.getenv("AGORA_INVOKED"):
        return
    if REFRESH_LOCK.exists() and time.time() - REFRESH_LOCK.stat().st_mtime < 120:
        return
    kwargs = {}
    if sys.platform.startswith("win"):
        # 隱藏主控台，refresh 呼叫的 CLI 才不會各開一個視窗（見 jobs.FLAGS）
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--refresh", "--quiet"],
                     cwd=AGORA_HOME, close_fds=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, **kwargs)


def fmt_time(ts) -> str:
    if not ts:
        return "未知"
    dt = datetime.fromtimestamp(ts)
    return dt.strftime("%H:%M") if dt.date() == datetime.now().date() else dt.strftime("%m/%d %H:%M")


def _age_duration(updated_at) -> str:
    if not updated_at:
        return "時間未知"
    seconds = max(0, time.time() - updated_at)
    minutes = int(seconds / 60)
    return f"{minutes} 分鐘前" if minutes < 120 else f"{minutes // 60} 小時前"


def age_text(updated_at) -> str:
    """「N 分鐘前」；超過 STALE_AFTER 改用小時並標示可能過期"""
    seconds = time.time() - (updated_at or 0)
    minutes = int(seconds / 60)
    text = f"{minutes} 分鐘前" if minutes < 120 else f"{minutes // 60} 小時前"
    return text + ("，可能過期" if seconds > STALE_AFTER else "")


def describe(name: str, usage: dict | None) -> str:
    if usage and usage.get("blocked"):
        b = usage["blocked"]
        return f"{name}：無法使用（{b.get('reason')}，{fmt_time(b.get('at'))} 偵測）"
    if not usage:
        return f"{name}：無資料"
    now = time.time()
    updated_at = usage.get("updated_at")
    stale = is_stale(usage, STALE_AFTER) or bool(usage.get("resets_at") and usage["resets_at"] <= now)
    if stale:
        return f"{name}：額度未知（上次 {usage['remaining_pct']:.0f}%，{_age_duration(updated_at)}）"
    win_tag = f"{usage['window_label']}，" if usage.get("window_label") and usage.get("window") else ""
    extra = ""
    if usage.get("pools") and usage.get("windows"):
        others = [f"{w['label']} 剩 {w['remaining_pct']:.0f}%（{fmt_time(w.get('resets_at'))} 重置）"
                  for k, w in usage["windows"].items() if k != usage.get("window")]
        if others:
            extra = "；" + "、".join(others)
    return (f"{name} 剩 {usage['remaining_pct']:.0f}%（{win_tag}{fmt_time(usage.get('resets_at'))} 重置{extra}，"
            f"{age_text(usage.get('updated_at'))}）")


def low(usage: dict | None) -> bool:
    """速率或週期額度低於門檻（等重置就會恢復）"""
    return bool(usage) and usage["remaining_pct"] < THRESHOLD_PCT


def unavailable(usage: dict | None) -> bool:
    """不該分派給它：額度低於門檻，或被標記為帳務／權限問題（blocked）"""
    return low(usage) or bool(usage and usage.get("blocked"))


# ───────────────────────── 帳務或權限問題（blocked） ─────────────────────────

def billing_reason(message: str) -> str:
    """帳務或權限錯誤的簡短說明（顯示用）"""
    m = (message or "").lower()
    if "（auth）" in m or "authentication failed" in m:
        return "驗證失敗（auth）"
    if "credit" in m:
        return "workspace 沒有 credits" if "workspace" in m else "credits 已用完"
    if "insufficient_quota" in m:
        return "帳戶額度不足（insufficient_quota）"
    if "billing" in m or "payment" in m:
        return "帳務或付款問題"
    if "subscription" in m:
        return "訂閱問題"
    return "帳務或權限問題"


def blocked_all() -> dict:
    return _read_json(BLOCKED_FILE) or {}


def blocked(party: str) -> dict | None:
    return blocked_all().get(party)


def mark_blocked(party: str, message: str, reason: str | None = None) -> dict:
    """記下這一方暫時不能用（直到下一次成功呼叫，或 agora quota --unblock）"""
    data = blocked_all()
    data[party] = {"reason": reason or billing_reason(message), "message": (message or "")[:500], "at": int(time.time())}
    _try_write_json(BLOCKED_FILE, data)
    return data[party]


def clear_blocked(party: str) -> bool:
    data = blocked_all()
    if party not in data:
        return False
    data.pop(party)
    return _try_write_json(BLOCKED_FILE, data)


USAGE = {"claude": claude_usage, "antigravity": antigravity_usage, "codex": codex_usage}
LABELS = {"claude": "Claude", "antigravity": "Antigravity", "codex": "Codex"}


def usage(party: str) -> dict | None:
    """額度；被標記為帳務／權限問題時附上 blocked（額度數字仍照原來的來源，但這一方實際上不能用）"""
    result = USAGE[party]()
    mark = blocked(party)
    if mark:
        result = {**(result or {"remaining_pct": 0.0, "resets_at": None, "window": None, "window_label": None,
                                "updated_at": mark.get("at")}), "blocked": mark}
    return result


def usage_for(party: str, model: str | None = None) -> dict | None:
    """回傳指定模型的額度，Antigravity 無法確認額度池時維持未知。"""
    u = usage(party)
    if party != "antigravity" or not u:
        return u
    pools = u.get("pools") or {}
    target = model or u.get("configured_model")
    if u.get("schema") == AGY_SCHEMA:
        key = _match_agy_pool(pools, target) if target else u.get("pool")
        if key in pools:
            return _agy_pool_usage(u, key, for_dispatch=True)
    if u.get("blocked"):
        return {**u, "remaining_pct": 0.0, "resets_at": None, "pool": None,
                "window": None, "window_label": None, "windows": {}}
    return None


def all_usage() -> dict:
    return {p: usage(p) for p in USAGE}


def main(argv=None, workspace=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--unblock" in argv:
        party = argv[argv.index("--unblock") + 1] if argv.index("--unblock") + 1 < len(argv) else ""
        if party not in USAGE:
            sys.exit(f"--unblock 要指定 {'、'.join(USAGE)} 其中之一。")
        print(f"已清除 {LABELS[party]} 的無法使用標記。" if clear_blocked(party) else f"{LABELS[party]} 沒有無法使用標記。")
        return
    refreshed = False
    if "--refresh" in argv:
        refresh(force=True, workspace=workspace) if workspace is not None else refresh(force=True)
        refreshed = True
        if "--quiet" in argv:
            return
    usages = all_usage()
    if "--refresh" not in argv and any(is_stale(usages[p], 600) for p in ("claude", "antigravity")):
        refresh(force=True, workspace=workspace) if workspace is not None else refresh(force=True)
        refreshed = True
        usages = all_usage()
    if "--json" in argv:
        print(json.dumps({**usages, "threshold_pct": THRESHOLD_PCT}, ensure_ascii=False, indent=2))
        return
    for party, u in usages.items():
        print(describe(LABELS[party], u))
        if party == "antigravity" and refreshed and _LAST_AGY_ERROR:
            print(f"  （更新失敗：{_LAST_AGY_ERROR}）")
        if party == "claude" and refreshed and _LAST_CLAUDE_ERROR:
            print(f"  （更新失敗：{_LAST_CLAUDE_ERROR}）")
        if party != "antigravity" and u and u.get("windows") and len(u["windows"]) > 1:
            details = "、".join(f"{w.get('full_label') or w['label']} 剩 {w['remaining_pct']:.0f}%（{fmt_time(w.get('resets_at'))} 重置）"
                               for w in u["windows"].values())
            print(f"  各視窗明細：{details}")
        if party == "antigravity" and u and u.get("pools"):
            others = "、".join(f"{v.get('label') or k} {v['remaining_pct']:.0f}%"
                               for k, v in u["pools"].items() if k != u.get("pool"))
            if others:
                print(f"  其他額度池：{others}")
    for party, u in usages.items():
        if u and u.get("blocked"):
            print(f"⛔ {LABELS[party]} 呼叫失敗需要人工處理：{u['blocked'].get('message') or u['blocked'].get('reason')}")
            print(f"  處理後下一次成功呼叫會自動清除，或執行 agora quota --unblock {party}")
        elif low(u):
            print(f"⚠️ {LABELS[party]} 低於 {THRESHOLD_PCT:.0f}%")


if __name__ == "__main__":
    main()
