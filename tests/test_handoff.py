"""Offline coverage of handoff authorization and real Git operations on bare repos."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agoralib import cli, ghapp, handoff

NAME = "sample/private-handoff"
ORIGIN = "sample/main-project"
TOKEN = "fake-handoff-token"
DUMMY_ID = 98765
HANDOFF_URL = f"https://github.com/{NAME}.git"
ORIGIN_URL = f"https://github.com/{ORIGIN}.git"


class HandoffAppTests(unittest.TestCase):
    def test_token_uses_only_repo_id_and_handoff_permissions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = root / "project"
            workspace.mkdir()
            app = ghapp.AppConfig("12", "handoff-app", root / "unused-key.pem")
            permissions = {"contents": "write", "metadata": "read"}
            expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            requested = []

            def opener(request, timeout):
                requested.append((request.full_url, request.get_method(), request.data, timeout))
                if request.get_method() == "GET":
                    return io.BytesIO(b'{"id":42}')
                return io.BytesIO(json.dumps({
                    "token": TOKEN, "expires_at": expires, "permissions": permissions,
                    "repositories": [{"id": DUMMY_ID}],
                }).encode())

            with patch.object(Path, "home", return_value=root), \
                 patch.object(ghapp, "load_config", return_value=app) as load, \
                 patch.object(ghapp, "create_jwt", return_value="fake-app-jwt"):
                token = ghapp.handoff_installation_token(*NAME.split("/"), DUMMY_ID, workspace=workspace,
                                                         opener=opener)
            self.assertEqual(token, TOKEN)
            load.assert_called_once_with(root / ".agora" / "handoff-app.json", workspace=workspace)
            self.assertEqual(requested[0][:3], (f"https://api.github.com/repos/{NAME}/installation", "GET", None))
            self.assertEqual(requested[1][:2], ("https://api.github.com/app/installations/42/access_tokens", "POST"))
            self.assertEqual(json.loads(requested[1][2]), {"repository_ids": [DUMMY_ID], "permissions": permissions})
            self.assertTrue(all(call[3] > 0 for call in requested))
            with self.assertRaises(ghapp.GhAppError):
                ghapp.validate_permissions({"contents": "write"})


@unittest.skipUnless(shutil.which("git"), "Git required for offline handoff tests")
class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agora-handoff-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.root = self.base / "control"
        self.root.mkdir()
        self.origin = self.base / "origin.git"
        self.remote = self.base / "handoff.git"
        for path in (self.origin, self.remote):
            path.mkdir()

        env = {k: v for k, v in os.environ.items() if k not in handoff._AI_ENV
               and not k.startswith("AGORA_") and not k.upper().startswith("GIT_")}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home), XDG_CONFIG_HOME=str(self.home),
                   TERM_PROGRAM="test-shell")
        self.mock(patch.dict(os.environ, env, clear=True))
        self.mock(patch.object(Path, "home", return_value=self.home))
        self.git = shutil.which("git")
        self.command(self.root, "init", "--template=")
        tree = self.command(self.root, "mktree", input_text="")
        identity = ("-c", "user.name=Local fixture", "-c", "user.email=fixture@example.invalid")
        self.sha = self.command(self.root, *identity, "commit-tree", tree, "-m", "source fixture")
        self.command(self.root, "update-ref", "refs/heads/main", self.sha)
        self.command(self.root, "symbolic-ref", "HEAD", "refs/heads/main")
        for path in (self.origin, self.remote):
            self.command(path, "init", "--bare", "--template=")
            self.command(path, "fetch", "--no-tags", str(self.root), "refs/heads/main:refs/heads/main")
            self.command(path, "symbolic-ref", "HEAD", "refs/heads/main")
        self.command(self.root, "remote", "add", "origin", ORIGIN_URL)
        self.record = {
            "id": DUMMY_ID, "full_name": NAME, "private": True, "visibility": "private", "default_branch": "main",
        }
        self.origin_status = 404
        self.api = self.mock(patch.object(ghapp, "handoff_repository", side_effect=self.repository))
        self.token = self.mock(patch.object(ghapp, "handoff_installation_token", return_value=TOKEN))
        self.effects = []
        self.git_envs = []
        self.before_transport = None
        real_git = handoff._run_git

        def redirect_transport(binary, cwd, args, **kwargs):
            # Keep the real git push/lease/ls-remote arguments. Substitute only a
            # local transport and never allow an external network request.
            if not any(arg.startswith("--config-env=") for arg in args):
                return real_git(binary, cwd, args, **kwargs)
            command = "push" if "push" in args else "ls-remote"
            self.assertIn(HANDOFF_URL, args)
            self.assertNotIn(ORIGIN_URL, args)
            self.assertNotIn(TOKEN, " ".join(args))
            env = kwargs["env"]
            self.git_envs.append(env)
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
            self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
            self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
            self.assertIn("-c", args)
            self.assertIn("credential.helper=", args)
            self.assertIn("http.followRedirects=false", args)
            self.assertIn("AGORA_HANDOFF_HTTP_HEADER", env)
            if self.before_transport is not None:
                self.before_transport(command, args)
            self.effects.append((command, args[-1]))
            kwargs["env"] = {**env, "GIT_ALLOW_PROTOCOL": "file"}
            local_args = tuple(str(self.remote) if arg == HANDOFF_URL else arg for arg in args)
            return real_git(binary, cwd, local_args, **kwargs)

        self.mock(patch.object(handoff, "_run_git", side_effect=redirect_transport))
        self.messages = []

    def mock(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def command(self, root, *args, input_text=None):
        result = subprocess.run(
            [self.git, *args], cwd=root, text=True, encoding="utf-8", errors="replace",
            capture_output=True, check=True, input=input_text, timeout=15,
            env={**os.environ, "GIT_ALLOW_PROTOCOL": "file", "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_CONFIG_GLOBAL": os.devnull},
        )
        return result.stdout.strip()

    def repository(self, owner, name, token):
        self.assertEqual(token, TOKEN)
        target = f"{owner}/{name}"
        if target == NAME:
            return self.record.copy()
        if target == ORIGIN and self.origin_status == 200:
            return {"full_name": ORIGIN, "id": 10, "private": True}
        if target == ORIGIN:
            raise ghapp.GhAppError("fake response", status_code=self.origin_status)
        self.fail(f"Unexpected repository API lookup: {target}")

    def setup_handoff(self):
        handoff.setup(self.root, NAME, DUMMY_ID, emit=self.messages.append)

    def authorize(self, days=7):
        with patch.object(handoff, "_interactive", return_value=True), patch("builtins.input", return_value=NAME):
            handoff.authorize(self.root, days, emit=self.messages.append)

    def authorization_file(self):
        return self.home / ".agora" / "handoff-auth.json"

    def stored(self):
        records = json.loads(self.authorization_file().read_text(encoding="utf-8"))
        return records.get(os.path.normcase(str(self.root)))

    def refs(self, path):
        return self.command(path, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads").splitlines()

    def test_setup_checks_sha_cleans_probe_and_is_repeatable(self):
        self.setup_handoff()
        handoff.setup(self.root, NAME, emit=self.messages.append)
        self.assertEqual(self.command(self.root, "remote", "get-url", "handoff"), HANDOFF_URL)
        self.assertEqual(self.refs(self.remote), [f"{self.sha} refs/heads/main"])
        self.assertEqual(self.refs(self.origin), [f"{self.sha} refs/heads/main"])
        pushes = [refspec for op, refspec in self.effects if op == "push"]
        self.assertEqual(len(pushes), 4)
        for create, delete in zip(pushes[::2], pushes[1::2]):
            self.assertIn(":refs/heads/wip/agora-setup-probe-", create)
            self.assertFalse(create.startswith(self.sha))
            self.assertEqual(delete, ":" + create.split(":")[1])
        self.assertEqual(self.token.call_count, 2)
        self.token.assert_called_with(*NAME.split("/"), DUMMY_ID, workspace=self.root)
        self.assertFalse(self.authorization_file().exists())
        self.assertIn("agora handoff authorize", self.messages[-1])

    def test_setup_rejects_public_repo_or_unexpected_id(self):
        for update, error in (
            ({"private": False, "visibility": "public"}, "private"),
            ({"private": True, "visibility": "internal"}, "private"),
            ({"private": True, "visibility": "private", "id": DUMMY_ID + 1}, "ID"),
        ):
            with self.subTest(update=update):
                self.record.update(update)
                with self.assertRaisesRegex(handoff.HandoffError, error):
                    self.setup_handoff()
        self.assertEqual(self.effects, [])
        self.assertNotIn("handoff", self.command(self.root, "remote").splitlines())

    def test_setup_rejects_origin_alias_before_app_call(self):
        self.command(self.root, "remote", "set-url", "origin", "git@github.com:SAMPLE/MAIN-PROJECT.git")
        with self.assertRaisesRegex(handoff.HandoffError, "origin"):
            handoff.setup(self.root, ORIGIN, DUMMY_ID, emit=self.messages.append)
        self.token.assert_not_called()
        self.assertEqual(self.effects, [])

    def test_setup_rejects_repo_matching_origin_push_url(self):
        self.command(self.root, "remote", "set-url", "--push", "origin", HANDOFF_URL)
        with self.assertRaisesRegex(handoff.HandoffError, "origin"):
            self.setup_handoff()
        self.token.assert_not_called()
        self.assertEqual(self.effects, [])

    def test_setup_requires_origin_api_denial(self):
        for code in (200, 401, 500):
            with self.subTest(code=code):
                self.origin_status = code
                with self.assertRaisesRegex(handoff.HandoffError, "origin"):
                    self.setup_handoff()
        self.assertEqual(self.effects, [])
        self.origin_status = 403
        self.setup_handoff()

    def test_setup_stops_for_existing_different_remote(self):
        self.command(self.root, "remote", "add", "handoff", "https://github.com/sample/existing.git")
        with self.assertRaisesRegex(handoff.HandoffError, "既有 handoff"):
            self.setup_handoff()
        self.assertEqual(self.effects, [])

    def test_probe_lease_protects_a_replaced_ref_and_reports_residue(self):
        def replace_probe_before_delete(command, args):
            if command == "push" and args[-1].startswith(":"):
                self.command(self.remote, "update-ref", args[-1][1:], self.sha)

        self.before_transport = replace_probe_before_delete
        with self.assertRaisesRegex(handoff.HandoffError, "探測 ref .*仍殘留"):
            self.setup_handoff()
        self.assertIn("refs/heads/wip/agora-setup-probe-", "\n".join(self.refs(self.remote)))
        self.assertNotIn("handoff", self.command(self.root, "remote").splitlines())

    def test_empty_repository_must_be_initialized_before_probe(self):
        self.command(self.remote, "update-ref", "-d", "refs/heads/main")
        with self.assertRaisesRegex(handoff.HandoffError, "尚無預設分支"):
            self.setup_handoff()
        self.assertTrue(all(op != "push" for op, _ in self.effects))
        self.assertEqual(self.refs(self.remote), [])

    def test_authorize_requires_human_tty_and_exact_name(self):
        with patch.object(handoff, "_interactive", return_value=False):
            with self.assertRaisesRegex(handoff.HandoffError, "互動終端"):
                handoff.authorize(self.root)
        with patch.object(handoff, "_interactive", return_value=True):
            for name in ("AGORA_INVOKED", "CLAUDECODE", "CODEX_THREAD_ID", "ANTIGRAVITY_SESSION_ID"):
                with self.subTest(name=name), patch.dict(os.environ, {name: "1"}):
                    with self.assertRaisesRegex(handoff.HandoffError, "只有使用者本人"):
                        handoff.authorize(self.root)
            self.token.assert_not_called()
            self.setup_handoff()
            self.assertFalse(self.authorization_file().exists())
            with patch("builtins.input", return_value=NAME.upper()):
                with self.assertRaisesRegex(handoff.HandoffError, "full_name 不符"):
                    handoff.authorize(self.root)
            with self.assertRaisesRegex(handoff.HandoffError, "1 到 30"):
                handoff.authorize(self.root, 31)
        self.assertFalse(self.authorization_file().exists())

    def test_expiration_and_revoke(self):
        self.setup_handoff()
        self.authorize(days=30)
        path = self.authorization_file()
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        record = self.stored()
        self.assertEqual(record["ref_prefix"], "wip/")
        self.assertEqual(record["origin_url"], ORIGIN_URL)
        expires = datetime.fromisoformat(record["expires_at"])
        self.assertEqual(expires - datetime.fromisoformat(record["created_at"]), timedelta(days=30))
        self.assertEqual(handoff.verify_push_authorization(self.root), record)
        with patch.object(handoff, "_now", return_value=expires):
            with self.assertRaisesRegex(handoff.HandoffError, "已過期"):
                handoff.verify_push_authorization(self.root)
        handoff.revoke(self.root, emit=self.messages.append)
        handoff.revoke(self.root, emit=self.messages.append)
        self.assertIsNone(self.stored())
        with self.assertRaisesRegex(handoff.HandoffError, "沒有 handoff 推送授權"):
            handoff.verify_push_authorization(self.root)

    def test_id_visibility_name_and_api_errors_pause_until_human_renews(self):
        self.setup_handoff()
        original = self.record.copy()
        for change, error in (
            ({"id": DUMMY_ID + 1}, "ID"),
            ({"private": False, "visibility": "public"}, "private"),
            ({"full_name": "sample/renamed"}, "full_name"),
            ({"api_error": 404}, "無法查證"),
        ):
            with self.subTest(change=change):
                self.record = original.copy()
                self.authorize()
                self.record.update(change)
                if "api_error" in change:
                    self.api.side_effect = ghapp.GhAppError("missing", status_code=404)
                try:
                    with self.assertRaisesRegex(handoff.HandoffError, error):
                        handoff.verify_push_authorization(self.root)
                finally:
                    self.api.side_effect = self.repository
                self.assertIn("paused", self.stored())
                self.record = original.copy()
                with self.assertRaisesRegex(handoff.HandoffError, "已暫停"):
                    handoff.verify_push_authorization(self.root)
        self.authorize()
        self.assertNotIn("paused", handoff.verify_push_authorization(self.root))

    def test_status_reports_live_visibility_without_pausing(self):
        self.setup_handoff()
        self.authorize()
        before = self.authorization_file().read_bytes()
        self.record.update(private=False, visibility="public")
        with self.assertRaisesRegex(handoff.HandoffError, "private"):
            handoff.status(self.root, emit=self.messages.append)
        self.assertIn("可見性 public", self.messages[-1])
        self.assertTrue(any("期限" in message for message in self.messages))
        self.assertEqual(self.authorization_file().read_bytes(), before)

    def test_revocation_during_api_mismatch_is_not_resurrected(self):
        self.setup_handoff()
        self.authorize()

        def revoked_info(*args):
            handoff.revoke(self.root, emit=self.messages.append)
            return {**self.repository(*args), "id": DUMMY_ID + 1}

        self.api.side_effect = revoked_info
        with self.assertRaisesRegex(handoff.HandoffError, "ID"):
            handoff.verify_push_authorization(self.root)
        self.assertIsNone(self.stored())

    def test_push_rejects_origin_and_non_wip_refs(self):
        self.setup_handoff()
        self.authorize()
        before = list(self.effects)
        for url, ref in ((ORIGIN_URL, "refs/heads/wip/task"), ("https://github.com/SAMPLE/MAIN-PROJECT.git",
                          "refs/heads/wip/task"), (HANDOFF_URL, "refs/heads/main"),
                         (HANDOFF_URL, "refs/heads/wip/*"), (HANDOFF_URL, "refs/tags/wip/task")):
            with self.subTest(url=url, ref=ref):
                with self.assertRaises(handoff.HandoffError):
                    handoff.push_wip(self.root, self.root, url, ref, self.sha)
        self.assertEqual(self.effects, before)
        self.assertEqual(self.refs(self.origin), [f"{self.sha} refs/heads/main"])

    def test_push_uses_literal_destination_and_one_create_only_ref(self):
        self.setup_handoff()
        self.authorize()
        linked = self.base / "linked source"
        self.command(self.root, "worktree", "add", "--detach", str(linked), self.sha)
        self.command(self.root, "config", f"url.{self.origin.as_posix()}.insteadOf", HANDOFF_URL)
        self.command(self.root, "config", "credential.helper", "unexpected")
        self.command(self.root, "config", "core.hooksPath", str(self.root / "untrusted-hooks"))
        env = {"GIT_TRACE_CURL": "1", "GIT_CONFIG_PARAMETERS": "'push.followTags=true'"}
        self.command(self.root, "update-ref", "refs/tags/unrelated", self.sha)
        ref = "refs/heads/wip/dispatch-123"
        with patch.dict(os.environ, env):
            handoff.push_wip(self.root, linked, HANDOFF_URL, ref, self.sha)
            handoff.push_wip(self.root, linked, HANDOFF_URL, ref, self.sha)
        self.assertIn(f"{self.sha} {ref}", self.refs(self.remote))
        self.assertEqual(self.command(self.remote, "tag", "--list"), "")
        self.assertEqual(self.refs(self.origin), [f"{self.sha} refs/heads/main"])
        self.assertTrue(all(not env.keys() & child.keys() for child in self.git_envs))
        tree = self.command(self.root, "mktree", input_text="")
        different = self.command(self.root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                 "commit-tree", tree, "-p", self.sha, "-m", "different")
        with self.assertRaisesRegex(handoff.HandoffError, "git push"):
            handoff.push_wip(self.root, self.root, HANDOFF_URL, ref, different)
        self.assertIn(f"{self.sha} {ref}", self.refs(self.remote))

    def test_push_rejects_objects_from_another_repository(self):
        self.setup_handoff()
        self.authorize()
        before = list(self.effects)
        with self.assertRaisesRegex(handoff.HandoffError, "推送來源必須屬於"):
            handoff.push_wip(self.root, self.origin, HANDOFF_URL, "refs/heads/wip/task", self.sha)
        self.assertEqual(self.effects, before)

    def test_cli_handoff_entry_points(self):
        with patch.object(Path, "cwd", return_value=self.root), redirect_stdout(io.StringIO()) as out:
            cli.main(["--workspace", str(self.root), "handoff", "setup", "--repo", NAME, "--repo-id", str(DUMMY_ID)])
            with patch.object(handoff, "_interactive", return_value=True), patch("builtins.input", return_value=NAME):
                cli.main(["--workspace", str(self.root), "handoff", "authorize"])
            cli.main(["--workspace", str(self.root), "handoff", "status"])
            cli.main(["--workspace", str(self.root), "handoff", "revoke"])
        self.assertIn("GitHub 即時狀態", out.getvalue())
        self.assertIsNone(self.stored())
