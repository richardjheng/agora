"""流程步驟耗時、偏慢標示（timeline）與隔離分派 check 防護測試。"""

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agoralib import checkqueue, cli, completions, config, parties, targeted, timeline, trust, worktree  # noqa: E402


def setUpModule():
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    env = patch.dict(os.environ, {"HOME": home.name, "USERPROFILE": home.name})
    env.start()
    unittest.addModuleCleanup(env.stop)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout.strip()


def _write_check_record(
    dispatch_dir: Path,
    filename: str,
    *,
    batch_id: str,
    wait_seconds: float,
    run_seconds: float,
    status: str = "passed",
    exit_code: int = 0,
    check_command=None,
    time_str: str = "2026-12-28 10:00:00",
):
    path = dispatch_dir / filename
    payload = {
        "batch_id": batch_id,
        "status": status,
        "exit_code": exit_code,
        "complete": True,
        "check_command": check_command or ["python", "-m", "unittest"],
        "time": time_str,
        "timing": {"wait_seconds": wait_seconds, "run_seconds": run_seconds},
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


class TestTimelineRules(unittest.TestCase):
    def test_insufficient_samples_and_slow_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            threads = root / ".agora" / "threads"
            # 1. 只有 4 筆歷史 -> 基準不足
            for i in range(4):
                ddir = threads / f"t{i}" / "dispatches" / f"d{i}"
                ddir.mkdir(parents=True)
                _write_check_record(
                    ddir, f"check-{i}.json", batch_id=f"b{i}", wait_seconds=1.0, run_seconds=100.0,
                    time_str=f"2026-12-28 10:0{i}:00",
                )
            cur_thread = threads / "tcur"
            cur_ddir = cur_thread / "dispatches" / "dcur"
            cur_ddir.mkdir(parents=True)
            _write_check_record(
                cur_ddir, "check-cur.json", batch_id="bcur", wait_seconds=1.0, run_seconds=300.0,
                time_str="2026-12-28 10:10:00",
            )
            data = timeline.build_timeline(root, cur_thread, dispatch_id="dcur")
            run_steps = [s for s in data["steps"] if s["kind"] == "finalize_check_run"]
            self.assertEqual(len(run_steps), 1)
            self.assertIn("基準不足", run_steps[0]["flags"])
            self.assertNotIn("偏慢", run_steps[0]["flags"])

            # 2. 補第 5 筆歷史（不同指令不計入 -> 仍基準不足）
            other_ddir = threads / "tother" / "dispatches" / "dother"
            other_ddir.mkdir(parents=True)
            _write_check_record(
                other_ddir, "check-other.json", batch_id="bother", wait_seconds=1.0, run_seconds=100.0,
                check_command=["pytest"], time_str="2026-12-28 10:05:00",
            )
            data2 = timeline.build_timeline(root, cur_thread, dispatch_id="dcur")
            run_steps2 = [s for s in data2["steps"] if s["kind"] == "finalize_check_run"]
            self.assertIn("基準不足", run_steps2[0]["flags"])

            # 3. 補第 5 筆同指令歷史（中位數 100s -> 邊界測試：159s 不偏慢，160.1s 偏慢，且排除本次）
            ddir4 = threads / "t4" / "dispatches" / "d4"
            ddir4.mkdir(parents=True)
            _write_check_record(
                ddir4, "check-4.json", batch_id="b4", wait_seconds=1.0, run_seconds=100.0,
                time_str="2026-12-28 10:06:00",
            )
            _write_check_record(
                cur_ddir, "check-cur.json", batch_id="bcur", wait_seconds=1.0, run_seconds=159.0,
                time_str="2026-12-28 10:10:00",
            )
            data3 = timeline.build_timeline(root, cur_thread, dispatch_id="dcur")
            run_steps3 = [s for s in data3["steps"] if s["kind"] == "finalize_check_run"]
            self.assertNotIn("基準不足", run_steps3[0]["flags"])
            self.assertNotIn("偏慢", run_steps3[0]["flags"])
            self.assertEqual(run_steps3[0]["baseline"]["sample_count"], 5)

            _write_check_record(
                cur_ddir, "check-cur.json", batch_id="bcur", wait_seconds=1.0, run_seconds=160.1,
                time_str="2026-12-28 10:10:00",
            )
            data4 = timeline.build_timeline(root, cur_thread, dispatch_id="dcur")
            run_steps4 = [s for s in data4["steps"] if s["kind"] == "finalize_check_run"]
            self.assertIn("偏慢", run_steps4[0]["flags"])

    def test_queue_too_long_timeout_reruns_and_merge_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            thread = root / ".agora" / "threads" / "t1"
            ddir = thread / "dispatches" / "d1"
            ddir.mkdir(parents=True)
            # 局部測試逾時與重跑 2 次
            (ddir / "test-20261228-100000.log").write_text("log1", encoding="utf-8")
            (ddir / "test-20261228-100500.log").write_text("log2", encoding="utf-8")
            (ddir / "test-last.json").write_text(json.dumps({
                "elapsed": 300.0,
                "timed_out": True,
                "exit_code": 124,
                "time": "2026-12-28 10:05:00",
                "log": "test-20261228-100500.log",
            }), encoding="utf-8")

            # 排隊過久（350s > 300s 且 350 / (350 + 100) = 77.8% >= 40%）+ 完整驗證重跑 2 次
            _write_check_record(
                ddir, "check-1.json", batch_id="bc1", wait_seconds=350.0, run_seconds=100.0,
                status="failed", exit_code=1, time_str="2026-12-28 10:12:00",
            )
            _write_check_record(
                ddir, "check-2.json", batch_id="bc2", wait_seconds=10.0, run_seconds=100.0,
                status="timeout", exit_code=1, time_str="2026-12-28 10:15:00",
            )

            # 整合驗證同時存在 integration-check-*.json 與 manifest merge_record.check_result（同 batch_id 應去重）
            int_path = _write_check_record(
                ddir, "integration-check-1.json", batch_id="bm1", wait_seconds=5.0, run_seconds=50.0,
                time_str="2026-12-28 10:20:00",
            )
            manifest = {
                "dispatch_id": "d1",
                "commit_sha": "abc123",
                "merge_record": {
                    "at": "2026-12-28 10:25:00",
                    "check_result": {
                        "batch_id": "bm1",
                        "status": "passed",
                        "exit_code": 0,
                        "record": str(int_path),
                        "time": "2026-12-28 10:20:00",
                        "timing": {"wait_seconds": 5.0, "run_seconds": 50.0},
                    },
                },
            }
            (ddir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            data = timeline.build_timeline(root, thread, dispatch_id="d1")
            kinds = [s["kind"] for s in data["steps"]]
            self.assertEqual(kinds.count("integration_check_run"), 1)
            self.assertEqual(kinds.count("targeted_test"), 2)
            self.assertEqual(kinds.count("finalize_check_run"), 2)

            q_steps = [s for s in data["steps"] if s["kind"] == "finalize_check_queue"]
            self.assertIn("排隊過久", q_steps[0]["flags"])
            self.assertNotIn("排隊過久", q_steps[1]["flags"])

            t_steps = [s for s in data["steps"] if s["kind"] == "targeted_test"]
            self.assertFalse(any("重跑" in f for f in t_steps[0]["flags"]))
            self.assertIn("逾時", t_steps[1]["flags"])

            c_steps = [s for s in data["steps"] if s["kind"] == "finalize_check_run"]
            self.assertFalse(any("重跑" in f for f in c_steps[0]["flags"]))
            self.assertIn("逾時", c_steps[1]["flags"])
            self.assertIn("驗證失敗後重跑", c_steps[1]["reasons"])

            human_steps = [s for s in data["steps"] if s["kind"] == "human_wait"]
            self.assertTrue(human_steps)
            self.assertIn("等待人", human_steps[0]["flags"])

    def test_corrupted_and_missing_files_degrade_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            thread = root / ".agora" / "threads" / "tbad"
            ddir = thread / "dispatches" / "dbad"
            ddir.mkdir(parents=True)
            (thread / "state.json").write_text("{bad json", encoding="utf-8")
            (ddir / "manifest.json").write_text("{bad", encoding="utf-8")
            (ddir / "test-last.json").write_text("{bad", encoding="utf-8")
            (ddir / "test-20261228-100000.log").write_text("ok", encoding="utf-8")
            (root / ".agora" / "work_log.jsonl").write_text("not json\n", encoding="utf-8")

            data = timeline.build_timeline(root, thread, dispatch_id="dbad")
            self.assertEqual(data["thread"], "tbad")
            self.assertTrue(data["steps"])
            self.assertIn("未知", data["steps"][0]["flags"])

    def test_cli_timeline_text_and_json_and_watch_summary_and_activity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            thread = root / ".agora" / "threads" / "tcli"
            ddir = thread / "dispatches" / "dcli"
            ddir.mkdir(parents=True)
            (thread / "state.json").write_text(json.dumps({
                "topic": "timeline-test",
                "parties": ["claude"],
                "messages": [],
                "relay": {"dispatch_id": "dcli", "worker": "codex", "status": "done", "branch": "codex/t-dcli"},
            }), encoding="utf-8")
            _write_check_record(ddir, "check-1.json", batch_id="b1", wait_seconds=2.0, run_seconds=45.0)
            (ddir / "manifest.json").write_text(json.dumps({
                "dispatch_id": "dcli",
                "branch": "codex/t-dcli",
                "commit_status": "committed",
                "commit_sha": "deadbeef",
            }), encoding="utf-8")

            ws = cli.Workspace(root)
            out_text = io.StringIO()
            with patch("sys.stdout", out_text):
                cli.cmd_timeline(ws, argparse.Namespace(thread="tcli", dispatch_id=None, json=False))
            self.assertIn("時間軸：tcli / dcli", out_text.getvalue())
            self.assertIn("最慢步驟：收尾完整驗證（執行） 45.0s", out_text.getvalue())

            out_json = io.StringIO()
            with patch("sys.stdout", out_json):
                cli.cmd_timeline(ws, argparse.Namespace(thread="tcli", dispatch_id="dcli", json=True))
            parsed = json.loads(out_json.getvalue())
            self.assertEqual(parsed["slowest_step"]["name"], "收尾完整驗證（執行）")

            # watch / hook 結案摘要含最慢步驟那一行
            ev = completions.event(thread, "relay", {
                "dispatch_id": "dcli",
                "worker": "codex",
                "status": "done",
                "branch": "codex/t-dcli",
                "commit_sha": "deadbeef",
                "commit_status": "committed",
            }, "timeline-test")
            desc = completions.describe(ev)
            self.assertIn("最慢步驟：收尾完整驗證（執行） 45.0s", desc)

            # activity_summary 顯示順位、已等候時間與【偏慢】
            queued_summary = checkqueue.activity_summary({
                "kind": "check",
                "queue_position": 2,
                "waited_seconds": 125,
            })
            self.assertIn("第 2 位", queued_summary)
            self.assertIn("已等 2:05", queued_summary)

            slow_summary = checkqueue.activity_summary({
                "kind": "check",
                "elapsed_seconds": 200,
                "median_seconds": 100,
                "slow": True,
            })
            self.assertTrue(slow_summary.startswith("【偏慢】"))

    def test_command_normalization_groups_different_worktrees_and_control_venv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            threads = root / ".agora" / "threads"
            # 5 個不同分派 ID 的 worktree Python 路徑應視為同一組樣本
            for i in range(5):
                did = f"disp-{i}"
                ddir = threads / f"t{i}" / "dispatches" / did
                ddir.mkdir(parents=True)
                _write_check_record(
                    ddir, f"check-{i}.json", batch_id=f"b{i}", wait_seconds=1.0, run_seconds=100.0,
                    check_command=[
                        str(root / ".agora" / "worktrees" / did / ".venv" / "Scripts" / "python.exe"),
                        "-m", "unittest", "discover", "-s", "tests",
                    ],
                    time_str=f"2026-12-28 10:0{i}:00",
                )
            # 整合驗證（merge）分開比對，不應與 check 混在一起
            int_ddir = threads / "t-int" / "dispatches" / "d-int"
            int_ddir.mkdir(parents=True)
            _write_check_record(
                int_ddir, "integration-check-1.json", batch_id="bi1", wait_seconds=1.0, run_seconds=100.0,
                check_command=[
                    str(root / ".venv" / "Scripts" / "python.exe"),
                    "-m", "unittest", "discover", "-s", "tests",
                ],
                time_str="2026-12-28 10:08:00",
            )
            cur_thread = threads / "tcur"
            cur_ddir = cur_thread / "dispatches" / "dcur"
            cur_ddir.mkdir(parents=True)
            _write_check_record(
                cur_ddir, "check-cur.json", batch_id="bcur", wait_seconds=1.0, run_seconds=200.0,
                check_command=[
                    str(root / ".agora" / "worktrees" / "dcur" / ".venv" / "Scripts" / "python.exe"),
                    "-m", "unittest", "discover", "-s", "tests",
                ],
                time_str="2026-12-28 10:10:00",
            )
            _write_check_record(
                cur_ddir, "integration-check-cur.json", batch_id="bicur", wait_seconds=1.0, run_seconds=100.0,
                check_command=[
                    str(root / ".venv" / "Scripts" / "python.exe"),
                    "-m", "unittest", "discover", "-s", "tests",
                ],
                time_str="2026-12-28 10:15:00",
            )
            data = timeline.build_timeline(root, cur_thread, dispatch_id="dcur")
            check_step = next(s for s in data["steps"] if s["kind"] == "finalize_check_run")
            self.assertNotIn("基準不足", check_step["flags"])
            self.assertIn("偏慢", check_step["flags"])
            self.assertEqual(check_step["baseline"]["sample_count"], 5)

            merge_step = next(s for s in data["steps"] if s["kind"] == "integration_check_run")
            self.assertIn("基準不足", merge_step["flags"])
            self.assertEqual(merge_step["baseline"]["sample_count"], 1)

    def test_rerun_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            thread = root / ".agora" / "threads" / "trerun"
            ddir = thread / "dispatches" / "drerun"
            ddir.mkdir(parents=True)
            # 7 次局部測試：不應出現重跑標示
            for i in range(7):
                (ddir / f"test-20261228-10000{i}.log").write_text("Ran 1 test in 1.000s\nOK\n", encoding="utf-8")

            # 2 次收尾驗證：實際重跑 1 次，不列為異常
            _write_check_record(ddir, "check-1.json", batch_id="bc1", wait_seconds=1.0, run_seconds=10.0,
                                status="failed", exit_code=1, time_str="2026-12-28 10:10:00")
            _write_check_record(ddir, "check-2.json", batch_id="bc2", wait_seconds=1.0, run_seconds=10.0,
                                time_str="2026-12-28 10:12:00")
            data2 = timeline.build_timeline(root, thread, dispatch_id="drerun")
            text2 = timeline.format_timeline(data2)
            self.assertNotIn("重跑 ", text2)
            self.assertEqual(data2["anomalies"], [])

            # 3 次收尾驗證：實際重跑 2 次，只在摘要出現一次「重跑 2 次」
            _write_check_record(ddir, "check-3.json", batch_id="bc3", wait_seconds=1.0, run_seconds=10.0,
                                time_str="2026-12-28 10:14:00")
            data3 = timeline.build_timeline(root, thread, dispatch_id="drerun")
            text3 = timeline.format_timeline(data3)
            self.assertEqual(text3.count("重跑 2 次"), 1)
            summary3 = timeline.summarize_dispatch(root, thread, "drerun") or ""
            self.assertEqual(summary3.count("重跑 2 次"), 1)

    def test_collect_ai_steps_includes_initial_round_after_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            thread = root / ".agora" / "threads" / "tresume"
            ddir = thread / "dispatches" / "d1"
            ddir.mkdir(parents=True)
            (ddir / "manifest.json").write_text(json.dumps({
                "dispatch_id": "d1",
                "started": "2026-12-28 16:18:19",
                "worker": "antigravity",
            }), encoding="utf-8")
            (thread / "state.json").write_text(json.dumps({
                "topic": "resume-test",
                "parties": {},
                "messages": [],
                "relay": {
                    "dispatch_id": "d1",
                    "started": "2026-12-29 03:27:08",
                    "worker": "antigravity",
                },
            }), encoding="utf-8")
            wl_entries = [
                {"time": timeline._parse_ts("2026-12-28 16:18:19"), "kind": "dispatch", "dispatch_id": "d1", "thread": "tresume"},
                {"time": timeline._parse_ts("2026-12-28 16:46:01"), "kind": "call", "call_kind": "work", "party": "antigravity", "thread": "tresume", "wall_seconds": 1626.0, "ok": True},
                {"time": timeline._parse_ts("2026-12-29 03:38:59"), "kind": "call", "call_kind": "work", "party": "antigravity", "thread": "tresume", "wall_seconds": 709.0, "ok": True},
                {"time": timeline._parse_ts("2026-12-29 12:03:08"), "kind": "dispatch", "dispatch_id": "d2", "thread": "tresume"},
                {"time": timeline._parse_ts("2026-12-29 12:15:00"), "kind": "call", "call_kind": "work", "party": "antigravity", "thread": "tresume", "wall_seconds": 500.0, "ok": True},
            ]
            (root / ".agora" / "work_log.jsonl").write_text(
                "\n".join(json.dumps(e) for e in wl_entries) + "\n", encoding="utf-8",
            )
            data = timeline.build_timeline(root, thread, dispatch_id="d1")
            ai_steps = [s for s in data["steps"] if s["kind"] == "ai_round"]
            self.assertEqual(len(ai_steps), 2)
            self.assertEqual(ai_steps[0]["name"], "AI 第 1 輪（antigravity）")
            self.assertEqual(ai_steps[1]["name"], "AI 第 2 輪（antigravity）")

    def test_targeted_log_duration_parsed_from_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            thread = root / ".agora" / "threads" / "tlogs"
            ddir = thread / "dispatches" / "dlogs"
            ddir.mkdir(parents=True)
            (ddir / "test-20261228-100001.log").write_text(
                "Ran 7 tests in 12.242s\n\nOK\nRan 2 tests in 3.500s\n\nOK\n",
                encoding="utf-8",
            )
            (ddir / "test-20261228-100002.log").write_text(
                "=== 5 passed, 1 skipped in 4.20s ===\n",
                encoding="utf-8",
            )
            (ddir / "test-20261228-100003.log").write_text("no summary here\n", encoding="utf-8")
            data = timeline.build_timeline(root, thread, dispatch_id="dlogs")
            t_steps = [s for s in data["steps"] if s["kind"] == "targeted_test"]
            self.assertEqual(len(t_steps), 3)
            self.assertAlmostEqual(t_steps[0]["duration_seconds"], 15.742)
            self.assertAlmostEqual(t_steps[1]["duration_seconds"], 4.2)
            self.assertIsNone(t_steps[2]["duration_seconds"])
            self.assertIn("未知", t_steps[2]["flags"])


class TestIsolatedCheckGuard(unittest.TestCase):
    def _make_repo(self, tmp: str) -> Path:
        root = Path(tmp).resolve()
        _git(root, "init", "-q")
        _git(root, "config", "user.name", "t")
        _git(root, "config", "user.email", "t@t")
        (root / "tests").mkdir()
        (root / "tests" / "test_ok.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
            encoding="utf-8",
        )
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "init")
        return root

    def test_isolated_worker_check_exits_immediately_without_acquiring_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_repo(tmp)
            thread = root / ".agora" / "threads" / "tguard"
            thread.mkdir(parents=True)
            (thread / "progress.md").write_text("# progress\n", encoding="utf-8")
            meta = worktree.prepare(root, "disp-guard-1", ["**"], thread, worker="codex", title="guard")
            meta["commands"] = {"build": None, "check": [sys.executable, "-m", "unittest", "discover", "-s", "tests"]}
            worktree.save(meta)
            config.save(root, {"check": meta["commands"]["check"]})
            trust.grant(root)

            wt = Path(meta["worktree"])
            env = worktree.environment(meta)
            env[parties.LOCKED_ENV] = json.dumps(meta["commands"])
            env[parties.NESTED_ENV] = "1"

            err = io.StringIO()
            with patch.dict(os.environ, env, clear=False), \
                    patch.object(checkqueue, "acquire_slot", side_effect=AssertionError("should not acquire slot")), \
                    patch("sys.stderr", err):
                with self.assertRaises(SystemExit) as ctx:
                    cli.cmd_check(cli.Workspace(wt), argparse.Namespace(task=None))
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn(f"{cli.agora_cmd()} test", err.getvalue())
            self.assertIn("commit-message.md", err.getvalue())
            progress_text = (thread / "progress.md").read_text(encoding="utf-8")
            self.assertIn("略過隔離分派內完整驗證", progress_text)

    def test_legitimate_checks_still_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_repo(tmp)
            thread = root / ".agora" / "threads" / "tlegit"
            thread.mkdir(parents=True)
            (thread / "state.json").write_text(json.dumps({
                "topic": "legit",
                "parties": ["codex"],
                "messages": [],
                "relay": None,
            }), encoding="utf-8")
            meta = worktree.prepare(root, "disp-legit-1", ["**"], thread, worker="codex", title="legit")
            meta["commands"] = {"build": None, "check": [sys.executable, "-m", "unittest", "discover", "-s", "tests"]}
            worktree.save(meta)
            (thread / "state.json").write_text(json.dumps({
                "topic": "legit",
                "parties": ["codex"],
                "messages": [],
                "relay": meta,
            }), encoding="utf-8")
            config.save(root, {"check": meta["commands"]["check"]})
            trust.grant(root)
            worktree.setup_environment(meta)

            # 1. Agora 收尾（run_task_check）照常執行
            res = cli.run_task_check(meta)
            self.assertEqual(res["exit_code"], 0, res.get("output_tail"))

            # 2. 主持方 `agora check --task` 照常執行
            out = io.StringIO()
            with patch("sys.stdout", out):
                with self.assertRaises(SystemExit) as ctx:
                    cli.cmd_check(cli.Workspace(root), argparse.Namespace(task="tlegit"))
            self.assertEqual(ctx.exception.code, 0, out.getvalue())

            # 3. 非隔離分派（主工作區）接手方呼叫 `agora check` 照常執行
            out_non_iso = io.StringIO()
            with patch.dict(os.environ, {parties.NESTED_ENV: "1"}, clear=False), \
                    patch("sys.stdout", out_non_iso):
                with self.assertRaises(SystemExit) as ctx2:
                    cli.cmd_check(cli.Workspace(root), argparse.Namespace(task=None))
            self.assertEqual(ctx2.exception.code, 0, out_non_iso.getvalue())

    def test_targeted_timeout_hint_does_not_suggest_full_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            res = targeted.execute_commands(
                [[sys.executable, "-c", "import time; time.sleep(5)"]],
                root,
                "unittest",
                timeout=0.1,
            )
            self.assertTrue(res["timed_out"])
            self.assertIn("請縮小 test-targets.txt 或宣告完成交由收尾驗證", res["output"])
            self.assertNotIn("agora check", res["output"])


class _noop_ctx:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


if __name__ == "__main__":
    unittest.main()
