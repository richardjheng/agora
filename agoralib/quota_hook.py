"""
額度提醒 hook：讀快取（必要時在背景更新），把三方剩餘額度與交接指示注入給 agent。

  python <agora>/agoralib/quota_hook.py claude-prompt   # Claude Code UserPromptSubmit：每次都附一行額度
  python <agora>/agoralib/quota_hook.py claude-tool     # Claude Code PostToolUse：只在需要交接/停工時提醒
  python <agora>/agoralib/quota_hook.py agy-pre         # Antigravity PreInvocation：首次呼叫附額度，需要時提醒
  python <agora>/agoralib/quota_hook.py agy-tool        # Antigravity PreToolUse（子代理工具）：Agora 設定不允許時擋下
  python <agora>/agoralib/quota_hook.py codex-prompt    # Codex UserPromptSubmit：同 claude-prompt

使用者自己開的對話（不是被 Agora 呼叫的）另外附上依勾選分工的指示（見 routing.py）。

只讀檔案、不做網路請求，確保 hook 本身很快；快取過期時另開背景程序更新。
"""

from __future__ import annotations   # 支援 Python 3.9（型別標註用到 X | None）

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agoralib import completions, config, consent, quota, routing, shares, trust  # noqa: E402

STATE_FILE = quota.AGORA_HOME / "hook_state.json"
NAMES = quota.LABELS


def load_state() -> dict:
    return quota._read_json(STATE_FILE) or {}


def save_state(state: dict):
    try:
        quota._write_json(STATE_FILE, state)
    except OSError:
        pass


def advice(me: str, usages: dict, weights: dict | None = None, work: dict | None = None) -> tuple[str | None, str | None]:
    """回傳 (提醒等級, 指示文字)；等級用來避免同一個重置週期內重複提醒。
    hook 只檢查是否有人合格；實際接手方由 assign 在專案鎖內依比例輪流挑選，不預先消耗排程。"""
    weights, work = weights or {}, work or {}
    mine = usages.get(me)
    if not quota.low(mine):
        return None, None
    if os.getenv("AGORA_INVOKED"):
        # 自己就是接手方：不再往回交接，寫好進度就停
        return f"worker-{mine.get('resets_at')}", (
            f"⚠️ 你（{NAMES[me]}）的額度剩 {mine['remaining_pct']:.0f}%。完成目前這一小步後，"
            f"把交接說明寫進進度檔，回覆最後一行寫「【額度不足】」並結束。")
    others = {p: u for p, u in usages.items() if p != me and u and weights.get(p, 1) > 0 and not u.get("blocked")}
    my_reset = mine.get("resets_at")
    if not others:
        return f"none-{my_reset}", (
            f"⚠️ {NAMES[me]} 額度剩 {mine['remaining_pct']:.0f}%（{quota.fmt_time(my_reset)} 重置），"
            f"此專案沒有其他可接手的 AI（未啟用或分配比例為 0）。依 relay skill 把目前進度寫進 Agora 討論串，"
            f"回報沒有合格接手方後退出，不等待重置，也不自行實作。")
    if not shares.eligible(others, weights, others):
        return f"all-{my_reset}", (
            f"⚠️ 沒有合格接手方（額度不足、未知、過期或無法使用）。"
            f"依 relay skill 把目前進度寫進 Agora 討論串後回報退出，不等待重置，也不自行實作。")
    return f"self-{my_reset}", (
        f"⚠️ {NAMES[me]} 額度剩 {mine['remaining_pct']:.0f}%（{quota.fmt_time(my_reset)} 重置），"
        f"立即依 relay skill 寫工作單交接（assign 預設不寫 --to，由 Agora 額度篩選後依比例輪流挑選），然後停止工作。")


def project_root() -> Path | None:
    start = os.getenv("CLAUDE_PROJECT_DIR") or None
    explicit = bool(os.getenv("AGORA_WORKTREE") or os.getenv("AGORA_WORKSPACE"))
    root = config.resolve_control_root(config.resolve_root(start=Path(start) if start else None))
    if os.getenv("AGORA_WORKTREE") and os.getenv("AGORA_CONTROL_ROOT"):
        return root
    if not (root / ".agora").is_dir():
        return None
    if not explicit and config.is_global_agora_dir(root / ".agora"):
        return None
    if not explicit:
        # 測試將 HOME 指向暫存目錄時，不要從暫存路徑往上把真實家目錄誤判為專案工作區
        try:
            temp_dir = Path(tempfile.gettempdir()).resolve()
            resolved_root = root.resolve()
            if resolved_root != temp_dir and temp_dir.is_relative_to(resolved_root):
                return None
        except OSError:
            pass
    return root


def project_parties() -> list:
    """目前專案啟用的 AI：只在這些 AI 之間提醒交接（找不到專案設定時視為全部啟用）"""
    root = project_root()
    return config.enabled(root) if root else list(quota.USAGE)


def routing_line(me: str, prompt: str = "") -> str | None:
    """依勾選分工的指示；被 Agora 呼叫的回覆、斜線指令（例如 /code-review）不附"""
    root = project_root()
    if os.getenv("AGORA_INVOKED") or prompt.lstrip().startswith("/") or not root:
        return None
    return routing.instruction(me, config.enabled(root), config.shares(root))


def consent_summary_line(me: str, root: Path | None) -> str | None:
    """Codex 側若有有效外送同意紀錄，注入單行摘要；Claude 與 Antigravity 不附。"""
    if me != "codex" or not root or os.getenv("AGORA_INVOKED"):
        return None
    try:
        record = consent.active(root)
        if not record:
            return None
        line = consent.summary(record)
        return f"【外送同意】{line}" if line else None
    except Exception:
        return None


def _hook_payload_output(mode: str, payload: dict, *, status: str | None = None, text: str | None = None,
                         route: str | None = None, consent_line: str | None = None,
                         notice: str | None = None, already: bool = False) -> dict:
    if mode in ("claude-prompt", "codex-prompt"):
        lines = [line for line in (status, text, route, consent_line, notice) if line]
        return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "\n".join(lines)}} if lines else {}
    if mode == "claude-tool":
        msgs = ([status, text] if status and text and not already else []) + ([notice] if notice else [])
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "\n".join(msgs)}} if msgs else {}
    first = payload.get("invocationNum", 1) <= 1
    msgs = [status] if (first and status) else []
    if text and (first or not already):
        msgs.append(text)
    if first and route:
        msgs.append(route)
    if notice:
        msgs.append(notice)
    return {"injectSteps": [{"ephemeralMessage": "\n".join(msgs)}]} if msgs else {}


def _write_json_out(out: dict) -> None:
    sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.flush()


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "claude-prompt"
    if mode == "agy-tool":
        # 只有被 Agora 呼叫、且此專案設定不允許內建子代理時（環境變數 AGORA_SUBAGENTS=0）才擋；使用者自己開的不受影響
        out = ({"decision": "deny", "reason": "使用者設定這次不允許啟動內建子代理，請改用自己的工具完成。"}
               if os.getenv("AGORA_SUBAGENTS") == "0" else {"decision": "allow"})
        sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
        return
    try:
        (quota.AGORA_HOME / f"last_hook_{mode}").touch()  # 診斷用：確認 hook 有在執行
    except OSError:
        pass
    if os.getenv(quota.PROBE_ENV):
        print("{}")
        return
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
    except Exception:
        payload = {}

    me = "antigravity" if mode.startswith("agy") else "codex" if mode.startswith("codex") else "claude"
    root = project_root()
    if root is not None and not trust.is_trusted(root):
        has_state = (root / ".agora" / "threads").is_dir() or (root / ".agora" / "completions").is_dir()
        if not has_state or os.getenv("AGORA_INVOKED"):
            sys.stdout.buffer.write(b"{}\n")
            sys.stdout.buffer.flush()
            return
        # 未信任時不使用工作區設定產生路由或分工提示。
        # 完成通知只讀取 Agora 的執行紀錄，仍照常向使用者回報。
        usages = quota.all_usage()
        status = "【額度】" + "｜".join(quota.describe(NAMES[k], u) for k, u in usages.items())
        emitted = False

        def emit_completions(items):
            nonlocal emitted
            if items:
                notice = "【Agora】上次回報後已結束的分派／討論：" + "；".join(
                    completions.describe(item) for item in items
                )
                out = _hook_payload_output(mode, payload, status=status, notice=notice)
            else:
                out = {}
            _write_json_out(out)
            emitted = True

        try:
            completions.deliver(root, emit_completions)
        except (OSError, ValueError, TimeoutError) as exc:
            print(f"Agora 完成補報暫不可用：{exc}", file=sys.stderr)
            if not emitted:
                fallback = _hook_payload_output(mode, payload, status=status) if mode in ("claude-prompt", "codex-prompt") else {}
                _write_json_out(fallback)
        return

    parties = set(project_parties()) | {me}
    usages = {p: u for p, u in quota.all_usage().items() if p in parties}
    max_age = quota.wanted_max_age(*usages.values())
    if any(quota.is_stale(usages[p], max_age) for p in ("claude", "antigravity") if p in usages):
        try:
            quota.refresh_in_background()
        except OSError:
            pass

    level, text = advice(me, usages, config.shares(root) if root else None, shares.recent_work(root) if root else None)
    status = "【額度】" + "｜".join(quota.describe(NAMES[k], u) for k, u in usages.items())

    state = load_state()
    key = f"{me}-alerted"
    already = level is not None and state.get(key) == level
    if level and not already:
        state[key] = level
        save_state(state)

    emitted = False

    def emit(items):
        nonlocal emitted
        notice = ("【Agora】上次回報後已結束的分派／討論："
                  + "；".join(completions.describe(item) for item in items)) if items else None
        route = routing_line(me, str(payload.get("prompt") or "")) if mode in ("claude-prompt", "codex-prompt") else (routing_line(me) if mode == "agy-pre" else None)
        consent_line = consent_summary_line(me, root) if mode in ("claude-prompt", "codex-prompt") else None
        out = _hook_payload_output(
            mode, payload, status=status, text=text, route=route, consent_line=consent_line, notice=notice, already=already
        )
        _write_json_out(out)
        emitted = True

    if root and not os.getenv("AGORA_INVOKED"):
        try:
            completions.deliver(root, emit)
        except (OSError, ValueError, TimeoutError) as exc:
            # Keep the ordinary hook usable; never discard an unreadable ledger.
            print(f"Agora 完成補報暫不可用：{exc}", file=sys.stderr)
            if not emitted:
                emit([])
    else:
        emit([])


if __name__ == "__main__":
    main()
