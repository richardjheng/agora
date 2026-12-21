"""GitHub App 認證、RS256 JWT 簽章與縮權 installation access token 管理。

設計重點：
1. 零第三方相依：僅使用 Python 標準庫（urllib.request）與本機可信絕對路徑的 openssl。
2. 私鑰不讀入 Python：僅驗證私鑰為存在且位於工作區外的絕對路徑，交由 openssl 簽章。
3. 最小權限與記憶體快取：所有 installation token 均限定單一 repo 與白名單內權限，
   只快取於記憶體至 expires_at 前 5 分鐘，絕不寫入磁碟、日誌或例外訊息。
4. 失敗不靜默退回：任何失敗一律丟出經去敏處理的 GhAppError，絕不讀取 GH_TOKEN／
   GITHUB_TOKEN 或呼叫 gh／git 個人憑證。
"""

from __future__ import annotations

import base64
import errno
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple, Union

from agoralib import executables, parties, quota

CONFIG_ENV = "AGORA_GITHUB_APP_CONFIG"
DEFAULT_CONFIG_FILENAME = "github-app.json"

API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "agora"
DEFAULT_TIMEOUT = 30
# 四次各最多 7 秒，加上 2、4、8 秒退避，名義預算 42 秒。
BOT_IDENTITY_TIMEOUT = 7
BOT_IDENTITY_RETRY_DELAYS = (2, 4, 8)
OPENSSL_TIMEOUT = 30
TOKEN_REFRESH_MARGIN_SECONDS = 300  # 快取到 expires_at 前 5 分鐘

# 權限白名單（MVP 僅開放 metadata: read 與 issues: read|write，集中維護以便日後擴充）
ALLOWED_PERMISSIONS: Mapping[str, FrozenSet[str]] = {
    "metadata": frozenset({"read"}),
    "issues": frozenset({"read", "write"}),
}
HANDOFF_ALLOWED_PERMISSIONS: Mapping[str, FrozenSet[str]] = {
    "contents": frozenset({"write"}),
    "metadata": frozenset({"read"}),
}
HANDOFF_CONFIG_FILENAME = "handoff-app.json"
APPROVAL_ALLOWED_PERMISSIONS: Mapping[str, FrozenSet[str]] = {
    "issues": frozenset({"read"}),
    "metadata": frozenset({"read"}),
}
APPROVAL_CONFIG_ENV = "AGORA_APPROVAL_APP_CONFIG"
APPROVAL_CONFIG_FILENAME = "approval-app.json"

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_PRIVATE_KEY_HEADER_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_JWT_INLINE_RE = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![A-Za-z0-9_-])")

_CACHE_LOCK = threading.Lock()
# 模組層級記憶體快取（僅駐留記憶體，不落地）
_INSTALLATION_CACHE: Dict[Tuple[str, str, str], int] = {}
_TOKEN_CACHE: Dict[Tuple[int, str, FrozenSet[Tuple[str, str]]], Tuple[str, float]] = {}
_BOT_IDENTITY_CACHE: Dict[str, Dict[str, Any]] = {}


def _sanitize_message(message: str, *secrets: Optional[str]) -> str:
    """確保所有錯誤訊息都不含私鑰、JWT 或權杖。"""
    text = str(message)
    for secret in secrets:
        if secret and isinstance(secret, str):
            text = text.replace(secret, "[REDACTED]")
    text = _PRIVATE_KEY_BLOCK_RE.sub("[REDACTED]", text)
    text = _PRIVATE_KEY_HEADER_RE.sub("[REDACTED]", text)
    text = _JWT_INLINE_RE.sub("[REDACTED]", text)
    return parties.redact(text)


class GhAppError(RuntimeError):
    """GitHub App 設定、簽章或 API 失敗。所有訊息皆經去敏處理。"""

    def __init__(self, message: str, *, status_code: Optional[int] = None, secrets: Tuple[str, ...] = (),
                 transient: bool = False):
        self.status_code = status_code
        self.transient = transient or (status_code is not None and 500 <= status_code < 600)
        super().__init__(_sanitize_message(message, *secrets))


@dataclass(frozen=True)
class AppConfig:
    """GitHub App 全域設定（~/.agora/github-app.json）。"""

    app_id: str
    slug: str
    private_key_path: Path


def config_path(path: Optional[Union[str, Path]] = None) -> Path:
    """回傳 GitHub App 設定檔路徑（依明確參數 > 環境變數 > ~/.agora/github-app.json）。"""
    if path is not None:
        return Path(path).expanduser()
    env_path = os.environ.get(CONFIG_ENV)
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".agora" / DEFAULT_CONFIG_FILENAME


def approval_config_path(path: Optional[Union[str, Path]] = None) -> Path:
    """回傳唯讀核准 GitHub App 設定檔路徑（明確參數 > 環境變數 > ~/.agora/approval-app.json）。"""
    if path is not None:
        return Path(path).expanduser()
    env_path = os.environ.get(APPROVAL_CONFIG_ENV)
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".agora" / APPROVAL_CONFIG_FILENAME


def validate_api_url(url_or_path: str) -> str:
    """驗證請求目標嚴格屬於 https://api.github.com 且無額外使用者資訊或自訂連接埠。"""
    if not isinstance(url_or_path, str) or not url_or_path.strip():
        raise GhAppError("GitHub API 目的地不可為空")
    candidate = url_or_path.strip()
    if candidate.startswith("/"):
        candidate = f"{API_BASE}{candidate}"
    parsed = urllib.parse.urlsplit(candidate)
    base = urllib.parse.urlsplit(API_BASE)
    if (
        parsed.scheme != base.scheme
        or parsed.netloc.lower() != base.netloc.lower()
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
        or not parsed.path.startswith("/")
    ):
        raise GhAppError("GitHub API 目的地不在允許的 api.github.com 網域，已拒絕請求。")
    return candidate


def validate_private_key_path(
    raw_path: Union[str, Path],
    *,
    workspace: Optional[Union[str, Path]] = None,
) -> Path:
    """驗證私鑰路徑為存在檔案的絕對路徑，且（若提供 workspace）不在工作區內。

    不讀取私鑰內容進 Python。
    """
    if isinstance(raw_path, Path):
        text = os.fspath(raw_path)
    elif isinstance(raw_path, str):
        text = raw_path
    else:
        raise GhAppError("private_key_path 必須是絕對路徑字串")
    if not text or not text.strip() or _CONTROL_RE.search(text):
        raise GhAppError("private_key_path 無效（不可為空或含控制字元）")

    key_path = Path(text)
    if not key_path.is_absolute():
        raise GhAppError(f"private_key_path 必須是絕對路徑：{text}")

    if workspace is not None:
        ws_path = Path(workspace)
        if executables.is_within(key_path, ws_path):
            raise GhAppError("private_key_path 不可位於工作區內，請移至工作區外（例如 ~/.agora/github-app/）")

    try:
        exists = key_path.exists()
        is_file = key_path.is_file()
    except OSError as exc:
        raise GhAppError(f"無法檢查 private_key_path：{exc}") from exc

    if not exists or not is_file:
        raise GhAppError(f"private_key_path 不存在或不是檔案：{key_path}")

    try:
        resolved = key_path.resolve()
    except OSError as exc:
        raise GhAppError(f"無法解析 private_key_path：{exc}") from exc

    if workspace is not None and executables.is_within(resolved, Path(workspace)):
        raise GhAppError("private_key_path 解析後位於工作區內，請移至工作區外（例如 ~/.agora/github-app/）")

    return resolved


def _validate_app_id(raw_id: Any) -> str:
    if isinstance(raw_id, bool):
        raise GhAppError("GitHub App 設定的 app_id 無效")
    if isinstance(raw_id, int):
        if raw_id <= 0:
            raise GhAppError("GitHub App 設定的 app_id 必須是正整數或非空字串")
        return str(raw_id)
    if isinstance(raw_id, str):
        cleaned = raw_id.strip()
        if cleaned and not _CONTROL_RE.search(cleaned) and not any(ch.isspace() for ch in cleaned):
            return cleaned
    raise GhAppError("GitHub App 設定的 app_id 必須是正整數或非空字串")


def _validate_slug(raw_slug: Any) -> str:
    if not isinstance(raw_slug, str):
        raise GhAppError("GitHub App 設定的 slug 必須是非空字串")
    cleaned = raw_slug.strip()
    if not cleaned or not _SLUG_RE.fullmatch(cleaned):
        raise GhAppError(f"GitHub App 設定的 slug 格式無效：{raw_slug!r}")
    return cleaned


def _validate_repo_segment(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise GhAppError(f"{field} 必須是非空字串")
    cleaned = value.strip()
    if not cleaned or cleaned in (".", "..") or not _REPO_SEGMENT_RE.fullmatch(cleaned):
        raise GhAppError(f"{field} 格式無效：{value!r}")
    return cleaned


def load_config(
    path: Optional[Union[str, Path]] = None,
    *,
    workspace: Optional[Union[str, Path]] = None,
) -> AppConfig:
    """從全域設定檔載入並驗證 GitHub App 設定（不讀取私鑰內容）。"""
    cfg_path = config_path(path)
    try:
        raw_text = cfg_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise GhAppError(
            f"找不到 GitHub App 設定檔：{cfg_path}（請建立設定檔或設定 {CONFIG_ENV}）"
        ) from exc
    except OSError as exc:
        raise GhAppError(f"無法讀取 GitHub App 設定檔 {cfg_path}：{exc}") from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise GhAppError(f"GitHub App 設定檔 JSON 格式錯誤（{cfg_path}）：{exc}") from exc

    if not isinstance(data, dict):
        raise GhAppError(f"GitHub App 設定檔必須是 JSON 物件：{cfg_path}")

    missing = [key for key in ("app_id", "slug", "private_key_path") if key not in data]
    if missing:
        raise GhAppError(f"GitHub App 設定檔缺少必要欄位：{', '.join(missing)}")

    app_id = _validate_app_id(data["app_id"])
    slug = _validate_slug(data["slug"])
    key_path = validate_private_key_path(data["private_key_path"], workspace=workspace)
    return AppConfig(app_id=app_id, slug=slug, private_key_path=key_path)


def _git_install_roots_from_exec_path(excluded_roots: Tuple[Path, ...]) -> List[Path]:
    """從 `git --exec-path` 推得 Windows Git 安裝根目錄候選清單。"""
    git = executables.resolve_trusted_executable("git", executables.git_excluded_roots(*excluded_roots))
    if git is None:
        return []
    try:
        proc = subprocess.run(
            [str(git), "--exec-path"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            stdin=subprocess.DEVNULL,
            **quota.NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    raw = (proc.stdout or "").strip()
    if not raw:
        return []
    exec_path = Path(raw)
    if not exec_path.is_absolute():
        return []
    roots: List[Path] = []
    # 典型路徑：<Git>/mingw64/libexec/git-core 或 <Git>/libexec/git-core
    for candidate in (exec_path.parent.parent.parent, exec_path.parent.parent, exec_path.parent):
        if candidate not in roots:
            roots.append(candidate)
    return roots


def _windows_openssl_candidates(excluded_roots: Tuple[Path, ...]) -> List[Path]:
    """依序產生 Windows Git for Windows 與 Program Files 的 openssl.exe 候選絕對路徑。"""
    candidates: List[Path] = []
    seen = set()

    def add_git_root(root: Path) -> None:
        for rel in (Path("usr") / "bin" / "openssl.exe", Path("mingw64") / "bin" / "openssl.exe"):
            cand = root / rel
            key = os.path.normcase(os.fspath(cand))
            if key not in seen:
                seen.add(key)
                candidates.append(cand)

    for root in _git_install_roots_from_exec_path(excluded_roots):
        add_git_root(root)

    program_dirs: List[str] = []
    for env_key, fallback in (
        ("ProgramFiles", r"C:\Program Files"),
        ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    ):
        val = os.environ.get(env_key) or fallback
        if val and val not in program_dirs:
            program_dirs.append(val)
    for base in program_dirs:
        add_git_root(Path(base) / "Git")

    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        add_git_root(Path(local_appdata) / "Programs" / "Git")

    return candidates


def find_openssl(*, workspace: Optional[Union[str, Path]] = None) -> str:
    """尋找可信的 openssl 絕對路徑；找不到即丟出 GhAppError，絕不退回其他簽章方式。"""
    excluded_roots = (Path.cwd(),)
    if workspace is not None:
        excluded_roots += (Path(workspace),)
    found = executables.resolve_trusted_executable("openssl", excluded_roots)
    if found is not None:
        return str(found)

    if sys.platform.startswith("win"):
        for candidate in _windows_openssl_candidates(excluded_roots):
            resolved = executables.resolve_executable(candidate, excluded_roots)
            if resolved is not None:
                return str(resolved)

    raise GhAppError(
        "找不到可用的 openssl 執行檔（已檢查 PATH"
        + (" 與 Git for Windows／Program Files 路徑" if sys.platform.startswith("win") else "")
        + "）；請安裝 OpenSSL（Windows 可安裝 Git for Windows），Agora 不會退回其他簽章方式。"
    )


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _now_ts(now: Optional[Union[int, float, datetime]] = None) -> float:
    if now is None:
        return time.time()
    if isinstance(now, datetime):
        dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(now, bool) or not isinstance(now, (int, float)):
        raise GhAppError("now 必須是數值時間戳或 datetime")
    return float(now)


def _parse_iso_utc(value: Any, field: str) -> float:
    if not isinstance(value, str) or not value.strip():
        raise GhAppError(f"GitHub API 回應缺少有效的 {field}")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise GhAppError(f"GitHub API 回應的 {field} 時間格式無效") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def create_jwt(
    app_id: Union[str, int],
    private_key_path: Union[str, Path],
    *,
    now: Optional[Union[int, float, datetime]] = None,
    workspace: Optional[Union[str, Path]] = None,
    openssl_path: Optional[str] = None,
    timeout: int = OPENSSL_TIMEOUT,
) -> str:
    """以 openssl dgst -sha256 -sign 簽發 GitHub App RS256 JWT。"""
    validated_id = _validate_app_id(app_id)
    key_path = validate_private_key_path(private_key_path, workspace=workspace)
    openssl_bin = openssl_path if openssl_path is not None else find_openssl(workspace=workspace)
    if not openssl_bin or not Path(openssl_bin).is_absolute():
        raise GhAppError("openssl 路徑必須是絕對路徑")

    ts = int(_now_ts(now))
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {
        "iat": ts - 60,
        "exp": ts + 540,
        "iss": validated_id,
    }
    header_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")

    cmd = [openssl_bin, "dgst", "-sha256", "-sign", str(key_path)]
    try:
        proc = subprocess.run(
            cmd,
            input=signing_input,
            capture_output=True,
            timeout=timeout,
            **quota.NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise GhAppError(f"openssl 簽章逾時（>{timeout}s）") from exc
    except OSError as exc:
        raise GhAppError(f"無法執行 openssl 簽章：{exc}") from exc

    if proc.returncode != 0 or not proc.stdout:
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        detail = f"（{stderr[:200]}）" if stderr else ""
        raise GhAppError(
            f"openssl 簽章失敗（exit {proc.returncode}），請確認私鑰檔案為有效的 RSA PEM 私鑰{detail}",
            secrets=(signing_input.decode("ascii"),),
        )

    signature_b64 = _b64url(proc.stdout)
    return f"{header_b64}.{payload_b64}.{signature_b64}"


def validate_permissions(permissions: Mapping[str, str]) -> Dict[str, str]:
    """檢查請求權限是否在白名單（ALLOWED_PERMISSIONS）內。"""
    if not isinstance(permissions, Mapping) or not permissions:
        raise GhAppError("permissions 必須是非空的權限對應表（dict）")

    normalized: Dict[str, str] = {}
    for scope, level in permissions.items():
        if not isinstance(scope, str) or not isinstance(level, str):
            raise GhAppError("permissions 的鍵與值都必須是字串")
        if scope not in ALLOWED_PERMISSIONS:
            allowed_scopes = ", ".join(sorted(ALLOWED_PERMISSIONS))
            raise GhAppError(
                f"不允許的 GitHub App 權限範圍：{scope!r}（目前白名單僅允許：{allowed_scopes}）"
            )
        allowed_levels = ALLOWED_PERMISSIONS[scope]
        if level not in allowed_levels:
            levels_text = ", ".join(sorted(allowed_levels))
            raise GhAppError(
                f"權限 {scope!r} 不允許等級 {level!r}（僅允許：{levels_text}）"
            )
        normalized[scope] = level
    return dict(sorted(normalized.items()))


def _freeze_permissions(permissions: Mapping[str, str]) -> FrozenSet[Tuple[str, str]]:
    return frozenset(permissions.items())


def _extract_http_error_detail(exc: urllib.error.HTTPError, *secrets: str) -> str:
    raw = ""
    try:
        body = exc.read()
        if isinstance(body, bytes):
            raw = body.decode("utf-8", errors="replace").strip()
        elif isinstance(body, str):
            raw = body.strip()
    except Exception:
        raw = ""
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
            raw = parsed["message"].strip()
    except json.JSONDecodeError:
        pass
    cleaned = _sanitize_message(" ".join(raw.split()), *secrets)
    return cleaned[:240]


def _http_error_message(
    status: int,
    *,
    context: str,
    detail: str,
    owner: Optional[str] = None,
    repo: Optional[str] = None,
    slug: Optional[str] = None,
) -> str:
    suffix = f"（GitHub 回應：{detail}）" if detail else ""
    if status == 401:
        return (
            "GitHub App 驗證失敗（HTTP 401）：App ID 或私鑰錯誤（或本機時鐘偏移），"
            f"請檢查 ~/.agora/{DEFAULT_CONFIG_FILENAME} 的 app_id 與 private_key_path{suffix}。"
        )
    if status == 403:
        return (
            "GitHub App 權限不足（HTTP 403）：請確認 App 已核准所需權限且允許存取目標 repository"
            f"{suffix}。"
        )
    if status == 404:
        if context == "bot_identity" and slug:
            return (
                f"找不到 GitHub App bot 帳號 {slug}[bot]（HTTP 404）："
                f"請檢查 slug 是否正確，並確認 App 已建立且安裝{suffix}。"
            )
        target = f" {owner}/{repo}" if owner and repo else "該 repository"
        return (
            f"找不到 GitHub App 安裝資訊（HTTP 404）：App 可能未安裝在{target}，"
            f"或該 repository 不存在{suffix}。"
        )
    return f"GitHub API 請求失敗（HTTP {status}）{suffix}。"


def _is_transient_network_error(error: Any) -> bool:
    return isinstance(error, (socket.gaierror, TimeoutError, ConnectionRefusedError, ConnectionResetError)) or (
        isinstance(error, OSError)
        and error.errno in (errno.ETIMEDOUT, errno.ECONNREFUSED, errno.ECONNRESET, 10060, 10061, 10054)
    )


def _request_json(
    method: str,
    path: str,
    *,
    bearer_token: Optional[str] = None,
    body: Optional[Mapping[str, Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
    opener: Optional[Callable[..., Any]] = None,
    context: str = "api",
    owner: Optional[str] = None,
    repo: Optional[str] = None,
    slug: Optional[str] = None,
    reject_redirects: bool = False,
) -> Dict[str, Any]:
    url = validate_api_url(path)
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
    }
    secrets: Tuple[str, ...] = ()
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
        secrets = (bearer_token,)

    data_bytes: Optional[bytes] = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(body, separators=(",", ":")).encode("utf-8")

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    call = opener if opener is not None else urllib.request.urlopen

    try:
        resp = call(req, timeout=timeout)
        with resp:
            status = getattr(resp, "status", None)
            if status is None and callable(getattr(resp, "getcode", None)):
                status = resp.getcode()
            if reject_redirects and isinstance(status, int) and 300 <= status < 400:
                raise GhAppError(
                    f"GitHub API 回傳重導向（HTTP {status}），已拒絕跟隨。",
                    status_code=status,
                    secrets=secrets,
                )
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        with exc:
            detail = _extract_http_error_detail(exc, *secrets)
        if reject_redirects and 300 <= exc.code < 400:
            raise GhAppError(
                f"GitHub API 回傳重導向（HTTP {exc.code}），已拒絕跟隨。",
                status_code=exc.code,
                secrets=secrets,
            ) from exc
        msg = _http_error_message(
            exc.code,
            context=context,
            detail=detail,
            owner=owner,
            repo=repo,
            slug=slug,
        )
        raise GhAppError(msg, status_code=exc.code, secrets=secrets) from exc
    except urllib.error.URLError as exc:
        raise GhAppError(
            f"無法連線至 GitHub API：{exc.reason}",
            secrets=secrets,
            transient=_is_transient_network_error(exc.reason),
        ) from exc
    except (TimeoutError, OSError) as exc:
        raise GhAppError(
            f"GitHub API 請求發生網路錯誤：{exc}",
            secrets=secrets,
            transient=_is_transient_network_error(exc),
        ) from exc

    try:
        text = raw_bytes.decode("utf-8") if isinstance(raw_bytes, (bytes, bytearray)) else str(raw_bytes)
        parsed = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GhAppError("無法解析 GitHub API 的 JSON 回應", secrets=secrets) from exc

    if not isinstance(parsed, dict):
        raise GhAppError("GitHub API 回應格式非預期（必須為 JSON 物件）", secrets=secrets)
    return parsed


def clear_cache() -> None:
    """清除所有模組層級的記憶體快取（installation、token、bot identity）。"""
    with _CACHE_LOCK:
        _INSTALLATION_CACHE.clear()
        _TOKEN_CACHE.clear()
        _BOT_IDENTITY_CACHE.clear()


def _resolve_config(
    config: Optional[AppConfig] = None,
    config_file: Optional[Union[str, Path]] = None,
    workspace: Optional[Union[str, Path]] = None,
) -> AppConfig:
    if config is not None:
        if workspace is not None:
            validate_private_key_path(config.private_key_path, workspace=workspace)
        return config
    return load_config(config_file, workspace=workspace)


def _fetch_installation_id(
    cfg: AppConfig,
    owner: str,
    repo: str,
    *,
    cache: Dict[Tuple[str, str, str], int],
    lock: threading.Lock,
    workspace: Optional[Union[str, Path]] = None,
    now: Optional[Union[int, float, datetime]] = None,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
    openssl_path: Optional[str] = None,
    reject_redirects: bool = False,
) -> int:
    owner_clean = _validate_repo_segment(owner, "owner")
    repo_clean = _validate_repo_segment(repo, "repo")
    cache_key = (cfg.app_id, owner_clean.lower(), repo_clean.lower())

    with lock:
        cached = cache.get(cache_key)
    if cached is not None:
        return cached

    jwt_token = create_jwt(
        cfg.app_id,
        cfg.private_key_path,
        now=now,
        workspace=workspace,
        openssl_path=openssl_path,
        timeout=min(timeout, OPENSSL_TIMEOUT) if timeout > 0 else OPENSSL_TIMEOUT,
    )
    owner_q = urllib.parse.quote(owner_clean, safe="")
    repo_q = urllib.parse.quote(repo_clean, safe="")
    data = _request_json(
        "GET",
        f"/repos/{owner_q}/{repo_q}/installation",
        bearer_token=jwt_token,
        timeout=timeout,
        opener=opener,
        context="installation",
        owner=owner_clean,
        repo=repo_clean,
        reject_redirects=reject_redirects,
    )
    inst_id = data.get("id")
    if type(inst_id) is not int or inst_id <= 0:
        raise GhAppError("GitHub API 回應的 installation id 無效")

    with lock:
        cache[cache_key] = inst_id
    return inst_id


def _fetch_installation_token(
    cfg: AppConfig,
    owner: str,
    repo: str,
    permissions: Mapping[str, str],
    *,
    installation_cache: Dict[Tuple[str, str, str], int],
    token_cache: Dict[Tuple[int, str, FrozenSet[Tuple[str, str]]], Tuple[str, float]],
    lock: threading.Lock,
    workspace: Optional[Union[str, Path]] = None,
    now: Optional[Union[int, float, datetime]] = None,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
    openssl_path: Optional[str] = None,
) -> str:
    validated_perms = validate_permissions(permissions)
    owner_clean = _validate_repo_segment(owner, "owner")
    repo_clean = _validate_repo_segment(repo, "repo")
    current_ts = _now_ts(now)

    inst_id = _fetch_installation_id(
        cfg,
        owner_clean,
        repo_clean,
        cache=installation_cache,
        lock=lock,
        workspace=workspace,
        now=current_ts,
        opener=opener,
        timeout=timeout,
        openssl_path=openssl_path,
    )
    cache_key = (inst_id, repo_clean.lower(), _freeze_permissions(validated_perms))

    with lock:
        cached = token_cache.get(cache_key)
    if cached is not None:
        cached_token, expires_at_ts = cached
        if current_ts < expires_at_ts - TOKEN_REFRESH_MARGIN_SECONDS:
            return cached_token

    jwt_token = create_jwt(
        cfg.app_id,
        cfg.private_key_path,
        now=current_ts,
        workspace=workspace,
        openssl_path=openssl_path,
        timeout=min(timeout, OPENSSL_TIMEOUT) if timeout > 0 else OPENSSL_TIMEOUT,
    )
    data = _request_json(
        "POST",
        f"/app/installations/{inst_id}/access_tokens",
        bearer_token=jwt_token,
        body={"repositories": [repo_clean], "permissions": validated_perms},
        timeout=timeout,
        opener=opener,
        context="access_token",
        owner=owner_clean,
        repo=repo_clean,
    )
    token = data.get("token")
    if not isinstance(token, str) or not token.strip():
        raise GhAppError("GitHub API 回應缺少有效的 installation token")
    expires_at_ts = _parse_iso_utc(data.get("expires_at"), "expires_at")

    with lock:
        token_cache[cache_key] = (token, expires_at_ts)
    return token


def _fetch_bot_identity(
    cfg: AppConfig,
    *,
    cache: Dict[str, Dict[str, Any]],
    lock: threading.Lock,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    cache_key = cfg.slug.lower()
    with lock:
        cached = cache.get(cache_key)
    if cached is not None:
        return dict(cached)

    bot_login = f"{cfg.slug}[bot]"
    user_q = urllib.parse.quote(bot_login, safe="")
    for delay in (*BOT_IDENTITY_RETRY_DELAYS, None):
        try:
            data = _request_json(
                "GET",
                f"/users/{user_q}",
                timeout=min(timeout, BOT_IDENTITY_TIMEOUT),
                opener=opener,
                context="bot_identity",
                slug=cfg.slug,
            )
        except GhAppError as exc:
            if not exc.transient or delay is None:
                raise
            time.sleep(delay)
        else:
            break
    bot_id = data.get("id")
    if type(bot_id) is not int or bot_id <= 0:
        raise GhAppError("GitHub API 回應的 bot user id 無效")

    identity = {
        "id": bot_id,
        "name": bot_login,
        "email": f"{bot_id}+{bot_login}@users.noreply.github.com",
    }
    with lock:
        cache[cache_key] = identity
    return dict(identity)


def installation_id_for(
    owner: str,
    repo: str,
    *,
    config: Optional[AppConfig] = None,
    config_file: Optional[Union[str, Path]] = None,
    workspace: Optional[Union[str, Path]] = None,
    now: Optional[Union[int, float, datetime]] = None,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
    openssl_path: Optional[str] = None,
) -> int:
    """查詢指定 repository 的 GitHub App installation id（僅快取在記憶體）。"""
    cfg = _resolve_config(config, config_file, workspace)
    return _fetch_installation_id(
        cfg,
        owner,
        repo,
        cache=_INSTALLATION_CACHE,
        lock=_CACHE_LOCK,
        workspace=workspace,
        now=now,
        opener=opener,
        timeout=timeout,
        openssl_path=openssl_path,
    )


def installation_token(
    owner: str,
    repo: str,
    permissions: Mapping[str, str],
    *,
    config: Optional[AppConfig] = None,
    config_file: Optional[Union[str, Path]] = None,
    workspace: Optional[Union[str, Path]] = None,
    now: Optional[Union[int, float, datetime]] = None,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
    openssl_path: Optional[str] = None,
) -> str:
    """取得限定單一 repository 與白名單權限的 installation access token（僅快取在記憶體）。"""
    validate_permissions(permissions)
    cfg = _resolve_config(config, config_file, workspace)
    return _fetch_installation_token(
        cfg,
        owner,
        repo,
        permissions,
        installation_cache=_INSTALLATION_CACHE,
        token_cache=_TOKEN_CACHE,
        lock=_CACHE_LOCK,
        workspace=workspace,
        now=now,
        opener=opener,
        timeout=timeout,
        openssl_path=openssl_path,
    )


def bot_identity(
    *,
    config: Optional[AppConfig] = None,
    config_file: Optional[Union[str, Path]] = None,
    workspace: Optional[Union[str, Path]] = None,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    """查詢 GitHub App 的 bot 身分（name 與 noreply email，僅快取在記憶體）。"""
    cfg = _resolve_config(config, config_file, workspace)
    return _fetch_bot_identity(
        cfg,
        cache=_BOT_IDENTITY_CACHE,
        lock=_CACHE_LOCK,
        opener=opener,
        timeout=timeout,
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A moved repo must be checked again, and its token must never follow a redirect.
        return None


_HandoffNoRedirect = _NoRedirectHandler


def _no_redirect_opener():
    return urllib.request.build_opener(_NoRedirectHandler()).open


_handoff_api_opener = _no_redirect_opener


def _scoped_repo_id_installation_token(
    owner: str,
    repo: str,
    repo_id: int,
    *,
    config_path_value: Path,
    allowed_permissions: Mapping[str, FrozenSet[str]],
    label: str,
    workspace: Path,
    now: Optional[Union[int, float, datetime]] = None,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
    openssl_path: Optional[str] = None,
    require_private_in_token: bool = False,
) -> str:
    if type(repo_id) is not int or repo_id <= 0:
        raise GhAppError(f"{label} repository ID 必須是正整數")
    if executables.is_within(config_path_value, workspace):
        raise GhAppError(f"{label} App 設定檔必須位於工作區外")
    cfg = load_config(config_path_value, workspace=workspace)
    effective_opener = opener if opener is not None else _no_redirect_opener()
    current_ts = _now_ts(now)
    installation_id = _fetch_installation_id(
        cfg,
        owner,
        repo,
        cache={},
        lock=threading.Lock(),
        workspace=workspace,
        now=current_ts,
        opener=effective_opener,
        timeout=timeout,
        openssl_path=openssl_path,
        reject_redirects=True,
    )
    jwt_kwargs: Dict[str, Any] = {"workspace": workspace}
    if now is not None:
        jwt_kwargs["now"] = current_ts
    if openssl_path is not None:
        jwt_kwargs["openssl_path"] = openssl_path
    jwt_token = create_jwt(cfg.app_id, cfg.private_key_path, **jwt_kwargs)
    permissions = {name: next(iter(levels)) for name, levels in allowed_permissions.items()}
    data = _request_json(
        "POST",
        f"/app/installations/{installation_id}/access_tokens",
        bearer_token=jwt_token,
        body={"repository_ids": [repo_id], "permissions": permissions},
        timeout=timeout,
        opener=effective_opener,
        context="access_token",
        owner=owner,
        repo=repo,
        reject_redirects=True,
    )
    token = data.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
        raise GhAppError(f"GitHub API 回應缺少有效的 {label} installation token")
    if _parse_iso_utc(data.get("expires_at"), "expires_at") <= current_ts:
        raise GhAppError(f"GitHub API 回傳的 {label} installation token 已過期", secrets=(token,))
    returned_perms = data.get("permissions")
    if returned_perms != permissions:
        raise GhAppError(f"GitHub API 回傳的 {label} installation token 權限與縮權請求不符", secrets=(token,))
    selection = data.get("repository_selection")
    if selection is not None and selection != "selected":
        raise GhAppError(f"GitHub API 回傳的 {label} installation token repository_selection 必須為 selected", secrets=(token,))
    repositories = data.get("repositories")
    if repositories is not None:
        if (
            not isinstance(repositories, list)
            or len(repositories) != 1
            or not isinstance(repositories[0], dict)
            or repositories[0].get("id") != repo_id
        ):
            raise GhAppError(f"GitHub API 回傳的 {label} installation token repository 範圍不符", secrets=(token,))
        if require_private_in_token and "private" in repositories[0] and repositories[0].get("private") is not True:
            raise GhAppError(f"GitHub API 回傳的 {label} installation token 目標 repository 非 private", secrets=(token,))
    return token


def handoff_installation_token(owner: str, repo: str, repo_id: int, *, workspace: Path,
                               opener: Optional[Callable[..., Any]] = None) -> str:
    """Mint a fresh, single-repository Contents token using the user-level handoff App."""
    return _scoped_repo_id_installation_token(
        owner,
        repo,
        repo_id,
        config_path_value=Path.home() / ".agora" / HANDOFF_CONFIG_FILENAME,
        allowed_permissions=HANDOFF_ALLOWED_PERMISSIONS,
        label="handoff",
        workspace=workspace,
        opener=opener,
    )


def handoff_repository(owner: str, repo: str, token: str, *,
                       opener: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """Read live repository metadata using only the supplied handoff installation token."""
    owner_q = urllib.parse.quote(_validate_repo_segment(owner, "owner"), safe="")
    repo_q = urllib.parse.quote(_validate_repo_segment(repo, "repo"), safe="")
    return _request_json(
        "GET", f"/repos/{owner_q}/{repo_q}", bearer_token=token,
        opener=opener if opener is not None else _no_redirect_opener(),
        reject_redirects=True,
    )


def approval_installation_token(
    owner: str,
    repo: str,
    repo_id: int,
    *,
    workspace: Path,
    config_file: Optional[Union[str, Path]] = None,
    now: Optional[Union[int, float, datetime]] = None,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
    openssl_path: Optional[str] = None,
) -> str:
    """使用獨立使用者層設定簽發單一 repo（固定 repo_id）且唯讀（issues: read, metadata: read）的 token。"""
    return _scoped_repo_id_installation_token(
        owner,
        repo,
        repo_id,
        config_path_value=approval_config_path(config_file),
        allowed_permissions=APPROVAL_ALLOWED_PERMISSIONS,
        label="approval",
        workspace=workspace,
        now=now,
        opener=opener,
        timeout=timeout,
        openssl_path=openssl_path,
        require_private_in_token=True,
    )


def approval_repository(
    owner: str,
    repo: str,
    token: str,
    *,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    """以唯讀 approval token 查詢 repository 即時中繼資料（拒絕重導向）。"""
    owner_q = urllib.parse.quote(_validate_repo_segment(owner, "owner"), safe="")
    repo_q = urllib.parse.quote(_validate_repo_segment(repo, "repo"), safe="")
    return _request_json(
        "GET",
        f"/repos/{owner_q}/{repo_q}",
        bearer_token=token,
        timeout=timeout,
        opener=opener if opener is not None else _no_redirect_opener(),
        context="approval_repo",
        owner=owner,
        repo=repo,
        reject_redirects=True,
    )


def approval_issue(
    owner: str,
    repo: str,
    issue: int,
    token: str,
    *,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    """以唯讀 approval token 查詢指定 issue 中繼資料（拒絕重導向）。"""
    if type(issue) is not int or issue <= 0:
        raise GhAppError("issue 編號必須是正整數")
    owner_q = urllib.parse.quote(_validate_repo_segment(owner, "owner"), safe="")
    repo_q = urllib.parse.quote(_validate_repo_segment(repo, "repo"), safe="")
    return _request_json(
        "GET",
        f"/repos/{owner_q}/{repo_q}/issues/{issue}",
        bearer_token=token,
        timeout=timeout,
        opener=opener if opener is not None else _no_redirect_opener(),
        context="approval_issue",
        owner=owner,
        repo=repo,
        reject_redirects=True,
    )


def approval_issue_comment(
    owner: str,
    repo: str,
    comment_id: int,
    token: str,
    *,
    opener: Optional[Callable[..., Any]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    """以唯讀 approval token 讀回單則 issue 留言（拒絕重導向）。"""
    if type(comment_id) is not int or comment_id <= 0:
        raise GhAppError("comment_id 必須是正整數")
    owner_q = urllib.parse.quote(_validate_repo_segment(owner, "owner"), safe="")
    repo_q = urllib.parse.quote(_validate_repo_segment(repo, "repo"), safe="")
    return _request_json(
        "GET",
        f"/repos/{owner_q}/{repo_q}/issues/comments/{comment_id}",
        bearer_token=token,
        timeout=timeout,
        opener=opener if opener is not None else _no_redirect_opener(),
        context="approval_comment",
        owner=owner,
        repo=repo,
        reject_redirects=True,
    )


class GhAppClient:
    """持有獨立記憶體快取的 GitHub App 客戶端（供批次 2／3 與測試隔離使用）。"""

    def __init__(
        self,
        config: AppConfig,
        *,
        workspace: Optional[Union[str, Path]] = None,
        opener: Optional[Callable[..., Any]] = None,
        timeout: int = DEFAULT_TIMEOUT,
        openssl_path: Optional[str] = None,
    ):
        if workspace is not None:
            validate_private_key_path(config.private_key_path, workspace=workspace)
        self.config = config
        self.workspace = workspace
        self.opener = opener
        self.timeout = timeout
        self.openssl_path = openssl_path
        self._lock = threading.Lock()
        self._installation_cache: Dict[Tuple[str, str, str], int] = {}
        self._token_cache: Dict[Tuple[int, str, FrozenSet[Tuple[str, str]]], Tuple[str, float]] = {}
        self._bot_identity_cache: Dict[str, Dict[str, Any]] = {}

    @classmethod
    def from_config(
        cls,
        path: Optional[Union[str, Path]] = None,
        *,
        workspace: Optional[Union[str, Path]] = None,
        opener: Optional[Callable[..., Any]] = None,
        timeout: int = DEFAULT_TIMEOUT,
        openssl_path: Optional[str] = None,
    ) -> GhAppClient:
        return cls(
            load_config(path, workspace=workspace),
            workspace=workspace,
            opener=opener,
            timeout=timeout,
            openssl_path=openssl_path,
        )

    def create_jwt(self, *, now: Optional[Union[int, float, datetime]] = None) -> str:
        return create_jwt(
            self.config.app_id,
            self.config.private_key_path,
            now=now,
            workspace=self.workspace,
            openssl_path=self.openssl_path,
            timeout=min(self.timeout, OPENSSL_TIMEOUT) if self.timeout > 0 else OPENSSL_TIMEOUT,
        )

    def installation_id_for(
        self,
        owner: str,
        repo: str,
        *,
        now: Optional[Union[int, float, datetime]] = None,
    ) -> int:
        return _fetch_installation_id(
            self.config,
            owner,
            repo,
            cache=self._installation_cache,
            lock=self._lock,
            workspace=self.workspace,
            now=now,
            opener=self.opener,
            timeout=self.timeout,
            openssl_path=self.openssl_path,
        )

    def installation_token(
        self,
        owner: str,
        repo: str,
        permissions: Mapping[str, str],
        *,
        now: Optional[Union[int, float, datetime]] = None,
    ) -> str:
        return _fetch_installation_token(
            self.config,
            owner,
            repo,
            permissions,
            installation_cache=self._installation_cache,
            token_cache=self._token_cache,
            lock=self._lock,
            workspace=self.workspace,
            now=now,
            opener=self.opener,
            timeout=self.timeout,
            openssl_path=self.openssl_path,
        )

    def bot_identity(self) -> Dict[str, Any]:
        return _fetch_bot_identity(
            self.config,
            cache=self._bot_identity_cache,
            lock=self._lock,
            opener=self.opener,
            timeout=self.timeout,
        )

    def clear_cache(self) -> None:
        with self._lock:
            self._installation_cache.clear()
            self._token_cache.clear()
            self._bot_identity_cache.clear()
