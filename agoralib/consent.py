"""User-managed outbound consent records. Callers still need platform approval.

Only user-facing grant and revoke entry points should call the writers. Store
overrides are trusted caller settings, never workspace or discussion content.
"""

import json
import os
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote, urlsplit

from agoralib import config, snapshot

STORE_ENV = "AGORA_CONSENTS_PATH"
RECIPIENTS = frozenset({"claude", "antigravity", "codex"})
DEFAULT_DENY_PATHS = tuple(f"**/{pattern}" for pattern in (
    *snapshot.SECRET_PATTERNS, ".env*", "*.crt", "*.cer", "*.cert", "*.der",
    "*.ppk", "*.jks", "*.keystore", "id_ecdsa*", "id_dsa*",
    ".git", ".git/**", ".agora", ".ssh", ".aws", "credentials.json",
))
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_TOKEN = re.compile(
    r"(?P<link>\]\(\s*(?:<[^<>\r\n]+>|[^\s()]+))|"
    r"""(?P<quoted>`[^`\r\n]+`|"[^"\r\n]+"|(?<!\w)'[^'\r\n]+'|<[^<>\r\n]+>)|"""
    r"""(?P<bare>[^\s`"'<>()\[\]{},;、。，；！？：「」『』（）]+)"""
)
_DOTTED_NAME = re.compile(r"[\w@+.-]*\.[\w-][\w.-]*")
_URL = re.compile(r"^[a-z][a-z\d+.-]*://", re.I)


def _workspace_key(workspace):
    value = _text(os.fspath(workspace), "workspace")
    return os.path.normcase(str(Path(value).expanduser().resolve()))


def _store_path(workspace, store_path):
    value = store_path if store_path is not None else os.environ.get(STORE_ENV)
    path = Path.home() / ".agora" / "consents.json" if value is None else Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError("同意紀錄的儲存位置必須是絕對路徑")
    path = path.resolve()
    root = Path(workspace)
    lock_path = path.with_suffix(".lock").resolve()
    if path == lock_path:
        raise ValueError("同意紀錄與鎖檔必須使用不同檔案")
    if path.is_relative_to(root) or lock_path.is_relative_to(root):
        raise ValueError("同意紀錄及其鎖檔必須位於工作區外")
    return path


def _read_store(path):
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(records, dict):
        raise ValueError("同意紀錄檔必須是以工作區為鍵的 JSON 物件")
    return records


def _timestamp(value, field):
    if isinstance(value, str):
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError(f"{field} 必須是含時區的時間")
    return value.astimezone(timezone.utc)


def _now(value):
    return datetime.now(timezone.utc) if value is None else _timestamp(value, "now")


def _text(value, field):
    if not isinstance(value, str) or not value.strip() or _CONTROL.search(value):
        raise ValueError(f"{field} 必須是非空文字且不含控制字元")
    return value


def _strings(values, field, *, allow_empty=False):
    if isinstance(values, (str, bytes, Mapping)):
        raise ValueError(f"{field} 必須是文字清單")
    try:
        result = [_text(value, field) for value in values]
    except TypeError as exc:
        raise ValueError(f"{field} 必須是文字清單") from exc
    if not result and not allow_empty:
        raise ValueError(f"{field} 至少須有一項")
    return result


def _pattern(value):
    pattern = value.replace("\\", "/").rstrip("/")
    if not pattern or ":" in pattern or any(part in {"", ".", ".."} for part in pattern.split("/")):
        raise ValueError(f"glob 必須是工作區相對路徑：{value!r}")
    return pattern


def validate(record):
    """Raise ValueError unless the record has every required, valid field."""
    if not isinstance(record, Mapping):
        raise ValueError("同意紀錄必須是物件")
    try:
        workspace = _text(record["workspace"], "workspace")
        if not Path(workspace).is_absolute() or workspace != _workspace_key(workspace):
            raise ValueError("workspace 必須是正規化後的絕對路徑")
        _text(record["purpose"], "purpose")
        _text(record["granted_by"], "granted_by")
        for field in ("recipients", "data_classes", "allow_paths", "deny_paths"):
            if not isinstance(record[field], list):
                raise ValueError(f"{field} 必須是文字清單")
            _strings(record[field], field)
        if not set(record["recipients"]) <= RECIPIENTS:
            raise ValueError("接收方只能是 claude、antigravity 或 codex")
        for field in ("allow_paths", "deny_paths"):
            if any(_pattern(value) != value for value in record[field]):
                raise ValueError(f"{field} 必須使用正規化後的 glob")
        if not set(DEFAULT_DENY_PATHS) <= set(record["deny_paths"]):
            raise ValueError("deny_paths 缺少必要的機密排除規則")
        granted_at = _timestamp(record["granted_at"], "granted_at")
        if _timestamp(record["expires_at"], "expires_at") <= granted_at:
            raise ValueError("expires_at 必須晚於 granted_at")
        if record["revoked_at"] is not None and _timestamp(record["revoked_at"], "revoked_at") < granted_at:
            raise ValueError("revoked_at 不得早於 granted_at")
    except KeyError as exc:
        raise ValueError(f"同意紀錄缺少欄位：{exc.args[0]}") from exc
    except (OSError, RuntimeError, OverflowError) as exc:
        raise ValueError("同意紀錄的工作區路徑或時間無效") from exc


def grant(workspace, *, recipients, purpose, data_classes, allow_paths, granted_by,
          expires_at, deny_paths=(), now=None, store_path=None):
    """Store and return a user grant, replacing any prior grant for this workspace.

    Globs start at the workspace root. Use ** for multiple directory levels.
    An exclusion applies to its matches and every descendant of each match.
    """
    key = _workspace_key(workspace)
    allows = [_pattern(value) for value in _strings(allow_paths, "allow_paths")]
    denies = [_pattern(value) for value in _strings(deny_paths, "deny_paths", allow_empty=True)]
    record = {
        "workspace": key,
        "recipients": list(dict.fromkeys(_strings(recipients, "recipients"))),
        "purpose": _text(purpose, "purpose").strip(),
        "data_classes": list(dict.fromkeys(_strings(data_classes, "data_classes"))),
        "allow_paths": list(dict.fromkeys(allows)),
        "deny_paths": list(dict.fromkeys((*DEFAULT_DENY_PATHS, *denies))),
        "granted_by": _text(granted_by, "granted_by").strip(),
        "granted_at": _now(now).isoformat(),
        "expires_at": _timestamp(expires_at, "expires_at").isoformat(),
        "revoked_at": None,
    }
    validate(record)
    path = _store_path(key, store_path)
    with config._config_lock(path):
        records = _read_store(path)
        records[key] = record
        config._write_config(path, records)
    return record


def revoke(workspace, *, now=None, store_path=None):
    """Revoke the workspace grant, returning whether it changed."""
    key = _workspace_key(workspace)
    path = _store_path(key, store_path)
    with config._config_lock(path):
        records = _read_store(path)
        if key not in records:
            return False
        record = records[key]
        validate(record)
        if record["workspace"] != key:
            raise ValueError("同意紀錄的工作區與儲存鍵不符")
        if record["revoked_at"] is not None:
            return False
        record["revoked_at"] = _now(now).isoformat()
        validate(record)
        config._write_config(path, records)
    return True


def _inactive_reason(record, now):
    if record is None:
        return "沒有同意紀錄"
    try:
        validate(record)
    except ValueError as exc:
        return f"同意紀錄無效（{exc}）"
    if record["revoked_at"] is not None:
        return "同意紀錄已撤銷"
    if now >= _timestamp(record["expires_at"], "expires_at"):
        return "同意紀錄已過期"
    if now < _timestamp(record["granted_at"], "granted_at"):
        return "同意紀錄尚未生效"
    return None


def active(workspace, now=None, *, store_path=None):
    """Return the effective record, or None if missing, invalid, or unreadable."""
    try:
        key = _workspace_key(workspace)
        record = _read_store(_store_path(key, store_path)).get(key)
        if _inactive_reason(record, _now(now)) is None and record["workspace"] == key:
            return record
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError):
        return None
    return None


def _relative_path(root, value):
    """Find a path's lexical workspace entry before considering link targets."""
    value = value.replace("\\", "/")
    if os.name == "nt" and re.match(r"^//\?/[a-z]:/", value, re.I):
        value = value[4:]
    elif os.name == "nt" and value.upper().startswith("//?/UNC/"):
        value = "//" + value[8:]
    elif value.startswith(("//?/", "//./")):
        raise ValueError("不支援裝置命名空間路徑")
    path = Path(value)
    if value.startswith("~/"):
        path = path.expanduser()
    if path.is_absolute():
        return path.relative_to(root)
    if path.anchor or PureWindowsPath(value).drive:
        raise ValueError("路徑缺少可識別的絕對根目錄")
    return path


def _check_path_parts(path):
    if not path.parts or any(part == ".." or re.search(r"[:*?]", part) or _CONTROL.search(part)
                             for part in path.parts):
        raise ValueError("路徑必須指向工作區內的具體項目")
    if os.name == "nt" and any(part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
                              for part in path.parts):
        raise ValueError("路徑含有 Windows 的保留名稱或尾端空白／句點")


def _glob_matches(pattern, parts, *, include_descendants=False):
    """A single * stays in one component. A component ** spans zero or more."""
    positions = {0}
    for component in pattern.split("/"):
        if not positions:
            return False
        if component == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {i + 1 for i in positions if i < len(parts) and fnmatchcase(parts[i], component)}
    return bool(positions) if include_descendants else len(parts) in positions


def _path_issue(record, root, value):
    try:
        lexical = _relative_path(root, _text(os.fspath(value), "path"))
        _check_path_parts(lexical)
        resolved = (root / lexical).resolve().relative_to(root)
        _check_path_parts(resolved)
    except (OSError, RuntimeError, TypeError, ValueError):
        return f"路徑 {value!r} 無效或位於工作區外"

    for path in (lexical, resolved):
        parts = tuple(part.casefold() for part in path.parts)
        for pattern in record["deny_paths"]:
            if _glob_matches(pattern.casefold(), parts, include_descendants=True):
                return f"路徑 {value!r} 符合排除規則 {pattern!r}"

    for path in (lexical, resolved):
        parts = tuple(os.path.normcase(part) for part in path.parts)
        if not any(_glob_matches(os.path.normcase(pattern).replace("\\", "/"), parts)
                   for pattern in record["allow_paths"]):
            return f"路徑 {value!r} 超出允許範圍"
    return None


def check(record, recipients, paths, now=None):
    """Check every recipient and path against one effective grant snapshot."""
    inactive = _inactive_reason(record, _now(now))
    if inactive:
        return False, [inactive]
    try:
        requested = _strings(recipients, "recipients")
        if isinstance(paths, (str, bytes, Mapping)):
            raise TypeError
        paths = iter(paths)
    except (TypeError, ValueError):
        return False, ["必須提供接收方與路徑清單"]

    reasons = [f"接收方 {party!r} 超出允許範圍" for party in requested if party not in record["recipients"]]
    root = Path(record["workspace"])
    for path in paths:
        issue = _path_issue(record, root, path)
        if issue:
            reasons.append(issue)
    return not reasons, reasons


def _file_uri(value):
    url = urlsplit(value)
    path = unquote(url.path, errors="strict")
    if url.netloc.lower() not in ("", "localhost"):
        return f"//{url.netloc}{path}" if os.name == "nt" else ""
    if os.name == "nt" and re.match(r"^/[A-Za-z]:/", path):
        return path[1:]
    return path


def _link_destination(token):
    value = token[2:].strip()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1]
    if _URL.match(value):
        return value
    return unquote(re.split(r"[?#]", value, maxsplit=1)[0])


def _reference(root, value):
    try:
        if _URL.match(value):
            if not value.lower().startswith("file://"):
                return None
            value = _file_uri(value)
        if not value or _CONTROL.search(value):
            return None
        if "/" not in value and "\\" not in value and not _DOTTED_NAME.fullmatch(value.partition(":")[0]):
            if not (root / value).exists():
                return None
        relative = _relative_path(root, value)
        if relative.parts and relative.parts[0] != "..":
            return relative.as_posix()
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def referenced_paths(text, workspace):
    """Extract local path tokens in text, in first-seen order, relative to workspace.

    Supports slash-separated paths, dotted filenames, file URIs, and Markdown
    link destinations. Paths with spaces should be quoted. Simple names without
    a suffix are included if present on disk. Missing path-shaped references
    are kept for history. Workspace link names are kept for check() to validate.
    """
    root = Path(_workspace_key(workspace))
    found = {}
    for match in _TOKEN.finditer(text):
        token = match.group()
        if match.lastgroup == "link":
            candidates = [_link_destination(token)]
        elif match.lastgroup == "bare":
            candidates = [token.rstrip(".,;!")]
        else:
            value = token[1:-1]
            first = value.split(maxsplit=1)
            if len(first) < 2 or "/" in first[0] or "\\" in first[0] or (root / value).exists():
                candidates = [value]
            else:
                candidates = [item.group().rstrip(".,;!") for item in _TOKEN.finditer(value)
                              if item.lastgroup == "bare"]
        for candidate in candidates:
            path = _reference(root, candidate)
            if path is not None:
                found[path] = None
    return list(found)


def summary(record, *, now=None):
    """Return a one-line hook summary for an effective consent record."""
    if _inactive_reason(record, _now(now)):
        return None
    recipients = "、".join(record["recipients"])
    purpose = " ".join(record["purpose"].split())
    classes = "、".join(" ".join(value.split()) for value in record["data_classes"])
    allowed = "、".join(record["allow_paths"])
    denied = "、".join(record["deny_paths"])
    expires = _timestamp(record["expires_at"], "expires_at").isoformat()
    return (f"使用者同意將工作區資料提供給 {recipients}，用途為「{purpose}」，資料類別為 {classes}，"
            f"範圍為 {allowed}，排除 {denied}，效期至 {expires}；"
            "平台審核仍可能拒絕；超出範圍請另行取得使用者核准。")
