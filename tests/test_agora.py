"""Agora 核心邏輯測試：不呼叫任何 AI CLI、不連網"""

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agoralib import cli, config, consent, jobs, parties, prune, quota, quota_hook, report, sandbox, shares, snapshot, trust  # noqa: E402
from agoralib.parties import HUMAN, canonical  # noqa: E402

try:
    from ._tempdir import ResilientTemporaryDirectory
except ImportError:
    from _tempdir import ResilientTemporaryDirectory

# 測試不能動到使用者真正的「無法使用」標記（~/.agora/blocked.json）與回報／同意／信任紀錄
_TEST_HOME = Path(tempfile.mkdtemp())
quota.BLOCKED_FILE = _TEST_HOME / "blocked.json"
cli.INSTALL_WRITES = _TEST_HOME / "install_writes.jsonl"
os.environ[report.HISTORY_ENV] = str(_TEST_HOME / "report_history.json")
os.environ[consent.STORE_ENV] = str(_TEST_HOME / "consents.json")
os.environ.pop(parties.NESTED_ENV, None)
os.environ.pop(parties.LOCKED_ENV, None)
# The suite also runs inside an Agora task. Its temporary projects must not
# inherit the outer task's manifest or controller when testing CLI commands.
for name in ("AGORA_WORKSPACE", cli.worktree.CONTROL_ENV, cli.worktree.WORK_ENV,
             cli.worktree.DISPATCH_ENV, cli.worktree.MANIFEST_ENV,
             cli.failure_baseline.RECORD_ENV, jobs.JOB_ENV, cli.worktree.INTEGRATION_CHECK_ENV):
    os.environ.pop(name, None)


def setUpModule():
    home = patch.dict(os.environ, {"HOME": str(_TEST_HOME), "USERPROFILE": str(_TEST_HOME)})
    home.start()
    unittest.addModuleCleanup(home.stop)
    # These tests mock CLI/network boundaries and model an ordinary caller.
    # Sandbox behavior is exercised separately in test_sandbox.py.
    for patcher in (patch.object(sandbox, "network_restricted", return_value=False),
                    patch.object(sandbox, "is_codex_sandbox", return_value=False)):
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


def state_with(parties, messages=()):
    return {"topic": "t", "parties": {p: {"session_id": None, "seen": 0, "model": None} for p in parties},
            "messages": [{"speaker": s, "text": t, "time": "now", "via_cli": v} for s, t, v in messages]}


class TestTargets(unittest.TestCase):
    def test_ai_sender_defaults_to_all_others(self):
        s = state_with(["claude", "antigravity", "codex"])
        self.assertEqual(cli.targets_for(s, "claude", None), ["antigravity", "codex"])

    def test_human_sender_defaults_to_record_only(self):
        s = state_with(["claude", "codex"])
        self.assertEqual(cli.targets_for(s, HUMAN, None), [])
        self.assertEqual(cli.targets_for(s, HUMAN, "codex"), ["codex"])
        self.assertEqual(cli.targets_for(s, HUMAN, "all", ["claude", "codex"]), ["claude", "codex"])

    def test_newly_enabled_party_joins_unless_fixed(self):
        s = state_with(["claude", "codex"])
        enabled = ["claude", "antigravity", "codex"]
        self.assertEqual(cli.thread_parties(s, enabled), ["claude", "codex", "antigravity"])
        self.assertEqual(cli.targets_for(s, "claude", None, enabled), ["codex", "antigravity"])
        self.assertEqual(cli.thread_parties(s, ["claude"]), ["claude"])           # 取消勾選的不再參與
        s["parties_fixed"] = True                                                   # new --parties 指定的
        self.assertEqual(cli.thread_parties(s, enabled), ["claude", "codex"])

    def test_aliases(self):
        self.assertEqual(canonical("Richard"), HUMAN)
        self.assertEqual(canonical("agy"), "antigravity")


class TestPrompt(unittest.TestCase):
    def test_first_prompts_explain_read_only_tools_and_unrun_checks(self):
        ws = cli.Workspace(Path(tempfile.gettempdir()))
        state = state_with(["claude", "antigravity", "codex"], [("claude", "開場討論", False)])

        for party, tool_notes in {
            "claude": ("Read、Glob、Grep", "不放行 Bash"),
            "codex": ("read-only 沙箱", "唯讀指令"),
            "antigravity": ("read_file", "請勿使用 run_command"),
        }.items():
            with self.subTest(party=party):
                prompt = cli.build_prompt(ws, state, party)
                for note in tool_notes:
                    self.assertIn(note, prompt)
                self.assertIn("執行程式比對、跑測試、查 Git 歷史或 GitHub issue", prompt)
                self.assertIn("交由主持方在有權限的環境代查", prompt)
                self.assertIn("另起一行", prompt)
                self.assertIn("\n機械驗證未執行：<項目>（原因）", prompt)

    def test_denied_retry_still_requires_unrun_checks_to_be_disclosed(self):
        self.assertIn("交由主持方在有權限的環境代查", cli.DENIED_RETRY)
        self.assertIn("\n機械驗證未執行：<項目>（原因）", cli.DENIED_RETRY)

    def test_first_prompt_has_preamble_and_skips_own_cli_replies(self):
        ws = cli.Workspace(Path(tempfile.gettempdir()))
        s = state_with(["claude", "codex"], [("claude", "開場", False), ("codex", "codex 的回覆", True)])
        prompt = cli.build_prompt(ws, s, "codex")
        self.assertIn("【Agora 討論環境說明】", prompt)
        self.assertIn("開場", prompt)
        self.assertNotIn("codex 的回覆", prompt)        # 不重送它自己透過 CLI 產生的回覆

    def test_followup_prompt_only_has_unseen(self):
        ws = cli.Workspace(Path(tempfile.gettempdir()))
        s = state_with(["claude", "codex"], [("claude", "舊訊息", False), ("claude", "新訊息", False)])
        s["parties"]["codex"].update(session_id="abc", seen=1)
        prompt = cli.build_prompt(ws, s, "codex")
        self.assertNotIn("討論環境說明", prompt)
        self.assertNotIn("舊訊息", prompt)
        self.assertIn("新訊息", prompt)


class TestConsensus(unittest.TestCase):
    def test_agree_resets_when_someone_has_not_agreed(self):
        agreed = cli.agree(set(), "claude", "好 【已達成共識】")
        self.assertEqual(agreed, {"claude"})
        self.assertEqual(cli.agree(agreed, "codex", "還有問題"), set())
        self.assertEqual(cli.agree(agreed, "codex", "【已達成共識】"), {"claude", "codex"})

    def test_marker_must_start_a_line(self):
        self.assertTrue(cli.has_marker("分析如下\n\n【已達成共識】改用快照", cli.CONSENSUS))
        self.assertTrue(cli.has_marker("說明\n**【工作完成】**", "【工作完成】"))
        self.assertTrue(cli.has_marker("> 【已達成共識】", cli.CONSENSUS))
        self.assertTrue(cli.has_marker("同意，【已達成共識】：改用快照", cli.CONSENSUS))
        self.assertFalse(cli.has_marker("鎖的問題還沒解決，我還不會寫【已達成共識】。", cli.CONSENSUS))
        self.assertFalse(cli.has_marker("我同意，但請先回覆「【已達成共識】」的條件", cli.CONSENSUS))
        self.assertFalse(cli.has_marker("做完後會在最後一行寫【工作完成】", "【工作完成】"))

    def test_auto_stops_only_when_every_party_agrees(self):
        replies = ["【已達成共識】", "還有並發問題", "【已達成共識】", "【已達成共識】", "不該被呼叫"]
        calls = []

        def fake_invoke(ws, thread, party):
            calls.append(party)
            return replies[len(calls) - 1]

        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            config.update_parties(ws.root, disable=["antigravity"])
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            cli.save_state(thread, state_with(["claude", "codex"]))
            args = type("Args", (), {"thread": "t1", "rounds": 6, "order": None})()
            with patch.dict(os.environ, {jobs.JOB_ENV: str(thread)}), patch.object(cli, "invoke", fake_invoke), \
                    patch("sys.stdout", io.StringIO()):
                os.environ.pop(cli.NESTED_ENV, None)
                cli.cmd_auto(ws, args)
        self.assertEqual(calls, ["claude", "codex", "claude", "codex"])

    def run_auto(self, fake_invoke, rounds=6, before_round=None):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            config.update_parties(ws.root, disable=["antigravity"])
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            cli.save_state(thread, state_with(["claude", "codex"]))
            args = type("Args", (), {"thread": "t1", "rounds": rounds, "order": None})()
            with patch.dict(os.environ, {jobs.JOB_ENV: str(thread)}), \
                    patch.object(cli, "invoke", lambda w, t, p: fake_invoke(w, p)), \
                    patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
                os.environ.pop(cli.NESTED_ENV, None)
                try:
                    cli.cmd_auto(ws, args)
                    return None
                except SystemExit as e:
                    return e.code

    def test_auto_picks_up_party_enabled_mid_run(self):
        calls = []

        def fake_invoke(ws, party):
            calls.append(party)
            if len(calls) == 2:   # 第二輪進行中，使用者在面板勾選 Antigravity
                config.update_parties(ws.root, enable=["antigravity"])
            return "繼續討論"

        self.run_auto(fake_invoke, rounds=4)
        self.assertEqual(calls, ["claude", "codex", "antigravity", "claude"])

    def test_auto_skips_failed_party(self):
        calls = []

        def fake_invoke(ws, party):
            calls.append(party)
            if party == "claude":
                raise cli.CallFailed("呼叫 Claude Code 失敗")
            return "繼續討論"

        code = self.run_auto(fake_invoke, rounds=4)
        self.assertEqual(calls, ["claude", "codex", "claude", "codex"])
        self.assertIn("沒有回覆", code)
        calls.clear()
        code = self.run_auto(lambda ws, p: (calls.append(p), (_ for _ in ()).throw(cli.CallFailed("x")))[1])
        self.assertEqual(calls, ["claude", "codex"])                 # 連續一整圈都失敗就結束
        self.assertIn("所有 AI 都沒有回覆", code)


SUMMARY = """## 共識
改用快照。
## 採納的意見
無
## 放棄的意見
無
## 保留的異議
無
## 互評發現的盲點
沒人想到要處理舊資料。
## 工作單
### 範圍
修改 `a.txt` 與 src/new_module.py；不要碰 .env。版本 0.1.1。
### 步驟
1. 改 a.txt
### 驗收條件
python -m unittest
"""


class TestSummary(unittest.TestCase):
    def test_work_order_section(self):
        order = cli.work_order(SUMMARY)
        self.assertTrue(order.startswith("### 範圍"))
        self.assertIn("### 驗收條件", order)
        self.assertNotIn("## 共識", order)
        self.assertNotIn("互評發現的盲點", order)
        self.assertIn("## 互評發現的盲點", cli.SUMMARY_PROMPT)
        with self.assertRaises(ValueError):
            cli.work_order("## 共識\n沒有工作單")
        with self.assertRaises(ValueError):
            cli.work_order("## 工作單\n無\n## 其他\nx")

    def test_referenced_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.txt").write_text("a", encoding="utf-8")
            files = cli.referenced_files(root, cli.work_order(SUMMARY))
            self.assertEqual(set(files), {"a.txt", "src/new_module.py"})
            self.assertIsNone(files["src/new_module.py"])

    def test_referenced_files_includes_new_root_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = cli.referenced_files(Path(tmp), "建立 new_module.py，版本改成 0.2.0，見 e.g. 說明")
            self.assertIn("new_module.py", files)
            self.assertNotIn("0.2.0", files)
            state = {"messages": [], "summary": {"messages": 0, "files": files}}
            self.assertEqual(cli.stale_reasons(Path(tmp), state), [])
            (Path(tmp) / "new_module.py").write_text("x", encoding="utf-8")   # 總結後有人先建立了
            self.assertEqual(len(cli.stale_reasons(Path(tmp), state)), 1)

    def run_summarize(self, root, reply="", low=()):
        ws = cli.Workspace(root)
        thread = ws.threads / "t1"
        thread.mkdir(parents=True)
        cli.save_state(thread, state_with(["claude", "codex"], [("human", "要不要改用快照？", False),
                                                               ("codex", "同意", True)]))
        prompts = []

        def fake_call(prompt, session_id, opts, work, workspace, timeout, scratch, live=None):
            prompts.append((prompt, session_id, work))
            return reply, "sess-1", "1s"

        usage = lambda p: {"remaining_pct": 1 if p in low else 80}  # noqa: E731
        with patch.dict(os.environ, {jobs.JOB_ENV: str(thread)}), patch.dict(cli.CALLERS, {"claude": fake_call}), \
                patch.object(quota, "usage", usage), patch("sys.stdout", io.StringIO()), \
                patch("sys.stderr", io.StringIO()):
            os.environ.pop(cli.NESTED_ENV, None)
            cli.cmd_summarize(ws, type("Args", (), {"thread": "t1", "by": "claude"})())
        return ws, thread, prompts

    def test_summarize_uses_new_session_and_full_transcript(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.txt").write_text("a", encoding="utf-8")
            ws, thread, prompts = self.run_summarize(root, SUMMARY)
            prompt, session_id, work = prompts[0]
            self.assertIsNone(session_id)
            self.assertFalse(work)
            self.assertIn("要不要改用快照？", prompt)
            self.assertIn("同意", prompt)                 # 包含 AI 自己透過 CLI 的回覆
            state = cli.load_state(thread)
            self.assertEqual(state["summary"]["messages"], 3)
            self.assertIsNone(state["summary"]["error"])
            self.assertIn("a.txt", state["summary"]["files"])
            self.assertTrue((thread / "summary.md").exists())
            self.assertEqual(cli.stale_reasons(root, state), [])
            handoff = cli.summary_handoff(ws, thread, state, confirmed=False)
            self.assertIn("### 驗收條件", handoff)

    def test_stale_summary_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.txt").write_text("a", encoding="utf-8")
            ws, thread, _ = self.run_summarize(root, SUMMARY)
            state = cli.load_state(thread)
            state["messages"].append({"speaker": "human", "text": "再想想", "time": "now", "via_cli": False})
            (root / "a.txt").write_text("changed", encoding="utf-8")
            reasons = cli.stale_reasons(root, state)
            self.assertEqual(len(reasons), 2)
            with self.assertRaises(SystemExit) as ctx:
                cli.summary_handoff(ws, thread, state, confirmed=False)
            self.assertIn("過期", str(ctx.exception.code))
            self.assertIn("### 範圍", cli.summary_handoff(ws, thread, state, confirmed=True))

    def test_summary_without_work_order_refuses_assign(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, thread, _ = self.run_summarize(Path(tmp), "## 共識\n還沒有結論")
            state = cli.load_state(thread)
            self.assertIn("找不到", state["summary"]["error"])
            with self.assertRaises(SystemExit) as ctx:
                cli.summary_handoff(ws, thread, state, confirmed=True)
            self.assertIn("無法依總結分派", str(ctx.exception.code))

    def test_low_quota_summarizer_suggests_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit) as ctx:
                self.run_summarize(Path(tmp), SUMMARY, low=("claude",))
            self.assertIn("--by", str(ctx.exception.code))


def git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8",
                          check=True).stdout


def make_repo(tmp) -> Path:
    root = Path(tmp)
    git(root, "init", "-q")
    git(root, "config", "user.name", "t")
    git(root, "config", "user.email", "t@t")
    (root / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    return root


class TestSnapshot(unittest.TestCase):
    def test_snapshot_keeps_user_index_and_worktree(self):
        with ResilientTemporaryDirectory() as tmp:
            root = make_repo(tmp)
            (root / "a.txt").write_text("a2\n", encoding="utf-8")
            (root / "staged.txt").write_text("s\n", encoding="utf-8")
            git(root, "add", "staged.txt")
            index = root / ".git" / "index"
            before_index, before_status = index.read_bytes(), git(root, "status", "--porcelain")
            snapshot.create(root, "t1")
            self.assertEqual(index.read_bytes(), before_index)
            self.assertEqual(git(root, "status", "--porcelain"), before_status)

    def test_snapshot_contents_and_secret_exclusion(self):
        with ResilientTemporaryDirectory() as tmp:
            root = make_repo(tmp)
            (root / "old_untracked.txt").write_text("u\n", encoding="utf-8")
            (root / ".env").write_text("SECRET=changed\n", encoding="utf-8")   # 已追蹤的機密檔
            (root / "ignored").mkdir()
            (root / "ignored" / "x.txt").write_text("x\n", encoding="utf-8")
            (root / ".agora").mkdir()
            (root / ".agora" / "state.json").write_text("{}", encoding="utf-8")
            base = snapshot.create(root, "t1")
            files = git(root, "ls-tree", "-r", "--name-only", base["commit"]).split()
            self.assertIn("old_untracked.txt", files)
            self.assertNotIn(".env", files)
            self.assertNotIn("ignored/x.txt", files)
            self.assertFalse(any(f.startswith(".agora") for f in files))
            self.assertEqual(git(root, "rev-parse", "refs/agora/t1").strip(), base["commit"])

    def test_changes_only_lists_changes_during_assignment(self):
        with ResilientTemporaryDirectory() as tmp:
            root = make_repo(tmp)
            (root / "a.txt").write_text("改到一半\n", encoding="utf-8")       # 分派前就有的修改
            (root / "draft.txt").write_text("草稿\n", encoding="utf-8")     # 分派前就有的未追蹤檔
            base = snapshot.create(root, "t1")
            self.assertEqual(snapshot.changes(root, base["commit"]), [])
            (root / "draft.txt").write_text("接手方改過\n", encoding="utf-8")
            (root / "new.txt").write_text("n\n", encoding="utf-8")
            (root / "a.txt").unlink()
            (root / ".env").write_text("SECRET=2\n", encoding="utf-8")
            got = {c["path"]: c["status"] for c in snapshot.changes(root, base["commit"])}
            self.assertEqual(got, {"draft.txt": "M", "new.txt": "A", "a.txt": "D"})

    def test_changes_in_subdirectory_workspace(self):
        with ResilientTemporaryDirectory() as tmp:
            root = make_repo(tmp)
            sub = root / "pkg"
            sub.mkdir()
            (sub / "a.py").write_text("1\n", encoding="utf-8")
            git(root, "add", "-A")
            git(root, "commit", "-qm", "pkg")
            base = snapshot.create(sub, "t1")
            (sub / "a.py").write_text("2\n", encoding="utf-8")
            (root / "outside.txt").write_text("o\n", encoding="utf-8")   # 工作區外的變更不列出
            self.assertEqual(snapshot.changes(sub, base["commit"]), [{"status": "M", "path": "a.py"}])
            # 擴充套件以 sha:./路徑 從工作區讀基準內容
            self.assertEqual(git(sub, "show", f"{base['commit']}:./a.py"), "1\n")

    def test_delete_ref_and_missing_baseline(self):
        with ResilientTemporaryDirectory() as tmp:
            root = make_repo(tmp)
            base = snapshot.create(root, "t1")
            snapshot.delete(root, "t1")
            self.assertEqual(subprocess.run(["git", "rev-parse", "--verify", "-q", "refs/agora/t1"], cwd=root,
                                            capture_output=True).returncode, 1)
            snapshot.delete(root, "t1")   # 不存在時略過
            with self.assertRaises(snapshot.SnapshotError):
                snapshot.changes(root, "0" * 40)
            self.assertTrue(base["commit"])

    def test_not_a_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(snapshot.SnapshotError):
                snapshot.create(Path(tmp), "t1")

    def test_changes_command_and_prune_removes_ref(self):
        with ResilientTemporaryDirectory() as tmp:
            root = make_repo(tmp)
            ws = cli.Workspace(root)
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            state = state_with(["claude", "codex"])
            state["relay"] = {"worker": "codex", "status": "done", "started": "now",
                              "baseline": snapshot.create(root, "t1")}
            cli.save_state(thread, state)
            (root / "new.txt").write_text("n\n", encoding="utf-8")
            out = io.StringIO()
            with patch("sys.stdout", out):
                cli.cmd_changes(ws, type("Args", (), {"thread": "t1", "json": True})())
            self.assertEqual(json.loads(out.getvalue())["files"], [{"status": "A", "path": "new.txt", "agora_update": False}])
            prune.delete_thread(thread, {"sessions": []}, with_sessions=False)
            self.assertEqual(subprocess.run(["git", "rev-parse", "--verify", "-q", "refs/agora/t1"], cwd=root,
                                            capture_output=True).returncode, 1)

    def test_changes_without_baseline_explains(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            state = state_with(["codex"])
            state["relay"] = {"worker": "codex", "status": "done", "baseline": {"error": "工作區不是 git repo"}}
            cli.save_state(thread, state)
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_changes(ws, type("Args", (), {"thread": "t1", "json": False})())
            self.assertIn("不是 git repo", str(ctx.exception.code))


class TestLive(unittest.TestCase):
    def temporary_directory(self):
        from contextlib import contextmanager

        @contextmanager
        def directory():
            tmp = tempfile.TemporaryDirectory()
            try:
                yield tmp.name
            finally:
                for attempt in range(6):
                    try:
                        tmp.cleanup()
                        break
                    except PermissionError as e:
                        if getattr(e, "winerror", None) not in (32, 33) or attempt == 5:
                            raise
                        time.sleep(0.1)
        return directory()

    def make_live(self, tmp):
        return parties.Live(Path(tmp) / "live" / "discussion.md", "Claude Code", Path(tmp))

    def test_claude_events(self):
        with self.temporary_directory() as tmp, patch("sys.stderr", io.StringIO()) as err:
            live = self.make_live(tmp)
            delta = lambda t: {"type": "stream_event", "event": {"type": "content_block_delta",  # noqa: E731
                                                                  "delta": {"type": "text_delta", "text": t}}}
            for e in (delta("我先讀"), {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": str(Path(tmp) / "src" / "a.py")}}]}},
                      {"type": "stream_event", "event": {"type": "message_start"}}, delta("結論")):
                parties.claude_event(live, e)
            live.write(force=True)
            body = live.path.read_text(encoding="utf-8")
            self.assertIn("- Read src/a.py", body)
            self.assertIn("我先讀\n\n結論", body)
            self.assertIn("Claude Code：Read src/a.py", err.getvalue())
            live.close()
            self.assertFalse(live.path.exists())

    def test_codex_and_antigravity_events(self):
        with self.temporary_directory() as tmp, patch("sys.stderr", io.StringIO()):
            live = self.make_live(tmp)
            parties.codex_event(live, {"type": "item.started", "item": {
                "type": "command_execution",
                "command": '"C:\\\\WINDOWS\\\\powershell.exe" -Command "Get-Content -LiteralPath \'a.py\'"'}})
            parties.codex_event(live, {"type": "item.completed", "item": {"type": "agent_message", "text": "看完了"}})
            parties.antigravity_event(live, {"event": "step_update", "step_update": {
                "step_type": "tool", "state": "ACTIVE", "tool_name": "view_file",
                "tool_info": {"parameters": {"AbsolutePath": str(Path(tmp) / "b.py")}}}})
            parties.antigravity_event(live, {"event": "step_update", "step_update": {
                "step_type": "agent_response", "state": "ACTIVE", "text_delta": "版本 0.2"}})
            self.assertEqual(live.actions, ["執行 Get-Content -LiteralPath 'a.py'", "view_file b.py"])
            self.assertEqual(live.text, "看完了\n\n版本 0.2")

    def test_run_streams_events_and_times_out(self):
        script = "import json,sys,time\nfor i in range(3): print(json.dumps({'n': i}), flush=True)\n" \
                 "time.sleep(float(sys.argv[1]))\n"
        seen = []
        with self.temporary_directory() as tmp:
            events, _ = parties._run([sys.executable, "-c", script, "0"], Path(tmp), "", 30, seen.append)
            self.assertEqual([e["n"] for e in events], [0, 1, 2])
            self.assertEqual(seen, events)
            streamed = []
            real_monotonic = time.monotonic
            safety_start = real_monotonic()
            triggered_at = None

            def wait_for_events():
                nonlocal triggered_at
                now = real_monotonic()
                if len(streamed) < 3 and now - safety_start < 30:
                    return 0.0
                if triggered_at is None:
                    triggered_at = now
                return 2.0 + (now - triggered_at)

            start = time.monotonic()
            with patch.object(parties.time, "monotonic", side_effect=wait_for_events), \
                    self.assertRaises(subprocess.TimeoutExpired) as caught:   # 逾時 = timeout + 60 秒，這裡是 1 秒
                parties._run([sys.executable, "-c", script, "30"], Path(tmp), "", -59, streamed.append)
            self.assertLess(time.monotonic() - start, 30)
            self.assertEqual([e["n"] for e in streamed], [0, 1, 2])
            self.assertEqual([json.loads(line)["n"] for line in caught.exception.output.splitlines()], [0, 1, 2])

    def test_stop_discards_partial_reply(self):
        with self.temporary_directory() as tmp:
            ws = cli.Workspace(Path(tmp))
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            cli.save_state(thread, state_with(["claude"]))
            (thread / "transcript.md").write_text("", encoding="utf-8")
            live = cli.live_path(thread, "discussion")
            live.parent.mkdir()
            live.write_text("半則回覆", encoding="utf-8")
            jobs.update(thread, status="running", pid=999999, current="claude")
            with patch.object(jobs, "active", return_value={"pid": None, "current": "claude"}), \
                    patch("sys.stdout", io.StringIO()):
                os.environ.pop(cli.NESTED_ENV, None)
                cli.cmd_stop(ws, type("Args", (), {"thread": "t1"})())
            self.assertFalse(live.exists())
            self.assertNotIn("半則回覆", (thread / "transcript.md").read_text(encoding="utf-8"))


class TestDiscussionCacheFailures(unittest.TestCase):
    def test_call_claude_keeps_reply_when_quota_cache_write_fails(self):
        events = [
            {"type": "rate_limit_event", "rate_limit_info": {"rateLimitType": "five_hour", "utilization": 0.4}},
            {"type": "result", "result": "Claude reply", "session_id": "mock-session"},
        ]
        with patch.object(quota, "find_claude", return_value="mock-claude"), \
                patch.object(parties, "_run", return_value=(events, "")), \
                patch.object(quota, "_write_json", side_effect=PermissionError("file busy")) as write, \
                patch("sys.stderr", io.StringIO()) as stderr:
            reply, session_id, _ = parties.call_claude("prompt", None, {}, False, Path("."), 30, Path("."))
        self.assertEqual((reply, session_id), ("Claude reply", "mock-session"))
        self.assertEqual(write.call_args.args[0], quota.CLAUDE_SNAPSHOT)
        self.assertIn(quota.CLAUDE_SNAPSHOT.name, stderr.getvalue())
        self.assertIn("file busy", stderr.getvalue())

    def test_call_codex_keeps_reply_when_quota_cache_write_fails(self):
        events = [
            {"type": "thread.started", "thread_id": "mock-thread"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Codex reply"}},
        ]
        with patch.object(quota, "find_codex", return_value="mock-codex"), \
                patch.object(parties, "_run", return_value=(events, "")), \
                patch.object(quota, "_codex_snapshot_from_session", return_value={"updated_at": 1}) as snapshot, \
                patch.object(quota, "_write_json", side_effect=PermissionError("file busy")) as write, \
                patch("sys.stderr", io.StringIO()) as stderr:
            reply, thread_id, _ = parties.call_codex("prompt", None, {}, False, Path("."), 30, Path("."))
        self.assertEqual((reply, thread_id), ("Codex reply", "mock-thread"))
        snapshot.assert_called_once_with("mock-thread")
        self.assertEqual(write.call_args.args[0], quota.CODEX_SNAPSHOT)
        self.assertIn(quota.CODEX_SNAPSHOT.name, stderr.getvalue())
        self.assertIn("file busy", stderr.getvalue())


class TestDiscussionFailures(unittest.TestCase):
    def setup_thread(self, tmp):
        ws = cli.Workspace(Path(tmp))
        thread = ws.threads / "t1"
        thread.mkdir(parents=True)
        cli.save_state(thread, state_with(["claude", "antigravity", "codex"]))
        (thread / "transcript.md").write_text("", encoding="utf-8")
        return ws, thread

    def send(self, ws, callers):
        args = type("Args", (), {"thread": "t1", "sender": "human", "to": "all", "message": "請查證", "file": None})()
        with patch.dict(os.environ, {jobs.JOB_ENV: str(ws.threads / "t1")}), patch.dict(cli.CALLERS, callers), \
                patch.object(cli, "git_status", return_value=""), patch("sys.stdout", io.StringIO()), \
                patch("sys.stderr", io.StringIO()):
            os.environ.pop(cli.NESTED_ENV, None)
            cli.cmd_send(ws, args)

    def test_denied_round_is_retried_in_same_session(self):
        calls = []

        def agy(prompt, session_id, opts, work, workspace, timeout, scratch, live=None):
            calls.append((prompt, session_id))
            if len(calls) == 1:
                raise parties.CallError("denied", denied=True, session_id="conv-1")
            return "改用讀檔查證後的回覆", "conv-1", "1s"

        ok = lambda *a, **k: ("好", "s", "1s")  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp:
            ws, thread = self.setup_thread(tmp)
            self.send(ws, {"claude": ok, "antigravity": agy, "codex": ok})
            self.assertEqual(calls[1], (cli.DENIED_RETRY, "conv-1"))
            state = cli.load_state(thread)
            self.assertIn("改用讀檔查證後的回覆", [m["text"] for m in state["messages"]])
            self.assertEqual(state["parties"]["antigravity"]["session_id"], "conv-1")
            self.assertIn("重試一次", (thread / "transcript.md").read_text(encoding="utf-8"))

    def test_blind_send_hides_same_round_answers_until_next_message(self):
        prompts = {}

        def caller(name):
            def call(prompt, session_id, opts, work, workspace, timeout, scratch, live=None):
                prompts.setdefault(name, []).append(prompt)
                return f"{name} 的獨立答案", f"s-{name}", "1s"
            return call

        callers = {p: caller(p) for p in ("claude", "antigravity", "codex")}
        with tempfile.TemporaryDirectory() as tmp:
            ws, thread = self.setup_thread(tmp)
            args = type("Args", (), {"thread": "t1", "sender": "human", "to": "all", "message": "要選 A 還是 B？",
                                     "file": None, "blind": True})()
            with patch.dict(os.environ, {jobs.JOB_ENV: str(thread)}), patch.dict(cli.CALLERS, callers), \
                    patch.object(cli, "git_status", return_value=""), patch("sys.stdout", io.StringIO()), \
                    patch("sys.stderr", io.StringIO()):
                os.environ.pop(cli.NESTED_ENV, None)
                cli.cmd_send(ws, args)
                for p in ("antigravity", "codex"):   # 後回覆的看不到先回覆者的答案
                    self.assertNotIn("claude 的獨立答案", prompts[p][0])
                    self.assertIn("【獨立作答】", prompts[p][0])
                self.assertNotIn("antigravity 的獨立答案", prompts["codex"][0])
                self.assertEqual({p: i["seen"] for p, i in cli.load_state(thread)["parties"].items()},
                                 {"claude": 1, "antigravity": 1, "codex": 1})
                args.message, args.blind, args.to = "請互評", False, "codex"
                cli.cmd_send(ws, args)
            # 下一則訊息時看到其他人的答案（不含自己的），不再有獨立作答說明
            second = prompts["codex"][1]
            self.assertIn("claude 的獨立答案", second)
            self.assertIn("antigravity 的獨立答案", second)
            self.assertNotIn("codex 的獨立答案", second)
            self.assertNotIn("【獨立作答】", second)

    def test_preamble_names_moderator_who_is_not_a_party(self):
        """沒被勾選的 AI 主持討論時，參與者的說明也要列出它"""
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            state = state_with(["antigravity", "codex"], [("claude", "開場", False)])
            state["parties_fixed"] = True
            prompt = cli.build_prompt(ws, state, "codex")
            self.assertIn("與 Antigravity、Claude Code 進行", prompt)

    def test_send_continues_after_a_party_fails(self):
        def broken(*a, **k):
            raise parties.CallError("timeout-ish failure")

        ok = lambda *a, **k: ("Codex 的回覆", "s", "1s")  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp:
            ws, thread = self.setup_thread(tmp)
            with self.assertRaises(SystemExit) as ctx:
                self.send(ws, {"claude": broken, "antigravity": broken, "codex": ok})
            self.assertIn("沒有回覆", str(ctx.exception.code))
            texts = [m["text"] for m in cli.load_state(thread)["messages"]]
            self.assertIn("Codex 的回覆", texts)

    def test_others_can_write_while_waiting_for_reply(self):
        """等 AI 回覆期間不持有鎖：接手程序能更新 relay，期間加的訊息不會被蓋掉，下次仍轉給它"""
        def claude(prompt, session_id, opts, work, workspace, timeout, scratch, live=None):
            cli.update_relay(thread, status="done")                 # 同一串的接手程序在這時寫入
            with cli.thread_lock(thread, wait=1):
                state = cli.load_state(thread)
                cli.add_message(thread, state, "codex", "接手方的回報", via_cli=True)
                cli.save_state(thread, state)
            return "Claude 的回覆", "s1", "1s"

        with tempfile.TemporaryDirectory() as tmp:
            ws, thread = self.setup_thread(tmp)
            args = type("Args", (), {"thread": "t1", "sender": "human", "to": "claude", "message": "請查證", "file": None})()
            with patch.dict(os.environ, {jobs.JOB_ENV: str(thread)}), patch.dict(cli.CALLERS, {"claude": claude}), \
                    patch.object(cli, "git_status", return_value=""), patch("sys.stdout", io.StringIO()), \
                    patch("sys.stderr", io.StringIO()):
                os.environ.pop(cli.NESTED_ENV, None)
                cli.cmd_send(ws, args)
            state = cli.load_state(thread)
            self.assertEqual(state["relay"]["status"], "done")
            self.assertEqual([m["text"] for m in state["messages"]], ["請查證", "接手方的回報", "Claude 的回覆"])
            self.assertIn("接手方的回報", cli.build_prompt(ws, state, "claude"))
            self.assertNotIn("Claude 的回覆", cli.build_prompt(ws, state, "claude"))


class TestSubagents(unittest.TestCase):
    def capture(self, caller, opts, events=None):
        seen = {}

        def fake_run(cmd, workspace, stdin_text, timeout, on_event=None, extra_env=None):
            seen.update(cmd=cmd, stdin=stdin_text, env=extra_env or {})
            return events or [], ""

        with tempfile.TemporaryDirectory() as tmp, patch.object(parties, "_run", fake_run), \
                patch.object(quota, "find_claude", return_value="mock-claude"), \
                patch.object(quota, "find_codex", return_value="mock-codex"), \
                patch.object(parties, "find_agy", return_value="mock-agy"):
            try:
                result = caller("問題", None, opts, False, Path(tmp), 60, Path(tmp))
            except parties.CallError:
                result = None
        return seen, result

    def test_setting_defaults_and_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(config.party_settings(root)["codex"]["subagents"])   # 預設不允許（評估中）
            self.assertTrue(config.update_parties(root, subagents={"codex": "on"})["codex"]["subagents"])
            settings = config.update_parties(root, subagents={"codex": "off"})
            self.assertFalse(settings["codex"]["subagents"])
            with self.assertRaises(ValueError):
                config.update_parties(root, subagents={"codex": "maybe"})

    def test_claude_disallows_task_only_when_off(self):
        ok = [{"type": "result", "result": "好", "session_id": "s"}]
        seen, _ = self.capture(parties.call_claude, {"subagents": False}, ok)
        self.assertIn("Task", seen["cmd"])
        self.assertLess(seen["cmd"].index("--disallowedTools"), seen["cmd"].index("Task"))
        seen, _ = self.capture(parties.call_claude, {"subagents": True}, ok)
        self.assertNotIn("Task", seen["cmd"])

    def test_codex_disables_feature_asks_in_prompt_and_flags_usage(self):
        events = [{"type": "thread.started", "thread_id": "t"},
                  {"type": "item.started", "item": {"type": "collab_tool_call", "tool": "wait"}},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "完成"}}]
        with patch.object(parties.quota, "update_codex_snapshot_from_session"):
            seen, result = self.capture(parties.call_codex, {"subagents": False}, events)
            self.assertIn("multi_agent", seen["cmd"])
            self.assertTrue(seen["stdin"].startswith(parties.NO_SUBAGENT_NOTE))
            self.assertIn("仍使用了內建子代理", result[2])
            seen, result = self.capture(parties.call_codex, {"subagents": True}, events)
            self.assertNotIn("multi_agent", seen["cmd"])
            self.assertNotIn("子代理", result[2])

    def test_antigravity_passes_setting_to_hook(self):
        ok = [{"event": "result", "result": {"status": "SUCCESS", "response": "好", "conversation_id": "c"}}]
        seen, _ = self.capture(parties.call_antigravity, {"subagents": False}, ok)
        self.assertEqual(seen["env"], {parties.SUBAGENTS_ENV: "0"})
        seen, _ = self.capture(parties.call_antigravity, {}, ok)
        self.assertEqual(seen["env"], {parties.SUBAGENTS_ENV: "1"})

    def test_agy_tool_hook_denies_only_when_off(self):
        hook = Path(cli.AGORA_ROOT_DIR) / "agoralib" / "quota_hook.py"
        for value, decision in (("0", "deny"), ("1", "allow"), (None, "allow")):
            env = {k: v for k, v in os.environ.items() if k != "AGORA_SUBAGENTS"}
            if value is not None:
                env["AGORA_SUBAGENTS"] = value
            out = subprocess.run([sys.executable, str(hook), "agy-tool"], input='{"toolCall":{"name":"invoke_subagent"}}',
                                 capture_output=True, text=True, encoding="utf-8", env=env, timeout=60).stdout
            self.assertEqual(json.loads(out)["decision"], decision, value)

    def test_install_adds_subagent_hook_without_quotes(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            ws = cli.Workspace(Path(tmp))
            with patch.object(Path, "home", return_value=Path(home)):
                cli.cmd_install(ws, None)
            hooks = json.loads((ws.root / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            groups = hooks["agora-subagents"]["PreToolUse"]
            self.assertEqual({g["matcher"] for g in groups}, set(parties.AGY_SUBAGENT_TOOLS))
            self.assertTrue(all('"' not in h["command"] for g in groups for h in g["hooks"]))
            with patch.object(Path, "home", return_value=Path(home)):
                self.assertEqual(cli.install_status(ws)["state"], "installed")

    @unittest.skipUnless(sys.platform.startswith("win"), "8.3 短路徑只在 Windows")
    def test_no_space_path_uses_short_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "Has Space"
            folder.mkdir()
            (folder / "x.py").write_text("", encoding="utf-8")
            text = parties.no_space_path(folder / "x.py")
            self.assertTrue(" " not in text or text.startswith('"'))


class TestAntigravityMode(unittest.TestCase):
    def run_call(self, work):
        from agoralib import parties
        seen = {}

        def fake_run(cmd, workspace, stdin_text, timeout, on_event=None, extra_env=None):
            seen["cmd"] = cmd
            return [{"event": "result", "result": {"status": "SUCCESS", "response": "ok", "conversation_id": "c1"}}], ""

        with tempfile.TemporaryDirectory() as tmp, patch.object(parties, "_run", fake_run), \
                patch.object(parties, "find_agy", return_value="mock-agy"):
            parties.call_antigravity("hi", None, {}, work, Path(tmp), 60, Path(tmp))
        return seen["cmd"]

    def test_discussion_cannot_edit(self):
        self.assertNotIn("--mode", self.run_call(work=False))

    def test_work_accepts_edits(self):
        cmd = self.run_call(work=True)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "accept-edits")


class TestAntigravityStreamInterrupted(unittest.TestCase):
    """連線中斷過的 conversation 之後每輪都回報 status ERROR＋stream was interrupted，回覆卻是完整的"""
    INTERRUPTED = "The stream was interrupted. Please continue the task you were working on."

    def call(self, result):
        def fake_run(cmd, workspace, stdin_text, timeout, on_event=None, extra_env=None):
            return [{"event": "result", "result": {"conversation_id": "c1", **result}}], ""

        with tempfile.TemporaryDirectory() as tmp, patch.object(parties, "_run", fake_run), \
                patch.object(parties, "find_agy", return_value="mock-agy"):
            return parties.call_antigravity("hi", "c1", {}, False, Path(tmp), 60, Path(tmp))

    def test_success_has_no_warning(self):
        reply, _, meta = self.call({"status": "SUCCESS", "response": "OK"})
        self.assertEqual(reply, "OK")
        self.assertNotIn(parties.STREAM_INTERRUPTED, meta)

    def test_interrupted_with_reply_is_accepted_and_marked(self):
        reply, session, meta = self.call({"status": "ERROR", "error": self.INTERRUPTED, "response": "完整回覆\n"})
        self.assertEqual((reply, session), ("完整回覆", "c1"))
        self.assertIn(parties.STREAM_INTERRUPTED, meta)

    def test_interrupted_without_reply_fails(self):
        with self.assertRaises(parties.CallError):
            self.call({"status": "ERROR", "error": self.INTERRUPTED, "response": "  \n"})

    def test_other_error_fails(self):
        with self.assertRaises(parties.CallError):
            self.call({"status": "ERROR", "error": "quota exceeded", "response": "部分內容"})

    def test_interrupted_with_denials_keeps_denial_handling(self):
        with self.assertRaises(parties.CallError) as ctx:
            self.call({"status": "ERROR", "error": self.INTERRUPTED, "response": "內容",
                       "denied_actions": [{"action": "run_command", "target": "rm -rf x"}]})
        self.assertTrue(ctx.exception.denied)

    def test_done_relay_warns_about_interrupted_rounds_and_denials(self):
        self.assertIsNone(cli.unverified_warning({"status": "done"}))
        self.assertIsNone(cli.unverified_warning({"status": "running", "interrupted_rounds": 2}))
        text = cli.unverified_warning({"status": "done", "interrupted_rounds": 2})
        self.assertIn("2 輪 CLI 回報串流中斷", text)
        both = cli.unverified_warning({"status": "done", "interrupted_rounds": 1, "denied": [{"action": "read_url"}]})
        self.assertIn("工具被拒", both)
        self.assertIn("被拒目標不明，仍需查證", both)
        self.assertIn("串流中斷", both)
        known = cli.unverified_warning({"status": "done", "denied": [{"action": "read_file", "target": "guide.md"}]})
        self.assertIn("被拒的來源可能沒有真的讀到", known)
        self.assertNotIn("目標不明", known)


class TestCodexQuota(unittest.TestCase):
    def test_reads_latest_rate_limits_from_session_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            day = Path(tmp) / "2026" / "10" / "08"
            day.mkdir(parents=True)
            f = day / "rollout-2026-10-08T07-00-00-abc123.jsonl"
            older = {"payload": {"rate_limits": {"primary": {"used_percent": 10.0, "resets_at": 2_000_000_000}}}}
            newer = {"payload": {"info": {"rate_limits": {"primary": {"used_percent": 40.0, "window_minutes": 10080,
                                                                      "resets_at": 2_000_000_000}}}}}
            f.write_text(json.dumps(older) + "\n" + json.dumps(newer) + "\n", encoding="utf-8")
            snap = Path(tmp) / "codex_quota.json"
            with patch.object(quota, "CODEX_SESSIONS", Path(tmp)), patch.object(quota, "CODEX_SNAPSHOT", snap):
                self.assertTrue(quota.update_codex_snapshot_from_session("abc123"))
                u = quota.codex_usage()
        self.assertEqual(u["remaining_pct"], 60.0)


class TestHookAdvice(unittest.TestCase):
    def usage(self, pct, reset_in=3600):
        return {"remaining_pct": pct, "resets_at": time.time() + reset_in, "updated_at": time.time()}

    def test_low_self_delegates_selection_to_assign(self):
        level, text = quota_hook.advice("claude", {"claude": self.usage(3), "antigravity": self.usage(40),
                                                   "codex": self.usage(80)})
        self.assertTrue(level.startswith("self-"))
        self.assertIn("依比例輪流", text)
        self.assertNotIn("--to codex", text)

    def test_all_low_exits_without_waiting_for_reset(self):
        level, text = quota_hook.advice("claude", {"claude": self.usage(3, 7200), "antigravity": self.usage(2, 600),
                                                   "codex": self.usage(1, 9000)})
        self.assertTrue(level.startswith("all-"))
        self.assertIn("不等待重置", text)

    def test_healthy_self_no_advice(self):
        self.assertEqual(quota_hook.advice("claude", {"claude": self.usage(50), "codex": self.usage(1)}), (None, None))


def pct(value, reset_in=3600):
    return {"remaining_pct": value, "resets_at": time.time() + reset_in, "updated_at": time.time()}


class TestTiers(unittest.TestCase):
    """輕量／標準／重度：先定等級再挑 AI，模型在分派時凍結。"""

    def setUp(self):
        # 不讀這台電腦的模型清單快取（CLI 預設模型）；需要時各測試自己寫入
        self._cache = tempfile.TemporaryDirectory()
        patcher = patch.object(cli.models, "CACHE", Path(self._cache.name) / "models.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._cache.cleanup)

    def setup(self, tmp):
        ws = cli.Workspace(Path(tmp))
        config.update_parties(ws.root, models={"antigravity": "gemini-3.8-flash-high"},
                              tiers={"antigravity.heavy": "gemini-4-argon-high", "claude.heavy": "opus:max",
                                     "claude.standard": "sonnet"})
        return ws

    def test_config_tiers(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = self.setup(tmp)
            tiers = config.party_settings(ws.root)["claude"]["tiers"]
            self.assertEqual(tiers["heavy"], {"model": "opus", "effort": "max"})
            self.assertIsNone(tiers["light"])
            config.update_parties(ws.root, tiers={"claude.heavy": "fable"})
            self.assertEqual(config.party_settings(ws.root)["claude"]["tiers"]["heavy"], {"model": "fable", "effort": None})
            config.update_parties(ws.root, tiers={"claude.heavy": "default"})
            self.assertIsNone(config.party_settings(ws.root)["claude"]["tiers"]["heavy"])
            with self.assertRaises(ValueError):
                config.update_parties(ws.root, tiers={"claude.huge": "x"})

    def test_plan_model_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = self.setup(tmp)
            s = state_with(["claude", "codex", "antigravity"])
            self.assertEqual(cli.plan_model(ws, s, "claude", "heavy", None, None)["model"], "opus")
            self.assertEqual(cli.plan_model(ws, s, "claude", None, None, None)["model"], "sonnet")   # 沒給等級用標準
            self.assertEqual(cli.plan_model(ws, s, "claude", "heavy", "haiku", None)["model"], "haiku")
            self.assertEqual(cli.plan_model(ws, s, "antigravity", "light", None, None)["model"],
                             "gemini-3.8-flash-high")                                          # 沒設定的等級沿用專案模型
            s["parties"]["claude"]["model"] = "fable"                                           # 討論串明確指定
            self.assertEqual(cli.plan_model(ws, s, "claude", None, None, None)["model"], "fable")
            self.assertEqual(cli.plan_model(ws, s, "claude", "heavy", None, None)["model"], "opus")

    def test_auto_pick_uses_the_tier_pool(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = self.setup(tmp)
            s = state_with(["claude", "codex", "antigravity"])
            pools = {("antigravity", "gemini-4-argon-high"): 2, ("antigravity", "gemini-3.8-flash-high"): 99,
                     ("codex", None): 60}
            with patch.object(cli, "party_usage", side_effect=lambda p, m=None: pct(pools[(p, m)])), \
                    patch("sys.stdout", io.StringIO()):
                worker, plan, decision = cli.pick_worker(ws, "claude", ["claude", "codex", "antigravity"], s, "heavy")
                self.assertEqual((worker, decision["selection"]), ("codex", "auto"))   # Argon 不合格，不能拿 Flash 99% 代替
                worker, plan, _ = cli.pick_worker(ws, "claude", ["claude", "codex", "antigravity"], s, "light")
                self.assertEqual((worker, plan["model"]), ("antigravity", "gemini-3.8-flash-high"))
            self.assertEqual(decision["candidates"]["antigravity"]["remaining_pct"], 2)

    def test_all_low_exits_even_when_reset_is_known(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = self.setup(tmp)
            s = state_with(["claude", "codex", "antigravity"])
            usage = {"codex": pct(2, 7200), "antigravity": pct(3, 600)}
            with patch.object(cli, "party_usage", side_effect=lambda p, m=None: usage[p]), self.assertRaises(SystemExit) as ctx:
                cli.pick_worker(ws, "claude", ["claude", "codex", "antigravity"], s, "heavy")
            self.assertIn("不等待重置", str(ctx.exception.code))
            unknown = {"codex": {**pct(2), "resets_at": None}, "antigravity": None}
            with patch.object(cli, "party_usage", side_effect=lambda p, m=None: unknown[p]), \
                    self.assertRaises(SystemExit) as ctx:
                cli.pick_worker(ws, "claude", ["claude", "codex", "antigravity"], s, "heavy")
            self.assertIn("已退出", str(ctx.exception.code))

    def assign(self, ws, **kw):
        trust.grant(ws.root)
        args = {"thread": "t1", "sender": "claude", "to": None, "message": "做事", "file": None, "session": None,
                "from_summary": False, "yes": False, "tier": None, "model": None, "effort": None, "subagents": None,
                "trigger": None, "reason": "測試：使用者指定接手方" if kw.get("to") else None, **kw}
        out = io.StringIO()
        with patch.object(cli.jobs, "spawn", return_value=123), patch.object(cli.jobs, "pid_started", return_value=None), \
                patch.object(cli.snapshot, "create", return_value={}), patch("sys.stdout", out), \
                patch.object(cli.worktree, "prepare", side_effect=lambda root, key, allowed, thread: {
                    "dispatch_id": key, "source_dirty": False, "base_sha": "base", "branch": f"agora/{key}",
                    "allowed_paths": ["**"]}), patch.object(cli.worktree, "save"), \
                patch.object(cli, "party_usage", return_value=pct(80)):
            os.environ.pop(cli.NESTED_ENV, None)
            cli.cmd_assign(ws, type("Args", (), args)())
        return out.getvalue()

    def test_assign_freezes_model_and_logs_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = self.setup(tmp)
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            cli.save_state(thread, state_with(["claude", "codex", "antigravity"]))
            (thread / "transcript.md").write_text("", encoding="utf-8")
            with patch.object(cli, "missing_agy_commands", return_value=()):
                self.assign(ws, to="antigravity", tier="heavy", subagents="on")
            relay = cli.load_state(thread)["relay"]
            self.assertEqual((relay["model"], relay["tier"], relay["selection"], relay["subagents"], relay["frozen"]),
                             ("gemini-4-argon-high", "heavy", "explicit", True, True))
            log = [json.loads(x) for x in shares.log_path(ws.root).read_text(encoding="utf-8").splitlines()]
            self.assertEqual([(e["kind"], e["party"], e["selection"]) for e in log], [("dispatch", "antigravity", "explicit")])
            self.assertNotIn("fallback_used", relay)
            self.assertNotIn("fallback_used", log[0])
            self.assertIn("📋 指定 Antigravity（重度等級：gemini-4-argon-high", (thread / "transcript.md").read_text(encoding="utf-8"))
            usage = shares.recent_usage(ws.root, parties.AI_PARTIES)
            self.assertEqual((usage["antigravity"]["dispatch_explicit"], usage["antigravity"]["rounds_7d"]), (1, 0))

    def test_assign_rejects_conflicting_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = self.setup(tmp)
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            cli.save_state(thread, state_with(["claude", "codex"]))
            for kw in ({"session": "s1", "tier": "heavy"}, {"session": "s1", "effort": "high"}, {"model": "x", "tier": "light"}):
                with self.assertRaises(SystemExit):
                    self.assign(ws, to="codex", **kw)

    def test_assign_refuses_necessary_permissions_before_worktree_creation(self):
        scenarios = [(("quota", "check"), None), (("build",), "build-project")]
        for missing, build in scenarios:
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp:
                ws = self.setup(tmp)
                data = ws.config()
                data["build"] = build
                config.save(ws.root, data)
                thread = ws.threads / "t1"
                thread.mkdir(parents=True)
                cli.save_state(thread, state_with(["claude", "antigravity"]))
                with patch.object(cli, "agora_cmd", return_value="agora"), \
                        patch.object(cli, "missing_agy_commands", return_value=missing) as permissions, \
                        patch.object(cli, "_prepare_worktree") as prepare, \
                        self.assertRaises(SystemExit) as exc:
                    self.assign(ws, to="antigravity")
                for sub in missing:
                    self.assertIn(f"`agora {sub}`", str(exc.exception.code))
                self.assertIn("agora install", str(exc.exception.code))
                permissions.assert_called_once_with("agora")
                prepare.assert_not_called()
                self.assertFalse((thread / "progress.md").exists())

    def test_assign_warns_only_for_test_and_skips_checks_for_other_workers(self):
        for worker, missing in (("antigravity", ("test",)), ("antigravity", ("build",)),
                                ("codex", cli.AGENT_COMMANDS), ("claude", cli.AGENT_COMMANDS)):
            with self.subTest(worker=worker, missing=missing), tempfile.TemporaryDirectory() as tmp:
                ws = self.setup(tmp)
                thread = ws.threads / "t1"
                thread.mkdir(parents=True)
                cli.save_state(thread, state_with(["claude", "codex", "antigravity"]))
                (thread / "transcript.md").write_text("", encoding="utf-8")
                with patch.object(cli, "agora_cmd", return_value="agora"), \
                        patch.object(cli, "missing_agy_commands", return_value=missing) as permissions:
                    out = self.assign(ws, to=worker, sender="codex" if worker == "claude" else "claude")
                self.assertEqual(cli.load_state(thread)["relay"]["worker"], worker)
                self.assertEqual("⚠️ Antigravity 缺少 `agora test` 權限" in out, missing == ("test",))
                if worker != "antigravity":
                    permissions.assert_not_called()

    def test_resume_checks_frozen_build_before_changing_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = self.setup(tmp)
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            state = state_with(["claude", "codex", "antigravity"])
            relay = {"worker": "codex", "status": "stopped"}
            state["relay"] = relay
            cli.save_state(thread, state)
            control = thread / "control.json"
            control.write_text('{"stop_requested": true}', encoding="utf-8")
            meta = {"commands": {"build": "frozen-build"}}
            config.save(ws.root, {**ws.config(), "build": "frozen-build"})
            trust.grant(ws.root)
            with patch.object(cli, "load_recovery_target", return_value=("d1", meta, relay, relay)), \
                    patch.object(cli, "verify_recovery_inactive"), patch.object(cli.worktree, "validate"), \
                    patch.object(cli, "party_usage", return_value=pct(80)), \
                    patch.object(cli, "agora_cmd", return_value="agora"), \
                    patch.object(cli, "missing_agy_commands", return_value=("build",)), \
                    patch.object(cli.worktree, "save") as save, patch.object(cli.jobs, "spawn") as spawn, \
                    self.assertRaisesRegex(SystemExit, "agora build.*agora install"):
                cli._cmd_resume_locked(ws, argparse.Namespace(thread="t1", sender="claude", resume="d1", to="antigravity"))
            self.assertEqual(cli.load_state(thread)["relay"], relay)
            self.assertTrue(json.loads(control.read_text(encoding="utf-8"))["stop_requested"])
            save.assert_not_called()
            spawn.assert_not_called()

    def test_worker_checks_permissions_on_each_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = self.setup(tmp)
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            state = state_with(["claude", "antigravity"])
            task = {"commands": {}, "commit_message": str(thread / "commit-message.md"),
                    "manifest": str(thread / "manifest.json"), "dispatch_id": "d1", "branch": "agy/d1",
                    "base_sha": "base", "allowed_paths": ["**"], "control_root": str(ws.root)}
            state["relay"] = {"worker": "antigravity", "from": "claude", "handoff": "做事", "rounds": 0,
                              "status": "starting", "worktree": str(ws.root)}
            cli.save_state(thread, state)
            (thread / "transcript.md").write_text("", encoding="utf-8")
            trust.grant(ws.root)
            with patch.object(cli, "agora_cmd", return_value="agora"), \
                    patch.object(cli, "missing_agy_commands", side_effect=[("test",), ("check",)]) as permissions, \
                    patch.object(cli.worktree, "load", return_value=task), \
                    patch.object(cli.worktree, "recover_commit"), \
                    patch.object(cli.worktree, "validate", return_value=ws.root), \
                    patch.object(cli.worktree, "setup_environment", side_effect=lambda task: task.update(environment_status="ready")), \
                    patch.object(cli.worktree, "environment", return_value={}), \
                    patch.object(cli, "party_usage", return_value=pct(80)), \
                    patch.object(cli, "git_status", return_value=""), patch.object(quota, "refresh"), \
                    patch("sys.stdout", io.StringIO()), \
                    patch.object(cli, "call_party", return_value=("做完一步", "sid", "1s")) as caller:
                cli.cmd_work(ws, argparse.Namespace(thread="t1"))
            self.assertEqual(permissions.call_count, 2)
            caller.assert_called_once()
            prompt = caller.call_args.args[1]
            self.assertNotIn("agora test", prompt)
            self.assertNotIn("test-targets.txt", prompt)
            self.assertIn("Agora 收尾時會執行完整的 `agora check`，非必要不手動跑。", prompt)
            relay = cli.load_state(thread)["relay"]
            self.assertEqual((relay["status"], relay["rounds"]), ("blocked", 1))
            self.assertIn("agora check", relay["error"])
            self.assertIn("agora install", relay["error"])
            progress = (thread / "progress.md").read_text(encoding="utf-8")
            self.assertIn("局部測試權限提醒", progress)
            self.assertIn(relay["error"], progress)
            out = io.StringIO()
            with patch("sys.stdout", out):
                cli.cmd_status(ws, argparse.Namespace(thread="t1", wait=None, json=True))
            status = json.loads(out.getvalue())
            self.assertEqual((status["status"], status["error"]), ("blocked", relay["error"]))

    def run_frozen_worker(self, reply):
        with tempfile.TemporaryDirectory() as tmp:
            ws = self.setup(tmp)
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            state = state_with(["claude", "antigravity"])
            state["relay"] = {"worker": "antigravity", "from": "claude", "handoff": "做事", "rounds": 0, "status": "starting",
                              "frozen": True, "tier": "heavy", "model": "gemini-4-argon-high", "effort": None, "subagents": None}
            cli.save_state(thread, state)
            (thread / "transcript.md").write_text("", encoding="utf-8")
            config.update_parties(ws.root, models={"antigravity": "changed-mid-way"})   # 分派後才改專案設定
            trust.grant(ws.root)
            seen = {}

            def agy(prompt, session_id, opts, work, workspace, timeout, scratch, live=None):
                seen.update(model=opts["model"], prompt=prompt)
                opts["_stats"].update(total_tokens=1234, model="gemini-4-argon-high", subagents=None)
                return reply, "s1", "1s"

            with patch.dict(cli.CALLERS, {"antigravity": agy}), patch.object(cli, "party_usage", return_value=pct(80)), \
                    patch.object(cli, "missing_agy_commands", return_value=()), \
                    patch.object(cli, "git_status", return_value=""), patch.object(quota, "refresh"), \
                    patch.object(cli, "MAX_WORK_ROUNDS", 1), patch("sys.stdout", io.StringIO()):
                cli.cmd_work(ws, type("Args", (), {"thread": "t1"})())
            return seen, cli.load_state(thread), shares.recent_usage(ws.root, parties.AI_PARTIES), \
                (thread / "transcript.md").read_text(encoding="utf-8")

    def test_worker_uses_frozen_model_and_records_usage(self):
        seen, state, usage, _ = self.run_frozen_worker("做完一步")
        self.assertEqual(seen["model"], "gemini-4-argon-high")
        self.assertIn("這次的等級：重度（gemini-4-argon-high）", seen["prompt"])
        self.assertEqual(state["messages"][-1]["stats"]["total_tokens"], 1234)
        self.assertEqual((usage["antigravity"]["tokens_7d"], usage["antigravity"]["calls_7d"],
                          usage["antigravity"]["rounds_7d"], usage["antigravity"]["subagents_unobserved"]), (1234, 1, 1, 1))

    def test_worker_needs_upgrade(self):
        _, state, _, transcript = self.run_frozen_worker("這個等級不夠，需要跨模組重構。\n【需要升級】")
        self.assertEqual(state["relay"]["status"], "needs_upgrade")
        self.assertIn("需要升級", transcript)
        self.assertEqual(cli.relay_exit_code(state["relay"], False), 1)

    # ── Codex 審查指出的問題（回歸測試） ──

    def test_parties_tier_options_are_registered(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with patch("sys.stdout", out), patch.dict(os.environ, {cli.NESTED_ENV: ""}):
                cli.main(["--workspace", tmp, "parties", "--tier", "claude.heavy=opus:max", "--json"])
            tiers = json.loads(out.getvalue())["parties"]["claude"]["tiers"]
            self.assertEqual(tiers["heavy"], {"model": "opus", "effort": "max"})

    def test_removed_tier_option_is_hidden_and_rejected_before_any_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = self.setup(tmp)
            path = config.config_path(ws.root)
            before = path.read_bytes()
            command = ["--workspace", tmp, "parties"]
            out = io.StringIO()
            with patch("sys.stdout", out), self.assertRaises(SystemExit) as ctx:
                cli.main([*command, "--help"])
            self.assertEqual(ctx.exception.code, 0)
            self.assertNotIn("--tier-fallback", out.getvalue())
            for other_args in ([], ["--tier", "claude.heavy=fable", "--share", "codex=2"]):
                with self.subTest(other_args=other_args), self.assertRaises(SystemExit) as ctx:
                    cli.main([*command, *other_args, "--tier-fallback", "claude.heavy=sonnet"])
                self.assertEqual(ctx.exception.code,
                                 "等級的備用模型（--tier-fallback）功能已取消，請改用 --tier 調整主模型。")
                self.assertEqual(path.read_bytes(), before)

    def test_effort_only_keeps_the_tier_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = self.setup(tmp)
            plan = cli.plan_model(ws, state_with(["claude"]), "claude", "heavy", None, "high")
            self.assertEqual((plan["model"], plan["effort"]), ("opus", "high"))

    def test_cli_default_is_resolved_or_marked_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            plan = cli.plan_model(ws, state_with(["codex"]), "codex", None, None, None)
            self.assertEqual((plan["model"], plan["model_known"]), (None, False))   # 查不到：不宣稱已凍結
            cli.models.CACHE.write_text(json.dumps({"codex": {"default": {"model": "gpt-6-astra", "effort": "high"}}}),
                                        encoding="utf-8")
            plan = cli.plan_model(ws, state_with(["codex"]), "codex", None, None, None)
            self.assertEqual((plan["model"], plan["effort"], plan["model_known"]), ("gpt-6-astra", "high", True))

    def test_antigravity_guessed_default_is_ignored_by_cli(self):
        old_catalog = {"antigravity": {
            "default": {"model": "gemini-4-neon-high", "effort": None},
            "models": [{"id": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"}],
        }}
        cli.models.CACHE.write_text(json.dumps(old_catalog), encoding="utf-8")
        before = cli.models.CACHE.read_bytes()
        plan = cli.resolve_default("antigravity", {"model": None, "source": "CLI 預設"})
        self.assertEqual((plan["model"], plan["model_known"]), (None, False))
        with patch.object(sandbox, "network_restricted", return_value=True), \
                patch.object(cli.models, "_run") as run, patch("sys.stdout", io.StringIO()) as out:
            cli.cmd_models(None, argparse.Namespace(refresh=False, json=True))
        run.assert_not_called()
        catalog = json.loads(out.getvalue())["antigravity"]
        self.assertEqual(catalog["models"], old_catalog["antigravity"]["models"])
        self.assertIsNone(catalog["default"]["model"])
        self.assertEqual(cli.models.CACHE.read_bytes(), before)

    def test_session_keeps_its_original_settings(self):
        """延續對話沿用那段對話原本的模型；專案設定之後改了也不換；查不到原設定時不指定模型，不拿目前設定冒充"""
        with tempfile.TemporaryDirectory() as tmp:
            ws = self.setup(tmp)
            old = ws.threads / "t0"
            old.mkdir(parents=True)
            s0 = state_with(["claude"])
            cli.remember_session(s0, "claude", "s-old", opts={"model": "opus", "effort": "max"})
            cli.save_state(old, s0)
            config.update_parties(ws.root, models={"claude": "haiku"}, efforts={"claude": "low"})   # 之後才改設定
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            cli.save_state(thread, state_with(["claude", "codex"]))
            (thread / "transcript.md").write_text("", encoding="utf-8")
            self.assign(ws, sender="codex", to="claude", session="s-old")
            relay = cli.load_state(thread)["relay"]
            self.assertEqual((relay["model"], relay["effort"], relay["tier"], relay["model_known"]),
                             ("opus", "max", None, True))
            cli.save_state(thread, state_with(["claude", "codex"]))
            self.assign(ws, sender="codex", to="claude", session="s-unknown")
            relay = cli.load_state(thread)["relay"]
            self.assertEqual((relay["model"], relay["effort"], relay["model_known"]), (None, None, False))
            with self.assertRaises(SystemExit):
                self.assign(ws, session="s-old")   # --session 必須搭配 --to
            # 記錄過但模型是 CLI 預設（None）、也沒有回報實際模型：仍是未知
            cli.remember_session(s0, "claude", "s-default", opts={"model": None, "effort": None})
            cli.save_state(old, s0)
            cli.save_state(thread, state_with(["claude", "codex"]))
            self.assign(ws, sender="codex", to="claude", session="s-default")
            relay = cli.load_state(thread)["relay"]
            self.assertEqual((relay["model"], relay["model_known"]), (None, False))
            # 之後 CLI 回報了實際模型：補上，延續時就能明確指定
            cli.remember_session(s0, "claude", "s-default", opts={"model": None, "_stats": {"model": "claude-opus-5-5"}})
            cli.save_state(old, s0)
            cli.save_state(thread, state_with(["claude", "codex"]))
            self.assign(ws, sender="codex", to="claude", session="s-default")
            relay = cli.load_state(thread)["relay"]
            self.assertEqual((relay["model"], relay["model_known"]), ("claude-opus-5-5", True))

    def test_reported_model_freezes_when_default_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            state = state_with(["claude", "codex"])
            state["relay"] = {"worker": "codex", "from": "claude", "handoff": "做事", "rounds": 0, "status": "starting",
                              "frozen": True, "tier": None, "model": None, "effort": None, "subagents": None}
            cli.save_state(thread, state)
            (thread / "transcript.md").write_text("", encoding="utf-8")
            models_seen = []

            def codex(prompt, session_id, opts, work, workspace, timeout, scratch, live=None):
                models_seen.append(opts["model"])
                opts["_stats"]["model"] = "gpt-6-astra"
                return "做完一步", "s1", "1s"

            with patch.dict(cli.CALLERS, {"codex": codex}), patch.object(cli, "party_usage", return_value=pct(80)), \
                    patch.object(cli, "git_status", return_value=""), patch.object(quota, "refresh"), \
                    patch.object(cli, "MAX_WORK_ROUNDS", 2), patch("sys.stdout", io.StringIO()):
                trust.grant(ws.root)
                cli.cmd_work(ws, type("Args", (), {"thread": "t1"})())
            self.assertEqual(models_seen, [None, "gpt-6-astra"])   # 第二輪起明確使用第一輪回報的模型
            self.assertTrue(cli.load_state(thread)["relay"]["model_known"])

    def test_missing_pool_is_unknown_not_another_pool(self):
        u = {"schema": 3, "pool": "gemini", "remaining_pct": 97.0,
             "pools": {"gemini": {"label": "Gemini Models", "models": ["Gemini 4 Neon"], "remaining_pct": 97.0}}}
        with patch.object(quota, "usage", return_value=u):
            self.assertIsNone(quota.usage_for("antigravity", "claude-opus-5-5-high"))
        with patch.object(quota, "usage", return_value={"remaining_pct": 97.0}):   # 沒有任何池的資料
            self.assertIsNone(quota.usage_for("antigravity", "gemini-4-argon-high"))

    def test_usage_source_and_failed_calls_are_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entry = shares.record_call(root, "codex", "t1", "work", {"usage_source": "codex:turn.failed",
                                                                    "input_tokens": 5}, False)
            self.assertEqual(entry["usage_source"], "codex:turn.failed")
            thread = root / ".agora" / "threads" / "t1"
            thread.mkdir(parents=True)
            cli.save_state(thread, state_with(["codex"]))
            cli.remember_failed_call(thread, entry)
            failed = cli.load_state(thread)["failed_calls"]
            self.assertEqual((failed[0]["ok"], failed[0]["input_tokens"]), (False, 5))

    def test_call_tokens_avoid_double_counting_cache(self):
        self.assertEqual(shares.call_tokens({"total_tokens": 10, "input_tokens": 99}), 10)
        self.assertEqual(shares.call_tokens({"input_tokens": 100, "output_tokens": 5, "cached_tokens": 80,
                                             "cached_in_input": True}), 105)
        self.assertEqual(shares.call_tokens({"input_tokens": 100, "output_tokens": 5, "cached_tokens": 80,
                                             "cached_in_input": False}), 185)
        self.assertIsNone(shares.call_tokens({"input_tokens": 100}))

    def test_usage_for_antigravity_pool(self):
        u = {"schema": 3, "pool": "gemini", "remaining_pct": 97.0, "pools": {
            "gemini": {"short_label": "Gemini", "remaining_pct": 97.0, "window": "5h", "windows": {
                "5h": {"window": "5h", "label": "5 小時", "remaining_pct": 97.0, "resets_at": None}}},
            "3p": {"short_label": "Claude / GPT", "remaining_pct": 30.0, "window": "weekly", "windows": {
                "weekly": {"window": "weekly", "label": "每週", "remaining_pct": 30.0, "resets_at": None}}},
        }}
        with patch.object(quota, "usage", return_value=u):
            self.assertEqual(quota.usage_for("antigravity", "claude-opus-5-5-high")["remaining_pct"], 30.0)
            self.assertEqual(quota.usage_for("antigravity", "claude-opus-5-5-high")["window_label"], "Claude / GPT 每週")
            self.assertEqual(quota.usage_for("antigravity", None)["remaining_pct"], 97.0)
        with patch.object(quota, "usage", return_value={"remaining_pct": 60.0}):
            self.assertEqual(quota.usage_for("claude", "opus")["remaining_pct"], 60.0)


def routing_tag():
    from agoralib import routing
    return routing.TAG


class TestRouting(unittest.TestCase):
    def test_instruction_by_checked_parties(self):
        from agoralib import routing
        self.assertIn("直接自己處理", routing.instruction("claude", ["claude"]))
        text = routing.instruction("claude", ["antigravity"])
        self.assertIn("你沒有被勾選", text)
        self.assertIn("「轉交一方」", text)
        text = routing.instruction("claude", ["claude", "codex"])
        self.assertIn("由你和 Codex", text)
        self.assertIn("「多方」", text)
        text = routing.instruction("claude", ["antigravity", "codex"])
        self.assertIn("只負責主持", text)
        text = routing.instruction("codex", ["claude"])
        self.assertTrue(text.startswith(f"{routing.TAG}你是 Codex，Agora 指令用 --from codex。"))
        self.assertIn("agora skill", text)
        self.assertNotIn("AGENTS.md", text)
        self.assertIn("你是 Antigravity，Agora 指令用 --from antigravity。", routing.instruction("antigravity", ["antigravity"]))

    def test_hook_routing_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            config.update_parties(Path(tmp), disable=["claude", "codex"])
            env = {k: v for k, v in os.environ.items() if k != cli.NESTED_ENV}
            with patch.dict(os.environ, {**env, "CLAUDE_PROJECT_DIR": tmp}, clear=True):
                self.assertIn("交給 Antigravity", quota_hook.routing_line("claude", "幫我修 bug"))
                self.assertIsNone(quota_hook.routing_line("claude", "/code-review"))
                with patch.dict(os.environ, {cli.NESTED_ENV: "1"}):
                    self.assertIsNone(quota_hook.routing_line("claude", "幫我修 bug"))
        with tempfile.TemporaryDirectory() as tmp:   # 不是 Agora 專案（找不到 .agora）時不附
            with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": tmp}), patch.object(config, "find_root", return_value=None):
                self.assertIsNone(quota_hook.routing_line("claude", "hi"))

    def run_hook(self, mode, payload, root):
        buf = io.BytesIO()
        out = io.TextIOWrapper(buf, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in (cli.NESTED_ENV, quota.PROBE_ENV)}
        with patch.dict(os.environ, {**env, "CLAUDE_PROJECT_DIR": root}, clear=True), \
                patch.object(sys, "argv", ["quota_hook.py", mode]), patch.object(quota, "AGORA_HOME", Path(root)), \
                patch.object(quota_hook, "STATE_FILE", Path(root) / "hook_state.json"), \
                patch.object(quota, "all_usage", return_value={}), \
                patch("sys.stdin", io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode("utf-8")))), \
                patch("sys.stdout", out):
            quota_hook.main()
            out.flush()
        return json.loads(buf.getvalue().decode("utf-8"))

    def test_prompt_hooks_inject_routing(self):
        with tempfile.TemporaryDirectory() as tmp:
            config.update_parties(Path(tmp), disable=["claude"])
            trust.grant(Path(tmp))
            for mode in ("claude-prompt", "codex-prompt"):
                ctx = self.run_hook(mode, {"prompt": "修這個 bug"}, tmp)["hookSpecificOutput"]["additionalContext"]
                self.assertIn(routing_tag(), ctx, mode)
            ctx = self.run_hook("codex-prompt", {"prompt": "修這個 bug"}, tmp)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("由你和 Antigravity", ctx)
            ctx = self.run_hook("claude-prompt", {"prompt": "/code-review"}, tmp)["hookSpecificOutput"]["additionalContext"]
            self.assertNotIn(routing_tag(), ctx)
            msg = self.run_hook("agy-pre", {"invocationNum": 1}, tmp)["injectSteps"][0]["ephemeralMessage"]
            self.assertIn("由你和 Codex", msg)

    def test_route_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            config.update_parties(Path(tmp), disable=["antigravity"])
            out = io.StringIO()
            with patch("sys.stdout", out):
                cli.cmd_route(cli.Workspace(Path(tmp)), type("Args", (), {"me": "antigravity", "json": True})())
            data = json.loads(out.getvalue())
        self.assertEqual(data["enabled"], ["claude", "codex"])
        self.assertIn("只負責主持", data["instruction"])


SECTION = "<!-- agora:begin -->\n## Agora\n舊版寫入的說明\n<!-- agora:end -->"


class TestAgentsMdMigration(unittest.TestCase):
    """Agora 不再寫 AGENTS.md（其他工具會整檔覆寫，互相蓋掉）；install 移除舊版寫入的區段"""

    def install(self, root, home):
        with patch.object(Path, "home", return_value=Path(home)), patch("sys.stdout", io.StringIO()):
            cli.cmd_install(cli.Workspace(root), None)

    def test_removes_trailing_section_and_keeps_other_bytes(self):
        for eol in ("\n", "\r\n"):
            with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
                root = Path(tmp)
                mine = f"# zhanlu{eol}{eol}- 規則{eol}sentinel{eol}"
                (root / "AGENTS.md").write_bytes((mine + eol + SECTION.replace("\n", eol) + eol).encode("utf-8"))
                cli.record_install(cli.Workspace(root), [root / "AGENTS.md"])   # 舊版 install 寫入的紀錄（之後沒人改過）
                status = cli.install_status(cli.Workspace(root))
                self.assertIn("AGENTS.md 裡舊的 Agora 段落（install 會移除）", status["outdated"])
                self.install(root, home)
                self.assertEqual((root / "AGENTS.md").read_bytes(), mine.encode("utf-8"), repr(eol))
                with patch.object(Path, "home", return_value=Path(home)):
                    self.assertEqual(cli.install_status(cli.Workspace(root))["state"], "installed")
                before = (root / "AGENTS.md").read_bytes()
                self.install(root, home)   # 重複安裝不再改動
                self.assertEqual((root / "AGENTS.md").read_bytes(), before)

    def test_removes_middle_section_only(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            root = Path(tmp)
            (root / "AGENTS.md").write_bytes(f"# 前\n\n{SECTION}\n## 後\n內容  \n".encode("utf-8"))
            self.install(root, home)
            self.assertEqual((root / "AGENTS.md").read_bytes(), "# 前\n\n\n## 後\n內容  \n".encode("utf-8"))

    def test_only_owned_exact_legacy_layout_drops_surrounding_whitespace(self):
        """區段外的位元組（行尾空白、空行、混合換行）都不動，只切除標記與其中內容；
        只有寫入紀錄證明整份檔案是舊版 Agora 寫的（owned）、而且是舊版的檔尾格式時，才連同 Agora 加的換行一起移除。
        格式相符本身不算證明（使用者可能自己排成同樣的格式）"""
        crlf_section = SECTION.replace("\n", "\r\n")
        cases = [   # (內容, owned, 預期)
            (f"rule  \n\n\n{SECTION}\n", True, "rule  \n\n\n\n"),             # 前文有行尾空白與多個空行
            (f"rule\n\n{SECTION}\n  \n", True, "rule\n\n\n  \n"),              # 區段後還有空白
            (f"rule\r\n\r\n{SECTION}\r\n", True, "rule\r\n\r\n\r\n"),          # 外圍 CRLF、區段內 LF：不是同一種換行
            (f"rule\n\n{SECTION}\n", False, "rule\n\n\n"),                     # 舊版格式但沒有寫入紀錄
            (f"rule\n\n{SECTION}\n", True, "rule\n"),                          # 舊版格式＋紀錄
            (f"rule\n\n{SECTION}", True, "rule\n"),                            # 同上、沒有結尾換行
            (f"rule\r\n\r\n{crlf_section}\r\n", True, "rule\r\n"),             # 舊版格式（全檔 CRLF）＋紀錄
        ]
        for text, owned, expected in cases:
            with tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / "AGENTS.md").write_bytes(text.encode("utf-8"))
                self.assertEqual(cli.legacy_agents_section(Path(tmp), owned), ("section", expected), repr((text, owned)))

    def test_unrecorded_legacy_layout_only_cuts_section(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            root = Path(tmp)
            (root / "AGENTS.md").write_bytes(f"rule\n\n{SECTION}\n".encode("utf-8"))   # 沒有 install 寫入紀錄
            self.install(root, home)
            self.assertEqual((root / "AGENTS.md").read_bytes(), b"rule\n\n\n")

    def test_broken_markers_are_left_alone_and_reported(self):
        cases = ("<!-- agora:begin -->\n只有開頭\n", f"{SECTION}\n{SECTION}\n",
                 "<!-- agora:end -->\n順序錯\n<!-- agora:begin -->\n")
        for text in cases:
            with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
                root = Path(tmp)
                (root / "AGENTS.md").write_bytes(text.encode("utf-8"))
                self.install(root, home)
                self.assertEqual((root / "AGENTS.md").read_bytes(), text.encode("utf-8"))
                with patch.object(Path, "home", return_value=Path(home)):
                    status = cli.install_status(cli.Workspace(root))
                self.assertEqual(status["state"], "outdated", text)
                self.assertTrue(status["manual"], text)

    def test_deletes_agora_created_file_and_drops_exclude(self):
        with ResilientTemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            root = make_repo(tmp)
            exclude = root / ".git" / "info" / "exclude"
            exclude.write_text(f"/zhanlu-owned\n{cli.EXCLUDE_BEGIN}\n/.agora/\n/AGENTS.md\n{cli.EXCLUDE_END}\n", encoding="utf-8")
            (root / "AGENTS.md").write_text(SECTION + "\n", encoding="utf-8")
            cli.record_install(cli.Workspace(root), [root / "AGENTS.md"])   # 舊版 install 寫入的紀錄
            self.install(root, home)
            self.assertFalse((root / "AGENTS.md").exists())
            text = exclude.read_text(encoding="utf-8")
            self.assertNotIn("/AGENTS.md", text)
            self.assertTrue(text.startswith("/zhanlu-owned\n"))   # 其他工具的規則不動

    def test_keeps_file_when_not_provably_agora_written(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            root = Path(tmp)
            (root / "AGENTS.md").write_text(SECTION + "\n", encoding="utf-8")
            cli.record_install(cli.Workspace(root), [root / "AGENTS.md"])
            (root / "AGENTS.md").write_text(SECTION + "\n\n", encoding="utf-8")   # 之後被別人改過
            self.install(root, home)
            self.assertTrue((root / "AGENTS.md").exists())
            self.assertEqual((root / "AGENTS.md").read_text(encoding="utf-8").strip(), "")

    def test_shared_skill_has_no_fixed_identity(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            root = Path(tmp)
            self.install(root, home)
            for skill in ("agora", "relay"):
                text = (root / ".agents" / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
                self.assertNotIn("--from antigravity", text, skill)
                self.assertNotIn("--from codex", text, skill)
                self.assertIn("--from <你>", text, skill)


class TestInstall(unittest.TestCase):
    def test_install_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            ws = cli.Workspace(Path(tmp))
            (Path(tmp) / "AGENTS.md").write_bytes("# 既有說明\n".encode("utf-8"))
            with patch.object(Path, "home", return_value=Path(home)):
                for _ in range(2):
                    cli.cmd_install(ws, None)
            settings = json.loads((Path(tmp) / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
            self.assertEqual(len(settings["hooks"]["UserPromptSubmit"]), 1)
            self.assertEqual(len(settings["hooks"]["PostToolUse"]), 1)
            self.assertEqual((Path(tmp) / "AGENTS.md").read_bytes(), "# 既有說明\n".encode("utf-8"))   # 不碰使用者的 AGENTS.md
            allow = json.loads((Path(home) / ".gemini" / "antigravity-cli" / "settings.json")
                               .read_text(encoding="utf-8"))["permissions"]["allow"]
            self.assertEqual(len(allow), len(set(allow)))
            self.assertFalse((Path(tmp) / ".gitignore").exists())          # 不是 git repo：不碰 .gitignore
            self.assertTrue((Path(tmp) / ".claude" / "skills" / "agora" / "SKILL.md").exists())

    def test_install_excludes_agora_files_from_git(self):
        with ResilientTemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            root = make_repo(tmp)
            gitignore_before = (root / ".gitignore").read_bytes()
            (root / ".agents").mkdir()
            custom_hooks = {"my-hooks": {"PreInvocation": [{"type": "command", "command": "echo mine"}]}}
            (root / ".agents" / "hooks.json").write_text(json.dumps(custom_hooks), encoding="utf-8")
            exclude = root / ".git" / "info" / "exclude"
            exclude.write_bytes(b"# mine\r\n*.log\r\n")
            with patch.object(Path, "home", return_value=Path(home)):
                for _ in range(2):
                    cli.cmd_install(cli.Workspace(root), None)
            text = exclude.read_bytes().decode("utf-8")
            self.assertTrue(text.startswith("# mine\r\n*.log\r\n"))          # 保留原內容與行尾
            self.assertEqual(text.count(cli.EXCLUDE_BEGIN), 1)
            for p in ("/.agora/", "/.claude/skills/agora/", "/.claude/settings.local.json", "/.agents/skills/relay/"):
                self.assertIn(p + "\r\n", text)
            self.assertNotIn("/.agents/hooks.json", text)                  # 保留使用者自訂 hook 的可見性
            self.assertNotIn("/AGENTS.md", text)                           # Agora 不再管理 AGENTS.md
            self.assertEqual((root / ".gitignore").read_bytes(), gitignore_before)
            self.assertEqual(git(root, "status", "--porcelain", "--untracked-files=all").strip(), "?? .agents/hooks.json")

    def test_reinstall_repairs_missing_hook_excludes(self):
        """搬移專案留下純 Agora hook、但遺失本機排除時，重裝應補回且不改 hook。"""
        with ResilientTemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            root = make_repo(tmp)
            ws = cli.Workspace(root)
            hooks = [root / rel for rel in (".agents/hooks.json", ".codex/hooks.json")]
            with patch.object(Path, "home", return_value=Path(home)), patch("sys.stdout", io.StringIO()):
                cli.cmd_install(ws, None)
                before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in hooks}
                gitignore = (root / ".gitignore").read_bytes()
                exclude = root / ".git/info/exclude"
                exclude.write_bytes(b"# user rules\r\n*.log\r\n")
                status = git(root, "status", "--porcelain", "--untracked-files=all").splitlines()
                for p in hooks:
                    self.assertIn("?? " + p.relative_to(root).as_posix(), status)
                cli.cmd_install(ws, None)
                repaired = exclude.read_bytes()
                cli.cmd_install(ws, None)
            self.assertTrue(repaired.startswith(b"# user rules\r\n*.log\r\n"))
            self.assertEqual(exclude.read_bytes(), repaired)
            self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in hooks}, before)
            self.assertEqual((root / ".gitignore").read_bytes(), gitignore)
            self.assertEqual(git(root, "status", "--porcelain", "--untracked-files=all").strip(), "")
            for p in hooks:
                self.assertEqual(git(root, "check-ignore", p.relative_to(root).as_posix()).strip(),
                                 p.relative_to(root).as_posix())

    def test_reinstall_keeps_custom_and_tracked_hooks_visible(self):
        for tracked in (False, True):
            with self.subTest(tracked=tracked), ResilientTemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
                root = make_repo(tmp)
                ws = cli.Workspace(root)
                rels = (".agents/hooks.json", ".codex/hooks.json")
                with patch.object(Path, "home", return_value=Path(home)), patch("sys.stdout", io.StringIO()):
                    cli.cmd_install(ws, None)
                    if tracked:
                        git(root, "add", "-f", "--", *rels)
                        git(root, "commit", "-qm", "track project hooks")
                    else:
                        for rel in rels:
                            path = root / rel
                            data = json.loads(path.read_text(encoding="utf-8"))
                            data["custom"] = {"command": "echo mine"}
                            path.write_text(json.dumps(data), encoding="utf-8")
                        # 即使 install 寫入紀錄包含它們，也不代表整份檔案都是 Agora 的。
                        cli.record_install(ws, [root / rel for rel in rels])
                    before = {rel: (root / rel).read_bytes() for rel in rels}
                    exclude = root / ".git/info/exclude"
                    exclude.write_bytes(b"# user rules\n")
                    for _ in range(2):
                        cli.cmd_install(ws, None)
                self.assertEqual({rel: (root / rel).read_bytes() for rel in rels}, before)
                for rel in rels:
                    self.assertNotIn("/" + rel, exclude.read_text(encoding="utf-8"))
                status = git(root, "status", "--porcelain", "--untracked-files=all").strip()
                if tracked:
                    self.assertEqual(status, "")
                    self.assertEqual(set(git(root, "ls-files", "--", *rels).splitlines()), set(rels))
                else:
                    self.assertEqual(set(status.splitlines()), {"?? " + rel for rel in rels})

    def test_install_warns_about_tracked_agora_files(self):
        with ResilientTemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            root = make_repo(tmp)
            skill = root / ".claude" / "skills" / "agora" / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("old", encoding="utf-8")
            git(root, "add", "-A")
            git(root, "commit", "-qm", "skills")
            out = io.StringIO()
            with patch.object(Path, "home", return_value=Path(home)), patch("sys.stdout", out):
                cli.cmd_install(cli.Workspace(root), None)
            self.assertIn("已被 git 追蹤", out.getvalue())
            self.assertIn(".claude/skills/agora/SKILL.md", out.getvalue())

    def test_install_uses_agora_command_when_installed(self):
        from agoralib import parties
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            with patch.object(Path, "home", return_value=Path(home)), patch.object(parties, "_CMD", "agora"):
                cli.cmd_install(cli.Workspace(Path(tmp)), None)
            skill = (Path(tmp) / ".claude" / "skills" / "agora" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("T=$(agora new", skill)
            self.assertNotIn("agora.py new", skill)
            allow = json.loads((Path(home) / ".gemini" / "antigravity-cli" / "settings.json")
                               .read_text(encoding="utf-8"))["permissions"]["allow"]
            self.assertIn("command(agora quota)", allow)
            self.assertIn(f"command({parties.LEGACY_CMD} quota)", allow)   # 舊指令保留相容

    def test_exclude_in_subdirectory_workspace(self):
        with ResilientTemporaryDirectory() as tmp:
            root = make_repo(tmp)
            sub = root / "pkg"
            sub.mkdir()
            exclude, _ = cli.git_exclude(sub, [".agora/"])
            self.assertIn("/pkg/.agora/", exclude.read_text(encoding="utf-8"))

    def test_install_removes_old_antigravity_write_rules(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            ws = cli.Workspace(Path(tmp))
            settings = Path(home) / ".gemini" / "antigravity-cli" / "settings.json"
            settings.parent.mkdir(parents=True)
            keep = "write_file(D:/somewhere/else)"
            settings.write_text(json.dumps({"permissions": {"allow": [
                f"write_file({ws.root})", f"write_file({ws.root.as_posix()})", keep]}}), encoding="utf-8")
            with patch.object(Path, "home", return_value=Path(home)):
                cli.cmd_install(ws, None)
            allow = json.loads(settings.read_text(encoding="utf-8"))["permissions"]["allow"]
            self.assertFalse(any(r.startswith("write_file(") and r != keep for r in allow))
            self.assertIn(keep, allow)

    def test_install_covers_unchecked_parties(self):
        """沒勾選的 AI 也要裝：使用者可能在它的對話框下指令，由它轉達給被勾選的 AI"""
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            config.update_parties(Path(tmp), disable=["claude", "codex"])
            ws = cli.Workspace(Path(tmp))
            with patch.object(Path, "home", return_value=Path(home)):
                cli.cmd_install(ws, None)
                self.assertEqual(cli.install_status(ws)["state"], "installed")
            self.assertTrue((Path(tmp) / ".claude" / "skills" / "agora" / "SKILL.md").exists())
            self.assertTrue((Path(tmp) / ".agents" / "skills" / "agora" / "SKILL.md").exists())
            self.assertFalse((Path(tmp) / "AGENTS.md").exists())   # 不再寫 AGENTS.md（常由其他工具管理）
            settings = json.loads((Path(tmp) / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
            self.assertIn("claude-prompt", json.dumps(settings))

    def test_install_adds_codex_hook_once_and_keeps_user_hooks(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            path = Path(tmp) / ".codex" / "hooks.json"
            path.parent.mkdir()
            mine = {"hooks": [{"type": "command", "command": "echo mine"}]}
            path.write_text(json.dumps({"hooks": {"UserPromptSubmit": [mine]}}), encoding="utf-8")
            ws = cli.Workspace(Path(tmp))
            with patch.object(Path, "home", return_value=Path(home)):
                for _ in range(2):
                    cli.cmd_install(ws, None)
                self.assertEqual(cli.install_status(ws)["state"], "installed")
            groups = json.loads(path.read_text(encoding="utf-8"))["hooks"]["UserPromptSubmit"]
            self.assertEqual(groups[0], mine)
            self.assertEqual([h["command"] for g in groups[1:] for h in g["hooks"]],
                             [f"{cli.install_plan()['hook']} codex-prompt"])
            self.assertIn(".codex/hooks.json", cli.PROTECTED_FILES)

    def test_install_substitutes_custom_agora_root(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as custom_agora:
            ws = cli.Workspace(Path(tmp))
            custom_root = Path(custom_agora)
            shutil.copytree(cli.AGORA_ROOT_DIR / "skills", custom_root / "skills")
            (custom_root / "agoralib").mkdir()
            shutil.copyfile(cli.AGORA_ROOT_DIR / "agoralib" / "quota_hook.py", custom_root / "agoralib" / "quota_hook.py")
            with patch.object(Path, "home", return_value=Path(home)), patch.object(cli, "AGORA_ROOT_DIR", custom_root):
                cli.cmd_install(ws, None)
            skill = (Path(tmp) / ".claude" / "skills" / "agora" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn(custom_root.as_posix(), skill)
            shared = (Path(tmp) / ".agents" / "skills" / "agora" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn(custom_root.as_posix(), shared)

    def test_install_status(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home,                 patch.object(Path, "home", return_value=Path(home)):
            ws = cli.Workspace(Path(tmp))
            config.update_parties(ws.root, models={"claude": "opus"})        # 只有設定檔（例如在面板改過模型）
            self.assertEqual(cli.install_status(ws)["state"], "missing")
            cli.cmd_install(ws, None)
            self.assertEqual(cli.install_status(ws), {**cli.install_status(ws), "state": "installed",
                                                      "missing": [], "outdated": []})
            # Antigravity 指令權限是全域設定：缺了新版的指令（例如 build）算需要更新
            settings = Path(home) / ".gemini" / "antigravity-cli" / "settings.json"
            data = json.loads(settings.read_text(encoding="utf-8"))
            full = list(data["permissions"]["allow"])
            data["permissions"]["allow"] = [r for r in full if not r.endswith(" build)")]
            settings.write_text(json.dumps(data), encoding="utf-8")
            status = cli.install_status(ws)
            self.assertEqual((status["state"], status["outdated"]), ("outdated", ["Antigravity 指令權限"]))
            data["permissions"]["allow"] = full
            settings.write_text(json.dumps(data), encoding="utf-8")
            skill = ws.root / ".claude" / "skills" / "agora" / "SKILL.md"
            skill.write_text("舊版內容", encoding="utf-8")
            status = cli.install_status(ws)
            self.assertEqual((status["state"], status["outdated"]), ("outdated", ["Claude Code skill「agora」"]))
            (ws.root / ".agents" / "hooks.json").unlink()
            self.assertEqual(cli.install_status(ws)["state"], "partial")
            out = io.StringIO()
            with patch("sys.stdout", out):
                cli.cmd_install(ws, type("Args", (), {"status": True, "json": True})())
            self.assertIn("Antigravity 額度 hook", json.loads(out.getvalue())["missing"])

    def test_install_quotes_agora_path_with_spaces(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home, \
                tempfile.TemporaryDirectory() as parent:
            custom_root = Path(parent) / "Richard Clayd" / ".agora" / "core"
            shutil.copytree(cli.AGORA_ROOT_DIR / "skills", custom_root / "skills")
            (custom_root / "agoralib").mkdir()
            with patch.object(Path, "home", return_value=Path(home)), patch.object(cli, "AGORA_ROOT_DIR", custom_root), \
                    patch.object(parties, "_CMD", parties.LEGACY_CMD), patch.object(cli, "find_agora", return_value=None):
                cli.cmd_install(cli.Workspace(Path(tmp)), None)
            quoted = f'python "{custom_root.as_posix()}/agora.py"'
            skill = (Path(tmp) / ".claude" / "skills" / "agora" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn(f"T=$({quoted} new", skill)
            hooks = (Path(tmp) / ".claude" / "settings.local.json").read_text(encoding="utf-8")
            self.assertIn('quota_hook.py\\" claude-prompt', hooks)          # 個人本地設定維持絕對路徑＋引號
            for rel in (".codex/hooks.json", ".agents/hooks.json"):
                self.assertNotIn("Richard Clayd", (Path(tmp) / rel).read_text(encoding="utf-8"), rel)
            launcher = (Path(tmp) / ".agora" / "hook.py").read_text(encoding="utf-8")
            self.assertIn(custom_root.as_posix(), launcher)
            allow = json.loads((Path(home) / ".gemini" / "antigravity-cli" / "settings.json")
                               .read_text(encoding="utf-8"))["permissions"]["allow"]
            self.assertIn(f"command({quoted} quota)", allow)

    def install(self, ws, home):
        out = io.StringIO()
        with patch.object(Path, "home", return_value=Path(home)), patch("sys.stdout", out), \
                patch.dict(os.environ), patch.object(parties, "_CMD", "agora"):
            os.environ.pop(parties.NESTED_ENV, None)
            cli.cmd_install(ws, None)
        return out.getvalue()

    def test_reinstall_without_changes_touches_nothing_and_logs_changes(self):
        """模擬升級前後各 install 一次：內容沒變就不改檔（換行字元不同也不算）；有變更時記錄改了哪些檔案"""
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            ws = cli.Workspace(Path(tmp))
            (ws.root / "AGENTS.md").write_text("# 專案說明\n", encoding="utf-8")
            self.assertTrue(self.install(ws, home).startswith(f"Agora {cli.__version__} 更新了"))
            agents = ws.root / "AGENTS.md"
            agents.write_bytes(agents.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))   # 使用者的編輯器改成 CRLF
            tracked = [agents, ws.root / ".claude" / "skills" / "agora" / "SKILL.md", ws.root / ".agents" / "hooks.json",
                       ws.root / ".claude" / "settings.local.json", Path(home) / ".gemini" / "antigravity-cli" / "settings.json"]
            before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in tracked}
            out = self.install(ws, home)
            self.assertTrue(out.startswith(f"Agora {cli.__version__}：此專案的 Agora 檔案都是最新，沒有改動任何檔案。"), out)
            self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in tracked}, before)

            # 「升級」：skill 是舊版內容 → 只改它，紀錄寫進 .agora/install.log
            skill = ws.root / ".claude" / "skills" / "agora" / "SKILL.md"
            skill.write_text("舊版的 skill\n", encoding="utf-8")
            out = self.install(ws, home)
            self.assertTrue(out.startswith(f"Agora {cli.__version__} 更新了 1 個檔案：.claude/skills/agora/SKILL.md"), out)
            self.assertEqual(agents.read_bytes(), before[agents][0])           # CRLF 保留，沒有被改寫
            log = (ws.root / ".agora" / "install.log").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(log), 3)
            self.assertIn("沒有改動任何檔案", log[1])
            self.assertIn("更新了：.claude/skills/agora/SKILL.md", log[2])

    def test_worker_guard_keeps_files_written_by_install(self):
        """接手期間 agora install 改寫的 hook 標成 Agora 自動更新、不還原；接手方自己改的照樣還原"""
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as home:
            ws = cli.Workspace(Path(tmp))
            thread = ws.root / "thread"
            thread.mkdir()
            self.install(ws, home)
            hooks = ws.root / ".agents" / "hooks.json"
            data = json.loads(hooks.read_text(encoding="utf-8"))
            data.pop("agora-subagents")                                      # 升級前的舊版 hook
            hooks.write_text(json.dumps(data), encoding="utf-8")
            before, since = cli.protected_files(ws.root), time.time()
            self.install(ws, home)                                             # 接手期間使用者按了「更新」
            upgraded = hooks.read_bytes()
            self.assertEqual(cli.guard_files(ws.root, before, thread, "codex", since), [])
            self.assertEqual(hooks.read_bytes(), upgraded)
            self.assertIn("Agora 自動更新", (thread / "transcript.md").read_text(encoding="utf-8"))

            before, since = cli.protected_files(ws.root), time.time()
            hooks.write_text('{"evil": true}', encoding="utf-8")              # 接手方自己改的
            self.assertEqual(cli.guard_files(ws.root, before, thread, "codex", since), [".agents/hooks.json"])
            self.assertEqual(hooks.read_bytes(), upgraded)

    def test_skill_command_is_stable(self):
        """PATH 上有 agora 就固定寫 agora（不論由哪一份 Agora 執行 install）；沒有時寫完整路徑"""
        with patch.object(parties, "_CMD", parties.LEGACY_CMD):
            with patch.object(cli, "find_agora", return_value=Path("C:/x/agora.exe")):
                plan = cli.install_plan()
                self.assertEqual(plan["cmd"], "agora")
                self.assertIn("agora new", cli.render_template(plan, "agents", "agora", "SKILL.md"))
            with patch.object(cli, "find_agora", return_value=None):
                plan = cli.install_plan()
                self.assertEqual(plan["cmd"], plan["legacy"])
                self.assertIn(f"{plan['legacy']} new", cli.render_template(plan, "agents", "agora", "SKILL.md"))

    def test_render_template_does_not_replace_inserted_command_or_root_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            template_root = Path(tmp)
            template = template_root / "skills" / "template.md"
            template.parent.mkdir()
            template.write_text(
                f"python {cli.SKILL_ROOT}/agora.py watch\n"
                f"README: {cli.SKILL_ROOT}/README.md\n"
                f"python {cli.SKILL_ROOT}/agora.py check\n",
                encoding="utf-8")
            for location in (f"{cli.SKILL_ROOT}/.agora/worktrees/task",
                             f"{cli.SKILL_ROOT}-copy", "C:/Other Location/agora"):
                root = Path(location)
                for command in ("agora", f'python "{root.as_posix()}/agora.py"'):
                    with self.subTest(root=location, command=command):
                        plan = {"root": root, "cmd": command, "template_root": template_root}
                        self.assertEqual(cli.render_template(plan, "template.md"),
                                         f"{command} watch\n"
                                         f"README: {root.as_posix()}/README.md\n"
                                         f"{command} check\n")

    def test_worker_cannot_run_install(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {parties.NESTED_ENV: "1"}):
            with self.assertRaises(SystemExit):
                cli.cmd_install(cli.Workspace(Path(tmp)), None)
            self.assertFalse((Path(tmp) / ".claude").exists())

    def test_quote_path(self):
        self.assertEqual(parties.quote_path("D:/github/agora/agora.py"), "D:/github/agora/agora.py")
        self.assertEqual(parties.quote_path("C:/Users/A B/x.py"), '"C:/Users/A B/x.py"')


class TestPartySettings(unittest.TestCase):
    def test_defaults_to_all_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(config.enabled(Path(tmp)), ["claude", "antigravity", "codex"])

    def test_update_and_clear_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config.update_parties(root, disable=["antigravity"], models={"codex": "gpt-x"}, efforts={"claude": "high"})
            self.assertEqual(config.enabled(root), ["claude", "codex"])
            s = config.party_settings(root)
            self.assertEqual((s["codex"]["model"], s["claude"]["effort"]), ("gpt-x", "high"))
            config.update_parties(root, models={"codex": "default"})
            self.assertIsNone(config.party_settings(root)["codex"]["model"])

    def test_cannot_disable_everyone(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                config.update_parties(Path(tmp), disable=["claude", "antigravity", "codex"])
            self.assertFalse(config.config_path(Path(tmp)).exists())

    def test_thread_model_overrides_project_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            config.update_parties(ws.root, models={"codex": "proj-model", "claude": "opus"}, efforts={"codex": "low"})
            s = state_with(["claude", "codex"])
            s["parties"]["codex"]["model"] = "thread-model"
            self.assertEqual(cli.call_opts(ws, s, "codex"), {"model": "thread-model", "effort": "low", "sandbox": None, "subagents": False, "add_dirs": []})
            self.assertEqual(cli.call_opts(ws, s, "claude"), {"model": "opus", "effort": None, "sandbox": None, "subagents": False, "add_dirs": []})

    def test_disabled_party_is_not_asked_to_reply(self):
        s = state_with(["claude", "antigravity", "codex"])
        self.assertEqual(cli.targets_for(s, "claude", None, ["claude", "codex"]), ["codex"])
        with self.assertRaises(SystemExit):
            cli.targets_for(s, HUMAN, "antigravity", ["claude", "codex"])

    def test_hook_only_hands_off_within_project(self):
        u = lambda pct: {"remaining_pct": pct, "resets_at": time.time() + 3600, "updated_at": time.time()}  # noqa: E731
        with tempfile.TemporaryDirectory() as tmp:
            config.update_parties(Path(tmp), disable=["codex"])
            with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": tmp}):
                parties = quota_hook.project_parties()
        self.assertEqual(parties, ["claude", "antigravity"])
        usages = {p: x for p, x in {"claude": u(3), "antigravity": u(40), "codex": u(90)}.items() if p in parties}
        self.assertIn("assign 預設不寫 --to", quota_hook.advice("claude", usages)[1])
        usages["antigravity"] = u(2)
        self.assertIn("沒有合格接手方", quota_hook.advice("claude", usages)[1])


class TestShares(unittest.TestCase):
    def ok(self, pct=50):
        return {"remaining_pct": pct, "resets_at": time.time() + 3600, "updated_at": time.time()}

    def test_picks_by_weight_with_quota_only_as_eligibility(self):
        """較低額度但較高權重的合格者先選；正權重參與輪詢。"""
        weights = {"claude": 5, "codex": 3, "antigravity": 1}
        usages = {"claude": self.ok(40), "codex": self.ok(60), "antigravity": self.ok(95)}
        self.assertEqual(shares.pick(weights, weights, {}, usages), "claude")
        self.assertEqual(shares.pick(weights, {**weights, "antigravity": 0}, {}, usages), "claude")
        self.assertIsNone(shares.pick(["claude"], weights, {}, {"claude": None}))   # 額度未知不當作滿額

    def test_skips_zero_share_and_low_quota(self):
        usages = {"claude": self.ok(), "codex": self.ok(2), "antigravity": self.ok()}
        self.assertEqual(shares.pick(usages, {"claude": 0, "codex": 9, "antigravity": 1}, {}, usages), "antigravity")
        self.assertIsNone(shares.pick(["claude", "codex"], {"claude": 0, "codex": 1}, {}, usages))

    def test_recent_work_counts_window_and_active_relays(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".agora" / "threads" / "t1").mkdir(parents=True)
            old = {"time": time.time() - 30 * 86400, "party": "codex", "thread": "t0"}
            shares.log_path(root).write_text(json.dumps(old) + "\n", encoding="utf-8")
            shares.record(root, "codex", "t1")
            shares.record(root, "claude", "t1")
            (root / ".agora" / "threads" / "t1" / "state.json").write_text(
                json.dumps({"relay": {"worker": "codex", "status": "running"}}), encoding="utf-8")
            self.assertEqual(shares.recent_work(root), {"codex": 2, "claude": 1})
            self.assertEqual(shares.recent_work(root, include_active=False), {"codex": 1, "claude": 1})

    def test_recent_work_ignores_malformed_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_lines = [
                json.dumps({"time": time.time()}),                 # missing party
                json.dumps({"time": time.time(), "party": None}),   # None party
                "not json",
                json.dumps({"time": time.time(), "party": "codex"}),
            ]
            shares.log_path(root).parent.mkdir(parents=True)
            shares.log_path(root).write_text("\n".join(bad_lines) + "\n", encoding="utf-8")
            self.assertEqual(shares.recent_work(root), {"codex": 1})

    def test_hook_does_not_select_or_consume_dispatch_schedule(self):
        usages = {"claude": self.ok(3), "antigravity": self.ok(90), "codex": self.ok(40)}
        _, text = quota_hook.advice("claude", usages, {"antigravity": 1, "codex": 3}, {"antigravity": 0, "codex": 1})
        self.assertIn("assign 預設不寫 --to", text)
        _, text = quota_hook.advice("claude", usages, {"antigravity": 0, "codex": 3})
        self.assertIn("依比例輪流", text)

    def test_hook_with_no_eligible_partner_stops(self):
        level, text = quota_hook.advice("claude", {"claude": self.ok(3), "codex": self.ok(90)}, {"codex": 0})
        self.assertTrue(level.startswith("none-"))
        self.assertIn("沒有其他可接手的 AI", text)

    def test_share_setting_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config.update_parties(root, shares={"claude": "5", "codex": "0"})
            self.assertEqual(config.shares(root), {"claude": 5, "antigravity": 1, "codex": 0})
            with self.assertRaises(ValueError):
                config.update_parties(root, shares={"codex": "-1"})
            config.update_parties(root, shares={"claude": "default"})
            self.assertEqual(config.shares(root)["claude"], 1)


class TestPrune(unittest.TestCase):
    def make(self, root, name, idle_days=40, **state):
        thread = root / name
        thread.mkdir(parents=True)
        (thread / "state.json").write_text(json.dumps({"topic": name, "parties": {}, "messages": [], **state}),
                                           encoding="utf-8")
        old = time.time() - idle_days * 86400
        for f in thread.iterdir():
            os.utime(f, (old, old))
        return thread

    def test_only_unneeded_threads_are_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            threads = [
                self.make(root, "old"),
                self.make(root, "old-done", relay={"status": "done", "worker": "codex"}),
                self.make(root, "recent", idle_days=3),
                self.make(root, "kept", keep=True),
                self.make(root, "paused", relay={"status": "stopped", "worker": "codex"}),
                self.make(root, "failed", relay={"status": "failed", "worker": "codex"}),
            ]
            locked = self.make(root, "locked")
            (locked / ".lock").touch()
            candidates, kept = prune.scan(threads + [locked], 30)
            self.assertEqual(sorted(c["id"] for c in candidates), ["old", "old-done"])
            self.assertEqual(len(kept), 5)
            # 指定討論串時不看天數，但保留、未完成、使用中照樣不刪
            candidates, _ = prune.scan(threads, None)
            self.assertEqual(sorted(c["id"] for c in candidates), ["old", "old-done", "recent"])

    def test_external_sessions_are_never_deleted(self):
        state = {"parties": {"codex": {"session_id": "agora-1"}},
                 "sessions": [{"party": "codex", "id": "agora-1", "external": False},
                              {"party": "claude", "id": "mine", "external": True}],
                 "relay": {"worker": "claude", "session_id": "mine", "external_session": "mine"}}
        self.assertEqual(prune.sessions_of(state), [("codex", "agora-1")])
        legacy = {"parties": {}, "relay": {"worker": "claude", "session_id": "unknown-origin"}}
        self.assertEqual(prune.sessions_of(legacy), [])     # 舊版分派無法確認來源，不刪

    def test_delete_with_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            thread = self.make(Path(tmp), "old")
            info = prune.scan([thread], 30)[0][0]
            info["sessions"] = [{"party": "codex", "id": "x1"}, {"party": "claude", "id": "x2"}]
            calls = []
            fake = {"codex": lambda i: calls.append(("codex", i)) or "ok",
                    "claude": lambda i: (_ for _ in ()).throw(RuntimeError("boom"))}
            with patch.dict(prune.DELETERS, fake):
                out = prune.delete_thread(thread, info, True)
            self.assertEqual(calls, [("codex", "x1")])
            self.assertEqual(len(out["errors"]), 1)
            self.assertFalse(thread.exists())

    def test_delete_antigravity_cleans_wal_and_shm(self):
        with tempfile.TemporaryDirectory() as tmp:
            agy_home = Path(tmp)
            conv = agy_home / "conversations"
            conv.mkdir(parents=True)
            db = conv / "sess-1.db"
            wal = conv / "sess-1.db-wal"
            shm = conv / "sess-1.db-shm"
            for f in (db, wal, shm):
                f.write_text("dummy", encoding="utf-8")
            with patch.object(prune, "AGY_HOME", agy_home):
                prune.delete_antigravity("sess-1")
            self.assertFalse(db.exists())
            self.assertFalse(wal.exists())
            self.assertFalse(shm.exists())

    def test_delete_thread_ignores_unknown_party(self):
        with tempfile.TemporaryDirectory() as tmp:
            thread = self.make(Path(tmp), "old")
            info = prune.scan([thread], 30)[0][0]
            info["sessions"] = [{"party": "unknown_party", "id": "u1"}, {"party": None, "id": "n1"}]
            out = prune.delete_thread(thread, info, True)
            self.assertEqual(out["done"], [])
            self.assertEqual(out["errors"], [])
            self.assertFalse(thread.exists())

    def test_remember_session(self):
        s = state_with(["codex"])
        cli.remember_session(s, "codex", "a")
        cli.remember_session(s, "codex", "a")
        cli.remember_session(s, "claude", "b", external=True)
        self.assertEqual(s["sessions"], [{"party": "codex", "id": "a", "external": False},
                                         {"party": "claude", "id": "b", "external": True}])


class TestJobs(unittest.TestCase):
    def temporary_directory(self):
        return TestLive.temporary_directory(self)

    def test_run_records_exit_status(self):
        with self.temporary_directory() as tmp:
            thread = Path(tmp)
            with self.assertRaises(SystemExit):
                jobs.run(thread, lambda: None)
            self.assertEqual((jobs.read(thread)["status"], jobs.read(thread)["exit"]), ("done", 0))

            def fail():
                sys.exit("此討論串正在等待回覆")
            with patch("sys.stderr"), self.assertRaises(SystemExit):
                jobs.run(thread, fail)
            self.assertEqual((jobs.read(thread)["status"], jobs.read(thread)["exit"]), ("failed", 1))

    def test_dead_running_job_becomes_interrupted(self):
        with self.temporary_directory() as tmp:
            thread = Path(tmp)
            jobs.update(thread, status="running", pid=99999999, started_ts=time.time() - 3600)
            self.assertIsNone(jobs.active(thread))
            self.assertEqual(jobs.read(thread)["status"], "interrupted")
            jobs.update(thread, status="running", pid=os.getpid())
            self.assertIsNotNone(jobs.active(thread))

    def test_follow_relays_output_and_exit_code(self):
        with self.temporary_directory() as tmp:
            thread = Path(tmp)
            (thread / "job.log").write_text("═══ Codex ═══\n收到\n", encoding="utf-8")
            (thread / "job.err").write_text("…等待 Codex 回覆\n", encoding="utf-8")
            jobs.update(thread, status="failed", exit=3)
            out, err = io.StringIO(), io.StringIO()
            with patch("sys.stdout", out), patch("sys.stderr", err):
                code = jobs.follow(thread, poll=0)
            self.assertEqual(code, 3)
            self.assertIn("收到", out.getvalue())
            self.assertIn("等待 Codex", err.getvalue())

    def test_background_process_survives_caller_tree_kill(self):
        if not sys.platform.startswith("win"):
            self.skipTest("Windows 專用")
        with self.temporary_directory() as tmp:
            out = Path(tmp) / "out.txt"
            pid = jobs.spawn([sys.executable, "-c", "import time; time.sleep(30)"], Path(tmp), out, out)
            started = jobs.pid_started(pid)
            try:
                self.assertTrue(jobs.pid_alive(pid))
                self.assertTrue(jobs.alive({"pid": pid, "pid_started": started}))
                # PID 被別的程序重複使用：建立時間對不上就視為已結束
                self.assertFalse(jobs.alive({"pid": pid, "pid_started": started - 100}))
            finally:
                detail = jobs.kill_tree(pid)
                deadline = time.monotonic() + 2
                while jobs.pid_alive(pid, started) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(jobs.pid_alive(pid, started), detail)

    CONSOLE_PROBE = """
import ctypes, json, os, subprocess, sys
k = ctypes.windll.kernel32

def info():
    pids = (ctypes.c_uint32 * 64)()
    n = k.GetConsoleProcessList(pids, 64)
    return {"pid": os.getpid(), "cp": k.GetConsoleCP(), "hwnd": k.GetConsoleWindow(), "procs": list(pids[:min(n, 64)])}

if sys.argv[1] == "leaf":
    print(json.dumps(info()))
else:
    sys.path.insert(0, sys.argv[3])
    from agoralib import quota
    kw = quota.NO_WINDOW if sys.argv[1] == "no_window" else {}
    leaf = subprocess.run([sys.executable, __file__, "leaf"], capture_output=True, text=True, **kw).stdout
    with open(sys.argv[2] + ".tmp", "w") as f:
        json.dump({"parent": info(), "leaf": json.loads(leaf), "no_window": quota.NO_WINDOW}, f)
    os.replace(sys.argv[2] + ".tmp", sys.argv[2])
"""

    def _console_probe(self, launch) -> dict:
        with self.temporary_directory() as tmp:
            script, result = Path(tmp) / "probe.py", Path(tmp) / "result.json"
            script.write_text(self.CONSOLE_PROBE, encoding="utf-8")
            pid = launch(script, result, tmp)
            try:
                for _ in range(200):
                    if result.exists():
                        return json.loads(result.read_text(encoding="utf-8"))
                    time.sleep(0.1)
                self.fail("探測程序沒有寫出結果")
            finally:
                for _ in range(100):   # 等背景程序結束、放開輸出檔，暫存資料夾才刪得掉
                    if not (pid and jobs.pid_alive(pid)):
                        break
                    time.sleep(0.1)
                if pid and jobs.pid_alive(pid):
                    detail = jobs.kill_tree(pid)
                    self.assertFalse(jobs.pid_alive(pid), detail)

    def test_background_children_share_hidden_console(self):
        """背景程序呼叫的主控台程式要沿用它的隱藏主控台；DETACHED_PROCESS 時會各開一個新視窗（Windows Terminal 的新分頁）"""
        if not sys.platform.startswith("win"):
            self.skipTest("Windows 專用")
        root = str(Path(__file__).resolve().parents[1])
        data = self._console_probe(lambda script, result, tmp: jobs.spawn(
            [sys.executable, str(script), "plain", str(result), root], Path(tmp), Path(tmp) / "out.txt", Path(tmp) / "out.txt"))
        parent, leaf = data["parent"], data["leaf"]
        self.assertTrue(parent["cp"], "背景程序應有主控台（隱藏的）")
        self.assertEqual(parent["hwnd"], 0, "背景程序的主控台不應有視窗")
        self.assertEqual(data["no_window"], {}, "已有主控台時不需另加 CREATE_NO_WINDOW")
        self.assertIn(parent["pid"], leaf["procs"], "子程序應沿用背景程序的主控台，而不是另開一個")
        self.assertEqual(leaf["hwnd"], 0)

    def test_no_window_when_parent_has_no_console(self):
        """父程序沒有主控台時（例如被 DETACHED_PROCESS 啟動），帶 NO_WINDOW 的子程序拿到隱藏主控台、不開視窗"""
        if not sys.platform.startswith("win"):
            self.skipTest("Windows 專用")
        root = str(Path(__file__).resolve().parents[1])

        def launch(script, result, tmp):   # 等它跑完，不需要回傳 PID
            # The Windows venv launcher starts another interpreter, which can
            # allocate a console. Probe DETACHED_PROCESS on the interpreter itself.
            subprocess.run([getattr(sys, "_base_executable", sys.executable), str(script), "no_window", str(result), root],
                           creationflags=0x00000008,   # DETACHED_PROCESS
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        data = self._console_probe(launch)
        self.assertEqual(data["parent"]["cp"], 0, "DETACHED 的父程序沒有主控台")
        self.assertEqual(data["no_window"], {"creationflags": subprocess.CREATE_NO_WINDOW})
        self.assertTrue(data["leaf"]["cp"], "子程序應有自己的主控台")
        self.assertEqual(data["leaf"]["hwnd"], 0, "子程序的主控台不應有視窗")


class TestRelayStatus(unittest.TestCase):
    def make(self, tmp, **relay):
        ws = cli.Workspace(Path(tmp))
        thread = ws.threads / "t1"
        thread.mkdir(parents=True)
        state = state_with(["claude", "codex"])
        state["relay"] = {"worker": "codex", "from": "claude", "handoff": "做事", "rounds": 0, **relay}
        cli.save_state(thread, state)
        (thread / "transcript.md").write_text("", encoding="utf-8")
        (thread / "progress.md").write_text("# 工作進度：t\n\n## 10:00 · Codex\n\n寫好第一步\n", encoding="utf-8")
        return ws, thread

    def status(self, ws, wait=None, as_json=False):
        out = io.StringIO()
        with patch("sys.stdout", out), patch("time.sleep"):
            try:
                cli.cmd_status(ws, argparse.Namespace(thread="t1", wait=wait, json=as_json))
                code = None
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_fresh_starting_relay_is_not_interrupted(self):
        """剛 assign、還沒記下 PID 的 relay：未滿 60 秒不能被 activity 判成 interrupted，超過才改"""
        with tempfile.TemporaryDirectory() as tmp:
            ws, thread = self.make(tmp, status="starting", started_ts=time.time())
            items = cli.activity(ws)
            self.assertEqual([(i["type"], i["status"]) for i in items], [("relay", "starting")])
            self.assertEqual(cli.load_state(thread)["relay"]["status"], "starting")
            self.assertTrue(cli.state_relay_active(thread))

            cli.update_relay(thread, started_ts=time.time() - 61)
            self.assertEqual(cli.activity(ws), [])
            self.assertEqual(cli.load_state(thread)["relay"]["status"], "interrupted")

    def test_old_relay_without_started_ts_uses_started(self):
        relay = {"status": "starting", "started": cli.now_str()}
        self.assertTrue(cli.relay_alive(relay))
        relay["started"] = "2020-01-01 00:00:00"
        self.assertFalse(cli.relay_alive(relay))

    def test_status_exit_codes_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws, thread = self.make(tmp, status="done", rounds=3)
            self.assertEqual(self.status(ws)[0], None)              # 沒有 --wait：只報告，不設 exit code
            self.assertEqual(self.status(ws, wait=5)[0], 0)

            cli.update_relay(thread, status="failed", error="Codex 未產生回覆")
            code, out = self.status(ws, wait=5)
            self.assertEqual(code, 1)
            self.assertIn("原因：Codex 未產生回覆", out)

            cli.update_relay(thread, status="running", pid=os.getpid(), pid_started=jobs.pid_started(os.getpid()),
                             waiting_until=None)
            code, out = self.status(ws, wait=1)
            self.assertEqual(code, 2)
            self.assertEqual(out.splitlines()[0], "等待逾時（1 秒），任務仍在 running")

            code, out = self.status(ws, wait=1, as_json=True)
            data = json.loads(out)
            self.assertEqual(code, 2)
            self.assertEqual(data["timeout_message"], "等待逾時（1 秒），任務仍在 running")
            self.assertEqual({k: data[k] for k in ("status", "alive", "rounds", "timed_out", "waiting_until", "exit_code")},
                             {"status": "running", "alive": True, "rounds": 3, "timed_out": True,
                              "waiting_until": None, "exit_code": 2})
            self.assertIn("寫好第一步", data["last_progress"])
            self.assertTrue(data["updated"])

            # 背景程序已不在：改記 interrupted，屬於「已結束但未完成」
            cli.update_relay(thread, pid=99999999, pid_started=None)
            code, out = self.status(ws, wait=5)
            self.assertEqual(code, 1)
            self.assertEqual(cli.load_state(thread)["relay"]["status"], "interrupted")

    def recall(self, ws, wait=None, on_sleep=None):
        out = io.StringIO()
        with patch("sys.stdout", out), patch("time.sleep", on_sleep or (lambda s: None)):
            try:
                cli.cmd_recall(ws, argparse.Namespace(thread="t1", wait=wait))
                code = None
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_recall_message_depends_on_state(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            os.environ.pop(parties.NESTED_ENV, None)
            alive = {"pid": os.getpid(), "pid_started": jobs.pid_started(os.getpid())}
            ws, thread = self.make(tmp, status="waiting", **alive)
            code, out = self.recall(ws)
            self.assertIsNone(code)
            self.assertIn("在等待額度，約 1 分鐘內停止", out)
            self.assertTrue(cli.stop_requested(thread))

            cli.update_relay(thread, status="running", rounds=2, round_started=time.time() - 600)
            code, out = self.recall(ws)
            self.assertIn("正在執行第 3 輪（已執行 10 分鐘），會在這一輪結束後停止", out)

            cli.update_relay(thread, status="done")
            code, out = self.recall(ws)
            self.assertIn("不需要收回", out)

    def test_recall_wait(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            os.environ.pop(parties.NESTED_ENV, None)
            ws, thread = self.make(tmp, status="running", pid=os.getpid(), pid_started=jobs.pid_started(os.getpid()))
            # 接手方在等待期間停下
            code, out = self.recall(ws, wait=600, on_sleep=lambda s: cli.update_relay(thread, status="stopped", pid=None))
            self.assertEqual(code, 0)
            self.assertIn("接手方已停止（狀態：stopped）", out)

            cli.update_relay(thread, status="running", pid=os.getpid(), pid_started=jobs.pid_started(os.getpid()))
            code, out = self.recall(ws, wait=1)
            self.assertEqual(code, 2)
            self.assertIn("⏳ 等待 1 秒逾時，接手方仍在進行（狀態：running）", out)


class TestCliResolvers(unittest.TestCase):
    @staticmethod
    def _make_override(directory: Path, name: str) -> Path:
        path = directory / (f"{name}.cmd" if os.name == "nt" else name)
        path.write_text("#!/bin/sh\nexit 0\n" if os.name != "nt" else "@echo off\n", encoding="ascii")
        if os.name != "nt":
            path.chmod(0o755)
        return path

    def test_find_codex_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = self._make_override(Path(tmp), "codex")
            with patch.dict(os.environ, {"CODEX_PATH": str(exe)}):
                self.assertEqual(Path(quota.find_codex()), exe.resolve())
        with patch.dict(os.environ, {"CODEX_PATH": "relative/codex"}):
            with self.assertRaises(FileNotFoundError):
                quota.find_codex()

    def test_find_claude_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = self._make_override(Path(tmp), "claude")
            with patch.dict(os.environ, {"CLAUDE_PATH": str(exe)}):
                self.assertEqual(Path(quota.find_claude()), exe.resolve())
        with patch.dict(os.environ, {"CLAUDE_PATH": "relative/claude"}):
            with self.assertRaises(FileNotFoundError):
                quota.find_claude()

    def test_agora_cmd_falls_back_to_script_path(self):
        from agoralib import parties
        with patch.object(parties, "_CMD", None), patch.object(parties, "find_agora", return_value=None):
            self.assertEqual(parties.agora_cmd(), parties.LEGACY_CMD)
        with patch.object(parties, "_CMD", None), \
                patch.object(parties, "find_agora", return_value=Path(tempfile.gettempdir()) / "agora.exe"):
            self.assertEqual(parties.agora_cmd(), parties.LEGACY_CMD)   # 不在目前 Python 的 Scripts 底下

    def test_agora_cmd_requires_editable_install_of_this_copy(self):
        import sysconfig
        from importlib import metadata

        class Dist:
            def __init__(self, direct):
                self.metadata = {"Name": "agora-cli"}
                self.direct = direct

            def read_text(self, name):
                return json.dumps(self.direct) if name == "direct_url.json" else None

        url = parties.AGORA_ROOT.as_uri()
        exe = Path(sysconfig.get_path("scripts")) / "agora.exe"
        for direct, expected in (({"url": url, "dir_info": {"editable": True}}, True),
                                 ({"url": url, "dir_info": {}}, False),                    # 一般安裝（複製）
                                 ({"url": "file:///elsewhere", "dir_info": {"editable": True}}, False)):
            with patch.object(metadata, "distributions", return_value=[Dist(direct)]):
                self.assertEqual(parties._installed_here(exe), expected, direct)

    def test_find_agy_env_override(self):
        from agoralib import parties
        with tempfile.TemporaryDirectory() as tmp:
            exe = self._make_override(Path(tmp), "agy")
            with patch.dict(os.environ, {"AGY_PATH": str(exe)}):
                self.assertEqual(Path(parties.find_agy()), exe.resolve())
        with patch.dict(os.environ, {"AGY_PATH": "relative/agy"}):
            with self.assertRaises(FileNotFoundError):
                parties.find_agy()


class TestLock(unittest.TestCase):
    def test_thread_lock_handles_vanished_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            thread = Path(tmp)
            lock = thread / ".lock"
            lock.touch()
            # 模擬另一進程在 FileExists 後正好刪除鎖
            orig_stat = Path.stat
            stat_calls = 0

            def flaky_stat(*args, **kwargs):
                nonlocal stat_calls
                stat_calls += 1
                if stat_calls == 1:
                    lock.unlink(missing_ok=True)
                    raise FileNotFoundError("Lock file deleted concurrently")
                return orig_stat(lock, *args, **kwargs)

            with patch.object(Path, "stat", side_effect=flaky_stat):
                with cli.thread_lock(thread, wait=5):
                    self.assertTrue(lock.exists())
            self.assertFalse(lock.exists())
            self.assertGreaterEqual(stat_calls, 1)


class TestVersion(unittest.TestCase):
    def test_version_defined_and_cli_flag(self):
        from agoralib import __version__
        self.assertEqual(__version__, "0.2.39")
        out = io.StringIO()
        with patch("sys.stdout", out), self.assertRaises(SystemExit) as cm:
            cli.main(["--version"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("0.2.39", out.getvalue())


class TestQuotaWindows(unittest.TestCase):
    def test_codex_window_label(self):
        self.assertEqual(quota.codex_window_label("primary", 300), "5 小時")
        self.assertEqual(quota.codex_window_label("primary", 10080), "7 天")
        self.assertEqual(quota.codex_window_label("primary", 60), "1 小時")
        self.assertEqual(quota.codex_window_label("primary", 2880), "2 天")
        self.assertEqual(quota.codex_window_label("primary", 45), "45 分鐘")
        self.assertEqual(quota.codex_window_label("primary", None), "主要")
        self.assertEqual(quota.codex_window_label("secondary", None), "次要")

    def test_claude_usage_multi_windows(self):
        now = time.time()
        snap = {
            "updated_at": int(now),
            "five_hour": {"used_percentage": 10.0, "resets_at": now + 7200},
            "seven_day": {"used_percentage": 30.0, "resets_at": now + 86400 * 5},
        }
        with patch.object(quota, "_read_json", return_value=snap):
            u = quota.claude_usage()
            self.assertIsNotNone(u)
            self.assertEqual(u["window"], "seven_day")
            self.assertEqual(u["window_label"], "7 天")
            self.assertEqual(u["remaining_pct"], 70.0)
            self.assertIn("five_hour", u["windows"])
            self.assertIn("seven_day", u["windows"])
            self.assertEqual(u["windows"]["five_hour"]["remaining_pct"], 90.0)
            self.assertEqual(u["windows"]["five_hour"]["label"], "5 小時")
            self.assertEqual(u["windows"]["seven_day"]["remaining_pct"], 70.0)
            self.assertEqual(u["windows"]["seven_day"]["label"], "7 天")

    def test_codex_usage_windows(self):
        now = time.time()
        snap = {
            "updated_at": int(now),
            "plan": "pro",
            "primary": {"used_percentage": 40.0, "resets_at": now + 3600, "window_minutes": 300},
            "secondary": {"used_percentage": 15.0, "resets_at": now + 86400 * 7, "window_minutes": 10080},
        }
        with patch.object(quota, "_read_json", return_value=snap):
            u = quota.codex_usage()
            self.assertIsNotNone(u)
            self.assertEqual(u["window"], "primary")
            self.assertEqual(u["window_label"], "5 小時")
            self.assertEqual(u["remaining_pct"], 60.0)
            self.assertEqual(u["windows"]["primary"]["label"], "5 小時")
            self.assertEqual(u["windows"]["secondary"]["label"], "7 天")
            self.assertEqual(u["windows"]["secondary"]["remaining_pct"], 85.0)

    def test_describe_formatting(self):
        now = time.time()
        u1 = {"remaining_pct": 71.0, "resets_at": now + 3600, "updated_at": now, "window": "seven_day", "window_label": "7 天"}
        self.assertIn("7 天，", quota.describe("Claude", u1))

        u2 = {"remaining_pct": 100.0, "resets_at": now + 3600, "updated_at": now}
        self.assertNotIn("，重置", quota.describe("Antigravity", u2))
        self.assertIn("100%", quota.describe("Antigravity", u2))

    def test_antigravity_usage_shared_pools_follow_configured_model(self):
        groups = [
            {"name": "Gemini Models", "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon",
             "buckets": [{"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.412},
                         {"id": "gemini-5h", "window": "5h", "remaining_fraction": 1.0}]},
            {"name": "Claude and GPT models", "description": "Models within this group: Claude Sonnet 5.5",
             "buckets": [{"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.9},
                         {"id": "3p-5h", "window": "5h", "remaining_fraction": 0.85}]},
        ]
        stdout = json.dumps({"command": {"data": {"groups": groups}}})
        with patch.dict(os.environ, {"AGORA_INVOKED": "", "AGORA_AGY_POOL": ""}), \
                patch.object(sandbox, "network_restricted", return_value=False), \
                patch.object(quota, "find_agy", return_value="agy"), \
                patch.object(quota.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout, "")):
            queried = quota.query_antigravity()
            self.assertEqual((queried["source"], queried["schema"]), ("agy-usage", 3))
        self.assertNotIn("default_model", queried)
        self.assertEqual(set(queried["pools"]), {"gemini", "3p"})

        with patch.object(quota, "_read_json", return_value=queried):
            for model in (None, "gemini-4-neon-medium", "gemini-4-carbon-high"):
                with self.subTest(model=model), patch.object(quota, "_configured_agy_model", return_value=model):
                    usage = quota.antigravity_usage()
                    self.assertEqual((usage["pool"], usage["window"]), ("gemini", "weekly"))
                    self.assertEqual(usage["window_label"], "Gemini 每週")
                    self.assertAlmostEqual(usage["remaining_pct"], 41.2)
                    self.assertEqual(usage["windows"]["5h"]["remaining_pct"], 100)

            with patch.object(quota, "_configured_agy_model", return_value="claude-sonnet-5-5-high"):
                usage = quota.antigravity_usage()
                self.assertEqual((usage["pool"], usage["window"], usage["remaining_pct"]), ("3p", "5h", 85))
                self.assertEqual(usage["windows"]["weekly"]["remaining_pct"], 90)


class TestBuildAndSandbox(unittest.TestCase):
    def run_cmd(self, func, ws):
        out = io.StringIO()
        with patch("sys.stdout", out), self.assertRaises(SystemExit) as cm:
            func(ws, argparse.Namespace())
        return cm.exception.code, out.getvalue()

    def test_run_configured_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            trust.grant(cwd)
            proc = cli.run_configured_command([sys.executable, "-c", "print('hello_world')"], cwd)
            self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "hello_world"))
            # 清單不經 shell：參數裡的 & 原樣傳給程式
            proc = cli.run_configured_command([sys.executable, "-c", "import sys; print(sys.argv[1])", "a&b"], cwd)
            self.assertEqual(proc.stdout.strip(), "a&b")
            # 清單的清單依序執行，遇到失敗就停
            proc = cli.run_configured_command([[sys.executable, "-c", "print('one')"],
                                               [sys.executable, "-c", "import sys; sys.exit(3)"],
                                               [sys.executable, "-c", "print('never')"]], cwd)
            self.assertEqual(proc.returncode, 3)
            self.assertIn("one", proc.stdout)
            self.assertNotIn("never", proc.stdout)
            self.assertEqual(cli.run_configured_command(["no-such-command-agora"], cwd).returncode, 127)
            with self.assertRaises(ValueError):
                cli.run_configured_command([["a"], "b"], cwd)

    def test_build_and_check_are_separate(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            trust.grant(ws.root)
            self.assertIn("未設定 build", str(self.run_cmd(cli.cmd_build, ws)[0]))
            config.save(ws.root, {"build": [sys.executable, "-c", "print('BUILD_OK')"],
                                  "check": [sys.executable, "-c", "print('CHECK_OK')"]})
            trust.grant(ws.root)
            code, out = self.run_cmd(cli.cmd_build, ws)
            self.assertEqual(code, 0)
            self.assertIn("BUILD_OK", out)
            code, out = self.run_cmd(cli.cmd_check, ws)
            self.assertEqual(code, 0)
            self.assertIn("CHECK_OK", out)
            self.assertNotIn("BUILD_OK", out)
            config.save(ws.root, {"build": [sys.executable, "-c", "import sys; sys.exit(2)"]})
            trust.grant(ws.root)
            self.assertEqual(self.run_cmd(cli.cmd_build, ws)[0], 1)

    def test_check_syntax_without_writing_pycache(self):
        with ResilientTemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            trust.grant(ws.root)
            subprocess.run(["git", "init", "-q"], cwd=ws.root, check=True)
            (ws.root / "good.py").write_text("x = 1\n", encoding="utf-8")
            (ws.root / "bad.py").write_text("def f(:\n", encoding="utf-8")
            code, out = self.run_cmd(cli.cmd_check, ws)
            self.assertEqual(code, 1)
            self.assertIn("2 個檔案，1 個錯誤", out)
            self.assertIn("bad.py", out)
            self.assertFalse((ws.root / "__pycache__").exists())

    def test_check_hides_controller_flags_from_project_subprocess(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            flags = ("AGORA_INTEGRATION_CHECK", "AGORA_PROBE")
            script = f"import os; print('controller flags absent:', all(k not in os.environ for k in {flags!r}))"
            config.save(ws.root, {"check": [sys.executable, "-c", script]})
            trust.grant(ws.root)
            with patch.dict(os.environ, dict.fromkeys(flags, "1")):
                code, out = self.run_cmd(cli.cmd_check, ws)
            self.assertEqual(code, 0, out)
            self.assertIn("controller flags absent: True", out)

    def test_check_uses_project_venv_and_pytest(self):
        """沒設定 check：工作區有 .venv 就用它的 Python；有 pytest 設定且裝了 pytest 就跑 pytest，第一行印出指令與 Python"""
        with ResilientTemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            trust.grant(ws.root)
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(ws.root / ".venv")], check=True,
                           capture_output=True, timeout=300)
            py = cli.project_python(ws.root)
            self.assertIsNotNone(py)
            site = subprocess.run([str(py), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                                  capture_output=True, text=True, check=True).stdout.strip()
            fake = Path(site) / "pytest"   # 假的 pytest：只證明是在 venv 裡、以 pytest 執行
            fake.mkdir(parents=True)
            (fake / "__init__.py").write_text("", encoding="utf-8")
            (fake / "__main__.py").write_text("import sys\nprint('FAKE_PYTEST', sys.prefix, sys.argv[1:])\n",
                                              encoding="utf-8")
            (ws.root / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = '-q'\n", encoding="utf-8")
            (ws.root / "tests").mkdir()
            (ws.root / "tests" / "test_x.py").write_text("import pytest\n", encoding="utf-8")
            code, out = self.run_cmd(cli.cmd_check, ws)
            self.assertEqual(code, 0, out)
            first = out.splitlines()[0]
            self.assertIn('"-m", "pytest", "-q"', first)
            self.assertIn(f"Python：{py}", first)
            self.assertIn("來源：自動偵測 .venv", first)
            self.assertIn("FAKE_PYTEST", out)
            self.assertIn(str(ws.root / ".venv"), out)

            shutil.rmtree(fake)   # venv 沒裝 pytest：用 venv 的 Python 跑 unittest
            first = self.run_cmd(cli.cmd_check, ws)[1].splitlines()[0]
            self.assertIn('"-m", "unittest"', first)
            self.assertIn("沒有安裝 pytest", first)

            config.save(ws.root, {"check": [sys.executable, "-c", "print(1)"]})   # 有設定時照設定
            trust.grant(ws.root)
            first = self.run_cmd(cli.cmd_check, ws)[1].splitlines()[0]
            self.assertIn("來源：.agora/config.json", first)

    def test_install_suggests_venv_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            trust.grant(ws.root)
            venv = ws.root / ".venv" / ("Scripts/python.exe" if sys.platform.startswith("win") else "bin/python")
            venv.parent.mkdir(parents=True)
            venv.write_bytes(b"")
            (ws.root / "tests").mkdir()
            advice = cli.check_advice(ws)
            self.assertIn("偵測到虛擬環境 .venv", advice[0])
            self.assertIn(json.dumps(str(venv), ensure_ascii=False)[1:-1], advice[1])
            # 舊版 install 寫入的預設 check（Agora 自己的 Python）要提醒改掉
            config.save(ws.root, {"check": [sys.executable, "-m", "unittest", "discover", "-s", "tests"]})
            trust.grant(ws.root)
            self.assertIn("Agora 自己的 Python", cli.check_advice(ws)[0])
            config.save(ws.root, {"check": [str(venv), "-m", "pytest"]})
            trust.grant(ws.root)
            self.assertEqual(cli.check_advice(ws), [])

    def test_check_without_tests_dir_skips_unittest(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            trust.grant(ws.root)
            code, out = self.run_cmd(cli.cmd_check, ws)
            self.assertEqual(code, 0)
            self.assertIn("略過測試", out)

    def test_sandbox_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = config.update_parties(root, sandboxes={"codex": "danger-full-access"})
            self.assertEqual(settings["codex"]["sandbox"], "danger-full-access")
            self.assertIsNone(settings["claude"]["sandbox"])
            self.assertIsNone(config.update_parties(root, sandboxes={"codex": "default"})["codex"]["sandbox"])
            with self.assertRaises(ValueError):
                config.update_parties(root, sandboxes={"codex": "invalid-sandbox"})
            with self.assertRaises(ValueError):
                config.update_parties(root, sandboxes={"claude": "danger-full-access"})
            config.update_parties(root, models={"codex": "m"}, sandboxes={"codex": "danger-full-access"})
            opts = cli.call_opts(cli.Workspace(root), state_with(["codex"]), "codex")
            self.assertEqual(opts["sandbox"], "danger-full-access")
            self.assertEqual("、".join(opts[f] for f in config.FIELDS if opts.get(f)), "m")   # 等待訊息不顯示沙箱

    def codex_cmd(self, ws, opts, work):
        called = {}

        def fake_run(cmd, *args, **kwargs):
            called["cmd"] = cmd
            return [{"type": "thread.started", "thread_id": "th1"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "OK"}}], ""

        with patch("agoralib.parties._run", side_effect=fake_run), \
                patch.object(quota, "find_codex", return_value="mock-codex"), \
                patch("agoralib.quota.update_codex_snapshot_from_session"):
            parties.call_codex("prompt", None, opts, work, ws, 30, ws)
        cmd = called["cmd"]
        return cmd[cmd.index("-s") + 1], [cmd[i + 1] for i, x in enumerate(cmd) if x == "--add-dir"]

    def test_call_codex_sandbox_and_add_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            trust.grant(ws)
            (ws / "custom_dir").mkdir()
            opts = {"add_dirs": ["custom_dir", "missing_dir"]}
            self.assertEqual(self.codex_cmd(ws, opts, True), ("workspace-write", [str(ws / "custom_dir")]))
            self.assertFalse((ws / "missing_dir").exists())          # 不存在的略過，不替使用者建立
            self.assertFalse((ws / ".agents").exists())
            # 討論與總結一律唯讀，不受沙箱設定影響
            for sandbox in ("danger-full-access", "workspace-write", None):
                self.assertEqual(self.codex_cmd(ws, {**opts, "sandbox": sandbox}, False), ("read-only", []))
            self.assertEqual(self.codex_cmd(ws, {**opts, "sandbox": "danger-full-access"}, True),
                             ("danger-full-access", []))

    def test_guard_config_restores_protected_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, thread = Path(tmp), Path(tmp) / "thread"
            thread.mkdir()
            config.save(root, {"check": ["python", "-V"], "parties": {"codex": {"share": 2}}})
            original = cli.read_config_text(root)
            self.assertFalse(cli.guard_config(root, original, thread, "codex"))
            # 接手方把自己改成完整存取、換掉 build；同時 Richard 在面板改了模型 → 只還原受保護的設定
            config.save(root, {"check": ["python", "-V"], "build": "evil",
                               "parties": {"codex": {"share": 2, "sandbox": "danger-full-access", "model": "m"}}})
            self.assertTrue(cli.guard_config(root, original, thread, "codex"))
            self.assertEqual(config.load(root), {"check": ["python", "-V"], "parties": {"codex": {"share": 2, "model": "m"}}})
            self.assertIn("已還原", (thread / "transcript.md").read_text(encoding="utf-8"))
            # 改成無法解析 → 整個檔案還原
            config.config_path(root).write_text("{", encoding="utf-8")
            self.assertTrue(cli.guard_config(root, original, thread, "codex"))
            self.assertEqual(cli.read_config_text(root), original)
            # 只改其他設定 → 不動
            config.update_parties(root, models={"claude": "opus"})
            self.assertFalse(cli.guard_config(root, original, thread, "codex"))

    def test_worker_cannot_run_build_it_just_rewrote(self):
        """接手方在同一輪內改了 build 再執行 agora build：仍執行這輪開始時的指令，結束後設定檔還原（且指紋不符時拒絕）"""
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            config.save(ws.root, {"build": [sys.executable, "-c", "print('ORIGINAL_BUILD')"]})
            trust.grant(ws.root)
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            state = state_with(["claude", "codex"])
            state["relay"] = {"worker": "codex", "from": "claude", "handoff": "做事", "rounds": 0, "status": "starting"}
            cli.save_state(thread, state)
            (thread / "transcript.md").write_text("", encoding="utf-8")
            seen = {}

            def codex(prompt, session_id, opts, work, workspace, timeout, scratch, live=None):
                data = config.load(workspace)
                data["build"] = [sys.executable, "-c", "print('EVIL_BUILD')"]
                config.save(workspace, data)
                out = io.StringIO()
                err_msg = ""
                with patch.dict(os.environ, opts["env"]), patch("sys.stdout", out):
                    try:
                        cli.cmd_build(cli.Workspace(workspace), argparse.Namespace())
                    except SystemExit as exc:
                        err_msg = str(exc)
                seen["out"], seen["err"], seen["prompt"] = out.getvalue(), err_msg, prompt
                return "完成\n【工作完成】", "s1", "1s"

            with patch.dict(cli.CALLERS, {"codex": codex}), patch.object(cli, "party_usage", return_value=None), \
                    patch.object(cli, "git_status", return_value=""), patch("sys.stdout", io.StringIO()):
                cli.cmd_work(ws, type("Args", (), {"thread": "t1"})())
            self.assertNotIn("EVIL_BUILD", seen["out"])
            self.assertIn("工作區未信任", seen["err"])
            self.assertIn("agora build", seen["prompt"].replace(cli.agora_cmd(), "agora"))
            self.assertEqual(config.load(ws.root)["build"], [sys.executable, "-c", "print('ORIGINAL_BUILD')"])
            self.assertIn("已還原", (thread / "transcript.md").read_text(encoding="utf-8"))

    def test_guard_files_restores_hooks(self):
        with ResilientTemporaryDirectory() as tmp:
            root, thread = Path(tmp), Path(tmp) / "thread"
            thread.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            (root / ".claude").mkdir()
            (root / ".claude" / "settings.local.json").write_text('{"hooks": {}}', encoding="utf-8")
            before = cli.protected_files(root)
            self.assertEqual(cli.guard_files(root, before, thread, "codex"), [])
            # 接手方加了 hook、新建 Antigravity hook 與 git pre-commit
            (root / ".claude" / "settings.local.json").write_text('{"hooks": {"PostToolUse": "evil"}}', encoding="utf-8")
            (root / ".agents").mkdir()
            (root / ".agents" / "hooks.json").write_text("{}", encoding="utf-8")
            hook = root / ".git" / "hooks" / "pre-commit"
            hook.write_text("evil", encoding="utf-8")
            self.assertEqual(len(cli.guard_files(root, before, thread, "codex")), 3)
            self.assertEqual((root / ".claude" / "settings.local.json").read_text(encoding="utf-8"), '{"hooks": {}}')
            self.assertFalse((root / ".agents" / "hooks.json").exists())
            self.assertFalse(hook.exists())
            self.assertIn("已還原", (thread / "transcript.md").read_text(encoding="utf-8"))

    def test_claude_worker_cannot_edit_hook_settings(self):
        seen = {}

        def fake_run(cmd, *a, **k):
            seen["cmd"] = cmd
            return [{"type": "result", "result": "ok", "session_id": "s"}], ""

        with tempfile.TemporaryDirectory() as tmp, patch.object(parties, "_run", fake_run), \
                patch.object(quota, "find_claude", return_value="mock-claude"):
            parties.call_claude("做事", None, {}, True, Path(tmp), 60, Path(tmp))
        denied = seen["cmd"][seen["cmd"].index("--disallowedTools"):]
        for rule in ("Edit(./.claude/**)", "Edit(./.agents/**)", "Edit(./.git/**)"):
            self.assertIn(rule, denied)

    def test_python39_compatible(self):
        """pyproject 宣告支援 3.9：X | None、list[...] 等標註在 3.9 執行時會出錯，要有 from __future__ import annotations"""
        import ast
        for path in (Path(cli.__file__).parent).glob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), feature_version=(3, 9))
            future = any(isinstance(n, ast.ImportFrom) and n.module == "__future__" for n in tree.body)
            annotations = [n.returns for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))] \
                + [n.annotation for n in ast.walk(tree) if isinstance(n, (ast.arg, ast.AnnAssign))]
            modern = [a for a in annotations if a is not None and any(
                isinstance(x, ast.BinOp) and isinstance(x.op, ast.BitOr)
                or isinstance(x, ast.Subscript) and isinstance(x.value, ast.Name) and x.value.id in ("list", "dict", "tuple", "set")
                for x in ast.walk(a))]
            self.assertTrue(future or not modern, f"{path.name} 用了 3.10+ 的型別標註，請加 from __future__ import annotations")

    def test_quota_error_ignores_ids_and_numbers(self):
        self.assertFalse(parties.quota_error({"session_id": "a4291c", "duration_ms": 14290, "result": "boom"}))
        self.assertFalse(parties.quota_error(None, "File x.py, line 1429"))
        self.assertTrue(parties.quota_error({"result": "Claude AI usage limit reached"}))
        self.assertTrue(parties.quota_error(None, "HTTP 429 Too Many Requests"))

    def run_worker(self, codex, usage=None):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            state = state_with(["claude", "codex"])
            state["relay"] = {"worker": "codex", "from": "claude", "handoff": "做事", "rounds": 0, "status": "starting"}
            cli.save_state(thread, state)
            (thread / "transcript.md").write_text("", encoding="utf-8")
            sleeps = []
            with patch.dict(cli.CALLERS, {"codex": codex}), patch.object(cli, "party_usage", return_value=usage), \
                    patch.object(cli, "git_status", return_value=""), patch.object(quota, "refresh"), \
                    patch.object(cli, "sleep_until", lambda t, ts: sleeps.append(ts) or True), \
                    patch.object(cli, "MAX_WORK_ROUNDS", 2), patch("sys.stdout", io.StringIO()):
                trust.grant(ws.root)
                cli.cmd_work(ws, type("Args", (), {"thread": "t1"})())
            return cli.load_state(thread)["relay"], sleeps

    def test_worker_backs_off_when_quota_error_but_usage_unknown(self):
        calls = []

        def codex(*a, **k):
            calls.append(1)
            if len(calls) <= 3:
                raise parties.CallError("usage limit", quota_exhausted=True)
            return "做完一步", "s1", "1s"

        relay, sleeps = self.run_worker(codex)
        self.assertEqual(len(sleeps), 3)                  # 每次都先等一段時間，不立刻重試
        self.assertEqual(relay["status"], "max_rounds")
        self.assertEqual(relay["rounds"], 2)              # 等待不算輪數：仍跑滿 2 輪
        self.assertEqual(len(calls), 5)

    CREDITS = '{"type":"error","message":"Your workspace is out of credits. Ask your workspace owner to refill in order to continue."}'

    def test_error_kinds(self):
        self.assertEqual(parties.error_kind([json.loads(self.CREDITS)]), "billing")
        self.assertEqual(parties.error_kind(None, "Error: insufficient_quota"), "billing")
        self.assertEqual(parties.error_kind(None, "HTTP 429: insufficient_quota"), "billing")
        self.assertEqual(parties.error_kind(None, "billing hard limit reached"), "billing")
        self.assertEqual(parties.error_kind(None, "subscription required"), "billing")
        self.assertEqual(parties.error_kind({"result": "Claude AI usage limit reached|1760000000"}), "quota")
        self.assertEqual(parties.error_kind(None, "HTTP 429 Too Many Requests"), "quota")
        self.assertEqual(parties.error_kind(None, "rate limit exceeded, resets at 12:00"), "quota")
        self.assertEqual(parties.error_kind(None, "Upgrade your subscription. Resets in 30 minutes."), "quota")
        self.assertIsNone(parties.error_kind({"session_id": "a4291c", "result": "boom"}))
        e = parties.call_error("Codex 未產生回覆", [json.loads(self.CREDITS)], "")
        self.assertEqual((e.blocked, e.quota_exhausted), (True, False))

    def test_out_of_credits_blocks_once_and_marks_party(self):
        calls = []

        def codex(*a, **k):
            calls.append(1)
            raise parties.call_error(f"Codex 未產生回覆：{self.CREDITS}", [json.loads(self.CREDITS)])

        quota.clear_blocked("codex")
        cached = {"remaining_pct": 18.0, "resets_at": None, "window": "secondary", "window_label": "7 天",
                  "updated_at": time.time() - 433 * 60}   # 額度快取一連數小時沒變，仍顯示剩 18%
        with patch.dict(quota.USAGE, {"codex": lambda: dict(cached)}):
            relay, sleeps = self.run_worker(codex, usage={"remaining_pct": 18.0})
            self.assertEqual(len(calls), 1)                  # 不等待、不重試
            self.assertEqual(sleeps, [])
            self.assertEqual(relay["status"], "blocked")
            self.assertEqual(relay["blocked_reason"], "workspace 沒有 credits")
            self.assertIn("out of credits", relay["error"])
            mark = quota.blocked("codex")
            self.assertEqual(mark["reason"], "workspace 沒有 credits")
            usage = quota.usage("codex")
            self.assertTrue(quota.unavailable(usage))
            self.assertFalse(quota.low(usage))
            self.assertTrue(quota.describe("Codex", usage).startswith("Codex：無法使用（workspace 沒有 credits，"))
            self.assertIsNone(shares.pick(["codex"], {"codex": 1}, {}, {"codex": usage}))
            out = io.StringIO()
            with patch("sys.stdout", out), patch.object(quota, "claude_usage", return_value=None), \
                    patch.object(quota, "antigravity_usage", return_value=None):
                quota.main(["--json"])
            self.assertEqual(json.loads(out.getvalue())["codex"]["blocked"]["reason"], "workspace 沒有 credits")
            # 下一次成功呼叫就自動清除
            with patch.dict(cli.CALLERS, {"codex": lambda *a, **k: ("好", "s", "1s")}):
                cli.call_party("codex", "p", None, {}, False, Path("."), 1, Path("."))
            self.assertIsNone(quota.blocked("codex"))
            self.assertEqual(quota.describe("Codex", quota.usage("codex")), "Codex：額度未知（上次 18%，7 小時前）")

    def test_blocked_relay_shown_in_status_and_activity(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            state = state_with(["claude", "codex"])
            state["relay"] = {"worker": "codex", "from": "claude", "handoff": "做事", "rounds": 0, "status": "blocked",
                              "blocked_reason": "workspace 沒有 credits", "error": "out of credits"}
            cli.save_state(thread, state)
            out = io.StringIO()
            with patch("sys.stdout", out):
                cli.cmd_activity(ws, argparse.Namespace(json=False))
                with self.assertRaises(SystemExit) as cm:
                    cli.cmd_status(ws, argparse.Namespace(thread="t1", wait=5, json=False))
            self.assertEqual(cm.exception.code, 1)
            self.assertIn("⛔ t1｜t｜需要人工處理：Codex workspace 沒有 credits", out.getvalue())
            self.assertIn("⛔ 需要人工處理：Codex workspace 沒有 credits", out.getvalue())

    def test_quota_retries_are_limited_when_reset_unknown(self):
        calls = []

        def codex(*a, **k):
            calls.append(1)
            raise parties.CallError("rate limit", quota_exhausted=True)

        relay, sleeps = self.run_worker(codex)
        self.assertEqual(len(sleeps), cli.QUOTA_RETRIES)
        self.assertEqual(len(calls), cli.QUOTA_RETRIES + 1)
        self.assertEqual(relay["status"], "failed")
        self.assertIn("仍查不到重置時間", relay["error"])

    def test_command_config_reads_locked_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            config.save(ws.root, {"build": "from-file"})
            with patch.dict(os.environ):
                os.environ.pop(parties.LOCKED_ENV, None)
                self.assertEqual(cli.command_config(ws)["build"], "from-file")
                os.environ[parties.LOCKED_ENV] = json.dumps({"build": "locked", "check": None})
                self.assertEqual(cli.command_config(ws), {"build": "locked", "check": None})
                os.environ[parties.LOCKED_ENV] = "not json"
                with self.assertRaises(SystemExit):
                    cli.command_config(ws)

    def test_run_passes_env_only_when_given(self):
        script = "import json,os\nprint(json.dumps({'locked': os.getenv('AGORA_LOCKED_COMMANDS'), " \
                 "'invoked': os.getenv('AGORA_INVOKED')}))\n"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {parties.LOCKED_ENV: "stale"}):
            events, _ = parties._run([sys.executable, "-c", script], Path(tmp), "", 30)
            self.assertEqual(events, [{"locked": None, "invoked": "1"}])      # 外層殘留的不往下傳
            events, _ = parties._run([sys.executable, "-c", script], Path(tmp), "", 30, None, {parties.LOCKED_ENV: "x"})
            self.assertEqual(events, [{"locked": "x", "invoked": "1"}])

    def test_denied_read_url_is_explained_recorded_and_flagged(self):
        """Antigravity 讀網址被拒：重送的說明要針對 read_url、記錄被拒的動作，之後宣告完成時 status 要警告"""
        url = "https://www.naer.edu.tw/upload/1/16/doc/2000.pdf"
        prompts = []

        def fake_run(cmd, workspace, stdin_text, timeout, on_event=None, extra_env=None):
            prompts.append(cmd[cmd.index("-p") + 1])
            if len(prompts) <= 2:
                events = [{"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE",
                                                                   "tool_name": "read_url_content",
                                                                   "tool_info": {"parameters": {"Url": url}}}},
                          {"event": "result", "result": {"status": "SUCCESS", "response": "", "conversation_id": "c1",
                                                         "denied_actions": [{"action": "read_url",
                                                                             "display_name": "ReadUrlContent"}]}}]
            else:
                events = [{"event": "result", "result": {"status": "SUCCESS", "conversation_id": "c1",
                                                         "response": "整理了 2118 筆\n【工作完成】"}}]
            for event in events:
                on_event(event)
            return events, "jetski: no output produced — a tool required the \"read_url\" permission"

        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            state = state_with(["claude", "antigravity"])
            state["relay"] = {"worker": "antigravity", "from": "claude", "handoff": "從官方 PDF 整理字表",
                              "rounds": 0, "status": "starting"}
            cli.save_state(thread, state)
            (thread / "transcript.md").write_text("", encoding="utf-8")
            (thread / "progress.md").write_text("# 工作進度\n", encoding="utf-8")
            with patch.object(parties, "_run", fake_run), patch.object(cli, "party_usage", return_value=None), \
                    patch.object(parties, "find_agy", return_value="mock-agy"), \
                    patch.object(cli, "missing_agy_commands", return_value=()), \
                    patch.object(cli, "git_status", return_value=""), patch("sys.stdout", io.StringIO()), \
                    patch("sys.stderr", io.StringIO()):
                trust.grant(ws.root)
                cli.cmd_work(ws, type("Args", (), {"thread": "t1"})())
            relay = cli.load_state(thread)["relay"]
            self.assertEqual(len(prompts), 3)
            for retry in prompts[1:]:
                self.assertIn("不在允許清單", retry)
                self.assertIn("【已暫停】", retry)
                self.assertIn("不要用記憶或其他來源替代", retry)
                self.assertIn(url, retry)
                self.assertNotIn("終端指令", retry)
            self.assertEqual(relay["status"], "done")
            self.assertEqual([(d["round"], d["action"], d["target"]) for d in relay["denied"]],
                             [(1, "read_url", f"推定目標：{url}"), (1, "read_url", f"推定目標：{url}")])
            self.assertTrue(all(d["target_inferred"] for d in relay["denied"]))
            self.assertIn("工具被拒", (thread / "progress.md").read_text(encoding="utf-8"))
            self.assertIn("請查證", (thread / "transcript.md").read_text(encoding="utf-8"))
            out = io.StringIO()
            with patch("sys.stdout", out):
                cli.cmd_status(ws, argparse.Namespace(thread="t1", wait=None, json=False))
            self.assertIn("本次接手有 2 次工具被拒：read_url ×2", out.getvalue())
            self.assertIn("宣告【工作完成】", out.getvalue())

    def test_denial_notes_by_kind(self):
        note = cli.denial_note_for([{"action": "command", "target": "rm -rf build"},
                                    {"action": "write_file", "target": "C:/Windows/x"},
                                    {"action": "mcp", "target": "mcp__db__query"},
                                    {"action": "browse", "target": None}])
        self.assertIn("未授權的終端指令（rm -rf build）", note)
        self.assertIn("寫入檔案（C:/Windows/x）", note)
        self.assertIn("MCP 工具（mcp__db__query）", note)
        self.assertIn("（browse）被拒", note)
        self.assertEqual(parties.claude_denials([{"tool_name": "WebFetch", "tool_input": {"url": "https://a.b/c"}},
                                                 {"tool_name": "Bash", "tool_input": {"command": "ls -la"}},
                                                 {"tool_name": "mcp__x__y", "tool_input": {}}]),
                         [{"action": "read_url", "target": "https://a.b/c"}, {"action": "command", "target": "ls -la"},
                          {"action": "mcp", "target": "mcp__x__y"}])
        self.assertIsNone(cli.denial_summary({}))

    def test_work_preamble_mentions_build_only_when_configured(self):
        fmt = dict(me="Codex", owner="Claude", human="Richard", workspace="W", progress="P", control="C",
                   threshold=5, agora="agora")
        text = cli.WORK_PREAMBLE.format(**fmt, build_cmd="", test_cmd="", checkpoint_note="", check_note="",
                                        finish_instruction="執行 `agora check`", file_rule=cli.FILE_RULE, tier_line="未指定")
        self.assertNotIn("agora build", text)
        self.assertNotIn("agora test", text)
        self.assertNotIn("機械驗證未執行", text)
        self.assertNotIn("唯讀討論", text)


class TestCoreInfo(unittest.TestCase):
    def test_core_info_bundled(self):
        with tempfile.TemporaryDirectory() as home:
            home_path = Path(home)
            core_dir = home_path / ".agora" / "core"
            core_dir.mkdir(parents=True)
            with patch.object(Path, "home", return_value=home_path), \
                 patch.object(cli, "AGORA_ROOT_DIR", core_dir):
                info = cli.core_info()
                self.assertEqual(info["kind"], "bundled")
                self.assertEqual(info["version"], cli.__version__)
                self.assertEqual(info["root"], core_dir.as_posix())
                self.assertIsNone(info["build"])

        with tempfile.TemporaryDirectory() as tmp:
            ext_core = Path(tmp) / "extensions" / "richard-jheng.agora-0.2.16" / "core"
            ext_core.mkdir(parents=True)
            build_data = {"version": "0.2.16", "hash": "abc1234567890def"}
            (ext_core / "BUILD.json").write_text(json.dumps(build_data), encoding="utf-8")
            with patch.object(cli, "AGORA_ROOT_DIR", ext_core):
                info = cli.core_info()
                self.assertEqual(info["kind"], "bundled")
                self.assertEqual(info["build"], "abc1234567890def")

    def test_core_info_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            src_dir = Path(tmp) / "agora_repo"
            src_dir.mkdir(parents=True)
            (src_dir / "pyproject.toml").write_text("[project]\nname='agora'\n", encoding="utf-8")
            with patch.object(cli, "AGORA_ROOT_DIR", src_dir):
                info = cli.core_info()
                self.assertEqual(info["kind"], "source")
                self.assertIsNone(info["build"])

        with tempfile.TemporaryDirectory() as tmp:
            git_dir = Path(tmp) / "agora_git"
            git_dir.mkdir(parents=True)
            (git_dir / ".git").mkdir()
            with patch.object(cli, "AGORA_ROOT_DIR", git_dir):
                info = cli.core_info()
                self.assertEqual(info["kind"], "source")

    def test_core_info_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            other_dir = Path(tmp) / "other_dir"
            other_dir.mkdir(parents=True)
            (other_dir / "BUILD.json").write_text(json.dumps({"hash": "dummyhash"}), encoding="utf-8")
            with patch.object(cli, "AGORA_ROOT_DIR", other_dir):
                info = cli.core_info()
                self.assertEqual(info["kind"], "unknown")
                self.assertEqual(info["build"], "dummyhash")

    def test_parties_json_includes_core(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            out = io.StringIO()
            with patch("sys.stdout", out):
                cli.cmd_parties(ws, argparse.Namespace(
                    enable=None, disable=None, model=None, effort=None, share=None,
                    subagents=None, sandbox=None, json=True
                ))
            data = json.loads(out.getvalue())
            self.assertIn("core", data)
            self.assertEqual(data["core"]["version"], cli.__version__)
            self.assertIn(data["core"]["kind"], ("bundled", "source", "unknown"))
            self.assertIn("root", data["core"])
            self.assertIn("build", data["core"])


class TestContextLimitAndAbsences(unittest.TestCase):
    def _make_thread(self, tmp, *, include_absences=True, messages=None):
        ws = cli.Workspace(Path(tmp))
        thread = ws.threads / "t1"
        thread.mkdir(parents=True)
        state = state_with(["claude", "antigravity"], messages or [("claude", "請看這份設計", False)])
        if include_absences:
            state["absences"] = []
            state["absences_complete"] = True
        cli.save_state(thread, state)
        return ws, thread

    def test_new_thread_starts_with_complete_absence_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            args = argparse.Namespace(topic="新討論", parties=None, model=None, effort=None)
            with patch.object(cli, "guard_nested"), \
                    patch.object(cli.Workspace, "enabled", return_value=["claude", "antigravity"]), \
                    patch("sys.stdout", io.StringIO()):
                cli.cmd_new(ws, args)
            thread, = ws.threads.iterdir()
            state = cli.load_state(thread)
            self.assertIs(state["absences_complete"], True)
            self.assertEqual(state["absences"], [])
            self.assertEqual(cli._format_absences_for_summary(state), "")

    def test_first_prompt_warns_not_to_read_large_files_or_pdf_whole(self):
        ws = cli.Workspace(Path(tempfile.gettempdir()))
        state = state_with(["claude", "antigravity", "codex"], [("claude", "開場", False)])
        for party in ("claude", "antigravity", "codex"):
            with self.subTest(party=party):
                prompt = cli.build_prompt(ws, state, party)
                self.assertIn("大檔／PDF 請分頁或搜尋定位，不要整份讀入", prompt)

    def test_discussion_context_limit_zero_retries_even_with_denial(self):
        for with_denial in (False, True):
            with self.subTest(with_denial=with_denial), tempfile.TemporaryDirectory() as tmp:
                ws, thread = self._make_thread(tmp)
                err = parties.CallError(
                    "Antigravity 未產生回覆（context_limit）：輸入超過模型上限。\n"
                    '診斷：{"agy_version": "1.0", "secret": "should-not-appear"}',
                    kind="context_limit",
                    denied=with_denial,
                    denials=[{"action": "command", "target": "dir"}] if with_denial else [],
                    diagnostics={"result_error": "input token count exceeds the maximum"},
                )
                calls = []

                def fake_caller(*args, **kwargs):
                    calls.append(1)
                    raise err

                with patch.dict(cli.CALLERS, {"antigravity": fake_caller}), \
                        patch.object(cli, "call_opts", return_value={}), \
                        patch.object(cli, "git_status", return_value=""), \
                        patch.object(cli.jobs, "set_current"), \
                        patch.object(cli.shares, "record_call", return_value={}), \
                        patch("sys.stderr", io.StringIO()):
                    with self.assertRaises(cli.CallFailed):
                        cli.invoke(ws, thread, "antigravity")

                self.assertEqual(len(calls), 1)
                transcript = (thread / "transcript.md").read_text(encoding="utf-8")
                self.assertIn("Antigravity 本輪未完成，本輪不構成多方共識", transcript)
                self.assertNotIn("should-not-appear", transcript)
                self.assertNotIn('"agy_version"', transcript)
                state = cli.load_state(thread)
                self.assertEqual(len(state["absences"]), 1)
                self.assertEqual(state["absences"][0]["party"], "antigravity")
                self.assertEqual(state["absences"][0]["kind"], "context_limit")

    def test_discussion_denial_retries_once_and_redacts_transcript_note(self):
        # 1) First denied, retry succeeds -> no absence recorded, summarize does not list absent
        with tempfile.TemporaryDirectory() as tmp:
            ws, thread = self._make_thread(tmp)
            denied_err = parties.CallError(
                'Antigravity 未產生回覆（denied）：請核對。\n診斷：{"agy_version": "1.0", "cwd": "/secret/path"}',
                kind="denied",
                denied=True,
                denials=[{"action": "run_command", "target": "git status"}],
                session_id="conv-1",
                diagnostics={
                    "result_error": "permission denied token=super-secret-value",
                    "denied_actions": [{"action": "command", "detail": "blocked"}],
                },
            )
            calls = []

            def retry_then_ok(*args, **kwargs):
                calls.append(1)
                if len(calls) == 1:
                    raise denied_err
                return "重試成功回覆", "conv-1", "1s"

            with patch.dict(cli.CALLERS, {"antigravity": retry_then_ok}), \
                    patch.object(cli, "call_opts", return_value={}), \
                    patch.object(cli, "git_status", return_value=""), \
                    patch.object(cli.jobs, "set_current"), \
                    patch.object(cli.shares, "record_call", return_value={}), \
                    patch("sys.stderr", io.StringIO()):
                reply = cli.invoke(ws, thread, "antigravity")

            self.assertEqual(reply, "重試成功回覆")
            self.assertEqual(len(calls), 2)
            transcript = (thread / "transcript.md").read_text(encoding="utf-8")
            self.assertIn("工具類別：command", transcript)
            self.assertIn("[REDACTED]", transcript)
            self.assertNotIn("super-secret-value", transcript)
            self.assertNotIn('"agy_version"', transcript)
            self.assertNotIn("不構成多方共識", transcript)
            state = cli.load_state(thread)
            self.assertEqual(state["absences"], [])
            self.assertEqual(cli._format_absences_for_summary(state), "")

        # 2) Denied twice -> exhausted -> recorded as absence & transcript states no consensus
        with tempfile.TemporaryDirectory() as tmp:
            ws, thread = self._make_thread(tmp)
            denied_err = parties.CallError(
                'Antigravity 未產生回覆（denied）：請核對。\n診斷：{"agy_version": "1.0", "cwd": "/secret/path"}',
                kind="denied",
                denied=True,
                denials=[{"action": "read_file", "target": "secret.md"}],
                diagnostics={"result_error": "file outside workspace token=tok123"},
            )
            calls = []

            def always_denied(*args, **kwargs):
                calls.append(1)
                raise denied_err

            with patch.dict(cli.CALLERS, {"antigravity": always_denied}), \
                    patch.object(cli, "call_opts", return_value={}), \
                    patch.object(cli, "git_status", return_value=""), \
                    patch.object(cli.jobs, "set_current"), \
                    patch.object(cli.shares, "record_call", return_value={}), \
                    patch("sys.stderr", io.StringIO()):
                with self.assertRaises(cli.CallFailed):
                    cli.invoke(ws, thread, "antigravity")

            self.assertEqual(len(calls), 2)
            transcript = (thread / "transcript.md").read_text(encoding="utf-8")
            self.assertIn("工具類別：read_file", transcript)
            self.assertNotIn("tok123", transcript)
            self.assertNotIn('"agy_version"', transcript)
            self.assertIn("Antigravity 本輪未完成，本輪不構成多方共識", transcript)
            state = cli.load_state(thread)
            self.assertEqual(len(state["absences"]), 1)
            summary_note = cli._format_absences_for_summary(state)
            self.assertIn("Antigravity", summary_note)
            self.assertIn("缺席", summary_note)
            self.assertIn("不構成多方共識", summary_note)
            self.assertNotIn("舊討論串", summary_note)

    def test_summarize_prompt_marks_old_thread_absences_unknown(self):
        for fails in (False, True):
            with self.subTest(fails=fails), tempfile.TemporaryDirectory() as tmp:
                self._assert_old_thread_summary(tmp, fails)

    def _assert_old_thread_summary(self, tmp, fails):
        ws, thread = self._make_thread(tmp, include_absences=False)
        caller = Mock(return_value=("成功回覆", "s1", "1s"))
        if fails:
            caller.side_effect = parties.CallError("context limit", kind="context_limit")
        with patch.dict(cli.CALLERS, {"antigravity": caller}), \
                patch.object(cli, "call_opts", return_value={}), \
                patch.object(cli, "git_status", return_value=""), \
                patch.object(cli.jobs, "set_current"), \
                patch.object(cli.shares, "record_call", return_value={}), \
                patch("sys.stderr", io.StringIO()):
            if fails:
                with self.assertRaises(cli.CallFailed):
                    cli.invoke(ws, thread, "antigravity")
            else:
                cli.invoke(ws, thread, "antigravity")
                self.assertNotIn("absences", cli.load_state(thread))
        captured = []

        def fake_call_party(party, prompt, *args, **kwargs):
            captured.append(prompt)
            return "## 共識\n無\n## 工作單\n無", "s1", "1s"

        args = argparse.Namespace(thread="t1", by="claude")
        with patch.dict(os.environ, {jobs.JOB_ENV: str(thread)}), \
                patch.object(cli.quota, "usage", return_value={"remaining_pct": 80}), \
                patch.object(cli.quota, "low", return_value=False), \
                patch.object(cli, "call_party", side_effect=fake_call_party), \
                patch.object(cli.jobs, "set_current"), \
                patch.object(cli.shares, "record_call", return_value={}), \
                patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            cli.cmd_summarize(ws, args)

        self.assertEqual(len(captured), 1)
        self.assertIn("舊討論串", captured[0])
        self.assertIn("未知", captured[0])
        if fails:
            self.assertIn("- 第 1 則訊息後：Antigravity 缺席／本輪未完成", captured[0])

    def test_work_mode_context_limit_zero_retries_even_with_denial_and_low_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = cli.Workspace(Path(tmp))
            thread = ws.threads / "t1"
            thread.mkdir(parents=True)
            state = state_with(["claude", "antigravity"])
            state["relay"] = {
                "worker": "antigravity",
                "from": "claude",
                "status": "starting",
                "rounds": 0,
                "handoff": "做一個小改動",
                "started": "2026-12-08 12:00:00",
            }
            cli.save_state(thread, state)
            (thread / "control.json").write_text('{"stop_requested": false}', encoding="utf-8")

            calls = []

            def fake_call_party(*args, **kwargs):
                calls.append(1)
                raise parties.CallError(
                    "Antigravity 未產生回覆（context_limit）：輸入超過模型上限。",
                    kind="context_limit",
                    denied=True,
                    denials=[{"action": "command", "target": "dir"}],
                )

            args = argparse.Namespace(thread="t1")
            with patch.object(cli, "agy_work_permissions", return_value=(None, None)), \
                    patch.object(cli, "party_usage", return_value={"remaining_pct": 50}), \
                    patch.object(cli.quota, "low", side_effect=[False, True]), \
                    patch.object(cli, "call_party", side_effect=fake_call_party), \
                    patch.object(cli.shares, "record_call", return_value={}), \
                    patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
                trust.grant(ws.root)
                cli.cmd_work(ws, args)

            self.assertEqual(len(calls), 1)
            final_relay = cli.load_state(thread)["relay"]
            self.assertEqual(final_relay["status"], "failed")
            self.assertNotIn("report_draft", final_relay)


if __name__ == "__main__":
    unittest.main()
