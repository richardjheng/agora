"""測試用的條件等待共用 helper（檔名不以 test 開頭，避免被 unittest discover 視為測試檔）。"""

import math
import os
import time

DEFAULT_TIMEOUT = 120.0
WAIT_SCALE_ENV = "AGORA_TEST_WAIT_SCALE"


def wait_scale() -> float:
    """讀取 AGORA_TEST_WAIT_SCALE 正數倍率；未設定或非法值皆回傳 1.0。"""
    raw = os.environ.get(WAIT_SCALE_ENV)
    if raw is None:
        return 1.0
    text = raw.strip()
    if not text:
        return 1.0
    try:
        value = float(text)
    except ValueError:
        return 1.0
    if not math.isfinite(value) or value <= 0:
        return 1.0
    return value


def effective_timeout(timeout: float = DEFAULT_TIMEOUT) -> float:
    """套用 AGORA_TEST_WAIT_SCALE 後的實際等待上限（秒）。"""
    return timeout * wait_scale()


def _normalize_processes(process):
    if process is None:
        return ()
    if hasattr(process, "is_alive"):
        return (process,)
    return tuple(p for p in process if p is not None)


def _format_process_status(processes) -> str:
    if not processes:
        return ""
    parts = []
    for proc in processes:
        alive = proc.is_alive()
        exitcode = getattr(proc, "exitcode", None)
        pid = getattr(proc, "pid", None)
        name = getattr(proc, "name", None)
        prefix = f"{name} " if name else ""
        pid_part = f"pid={pid}, " if pid is not None else ""
        parts.append(f"{prefix}({pid_part}is_alive={alive}, exitcode={exitcode})")
    return "；子程序狀態：" + "、".join(parts)


def wait_until(
    predicate,
    timeout: float = DEFAULT_TIMEOUT,
    interval: float = 0.05,
    message: str = "等待條件逾時",
    *,
    process=None,
):
    """輪詢直到 predicate() 為真，否則拋出含已等待秒數與子程序狀態的 AssertionError。

    - 預設等待上限為 DEFAULT_TIMEOUT（120 秒），並乘上 AGORA_TEST_WAIT_SCALE。
    - 條件成立時立即返回，不增加正常情況的測試時間。
    - 若傳入 process（單一 Process 或多個 Process 的可迭代物件），任一子程序已結束且條件
      仍不成立時會提早失敗，不白等到上限。
    """
    if predicate():
        return

    processes = _normalize_processes(process)
    limit = effective_timeout(timeout)
    start = time.monotonic()
    deadline = start + limit

    while True:
        if predicate():
            return

        if processes and any(not proc.is_alive() for proc in processes):
            if predicate():
                return
            elapsed = time.monotonic() - start
            status = _format_process_status(processes)
            raise AssertionError(f"{message}（子程序已提早結束，已等待 {elapsed:.2f}s{status}）")

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))

    if predicate():
        return
    elapsed = time.monotonic() - start
    status = _format_process_status(processes)
    raise AssertionError(f"{message}（已等待 {elapsed:.2f}s，上限 {limit:.2f}s{status}）")
