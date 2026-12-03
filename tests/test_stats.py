"""CLI 串流統計的離線契約測試；不啟動 AI、不查真實 session 或寫額度快取。"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agoralib import parties, shares


class TestCallStats(unittest.TestCase):
    def invoke(self, party, events, stats=None, error=None, inspect=None, replay_only=False, live=None,
               session_id=None, elapsed_seconds=None, **opts):
        if stats is not None:
            opts["_stats"] = stats

        def run(cmd, workspace, stdin, timeout, on_event, extra_env):
            if not replay_only:
                for event in events:
                    on_event(event)
                    if inspect:
                        inspect(event)
            if error:
                raise error
            wrapped = parties._RunEvents(events)
            if elapsed_seconds is not None:
                wrapped.elapsed_seconds = elapsed_seconds
            return wrapped, ""

        with patch.object(parties, "_run", run), \
                patch.object(parties.sandbox, "network_restricted", return_value=False), \
                patch.object(parties.sandbox, "is_codex_sandbox", return_value=False), \
                patch.object(parties.quota, "find_claude", return_value="claude"), \
                patch.object(parties.quota, "find_codex", return_value="codex"), \
                patch.object(parties, "find_agy", return_value="agy"), \
                patch.object(parties.quota, "update_codex_snapshot_from_session"), \
                patch.object(parties.quota, "write_claude_snapshot"):
            return parties.CALLERS[party]("test", session_id, opts, False, Path("."), 60, Path("."), live)

    @staticmethod
    def success(party, usage=None):
        if party == "claude":
            return [{"type": "result", "result": "OK", "session_id": "s", "usage": usage or {}}]
        if party == "antigravity":
            return [{"event": "result", "result": {"status": "SUCCESS", "response": "OK",
                                                     "conversation_id": "s", "usage": usage or {}}}]
        return [{"type": "thread.started", "thread_id": "s"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "OK"}},
                {"type": "turn.completed", "usage": usage or {}}]

    @staticmethod
    def partial(party):
        usage = {"input_tokens": 10, "output_tokens": 3, "cached_tokens": 2}
        if party == "claude":
            return {"type": "assistant", "message": {"id": "m", "model": "actual", "usage": usage,
                                                        "content": []}}
        if party == "antigravity":
            return {"event": "step_update", "step_update": {"step_type": "agent_response", "model": "actual",
                                                              "usage": usage}}
        return {"type": "turn.started", "model": "actual", "usage": usage}

    def test_success_cache_semantics_and_unchanged_return(self):
        cases = [
            ("claude", {"input_tokens": 10, "output_tokens": 3, "cache_read_input_tokens": 20,
                        "cache_creation_input_tokens": 5}, 38, 25, False, "claude:result.usage", "0s, $0.000"),
            ("codex", {"input_tokens": 30, "output_tokens": 3, "cached_input_tokens": 20},
             33, 20, True, "codex:turn.completed", "0s, 30+3 tokens"),
            ("antigravity", {"input_tokens": 30, "output_tokens": 3, "cached_tokens": 20, "total_tokens": 33},
             33, 20, None, "antigravity:result.usage", "0s, 33 tokens"),
        ]
        for party, usage, total, cached, included, source, meta in cases:
            with self.subTest(party=party):
                stats = {}
                result = self.invoke(party, self.success(party, usage), stats, elapsed_seconds=0.0)
                self.assertEqual(result, ("OK", "s", meta))
                self.assertEqual(stats["total_tokens"], total)
                self.assertEqual(stats["cached_tokens"], cached)
                self.assertIs(stats["cached_in_input"], included)
                self.assertIsNone(stats["includes_subagents"])
                self.assertEqual(stats["usage_source"], source)
                self.assertEqual(stats["token_scope"], "per_call")
                self.assertEqual(stats["wall_seconds"], 0.0)
                self.assertTrue(stats["complete"])

    def test_stats_are_updated_before_run_returns_or_raises(self):
        for party in parties.AI_PARTIES:
            for error in (subprocess.TimeoutExpired("fake", 60), OSError("broken pipe"), parties.CallError("bad")):
                with self.subTest(party=party, error=type(error).__name__):
                    stats = {}

                    def inspect(event):
                        self.assertEqual(stats["input_tokens"], 10)
                        self.assertEqual(stats["model"], "actual")
                        self.assertFalse(stats["complete"])

                    with self.assertRaises(type(error)):
                        self.invoke(party, [self.partial(party)], stats, error=error, inspect=inspect)
                    self.assertEqual(stats["output_tokens"], 3)
                    self.assertFalse(stats["complete"])

    def test_error_results_preserve_usage_and_denials(self):
        usage = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
        cases = [
            ("claude", [{"type": "result", "is_error": True, "usage": usage,
                         "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "bad"}}]}], True),
            ("antigravity", [{"event": "result", "result": {"status": "ERROR", "usage": usage,
                              "denied_actions": [{"action": "read_url"}]}}], True),
            ("codex", [{"type": "turn.failed", "usage": usage, "error": {"message": "failed"}}], True),
        ]
        for party, events, complete in cases:
            with self.subTest(party=party):
                stats = {}
                with self.assertRaises(parties.CallError) as caught:
                    self.invoke(party, events, stats)
                self.assertEqual(stats["total_tokens"], 12)
                self.assertIs(stats["complete"], complete)
                if party != "codex":
                    self.assertTrue(caught.exception.denied)

    def test_unknown_usage_and_requested_model_are_not_invented(self):
        for party in parties.AI_PARTIES:
            with self.subTest(party=party):
                stats = {}
                self.invoke(party, self.success(party), stats, model="requested-alias")
                for key in ("model", "input_tokens", "output_tokens", "cached_tokens", "total_tokens",
                            "cached_in_input", "includes_subagents", "usage_source"):
                    self.assertIsNone(stats[key], key)
                self.assertFalse(stats["complete"])

    def test_without_stats_keeps_opts_and_behavior(self):
        for party in parties.AI_PARTIES:
            with self.subTest(party=party):
                opts = {}
                # Also directly check the collector never inserts the opt-in key.
                parties._CallStats(opts, party).event(self.partial(party))
                self.assertEqual(opts, {})
                self.assertEqual(self.invoke(party, self.success(party))[0], "OK")

    def test_final_usage_replaces_partial_and_supports_nonstream_fallback(self):
        for party in parties.AI_PARTIES:
            for replay_only in (False, True):
                with self.subTest(party=party, replay_only=replay_only):
                    stats = {}
                    events = [self.partial(party)] + self.success(party, {"total_tokens": 40})
                    self.invoke(party, events, stats, replay_only=replay_only)
                    self.assertEqual(stats["total_tokens"], 40)
                    self.assertIsNone(stats["input_tokens"])
                    self.assertEqual(stats["model"], "actual")
                    self.assertTrue(stats["complete"])

    def test_final_without_usage_does_not_certify_partial_usage(self):
        for party in parties.AI_PARTIES:
            with self.subTest(party=party):
                stats = {}
                self.invoke(party, [self.partial(party)] + self.success(party), stats)
                self.assertEqual(stats["input_tokens"], 10)
                self.assertFalse(stats["complete"])

    def test_antigravity_unknown_cache_convention_does_not_guess_total(self):
        stats = {}
        self.invoke("antigravity", self.success("antigravity", {"input_tokens": 10, "output_tokens": 2,
                                                                 "cached_tokens": 5}), stats)
        self.assertIsNone(stats["total_tokens"])
        for included, total in ((True, 12), (False, 17)):
            self.invoke("antigravity", self.success("antigravity", {"input_tokens": 10, "output_tokens": 2,
                        "cached_tokens": 5, "cached_in_input": included, "includes_subagents": True}), stats)
            self.assertEqual(stats["total_tokens"], total)
            self.assertTrue(stats["includes_subagents"])

    def test_invalid_token_values_are_unknown_but_zero_is_known(self):
        for party in parties.AI_PARTIES:
            with self.subTest(party=party):
                stats = {}
                self.invoke(party, self.success(party, {"input_tokens": True, "output_tokens": "10",
                                  "cached_tokens": -1, "total_tokens": 0}), stats)
                self.assertEqual(stats["total_tokens"], 0)
                self.assertIsNone(stats["input_tokens"])
                self.assertIsNone(stats["output_tokens"])
                self.assertIsNone(stats["cached_tokens"])

    def test_claude_stream_messages_deduplicate_and_accumulate(self):
        stats = {}
        message = {"id": "m1", "model": "actual", "usage": {"input_tokens": 10, "output_tokens": 0,
                   "cache_read_input_tokens": 2, "cache_creation_input_tokens": 0}, "content": []}
        events = [
            {"type": "stream_event", "event": {"type": "message_start", "message": message}},
            {"type": "stream_event", "event": {"type": "message_delta", "usage": {"output_tokens": 3}}},
            {"type": "assistant", "message": {**message, "usage": {**message["usage"], "output_tokens": 3}}},
            {"type": "assistant", "message": {**message, "id": "m2"}},
            {"type": "assistant", "parent_tool_use_id": "child", "message": {
                "id": "child", "model": "child-model", "usage": {"input_tokens": 999}}},
        ]
        self.invoke("claude", events + self.success("claude"), stats)
        self.assertEqual((stats["input_tokens"], stats["output_tokens"], stats["cached_tokens"]), (20, 3, 4))
        self.assertEqual(stats["total_tokens"], 27)
        self.assertEqual(stats["model"], "actual")
        self.assertFalse(stats["complete"])

    def test_claude_tool_results_deduplicate(self):
        stats = {}
        tool = {"type": "tool_use", "name": "Agent", "id": "a"}
        events = [{"type": "stream_event", "event": {"type": "content_block_start", "content_block": tool}},
                  {"type": "assistant", "message": {"content": [tool, {**tool, "id": "b", "name": "Task"}]}},
                  {"type": "user", "message": {"content": [
                      {"type": "tool_result", "tool_use_id": "a"},
                      {"type": "tool_result", "tool_use_id": "b", "is_error": True},
                      {"type": "tool_result", "tool_use_id": "unrelated"}]}}]
        self.invoke("claude", events * 2 + self.success("claude"), stats)
        self.assertEqual(stats["subagents"], {"started": 2, "completed": 1, "failed": 1, "ids": ["a", "b"]})

    def test_claude_background_result_is_not_completion(self):
        stats = {}
        events = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Task", "id": "a"}]}},
                  {"type": "user", "tool_use_result": {"isAsync": True}, "message": {"content": [
                      {"type": "tool_result", "tool_use_id": "a"}]}}]
        self.invoke("claude", events + self.success("claude"), stats)
        self.assertEqual(stats["subagents"]["started"], 1)
        self.assertEqual(stats["subagents"]["completed"], 0)

    def test_antigravity_subagent_states_deduplicate(self):
        stats = {}
        events = [{"event": "step_update", "step_update": {"step_type": "subagent", "step_id": ident, "state": state}}
                  for ident, state in [("a", "ACTIVE"), ("a", "ACTIVE"), ("a", "DONE"), ("a", "DONE"),
                                       ("b", "ACTIVE"), ("b", "ERROR"), ("c", "ERROR")]]
        self.invoke("antigravity", events + self.success("antigravity"), stats)
        self.assertEqual(stats["subagents"], {"started": 2, "completed": 1, "failed": 2, "ids": ["a", "b", "c"]})

    def test_codex_spawn_success_is_separate_from_tool_and_agent_completion(self):
        stats = {}

        def collab(tool, status, receivers, states=None):
            return {"type": "item.completed", "item": {"type": "collab_tool_call", "id": "call",
                    "tool": tool, "status": status, "receiver_thread_ids": receivers, "agents_states": states or {}}}

        events = [collab("spawn_agent", "in_progress", []), collab("spawn_agent", "failed", []),
                  collab("spawn_agent", "completed", ["a", "b"]), collab("spawn_agent", "completed", ["a", "b"]),
                  collab("send_input", "completed", ["c"]), collab("resume_agent", "completed", ["c"]),
                  collab("wait", "completed", ["a", "b"], {"a": {"status": "completed"}, "b": {"status": "errored"}}),
                  collab("close_agent", "completed", ["c"], {"c": {"status": "shutdown"}})]
        self.invoke("codex", events * 2 + self.success("codex"), stats, subagents=False)
        self.assertEqual(stats["subagents"], {"started": 2, "completed": 1, "failed": 1, "ids": ["a", "b"]})

    def test_unobserved_differs_from_observable_zero(self):
        for party in parties.AI_PARTIES:
            with self.subTest(party=party):
                stats = {}
                collector = parties._CallStats({"_stats": stats}, party)
                collector.event({"unknown": "event"})
                self.assertIsNone(stats["subagents"])
                event = {"claude": {"type": "assistant", "message": {"content": []}},
                         "antigravity": {"event": "step_update", "step_update": {"step_type": "agent_response"}},
                         "codex": {"type": "item.started", "item": {"type": "command_execution"}}}[party]
                collector.event(event)
                self.assertEqual(stats["subagents"], {"started": 0, "completed": 0, "failed": 0, "ids": []})

    def test_antigravity_interrupted_result_and_live_behavior_unchanged(self):
        stats = {}
        live = Mock()
        result = {"status": "ERROR", "error": "The stream was interrupted", "response": "OK",
                  "usage": {"total_tokens": 12}}
        events = [{"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "OK"}},
                  {"event": "result", "result": result}]
        reply, _, meta = self.invoke("antigravity", events, stats, live=live)
        self.assertEqual(reply, "OK")
        self.assertIn(parties.STREAM_INTERRUPTED, meta)
        live.add_text.assert_called_once_with("OK")
        self.assertTrue(stats["complete"])
        self.assertEqual(stats["total_tokens"], 12)

    def test_final_stats_survive_timeout_after_final_event(self):
        for party in parties.AI_PARTIES:
            with self.subTest(party=party):
                stats = {}
                with self.assertRaises(subprocess.TimeoutExpired):
                    self.invoke(party, self.success(party, {"total_tokens": 12}), stats,
                                error=subprocess.TimeoutExpired("fake", 60))
                self.assertEqual(stats["total_tokens"], 12)
                self.assertTrue(stats["complete"])

    def test_subagent_progress_survives_timeout_for_every_cli(self):
        events = {
            "claude": {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Task", "id": "a"}]}},
            "antigravity": {"event": "step_update", "step_update": {
                "step_type": "subagent", "step_id": "a", "state": "ACTIVE"}},
            "codex": {"type": "item.completed", "item": {"type": "collab_tool_call", "tool": "spawn_agent",
                       "status": "completed", "receiver_thread_ids": ["a"]}},
        }
        for party, event in events.items():
            with self.subTest(party=party):
                stats = {}
                with self.assertRaises(subprocess.TimeoutExpired):
                    self.invoke(party, [event, event], stats, error=subprocess.TimeoutExpired("fake", 60))
                self.assertEqual(stats["subagents"], {"started": 1, "completed": 0, "failed": 0, "ids": ["a"]})

    def test_actual_models_from_init_and_result(self):
        for party, event in [
            ("claude", {"type": "system", "subtype": "init", "model": "actual"}),
            ("antigravity", {"event": "init", "model": "actual"}),
            ("codex", {"type": "thread.started", "thread_id": "s", "model": "actual"}),
        ]:
            with self.subTest(party=party):
                stats = {}
                self.invoke(party, [event] + self.success(party), stats, model="alias")
                self.assertEqual(stats["model"], "actual")
        stats = {}
        self.invoke("claude", [{"type": "result", "result": "OK", "modelUsage": {"actual": {}}}], stats)
        self.assertEqual(stats["model"], "actual")
        self.invoke("claude", [{"type": "result", "result": "OK", "modelUsage": {"one": {}, "two": {}}}], stats)
        self.assertIsNone(stats["model"])

    def test_partial_events_after_final_cannot_downgrade_final_usage(self):
        for party in parties.AI_PARTIES:
            with self.subTest(party=party):
                stats = {}
                collector = parties._CallStats({"_stats": stats}, party)
                for event in self.success(party, {"total_tokens": 40}):
                    collector.event(event)
                collector.event(self.partial(party))
                self.assertEqual(stats["total_tokens"], 40)
                self.assertTrue(stats["complete"])

    def test_antigravity_resumed_session_uses_wall_time_and_cumulative_scope(self):
        # 第一輪（新對話）：單輪口徑，使用實測秒數而非 provider duration_seconds
        stats1 = {}
        ev1 = [{"event": "result", "result": {
            "status": "SUCCESS", "response": "第一輪", "conversation_id": "conv-1",
            "duration_seconds": 15.0, "usage": {"total_tokens": 10000},
        }}]
        reply1, sid1, meta1 = self.invoke("antigravity", ev1, stats1, session_id=None, elapsed_seconds=4.2)
        self.assertEqual((reply1, sid1, meta1), ("第一輪", "conv-1", "4s, 10000 tokens"))
        self.assertEqual(stats1["token_scope"], "per_call")
        self.assertEqual(stats1["wall_seconds"], 4.2)
        self.assertEqual(stats1["provider_duration_seconds"], 15.0)
        self.assertEqual(stats1["session_id"], "conv-1")

        # 第二輪（接續同一對話）：meta 顯示本輪實測秒數與「對話累積」，不採用累積秒數也不相減
        stats2 = {}
        ev2 = [{"event": "result", "result": {
            "status": "SUCCESS", "response": "第二輪", "conversation_id": "conv-1",
            "duration_seconds": 12470.0, "usage": {"total_tokens": 98531},
        }}]
        reply2, sid2, meta2 = self.invoke("antigravity", ev2, stats2, session_id=sid1, elapsed_seconds=48.1)
        self.assertEqual((reply2, sid2, meta2), ("第二輪", "conv-1", "48s, 對話累積 98531 tokens"))
        self.assertEqual(stats2["token_scope"], "cumulative")
        self.assertEqual(stats2["wall_seconds"], 48.1)
        self.assertEqual(stats2["provider_duration_seconds"], 12470.0)
        self.assertEqual(stats2["total_tokens"], 98531)

    def test_claude_and_codex_use_measured_wall_time_and_preserve_provider_duration(self):
        claude_stats = {}
        claude_events = [{"type": "result", "result": "OK", "session_id": "cs-1",
                          "duration_ms": 900000, "total_cost_usd": 0.123,
                          "usage": {"input_tokens": 100, "output_tokens": 20}}]
        _, _, claude_meta = self.invoke("claude", claude_events, claude_stats,
                                        session_id="cs-1", elapsed_seconds=7.4)
        self.assertEqual(claude_meta, "7s, $0.123")
        self.assertEqual(claude_stats["wall_seconds"], 7.4)
        self.assertEqual(claude_stats["provider_duration_seconds"], 900.0)
        self.assertEqual(claude_stats["token_scope"], "per_call")

        codex_stats = {}
        codex_events = [
            {"type": "thread.started", "thread_id": "th-1"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "OK"}},
            {"type": "turn.completed", "usage": {"input_tokens": 120, "output_tokens": 30}},
        ]
        _, _, codex_meta = self.invoke("codex", codex_events, codex_stats,
                                       session_id="th-1", elapsed_seconds=12.6)
        self.assertEqual(codex_meta, "13s, 120+30 tokens")
        self.assertEqual(codex_stats["wall_seconds"], 12.6)
        self.assertIsNone(codex_stats["provider_duration_seconds"])
        self.assertEqual(codex_stats["token_scope"], "per_call")

        # Codex 沒有回報 usage 時仍顯示本輪秒數與未知 token
        codex_empty = {}
        _, _, empty_meta = self.invoke("codex", self.success("codex"), codex_empty, elapsed_seconds=4.0)
        self.assertEqual(empty_meta, "4s, 本輪 token 未知")
        self.assertEqual(codex_empty["token_scope"], "unknown")

    def test_unknown_token_scope_and_formatting(self):
        # 未告知是否續接時，Antigravity 口徑標 unknown
        stats = {}
        collector = parties._CallStats({"_stats": stats}, "antigravity")
        collector.event(self.success("antigravity", {"total_tokens": 500})[0])
        self.assertEqual(stats["token_scope"], "unknown")
        self.assertEqual(parties._format_agy_tokens(stats, {"total_tokens": 500}),
                         "本輪 token 未知（原始 500 tokens，口徑未知）")

        # 完全無 usage 時顯示本輪 token 未知
        no_usage = {}
        _, _, meta = self.invoke("antigravity", self.success("antigravity"), no_usage, elapsed_seconds=2.0)
        self.assertEqual(meta, "2s, 本輪 token 未知")
        self.assertEqual(no_usage["token_scope"], "unknown")

    def test_run_records_measured_elapsed_seconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            events, _ = parties._run([sys.executable, "-c", 'import json; print(json.dumps({"ok": True}))'],
                                     Path(tmp), "", 30)
            self.assertIsInstance(events.elapsed_seconds, float)
            self.assertGreaterEqual(events.elapsed_seconds, 0.0)

    def test_recent_usage_excludes_cumulative_and_unknown_from_tokens_7d(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Antigravity：第 1 輪單輪 10000；第 2、3 輪累積 25000、40000；另有一筆口徑未知 9999
            shares.record_call(root, "antigravity", "t1", "discussion", {
                "total_tokens": 10000, "token_scope": "per_call", "session_id": "conv-1",
                "wall_seconds": 4.2, "provider_duration_seconds": 15.0, "complete": True,
            }, True)
            shares.record_call(root, "antigravity", "t1", "discussion", {
                "total_tokens": 25000, "token_scope": "cumulative", "session_id": "conv-1",
                "wall_seconds": 30.0, "provider_duration_seconds": 5000.0, "complete": True,
            }, True)
            shares.record_call(root, "antigravity", "t1", "discussion", {
                "total_tokens": 40000, "token_scope": "cumulative", "session_id": "conv-1",
                "wall_seconds": 48.0, "provider_duration_seconds": 12470.0, "complete": True,
            }, True)
            shares.record_call(root, "antigravity", "t1", "discussion", {
                "total_tokens": 9999, "token_scope": "unknown", "complete": True,
            }, True)
            # Claude：兩筆單輪正常加總
            shares.record_call(root, "claude", "t1", "discussion", {
                "total_tokens": 300, "token_scope": "per_call", "complete": True,
            }, True)
            shares.record_call(root, "claude", "t1", "discussion", {
                "total_tokens": 500, "token_scope": "per_call", "complete": True,
            }, True)

            usage = shares.recent_usage(root, parties.AI_PARTIES)
            agy = usage["antigravity"]
            self.assertEqual(agy["tokens_7d"], 10000)
            self.assertEqual(agy["calls_7d"], 4)
            self.assertEqual(agy["calls_cumulative_tokens"], 2)
            self.assertEqual(agy["calls_unknown_scope"], 1)
            self.assertEqual(agy["calls_missing_tokens"], 3)

            claude = usage["claude"]
            self.assertEqual(claude["tokens_7d"], 800)
            self.assertEqual(claude["calls_7d"], 2)
            self.assertEqual(claude["calls_cumulative_tokens"], 0)
            self.assertEqual(claude["calls_unknown_scope"], 0)
            self.assertEqual(claude["calls_missing_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
