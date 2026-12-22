"""Offline unit tests for agoralib/ghapp.py and GitHub token redaction in agoralib/parties.py.

All tests run strictly offline with mocked openssl and urllib.request.urlopen.
"""

from __future__ import annotations

import base64
import builtins
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agoralib import ghapp, parties  # noqa: E402


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * ((4 - len(segment) % 4) % 4)
    return base64.urlsafe_b64decode(segment + pad)


class _FakeResponse:
    def __init__(self, payload: dict, status: int = 200):
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _http_error(url: str, code: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs={},
        fp=io.BytesIO(body.encode("utf-8")),
    )


class GhAppTestBase(unittest.TestCase):
    def setUp(self):
        ghapp.clear_cache()
        self.addCleanup(ghapp.clear_cache)

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.home = self.base / "home"
        self.workspace = self.base / "workspace"
        self.key_dir = self.home / ".agora" / "github-app"
        self.workspace.mkdir(parents=True)
        self.key_dir.mkdir(parents=True)

        self.key_path = self.key_dir / "app.private-key.pem"
        self.key_path.write_text("DUMMY-KEY-PLACEHOLDER-NEVER-READ-IN-PYTHON", encoding="utf-8")

        self.config_file = self.home / ".agora" / "github-app.json"
        self.config_file.write_text(
            json.dumps({
                "app_id": 123456,
                "slug": "agora-bot",
                "private_key_path": str(self.key_path),
            }),
            encoding="utf-8",
        )

        self._patch(Path, "home", return_value=self.home)
        self._patch(os, "environ", os.environ.copy())
        os.environ.pop(ghapp.CONFIG_ENV, None)

        self.fake_openssl = str((self.base / "bin" / "openssl").resolve())

    def _patch(self, obj, name, *args, **kwargs):
        patcher = patch.object(obj, name, *args, **kwargs)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def _fake_openssl_run(self, signature: bytes = b"\x01\x02\x03\xfe\xffsig-bytes"):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, stdout=signature, stderr=b"")

        return fake_run, calls


class TestConfigAndPrivateKeyValidation(GhAppTestBase):
    def test_loads_default_home_config_and_env_override(self):
        cfg = ghapp.load_config(workspace=self.workspace)
        self.assertEqual(cfg.app_id, "123456")
        self.assertEqual(cfg.slug, "agora-bot")
        self.assertEqual(cfg.private_key_path, self.key_path.resolve())

        alt_cfg_path = self.base / "custom-app.json"
        alt_cfg_path.write_text(
            json.dumps({
                "app_id": "999888",
                "slug": "custom-agora",
                "private_key_path": str(self.key_path),
            }),
            encoding="utf-8",
        )
        os.environ[ghapp.CONFIG_ENV] = str(alt_cfg_path)
        alt_cfg = ghapp.load_config(workspace=self.workspace)
        self.assertEqual(alt_cfg.app_id, "999888")
        self.assertEqual(alt_cfg.slug, "custom-agora")

    def test_rejects_missing_relative_and_in_workspace_private_key(self):
        # 不存在
        missing = self.key_dir / "missing.pem"
        with self.assertRaises(ghapp.GhAppError):
            ghapp.validate_private_key_path(missing, workspace=self.workspace)

        # 相對路徑（即使在 cwd 下存在也必須拒絕）
        with self.assertRaises(ghapp.GhAppError):
            ghapp.validate_private_key_path("relative/app.pem", workspace=self.workspace)
        with self.assertRaises(ghapp.GhAppError):
            ghapp.validate_private_key_path("./app.pem", workspace=self.workspace)

        # 位於 workspace 內
        inside_key = self.workspace / "secrets" / "app.pem"
        inside_key.parent.mkdir(parents=True)
        inside_key.write_text("dummy", encoding="utf-8")
        with self.assertRaises(ghapp.GhAppError) as ctx:
            ghapp.validate_private_key_path(inside_key, workspace=self.workspace)
        self.assertIn("工作區", str(ctx.exception))

        # 透過設定檔載入時同樣拒絕位於 workspace 內的私鑰
        self.config_file.write_text(
            json.dumps({
                "app_id": 123456,
                "slug": "agora-bot",
                "private_key_path": str(inside_key),
            }),
            encoding="utf-8",
        )
        with self.assertRaises(ghapp.GhAppError):
            ghapp.load_config(workspace=self.workspace)

        # 鄰近前綴資料夾（workspace-other）不應誤判在 workspace 內
        sibling_dir = self.base / "workspace-other"
        sibling_dir.mkdir()
        sibling_key = sibling_dir / "app.pem"
        sibling_key.write_text("dummy", encoding="utf-8")
        self.assertEqual(
            ghapp.validate_private_key_path(sibling_key, workspace=self.workspace),
            sibling_key.resolve(),
        )

    def test_private_key_content_is_never_opened_in_python(self):
        real_open = builtins.open
        target = os.path.normcase(os.path.realpath(self.key_path))

        def guarded_open(file, *args, **kwargs):
            try:
                if os.path.normcase(os.path.realpath(os.fspath(file))) == target:
                    raise AssertionError("Python 不得直接開啟或讀取私鑰檔")
            except TypeError:
                pass
            return real_open(file, *args, **kwargs)

        fake_run, _ = self._fake_openssl_run()
        with patch.object(builtins, "open", side_effect=guarded_open), \
                patch.object(ghapp, "find_openssl", return_value=self.fake_openssl), \
                patch.object(subprocess, "run", side_effect=fake_run):
            cfg = ghapp.load_config(workspace=self.workspace)
            token = ghapp.create_jwt(cfg.app_id, cfg.private_key_path, now=1700000000, workspace=self.workspace)
            self.assertEqual(len(token.split(".")), 3)


class TestFindOpensslAndJwt(GhAppTestBase):
    def test_jwt_structure_claims_no_padding_and_openssl_stdin(self):
        fake_sig = b"\x00\x01\x02\x03\x04\x05\x06\x07\xff\xfe"  # len=10 -> base64url would pad without strip
        fake_run, calls = self._fake_openssl_run(signature=fake_sig)
        fixed_now = 1_765_800_000

        with patch.object(ghapp, "find_openssl", return_value=self.fake_openssl) as find_mock, \
                patch.object(subprocess, "run", side_effect=fake_run):
            jwt_token = ghapp.create_jwt(
                "123456",
                self.key_path,
                now=fixed_now,
                workspace=self.workspace,
            )
        find_mock.assert_called_once_with(workspace=self.workspace)

        parts = jwt_token.split(".")
        self.assertEqual(len(parts), 3)
        for seg in parts:
            self.assertNotIn("=", seg)
            self.assertNotIn("+", seg)
            self.assertNotIn("/", seg)

        header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
        payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
        sig = _b64url_decode(parts[2])

        self.assertEqual(header, {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(payload, {"iat": fixed_now - 60, "exp": fixed_now + 540, "iss": "123456"})
        self.assertLessEqual(payload["exp"] - payload["iat"], 600)
        self.assertEqual(sig, fake_sig)

        self.assertEqual(len(calls), 1)
        cmd, kwargs = calls[0]
        self.assertEqual(cmd, [self.fake_openssl, "dgst", "-sha256", "-sign", str(self.key_path.resolve())])
        self.assertEqual(kwargs["input"], f"{parts[0]}.{parts[1]}".encode("ascii"))
        self.assertTrue(kwargs["capture_output"])

    def test_subprocess_calls_forward_no_window_and_redact_openssl_errors(self):
        fake_no_window = {"creationflags": 0x08000000}
        fake_run, calls = self._fake_openssl_run()
        with patch.object(ghapp.quota, "NO_WINDOW", fake_no_window), \
                patch.object(ghapp, "find_openssl", return_value=self.fake_openssl), \
                patch.object(subprocess, "run", side_effect=fake_run):
            ghapp.create_jwt("123456", self.key_path, now=1_765_800_000)
        self.assertEqual(calls[0][1].get("creationflags"), 0x08000000)

        # openssl 簽章失敗時，stderr 中的私鑰或敏感內容不可外洩
        bad_proc = subprocess.CompletedProcess(
            [self.fake_openssl],
            1,
            stdout=b"",
            stderr=b"bad key -----BEGIN RSA PRIVATE KEY-----\nSECRETKEYDATA\n-----END RSA PRIVATE KEY-----",
        )
        with patch.object(ghapp, "find_openssl", return_value=self.fake_openssl), \
                patch.object(subprocess, "run", return_value=bad_proc):
            with self.assertRaises(ghapp.GhAppError) as ctx:
                ghapp.create_jwt("123456", self.key_path, now=1_765_800_000)
        self.assertNotIn("SECRETKEYDATA", str(ctx.exception))
        self.assertNotIn("BEGIN RSA PRIVATE KEY", str(ctx.exception))

    def test_find_openssl_skips_cwd_and_workspace_path_entries(self):
        cwd = self.base / "cwd"
        trusted = self.base / "trusted"
        for directory in (cwd, cwd / "bin", self.workspace, self.workspace / "bin", trusted):
            directory.mkdir(exist_ok=True)
            for name in ("openssl", "openssl.exe"):
                candidate = directory / name
                candidate.touch()
                candidate.chmod(0o755)
        rejected = ("", ".", "bin", str(cwd), str(cwd / "bin"), str(self.workspace), str(self.workspace / "bin"))
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(cwd)

        for platform, name in (("win32", "openssl.exe"), ("linux", "openssl")):
            with self.subTest(platform=platform), patch.object(sys, "platform", platform), \
                    patch.dict(os.environ, {"PATH": os.pathsep.join(rejected), "PATHEXT": ".exe"}, clear=True), \
                    patch.object(ghapp, "_windows_openssl_candidates", return_value=[]) as fallback:
                with self.assertRaises(ghapp.GhAppError):
                    ghapp.find_openssl(workspace=self.workspace)
                fallback.reset_mock()
                os.environ["PATH"] = os.pathsep.join((*rejected, str(trusted)))
                self.assertEqual(ghapp.find_openssl(workspace=self.workspace), str(trusted / name))
                fallback.assert_not_called()

    def test_find_openssl_rejects_paths_resolving_into_workspace(self):
        outside = self.base / "outside"
        outside.mkdir()
        target = self.workspace / "openssl.exe"
        target.touch()
        candidate = outside / target.name
        candidate.touch()
        real_resolve = Path.resolve

        def resolve(path, *args, **kwargs):
            # Exercise the post-resolution check even on Windows without symlink privileges.
            if path == candidate:
                return target
            return real_resolve(path, *args, **kwargs)

        with patch.object(sys, "platform", "win32"), \
                patch.dict(os.environ, {"PATH": str(outside), "PATHEXT": ".exe"}, clear=True), \
                patch.object(Path, "resolve", resolve), \
                patch.object(ghapp, "_windows_openssl_candidates", return_value=[candidate]) as fallback:
            with self.assertRaises(ghapp.GhAppError):
                ghapp.find_openssl(workspace=self.workspace)
            fallback.assert_called_once()

    def test_find_openssl_windows_git_exec_path_and_program_files(self):
        git_root = self.base / "GitInstall"
        exec_path = git_root / "mingw64" / "libexec" / "git-core"
        exec_path.mkdir(parents=True)
        usr_openssl = git_root / "usr" / "bin" / "openssl.exe"
        usr_openssl.parent.mkdir(parents=True)
        usr_openssl.write_text("", encoding="utf-8")
        git_bin = git_root / "cmd" / "git.exe"
        git_bin.parent.mkdir()
        git_bin.touch()
        control = self.base / "control"
        target = control / ".agora" / "worktrees" / "target"
        target.mkdir(parents=True)
        (control / "git.exe").touch()
        git_env = {"PATH": os.pathsep.join([str(control), str(git_bin.parent)]), "PATHEXT": ".exe"}

        fake_git = subprocess.CompletedProcess(
            [str(git_bin), "--exec-path"], 0, stdout=str(exec_path) + "\n", stderr=""
        )
        with patch.object(sys, "platform", "win32"), \
                patch.dict(os.environ, git_env, clear=True), \
                patch.object(subprocess, "run", return_value=fake_git) as run_mock:
            found = ghapp.find_openssl(workspace=target)
        self.assertEqual(found, str(usr_openssl.resolve()))
        run_mock.assert_called_once()
        self.assertEqual(run_mock.call_args.args[0], [str(git_bin.resolve()), "--exec-path"])

        # 若 usr/bin 不存在，改查 mingw64/bin/openssl.exe
        usr_openssl.unlink()
        mingw_openssl = git_root / "mingw64" / "bin" / "openssl.exe"
        mingw_openssl.parent.mkdir(parents=True)
        mingw_openssl.write_text("", encoding="utf-8")
        with patch.object(sys, "platform", "win32"), \
                patch.dict(os.environ, git_env, clear=True), \
                patch.object(subprocess, "run", return_value=fake_git):
            found = ghapp.find_openssl(workspace=target)
        self.assertEqual(found, str(mingw_openssl.resolve()))

        # git --exec-path 失敗時，查 ProgramFiles 下的 Git
        pf_dir = self.base / "PF"
        pf_openssl = pf_dir / "Git" / "usr" / "bin" / "openssl.exe"
        pf_openssl.parent.mkdir(parents=True)
        pf_openssl.write_text("", encoding="utf-8")
        with patch.object(sys, "platform", "win32"), \
                patch.object(subprocess, "run", side_effect=FileNotFoundError("no git")), \
                patch.dict(os.environ, {**git_env, "ProgramFiles": str(pf_dir)}, clear=True):
            found = ghapp.find_openssl()
        self.assertEqual(found, str(pf_openssl.resolve()))

    def test_windows_git_fallback_skips_cwd_and_workspace_git(self):
        cwd = self.base / "cwd"
        cwd.mkdir()
        for directory in (cwd, self.workspace):
            (directory / "git.exe").touch()
        pf_dir = self.base / "PF"
        openssl = pf_dir / "Git" / "usr" / "bin" / "openssl.exe"
        openssl.parent.mkdir(parents=True)
        openssl.touch()
        env = {
            "PATH": os.pathsep.join((".", str(cwd), str(self.workspace))),
            "PATHEXT": ".exe",
            "ProgramFiles": str(pf_dir),
        }
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(cwd)
        with patch.object(sys, "platform", "win32"), patch.dict(os.environ, env, clear=True), \
                patch.object(subprocess, "run") as run_mock:
            self.assertEqual(ghapp.find_openssl(workspace=self.workspace), str(openssl))
        run_mock.assert_not_called()

    def test_missing_openssl_raises_without_fallback_signing(self):
        with patch.dict(os.environ, {"PATH": ""}, clear=True), \
                patch.object(ghapp, "_windows_openssl_candidates", return_value=[]), \
                patch.object(subprocess, "run") as run_mock:
            with self.assertRaises(ghapp.GhAppError):
                ghapp.create_jwt("123456", self.key_path, now=1_765_800_000)
            run_mock.assert_not_called()


class TestPermissionsWhitelist(GhAppTestBase):
    def test_accepts_allowed_permissions_and_rejects_disallowed(self):
        self.assertEqual(
            ghapp.validate_permissions({"issues": "write", "metadata": "read"}),
            {"issues": "write", "metadata": "read"},
        )
        self.assertEqual(ghapp.validate_permissions({"issues": "read"}), {"issues": "read"})
        self.assertEqual(ghapp.validate_permissions({"metadata": "read"}), {"metadata": "read"})

        disallowed = [
            {},
            {"contents": "write"},
            {"contents": "read"},
            {"workflows": "write"},
            {"administration": "write"},
            {"pull_requests": "write"},
            {"metadata": "write"},
            {"issues": "admin"},
            {"issues": "write", "contents": "read"},
        ]
        for perms in disallowed:
            with self.subTest(perms=perms), self.assertRaises(ghapp.GhAppError):
                ghapp.validate_permissions(perms)

    def test_installation_token_rejects_disallowed_before_any_call(self):
        with patch.object(ghapp, "find_openssl") as find_mock, \
                patch("urllib.request.urlopen") as url_mock:
            for perms in ({"contents": "write"}, {"workflows": "write"}, {"administration": "read"}):
                with self.subTest(perms=perms), self.assertRaises(ghapp.GhAppError):
                    ghapp.installation_token("richardjheng", "agora", perms, workspace=self.workspace)
            find_mock.assert_not_called()
            url_mock.assert_not_called()


class TestGitHubRestAndCaching(GhAppTestBase):
    def test_installation_id_cached_and_separated_by_repo(self):
        fake_run, _ = self._fake_openssl_run()
        requests = []

        def fake_urlopen(req, timeout=None):
            requests.append((req, timeout))
            if req.full_url.endswith("/repos/richardjheng/agora/installation"):
                return _FakeResponse({"id": 1001})
            if req.full_url.endswith("/repos/richardjheng/taixu/installation"):
                return _FakeResponse({"id": 1002})
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch.object(ghapp, "find_openssl", return_value=self.fake_openssl), \
                patch.object(subprocess, "run", side_effect=fake_run), \
                patch("urllib.request.urlopen", side_effect=fake_urlopen):
            id1 = ghapp.installation_id_for("richardjheng", "agora", workspace=self.workspace, now=1_765_800_000)
            id1_cached = ghapp.installation_id_for("richardjheng", "agora", workspace=self.workspace, now=1_765_800_010)
            id2 = ghapp.installation_id_for("richardjheng", "taixu", workspace=self.workspace, now=1_765_800_020)

        self.assertEqual(id1, 1001)
        self.assertEqual(id1_cached, 1001)
        self.assertEqual(id2, 1002)
        self.assertEqual(len(requests), 2)

        req0, timeout0 = requests[0]
        self.assertEqual(timeout0, ghapp.DEFAULT_TIMEOUT)
        self.assertEqual(req0.get_header("Accept"), "application/vnd.github+json")
        self.assertEqual(req0.get_header("X-github-api-version"), ghapp.API_VERSION)
        self.assertEqual(req0.get_header("User-agent"), "agora")
        self.assertTrue(req0.get_header("Authorization").startswith("Bearer eyJ"))

    def test_installation_token_scoped_cached_refreshed_and_keyed_by_permissions(self):
        fake_run, _ = self._fake_openssl_run()
        base_dt = datetime(2026, 12, 15, 16, 0, 0, tzinfo=timezone.utc)
        expires_dt = base_dt + timedelta(hours=1)
        expires_iso = expires_dt.isoformat().replace("+00:00", "Z")
        next_expires_iso = (expires_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z")

        token_calls = []
        issued = iter([
            ("ghs_firstToken1234567890abcdef123456", expires_iso),
            ("ghs_refreshedToken_1234567890_abcdef_123456", next_expires_iso),
            ("ghs_readOnlyToken1234567890abcdef1234", next_expires_iso),
        ])

        def fake_urlopen(req, timeout=None):
            if req.full_url.endswith("/repos/richardjheng/agora/installation"):
                return _FakeResponse({"id": 777})
            if req.full_url.endswith("/app/installations/777/access_tokens"):
                body = json.loads(req.data.decode("utf-8"))
                token_calls.append((req, body))
                tok, exp = next(issued)
                return _FakeResponse({"token": tok, "expires_at": exp})
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch.object(ghapp, "find_openssl", return_value=self.fake_openssl), \
                patch.object(subprocess, "run", side_effect=fake_run), \
                patch("urllib.request.urlopen", side_effect=fake_urlopen):
            t1 = ghapp.installation_token(
                "richardjheng", "agora", {"issues": "write"},
                workspace=self.workspace, now=base_dt,
            )
            # 過期前 5 分 1 秒：快取命中
            t2 = ghapp.installation_token(
                "richardjheng", "agora", {"issues": "write"},
                workspace=self.workspace, now=expires_dt - timedelta(seconds=301),
            )
            # 剛好進入過期前 5 分鐘：重新取得
            t3 = ghapp.installation_token(
                "richardjheng", "agora", {"issues": "write"},
                workspace=self.workspace, now=expires_dt - timedelta(seconds=300),
            )
            # 不同權限：使用不同快取鍵
            t4 = ghapp.installation_token(
                "richardjheng", "agora", {"issues": "read"},
                workspace=self.workspace, now=expires_dt - timedelta(seconds=290),
            )

        self.assertEqual(t1, "ghs_firstToken1234567890abcdef123456")
        self.assertEqual(t2, t1)
        self.assertEqual(t3, "ghs_refreshedToken_1234567890_abcdef_123456")
        self.assertEqual(t4, "ghs_readOnlyToken1234567890abcdef1234")
        self.assertEqual(len(token_calls), 3)

        # 驗證請求 body 限縮到單一 repo 與指定權限
        self.assertEqual(token_calls[0][1], {"repositories": ["agora"], "permissions": {"issues": "write"}})
        self.assertEqual(token_calls[1][1], {"repositories": ["agora"], "permissions": {"issues": "write"}})
        self.assertEqual(token_calls[2][1], {"repositories": ["agora"], "permissions": {"issues": "read"}})

    def test_token_cache_order_independent_memory_only_and_client_isolation(self):
        fake_run, _ = self._fake_openssl_run()
        base_dt = datetime(2026, 12, 15, 16, 0, 0, tzinfo=timezone.utc)
        expires_iso = (base_dt + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        before_files = sorted(str(p) for p in self.base.rglob("*"))

        call_count = 0

        def fake_urlopen(req, timeout=None):
            nonlocal call_count
            call_count += 1
            if req.full_url.endswith("/installation"):
                return _FakeResponse({"id": 888})
            return _FakeResponse({
                "token": f"ghs_MemoryOnlyToken_{call_count}_1234567890abcdef",
                "expires_at": expires_iso,
            })

        with patch.object(ghapp, "find_openssl", return_value=self.fake_openssl), \
                patch.object(subprocess, "run", side_effect=fake_run), \
                patch("urllib.request.urlopen", side_effect=fake_urlopen):
            client_a = ghapp.GhAppClient.from_config(workspace=self.workspace)
            client_b = ghapp.GhAppClient.from_config(workspace=self.workspace)
            ta1 = client_a.installation_token("richardjheng", "agora", {"issues": "write", "metadata": "read"}, now=base_dt)
            ta2 = client_a.installation_token("richardjheng", "agora", {"metadata": "read", "issues": "write"}, now=base_dt)
            tb1 = client_b.installation_token("richardjheng", "agora", {"issues": "write", "metadata": "read"}, now=base_dt)

        self.assertEqual(ta1, ta2)
        self.assertNotEqual(ta1, tb1)
        # 確認權杖只存於記憶體，未在磁碟新增任何檔案
        after_files = sorted(str(p) for p in self.base.rglob("*"))
        self.assertEqual(before_files, after_files)

    def test_bot_identity_and_caching(self):
        requests = []

        def fake_urlopen(req, timeout=None):
            requests.append(req)
            self.assertEqual(req.full_url, "https://api.github.com/users/agora-bot%5Bbot%5D")
            self.assertIsNone(req.get_header("Authorization"))
            return _FakeResponse({"id": 98765432, "login": "agora-bot[bot]"})

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            ident1 = ghapp.bot_identity(workspace=self.workspace)
            ident1["name"] = "mutated"
            ident2 = ghapp.bot_identity(workspace=self.workspace)

        self.assertEqual(len(requests), 1)
        self.assertEqual(
            ident2,
            {
                "id": 98765432,
                "name": "agora-bot[bot]",
                "email": "98765432+agora-bot[bot]@users.noreply.github.com",
            },
        )


class TestErrorHandlingAndNoUserFallback(GhAppTestBase):
    def test_bot_identity_retries_transient_errors_then_caches_success(self):
        errors = (
            urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed")),
            urllib.error.URLError(ConnectionRefusedError("connection refused")),
            ConnectionResetError("connection reset"),
            TimeoutError("timed out"),
            _http_error(ghapp.API_BASE, 503, '{"message":"Unavailable"}'),
        )
        for error in errors:
            ghapp.clear_cache()
            with self.subTest(error=error), patch(
                "urllib.request.urlopen", side_effect=[error, _FakeResponse({"id": 123})]
            ) as opener, patch.object(ghapp.time, "sleep") as sleep:
                self.assertEqual(ghapp.bot_identity(workspace=self.workspace)["id"], 123)
                self.assertEqual(ghapp.bot_identity(workspace=self.workspace)["id"], 123)
                self.assertEqual(opener.call_count, 2)
                sleep.assert_called_once_with(2)

    def test_bot_identity_stops_after_three_retries(self):
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")) as opener, \
                patch.object(ghapp.time, "sleep") as sleep:
            with self.assertRaises(ghapp.GhAppError) as caught:
                ghapp.bot_identity(workspace=self.workspace)
        self.assertTrue(caught.exception.transient)
        self.assertEqual([call.kwargs["timeout"] for call in opener.call_args_list], [7, 7, 7, 7])
        self.assertEqual([call.args for call in sleep.call_args_list], [(2,), (4,), (8,)])

    def test_bot_identity_does_not_retry_configuration_errors(self):
        with patch("urllib.request.urlopen") as opener, patch.object(ghapp.time, "sleep") as sleep:
            self.key_path.unlink()
            with self.assertRaises(ghapp.GhAppError) as caught:
                ghapp.bot_identity(workspace=self.workspace)
            self.assertFalse(caught.exception.transient)
            opener.assert_not_called()
            self.key_path.touch()

            for status in (401, 403):
                with self.subTest(status=status):
                    opener.reset_mock(side_effect=True)
                    opener.side_effect = _http_error(ghapp.API_BASE, status, "")
                    with self.assertRaises(ghapp.GhAppError) as caught:
                        ghapp.bot_identity(workspace=self.workspace)
                    self.assertFalse(caught.exception.transient)
                    self.assertEqual(caught.exception.status_code, status)
                    opener.assert_called_once()
            sleep.assert_not_called()

    def test_http_401_403_404_messages_are_actionable_and_never_leak_secrets(self):
        fake_run, _ = self._fake_openssl_run()
        leaked_ghs = "ghs_SecretInstallationToken_1234567890_abcdef"
        leaked_ghp = "ghp_SecretPersonalToken1234567890abcdef1234"
        leaked_pat = "github_pat_11SECRET0123456789_abcdefghijklmnopqrstuvwxyz0123456789"
        leaked_jwt = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiIxMjM0NTYifQ.sigPayload123456"
        leaked_pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAsecret\n-----END RSA PRIVATE KEY-----"

        cases = [
            (401, "App ID"),
            (403, "權限不足"),
            (404, "未安裝"),
        ]
        for code, expected_hint in cases:
            ghapp.clear_cache()
            echoed = json.dumps({
                "message": f"failed {leaked_ghs} {leaked_ghp} {leaked_pat} {leaked_jwt} {leaked_pem}"
            })

            def fake_urlopen(req, timeout=None, _code=code, _body=echoed):
                raise _http_error(req.full_url, _code, _body)

            with self.subTest(code=code), \
                    patch.object(ghapp, "find_openssl", return_value=self.fake_openssl), \
                    patch.object(subprocess, "run", side_effect=fake_run), \
                    patch("urllib.request.urlopen", side_effect=fake_urlopen):
                with self.assertRaises(ghapp.GhAppError) as ctx:
                    ghapp.installation_id_for("richardjheng", "agora", workspace=self.workspace, now=1_765_800_000)
                msg = str(ctx.exception)
                self.assertEqual(ctx.exception.status_code, code)
                self.assertIn(expected_hint, msg)
                for secret in (leaked_ghs, leaked_ghp, leaked_pat, leaked_jwt, "MIIEowIBAAKCAQEAsecret", "eyJhbGci"):
                    self.assertNotIn(secret, msg)

        # POST /access_tokens 階段回傳 403 也不得洩漏 JWT 或權杖
        ghapp.clear_cache()

        def fake_token_403(req, timeout=None):
            if req.full_url.endswith("/installation"):
                return _FakeResponse({"id": 99})
            raise _http_error(req.full_url, 403, json.dumps({"message": f"denied {leaked_ghs} {leaked_jwt}"}))

        with patch.object(ghapp, "find_openssl", return_value=self.fake_openssl), \
                patch.object(subprocess, "run", side_effect=fake_run), \
                patch("urllib.request.urlopen", side_effect=fake_token_403):
            with self.assertRaises(ghapp.GhAppError) as ctx:
                ghapp.installation_token("richardjheng", "agora", {"issues": "write"}, workspace=self.workspace, now=1_765_800_000)
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertIn("權限不足", str(ctx.exception))
            self.assertNotIn(leaked_ghs, str(ctx.exception))
            self.assertNotIn(leaked_jwt, str(ctx.exception))

        # bot_identity 404 應給出檢查 slug 的提示
        ghapp.clear_cache()
        with patch("urllib.request.urlopen", side_effect=lambda req, timeout=None: (_ for _ in ()).throw(_http_error(req.full_url, 404, '{"message":"Not Found"}'))):
            with self.assertRaises(ghapp.GhAppError) as ctx:
                ghapp.bot_identity(workspace=self.workspace)
            self.assertEqual(ctx.exception.status_code, 404)
            self.assertIn("slug", str(ctx.exception))

    def test_never_reads_gh_token_or_github_token_and_never_falls_back(self):
        fake_run, _ = self._fake_openssl_run()
        env_gh = "ghp_UserPersonalGhToken1234567890abcdefghij"
        env_github = "github_pat_11USER0123456789_abcdefghijklmnopqrstuvwxyz0123456789"
        seen_auth = []

        def fake_urlopen(req, timeout=None):
            seen_auth.append(req.get_header("Authorization"))
            if req.full_url.endswith("/repos/richardjheng/agora/installation"):
                return _FakeResponse({"id": 55})
            if req.full_url.endswith("/app/installations/55/access_tokens"):
                return _FakeResponse({
                    "token": "ghs_AppTokenOnly1234567890abcdefghij1234",
                    "expires_at": "2026-12-15T18:00:00Z",
                })
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch.dict(os.environ, {"GH_TOKEN": env_gh, "GITHUB_TOKEN": env_github}, clear=False), \
                patch.object(ghapp, "find_openssl", return_value=self.fake_openssl), \
                patch.object(subprocess, "run", side_effect=fake_run), \
                patch("urllib.request.urlopen", side_effect=fake_urlopen):
            tok = ghapp.installation_token(
                "richardjheng", "agora", {"issues": "read"},
                workspace=self.workspace, now=1_765_800_000,
            )
            self.assertEqual(tok, "ghs_AppTokenOnly1234567890abcdefghij1234")
            for auth in seen_auth:
                self.assertNotIn(env_gh, auth or "")
                self.assertNotIn(env_github, auth or "")

        # App 設定缺失時直接報錯，絕不退回 GH_TOKEN / GITHUB_TOKEN
        self.config_file.unlink()
        ghapp.clear_cache()
        with patch.dict(os.environ, {"GH_TOKEN": env_gh, "GITHUB_TOKEN": env_github}, clear=False), \
                patch("urllib.request.urlopen") as url_mock:
            with self.assertRaises(ghapp.GhAppError) as ctx:
                ghapp.installation_token("richardjheng", "agora", {"issues": "read"}, workspace=self.workspace)
            self.assertNotIn(env_gh, str(ctx.exception))
            self.assertNotIn(env_github, str(ctx.exception))
            url_mock.assert_not_called()


class TestPartiesRedactGitHubTokens(unittest.TestCase):
    def test_redacts_ghp_ghs_old_and_new_and_github_pat(self):
        tokens = [
            "ghp_1234567890abcdefghijklmnopqrstuvwxyz",
            "gho_1234567890abcdefghijklmnopqrstuvwxyz",
            "ghu_1234567890abcdefghijklmnopqrstuvwxyz",
            "ghr_1234567890abcdefghijklmnopqrstuvwxyz",
            # 舊版 ghs_（36 碼）
            "ghs_1234567890abcdefghijklmnopqrstuvwxyz",
            # 新版較長且含底線的 ghs_
            "ghs_v2_1234567890abcdef_GHIJKLMNOPQRSTUV_0123456789abcdef_xyz",
            # Fine-grained PAT
            "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH",
        ]
        for token in tokens:
            with self.subTest(token=token):
                cleaned = parties.redact(f"error using {token} in request")
                self.assertNotIn(token, cleaned)
                self.assertIn("[REDACTED]", cleaned)
                # 緊鄰中文時也應遮蔽
                cleaned_cjk = parties.redact(f"權杖{token}已失效")
                self.assertNotIn(token, cleaned_cjk)
                self.assertEqual(cleaned_cjk, "權杖[REDACTED]已失效")

    def test_existing_redact_behavior_preserved(self):
        sample = {
            "authorization": "secret",
            "message": "Bearer abc123.xyz sk-1234567890abcdef https://user:pass@example.com/a?key=val",
            "safe": "normal text with ghs_short",
        }
        redacted = parties.redact(sample)
        self.assertEqual(redacted["authorization"], "[REDACTED]")
        self.assertNotIn("abc123.xyz", redacted["message"])
        self.assertNotIn("sk-1234567890abcdef", redacted["message"])
        self.assertNotIn("user:pass", redacted["message"])
        self.assertNotIn("=val", redacted["message"])
        self.assertEqual(redacted["safe"], "normal text with ghs_short")


class TestApprovalAppReadOnlyAndDestinations(GhAppTestBase):
    def setUp(self):
        super().setUp()
        self.approval_cfg = self.home / ".agora" / "approval-app.json"
        self.approval_cfg.write_text(
            json.dumps({
                "app_id": 654321,
                "slug": "agora-approval-ro",
                "private_key_path": str(self.key_path),
            }),
            encoding="utf-8",
        )
        os.environ.pop(ghapp.APPROVAL_CONFIG_ENV, None)

    def test_validate_api_url_enforces_strict_github_api_destination(self):
        self.assertEqual(
            ghapp.validate_api_url("/repos/example/private-repo"),
            "https://api.github.com/repos/example/private-repo",
        )
        self.assertEqual(
            ghapp.validate_api_url("https://api.github.com/repos/example/private-repo/issues/1"),
            "https://api.github.com/repos/example/private-repo/issues/1",
        )
        for bad in (
            "",
            "http://api.github.com/repos/example/private-repo",
            "https://evil.example/repos/example/private-repo",
            "https://api.github.com:8443/repos/example/private-repo",
            "https://user@api.github.com/repos/example/private-repo",
            "https://user:pass@api.github.com/repos/example/private-repo",
            "file:///etc/passwd",
        ):
            with self.subTest(bad=bad), self.assertRaises(ghapp.GhAppError):
                ghapp.validate_api_url(bad)

    def test_approval_token_uses_independent_config_repo_id_and_readonly_permissions(self):
        fake_run, _ = self._fake_openssl_run()
        now_dt = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
        expires_iso = (now_dt + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
        requests = []

        def opener(req, timeout=None):
            requests.append((req.get_method(), req.full_url, req.data))
            if req.full_url.endswith("/repos/example/private-repo/installation"):
                return _FakeResponse({"id": 4444})
            if req.full_url.endswith("/app/installations/4444/access_tokens"):
                return _FakeResponse({
                    "token": "ghs_ApprovalReadOnlyToken_1234567890",
                    "expires_at": expires_iso,
                    "repository_selection": "selected",
                    "permissions": {"issues": "read", "metadata": "read"},
                    "repositories": [{"id": 246810, "private": True}],
                })
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch.object(ghapp, "find_openssl", return_value=self.fake_openssl), \
                patch.object(subprocess, "run", side_effect=fake_run):
            tok = ghapp.approval_installation_token(
                "example",
                "private-repo",
                246810,
                workspace=self.workspace,
                now=now_dt,
                opener=opener,
            )

        self.assertEqual(tok, "ghs_ApprovalReadOnlyToken_1234567890")
        self.assertEqual(requests[0][1], "https://api.github.com/repos/example/private-repo/installation")
        body = json.loads(requests[1][2].decode("utf-8"))
        self.assertEqual(body, {"repository_ids": [246810], "permissions": {"issues": "read", "metadata": "read"}})

        # Reject config inside workspace
        inside_cfg = self.workspace / "approval-app.json"
        inside_cfg.write_text(self.approval_cfg.read_text(encoding="utf-8"), encoding="utf-8")
        with self.assertRaises(ghapp.GhAppError):
            ghapp.approval_installation_token(
                "example", "private-repo", 246810, workspace=self.workspace, config_file=inside_cfg, opener=opener
            )

    def test_approval_token_rejects_scope_mismatch_wrong_repo_expired_and_redirects(self):
        fake_run, _ = self._fake_openssl_run()
        now_dt = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
        future_iso = (now_dt + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
        past_iso = (now_dt - timedelta(seconds=1)).isoformat().replace("+00:00", "Z")

        bad_payloads = [
            {"token": "ghs_x1", "expires_at": future_iso, "permissions": {"issues": "write", "metadata": "read"}, "repositories": [{"id": 246810, "private": True}]},
            {"token": "ghs_x2", "expires_at": future_iso, "permissions": {"contents": "read", "issues": "read", "metadata": "read"}, "repositories": [{"id": 246810, "private": True}]},
            {"token": "ghs_x3", "expires_at": future_iso, "permissions": {"metadata": "read"}, "repositories": [{"id": 246810, "private": True}]},
            {"token": "ghs_x4", "expires_at": future_iso, "permissions": {"issues": "read", "metadata": "read"}, "repositories": [{"id": 999999, "private": True}]},
            {"token": "ghs_x5", "expires_at": future_iso, "permissions": {"issues": "read", "metadata": "read"}, "repositories": [{"id": 246810, "private": False}]},
            {"token": "ghs_x6", "expires_at": future_iso, "permissions": {"issues": "read", "metadata": "read"}, "repository_selection": "all"},
            {"token": "ghs_x7", "expires_at": past_iso, "permissions": {"issues": "read", "metadata": "read"}, "repositories": [{"id": 246810, "private": True}]},
        ]
        for payload in bad_payloads:
            def bad_opener(req, timeout=None, _payload=payload):
                if req.full_url.endswith("/installation"):
                    return _FakeResponse({"id": 4444})
                return _FakeResponse(_payload)

            with self.subTest(payload=payload), \
                    patch.object(ghapp, "find_openssl", return_value=self.fake_openssl), \
                    patch.object(subprocess, "run", side_effect=fake_run):
                with self.assertRaises(ghapp.GhAppError):
                    ghapp.approval_installation_token(
                        "example", "private-repo", 246810,
                        workspace=self.workspace, now=now_dt, opener=bad_opener,
                    )

        # Redirects (both HTTPError 301/302 and status=302 response) must be rejected
        for label, resp_factory in (
            ("http_error_301", lambda: _http_error(ghapp.API_BASE, 301, "{}")),
            ("status_302", lambda: _FakeResponse({}, status=302)),
        ):
            def redirect_opener(req, timeout=None, _factory=resp_factory):
                val = _factory()
                if isinstance(val, BaseException):
                    raise val
                return val

            with self.subTest(redirect=label), self.assertRaises(ghapp.GhAppError):
                ghapp.approval_repository("example", "private-repo", "ghs_FakeToken_123", opener=redirect_opener)
            with self.subTest(redirect_issue=label), self.assertRaises(ghapp.GhAppError):
                ghapp.approval_issue("example", "private-repo", 77, "ghs_FakeToken_123", opener=redirect_opener)
            with self.subTest(redirect_comment=label), self.assertRaises(ghapp.GhAppError):
                ghapp.approval_issue_comment("example", "private-repo", 5001, "ghs_FakeToken_123", opener=redirect_opener)


if __name__ == "__main__":
    unittest.main()
