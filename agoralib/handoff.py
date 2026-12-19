"""Set up and authorize a private GitHub handoff repository."""

from __future__ import annotations

import base64
import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agoralib import config, executables, ghapp, jobs, parties, quota, worktree
from agoralib.atomicfile import atomic_write_text

REF_PREFIX = "wip/"
_WIP_REF = f"refs/heads/{REF_PREFIX}"
_REPO_ID_KEY = "remote.handoff.agoraRepoId"
_GIT_TIMEOUT = 45
PUSH_RETRY_DELAYS = ghapp.BOT_IDENTITY_RETRY_DELAYS
PUSH_GIT_TIMEOUT = 20
PUSH_TOTAL_TIMEOUT = 60
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_REPO_NAME = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")
_TRANSIENT_GIT_ERROR = re.compile(
    r"(?:could not resolve host|temporary failure in name resolution|name or service not known|"
    r"connection (?:timed out|refused|reset|aborted)|operation timed out|timed?\s*out|"
    r"failed to connect|recv failure|send failure|empty reply from server|"
    r"ssl_error_syscall|openssl ssl_connect|gnutls_handshake|"
    r"(?:returned error|http(?:/\d(?:\.\d)?)?(?:\s+status)?|rpc failed;\s*http)[: ]+5\d\d\b)",
    re.IGNORECASE,
)
_BASIC_AUTH_RE = re.compile(r"Basic\s+[A-Za-z0-9+/=]+", re.IGNORECASE)
_BEARER_AUTH_RE = re.compile(r"Bearer\s+[A-Za-z0-9_.-]+", re.IGNORECASE)
_X_ACCESS_TOKEN_RE = re.compile(r"x-access-token:[^\s@\"']+", re.IGNORECASE)
_GH_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,})")
_ORIGIN_URL = re.compile(
    r"(?:https://github\.com(?::443)?/|git@github\.com:|"
    r"ssh://git@(?:github\.com(?::22)?|ssh\.github\.com:443)/)"
    r"([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/?", re.IGNORECASE,
)
_AI_ENV = (
    parties.NESTED_ENV, worktree.DISPATCH_ENV, worktree.MANIFEST_ENV, worktree.WORK_ENV, jobs.JOB_ENV,
    "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID",
    "CODEX_CI", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_SANDBOX",
    "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
    "ANTIGRAVITY", "ANTIGRAVITY_AGENT", "ANTIGRAVITY_SESSION_ID", "ANTIGRAVITY_CLI",
    "AGY_AGENT", "AGY_SESSION_ID",
)


class HandoffError(RuntimeError):
    """A handoff operation was refused or failed."""

    def __init__(self, message, *, transient=False):
        self.transient = transient
        super().__init__(message)


@dataclass(frozen=True)
class _Project:
    root: Path
    git: str
    origin_url: str
    origin_names: frozenset[str]
    handoff_url: str | None
    handoff_push_url: str | None
    repo_id: int | None


def _name(value):
    if (not isinstance(value, str) or not _REPO_NAME.fullmatch(value)
            or any(part in {".", ".."} for part in value.split("/"))
            or value.lower().endswith(".git")):
        raise HandoffError("repository 名稱必須是 GitHub 的 owner/name，且不能含 .git 副檔名")
    return value


def _url(name):
    return f"https://github.com/{_name(name)}.git"


def _origin_name(url):
    match = _ORIGIN_URL.fullmatch(url) if isinstance(url, str) else None
    if match is None:
        raise HandoffError("origin URL 必須可辨識為 GitHub repo，請檢查 fetch／push URL 與 URL 改寫設定")
    name = match[1]
    if name.lower().endswith(".git"):
        name = name[:-4]
    return _name(name)


def _git_env():
    # No inherited Git config, credential prompts, tracing, object stores or executable overrides.
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("GIT_", "GCM_"))
           and key.upper() not in {"SSH_ASKPASS", "GH_TOKEN", "GITHUB_TOKEN", "NETRC", "CURL_HOME",
                                   "AGORA_HANDOFF_HTTP_HEADER"}}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(binary, cwd, args, *, env=None, input_text=None, missing_ok=False, timeout=None):
    operation = next((arg for arg in args if arg in {"push", "ls-remote"}), args[0])
    effective_timeout = _GIT_TIMEOUT if timeout is None else max(0.1, float(timeout))
    try:
        proc = subprocess.Popen(
            [binary, *args], cwd=cwd, env=_git_env() if env is None else env,
            stdin=subprocess.DEVNULL if input_text is None else subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            start_new_session=os.name != "nt", **quota.NO_WINDOW,
        )
    except OSError:
        raise HandoffError(f"無法執行 git {operation}，請檢查 Git 安裝與目錄權限") from None
    try:
        stdout, stderr = proc.communicate(input=input_text, timeout=effective_timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
        if os.name != "nt" or proc.poll() is None:
            jobs.kill_tree(proc.pid, proc, process_group=os.name != "nt")
        if isinstance(exc, KeyboardInterrupt):
            raise
        raise HandoffError(f"git {operation} 逾時（{effective_timeout:g} 秒）", transient=True) from None
    if missing_ok and proc.returncode == 1:
        return None
    if proc.returncode:
        transient = operation in {"push", "ls-remote"} and bool(_TRANSIENT_GIT_ERROR.search(stderr or ""))
        # Git/cURL and remote error output may contain sensitive headers or config.
        raise HandoffError(f"git {operation} 失敗（exit {proc.returncode}）", transient=transient)
    return stdout


def _config_values(binary, root, key):
    result = _run_git(binary, root, ("config", "--null", "--get-all", key), missing_ok=True)
    if result is None:
        return []
    values = result.removesuffix("\0").split("\0")
    if any(not value or "\r" in value or "\n" in value for value in values):
        raise HandoffError(f"請檢查 {key} 的設定值")
    return values


def _single_config(binary, root, key):
    values = _config_values(binary, root, key)
    if len(values) > 1:
        raise HandoffError(f"請將 {key} 設為單一有效值")
    return values[0] if values else None


def _control_repo(control_root):
    root = Path(control_root).resolve()
    if root != config.resolve_control_root(root).resolve():
        raise HandoffError("請在控制根目錄執行 handoff，分派 worktree 無法設定")
    try:
        binary = executables.git(root)
    except RuntimeError as exc:
        raise HandoffError(str(exc)) from None
    try:
        top = _run_git(binary, root, ("rev-parse", "--show-toplevel")).strip()
    except HandoffError:
        raise HandoffError("無法辨識 Git 專案根目錄，請確認目前目錄與 Git 存取權限") from None
    if not top or Path(top).resolve() != root:
        raise HandoffError("請在 Git 專案的控制根目錄執行 handoff")
    return root, binary


def _project(control_root):
    root, binary = _control_repo(control_root)
    origin = _single_config(binary, root, "remote.origin.url")
    if origin is None:
        raise HandoffError("找不到 origin remote，請先設定 GitHub origin")
    effective = [origin, *_config_values(binary, root, "remote.origin.pushurl")]
    for options in (("--all",), ("--push", "--all")):
        result = _run_git(binary, root, ("remote", "get-url", *options, "origin"))
        effective.extend(result.splitlines())
    origin_names = frozenset(_origin_name(url).casefold() for url in effective)
    remote = _single_config(binary, root, "remote.handoff.url")
    push_url = _single_config(binary, root, "remote.handoff.pushurl")
    raw_id = _single_config(binary, root, _REPO_ID_KEY)
    return _Project(root, binary, origin, origin_names, remote, push_url,
                    _repo_id(raw_id) if raw_id is not None else None)


def _repo_id(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        value = int(value)
    if type(value) is not int or value <= 0:
        raise HandoffError("handoff repository ID 必須是正整數")
    return value


def _guard_destination(project, expected_url, destination):
    canonical = _url(_origin_name(destination))
    if destination != canonical or destination != expected_url:
        raise HandoffError("推送目的地必須是已核對的 handoff HTTPS URL")
    if _origin_name(destination).casefold() in project.origin_names:
        raise HandoffError("handoff 目的地與 origin 指向同一 repository")


def _check_remote(project, url):
    _guard_destination(project, url, url)
    if (project.handoff_url not in (None, url) or project.handoff_push_url not in (None, url)):
        raise HandoffError("既有 handoff URL 或 push URL 不同，請先由使用者處理該 remote")


def _configured_name(project):
    if project.handoff_url is None or project.repo_id is None:
        raise HandoffError("請先完成 agora handoff setup")
    _check_remote(project, project.handoff_url)
    return _origin_name(project.handoff_url)


def _api_error(exc):
    return f"（HTTP {exc.status_code}）" if exc.status_code is not None else ""


def _read_repository(project, name, repo_id):
    owner, repo = _name(name).split("/")
    try:
        token = ghapp.handoff_installation_token(owner, repo, repo_id, workspace=project.root)
    except ghapp.GhAppError as exc:
        raise HandoffError(
            f"無法取得 handoff App 縮權 token{_api_error(exc)}，請檢查 ~/.agora/handoff-app.json、"
            "App 是否已安裝於目標 repo、權限與 repository ID",
            transient=exc.transient,
        ) from None
    try:
        info = ghapp.handoff_repository(owner, repo, token)
    except ghapp.GhAppError as exc:
        raise HandoffError(
            f"無法查證 handoff repo{_api_error(exc)}，請確認它仍存在且 App 可存取",
            transient=exc.transient,
        ) from None
    if type(info.get("id")) is not int or info["id"] <= 0 or type(info.get("private")) is not bool:
        raise HandoffError("GitHub API 回應缺少有效的 repository ID 或 private 狀態")
    _name(info.get("full_name"))
    return info, token


def _is_private(info):
    return info["private"] is True and info.get("visibility", "private") == "private"


def _verify_repository(info, name, repo_id):
    if info["id"] != repo_id:
        raise HandoffError("handoff repository ID 已變更或與提供的 ID 不符")
    if not _is_private(info):
        raise HandoffError("handoff repository 必須是 private")
    if info["full_name"] != name:
        raise HandoffError("handoff repository full_name 已變更或與設定不符")


def _verify_origin_denied(project, token):
    for name in sorted(project.origin_names):
        try:
            ghapp.handoff_repository(*name.split("/"), token)
        except ghapp.GhAppError as exc:
            if exc.status_code in (403, 404):
                continue
            raise HandoffError(
                f"無法證明 handoff token 與 origin 隔離{_api_error(exc)}",
                transient=exc.transient,
            ) from None
        raise HandoffError("handoff token 可以讀取 origin，請確認 App 安裝與存取範圍")


@contextmanager
def _isolated_git(binary, *, objects=None, object_format="sha1"):
    # A fresh Git directory avoids URL rewriting, hooks, helpers, push options and
    # includes from the project. A private HOME also prevents netrc fallback.
    with tempfile.TemporaryDirectory(prefix="agora-handoff-") as directory:
        directory = Path(directory)
        git_dir = directory / "repo"
        env = _git_env()
        env.update(HOME=str(directory), USERPROFILE=str(directory), XDG_CONFIG_HOME=str(directory),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_ALLOW_PROTOCOL="https", GIT_ASKPASS="", SSH_ASKPASS="")
        _run_git(binary, directory, ("init", "--bare", "--template=", f"--object-format={object_format}", str(git_dir)),
                 env=env)
        if objects is not None:
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = json.dumps(objects.as_posix(), ensure_ascii=False)
        yield git_dir, env


def _transport(binary, session, url, token, args, *, timeout=None):
    directory, env = session
    auth = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
    env = {**env, "AGORA_HANDOFF_HTTP_HEADER": f"Authorization: Basic {auth}"}
    # --config-env has the same scope as -c and keeps the header out of argv.
    options = (
        "-c", "credential.helper=", "-c", "http.followRedirects=false",
        "-c", "http.sslVerify=true", f"--config-env=http.{url}.extraHeader=AGORA_HANDOFF_HTTP_HEADER",
    )
    kwargs = {"timeout": timeout} if timeout is not None else {}
    return _run_git(binary, directory, (*options, *args), env=env, **kwargs)


def _read_ref(binary, session, url, token, ref, *, timeout=None):
    result = _transport(binary, session, url, token, ("ls-remote", "--refs", "--", url, ref), timeout=timeout)
    if not result.strip():
        return None
    sha, sep, found = result.strip().partition("\t")
    if not sep or found != ref or not _SHA.fullmatch(sha):
        raise HandoffError("git ls-remote 回應的 ref 或 SHA 無法驗證")
    return sha


def _push_ref(project, session, expected_url, destination, token, ref, sha, *, expected_sha="", timeout=None):
    _guard_destination(project, expected_url, destination)
    if not isinstance(ref, str) or not ref.startswith(_WIP_REF) or ref == _WIP_REF:
        raise HandoffError("推送 ref 必須位於 refs/heads/wip/ 下")
    if (sha is not None and (not isinstance(sha, str) or not _SHA.fullmatch(sha))) or (
        expected_sha and not _SHA.fullmatch(expected_sha)
    ) or (sha is None and not expected_sha):
        raise HandoffError("推送與刪除必須使用完整 SHA")
    directory, env = session
    _run_git(project.git, directory, ("check-ref-format", ref), env=env)
    refspec = f"{sha or ''}:{ref}"
    args = ("push", "--no-verify", "--no-follow-tags", "--recurse-submodules=no",
            f"--force-with-lease={ref}:{expected_sha}", "--", destination, refspec)
    _transport(project.git, session, destination, token, args, timeout=timeout)


def _probe(project, url, token, default_branch):
    if not isinstance(default_branch, str) or not default_branch:
        raise HandoffError("請先在 handoff repo 建立預設分支（例如在 GitHub 加入 README）")
    nonce = uuid.uuid4().hex
    ref = f"{_WIP_REF}agora-setup-probe-{nonce}"
    with _isolated_git(project.git) as session:
        directory, env = session
        default_ref = f"refs/heads/{default_branch}"
        _run_git(project.git, directory, ("check-ref-format", default_ref), env=env)
        if _read_ref(project.git, session, url, token, default_ref) is None:
            raise HandoffError("handoff repo 尚無預設分支，請在 GitHub 加入 README 後重試")
        tree = _run_git(project.git, directory, ("mktree",), env=env, input_text="").strip()
        identity = ("-c", "user.name=Agora handoff probe", "-c", "user.email=agora-probe@users.noreply.github.com")
        sha = _run_git(project.git, directory, (*identity, "commit-tree", tree, "-m", ref), env=env).strip()
        try:
            _push_ref(project, session, url, url, token, ref, sha)
            if _read_ref(project.git, session, url, token, ref) != sha:
                raise HandoffError(f"探測 ref {ref} 的 readback SHA 與推送值不符")
        finally:
            try:
                observed = _read_ref(project.git, session, url, token, ref)
                if observed == sha:
                    try:
                        _push_ref(project, session, url, url, token, ref, None, expected_sha=sha)
                    except HandoffError:
                        # A timed-out delete may have been applied. Check the final state.
                        pass
                    observed = _read_ref(project.git, session, url, token, ref)
            except HandoffError:
                raise HandoffError(f"無法確認探測 ref {ref} 是否殘留，請檢查 handoff repo") from None
            if observed is not None:
                raise HandoffError(f"探測 ref {ref} 仍殘留（SHA {observed}），請檢查 handoff repo")


def _interactive():
    return all(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout))


def setup(control_root, repo, repo_id=None, *, emit=print):
    """Probe an isolated private repository, then configure the local remote."""
    emit("步驟 1/5 檢查控制根目錄與 origin")
    project = _project(control_root)
    name = _name(repo)
    if name.casefold() in project.origin_names:
        raise HandoffError("handoff 目的地與 origin 指向同一 repository")
    # GitHub supplies the canonical spelling after the API lookup. Before that, a
    # same-name remote is allowed to proceed to the exact URL check.
    if project.handoff_url is not None and _origin_name(project.handoff_url).casefold() != name.casefold():
        raise HandoffError("既有 handoff URL 不同，請先由使用者處理該 remote")
    emit("步驟 2/5 查證 handoff repo 的名稱、數字 ID 與 private 狀態")
    emit(f"若尚未建立 repo，請自行建立：gh repo create {name} --private")
    if repo_id is None:
        repo_id = project.repo_id
    if repo_id is None:
        prompt = f"請先取得數字 ID（例如自行執行 gh api repos/{name} --jq .id）"
        if not _interactive():
            raise HandoffError(f"{prompt}，並加上 --repo-id")
        try:
            repo_id = input(f"{prompt}，輸入 repository ID：").strip()
        except EOFError:
            raise HandoffError("未輸入 repository ID") from None
    repo_id = _repo_id(repo_id)
    if project.repo_id is not None and project.repo_id != repo_id:
        raise HandoffError("已記錄的 handoff repository ID 不同，請先確認 repo 後移除舊 handoff remote 再重跑 setup")
    info, token = _read_repository(project, name, repo_id)
    full_name = info["full_name"]
    if full_name.casefold() != name.casefold():
        raise HandoffError("GitHub 回傳的 full_name 與指定 repo 不符")
    _verify_repository(info, full_name, repo_id)
    url = _url(full_name)
    _check_remote(project, url)
    emit(f"已確認 {full_name} 為 private（ID {repo_id}）")
    emit("步驟 3/5 確認 App 的縮權 token 無法讀取 origin")
    _verify_origin_denied(project, token)
    emit("步驟 4/5 推送空白探測 commit、比對 SHA 並確認清理")
    if _project(project.root) != project:
        raise HandoffError("驗證期間 remote 設定已變更，請重新執行 setup")
    try:
        _probe(project, url, token, info.get("default_branch"))
    except HandoffError as exc:
        if str(exc).startswith("git "):
            raise HandoffError(f"{exc}，請檢查 HTTPS 連線、App Contents 權限與 handoff 分支規則") from None
        raise
    emit("步驟 5/5 設定本機 handoff remote")
    current = _project(project.root)
    _check_remote(current, url)
    if current.origin_url != project.origin_url or current.origin_names != project.origin_names:
        raise HandoffError("探測期間 origin 已變更，請重新執行 setup")
    if current.repo_id not in (None, repo_id):
        raise HandoffError("探測期間 handoff repository ID 已變更，請檢查本機 remote")
    try:
        if current.handoff_url is None:
            _run_git(project.git, project.root, ("remote", "add", "handoff", url))
        if current.repo_id is None:
            _run_git(project.git, project.root, ("config", "--local", _REPO_ID_KEY, str(repo_id)))
    except HandoffError as exc:
        raise HandoffError(f"{exc}，請檢查本機 Git 設定及寫入權限，再重跑 setup") from None
    emit(f"handoff 已設定為 {url}。請在互動終端另行執行 agora handoff authorize 以授權自動推送。")


def _store_path(root):
    path = Path.home() / ".agora" / "handoff-auth.json"
    lock = path.with_suffix(".lock")
    if any(candidate.is_symlink() or candidate.resolve().is_relative_to(root) for candidate in (path, lock)):
        raise HandoffError("handoff 授權檔及其鎖檔須為工作區外的使用者層檔案")
    return path


def _read_store(path):
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise HandoffError("無法讀取 ~/.agora/handoff-auth.json") from None
    if not isinstance(records, dict):
        raise HandoffError("handoff 授權檔必須是以控制根目錄為鍵的 JSON 物件")
    return records


def _restrict_windows_acl(path):
    whoami = executables.resolve_windows_system_executable("whoami")
    icacls = executables.resolve_windows_system_executable("icacls")
    if whoami is None or icacls is None:
        raise HandoffError("找不到 Windows System32 的 whoami 或 icacls，無法限制授權檔 ACL")
    try:
        user = subprocess.run(
            [str(whoami), "/user", "/fo", "csv", "/nh"], check=True,
            timeout=10, capture_output=True, stdin=subprocess.DEVNULL, **quota.NO_WINDOW,
        ).stdout
        sid = re.search(rb'"(S-1-[0-9-]+)"', user)
        if sid is None:
            raise HandoffError("無法取得目前 Windows 使用者的 SID")
        subprocess.run(
            [str(icacls), str(path), "/inheritance:r", "/grant:r", f"*{sid[1].decode('ascii')}:F"],
            check=True, timeout=10, capture_output=True, stdin=subprocess.DEVNULL, **quota.NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        raise HandoffError("無法限制 Windows handoff 授權檔的 ACL") from None


def _write_store(path, records):
    try:
        atomic_write_text(
            path, json.dumps(records, ensure_ascii=False, indent=2) + "\n",
            mode=0o600, fsync=True, prepare=_restrict_windows_acl if os.name == "nt" else None,
        )
    except OSError:
        raise HandoffError("無法寫入 ~/.agora/handoff-auth.json，請檢查目錄權限") from None


@contextmanager
def _store_lock(path):
    try:
        with config._config_lock(path):
            yield
    except (OSError, ValueError):
        raise HandoffError("無法鎖定 handoff 授權檔，請檢查權限或稍後重試") from None


def _key(root):
    return os.path.normcase(str(root))


def _now():
    return datetime.now(timezone.utc)


def _expiration(record):
    try:
        expires = datetime.fromisoformat(record["expires_at"])
        if expires.utcoffset() is not None:
            return expires
    except (KeyError, TypeError, ValueError):
        pass
    raise HandoffError("handoff 授權期限無效，請重新 authorize")


def _active_record(path, key):
    record = _read_store(path).get(key)
    if not isinstance(record, dict):
        raise HandoffError("此控制根目錄沒有 handoff 推送授權，請執行 agora handoff authorize")
    if record.get("paused") is not None:
        raise HandoffError("handoff 推送授權已暫停，請重新執行 agora handoff authorize")
    if _expiration(record) <= _now():
        raise HandoffError("handoff 推送授權已過期，請重新執行 agora handoff authorize")
    return record


def _guard_human():
    terminal = os.environ.get("TERM_PROGRAM", "").casefold()
    if any(os.environ.get(key) for key in _AI_ENV) or terminal in {"antigravity", "claude-code", "codex"}:
        raise HandoffError("只有使用者本人可以執行 agora handoff authorize，AI 或 Agora 呼叫時禁止操作")
    if not _interactive():
        raise HandoffError("agora handoff authorize 需要互動終端")


def authorize(control_root, days=7, *, emit=print):
    _guard_human()
    if type(days) is not int or not 1 <= days <= 30:
        raise HandoffError("--days 必須介於 1 到 30")
    project = _project(control_root)
    name = _configured_name(project)
    info, token = _read_repository(project, name, project.repo_id)
    _verify_repository(info, name, project.repo_id)
    _verify_origin_denied(project, token)
    try:
        typed = input(f"輸入 {name}，授權此專案推送 {REF_PREFIX}*，有效 {days} 天：")
    except EOFError:
        raise HandoffError("未確認 handoff 推送授權") from None
    if typed != name:
        raise HandoffError("輸入的 full_name 不符，授權未寫入")
    path = _store_path(project.root)
    with _store_lock(path):
        if _project(project.root) != project:
            raise HandoffError("確認期間 remote 設定已變更，請重新執行 authorize")
        now = _now()
        record = {
            "repo_id": project.repo_id, "full_name": name, "private": True, "ref_prefix": REF_PREFIX,
            "expires_at": (now + timedelta(days=days)).isoformat(), "created_at": now.isoformat(),
            "created_by": getpass.getuser(), "origin_url": project.origin_url,
        }
        records = _read_store(path)
        records[_key(project.root)] = record
        _write_store(path, records)
    emit(f"已授權 {name}（{REF_PREFIX}*），期限 {record['expires_at']}")


def revoke(control_root, *, emit=print):
    root = Path(control_root).resolve()
    path = _store_path(root)
    if path.exists():
        with _store_lock(path):
            records = _read_store(path)
            if records.pop(_key(root), None) is not None:
                _write_store(path, records)
    emit("此控制根目錄目前沒有 handoff 推送授權")


def status(control_root, *, emit=print):
    project = _project(control_root)
    record = _read_store(_store_path(project.root)).get(_key(project.root))
    if isinstance(record, dict):
        expires = _expiration(record)
        state = "已暫停" if record.get("paused") is not None else "已過期" if expires <= _now() else "已授權"
        emit(f"授權紀錄：{state}，期限 {expires.isoformat()}")
    else:
        emit("授權：未設定")
    if project.handoff_url is None:
        emit("handoff remote：未設定")
        return
    # Validate before printing a config value that may contain credentials.
    _check_remote(project, project.handoff_url)
    emit(f"handoff remote：{project.handoff_url}")
    name = _configured_name(project)
    info, _ = _read_repository(project, name, project.repo_id)
    visibility = info.get("visibility")
    if visibility not in ("private", "public", "internal"):
        visibility = "private" if info["private"] else "public"
    emit(f"GitHub 即時狀態：{info['full_name']}，ID {info['id']}，可見性 {visibility}")
    _verify_repository(info, name, project.repo_id)
    if isinstance(record, dict):
        _check_binding(project, record)


def _check_binding(project, record):
    name = _configured_name(project)
    if (record.get("origin_url") != project.origin_url or record.get("full_name") != name
            or type(record.get("repo_id")) is not int or record["repo_id"] != project.repo_id
            or record.get("private") is not True or record.get("ref_prefix") != REF_PREFIX):
        raise HandoffError("handoff 授權與目前 repo、origin 或 ref 範圍不符")
    return name


def _validated_authorization(control_root):
    root = Path(control_root).resolve()
    path = _store_path(root)
    key = _key(root)
    record = _active_record(path, key)
    try:
        project = _project(root)
        name = _check_binding(project, record)
        info, token = _read_repository(project, name, record["repo_id"])
        _verify_repository(info, name, record["repo_id"])
        _verify_origin_denied(project, token)
    except HandoffError as exc:
        if exc.transient:
            raise
        with _store_lock(path):
            records = _read_store(path)
            # Do not resurrect a revoked grant or pause a concurrently renewed one.
            if records.get(key) == record:
                records[key] = {**record, "paused": _now().isoformat()}
                _write_store(path, records)
        raise HandoffError(f"{exc}。推送已拒絕，請重新執行 agora handoff authorize") from None
    if _active_record(path, key) != record:
        raise HandoffError("驗證期間 handoff 推送授權已變更，請重試")
    return project, record, token


def verify_push_authorization(control_root):
    """Return the current authorization or raise HandoffError with a reason."""
    _, record, _ = _validated_authorization(control_root)
    return record


def _verified_objects_dir(project, source_root):
    source = Path(source_root).resolve()
    object_query = ("rev-parse", "--path-format=absolute", "--git-path", "objects")
    objects = Path(_run_git(project.git, project.root, object_query).strip())
    source_objects = Path(_run_git(project.git, source, object_query).strip())
    if not objects.is_absolute() or not objects.is_dir():
        raise HandoffError("無法定位推送來源的 Git object directory")
    if source_objects.resolve() != objects.resolve():
        raise HandoffError("推送來源必須屬於此控制根目錄的 Git repository")
    return objects


def push_wip(control_root, source_root, destination_url, ref, sha):
    """Create a wip ref after live authorization. An existing ref is never overwritten."""
    if not isinstance(ref, str) or ref == _WIP_REF or not ref.startswith(_WIP_REF):
        raise HandoffError("推送 ref 必須位於 refs/heads/wip/ 下")
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise HandoffError("推送來源必須是完整 commit SHA")
    project, record, token = _validated_authorization(control_root)
    _guard_destination(project, project.handoff_url, destination_url)
    objects = _verified_objects_dir(project, source_root)
    path = _store_path(project.root)
    object_format = "sha256" if len(sha) == 64 else "sha1"
    with _isolated_git(project.git, objects=objects, object_format=object_format) as session:
        directory, env = session
        if _run_git(project.git, directory, ("cat-file", "-t", sha), env=env).strip() != "commit":
            raise HandoffError("推送來源 SHA 必須指向 commit")
        with _store_lock(path):
            if _active_record(path, _key(project.root)) != record or _project(project.root) != project:
                raise HandoffError("推送前的授權或 remote 設定已變更，請重新驗證")
            _push_ref(project, session, project.handoff_url, destination_url, token, ref, sha)


def _sanitize_error(error, *secrets):
    if error is None:
        return None
    text = str(error)
    for secret in secrets:
        if secret and isinstance(secret, str):
            text = text.replace(secret, "[REDACTED]")
            b64 = base64.b64encode(f"x-access-token:{secret}".encode("ascii")).decode("ascii")
            text = text.replace(b64, "[REDACTED]")
    text = _BASIC_AUTH_RE.sub("Basic [REDACTED]", text)
    text = _BEARER_AUTH_RE.sub("Bearer [REDACTED]", text)
    text = _X_ACCESS_TOKEN_RE.sub("x-access-token:[REDACTED]", text)
    text = _GH_TOKEN_RE.sub("[REDACTED]", text)
    cleaned = " ".join(parties.redact(text).split())
    return cleaned[:300] if cleaned else "未知錯誤"


def _push_result(status, ref, sha, error=None, *, secrets=()):
    return {
        "status": status,
        "ref": ref,
        "sha": sha,
        "time": _now().isoformat(),
        "error": _sanitize_error(error, *secrets),
    }


def _authorize_for_push(root, ref, sha, deadline, budget):
    for delay in (*PUSH_RETRY_DELAYS, None):
        if time.monotonic() >= deadline:
            return None, None, None, _push_result("failed", ref, sha, f"handoff 驗證逾時（超過 {budget:g} 秒）")
        try:
            project, record, token = _validated_authorization(root)
            return project, record, token, None
        except HandoffError as exc:
            if not exc.transient:
                return None, None, None, _push_result("paused", ref, sha, exc)
            if delay is None or time.monotonic() + delay >= deadline:
                return None, None, None, _push_result("failed", ref, sha, exc)
            time.sleep(delay)
    return None, None, None, _push_result("failed", ref, sha, f"handoff 驗證逾時（超過 {budget:g} 秒）")


def _push_ref_with_retry(project, session, record, token, ref, sha, deadline, budget):
    path = _store_path(project.root)
    key = _key(project.root)
    for delay in (*PUSH_RETRY_DELAYS, None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _push_result("failed", ref, sha, f"handoff 推送逾時（超過 {budget:g} 秒）", secrets=(token,))
        try:
            with _store_lock(path):
                current_records = _read_store(path)
                current_record = current_records.get(key)
                if current_record is None:
                    return _push_result("skipped", ref, sha)
                if current_record != record:
                    return _push_result("paused", ref, sha, "推送前的授權狀態已變更，請重新驗證", secrets=(token,))
                if _expiration(current_record) <= _now():
                    return _push_result("paused", ref, sha, "handoff 推送授權已過期，請重新執行 agora handoff authorize",
                                        secrets=(token,))
                if _project(project.root) != project:
                    return _push_result("failed", ref, sha, "推送前 handoff remote 設定已變更", secrets=(token,))
                git_timeout = min(PUSH_GIT_TIMEOUT, max(1.0, remaining))
                observed = _read_ref(project.git, session, project.handoff_url, token, ref, timeout=git_timeout)
                if observed == sha:
                    return _push_result("already", ref, sha)
                if observed is not None:
                    return _push_result(
                        "conflict", ref, sha,
                        f"遠端 {ref} 已存在不同提交（{observed[:12]}），拒絕覆蓋",
                        secrets=(token,),
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return _push_result("failed", ref, sha, f"handoff 推送逾時（超過 {budget:g} 秒）", secrets=(token,))
                git_timeout = min(PUSH_GIT_TIMEOUT, max(1.0, remaining))
                _push_ref(project, session, project.handoff_url, project.handoff_url, token, ref, sha, timeout=git_timeout)
                return _push_result("pushed", ref, sha)
        except HandoffError as exc:
            if not exc.transient:
                try:
                    observed = _read_ref(
                        project.git, session, project.handoff_url, token, ref,
                        timeout=min(PUSH_GIT_TIMEOUT, max(1.0, deadline - time.monotonic())),
                    )
                except HandoffError:
                    observed = None
                if observed == sha:
                    return _push_result("already", ref, sha)
                if observed is not None:
                    return _push_result(
                        "conflict", ref, sha,
                        f"遠端 {ref} 已存在不同提交（{observed[:12]}），拒絕覆蓋",
                        secrets=(token,),
                    )
                return _push_result("failed", ref, sha, exc, secrets=(token,))
            if delay is None or time.monotonic() + delay >= deadline:
                return _push_result("failed", ref, sha, exc, secrets=(token,))
            time.sleep(delay)
    return _push_result("failed", ref, sha, f"handoff 推送逾時（超過 {budget:g} 秒）", secrets=(token,))


def push_dispatch(meta, *, total_timeout=None):
    """Push a committed dispatch's wip branch to handoff with live auth verification and retries."""
    if not isinstance(meta, dict) or meta.get("commit_status") != "committed" or not meta.get("commit_sha"):
        raise HandoffError("只有已 committed 的分派才能推送到 handoff")
    branch = meta.get("branch")
    sha = meta.get("commit_sha")
    ref = f"{_WIP_REF}{branch}" if isinstance(branch, str) and branch.strip() else None
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        return _push_result("failed", ref, None, "分派缺少有效的 commit SHA")
    if ref is None or ref == _WIP_REF or not ref.startswith(_WIP_REF):
        return _push_result("failed", ref, sha, "分派缺少有效的 wip branch 名稱")
    try:
        control_root = Path(meta["control_root"]).resolve()
        root, binary = _control_repo(control_root)
        has_remote = any(
            _single_config(binary, root, key) is not None
            for key in ("remote.handoff.url", "remote.handoff.pushurl", _REPO_ID_KEY)
        )
        records = _read_store(_store_path(root))
    except (KeyError, TypeError, OSError, HandoffError) as exc:
        return _push_result("failed", ref, sha, exc)
    record = records.get(_key(root))
    if not has_remote and record is None:
        return _push_result("skipped", ref, sha)
    try:
        project = _project(root)
    except HandoffError as exc:
        return _push_result("failed", ref, sha, exc)
    if project.handoff_url is None or project.repo_id is None:
        return _push_result("skipped", ref, sha)
    try:
        _check_remote(project, project.handoff_url)
    except HandoffError as exc:
        return _push_result("failed", ref, sha, exc)
    if record is None:
        return _push_result("skipped", ref, sha)
    if not isinstance(record, dict):
        return _push_result("failed", ref, sha, "handoff 授權紀錄格式無效")
    if record.get("paused") is not None:
        return _push_result("paused", ref, sha, "handoff 推送授權已暫停，請重新執行 agora handoff authorize")
    try:
        if _expiration(record) <= _now():
            return _push_result("paused", ref, sha, "handoff 推送授權已過期，請重新執行 agora handoff authorize")
    except HandoffError as exc:
        return _push_result("paused", ref, sha, exc)

    budget = PUSH_TOTAL_TIMEOUT if total_timeout is None else max(0.1, float(total_timeout))
    deadline = time.monotonic() + budget
    project, record, token, auth_failure = _authorize_for_push(project.root, ref, sha, deadline, budget)
    if auth_failure is not None:
        return auth_failure

    worktree_raw = meta.get("worktree")
    source_root = Path(worktree_raw) if worktree_raw and Path(worktree_raw).is_dir() else project.root
    try:
        objects = _verified_objects_dir(project, source_root)
    except HandoffError as exc:
        return _push_result("failed", ref, sha, exc, secrets=(token,))
    object_format = "sha256" if len(sha) == 64 else "sha1"
    try:
        with _isolated_git(project.git, objects=objects, object_format=object_format) as session:
            directory, env = session
            _run_git(project.git, directory, ("check-ref-format", ref), env=env)
            if _run_git(project.git, directory, ("cat-file", "-t", sha), env=env).strip() != "commit":
                return _push_result("failed", ref, sha, "推送來源 SHA 必須指向 commit", secrets=(token,))
            return _push_ref_with_retry(project, session, record, token, ref, sha, deadline, budget)
    except HandoffError as exc:
        return _push_result("failed", ref, sha, exc, secrets=(token,))


def auto_push_dispatch(meta, *, total_timeout=None):
    """Best-effort handoff push for committed dispatches; never raises or alters the commit."""
    if not isinstance(meta, dict) or meta.get("commit_status") != "committed" or not meta.get("commit_sha"):
        return None
    branch = meta.get("branch")
    ref = f"{_WIP_REF}{branch}" if isinstance(branch, str) and branch.strip() else None
    try:
        return push_dispatch(meta, total_timeout=total_timeout)
    except Exception as exc:
        return _push_result("failed", ref, meta.get("commit_sha"), exc)


def format_push_status(push_record, *, thread=None, dispatch_id=None, for_completion=False):
    """Format a single-line handoff push summary for status, watch, and hooks."""
    if not isinstance(push_record, dict):
        return None
    status_val = push_record.get("status")
    if not status_val:
        return None
    ref = push_record.get("ref") or "wip"
    sha = push_record.get("sha")
    short_sha = sha[:12] if isinstance(sha, str) and sha else ""
    sha_part = f"（{short_sha}）" if short_sha else ""
    err = push_record.get("error")
    if status_val == "skipped":
        return None if for_completion else "handoff：未啟用 handoff"
    if status_val == "pushed":
        return f"handoff：已推送 {ref}{sha_part}"
    if status_val == "already":
        return f"handoff：已存在相同提交 {ref}{sha_part}"
    if status_val == "conflict":
        detail = f"：{err}" if err else ""
        return f"handoff：推送衝突 {ref}{detail}"
    if status_val == "paused":
        detail = f"（{err}）" if err else ""
        return f"handoff：授權已暫停{detail}"
    if status_val == "failed":
        retry = (
            f"；可用 agora handoff push {thread} --dispatch-id {dispatch_id} 重試"
            if (not for_completion and thread and dispatch_id)
            else ""
        )
        detail = f"（{err or '推送失敗'}{retry}）"
        return f"handoff：推送失敗{detail}"
    return f"handoff：{status_val}"
