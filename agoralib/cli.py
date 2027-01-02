"""
Agora：讓 Claude Code、Antigravity、Codex（與使用者）在同一個工作區討論、分派工作、完成任務。

討論：任一方在討論串發言並指定由誰回覆（或全部 AI 依序回覆）；工具呼叫對方的 CLI，
      把對方還沒看過的訊息一次轉過去。每個討論串對每個 AI 各保留一段對話。
分派：assign 把工作交給某一方在背景執行；接手方每完成一小步就寫進度、檢查是否被叫停、
      檢查自己的額度；額度用完會等到重置後再繼續。recall 收回。

討論與分派都在獨立的背景程序執行（見 jobs.py），呼叫者被終止（例如關掉 VSCode 視窗）時不受影響；
呼叫者只負責顯示進度，中斷後可用 wait 重新接上。

討論串存在 <工作區>/.agora/threads/<id>/：state.json（程式用）、transcript.md（給人看）、
job.json / job.log（討論的背景程序）、progress.md / control.json / worker.log（分派工作時）、
live/discussion.md、live/work.md（回覆進行中的內容，完成後刪除）。
"""

import argparse
import errno
import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

try:
    import tomllib
except ImportError:  # Python 3.9 and 3.10
    tomllib = None

from agoralib import __version__, approval, bridge, checkqueue, checksummary, commitdoc, completions, config, consent, ghapp, jobs, machine, merge, models, prune, quota, report, routing, sandbox, shares, snapshot, targeted, timeline, trust, worktree
from agoralib import baseline as failure_baseline
from agoralib import detach, executables
from agoralib.atomicfile import atomic_write_text
from agoralib.parties import (AGORA_ROOT as AGORA_ROOT_DIR, AI_PARTIES, CALLERS, HUMAN, NAMES,
                              LOCKED_ENV, NESTED_ENV, CallError, Live, agora_cmd, canonical, find_agora, redact,
                              STREAM_INTERRUPTED, no_space_path, quote_path, AGY_SUBAGENT_TOOLS)

TIMEOUT = int(os.getenv("AGORA_TIMEOUT", "600"))
WORK_TIMEOUT = int(os.getenv("AGORA_WORK_TIMEOUT", "7200"))
MAX_WORK_ROUNDS = int(os.getenv("AGORA_MAX_WORK_ROUNDS", "12"))
QUOTA_BACKOFF = int(os.getenv("AGORA_QUOTA_BACKOFF", "900"))   # 回報額度用盡、但查不到重置時間時，等多久再試
QUOTA_RETRIES = int(os.getenv("AGORA_QUOTA_RETRIES", "4"))     # 上述情況最多重試幾次，超過就判定失敗
CONSENSUS = "【已達成共識】"
UPGRADE = "【需要升級】"

DISCUSS_VERIFICATION_NOTE = (
    "需要執行程式比對、跑測試、查 Git 歷史或 GitHub issue 時，請列出具體項目交由主持方在有權限的環境代查。"
    "遇到工具權限阻擋時，請勿改用其他工具或指令規避。\n"
    "只能把實際完成的項目列為已驗證。若有未執行的驗證，每項請另起一行，使用以下格式：\n"
    "機械驗證未執行：<項目>（原因）"
)

PREAMBLE = """\
【Agora 討論環境說明】
你是 {me}，正透過 Agora 與 {others} 進行技術討論，{human} 會閱讀完整逐字稿，也可能插話。
工作區：{workspace}

討論規則：
1. 這是唯讀討論。請用讀檔與搜尋工具查證，不要建立、修改、刪除檔案或執行會改變狀態的指令；大檔／PDF 請分頁或搜尋定位，不要整份讀入。
2. 不要自行執行 agora.py 的討論或分派指令；你的回覆會由工具自動轉給其他人。
3. 用繁體中文、一般技術文風回覆。
4. 直接表達立場：同意就說同意並補充，不同意就說明理由；引用程式碼時標出 檔案:行號。對方的論點要先查證再接受。
5. 回覆盡量控制在 600 字內，結尾用一兩句話總結立場或待解問題；認為已達成共識時，另起一行以「【已達成共識】」開頭，接著寫共識內容。
   要所有參與的 AI 都接連寫出「【已達成共識】」才算達成；你仍有異議時就不要寫，並說明還差什麼。

""" + DISCUSS_VERIFICATION_NOTE + "\n\n討論主題：{topic}\n"

WORK_PREAMBLE = """\
【Agora 工作分派】
你是 {me}。{owner} 把下面的工作交給你（可能因為它額度不足，或依分工指派），請在範圍內完成。
{human} 已授權你在工作單列出的範圍內修改檔案。
工作區：{workspace}

界線（遇到需要越界的情況就停下來，寫進進度檔等 {human} 決定）：
- 只修改工作單範圍內的檔案，不要刪除範圍外的檔案。
- 若因允許修改範圍不足而暫停，請在進度檔用獨立一行 `需要範圍：a.py, tests/b.py` 列出需要的相對路徑，並以「【已暫停】」結束。
- 不要 git commit / push / reset / checkout / stash，不要安裝套件，不要讀寫 .env 或任何憑證。
- 不要執行會影響外部系統的動作（下單、發訊息、部署）。

終端指令只能用以下幾個，而且必須一字不差、不能加任何參數（部分 CLI 的權限是完整比對）：
`{agora} quota`（查額度）、{build_cmd}{test_cmd}`{agora} check`（工作區的驗證，例如語法檢查與測試）、`git status`、`git diff`、`git log`。
{file_rule}

工作方式：每完成一個小步驟（約 10~20 分鐘的工作量）就做以下三件事：
1. 在 {progress} 末尾追加一段：時間、完成了什麼、改了哪些檔案、下一步是什麼。{checkpoint_note}
2. 讀 {control}；若 "stop_requested" 為 true，把交接說明寫進進度檔後結束這一輪，最後一行寫「【已暫停】」。
3. 執行 `{agora} quota`；若你（{me}）的額度低於 {threshold:.0f}%，把交接說明寫進進度檔後結束，最後一行寫「【額度不足】」。
全部完成時，{finish_instruction}，在進度檔寫總結，回覆最後一行寫「【工作完成】」。
{check_note}若執行 `{agora} check`，可能因其他分派正在驗證而排隊，或測試本身耗時很長。排隊或執行中不要中斷，也不要因為耗時久就改判失敗。
這次的等級：{tier_line}。若判斷這個等級（模型）不足以完成，不要勉強：在進度檔寫明理由，回覆最後一行寫「【需要升級】」後結束。

以下是 {owner} 的工作單：
"""

SUMMARY_PROMPT = """\
【Agora 討論總結】
你是 {me}。請閱讀下面「{topic}」的完整討論逐字稿（共 {count} 則），整理成總結。
這是純整理：不要建立、修改、刪除任何檔案，也不要執行會改變狀態的指令；需要查證時用讀檔與搜尋工具。
工作區：{workspace}

請嚴格依照以下格式輸出，標題文字不要改；沒有內容的段落寫「無」：

## 共識
## 採納的意見
（誰提出、為什麼採納）
## 放棄的意見
（誰提出、為什麼放棄）
## 保留的異議
（尚未解決的分歧與各方理由）
## 互評發現的盲點
（某一方原本沒想到、經其他方指出才浮現的風險或遺漏；以及各方都沒處理、仍待確認的問題）
## 工作單
### 範圍
（要修改的檔案，用工作區相對路徑，例如 `src/app.py`；以及不能碰的檔案）
### 步驟
### 驗收條件
（可以執行的驗證方式，例如要通過的測試）

依論點與證據的品質取捨，不是依人數：少數意見的理由較充分時就採納它，並在「採納的意見」說明為什麼。
工作單要能直接交給另一個 AI 執行；討論沒有結論、不適合分派時，「## 工作單」底下只寫「無」。

以下是完整逐字稿：
"""

FILE_RULE = "列目錄、讀檔、搜尋、寫檔請用內建的檔案工具。"
# Codex 沒有內建的讀檔與搜尋工具，只能用終端指令讀（只照字面遵守白名單時會什麼都讀不到）；寫檔仍用 apply_patch，沙箱限制在工作區
FILE_RULES = {"codex": "Codex 沒有內建的讀檔工具：列目錄、讀檔、搜尋可以用唯讀的終端指令（例如 Get-Content、Get-ChildItem、rg、Select-String），"
                       "這些指令不受上面的白名單限制；但不能用終端指令建立、修改、刪除或移動檔案，寫檔一律用 apply_patch。"}

CONTINUE_PROMPT = """\
【Agora 工作分派・繼續】
請先讀 {progress} 與 {control}，從上次停下的地方繼續。界線與工作方式和第一輪相同：
每完成一小步就更新進度檔、檢查 control.json、執行 `{agora} quota`。{checkpoint_note}
{check_note}若執行 `{agora} check`，排隊或執行中不要中斷，也不要因為耗時久就改判失敗。
若因允許修改範圍不足而暫停，在進度檔用獨立一行 `需要範圍：a.py, tests/b.py` 列出需要的相對路徑。結束時最後一行寫「【工作完成】」「【已暫停】」「【額度不足】」或「【需要升級】」。
"""


# ───────────────────────── 工作區與討論串 ─────────────────────────

def resolve_workspace(arg: Optional[str]) -> Path:
    return config.resolve_root(arg)


class Workspace:
    def __init__(self, root: Path):
        self.root = root
        self.control_root = config.resolve_control_root(root)
        self.home = self.control_root / ".agora"
        self.threads = self.home / "threads"

    def config_path(self) -> Path:
        return config.config_path(self.control_root)

    def config(self) -> dict:
        return config.load(self.control_root)

    def enabled(self) -> List[str]:
        return config.enabled(self.control_root)

    def resolve_thread(self, ref: str) -> Path:
        threads = sorted(p for p in self.threads.glob("*") if (p / "state.json").exists()) \
            if self.threads.exists() else []
        if not threads:
            sys.exit(f"{self.root} 尚無任何討論串，請先執行 new。")
        if ref == "latest":
            return max(threads, key=lambda p: (p / "state.json").stat().st_mtime)
        matches = [p for p in threads if p.name == ref] or [p for p in threads if p.name.startswith(ref)]
        if len(matches) != 1:
            sys.exit(f"找不到唯一符合「{ref}」的討論串：{[p.name for p in matches] or '無'}")
        return matches[0]


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def slugify(text: str) -> str:
    slug = re.sub(r"[^\w一-鿿-]+", "-", text.strip()).strip("-")
    return slug[:40] or "thread"


def load_state(thread: Path) -> dict:
    return json.loads((thread / "state.json").read_text(encoding="utf-8"))


def save_state(thread: Path, state: dict):
    atomic_write_text(thread / "state.json", json.dumps(state, ensure_ascii=False, indent=2))


LOCK_STALE = TIMEOUT + 120        # 鎖只包住讀改寫 state.json，留這麼久表示持有者已被強制結束
WORKER_LOCK_WAIT = LOCK_STALE + 60   # 接手程序寫入結果時願意等多久（超過 LOCK_STALE 就會接手過期的鎖，不會放棄）


@contextmanager
def thread_lock(thread: Path, wait: int = 30):
    """state.json 的讀改寫同時只允許一個程序；呼叫 AI 的 CLI 期間不要持有（可能要等好幾分鐘）"""
    lock = thread / ".lock"
    deadline = time.time() + wait
    while True:
        try:
            os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > LOCK_STALE:
                    lock.unlink(missing_ok=True)
                    continue
            except OSError:
                continue
            if time.time() > deadline:
                sys.exit("此討論串正被其他程序寫入，請稍後再試。")
            time.sleep(1)
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def git_status(root: Path) -> str:
    git_executable = executables.git(root)
    try:
        return subprocess.run([git_executable, "status", "--porcelain"], cwd=root, capture_output=True, text=True,
                              encoding="utf-8", timeout=30, **quota.NO_WINDOW).stdout
    except Exception:
        return ""


def append_transcript(thread: Path, text: str):
    with open(thread / "transcript.md", "a", encoding="utf-8") as f:
        f.write(text)


def stats_meta(entry: Optional[dict]) -> str:
    """逐字稿標題的子代理附註：有觀測到才寫（未觀測不寫成「沒使用」）"""
    sub = (entry or {}).get("subagents")
    if not sub or not sub.get("started"):
        return ""
    extra = "、".join(f"{label} {sub[k]}" for k, label in (("completed", "完成"), ("failed", "失敗")) if sub.get(k))
    return f"子代理 {sub['started']}" + (f"（{extra}）" if extra else "")


def model_label(requested: Optional[str], reported: Optional[str]) -> str:
    """顯示用的模型標示（逐字稿、status、面板共用同一規則；面板的 JS 版在 vscode/modellabel.js）：
    回報與請求相同 → 模型 X；請求是 CLI 預設 → 模型 X（CLI 預設）；不同 → 請求 A → 回報 B；
    沒有回報 → 請求 A（實際模型未回報）／CLI 預設（實際模型未回報）。不猜測，模型清單快取的預設值只算請求依據"""
    requested, reported = requested or None, reported or None
    if reported:
        if not requested:
            return f"模型 {reported}（CLI 預設）"
        return f"模型 {reported}" if requested == reported else f"請求 {requested} → 回報 {reported}"
    return f"請求 {requested}（實際模型未回報）" if requested else "CLI 預設（實際模型未回報）"


def call_meta(opts: dict, stats: Optional[dict], extra: str = "") -> str:
    """逐字稿標題：模型標示、推理強度（另外標示）、CLI 的其他資訊（時間、token 等）"""
    parts = [model_label(opts.get("model"), (stats or {}).get("model"))]
    if opts.get("effort"):
        parts.append(f"推理強度 {opts['effort']}")
    return ", ".join(parts + ([extra] if extra else []))


def add_message(thread: Path, state: dict, speaker: str, text: str, via_cli: bool = False, meta: str = "",
                stats: Optional[dict] = None, requested: Optional[dict] = None,
                display_name: Optional[str] = None):
    message = {"speaker": speaker, "text": text.strip(), "time": now_str(), "via_cli": via_cli}
    if display_name:
        message["display_name"] = display_name
    if requested is not None:   # 呼叫前請求的模型與推理強度（CLI 預設為 None）；實際回報在 stats.model
        message.update(model_requested=requested.get("model") or None, effort_requested=requested.get("effort") or None)
    if stats:   # 這次呼叫的用量紀錄（shares.record_call），之後可以統計
        message["stats"] = {k: v for k, v in stats.items() if k not in ("time", "thread")}
        meta = ", ".join(x for x in (meta, stats_meta(stats)) if x)
    state["messages"].append(message)
    label = display_name or NAMES.get(speaker, speaker)
    header = f"### {label} · {now_str()}" + (f"  _({meta})_" if meta else "")
    append_transcript(thread, f"\n{header}\n\n{text.strip()}\n")


def remember_failed_call(thread: Path, entry: dict):
    """失敗（例外、逾時）的呼叫也保存用量到 state.failed_calls（成功的跟著訊息存在 messages[].stats）"""
    try:
        with thread_lock(thread):
            state = load_state(thread)
            state.setdefault("failed_calls", []).append({k: v for k, v in entry.items() if k != "thread"})
            save_state(thread, state)
    except (OSError, KeyError, json.JSONDecodeError, SystemExit):   # 討論串被占用（thread_lock 逾時）時不中斷呼叫流程
        pass


def add_system_note(thread: Path, text: str):
    append_transcript(thread, "\n> " + text.replace("\n", "\n> ") + "\n")


def check_message_encoding(text: str, allow_lossy: bool) -> None:
    prose_lines = []
    fence_length = 0
    for line in text.splitlines():
        fence = re.fullmatch(r" {0,3}(`{3,})([^`]*)", line)
        if fence_length:
            if fence and len(fence[1]) >= fence_length and not fence[2].strip(" \t"):
                fence_length = 0
        elif fence:
            fence_length = len(fence[1])
        else:
            prose_lines.append(line)

    prose = "\n".join(prose_lines)
    question_marks = prose.count("?")
    non_whitespace = sum(not char.isspace() for char in prose)
    if question_marks >= 10 and question_marks * 10 >= non_whitespace * 3 and "??" in prose:
        if not allow_lossy:
            sys.exit(
                "訊息疑似編碼損壞（大量問號）。\n"
                "請在 PowerShell 使用管線前設定 "
                "$OutputEncoding = New-Object System.Text.UTF8Encoding($false)，"
                "或用編輯器／檔案工具以 UTF-8 寫檔後使用 --file。\n"
                "確認要原樣送出時，可加上 --allow-lossy。"
            )
    elif "\ufffd" in prose:
        print("警告：訊息含有 Unicode 取代字元 U+FFFD，請核對原始編碼。", file=sys.stderr)


def read_message(args) -> str:
    message = getattr(args, "message", None)
    file = getattr(args, "file", None)
    if message is not None and file is not None:
        sys.exit("--file 與 --message 擇一。")
    if message is not None:
        text = message
    elif file is not None:
        if file == "":
            sys.exit("--file 路徑不能是空字串。")
        text = Path(file).read_text(encoding="utf-8")
    else:
        text = sys.stdin.read()
    if not text.strip():
        sys.exit("訊息內容是空的。")
    # 背景程序讀取前景已檢查或明確允許的 job_input.md。
    if not os.getenv(jobs.JOB_ENV):
        check_message_encoding(text, getattr(args, "allow_lossy", False))
    return text


def read_optional_message(args) -> str:
    """讀取可選的補充說明（--message / --file）；兩者皆未提供時不讀 stdin，回傳空字串。"""
    if getattr(args, "message", None) is not None or getattr(args, "file", None) is not None:
        return read_message(args).strip()
    return ""


def parse_tier_pairs(items: Optional[List[str]]) -> dict:
    """["antigravity.heavy=gemini-4-argon-high", "claude.light=haiku:low"] → {"antigravity.heavy": "…", …}"""
    out = {}
    for item in items or []:
        key, sep, value = item.partition("=")
        party, _, level = key.partition(".")
        if not sep or not level:
            sys.exit(f"格式應為 <AI>.<{'|'.join(config.TIER_LEVELS)}>=<模型>[:<推理強度>]：{item}")
        out[f"{canonical(party.strip())}.{level.strip()}"] = value.strip()
    return out


def parse_pairs(items: Optional[List[str]]) -> dict:
    """["codex=gpt-5", "claude=opus"] → {"codex": "gpt-5", "claude": "opus"}"""
    out = {}
    for item in items or []:
        if "=" not in item:
            sys.exit(f"格式應為 <AI>=<值>：{item}")
        party, value = item.split("=", 1)
        party = canonical(party)
        if party not in AI_PARTIES:
            sys.exit(f"未知的 AI：{party}，可用：{list(AI_PARTIES)}")
        out[party] = value.strip()
    return out


def guard_nested():
    if os.getenv(NESTED_ENV):
        sys.exit("你是被 Agora 呼叫來的，回覆內容會自動轉給其他人，請直接回覆，不要再執行 agora.py 的討論或分派指令。")


def guard_network():
    """Foreground rejection before discussion/dispatch files or jobs are created."""
    try:
        sandbox.require_network()
    except CallError as exc:
        sys.exit(str(exc))


def is_agora_or_dispatch_env(ws: Optional["Workspace"] = None) -> bool:
    """是否處於 Agora 呼叫（AGORA_INVOKED=1）或分派 worktree／背景環境。"""
    if trust.is_agora_invocation():
        return True
    if ws is not None:
        try:
            if ws.root.resolve() != ws.control_root.resolve():
                return True
        except OSError:
            pass
    return False


def guard_user_only(action: str, ws: Optional["Workspace"] = None):
    """僅允許使用者本人於一般環境執行。"""
    if is_agora_or_dispatch_env(ws) or trust.is_ai_cli_session():
        sys.exit(f"只有使用者本人可以執行 {action}；AI 或分派環境禁止操作。")


def guard_host_only(action: str):
    """僅允許主持方於非分派環境執行（AGORA_INVOKED=1 或分派 worktree 環境拒絕）。"""
    guard_nested()
    if os.getenv(worktree.MANIFEST_ENV) or os.getenv(worktree.DISPATCH_ENV) or os.getenv(worktree.WORK_ENV):
        sys.exit(f"只有主持方可用 {action}。")


def require_workspace_trust(
    ws: "Workspace",
    *,
    frozen_commands: Optional[dict] = None,
    allow_interactive: bool = True,
) -> dict:
    """查核工作區信任；非互動一律拒絕，互動模式僅於使用者本人終端允許確認一次。"""
    interactive = allow_interactive and trust.is_interactive_session(is_ai_or_dispatch=is_agora_or_dispatch_env(ws))
    try:
        return trust.ensure_trusted(
            ws.control_root,
            interactive=interactive,
            frozen_commands=frozen_commands,
        )
    except trust.TrustError as exc:
        sys.exit(str(exc))


def _has_privilege_relaxation(ws: "Workspace") -> bool:
    try:
        cfg = config.load(ws.control_root, strict=True)
    except (OSError, ValueError):
        return True
    if not isinstance(cfg, dict):
        return True
    if cfg.get("add_dirs"):
        return True
    for s in config.party_settings(ws.control_root, cfg).values():
        if s.get("subagents") is True:
            return True
        if s.get("sandbox") not in (None, "workspace-write", "read-only"):
            return True
    return False


def validate_priority_args(
    priority: Optional[str],
    priority_reason: Optional[str],
    *,
    require_level: bool = False,
) -> Tuple[Optional[str], str]:
    reason = (priority_reason or "").strip()
    if priority is None:
        if require_level:
            raise ValueError("必須指定驗證優先序（normal 或 urgent）。")
        if reason:
            raise ValueError("--priority-reason 必須搭配 --priority 使用。")
        return None, ""
    level = checkqueue.normalize_priority(priority)
    if level == "urgent" and not reason:
        raise ValueError("--priority urgent 必須提供非空的 --priority-reason。")
    return level, reason


def format_priority_progress_line(dispatch_id: Optional[str], cp: dict, *, source: str = "") -> str:
    level_label = "急件（urgent）" if cp.get("level") == "urgent" else "一般（normal）"
    parts: List[str] = []
    if dispatch_id:
        parts.append(f"分派：{dispatch_id}")
    if source:
        parts.append(f"來源：{source}")
    parts.append(f"優先序：{level_label}")
    if cp.get("reason"):
        parts.append(f"理由：{cp['reason']}")
    if cp.get("by"):
        parts.append(f"操作者：{NAMES.get(cp['by'], cp['by'])}")
    return "；".join(parts)


def _is_check_interrupted(meta: Optional[dict]) -> bool:
    if not isinstance(meta, dict):
        return False
    if meta.get("commit_status") in checkqueue.RELAY_INTERRUPTED_STATUSES:
        return True
    cr = meta.get("check_result")
    return isinstance(cr, dict) and cr.get("status") in checkqueue.INTERRUPTED


def _finalize_relay_status(thread: Path, meta: Optional[dict], error) -> str:
    status = (meta or {}).get("commit_status")
    if status in ("needs_doc", "needs_doc_confirmation", "doc_disputed", "awaiting_acceptance"):
        return status
    if not error:
        return "done"
    if stop_requested(thread):
        return "stopped"
    if status in checkqueue.RELAY_INTERRUPTED_STATUSES:
        return status
    return "failed"


def _default_recovery_command(thread: Path, record: Optional[dict]) -> Optional[str]:
    if not isinstance(record, dict):
        return None
    existing = record.get("recovery_command")
    if existing:
        return str(existing)
    did = record.get("dispatch_id")
    if not did:
        return None
    return f'agora finalize "{thread.name}" --dispatch-id {did}'


def report_draft_summary(draft: Optional[dict]) -> Optional[dict]:
    """將 report.create_draft 回傳結果轉為共用欄位 report_draft 格式。"""
    if not isinstance(draft, dict) or not draft.get("id"):
        return None
    meta = draft.get("meta") if isinstance(draft.get("meta"), dict) else {}
    draft_path = draft.get("draft_path") or (str(Path(draft["dir"]) / "draft.md") if draft.get("dir") else None)
    if draft_path:
        try:
            draft_path = str(Path(draft_path).resolve())
        except OSError:
            draft_path = str(draft_path)
    code = meta.get("code") or draft.get("code") or report.CODE_GENERIC_DEFECT
    title = draft.get("title") or f"[{code}] {meta.get('operation') or 'unknown'} 問題回報"
    return {
        "id": str(draft["id"]),
        "code": str(code),
        "title": str(title),
        "path": draft_path,
    }


def record_report_event(
    workspace: Path,
    event: dict,
    *,
    context: Optional[dict] = None,
    thread: Optional[Path] = None,
    topic: Optional[str] = None,
) -> Optional[dict]:
    """呼叫 report.process_event 起草或記錄事件；起草本身失敗時絕不影響原流程與結束碼。"""
    try:
        ws_path = Path(workspace)
        control_root = config.resolve_control_root(ws_path)
        extra_ctx = dict(context or {})
        workspaces = [str(control_root)]
        if str(ws_path) not in workspaces:
            workspaces.append(str(ws_path))
        if extra_ctx.get("workspaces"):
            for item in extra_ctx["workspaces"]:
                if str(item) not in workspaces:
                    workspaces.append(str(item))
        extra_ctx["workspaces"] = workspaces
        if thread is not None:
            extra_ctx.setdefault("thread_id", Path(thread).name)
            if topic is None:
                try:
                    topic = load_state(Path(thread)).get("topic")
                except Exception:
                    topic = None
        if topic:
            extra_ctx.setdefault("thread_title", topic)
        outcome = report.process_event(control_root, event, context=extra_ctx)
        if outcome.get("action") == "draft":
            summary = report_draft_summary(outcome.get("draft"))
            if summary:
                print(
                    f"已起草問題回報 {summary['id']}：agora report show {summary['id']}",
                    file=sys.stderr,
                    flush=True,
                )
                return summary
    except Exception as exc:
        try:
            print(f"⚠️ 問題回報起草失敗（不影響原錯誤處理）：{exc}", file=sys.stderr, flush=True)
        except Exception:
            pass
    return None


def _call_error_event(ws: "Workspace", party: str, operation: str, err: BaseException, *, work: bool = False) -> dict:
    if isinstance(err, CallError):
        perms = _permissions_configured(ws, party, err, work=work)
        kind = err.kind or ("denied" if err.denied else "unknown")
        ev = {
            "type": "call_error",
            "operation": operation,
            "error": err,
            "permissions_configured": perms,
            "summary": f"呼叫 {NAMES.get(party, party)} CLI 失敗（operation={operation}，kind={kind}）。",
            "feature": f"call:{party}:{operation}:{kind}",
            "evidence": {"party": party, "error": err},
        }
        if err.kind:
            ev["kind"] = err.kind
        return ev
    if isinstance(err, subprocess.TimeoutExpired):
        return {"type": "call_error", "kind": "timeout", "operation": operation, "error": err}
    return {
        "type": "call_error",
        "kind": "unknown",
        "operation": operation,
        "error": err,
        "summary": f"呼叫 {NAMES.get(party, party)} CLI 失敗（{type(err).__name__}）。",
        "feature": f"call:{party}:{operation}:{type(err).__name__}",
        "evidence": {"party": party, "error": err},
    }


def _finalize_failure_event(thread: Path, meta: Optional[dict], exc: BaseException) -> dict:
    if stop_requested(thread):
        return {"operation": "finalize", "kind": "cancelled", "status": "failed", "error": exc}
    if _is_check_interrupted(meta):
        return {"operation": "finalize", "kind": "cancelled", "status": "failed", "error": exc}
    if isinstance(meta, dict) and meta.get("commit_status") in ("check_failed", "check_failed_preexisting"):
        cr = meta.get("check_result")
        if isinstance(cr, dict) and isinstance(cr.get("exit_code"), int) and not isinstance(cr.get("exit_code"), bool) and cr["exit_code"] != 0:
            return {"operation": "finalize", "kind": "project_test_failed", "status": "failed", "error": exc}
    return {
        "type": "finalize_failed",
        "operation": "finalize",
        "status": "failed",
        "error": exc,
        "summary": f"finalize 收尾流程失敗（{type(exc).__name__}）。",
        "feature": f"finalize:{type(exc).__name__}",
        "evidence": {"error": str(exc)},
    }


def _permissions_configured(ws: "Workspace", party: str, err: CallError, *, work: bool = False) -> bool:
    """判斷 denied / sandbox 錯誤是否屬於「權限已設定仍被拒」之疑似 Agora 缺陷。"""
    diag = err.diagnostics if isinstance(getattr(err, "diagnostics", None), dict) else {}
    if diag.get("permissions_configured") is not None:
        return bool(diag["permissions_configured"])
    if not work:
        return False
    denials = err.denials if isinstance(getattr(err, "denials", None), list) else []
    external_only = {"read_url", "execute_url", "web_search", "mcp"}
    if denials and all(denial_kind(d.get("action")) in external_only for d in denials if isinstance(d, dict)):
        return False
    if party == "antigravity":
        return not missing_agy_commands(agora_cmd())
    if party == "claude":
        return True
    if party == "codex":
        return True
    return False


def remember_session(state: dict, party: str, session_id: Optional[str], external: bool = False,
                     opts: Optional[dict] = None):
    """記下 Agora 在各 CLI 開過的對話，清理討論串時一併刪除（external：使用者帶進來的對話，不刪）。
    opts 是這段對話第一次使用的模型與推理強度：之後用 assign --session 延續時沿用（見 session_plan）"""
    sessions = state.setdefault("sessions", [])
    if not session_id:
        return
    entry = next((x for x in sessions if x["id"] == session_id), None)
    if entry is None:
        entry = {"party": party, "id": session_id, "external": external}
        sessions.append(entry)
    if opts is not None:
        # 請求的模型是 CLI 預設（None）時，用 CLI 實際回報的模型（parties 的 _stats.model）補上，之後延續時才能明確指定
        reported = (opts.get("_stats") or {}).get("model")
        if "model" not in entry:
            entry.update(model=opts.get("model") or reported, effort=opts.get("effort"))
        elif entry.get("model") is None and reported:
            entry["model"] = reported


def new_party(model: Optional[str] = None, effort: Optional[str] = None) -> dict:
    return {"session_id": None, "seen": 0, "model": model, "effort": effort}


def thread_parties(state: dict, enabled=AI_PARTIES) -> List[str]:
    """討論串目前的參與者：仍在專案啟用名單內的 AI，加上之後才勾選的 AI（勾選表示同意它參與接下來的討論；
    第一次發言時會收到說明與完整討論內容）。用 new --parties 明確指定參與者的討論串不自動加入。"""
    current = [p for p in state["parties"] if p in enabled]
    if state.get("parties_fixed"):
        return current
    return current + [p for p in enabled if p not in state["parties"]]


def require_enabled(ws: Workspace, party: str) -> str:
    enabled = ws.enabled()
    if party not in AI_PARTIES:
        sys.exit(f"未知的 AI：{party}，可用：{list(AI_PARTIES)}")
    if party not in enabled:
        sys.exit(f"{NAMES[party]} 未在此專案啟用（目前啟用：{', '.join(enabled)}；"
                 f"設定檔：{ws.config_path()}；可用 agora parties --enable {party} 加入）。")
    return party


def call_opts(ws: Workspace, state: dict, party: str) -> dict:
    """模型與推理強度：討論串自己指定的優先，其次是專案設定，都沒有就用 CLI 預設；
    沙箱、額外可寫目錄、能否啟動內建子代理只看專案設定"""
    info = state["parties"].get(party) or {}
    settings = config.party_settings(ws.control_root)[party]
    return {**{f: info.get(f) or settings.get(f) for f in config.FIELDS},
            "sandbox": settings["sandbox"], "subagents": settings["subagents"],
            "add_dirs": ws.config().get("add_dirs") or []}


# ───────────────────────── 討論 ─────────────────────────

DISCUSS_TOOL_NOTES = {
    "claude": "Claude Code 請用 Read、Glob、Grep 讀檔與搜尋。Agora 在討論模式不放行 Bash，請勿使用。",
    "codex": "Codex 在 read-only 沙箱中，可用沙箱允許的唯讀指令列目錄、讀檔與搜尋。",
    "antigravity": "Antigravity 請用 read_file 等讀檔與搜尋工具。討論中請勿使用 run_command，工具被拒可能中斷整輪回覆。",
}

BLIND_NOTE = ("【獨立作答】這一輪其他 AI 也在回答同一則訊息，你看不到它們的答案、它們也看不到你的。"
              "請完整寫出你自己的判斷，不要預設別人會補充；下一輪會互相評論。")


def build_prompt(ws: Workspace, state: dict, party: str, upto: Optional[int] = None) -> str:
    """party 未讀的訊息；upto 是獨立作答（send --blind）的截止點：之後的訊息（別人這一輪的答案）先不給"""
    info = state["parties"][party]
    unseen = [m for m in state["messages"][info["seen"]:upto]
              if not (m["speaker"] == party and m["via_cli"])]
    parts = []
    if config.shares(ws.control_root)[party] == 0:
        parts.append(routing.ZERO_SHARE_ROLE)
    if not info["session_id"]:
        # 對話框所在的 AI 沒被勾選時只主持、不在參與者名單，但也是討論對象
        speakers = [m["speaker"] for m in state["messages"] if m["speaker"] in AI_PARTIES]
        others = "、".join(NAMES[p] for p in dict.fromkeys(thread_parties(state, ws.enabled()) + speakers)
                          if p != party)
        parts.append(PREAMBLE.format(me=NAMES[party], others=others, human=NAMES[HUMAN], workspace=ws.root,
                                     topic=state["topic"]))
        if party in DISCUSS_TOOL_NOTES:
            parts.append(DISCUSS_TOOL_NOTES[party])
        if unseen:
            parts.append("以下是目前為止的討論內容：")
    for m in unseen:
        speaker_label = m.get("display_name") or NAMES.get(m["speaker"], m["speaker"])
        parts.append(f"【{speaker_label} · {m['time']}】\n{m['text']}")
    if upto is not None:
        parts.append(BLIND_NOTE)
    parts.append(f"請以 {NAMES[party]} 的身分回覆。")
    return "\n\n".join(parts)


def live_path(thread: Path, kind: str) -> Path:
    """回覆進行中的內容（kind：discussion 為討論與總結、work 為接手工作）"""
    return thread / "live" / f"{kind}.md"


DENIED_RETRY = ("上一輪因工具權限被拒而中斷。請依討論模式的唯讀方式讀檔與搜尋，然後回覆上面的訊息。\n\n"
                + DISCUSS_VERIFICATION_NOTE)


def call_party(party: str, *args, **kwargs):
    """呼叫某一方的 CLI；帳務或權限錯誤時記下它暫時不能用，成功時清除這個標記"""
    sandbox.require_network()
    mark = quota.blocked(party)
    if mark and mark.get("reason") == "auth":
        raise CallError(f"{NAMES[party]} 因 auth 暫停呼叫：{mark.get('message') or '驗證失敗'}\n"
                        f"請先在一般終端重新登入（Antigravity 執行 agy），再執行 agora quota --unblock {party} 解除標記。",
                        blocked=True, kind="auth")
    try:
        result = CALLERS[party](*args, **kwargs)
    except CallError as e:
        if e.kind == "auth" and sandbox.is_codex_sandbox():
            e.args = (f"{e}\n{sandbox.AUTH_NOTE}",)
            e.diagnostics["sandbox_note"] = sandbox.AUTH_NOTE
        elif e.blocked:
            quota.mark_blocked(party, str(e), reason="auth" if e.kind == "auth" else None)
        raise
    quota.clear_blocked(party)
    return result


class CallFailed(SystemExit):
    """某一方沒有回覆（已寫進逐字稿）；send 會繼續請其他人回覆，其他指令照常結束"""


def _denial_action_label(action: Optional[str]) -> str:
    raw = str(action or "").strip()
    kind = denial_kind(raw)
    if kind != "other":
        return kind
    return redact(raw) if raw else "unknown"


def _denial_reason(e: CallError) -> Optional[str]:
    diag = e.diagnostics if isinstance(e.diagnostics, dict) else {}
    candidates = []
    if isinstance(diag.get("result_error"), str) and diag["result_error"].strip():
        candidates.append(diag["result_error"])
    for item in diag.get("denied_actions") or []:
        if isinstance(item, dict):
            for key in ("reason", "detail", "message", "error"):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    candidates.append(val)
    for raw in candidates:
        cleaned = " ".join(redact(raw).split())
        if cleaned:
            return cleaned[:200] + ("…" if len(cleaned) > 200 else "")
    return None


def _denial_transcript_summary(e: CallError) -> str:
    actions = list(dict.fromkeys(_denial_action_label(d.get("action")) for d in (e.denials or [])))
    if not actions:
        actions = ["unknown"]
    parts = [f"工具類別：{'、'.join(actions)}"]
    reason = _denial_reason(e)
    if reason:
        parts.append(f"理由：{reason}")
    return "；".join(parts)


def _transcript_failure_summary(e: BaseException) -> str:
    if isinstance(e, CallError) and e.denied and e.kind != "context_limit":
        return f"工具被拒（{_denial_transcript_summary(e)}）"
    head = str(e).split("\n診斷：", 1)[0].strip()
    return redact(head) if head else type(e).__name__


def invoke(ws: Workspace, thread: Path, party: str, upto: Optional[int] = None) -> str:
    """請 party 讀取未讀訊息並回覆；upto 見 build_prompt（獨立作答時只讀到這一則，之後的下次再轉給它）。
    呼叫 CLI 期間不持有 thread_lock，讓同一串的接手程序照常寫入：回覆回來後重新讀取 state 再寫入，
    期間別人加進來的訊息仍算 party 未讀。
    因為用了不被允許的工具而整輪中斷時（部分 CLI 在非互動模式會這樣），提醒它改用讀檔工具，接續同一段對話重試一次。"""
    with thread_lock(thread):
        state = load_state(thread)
        info = state["parties"].setdefault(party, new_party())   # 討論串建立後才啟用的 AI 也能加入
        prompt, session = build_prompt(ws, state, party, upto), info["session_id"]
        seen = len(state["messages"]) if upto is None else max(info["seen"], upto)
        opts = call_opts(ws, state, party)
    asked = "、".join(x for x in (opts.get("model") or "CLI 預設模型", opts.get("effort")) if x)
    print(f"…等待 {NAMES[party]}（{asked}）回覆", file=sys.stderr, flush=True)
    jobs.set_current(party)
    before = git_status(ws.root)
    sessions = []   # 這次開過的對話（包含失敗的），寫回 state 時一併記下

    def save(update):
        with thread_lock(thread):
            fresh = load_state(thread)
            for sid in sessions:
                remember_session(fresh, party, sid, opts=opts)
            update(fresh)
            save_state(thread, fresh)

    for attempt in (1, 2):
        live = Live(live_path(thread, "discussion"), NAMES[party], ws.root)
        opts["_stats"] = {}   # parties 在串流中即時更新；失敗時已收到的用量也要記
        try:
            reply, session_id, meta = call_party(party, prompt, session, opts, False, ws.root, TIMEOUT, thread, live=live)
            break
        except (CallError, subprocess.TimeoutExpired, FileNotFoundError) as e:
            live.close()
            remember_failed_call(thread, shares.record_call(ws.root, party, thread.name, "discussion", opts["_stats"], False))
            sessions.append(getattr(e, "session_id", None))
            if attempt == 1 and isinstance(e, CallError) and e.kind != "context_limit" and e.denied:
                summary = _denial_transcript_summary(e)
                note = f"⚠️ {NAMES[party]} 用了不被允許的工具或終端指令（{summary}），整輪被中斷；已提醒改用讀檔工具，重試一次。"
                add_system_note(thread, note)
                print(note, file=sys.stderr, flush=True)
                if e.session_id:   # 接續被中斷的那段對話（它已經讀過訊息），只送提醒
                    prompt, session = DENIED_RETRY, e.session_id
                else:
                    prompt += "\n\n" + DENIED_RETRY
                continue
            detail = _transcript_failure_summary(e)
            add_system_note(thread, f"⚠️ 呼叫 {NAMES[party]} 失敗：{detail}\n{NAMES[party]} 本輪未完成，本輪不構成多方共識。")
            kind = e.kind if isinstance(e, CallError) and e.kind else (
                "timeout" if isinstance(e, subprocess.TimeoutExpired) else "unknown"
            )

            def record_absence(fresh):
                fresh.setdefault("absences", []).append({
                    "party": party,
                    "time": now_str(),
                    "after_message": len(fresh.get("messages") or []),
                    "kind": kind,
                    "reason": detail,
                })

            save(record_absence)
            record_report_event(ws.control_root, _call_error_event(ws, party, "send", e, work=False), thread=thread)
            raise CallFailed(f"呼叫 {NAMES[party]} 失敗：{e}")
    live.close()
    after = git_status(ws.root)
    sessions.append(session_id)
    usage_entry = shares.record_call(ws.root, party, thread.name, "discussion", opts["_stats"], True)

    def record(fresh):
        info = fresh["parties"].setdefault(party, new_party())
        info["session_id"] = session_id
        add_message(thread, fresh, party, reply, via_cli=True, meta=call_meta(opts, usage_entry, meta),
                    stats=usage_entry, requested=opts)
        info["seen"] = seen   # 它自己的回覆在 build_prompt 會略過；呼叫期間別人加的訊息下次才轉給它
    save(record)
    if before != after:
        warning = f"⚠️ {NAMES[party]} 回覆期間工作區有變動，請檢查 git status：\n{after or '(工作區已乾淨)'}"
        add_system_note(thread, warning)
        print(warning, file=sys.stderr)
    return reply


def cmd_new(ws: Workspace, args):
    guard_nested()
    parties = [require_enabled(ws, canonical(p)) for p in args.parties.split(",")] if args.parties else ws.enabled()
    ws.threads.mkdir(parents=True, exist_ok=True)
    thread = ws.threads / f"{datetime.now():%Y%m%d-%H%M%S}-{slugify(args.topic)}"
    thread.mkdir()
    models, efforts = parse_pairs(args.model), parse_pairs(args.effort)
    state = {
        "topic": args.topic,
        "created": now_str(),
        "parties": {p: new_party(models.get(p), efforts.get(p)) for p in parties},
        "parties_fixed": bool(args.parties),   # 明確指定參與者：之後在專案勾選的 AI 不自動加入
        "messages": [],
        "absences": [],
        "absences_complete": True,
    }
    save_state(thread, state)
    (thread / "transcript.md").write_text(
        f"# 討論：{args.topic}\n\n- 建立時間：{state['created']}\n"
        f"- 參與者：{'、'.join(NAMES[p] for p in parties)}、{NAMES[HUMAN]}\n\n---\n", encoding="utf-8")
    print(thread.name)


def targets_for(state: dict, sender: str, to: Optional[str], enabled=AI_PARTIES,
                config_path: Optional[Path] = None) -> List[str]:
    parties = thread_parties(state, enabled)
    if to == "none":
        return []
    if to == "all" or (to is None and sender != HUMAN):
        return [p for p in parties if p != sender]
    if to is None:
        return []
    target = canonical(to)
    if target not in enabled:
        cfg = f"（設定檔：{config_path}）" if config_path else ""
        sys.exit(f"{to} 未在此專案啟用：{list(enabled)}{cfg}")
    if target == sender:
        sys.exit("不能請自己回覆。")
    return [target]


def in_background(ws: Workspace, thread: Path, kind: str, argv: List[str], text: Optional[str] = None):
    """在背景程序執行這個討論指令並把輸出轉到目前的終端；已在背景程序內則回傳，由呼叫者直接執行"""
    if os.getenv(jobs.JOB_ENV):
        return
    job = jobs.active(thread)
    if job:
        sys.exit(f"此討論串已有進行中的討論（{NAMES.get(job.get('current'), '啟動中')}），"
                 f"用 agora wait {thread.name} 查看，或 agora stop {thread.name} 停止。")
    lock = thread / ".lock"
    try:
        if lock.exists() and time.time() - lock.stat().st_mtime > 30 and not state_relay_active(thread):
            lock.unlink(missing_ok=True)   # 上一個討論程序被強制結束時留下的鎖
    except OSError:
        pass
    if text is not None:
        (thread / "job_input.md").write_text(text, encoding="utf-8")
        argv = argv + ["--file", str(thread / "job_input.md")]
    entry = AGORA_ROOT_DIR / "agora.py"
    jobs.start(thread, kind, [sys.executable, str(entry), "--workspace", str(ws.root)] + argv, ws.root)
    sys.exit(jobs.follow(thread))


def state_relay_active(thread: Path) -> bool:
    return relay_alive(load_state(thread).get("relay") or {})


def cmd_send(ws: Workspace, args):
    thread = ws.resolve_thread(args.thread)
    sender = canonical(args.sender)
    if targets_for(load_state(thread), sender, args.to, ws.enabled(), ws.config_path()):
        guard_network()
        if _has_privilege_relaxation(ws):
            require_workspace_trust(ws, allow_interactive=not bool(os.getenv(jobs.JOB_ENV)))
    guard_nested()
    text = read_message(args)
    blind = getattr(args, "blind", False)
    in_background(ws, thread, "send", ["send", thread.name, "--from", sender] + (["--to", args.to] if args.to else [])
                  + (["--blind"] if blind else []), text)
    with thread_lock(thread):
        state = load_state(thread)
        add_message(thread, state, sender, text)
        save_state(thread, state)
        cutoff = len(state["messages"])
    targets = targets_for(state, sender, args.to, ws.enabled(), ws.config_path())
    if not targets:
        print("已記錄，尚未請任何一方回覆。")
        return
    # 獨立作答：每一方只讀到這則訊息為止，看不到同一輪先回覆者的答案（避免被先發言的人帶著走）；下一則訊息時才互相看到
    upto = cutoff if blind and len(targets) > 1 else None
    failed = []
    for party in targets:
        try:   # 某一方失敗時繼續請其他人回覆
            reply = invoke(ws, thread, party, upto)
        except CallFailed as e:
            failed.append(party)
            print(e.code, file=sys.stderr, flush=True)
            continue
        print(f"\n═══ {NAMES[party]} ═══\n{reply}" if len(targets) > 1 else reply)
    if failed:
        sys.exit(f"{'、'.join(NAMES[p] for p in failed)} 沒有回覆，原因已寫進逐字稿。")


def cmd_reply(ws: Workspace, args):
    guard_network()
    guard_nested()
    if _has_privilege_relaxation(ws):
        require_workspace_trust(ws, allow_interactive=not bool(os.getenv(jobs.JOB_ENV)))
    thread = ws.resolve_thread(args.thread)
    party = require_enabled(ws, canonical(args.party))
    in_background(ws, thread, "reply", ["reply", thread.name, "--party", party])
    print(invoke(ws, thread, party))


def has_marker(reply: str, marker: str) -> bool:
    """回覆裡有沒有標記（【已達成共識】、【工作完成】等）：要在某一行的開頭（可帶 markdown 的 #、>、*、- 等，
    或「好，」「同意 」這類以標點或空白隔開的短開頭）；句子中間或引號裡提到的不算，
    例如「我還不會寫【已達成共識】」「完成後會寫【工作完成】」"""
    return bool(re.search(rf"^[\s>*#_\-]*(?:[^\s「『\"“]{{1,4}}[，,、：:\s]+)?{re.escape(marker)}", reply, re.M))


def agree(agreed: set, party: str, reply: str) -> set:
    """共識要所有發言方連續表示同意：有人沒寫「【已達成共識】」就重新計算"""
    return agreed | {party} if has_marker(reply, CONSENSUS) else set()


def cmd_auto(ws: Workspace, args):
    thread = ws.resolve_thread(args.thread)
    targets = args.order.split(",") if args.order else thread_parties(load_state(thread), ws.enabled())
    if args.rounds > 0 and targets:
        guard_network()
        if _has_privilege_relaxation(ws):
            require_workspace_trust(ws, allow_interactive=not bool(os.getenv(jobs.JOB_ENV)))
    guard_nested()
    in_background(ws, thread, "auto", ["auto", thread.name, "--rounds", str(args.rounds)]
                  + (["--order", args.order] if args.order else []))
    fixed = [require_enabled(ws, canonical(p)) for p in args.order.split(",")] if args.order else None
    last = next((m["speaker"] for m in reversed(load_state(thread)["messages"]) if m["speaker"] in AI_PARTIES), None)
    agreed, failed, streak = set(), [], 0
    for i in range(args.rounds):
        # 沒指定順序時每輪重新取得參與者：進行中才勾選的 AI 下一輪就加入，取消勾選的不再輪到
        order = fixed or thread_parties(load_state(thread), ws.enabled())
        if not order:
            sys.exit("此討論串沒有任何啟用中的 AI。")
        party = order[(order.index(last) + 1) % len(order)] if last in order else order[0]
        last = party
        try:   # 某一方失敗時跳過它繼續；連續一整圈都失敗才結束
            reply = invoke(ws, thread, party)
        except CallFailed as e:
            print(e.code, file=sys.stderr, flush=True)
            failed.append(party)
            agreed, streak = set(), streak + 1
            if streak >= len(order):
                sys.exit("所有 AI 都沒有回覆，自動討論結束，原因已寫進逐字稿。")
            continue
        streak = 0
        print(f"\n═══ 第 {i + 1}/{args.rounds} 輪 · {NAMES[party]} ═══\n{reply}")
        agreed = agree(agreed, party, reply)
        if agreed >= set(order):
            print("\n（各方都表示已達成共識，提前結束）")
            break
        if agreed:
            print(f"\n（{'、'.join(NAMES[p] for p in order if p in agreed)} 認為已達成共識，等其他方確認）")
    if failed:
        sys.exit(f"{'、'.join(dict.fromkeys(NAMES[p] for p in failed))} 有幾輪沒有回覆，原因已寫進逐字稿。")


# ───────────────────────── 總結 ─────────────────────────

WORK_ORDER_HEADING = re.compile(r"^##[ \t]*工作單[ \t]*$", re.M)
PATH_TOKEN = re.compile(r"(?<![\w/.\\-])((?:[\w.-]+[/\\])*[\w-][\w.-]*\.[A-Za-z0-9]+)")


def work_order(summary: str) -> str:
    """總結的「## 工作單」段落（到下一個 ## 標題為止）；找不到或是空的就丟出 ValueError"""
    m = WORK_ORDER_HEADING.search(summary)
    if not m:
        raise ValueError("總結裡找不到「## 工作單」段落")
    rest = summary[m.end():]
    end = re.search(r"^##(?!#)", rest, re.M)
    body = (rest[:end.start()] if end else rest).strip()
    if not body or body.strip("（）() ") == "無":
        raise ValueError("工作單是空的（討論沒有可以分派的結論）")
    return body


def file_hash(path: Path) -> Optional[str]:
    import hashlib
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def referenced_files(root: Path, text: str) -> dict:
    """工作單提到的工作區檔案 → 內容雜湊（不存在的檔案記為 None），用來偵測總結是否過期"""
    out, top = {}, root.resolve()
    for token in PATH_TOKEN.findall(text):
        rel = token.replace("\\", "/")
        rel = rel[2:] if rel.startswith("./") else rel
        path = (top / rel).resolve()
        # 存在的檔案，或之後才要建立的檔案（含目錄，或副檔名是英文字母開頭，例如 new_module.py）；
        # 版本號（0.1.1）之類的不算
        new_file = not path.exists() and ("/" in rel or re.search(r"\.[A-Za-z]\w*$", rel))
        if top in path.parents and (path.is_file() or new_file):
            out[rel] = file_hash(path)
    return out


def stale_reasons(root: Path, state: dict) -> List[str]:
    info = state.get("summary") or {}
    reasons = []
    newer = len(state["messages"]) - info.get("messages", 0)
    if newer > 0:
        reasons.append(f"總結後又有 {newer} 則新訊息")
    changed = [p for p, h in (info.get("files") or {}).items() if file_hash(root / p) != h]
    if changed:
        reasons.append("工作單涉及的檔案已變動：" + "、".join(changed[:5]) + ("…" if len(changed) > 5 else ""))
    return reasons


def suggest_other(ws: Workspace, party: str) -> Optional[str]:
    others = [p for p in ws.enabled() if p != party and not quota.low(quota.usage(p))]
    return max(others, key=lambda p: (quota.usage(p) or {}).get("remaining_pct", 0)) if others else None


def _format_absences_for_summary(state: dict) -> str:
    """列出已記錄的最終缺席，並標示舊討論串的未知狀態。"""
    absences = state.get("absences")
    lines = ["【各輪缺席紀錄】"]
    if state.get("absences_complete") is not True or not isinstance(absences, list):
        lines.append("舊討論串升級前的輪次缺席狀態未知，請勿推定各方是否完成所有輪次。")
    if not isinstance(absences, list):
        return "\n".join(lines)
    entries = []
    for item in absences:
        if not isinstance(item, dict):
            continue
        who = NAMES.get(item.get("party"), item.get("party") or "未知")
        after = item.get("after_message")
        pos = f"第 {after} 則訊息後" if isinstance(after, int) else "輪次未知"
        kind = item.get("kind") or "unknown"
        reason = item.get("reason") or ""
        when = item.get("time") or ""
        detail = "；".join(x for x in (kind, reason, when) if x)
        entries.append(f"- {pos}：{who} 缺席／本輪未完成（{detail}）")
    if entries:
        lines[0] += "（下列輪次最終未完成，該輪不構成多方共識）"
        lines.extend(entries)
    return "\n".join(lines) if len(lines) > 1 else ""


def cmd_summarize(ws: Workspace, args):
    """請指定的一方用新的對話讀完整逐字稿，產出共識、取捨、異議與工作單（存成 summary.md）"""
    guard_network()
    guard_nested()
    if _has_privilege_relaxation(ws):
        require_workspace_trust(ws, allow_interactive=not bool(os.getenv(jobs.JOB_ENV)))
    thread = ws.resolve_thread(args.thread)
    by = args.by or ws.config().get("summarizer")
    if not by:
        sys.exit("請用 --by 指定總結方（或在 .agora/config.json 設定 \"summarizer\"）。")
    party = require_enabled(ws, canonical(by))
    usage = quota.usage(party)
    if quota.low(usage):
        other = suggest_other(ws, party)
        sys.exit(f"{NAMES[party]} 額度不足（剩 {usage.get('remaining_pct', 0):.0f}%），"
                 + (f"可改用 --by {other}。" if other else "其他 AI 的額度也不足。"))
    in_background(ws, thread, "summarize", ["summarize", thread.name, "--by", party])
    state = load_state(thread)
    messages = state["messages"]
    if not messages:
        sys.exit("此討論串還沒有任何發言。")
    transcript = "\n\n".join(
        f"【{m.get('display_name') or NAMES.get(m['speaker'], m['speaker'])} · {m['time']}】\n{m['text']}"
        for m in messages
    )
    absence_note = _format_absences_for_summary(state)
    if absence_note:
        transcript += "\n\n" + absence_note
    prompt = SUMMARY_PROMPT.format(me=NAMES[party], topic=state["topic"], count=len(messages),
                                   workspace=ws.root) + "\n" + transcript
    opts = call_opts(ws, state, party)
    print(f"…等待 {NAMES[party]} 產出總結", file=sys.stderr, flush=True)
    jobs.set_current(party)
    live = Live(live_path(thread, "discussion"), f"{NAMES[party]}（總結）", ws.root)
    opts["_stats"] = {}
    try:   # 新的對話（不續接討論的 session），確保讀到完整逐字稿；呼叫期間不持有 thread_lock（見 invoke）
        reply, session_id, meta = call_party(party, prompt, None, opts, False, ws.root, TIMEOUT, thread, live=live)
    except (CallError, subprocess.TimeoutExpired, FileNotFoundError) as e:
        live.close()
        remember_failed_call(thread, shares.record_call(ws.root, party, thread.name, "summary", opts["_stats"], False))
        add_system_note(thread, f"⚠️ {NAMES[party]} 產出總結失敗：{e}")
        with thread_lock(thread):
            state = load_state(thread)
            remember_session(state, party, getattr(e, "session_id", None), opts=opts)
            save_state(thread, state)
        record_report_event(ws.control_root, _call_error_event(ws, party, "summarize", e, work=False), thread=thread)
        sys.exit(f"{NAMES[party]} 產出總結失敗：{e}")
    live.close()
    usage_entry = shares.record_call(ws.root, party, thread.name, "summary", opts["_stats"], True)
    try:
        order, error = work_order(reply), None
    except ValueError as e:
        order, error = "", str(e)
    with thread_lock(thread):
        state = load_state(thread)
        remember_session(state, party, session_id, opts=opts)
        add_message(thread, state, party, f"【討論總結】\n{reply}", meta=f"總結（新對話）, {call_meta(opts, usage_entry, meta)}",
                    stats=usage_entry, requested=opts)
        # 涵蓋到總結本身；總結期間別人加的訊息不算涵蓋，之後依此總結分派時會提示過期
        state["summary"] = {"by": party, "time": now_str(), "messages": len(messages) + 1,
                            "files": referenced_files(ws.root, order), "error": error}
        save_state(thread, state)
        (thread / "summary.md").write_text(
            f"# 總結：{state['topic']}\n\n- 總結方：{NAMES[party]}\n- 時間：{state['summary']['time']}\n"
            f"- 涵蓋 {len(messages)} 則訊息\n\n{reply.strip()}\n", encoding="utf-8")
    print(reply)
    if error:
        print(f"\n⚠️ {error}，無法依此總結分派。", file=sys.stderr)


def summary_handoff(ws: Workspace, thread: Path, state: dict, confirmed: bool) -> str:
    """assign --from-summary：取總結的工作單；解析失敗就拒絕，過期時要 --yes 確認"""
    info = state.get("summary")
    if not info or not (thread / "summary.md").exists():
        sys.exit("此討論串還沒有總結，請先執行 summarize。")
    try:
        order = work_order((thread / "summary.md").read_text(encoding="utf-8"))
    except ValueError as e:
        sys.exit(f"無法依總結分派：{e}。")
    reasons = stale_reasons(ws.root, state)
    if reasons and not confirmed:
        sys.exit("總結可能已過期：" + "；".join(reasons) + "。確認仍要依此總結分派，請加 --yes。")
    return f"（依 {NAMES.get(info['by'], info['by'])} 在 {info['time']} 的討論總結）\n\n{order}"


# ───────────────────────── 分派工作 ─────────────────────────

def relay_paths(thread: Path) -> dict:
    return {"progress": thread / "progress.md", "control": thread / "control.json", "log": thread / "worker.log"}


def agy_work_permissions(worker: str, agora: str, has_build: bool) -> Tuple[Optional[str], Optional[str]]:
    """回傳工作所需的權限錯誤與局部測試警告。"""
    if worker != "antigravity":
        return None, None
    missing = missing_agy_commands(agora)
    required = {"quota", "check", "build"} if has_build else {"quota", "check"}
    blocked = [f"`{agora} {sub}`" for sub in missing if sub in required]
    if blocked:
        return f"Antigravity 缺少必要指令權限（{'、'.join(blocked)}）。請執行 `agora install` 補上。", None
    if "test" in missing:
        return None, (f"Antigravity 缺少 `{agora} test` 權限，這次工作說明會省略局部測試指令。"
                      "請執行 `agora install` 補上。")
    return None, None


def guard_agy_assignment(worker: str, commands: dict):
    error, warning = agy_work_permissions(worker, agora_cmd(), bool(commands.get("build")))
    if error:
        sys.exit(error)
    if warning:
        print(f"⚠️ {warning}")


def update_relay(thread: Path, **fields) -> dict:
    with thread_lock(thread, wait=WORKER_LOCK_WAIT):
        state = load_state(thread)
        state.setdefault("relay", {}).update(fields, updated=now_str())
        save_state(thread, state)
        archive_relay(thread, state["relay"])
        completions.archive(thread, "relay", state["relay"], state.get("topic", ""))
        return state["relay"]


def archive_relay(thread: Path, relay: dict):
    """Keep PID evidence when a later assignment replaces the latest relay."""
    key = relay.get("dispatch_id") or ""
    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key):
        directory = thread / "dispatches" / key
        if (directory / "manifest.json").is_file():
            completions.atomic_write(directory / "relay.json", relay)


RELAY_ACTIVE = ("starting", "running", "waiting", "checking")
START_GRACE = 60   # 剛分派、背景程序還沒記下 PID 的空檔（同 jobs.active 對討論工作的處理）


def relay_started_ts(relay: dict) -> float:
    if relay.get("started_ts"):
        return relay["started_ts"]
    try:
        return datetime.strptime(relay.get("started") or "", "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return 0.0


def relay_alive(relay: dict) -> bool:
    """分派的背景程序是否仍在進行。assign 先寫入 starting、啟動背景程序後才記下 PID，
    這段空檔（starting 未滿 START_GRACE 秒）一律視為進行中，避免同時執行的其他指令把它判成 interrupted"""
    if relay.get("finalize_job") and relay.get("status") in RELAY_ACTIVE:
        return merge.merge_job_liveness_status(relay)[0] is True
    if relay.get("status") not in RELAY_ACTIVE:
        return jobs.alive(relay)
    if relay["status"] == "starting" and time.time() - relay_started_ts(relay) < START_GRACE:
        return True
    return jobs.alive(relay)


def current_relay(thread: Path) -> Optional[dict]:
    """分派紀錄；狀態仍是進行中、背景程序卻已不在（被強制終止）的改記為 interrupted"""
    state = load_state(thread)
    finalizer = state.get("finalizer") or {}
    if finalizer.get("finalize_job"):
        view = completions.finalize_view(thread, finalizer)
        relay = state.get("relay") or {}
        if view["status"] in RELAY_ACTIVE or not relay_alive(relay) or relay.get("job_id") == view["job_id"]:
            return view
    elif jobs.pid_alive(finalizer.get("pid"), finalizer.get("pid_started")):
        return finalizer
    relay = state.get("relay")
    if relay and relay.get("status") in RELAY_ACTIVE and not relay_alive(relay):
        relay = update_relay(thread, status="interrupted")
    return relay


def stop_requested(thread: Path) -> bool:
    try:
        return bool(json.loads(relay_paths(thread)["control"].read_text(encoding="utf-8")).get("stop_requested"))
    except FileNotFoundError:
        # Old threads and checks outside a running assignment have no control file.
        return False
    except (OSError, ValueError, AttributeError):
        return True


def party_usage(party: str, model: Optional[str] = None) -> Optional[dict]:
    """這一方用 model 時的額度（Antigravity 依模型系列分池，見 quota.usage_for）"""
    quota.refresh(min_interval=120)
    return quota.usage_for(party, model)


def plan_model(ws: Workspace, state: dict, party: str, tier: Optional[str], model: Optional[str],
               effort: Optional[str]) -> dict:
    """這次分派要用的模型與推理強度（分派時凍結在 relay）：
    --model/--effort ＞ --tier 的設定 ＞ 討論串明確指定的模型 ＞ 標準等級的設定 ＞ 專案設定 ＞ CLI 預設。
    沒給 --tier 時不覆蓋討論串明確指定的模型"""
    base = call_opts(ws, state, party)
    if model:
        return resolve_default(party, {"model": model, "effort": effort or base.get("effort"), "source": "指定"})
    tiers = config.party_settings(ws.control_root)[party]["tiers"]
    explicit = (state["parties"].get(party) or {}).get("model")
    level = tier or (None if explicit else "standard")
    spec = tiers.get(level) if level else None
    if spec:   # --effort 只覆蓋推理強度，模型仍依等級；level 是實際套用的等級（沒給 --tier 但套用標準等級時為 standard）
        return resolve_default(party, {"model": spec["model"], "effort": effort or spec.get("effort"), "level": level,
                                       "source": f"{config.TIER_LABELS[level]}等級"})
    return resolve_default(party, {"model": base.get("model"), "effort": effort or base.get("effort"),
                                   "source": "討論串設定" if explicit else "專案設定" if base.get("model") else "CLI 預設"})


def resolve_default(party: str, plan: dict) -> dict:
    """模型是 CLI 預設（None）時，用模型清單快取（agora models）查到的具體預設模型，分派時就凍結；
    查不到時維持 None，並標記 model_known=False（不能宣稱已凍結）。只讀快取，不另外執行 CLI"""
    if plan.get("model"):
        return {**plan, "model_known": True}
    default = ((models.read_cache() or {}).get(party) or {}).get("default") or {}
    if default.get("model"):
        return {**plan, "model": default["model"], "effort": plan.get("effort") or default.get("effort"),
                "model_known": True, "source": plan["source"] + "（CLI 預設）"}
    return {**plan, "model_known": False}


def session_config(ws: Workspace, party: str, session_id: str) -> Optional[dict]:
    """Agora 記錄過的對話設定（remember_session 的 model／effort）；沒記錄時回傳 None"""
    for state_file in ws.threads.glob("*/state.json"):
        try:
            sessions = json.loads(state_file.read_text(encoding="utf-8")).get("sessions") or []
        except (OSError, json.JSONDecodeError):
            continue
        for x in sessions:
            if x.get("id") == session_id and x.get("party") == party and "model" in x:
                return {"model": x.get("model"), "effort": x.get("effort")}
    return None


def session_plan(ws: Workspace, party: str, session_id: str) -> dict:
    """延續既有對話（--session）：沿用這段對話原本的模型與推理強度。
    Agora 沒記錄過它的設定時不指定模型與推理強度（讓 CLI 沿用該對話自己的設定），標記為未知，
    不拿目前的專案設定冒充，避免隱性換模型"""
    known = session_config(ws, party, session_id)
    if known is not None:   # 記錄過、但模型仍是 CLI 預設且沒有回報實際模型時，仍算未知
        return {**known, "model_known": bool(known.get("model")), "source": "延續對話（原本的設定）"}
    return {"model": None, "effort": None, "model_known": False, "source": "延續對話（原本的設定未知，不指定模型）"}


def usage_info(plan: dict, u: Optional[dict]) -> dict:
    """分派決策裡每個候選的額度資訊"""
    info = {"model": plan.get("model"), "effort": plan.get("effort"), "source": plan.get("source"),
            "pool": (u or {}).get("window_label") or (u or {}).get("window"),
            **shares.quota_info(u)}
    return info


def describe_candidate(party: str, info: dict) -> str:
    pct = info.get("remaining_pct")
    text = f"{NAMES[party]} {info.get('model') or 'CLI 預設'}" + (f"（{info['pool']}）" if info.get("pool") else "")
    text += f" 剩 {pct:.0f}%" if isinstance(pct, (int, float)) else " 額度未知"
    if info.get("quota_note"):
        text += f"，{info['quota_note']}"
    if info.get("reset_elapsed"):
        text += "，重置時間已過，視為已重置"
    if info.get("excluded") == "被封鎖（auth）":
        text += (f"，驗證失敗；請先在一般終端重新登入（Antigravity 執行 agy），"
                 f"再執行 agora quota --unblock {party} 解除標記")
    return text + (f"，不挑：{info['excluded']}" if info.get("excluded") else "")


def pick_worker(ws: Workspace, owner: str, candidates: List[str], state: dict, tier: Optional[str] = None,
                model: Optional[str] = None, effort: Optional[str] = None) -> Tuple[str, dict, dict]:
    """額度篩選後依比例輪流；回傳預覽排程，成功建立才提交。assign 已持有專案鎖。"""
    weights = config.shares(ws.control_root)
    others = [p for p in candidates if p != owner and weights[p] > 0]
    if not others:
        data = shares.dispatch_state(ws.root)
        data["schedule"] = {}
        shares.save_dispatch_state(ws.root, data)
        sys.exit("沒有可自動分派的 AI（其他勾選中 AI 的分配比例都是 0）。已退出，不由主持人自行實作。")
    plans, usages, infos = {}, {}, {}
    for p in others:
        plans[p] = plan_model(ws, state, p, tier, model, effort)
        usages[p] = party_usage(p, plans[p].get("model"))
        infos[p] = usage_info(plans[p], usages[p])
    data = shares.dispatch_state(ws.root)
    worker, schedule = shares.schedule_next(others, weights, usages, data.get("schedule") or {})
    if (data.get("schedule") or {}).get("signature") != schedule["signature"]:
        data["schedule"] = {"signature": schedule["signature"], "current": {}}
        shares.save_dispatch_state(ws.root, data)
    if not worker:
        sys.exit("沒有可自動分派的 AI。"
                 "已退出，不等待重置，也不由主持人自行實作。\n"
                 + "\n".join(f"  {describe_candidate(p, infos[p])}" for p in others))
    print(f"依比例輪流挑選 {NAMES[worker]}（" + "；".join(describe_candidate(p, infos[p]) for p in others) + "）")
    return worker, plans[worker], {"selection": "auto", "candidates": infos, "waiting": False, "schedule": schedule}


def cmd_assign(ws: Workspace, args):
    guard_network()
    guard_nested()
    require_workspace_trust(ws)
    with shares.dispatch_lock(ws.control_root):
        recover_assignments(ws)
        try:
            _cmd_assign_locked(ws, args)
        except BaseException:
            recover_assignments(ws)
            raise


def recover_assignments(ws: Workspace):
    pending = shares.dispatch_state(ws.root).get("pending")
    data = shares.recover_dispatch(ws.root)
    if pending and pending["entry"]["dispatch_id"] not in data["dispatches"]:
        entry = pending["entry"]
        thread = ws.threads / entry["thread"]
        if (thread / "state.json").exists():
            with thread_lock(thread):
                state = load_state(thread)
                relay = state.get("relay") or {}
                if relay.get("dispatch_id") == entry["dispatch_id"] and not relay.get("dispatch_created"):
                    relay.update(status="failed", error="派工建立中斷，未提交，不計件。")
                    save_state(thread, state)
                    completions.archive(thread, "relay", relay, state.get("topic", ""))
    return data


NEEDED_SCOPE_LINE = re.compile(r"^[ \t]*(?:[-*>][ \t]*)?需要範圍[：:][ \t]*(.+?)[ \t]*$", re.M)
RUN_BOUNDARY_HEADING = re.compile(r"^##[ \t]+[^\n]*·[ \t]*(?:Agora：續跑|[^\n]+ 分派給 [^\n]+)[ \t]*$", re.M)


def parse_requested_scope(text: str, existing_allowed: Optional[List[str]] = None) -> List[str]:
    """從進度檔文字解析最近一輪的「需要範圍：a.py, tests/b.py」行（排除已在 allowed_paths 內的項目）。"""
    if not text:
        return []
    boundaries = list(RUN_BOUNDARY_HEADING.finditer(text))
    segment = text[boundaries[-1].end():] if boundaries else text
    existing = set(existing_allowed or [])
    result: List[str] = []
    for match in NEEDED_SCOPE_LINE.finditer(segment):
        for raw in re.split(r"[,、]", match.group(1)):
            item = raw.strip().strip("`\"'").strip().replace("\\", "/").rstrip("/")
            if item and item not in existing and item not in result:
                result.append(item)
    return result


def requested_scope(thread: Path, existing_allowed: Optional[List[str]] = None) -> List[str]:
    try:
        text = relay_paths(thread)["progress"].read_text(encoding="utf-8")
    except OSError:
        return []
    return parse_requested_scope(text, existing_allowed)


def resume_scope_hint(thread: Path, relay: Optional[dict], paths: Optional[List[str]] = None) -> Optional[str]:
    """依進度檔的「需要範圍：」產生建議的 assign --resume 指令（僅提示，不自動核准）。"""
    if not relay or not relay.get("dispatch_id"):
        return None
    if relay.get("commit_status") == "committed" or relay.get("commit_sha"):
        return None
    needed = requested_scope(thread, relay.get("allowed_paths")) if paths is None else paths
    if not needed:
        return None
    sender = relay.get("from") or HUMAN
    allow_arg = ",".join(needed)
    return (f"{agora_cmd()} assign {thread.name} --resume {relay['dispatch_id']} "
            f"--from {sender} --allow \"{allow_arg}\" --reason \"<補充理由>\"")


def load_recovery_target(ws: Workspace, thread: Path, state: dict, key: Optional[str]) -> Tuple[str, dict, dict, dict]:
    """載入並核對 finalize 與 assign --resume 共用的隔離分派 manifest 與 relay。"""
    latest = state.get("relay") or {}
    key = key or latest.get("dispatch_id")
    if not key or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key):
        raise worktree.WorktreeError("沒有有效的隔離分派 ID，請確認討論串或 --dispatch-id")
    directory = thread / "dispatches" / key
    meta = completions.read_object(directory / "manifest.json")
    if (meta.get("dispatch_id") != key or meta.get("control_root") != str(ws.control_root.resolve())
            or meta.get("thread") != str(thread.resolve())
            or meta.get("manifest") != str(directory / "manifest.json")
            or meta.get("commit_message") != str(directory / "commit-message.md")):
        raise worktree.WorktreeError("隔離分派紀錄與工作區／討論串不符，請檢查 manifest")
    relay = latest if latest.get("dispatch_id") == key else completions.read_object(directory / "relay.json")
    if relay:
        meta = worktree.load(relay)
    return key, meta, relay, latest


def verify_recovery_inactive(state: dict, relay: dict, latest: dict, meta: dict, *, recover=True):
    """確認原接手程序與任何收尾程序已結束、worktree 存在，並恢復尚未寫入 manifest 的已提交 ref。"""
    if not relay or not relay.get("pid"):
        raise worktree.WorktreeError("缺少原 relay 的 PID 紀錄，無法確認接手程序已結束；請先查明程序狀態")
    for record in (relay, latest, state.get("finalizer") or {}):
        if jobs.pid_alive(record.get("pid"), record.get("pid_started")):
            raise worktree.WorktreeError("接手或收尾程序仍在執行，請先 recall 並等待程序結束")
        if record.get("status") == "starting" and relay_alive(record):
            raise worktree.WorktreeError("程序正在啟動、PID 尚未確認，請稍後再試")
    if not Path(meta["worktree"]).is_dir():
        raise worktree.WorktreeError("worktree 不存在，請先查明保留成果的位置")
    worktree.recover_commit(meta, persist=recover)


def read_control_for_recovery(thread: Path) -> dict:
    control_path = relay_paths(thread)["control"]
    try:
        return completions.read_object(control_path)
    except (OSError, ValueError) as exc:
        raise worktree.WorktreeError("control.json 無法讀取或解析，視為停止；請先修復控制檔") from exc


def record_stop_clearance(meta: dict, control: dict, by: str) -> bool:
    if not control.get("stop_requested"):
        return False
    meta.setdefault("stop_clearances", []).append({
        "cleared_at": now_str(),
        "stop_at": control.get("at"),
        "by": by,
    })
    return True


def clear_stop_for_recovery(thread: Path, meta: dict, by: str, *, ensure_file: bool = False):
    control_path = relay_paths(thread)["control"]
    control = read_control_for_recovery(thread)
    if record_stop_clearance(meta, control, by):
        worktree.save(meta)  # Save audit evidence before clearing the old stop.
        completions.atomic_write(control_path, {**control, "stop_requested": False})
    elif ensure_file and not control_path.exists():
        completions.atomic_write(control_path, {"stop_requested": False})


def _cmd_resume_locked(ws: Workspace, args):
    """沿用既有 branch／worktree 續跑未提交的隔離分派（呼叫者已持有 shares.dispatch_lock）。"""
    thread = ws.resolve_thread(args.thread)
    owner = canonical(args.sender)
    if getattr(args, "dispatch_id", None):
        sys.exit("--resume 已指定分派 ID，不能同時使用 --dispatch-id。")
    if getattr(args, "name", None) is not None:
        sys.exit("--resume 沿用原分派分支，不能指定 --name。")
    if getattr(args, "from_summary", False):
        sys.exit("--resume 不能和 --from-summary 一起使用。")
    if getattr(args, "session", None):
        sys.exit("--resume 會自動續接同一方的原對話，不能同時指定 --session。")
    tier, model_arg, effort_arg = getattr(args, "tier", None), getattr(args, "model", None), getattr(args, "effort", None)
    if tier or model_arg or effort_arg:
        sys.exit("--resume 沿用原分派的模型與等級設定，不能指定 --tier、--model 或 --effort；要換等級請開新的分派。")
    note = read_optional_message(args)
    reason = (getattr(args, "reason", None) or "").strip()
    override = bool(getattr(args, "user_override", False))
    allow_arg = getattr(args, "allow", None)
    raw_priority = getattr(args, "priority", None)
    raw_priority_reason = getattr(args, "priority_reason", None)
    if raw_priority is not None or raw_priority_reason is not None:
        guard_host_only("assign --priority")
    try:
        priority_level, priority_reason = validate_priority_args(raw_priority, raw_priority_reason)
    except ValueError as exc:
        sys.exit(str(exc))
    relay = None

    try:
        # Phase 1: 唯讀前置檢查（不修改 manifest、control.json 或 state.json）
        with thread_lock(thread, wait=WORKER_LOCK_WAIT):
            state = load_state(thread)
            key, meta, relay, latest = load_recovery_target(ws, thread, state, args.resume)
            if meta.get("commit_status") == "committed" or meta.get("commit_sha"):
                raise worktree.WorktreeError(
                    f"此分派已提交（commit {meta.get('commit_sha') or '已存在'}），無法續跑；請改開新分派。")
            verify_recovery_inactive(state, relay, latest, meta)
            if meta.get("commit_status") == "committed" or meta.get("commit_sha"):
                raise worktree.WorktreeError(
                    f"此分派已提交（commit {meta.get('commit_sha') or '已存在'}），無法續跑；請改開新分派。")
            worktree.validate(meta)
            read_control_for_recovery(thread)
            effective_allowed = list(meta.get("allowed_paths") or [])
            if allow_arg:
                if not reason:
                    raise worktree.WorktreeError("擴大範圍（--allow）時必須用 --reason 記錄理由")
                effective_allowed.extend(worktree.scope_patterns(allow_arg))
            context_entries = (meta.get("commands") or {}).get("context_files")
            if context_entries:
                worktree.preflight_context_files(Path(meta["control_root"]), context_entries, effective_allowed)

        orig_worker = relay.get("worker") or meta.get("worker")
        if not orig_worker:
            raise worktree.WorktreeError("找不到原分派的接手方紀錄")
        worker = require_enabled(ws, canonical(args.to)) if getattr(args, "to", None) else require_enabled(ws, orig_worker)
        switched = worker != orig_worker
        if config.shares(ws.control_root)[worker] == 0:
            if not switched and relay.get("user_override") and relay.get("reason"):
                effective_override = True
                effective_reason = reason or relay.get("reason", "")
            elif override and reason:
                effective_override = True
                effective_reason = reason
            else:
                sys.exit(routing.ZERO_SHARE_ROLE + " 指定零權重實作須加 --user-override 與 --reason 記錄使用者明確指定。")
        else:
            effective_override = override or (not switched and bool(relay.get("user_override")))
            effective_reason = reason or relay.get("reason", "")

        # Phase 2: 依原模型等級設定檢查接手方額度（不持有 thread_lock）
        if not switched:
            plan = {"level": relay.get("tier"), "model": relay.get("model"), "effort": relay.get("effort"),
                    "source": relay.get("model_source") or "沿用原分派",
                    "model_known": bool(relay.get("model_known"))}
            tier_requested = relay.get("tier_requested")
        else:
            tier_requested = relay.get("tier_requested") or relay.get("tier")
            plan = plan_model(ws, state, worker, tier_requested, None, None)
        u = party_usage(worker, plan.get("model"))
        cand_info = usage_info(plan, u)
        if not shares.eligible([worker], {worker: 1}, {worker: u}):
            sys.exit(f"續跑接手方 {NAMES[worker]} 不合格：{describe_candidate(worker, cand_info)}。已退出，不等待重置。")
        mark = quota.blocked(worker)
        if mark:
            print(f"⚠️ {NAMES[worker]} 在 {quota.fmt_time(mark.get('at'))} 被標記為無法使用（{mark.get('reason')}）；"
                  f"若問題還在，接手會立即停止並顯示原因。")

        subagents_arg = getattr(args, "subagents", None)
        subagents = (subagents_arg == "on") if subagents_arg is not None else bool(relay.get("subagents"))

        # Phase 3: 重新驗證後一次提交 manifest、control.json、progress.md 與 state.json
        with thread_lock(thread, wait=WORKER_LOCK_WAIT):
            state = load_state(thread)
            key, meta, relay, latest = load_recovery_target(ws, thread, state, args.resume)
            if meta.get("commit_status") == "committed" or meta.get("commit_sha"):
                raise worktree.WorktreeError(
                    f"此分派已提交（commit {meta.get('commit_sha') or '已存在'}），無法續跑；請改開新分派。")
            verify_recovery_inactive(state, relay, latest, meta)
            if meta.get("commit_status") == "committed" or meta.get("commit_sha"):
                raise worktree.WorktreeError(
                    f"此分派已提交（commit {meta.get('commit_sha') or '已存在'}），無法續跑；請改開新分派。")
            work_root = worktree.validate(meta)
            control = read_control_for_recovery(thread)
            guard_agy_assignment(worker, meta.get("commands") or {})
            meta.setdefault("commands", {})
            frozen_framework = meta["commands"].get("check_framework")
            configured_framework = ws.config().get("check_framework")
            if config.should_adopt_check_framework(frozen_framework, configured_framework):
                # 主持方可在續跑前補上 check_framework 或 target_format，原有驗證指令仍沿用分派設定。
                config.validate_check_framework(configured_framework, root=work_root)
                meta["commands"]["check_framework"] = json.loads(json.dumps(configured_framework))
            require_workspace_trust(ws, frozen_commands=meta["commands"], allow_interactive=False)
            if allow_arg:
                added_paths = worktree.extend_scope(meta, allow_arg, reason, owner, at=now_str())
            else:
                added_paths = []
                if meta.get("commit_status") in ("failed", "check_failed", "check_failed_preexisting", "needs_doc",
                                                 "doc_disputed", *checkqueue.RELAY_INTERRUPTED_STATUSES, "no_changes"):
                    meta["commit_status"] = "pending"
                    meta.pop("error", None)
            if (meta.get("commands") or {}).get("context_files"):
                worktree.sync_context_files(meta)
            worktree.invalidate_acceptance(meta)
            meta.pop("doc_repair_used", None)
            meta.pop("preexisting_approval", None)
            meta.pop("baseline_comparison", None)
            meta.pop("baseline_classification", None)
            meta.pop("check_failure_summary", None)
            meta.pop("report_draft", None)
            meta.pop("recovery_command", None)
            if priority_level is not None:
                meta["check_priority"] = {
                    "level": priority_level,
                    "reason": priority_reason,
                    "by": owner,
                    "time": now_str(),
                }
            meta["worker"] = worker
            cleared_stop = record_stop_clearance(meta, control, "resume")
            worktree.save(meta)  # Save scope_extensions & stop_clearances before clearing stop_requested.
            control_path = relay_paths(thread)["control"]
            if cleared_stop:
                completions.atomic_write(control_path, {**control, "stop_requested": False})
            elif not control_path.exists():
                completions.atomic_write(control_path, {"stop_requested": False})

            previous = state.get("relay") or {}
            if previous.get("status") in RELAY_ACTIVE:
                previous = {**previous, "status": "interrupted"}
            completions.archive(thread, "relay", previous, state.get("topic", ""))
            if previous.get("dispatch_id") and previous.get("dispatch_id") != key:
                archive_relay(thread, previous)

            resume_count = int(relay.get("resume_count") or 0) + 1
            resume_id = uuid.uuid4().hex
            resumed_session_id = None if switched else relay.get("session_id")
            resumed_external = None if switched else relay.get("external_session")
            resume_record = {
                "count": resume_count,
                "resume_id": resume_id,
                "at": now_str(),
                "by": owner,
                "worker": worker,
                "previous_worker": orig_worker,
                "reason": reason,
                "added_paths": added_paths,
                "note": note,
                "session_continued": bool(resumed_session_id),
            }
            resumed_relay = {**relay}
            for stale_key in ("finalize_id", "finalize_passed", "finalize_previous_pid", "finalize_previous_pid_started",
                              "finalize_job", "job_id", "host", "log"):
                resumed_relay.pop(stale_key, None)
            resumed_relay.update({
                "from": owner,
                "worker": worker,
                "status": "starting",
                **{k: meta.get(k) for k in worktree.FIELDS},
                "allowed_paths": meta["allowed_paths"],
                "dispatch_id": key,
                "dispatch_created": False,
                "reason": effective_reason,
                "user_override": effective_override,
                "session_id": resumed_session_id,
                "external_session": resumed_external,
                "handoff": relay.get("handoff") or "",
                "started": now_str(),
                "started_ts": time.time(),
                "updated": now_str(),
                "error": None,
                "waiting_until": None,
                "blocked_reason": None,
                "frozen": True,
                "tier": plan.get("level"),
                "tier_requested": tier_requested,
                "model": plan.get("model"),
                "effort": plan.get("effort"),
                "model_source": plan.get("source"),
                "model_known": bool(plan.get("model_known")),
                "subagents": subagents,
                "resume_count": resume_count,
                "resume_id": resume_id,
                "run_id": resume_id,
                "resumes": list(relay.get("resumes") or []) + [resume_record],
                "resume_reason": reason,
                "resume_note": note,
                "resume_added_paths": added_paths,
                "resume_switched_from": orig_worker if switched else None,
            })
            state["parties"].setdefault(worker, new_party())
            msg_lines = [f"【續跑分派 {key}（第 {resume_count} 次）→ {NAMES[worker]}】"]
            if switched:
                msg_lines.append(f"改派自：{NAMES[orig_worker]}（開新對話）")
            elif resumed_session_id:
                msg_lines.append("續接原對話")
            if added_paths:
                msg_lines.append(f"擴大允許修改範圍：{', '.join(added_paths)}（理由：{reason}）")
            elif reason:
                msg_lines.append(f"理由：{reason}")
            if note:
                msg_lines.append(f"\n{note}")
            add_message(thread, state, owner, "\n".join(msg_lines))
            state["relay"] = resumed_relay
            save_state(thread, state)
            archive_relay(thread, resumed_relay)

            paths = relay_paths(thread)
            if not paths["progress"].exists():
                paths["progress"].write_text(f"# 工作進度：{state['topic']}\n", encoding="utf-8")
            prog_lines = [f"分派：{key}；接手方：{NAMES[worker]}" + (f"（改派自 {NAMES[orig_worker]}）" if switched else "")]
            if added_paths:
                prog_lines.append(f"擴大範圍：{', '.join(added_paths)}；理由：{reason}")
            elif reason:
                prog_lines.append(f"理由：{reason}")
            if cleared_stop:
                prog_lines.append("已確認舊程序結束並解除舊停止要求。")
            if priority_level is not None:
                prog_lines.append("驗證優先序：" + format_priority_progress_line(key, meta["check_priority"], source="assign --resume"))
            if note:
                prog_lines.append(f"\n補充說明：\n{note}")
            append_progress(thread, f"續跑第 {resume_count} 次", "\n".join(prog_lines))
    except (worktree.WorktreeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        hint = resume_scope_hint(thread, relay)
        sys.exit(f"續跑失敗：{exc}" + (f"\n建議續跑指令（不自動核准）：{hint}" if hint else ""))

    level = f"{config.TIER_LABELS[plan['level']]}等級" if plan.get("level") else plan.get("source")
    add_system_note(
        thread,
        f"▶️ 續跑分派 {key}（第 {resume_count} 次）→ {NAMES[worker]}"
        f"（{level}：{plan.get('model') or 'CLI 預設模型'}"
        + (f"、{plan['effort']}" if plan.get("effort") else "") + "）"
        + (f"；改派自 {NAMES[orig_worker]}（新對話）" if switched else ("；續接原對話" if resumed_session_id else "；開新對話"))
        + (f"；擴大範圍：{', '.join(added_paths)}" if added_paths else "")
        + (f"；理由：{reason}" if reason else "")
        + "；續跑不重複計件"
    )

    entry = AGORA_ROOT_DIR / "agora.py"
    try:
        pid = jobs.spawn([sys.executable, str(entry), "--workspace", str(ws.root), "_work", thread.name,
                          "--dispatch-id", key, "--run-id", resume_id],
                         ws.root, paths["log"], paths["log"], append=True)
    except Exception as e:
        update_relay(thread, status="failed", error=f"無法啟動背景程序：{e}")
        sys.exit(f"無法啟動接手程序：{e}")
    update_relay(thread, pid=pid, pid_started=jobs.pid_started(pid), dispatch_created=True)
    print(f"已續跑分派 {key}（第 {resume_count} 次，交給 {NAMES[worker]}，背景程序 PID {pid}）。")
    if added_paths:
        print(f"已擴大允許修改範圍：{', '.join(added_paths)}（舊驗證結果已失效）")
    print(f"進度：{paths['progress']}")
    print(f"查詢：{agora_cmd()} status {thread.name} --wait 540")


_REAL_WORKTREE_PREPARE = worktree.prepare


def _prepare_worktree(root, dispatch_id, allowed, thread, *, worker=None, title=None, name=None, build_outputs=None,
                      commands=None):
    try:
        return worktree.prepare(
            root, dispatch_id, allowed, thread,
            worker=worker, title=title, name=name, build_outputs=build_outputs, commands=commands,
        )
    except TypeError as exc:
        if "unexpected keyword argument" not in str(exc) or worktree.prepare is _REAL_WORKTREE_PREPARE:
            raise
        return worktree.prepare(root, dispatch_id, allowed, thread)


def _cmd_assign_locked(ws: Workspace, args):
    if getattr(args, "resume", None):
        return _cmd_resume_locked(ws, args)
    thread = ws.resolve_thread(args.thread)
    owner = canonical(args.sender)
    state = load_state(thread)
    finalizer = state.get("finalizer") or {}
    if (jobs.pid_alive(finalizer.get("pid"), finalizer.get("pid_started"))
            or finalizer.get("finalize_job") and merge.merge_job_is_starting_grace(finalizer)):
        sys.exit("此討論串正在 finalize，請等待收尾完成後再分派。")
    if args.from_summary:
        if args.message is not None or args.file is not None:
            sys.exit("--from-summary 不能和 --message / --file 一起使用。")
        text = summary_handoff(ws, thread, state, args.yes)
    else:
        text = read_message(args)
    tier, model_arg, effort_arg = getattr(args, "tier", None), getattr(args, "model", None), getattr(args, "effort", None)
    if args.session and (tier or model_arg or effort_arg):
        sys.exit("延續既有對話（--session）時不能指定 --tier、--model 或 --effort：中途換模型可能不相容；要換等級請開新的分派。")
    if model_arg and tier:
        sys.exit("--model 與 --tier 只能擇一：--tier 依專案設定的等級選模型，--model 直接指定。")
    if args.session and not args.to:
        sys.exit("延續既有對話（--session）時要用 --to 指定接手方（那段對話屬於哪個 AI）。")
    dispatch_id = getattr(args, "dispatch_id", None) or uuid.uuid4().hex
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", dispatch_id):
        sys.exit("--dispatch-id 只能含英文字母、數字、底線或連字號，長度 1~128。")
    reason = (getattr(args, "reason", None) or "").strip()
    override = bool(getattr(args, "user_override", False))
    raw_priority = getattr(args, "priority", None)
    raw_priority_reason = getattr(args, "priority_reason", None)
    if raw_priority is not None or raw_priority_reason is not None:
        guard_host_only("assign --priority")
    try:
        priority_level, priority_reason = validate_priority_args(raw_priority, raw_priority_reason)
    except ValueError as exc:
        sys.exit(str(exc))
    if (reason or override) and not args.to:
        sys.exit("--reason 與 --user-override 只用於 --to 指定分派。")
    if args.to and not reason and config.shares(ws.control_root).get(canonical(args.to), 1) > 0:
        sys.exit("指定分派須用 --reason 記錄使用者指定或專長等理由；預設請省略 --to。")
    request = {"thread": thread.name, "from": owner, "text": text, "to": canonical(args.to) if args.to else None,
               "session": args.session, "tier": tier, "model": model_arg, "effort": effort_arg,
               "subagents": getattr(args, "subagents", None), "trigger": getattr(args, "trigger", None),
               "reason": reason, "user_override": override, "allowed_paths": getattr(args, "allow", None),
               "name": getattr(args, "name", None)}
    if priority_level is not None:
        request.update(priority=priority_level, priority_reason=priority_reason)
    import hashlib
    fingerprint = hashlib.sha256(json.dumps(request, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    previous = shares.dispatch_state(ws.root)["dispatches"].get(dispatch_id)
    if previous:
        if previous.get("request_hash") != fingerprint:
            sys.exit("此派工識別碼已用於不同工作單；新工作請使用新 --dispatch-id。")
        print(f"派工 {dispatch_id} 已成功建立（{NAMES[previous['party']]}），本次不重新執行或計件。")
        return
    old = state.get("relay") or {}
    if relay_alive(old) or jobs.alive(old):
        sys.exit(f"此討論串已有進行中的分派（{NAMES[old['worker']]}），請先 recall。")
    cfg = ws.config()
    try:
        timeout_seconds = config.check_timeout_seconds(cfg)
    except ValueError as exc:
        sys.exit(f"無效的驗證設定：{exc}")
    if cfg.get("check_framework") is not None:
        try:
            config.validate_check_framework(cfg.get("check_framework"), root=ws.root)
        except ValueError as exc:
            sys.exit(f"無效的 check_framework 設定：{exc}")
    try:
        context_files = config.context_files_setting(cfg.get("context_files"))
    except ValueError as exc:
        sys.exit(f"無效的 context_files 設定：{exc}")
    try:
        config.github_identity_setting(cfg.get("github_identity"))
    except ValueError as exc:
        sys.exit(f"無效的 github_identity 設定：{exc}")
    if context_files:
        try:
            allowed_preview = worktree.scope_patterns(getattr(args, "allow", None))
            worktree.preflight_context_files(ws.root, context_files, allowed_preview)
        except worktree.WorktreeError as exc:
            sys.exit(f"無法建立隔離分派：{exc}")
    if args.to:
        worker = require_enabled(ws, canonical(args.to))
        if config.shares(ws.control_root)[worker] == 0 and not (override and reason):
            sys.exit(routing.ZERO_SHARE_ROLE + " 指定零權重實作須加 --user-override 與 --reason 記錄使用者明確指定。")
        if args.session:
            plan = session_plan(ws, worker, args.session)
        else:
            plan = plan_model(ws, state, worker, tier, model_arg, effort_arg)
        u = party_usage(worker, plan.get("model"))
        decision = {"selection": "explicit", "candidates": {worker: usage_info(plan, u)}, "waiting": False}
        if not shares.eligible([worker], {worker: 1}, {worker: u}):
            sys.exit(f"指定的 {NAMES[worker]} 不合格：{describe_candidate(worker, decision['candidates'][worker])}。"
                     "已退出，不等待重置。")
        print(f"指定接手方：{describe_candidate(worker, decision['candidates'][worker])}")
    else:
        worker, plan, decision = pick_worker(ws, owner, ws.enabled(), state, tier, model_arg, effort_arg)
    commands = {k: cfg.get(k) for k in LOCKED_KEYS}
    if context_files:
        commands["context_files"] = context_files
    commands["check_timeout_seconds"] = timeout_seconds
    guard_agy_assignment(worker, commands)
    subagents_arg = getattr(args, "subagents", None)
    subagents = subagents_arg == "on"
    mark = quota.blocked(worker)
    if mark:
        print(f"⚠️ {NAMES[worker]} 在 {quota.fmt_time(mark.get('at'))} 被標記為無法使用（{mark.get('reason')}）；"
              f"若問題還在，接手會立即停止並顯示原因。")
    paths = relay_paths(thread)
    try:
        task = _prepare_worktree(
            ws.root, dispatch_id, getattr(args, "allow", None), thread,
            worker=worker, title=state.get("topic"), name=getattr(args, "name", None),
            build_outputs=cfg.get("build_outputs"), commands=commands,
        )
    except (worktree.WorktreeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        record_report_event(
            ws.control_root,
            {
                "type": "worktree_failed",
                "operation": "worktree",
                "status": "failed",
                "error": exc,
                "summary": f"建立隔離分派 worktree 失敗（{type(exc).__name__}）。",
                "feature": f"worktree_prepare:{type(exc).__name__}",
                "evidence": {"error": str(exc)},
            },
            thread=thread,
        )
        sys.exit(f"無法建立隔離分派：{exc}；已建立的資源保留，不自動覆蓋或刪除。")
    task["commands"] = commands
    task.update(worker=worker, started=now_str())
    if priority_level is not None:
        task["check_priority"] = {
            "level": priority_level,
            "reason": priority_reason,
            "by": owner,
            "time": now_str(),
        }
    worktree.save(task)
    if task["source_dirty"]:
        print("⚠️ 來源有未 commit 修改；新 worktree 從固定 HEAD 建立，不包含這些修改，原修改保留。")
    paths["control"].write_text(json.dumps({"stop_requested": False}), encoding="utf-8")
    if not paths["progress"].exists():
        paths["progress"].write_text(f"# 工作進度：{state['topic']}\n", encoding="utf-8")
    priority_progress_line = (
        f"\n驗證優先序：{format_priority_progress_line(dispatch_id, task['check_priority'], source='assign')}\n"
        if priority_level is not None else ""
    )
    with open(paths["progress"], "a", encoding="utf-8") as f:
        f.write(f"\n## {now_str()} · {NAMES[owner]} 分派給 {NAMES[worker]}\n\n{text.strip()}\n{priority_progress_line}")

    baseline = {"commit": task["base_sha"], "ref": task["branch"]}

    entry_record = {"kind": "dispatch", "dispatch_id": dispatch_id, "request_hash": fingerprint,
                    "time": time.time(), "party": worker, "thread": thread.name, "from": owner,
                    "selection": decision["selection"], "trigger": getattr(args, "trigger", None) or "manual",
                    "tier": plan.get("level"), "tier_requested": tier, "model": plan.get("model"), "effort": plan.get("effort"),
                    "candidates": decision["candidates"],
                    "reason": reason, "user_override": override,
                    **{k: task.get(k) for k in worktree.FIELDS}}
    dispatch_data = shares.dispatch_state(ws.root)
    dispatch_data["pending"] = {"entry": entry_record,
                                "schedule": decision.get("schedule", dispatch_data.get("schedule") or {})}
    shares.save_dispatch_state(ws.root, dispatch_data)
    with thread_lock(thread):
        state = load_state(thread)
        state["parties"].setdefault(worker, new_party())
        add_message(thread, state, owner, f"【工作分派 → {NAMES[worker]}】\n{text}")
        previous = state.get("relay") or {}
        if previous.get("status") in RELAY_ACTIVE:
            previous = {**previous, "status": "interrupted"}  # old worker was confirmed dead above
        completions.archive(thread, "relay", previous, state.get("topic", ""))
        archive_relay(thread, previous)
        # 模型在分派時凍結：之後各輪都用這裡記的，專案設定中途改了也不會悄悄換模型（model 為 None 表示 CLI 預設）
        state["relay"] = {"from": owner, "worker": worker, "status": "starting", "rounds": 0,
                          **{k: task.get(k) for k in worktree.FIELDS},
                          "allowed_paths": task["allowed_paths"],
                          "dispatch_id": dispatch_id, "dispatch_created": False,
                          "reason": reason, "user_override": override,
                          "session_id": args.session, "external_session": args.session,
                          "handoff": text.strip(), "started": now_str(), "started_ts": time.time(),
                          "updated": now_str(), "baseline": baseline, "frozen": True,
                          "tier": plan.get("level"), "tier_requested": tier,
                          "model": plan.get("model"), "effort": plan.get("effort"), "last_model_reported": None,
                          "last_model_requested": None, "last_effort_requested": None,
                          "model_source": plan.get("source"),
                          "model_known": bool(plan.get("model_known")),
                          "subagents": subagents, "selection": decision["selection"],
                          "trigger": getattr(args, "trigger", None) or "manual"}
        save_state(thread, state)
    level = f"{config.TIER_LABELS[plan['level']]}等級" if plan.get("level") else plan.get("source")
    add_system_note(thread, f"📋 {'自動挑選' if decision['selection'] == 'auto' else '指定'} {NAMES[worker]}"
                            f"（{level}：{plan.get('model') or 'CLI 預設模型'}"
                            + (f"、{plan['effort']}" if plan.get("effort") else "")
                            + ("，子代理：" + ("允許" if subagents else "不允許") if subagents is not None else "") + "）"
                            + f"；派工識別碼：{dispatch_id}"
                            + (f"；指定理由：{reason}" if reason else "")
                            + ("；使用者明確覆寫零權重實作限制" if override else "")
                            + "；候選：" + "；".join(describe_candidate(p, i) for p, i in decision["candidates"].items()))

    # 背景程序一啟動就讀 state.json 的 relay，所以先寫入 starting 再啟動；記下 PID 前的空檔由 relay_alive 的緩衝涵蓋
    entry = AGORA_ROOT_DIR / "agora.py"
    try:
        pid = jobs.spawn([sys.executable, str(entry), "--workspace", str(ws.root), "_work", thread.name,
                          "--dispatch-id", dispatch_id],
                         ws.root, paths["log"], paths["log"], append=True)
    except Exception as e:
        update_relay(thread, status="failed", error=f"無法啟動背景程序：{e}")
        sys.exit(f"無法啟動接手程序：{e}")
    update_relay(thread, pid=pid, pid_started=jobs.pid_started(pid), dispatch_created=True)
    shares.recover_dispatch(ws.root)
    print(f"已分派給 {NAMES[worker]}（背景程序 PID {pid}，關閉視窗也會繼續）。")
    if baseline.get("error"):
        print(f"⚠️ 沒有記錄分派基準，無法用 changes 檢視變更：{baseline['error']}")
    print(f"進度：{paths['progress']}")
    print(f"查詢：{agora_cmd()} status {thread.name} --wait 540")


def _auto_push_handoff(thread: Path, meta: dict) -> Optional[dict]:
    """Committed 分派收尾後自動推送 wip 到 handoff；不阻塞驗證佇列／鎖且不影響 commit。"""
    if not isinstance(meta, dict) or meta.get("commit_status") != "committed" or not meta.get("commit_sha"):
        return None
    from agoralib import handoff

    push_result = handoff.auto_push_dispatch(meta)
    if push_result is None:
        return None
    meta["handoff_push"] = push_result
    worktree.save(meta)
    line = handoff.format_push_status(
        push_result,
        thread=thread.name,
        dispatch_id=meta.get("dispatch_id"),
    )
    if push_result.get("status") != "skipped" and line:
        append_progress(thread, "handoff 自動推送", f"分派：{meta.get('dispatch_id')}；{line}")
    if push_result.get("status") in ("conflict", "failed", "paused") and line:
        add_system_note(thread, f"⚠️ {line}（本機 commit 不受影響）")
    return push_result


def finish_finalize(thread: Path, relay: dict, meta: dict, error=None, *, finalize_passed: bool = False):
    """Update this dispatch without replacing a newer assignment's relay."""
    if isinstance(meta, dict) and meta.get("manifest"):
        try:
            latest_meta = completions.read_object(Path(meta["manifest"]))
            if latest_meta.get("check_priority"):
                meta["check_priority"] = latest_meta["check_priority"]
        except (OSError, ValueError):
            pass
    final_status = _finalize_relay_status(thread, meta, error)
    result = {**relay, **{k: meta.get(k) for k in worktree.FIELDS},
              "status": final_status,
              "error": str(error) if error else None, "updated": now_str(), "waiting_until": None}
    if final_status in checkqueue.RELAY_INTERRUPTED_STATUSES and not result.get("recovery_command"):
        result["recovery_command"] = _default_recovery_command(thread, result)
    elif not error:
        result["recovery_command"] = None
    if finalize_passed and not error and meta.get("commit_status") == "committed" and meta.get("commit_sha"):
        result["finalize_passed"] = True
    if "finalize_previous_pid" in relay:
        result.update(pid=relay["finalize_previous_pid"], pid_started=relay.get("finalize_previous_pid_started"))
    with thread_lock(thread, wait=WORKER_LOCK_WAIT):
        state = load_state(thread)
        if (state.get("relay") or {}).get("dispatch_id") == meta["dispatch_id"]:
            state["relay"] = result
        if (state.get("finalizer") or {}).get("finalize_id") == relay.get("finalize_id"):
            state.pop("finalizer", None)
        save_state(thread, state)
        archive_relay(thread, result)
        completions.archive(thread, "relay", result, state.get("topic", ""))
    detail = str(error) if error else f"branch：{meta['branch']}；commit：{meta.get('commit_sha') or meta.get('commit_status')}"
    summary = failure_baseline.describe({**meta, "thread": str(thread)})
    if summary and not error:
        detail += "\n" + summary
    append_progress(thread, "finalize", f"分派：{meta['dispatch_id']}；{detail}")
    if error:
        interrupted_label = checkqueue.relay_interruption_label(result)
        if interrupted_label:
            rec_cmd = result.get("recovery_command") or _default_recovery_command(thread, result)
            add_system_note(thread, f"⏸ {interrupted_label}" + (f"｜恢復：{rec_cmd}" if rec_cmd else ""))
        elif checksummary.is_check_failure(result):
            msg = f"⚠️ {checksummary.format_check_failure_message(result)}"
            if failure_baseline.all_flaky(result):
                msg += "\n" + failure_baseline.flaky_hint({**result, "thread": str(thread)})
            add_system_note(thread, msg)
        elif isinstance(result.get("check_failure_summary"), dict):
            s = result["check_failure_summary"]
            log_part = f"（紀錄：{s['log']}）" if s.get("log") else ""
            msg = f"⚠️ {s.get('text') or '完整驗證失敗'}{log_part}"
            if failure_baseline.all_flaky(result):
                msg += "\n" + failure_baseline.flaky_hint({**result, "thread": str(thread)})
            add_system_note(thread, msg)
    tt = targeted.dispatch_test_summary(result)
    if tt and tt.get("summary"):
        add_system_note(thread, tt["summary"])


def _start_doc_confirmation_resume(ws: Workspace, thread: Path, meta: dict, relay: dict, *, owner: str) -> dict:
    """Resume the original worker for one round to confirm host-edited commit-message.md."""
    worker = meta.get("worker") or (relay or {}).get("worker") or meta.get("initial_worker")
    editor = (meta.get("doc_edit") or {}).get("by") or "主持方"
    if not worker or worker not in ws.enabled():
        raise worktree.WorktreeError(f"原接手方 {worker or '未知'} 未啟用或不存在，無法續跑確認。")
    if sandbox.network_restricted():
        raise worktree.WorktreeError("目前處於離線／網路受限沙箱，無法續跑原接手方確認。")
    plan = {"level": relay.get("tier"), "model": relay.get("model"), "effort": relay.get("effort"),
            "source": relay.get("model_source") or "沿用原分派", "model_known": bool(relay.get("model_known"))}
    u = party_usage(worker, plan.get("model"))
    if not shares.eligible([worker], {worker: 1}, {worker: u}):
        raise worktree.WorktreeError(f"原接手方 {NAMES[worker]} 額度不足或不合格，無法續跑確認。")
    mark = quota.blocked(worker)
    if mark:
        raise worktree.WorktreeError(f"原接手方 {NAMES[worker]} 目前被標記為無法使用（{mark.get('reason')}），無法續跑確認。")
    guard_agy_assignment(worker, meta.get("commands") or {})
    paths = relay_paths(thread)
    with shares.dispatch_lock(ws.control_root), thread_lock(thread, wait=WORKER_LOCK_WAIT):
        state = load_state(thread)
        key = meta["dispatch_id"]
        meta["commit_status"] = "needs_doc_confirmation"
        meta.pop("error", None)
        worktree.save(meta)
        if (state.get("finalizer") or {}).get("finalize_id") == relay.get("finalize_id"):
            state.pop("finalizer", None)
        resume_count = int(relay.get("resume_count") or 0) + 1
        resume_id = uuid.uuid4().hex
        resumed_relay = {**relay}
        for stale_key in ("finalize_id", "finalize_passed", "finalize_previous_pid", "finalize_previous_pid_started",
                          "finalize_job", "job_id", "host", "log"):
            resumed_relay.pop(stale_key, None)
        resumed_relay.update({
            "from": owner,
            "worker": worker,
            "status": "starting",
            "rounds": int(relay.get("rounds") or 0),
            **{k: meta.get(k) for k in worktree.FIELDS},
            "allowed_paths": meta["allowed_paths"],
            "dispatch_id": key,
            "dispatch_created": False,
            "started": now_str(),
            "started_ts": time.time(),
            "updated": now_str(),
            "error": None,
            "waiting_until": None,
            "blocked_reason": None,
            "resume_count": resume_count,
            "resume_id": resume_id,
            "run_id": resume_id,
            "doc_confirm_mode": True,
        })
        add_message(thread, state, owner, f"【提交說明確認 → {NAMES[worker]}】\n提交說明已由 {editor} 補寫，請確認技術主張。")
        state["relay"] = resumed_relay
        save_state(thread, state)
        archive_relay(thread, resumed_relay)
        append_progress(thread, f"提交說明確認（續跑第 {resume_count} 次）", f"由 {editor} 補寫，請 {NAMES[worker]} 確認。")
    entry = AGORA_ROOT_DIR / "agora.py"
    pid = jobs.spawn([sys.executable, str(entry), "--workspace", str(ws.root), "_work", thread.name,
                      "--dispatch-id", key, "--run-id", resume_id],
                     ws.root, paths["log"], paths["log"], append=True)
    return update_relay(thread, pid=pid, pid_started=jobs.pid_started(pid), dispatch_created=True)


FINALIZE_OPTIONS = ("accept_preexisting", "doc_exempt", "doc_edited_by", "doc_adopt",
                    "reason", "priority", "priority_reason", "sender")


def _finalize_options(ws: Workspace, args):
    guard_nested()
    accept = getattr(args, "accept_preexisting", False)
    doc_exempt = getattr(args, "doc_exempt", False)
    doc_adopt = getattr(args, "doc_adopt", False)
    reason = getattr(args, "reason", None)
    if doc_exempt:
        guard_user_only("finalize --doc-exempt", ws)
        if not (reason or "").strip():
            sys.exit("--doc-exempt 必須提供非空的 --reason")
    if doc_adopt:
        guard_user_only("finalize --doc-adopt", ws)
        if getattr(args, "sender", None) and canonical(args.sender) != HUMAN:
            sys.exit("只有使用者（--from user）可以採認補寫的提交說明，AI 不能代替使用者採認。")
        if not (reason or "").strip():
            sys.exit("--doc-adopt 必須提供非空的 --reason（使用者原話或理由）")
    raw_priority = getattr(args, "priority", None)
    raw_priority_reason = getattr(args, "priority_reason", None)
    if raw_priority is not None or raw_priority_reason is not None:
        guard_host_only("finalize --priority")
    try:
        priority_level, priority_reason = validate_priority_args(raw_priority, raw_priority_reason)
    except ValueError as exc:
        sys.exit(str(exc))
    if accept and not (reason or "").strip():
        sys.exit("--accept-preexisting 必須提供非空的 --reason")
    if reason and not (accept or doc_exempt or doc_adopt):
        sys.exit("--reason 必須搭配 --accept-preexisting、--doc-exempt 或 --doc-adopt")
    return priority_level, priority_reason


def _finalize_target(ws, thread, state, dispatch_id, *, recover):
    key, meta, relay, latest = load_recovery_target(ws, thread, state, dispatch_id)
    if meta.get("commit_status") == "committed" and meta.get("commit_sha"):
        return key, meta, relay, latest
    try:
        verify_recovery_inactive(state, relay, latest, meta, recover=recover)
    except worktree.WorktreeError as exc:
        pids = dict.fromkeys(str(record["pid"]) for record in (relay, latest, state.get("finalizer") or {})
                             if record.get("pid"))
        pid_note = f"（紀錄中的 PID：{', '.join(pids)}）" if pids else ""
        raise worktree.WorktreeError(
            f"{exc}{pid_note}。若程序仍在執行，請等待：`{agora_cmd()} watch`，"
            f"或用 `{agora_cmd()} recall {thread.name} --wait 540` 請它停止並等待"
        ) from exc
    if not meta.get("commit_sha"):
        worktree.validate(meta)
        require_workspace_trust(ws, frozen_commands=meta.get("commands"), allow_interactive=not recover)
        message = Path(meta["commit_message"])
        if ("commit_doc" not in meta and
                (not message.is_file() or not message.read_text(encoding="utf-8").strip())):
            raise worktree.WorktreeError(
                f"缺少非空的提交說明：{message}。主持方可補寫任務目的與測試範圍後重跑 finalize"
            )
    return key, meta, relay, latest


def _finalize_result_path(thread, job):
    return thread / "dispatches" / job["dispatch_id"] / f"finalize-{job['job_id']}.json"


def _interrupt_finalize(thread, state, job, view):
    """Called under the thread lock when the worker is definitively gone."""
    completions.archive(thread, "relay", view, state.get("topic", ""))
    if (state.get("relay") or {}).get("job_id") == job["job_id"]:
        result = {**view, "pid": job.get("finalize_previous_pid"),
                  "pid_started": job.get("finalize_previous_pid_started")}
        state["relay"] = result
        archive_relay(thread, result)
    state.pop("finalizer", None)
    save_state(thread, state)


def cmd_finalize(ws: Workspace, args):
    """Preflight and launch the manual finalize worker, waiting by default."""
    _finalize_options(ws, args)
    thread = ws.resolve_thread(args.thread)
    require_workspace_trust(ws)
    try:
        with shares.dispatch_lock(ws.control_root), thread_lock(thread, wait=WORKER_LOCK_WAIT):
            state = load_state(thread)
            previous = state.get("finalizer") or {}
            if previous.get("finalize_job"):
                alive, _ = merge.merge_job_liveness_status(previous)
                if alive is not False:
                    raise worktree.WorktreeError("收尾程序仍在執行或身分不明，請先查明程序狀態")
                _interrupt_finalize(thread, state, previous, completions.finalize_view(thread, previous))
            elif jobs.alive(previous):
                raise worktree.WorktreeError("收尾程序仍在執行")
            key, meta, relay, _ = _finalize_target(
                ws, thread, state, getattr(args, "dispatch_id", None), recover=False,
            )
            job_id = uuid.uuid4().hex
            log = Path(meta["manifest"]).parent / f"finalize-worker-{job_id[:8]}.log"
            job = {**relay, "dispatch_id": key, "job_id": job_id, "finalize_id": job_id,
                   "finalize_job": True, "status": "starting", "host": socket.gethostname(),
                   "requested_ts": time.time(), "pid": None, "pid_started": None, "error": None,
                   "updated": now_str(), "waiting_until": None,
                   "log": str(log)}
            result_path = _finalize_result_path(thread, job)
            completions.atomic_write(result_path, {
                "options": {name: getattr(args, name, None) for name in FINALIZE_OPTIONS},
                "control_at_request": read_control_for_recovery(thread),
            })
            state["finalizer"] = job
            save_state(thread, state)
        argv = [sys.executable, str(AGORA_ROOT_DIR / "agora.py"), "--workspace", str(ws.root),
                "_finalize-worker", thread.name, "--dispatch-id", key, "--job-id", job_id]
        try:
            takeover = detach.launch(argv, ws.root, log, log, append=True,
                                     env={"AGORA_WORKSPACE": str(ws.root)}, timeout=merge.MERGE_START_GRACE)
        except (detach.DetachError, OSError, ValueError) as exc:
            with thread_lock(thread, wait=WORKER_LOCK_WAIT):
                state = load_state(thread)
                current = state.get("finalizer") or {}
                if current.get("job_id") == job_id and current.get("status") == "starting":
                    view = completions.finalize_view(thread, {**current, "requested_ts": 0, "started_ts": 0})
                    _interrupt_finalize(thread, state, current, {**view, "error": str(exc)})
            raise worktree.WorktreeError(f"無法啟動背景 finalize worker：{exc}") from exc
        if getattr(args, "background", False):
            print(f"finalize 背景作業 {job_id} 已接手（PID {takeover.pid}）。")
            print(f'查詢：{agora_cmd()} status "{thread.name}" 或 {agora_cmd()} watch')
            return
        read_failed_since: Optional[float] = None
        while True:
            try:
                result = completions.read_object(result_path)
                if "exit_code" in result:
                    print(result["stdout"], end="")
                    if result["exit_code"]:
                        sys.exit(result["error"] or result["exit_code"])
                    return
                current = load_state(thread).get("finalizer") or {}
            except (OSError, ValueError):
                now = time.monotonic()
                if read_failed_since is None:
                    read_failed_since = now
                if now - read_failed_since >= merge.MANIFEST_READ_RETRY_TIMEOUT:
                    raise
                time.sleep(0.1)
                continue
            read_failed_since = None
            if current.get("job_id") != job_id:
                current = {**job, "status": "checking", "pid": takeover.pid,
                           "pid_started": takeover.pid_started}
            view = completions.finalize_view(thread, current)
            if view["status"] == "interrupted":
                with thread_lock(thread, wait=WORKER_LOCK_WAIT):
                    if "exit_code" in completions.read_object(result_path):
                        continue
                    state = load_state(thread)
                    owned = state.get("finalizer") or {}
                    if owned.get("job_id") == job_id:
                        alive, _ = merge.merge_job_liveness_status(owned)
                        if alive is True:
                            continue
                        if alive is False:
                            _interrupt_finalize(thread, state, owned, view)
                sys.exit(f"{view['error']}。成果保留；恢復：{view['recovery_command']}")
            time.sleep(0.1)
    except (worktree.WorktreeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(f"finalize 未提交：{exc}")


def cmd_finalize_worker(ws, args):
    try:
        detach.accept()
    except detach.DetachError as exc:
        sys.exit(f"finalize worker 接手失敗：{exc}")
    thread = ws.resolve_thread(args.thread)
    output = io.StringIO()
    exit_code, error = 0, None
    job = {"dispatch_id": args.dispatch_id, "job_id": args.job_id}
    if not re.fullmatch(r"[a-f0-9]{32}", args.job_id) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args.dispatch_id):
        sys.exit("finalize worker 作業識別碼無效。")
    with shares.dispatch_lock(ws.control_root), thread_lock(thread, wait=WORKER_LOCK_WAIT):
        state = load_state(thread)
        request = state.get("finalizer") or {}
        if any(request.get(key) != value for key, value in job.items()) or request.get("status") != "starting":
            sys.exit("finalize worker 作業已接手或被取代，拒絕執行。")
        if not merge.merge_job_is_starting_grace(request):
            _interrupt_finalize(thread, state, request, completions.finalize_view(thread, request))
            sys.exit("finalize worker 啟動寬限逾時，拒絕執行。")
        pid, pid_started = os.getpid(), jobs.pid_started(os.getpid())
        if pid_started is None:
            sys.exit("finalize worker 無法確認程序建立時間。")
        request.update(status="checking", pid=pid, pid_started=pid_started)
        save_state(thread, state)
    try:
        with redirect_stdout(output):
            _execute_finalize(ws, thread, job)
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else 1
        error = exc.code if isinstance(exc.code, str) else None
    with thread_lock(thread, wait=WORKER_LOCK_WAIT):
        state = load_state(thread)
        current = state.get("finalizer") or {}
        if current.get("job_id") == args.job_id:
            if exit_code:
                completions.archive(thread, "relay", {**current, "status": "failed", "error": error},
                                    state.get("topic", ""))
            state.pop("finalizer", None)
            save_state(thread, state)
        path = _finalize_result_path(thread, job)
        completions.atomic_write(path, {**completions.read_object(path),
                                       "exit_code": exit_code, "error": error, "stdout": output.getvalue()})
    if exit_code:
        sys.exit(error or exit_code)


def _execute_finalize(ws, thread, job):
    started = False
    recovered_commit = False
    relay = None
    meta = None
    priority_note = None
    try:
        # Serialize setup with assign, but release both locks throughout the check.
        # recall can then write a NEW stop request while checks run or queue.
        with shares.dispatch_lock(ws.control_root), thread_lock(thread, wait=WORKER_LOCK_WAIT):
            state = load_state(thread)
            request = state.get("finalizer") or {}
            if any(request.get(key) != value for key, value in job.items()) or request.get("pid") != os.getpid():
                sys.exit("finalize worker 作業已被取代，拒絕執行。")
            options = completions.read_object(_finalize_result_path(thread, job))
            args = argparse.Namespace(**options["options"])
            priority_level, priority_reason = _finalize_options(ws, args)
            require_workspace_trust(ws, allow_interactive=False)
            control = read_control_for_recovery(thread)
            if control.get("stop_requested") and options["control_at_request"] != control:
                sys.exit("finalize 未提交：啟動期間已要求停止，成果保留。")
            key, meta, relay, latest = _finalize_target(
                ws, thread, {**state, "finalizer": None}, job["dispatch_id"], recover=True,
            )
            accept, reason = args.accept_preexisting, args.reason
            doc_exempt, doc_edited_by, doc_adopt = args.doc_exempt, args.doc_edited_by, args.doc_adopt
            # A recorded commit is already complete; do not rerun checks or Git.
            if meta.get("commit_status") == "committed" and meta.get("commit_sha"):
                was_non_done = relay.get("status") != "done"
                relay = {**meta, **relay, **{k: meta.get(k) for k in worktree.FIELDS}}
                if was_non_done:
                    relay["finalize_id"] = "committed-" + meta["commit_sha"]
                    recovered_commit = True
                else:
                    relay.setdefault("finalize_id", "committed-" + meta["commit_sha"])
            else:
                clear_stop_for_recovery(thread, meta, "finalize")
                if priority_level is not None:
                    by = canonical(args.sender) if getattr(args, "sender", None) else ((relay or {}).get("from") or HUMAN)
                    cp = {"level": priority_level, "reason": priority_reason, "by": by, "time": now_str()}
                    meta["check_priority"] = cp
                    worktree.save(meta)
                    priority_note = format_priority_progress_line(key, cp, source="finalize")
                relay = {**relay, **job, "finalize_id": job["job_id"], "finalize_job": True,
                         "host": request["host"], "log": request["log"], "status": "checking",
                         **({"check_priority": meta["check_priority"]} if meta.get("check_priority") else {}),
                         "finalize_previous_pid": relay.get("pid"),
                         "finalize_previous_pid_started": relay.get("pid_started"),
                         "pid": request["pid"], "pid_started": request["pid_started"],
                         "updated": now_str(), "error": None}
                relay.pop("finalize_passed", None)
                relay.pop("recovery_command", None)
                state["finalizer"] = relay
                if latest.get("dispatch_id") == key:
                    state["relay"] = relay
                save_state(thread, state)
                archive_relay(thread, relay)
                started = True
        if priority_note:
            append_progress(thread, "驗證優先序", priority_note)
        if started:
            extra = {"doc_exempt": True} if doc_exempt else {}
            if doc_edited_by:
                extra["doc_edited_by"] = doc_edited_by
            if doc_adopt:
                extra["doc_adopt"] = True
            effective_sender = HUMAN if doc_adopt else (getattr(args, "sender", None) or relay.get("from") or HUMAN)
            try:
                trust.ensure_trusted(ws.control_root, interactive=False, frozen_commands=meta.get("commands"))
                meta = worktree.finalize(meta, run_task_check, lambda: not stop_requested(thread),
                                         accept_preexisting=accept, reason=reason, **extra,
                                         sender=effective_sender)
            except trust.TrustError as exc:
                if started:
                    finish_finalize(thread, relay, meta, exc)
                sys.exit(f"finalize 未提交：{exc}")
            except worktree.DocConfirmationRequired as exc:
                owner = getattr(args, "sender", None) or relay.get("from") or HUMAN
                try:
                    resumed = _start_doc_confirmation_resume(ws, thread, meta, relay, owner=owner)
                except (worktree.WorktreeError, OSError, ValueError, CallError, SystemExit) as resume_exc:
                    editor = (meta.get("doc_edit") or {}).get("by") or doc_edited_by or "<party>"
                    hint_msg = (
                        f"{resume_exc} 若接手方缺席或無法續跑，可由使用者具名採認：\n"
                        f'agora finalize "{thread.name}" --dispatch-id {meta["dispatch_id"]} '
                        f'--doc-edited-by {editor} --doc-adopt --reason "<使用者原話或理由>"'
                    )
                    finish_finalize(thread, relay, meta, hint_msg)
                    sys.exit(f"finalize 未提交：{hint_msg}")
                print(
                    f"提交說明已由 {(meta.get('doc_edit') or {}).get('by') or doc_edited_by} 補寫，"
                    f"已續跑原接手方 {NAMES[resumed['worker']]} 確認技術主張（背景程序 PID {resumed['pid']}）。"
                )
                print(f"查詢：{agora_cmd()} status {thread.name} --wait 540")
                return
        if (started or recovered_commit) and isinstance(meta, dict):
            if meta.get("commit_status") == "committed" and meta.get("commit_sha"):
                if started or not meta.get("handoff_push"):
                    _auto_push_handoff(thread, meta)
        finish_finalize(thread, relay, meta, finalize_passed=started or recovered_commit)
    except (worktree.WorktreeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        draft_info = (meta or {}).get("report_draft") if isinstance(meta, dict) else None
        if (not draft_info and not isinstance(exc, worktree.AppIdentityError)
                and (meta or {}).get("commit_status") not in ("needs_doc", "needs_doc_confirmation", "doc_disputed")
                and not _is_check_interrupted(meta)):
            draft_info = record_report_event(
                ws.control_root,
                _finalize_failure_event(thread, meta if isinstance(meta, dict) else None, exc),
                thread=thread,
            )
            if draft_info and isinstance(meta, dict) and meta.get("manifest"):
                try:
                    meta["report_draft"] = draft_info
                    worktree.save(meta)
                except Exception:
                    pass
        if started:
            finish_finalize(thread, relay, meta, exc)
        else:
            append_progress(thread, "finalize", f"未提交：{exc}")
        if isinstance(exc, worktree.AppIdentityError):
            sys.exit(f"finalize 未提交：{exc}")
        hint = resume_scope_hint(thread, relay)
        sys.exit(f"finalize 未提交：{exc}。成果保留；請修正上述原因後重新執行 finalize，停止時請先確認可重新收尾。"
                 + (f"\n建議續跑指令（不自動核准）：{hint}" if hint else ""))
    print(f"finalize 完成：{meta['branch']}｜{meta.get('commit_sha') or meta.get('commit_status')}")
    if isinstance(meta, dict) and meta.get("handoff_push"):
        from agoralib import handoff
        hp_line = handoff.format_push_status(
            meta["handoff_push"],
            thread=thread.name,
            dispatch_id=meta.get("dispatch_id"),
        )
        if hp_line and meta["handoff_push"].get("status") != "skipped":
            print(hp_line)


def cmd_accept(ws: Workspace, args):
    """Commit an approved checked tree or record the user's matching Git commit."""
    guard_user_only("agora accept", ws)
    thread = ws.resolve_thread(args.thread)
    push_meta = None
    relay = None
    try:
        with shares.dispatch_lock(ws.control_root), thread_lock(thread):
            state = load_state(thread)
            _, meta, relay, latest = load_recovery_target(ws, thread, state, args.dispatch_id)
            previously_awaiting = meta.get("commit_status") == "awaiting_acceptance"
            verify_recovery_inactive(state, relay, latest, meta)
            if read_control_for_recovery(thread).get("stop_requested"):
                raise worktree.WorktreeError("已要求停止，請重新收尾")
            recovered = meta.get("acceptance") or {}
            if (previously_awaiting and meta.get("commit_status") == "committed"
                    and recovered.get("by") == args.sender and recovered.get("instruction") == args.instruction
                    and recovered.get("claim") == args.claim):
                worktree.finalize(meta, run_task_check)
            else:
                try:
                    worktree.accept(meta, sender=args.sender, instruction=args.instruction, claim=args.claim,
                                    can_commit=lambda: not read_control_for_recovery(thread).get("stop_requested"))
                except worktree.WorktreeError:
                    if previously_awaiting and meta.get("commit_status") == "pending":
                        _record_pending_acceptance(thread, state, meta, relay)
                    raise
            push_meta = meta
        if push_meta.get("commit_status") == "committed" and push_meta.get("commit_sha"):
            _auto_push_handoff(thread, push_meta)
        with thread_lock(thread):
            state = load_state(thread)
            latest = state.get("relay") or {}
            result = {**relay, **{key: push_meta.get(key) for key in worktree.FIELDS},
                      "status": "done", "error": None, "updated": now_str(), "finalize_passed": True}
            if latest.get("dispatch_id") == push_meta["dispatch_id"]:
                state["relay"] = result
                save_state(thread, state)
            archive_relay(thread, result)
            completions.archive(thread, "relay", result, state.get("topic", ""))
    except (worktree.WorktreeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(f"accept 未完成：{exc}")
    append_progress(thread, "accept", f"分派 {push_meta['dispatch_id']}，由 {args.sender} 核准提交 {push_meta['commit_sha']}")
    print(f"已核准提交 {push_meta['commit_sha']}")


def cmd_merge(ws: Workspace, args):
    """使用者明確要求時，以 --no-ff 合併已驗證提交的分派分支並整合驗證與清理。"""
    return merge.cmd_merge(ws, args)


def cmd_changes(ws: Workspace, args):
    """分派期間的變更：相對於 assign 當下的工作區快照（期間任何人的修改都會列出）"""
    thread = ws.resolve_thread(args.thread)
    relay = load_state(thread).get("relay") or {}
    dispatch_id = getattr(args, "dispatch_id", None)
    if dispatch_id:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", dispatch_id):
            sys.exit("無效的 dispatch ID")
        try:
            relay = json.loads((thread / "dispatches" / dispatch_id / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            sys.exit(f"找不到分派紀錄：{exc}")
        if relay.get("dispatch_id") != dispatch_id or relay.get("control_root") != str(ws.root.resolve()):
            sys.exit("分派紀錄與工作區不符")
    base = relay.get("baseline") or {}
    if relay.get("worktree"):
        base = {"commit": relay["base_sha"], "ref": relay["branch"]}
    if not base.get("commit"):
        sys.exit("此討論串的分派沒有記錄基準" + (f"：{base['error']}" if base.get("error") else "（尚未分派，或是舊版的分派）。"))
    try:
        target_ref = relay["branch"] if relay.get("worktree") else None
        if target_ref and not merge.ref_exists(ws.root, f"refs/heads/{target_ref}") and relay.get("commit_sha"):
            target_ref = relay["commit_sha"]
        files = (snapshot.branch_changes(ws.root, relay["base_sha"], target_ref)
                 if relay.get("worktree") else snapshot.changes(ws.root, base["commit"]))
    except (snapshot.SnapshotError, OSError, subprocess.SubprocessError) as e:
        sys.exit(str(e))
    writes = agora_writes(ws.root, relay_started_ts(relay))
    for f in files:
        f["agora_update"] = f["status"] != "D" and written_by_agora(ws.root, f["path"], writes)
    if args.json:
        print(json.dumps({"baseline": base["commit"], "ref": base.get("ref"), "since": relay.get("started"),
                          **{k: relay.get(k) for k in worktree.FIELDS},
                          "worker": relay.get("worker"), "status": relay.get("status"), "files": files},
                         ensure_ascii=False, indent=2))
        return
    print(f"分派變更（{relay['base_sha']}...{relay['branch']}；僅已提交成果）：" if relay.get("worktree")
          else f"分派期間的變更（{relay.get('started')} 起；期間任何人的修改都會列出）：")
    if not files:
        print("  沒有變更。")
    for f in files:
        print(f"  {snapshot.STATUS.get(f['status'], f['status'])}  {f['path']}" + ("（Agora 自動更新）" if f["agora_update"] else ""))
    if files:
        print(f"\n查看內容：git diff {relay['base_sha']}...{relay['branch']}" if relay.get("worktree")
              else f"\n查看內容：git diff {base['commit'][:12]} -- <檔案>（未追蹤的新檔不在 git diff 內）")


def append_progress(thread: Path, title: str, body: str = ""):
    """Agora 自己寫進進度檔的紀錄（與接手方寫的進度並列，方便分派方一起看）"""
    with open(relay_paths(thread)["progress"], "a", encoding="utf-8") as f:
        f.write(f"\n## {now_str()} · Agora：{title}\n" + (f"\n{body.strip()}\n" if body.strip() else ""))


def denial_kind(action: str) -> str:
    action = (action or "").lower()
    if action.startswith("mcp"):
        return "mcp"
    if action in ("read_url", "execute_url", "web_search", "command", "write_file"):
        return action
    if action in ("run_command", "bash", "shell"):
        return "command"
    if "url" in action:
        return "read_url"
    if "write" in action or "edit" in action:
        return "write_file"
    return "other"


def _targets(denials: list) -> str:
    targets = list(dict.fromkeys(d["target"] for d in denials if d.get("target")))
    return f"（{'、'.join(targets[:3])}{'…' if len(targets) > 3 else ''}）" if targets else ""


DENIAL_NOTES = {
    "command": "上一輪因為執行了未授權的終端指令{targets}而中斷。列目錄、讀檔、搜尋請改用內建檔案工具，"
               "終端指令只用工作方式裡列出的那幾個，一字不差、不加參數。",
    "read_url": "上一輪讀取網址{targets}被拒，整輪中斷。這個網址不在允許清單；如果工作需要這份來源，"
                "請停止並回報【已暫停】，不要用記憶或其他來源替代。",
    "execute_url": "上一輪開啟網址{targets}被拒，整輪中斷。這個網址不在允許清單；如果工作需要它，"
                   "請停止並回報【已暫停】，不要用記憶或其他來源替代。",
    "web_search": "上一輪網路搜尋{targets}被拒，整輪中斷。目前不允許搜尋；如果工作需要外部資料，"
                  "請停止並回報【已暫停】，不要用記憶替代。",
    "write_file": "上一輪寫入檔案{targets}被拒，整輪中斷。只能修改工作區內、工作單範圍的檔案；"
                  "需要改其他位置時，請停止並回報【已暫停】，說明要改什麼。",
    "mcp": "上一輪使用 MCP 工具{targets}被拒，整輪中斷。這個工具不在允許清單；如果工作需要它，"
           "請停止並回報【已暫停】，不要用其他方式替代它的結果。",
    "other": "上一輪使用的工具{targets}被拒，整輪中斷。它不在允許清單，請改用允許的工具完成；"
             "做不到時停止並回報【已暫停】，說明需要什麼權限。",
}


def denial_note_for(denials: list) -> str:
    """接續被拒的那一輪時附加的說明：依被拒動作的種類各說一次"""
    by_kind: dict = {}
    for d in denials:
        by_kind.setdefault(denial_kind(d.get("action")), []).append(d)
    if "other" in by_kind:   # 沒有對應說明的種類，把種類名稱也帶上
        by_kind["other"] = [{"target": f"{d.get('action') or 'unknown'}：{d['target']}" if d.get("target")
                             else d.get("action") or "unknown"} for d in by_kind["other"]]
    return "".join("\n" + DENIAL_NOTES[k].format(targets=_targets(v)) for k, v in by_kind.items())


def denial_summary(relay: dict) -> Optional[str]:
    """「本次接手有 N 次工具被拒：read_url ×2」；沒有被拒時回傳 None"""
    denied = relay.get("denied") or []
    if not denied:
        return None
    counts: dict = {}
    for d in denied:
        action = d.get("action") or "unknown"
        counts[action] = counts.get(action, 0) + 1
    return f"本次接手有 {len(denied)} 次工具被拒：" + "、".join(f"{a} ×{n}" for a, n in counts.items())


def unverified_warning(relay: dict) -> Optional[str]:
    """宣告完成、但有理由懷疑結果的依據或完整性時，提醒分派方查證（兩種情況都有時一併列出）：
    工具被拒過（被拒的來源可能沒有真的讀到）；有幾輪 CLI 回報串流中斷（回覆可能不完整，完成標記也可能是截斷前的內容）"""
    if relay.get("status") != "done":
        return None
    parts = []
    if relay.get("denied"):
        detail = ("有被拒目標不明，仍需查證結果的依據" if any(not d.get("target") for d in relay["denied"])
                  else "被拒的來源可能沒有真的讀到，請查證結果的依據（例如被拒的網址、指令輸出）")
        parts.append(f"接手期間有工具被拒，之後卻宣告【工作完成】。{detail}，不要直接採用。")
    rounds = relay.get("interrupted_rounds") or 0
    if rounds:
        parts.append(f"接手期間有 {rounds} 輪 CLI 回報串流中斷（連線中斷，原因待查），回覆可能不完整："
                     "【工作完成】不代表工作已驗證，請以 git diff 與進度檔確認。")
    return "".join(parts) or None


def sleep_until(thread: Path, ts: float) -> bool:
    while time.time() < ts:
        if stop_requested(thread):
            return False
        time.sleep(min(60, max(1, ts - time.time())))
    return True


LOCKED_KEYS = ("build", "check", "check_framework", "check_timeout_seconds", "commit_doc", "commit_policy", "context_files", "github_identity")
GUARDED_KEYS = (*LOCKED_KEYS, "add_dirs", "report_repo")


def guarded_settings(data: dict) -> dict:
    """接手方不能自己改的設定：會影響它能執行的指令（build、check）與能寫的範圍（add_dirs、沙箱）"""
    timeout = data.get("check_timeout_seconds", config.DEFAULT_CHECK_TIMEOUT_SECONDS)
    return {**{k: data.get(k) for k in GUARDED_KEYS},
            "check_timeout_seconds": (type(timeout), timeout),
            "sandbox": {p: item["sandbox"] for p, item in (data.get("parties") or {}).items()
                        if isinstance(item, dict) and item.get("sandbox")}}


def read_config_text(root: Path) -> Optional[str]:
    try:
        return config.config_path(root).read_text(encoding="utf-8")
    except OSError:
        return None


def guard_config(root: Path, original: Optional[str], thread: Path, worker: str) -> bool:
    """接手一輪結束後，受保護的設定被改動就還原；其他設定（例如期間在面板調整的模型）保留"""
    current = read_config_text(root)
    if current == original:
        return False

    def parse(text):
        try:
            data = json.loads(text) if text is not None else {}
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    before = parse(original)
    after = parse(current) if current is not None else None
    if before is None or (after is not None and guarded_settings(after) == guarded_settings(before)):
        return False
    path = config.config_path(root)
    if after is None:   # 被刪除或改成無法解析：整個檔案還原
        if original is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(original, encoding="utf-8")
    else:
        for k in GUARDED_KEYS:
            if k in before:
                after[k] = before[k]
            else:
                after.pop(k, None)
        old_sandbox = guarded_settings(before)["sandbox"]
        for item in (after.get("parties") or {}).values():
            if isinstance(item, dict):
                item.pop("sandbox", None)
        for p, value in old_sandbox.items():
            after.setdefault("parties", {}).setdefault(p, {})["sandbox"] = value
        config.save(root, after)
    add_system_note(thread, f"⚠️ {NAMES[worker]} 這輪改動了 .agora/config.json 的 build／check／check_framework／"
                            f"check_timeout_seconds／commit_doc／commit_policy／context_files／github_identity／"
                            f"add_dirs／report_repo／沙箱設定，已還原。"
                            f"這些設定只能由 {NAMES[HUMAN]} 調整；若是 {NAMES[HUMAN]} 在這段期間自己改的，請再設定一次。")
    return True


# 接手方不能改的檔案：hook 與會自動執行指令的設定，改了等於繞過終端指令的白名單
# （下一次 Agora 呼叫 AI、使用者 commit 或開啟資料夾時就會執行）。Claude 直接禁止編輯，其他 CLI 只能事後還原。
PROTECTED_FILES = (".claude/settings.json", ".claude/settings.local.json", ".agents/hooks.json",
                   ".codex/config.toml", ".codex/hooks.json", ".vscode/tasks.json")


def git_hooks_dir(root: Path) -> Optional[Path]:
    try:
        out = subprocess.run([executables.git(root), "rev-parse", "--git-path", "hooks"], cwd=root, capture_output=True, text=True,
                             encoding="utf-8", timeout=30, **quota.NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode or not out.stdout.strip():
        return None
    path = Path(out.stdout.strip())
    return path if path.is_absolute() else root / path


def protected_files(root: Path) -> dict:
    """受保護檔案目前的內容：{顯示用路徑: bytes 或 None（不存在）}"""
    out = {}
    for rel in PROTECTED_FILES:
        try:
            out[rel] = (root / rel).read_bytes()
        except OSError:
            out[rel] = None
    hooks = git_hooks_dir(root)
    if hooks and hooks.is_dir():
        for p in hooks.iterdir():
            if p.is_file():
                try:
                    out[str(p)] = p.read_bytes()
                except OSError:
                    pass
    return out


def guard_files(root: Path, before: dict, thread: Path, worker: str, since: Optional[float] = None) -> List[str]:
    """接手一輪結束後，受保護的檔案被新增、修改或刪除就還原，並記在逐字稿。
    這輪期間 agora install 寫入的（內容與 install 記下的雜湊相同）標成「Agora 自動更新」，不還原、不算接手方的改動"""
    after = protected_files(root)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    writes = agora_writes(root, since) if since else {}
    updated = [k for k in changed if after.get(k) is not None and written_by_agora(root, k, writes)]
    if updated:
        add_system_note(thread, f"ℹ️ 這輪期間 agora install 更新了 {'、'.join(updated)}"
                                f"（Agora 自動更新，不是 {NAMES[worker]} 的改動，已保留）。")
    changed = [k for k in changed if k not in updated]
    for key in changed:
        path = Path(key) if Path(key).is_absolute() else root / key
        try:
            if before.get(key) is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(before[key])
        except OSError:
            pass
    if changed:
        shown = [Path(k).relative_to(root).as_posix() if Path(k).is_absolute() and root in Path(k).parents else k
                 for k in changed]
        add_system_note(thread, f"⚠️ {NAMES[worker]} 這輪改動了 hook 或自動執行的設定（{'、'.join(shown)}），已還原。"
                                f"這些檔案只能由 {NAMES[HUMAN]} 修改；若是 {NAMES[HUMAN]} 在這段期間自己改的，請再改一次。")
    return changed


def cmd_work(ws: Workspace, args):
    """背景接手程序（由 assign 啟動）"""
    thread = ws.resolve_thread(args.thread)
    paths = relay_paths(thread)
    relay = load_state(thread)["relay"]
    if relay.get("dispatch_id") or getattr(args, "dispatch_id", None):
        with shares.dispatch_lock(ws.control_root):
            data = recover_assignments(ws)
            relay = load_state(thread)["relay"]
            if (getattr(args, "dispatch_id", None) != relay.get("dispatch_id")
                    or (getattr(args, "run_id", None) and args.run_id != relay.get("run_id"))
                    or not relay.get("dispatch_created")
                    or (not relay.get("resume_count") and relay["dispatch_id"] not in data["dispatches"])):
                return   # 建立中斷或已被新工作取代，絕不執行未提交的分派
    worker, owner = relay["worker"], relay["from"]
    log = lambda msg: print(f"[{now_str()}] {msg}", flush=True)  # noqa: E731
    try:
        trust.ensure_trusted(ws.control_root, interactive=False)
    except trust.TrustError as exc:
        update_relay(thread, status="failed", error=str(exc))
        append_progress(thread, "工作區信任驗證失敗", str(exc))
        return
    task = None
    work_root = ws.root
    if relay.get("worktree"):
        try:
            task = worktree.load(relay)
            trust.ensure_trusted(ws.control_root, interactive=False, frozen_commands=task.get("commands"))
            worktree.recover_commit(task)
            work_root = worktree.validate(task)
            if task.get("commit_sha"):
                task = worktree.finalize(task, run_task_check)
                if task.get("commit_status") == "committed" and task.get("commit_sha") and not task.get("handoff_push"):
                    _auto_push_handoff(thread, task)
                update_relay(thread, status="done", **{k: task.get(k) for k in worktree.FIELDS})
                append_progress(thread, "恢復已完成的提交", task["commit_sha"] + "；不重複呼叫 AI 或提交。")
                return
            worktree.setup_environment(task)
            update_relay(thread, environment_status=task["environment_status"])
        except trust.TrustError as exc:
            update_relay(thread, status="failed", error=str(exc), environment_status="failed")
            append_progress(thread, "工作區信任驗證失敗", str(exc))
            return
        except (worktree.WorktreeError, OSError, subprocess.SubprocessError) as exc:
            if task and task.get("commit_status") == "needs_doc":
                update_relay(thread, status="needs_doc", error=str(exc))
                return
            draft_info = record_report_event(
                ws.control_root,
                {
                    "type": "worktree_failed",
                    "operation": "worktree",
                    "status": "failed",
                    "error": exc,
                    "summary": f"隔離環境建立或驗證失敗（{type(exc).__name__}）。",
                    "feature": f"worktree_setup:{type(exc).__name__}",
                    "evidence": {"error": str(exc)},
                },
                thread=thread,
            )
            extra_fields = {}
            if draft_info:
                extra_fields["report_draft"] = draft_info
                if isinstance(task, dict) and task.get("manifest"):
                    try:
                        task["report_draft"] = draft_info
                        worktree.save(task)
                    except Exception:
                        pass
            update_relay(thread, status="failed", error=str(exc), environment_status="failed", **extra_fields)
            append_progress(thread, "隔離環境建立或驗證失敗", str(exc) + "；資源保留，不降級驗證。")
            return

    # 輪數上限只算真正跑完的輪；等額度、被拒重試不算（等待有時間間隔，被拒重試另有上限，不會空轉）
    denial_retries, quota_retries, denial_note = 0, 0, ""
    test_warning_recorded = False
    doc_repair = None
    doc_repair_used = bool(task and task.get("doc_repair_used"))
    run_rounds = 0 if relay.get("resume_count") else relay.get("rounds", 0)
    while run_rounds < MAX_WORK_ROUNDS:
        if stop_requested(thread):
            update_relay(thread, status="stopped", waiting_until=None)
            add_system_note(thread, f"🔁 {NAMES[owner]} 已收回工作，{NAMES[worker]} 停止接手。")
            return
        try:
            round_approval = trust.ensure_trusted(
                ws.control_root, frozen_commands=task.get("commands") if task else None,
            )
        except trust.TrustError as exc:
            update_relay(thread, status="stopped", waiting_until=None, error=str(exc))
            add_system_note(thread, f"⛔ {exc}")
            append_progress(thread, "工作區信任已變更或撤銷", str(exc))
            return

        if config.shares(ws.control_root)[worker] == 0 and not (relay.get("user_override") and relay.get("reason")):
            update_relay(thread, status="stopped", error="零權重實作未取得使用者明確覆寫。")
            append_progress(thread, "零權重接手已停止", routing.ZERO_SHARE_ROLE)
            return

        cfg = task["commands"] if task else ws.config()
        has_build = bool(cfg.get("build"))
        agora = agora_cmd()
        permission_error, test_warning = agy_work_permissions(worker, agora, has_build)
        if permission_error:
            update_relay(thread, status="blocked", waiting_until=None, error=permission_error,
                         blocked_reason="缺少必要指令權限")
            append_progress(thread, "Antigravity 接手已停止", permission_error)
            return

        usage = party_usage(worker, relay.get("model"))
        if relay.get("dispatch_id") and not shares.eligible([worker], {worker: 1}, {worker: usage}):
            update_relay(thread, status="stopped", waiting_until=None, error="接手方額度不再合格，已退出，不等待重置。")
            append_progress(thread, "接手方額度不再合格", "已退出，不等待重置；請在有合格接手方後建立新派工。")
            return
        if quota.low(usage) and not shares.quota_info(usage)["reset_elapsed"]:
            wake = (usage.get("resets_at") or time.time() + 3600) + 120
            update_relay(thread, status="waiting", waiting_until=wake)
            log(f"{NAMES[worker]} 額度不足，等到 {quota.fmt_time(wake)}")
            add_system_note(thread, f"⏸ {NAMES[worker]} 額度不足，等到 {quota.fmt_time(wake)} 重置後繼續。")
            if not sleep_until(thread, wake):
                continue
            quota.refresh(force=True)
            continue

        if test_warning and not test_warning_recorded:
            append_progress(thread, "Antigravity 局部測試權限提醒", test_warning)
            test_warning_recorded = True
        if task:
            task_env = worktree.environment(task)
            unavailable_reason = None
            if not test_warning:
                try:
                    targeted.resolve_runner(
                        work_root, worktree.rebase_command(
                            None if cfg.get("_auto_check") is True else cfg.get("check"), task,
                        ),
                        env=task_env, check_framework=cfg.get("check_framework"),
                    )
                except targeted.TargetedError as exc:
                    unavailable_reason = str(exc)
            offered_targeted_test = not test_warning and unavailable_reason is None
            record_unavailable = unavailable_reason is not None and not task.get("targeted_test_unavailable_recorded")
            if record_unavailable:
                append_progress(thread, f"局部測試不可用：{unavailable_reason}",
                                "建議在 .agora/config.json 宣告 check_framework（含 target_format）。")
                task["targeted_test_unavailable_recorded"] = True
            if record_unavailable or task.get("targeted_test_offered") != offered_targeted_test:
                task["targeted_test_offered"] = offered_targeted_test
                worktree.save(task)
            relay = update_relay(thread, status="running", waiting_until=None, round_started=time.time(),
                                 targeted_test_offered=offered_targeted_test)
        else:
            offered_targeted_test = False
            relay = update_relay(thread, status="running", waiting_until=None, round_started=time.time())
        fmt = dict(me=NAMES[worker], owner=NAMES[owner], human=NAMES[HUMAN], workspace=work_root, file_rule=FILE_RULES.get(worker, FILE_RULE),
                   tier_line=(f"{config.TIER_LABELS.get(relay.get('tier'), '未指定')}（{relay.get('model') or 'CLI 預設模型'}）"
                              if relay.get("frozen") else "未指定"),
                   progress=paths["progress"], control=paths["control"], threshold=quota.THRESHOLD_PCT,
                   agora=agora)
        fmt["build_cmd"] = f"`{agora} build`（建置專案）、" if has_build else ""
        if task:
            fmt.update(
                test_cmd="",
                checkpoint_note=f"成果可交付時就先用檔案工具把提交說明寫到 {task['commit_message']}。",
                finish_instruction=("先寫好 `commit-message.md` 的「為什麼／證據／邊界」三段與 Agora-Doc trailer。"
                                    "行為變更須有可查核證據，純文件可每段簡寫一句且不適用須附理由"),
                check_note=f"Agora 收尾時會執行完整的 `{agora} check`，非必要不手動跑。\n",
            )
            if offered_targeted_test:
                targets_file = targeted.targets_file_path(task)
                fmt["test_cmd"] = f"`{agora} test`（跑相關測試）、"
                fmt["check_note"] = (
                    f"開發中用 `{agora} test` 跑相關測試。先執行 {targets_file} 列出的目標，再補上依變更推導的有效候選；完整驗證交給 Agora 收尾。\n"
                    + fmt["check_note"]
                )
            elif test_warning:
                fmt["check_note"] += "本輪缺少局部測試指令的權限，請略過該指令。\n"
            else:
                fmt["check_note"] += (
                    f"這個專案目前沒有局部測試方式。原因：{unavailable_reason}\n"
                    f"{targeted.UNAVAILABLE_GUIDANCE}\n"
                )
        else:
            finish_cmds = f"`{agora} build` 與 `{agora} check`" if has_build else f"`{agora} check`"
            fmt.update(test_cmd="", checkpoint_note="", finish_instruction=f"執行 {finish_cmds}", check_note="")
        if relay.get("session_id"):
            prompt = CONTINUE_PROMPT.format(**fmt) + denial_note
            if relay["rounds"] == 0:
                prompt += f"\n\n{NAMES[owner]} 的工作單：\n{relay.get('handoff') or ''}"
        else:
            prompt = WORK_PREAMBLE.format(**fmt) + (relay.get("handoff") or "")
        if run_rounds == 0 and relay.get("resume_count"):
            if not relay.get("session_id"):
                if relay.get("resume_switched_from"):
                    prompt += (f"\n\n【續跑改派說明】此分派原本由 {NAMES[relay['resume_switched_from']]} 執行，"
                               f"現改派由你接手同一 worktree 內的保留成果。請先讀取進度檔 {paths['progress']} 並確認既有變更，再接續完成上方工作單。")
                else:
                    prompt += (f"\n\n【續跑說明】這是延續既有分派的續跑（保留 worktree 內的既有變更）。"
                               f"請先讀取進度檔 {paths['progress']} 了解已完成進度，再接續完成上方工作單。")
            if relay.get("resume_added_paths"):
                prompt += (f"\n\n【本次續跑已擴大允許修改範圍】新增：{', '.join(relay['resume_added_paths'])}"
                           + (f"（理由：{relay['resume_reason']}）" if relay.get("resume_reason") else "") + "。")
                if offered_targeted_test:
                    prompt += f"請依擴大的範圍更新 `test-targets.txt`（{targets_file}）。"
            if relay.get("resume_note"):
                prompt += f"\n\n【續跑補充說明（來自 {NAMES[owner]}）】\n{relay['resume_note']}"
        prompt += "\n\n" + routing.DISPATCH_GUIDE
        if task:
            completion_note = ("驗證成功後等待使用者核准，失敗則保留成果。"
                               if task.get("commit_policy") == "user_approved"
                               else "驗證成功後 Agora 代為 commit，失敗則保留成果。")
            prompt += (f"\n\n分派 ID：{task['dispatch_id']}；branch：{task['branch']}；base SHA：{task['base_sha']}。"
                       f"\n只可修改：{', '.join(task['allowed_paths'])}。控制設定維持在 {task['control_root']}/.agora。"
                       f"\n請停止所有子工作後再宣告完成。{completion_note}")
            context_map = task.get("context_files") or {}
            if any(p == "TODO.md" or p.endswith("/TODO.md") for p in context_map):
                prompt += (
                    f"\n【TODO.md 唯讀規則】context_files 包含 TODO.md 唯讀快照，接手方不可直接修改 TODO.md；"
                    f"請將建議的 TODO 變更寫在 {paths['progress']}，由使用者或主持方回寫主工作區。"
                )
        if relay.get("subagents") is True:
            prompt += ("\n能獨立進行的子工作（大量搜尋、讀檔、互不重疊的修改）用子代理並行，小工作自己做。"
                       "寫入子工作須分配互不重疊的檔案，由父代理整合驗證；子代理共用此 worktree，這不是強制隔離。")
        if config.shares(ws.control_root)[worker] == 0:
            prompt += "\n" + routing.ZERO_SHARE_ROLE
            if relay.get("user_override"):
                prompt += "\n本工作已記錄使用者明確指定你實作：" + relay.get("reason", "")
            else:
                update_relay(thread, status="stopped", error="零權重實作未取得使用者明確覆寫。")
                return
        denial_note = ""
        doc_confirm_mode = bool(
            task and task.get("commit_status") == "needs_doc_confirmation"
            and isinstance(task.get("doc_edit"), dict)
            and not relay.get("resume_added_paths")
        )
        if doc_confirm_mode:
            doc_editor = (task.get("doc_edit") or {}).get("by") or "主持方"
            prompt += (
                f"\n\n【提交說明確認】主持方（{doc_editor}）已補寫控制目錄的提交說明（{task['commit_message']}）。\n"
                "請讀取該提交說明與你的程式碼變更（`git diff`），確認其中的技術主張、測試證據與影響範圍是否符合實際實作。\n"
                "不要修改程式碼或 `commit-message.md`。\n"
                "請在回覆的最後一行寫：\n"
                "- 同意時：`【確認提交說明】`\n"
                "- 有異議時：`【異議】<具體理由>`"
            )
        elif doc_repair:
            prompt += ("\n\n【提交說明補寫】只修改控制目錄的 commit-message.md，"
                       "逐項補齊以下缺項，再回覆【工作完成】。\n" + doc_repair)
        state = load_state(thread)
        before = git_status(work_root)
        log(f"第 {relay['rounds'] + 1} 輪：呼叫 {NAMES[worker]}")
        config_before = read_config_text(ws.control_root)
        files_before, round_ts = protected_files(work_root), time.time()
        opts = call_opts(ws, state, worker)
        if relay.get("frozen"):   # 分派時凍結的模型與子代理設定（cmd_assign）；舊版的分派沒有，沿用每輪讀設定
            opts.update(model=relay.get("model"), effort=relay.get("effort"))
            if relay.get("subagents") is not None:
                opts["subagents"] = relay["subagents"]
        opts["_stats"] = {}
        # 接手方執行的 agora build / check 用這輪開始時的指令，這輪中途改設定檔也不會被執行
        locked = {k: cfg[k] for k in LOCKED_KEYS if k in cfg}
        if task and cfg.get("_auto_check") is True:
            locked["_auto_check"] = True
        opts["env"] = {LOCKED_ENV: json.dumps(locked, ensure_ascii=False)}
        opts["subagents"] = relay.get("subagents") is True
        if task:
            opts["env"].update(task_env)
            slots = checkqueue.slots_dir(task["control_root"])
            slots.mkdir(parents=True, exist_ok=True)
            test_slots = checkqueue.slots_dir(task["control_root"], dirname=checkqueue.TEST_SLOTS_DIRNAME)
            test_slots.mkdir(parents=True, exist_ok=True)
            opts["add_dirs"] = [str(thread), str(slots), str(test_slots)]
            opts["control_dir"] = str(thread)
        # 呼叫前固定本輪請求；結束時與回報一起保存，執行中仍顯示上一輪完整的請求／回報。
        requested = {"model": opts.get("model") or None, "effort": opts.get("effort") or None}
        last_requested = {"last_model_requested": requested["model"], "last_effort_requested": requested["effort"]}
        try:
            trust.ensure_trusted(
                ws.control_root, frozen_commands=cfg, expected_fingerprint=round_approval["fingerprint"],
            )
        except trust.TrustError as exc:
            update_relay(thread, status="stopped", waiting_until=None, error=str(exc))
            add_system_note(thread, f"⛔ {exc}")
            append_progress(thread, "工作區信任已變更或撤銷", str(exc))
            return
        live = Live(live_path(thread, "work"), f"{NAMES[worker]}（接手）", work_root)
        try:
            reply, session_id, meta = call_party(worker, prompt, relay.get("session_id"), opts,
                                                 True, work_root, WORK_TIMEOUT, thread, live=live)
        except (CallError, subprocess.TimeoutExpired, FileNotFoundError) as e:
            live.close()
            remember_failed_call(thread, shares.record_call(ws.root, worker, thread.name, "work", opts["_stats"], False))
            update_relay(thread, **last_requested, last_model_reported=opts["_stats"].get("model") or None)
            guard_config(ws.control_root, config_before, thread, worker)
            guard_files(work_root, files_before, thread, worker, round_ts)
            exhausted = isinstance(e, CallError) and e.quota_exhausted
            log(f"呼叫失敗（額度={exhausted}）：{e}")
            add_system_note(thread, f"⚠️ {NAMES[worker]} 接手時呼叫失敗：{str(e)[:500]}")
            if getattr(e, "session_id", None):
                with thread_lock(thread, wait=WORKER_LOCK_WAIT):
                    state = load_state(thread)
                    remember_session(state, worker, e.session_id, e.session_id == relay.get("external_session"), opts=opts)
                    save_state(thread, state)
            if doc_repair:
                status = "stopped" if stop_requested(thread) else "needs_doc"
                update_relay(thread, status=status, waiting_until=None, error=str(e)[:500])
                append_progress(thread, "補寫提交說明未完成", str(e)[:500])
                return
            if isinstance(e, CallError) and e.blocked:
                # 帳務或權限問題（例如 workspace 沒有 credits）：等待也不會恢復，直接停下讓人處理
                reason = quota.billing_reason(str(e))
                msg = f"需要人工處理：{NAMES[worker]} {reason}"
                update_relay(thread, status="blocked", waiting_until=None, error=str(e)[:500], blocked_reason=reason)
                add_system_note(thread, f"⛔ {msg}。接手已停止；處理後請重新分派，或改派給其他 AI。")
                append_progress(thread, msg, str(e)[:500])
                log(msg)
                return
            if isinstance(e, CallError) and e.kind == "context_limit":
                append_progress(thread, "輸入超過模型 context 上限，停止重試", _transcript_failure_summary(e))
            else:
                if exhausted or quota.low(party_usage(worker, relay.get("model"))):
                    if relay.get("dispatch_id"):
                        update_relay(thread, status="stopped", waiting_until=None, error="接手方額度不足，已退出，不等待重置。")
                        append_progress(thread, "接手方額度不足", "已退出，不等待重置；呼叫重試不計為新派工。")
                        return
                    quota.refresh(force=True)
                    if not quota.low(party_usage(worker, relay.get("model"))):
                        # 判定額度用盡，但查到的額度看不出不足（快取過舊或查不到）：先等一段時間，不要立刻重試；有次數上限
                        quota_retries += 1
                        if quota_retries > QUOTA_RETRIES:
                            msg = f"{NAMES[worker]} 回報額度用盡 {quota_retries} 次，仍查不到重置時間，停止重試"
                            update_relay(thread, status="failed", waiting_until=None, error=f"{msg}：{str(e)[:400]}")
                            add_system_note(thread, f"⚠️ {msg}。請確認它的帳號狀態後重新分派，或改派給其他 AI。")
                            append_progress(thread, msg, str(e)[:500])
                            log(msg)
                            return
                        wake = time.time() + QUOTA_BACKOFF
                        update_relay(thread, status="waiting", waiting_until=wake)
                        add_system_note(thread, f"⏸ {NAMES[worker]} 回報額度用盡，但查不到確切的重置時間，"
                                                f"等到 {quota.fmt_time(wake)} 再試（第 {quota_retries}/{QUOTA_RETRIES} 次）。")
                        sleep_until(thread, wake)
                    continue
                if isinstance(e, CallError) and e.denied:
                    n = relay["rounds"] + 1
                    entries = [{"round": n, "time": now_str(), **d} for d in e.denials]
                    relay = update_relay(thread, denied=(load_state(thread).get("relay") or {}).get("denied", []) + entries,
                                         **({"session_id": e.session_id} if e.session_id else {}))
                    lines = "\n".join(f"- {d['action']}" + (f"：{d['target']}" if d.get("target") else "") for d in e.denials)
                    append_progress(thread, f"第 {n} 輪工具被拒，整輪中斷（{denial_summary(relay)}）", lines)
                    add_system_note(thread, f"⚠️ {NAMES[worker]} 接手第 {n} 輪有工具被拒：\n{lines}\n（{denial_summary(relay)}）")
                    if denial_retries < 3:
                        denial_retries += 1
                        denial_note = denial_note_for(e.denials)
                        continue
            draft_info = record_report_event(ws.control_root, _call_error_event(ws, worker, "work", e, work=True), thread=thread)
            extra_fields = {}
            if draft_info:
                extra_fields["report_draft"] = draft_info
                if isinstance(task, dict) and task.get("manifest"):
                    try:
                        task["report_draft"] = draft_info
                        worktree.save(task)
                    except Exception:
                        pass
            update_relay(thread, status="failed", error=str(e)[:500], **extra_fields)
            return
        live.close()
        guard_config(ws.control_root, config_before, thread, worker)
        guard_files(work_root, files_before, thread, worker, round_ts)
        changed = git_status(work_root)
        usage_entry = shares.record_call(ws.root, worker, thread.name, "work", opts["_stats"], True)

        with thread_lock(thread, wait=WORKER_LOCK_WAIT):
            state = load_state(thread)
            add_message(thread, state, worker, reply, via_cli=True,
                        meta=f"接手第 {relay['rounds'] + 1} 輪, {call_meta(requested, usage_entry, meta)}",
                        stats=usage_entry, requested=requested)
            # 最近一輪 CLI 回報的模型：每輪都更新，沒回報就是 None（不沿用上一輪，也不退回第一次的 model_reported）
            state["relay"].update(session_id=session_id, rounds=relay["rounds"] + 1, updated=now_str(),
                                  **last_requested, last_model_reported=usage_entry.get("model") or None)
            if usage_entry.get("model") and not state["relay"].get("model_reported"):
                state["relay"]["model_reported"] = usage_entry["model"]   # CLI 回報的實際模型
                if state["relay"].get("frozen") and not state["relay"].get("model"):
                    # 分派時查不到 CLI 預設模型：用第一輪回報的實際模型凍結，之後各輪明確指定，不受 CLI 預設變動影響
                    state["relay"].update(model=usage_entry["model"], model_known=True)
            if STREAM_INTERRUPTED in meta:
                state["relay"]["interrupted_rounds"] = (state["relay"].get("interrupted_rounds") or 0) + 1
            remember_session(state, worker, session_id, session_id == relay.get("external_session"), opts=opts)
            save_state(thread, state)
        run_rounds += 1
        quota_retries = 0
        shares.record(ws.root, worker, thread.name)
        if before != changed:
            add_system_note(thread, f"📝 本輪檔案變動：\n{changed or '(工作區已乾淨)'}")

        if has_marker(reply, UPGRADE):
            # 接手方判斷這次的等級（模型）不足：停下，由分派方以較高等級重新分派（新的對話，不在原對話中途換模型）
            relay = update_relay(thread, status="needs_upgrade")
            level = config.TIER_LABELS.get(relay.get("tier")) or "未指定"
            msg = (f"{NAMES[worker]} 判斷這次的等級（{level}，{relay.get('model') or 'CLI 預設模型'}）不足，需要升級；"
                   f"請 {NAMES[owner]} 以較高等級重新分派（assign --tier heavy，會開新的對話）。")
            add_system_note(thread, f"⬆️ {msg}")
            append_progress(thread, "需要升級", msg)
            return
        if doc_confirm_mode:
            if has_marker(reply, "【異議】"):
                dispute_lines = []
                capturing = False
                for line in reply.splitlines():
                    if "【異議】" in line:
                        capturing = True
                        after = line.split("【異議】", 1)[1].strip(" ：:")
                        if after:
                            dispute_lines.append(after)
                    elif capturing:
                        dispute_lines.append(line)
                dispute_reason = "\n".join(dispute_lines).strip() or "接手方未提供具體理由"
                doc_edit = task.get("doc_edit") or {}
                task["doc_confirmation"] = {
                    "method": "worker_disputed",
                    "status": "disputed",
                    "by": worker,
                    "reason": dispute_reason,
                    "time": now_str(),
                    "original_sha": doc_edit.get("original_sha"),
                    "edited_sha": doc_edit.get("edited_sha"),
                }
                task["commit_status"] = "doc_disputed"
                task["error"] = f"{NAMES[worker]} 對補寫的提交說明提出異議：{dispute_reason}"
                worktree.save(task)
                update_relay(thread, status="doc_disputed", error=task["error"],
                             **{k: task.get(k) for k in worktree.FIELDS})
                append_progress(thread, "提交說明確認：接手方異議", dispute_reason)
                add_system_note(thread, f"⚠️ {NAMES[worker]} 對補寫的提交說明提出異議：{dispute_reason}")
                return
            if has_marker(reply, "【確認提交說明】"):
                doc_edit = task.get("doc_edit") or {}
                if worktree.commit_message_sha(task) != doc_edit.get("edited_sha"):
                    msg = "確認期間 commit-message.md 內容已變動，舊確認無效，請重新執行 finalize。"
                    task["commit_status"] = "needs_doc_confirmation"
                    task.pop("doc_confirmation", None)
                    task["error"] = msg
                    worktree.save(task)
                    update_relay(thread, status="needs_doc_confirmation", error=msg,
                                 **{k: task.get(k) for k in worktree.FIELDS})
                    append_progress(thread, "提交說明確認失效", msg)
                    return
                task["doc_confirmation"] = {
                    "method": "worker_confirmed",
                    "status": "confirmed",
                    "by": worker,
                    "reason": "",
                    "time": now_str(),
                    "original_sha": doc_edit.get("original_sha"),
                    "edited_sha": doc_edit.get("edited_sha"),
                }
                task["commit_status"] = "pending"
                task.pop("error", None)
                worktree.save(task)
                append_progress(thread, "提交說明確認：接手方已確認", f"{NAMES[worker]} 已確認補寫的提交說明。")
                add_system_note(thread, f"✅ {NAMES[worker]} 已確認補寫的提交說明，繼續執行驗證與提交。")
            elif has_marker(reply, "【已暫停】"):
                update_relay(thread, status="stopped")
                return
            else:
                msg = f"{NAMES[worker]} 未回覆【確認提交說明】或【異議】，停在 needs_doc_confirmation。"
                task["error"] = msg
                worktree.save(task)
                update_relay(thread, status="needs_doc_confirmation", error=msg,
                             **{k: task.get(k) for k in worktree.FIELDS})
                append_progress(thread, "提交說明確認未完成", msg)
                return
        if (doc_confirm_mode and has_marker(reply, "【確認提交說明】")) or has_marker(reply, "【工作完成】") or (doc_repair and not has_marker(reply, "【已暫停】")):
            tt = targeted.dispatch_test_summary(relay) if task else None
            if task:
                if stop_requested(thread):
                    update_relay(thread, status="stopped")
                    return
                if not doc_confirm_mode:
                    worktree.record_doc_submission(task)
                update_relay(thread, status="checking")
                try:
                    trust.ensure_trusted(ws.control_root, interactive=False, frozen_commands=task.get("commands"))
                    # A successful CLI return must include confirmed process exit.
                    if "終止失敗" in meta:
                        raise worktree.WorktreeError("程序退出未確認，不能提交")
                    task = worktree.finalize(task, run_task_check, lambda: not stop_requested(thread))
                    if task.get("commit_status") == "committed" and task.get("commit_sha"):
                        _auto_push_handoff(thread, task)
                    update_relay(thread, **{k: task.get(k) for k in worktree.FIELDS})
                    append_progress(thread, "Agora 驗證與提交", json.dumps(
                        {k: task.get(k) for k in worktree.FIELDS}, ensure_ascii=False))
                except trust.TrustError as exc:
                    task.update(error=str(exc), commit_status="failed")
                    worktree.save(task)
                    update_relay(thread, status="stopped", error=str(exc), **{k: task.get(k) for k in worktree.FIELDS})
                    append_progress(thread, "工作區信任已變更或撤銷", str(exc))
                    return
                except (worktree.WorktreeError, snapshot.SnapshotError, OSError, subprocess.SubprocessError) as exc:
                    if isinstance(exc, worktree.CommitDocError):
                        if stop_requested(thread):
                            update_relay(thread, status="stopped")
                            return
                        if not doc_repair_used and run_rounds < MAX_WORK_ROUNDS:
                            doc_repair = str(exc)
                            doc_repair_used = True
                            task["doc_repair_used"] = True
                            worktree.save(task)
                            update_relay(thread, status="running", doc_defects=task["doc_defects"])
                            append_progress(thread, "補寫提交說明", doc_repair)
                            continue
                    if isinstance(task, dict) and task.get("manifest"):
                        try:
                            latest_meta = completions.read_object(Path(task["manifest"]))
                            if latest_meta.get("check_priority"):
                                task["check_priority"] = latest_meta["check_priority"]
                        except (OSError, ValueError):
                            pass
                    task.update(error=str(exc))
                    if task.get("commit_status") not in ("check_failed", "check_failed_preexisting", "needs_doc",
                                                         *checkqueue.RELAY_INTERRUPTED_STATUSES):
                        task["commit_status"] = "failed"
                    if (not isinstance(exc, worktree.AppIdentityError)
                            and task.get("commit_status") not in ("needs_doc", "needs_doc_confirmation", "doc_disputed")
                            and not task.get("report_draft")
                            and not _is_check_interrupted(task)):
                        draft_info = record_report_event(ws.control_root, _finalize_failure_event(thread, task, exc), thread=thread)
                        if draft_info:
                            task["report_draft"] = draft_info
                    relay_status = _finalize_relay_status(thread, task, exc)
                    if relay_status in checkqueue.RELAY_INTERRUPTED_STATUSES and not task.get("recovery_command"):
                        task["recovery_command"] = _default_recovery_command(thread, task)
                    worktree.save(task)
                    relay = update_relay(thread, status=relay_status, error=str(exc),
                                         **{k: task.get(k) for k in worktree.FIELDS})
                    append_progress(thread, "驗證或提交未完成，成果保留", str(exc))
                    interrupted_label = checkqueue.relay_interruption_label(relay)
                    if interrupted_label:
                        rec_cmd = relay.get("recovery_command") or _default_recovery_command(thread, relay)
                        add_system_note(thread, f"⏸ {interrupted_label}" + (f"｜恢復：{rec_cmd}" if rec_cmd else ""))
                    elif checksummary.is_check_failure(relay):
                        msg = f"⚠️ {checksummary.format_check_failure_message(relay)}"
                        if failure_baseline.all_flaky(relay):
                            msg += "\n" + failure_baseline.flaky_hint({**relay, "thread": str(thread)})
                        add_system_note(thread, msg)
                    elif isinstance(relay.get("check_failure_summary"), dict):
                        s = relay["check_failure_summary"]
                        log_part = f"（紀錄：{s['log']}）" if s.get("log") else ""
                        msg = f"⚠️ {s.get('text') or '完整驗證失敗'}{log_part}"
                        if failure_baseline.all_flaky(relay):
                            msg += "\n" + failure_baseline.flaky_hint({**relay, "thread": str(thread)})
                        add_system_note(thread, msg)
                    if tt and tt.get("summary"):
                        add_system_note(thread, tt["summary"])
                    return
            relay = update_relay(thread, status=_finalize_relay_status(thread, task, None))
            if tt and tt.get("summary"):
                add_system_note(thread, tt["summary"])
            warning = unverified_warning(relay)
            if warning:
                detail = "。".join(x for x in (denial_summary(relay), warning) if x)
                add_system_note(thread, f"⚠️ {detail}")
                append_progress(thread, "工作完成，但結果需要查證", detail)
            return
        if has_marker(reply, "【已暫停】"):
            update_relay(thread, status="stopped")
            return
    update_relay(thread, status="max_rounds")
    add_system_note(thread, f"⚠️ {NAMES[worker]} 已達最大輪數 {MAX_WORK_ROUNDS}，接手程序結束。")


def wait_relay(thread: Path, seconds: Optional[int]):
    """等到接手結束或超過 seconds 秒，回傳 (relay, 是否仍在進行, 是否等待逾時)；starting 緩衝期間視為進行中"""
    deadline = time.time() + (seconds or 0)
    watched = current_relay(thread) or {}
    while True:
        relay = current_relay(thread)
        if watched.get("finalize_id") and (relay or {}).get("dispatch_id") != watched.get("dispatch_id"):
            relay = completions.read_object(thread / "dispatches" / watched["dispatch_id"] / "relay.json") or relay
        alive = bool(relay) and relay_alive(relay)
        if not alive or time.time() >= deadline:
            return relay, alive, bool(seconds) and alive
        time.sleep(max(1, min(15, deadline - time.time())))


def relay_model_fields(relay: dict) -> dict:
    """目前設定與最近結束一輪的請求／回報；舊資料缺欄位時為 None，不重建歷史。"""
    return {k: relay.get(k) for k in ("tier", "tier_requested", "model", "effort", "model_source",
                                    "last_model_requested", "last_effort_requested", "last_model_reported", *worktree.FIELDS)}


def relay_model_line(relay: dict) -> str:
    level = config.TIER_LABELS.get(relay.get("tier")) or "未指定"
    if relay.get("tier_requested") and relay.get("tier") != relay.get("tier_requested"):
        level += f"（指定 {config.TIER_LABELS.get(relay['tier_requested'], relay['tier_requested'])}，沒有設定）"
    current = relay.get("model") or "CLI 預設模型"
    if relay.get("effort"):
        current += f"（推理強度 {relay['effort']}）"
    recent = model_label(relay.get("last_model_requested"), relay.get("last_model_reported"))
    if relay.get("last_effort_requested"):
        recent += f"（推理強度 {relay['last_effort_requested']}）"
    if not relay.get("rounds") and not any(relay.get(k) for k in
            ("last_model_requested", "last_effort_requested", "last_model_reported")):
        recent = "尚無完成的輪次"
    return "｜".join((f"等級：{level}", f"目前請求：{current}", f"最近完成一輪：{recent}"))


def relay_exit_code(relay: Optional[dict], alive: bool) -> int:
    """0＝已結束且完成（done）；1＝已結束但失敗、中斷、停止等；2＝仍在進行（等待逾時）"""
    if alive:
        return 2
    return 0 if relay and relay.get("status") == "done" else 1


def progress_blocks(thread: Path) -> List[str]:
    progress = relay_paths(thread)["progress"]
    if not progress.exists():
        return []
    return re.split(r"\n(?=## )", progress.read_text(encoding="utf-8"))[1:]   # 第一段是標題


def cmd_status(ws: Workspace, args):
    thread = ws.resolve_thread(args.thread)
    relay, alive, timed_out = wait_relay(thread, args.wait)
    try:
        verifications = checkqueue.matching_verifications(ws.control_root, thread)
    except (OSError, TimeoutError):
        verifications = []
    if not relay:
        if args.json:
            data = {"status": None}
            if verifications:
                data["active_verifications"] = verifications
            print(json.dumps(data, ensure_ascii=False))
        else:
            print("此討論串沒有分派紀錄。")
            for verification in verifications:
                print(checkqueue.activity_summary(verification))
        if args.wait:
            sys.exit(1)
        return
    blocks = progress_blocks(thread)
    code = relay_exit_code(relay, alive)
    timeout_message = f"等待逾時（{args.wait} 秒），任務仍在 {relay['status']}" if timed_out else None
    req_scope = (requested_scope(thread, relay.get("allowed_paths"))
                 if not alive and relay.get("dispatch_id") and relay.get("status") != "done"
                 and relay.get("commit_status") != "committed" and not relay.get("commit_sha") else [])
    scope_hint = resume_scope_hint(thread, relay, req_scope) if req_scope else None
    environment_hint = None
    if not alive and relay.get("worktree") and not relay.get("commit_sha"):
        environment_status = relay.get("environment_status")
        try:
            environment_status = worktree.load(relay).get("environment_status", environment_status)
        except worktree.WorktreeError:
            pass
        if environment_status == "failed":
            sender = relay.get("from") or HUMAN
            environment_hint = f"{agora_cmd()} assign {thread.name} --resume {relay['dispatch_id']} --from {sender}"
    integration_checks = merge.integration_checks_in_progress(thread, relay)
    merge_jobs = merge.merge_jobs_in_thread(thread, relay)
    merge_in_progress = integration_checks.get(relay.get("dispatch_id"))
    queue_by_batch = {entry["batch_id"]: entry for entry in verifications if entry.get("kind") == "merge"}
    merge_jobs_payload = {}
    for did, mjob in merge_jobs.items():
        mstatus = mjob.get("status")
        alive_m, reason_code = (
            merge.merge_job_liveness_status(mjob)
            if mstatus in merge.MERGE_ACTIVE
            else (False, "terminal")
        )
        batch_id = mjob.get("batch_id") or (integration_checks.get(did) or {}).get("batch_id")
        verif = queue_by_batch.get(batch_id) if batch_id else None
        needs_recovery = (
            (mstatus in merge.MERGE_ACTIVE and alive_m is False)
            or mstatus in ("interrupted", "check_aborted", "check_timeout", "failed")
        )
        merge_jobs_payload[did] = {
            "job_id": mjob.get("job_id"),
            "dispatch_id": did,
            "status": "interrupted" if (mstatus in merge.MERGE_ACTIVE and alive_m is False) else mstatus,
            "alive": alive_m is True,
            "liveness": alive_m,
            "liveness_reason": reason_code,
            "pid": mjob.get("pid"),
            "pid_started": mjob.get("pid_started"),
            "detach_method": mjob.get("detach_method"),
            "host": mjob.get("host"),
            "batch_id": batch_id,
            "priority": (verif or {}).get("priority") or mjob.get("priority") or "normal",
            "queue_position": (verif or {}).get("queue_position"),
            "requested_at": mjob.get("requested_at"),
            "accepted_at": mjob.get("accepted_at"),
            "finished_at": mjob.get("finished_at"),
            "error": mjob.get("error"),
            "recovery_command": mjob.get("recovery_command") or (
                merge._default_merge_recovery_command(thread, did, mjob) if needs_recovery else None
            ),
            **({"verification": verif} if verif is not None else {}),
        }
    live_baseline_classification = relay.get("baseline_classification")
    if live_baseline_classification is None and relay.get("baseline_comparison"):
        live_baseline_classification = failure_baseline.classification_summary(relay["baseline_comparison"])
    if relay.get("status") == "checking" and relay.get("manifest"):
        try:
            manifest_bc = completions.read_object(Path(relay["manifest"])).get("baseline_classification")
            if isinstance(manifest_bc, dict):
                live_baseline_classification = manifest_bc
        except (OSError, ValueError):
            pass
    relay_view = {**relay, "thread": str(thread)}
    if live_baseline_classification is not None:
        relay_view["baseline_classification"] = live_baseline_classification
    check_results = {
        "check": relay.get("check_result"),
        "merge": None if merge_in_progress else (relay.get("merge_record") or {}).get("check_result"),
        "baseline": (relay.get("baseline_comparison") or {}).get("verification"),
    }
    if relay.get("manifest"):
        directory = Path(relay["manifest"]).parent
        try:
            records = directory.glob("manual-check-*.json")
            latest = max(records, key=lambda path: path.stat().st_mtime_ns, default=None)
            if latest:
                evidence = completions.read_object(latest)
                check_results["manual"] = {
                    key: evidence.get(key) for key in ("status", "batch_id", "timeout_seconds", "timing")
                }
        except (OSError, ValueError):
            pass
    targeted_dir = (
        Path(relay["manifest"]).parent if relay.get("manifest")
        else (thread / "dispatches" / relay["dispatch_id"] if relay.get("dispatch_id") else None)
    )
    targeted_test = targeted.dispatch_test_summary(relay, dispatch_dir=targeted_dir)
    if args.json:
        status_payload = {"status": relay.get("status"), "worker": relay.get("worker"), "alive": alive,
                          "rounds": relay.get("rounds", 0), "timed_out": timed_out, "timeout_message": timeout_message,
                          "waiting_until": relay.get("waiting_until"), "updated": relay.get("updated"),
                          "started": relay.get("started"), "error": relay.get("error"),
                          "blocked_reason": relay.get("blocked_reason"),
                          "denied": relay.get("denied") or [], "denied_summary": denial_summary(relay),
                          "warning": unverified_warning(relay), "last_progress": blocks[-1].strip() if blocks else None,
                          "resume_count": relay.get("resume_count") or 0, "resumes": relay.get("resumes") or [],
                          "requested_scope": req_scope, "resume_hint": environment_hint or scope_hint,
                          "baseline_comparison": relay.get("baseline_comparison"),
                          "active_verifications": verifications, "verification_results": check_results,
                          "integration_checks_in_progress": integration_checks,
                          "merge_jobs": merge_jobs_payload,
                          "targeted_test": targeted_test,
                          "failure_summary": failure_baseline.describe(relay_view),
                          **relay_model_fields(relay), "exit_code": code}
        if (relay.get("status") in checkqueue.RELAY_INTERRUPTED_STATUSES
                and not status_payload.get("recovery_command")):
            status_payload["recovery_command"] = _default_recovery_command(thread, relay)
        if live_baseline_classification is not None:
            status_payload["baseline_classification"] = live_baseline_classification
        if relay.get("finalize_job"):
            status_payload["finalize_job"] = {
                k: relay.get(k) for k in ("job_id", "dispatch_id", "status", "host", "pid", "log", "recovery_command")
            }
        print(json.dumps(status_payload, ensure_ascii=False, indent=2))
    else:
        if timeout_message:
            print(timeout_message)
        waiting = f"，等到 {quota.fmt_time(relay['waiting_until'])}" if relay.get("waiting_until") else ""
        resumed = f"｜續跑第 {relay['resume_count']} 次" if relay.get("resume_count") else ""
        print(f"接手方：{NAMES.get(relay.get('worker'), '未記錄')}｜狀態：{relay['status']}{waiting}｜已跑 {relay.get('rounds', 0)} 輪{resumed}｜"
              f"背景程序：{'執行中' if alive else '已結束'}｜更新：{relay.get('updated')}")
        if relay.get("finalize_job"):
            print(f"finalize 作業：{relay['job_id']}｜分派：{relay['dispatch_id']}")
            if relay.get("status") == "interrupted" and relay.get("recovery_command"):
                print(f"恢復：{relay['recovery_command']}")
        print(relay_model_line(relay))
        cp = relay.get("check_priority")
        if isinstance(cp, dict) and cp.get("level") == "urgent":
            reason_part = f"（理由：{cp['reason']}）" if cp.get("reason") else ""
            print(f"驗證優先序：急件{reason_part}")
        interrupted_label = checkqueue.relay_interruption_label(relay)
        if interrupted_label:
            rec_cmd = relay.get("recovery_command") or _default_recovery_command(thread, relay)
            print(interrupted_label + (f"｜恢復：{rec_cmd}" if rec_cmd else ""))
        merge_batches = {progress["batch_id"] for progress in integration_checks.values()}
        for verification in verifications:
            if verification.get("batch_id") not in merge_batches:
                print(checkqueue.activity_summary(verification))
        active_job_dispatches = set()
        for dispatch_id, mjob in merge_jobs.items():
            raw_status = mjob.get("status")
            info = merge_jobs_payload[dispatch_id]
            if raw_status in merge.MERGE_ACTIVE:
                active_job_dispatches.add(dispatch_id)
                if info["liveness"] is False:
                    print(f"合併背景 worker 已中斷（分派 {dispatch_id}、PID {info.get('pid') or '未知'}），請重跑：{info['recovery_command']}")
                elif info["liveness"] is None:
                    print(f"合併背景 worker 身分未知（分派 {dispatch_id}、PID {info.get('pid') or '未知'}，不判定存活），"
                          f'可用 agora merge "{thread.name}" --dispatch-id {dispatch_id} --force-recheck')
                else:
                    phase_label = {
                        "starting": "合併 worker 啟動中",
                        "merging": "合併作業進行中",
                        "checking": "整合驗證進行中",
                        "cleaning": "合併後清理中",
                    }.get(raw_status, "合併作業進行中")
                    details = checkqueue.integration_progress_details(
                        {
                            "batch_id": info.get("batch_id") or info["job_id"],
                            "pid": info.get("pid"),
                            "started_at": info.get("accepted_at") or info.get("requested_at") or "",
                            "priority": info.get("priority") or "normal",
                        },
                        info.get("verification"),
                    )
                    print(f"{phase_label}（分派 {dispatch_id}、{details}）")
            elif raw_status in ("interrupted", "check_aborted", "check_timeout") or (
                raw_status == "failed" and mjob.get("target_moved")
            ):
                err = info.get("error") or raw_status
                rec_cmd = info.get("recovery_command")
                print(f"合併未完成（分派 {dispatch_id}｜{raw_status}）：{err}" + (f"｜恢復：{rec_cmd}" if rec_cmd else ""))
        for dispatch_id, progress in integration_checks.items():
            if dispatch_id in active_job_dispatches:
                continue
            if merge.integration_check_liveness(progress) is False:
                print(f"整合驗證程序已中斷（未完成），請重跑：agora merge {thread.name} --dispatch-id {dispatch_id}")
            else:
                details = checkqueue.integration_progress_details(progress, queue_by_batch.get(progress["batch_id"]))
                print(f"整合驗證進行中（分派 {dispatch_id}、{details}）")
        labels = {"check": "完整驗證", "merge": "整合驗證", "baseline": "基準重跑", "manual": "手動驗證"}
        for kind, result in check_results.items():
            summary = checkqueue.interruption_summary(result)
            if summary:
                print(f"{labels[kind]}｜{summary}")
        if relay.get("worktree"):
            wt_note = "（已清理）" if (relay.get("cleanup_record") or {}).get("status") == "cleaned" and not Path(relay["worktree"]).exists() else ""
            print(f"分派：{relay.get('dispatch_id')}｜branch：{relay.get('branch')}｜worktree：{relay['worktree']}{wt_note}")
            print(f"提交：{relay.get('commit_status')}｜{relay.get('commit_sha') or '尚無 commit'}")
            if relay.get("handoff_push"):
                from agoralib import handoff
                hp_line = handoff.format_push_status(
                    relay.get("handoff_push"),
                    thread=thread.name,
                    dispatch_id=relay.get("dispatch_id"),
                )
                if hp_line:
                    print(hp_line)
            merge_rec = relay.get("merge_record") or {}
            cleanup_rec = relay.get("cleanup_record") or {}
            if merge_rec or cleanup_rec:
                m_part = f"合併：{'已合併' if merge_rec.get('merged') else '未合併'}" + (f"（{merge_rec['merge_sha'][:12]}）" if merge_rec.get("merge_sha") else "")
                c_label = merge.describe_cleanup(cleanup_rec)
                c_part = f"｜清理：{c_label}" if c_label else ""
                print(f"{m_part}{c_part}")
            if checksummary.is_check_failure(relay):
                print(checksummary.format_check_failure_message(relay))
            summary = failure_baseline.describe(relay_view)
            if summary:
                print(summary)
        elif checksummary.is_check_failure(relay):
            print(checksummary.format_check_failure_message(relay))
        elif live_baseline_classification is not None:
            summary = failure_baseline.describe(relay_view)
            if summary:
                print(summary)
        rd = relay.get("report_draft")
        if isinstance(rd, dict) and rd.get("id"):
            print(f"已起草問題回報 {rd['id']}：agora report show {rd['id']}")
        if targeted_test and targeted_test.get("summary"):
            if targeted_test.get("executed") or not alive or relay.get("status") == "checking":
                print(targeted_test["summary"])
        if relay.get("status") == "blocked":
            print(f"⛔ 需要人工處理：{NAMES[relay['worker']]} {relay.get('blocked_reason') or ''}".rstrip())
        if relay.get("error") and not alive:
            print(f"原因：{relay['error']}")
        if environment_hint:
            print(f"💡 建議續跑以重建分派環境：{environment_hint}")
        if scope_hint:
            print(f"💡 進度檔請求擴大範圍：{', '.join(req_scope)}（不自動核准）")
            print(f"   建議指令：{scope_hint}")
        for line in (denial_summary(relay), unverified_warning(relay)):
            if line:
                print(f"⚠️ {line}")
        if blocks:
            print("\n最新進度：\n" + "\n".join(blocks[-2:]))
    if args.wait:
        sys.exit(code)


def recall_eta(relay: dict) -> str:
    """接手方大約何時會停下：等額度時每分鐘檢查一次；執行中要等這一輪結束"""
    if relay["status"] == "waiting":
        return "在等待額度，約 1 分鐘內停止"
    if relay["status"] == "checking":
        return "正在驗證，驗證結束後會確認停止要求，停止時保留成果且不提交"
    if relay["status"] == "running":
        minutes = int((time.time() - (relay.get("round_started") or relay_started_ts(relay))) / 60)
        return f"正在執行第 {relay.get('rounds', 0) + 1} 輪（已執行 {minutes} 分鐘），會在這一輪結束後停止"
    return "正在啟動，會在開始第一輪前停止"


def cmd_recall(ws: Workspace, args):
    guard_nested()
    abort_check = getattr(args, "abort_check", False)
    if abort_check and (os.getenv(worktree.MANIFEST_ENV) or os.getenv(worktree.DISPATCH_ENV)):
        sys.exit("只有主持方可用 recall --abort-check。")
    thread = ws.resolve_thread(args.thread)
    if abort_check:
        checks = checkqueue.matching_verifications(ws.control_root, thread, request_abort=True)
        if not checks:
            print("目前沒有進行中的驗證。")
            return
        print(f"已要求中止驗證（{len(checks)} 批），由驗證程序結束執行或退出排隊。")
        if args.wait is not None:
            batches = {entry["batch_id"] for entry in checks}
            deadline = time.monotonic() + args.wait
            while any(entry["batch_id"] in batches for entry in
                      checkqueue.matching_verifications(ws.control_root, thread)):
                if time.monotonic() >= deadline:
                    print(f"等待驗證結束逾時（{args.wait} 秒）。")
                    sys.exit(2)
                time.sleep(checkqueue.DEFAULT_POLL_INTERVAL)
            print("已中止的驗證批次已結束。")
        return
    relay = current_relay(thread)
    if not relay or relay.get("status") not in RELAY_ACTIVE or not relay_alive(relay):
        print("目前沒有進行中的接手" + (f"（狀態：{relay['status']}）" if relay else "") + "，不需要收回。")
        return
    with thread_lock(thread, wait=WORKER_LOCK_WAIT):
        completions.atomic_write(relay_paths(thread)["control"], {"stop_requested": True, "at": now_str()})
    eta = f"{NAMES[relay['worker']]} {recall_eta(relay)}"
    add_system_note(thread, f"🔁 已要求停止接手：{eta}。")
    print(f"已要求停止接手：{eta}。")
    if args.wait is None:
        print(f"用 {agora_cmd()} recall {thread.name} --wait 540 或 {agora_cmd()} status {thread.name} --wait 540 等它停下。")
        return
    relay, alive, timed_out = wait_relay(thread, args.wait)
    if timed_out:
        print(f"⏳ 等待 {args.wait} 秒逾時，接手方仍在進行（狀態：{relay['status']}）")
        sys.exit(2)
    print(f"接手方已停止（狀態：{relay['status']}）。")
    sys.exit(0 if relay["status"] in ("stopped", "done") else 1)


def cmd_check_priority(ws: Workspace, args):
    """主持方原地調整排隊中驗證項目與分派紀錄的優先序（normal / urgent）。"""
    guard_host_only("check-priority")
    try:
        level, reason = validate_priority_args(
            getattr(args, "priority", None),
            getattr(args, "priority_reason", None),
            require_level=True,
        )
    except ValueError as exc:
        sys.exit(str(exc))
    thread = ws.resolve_thread(args.thread)
    dispatch_id_arg = getattr(args, "dispatch_id", None)
    key = None
    cp = None
    with thread_lock(thread, wait=WORKER_LOCK_WAIT):
        state = load_state(thread)
        latest = state.get("relay") or {}
        target_key = dispatch_id_arg or latest.get("dispatch_id")
        meta = None
        relay = latest
        if target_key and (thread / "dispatches" / target_key / "manifest.json").is_file():
            try:
                key, meta, relay, latest = load_recovery_target(ws, thread, state, target_key)
            except worktree.WorktreeError as exc:
                sys.exit(str(exc))
        elif dispatch_id_arg:
            sys.exit(f"找不到分派紀錄：{dispatch_id_arg}")
        else:
            key = target_key
        by = (
            canonical(args.sender) if getattr(args, "sender", None)
            else ((relay or {}).get("from") or (latest or {}).get("from") or HUMAN)
        )
        cp = {"level": level, "reason": reason, "by": by, "time": now_str()}
        if isinstance(meta, dict):
            meta["check_priority"] = cp
            merge_rec = meta.get("merge_record")
            if isinstance(merge_rec, dict):
                if isinstance(merge_rec.get("check_in_progress"), dict):
                    merge_rec["check_priority"] = cp
                    merge_rec["check_in_progress"]["priority"] = level
                if isinstance(merge_rec.get("job"), dict) and merge_rec["job"].get("status") in merge.MERGE_ACTIVE:
                    merge_rec["check_priority"] = cp
                    merge_rec["job"]["priority"] = level
            worktree.save(meta)
        if isinstance(latest, dict) and (not key or latest.get("dispatch_id") == key):
            latest["check_priority"] = cp
            state["relay"] = latest
        finalizer = state.get("finalizer")
        if isinstance(finalizer, dict) and (not key or finalizer.get("dispatch_id") == key):
            finalizer["check_priority"] = cp
            state["finalizer"] = finalizer
        save_state(thread, state)
        if isinstance(relay, dict) and key:
            updated_relay = {**relay, "check_priority": cp}
            archive_relay(thread, updated_relay)

    queue_result = checkqueue.update_queued_priority(
        ws.control_root, thread, level, dispatch_id=key, reason=reason,
    )
    append_progress(thread, "驗證優先序調整", format_priority_progress_line(key, cp, source="check-priority"))
    level_label = "急件（urgent）" if level == "urgent" else "一般（normal）"
    updated_count = len(queue_result["updated"])
    running_count = len(queue_result["running"])
    parts = [f"已將驗證優先序調整為 {level_label}"]
    if updated_count:
        parts.append(f"已原地更新 {updated_count} 批排隊中項目")
    if running_count:
        parts.append(f"{running_count} 批執行中批次不受影響")
    if not updated_count and not running_count:
        parts.append("目前沒有排隊中驗證，後續收尾與重跑將沿用此優先序")
    print("；".join(parts) + "。")


# ───────────────────────── 其他 ─────────────────────────

def project_python(root: Path) -> Optional[Path]:
    """工作區虛擬環境（.venv 或 venv）的 Python"""
    rel = Path("Scripts") / "python.exe" if sys.platform.startswith("win") else Path("bin") / "python"
    return next((root / name / rel for name in (".venv", "venv") if (root / name / rel).is_file()), None)


PYTEST_CONFIG_FILES = {
    "pytest.ini": None, "conftest.py": None, "tests/conftest.py": None,
    "pyproject.toml": "[tool.pytest", "setup.cfg": "[tool:pytest]", "tox.ini": "[pytest]",
}


def uses_pytest(root: Path, incoming=None) -> bool:
    """專案有 pytest 設定：pytest.ini、conftest.py，或 pyproject／setup.cfg／tox.ini 裡的 pytest 區段"""
    incoming = incoming or {}
    for name, marker in PYTEST_CONFIG_FILES.items():
        if name in incoming:
            contents = incoming[name]
            if contents is not None and (marker is None or marker in contents):
                return True
            continue
        if marker is None:
            if (root / name).is_file():
                return True
            continue
        try:
            if marker in (root / name).read_text(encoding="utf-8", errors="replace"):
                return True
        except OSError:
            pass
    return False


def has_module(python: str, module: str, *, root=None, env=None) -> bool:
    code = f"import importlib.util, sys; sys.exit(importlib.util.find_spec({module!r}) is None)"
    try:
        return subprocess.run([python, "-c", code], cwd=root,
                              env=worktree.project_environment(os.environ if env is None else env),
                              capture_output=True, timeout=60, **quota.NO_WINDOW).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def default_check(root: Path, *, fallback_python=None, env=None, strict_pytest=False, incoming=None) -> Tuple[Optional[list], str]:
    """沒有設定 check 時的驗證指令與來源說明：工作區有 .venv／venv 就用它的 Python（否則用 Agora 的）；
    專案有 pytest 設定、而且那個 Python 裝了 pytest 就跑 pytest，否則有 tests/ 才跑 unittest"""
    trust.ensure_trusted(trust.control_root_for(root), interactive=False)
    venv = project_python(root)
    python = str(venv) if venv else (fallback_python or sys.executable)
    source = f"自動偵測 {venv.relative_to(root).parts[0]}" if venv else "自動偵測，工作區沒有 .venv／venv，用 Agora 的 Python"
    pytest_config = uses_pytest(root, incoming)
    if pytest_config and has_module(python, "pytest", root=root, env=env):
        return [python, "-m", "pytest", "-q"], source
    if pytest_config:
        if strict_pytest:
            raise ValueError(f"{python} 缺少 pytest")
        source += "；有 pytest 設定但這個 Python 沒有安裝 pytest，改用 unittest"
    if (root / "tests").is_dir():
        return [python, "-m", "unittest", "discover", "-s", "tests"], source
    return None, source


DEPENDENCY_REQUIREMENT_FILES = ("requirements.txt", "requirements-dev.txt", "requirements-test.txt")
DEPENDENCY_PYPROJECT_EXTRAS = ("dev", "test", "tests")
_PEP508_NAME_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_URL_SCHEME_RE = re.compile(r"^(?:(?:git|hg|svn|bzr)\+)?[a-zA-Z][a-zA-Z0-9+.-]*://|^(?:git|hg|svn|bzr)\+", re.IGNORECASE)
_LOCAL_ARCHIVE_SUFFIXES = (".whl", ".tar.gz", ".tgz", ".zip", ".tar.bz2", ".tar.xz")
_PIP_OPTION_RE = re.compile(r"^(--?[A-Za-z0-9][A-Za-z0-9_-]*)(?:=(.*)|\s+(.*))?$")


def _normalize_pkg_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _logical_requirement_lines(text: str) -> List[str]:
    """Join backslash line continuations and strip comments/blank lines."""
    lines: List[str] = []
    buf = ""
    for raw in text.splitlines():
        if raw.endswith("\\"):
            buf += raw[:-1]
            continue
        full = buf + raw
        buf = ""
        cleaned = re.sub(r"(?:^|\s+)#.*$", "", full).strip()
        if cleaned:
            lines.append(cleaned)
    if buf.strip():
        cleaned = re.sub(r"(?:^|\s+)#.*$", "", buf).strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def _resolve_tree_relpath(current_file: str, target: str) -> Optional[str]:
    """Resolve a relative path inside the repository tree, rejecting absolute or escaping paths."""
    raw = target.strip().strip("\"'").replace("\\", "/")
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return None
    base_dir = posixpath.dirname(current_file)
    joined = posixpath.join(base_dir, raw) if base_dir else raw
    norm = posixpath.normpath(joined)
    if norm in ("", ".", "..") or norm.startswith("../") or norm.startswith("/"):
        return None
    return norm


def _classify_pep508_requirement(spec: str, project_name_norm: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Return (clean_spec, None) if spec is a named PEP 508 requirement, else (None, skip_reason)."""
    text = spec.strip()
    if not text:
        return None, "空白行"
    # Strip trailing per-requirement pip options (e.g. --hash=sha256:..., --global-option=...)
    text = re.sub(r"\s+--[A-Za-z0-9_-]+(?:=\S+|\s+\S+)?", "", text).strip()
    if not text:
        return None, "pip 選項行"
    if text.startswith(("-e ", "-e\t", "--editable=", "--editable ", "--editable\t")) or text == "-e":
        return None, "editable 安裝"
    if text.startswith("-"):
        return None, "pip 選項行"
    if _URL_SCHEME_RE.match(text):
        return None, "直接 URL／VCS"

    before_marker = text.split(";", 1)[0].strip()
    if re.search(r"@\s*\S+", before_marker):
        return None, "直接 URL／VCS"
    if (
        before_marker in (".", "..")
        or before_marker.startswith(("./", "../", ".\\", "..\\", "/", "\\", "~"))
        or re.match(r"^[A-Za-z]:[\\/]", before_marker)
        or "/" in before_marker
        or "\\" in before_marker
        or before_marker.lower().endswith(_LOCAL_ARCHIVE_SUFFIXES)
    ):
        return None, "本機路徑"

    match = _PEP508_NAME_RE.match(before_marker)
    if not match:
        return None, "非具名 PEP 508 需求"
    pkg_name = match.group(1)
    rest = before_marker[match.end():].strip()
    # Optional extras: [extra1, extra2]
    if rest.startswith("["):
        close = rest.find("]")
        if close == -1:
            return None, "非具名 PEP 508 需求"
        rest = rest[close + 1:].strip()
    # Remaining part before ';' must be empty or a valid version specifier (possibly parenthesized)
    if rest:
        unwrapped = rest[1:-1].strip() if rest.startswith("(") and rest.endswith(")") else rest
        if not re.match(r"^(?:===|==|~=|!=|<=|>=|<|>)", unwrapped):
            return None, "非具名 PEP 508 需求"
    if project_name_norm and _normalize_pkg_name(pkg_name) == project_name_norm:
        return None, "專案本身"
    return text, None


def collect_project_dependencies(read_file: Callable[[str], Optional[str]]) -> Dict[str, object]:
    """Read and filter declared Python dependencies from a merged repository tree."""
    sources: List[str] = []
    requirements: List[str] = []
    constraints: List[str] = []
    skipped: List[Dict[str, str]] = []
    notices: List[str] = []
    project_name_norm: Optional[str] = None
    pyproject_extras: List[str] = []

    pyproject_text = read_file("pyproject.toml")
    if pyproject_text is not None:
        sources.append("pyproject.toml")
        if tomllib is None:
            notices.append("未預檢依賴：目前的 Python 缺少 tomllib，略過 pyproject.toml")
        else:
            try:
                data = tomllib.loads(pyproject_text)
            except ValueError as exc:
                notices.append(f"未預檢依賴：無法解析 pyproject.toml（{exc}）")
                data = None
            if isinstance(data, dict):
                project = data.get("project")
                if isinstance(project, dict):
                    raw_name = project.get("name")
                    if isinstance(raw_name, str) and raw_name.strip():
                        project_name_norm = _normalize_pkg_name(raw_name.strip())
                    raw_deps = project.get("dependencies")
                    if isinstance(raw_deps, list):
                        for item in raw_deps:
                            if not isinstance(item, str):
                                continue
                            clean, reason = _classify_pep508_requirement(item, project_name_norm)
                            if clean:
                                requirements.append(clean)
                            else:
                                skipped.append({"source": "pyproject.toml", "item": item, "reason": reason or "略過"})
                    opt_deps = project.get("optional-dependencies")
                    if isinstance(opt_deps, dict):
                        for extra in DEPENDENCY_PYPROJECT_EXTRAS:
                            items = opt_deps.get(extra)
                            if not isinstance(items, list):
                                continue
                            pyproject_extras.append(extra)
                            for item in items:
                                if not isinstance(item, str):
                                    continue
                                clean, reason = _classify_pep508_requirement(item, project_name_norm)
                                if clean:
                                    requirements.append(clean)
                                else:
                                    skipped.append({"source": f"pyproject.toml[{extra}]", "item": item, "reason": reason or "略過"})

    visited_req: set = set()
    visited_con: set = set()

    def parse_req_file(rel_path: str, *, is_constraint: bool) -> None:
        visited = visited_con if is_constraint else visited_req
        if rel_path in visited:
            skipped.append({"source": rel_path, "item": rel_path, "reason": "循環引用 -c" if is_constraint else "循環引用 -r"})
            return
        content = read_file(rel_path)
        if content is None:
            skipped.append({"source": rel_path, "item": rel_path, "reason": "合併後找不到參考檔"})
            return
        visited.add(rel_path)
        for line in _logical_requirement_lines(content):
            opt_match = _PIP_OPTION_RE.match(line)
            if opt_match:
                flag = opt_match.group(1)
                value = (opt_match.group(2) if opt_match.group(2) is not None else (opt_match.group(3) or "")).strip()
                if flag in ("-e", "--editable"):
                    skipped.append({"source": rel_path, "item": line, "reason": "editable 安裝"})
                    continue
                if flag in ("-r", "--requirement"):
                    if not value or _URL_SCHEME_RE.match(value):
                        skipped.append({"source": rel_path, "item": line, "reason": "遠端 -r 檔"})
                        continue
                    nested = _resolve_tree_relpath(rel_path, value)
                    if nested is None:
                        skipped.append({"source": rel_path, "item": line, "reason": "工作區外的本機 -r 檔"})
                        continue
                    parse_req_file(nested, is_constraint=is_constraint)
                    continue
                if flag in ("-c", "--constraint"):
                    if not value or _URL_SCHEME_RE.match(value):
                        skipped.append({"source": rel_path, "item": line, "reason": "遠端 -c 約束檔"})
                        continue
                    nested = _resolve_tree_relpath(rel_path, value)
                    if nested is None:
                        skipped.append({"source": rel_path, "item": line, "reason": "工作區外的本機 -c 約束檔"})
                        continue
                    parse_req_file(nested, is_constraint=True)
                    continue
                skipped.append({"source": rel_path, "item": line, "reason": "pip 選項行"})
                continue

            clean, reason = _classify_pep508_requirement(line, project_name_norm)
            if clean:
                (constraints if is_constraint else requirements).append(clean)
            else:
                skipped.append({"source": rel_path, "item": line, "reason": reason or "略過"})

    for req_name in DEPENDENCY_REQUIREMENT_FILES:
        if read_file(req_name) is not None:
            sources.append(req_name)
            parse_req_file(req_name, is_constraint=False)

    return {
        "sources": sources,
        "pyproject_extras": pyproject_extras,
        "requirements": list(dict.fromkeys(requirements)),
        "constraints": list(dict.fromkeys(constraints)),
        "skipped": skipped,
        "notices": notices,
    }


def _dependency_install_hint(sources: List[str], pyproject_extras: List[str]) -> str:
    venv = ".venv\\Scripts\\python.exe" if os.name == "nt" else ".venv/bin/python"
    req_files = [name for name in DEPENDENCY_REQUIREMENT_FILES if name in sources]
    if req_files:
        flags = " ".join(f"-r {name}" for name in req_files)
        return f"{venv} -m pip install {flags}"
    if "pyproject.toml" in sources:
        if pyproject_extras:
            return f"{venv} -m pip install -e .[{','.join(pyproject_extras)}]"
        return f"{venv} -m pip install -e ."
    return f"{venv} -m pip install -r requirements.txt"


def _parse_missing_from_pip_output(output: str) -> Optional[List[str]]:
    """Return missing package names if pip output indicates unsatisfied requirements, else None."""
    found: List[str] = []
    for pattern in (
        r"No matching distribution found for\s+([^\s(]+)",
        r"Could not find a version that satisfies the requirement\s+([^\s(]+)",
    ):
        for match in re.findall(pattern, output):
            item = match.strip().rstrip(".,;:")
            if item and item not in found:
                found.append(item)
    if found:
        return found
    if re.search(r"ResolutionImpossible|conflicting dependencies", output, re.IGNORECASE):
        return ["版本衝突的依賴套件"]
    return None


def _check_python_dependencies(
    python: str,
    root: Path,
    env: dict,
    requirements: List[str],
    constraints: List[str],
) -> Tuple[Optional[List[str]], Optional[str]]:
    """Run offline pip dry-run check. Returns (missing_packages, skip_notice)."""
    if not requirements:
        return None, None
    pip_env = worktree.project_environment(os.environ if env is None else env)
    pip_env["PYTHONUTF8"] = "1"
    pip_env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    with tempfile.TemporaryDirectory(prefix="agora-preflight-deps-") as tmp:
        req_file = Path(tmp) / "requirements.txt"
        req_file.write_text("\n".join(requirements) + "\n", encoding="utf-8")
        cmd = [
            python, "-m", "pip", "--isolated", "install",
            "--dry-run", "--no-index", "--no-deps", "--quiet",
            "--report", "-", "-r", str(req_file),
        ]
        if constraints:
            con_file = Path(tmp) / "constraints.txt"
            con_file.write_text("\n".join(constraints) + "\n", encoding="utf-8")
            cmd.extend(["-c", str(con_file)])
        try:
            proc = subprocess.run(
                cmd,
                cwd=root,
                env=pip_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                **quota.NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return None, f"未預檢依賴：無法執行 pip（{exc}）"

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    combined = (stderr + "\n" + stdout).strip()
    if proc.returncode == 0:
        try:
            report = json.loads(stdout)
        except ValueError:
            return None, "未預檢依賴：pip 報告解析失敗"
        if not isinstance(report, dict) or not isinstance(report.get("install"), list):
            return None, "未預檢依賴：pip 報告格式異常"
        install_items = report["install"]
        if not install_items:
            return None, None
        missing: List[str] = []
        for item in install_items:
            name = None
            if isinstance(item, dict):
                meta = item.get("metadata")
                if isinstance(meta, dict):
                    name = meta.get("name")
            label = str(name or item)
            if label not in missing:
                missing.append(label)
        return missing, None

    if re.search(r"No module named ['\"]?pip['\"]?", combined, re.IGNORECASE):
        return None, f"未預檢依賴：{python} 沒有安裝 pip"
    if re.search(r"no such option:\s*--(?:report|dry-run|isolated)|unrecognized arguments:\s*--(?:report|dry-run|isolated)", combined, re.IGNORECASE):
        return None, f"未預檢依賴：{python} 的 pip 版本過舊（需要 pip >= 22.2）"
    missing = _parse_missing_from_pip_output(combined)
    if missing:
        return missing, None
    first_line = next((line.strip() for line in combined.splitlines() if line.strip()), f"exit={proc.returncode}")
    return None, f"未預檢依賴：pip 執行錯誤（{first_line[:200]}）"


def preflight_integration_check(
    ws: Workspace,
    python: str,
    env: dict,
    incoming: dict,
    dispatch_root: Path,
    *,
    merged_tree_reader: Optional[Callable[[str], Optional[str]]] = None,
    merged_tree_error: Optional[str] = None,
) -> List[str]:
    check = ws.config().get("check")
    approval = trust.ensure_trusted(ws.control_root, frozen_commands={"check": check})
    notices: List[str] = []
    target_pythons: List[str] = []
    non_python_programs: List[str] = []
    try:
        if not check:
            default_check(ws.root, fallback_python=python, env=env, strict_pytest=True, incoming=incoming)
            venv = project_python(ws.root)
            target_pythons.append(str(venv) if venv else python)
        else:
            commands = check if isinstance(check, list) and all(isinstance(x, list) for x in check) else [check]
            for command in commands:
                if isinstance(command, str):
                    if any(c in command for c in "&|;<>\n\r%$"):
                        non_python_programs.append(command.strip()[:40])
                        continue
                    try:
                        command = [word.strip("\"'") for word in shlex.split(command, posix=False)]
                    except ValueError:
                        non_python_programs.append(command.strip()[:40])
                        continue
                if not isinstance(command, list) or not command or not isinstance(command[0], str):
                    continue
                program = command[0]
                path = ws.root / program
                executable = str(path) if path.is_file() else shutil.which(program, path=env.get("PATH", ""))
                if executable is None:
                    # Shell strings may start with a shell builtin.
                    if isinstance(check, str) and not command_python(command) and Path(program).name.lower() not in ("pytest", "pytest.exe"):
                        non_python_programs.append(program)
                        continue
                    raise ValueError(f"找不到驗證指令 {program}")
                executable_path = Path(executable).absolute()
                if (dispatch_root in executable_path.parents
                        or config.resolve_control_root(executable_path) != executable_path):
                    raise ValueError(f"驗證指令指向分派 worktree：{executable}")
                if command_python(command):
                    if executable not in target_pythons:
                        target_pythons.append(executable)
                    if command[1:3] == ["-m", "pytest"]:
                        trust.ensure_trusted(ws.control_root, expected_fingerprint=approval["fingerprint"])
                        if not has_module(executable, "pytest", root=ws.root, env=env):
                            raise ValueError(f"{executable} 缺少 pytest")
                else:
                    non_python_programs.append(Path(program).name)
    except trust.TrustError:
        raise
    except ValueError as exc:
        venv = ".venv\\Scripts\\python.exe" if os.name == "nt" else ".venv/bin/python"
        raise ValueError(
            f"整合環境缺失：{exc}。請在主工作區建立環境（python -m venv .venv），"
            f"依專案說明安裝驗證依賴（例如 {venv} -m pip install pytest），"
            "並確認已設定的 check 指令使用該環境。"
        ) from exc

    if merged_tree_error:
        notices.append(f"未預檢依賴：{merged_tree_error}")
        return notices
    if merged_tree_reader is None:
        return notices

    deps = collect_project_dependencies(merged_tree_reader)
    notices.extend(deps["notices"])
    requirements = deps["requirements"]
    constraints = deps["constraints"]
    sources = deps["sources"]
    pyproject_extras = deps["pyproject_extras"]

    if not requirements:
        return notices

    if not target_pythons:
        detail = f"（{', '.join(dict.fromkeys(non_python_programs))}）" if non_python_programs else ""
        notices.append(f"未預檢依賴：自訂 check 未直接指定 Python 直譯器{detail}")
        return notices

    for target_python in target_pythons:
        trust.ensure_trusted(ws.control_root, expected_fingerprint=approval["fingerprint"])
        missing, notice = _check_python_dependencies(target_python, ws.root, env, requirements, constraints)
        if notice:
            notices.append(notice)
        if missing:
            install_hint = _dependency_install_hint(sources, pyproject_extras)
            raise ValueError(
                f"整合環境缺失：缺少 {', '.join(missing)}。請在主工作區建立環境（python -m venv .venv），"
                f"依專案說明安裝驗證依賴（例如 {install_hint}），"
                "並確認已設定的 check 指令使用該環境。"
            )
    return notices


def legacy_default_check(spec, venv: Path) -> bool:
    """舊版 install 寫進設定檔的預設 check：Agora 自己的 Python 跑 unittest，不是專案的虛擬環境"""
    return (isinstance(spec, list) and spec[1:] == ["-m", "unittest", "discover", "-s", "tests"]
            and Path(str(spec[0])).resolve() != venv.resolve())


def command_python(spec) -> Optional[str]:
    """指令直接執行的 Python（顯示用）：清單的第一個元素或字串的第一個字是 python 時找出完整路徑"""
    first = spec[0] if isinstance(spec, list) and spec else None
    if isinstance(first, list):
        first = first[0] if first else None
    if isinstance(spec, str):
        first = (spec.split() or [None])[0]
    if not first or not re.match(r"^(python[\d.]*|py)(\.exe)?$", Path(str(first).strip('"')).name.lower()):
        return None
    first = str(first).strip('"')
    return os.path.abspath(first) if Path(first).is_absolute() else (shutil.which(first) or first)


AGENT_COMMANDS = ("quota", "check", "test", "build")   # 接手方可以執行的 Agora 子指令（不帶參數）


def missing_agy_commands(agora: str) -> Tuple[str, ...]:
    """依工作說明或安裝計畫的指令形式，完整比對 Antigravity 的全域權限。"""
    try:
        path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return AGENT_COMMANDS
    permissions = data.get("permissions") if isinstance(data, dict) else None
    allow = permissions.get("allow") if isinstance(permissions, dict) else None
    if not isinstance(allow, list) or not all(isinstance(rule, str) for rule in allow):
        return AGENT_COMMANDS
    return tuple(sub for sub in AGENT_COMMANDS if f"command({agora} {sub})" not in allow)


def run_configured_command(spec, cwd: Path, *, pytest_without_cache=False, verification=None,
                           frozen_commands=None, expected_fingerprint=None) -> subprocess.CompletedProcess:
    """執行 .agora/config.json 設定的指令：字串交給 shell；字串清單直接執行（不經 shell，
    Windows 上先找出 .exe/.cmd 的完整路徑）；清單的清單依序執行，遇到失敗就停"""
    trust.ensure_trusted(trust.control_root_for(cwd), frozen_commands=frozen_commands,
                         expected_fingerprint=expected_fingerprint)
    kw = dict(cwd=cwd, env=worktree.project_environment(os.environ), capture_output=True, text=True, encoding="utf-8",
              errors="replace", **quota.NO_WINDOW)
    if pytest_without_cache:
        addopts = kw["env"].get("PYTEST_ADDOPTS", "")
        kw["env"]["PYTEST_ADDOPTS"] = f"-p no:cacheprovider {addopts}".rstrip()
    run = verification.run if verification else subprocess.run
    if isinstance(spec, str):
        return run(spec, shell=True, **kw)
    if isinstance(spec, list) and spec and all(isinstance(x, list) for x in spec):
        outputs, proc = [], None
        for sub in spec:
            proc = run_configured_command(sub, cwd, pytest_without_cache=pytest_without_cache,
                                          verification=verification, frozen_commands=frozen_commands,
                                          expected_fingerprint=expected_fingerprint)
            outputs.append((proc.stdout + proc.stderr).strip())
            if proc.returncode or (verification and verification.status in checkqueue.INTERRUPTED):
                break
        return subprocess.CompletedProcess(spec, proc.returncode, "\n".join(filter(None, outputs)), "")
    if isinstance(spec, list) and spec and not any(isinstance(x, (list, dict)) for x in spec):
        args = [str(x) for x in spec]
        exe = shutil.which(args[0]) or args[0]
        try:
            return run([exe, *args[1:]], **kw)
        except FileNotFoundError:
            return subprocess.CompletedProcess(spec, 127, "", f"找不到指令：{args[0]}")
    raise ValueError(f"無效的指令格式：{spec!r}（要是字串、字串清單，或字串清單的清單）")


def command_label(spec) -> str:
    return spec if isinstance(spec, str) else json.dumps(spec, ensure_ascii=False)


def command_config(ws: Workspace) -> dict:
    """build / check 指令的來源：接手工作時用 Agora 帶入的這輪開始時的設定（接手方改設定檔也不影響），否則讀設定檔"""
    locked = os.getenv(LOCKED_ENV)
    try:
        data = ws.config() if locked is None else json.loads(locked)
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        sys.exit(f"無法讀取 Agora 帶入的建置與驗證指令（{LOCKED_ENV}）。")
    task = active_task(ws)
    if task:
        frozen = task.get("commands") or {}
        data = {**data, "check_timeout_seconds": frozen.get("check_timeout_seconds", config.DEFAULT_CHECK_TIMEOUT_SECONDS)}
        return worktree.rebase_command(data, task)
    return data


def active_task(ws: Workspace):
    manifest = os.getenv(worktree.MANIFEST_ENV)
    if not manifest:
        return None
    try:
        meta = json.loads(Path(manifest).read_text(encoding="utf-8"))
        if meta["dispatch_id"] != os.getenv(worktree.DISPATCH_ENV) or Path(meta["worktree"]).resolve() != ws.root.resolve():
            raise worktree.WorktreeError("驗證工作區與 dispatch 不符")
        return meta
    except (OSError, ValueError, KeyError, worktree.WorktreeError) as exc:
        sys.exit(f"隔離環境驗證失敗：{exc}")


@contextmanager
def checked_task_environment(ws: Workspace, *, refresh=False):
    task = active_task(ws)
    if task is None:
        yield
        return
    try:
        with worktree.environment_lock(task) as target:
            worktree.ensure_environment(task, target, refresh=refresh)
            yield
    except (OSError, ValueError, worktree.WorktreeError, subprocess.SubprocessError) as exc:
        sys.exit(f"隔離環境驗證失敗：{exc}")


def _record_pending_acceptance(thread, state, meta, relay):
    result = {**relay, "status": "pending", "commit_status": "pending", "updated": now_str()}
    if (state.get("relay") or {}).get("dispatch_id") == meta["dispatch_id"]:
        state["relay"] = result
        save_state(thread, state)
    if relay:
        archive_relay(thread, result)


def invalidate_manual_acceptance(meta):
    root, thread = Path(meta["control_root"]), Path(meta["thread"])
    with shares.dispatch_lock(root), thread_lock(thread):
        current = worktree.load(meta)
        if current.get("commit_status") != "awaiting_acceptance":
            return
        worktree.invalidate_acceptance(current)
        worktree.save(current)
        meta.clear()
        meta.update(current)
        state = load_state(thread)
        relay = state.get("relay") or {}
        if relay.get("dispatch_id") != meta["dispatch_id"]:
            relay = completions.read_object(Path(meta["manifest"]).with_name("relay.json"))
        _record_pending_acceptance(thread, state, meta, relay)


def _reject_isolated_worker_check(ws: Workspace, task: Optional[dict]) -> None:
    """隔離分派接手方在 worktree 內呼叫完整 agora check 時，立即結束並提示改用 agora test 或交由收尾。"""
    thread = Path(task["thread"]) if isinstance(task, dict) and task.get("thread") else None
    if thread and thread.is_dir():
        try:
            append_progress(
                thread,
                "略過隔離分派內完整驗證",
                "接手方在 worktree 內呼叫完整 agora check，已立即結束並提示改用 agora test 或寫好 commit-message.md 後宣告完成交由收尾。",
            )
        except OSError:
            pass
    agora = agora_cmd()
    print(
        "隔離分派的接手方在 worktree 內不應執行完整的 `agora check`（會排隊等待槽位並重複驗證）。\n"
        f"請寫好 `commit-message.md` 後宣告完成（【工作完成】），完整驗證交給 Agora 收尾執行；局部驗證請改用 `{agora} test`。",
        file=sys.stderr,
        flush=True,
    )
    sys.exit(2)


def run_task_check(meta, *, manual=False):
    trust.ensure_trusted(Path(meta["control_root"]), frozen_commands=meta["commands"])
    if manual and meta.get("commit_status") == "awaiting_acceptance":
        invalidate_manual_acceptance(meta)
    env = worktree.environment(meta)
    env.pop(NESTED_ENV, None)
    env[LOCKED_ENV] = json.dumps(meta["commands"], ensure_ascii=False)
    prefix = "manual-check" if manual else "check"
    record = Path(meta["manifest"]).parent / f"{prefix}-{uuid.uuid4().hex}.json"
    env[failure_baseline.RECORD_ENV] = str(record)
    command = [str(worktree.python_path(Path(meta["worktree"]))), str(AGORA_ROOT_DIR / "agora.py"),
               "--workspace", meta["worktree"], "check"]
    proc = subprocess.run(command, cwd=meta["worktree"], env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", **quota.NO_WINDOW)
    # The child may have refreshed the venv. Keep its manifest updates when the
    # controller next saves the check result or frozen command.
    updated = worktree.load(meta)
    for key in ("environment_status", "dependency_hashes", "build_outputs", "error", "check_priority"):
        if key in updated:
            meta[key] = updated[key]
        else:
            meta.pop(key, None)
    output = proc.stdout + proc.stderr
    evidence = completions.read_object(record)
    # Preserve the child's environment checks (including missing pytest). Freeze
    # only the command that actually ran, never a parent's fallback detection.
    if not meta["commands"].get("check") and evidence.get("complete"):
        meta["commands"]["check"] = evidence.get("check_command")
        meta["commands"]["_auto_check"] = True
        worktree.save(meta)
    raw = evidence.get("output", output)
    log = record.with_suffix(".log")
    log.write_text(output, encoding="utf-8")
    test_log = record.with_suffix(".tests.log")
    test_log.write_text(raw, encoding="utf-8")
    (record.parent / "check.log").write_text(output, encoding="utf-8")
    return {"exit_code": proc.returncode, "command": command, "log": str(log), "time": now_str(),
            **{key: evidence.get(key) for key in ("status", "batch_id", "timeout_seconds", "timing")},
            "test_log": str(test_log),
            "output_tail": checkqueue.output_tail(output), "complete": evidence.get("complete", False),
            "syntax_errors": evidence.get("syntax_errors"), "test_exit_code": evidence.get("exit_code")}


def cmd_build(ws: Workspace, args):
    """專案建置：執行 .agora/config.json 的 build 指令"""
    task = active_task(ws)
    info = require_workspace_trust(ws, frozen_commands=(task or {}).get("commands"))
    with checked_task_environment(ws):
        commands = command_config(ws)
        build = commands.get("build")
        if not build:
            sys.exit("未設定 build 指令。可在 .agora/config.json 加入 \"build\"（例如 \"west build\" 或 [\"make\"]）。")
        try:
            proc = run_configured_command(build, ws.root, frozen_commands=commands,
                                          expected_fingerprint=info["fingerprint"])
        except (ValueError, trust.TrustError) as e:
            sys.exit(str(e))
    print(f"建置指令：{command_label(build)}（exit={proc.returncode}）")
    print((proc.stdout + proc.stderr).strip()[-3000:])
    sys.exit(1 if proc.returncode else 0)


def check_slot_context(ws: Workspace) -> Tuple[Path, Optional[Path], str]:
    """回傳 (控制根目錄, 分派討論串路徑或 None, 顯示標籤)。
    討論串從分派 manifest 取得，槽位一律放在控制根目錄。"""
    manifest = os.getenv(worktree.MANIFEST_ENV)
    if manifest:
        try:
            meta = json.loads(Path(manifest).read_text(encoding="utf-8"))
            thread = Path(meta["thread"]).resolve() if meta.get("thread") else None
            label = meta.get("dispatch_id") or ws.root.name
            return ws.control_root.resolve(), thread, label
        except (OSError, ValueError, KeyError):
            pass
    integration = json.loads(os.getenv(checkqueue.INTEGRATION_CONTEXT_ENV, "{}"))
    if integration.get("thread"):
        return ws.control_root.resolve(), Path(integration["thread"]), integration["dispatch_id"]
    return ws.control_root.resolve(), None, ws.root.name


def cmd_test(ws: Workspace, args):
    """隔離分派的局部相關測試（讀 test-targets.txt 或依變更自動挑選；不作為提交依據）"""
    return targeted.cmd_test(ws, args)


def cmd_commit_check(ws: Workspace, args):
    """檢查 commit 訊息是否符合 .agora/config.json 的 commit_doc 規範"""
    message_file = getattr(args, "message_file", None)
    rev = getattr(args, "rev", None)
    since = getattr(args, "since", None)
    json_output = getattr(args, "json", False)
    try:
        if getattr(args, "stats", False):
            if message_file is not None or rev is not None:
                raise ValueError("--stats 不可與訊息檔或 --rev 同時使用。")
            stats = commitdoc.commit_check_stats(ws.control_root, since=since)
            if json_output:
                print(json.dumps(stats, ensure_ascii=False, indent=2))
            else:
                print(f"總次數 {stats['total']}（passed {stats['passed']}／"
                      f"warned {stats['warned']}／blocked {stats['blocked']}）")
                print("缺項欄位次數")
                for field, count in stats["missing_fields"].items():
                    print(f"- {field} {count}")
            sys.exit(0)
        if since is not None or json_output:
            raise ValueError("--since 與 --json 只能搭配 --stats 使用。")
        code, lines = commitdoc.run_commit_check(
            ws.root,
            ws.control_root,
            message_file=message_file,
            rev=rev,
        )
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
    for line in lines:
        print(line)
    sys.exit(code)


def cmd_check(ws: Workspace, args):
    """工作區驗證：語法檢查 git 追蹤的 .py，再執行 .agora/config.json 的 check 指令
    （沒設定時自動偵測，見 default_check）。建置另用 agora build。
    --task：在分派的 worktree 用 run_task_check 驗證（任務自己的 .venv、凍結的指令、明確 --workspace）"""
    if getattr(args, "task", None):
        relay = load_state(ws.resolve_thread(args.task)).get("relay") or {}
        if not relay.get("worktree"):
            sys.exit("這個討論串的分派不是隔離 worktree 分派，請直接在工作區執行 agora check。")
        try:
            meta = worktree.load(relay)
        except worktree.WorktreeError as e:
            sys.exit(str(e))
        require_workspace_trust(ws, frozen_commands=meta.get("commands"))
        result = run_task_check(meta, manual=True)
        print(result["output_tail"])
        print(f"任務驗證（{meta['worktree']}）：exit={result['exit_code']}｜完整紀錄：{result['log']}")
        if result.get("status") in checkqueue.INTERRUPTED:
            print(f'重跑指令：{agora_cmd()} check --task "{args.task}"')
        sys.exit(0 if result["exit_code"] == 0 else 1)
    task = active_task(ws)
    resolved_root = ws.root.resolve()
    resolved_ctrl = ws.control_root.resolve()
    is_isolated_worktree = (
        task is not None
        or (resolved_root != resolved_ctrl and resolved_root.parent == (resolved_ctrl / ".agora" / "worktrees").resolve())
    )
    if is_isolated_worktree and os.getenv(NESTED_ENV):
        _reject_isolated_worker_check(ws, task)
    if task and task.get("commit_status") == "awaiting_acceptance":
        invalidate_manual_acceptance(task)
    require_workspace_trust(ws, frozen_commands=(task or {}).get("commands"))
    with checked_task_environment(ws, refresh=True):
        check_workspace(ws)


def _check_slot_priority(ws: Workspace, integration_context: Optional[dict] = None) -> str:
    manifest = os.getenv(worktree.MANIFEST_ENV)
    if manifest:
        try:
            meta = json.loads(Path(manifest).read_text(encoding="utf-8"))
            return checkqueue.record_priority(meta)
        except (OSError, ValueError):
            pass
    if isinstance(integration_context, dict) and integration_context.get("priority"):
        try:
            return checkqueue.normalize_priority(integration_context.get("priority"))
        except ValueError:
            pass
    return "normal"


def check_workspace(ws: Workspace):
    cmd_cfg = command_config(ws)
    task = active_task(ws)
    frozen_cmds = (task or {}).get("commands")
    try:
        info = trust.ensure_trusted(ws.control_root, frozen_commands=frozen_cmds)
        trust.ensure_trusted(ws.control_root, frozen_commands=cmd_cfg, expected_fingerprint=info["fingerprint"])
    except trust.TrustError as exc:
        sys.exit(str(exc))

    def trust_check():
        trust.ensure_trusted(ws.control_root, frozen_commands=cmd_cfg, expected_fingerprint=info["fingerprint"])

    auto_check = cmd_cfg.get("_auto_check") is True and info["payload"].get("check") is None
    check = None if auto_check else cmd_cfg.get("check")
    check_framework = cmd_cfg.get("check_framework")
    source = ("分派當輪的設定" if os.getenv(LOCKED_ENV) is not None else ".agora/config.json") if check else None
    manifest = os.getenv(worktree.MANIFEST_ENV)
    isolated = bool(manifest) or ws.root.resolve() != ws.control_root.resolve()
    integration = bool(os.getenv(worktree.INTEGRATION_CHECK_ENV))
    integration_context = json.loads(os.getenv(checkqueue.INTEGRATION_CONTEXT_ENV, "{}"))
    try:
        timeout_seconds = config.check_timeout_seconds({**cmd_cfg, **integration_context})
    except ValueError as exc:
        sys.exit(str(exc))
    if not check:
        try:
            check, source = default_check(ws.root, strict_pytest=isolated or integration)
        except ValueError as exc:
            label = "整合環境缺失" if integration else "分派環境缺失"
            sys.exit(f"{label}：{exc}，拒絕降級為 unittest。")
    if check:   # 第一行：實際執行的指令與 Python，方便判斷環境問題
        python = command_python(check)
        print(f"驗證指令：{command_label(check)}（Python：{python or '指令未直接指定'}；來源：{source}）")
    git_executable = executables.git(ws.root)
    files = subprocess.run([git_executable, "ls-files", "-z", "*.py"], cwd=ws.root, capture_output=True, text=True,
                           encoding="utf-8", **quota.NO_WINDOW).stdout.split("\0")
    files += subprocess.run([git_executable, "ls-files", "--others", "--exclude-standard", "--exclude=.venv/", "-z", "*.py"], cwd=ws.root,
                            capture_output=True, text=True, encoding="utf-8", **quota.NO_WINDOW).stdout.split("\0")
    files = [f for f in files if f and not any(p in (".venv", "venv") for p in Path(f).parts)]
    errors = []
    for f in files:   # 只檢查語法、不寫 __pycache__（唯讀沙箱裡也能執行）
        try:
            compile((ws.root / f).read_bytes(), f, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as e:
            errors.append(f"{f}: {e}")
        except OSError:
            pass   # 已刪除但還在 git 索引裡的檔案
    if files:
        print(f"語法檢查：{len(files)} 個檔案，{len(errors)} 個錯誤")
    for e in errors:
        print(e)
    if not check:
        print(f"未設定 check 指令，也沒有 tests/ 資料夾，略過測試（{source}）。")
        sys.exit(1 if errors or os.getenv(worktree.MANIFEST_ENV) else 0)
    control_root, task_thread, slot_label = check_slot_context(ws)
    stop_check = (lambda: stop_requested(task_thread)) if manifest and task_thread else None
    slot_priority = _check_slot_priority(ws, integration_context)
    verification = checkqueue.Verification(control_root, ws.root, "merge" if integration else "check",
                                           timeout_seconds, thread=task_thread,
                                           dispatch_id=slot_label if task_thread else None,
                                           batch_id=integration_context.get("batch_id"),
                                           priority=slot_priority, command=check)
    record = os.getenv(failure_baseline.RECORD_ENV)
    manual = bool(manifest and not record)
    if manual:
        record = Path(manifest).with_name(f"manual-check-{verification.identity['batch_id']}.json")
    try:
        with verification.acquire(
            label=slot_label,
            stop_check=stop_check,
            trust_check=trust_check,
        ):
            proc = run_configured_command(check, ws.root, pytest_without_cache=isolated,
                                          verification=verification, frozen_commands=cmd_cfg,
                                          expected_fingerprint=info["fingerprint"])
            verification.finish(passed=not errors and proc.returncode == 0)
    except trust.TrustError as e:
        sys.exit(str(e))
    except checkqueue.CheckStopped as e:
        if verification.status != "aborted":
            sys.exit(str(e))
        proc = subprocess.CompletedProcess(check, None, "", str(e))
    except PermissionError as e:
        sys.exit(f"驗證槽位目錄不可寫：{checkqueue.slots_dir(control_root)}（{e}）；未執行測試。")
    except ValueError as e:
        sys.exit(str(e))
    output = proc.stdout + proc.stderr
    note = verification.note()
    if note:
        output = (output.rstrip() + "\n" if output else "") + note + "\n"
    if record:
        import locale
        from agoralib.parties import redact
        env_keys = (
            "PYTHONPATH",
            "PYTHONUTF8",
            "PYTHONIOENCODING",
            "VIRTUAL_ENV",
            "PYTHONNOUSERSITE",
            "PYTHONHOME",
        )
        env_summary = redact({
            "agora_version": __version__,
            "python": command_python(check) or sys.executable,
            "agora_python": sys.executable,
            "command": check,
            "cwd": str(ws.root),
            "stdout_encoding": getattr(sys.stdout, "encoding", None) or "<未知>",
            "locale_encoding": locale.getpreferredencoding(False) or "<未知>",
            "env": {k: (os.environ[k] if k in os.environ else "<未設定>") for k in env_keys},
        })
        completions.atomic_write(Path(record), {
            **verification.result(),
            "complete": not note, "syntax_errors": len(errors), "exit_code": proc.returncode,
            "check_command": check, "check_framework": check_framework, "output": output,
            "timing": {"wait_seconds": verification.wait_seconds, "run_seconds": verification.run_seconds},
            "environment": env_summary,
        })
    if note:
        if not record or manual:
            log = (Path(record).with_suffix(".log") if manual else
                   checkqueue.slots_dir(control_root) / f"check-{verification.identity['batch_id']}.log")
            log.write_text(output, encoding="utf-8")
            print(f"完整紀錄：{log}")
        print(output[-3000:].rstrip())
        hint = f"{agora_cmd()} check"
        if integration and task_thread:
            hint = f'{agora_cmd()} merge "{task_thread.name}" --dispatch-id {slot_label}'
        print(f"重跑指令：{hint}")
        sys.exit(1)
    keep, in_failure = [], False
    for line in proc.stderr.splitlines() + proc.stdout.splitlines():
        if line.startswith(("ERROR:", "FAIL:")):
            in_failure = True
        if line.startswith("Ran "):
            in_failure = False
        if in_failure or line.startswith(("Ran ", "OK", "FAILED")):
            keep.append(line)
    print(f"驗證結果：exit={proc.returncode}")
    print("\n".join(keep[-120:]) or (proc.stdout + proc.stderr)[-3000:])
    sys.exit(1 if errors or proc.returncode else 0)


def cmd_list(ws: Workspace, args):
    threads = sorted(p for p in ws.threads.glob("*") if (p / "state.json").exists()) if ws.threads.exists() else []
    if not threads:
        print(f"{ws.root} 尚無任何討論串。")
    for thread in threads:
        s = load_state(thread)
        last = s["messages"][-1] if s["messages"] else None
        tail = (
            f"最後發言：{last.get('display_name') or NAMES.get(last['speaker'], last['speaker'])} {last['time']}"
            if last else "尚無發言"
        )
        relay = s.get("relay")
        relay_info = f" | 分派：{NAMES[relay['worker']]} {relay['status']}" if relay else ""
        print(f"{thread.name} | {len(s['messages'])} 則 | {tail}{relay_info} | {s['topic']}")


def cmd_show(ws: Workspace, args):
    text = (ws.resolve_thread(args.thread) / "transcript.md").read_text(encoding="utf-8")
    if args.last:
        text = "\n".join(re.split(r"\n(?=### )", text)[-args.last:])
    print(text)


# ───────────────────────── 問題回報與外送同意 ─────────────────────────

def _resolve_report_draft(ws: Workspace, draft_id: str) -> dict:
    try:
        return report.load_draft(ws.control_root, draft_id)
    except FileNotFoundError:
        pass
    except ValueError as exc:
        sys.exit(str(exc))
    drafts = report.list_drafts(ws.control_root)
    matches = [d for d in drafts if d["id"].startswith(draft_id)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        sys.exit(f"找到多筆符合前綴「{draft_id}」的草稿：{[d['id'] for d in matches]}")
    sys.exit(f"找不到問題回報草稿：{draft_id}")


def _report_list_item(rec: dict) -> dict:
    meta = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
    return {
        "id": rec["id"],
        "code": meta.get("code"),
        "operation": meta.get("operation"),
        "title": rec.get("title") or "",
        "status": meta.get("status"),
        "count": meta.get("count", 1),
        "created_at": meta.get("created_at"),
        "path": str(Path(rec["draft_path"]).resolve()),
    }


def cmd_report(ws: Workspace, args):
    action = args.report_action
    if action == "list":
        drafts = report.list_drafts(ws.control_root)
        items = [_report_list_item(d) for d in drafts]
        if getattr(args, "json", False):
            print(json.dumps(items, ensure_ascii=False, indent=2))
            return
        if not items:
            print("目前沒有問題回報草稿。")
            return
        for item in items:
            print(
                f"{item['id']} | {item['status']} | {item['code']} | {item['operation']}"
                f" | ×{item['count']} | {item['created_at']} | {item['title']}"
            )
        return

    if action == "show":
        rec = _resolve_report_draft(ws, args.id)
        meta = rec.get("meta") or {}
        print(f"草稿 ID：{rec['id']}")
        print(f"狀態：{meta.get('status')}｜錯誤碼：{meta.get('code')}｜操作：{meta.get('operation')}｜次數：{meta.get('count', 1)}")
        print(f"建立時間：{meta.get('created_at')}｜路徑：{Path(rec['draft_path']).resolve()}")
        if meta.get("issue_url"):
            print(f"已送出網址：{meta['issue_url']}")
        print("---")
        print(rec["content"].rstrip("\n"))
        return

    if action == "edit":
        rec = _resolve_report_draft(ws, args.id)
        print(str(Path(rec["draft_path"]).resolve()))
        return

    if action == "dismiss":
        rec = _resolve_report_draft(ws, args.id)
        report.dismiss(ws.control_root, rec["id"])
        print(f"已略過問題回報草稿：{rec['id']}")
        return

    if action == "submit":
        guard_user_only("agora report submit", ws)
        cfg = ws.config()
        try:
            target_repo = config.report_repo_setting(cfg.get("report_repo"))
            identity_mode = config.github_identity_setting(cfg.get("github_identity"))
        except ValueError as exc:
            sys.exit(f"無效的專案設定：{exc}")
        rec = _resolve_report_draft(ws, args.id)
        meta = rec.get("meta") or {}
        comment_target = getattr(args, "comment", None)
        try:
            mode, issue_number = report._parse_submit_target(comment_target if comment_target is not None else "new")
        except ValueError as exc:
            sys.exit(str(exc))

        target_desc = (
            f"在 {target_repo}#{issue_number} 補充留言"
            if mode == "comment"
            else f"在 {target_repo} 建立新 issue"
        )
        draft_path = Path(rec["draft_path"]).resolve()
        content = draft_path.read_text(encoding="utf-8")
        title, body = report.parse_draft_markdown(content, fallback_title=rec.get("title") or "")

        print(f"目標：{target_desc}")
        print(f"草稿：{rec['id']}（{draft_path}）")
        print("---")
        print(content.rstrip("\n"))
        print("---")

        allowed_hashes = [str(meta["build_hash"])] if meta.get("build_hash") else None
        scan_ctx = report.build_context(
            ws.control_root,
            allowed_hashes=allowed_hashes,
            report_repo=target_repo,
        )
        findings = report.residual_findings(content, scan_ctx)
        if not findings:
            findings = report.residual_findings(f"{title}\n{body}", scan_ctx)
        if findings:
            print("⛔ 公開稿仍殘留敏感資訊，已拒絕送出：", file=sys.stderr)
            for item in findings:
                print(f"  - [{item.get('kind')}] {item.get('detail')}", file=sys.stderr)
            sys.exit(1)

        code = meta.get("code")
        if isinstance(code, str) and code.strip():
            try:
                existing = report.find_existing(
                    code,
                    repo=target_repo,
                    identity=identity_mode,
                    workspace=ws.control_root,
                )
            except (ValueError, report.ReportSubmitError) as exc:
                print(f"⚠️ 查詢既有 issue 失敗（略過查重）：{exc}", file=sys.stderr)
                existing = []
            if existing and mode == "new":
                print(f"找到相同錯誤碼（{code}）的既有 issue：")
                for issue in existing:
                    num = issue.get("number")
                    state_label = issue.get("state") or ""
                    print(f"  - #{num} [{state_label}] {issue.get('title') or ''} ({issue.get('url') or ''})")
                first_num = existing[0].get("number")
                if first_num is not None:
                    print(f"建議改用留言補充：agora report submit {rec['id']} --comment {first_num} --yes")

        if not getattr(args, "yes", False):
            cmd_hint = f"agora report submit {rec['id']}" + (f" --comment {issue_number}" if mode == "comment" else "") + " --yes"
            print(f"尚未送出。確認以上全文與目標無誤後，請加上 --yes 送出：{cmd_hint}")
            return

        try:
            res = report.submit(
                rec,
                target=issue_number if mode == "comment" else "new",
                repo=target_repo,
                identity=identity_mode,
                workspace=ws.control_root,
            )
        except report.ResidualSensitiveDataError as exc:
            print(f"⛔ {exc}", file=sys.stderr)
            for item in exc.findings:
                print(f"  - [{item.get('kind')}] {item.get('detail')}", file=sys.stderr)
            sys.exit(1)
        except (report.ReportSubmitError, ValueError) as exc:
            sys.exit(f"送出問題回報失敗：{exc}")

        if res.get("submitted"):
            print(f"已送出問題回報：{res.get('url') or ''}")
        else:
            reason = "未安裝 gh CLI" if res.get("reason") == "gh_not_found" else "gh 尚未登入"
            print(f"⚠️ {reason}，草稿已保留。請改用以下預填網址手動送出：")
            print(res.get("url") or "")
        return

    sys.exit(f"未知的 report 子指令：{action}")


def _flatten_list_args(values, *, split_cjk_comma: bool = False) -> List[str]:
    items: List[str] = []
    pattern = r"[,、]" if split_cjk_comma else r","
    for group in values or []:
        parts = group if isinstance(group, (list, tuple)) else [group]
        for raw in parts:
            for piece in re.split(pattern, str(raw)):
                text = piece.strip()
                if text and text not in items:
                    items.append(text)
    return items


def _parse_consent_expires(raw: str, *, now: Optional[datetime] = None) -> datetime:
    current = now if now is not None else datetime.now(timezone.utc)
    text = (raw or "").strip()
    if not text:
        raise ValueError("--expires 不能為空")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(d|day|days|天|h|hr|hrs|hour|hours|小時|m|min|mins|minute|minutes|分鐘)?", text, re.I)
    if m:
        amount = float(m.group(1))
        unit = (m.group(2) or "d").lower()
        if amount <= 0:
            raise ValueError("--expires 時間或天數必須大於 0")
        if unit in ("d", "day", "days", "天"):
            return current + timedelta(days=amount)
        if unit in ("h", "hr", "hrs", "hour", "hours", "小時"):
            return current + timedelta(hours=amount)
        return current + timedelta(minutes=amount)
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(f"無效的 --expires 格式：{raw!r}（可用天數如 7d／7，或 ISO 8601 時間）") from exc
    if dt.tzinfo is None:
        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            dt = dt.replace(hour=23, minute=59, second=59, tzinfo=local_tz)
        else:
            dt = dt.replace(tzinfo=local_tz)
    dt_utc = dt.astimezone(timezone.utc)
    if dt_utc <= current:
        raise ValueError("--expires 必須晚於目前時間")
    return dt_utc


def _format_remaining_duration(expires_at: str, *, now: Optional[datetime] = None) -> str:
    current = now if now is not None else datetime.now(timezone.utc)
    iso = expires_at[:-1] + "+00:00" if expires_at.endswith("Z") else expires_at
    delta = datetime.fromisoformat(iso).astimezone(timezone.utc) - current
    total_seconds = max(0, int(delta.total_seconds()))
    days, rem = divmod(total_seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    parts: List[str] = []
    if days:
        parts.append(f"{days} 天")
    if hours:
        parts.append(f"{hours} 小時")
    if minutes or not parts:
        parts.append(f"{minutes} 分鐘" if (minutes or total_seconds >= 60) else "不到 1 分鐘")
    return " ".join(parts)


def cmd_consent(ws: Workspace, args):
    guard_user_only("agora consent", ws)
    action = args.consent_action
    if action == "grant":
        recipients = [canonical(r) for r in _flatten_list_args(args.to, split_cjk_comma=True)]
        data_classes = _flatten_list_args(args.data_classes, split_cjk_comma=True)
        allow_paths = _flatten_list_args(args.allow, split_cjk_comma=False)
        deny_paths = _flatten_list_args(args.deny, split_cjk_comma=False)
        granted_by = (getattr(args, "by", None) or NAMES[HUMAN]).strip()
        try:
            now = datetime.now(timezone.utc)
            expires_at = _parse_consent_expires(args.expires, now=now)
            record = consent.grant(
                ws.control_root,
                recipients=recipients,
                purpose=args.purpose,
                data_classes=data_classes,
                allow_paths=allow_paths,
                deny_paths=deny_paths,
                granted_by=granted_by,
                expires_at=expires_at,
                now=now,
            )
        except ValueError as exc:
            sys.exit(f"建立外送同意紀錄失敗：{exc}")
        print(f"已建立外送同意紀錄（工作區：{record['workspace']}）。")
        print(f"效期至：{record['expires_at']}（剩餘 {_format_remaining_duration(record['expires_at'], now=now)}）")
        summary_line = consent.summary(record, now=now)
        if summary_line:
            print(summary_line)
        return

    if action == "show":
        record = consent.active(ws.control_root)
        if getattr(args, "json", False):
            print(json.dumps(record, ensure_ascii=False, indent=2))
            return
        if record is None:
            print("目前沒有有效的外送同意紀錄。")
            print(f"預設排除規則：{'、'.join(consent.DEFAULT_DENY_PATHS)}")
            print("平台審核仍可能拒絕。")
            return
        default_set = set(consent.DEFAULT_DENY_PATHS)
        extra_denies = [p for p in record["deny_paths"] if p not in default_set]
        print(f"工作區：{record['workspace']}")
        print(f"接收方：{'、'.join(record['recipients'])}")
        print(f"用途：{record['purpose']}")
        print(f"資料類別：{'、'.join(record['data_classes'])}")
        print(f"允許範圍：{'、'.join(record['allow_paths'])}")
        print(f"預設排除規則：{'、'.join(consent.DEFAULT_DENY_PATHS)}")
        if extra_denies:
            print(f"額外排除規則：{'、'.join(extra_denies)}")
        print(f"授權人：{record['granted_by']}｜授權時間：{record['granted_at']}")
        print(f"效期至：{record['expires_at']}（剩餘效期：{_format_remaining_duration(record['expires_at'])}）")
        print("提醒：平台審核仍可能拒絕；超出範圍請另行取得使用者核准。")
        return

    if action == "revoke":
        try:
            changed = consent.revoke(ws.control_root)
        except ValueError as exc:
            sys.exit(f"撤銷外送同意紀錄失敗：{exc}")
        if changed:
            print("已撤銷此工作區的外送同意紀錄。")
        else:
            print("目前沒有可撤銷的外送同意紀錄。")
        return

    sys.exit(f"未知的 consent 子指令：{action}")


def _cmd_handoff_push(ws: Workspace, args, handoff):
    guard_host_only("agora handoff push")
    if ws.root.resolve() != ws.control_root.resolve():
        sys.exit("只有主持方可用 agora handoff push（請在控制根目錄執行）。")
    thread = ws.resolve_thread(args.thread)
    with thread_lock(thread, wait=WORKER_LOCK_WAIT):
        state = load_state(thread)
        try:
            key, meta, relay, _ = load_recovery_target(ws, thread, state, getattr(args, "dispatch_id", None))
        except worktree.WorktreeError as exc:
            sys.exit(str(exc))
        if meta.get("commit_status") != "committed" or not meta.get("commit_sha"):
            sys.exit(
                f"分派 {key} 尚未提交（commit_status={meta.get('commit_status') or '未知'}），"
                "只有已 committed 的分派才能推送至 handoff。"
            )
    push_result = handoff.push_dispatch(meta)
    with thread_lock(thread, wait=WORKER_LOCK_WAIT):
        meta = worktree.load(relay) if relay else completions.read_object(Path(meta["manifest"]))
        meta["handoff_push"] = push_result
        worktree.save(meta)
        state = load_state(thread)
        latest = state.get("relay") or {}
        if latest.get("dispatch_id") == key:
            state["relay"]["handoff_push"] = push_result
            state["relay"]["updated"] = now_str()
            save_state(thread, state)
            base_relay = dict(state["relay"])
        else:
            base_relay = dict(relay or {})
        if base_relay:
            base_relay["handoff_push"] = push_result
            base_relay["updated"] = now_str()
            archive_relay(thread, base_relay)
            completions.archive(thread, "relay", base_relay, state.get("topic", ""))
    line = handoff.format_push_status(push_result, thread=thread.name, dispatch_id=key) or ""
    if push_result["status"] != "skipped":
        append_progress(thread, "handoff push", f"分派：{key}；{line}")
    if push_result["status"] in ("pushed", "already"):
        print(line)
        return
    sys.exit(line or f"handoff 推送未完成（{push_result['status']}）")


def cmd_handoff(ws: Workspace, args):
    from agoralib import handoff

    action = args.handoff_action
    if action in ("authorize", "revoke"):
        guard_user_only(f"agora handoff {action}", ws)
    if action == "setup" and (ws.root.resolve() != ws.control_root.resolve()
                              or Path.cwd().resolve() != ws.control_root.resolve()):
        sys.exit("請先切換到控制根目錄，再執行 agora handoff setup")
    try:
        if action == "setup":
            handoff.setup(ws.control_root, args.repo, args.repo_id)
        elif action == "authorize":
            handoff.authorize(ws.control_root, args.days)
        elif action == "revoke":
            handoff.revoke(ws.control_root)
        elif action == "push":
            _cmd_handoff_push(ws, args, handoff)
        else:
            handoff.status(ws.control_root)
    except handoff.HandoffError as exc:
        sys.exit(str(exc))


def cmd_export(ws: Workspace, args):
    """將討論串未讀訊息或人工摘要匯出至綁定的 GitHub issue（預設只預覽，--yes 才送出）"""
    guard_host_only("agora export")
    guard_network()
    thread = ws.resolve_thread(args.thread)
    manual = getattr(args, "message", None) is not None or getattr(args, "file", None) is not None
    manual_text = read_message(args) if manual else None

    def _load() -> dict:
        with thread_lock(thread):
            return load_state(thread)

    def _update(fn):
        with thread_lock(thread):
            fresh = load_state(thread)
            res = fn(fresh)
            save_state(thread, fresh)
            return res

    state = _load()
    participants = [NAMES[p] for p in thread_parties(state, ws.enabled()) if p in NAMES]
    if not participants:
        participants = [NAMES[p] for p in state.get("parties", {}) if p in NAMES]

    try:
        result = bridge.export_thread(
            thread_id=thread.name,
            workspace=ws.root,
            load_state_fn=_load,
            update_state_fn=_update,
            participants=participants,
            repo_arg=args.repo,
            issue_arg=args.issue,
            manual_text=manual_text,
            confirm=bool(args.yes),
            public_ok=bool(args.public_ok),
            advance_seen=bool(args.advance_seen),
            names=NAMES,
        )
    except (bridge.BridgeError, ghapp.GhAppError) as exc:
        sys.exit(str(exc))

    for warning in result.get("warnings") or []:
        print(warning, file=sys.stderr)

    mode = result["mode"]
    if mode == "preview":
        print(f"目標：{result['repo']}#{result['issue']}")
        if result.get("pending_existing"):
            print(
                f"（注意：前一次外送 delivery={result['delivery_id']} 仍為 pending；"
                "加上 --yes 時會先查證是否已發文，不重貼。）"
            )
        print("---")
        print((result.get("body") or "").rstrip("\n"))
        print("---")
        print("尚未送出。確認目標與完整內容無誤後，請加上 --yes 送出（公開 repo 另須加 --public-ok）。")
        return

    if mode == "reconciled":
        url_part = f"（{result['comment_url']}）" if result.get("comment_url") else ""
        print(
            f"偵測到先前 pending 的 delivery={result['delivery_id']} 已存在於 "
            f"{result['repo']}#{result['issue']}（留言 #{result.get('comment_id')}）{url_part}，已補記狀態，未重貼。"
        )
        return

    url_part = f"（{result['comment_url']}）" if result.get("comment_url") else ""
    print(
        f"已匯出至 {result['repo']}#{result['issue']}："
        f"delivery={result['delivery_id']}，留言 #{result.get('comment_id')}{url_part}"
    )


def cmd_import(ws: Workspace, args):
    """從綁定的 GitHub issue 匯入遠端參與者（Muse／可可）的回覆至討論串"""
    guard_host_only("agora import")
    guard_network()
    thread = ws.resolve_thread(args.thread)

    def _load() -> dict:
        with thread_lock(thread):
            return load_state(thread)

    def _update(fn):
        with thread_lock(thread):
            fresh = load_state(thread)
            res = fn(fresh)
            save_state(thread, fresh)
            return res

    def _append_msg(state: dict, speaker: str, text: str, meta: str, display_name: str) -> None:
        add_message(thread, state, speaker, text, via_cli=False, meta=meta, display_name=display_name)

    try:
        result = bridge.import_thread(
            workspace=ws.root,
            load_state_fn=_load,
            update_state_fn=_update,
            append_message_fn=_append_msg,
        )
    except (bridge.BridgeError, ghapp.GhAppError) as exc:
        sys.exit(str(exc))

    party = result["party"]
    for imp in result.get("impersonations") or []:
        url_part = f"，{imp['url']}" if imp.get("url") else ""
        print(
            f"⚠️ 忽略疑似冒充留言：comment #{imp['comment_id']}（帳號 {imp['login'] or '未知'} / "
            f"id={imp['user_id']} 帶有 {party.signature} 簽名，與設定的 user id {party.github_user_id} 不符{url_part}）",
            file=sys.stderr,
        )

    imported = result.get("imported") or []
    skipped_total = result.get("skipped_total") or 0
    skipped_reasons = result.get("skipped_reasons") or {}
    print(
        f"從 {result['repo']}#{result['issue']} 匯入 {len(imported)} 則 {party.label} 的留言，"
        f"略過 {skipped_total} 則。"
    )
    for item in imported:
        url_part = f"（{item['url']}）" if item.get("url") else ""
        print(f"  + comment #{item['comment_id']}（re: {item['delivery_id']}）{url_part}")
    if skipped_reasons:
        detail = "、".join(f"{reason} ×{count}" for reason, count in skipped_reasons.items())
        print(f"  略過原因：{detail}")


def _approval_evidence_from_arg(args) -> object:
    raw = getattr(args, "evidence", None)
    file_path = getattr(args, "evidence_file", None)
    if raw is not None and file_path is not None:
        sys.exit("--evidence 與 --evidence-file 擇一。")
    if file_path is not None:
        raw = Path(file_path).read_text(encoding="utf-8")
    if raw is None:
        return None
    text = raw.strip()
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return text


def cmd_approval(ws: Workspace, args):
    """第一批唯讀核准登錄、摘要輸出、唯讀核對與狀態查詢（不執行 Git 操作）。"""
    action = args.approval_action
    as_json = bool(getattr(args, "json", False))
    action_label = "agora approval list --all" if (action == "list" and getattr(args, "all", False)) else f"agora approval {action}"
    guard_host_only(action_label)
    if ws.root.resolve() != ws.control_root.resolve():
        sys.exit(f"只有主持方可用 {action_label}（請在控制根目錄執行）。")

    if action == "list":
        try:
            target_ws = None if getattr(args, "all", False) else ws.control_root
            items = approval.list_requests(workspace=target_ws)
        except approval.ApprovalError as exc:
            sys.exit(str(exc))
        if as_json:
            print(json.dumps(items, ensure_ascii=False, indent=2))
            return
        if not items:
            print("核准帳本目前沒有符合條件的請求紀錄。")
            return
        for item in items:
            cpart = f" | comment #{item['consumed_comment_id']}" if item.get("consumed_comment_id") else ""
            dpart = f" | 分派 {item['dispatch_id']}" if item.get("dispatch_id") else ""
            integrity = "" if item.get("integrity_ok") else " | ⚠️ 指紋異常"
            print(
                f"{item['request_id']} | {item['effective_status']} | {item['action']} | "
                f"{item['repo']}#{item['issue']} (id={item['repo_id']}){dpart}{cpart} | "
                f"效期 {item['expires_at']}{integrity}"
            )
        return

    if action == "status":
        try:
            info = approval.get_status(workspace=ws.control_root, request_id=args.request_id)
        except approval.ApprovalError as exc:
            sys.exit(str(exc))
        if as_json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return
        rec = info["request"]
        print(f"請求 ID：{info['request_id']}")
        print(f"狀態：{info['effective_status']}（帳本狀態：{info['status']}；完整性：{'正常' if info['integrity_ok'] else '異常'}）")
        print(f"目標：{rec['repo']}#{rec['issue']}（repo_id={rec['repo_id']}）｜核准人 ID：{rec['approver_id']}")
        print(f"操作：{rec['action']}｜分派：{rec.get('dispatch_id') or 'none'}")
        print(f"來源 commit / tree：{rec['source_commit']} / {rec['source_tree']}")
        print(f"目標 ref / SHA：{rec['target_ref']} @ {rec['target_sha']}")
        print(f"UTC 有效期：{rec['expires_at']}（剩餘 {info['remaining_seconds']} 秒）")
        print(f"正規化指紋：{rec['fingerprint']}")
        if rec.get("consumed_comment_id"):
            print(f"已消耗留言：#{rec['consumed_comment_id']}（於 {rec.get('consumed_at')}）")
        if rec.get("last_error"):
            print(f"最近查核訊息：{rec['last_error']}")
        print(f"查核紀錄次數：{len(rec.get('attempts') or [])}")
        return

    if action == "summary":
        try:
            info = approval.get_status(workspace=ws.control_root, request_id=args.request_id)
            text = approval.format_operator_summary(info["request"], workspace=ws.control_root)
        except approval.ApprovalError as exc:
            sys.exit(str(exc))
        print(text, end="")
        return

    if action == "verify":
        guard_network()
        try:
            rec = approval.verify_approval(
                workspace=ws.control_root,
                request_id=args.request_id,
                comment_id=getattr(args, "comment_id", None),
            )
        except approval.ApprovalError as exc:
            sys.exit(str(exc))
        if as_json:
            print(json.dumps(rec, ensure_ascii=False, indent=2))
            return
        print(
            f"核准驗證通過並已原子消耗（單次）：request_id={rec['request_id']}，"
            f"comment=#{rec['consumed_comment_id']}，時間={rec['consumed_at']}。"
        )
        print("注意：第一批僅完成唯讀核對與單次消耗登記，不會自動執行 merge、accept 或 push。")
        return

    if action == "register":
        thread_id = None
        if getattr(args, "thread", None):
            thread_id = ws.resolve_thread(args.thread).name
        evidence = _approval_evidence_from_arg(args)
        try:
            rec = approval.register_request(
                workspace=ws.control_root,
                action=args.action,
                source_commit=getattr(args, "source_commit", None),
                source_tree=getattr(args, "source_tree", None),
                target_ref=getattr(args, "target_ref", None),
                target_sha=getattr(args, "target_sha", None),
                expires_at=args.expires_at,
                rules_digest=getattr(args, "rules_digest", None),
                verification_evidence=evidence,
                dispatch_id=getattr(args, "dispatch_id", None),
                thread_id=thread_id,
                repo=getattr(args, "repo", None),
                repo_id=getattr(args, "repo_id", None),
                issue=getattr(args, "issue", None),
                approver_id=getattr(args, "approver_id", None),
                request_id=getattr(args, "request_id", None),
            )
            summary = approval.format_operator_summary(rec, workspace=ws.control_root)
        except approval.ApprovalError as exc:
            sys.exit(str(exc))

        if as_json:
            print(json.dumps({"request": rec, "summary": summary}, ensure_ascii=False, indent=2))
            return
        print(f"已登錄唯讀核准請求：{rec['request_id']}（指紋：{rec['fingerprint']}）")
        print("---")
        print(summary, end="")
        return

    sys.exit(f"未知的 approval 子指令：{action}")


def cmd_quota(ws: Workspace, args):
    if args.unblock:
        quota.main(["--unblock", canonical(args.unblock)])
        return
    workspace = ws.root if getattr(ws, "root", None) else None
    quota.main([f for f, on in (("--refresh", args.refresh), ("--json", args.json)) if on], workspace=workspace)


def core_info() -> dict:
    """回報目前執行的 Agora 核心來源資訊（供擴充套件判斷是否與更新版本相符）"""
    root_path = Path(AGORA_ROOT_DIR)
    posix_root = root_path.as_posix()
    resolved = root_path.resolve()
    home_core = (Path.home() / ".agora" / "core").resolve()

    if resolved == home_core or resolved.as_posix().lower() == home_core.as_posix().lower() or (
        ("/extensions/" in posix_root.lower() or "/extensions/" in resolved.as_posix().lower())
        and (root_path.name == "core" or resolved.name == "core")
    ):
        kind = "bundled"
    elif (root_path / ".git").exists() or (root_path / "pyproject.toml").exists():
        kind = "source"
    else:
        kind = "unknown"

    build_file = root_path / "BUILD.json"
    build_hash = None
    if build_file.is_file():
        try:
            data = json.loads(build_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                build_hash = data.get("hash")
        except (OSError, json.JSONDecodeError):
            pass

    return {
        "version": __version__,
        "root": posix_root,
        "kind": kind,
        "build": build_hash,
    }


def cmd_parties(ws: Workspace, args):
    """查看或修改此專案啟用的 AI、模型與工作分配比例"""
    if getattr(args, "tier_fallback", None) is not None:
        sys.exit("等級的備用模型（--tier-fallback）功能已取消，請改用 --tier 調整主模型。")
    split = lambda v: [canonical(p) for p in v.split(",") if p.strip()] if v else []  # noqa: E731
    enable, disable = split(args.enable), split(args.disable)
    bad = [p for p in enable + disable if p not in AI_PARTIES]
    if bad:
        sys.exit(f"未知的 AI：{bad}，可用：{list(AI_PARTIES)}")
    models_, efforts, shares_ = parse_pairs(args.model), parse_pairs(args.effort), parse_pairs(args.share)
    subagents = parse_pairs(args.subagents)
    sandboxes = parse_pairs(args.sandbox)
    tiers = parse_tier_pairs(getattr(args, "tier", None))
    if enable or disable or models_ or efforts or shares_ or subagents or sandboxes or tiers:
        guard_nested()
        try:
            settings = config.update_parties(ws.control_root, enable, disable, models_, efforts, shares_, subagents,
                                             sandboxes, tiers)
        except ValueError as e:
            sys.exit(str(e))
    else:
        settings = config.party_settings(ws.control_root)
    work = shares.recent_work(ws.root)
    if args.json:
        print(json.dumps({"workspace": str(ws.root), "parties": settings, "work": work,
                          "share_days": shares.SHARE_DAYS, "summarizer": ws.config().get("summarizer"),
                          "install": install_status(ws), "core": core_info(),
                          "usage": shares.recent_usage(ws.root, AI_PARTIES)},
                         ensure_ascii=False, indent=2))
        return
    usage = shares.recent_usage(ws.root, AI_PARTIES)
    total = sum(s["share"] for s in settings.values() if s["enabled"])
    used = sum(usage[p]["dispatch_auto"] for p, s in settings.items() if s["enabled"])
    print(f"工作區：{ws.root}")
    for p, s in settings.items():
        detail = "、".join(v for v in (s["model"], s["effort"]) if v) or "CLI 預設"
        line = f"  {'☑' if s['enabled'] else '☐'} {NAMES[p]:<12} {detail}"
        if s["enabled"]:
            # 成功自動派工件數；呼叫 token 另列為觀測值。
            target = f"{int(s['share'] / total * 100 + 0.5)}%" if total else "-"
            actual = f"{int(usage[p]['dispatch_auto'] / used * 100 + 0.5)}%" if used else "-"
            line += (f"｜分配比例 {s['share']}（自動派工件數目標 {target}，近 {shares.SHARE_DAYS:g} 天實際 {actual}）"
                     if s["share"] else "｜分配比例 0（不自動分派）")
            line += f"｜內建子代理：{'允許' if s['subagents'] else '不允許'}"
            if s.get("sandbox"):
                line += f"｜沙箱：{s['sandbox']}"
        print(line)
        levels = [f"{config.TIER_LABELS[k]} {t['model']}" + (f"、{t['effort']}" if t.get("effort") else "")
                  for k, t in s["tiers"].items() if t]
        if levels:
            print(f"      等級：{'；'.join(levels)}")
        u = usage.get(p) or {}
        if u.get("calls_7d") or u.get("dispatch_auto") or u.get("dispatch_explicit"):
            print(f"      近 {shares.SHARE_DAYS:g} 天：已觀測 {u['tokens_7d']:,} tokens"
                  + (f"（另有 {u['calls_missing_tokens']} 次呼叫缺資料）" if u["calls_missing_tokens"] else "")
                  + f"｜分派：自動 {u['dispatch_auto']}、指定 {u['dispatch_explicit']}"
                  + f"｜子代理啟動 {u['subagents_started_7d']} 次" + (f"（{u['subagents_unobserved']} 次呼叫未觀測）"
                                                                    if u["subagents_unobserved"] else ""))


def cmd_watch(ws: Workspace, args):
    """Wait for any workspace result, including results completed before this call."""
    timeout = args.timeout
    if timeout is not None and timeout < 0:
        sys.exit("--timeout 必須大於或等於 0。")
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        def emit(items):
            for item in items:
                print(completions.describe(item), flush=True)
        try:
            count, active = completions.deliver(ws.control_root, emit)
        except TimeoutError:
            count, active = 0, True  # another reporter currently owns delivery
        except (OSError, ValueError) as exc:
            sys.exit(f"無法讀寫完成回報紀錄：{exc}")
        if count:
            if active:
                print("仍有進行中的分派／討論；回報後請繼續執行 agora watch。")
            return
        if not active:
            print("目前沒有進行中的分派／討論，也沒有尚未回報的完成項目。")
            return
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            print("等待逾時，尚無新的完成項目；背景工作仍繼續。")
            sys.exit(2)
        time.sleep(0.5 if remaining is None else min(0.5, remaining))


def cmd_wait(ws: Workspace, args):
    """接上背景進行中的討論，顯示它的輸出直到結束"""
    thread = ws.resolve_thread(args.thread)
    if jobs.active(thread):
        sys.exit(jobs.follow(thread))
    job = jobs.read(thread)
    if not job:
        print("此討論串沒有背景討論紀錄。")
        return
    print(f"上一次的背景討論（{job.get('kind')}）已結束：{job.get('status')}（{job.get('finished') or job.get('updated')}）")
    if args.output and (thread / "job.log").exists():
        print((thread / "job.log").read_text(encoding="utf-8"))


def cmd_stop(ws: Workspace, args):
    """停止背景進行中的討論（已收到的回覆都已寫入逐字稿）"""
    guard_nested()
    thread = ws.resolve_thread(args.thread)
    job = jobs.active(thread)
    if not job:
        print("此討論串沒有進行中的討論。分派的工作請用 recall。")
        return
    pid = job.get("pid")
    killed = True
    if pid:
        if jobs.pid_matches(pid, job.get("pid_started")):
            jobs.kill_tree(pid)
        else:
            killed = False
            print(f"⚠️ 無法確認 PID {pid} 的程序身分（可能已結束或被重用），未強制終止程序，僅更新紀錄為已停止。", file=sys.stderr)
    jobs.update(thread, status="stopped", current=None, finished=now_str())
    (thread / ".lock").unlink(missing_ok=True)
    live_path(thread, "discussion").unlink(missing_ok=True)   # 被終止的程序來不及清掉進行中的內容
    current = job.get("current")
    note_suffix = "（未確認 PID 身分，僅更新紀錄）" if not killed else ""
    add_system_note(thread, "⏹ 已停止背景討論" + (f"（當時在等 {NAMES[current]} 回覆，未完成的回覆不寫入逐字稿）" if current else "") + note_suffix + "。")
    print("已停止。")


def activity(ws: Workspace) -> List[dict]:
    """工作區內所有進行中的討論與分派（含待恢復的中止／逾時驗證與進行中整合驗證）。"""
    items = []
    threads = sorted(p for p in ws.threads.glob("*") if (p / "state.json").exists()) if ws.threads.exists() else []
    for thread in threads:
        state = load_state(thread)
        job = jobs.active(thread)
        if job:
            live = live_path(thread, "discussion")
            items.append({"thread": thread.name, "topic": state["topic"], "type": "discussion", "kind": job.get("kind"),
                          "current": job.get("current"), "since": job.get("since"), "started": job.get("started"),
                          "pid": job.get("pid"), "live": str(live) if live.exists() else None})
        try:
            verifications = checkqueue.matching_verifications(ws.control_root, thread)
        except (OSError, TimeoutError):
            verifications = []
        finalizer = state.get("finalizer") or {}
        if finalizer.get("finalize_job"):
            relay = completions.finalize_view(thread, finalizer)
            latest = state.get("relay") or {}
            if relay["status"] not in RELAY_ACTIVE and latest.get("job_id") != relay["job_id"] and relay_alive(latest):
                relay = latest
        else:
            relay = finalizer if jobs.alive(finalizer) else state.get("relay") or {}
        if relay.get("status") in RELAY_ACTIVE:
            if relay_alive(relay):
                live = live_path(thread, "work")
                relay_verifications = [v for v in verifications if v.get("kind") != "merge"]
                live_priority = (
                    "urgent" if any(v.get("priority") == "urgent" for v in relay_verifications)
                    else checkqueue.record_priority(relay)
                )
                items.append({"thread": thread.name, "topic": state["topic"], "type": "relay",
                              "worker": relay.get("worker"), "status": relay["status"], "rounds": relay.get("rounds", 0),
                              "waiting_until": relay.get("waiting_until"), "started": relay.get("started"),
                              "pid": relay.get("pid"), "live": str(live) if live.exists() else None,
                              "denied": len(relay.get("denied") or []), "denied_summary": denial_summary(relay),
                              "priority": live_priority,
                              "active_verifications": relay_verifications,
                              **({"job_id": relay["job_id"], "finalize": True} if relay.get("finalize_job") else {}),
                              **relay_model_fields(relay)})
            elif not relay.get("finalize_job"):
                update_relay(thread, status="interrupted")
        elif (relay.get("status") in checkqueue.RELAY_INTERRUPTED_STATUSES
                or relay.get("finalize_job") and relay.get("status") == "interrupted"):
            rec_cmd = relay.get("recovery_command") or _default_recovery_command(thread, relay)
            items.append({"thread": thread.name, "topic": state["topic"], "type": "check_interrupted",
                          "worker": relay.get("worker"), "status": relay["status"],
                          "rounds": relay.get("rounds", 0), "updated": relay.get("updated"),
                          "error": relay.get("error"), "recovery_command": rec_cmd,
                          **({"job_id": relay["job_id"], "finalize": True} if relay.get("finalize_job") else {}),
                          **relay_model_fields(relay)})
        integration_checks = merge.integration_checks_in_progress(thread, state.get("relay") or {})
        merge_jobs = merge.merge_jobs_in_thread(thread, state.get("relay") or {})
        merge_queue_by_batch = {v.get("batch_id"): v for v in verifications if v.get("kind") == "merge"}
        handled_merge_dispatches = set()
        for dispatch_id, mjob in merge_jobs.items():
            raw_status = mjob.get("status")
            if raw_status not in merge.MERGE_ACTIVE:
                continue
            handled_merge_dispatches.add(dispatch_id)
            alive_m, reason_code = merge.merge_job_liveness_status(mjob)
            progress = integration_checks.get(dispatch_id) or {}
            batch_id = mjob.get("batch_id") or progress.get("batch_id")
            queued_entry = merge_queue_by_batch.get(batch_id) if batch_id else None
            merge_priority = (
                (queued_entry or {}).get("priority")
                or mjob.get("priority")
                or progress.get("priority")
                or "normal"
            )
            started_at = mjob.get("accepted_at") or mjob.get("requested_at") or progress.get("started_at")
            if alive_m is False:
                merge_status = "interrupted"
                interrupted = True
                queue_position = None
            elif alive_m is None:
                merge_status = "unknown"
                interrupted = False
                queue_position = None
            elif reason_code == "starting_grace":
                merge_status = "starting"
                interrupted = False
                queue_position = None
            elif queued_entry is not None and "elapsed_seconds" not in queued_entry:
                merge_status = "queued"
                interrupted = False
                queue_position = queued_entry.get("queue_position")
            else:
                merge_status = raw_status
                interrupted = False
                queue_position = None
            item = {
                "thread": thread.name,
                "topic": state["topic"],
                "type": "merge_worker",
                "dispatch_id": dispatch_id,
                "job_id": mjob.get("job_id"),
                "batch_id": batch_id,
                "host": mjob.get("host"),
                "pid": mjob.get("pid"),
                "pid_started": mjob.get("pid_started"),
                "detach_method": mjob.get("detach_method"),
                "started_at": started_at,
                "priority": merge_priority,
                "status": merge_status,
                "phase": raw_status,
                "check_interrupted": interrupted,
                "queue_position": queue_position,
                "recovery_command": merge._default_merge_recovery_command(thread, dispatch_id, mjob) if interrupted else None,
            }
            if queued_entry is not None:
                item["verification"] = queued_entry
            items.append(item)
        for dispatch_id, progress in integration_checks.items():
            if dispatch_id in handled_merge_dispatches:
                continue
            interrupted = merge.integration_check_liveness(progress) is False
            queued_entry = merge_queue_by_batch.get(progress.get("batch_id"))
            merge_priority = (
                (queued_entry or {}).get("priority")
                or progress.get("priority")
                or "normal"
            )
            if interrupted:
                merge_status = "interrupted"
                queue_position = None
            elif queued_entry is not None and "elapsed_seconds" not in queued_entry:
                merge_status = "queued"
                queue_position = queued_entry.get("queue_position")
            else:
                merge_status = "checking"
                queue_position = None
            item = {
                "thread": thread.name,
                "topic": state["topic"],
                "type": "merge_check",
                "dispatch_id": dispatch_id,
                "batch_id": progress.get("batch_id"),
                "host": progress.get("host"),
                "pid": progress.get("pid"),
                "pid_started": progress.get("pid_started"),
                "started_at": progress.get("started_at"),
                "priority": merge_priority,
                "status": merge_status,
                "check_interrupted": interrupted,
                "queue_position": queue_position,
            }
            if queued_entry is not None:
                item["verification"] = queued_entry
            items.append(item)
    try:
        m_status = machine.get_status()
    except machine.MachineAdmissionError:
        m_status = None
    if m_status:
        if m_status.get("held") and m_status.get("holder"):
            items.append({"type": "machine_holder", "machine_id": m_status["machine_id"], **m_status["holder"]})
        for w in m_status.get("waiters") or []:
            items.append({"type": "machine_waiter", "machine_id": m_status["machine_id"], **w})
    return items


def blocked_relays(ws: Workspace) -> List[dict]:
    """因帳務或權限問題停下、需要人工處理的分派"""
    out = []
    for thread in sorted(ws.threads.glob("*")) if ws.threads.exists() else []:
        if (thread / "state.json").exists():
            state = load_state(thread)
            relay = state.get("relay") or {}
            if relay.get("status") == "blocked":
                out.append({"thread": thread.name, "topic": state["topic"], "worker": relay["worker"],
                            "reason": relay.get("blocked_reason"), "updated": relay.get("updated")})
    return out


def cmd_route(ws: Workspace, args):
    """對話框所在的 AI 該怎麼處理使用者這則訊息（依此專案勾選的 AI，見 routing.py）；
    給 hook 沒有執行時（例如 Codex 還沒信任專案 hook）用"""
    me, enabled = canonical(args.me), ws.enabled()
    cfg_path = ws.config_path()
    text = routing.instruction(me, enabled, config.shares(ws.control_root))
    if args.json:
        print(json.dumps({"me": me, "enabled": enabled, "instruction": text,
                          "workspace": str(ws.root), "config": str(cfg_path)}, ensure_ascii=False))
    else:
        print(text)
        print(f"設定檔：{cfg_path}")


def cmd_activity(ws: Workspace, args):
    items = activity(ws)
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return
    blocked = blocked_relays(ws)
    if not items and not blocked:
        print("目前沒有進行中的討論或分派。")
    for it in blocked:
        print(f"⛔ {it['thread']}｜{it['topic']}｜需要人工處理：{NAMES[it['worker']]} {it['reason']}（{it['updated']}）")
    for it in items:
        if it["type"] == "discussion":
            who = f"等待 {NAMES[it['current']]} 回覆（{int((time.time() - it['since']) / 60)} 分鐘）" \
                if it.get("current") and it.get("since") else "啟動中"
            print(f"💬 {it['thread']}｜{it['topic']}｜{it['kind']}｜{who}")
        elif it["type"] == "check_interrupted":
            label = checkqueue.relay_interruption_label(it) or it.get("error") or it["status"]
            worker_name = NAMES.get(it.get("worker"), it.get("worker") or "")
            rec_cmd = it.get("recovery_command")
            print(f"⏸ {it['thread']}｜{it['topic']}｜{worker_name}｜{label}"
                  + (f"｜恢復：{rec_cmd}" if rec_cmd else ""))
        elif it["type"] == "merge_worker":
            if it.get("check_interrupted"):
                rec_cmd = it.get("recovery_command") or f'agora merge "{it["thread"]}" --dispatch-id {it["dispatch_id"]}'
                print(f"⚠️ {it['thread']}｜{it['topic']}｜合併背景 worker 已中斷（未完成），請重跑：{rec_cmd}")
            elif it.get("status") == "unknown":
                print(f"❓ {it['thread']}｜{it['topic']}｜合併背景 worker 身分未知（分派 {it['dispatch_id']}、PID {it.get('pid') or '未知'}），"
                      f'請用 agora status "{it["thread"]}" 查看')
            elif it.get("status") == "queued":
                details = checkqueue.integration_progress_details(
                    {"batch_id": it.get("batch_id") or it["job_id"], "pid": it.get("pid"),
                     "started_at": it.get("started_at") or "", "priority": it.get("priority") or "normal"},
                    it.get("verification"),
                )
                urgent = "【急件】" if it.get("priority") == "urgent" else ""
                pos = it.get("queue_position")
                pos_str = f"（第 {pos} 位）" if isinstance(pos, int) and pos > 0 else ""
                print(f"⏳ {urgent}{it['thread']}｜{it['topic']}｜整合驗證排隊中{pos_str}（分派 {it['dispatch_id']}、{details}）")
            else:
                phase_label = {
                    "starting": "合併 worker 啟動中",
                    "merging": "合併作業進行中",
                    "checking": "整合驗證進行中",
                    "cleaning": "合併後清理中",
                }.get(it.get("status"), "合併作業進行中")
                details = checkqueue.integration_progress_details(
                    {"batch_id": it.get("batch_id") or it["job_id"], "pid": it.get("pid"),
                     "started_at": it.get("started_at") or "", "priority": it.get("priority") or "normal"},
                    it.get("verification"),
                )
                urgent = "【急件】" if it.get("priority") == "urgent" else ""
                print(f"🔀 {urgent}{it['thread']}｜{it['topic']}｜{phase_label}（分派 {it['dispatch_id']}、{details}）")
        elif it["type"] == "merge_check":
            if it.get("check_interrupted"):
                print(f"⚠️ {it['thread']}｜{it['topic']}｜整合驗證程序已中斷（未完成），請重跑：agora merge {it['thread']} --dispatch-id {it['dispatch_id']}")
            elif it.get("status") == "queued":
                details = checkqueue.integration_progress_details(it, it.get("verification"))
                urgent = "【急件】" if it.get("priority") == "urgent" else ""
                pos = it.get("queue_position")
                pos_str = f"（第 {pos} 位）" if isinstance(pos, int) and pos > 0 else ""
                print(f"⏳ {urgent}{it['thread']}｜{it['topic']}｜整合驗證排隊中{pos_str}（分派 {it['dispatch_id']}、{details}）")
            else:
                details = checkqueue.integration_progress_details(it, it.get("verification"))
                urgent = "【急件】" if it.get("priority") == "urgent" else ""
                print(f"🔍 {urgent}{it['thread']}｜{it['topic']}｜整合驗證進行中（分派 {it['dispatch_id']}、{details}）")
        elif it["type"] == "machine_holder":
            elapsed = machine.format_duration(it["elapsed_seconds"]) if it.get("elapsed_seconds") is not None else "未知"
            print(f"🔒 機器准入持有者｜{it['source']}｜類別 {it['class']}｜PID {it.get('pid') or '未知'}（{it.get('pid_status', '未知')}）｜已執行 {elapsed}")
        elif it["type"] == "machine_waiter":
            waited = machine.format_duration(it["waited_seconds"]) if it.get("waited_seconds") is not None else "未知"
            print(f"⏳ 機器准入排隊第 {it['position']} 位｜{it['source']}｜類別 {it['class']}｜PID {it.get('pid') or '未知'}（{it.get('pid_status', '未知')}）｜已等 {waited}")
        else:
            wait = f"，等到 {quota.fmt_time(it['waiting_until'])}" if it.get("waiting_until") else ""
            urgent = "【急件】" if (it.get("priority") == "urgent" or checkqueue.record_priority(it) == "urgent") else ""
            verif_parts = [checkqueue.activity_summary(v) for v in (it.get("active_verifications") or [])]
            verif_str = f"｜{'、'.join(verif_parts)}" if verif_parts else ""
            label = f"finalize {it['job_id']}" if it.get("finalize") else f"{NAMES[it['worker']]} 接手"
            print(f"🛠 {urgent}{it['thread']}｜{it['topic']}｜{label} {it['status']}{wait}｜已跑 {it['rounds']} 輪"
                  + verif_str
                  + (f"｜⚠️ {it['denied_summary']}" if it.get("denied_summary") else ""))


def cmd_timeline(ws: Workspace, args):
    """列出分派各步驟的開始時間、耗時、偏慢／異常標記與證據來源。"""
    thread = ws.resolve_thread(args.thread)
    data = timeline.build_timeline(ws.control_root, thread, dispatch_id=getattr(args, "dispatch_id", None))
    if getattr(args, "json", False):
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    print(timeline.format_timeline(data))


def cmd_keep(ws: Workspace, args):
    """標記討論串為保留（prune 不會清理），--off 取消"""
    thread = ws.resolve_thread(args.thread)
    with thread_lock(thread):
        state = load_state(thread)
        state["keep"] = not args.off
        save_state(thread, state)
    print(f"{'已取消保留' if args.off else '已標記保留'}：{thread.name}（{state['topic']}）")


def cmd_prune(ws: Workspace, args):
    """清理不再需要的討論串（預設只列出，--yes 才刪除）；--merged 只清已合併分派資源、不刪討論串"""
    if getattr(args, "merged", False):
        return merge.cmd_prune_merged(ws, args)
    if getattr(args, "delete_branch", False):
        sys.exit("--delete-branch 必須搭配 --merged 使用。")
    if args.thread:
        threads, days = [ws.resolve_thread(t) for t in args.thread], None
    else:
        threads = sorted(p for p in ws.threads.glob("*") if (p / "state.json").exists()) if ws.threads.exists() else []
        days = args.days
    candidates, kept = prune.scan(threads, days)
    result = {"candidates": candidates, "kept": kept, "deleted": [], "errors": [], "dry_run": not args.yes}
    if args.yes:
        if not args.keep_sessions and any(s.get("party") == "codex" and s.get("id")
                                          for info in candidates for s in info["sessions"]):
            guard_network()  # Session deletion starts the Codex CLI, before any thread is deleted.
        guard_nested()
        for info in candidates:
            out = prune.delete_thread(ws.threads / info["id"], info, not args.keep_sessions)
            result["deleted"].append({**info, "removed": out["done"]})
            result["errors"] += out["errors"]
        prune.compact_work_log(ws.root, shares.SHARE_DAYS)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    def describe(info):
        sessions = "、".join(sorted({NAMES[s["party"]] for s in info["sessions"]})) or "無"
        return (f"{info['id']}｜{info['topic']}｜{info['messages']} 則｜閒置 {info['idle_days']:g} 天｜"
                f"{info['bytes'] / 1024:.0f} KB｜AI 對話紀錄：{sessions}")
    scope = "指定的討論串" if args.thread else f"超過 {args.days:g} 天沒有活動的討論串"
    if not candidates:
        print(f"沒有可清理的討論串（條件：{scope}、未標記保留、沒有未完成的分派、未在使用中）。")
    elif args.yes:
        print(f"已刪除 {len(candidates)} 個討論串：")
        for info in result["deleted"]:
            print(f"  • {describe(info)}")
            for line in info["removed"]:
                print(f"      - {line}")
    else:
        print(f"以下 {len(candidates)} 個討論串可以清理（{scope}）：")
        for info in candidates:
            print(f"  • {describe(info)}")
        extra = "" if args.keep_sessions else "，並刪除 Agora 為它們在各 CLI 開的對話紀錄"
        print(f"\n確認後加上 --yes 刪除{extra}。要留下某一串可先執行 agora keep <id>。")
    for e in result["errors"]:
        print(f"⚠️ {e}")
    if kept and args.verbose:
        print("\n保留：")
        for info in kept:
            print(f"  • {info['id']}｜{info['topic']}｜{info['reason']}")
    elif kept:
        print(f"（另有 {len(kept)} 個討論串保留，加 --verbose 查看原因）")


def cmd_models(ws: Workspace, args):
    """各 AI 可選的模型與推理強度"""
    if sandbox.network_restricted():
        if args.refresh:
            guard_network()
        data = models.read_cache()
        if not data:
            guard_network()
    else:
        data = models.catalog(refresh=args.refresh)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    for p in AI_PARTIES:
        c = data.get(p) or {}
        default = "、".join(v for v in (c.get("default") or {}).values() if v) or "未知"
        print(f"{NAMES[p]}（預設：{default}）")
        for m in c.get("models", []):
            print(f"  {m['id']:<28} {m['label']}")
        if c.get("efforts"):
            print(f"  推理強度：{' / '.join(c['efforts'])}")
        if c.get("error"):
            print(f"  ⚠️ {c['error']}")


def _normalized(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").strip().split("\n"))


def write_if_changed(path: Path, text: str) -> bool:
    """內容有實質變化才寫入（換行字元、行尾空白不算），寫入時沿用檔案原本的換行字元；回傳是否寫入"""
    try:
        old = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        old = None
    if old is not None and _normalized(old) == _normalized(text):
        return False
    text = text.replace("\r\n", "\n")
    if old is not None and "\r\n" in old:
        text = text.replace("\n", "\r\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return True


def _merge_json(path: Path, update) -> bool:
    """讀出 JSON、交給 update 修改，有變化才寫回；回傳是否寫入"""
    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            sys.exit(f"{path} 不是合法的 JSON，請先修正。")
    before = json.dumps(data, sort_keys=True)
    update(data)
    if path.exists() and json.dumps(data, sort_keys=True) == before:
        return False
    return write_if_changed(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


SKILL_ROOT = "D:/github/agora"   # skills 範本裡的 Agora 位置，install 時換成實際位置或 agora 指令


# skills 範本資料夾 → 安裝位置。.agents/skills 由 Antigravity 與 Codex 共用（Codex 0.164 也會讀這個目錄），
# 所以那份 skill 不寫死身分，身分由 hook 的【Agora 勾選】指示說明（routing.py）
SKILL_DIRS = (("claude", Path(".claude") / "skills"), ("agents", Path(".agents") / "skills"))
SKILL_LABELS = {"claude": "Claude Code", "agents": "Antigravity／Codex 共用"}


HOOK_LAUNCHER_REL = ".agora/hook.py"
LEGACY_CODEX_HOOK_CODE = (
    "import os,pathlib,runpy;"
    "c=pathlib.Path.cwd().resolve();"
    "e=os.getenv('AGORA_CONTROL_ROOT');"
    "ds=([pathlib.Path(e)] if e else [])+[c,*c.parents];"
    "f=next((d/'.agora/hook.py' for d in ds if (d/'.agora/hook.py').is_file()),None);"
    "f and runpy.run_path(str(f),run_name='__main__')"
)
LEGACY_CODEX_HOOK_CMD = f'python -c "{LEGACY_CODEX_HOOK_CODE}"'
LEGACY_AGY_HOOK_CODE = (
    "(P:=__import__(bytes((112,97,116,104,108,105,98)).decode()).Path,"
    "I:=__import__(bytes((105,116,101,114,116,111,111,108,115)).decode()),"
    "C:=P.cwd().resolve(),"
    "E:=__import__(bytes((111,115)).decode()).getenv("
    "bytes((65,71,79,82,65,95,67,79,78,84,82,79,76,95,82,79,79,84)).decode()),"
    "list(map(__import__(bytes((114,117,110,112,121)).decode()).run_path,"
    "map(str,I.islice(filter(P.is_file,map("
    "__import__(bytes((111,112,101,114,97,116,111,114)).decode()).truediv,"
    "tuple(map(P,filter(None,(E,))))+(C,)+tuple(C.parents),"
    "I.repeat(bytes((46,97,103,111,114,97,47,104,111,111,107,46,112,121)).decode()))),1)),"
    "I.repeat(None),I.repeat(bytes((95,95,109,97,105,110,95,95)).decode()))))"
)
LEGACY_AGY_HOOK_CMD = f"python -c {LEGACY_AGY_HOOK_CODE}"
# Codex 的 .codex/hooks.json 可能納入版控且透過 shell 執行：
# 固定呼叫使用者層 ~/.agora/hook_runner.py（或 ~/.agora/core/agoralib/quota_hook.py），
# 絕不執行任意工作區 .agora/hook.py；找不到或工作區未信任時以 exit 0 靜默略過
CODEX_HOOK_CODE = (
    "import pathlib,runpy;"
    "a=pathlib.Path.home()/'.agora';"
    "f=next((p for p in (a/'hook_runner.py',a/'core/agoralib/quota_hook.py') if p.is_file()),None);"
    "f and runpy.run_path(str(f),run_name='__main__')"
)
CODEX_HOOK_CMD = f'python -I -c "{CODEX_HOOK_CODE}"'
# Antigravity 的 .agents/hooks.json 可能納入版控，且執行 hook 時不處理引號（直接依空白切參數）：
# 指令不含任何引號與參數內空白，固定呼叫使用者層 ~/.agora/hook_runner.py（或 ~/.agora/core/agoralib/quota_hook.py），
# 絕不執行任意工作區 .agora/hook.py；找不到或工作區未信任時以 exit 0 靜默略過
AGY_HOOK_CODE = (
    "(P:=__import__(bytes((112,97,116,104,108,105,98)).decode()).Path,"
    "I:=__import__(bytes((105,116,101,114,116,111,111,108,115)).decode()),"
    "A:=P.home()/bytes((46,97,103,111,114,97)).decode(),"
    "list(map(__import__(bytes((114,117,110,112,121)).decode()).run_path,"
    "map(str,I.islice(filter(P.is_file,"
    "(A/bytes((104,111,111,107,95,114,117,110,110,101,114,46,112,121)).decode(),"
    "A/bytes((99,111,114,101,47,97,103,111,114,97,108,105,98,47,113,117,111,116,97,95,104,111,111,107,46,112,121)).decode())),"
    "1)),I.repeat(None),I.repeat(bytes((95,95,109,97,105,110,95,95)).decode()))))"
)
AGY_HOOK_CMD = f"python -I -c {AGY_HOOK_CODE}"
HOOK_LAUNCHER_ROOT = re.compile(r'^AGORA_ROOT\s*=\s*Path\((.+)\)\s*$', re.M)
HOOK_ROOT = re.compile(
    r"^\s*(?:\S+[/\\])?python(?:\d+(?:\.\d+)*|\.exe)?\s+(?!-)(?:-I\s+)?\"?(.+?)(?:[/\\]agoralib[/\\](?:quota_hook|quota_~\d+)\.py|[/\\]agora\.py\b)",
    re.I,
)
AGORA_HOOK_CMD = re.compile(
    r"(?:\.agora[/\\]hook\.py|agoralib[/\\]quota_~\d+\.py|quota_hook\.py|(?:^|[\s\"'/\\])agora\.py\b|\bagora\s+_hook\b)",
    re.I,
)


def render_hook_launcher(root: Path) -> str:
    """工作區 .agora/hook.py 啟動器：放在受 git 忽略的 .agora/ 裡記錄本機 Agora 路徑，
    讓可能受版控的 .codex/hooks.json 與 .agents/hooks.json 維持跨機器一致且不含本機路徑"""
    return (
        "# Generated by agora install; machine-local launcher (ignored under .agora/).\n"
        "import runpy\n"
        "import sys\n"
        "from pathlib import Path\n"
        "\n"
        f"AGORA_ROOT = Path({json.dumps(root.as_posix(), ensure_ascii=False)})\n"
        "HOOK = AGORA_ROOT / 'agoralib' / 'quota_hook.py'\n"
        "if not HOOK.is_file():\n"
        "    sys.exit(0)\n"
        "sys.argv[0] = str(HOOK)\n"
        "runpy.run_path(str(HOOK), run_name='__main__')\n"
    )


def launcher_root(ws: Workspace) -> Optional[Path]:
    """讀取工作區 .agora/hook.py 指向的 Agora 根目錄；檔案不存在或格式不符時回傳 None"""
    path = ws.root / HOOK_LAUNCHER_REL
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    m = HOOK_LAUNCHER_ROOT.search(text)
    if not m:
        return None
    try:
        raw = json.loads(m.group(1))
    except json.JSONDecodeError:
        return None
    return Path(raw) if isinstance(raw, str) and raw else None


def _is_agora_hook_command(command: str) -> bool:
    return bool(
        isinstance(command, str)
        and (
            command.startswith((
                f"{CODEX_HOOK_CMD} ",
                f"{AGY_HOOK_CMD} ",
                f"{LEGACY_CODEX_HOOK_CMD} ",
                f"{LEGACY_AGY_HOOK_CMD} ",
            ))
            or AGORA_HOOK_CMD.search(command)
        )
    )


def _is_agora_hook_group(group) -> bool:
    return any(_is_agora_hook_command(cmd) for cmd in _all_commands(group))


def install_plan(workspace: Optional[Path] = None) -> dict:
    """install 要寫入的指令：
    - hook（Codex）與 agy_hook（Antigravity）：寫進可能納入版控的 .codex/hooks.json、.agents/hooks.json，
      使用跨機器一致的單行指令，沿 AGORA_CONTROL_ROOT／cwd／上層目錄尋找 .agora/hook.py，找不到時 exit 0 靜默略過。
    - claude_hook（Claude Code）：寫進個人設定 .claude/settings.local.json（不進 git），維持絕對路徑，不依賴工作目錄。
    - cmd（skills 與權限）：PATH 上有 agora 就固定寫 agora；PATH 上沒有時才寫完整路徑"""
    root = AGORA_ROOT_DIR
    legacy = f"python {quote_path(root.as_posix() + '/agora.py')}"
    hook_file = root / "agoralib" / "quota_hook.py"
    return {"root": root, "legacy": legacy,
            "hook": CODEX_HOOK_CMD,
            "agy_hook": AGY_HOOK_CMD,
            "claude_hook": f"python {quote_path(hook_file.as_posix())}",
            "cmd": "agora" if agora_cmd() == "agora" or find_agora(workspace=workspace) else legacy}


def plan_for_root(plan: dict, root: Path) -> dict:
    """同一份範本（目前核心的 skills），但指令、Claude hook 與啟動器路徑換成另一個 Agora 位置：
    用來判斷「另一份 Agora 安裝的內容」是不是只差位置（例如面板用 ~/.agora/core、終端機用 pip -e 的 repo）"""
    hook_file = root / "agoralib" / "quota_hook.py"
    legacy = f"python {quote_path(root.as_posix() + '/agora.py')}"
    return {**plan, "root": root, "template_root": plan.get("template_root", plan["root"]), "legacy": legacy,
            "hook": CODEX_HOOK_CMD, "agy_hook": AGY_HOOK_CMD,
            "claude_hook": f"python {quote_path(hook_file.as_posix())}",
            "cmd": plan["cmd"] if plan["cmd"] == "agora" else legacy}


def _all_commands(data) -> List[str]:
    """設定檔（已解析的 JSON）裡所有 "command" 字串，不論巢狀結構"""
    if isinstance(data, dict):
        return [v for k, v in data.items() if k == "command" and isinstance(v, str)] \
            + [c for v in data.values() for c in _all_commands(v)]
    if isinstance(data, list):
        return [c for v in data for c in _all_commands(v)]
    return []


def installed_roots(ws: Workspace) -> List[Path]:
    """工作區的 hook 由哪些 Agora 位置安裝（.agora/hook.py 或舊版 hook 指令裡的位置，依出現順序、不重複）；
    設定檔損壞（不是合法 JSON）時略過該檔（_hook_commands），不中斷狀態查詢"""
    roots: List[Path] = []
    lr = launcher_root(ws)
    if lr is not None:
        roots.append(lr)
    for path in (ws.root / ".claude" / "settings.local.json", ws.root / ".codex" / "hooks.json",
                 ws.root / ".agents" / "hooks.json"):
        for command in _hook_commands(path, _all_commands):
            m = HOOK_ROOT.search(command)
            if m and not any(same_root(Path(m.group(1)), r) for r in roots):
                roots.append(Path(m.group(1)))
    return roots


def same_root(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except OSError:
        return a.as_posix().lower() == b.as_posix().lower()


AGENTS_BEGIN, AGENTS_END = "<!-- agora:begin -->", "<!-- agora:end -->"


def legacy_agents_section(root: Path, owned: bool = False) -> Tuple[str, Optional[str]]:
    """0.2.17 以前 install 寫進 AGENTS.md 的 Agora 區段。AGENTS.md 常由其他工具管理（例如整檔覆寫的模組），
    會互相覆寫，所以 Agora 不再寫它，Codex 改讀 .agents/skills 的共用 skill 與 .codex/hooks.json。
    回傳 (狀態, 移除區段後的內容)：none 沒有區段；section 有一組完整的區段；
    broken 標記殘缺、重複或順序錯（不動，要人工處理）。
    區段外的位元組不動：只切除起訖標記與其中內容。唯一例外是 owned（install_writes 的雜湊證明整份檔案仍是舊版 Agora
    寫入的那一份），而且是舊版 install 的檔尾格式（`內容.rstrip() + 兩個換行 + 區段 + 一個換行`，全檔同一種換行）：
    這時分隔換行與結尾換行確定是 Agora 加的，一併移除，剩下「內容＋一個換行」。格式相符本身不算來源證明。
    （舊版 install 對全文 rstrip 過，移除後不保證還原成寫入前的原始位元組。）"""
    path = root / "AGENTS.md"
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return "none", None
    begins, ends = text.count(AGENTS_BEGIN), text.count(AGENTS_END)
    if not begins and not ends:
        return "none", None
    start, end = text.find(AGENTS_BEGIN), text.find(AGENTS_END)
    if begins != 1 or ends != 1 or end < start:
        return "broken", None
    before, after = text[:start], text[end + len(AGENTS_END):]
    eol = "\r\n" if "\r\n" in text else "\n"
    uniform = eol == "\n" or "\n" not in text.replace("\r\n", "")
    content = before[:-2 * len(eol)] if before.endswith(eol * 2) else ""
    if owned and uniform and after in ("", eol) and content and not content[-1].isspace():
        return "section", content + eol
    return "section", before + after


def render_template(plan: dict, *parts: str) -> str:
    """skills 範本換成實際的指令與位置"""
    content = (plan.get("template_root", plan["root"]) / "skills" / Path(*parts)).read_text(encoding="utf-8")
    # One pass: a worktree command may itself contain SKILL_ROOT as its prefix.
    command = f"python {SKILL_ROOT}/agora.py"
    return re.sub(re.escape(command) + "|" + re.escape(SKILL_ROOT),
                  lambda match: plan["cmd"] if match.group() == command else plan["root"].as_posix(), content)


def _hook_commands(path: Path, collect) -> List[str]:
    try:
        return collect(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return []


def install_status(ws: Workspace) -> dict:
    """此工作區的安裝狀態：三方需要的 skills、hook 是否存在、是否為目前版本；AGENTS.md 還有舊的 Agora 區段算需要更新，
    標記殘缺時另列在 manual（install 不會動它，要人工處理）。
    不論是否勾選都要裝：使用者可能在沒被勾選的 AI 對話框下指令，由它轉達給被勾選的 AI（見 routing.py）。
    只有 .agora/config.json（例如在面板調整過設定）不算安裝。"""
    plan = install_plan(ws.root)
    roots = installed_roots(ws)
    others = [r for r in roots if not same_root(r, plan["root"])]
    # 另一份 Agora（不同位置）安裝的：用目前的範本、換成它的位置來比對；內容一致只算「安裝來源不同」，不算舊版。
    # 那份 Agora 已不存在（搬移或刪除）時 hook 無法執行，不能算已安裝
    alive = [r for r in others if (r / "agoralib" / "quota_hook.py").is_file()]
    plans = [plan] + [plan_for_root(plan, r) for r in alive]
    missing, outdated, checked, manual = [], [], [], []
    via_other = []   # 只有換成安裝來源的位置才相符的項目
    for r in others:
        if r not in alive:
            outdated.append(f"hook 指向已不存在的 Agora（{r.as_posix()}），install 會改回目前的位置")

    def check(label: str, present: bool, current):
        """current 是 plan → bool：依目前核心或安裝來源的位置，內容是否為目前版本"""
        checked.append(label)
        if not present:
            missing.append(label)
        elif not current(plans[0]):
            if any(current(pl) for pl in plans[1:]):
                via_other.append(label)
            else:
                outdated.append(label)

    for agent, rel in SKILL_DIRS:
        for skill in ("agora", "relay"):
            path = ws.root / rel / skill / "SKILL.md"
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            check(f"{SKILL_LABELS[agent]} skill「{skill}」", path.exists(),
                  lambda pl, text=text, agent=agent, skill=skill:
                  _normalized(text) == _normalized(render_template(pl, agent, skill, "SKILL.md")))
    legacy, _ = legacy_agents_section(ws.root)
    if legacy == "section":
        outdated.append("AGENTS.md 裡舊的 Agora 段落（install 會移除）")
    elif legacy == "broken":
        outdated.append("AGENTS.md 的 Agora 標記不完整（需手動處理）")
        manual.append("AGENTS.md 的 <!-- agora:begin --> / <!-- agora:end --> 標記殘缺、重複或順序錯，install 不會修改；"
                      "請手動移除 Agora 的內容與標記")
    codex_cmds = _hook_commands(ws.root / ".codex" / "hooks.json", lambda d: [
        h.get("command", "") for g in ((d.get("hooks") or {}).get("UserPromptSubmit") or []) for h in g.get("hooks", [])])
    check("Codex hook", any(_is_agora_hook_command(c) for c in codex_cmds),
          lambda pl, commands=codex_cmds: f"{pl['hook']} codex-prompt" in commands)
    claude_cmds = _hook_commands(ws.root / ".claude" / "settings.local.json", lambda d: [
        h.get("command", "") for groups in (d.get("hooks") or {}).values() for g in groups for h in g.get("hooks", [])])
    check("Claude 額度 hook", any(_is_agora_hook_command(c) for c in claude_cmds),
          lambda pl, commands=claude_cmds: f"{pl['claude_hook']} claude-prompt" in commands and f"{pl['claude_hook']} claude-tool" in commands)
    agy_cmds = _hook_commands(ws.root / ".agents" / "hooks.json", lambda d: [
        h.get("command", "") for h in ((d.get("agora-quota") or {}).get("PreInvocation") or [])])
    check("Antigravity 額度 hook", any(_is_agora_hook_command(c) for c in agy_cmds),
          lambda pl, commands=agy_cmds: f"{pl['agy_hook']} agy-pre" in commands)
    matchers = _hook_commands(ws.root / ".agents" / "hooks.json", lambda d: [
        (g.get("matcher"), h.get("command", "")) for g in ((d.get("agora-subagents") or {}).get("PreToolUse") or [])
        for h in g.get("hooks", [])])
    check("Antigravity 子代理開關 hook", bool(matchers),
          lambda pl: sorted(matchers) == sorted((t, f"{pl['agy_hook']} agy-tool") for t in AGY_SUBAGENT_TOOLS))
    launcher_path = ws.root / HOOK_LAUNCHER_REL
    launcher_text = launcher_path.read_text(encoding="utf-8") if launcher_path.exists() else ""
    has_legacy_hook = any(
        _is_agora_hook_command(c) and not c.startswith((f"{CODEX_HOOK_CMD} ", f"{AGY_HOOK_CMD} "))
        for c in (*codex_cmds, *agy_cmds, *(cmd for _, cmd in matchers))
    )
    if launcher_path.exists():
        check("Hook 啟動器（.agora/hook.py）", True,
              lambda pl, text=launcher_text, lp=launcher_path: (
                  _normalized(text) == _normalized(render_hook_launcher(pl["root"]))
                  and trust.parse_validated_launcher(lp, render_hook_launcher) is not None
              ))
    elif has_legacy_hook:
        checked.append("Hook 啟動器（.agora/hook.py）")
        outdated.append("Hook 啟動器（.agora/hook.py）")
    else:
        check("Hook 啟動器（.agora/hook.py）", False, lambda pl: False)
    if codex_cmds or agy_cmds:
        runner_path = trust.hook_runner_path()
        runner_text = runner_path.read_text(encoding="utf-8") if runner_path.exists() else ""
        check("使用者層 hook 啟動器（~/.agora/hook_runner.py）", runner_path.exists(),
              lambda pl, text=runner_text: (
                  _normalized(text) == _normalized(trust.render_hook_runner())
                  and trust.is_trusted_core(pl["root"])
              ))
    if agy_cmds:   # 指令權限是全域設定，不能用來判斷這個專案有沒有裝；裝過才比對是否缺了新的指令
        check("Antigravity 指令權限", True, lambda pl: not missing_agy_commands(pl["cmd"]))
    present = len(checked) - len(missing)
    state = ("installed" if not missing and not outdated else "outdated" if not missing
             else "partial" if present else "missing")
    return {"state": state, "missing": missing, "outdated": outdated, "manual": manual, "version": __version__,
            "source": {"expected": plan["root"].as_posix(), "installed": roots[0].as_posix() if roots else None,
                       "roots": [r.as_posix() for r in roots], "mixed": len(roots) > 1,
                       "different": bool(via_other), "items": via_other}}


def cmd_install(ws: Workspace, args):
    """把 Agora 裝進工作區：啟用中各 AI 的使用說明、額度 hook、Antigravity 指令權限、git 排除、預設設定"""
    if getattr(args, "status", False):
        status = install_status(ws)
        if args.json:
            print(json.dumps(status, ensure_ascii=False, indent=2))
            return
        print({"installed": "已安裝（目前版本）", "outdated": "已安裝，但有項目是舊版",
               "partial": "只裝了一部分", "missing": "尚未安裝"}[status["state"]] + f"（Agora {__version__}）")
        for label in status["missing"]:
            print(f"  缺少：{label}")
        for label in status["outdated"]:
            print(f"  舊版：{label}")
        if status["source"]["different"] or status["source"]["mixed"]:
            print(f"  安裝來源：{'、'.join(status['source']['roots'])}（目前執行的是 {status['source']['expected']}）；"
                  + ("hook 指向不只一個 Agora 位置；" if status["source"]["mixed"] else "")
                  + ("內容是目前版本，只有 Agora 位置不同。" if status["state"] == "installed" else "")
                  + "要統一請固定用同一種方式安裝（面板或終端機）。")
        if status["state"] != "installed":
            print("執行 agora install 安裝或更新。")
        return
    guard_nested()   # 被 Agora 呼叫的 AI（接手方）不能改 hook 與說明檔
    plan = install_plan(ws.root)
    root, hook, legacy, cmd = plan["root"], plan["hook"], plan["legacy"], plan["cmd"]
    done = []
    changed: List[Path] = []   # 這次實際改寫的檔案

    config_file = config.config_path(ws.root)
    if not config_file.exists():
        changed.append(config_file)
        config.save(ws.root, {"parties": {p: {"enabled": True} for p in AI_PARTIES}})
        done.append(f"預設設定 → {config_file}（用 agora parties 或 VSCode 擴充套件選擇參與的 AI）")
    # 三方都裝，不論是否勾選：使用者可能在沒被勾選的 AI 對話框下指令，由它轉達給被勾選的 AI（見 routing.py）
    for agent, rel in SKILL_DIRS:
        dest = ws.root / rel
        for skill in ("agora", "relay"):
            path = dest / skill / "SKILL.md"
            if write_if_changed(path, render_template(plan, agent, skill, "SKILL.md")):
                changed.append(path)
        done.append(f"{SKILL_LABELS[agent]} skills → {dest}")

    # 不再寫 AGENTS.md（常由其他工具管理，會互相覆寫）；移除舊版寫入的區段。只剩空白、而且內容就是 Agora 上次寫入的那一份
    # （install_writes 有紀錄、沒被別人改過）才刪檔；標記殘缺時不動
    agents_md = ws.root / "AGENTS.md"
    owned = agents_md.exists() and written_by_agora(ws.root, "AGENTS.md", agora_writes(ws.root, 0))
    old_section, rest = legacy_agents_section(ws.root, owned)
    if old_section == "section":
        if not rest.strip() and owned:
            agents_md.unlink()
            done.append("移除 Agora 建立的 AGENTS.md（只有舊的 Agora 段落）")
        else:
            agents_md.write_bytes(rest.encode("utf-8"))
            done.append("移除 AGENTS.md 裡舊的 Agora 段落（其他內容不動）")
        changed.append(agents_md)
    elif old_section == "broken":
        done.append("⚠️ AGENTS.md 的 Agora 標記不完整，沒有修改；請手動移除 Agora 的內容與標記")

    trust.register_core(root)
    hook_runner = trust.hook_runner_path()
    if write_if_changed(hook_runner, trust.render_hook_runner()):
        changed.append(hook_runner)
    done.append(f"使用者層 hook 啟動器 → {hook_runner}")

    hook_launcher = ws.root / HOOK_LAUNCHER_REL
    if write_if_changed(hook_launcher, render_hook_launcher(root)):
        changed.append(hook_launcher)
    done.append(f"Hook 啟動器 → {HOOK_LAUNCHER_REL}（指向 {root.as_posix()}，不進 git）")

    # Codex 的專案 hook（額度與依勾選分工）：Codex 要先信任這個 hook 才會執行；沒執行時共用 skill 要它改用 agora route
    def codex_hooks(data):
        hooks = data.setdefault("hooks", {})
        desired = {"hooks": [{"type": "command", "command": f"{hook} codex-prompt", "timeout": 15}]}
        existing = hooks.get("UserPromptSubmit", [])
        agora_idxs = [i for i, g in enumerate(existing) if _is_agora_hook_group(g)]
        if len(agora_idxs) == 1 and existing[agora_idxs[0]] == desired:
            return
        groups = [g for g in existing if not _is_agora_hook_group(g)]
        hooks["UserPromptSubmit"] = groups + [desired]
    codex_hooks_file = ws.root / ".codex" / "hooks.json"
    if _merge_json(codex_hooks_file, codex_hooks):
        changed.append(codex_hooks_file)
    done.append("Codex hook（額度、依勾選分工）→ .codex/hooks.json（第一次要在 Codex 裡信任這個 hook）")

    def claude_hooks(data):
        claude_hook = plan["claude_hook"]
        hooks = data.setdefault("hooks", {})
        for event, mode, matcher in (("UserPromptSubmit", "claude-prompt", None), ("PostToolUse", "claude-tool", "*")):
            desired = {"hooks": [{"type": "command", "command": f"{claude_hook} {mode}", "timeout": 15}]}
            if matcher:
                desired["matcher"] = matcher
            existing = hooks.get(event, [])
            agora_idxs = [i for i, g in enumerate(existing) if _is_agora_hook_group(g)]
            if len(agora_idxs) == 1 and existing[agora_idxs[0]] == desired:
                continue
            groups = [g for g in existing if not _is_agora_hook_group(g)]
            hooks[event] = groups + [desired]
    if _merge_json(ws.root / ".claude" / "settings.local.json", claude_hooks):
        changed.append(ws.root / ".claude" / "settings.local.json")
    done.append("Claude hooks → .claude/settings.local.json（個人設定，不進 git）")

    def agy_hooks(data):
        agy_hook = plan["agy_hook"]
        data["agora-quota"] = {"PreInvocation": [{"type": "command", "command": f"{agy_hook} agy-pre", "timeout": 15}]}
        # 被 Agora 呼叫、且設定不允許內建子代理時擋下（看環境變數，使用者自己開的 Antigravity 不受影響）
        data["agora-subagents"] = {"PreToolUse": [
            {"matcher": tool, "hooks": [{"type": "command", "command": f"{agy_hook} agy-tool", "timeout": 15}]}
            for tool in AGY_SUBAGENT_TOOLS]}

    # Antigravity CLI 的權限是全域、完整比對：只開放接手方需要的固定指令。
    # 寫檔不放在這裡（否則討論時也能改檔），接手工作時以 --mode accept-edits 開放；舊版加過的寫入規則一併移除。
    def agy_permissions(data):
        allow = data.setdefault("permissions", {}).setdefault("allow", [])
        old = {f"write_file({ws.root})", f"write_file({ws.root.as_posix()})"}
        allow[:] = [rule for rule in allow if rule not in old]
        cmds = list(dict.fromkeys([cmd, legacy]))   # 舊的路徑指令也保留，已裝過的 skills 仍可用
        for rule in (*[f"command({c} {sub})" for c in cmds for sub in AGENT_COMMANDS], "command(git status)",
                     "command(git diff)", "command(git log)",
                     f"read_file({AGORA_ROOT_DIR})", f"read_file({AGORA_ROOT_DIR.as_posix()})"):
            if rule not in allow:
                allow.append(rule)
    if _merge_json(ws.root / ".agents" / "hooks.json", agy_hooks):
        changed.append(ws.root / ".agents" / "hooks.json")
    done.append("Antigravity hook（額度、子代理開關、依勾選分工）→ .agents/hooks.json")
    if _merge_json(Path.home() / ".gemini" / "antigravity-cli" / "settings.json", agy_permissions):
        changed.append(Path.home() / ".gemini" / "antigravity-cli" / "settings.json")
    done.append("Antigravity 權限 → ~/.gemini/antigravity-cli/settings.json")

    # Agora 建立的檔案寫進 .git/info/exclude（不改會被 commit 的 .gitignore）；
    # 既有、未追蹤而且只含 Agora 設定的 hook 也補排除（例如搬移專案後遺失 info/exclude）。
    # 含自訂設定或已追蹤的 hook 不新增排除規則；不能只憑 install 曾改寫過就認定整檔屬於 Agora。
    # 舊版排除過的 AGENTS.md 從 Agora 區段撤除（Agora 不再管理它；其他工具的排除規則不動）
    owned = [".agora/", ".claude/skills/agora/", ".claude/skills/relay/", ".claude/settings.local.json",
             ".agents/skills/agora/", ".agents/skills/relay/"]
    hook_updates = {".agents/hooks.json": agy_hooks, ".codex/hooks.json": codex_hooks}
    tracked_hooks = git_tracked_files(ws.root, list(hook_updates))
    for rel, update in hook_updates.items():
        if rel in tracked_hooks:
            continue
        expected = {}
        update(expected)
        try:
            actual = json.loads((ws.root / rel).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if actual == expected:
            owned.append(rel)
    excluded, tracked = git_exclude(ws.root, owned, remove=["AGENTS.md"])
    if excluded is None:
        done.append("不是 git repo，沒有設定 git 排除")
    else:
        done.append(f"git 排除（{excluded}）：{'、'.join(owned)}")

    shown = record_install(ws, changed)
    changed_rel = [rel for rel in shown if not rel.startswith(("~/", "/")) and ":" not in rel]
    modified_tracked = git_tracked_files(ws.root, changed_rel) if excluded is not None else []
    # 第一行說明這次改了哪些檔案（VSCode 面板的通知只顯示第一行）
    print(f"Agora {__version__} 更新了 {len(shown)} 個檔案：{'、'.join(shown)}" if shown
          else f"Agora {__version__}：此專案的 Agora 檔案都是最新，沒有改動任何檔案。")
    print(f"已將 Agora 安裝到 {ws.root}（目前勾選：{'、'.join(NAMES[p] for p in ws.enabled())}；"
          f"三方都裝，在沒勾選的 AI 對話框下指令時由它轉達）：")
    for d in done:
        print(f"  • {d}")
    if modified_tracked:
        print("⚠️ 此次 install 修改了以下受 git 追蹤的檔案，請確認 git diff：")
        for t in modified_tracked:
            print(f"    {t}")
    if tracked:
        print("⚠️ 以下 Agora 的檔案已被 git 追蹤，排除設定對它們無效；不想 commit 的話可執行 "
              "git rm -r --cached <路徑>（只取消追蹤，檔案留在磁碟）：")
        for t in tracked:
            print(f"    {t}")
    print("Claude Code 需重新載入視窗（或開啟 /hooks）才會套用新的 hook。")
    print("Codex 第一次要在 Codex 裡信任 .codex/hooks.json 的 hook；信任前 Codex 會依共用 skill 改用 agora route 取得分工方式。")
    for line in check_advice(ws):
        print(line)


def check_advice(ws: Workspace) -> List[str]:
    """偵測到專案的虛擬環境、check 卻沒設定或用的是 Agora 自己的 Python 時，建議的設定"""
    venv = project_python(ws.root)
    current = ws.config().get("check")
    if not venv or (current and not legacy_default_check(current, venv)):
        return []
    try:
        suggested, _ = default_check(ws.root)
    except trust.TrustError:
        return [
            f"偵測到虛擬環境 {venv}；此工作區尚未信任，未自動偵測測試環境（請由使用者執行 agora trust 後再驗證）。"
        ]
    if not suggested:
        return [f"偵測到虛擬環境 {venv}，但沒有 tests/ 或 pytest 設定；需要驗證時請在 .agora/config.json 設定 check。"]
    snippet = json.dumps({"check": suggested}, ensure_ascii=False)
    if current:
        head = (f"⚠️ .agora/config.json 的 check 用的是 Agora 自己的 Python（{current[0]}），不是專案的 {venv.parent.parent.name}；"
                f"接手方的 agora check 會在錯的環境跑測試。建議刪除 check 讓它自動偵測，或改成：")
    else:
        head = (f"偵測到虛擬環境 {venv.parent.parent.name}：沒有設定 check 時，agora check 會自動用它執行 "
                f"{command_label(suggested)}。要固定下來，可在 .agora/config.json 加入：")
    return [head, f"    {snippet}",
            "build 不會自動偵測；專案需要建置步驟時，另外設定 \"build\"（接手方只能透過 agora build 執行它）。"]


def cmd_trust(ws: Workspace, args):
    """管理使用者層工作區信任清單（~/.agora/trusted_workspaces.json）"""
    action = getattr(args, "trust_action", None)
    if not action:
        if getattr(args, "list_all", False):
            action = "list"
        elif getattr(args, "show", False):
            action = "show"
        elif getattr(args, "revoke", False):
            action = "revoke"
        else:
            action = "grant"
    as_json = bool(getattr(args, "json", False))

    if action == "list":
        records = trust.list_records()
        if as_json:
            print(json.dumps({"store": str(trust.default_store_path()), "records": records}, ensure_ascii=False, indent=2))
            return
        if not records:
            print(f"使用者信任清單目前沒有紀錄（{trust.default_store_path()}）。")
            return
        print(f"使用者信任清單（{trust.default_store_path()}）：")
        for rec in records:
            status = "已撤銷" if rec.get("revoked_at") else "已信任"
            fp = str(rec.get("fingerprint") or "")[:12]
            when = rec.get("revoked_at") or rec.get("approved_at") or ""
            print(f"  - [{status}] {rec.get('workspace')}｜sha256:{fp}｜{when}")
        return

    if action == "show":
        info = trust.inspect_workspace(ws.control_root)
        if as_json:
            out = {
                "workspace": info["workspace"],
                "trusted": info["trusted"],
                "reason": info["reason"],
                "message": info["message"],
                "fingerprint": info["fingerprint"],
                "payload": info["payload"],
                "record": info["record"],
                "config_exists": info["config_exists"],
                "preview": trust.format_preview(ws.control_root, info),
            }
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return
        print(trust.format_preview(ws.control_root, info))
        return

    if action == "revoke":
        guard_user_only("agora trust revoke", ws)
        changed = trust.revoke(ws.control_root)
        info = trust.inspect_workspace(ws.control_root)
        if as_json:
            print(json.dumps({"workspace": info["workspace"], "revoked": changed, "trusted": False},
                             ensure_ascii=False, indent=2))
            return
        if changed:
            print(f"已撤銷工作區信任：{info['workspace']}")
        else:
            print(f"工作區原本即未信任或已撤銷：{info['workspace']}")
        return

    guard_user_only("agora trust", ws)
    info = trust.inspect_workspace(ws.control_root)
    expected = info["fingerprint"]
    if not expected:
        sys.exit(info["message"])
    print(trust.format_preview(ws.control_root, info), flush=True)
    if not trust.require_human_confirmation("agora trust", "\n確認信任以上設定並寫入使用者信任清單？[y/N] "):
        sys.exit("未確認，未寫入信任清單。")

    rec = trust.grant(ws.control_root, expected_fingerprint=expected)
    if as_json:
        print(json.dumps({"workspace": rec["workspace"], "trusted": True, "record": rec}, ensure_ascii=False, indent=2))
        return
    print(f"已將工作區加入使用者信任清單：{rec['workspace']}")
    print(f"設定指紋（SHA-256）：{rec['fingerprint']}")
    print(f"儲存位置：{trust.default_store_path()}")


def cmd_doctor(ws: Workspace, args):
    """檢查工作區 hook 啟動器、使用者層 runner 與信任狀態；--fix 可自動替換舊版或異常啟動器"""
    fix = bool(getattr(args, "fix", False))
    as_json = bool(getattr(args, "json", False))
    if fix:
        guard_nested()
        cmd_install(ws, argparse.Namespace(status=False, json=False))
        return

    status = install_status(ws)
    launcher_path = ws.root / HOOK_LAUNCHER_REL
    validated_launcher = trust.parse_validated_launcher(launcher_path, render_hook_launcher) if launcher_path.exists() else None
    codex_cmds = _hook_commands(ws.root / ".codex" / "hooks.json", lambda d: [
        h.get("command", "") for g in ((d.get("hooks") or {}).get("UserPromptSubmit") or []) for h in g.get("hooks", [])])
    agy_cmds = _hook_commands(ws.root / ".agents" / "hooks.json", lambda d: [
        h.get("command", "") for h in ((d.get("agora-quota") or {}).get("PreInvocation") or [])])
    agy_sub_cmds = _hook_commands(ws.root / ".agents" / "hooks.json", lambda d: [
        h.get("command", "") for g in ((d.get("agora-subagents") or {}).get("PreToolUse") or [])
        for h in g.get("hooks", [])])
    legacy_hooks = [
        c for c in (*codex_cmds, *agy_cmds, *agy_sub_cmds)
        if _is_agora_hook_command(c) and not c.startswith((f"{CODEX_HOOK_CMD} ", f"{AGY_HOOK_CMD} "))
    ]
    runner_path = trust.hook_runner_path()
    runner_ok = runner_path.is_file() and _normalized(runner_path.read_text(encoding="utf-8")) == _normalized(trust.render_hook_runner())
    trust_info = trust.inspect_workspace(ws.control_root)
    launcher_issue = None
    if launcher_path.exists() and validated_launcher is None:
        launcher_issue = ".agora/hook.py 內容不符合範本或 AGORA_ROOT 非可信來源"
    issues = list(status.get("missing") or []) + list(status.get("outdated") or [])
    if legacy_hooks and "legacy_hooks" not in issues:
        issues.append(f"偵測到舊版直接執行工作區 hook.py 的設定（{len(legacy_hooks)} 筆）")
    if launcher_issue and launcher_issue not in issues:
        issues.append(launcher_issue)
    if not runner_ok:
        issues.append(f"使用者層 hook 啟動器缺失或非最新版（{runner_path}）")

    report_data = {
        "workspace": trust_info["workspace"],
        "trusted": trust_info["trusted"],
        "trust_reason": trust_info["reason"],
        "install_state": status["state"],
        "hook_runner": str(runner_path),
        "hook_runner_ok": runner_ok,
        "workspace_launcher_exists": launcher_path.exists(),
        "workspace_launcher_valid": validated_launcher is not None,
        "legacy_hook_commands": legacy_hooks,
        "issues": issues,
        "healthy": not issues,
    }
    if as_json:
        print(json.dumps(report_data, ensure_ascii=False, indent=2))
        return
    print(f"工作區：{report_data['workspace']}（信任狀態：{'已信任' if report_data['trusted'] else report_data['trust_reason']}）")
    print(f"安裝狀態：{status['state']}")
    print(f"使用者層 runner（{runner_path}）：{'正常' if runner_ok else '缺失或需更新'}")
    if launcher_path.exists():
        print(f"工作區啟動器（{HOOK_LAUNCHER_REL}）：{'有效' if validated_launcher is not None else '無效／非可信來源'}")
    if legacy_hooks:
        print(f"⚠️ 偵測到 {len(legacy_hooks)} 筆舊版 hook 指令（執行 `agora doctor --fix` 或 `agora install` 替換）。")
    if issues:
        print("待修復項目：")
        for item in issues:
            print(f"  - {item}")
        print("執行 `agora doctor --fix` 或 `agora install` 可更新 hook 啟動器（不會自動信任工作區）。")
    else:
        print("hook 啟動器與安裝設定皆為最新且安全。")


INSTALL_LOG = Path(".agora") / "install.log"          # 工作區內、給人看的紀錄
INSTALL_WRITES = quota.AGORA_HOME / "install_writes.jsonl"   # 接手方寫不到的位置：判斷哪些改動是 Agora 自己寫的


def _display(ws: Workspace, path: Path) -> str:
    try:
        return path.resolve().relative_to(ws.root.resolve()).as_posix()
    except ValueError:
        try:
            return "~/" + path.resolve().relative_to(Path.home().resolve()).as_posix()
        except ValueError:
            return str(path)


def record_install(ws: Workspace, changed: List[Path]) -> List[str]:
    """把這次 install 改寫的檔案記進 .agora/install.log；工作區內的檔案另記雜湊到 ~/.agora，
    接手期間的越界檢查與 changes 據此辨認「Agora 自動更新」。回傳顯示用的路徑"""
    shown = [_display(ws, p) for p in changed]
    line = (f"{now_str()} · Agora {__version__}（{AGORA_ROOT_DIR.as_posix()}，指令 {install_plan()['cmd']}）"
            + (f"更新了：{'、'.join(shown)}" if shown else "沒有改動任何檔案") + "\n")
    try:
        log = ws.root / INSTALL_LOG
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass
    hashes = {}
    for p, rel in zip(changed, shown):
        if not rel.startswith(("~/", "/")) and ":" not in rel:
            try:
                hashes[rel] = file_hash(p)
            except OSError:
                pass
    if hashes:
        try:
            INSTALL_WRITES.parent.mkdir(parents=True, exist_ok=True)
            with open(INSTALL_WRITES, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": time.time(), "workspace": str(ws.root.resolve()), "version": __version__,
                                    "files": hashes}, ensure_ascii=False) + "\n")
        except OSError:
            pass
    return shown


def agora_writes(root: Path, since: float) -> dict:
    """since 之後 install 寫進這個工作區的檔案：{相對路徑: 雜湊}"""
    out = {}
    try:
        lines = INSTALL_WRITES.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("workspace") == str(root.resolve()) and rec.get("ts", 0) >= since:
            out.update(rec.get("files") or {})
    return out


def written_by_agora(root: Path, rel: str, writes: dict) -> bool:
    """rel 目前的內容是 install 寫入的那一份"""
    return rel in writes and file_hash(root / rel) == writes[rel]


def git_tracked_files(root: Path, paths: List[str]) -> List[str]:
    """回傳 paths（相對於工作區）中已被 git 追蹤的檔案清單；不是 git repo 或清單為空時回傳 []"""
    if not paths:
        return []
    try:
        proc = subprocess.run([executables.git(root), "ls-files", "--", *paths], cwd=root, capture_output=True, text=True,
                              encoding="utf-8", timeout=30, **quota.NO_WINDOW)
        if proc.returncode != 0:
            return []
        return [line for line in proc.stdout.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError):
        return []


EXCLUDE_BEGIN, EXCLUDE_END = "# agora:begin（由 agora install 管理）", "# agora:end"


def git_exclude(root: Path, paths: List[str], remove: List[str] = ()):
    """把 paths（相對於工作區）加進 git 的 info/exclude 的 Agora 區段，保留區段內之前加過的項目；
    remove 是要從 Agora 區段撤除的項目（Agora 不再管理的檔案）。區段外（使用者或其他工具）的規則不動。
    回傳 (exclude 檔路徑或 None（不是 git repo）, 已被 git 追蹤的路徑)"""
    def git(*args):
        proc = subprocess.run([executables.git(root), *args], cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=30,
                              **quota.NO_WINDOW)
        return proc.stdout.strip() if proc.returncode == 0 else None
    try:
        if git("rev-parse", "--is-inside-work-tree") != "true":
            return None, []
        exclude = Path(git("rev-parse", "--git-path", "info/exclude"))
        prefix = git("rev-parse", "--show-prefix") or ""
    except (OSError, subprocess.SubprocessError, TypeError):
        return None, []
    exclude = exclude if exclude.is_absolute() else root / exclude
    patterns = [f"/{prefix}{p}" for p in paths]   # 以 repo 根目錄為準、開頭加 / 只比對這個位置
    text = exclude.read_bytes().decode("utf-8") if exclude.exists() else ""
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    if EXCLUDE_BEGIN in lines and EXCLUDE_END in lines[lines.index(EXCLUDE_BEGIN):]:
        start = lines.index(EXCLUDE_BEGIN)
        end = lines.index(EXCLUDE_END, start)
        old, lines = lines[start + 1:end], lines[:start] + lines[end + 1:]
    else:
        start, old = len(lines), []
    dropped = {f"/{prefix}{p}" for p in remove} - set(patterns)
    block = [EXCLUDE_BEGIN] + [x for x in dict.fromkeys(old + patterns) if x not in dropped] + [EXCLUDE_END]
    lines[start:start] = block
    exclude.parent.mkdir(parents=True, exist_ok=True)
    new = eol.join(lines) + eol
    if new != text:
        with open(exclude, "w", encoding="utf-8", newline="") as f:
            f.write(new)
    tracked = (git("ls-files", "--", *paths) or "").splitlines()
    return exclude, tracked


def add_message_args(p):
    group = p.add_mutually_exclusive_group()
    group.add_argument("--message")
    group.add_argument("--file")
    p.add_argument("--allow-lossy", action="store_true", help="允許原樣送出含大量問號、疑似編碼損壞的訊息")


class _CliStdout:
    """Handle pipe errors at the stdout operation that raised them."""

    def __init__(self, stream):
        self.stream = stream

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def write(self, text):
        return self._output(self.stream.write, text)

    def flush(self):
        return self._output(self.stream.flush)

    def _output(self, operation, *args):
        try:
            return operation(*args)
        except OSError as exc:
            if not isinstance(exc, BrokenPipeError):
                # The Windows CRT can report a closed pipe as EINVAL.
                if sys.platform != "win32" or exc.errno != errno.EINVAL:
                    raise
                try:
                    is_pipe = stat.S_ISFIFO(os.fstat(self.stream.fileno()).st_mode)
                except (AttributeError, OSError, ValueError):
                    is_pipe = False
                if not is_pipe:
                    raise
            # Keep the underlying stream usable for Python's shutdown flush.
            with open(os.devnull, "wb") as sink:
                os.dup2(sink.fileno(), self.stream.fileno())
            raise SystemExit(1) from None


def main(argv=None):
    if sys.platform.startswith("win"):
        for stream in (sys.stdout, sys.stderr, sys.stdin):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass
    original_stdout = sys.stdout
    if original_stdout is None:
        return _main(argv)
    sys.stdout = _CliStdout(original_stdout)
    try:
        _main(argv)
    except SystemExit as exc:
        if exc.code == 0:  # argparse help and version also write to stdout
            sys.stdout.flush()
        raise
    finally:
        sys.stdout = original_stdout


def _main(argv):
    parser = argparse.ArgumentParser(prog="agora", description="Claude Code ⇄ Antigravity ⇄ Codex 討論與分派工作")
    parser.add_argument("-v", "--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--workspace", help="工作區（預設：往上找最近的 .agora 專案，找不到再退回 git 根目錄或目前資料夾）")
    sub = parser.add_subparsers(dest="command", required=True)
    who = list(AI_PARTIES) + [HUMAN, "richard"]

    p = sub.add_parser("new", help="建立討論串，輸出 ID")
    p.add_argument("topic")
    p.add_argument("--parties", help="參與的 AI，逗號分隔（預設：此專案啟用的全部 AI）")
    p.add_argument("--model", action="append", help="此討論串的模型，例如 --model claude=sonnet（預設依專案設定）")
    p.add_argument("--effort", action="append", help="此討論串的推理強度，例如 --effort codex=high")
    p.set_defaults(func=cmd_new)

    p = sub.add_parser("send", help="發言；AI 發言預設請其他所有 AI 依序回覆，人類發言預設只記錄")
    p.add_argument("thread")
    p.add_argument("--from", dest="sender", required=True, choices=who)
    p.add_argument("--to", help="claude / antigravity / codex / all / none")
    p.add_argument("--blind", action="store_true",
                   help="獨立作答：各方看不到同一輪其他人的答案（下一則訊息時才互相看到，適合接著互評）")
    add_message_args(p)
    p.set_defaults(func=cmd_send)

    p = sub.add_parser("reply", help="不發言，請某方回覆未讀訊息")
    p.add_argument("thread")
    p.add_argument("--party", required=True, choices=AI_PARTIES)
    p.set_defaults(func=cmd_reply)

    p = sub.add_parser("auto", help="AI 依序自動發言")
    p.add_argument("thread")
    p.add_argument("--rounds", type=int, default=6)
    p.add_argument("--order", help="發言順序，逗號分隔（預設討論串參與者順序）")
    p.set_defaults(func=cmd_auto)

    for name in ("assign", "relay"):
        p = sub.add_parser(name, help="把工作分派給某一方在背景執行" + ("（assign 的別名）" if name == "relay" else ""))
        p.add_argument("thread")
        p.add_argument("--from", dest="sender", required=True, choices=who)
        p.add_argument("--to", help="指定接手方（預設省略：額度篩選後依比例輪流）")
        p.add_argument("--dispatch-id", help="派工識別碼；同工作單以相同 ID 重試不重計，未給時建立新 ID")
        p.add_argument("--name", metavar="slug", help="自訂分派分支 slug（預設取討論串標題；保留中英數，最多 30 字）")
        p.add_argument("--resume", metavar="分派ID", help="沿用既有 branch／worktree 續跑未提交的隔離分派（已提交者不可續跑）")
        p.add_argument("--allow", action="append", help="允許修改的相對路徑或 glob（新分派必填；--resume 用於擴大範圍並須加 --reason；可重複或以逗號分隔）")
        p.add_argument("--reason", help="--to 指定分派或 --resume --allow 擴大範圍必填的理由；零權重時須記錄使用者明確指定")
        p.add_argument("--user-override", action="store_true", help="聲明使用者已明確指定零權重 AI 實作，須搭配 --reason")
        p.add_argument("--tier", choices=config.TIER_LEVELS,
                       help="等級：依專案設定（agora parties --tier）選模型；沒給時用標準等級，但不覆蓋討論串明確指定的模型")
        p.add_argument("--model", help="這次分派直接指定模型（不能和 --tier 同用）")
        p.add_argument("--effort", help="這次分派的推理強度")
        p.add_argument("--subagents", choices=("on", "off"), help="這次分派是否允許內建子代理（預設 off，僅顯式 on 啟用）")
        p.add_argument("--trigger", choices=("manual", "relay"), help="觸發情境（額度交接用 relay；預設 manual）")
        p.add_argument("--session", help="接續接手方先前的對話 ID")
        p.add_argument("--from-summary", action="store_true", help="用討論串總結（summarize）的工作單分派")
        p.add_argument("--yes", action="store_true", help="總結可能已過期時仍確認分派")
        p.add_argument("--priority", choices=checkqueue.PRIORITIES, help="驗證排隊優先序：normal（預設）或 urgent（急件，主持方限定）")
        p.add_argument("--priority-reason", help="設定驗證優先序的理由（--priority urgent 必填）")
        add_message_args(p)
        p.set_defaults(func=cmd_assign)

    p = sub.add_parser("summarize", help="請指定的一方整理討論：共識、取捨、異議與工作單（summary.md）")
    p.add_argument("thread")
    p.add_argument("--by", choices=AI_PARTIES, help="總結方（預設：.agora/config.json 的 summarizer）")
    p.set_defaults(func=cmd_summarize)

    for name in ("status", "relay-status"):
        p = sub.add_parser(name, help="查看分派狀態與最新進度")
        p.add_argument("thread")
        p.add_argument("--wait", type=int, help="最多等待幾秒，直到接手程序結束（exit code：0 完成、1 失敗或中止、2 逾時仍在進行）")
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=cmd_status)

    p = sub.add_parser("changes", help="分派變更（固定 base SHA...branch；舊分派沿用快照）")
    p.add_argument("thread")
    p.add_argument("--dispatch-id", help="查看指定分派；預設最近一次")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_changes)

    p = sub.add_parser("finalize", help="接手程序結束後完整驗證，依提交政策提交或等待核准")
    p.add_argument("thread")
    p.add_argument("--dispatch-id", help="收尾指定的隔離分派；預設最近一次")
    p.add_argument("--background", action="store_true", help="背景 finalize worker 確認接手後立即返回（exit 0）")
    p.add_argument("--accept-preexisting", action="store_true", help="主持方明確核准所有已證實的既有失敗；仍須完整驗證")
    p.add_argument("--doc-exempt", action="store_true", help="主持方具名核准提交說明例外")
    p.add_argument("--doc-edited-by", choices=("claude", "codex", "agy", "user"),
                   help="主持方補寫 commit-message.md 時具名補寫者")
    p.add_argument("--doc-adopt", action="store_true",
                   help="接手方缺席或無法續跑時，由使用者具名採認補寫的提交說明（須搭配 --reason）")
    p.add_argument("--reason", help="核准既有失敗、提交說明例外或使用者採認的理由")
    p.add_argument("--priority", choices=checkqueue.PRIORITIES, help="驗證排隊優先序：normal 或 urgent（急件，主持方限定）")
    p.add_argument("--priority-reason", help="設定驗證優先序的理由（--priority urgent 必填）")
    p.add_argument("--from", dest="sender", choices=who, help="記錄核准或操作主持方；預設分派發起方")
    p.set_defaults(func=cmd_finalize)

    p = sub.add_parser("accept", help="依使用者明確指示提交或認領已驗證成果")
    p.add_argument("thread")
    p.add_argument("--dispatch-id", help="指定隔離分派；預設最近一次")
    p.add_argument("--from", dest="sender", choices=("claude", "codex", "agy", "user"), required=True)
    p.add_argument("--instruction", required=True, help="使用者授權提交的原話")
    p.add_argument("--claim", action="store_true", help="認領使用者已建立的提交")
    p.set_defaults(func=cmd_accept)

    p = sub.add_parser("merge", help="使用者明確要求時，以 --no-ff 合併已驗證提交的分派分支、整合驗證並預設清理 worktree（保留分支）")
    p.add_argument("thread")
    p.add_argument("--dispatch-id", help="合併指定的隔離分派；預設最近一次")
    p.add_argument("--keep", action="store_true", help="合併並驗證通過後保留 worktree 與分支，不自動清理")
    p.add_argument("--delete-branch", action="store_true", help="合併並驗證通過後一併以 git branch -d 刪除分派分支（預設保留分支、只清 worktree）")
    p.add_argument("--force-recheck", action="store_true", help="主持方接手整合驗證並以新批次重跑")
    p.add_argument("--priority", choices=checkqueue.PRIORITIES, help="整合驗證排隊優先序：normal 或 urgent（預設繼承分派優先序，主持方限定）")
    p.add_argument("--priority-reason", help="覆寫整合驗證優先序的理由（--priority urgent 必填）")
    p.add_argument("--from", dest="sender", choices=who, help="記錄操作主持方；預設分派發起方")
    p.add_argument("--background", action="store_true", help="啟動背景 merge worker 確認接手後立即返回（exit 0）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_merge)

    p = sub.add_parser("check-priority", help="主持方原地調整排隊中驗證項目與分派紀錄的優先序（normal / urgent）")
    p.add_argument("thread")
    p.add_argument("priority", choices=checkqueue.PRIORITIES, help="驗證優先序：normal（一般）或 urgent（急件）")
    p.add_argument("--dispatch-id", help="指定分派 ID；預設最近一次")
    p.add_argument("--priority-reason", help="調整優先序的理由（urgent 必填）")
    p.add_argument("--from", dest="sender", choices=who, help="記錄操作主持方；預設分派發起方")
    p.set_defaults(func=cmd_check_priority)

    p = sub.add_parser("recall", help="請接手方在下一個檢查點暫停")
    p.add_argument("thread")
    p.add_argument("--abort-check", action="store_true", help="主持方要求此討論串的完整驗證中止或退出排隊")
    p.add_argument("--wait", type=int, nargs="?", const=600, metavar="秒數",
                   help="等到接手方真的停止（預設最多 600 秒；逾時 exit code 2）")
    p.set_defaults(func=cmd_recall)

    p = sub.add_parser("build", help="專案建置（執行 .agora/config.json 的 build 指令）")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("check", help="工作區驗證（語法檢查＋.agora/config.json 的 check 指令；建置另用 build）")
    p.add_argument("--task", metavar="討論串",
                   help="審查用：在該分派的 worktree 以它自己的 .venv 與分派時凍結的測試指令驗證（與 Agora 代做 commit 時相同）")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("test", help="隔離分派內執行相關測試（合併 test-targets.txt 與依變更推導的候選；不作為提交依據）")
    p.set_defaults(func=cmd_test)

    p = sub.add_parser("commit-check", help="檢查 commit 訊息是否符合 .agora/config.json 的 commit_doc 規範")
    p.add_argument("message_file", nargs="?", help="提交訊息檔路徑（例如 git commit-msg hook 傳入的 .git/COMMIT_MSG）")
    p.add_argument("--rev", help="檢查既有 commit（例如 HEAD 或 commit SHA；merge commit 取 first-parent 差異）")
    p.add_argument("--stats", action="store_true", help="顯示控制工作區的 commit-check 紀錄統計")
    p.add_argument("--since", help="搭配 --stats，從指定日期起計算（YYYY-MM-DD，本地日期）")
    p.add_argument("--json", action="store_true", help="搭配 --stats，輸出 JSON")
    p.set_defaults(func=cmd_commit_check)

    p = sub.add_parser("quota", help="三方剩餘額度")
    p.add_argument("--refresh", action="store_true", help="忽略快取重新查詢")
    p.add_argument("--json", action="store_true")
    p.add_argument("--unblock", metavar="AI", help="清除某一方的「無法使用」標記（帳務或權限問題處理好之後）")
    p.set_defaults(func=cmd_quota)

    p = sub.add_parser("parties", help="查看或修改此專案參與的 AI、模型與推理強度")
    p.add_argument("--enable", help="啟用的 AI，逗號分隔")
    p.add_argument("--disable", help="停用的 AI，逗號分隔")
    p.add_argument("--model", action="append", help="例如 --model codex=gpt-6.1-sol；值為 default 表示改回 CLI 預設")
    p.add_argument("--effort", action="append", help="例如 --effort claude=high；值為 default 表示改回 CLI 預設")
    p.add_argument("--share", action="append",
                   help="自動分派的工作比例，例如 --share claude=5 --share codex=3；0 表示不自動分派給它，default 改回 1")
    p.add_argument("--subagents", action="append",
                   help="被 Agora 呼叫時能否啟動自己的內建子代理，例如 --subagents claude=on（on / off，預設 off，評估中）")
    p.add_argument("--tier", action="append",
                   help="分派等級的模型，例如 --tier antigravity.heavy=gemini-4-argon-high --tier claude.light=haiku:low"
                        "（light / standard / heavy；值為 default 表示清除、沿用目前模型）")
    p.add_argument("--tier-fallback", action="append", help=argparse.SUPPRESS)
    p.add_argument("--sandbox", action="append",
                   help="Codex 接手工作時的沙箱，例如 --sandbox codex=danger-full-access"
                        "（workspace-write / danger-full-access / read-only，default 改回 workspace-write；討論一律唯讀）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_parties)

    p = sub.add_parser("models", help="各 AI 可選的模型與推理強度")
    p.add_argument("--refresh", action="store_true", help="忽略快取重新查詢")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_models)

    p = sub.add_parser("watch", help="等待工作區任何分派或討論結束，回報尚未回報的結果")
    p.add_argument("--timeout", type=int, metavar="秒數", help="最多等待幾秒；逾時 exit 2，完成或無工作 exit 0")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("wait", help="接上背景進行中的討論，顯示輸出直到結束")
    p.add_argument("thread")
    p.add_argument("--output", action="store_true", help="討論已結束時，顯示它的完整輸出")
    p.set_defaults(func=cmd_wait)

    p = sub.add_parser("stop", help="停止背景進行中的討論")
    p.add_argument("thread")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("route", help="依勾選分工：對話框所在的 AI 該怎麼處理使用者的訊息")
    p.add_argument("--me", required=True, choices=AI_PARTIES, help="對話框所在的 AI")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_route)

    p = sub.add_parser("activity", help="列出進行中的討論與分派")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_activity)

    p = sub.add_parser("timeline", help="列出分派各步驟的開始時間、耗時、偏慢／異常標記與證據來源")
    p.add_argument("thread")
    p.add_argument("--dispatch-id", help="查看指定分派；預設最近一次")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_timeline)

    p = sub.add_parser("prune", help="清理不再需要的討論串（預設只列出，--yes 才刪除）；--merged 只清已合併分派資源")
    p.add_argument("--days", type=float, default=30, help="超過幾天沒有活動才清理（預設 30）")
    p.add_argument("--thread", action="append", help="只清理指定的討論串（不看天數，其餘條件照樣檢查）")
    p.add_argument("--merged", action="store_true", help="只清理已合併但未清的分派 worktree（預設保留分支，加 --delete-branch 才刪分支；不刪討論串）")
    p.add_argument("--delete-branch", action="store_true", help="搭配 --merged 時一併以 git branch -d 刪除已合併的分派分支")
    p.add_argument("--yes", action="store_true", help="確認刪除")
    p.add_argument("--keep-sessions", action="store_true", help="只刪討論串，保留各 CLI 的對話紀錄")
    p.add_argument("--verbose", action="store_true", help="列出保留的討論串與原因")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser("keep", help="標記討論串為保留，prune 不會清理（--off 取消）")
    p.add_argument("thread")
    p.add_argument("--off", action="store_true")
    p.set_defaults(func=cmd_keep)

    p = sub.add_parser("install", help="把 Agora 裝進工作區（啟用中 AI 的 skills、hooks、權限、git 排除）")
    p.add_argument("--status", action="store_true", help="只檢查安裝狀態（缺少或舊版的項目），不寫入")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("trust", help="管理使用者層工作區信任清單（~/.agora/trusted_workspaces.json；僅限使用者本人核准或撤銷）")
    p.add_argument("trust_action", nargs="?", choices=("grant", "show", "list", "revoke"),
                   help="動作：grant（預設，顯示設定全文並核准）、show（查看此工作區狀態）、list（列出全部紀錄）、revoke（撤銷信任）")
    p.add_argument("--show", action="store_true", help="查看此工作區信任狀態與設定全文")
    p.add_argument("--list", dest="list_all", action="store_true", help="列出使用者層信任清單全部紀錄")
    p.add_argument("--revoke", action="store_true", help="撤銷此工作區信任")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_trust)

    p = sub.add_parser("doctor", help="檢查 hook 啟動器、使用者層 runner 與安裝健康狀態（--fix 可替換舊啟動器）")
    p.add_argument("--fix", action="store_true", help="更新 ~/.agora/hook_runner.py 並替換舊版或異常的工作區 hook 啟動器")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("_work", help=argparse.SUPPRESS)
    p.add_argument("thread")
    p.add_argument("--dispatch-id")
    p.add_argument("--run-id")
    p.set_defaults(func=cmd_work)

    p = sub.add_parser("_merge-worker", help=argparse.SUPPRESS)
    p.add_argument("thread")
    p.add_argument("--dispatch-id", required=True)
    p.add_argument("--job-id", required=True)
    p.set_defaults(func=merge.cmd_merge_worker)

    p = sub.add_parser("_finalize-worker", help=argparse.SUPPRESS)
    p.add_argument("thread")
    p.add_argument("--dispatch-id", required=True)
    p.add_argument("--job-id", required=True)
    p.set_defaults(func=cmd_finalize_worker)

    p = sub.add_parser("list", help="列出討論串")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="顯示逐字稿")
    p.add_argument("thread")
    p.add_argument("--last", type=int)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("report", help="檢視、編輯、略過或由使用者確認送出問題回報草稿")
    rsub = p.add_subparsers(dest="report_action", required=True)
    rp = rsub.add_parser("list", help="列出本機問題回報草稿")
    rp.add_argument("--json", action="store_true")
    rp.set_defaults(func=cmd_report)
    rp = rsub.add_parser("show", help="顯示草稿摘要與全文")
    rp.add_argument("id")
    rp.set_defaults(func=cmd_report)
    rp = rsub.add_parser("edit", help="印出草稿 draft.md 路徑供使用者編輯")
    rp.add_argument("id")
    rp.set_defaults(func=cmd_report)
    rp = rsub.add_parser("submit", help="預覽並由使用者確認（--yes）送出草稿至 GitHub")
    rp.add_argument("id")
    rp.add_argument("--comment", metavar="issue#", help="在既有 issue 編號補充留言，不開新 issue")
    rp.add_argument("--yes", action="store_true", help="確認已檢視全文無敏感資訊並送出")
    rp.set_defaults(func=cmd_report)
    rp = rsub.add_parser("dismiss", help="將草稿標記為已略過")
    rp.add_argument("id")
    rp.set_defaults(func=cmd_report)

    p = sub.add_parser("consent", help="管理此工作區的外送同意紀錄（僅限使用者本人操作）")
    csub = p.add_subparsers(dest="consent_action", required=True)
    cp = csub.add_parser("grant", help="建立或更新工作區外送同意紀錄")
    cp.add_argument("--to", nargs="+", action="append", required=True, help="接收方（claude / antigravity / codex，可重複或逗號分隔）")
    cp.add_argument("--purpose", required=True, help="外送用途說明")
    cp.add_argument("--data-classes", nargs="+", action="append", required=True, help="資料類別（可重複或逗號分隔）")
    cp.add_argument("--allow", nargs="+", action="append", required=True, help="允許的工作區相對路徑 glob（可重複或逗號分隔）")
    cp.add_argument("--deny", nargs="+", action="append", help="額外排除的工作區相對路徑 glob（預設排除規則一律強制附加）")
    cp.add_argument("--expires", required=True, help="效期（天數／時間如 7d、24h，或 ISO 8601 時間）")
    cp.add_argument("--by", help="授權人名稱（預設：目前使用者名稱）")
    cp.set_defaults(func=cmd_consent)
    cp = csub.add_parser("show", help="顯示目前有效的外送同意紀錄、預設排除規則與剩餘效期")
    cp.add_argument("--json", action="store_true")
    cp.set_defaults(func=cmd_consent)
    cp = csub.add_parser("revoke", help="撤銷此工作區的外送同意紀錄")
    cp.set_defaults(func=cmd_consent)

    p = sub.add_parser("handoff", help="設定 private handoff remote 與管理 wip 推送授權")
    hsub = p.add_subparsers(dest="handoff_action", required=True)
    hp = hsub.add_parser("setup", help="探測 private repository，再設定 handoff remote")
    hp.add_argument("--repo", required=True, metavar="owner/name")
    hp.add_argument("--repo-id", type=int, help="GitHub 數字 repository ID，首次設定可互動輸入")
    hp.set_defaults(func=cmd_handoff)
    hp = hsub.add_parser("authorize", help="由使用者互動確認並授權推送 wip/*")
    hp.add_argument("--days", type=int, default=7, help="有效天數，1 至 30，預設 7")
    hp.set_defaults(func=cmd_handoff)
    hsub.add_parser("revoke", help="撤銷此控制根目錄的推送授權").set_defaults(func=cmd_handoff)
    hsub.add_parser("status", help="顯示 remote、授權期限及 GitHub repository 即時狀態").set_defaults(func=cmd_handoff)
    hp = hsub.add_parser("push", help="手動補推已提交分派的 wip 分支至 handoff 暫存 repo")
    hp.add_argument("thread")
    hp.add_argument("--dispatch-id", help="指定分派 ID；預設最近一次")
    hp.set_defaults(func=cmd_handoff)

    p = sub.add_parser("export", help="將討論串未讀訊息或人工摘要匯出至綁定的 GitHub issue（預設只預覽，--yes 才送出）")
    p.add_argument("thread")
    p.add_argument("--repo", help="GitHub repository（owner/name；首次匯出必填，之後沿用綁定）")
    p.add_argument("--issue", type=int, help="GitHub issue 編號（正整數；首次匯出必填，之後沿用綁定）")
    add_message_args(p)
    p.add_argument("--yes", action="store_true", help="確認預覽內容無誤並送出留言")
    p.add_argument("--public-ok", action="store_true", help="明確允許發布至公開 repository")
    p.add_argument("--advance-seen", action="store_true", help="搭配 --file／--message 人工摘要時一併推進已讀截點 seen")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("import", help="從綁定的 GitHub issue 匯入遠端參與者（Muse／可可）的回覆至討論串")
    p.add_argument("thread")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("approval", help="A5 第一批：本機核准請求登錄、去敏感摘要、唯讀核對與狀態查詢（不執行 Git 操作）")
    asub = p.add_subparsers(dest="approval_action", required=True)

    ap = asub.add_parser("register", help="本機登錄核准請求並產生操作者摘要（無 GitHub 寫入）")
    ap.add_argument("--action", required=True, choices=sorted(approval.ALLOWED_ACTIONS), help="明確核准操作（merge / accept / push）")
    ap.add_argument("--expires-at", required=True, help="明確提供 UTC 有效期（ISO 8601，例如 2026-12-22T12:00:00Z）")
    ap.add_argument("--thread", help="選填：從討論串分派讀取預設 commit、target_ref、規則與驗證證據")
    ap.add_argument("--dispatch-id", help="分派 ID")
    ap.add_argument("--source-commit", help="來源 commit SHA（40/64 碼）")
    ap.add_argument("--source-tree", help="來源 tree SHA（省略時依唯讀 git 查詢）")
    ap.add_argument("--target-ref", help="目標 ref（例如 refs/heads/main）")
    ap.add_argument("--target-sha", help="目標 ref 目前 SHA（省略時依唯讀 git 查詢）")
    ap.add_argument("--rules-digest", help="規則摘要／SHA-256")
    ap.add_argument("--evidence", help="驗證證據字串或 JSON 物件")
    ap.add_argument("--evidence-file", help="從檔案讀取驗證證據")
    ap.add_argument("--repo", help="核對用的 repository（owner/name，須符合使用者設定）")
    ap.add_argument("--repo-id", type=int, help="核對用的 GitHub repository 數字 ID（須符合使用者設定）")
    ap.add_argument("--issue", type=int, help="核對用的 issue 編號（須符合使用者設定）")
    ap.add_argument("--approver-id", type=int, help="核對用的核准人數字 ID（須符合使用者設定）")
    ap.add_argument("--request-id", help="自訂 request_id（預設自動產生）")
    ap.add_argument("--json", action="store_true")
    ap.set_defaults(func=cmd_approval)

    ap = asub.add_parser("summary", help="輸出供操作者手動貼至指定私有 issue 的去敏感摘要")
    ap.add_argument("request_id")
    ap.set_defaults(func=cmd_approval)

    ap = asub.add_parser("verify", help="唯讀核對私有 issue 回覆並原子寫入單次消耗狀態（不執行 Git 操作）")
    ap.add_argument("request_id")
    ap.add_argument("--comment-id", type=int, help="選填：指定要核對的留言 ID")
    ap.add_argument("--json", action="store_true")
    ap.set_defaults(func=cmd_approval)

    ap = asub.add_parser("status", help="唯讀查詢單筆核准請求的帳本狀態與證據")
    ap.add_argument("request_id")
    ap.add_argument("--json", action="store_true")
    ap.set_defaults(func=cmd_approval)

    ap = asub.add_parser("list", help="唯讀列出核准帳本紀錄")
    ap.add_argument("--all", action="store_true", help="列出全部工作區的紀錄（預設僅列目前控制根目錄）")
    ap.add_argument("--json", action="store_true")
    ap.set_defaults(func=cmd_approval)

    from agoralib import node, nodes

    node.register_cli(sub)
    nodes.register_cli(sub)
    machine.register_cli(sub)
    args = parser.parse_args(argv)
    if args.command in ("node", "nodes", "machine"):
        ({"node": node, "nodes": nodes, "machine": machine}[args.command]).run_cli(args)
        if sys.stdout is not None:
            sys.stdout.flush()
        return
    ws = Workspace(resolve_workspace(args.workspace))
    os.environ.setdefault("AGORA_WORKSPACE", str(ws.root))
    job_thread = os.getenv(jobs.JOB_ENV)
    try:
        if job_thread and args.command in ("send", "reply", "auto", "summarize"):
            jobs.run(Path(job_thread), lambda: args.func(ws, args))
        args.func(ws, args)
        if sys.stdout is not None:
            sys.stdout.flush()
    except trust.TrustError as exc:
        sys.exit(str(exc))
    except Exception as exc:
        record_report_event(
            ws.control_root,
            {
                "type": "internal_exception",
                "operation": getattr(args, "command", "main"),
                "exception": exc,
                "summary": f"agora {getattr(args, 'command', 'main')} 發生未預期例外（{type(exc).__name__}）。",
                "feature": f"{getattr(args, 'command', 'main')}:{type(exc).__name__}",
                "evidence": {"exception": exc, "traceback": traceback.format_exc()},
            },
        )
        raise
