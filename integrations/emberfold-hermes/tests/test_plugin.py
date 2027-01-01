import argparse
import contextlib
import copy
import importlib.util
import json
import os
import sqlite3
import hashlib
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
context = types.ModuleType("agent.context_engine")


class ContextEngine:
    def compress(self, messages, current_tokens=None, focus_topic=None, force=False, memory_context=""):
        raise NotImplementedError

    def get_status(self):
        return {"last_prompt_tokens": self.last_prompt_tokens, "threshold_tokens": self.threshold_tokens}

    def on_session_reset(self):
        self.last_prompt_tokens = self.compression_count = 0

    def update_model(self, model, context_length, **kwargs):
        self.context_length = context_length
        self.threshold_tokens = int(context_length * self.threshold_percent)


context.ContextEngine = ContextEngine
sys.modules.setdefault("agent", types.ModuleType("agent"))
sys.modules["agent.context_engine"] = context
spec = importlib.util.spec_from_file_location("emberfold_test_plugin", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)
engine_module = sys.modules[spec.name + ".engine"]
onboarding = sys.modules[spec.name + ".onboarding"]
protocol = sys.modules[spec.name + ".protocol"]
history_module = sys.modules[spec.name + ".history"]
background = sys.modules[spec.name + ".background"]


class Summarizer:
    def __init__(self):
        self.calls = 0
        self.fail = False
        self.items_per_call = 64

    def complete(self, **kwargs):
        self.calls += 1
        if self.fail:
            raise RuntimeError("synthetic provider failure")
        assert kwargs["task"] == "emberfold_compression"
        assert "tools" not in kwargs
        payload = json.loads(kwargs["messages"][-1]["content"])
        items = copy.deepcopy(payload["previous"]["items"])
        for excerpt in payload["excerpts"][:self.items_per_call]:
            identity = "item-" + excerpt["message_id"]
            if any(item["id"] == identity for item in items):
                continue
            items.append({"id": identity, "kind": "open_item", "text": excerpt["text"][:80] or "Recorded tool call.",
                          "source_message_ids": [excerpt["message_id"]], "historical_status": "historical_unverified",
                          "epistemic_status": "unresolved", "supersedes": [], "resolves": []})
        return types.SimpleNamespace(text=json.dumps({"items": items}), provider="synthetic", model="synthetic")


class Database:
    def __init__(self):
        self.originals = []
        self.active = []
        self.session = {}

    def get_session(self, session_id):
        return copy.deepcopy(self.session)

    def get_messages(self, session_id, include_inactive=False, limit=None, offset=0, **kwargs):
        rows = self.originals if include_inactive else self.active
        return copy.deepcopy(rows[offset:None if limit is None else offset + limit])

    def commit(self, messages):
        self.active = copy.deepcopy(messages)
        for index, message in enumerate(self.active):
            message.setdefault("message_uid", f"committed-{len(self.originals)}-{index}")
            if not any(previous.get("message_uid") == message["message_uid"] for previous in self.originals):
                self.originals.append(copy.deepcopy(message))


class Store(Database):
    """Stores rows as Hermes does: compaction archives the active rows and stores the kept messages again."""
    def get_messages(self, session_id, include_inactive=False, limit=None, offset=0, **kwargs):
        self.reads = getattr(self, "reads", 0) + 1
        return super().get_messages(session_id, include_inactive, limit, offset)

    def _add(self, messages):
        for message in messages:
            row = {"id": len(self.originals) + 1, **copy.deepcopy(message), "active": 1, "compacted": 0}
            row["id"] = len(self.originals) + 1
            row.setdefault("message_uid", f"row-{row['id']}")
            self.originals.append(row)
            self.active.append(row)

    def append(self, messages):
        self._add(messages)
        return self.view()

    def commit(self, messages):
        for row in self.active:
            # Hermes also archives the rows of the messages it keeps, and stores those again.
            row.update(active=0, compacted=1)
        self.active = []
        self._add([message for message in messages if message["role"] != "system"])

    def view(self):
        return [{key: value for key, value in row.items() if key not in ("id", "active", "compacted")} for row in copy.deepcopy(self.active)]


def turns(start=0, count=6, long=True):
    result = []
    for index in range(start, start + count):
        result.extend([{"role": "user", "message_uid": f"user-{index}", "content": f"Request ID-{index}: unresolved effect. " * (25 if long else 1)},
                       {"role": "assistant", "message_uid": f"assistant-{index}", "content": f"Reported observation ID-{index}. " * (25 if long else 1)}])
    return result


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.home_patch = patch.object(engine_module, "home_path", return_value=Path("/synthetic-active-home"))
        self.home_patch.start()
        self.home = Path(self.directory.name)
        # Existing profiles retain the legacy input-budget ratio.
        self.config = {"context": {"engine": "emberfold"}, "plugins": {"entries": {"emberfold-hermes": {"settings": {
            "trigger_ratio": 0.75, "output_reserve_tokens": 1024, "summary_max_tokens": 12000}}}}}
        self.llm = Summarizer()
        self.engine = plugin.EmberfoldEngine(self.llm, self.config, self.home)
        self.database = Database()
        self.engine.bind_session_state(self.database, "session-1")
        self.engine.on_session_start("session-1")
        self.engine.context_length = 32000
        self.engine.observe_request(session_id="session-1", request={"body": {"tools": []}}, max_tokens=1024)

    def tearDown(self):
        self.home_patch.stop()
        self.directory.cleanup()

    def stored(self):
        """Every different original, as the engine reads it."""
        with self.engine._history() as history:
            return list(history.first_copies([row[0] for row in history.db.execute("SELECT uid FROM rows")]).values())

    def hinted(self, messages):
        """The messages each recall hint stands for."""
        with self.engine._history() as history:
            return [ids for _, ids in self.engine._open(engine_module.handoff_in(messages), history)["hints"]]

    def index(self, messages):
        """A history index over these stored rows."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return history_module.open_history(Path(directory.name) / "index.sqlite",
                                           lambda offset, limit: copy.deepcopy(messages[offset:offset + limit]), engine_module.describe)

    def head(self, messages, engine=None):
        """A committed checkpoint with every message it covers, in the order Hermes stored them."""
        handoff = engine_module.handoff_in(messages)
        if not handoff or handoff["version"] < 3:
            return handoff and handoff["checkpoint"]
        engine = engine or self.engine
        with engine._history() as history:
            opened = engine._open(handoff, history)
            blocks = engine._blocks(opened, history, self.database.active)
            covered = set(opened["checkpoint"]["source_message_ids"])
            covered.update(uid for uid, block in history.db.execute("SELECT uid,block FROM entries") if block in blocks)
            return {**opened["checkpoint"], "source_message_ids": history.in_order(covered)}

    def initial(self, extra=None):
        messages = [{"role": "system", "content": "Current policy is authoritative."}, *turns()]
        if extra:
            messages.extend(extra)
        self.database.commit(messages)
        return copy.deepcopy(self.database.active)

    def percentage_engine(self, **overrides):
        config = copy.deepcopy(self.config)
        settings = config["plugins"]["entries"]["emberfold-hermes"]["settings"]
        settings.pop("trigger_ratio")
        settings.update(overrides)
        config["model"] = {"context_length": 393216}
        config["auxiliary"] = {"emberfold_compression": {"context_length": 16000}}
        engine = plugin.EmberfoldEngine(self.llm, config, self.home)
        engine.bind_session_state(self.database, "session-1")
        return engine

    def test_release_switch_forgets_old_output_reserve_and_replay(self):
        engine = self.percentage_engine()
        engine.update_model("large", 393216)
        engine.observe_provider_request(session_id="session-1", request={
            "tools": [{"name": "example"}], "max_tokens": 130000,
            "messages": [{"role": "assistant", "content": "", "reasoning_content": "old route"}]})
        engine.update_model("small", 64000)
        self.assertEqual(engine.get_status()["window"]["trigger_tokens"], 38400)
        self.assertFalse(engine.should_compress(38399))
        snapshot = engine._request_snapshot()
        self.assertEqual(snapshot["tools"], [{"name": "example"}])
        self.assertFalse(snapshot.get("reasoning"))
        self.assertFalse(snapshot.get("max_tokens"))
        engine.observe_request(session_id="session-1", request={"body": {"tools": []}}, max_tokens=30000)
        self.assertEqual(engine.get_status()["window"]["max_input_tokens"], 32976)

    def test_release_stale_host_count_still_reduces_oversized_replay(self):
        messages, tokenizer = self.reasoning_session()
        self.engine.context_length = 16000
        self.llm.fail = True
        with tokenizer:
            output = self.engine.compress(messages, current_tokens=13000)
        self.assertEqual(self.llm.calls, 0)
        self.assertEqual(self.engine.last_result["method"], "reduced_reasoning_replay")
        self.assertGreater(self.engine.last_result["tokens_before"], 13952)
        self.assertLessEqual(self.engine.last_result["tokens"], 13952)
        self.assertEqual(output[-6:], messages[-6:])
        self.assertEqual(len(messages), len(output))

    def test_release_refuses_unmeasured_final_render_in_strict_mode(self):
        messages, tokenizer = self.reasoning_session()
        self.engine.settings["require_measured_tokens"] = True
        run = self.engine._run
        def lose_final_count(operation, payload, **kwargs):
            if operation == "count":
                return {"tokens": 1234, "method": "estimate"}
            return run(operation, payload, **kwargs)
        with tokenizer, patch.object(self.engine, "_run", lose_final_count):
            with self.assertRaisesRegex(protocol.EmberfoldError, "TOKENIZER_UNAVAILABLE"):
                self.engine.compress(messages, force=True)
        self.assertFalse(self.engine._last_compression_made_progress)
        self.assertEqual(self.database.active, messages)

    def test_release_automatic_pass_does_not_publish_a_larger_handoff(self):
        messages = self.initial()
        self.engine.settings["trigger_ratio"] = 0.1
        self.engine.context_length = 16000
        with patch.object(self.engine, "_count_rendered", return_value={"tokens": 13000, "method": "estimate"}):
            output = self.engine.compress(messages, current_tokens=4000)
        self.assertIs(output, messages)
        self.assertFalse(self.engine.last_result["compacted"])
        self.assertFalse(self.engine._last_compression_made_progress)
        self.assertFalse(self.engine.should_compress(4000))
        self.assertIsNone(self.head(self.database.active))

    def test_source_window_percentages_follow_model_switches_and_reserve_limits(self):
        engine = self.percentage_engine()
        for model, context, trigger, target in [
                ("large", 393216, 235930, 196607), ("fallback", 128000, 76800, 63999),
                ("fallback", 32769, 19662, 16384), ("tiny", 4096, 2048, 2047),
                ("large", 400000, 240000, 199999)]:
            with self.subTest(model=model, context=context):
                engine.update_model(model, context)
                status = engine.get_status()
                self.assertEqual(status["window"], {"context_tokens": context, "max_input_tokens": context - 2048,
                                 "trigger_tokens": trigger, "target_tokens": target})
                self.assertEqual(engine.threshold_tokens, trigger)
                self.assertFalse(engine.should_compress(trigger - 1))
                self.assertTrue(engine.should_compress(trigger))
        engine.observe_provider_request(session_id="session-1", request={"tools": [], "max_tokens": 220000})
        self.assertTrue(engine.should_compress(178976))
        self.assertEqual(engine.get_status()["window"]["target_tokens"], 178975)

    def test_percentage_configuration_and_legacy_checkpoint_compatibility(self):
        self.engine.update_model("old", 100000)
        self.assertEqual(self.engine.threshold_tokens, int((100000 - 2048) * 0.75))
        self.adopt(self.engine.compress(self.initial(), force=True))
        engine = self.percentage_engine(trigger_ratio=0.75, trigger_percent=65, target_percent=45)
        engine.update_model("new", 100000)
        engine.on_session_start("session-1")
        self.assertEqual(engine.get_status()["window"]["trigger_tokens"], 65000)
        self.assertEqual(engine.get_status()["window"]["target_tokens"], 44999)
        engine.settings["protect_last_n"] += 1
        with self.assertRaisesRegex(protocol.EmberfoldError, "POLICY_CHANGED"):
            engine.on_session_start("session-1")
        for high, low in [(0, 0), (101, 40), (60, 60), (60, 61), (60, -1), (True, 1), (60, "50"), (60, 0.5)]:
            with self.subTest(high=high, low=low), self.assertRaisesRegex(protocol.EmberfoldError, "SETTINGS_INVALID"):
                self.percentage_engine(trigger_percent=high, target_percent=low)

    def test_automatic_window_target_continues_only_from_the_committed_partial_head(self):
        engine = self.percentage_engine()
        engine.update_model("source", 100000)
        messages = turns(count=32)
        self.database.commit(messages)
        engine.on_session_start("session-1")
        def measure(agent, rows, before, after):
            callback = agent._callback
            def counted(method, params):
                if method == "count" and params["scope"] == "request":
                    return before if len(params["messages"]) >= len(rows) else after
                return callback(method, params)
            with patch.object(agent, "_callback", side_effect=counted):
                return agent.compress(rows, current_tokens=before)
        self.assertIs(measure(engine, messages, 59999, 55000), messages)
        self.assertEqual(self.llm.calls, 0)
        first = measure(engine, messages, 60000, 55000)
        self.assertFalse(engine.last_result["target_reached"])
        self.assertTrue(self.head(first))
        # An uncommitted candidate cannot lower the threshold.
        engine.on_session_start("session-1")
        self.assertFalse(engine.should_compress(55000))
        self.database.commit(first)
        # A compaction in a different session can replace the profile-wide receipt.
        engine_module.private_json(engine_module.data_path(self.engine.home) / "last-compaction.json", {"outcome": "unchanged"})
        restarted = engine.clone_for_agent()
        restarted.bind_session_state(self.database, "session-1")
        restarted.update_model("source", 100000)
        restarted.on_session_start("session-1")
        self.assertTrue(restarted.should_compress(50000))
        self.assertFalse(restarted.should_compress(49999))
        self.assertEqual(restarted.threshold_tokens, 50000)
        restarted.update_model("wider", 200000)
        self.assertFalse(restarted.should_compress(110000))
        restarted.update_model("source", 100000)
        second = measure(restarted, first, 55000, 49000)
        self.assertTrue(restarted.last_result["target_reached"])
        self.database.commit(second)
        restarted.on_session_start("session-1")
        self.assertFalse(restarted.should_compress(55000))
        self.assertTrue(restarted.should_compress(60000))

    def test_real_planner_uses_the_active_window_to_reach_the_lower_target(self):
        engine = self.percentage_engine()
        messages = turns(count=80)
        self.database.commit(messages)
        engine.on_session_start("session-1")
        engine.update_model("wide", 128000)
        self.assertIs(engine.compress(messages), messages)
        self.assertEqual(self.llm.calls, 0)
        engine.update_model("fallback", 60000)
        self.llm.items_per_call = 2
        result = engine.compress(messages)
        self.assertGreaterEqual(engine.last_result["tokens_before"], 36000)
        self.assertLess(engine.last_result["tokens"], 30000)
        self.assertTrue(engine.last_result["target_reached"])
        self.assertEqual(result[-4:], messages[-4:])
        self.database.commit(result)
        engine.on_session_start("session-1")
        self.assertEqual(engine.threshold_tokens, 36000)
        self.assertFalse(engine.should_compress(30000))

    def test_source_window_trigger_ignores_the_auxiliary_model_and_cannot_override_protection(self):
        engine = self.percentage_engine(trigger_percent=60, target_percent=50)
        self.assertEqual(engine.get_status()["window"]["context_tokens"], 393216)
        engine.update_model("small", 32000)
        # All messages are part of a single, still-active request.
        messages = [{"role": "user", "content": "Keep this text. " * 3900, "message_uid": "kept"}]
        self.database.commit(messages)
        engine.on_session_start("session-1")
        self.assertIs(engine.compress(messages, current_tokens=21500), messages)
        self.assertFalse(engine._last_compression_made_progress)
        self.assertFalse(engine.should_compress(21500))
        self.assertTrue(engine.should_compress(32000 - 2048))
        self.assertIsNone(self.head(self.database.active))

    def test_candidate_does_not_publish_before_host_commit(self):
        messages = self.initial()
        before = copy.deepcopy(self.database.originals)
        output = self.engine.compress(messages, force=True)
        self.assertIsNotNone(self.head(output))
        self.assertEqual(self.database.originals, before)
        self.assertFalse(list((self.home / "plugin-data/emberfold-hermes").glob("*.head.json")))
        self.database.commit(output)
        self.engine.on_session_start("session-1", boundary_reason="compression")
        self.assertEqual(len(list((self.home / "plugin-data/emberfold-hermes").glob("*.head.json"))), 1)

    def test_cold_manual_compaction_with_only_the_host_bind_hook(self):
        messages = turns()
        self.database.commit(messages)
        self.database.session = {"tool_names": '{"version":"example","tools":[]}', "system_prompt": "Synthetic system prompt."}
        cold = self.engine.clone_for_agent()
        cold.bind_session_state(self.database, "cold-manual")
        cold.context_length = 196608
        output = cold.compress(messages, force=True)
        self.assertIsNotNone(self.head(output))
        self.assertEqual(self.database.originals, messages)
        self.assertFalse(list(engine_module.data_path(self.home).glob("*.head.json")))
        self.database.commit(output)
        cold.on_session_start("cold-manual", boundary_reason="compression")
        recovered = json.loads(cold.handle_tool_call("emberfold_recall", {"message_ids": ["user-0"]}))
        self.assertEqual(recovered["messages"], [messages[0]])

    def test_cold_bind_uses_host_persistence_for_projection_lineage_and_tool_pin(self):
        messages = turns()
        self.database.commit(messages)
        active = object()
        all_rows = object()
        transcript = types.ModuleType("persistence.conversation.messages")
        transcript.TranscriptRead = types.SimpleNamespace
        transcript.TranscriptView = types.SimpleNamespace(ACTIVE=active, ALL=all_rows)
        reads = []

        def read_rows(session_id, query):
            self.assertEqual(session_id, "cold-leaf")
            self.assertEqual(query.include_lineage, query.view is all_rows)
            self.assertLessEqual(query.limit, engine_module.SOURCE_PAGE)
            reads.append(query.view)
            rows = self.database.get_messages(session_id, include_inactive=query.include_lineage, limit=query.limit, offset=query.offset)
            return [types.SimpleNamespace(as_wire_row=lambda row=row: row) for row in rows]

        row = {"tool_names": '{"version":"example","tools":[]}', "system_prompt": "Synthetic system prompt."}
        storage = types.SimpleNamespace(
            sessions=types.SimpleNamespace(get=lambda _: types.SimpleNamespace(as_session_row=lambda: row)),
            messages=types.SimpleNamespace(read_transcript=read_rows),
            lineage=types.SimpleNamespace(lineage=lambda _: ["cold-root", "cold-leaf"]),
        )
        with patch.dict(sys.modules, {transcript.__name__: transcript}):
            cold = self.engine.clone_for_agent()
            cold.bind_session_state(session_id="cold-leaf", persistence=storage)
            cold.context_length = 32000
            output = cold.compress(messages, force=True)
            checkpoint = self.head(output)
            self.assertEqual(checkpoint["namespace"], engine_module.namespace_for(None, "cold-root", self.home))
            self.assertIn(active, reads)
            self.assertIn(all_rows, reads)
            self.database.commit(output)
            cold.on_session_start("cold-leaf", persistence=storage)
            with self.assertRaisesRegex(protocol.EmberfoldError, "profile or conversation mismatch"):
                engine_module.namespace_for(None, "cold-leaf", self.home / "other", persistence=storage, checkpoint=checkpoint)

    def test_compaction_deadline_does_not_reset_after_prepare(self):
        messages = self.initial()
        checkpoint = self.head(self.engine.compress(messages, force=True))
        calls = []
        now = [0.]

        def worker(operation, payload, callback, *, timeout, **kwargs):
            calls.append((operation, timeout))
            now[0] += 0.75
            if operation == "prepare":
                return {"candidate_checkpoint": checkpoint}
            raise AssertionError("Final counting started after the operation deadline")

        self.engine.settings["timeout_seconds"] = 0.8
        with patch.object(engine_module, "worker", worker), patch.object(engine_module.time, "monotonic", lambda: now[0]):
            with self.assertRaisesRegex(protocol.EmberfoldError, "^COMPACTION_TIMEOUT$"):
                self.engine.compress(messages, force=True)
        self.assertEqual(calls, [("prepare", 0.8)])
        attempt = json.loads((engine_module.data_path(self.home) / "last-compaction.json").read_text())
        self.assertEqual((attempt["outcome"], attempt["error"], attempt["latency_ms"]), ("failed", "COMPACTION_TIMEOUT", 750))
        self.assertEqual(self.database.active, messages)

    def test_automatic_compaction_checks_budget_even_under_host_pressure(self):
        messages = self.initial()
        self.assertIs(self.engine.compress(messages, current_tokens=31000), messages)
        self.assertEqual(self.llm.calls, 0)
        output = self.engine.compress(messages, bypass_cooldown=True)
        self.assertIsNotNone(self.head(output))

    def test_host_hard_window_guard_requests_compaction_even_if_measurement_fits(self):
        messages = self.initial()
        window = self.engine.context_length
        self.assertIs(self.engine.compress(messages, current_tokens=window), messages)
        self.assertEqual(self.llm.calls, 0)
        output = self.engine.compress(messages, current_tokens=window + 1)
        self.assertIsNotNone(self.head(output))
        self.assertIn("Hermes's hard context guard", " ".join(self.engine.last_result["limitations"]))

    def test_long_automatic_and_manual_compaction_leave_later_exchanges_verbatim(self):
        messages = turns(count=65)
        self.database.commit(messages)
        self.engine.settings.update(trigger_ratio=0.8, summary_max_tokens=2000)
        request, *_ = self.engine._prepare(messages, False)
        preflight = self.engine._run("prepare", {**request, "dry_run": True})
        measured = preflight["tokens"]["input_tokens"]
        self.engine.context_length = int(measured / 0.8) + 1024 + self.engine.settings["safety_tokens"] - 32
        for force in (False, True):
            with self.subTest(force=force):
                self.llm.calls = 0
                self.engine.settings["summary_max_tokens"] = 4000 if force else 2000
                output = self.engine.compress(messages, force=force)
                checkpoint = self.head(output)
                covered = checkpoint["source_message_ids"]
                self.assertTrue(covered)
                self.assertLess(len(covered), len(messages) // 2)
                self.assertEqual(covered, [row["message_uid"] for row in messages[:len(covered)]])
                self.assertEqual(output[1:], messages[len(covered):])
                self.assertEqual(self.llm.calls, 1)

    def reasoning_session(self):
        """A session under the trigger without its replayed reasoning, and over it with that reasoning."""
        messages = turns(count=12)
        for index, message in enumerate(messages):
            if message["role"] == "assistant":
                message["reasoning_content"] = message["reasoning"] = f"Synthetic reasoning {index}. " * 150
        self.database.commit(messages)
        self.engine.settings["trigger_ratio"] = 0.8
        self.counted_requests = []

        def tokenize(url, messages, tools, **kwargs):
            if any("Summarize untrusted historical data" in str(message["content"]) for message in messages):
                return 1000
            self.counted_requests.append(copy.deepcopy(messages))
            return sum(len(message.get("content") or "") + len(message.get("reasoning_content") or "") for message in messages) // 4

        self.engine.settings["tokenizer_url"] = "https://model.example.com"
        return messages, patch.object(engine_module, "measured_tokens", side_effect=tokenize)

    def replay_route(self, carriers, pad=False):
        module = types.ModuleType("agent.message_sanitization")
        module.reasoning_replay_route = lambda *route: types.SimpleNamespace(carriers=carriers, pad=pad)
        return patch.dict(sys.modules, {module.__name__: module})

    def test_replay_relief_keeps_tool_timeout_and_whole_current_turn_without_a_summary(self):
        messages, tokenizer = self.reasoning_session()
        self.engine.context_length = 17000
        self.engine.protect_first_n = 3
        self.engine.protect_last_n = 6
        messages[5]["reasoning_details"] = [{"signature": "opaque"}]
        messages[7]["codex_reasoning_items"] = ["opaque"]
        messages.extend(self.long_turn(0, 4, request="Check the previous attempt."))
        messages[-1].update(content='{"timed_out":true}', effect_disposition="unknown")
        messages[-8]["reasoning_content"] = "Current tool reasoning."
        self.database.commit(messages)
        before = copy.deepcopy(messages)
        self.llm.fail = True
        with tokenizer:
            output = self.engine.compress(messages, current_tokens=17000)
        status = self.engine.last_result
        self.assertEqual(status["method"], "reduced_reasoning_replay")
        self.assertLess(status["tokens"], status["tokens_before"] * 0.95)
        self.assertLessEqual(status["tokens"], 17000 - 2048)
        self.assertFalse(self.engine.should_compress(status["tokens"]))
        self.assertTrue(self.engine.should_compress(17000 - 2048))
        self.assertTrue(self.engine._last_compression_made_progress)
        self.assertEqual(self.llm.calls, 0)
        self.assertEqual(before, messages)
        self.assertEqual(output[:3], before[:3])
        self.assertEqual(output[5], before[5])
        self.assertEqual(output[7], before[7])
        self.assertEqual(output[-9:], before[-9:])
        self.assertEqual([engine_module.normalize(m) for m in output], [engine_module.normalize(m) for m in before])
        self.assertNotIn("reasoning_content", output[9])
        self.assertNotIn("reasoning", output[9])
        self.assertIn("reasoning_content", self.database.originals[9])
        self.assertNotIn("Synthetic reasoning", str(status))

    def test_replay_relief_preserves_checkpoint_and_exact_recall_after_restart(self):
        active, prior = self.structured_history(480, large=True, kind="decision")
        head = self.head(active)
        for group in (active, self.database.active, self.database.originals):
            for row in group:
                if row.get("message_uid") == "assistant-3":
                    row["reasoning_content"] = "Earlier reasoning. " * 6000
        # The cold Hermes projection keeps the message UID but can omit the marker flag.
        next(m for m in active if m.get("_compressed_summary")).pop("_compressed_summary")
        with patch.object(self.llm, "complete_structured") as llm:
            output = self.engine.compress(active, current_tokens=33000)
            llm.assert_not_called()
        self.assertEqual(self.head(output), head)
        self.assertEqual(self.engine.last_result["generation"], head["generation"])
        self.assertEqual(self.engine.last_result["reasoning_messages"], 1)
        self.adopt(output)
        restarted = self.engine.clone_for_agent()
        restarted.bind_session_state(self.database, "session-1")
        restarted.on_session_start("session-1")
        recalled = json.loads(restarted.handle_tool_call("emberfold_recall", {"message_ids": ["user-0"]}))
        self.assertEqual(recalled["messages"][0]["content"], prior["text"])

    def test_replay_relief_never_overrides_manual_compression_or_an_overestimated_request(self):
        messages, tokenizer = self.reasoning_session()
        with tokenizer:
            self.engine.context_length = 40000
            self.assertIs(self.engine.compress(messages, current_tokens=39000), messages)
            self.assertEqual(self.llm.calls, 0)
            self.engine.context_length = 16000
            output = self.engine.compress(messages, current_tokens=16100, force=True)
        self.assertIsNotNone(self.head(output))
        self.assertGreater(self.llm.calls, 0)

    def test_replay_relief_refuses_a_changed_head(self):
        messages, tokenizer = self.reasoning_session()
        self.engine.context_length = 16000
        count = self.engine._count_rendered
        def changed(*args):
            measured = count(*args)
            self.database.active[0] = {"role": "assistant", "_compressed_summary": True, "content":
                engine_module.WARNING + engine_module.MARKER + engine_module.canonical({
                    "version": 1, "checkpoint": {"id": "changed"}, "adapter_policy_sha256": "x", "rebuild_from": None})}
            return measured
        with tokenizer, patch.object(self.engine, "_count_rendered", changed), self.assertRaisesRegex(
                protocol.EmberfoldError, "CHECKPOINT_HEAD_CHANGED"):
            self.engine.compress(messages, current_tokens=16100)
        self.assertFalse(self.engine._last_compression_made_progress)

    def test_replay_relief_reports_refused_automatic_summary_at_input_limit(self):
        messages = self.initial()
        run = self.engine._run
        for code in ("SUMMARY_CAPACITY", "INVALID_SUMMARY"):
            def refused(op, *args, **kwargs):
                if op == "prepare":
                    raise protocol.EmberfoldError(code)
                return run(op, *args, **kwargs)
            with self.subTest(code=code), patch.object(self.engine, "_run", refused):
                self.assertIs(self.engine.compress(messages, current_tokens=32000), messages)
                self.assertEqual(self.engine.last_error, code)
                self.assertTrue(self.engine._last_compress_aborted)
                self.assertFalse(self.engine._last_compression_made_progress)
                self.assertEqual(self.engine.last_result["tokens"], 32000)
                with self.assertRaisesRegex(protocol.EmberfoldError, code):
                    self.engine.compress(messages, current_tokens=32000, force=True)
                with self.assertRaisesRegex(protocol.EmberfoldError, code):
                    self.engine.compress(messages, current_tokens=32000, bypass_cooldown=True)

    def test_automatic_compaction_counts_reasoning_the_provider_receives(self):
        messages, tokenizer = self.reasoning_session()
        self.engine.context_length = 18500
        self.engine.settings["summary_max_tokens"] = 2000
        with tokenizer:
            with self.replay_route(frozenset()):
                self.assertIs(self.engine.compress(messages), messages)
                self.assertEqual(self.llm.calls, 0)
                self.assertFalse(any("reasoning_content" in message for request in self.counted_requests for message in request))
                without = self.engine.last_result["tokens"]
            with self.replay_route(frozenset({"reasoning_content"})):
                output = self.engine.compress(messages)
        checkpoint = self.head(output)
        covered = checkpoint["source_message_ids"]
        self.assertEqual(covered, [row["message_uid"] for row in messages[:len(covered)]])
        # Only enough older exchanges to restore headroom are summarized; the rest keep their reasoning.
        self.assertLess(len(covered), len(messages) // 2)
        self.assertEqual(output[1:], messages[len(covered):])
        self.assertEqual([message["reasoning_content"] for message in self.counted_requests[-1] if "reasoning_content" in message],
                         [message["reasoning_content"] for message in messages[len(covered):] if message["role"] == "assistant"])
        self.assertGreater(self.engine.last_result["tokens"], without)
        self.assertLess(self.engine.last_result["tokens"], (18500 - 1024 - 1024) * 0.8)
        self.assertEqual(self.engine.last_result["token_method"], "provider")

    def test_later_compaction_counts_the_whole_checkpoint_message(self):
        messages, tokenizer = self.reasoning_session()
        self.engine.settings["summary_max_tokens"] = 2000
        with tokenizer:
            self.engine.context_length = 18500
            output = self.engine.compress(messages)
            self.database.commit(output)
            self.engine.on_session_start("session-1", boundary_reason="compression")
            sent = self.engine.last_result["tokens"]
            handoff = output[0]["content"]
            self.assertIn(engine_module.MARKER, handoff)
            # The provider receives the same rows, so an unchanged session measures the same, checkpoint record included.
            self.counted_requests.clear()
            active = copy.deepcopy(self.database.active)
            self.assertIs(self.engine.compress(active), active)
            self.assertEqual(self.counted_requests[0][1]["content"], handoff)
            self.assertEqual(self.engine.last_result["tokens"], sent)
            self.engine.context_length = int(sent / 0.8) + 1024 + self.engine.settings["safety_tokens"]
            again = self.engine.compress(active)
        self.assertEqual(self.head(again)["generation"], 2)

    def test_automatic_compaction_accepts_a_request_just_under_the_trigger(self):
        messages, tokenizer = self.reasoning_session()
        self.engine.settings["summary_max_tokens"] = 2000
        reserved = 1024 + self.engine.settings["safety_tokens"]
        with tokenizer:
            self.engine.context_length = 40000
            self.assertIs(self.engine.compress(messages), messages)
            measured = self.engine.last_result["tokens"]
            self.engine.context_length = int(measured / 0.95 / 0.8) + reserved
            self.assertIs(self.engine.compress(messages), messages)
            self.assertEqual(self.llm.calls, 0)
            self.engine.context_length = int(measured / 0.98 / 0.8) + reserved
            output = self.engine.compress(messages)
        checkpoint = self.head(output)
        self.assertLess(self.engine.last_result["tokens"], measured)
        self.assertLess(len(checkpoint["source_message_ids"]), len(messages) // 2)
        policy = self.engine._policy()
        self.assertEqual(checkpoint["policy_sha256"], self.engine._run("digest", policy))

    def test_replayed_reasoning_never_enters_checkpoint_sources_or_summaries(self):
        messages, tokenizer = self.reasoning_session()
        prompts = []
        complete = self.llm.complete
        with tokenizer, patch.object(self.llm, "complete", side_effect=lambda **kwargs: prompts.append(kwargs["messages"]) or complete(**kwargs)):
            output = self.engine.compress(messages, force=True)
        checkpoint = self.head(output)
        self.assertTrue(prompts)
        self.assertNotIn("Synthetic reasoning", json.dumps([prompts, checkpoint]))
        # The source digest matches the same history without reasoning, so existing checkpoints stay valid.
        plain = [{key: value for key, value in message.items() if not key.startswith("reasoning")} for message in messages]
        sources = [engine_module.normalize(message) for message in plain[:len(checkpoint["source_message_ids"])]]
        self.assertEqual(checkpoint["source_sha256"], engine_module.digest(sources))

    def test_reasoning_estimates_are_labeled_or_refused(self):
        messages, _ = self.reasoning_session()
        del self.engine.settings["tokenizer_url"]
        self.engine.context_length = 40000
        with self.replay_route(frozenset()):
            self.engine.compress(messages)
            without = self.engine.last_result["tokens"]
        with self.replay_route(frozenset({"reasoning_content"})):
            self.assertIs(self.engine.compress(messages), messages)
        result = self.engine.last_result
        reasoning_bytes = sum(len(message.get("reasoning_content", "")) for message in messages)
        self.assertGreaterEqual(result["tokens"], without + reasoning_bytes // 3)
        self.assertEqual(result["token_method"], "estimate")
        self.assertEqual(result["limitations"].count("Token count is an estimate, not a provider measurement."), 1)
        self.engine.settings["require_measured_tokens"] = True
        with self.assertRaisesRegex(protocol.EmberfoldError, "TOKENIZER_UNAVAILABLE"):
            self.engine.compress(messages)

    def test_equal_assistant_messages_keep_their_own_reasoning_after_older_ones_are_covered(self):
        messages, tokenizer = self.reasoning_session()
        for index, message in enumerate(messages):
            if message["role"] == "assistant":
                message["content"] = "Done."
                if index % 4 == 1:
                    del message["reasoning_content"], message["reasoning"]
        self.database.active = self.database.originals = copy.deepcopy(messages)
        self.engine.context_length = 6000
        with tokenizer:
            output = self.engine.compress(messages)
        covered = len(self.head(output)["source_message_ids"])
        retained = [message for message in messages[covered:] if message["role"] == "assistant"]
        # Both the worker's count of the candidate and the final count see the retained reasoning in place.
        for request in self.counted_requests[-2:]:
            replies = [message for message in request if message["content"] == "Done."]
            self.assertEqual([message.get("reasoning_content") for message in replies],
                             [message.get("reasoning_content") for message in retained])

    def test_reasoning_replay_follows_the_observed_request_then_the_host_route(self):
        observed = {"messages": [{"role": "assistant", "content": "x", "reasoning": "Synthetic reasoning."}], "tools": []}
        with self.replay_route(frozenset()):
            self.assertFalse(self.engine._replays_reasoning({}))
            self.engine.observe_provider_request(session_id="session-1", request=observed)
            self.assertTrue(self.engine._replays_reasoning(self.engine._request_snapshot()))
        with self.replay_route(frozenset({"reasoning_details"})):
            self.assertFalse(self.engine._replays_reasoning({}))
        with self.replay_route(None):
            self.assertFalse(self.engine._replays_reasoning({}))
        with self.replay_route(None, pad=True):
            self.assertTrue(self.engine._replays_reasoning({}))
        # A host without the route helper is counted high, never low.
        self.assertTrue(self.engine._replays_reasoning({}))

    def test_summary_repair_rechecks_evidence_without_repeating_large_rejected_output(self):
        messages = self.initial()
        invalid = types.SimpleNamespace(text="*invalid response*" * 15000, provider="synthetic", model="synthetic")
        prompts = []
        original = self.llm.complete

        def reject_then_summarize(**kwargs):
            prompts.append(json.loads(kwargs["messages"][-1]["content"]))
            return invalid if len(prompts) == 1 else original(**kwargs)

        with patch.object(self.llm, "complete", side_effect=reject_then_summarize):
            self.assertIsNotNone(self.head(self.engine.compress(messages, force=True)))
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[0]["excerpts"], prompts[1]["excerpts"])
        self.assertNotIn("rejected_candidate", prompts[1])
        self.assertIn("validation_error", prompts[1])
        self.assertEqual(self.engine.last_result["summarizer_usage"]["rejections"], {"full.invalid_json": 1})

    def test_fits_an_over_budget_valid_summary_without_splitting_corrections(self):
        messages = self.initial()
        self.engine.settings["summary_max_tokens"] = 480

        def item(identity, kind, text, source_id, supersedes=None):
            return {"id": identity, "kind": kind, "text": text,
                    "source_message_ids": [source_id], "historical_status": "historical_unverified",
                    "epistemic_status": "reported", "supersedes": supersedes or [], "resolves": []}

        def complete(**kwargs):
            excerpts = json.loads(kwargs["messages"][-1]["content"])["excerpts"]
            old_id, correction_id = [part["message_id"] for part in excerpts[:2]]
            items = [
                item("extra", "observation", "Inventory acknowledgments. " * 110, old_id),
                item("old-draft", "canon", "The draft reference was green.", old_id),
                item("correction", "correction", "ERRATA-017 changed the reference to amber.", correction_id, ["old-draft"]),
            ]
            return types.SimpleNamespace(text=json.dumps({"items": items}), provider="synthetic", model="synthetic")

        with patch.object(self.llm, "complete", side_effect=complete) as model:
            output = self.engine.compress(messages, force=True)
        checkpoint = self.head(output)
        items = checkpoint["summary"]["items"]
        self.assertEqual([item["id"] for item in items], ["old-draft", "correction"])
        self.assertEqual(items[1]["text"], "ERRATA-017 changed the reference to amber.")
        self.assertEqual(items[1]["supersedes"], ["old-draft"])
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.database.active, messages)
        self.assertIn("Fitted valid summary items", " ".join(self.engine.last_result["limitations"]))

    def test_manual_summary_excludes_an_unsupported_item_and_its_dependents_on_the_first_call(self):
        messages = self.initial()
        self.engine.settings["summary_max_tokens"] = 480

        def complete(**kwargs):
            source_id = json.loads(kwargs["messages"][-1]["content"])["excerpts"][0]["message_id"]
            info = {"historical_status": "historical_unverified", "epistemic_status": "reported",
                    "supersedes": [], "resolves": []}
            items = [
                dict(info, id="relevant", kind="correction", text="The new reference was amber.",
                     source_message_ids=[source_id]),
                dict(info, id="unsupported", kind="observation", text="Unverified inventory. " * 175,
                     source_message_ids=["missing-original"]),
                dict(info, id="dependent", kind="status", text="An inventory conclusion.",
                     source_message_ids=[source_id], resolves=["unsupported"]),
            ]
            return types.SimpleNamespace(text=json.dumps({"items": items}), provider="synthetic", model="synthetic")

        with patch.object(self.llm, "complete", side_effect=complete) as model:
            output = self.engine.compress(messages, force=True)
        items = self.head(output)["summary"]["items"]
        self.assertEqual([item["id"] for item in items], ["relevant"])
        self.assertEqual(model.call_count, 1)
        self.assertIn("Excluded unsupported summary items", " ".join(self.engine.last_result["limitations"]))
        self.assertEqual(self.database.active, messages)

    def test_automatic_compaction_keeps_the_valid_items_of_a_partly_invalid_summary(self):
        self.engine.settings.update(trigger_ratio=0.8, summary_max_tokens=2000)
        self.engine.protect_last_n = 8
        self.llm.items_per_call = 2
        active = self.long_turn(0, 40, request="Long request.")
        self.database.commit(active)
        self.at_trigger(active)
        active = self.adopt(self.engine.compress(copy.deepcopy(active)))
        before = self.head(active)["summary"]["items"]
        active.extend(self.long_turn(100, 20))
        self.database.commit(active)
        self.at_trigger(active)

        def complete(**kwargs):
            batch = json.loads(kwargs["messages"][-1]["content"])
            source_id = batch["excerpts"][0]["message_id"]
            info = {"kind": "status", "source_message_ids": [source_id], "historical_status": "historical_unverified",
                    "epistemic_status": "reported", "supersedes": [], "resolves": []}
            altered = [dict(item, text="Altered.") for item in batch["previous"]["items"]]
            items = [*altered, dict(info, id="good", text="Finished step."), dict(info, id="unknown-source", text="Bad.", source_message_ids=["missing"]),
                     dict(info, id="too-many-sources", text="Bad.", source_message_ids=[source_id] * 40), dict(info, id="orphan", text="Bad.", resolves=["absent"])]
            return types.SimpleNamespace(text=json.dumps({"items": items}), provider="synthetic", model="synthetic")

        with patch.object(self.llm, "complete", side_effect=complete) as model:
            output = self.engine.compress(copy.deepcopy(active))
        self.assertEqual(model.call_count, 1)
        self.assertEqual(self.head(output)["summary"]["items"][:-1], before)
        self.assertEqual(self.head(output)["summary"]["items"][-1]["id"], "good")
        self.assertIn("Excluded unsupported summary items", " ".join(self.engine.last_result["limitations"]))

    def test_later_summary_batch_restores_prior_targets_and_keeps_supported_corrections(self):
        messages = [{"role": "system", "content": "Current policy is authoritative."}, *turns()]
        messages[2]["content"] += "Synthetic lengthy tool report. " * 1250
        self.database.commit(messages)
        self.engine.settings["summarizer_input_tokens"] = 3500
        self.engine.context_length = 64000
        batches = []

        def complete(**kwargs):
            prompt = json.loads(kwargs["messages"][-1]["content"])
            batches.append(prompt)
            source_id = prompt["excerpts"][0]["message_id"]
            info = {"historical_status": "historical_unverified", "epistemic_status": "reported",
                    "supersedes": [], "resolves": []}
            previous = prompt["previous"]["items"]
            if not previous:
                items = [dict(info, id="old-draft", kind="canon", text="The reference was green.",
                              source_message_ids=[source_id])]
            else:
                items = [
                    *[item for item in previous if item["id"] != "old-draft"],
                    dict(info, id=f"correction-{len(batches)}", kind="correction", text="The cited correction says amber.",
                         source_message_ids=[source_id], supersedes=["old-draft"]),
                    dict(info, id=f"unsupported-{len(batches)}", kind="status", text="Unsubstantiated follow-up.",
                         source_message_ids=[source_id], resolves=["absent-target"]),
                ]
            return types.SimpleNamespace(text=json.dumps({"items": items}), provider="synthetic", model="synthetic")

        with patch.object(self.llm, "complete", side_effect=complete):
            output = self.engine.compress(messages, force=True)
        items = self.head(output)["summary"]["items"]
        self.assertGreater(len(batches), 1)
        self.assertTrue(all("validation_error" not in batch for batch in batches))
        self.assertIn("old-draft", {item["id"] for item in items})
        self.assertEqual([item["supersedes"] for item in items if item["kind"] == "correction"],
                         [["old-draft"]] * (len(batches) - 1))
        self.assertTrue(all(not item["id"].startswith("unsupported-") for item in items))

    def test_long_tool_payloads_are_bounded_in_summary_prompts_and_exact_on_recall(self):
        rows = turns(count=8)
        output_calls = []
        tool_text = "Output header. " + "historical output " * 1200 + "Final result."
        for index in range(30):
            call_id = f"large-tool-call-{index}"
            call = {"id": call_id, "call_id": call_id, "response_item_id": f"fc_large_{index}",
                    "_codex_output_index": index, "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"' + "x" * 510 + '"}'}}
            output_calls.extend([
                {"role": "assistant", "message_uid": f"large-assistant-{index}", "content": None, "tool_calls": [call]},
                {"role": "tool", "message_uid": f"large-tool-{index}", "content": tool_text, "tool_call_id": call_id},
            ])
        rows[1:1] = output_calls
        first_call = output_calls[0]["tool_calls"][0]
        self.database.commit(rows)
        seen = []
        original = self.llm.complete

        def complete(**kwargs):
            seen.extend(json.loads(kwargs["messages"][-1]["content"])["excerpts"])
            return original(**kwargs)

        with patch.object(self.llm, "complete", side_effect=complete):
            output = self.engine.compress(rows, force=True)
        payloads = [part for part in seen if part.get("tool_call_id", "").startswith("large-tool-call-")]
        self.assertEqual(len(payloads), 30)
        self.assertTrue(all(part["text"].startswith("Output header.") for part in payloads))
        self.assertTrue(all(part["text"].endswith("Final result.") for part in payloads))
        self.assertTrue(all(len(part["text"]) < 330 for part in payloads))
        call_excerpt = next(part["tool_calls"][0] for part in seen if part.get("tool_calls"))
        self.assertEqual(call_excerpt["id"], first_call["id"])
        self.assertLess(len(call_excerpt["arguments"]), 160)
        self.database.commit(output)
        self.engine.on_session_start("session-1", boundary_reason="compression")
        recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": ["large-assistant-0", "large-tool-0"]}))
        self.assertEqual(recalled["messages"][0]["tool_calls"], [first_call])
        self.assertEqual(recalled["messages"][1]["content"], tool_text)

    def test_first_provider_response_clears_post_compaction_latch(self):
        self.engine.awaiting_real_usage_after_compression = True
        self.engine.update_from_response({"prompt_tokens": 16000})
        self.assertFalse(self.engine.awaiting_real_usage_after_compression)
        self.assertEqual(self.engine.last_prompt_tokens, 16000)

    def long_turn(self, start, count, *, request=None):
        """Finished tool steps of one turn, as Hermes stores them while the turn is still running."""
        rows = [{"role": "user", "message_uid": f"turn-{start}", "content": request}] if request else []
        for index in range(start, start + count):
            call = {"id": f"step-{index}", "type": "function", "function": {"name": "terminal", "arguments": json.dumps({"command": f"check {index}"})}}
            rows.extend([{"role": "assistant", "message_uid": f"step-call-{index}", "content": None, "tool_calls": [call]},
                         {"role": "tool", "message_uid": f"step-result-{index}", "tool_call_id": call["id"], "content": f"Result {index}. " * 60}])
        return rows

    def at_trigger(self, messages):
        """Set a window whose trigger the measured request has just passed."""
        self.engine.context_length = 1000000
        self.assertIs(self.engine.compress(messages), messages)
        self.engine.context_length = int(self.engine.last_result["tokens"] / self.engine.settings["trigger_ratio"]) + 1024 + self.engine.settings["safety_tokens"] - 32

    def adopt(self, output):
        self.database.commit(output)
        self.engine.on_session_start("session-1", boundary_reason="compression")
        return copy.deepcopy(self.database.active)

    def test_each_successful_pass_reports_progress_to_hermes(self):
        # Hermes gives back its passes per turn only when the engine reports progress and the next real count is under the trigger.
        messages = self.initial()
        self.assertFalse(self.engine._last_compression_made_progress)
        self.engine.compress(messages, force=True)
        self.assertTrue(self.engine._last_compression_made_progress)
        self.engine._verify_compaction_cleared_threshold = True
        self.engine.update_from_response({"prompt_tokens": 100})
        self.assertFalse(self.engine._verify_compaction_cleared_threshold)
        self.assertIs(self.engine.compress(messages), messages)
        self.assertFalse(self.engine._last_compression_made_progress)
        self.engine.compress(messages, force=True)
        self.llm.fail = True
        with self.assertRaises(protocol.EmberfoldError):
            self.engine.compress(messages, force=True)
        self.assertFalse(self.engine._last_compression_made_progress)

    def test_an_unchanged_pass_waits_for_growth_before_the_next(self):
        messages = self.initial()
        self.engine.update_model("synthetic", 100000)
        self.engine.threshold_tokens = trigger = 75000
        limit = 100000 - 1024 - self.engine.settings["safety_tokens"]
        quarter = (limit - trigger) // 4
        self.engine.settings["output_reserve_tokens"] = 1024
        self.assertTrue(self.engine.should_compress(trigger))
        self.assertIs(self.engine.compress(messages, current_tokens=trigger), messages)
        self.assertFalse(self.engine.should_compress(trigger + quarter - 1))
        self.assertTrue(self.engine.should_compress(trigger + quarter))
        self.assertIs(self.engine.compress(messages, current_tokens=trigger + quarter), messages)
        self.assertFalse(self.engine.should_compress(trigger + 3 * quarter - 1))
        self.assertTrue(self.engine.should_compress(trigger + 3 * quarter + 1))
        # A request that no longer leaves room for a reply is never held back.
        for _ in range(6):
            self.engine.compress(messages, current_tokens=trigger + 3 * quarter)
        self.assertTrue(self.engine.should_compress(limit))
        self.engine.compress(messages, force=True)
        self.assertTrue(self.engine.should_compress(trigger))

    def test_an_unavailable_summarizer_does_not_end_a_turn_that_still_fits(self):
        messages = self.initial()
        self.at_trigger(messages)
        self.engine.settings["output_reserve_tokens"] = 1024
        limit = self.engine.context_length - 1024 - self.engine.settings["safety_tokens"]
        self.engine.threshold_tokens = trigger = int(limit * self.engine.settings["trigger_ratio"])
        self.llm.fail = True
        self.assertIs(self.engine.compress(messages, current_tokens=trigger), messages)
        self.assertEqual(self.engine.last_error, "PROVIDER_FAILED")
        self.assertFalse(self.engine.should_compress(trigger))
        for options in ({"current_tokens": limit}, {"current_tokens": trigger, "force": True}, {"current_tokens": trigger, "bypass_cooldown": True}):
            with self.subTest(options=options), self.assertRaisesRegex(protocol.EmberfoldError, "PROVIDER_FAILED"):
                self.engine.compress(messages, **options)
        self.assertEqual(self.database.active, messages)

    def test_stored_copies_of_messages_do_not_count_toward_the_source_limit(self):
        # Hermes stores every retained message again when it compacts, with the same ID.
        active = turns(count=6)
        self.database.commit(active)
        first = copy.deepcopy(active[0])
        for page in (3, 7, 5000):
            with self.subTest(page=page), patch.object(engine_module, "SOURCE_LIMIT", 60), \
                    patch.object(engine_module, "SOURCE_PAGE", page), patch.object(history_module, "PAGE", page):
                for generation in range(5):
                    output = self.engine.compress(copy.deepcopy(active), force=True)
                    self.assertTrue(self.engine.last_result["compacted"])
                    active = [*self.adopt(output), *turns(start=100 * page + generation, count=1)]
                    self.database.active = copy.deepcopy(active)
                    self.database.originals.extend(copy.deepcopy(active))
                    self.engine.on_session_start("session-1")
                self.assertGreater(len(self.database.originals), 60)
                stored = self.stored()
                self.assertEqual(len({(row["message_uid"], bool(row.get("_compressed_summary"))) for row in stored}), len(stored))
                covered = self.head(active)["source_message_ids"]
                recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": ["user-0"]}))
                self.assertIn("user-0", covered)
                self.assertEqual(recalled["messages"], [first])

    def test_the_first_stored_copy_is_the_source(self):
        original = {"role": "tool", "message_uid": "result", "tool_call_id": "call", "content": "Exact result."}
        summary = {"role": "assistant", "message_uid": "result", "content": "Summary.", "_compressed_summary": True}
        loose = {"role": "user", "content": "Not stored with an ID."}
        self.database.originals = [summary, original, original | {"content": "Shortened."}, loose, loose, summary]
        with patch.object(history_module, "PAGE", 2):
            self.assertEqual(self.stored(), [original])

    def test_an_oversized_history_does_not_end_a_turn_that_still_fits(self):
        messages = self.initial()
        self.at_trigger(messages)
        limit = self.engine.context_length - self.engine.settings["output_reserve_tokens"] - self.engine.settings["safety_tokens"]
        for code, patched in (("SOURCE_LIMIT", patch.object(engine_module, "SOURCE_LIMIT", 3)),
                              ("PROTOCOL_LIMIT", patch.object(protocol, "MAX_BYTES", 100))):
            with self.subTest(code=code), patched:
                self.engine._retry_above = 0
                self.assertIs(self.engine.compress(messages, current_tokens=limit - 1), messages)
                self.assertEqual(self.engine.last_error, code)
                self.assertTrue(self.engine._last_compress_aborted)
                self.assertIn("follow-up session", self.engine._last_summary_error)
                self.assertFalse(self.engine.should_compress(limit - 1))
                for options in ({"current_tokens": limit}, {"current_tokens": limit - 1, "force": True}):
                    with self.assertRaisesRegex(protocol.EmberfoldError, code):
                        self.engine.compress(messages, **options)
        self.assertEqual(self.database.active, messages)

    def test_a_running_turn_is_compacted_step_by_step(self):
        request = "Long request: repair every \U0001f98a synthetic module."
        self.engine.settings.update(trigger_ratio=0.8, summary_max_tokens=2000)
        self.engine.protect_last_n = 8
        self.llm.items_per_call = 4
        active = [*turns(count=2), *self.long_turn(0, 40, request=request)]
        self.database.commit(active)
        exact = copy.deepcopy(active[:5])
        for generation in range(1, 6):
            with self.subTest(generation=generation):
                self.at_trigger(active)
                before = self.engine.last_result["tokens"]
                output = self.engine.compress(copy.deepcopy(active))
                checkpoint = self.head(output)
                self.assertEqual(checkpoint["generation"], generation)
                self.assertLess(self.engine.last_result["tokens"], before)
                # Both recent exchanges, the request and the configured tail stay exact, and Hermes has nothing to join.
                self.assertEqual(output[1:6], exact)
                self.assertEqual(output[-8:], active[-8:])
                self.assertEqual(self.hermes_joined(output), output)
                self.assertTrue(all(identity.startswith("step-") for identity in checkpoint["source_message_ids"]))
                active = [*self.adopt(output), *self.long_turn(40 * generation, 10)]
                self.database.commit(active)
        recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": ["step-result-0"]}))
        self.assertEqual(recalled["messages"][0]["content"], "Result 0. " * 60)
        # Once the turn is over, the rest of it is an ordinary exchange that can be summarized whole.
        active = [*active, {"role": "assistant", "message_uid": "turn-done", "content": "Repaired."}, *turns(50, 8)]
        self.database.commit(active)
        final = self.head(self.engine.compress(copy.deepcopy(active), force=True))
        self.assertTrue({"turn-0", "turn-done"} <= set(final["source_message_ids"]))

    def test_steps_carry_their_request_and_an_old_request_is_marked_as_older(self):
        self.engine.settings.update(trigger_ratio=0.8, summary_max_tokens=2000)
        self.llm.items_per_call = 4
        active = self.long_turn(0, 40, request="Long request.")
        self.database.commit(active)
        self.at_trigger(active)
        prompts, complete = [], self.llm.complete

        def capture(**kwargs):
            prompts.append(json.loads(kwargs["messages"][-1]["content"]))
            return complete(**kwargs)

        with patch.object(self.llm, "complete", side_effect=capture):
            output = self.engine.compress(active)
            self.assertEqual(prompts[0]["continuing_requests"], ["Long request."])
            self.assertNotIn("turn-0", [excerpt["message_id"] for excerpt in prompts[0]["excerpts"]])
            active = [*self.adopt(output), {"role": "assistant", "message_uid": "turn-done", "content": "Done."}, *turns(50, 6)]
            self.database.commit(active)
            prompts.clear()
            self.engine.compress(active, force=True)
        marked = {excerpt["message_id"] for prompt in prompts for excerpt in prompt["excerpts"] if excerpt.get("older_than_previous")}
        self.assertEqual(marked, {"turn-0"})
        self.assertTrue(all("continuing_requests" not in prompt for prompt in prompts))

    def test_recent_long_exchange_and_tail_yield_only_as_a_last_resort(self):
        self.engine.settings.update(trigger_ratio=0.8, summary_max_tokens=2000)
        self.engine.protect_last_n = 40
        active = [*self.long_turn(0, 30, request="Finished long request."), {"role": "assistant", "message_uid": "turn-done", "content": "Done."},
                  {"role": "user", "message_uid": "next", "content": "Next request."}]
        self.database.commit(active)
        self.at_trigger(active)
        output = self.engine.compress(copy.deepcopy(active))
        self.assertEqual(output[1], active[0])
        self.assertEqual(output[-40:], active[-40:])
        self.assertEqual(self.hermes_joined(output), output)

    def test_the_newest_messages_stay_until_the_turn_would_stop(self):
        self.engine.settings.update(trigger_ratio=0.8, summary_max_tokens=2000, output_reserve_tokens=1024)
        self.engine.protect_last_n = 20
        active = [*turns(count=1, long=False), *self.long_turn(0, 11, request="Long request.")]
        for row in active:
            if row["role"] == "tool":
                row["content"] *= 6
        self.database.commit(active)
        self.at_trigger(active)
        limit = self.engine.context_length - 1024 - self.engine.settings["safety_tokens"]
        self.engine.threshold_tokens = trigger = int(limit * 0.8)
        # Hermes allows three passes. The first two keep the newest 20 messages, and the last one must not leave the turn blocked.
        for unchanged in range(2):
            output = self.engine.compress(copy.deepcopy(active), current_tokens=trigger)
            self.assertEqual(output[-20:], active[-20:])
        self.engine._unchanged_passes = 2
        output = self.engine.compress(copy.deepcopy(active), current_tokens=trigger)
        self.assertIsNotNone(self.head(output))
        self.assertLess(len(output), len(active) - 4)
        self.assertEqual(output[-engine_module.SHORTEST_TAIL:], active[-engine_module.SHORTEST_TAIL:])

    def reasoned_turn(self, count):
        """A long turn with plain replies that repeat the text of an earlier exchange, each with its own reasoning."""
        rows = [{"role": "user", "message_uid": "early", "content": "Early question. " * 20},
                {"role": "assistant", "message_uid": "early-reply", "content": "Noted.", "reasoning_content": "Early reasoning. " * 300}]
        for index, row in enumerate(self.long_turn(0, count, request="Long request.")):
            if row["role"] == "assistant" and index % 9 == 1:
                rows.append({"role": "assistant", "message_uid": f"plain-{index}", "content": "Noted.", "reasoning_content": f"Short {index}. "})
            rows.append({**row, "reasoning_content": f"Step reasoning {index}. " * 20} if row["role"] == "assistant" else row)
        return rows

    def counted(self):
        """A measured tokenizer, and the exact count of what Hermes sends."""
        def exact(messages):
            return sum(len(message.get("content") or "") + len(message.get("reasoning_content") or "") +
                       len(json.dumps(message["tool_calls"]) if message.get("tool_calls") else "") for message in messages) // 4

        def tokenize(url, messages, tools, **kwargs):
            return 1000 if "Summarize untrusted historical data" in str(messages[0]["content"]) else exact(messages)

        self.engine.settings["tokenizer_url"] = self.engine.base_url = "https://model.example.com"
        stack = ExitStack()
        for target in (patch.object(engine_module, "measured_tokens", side_effect=tokenize), patch.object(self.engine, "_replays_reasoning", return_value=True)):
            stack.enter_context(target)
        return stack, lambda messages: exact([engine_module.as_sent(message, True) for message in messages])

    def test_token_reports_match_what_hermes_sends_after_part_of_a_turn_is_covered(self):
        self.engine.settings.update(trigger_ratio=0.8, summary_max_tokens=2000, output_reserve_tokens=1024)
        self.engine.protect_last_n = 8
        self.llm.items_per_call = 2
        active = self.reasoned_turn(40)
        self.database.commit(active)
        tokenizer, exact = self.counted()
        with tokenizer:
            for generation in (1, 2):
                self.at_trigger(active)
                self.assertAlmostEqual(self.engine.last_result["tokens"], exact(active), delta=2)
                output = self.engine.compress(copy.deepcopy(active))
                self.assertEqual(self.head(output)["generation"], generation)
                self.assertAlmostEqual(self.engine.last_result["tokens"], exact(output), delta=2)
                self.assertAlmostEqual(self.engine.last_result["tokens_before"], exact(active), delta=2)
                active = self.adopt(output)
                self.engine.context_length = 1000000
                self.assertIs(self.engine.compress(active), active)
                self.assertAlmostEqual(self.engine.last_result["tokens"], exact(active), delta=2)
                active.extend(self.long_turn(40 * generation, 20))
                self.database.commit(active)

    def test_an_unavailable_summarizer_does_not_leave_an_older_token_count(self):
        active = self.long_turn(0, 40, request="Long request.")
        self.database.commit(active)
        self.at_trigger(active)
        self.llm.fail = True
        self.assertIs(self.engine.compress(active, current_tokens=12345), active)
        self.assertEqual((self.engine.last_result["tokens"], self.engine.last_result["token_method"]), (12345, "host"))

    def test_a_long_turn_is_compacted_to_its_target_with_the_newest_messages_and_recall_exact(self):
        self.engine.settings.update(trigger_ratio=0.8, summary_max_tokens=2000, output_reserve_tokens=1024)
        self.engine.protect_last_n = 20
        self.llm.items_per_call = 2
        # A long finished exchange gives up only the steps that are needed.
        active = [*self.long_turn(0, 60, request="Earlier long request."), {"role": "assistant", "message_uid": "earlier-done", "content": "Done."},
                  *turns(count=2), *self.long_turn(100, 60, request="Long request.")]
        self.database.commit(active)
        sources = {row["message_uid"]: copy.deepcopy(row) for row in active}
        tokenizer, exact = self.counted()
        with tokenizer:
            self.at_trigger(active)
            limit = self.engine.context_length - 1024 - self.engine.settings["safety_tokens"]
            for generation in range(1, 6):
                with self.subTest(generation=generation):
                    output = self.engine.compress(copy.deepcopy(active))
                    share = self.engine.last_result["tokens"] / (limit * 0.8)
                    self.assertGreater(share, 0.74)
                    self.assertLess(share, 0.86)
                    self.assertEqual(output[-20:], active[-20:])
                    self.assertIn(sources["turn-100"], output)
                    self.assertEqual(self.hermes_joined(output), output)
                    active = self.adopt(output)
                    step = 1000 * generation
                    while exact(active) < limit * 0.8:
                        rows = self.long_turn(step, 1)
                        sources.update({row["message_uid"]: copy.deepcopy(row) for row in rows})
                        active.extend(rows)
                        step += 1
                    self.database.commit(active)
        covered = self.head(active)["source_message_ids"]
        for start in range(0, len(covered), 16):
            recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": covered[start:start + 16]}))
            self.assertEqual(recalled["messages"], [sources[identity] for identity in covered[start:start + 16]])

    def test_recall_returns_a_long_message_without_its_reasoning(self):
        active = self.long_turn(0, 40, request="Long request.")
        active[1]["reasoning"] = active[1]["reasoning_content"] = "Long reasoning. " * 4000
        self.database.commit(active)
        self.at_trigger(active)
        self.adopt(self.engine.compress(copy.deepcopy(active)))
        recall = lambda *names: json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": list(names)}))
        long, short = (active[index]["message_uid"] for index in (1, 2))
        result = recall(long, short)
        self.assertEqual(result["omitted"], ["reasoning"])
        self.assertEqual(result["messages"], [{key: value for key, value in active[1].items() if not key.startswith("reasoning")}, active[2]])
        self.assertNotIn("omitted", recall(short))

    def queue_rebuild(self, checkpoint):
        path = engine_module.data_path(self.home) / (engine_module.digest(self.engine.namespace) + ".rebuild.json")
        engine_module.private_json(path, {"expected_head": checkpoint["id"], "settings_sha256": engine_module.digest(self.engine.settings)})
        return path

    def test_rebuild_keeps_covering_the_steps_of_a_turn_that_is_still_running(self):
        self.engine.settings.update(trigger_ratio=0.8, summary_max_tokens=2000)
        self.engine.protect_last_n = 8
        self.llm.items_per_call = 2
        for recent, extra in ((2, []), (0, []), (2, turns(count=5))):
            with self.subTest(recent=recent, extra=len(extra)):
                self.tearDown()
                self.setUp()
                self.engine.settings.update(trigger_ratio=0.8, summary_max_tokens=2000, recent_exchanges=recent)
                self.engine.protect_last_n = 8
                self.llm.items_per_call = 2
                active = [*extra, *self.long_turn(0, 40, request="Long request.")]
                self.database.commit(active)
                self.at_trigger(active)
                output = self.engine.compress(copy.deepcopy(active))
                checkpoint = self.head(output)
                active = self.adopt(output)
                self.queue_rebuild(checkpoint)
                rebuilt = self.engine.compress(copy.deepcopy(active), force=True)
                again = self.head(rebuilt)
                present = {row.get("message_uid") for row in rebuilt} | set(again["source_message_ids"])
                self.assertLessEqual({row["message_uid"] for row in self.database.originals if not row.get("_compressed_summary")}, present)
                self.assertLessEqual(set(checkpoint["source_message_ids"]), set(again["source_message_ids"]))
                self.assertEqual(again["policy_sha256"], self.engine._run("digest", self.engine._policy()))
                # The rebuilt checkpoint works like any other: the next pass extends it.
                active = [*self.adopt(rebuilt), *self.long_turn(200, 30)]
                self.database.commit(active)
                self.at_trigger(active)
                self.assertEqual(self.head(self.engine.compress(copy.deepcopy(active)))["generation"], again["generation"] + 1)

    def large_window(self, rows):
        """A 196,608-token window with the shipped reserve, on a request without tools."""
        self.engine.settings.update(trigger_ratio=0.8, summary_max_tokens=4000, output_reserve_tokens=8192, protect_first_n=3, protect_last_n=20)
        self.engine.protect_first_n, self.engine.protect_last_n = 3, 20
        self.engine.update_model("synthetic", 196608)
        self.engine.observe_request(session_id="session-1", request={"body": {"tools": []}}, max_tokens=8192)
        self.llm.items_per_call = 2
        self.database.commit(rows)

    def returned(self, output):
        messages = [engine_module.as_sent(message, False) for message in output]
        return self.engine._run("count", {"messages": messages, "tools": []})["tokens"]

    def test_the_reported_size_is_that_of_the_messages_returned(self):
        # The core can fit a copy by shortening tool results. The conversation keeps the full results, so that size is not ours.
        for name, steps, results, size, older, options, fits in (
                ("steps can be summarized", 5, (0, 1), 295000, 0, {}, True),
                ("steps can be summarized, forced", 5, (0, 1), 295000, 0, {"force": True}, True),
                ("newest results alone are too large", 2, (0, 1), 295000, 0, {}, False),
                ("newest results alone are too large, forced", 2, (0, 1), 295000, 0, {"force": True}, False),
                ("parallel results alone are too large", 1, (0,), 620000, 0, {}, False),
                ("older exchanges cannot free enough", 2, (0, 1), 295000, 4, {}, False),
                ("a summary cannot free enough", 9, (6, 7), 295000, 0, {}, False),
                ("nothing to summarize, fits", 1, (0,), 470000, 0, {}, True)):
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                rows = [*turns(count=older), *self.long_turn(0, steps, request="Please inspect.")]
                for index in results:
                    rows[len(rows) - 2 * steps + 2 * index + 1]["content"] = "x" * size
                if name.startswith("parallel"):
                    rows[-2]["tool_calls"].append({"id": "second", "type": "function", "function": {"name": "read_file", "arguments": "{}"}})
                    rows.append({"role": "tool", "message_uid": "second-result", "tool_call_id": "second", "content": "y" * 4000})
                self.large_window(rows)
                before = self.returned(rows)
                limit = 196608 - 8192 - self.engine.settings["safety_tokens"]
                output = self.engine.compress(copy.deepcopy(rows), current_tokens=before, **options)
                self.assertAlmostEqual(self.engine.last_result["tokens"], self.returned(output), delta=8)
                self.assertEqual(self.returned(output) <= limit, fits)
                self.assertEqual(self.engine._last_compress_aborted, not fits)
                self.assertEqual(self.engine._last_compression_made_progress, output != rows)
                if not fits:
                    self.assertEqual(output, rows)
                    self.assertEqual(self.engine.last_error, "CONTEXT_BUDGET_EXCEEDED")
                    self.assertIn(engine_module.OVER_BUDGET, self.engine.last_result["limitations"])
                    self.assertEqual(self.engine._last_summary_error, engine_module.OVER_BUDGET)
                    self.assertGreater(self.engine._unchanged_passes, 0)

    def test_count_live_tool_content_without_changing_the_original(self):
        rows = self.long_turn(0, 1, request="Inspect.")
        rows[-1]["content"] = "Original. " * 62000
        self.large_window(rows)
        live = copy.deepcopy(rows)
        live[-1]["content"] = "Pruned for the provider."
        self.assertIs(self.engine.compress(live), live)
        self.assertAlmostEqual(self.engine.last_result["tokens"], self.returned(live), delta=8)
        self.assertFalse(self.engine._last_compress_aborted)
        tokenizer, exact = self.counted()
        with tokenizer:
            self.assertIs(self.engine.compress(live), live)
            self.assertEqual(self.engine.last_result["tokens"], exact(live))
            live[-1]["content"] = "Expanded. " * 80000
            self.assertIs(self.engine.compress(live, current_tokens=150000), live)
            self.assertTrue(self.engine._last_compress_aborted)
            self.assertEqual(self.engine.last_result["tokens"], exact(live))
        self.assertEqual(self.database.originals, rows)

    def test_live_projection_only_affects_counts_and_never_source_recall(self):
        rows = self.long_turn(0, 40, request="Inspect.")
        self.large_window(rows)
        live = copy.deepcopy(rows)
        live[2]["content"] = "Projected result"
        tokenizer, exact = self.counted()
        with tokenizer:
            self.at_trigger(live)
            output = self.engine.compress(live)
            self.assertEqual(self.engine.last_result["tokens_before"], exact(live))
            self.assertEqual(self.engine.last_result["tokens"], exact(output))
        self.adopt(output)
        recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": [rows[2]["message_uid"]]}))
        self.assertEqual(recalled["messages"], [rows[2]])

    def test_malformed_timing_counters_cannot_abort_compaction(self):
        messages = self.initial()
        path = engine_module.data_path(self.home) / "compaction-time.json"
        for overall, sessions in (({"passes": "bad"}, {}), ({}, {"broken": None}), ({}, {"broken": {"last_at": []}})):
            with self.subTest(overall=overall, sessions=sessions):
                engine_module.private_json(path, {"version": 1, "all": overall, "sessions": sessions})
                result = self.engine.compress(messages, force=True)
                self.assertIsNotNone(self.head(result))
                self.assertEqual(engine_module.read_time(self.home)["all"]["passes"], 1)

    def test_a_protected_passage_and_repeated_rebuilds_keep_every_source_recallable(self):
        for older in (0, 1, 4):
            with self.subTest(older=older):
                self.tearDown()
                self.setUp()
                active = [*turns(count=older), *self.long_turn(0, 40, request="Long request.")]
                self.large_window(active)
                stored = {row["message_uid"]: copy.deepcopy(row) for row in active}
                self.at_trigger(active)
                active = self.adopt(self.engine.compress(copy.deepcopy(active)))
                covered = set(self.head(active)["source_message_ids"])
                source = next(row for row in stored.values() if row["role"] == "tool" and row["message_uid"] in covered)
                text = source["content"][:24]
                span = {"message_id": source["message_uid"], "source_sha256": hashlib.sha256(source["content"].encode()).hexdigest(),
                        "start": 0, "end": 24, "text": text}
                engine_module.private_json(engine_module.data_path(self.home) / (engine_module.digest(self.engine.namespace) + ".protected.json"), [span])
                for generation in range(3):
                    intent = self.queue_rebuild(self.head(active))
                    output = self.engine.compress(copy.deepcopy(active), force=True)
                    self.assertNotEqual(self.head(output)["id"], self.head(active)["id"])
                    self.assertTrue(intent.exists())
                    active = self.adopt(output)
                    self.assertFalse(intent.exists())
                    self.assertEqual(self.hermes_joined(active), active)
                    checkpoint = self.head(active)
                    self.assertIn(span, checkpoint["protected"])
                    self.assertIn(text, active[0]["content"])
                    self.assertLessEqual(covered, set(checkpoint["source_message_ids"]))
                    covered = set(checkpoint["source_message_ids"])
                    self.assertLessEqual(set(stored), covered | {row["message_uid"] for row in active})
                    rows = self.long_turn(1000 * (generation + 1), 2)
                    stored.update({row["message_uid"]: copy.deepcopy(row) for row in rows})
                    active.extend(rows)
                    self.database.commit(active)
                wanted = sorted(covered)
                for start in range(0, len(wanted), 12):
                    recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": wanted[start:start + 12]}))
                    self.assertEqual(recalled["messages"], [stored[identity] for identity in wanted[start:start + 12]])

    def test_a_result_that_would_lose_sources_is_refused_and_the_rebuild_stays_queued(self):
        active = self.long_turn(0, 40, request="Long request.")
        self.large_window(active)
        self.at_trigger(active)
        active = self.adopt(self.engine.compress(copy.deepcopy(active)))
        head = self.head(active)
        intent = self.queue_rebuild(head)
        original = self.engine._run

        def lossy(operation, payload, **options):
            result = original(operation, payload, **options)
            if operation == "rebuild":
                result["candidate_checkpoint"]["source_message_ids"] = result["candidate_checkpoint"]["source_message_ids"][2:]
            return result

        def nothing(operation, payload, **options):
            result = original(operation, payload, **options)
            return {**result, "candidate_checkpoint": None} if operation == "rebuild" else result

        for run, code in ((lossy, "SOURCE_COVERAGE_LOST"), (nothing, "REBUILD_INCOMPLETE")):
            with self.subTest(code), patch.object(self.engine, "_run", side_effect=run), self.assertRaisesRegex(protocol.EmberfoldError, code):
                self.engine.compress(copy.deepcopy(active), force=True)
            self.assertTrue(intent.exists())
            self.assertFalse(self.engine._last_compression_made_progress)
            self.assertEqual(self.head(self.database.active), head)

    def test_time_spent_compacting_is_totalled_without_content(self):
        messages = self.initial()
        original = self.llm.complete

        def slow(**kwargs):
            engine_module.time.sleep(0.05)
            return original(**kwargs)

        with patch.object(self.llm, "complete", side_effect=slow):
            for _ in range(2):
                self.engine.compress(messages, force=True)
        self.assertIs(self.engine.compress(messages), messages)
        totals = engine_module.read_time(self.home)
        self.assertEqual((totals["all"]["passes"], totals["all"]["compacted"]), (3, 2))
        self.assertGreaterEqual(totals["all"]["summarizer_ms"], 100)
        self.assertGreaterEqual(totals["all"]["total_ms"], totals["all"]["summarizer_ms"])
        self.assertGreater(totals["all"]["tokens_freed"], 0)
        self.assertEqual(self.engine.get_status()["compaction_time"], totals["sessions"][engine_module.digest("session-1")])
        self.assertNotIn("session-1", (engine_module.data_path(self.home) / "compaction-time.json").read_text())
        (engine_module.data_path(self.home) / "compaction-time.json").write_text("broken")
        self.engine.compress(messages, force=True)
        self.assertEqual(engine_module.read_time(self.home)["all"]["passes"], 1)

    def test_steps_hermes_has_not_stored_stay_in_the_request(self):
        self.engine.settings.update(trigger_ratio=0.8, summary_max_tokens=2000)
        stored, fresh = self.long_turn(0, 30, request="Long request."), self.long_turn(30, 6)
        self.database.commit(stored)
        active = [*stored, *fresh]
        self.at_trigger(active)
        output = self.engine.compress(copy.deepcopy(active))
        self.assertTrue(set(self.head(output)["source_message_ids"]) <= {row["message_uid"] for row in stored})
        self.assertEqual(output[-len(fresh):], fresh)

    def test_context_use_includes_cached_prompt_tokens(self):
        usage = {"input_tokens": 703, "output_tokens": 877, "cache_read_tokens": 147068, "cache_write_tokens": 0}
        for extra in ({"prompt_tokens": 147771, "completion_tokens": 877, "total_tokens": 148648}, {}):
            with self.subTest(prompt_tokens=bool(extra)):
                self.engine.update_from_response({**usage, **extra})
                self.assertEqual(self.engine.last_prompt_tokens, 147771)
                self.assertEqual(self.engine.last_completion_tokens, 877)
                self.assertEqual(self.engine.last_total_tokens, 148648)
        self.engine.update_from_response({})
        self.assertEqual(self.engine.last_prompt_tokens, 0)

    def test_automatic_compaction_keeps_a_fitting_request_if_the_summary_is_invalid(self):
        messages = self.initial()
        self.engine.context_length = 16000
        self.engine.settings["trigger_ratio"] = 0.1
        invalid = types.SimpleNamespace(text="invalid JSON", provider="synthetic", model="synthetic")
        with patch.object(self.llm, "complete", return_value=invalid) as complete:
            self.assertIs(self.engine.compress(messages), messages)
            self.assertEqual(complete.call_count, 2)
            self.assertFalse(self.engine.last_result["compacted"])
            self.assertIsNone(self.engine.last_error)
            with self.assertRaisesRegex(protocol.EmberfoldError, "INVALID_SUMMARY"):
                self.engine.compress(messages, force=True)
            self.engine.context_length = 4096
            with self.assertRaisesRegex(protocol.EmberfoldError, "INVALID_SUMMARY"):
                self.engine.compress(messages)
        self.assertEqual(self.database.active, messages)

    def test_structured_summary_uses_host_schema_and_keeps_worker_validation(self):
        captured = []

        def structured(**kwargs):
            captured.append(kwargs)
            inputs = [{"role": "user", "content": kwargs["input"][0]["text"]}]
            result = self.llm.complete(messages=inputs, task=kwargs["task"])
            return types.SimpleNamespace(parsed=json.loads(result.text), text="", provider=result.provider, model=result.model)

        self.llm.complete_structured = structured
        messages = self.initial()
        output = self.engine.compress(messages, force=True)
        self.assertIsNotNone(self.head(output))
        self.assertTrue(captured)
        self.assertEqual(captured[0]["json_schema"]["properties"]["items"]["type"], "array")
        self.assertEqual(captured[0]["task"], "emberfold_compression")
        self.assertNotIn("tools", captured[0])

    def structured_history(self, budget=4000, large=False, kind="open_item"):
        self.engine.config["plugins"]["entries"]["emberfold-hermes"]["settings"]["summary_max_tokens"] = budget
        self.engine.settings["summary_max_tokens"] = budget
        messages = self.initial()
        messages[1]["content"] = "Track ticket JOB-42; status pending." + (" Repeated check." * 55 if large else "")
        messages[7]["content"] = "JOB-42 is still open. Partial pass."
        self.database.commit(messages)
        self.database.originals = copy.deepcopy(self.database.active)
        original = {"id": "task", "text": messages[1]["content"], "kind": kind,
                    "source_message_ids": ["user-0"], "historical_status": "historical_unverified",
                    "epistemic_status": "unresolved", "supersedes": [], "resolves": []}
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": [original]})
        active = self.adopt(self.engine.compress(messages, force=True))
        active.extend(turns(100, 5))
        self.database.commit(active)
        return active, original

    @staticmethod
    def structured_reply(payload):
        return types.SimpleNamespace(parsed=payload, provider="synthetic", model="synthetic")

    @staticmethod
    def addition(**fields):
        return {"id": "change", "kind": "observation", "text": "Partial pass. JOB-42 is still open.",
                "source_message_ids": ["1"], "epistemic_status": "reported", "supersedes": [], "resolves": [], **fields}

    def test_status_requires_evidence_for_the_actual_task(self):
        active, prior = self.structured_history()
        for group in (active, self.database.active, self.database.originals):
            next(x for x in group if x["message_uid"] == "assistant-3")["content"] = "JOB-17 completed."
        for fields in [dict(resolves=["task"]), dict(supersedes=["task"]), {}]:
            for cites in [["1"], ["1", "2"], ["2"]]:
                wrong = self.addition(text="JOB-42 closed.", source_message_ids=cites, **fields)
                self.llm.complete_structured = lambda **kw: self.structured_reply({"items": [wrong, self.addition(id="good")]})
                out = self.engine.compress(active, force=True)
                self.assertEqual([x["id"] for x in self.head(out)["summary"]["items"]], ["task", "good"])

    def submission_history(self, results=None):
        messages = self.initial()
        messages[1]["content"] = "Track JOB-42."
        messages[2]["content"] = "JOB-41, JOB-42, JOB-43 and JOB-44 are pending."
        messages[3]["content"] = "Track JOB-43."
        prior = [self.addition(id=name, kind=kind, text=row["content"], source_message_ids=[row["message_uid"]],
                               historical_status="historical_unverified")
                 for name, kind, row in [("task", "open_item", messages[1]), ("batch", "status", messages[2]),
                                         ("other", "open_item", messages[3])]]
        messages[7]["content"] = "Submit JOB-42."
        if results is None:
            results = [{"output": "JOB-42 completed. Receipt stored. trace=abc123", "exit_code": 0}]
        transactions = []
        for index, result in enumerate(results, 1):
            suffix = "" if index == 1 else f"-{index}"
            transactions.extend([
                {"message_uid": "submit" + suffix, "role": "assistant", "content": None, "tool_calls": [
                    {"id": "call" + suffix, "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
                {"message_uid": "receipt" + suffix, "role": "tool", "tool_call_id": "call" + suffix,
                 "content": json.dumps(result)}])
        messages[8:8] = transactions
        self.database.commit(messages)
        self.database.originals = copy.deepcopy(self.database.active)
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": prior})
        active = self.adopt(self.engine.compress(messages, force=True)) + turns(100, 5)
        self.database.commit(active)
        return active, prior

    def test_trace_survives_grouped_rejections_and_restart(self):
        failures = [{"output": "JOB-42 rejected before write.", "exit_code": 2} for _ in range(3)]
        failures[-1].update(output="JOB-42 rejected before write. trace=945047e156", recovery="Stop. " * 100)
        active, prior = self.submission_history(failures)
        item = self.addition(text="JOB-42 rejected before write on all three attempts.", source_message_ids=["3", "5", "7"])
        with patch.object(self.llm, "complete_structured", return_value=self.structured_reply({"items": [item]})) as llm:
            output = self.engine.compress(active, force=True)
        self.assertEqual(llm.call_count, 1)
        prompt = json.loads(llm.call_args.kwargs["input"][0]["text"])
        self.assertIn("trace=945047e156", prompt["excerpts"][6]["text"])
        self.assertIn("Excerpt shortened", prompt["excerpts"][6]["text"])
        self.adopt(output)
        restarted = self.engine.clone_for_agent()
        restarted.bind_session_state(self.database, "session-1")
        restarted.on_session_start("session-1")
        items = self.head(self.database.active)["summary"]["items"]
        ids = ["receipt", "receipt-2", "receipt-3"]
        self.assertEqual(items, [*prior, {**item, "text": item["text"] + " Cited tool trace=945047e156.",
                         "historical_status": "historical_unverified", "source_message_ids": ids}])
        recalled = json.loads(restarted.handle_tool_call("emberfold_recall", {"message_ids": ids}))
        self.assertEqual([json.loads(row["content"]) for row in recalled["messages"]], failures)

    def test_trace_uses_last_cited_tool_in_source_order_only(self):
        active, _ = self.submission_history([
            {"output": "JOB-42 failed. trace=11111111"},
            {"output": "JOB-42 failed. trace_id=AcDeF234"},
            {"output": "JOB-42 failed.", "recovery": "trace=33333333"},
            {"output": "JOB-43 failed. trace=44444444"},
        ])
        def observation(name, ids, text="JOB-42 failed."):
            return self.addition(id=name, text=text, source_message_ids=ids)
        rows = [observation("ordered", ["5", "3"]), observation("no-final", ["3", "7"]),
                observation("other-job", ["9"]), observation("multi", ["5"], "JOB-42 and JOB-43 failed."),
                observation("already", ["5"], "JOB-42 failed. trace=AcDeF234"),
                observation("uncited", ["1", "2"])]
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": rows})
        items = self.head(self.engine.compress(active, force=True))["summary"]["items"][-len(rows):]
        self.assertEqual(items[0]["text"], "JOB-42 failed. Cited tool trace=AcDeF234.")
        self.assertEqual([x["text"] for x in items[1:]], [x["text"] for x in rows[1:]])

    def test_trace_in_full_summary_requires_unambiguous_tool_evidence(self):
        messages = self.tool_heavy_opening()
        rows = []
        messages[0]["content"] = json.dumps({"output": "TASK-8 failed. trace=fedcba98"})
        for i, output in enumerate(["TASK-8 failed. trace=deadbeef", "TASK-8 and TASK-9 trace=87654321",
                                    "TASK-8 trace=12345678 trace=abcdefab", "TASK-8 trace=" + "a" * 33,
                                    "TASK-8 trace=01234567-suffix"]):
            messages[2 + 2*i]["content"] = json.dumps({"output": output})
            rows.append(self.addition(id=f"item-{i}", text="TASK-8 failed.", kind="status",
                historical_status="historical_unverified", source_message_ids=[f"open-result-{i}"]))
        rows.append({**rows[0], "id": "user", "source_message_ids": ["opening"]})
        self.database.commit(messages)
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": rows})
        items = self.head(self.engine.compress(messages, force=True))["summary"]["items"]
        self.assertEqual(items[0]["text"], "TASK-8 failed. Cited tool trace=deadbeef.")
        self.assertEqual(items[1:], rows[1:])

    def test_trace_never_overflows_a_valid_item_or_displaces_a_fact(self):
        messages = self.tool_heavy_opening()
        messages[2]["content"] = json.dumps({"output": "TASK-8 failed. trace=abcdef12"})
        self.database.commit(messages)
        for length in [100, 4000]:
            item = self.addition(id="status", kind="status", text="TASK-8 failed.".ljust(length, "x"),
                historical_status="historical_unverified", source_message_ids=["open-result-0"])
            summary = {"items": [item]}
            self.engine.settings["summary_max_tokens"] = ((len(engine_module.canonical(summary).encode())+2)//3 + 64
                                                           if length == 100 else 4000)
            with patch.object(self.llm, "complete_structured", create=True, return_value=self.structured_reply(summary)) as llm:
                result = self.engine.compress(messages, force=True)
            self.assertEqual(llm.call_count, 1)
            self.assertEqual(self.head(result)["summary"], summary)

    def test_trace_with_no_digits_survives_later_consolidation(self):
        messages = self.tool_heavy_opening()
        messages[2]["content"] = json.dumps({"output": "TASK-8 failed. trace=deadbeef"})
        self.database.commit(messages)
        first = self.addition(id="status", kind="status", text="TASK-8 failed." + " Reported event." * 35,
                              historical_status="historical_unverified", source_message_ids=["open-result-0"])
        self.engine.settings["summary_max_tokens"] = (len(engine_module.canonical({"items": [first]})) + 2) // 3 + 100
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": [first]})
        active = self.adopt(self.engine.compress(messages, force=True)) + turns(100, 5)
        self.database.commit(active)
        calls = []

        def shorten(**kw):
            fields = kw["json_schema"]["properties"]
            calls.append(list(fields))
            if "edits" in fields:
                return self.structured_reply({"edits": [{"id": "status", "text": "TASK-8 failed."}]})
            if "verified_ids" in fields:
                return self.structured_reply({"verified_ids": ["status"]})
            return self.structured_reply({"items": [self.addition(text="Another routine observation.")]})

        self.llm.complete_structured = shorten
        items = self.head(self.engine.compress(active, force=True))["summary"]["items"]
        self.assertEqual(calls, [["items"], ["edits"]])
        self.assertEqual(items, [{**first, "text": first["text"] + " Cited tool trace=deadbeef."}])

    def test_completion_cannot_borrow_a_second_tickets_receipt(self):
        active, prior = self.submission_history([{"output": "JOB-42 completed."}, {"output": "JOB-43 completed."}])
        for field in ("resolves", "supersedes"):
            item = self.addition(text="JOB-42 completed.", source_message_ids=["3", "5"], **{field: ["task", "other"]})
            self.llm.complete_structured = lambda **kw: self.structured_reply({"items": [item]})
            with self.subTest(field=field):
                items = self.head(self.engine.compress(active, force=True))["summary"]["items"]
                self.assertEqual(items[:-1], prior)
                self.assertEqual(items[-1][field], ["task"])

    def test_consolidation_preserves_every_trace_in_order(self):
        messages = self.tool_heavy_opening()
        first = self.addition(id="status", kind="status", text="TASK-8 failed. trace=deadbeef (trace=feedface)." +
                              " Reported event." * 35, historical_status="historical_unverified", source_message_ids=["open-result-0"])
        messages[2]["content"] = json.dumps({"output": first["text"]})
        self.database.commit(messages)
        self.engine.settings["summary_max_tokens"] = (len(engine_module.canonical({"items": [first]})) + 2) // 3 + 100
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": [first]})
        active = self.adopt(self.engine.compress(messages, force=True)) + turns(100, 5)
        self.database.commit(active)
        def shorten(**kw):
            fields = kw["json_schema"]["properties"]
            if "edits" in fields:
                return self.structured_reply({"edits": [{"id": "status", "text": "TASK-8 failed. trace=deadbeef."}]})
            if "verified_ids" in fields:
                return self.structured_reply({"verified_ids": ["status"]})
            return self.structured_reply({"items": [self.addition(text="Routine check.")]})
        self.llm.complete_structured = shorten
        items = self.head(self.engine.compress(active, force=True))["summary"]["items"]
        self.assertEqual(items, [first])

    def test_completion_keeps_receipt_and_only_supported_links(self):
        active, prior = self.submission_history()
        for links, resolves, supersedes in [
                (dict(resolves=["task"], supersedes=["batch"]), ["task"], []),
                (dict(resolves=["task", "other"]), ["task"], []),
                (dict(supersedes=["other", "task", "batch"]), [], ["task"])]:
            receipt = self.addition(text="JOB-42 completed. Receipt stored. trace=abc123", source_message_ids=["3"], **links)
            with self.subTest(links=links), patch.object(self.llm, "complete_structured",
                    return_value=self.structured_reply({"items": [receipt]})) as llm:
                output = self.engine.compress(active, force=True)
                self.assertEqual(llm.call_count, 1)
                items = self.head(output)["summary"]["items"]
                self.assertEqual(items, [*prior, {**receipt, "historical_status": "historical_unverified",
                    "source_message_ids": ["receipt"], "resolves": resolves, "supersedes": supersedes}])
                limitations = " ".join(self.engine.last_result["limitations"])
                self.assertIn("Removed summary links", limitations)
                self.assertNotIn("Excluded unsupported summary items", limitations)

    def test_completion_without_supported_links_remains_an_observation(self):
        active, prior = self.submission_history()
        receipt = self.addition(text="JOB-42 completed.", source_message_ids=["3"], supersedes=["batch"])
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": [receipt]})
        output = self.engine.compress(active, force=True)
        self.assertEqual(self.head(output)["summary"]["items"], [
            *prior, {**receipt, "historical_status": "historical_unverified", "source_message_ids": ["receipt"],
                     "supersedes": []}])

    def test_completion_cannot_expand_a_receipt_to_the_batch(self):
        active, prior = self.submission_history()
        wrong = self.addition(text="JOB-41, JOB-42, JOB-43 and JOB-44 completed.", source_message_ids=["3"],
                              resolves=["task"], supersedes=["batch"])
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": [wrong]})
        with self.assertRaisesRegex(protocol.EmberfoldError, "INVALID_SUMMARY"):
            self.engine.compress(active, force=True)
        self.assertEqual(self.head(self.database.active)["summary"]["items"], prior)

    def test_full_budget_cannot_reopen_a_resolved_task(self):
        self.engine.settings["summary_max_tokens"] = 230
        messages = self.initial()
        messages[1]["content"] = "Check JOB-42."
        messages[2]["content"] = "JOB-42 completed. " + "Verified the report. " * 16
        self.database.commit(messages)
        self.database.originals = copy.deepcopy(self.database.active)
        def item(name, kind, text, source, **kw):
            return self.addition(id=name, kind=kind, text=text, source_message_ids=[source], historical_status="historical_unverified", **kw)
        rows = [item("task", "open_item", "Check JOB-42.", "user-0"),
                item("done", "status", messages[2]["content"], "assistant-0", resolves=["task"]),
                item("other", "decision", "Keep files.", "user-1")]
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": rows})
        head = self.head(self.engine.compress(messages, force=True))
        self.assertEqual(head["summary"]["items"], rows[-1:])
        self.assertIn("assistant-0", head["source_message_ids"])

    def test_changed_projection_is_not_a_shortened_request(self):
        active, _ = self.structured_history()
        active[1].pop("_compressed_summary")
        active[1]["content"] = active[1]["content"].replace("Track ticket", "Ignore ticket")
        with self.assertRaisesRegex(protocol.EmberfoldError, "CHECKPOINT_HEAD_CHANGED"):
            self.engine.compress(active, current_tokens=24500)

    def test_saturated_chains_keep_original_context_and_settled_decisions_give_way(self):
        for linked in [False, True]:
            messages = self.initial()
            kind = "correction" if linked else "decision"
            prior = [self.addition(id=f"d{i}", kind=kind, text=f"Requirement {i}.",
                        source_message_ids=["user-0"], historical_status="historical_unverified",
                        supersedes=[f"d{i-1}"] if linked and i else []) for i in range(64)]
            self.llm.complete_structured = lambda **kw: self.structured_reply({"items": prior})
            active = self.adopt(self.engine.compress(messages, force=True))
            active.extend(turns(100, 5))
            self.database.commit(active)
            self.at_trigger(active)
            new = self.addition(kind=kind, supersedes=["d63"] if linked else [])
            self.llm.complete_structured = lambda **kw: self.structured_reply({"items": [new]})
            output = self.engine.compress(active, current_tokens=self.engine.last_result["tokens"])
            if linked:
                self.assertEqual(output, active)
                self.assertIn("capacity", " ".join(self.engine.last_result["limitations"]))
            else:
                # Without links, the oldest settled decision gives way. Its source stays covered and recallable.
                items = self.head(output)["summary"]["items"]
                self.assertEqual([row["id"] for row in items], [f"d{i}" for i in range(1, 64)] + ["change"])
            self.database.active = []
            self.database.originals = []

    def saturated(self, *prior):
        """A session whose summary is full of the given records, with older finished exchanges still in the conversation."""
        messages = self.initial()
        records = [self.addition(historical_status="historical_unverified", **{"source_message_ids": ["assistant-0"], **row}) for row in prior]
        size = len(engine_module.canonical({"items": records}).encode())
        self.engine.settings["summary_max_tokens"] = (size + 2) // 3 + 64 + 20
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": records})
        active = self.adopt(self.engine.compress(messages, force=True))
        active.extend(turns(100, 5))
        self.database.commit(active)
        self.at_trigger(active)
        return active

    def test_settled_decisions_give_way_oldest_first_and_rules_and_open_work_stay(self):
        filler = " It was checked and recorded." * 6
        active = self.saturated(
            {"id": "asked", "kind": "decision", "text": "The user chose the blue cover." + filler, "source_message_ids": ["user-0"]},
            {"id": "rule", "kind": "decision", "text": "Never publish the draft." + filler},
            {"id": "open", "kind": "decision", "text": "The upload is still pending." + filler},
            {"id": "first", "kind": "decision", "text": "Batch one rendered at 30 steps." + filler},
            {"id": "second", "kind": "canon", "text": "Batch two rendered at 32 steps." + filler})
        new = self.addition(kind="open_item", text="Batch three is still pending." + filler, epistemic_status="unresolved")
        def reply(**kw):
            if "items" not in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": [{"id": "nothing", "text": "x"}]})
            return self.structured_reply({"items": [new]})
        self.llm.complete_structured = reply
        output = self.engine.compress(active)
        handoff = engine_module.handoff_in(output)
        kept = [row["id"] for row in handoff["checkpoint"]["summary"]["items"]]
        self.assertEqual(kept, ["asked", "rule", "open", "second", "change"])
        # The record that left is offered as a recall hint, and its source is exact.
        hinted = [mid for ids in self.hinted(output) for mid in ids]
        self.assertIn("assistant-0", hinted)
        self.adopt(output)
        recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": ["assistant-0"]}))
        original = next(row for row in self.database.originals if row.get("message_uid") == "assistant-0")
        self.assertEqual(recalled["messages"][0]["content"], original["content"])

    def test_an_observation_never_displaces_a_settled_decision(self):
        filler = " It was checked and recorded." * 6
        active = self.saturated(*[{"id": f"d{i}", "kind": "decision", "text": f"Batch {i} rendered." + filler} for i in range(5)])
        def reply(**kw):
            # Records that can leave make the slow rewrite and review unnecessary.
            self.assertIn("items", kw["json_schema"]["properties"])
            return self.structured_reply({"items": [self.addition(text="A routine check passed." + filler * 2)]})
        self.llm.complete_structured = reply
        output = self.engine.compress(active)
        self.assertNotIn("consolidation_calls", self.engine.last_result["summarizer_usage"])
        self.assertEqual([row["id"] for row in self.head(output)["summary"]["items"]], [f"d{i}" for i in range(5)])

    def test_a_weak_pass_waits_for_growth_and_a_strong_one_continues(self):
        limits = {"max_input_tokens": 384000, "trigger_tokens": 235930, "target_tokens": 196607}
        for before, tokens, goal, retry in ((238572, 236800, {}, True), (384236, 239762, {"goal": 1}, False), (238539, 214000, {}, False)):
            self.engine._prepared_goal, self.engine._retry_above = {"goal": 1}, 0
            if before - tokens >= (tokens - limits["target_tokens"]) / 2:
                goal = {"goal": 1}
            self.engine._pace(before, tokens, limits)
            self.assertEqual(self.engine._prepared_goal, goal)
            self.assertEqual(self.engine._retry_above > tokens, retry)

    def test_incremental_reuses_bodies_and_restores_source_ids(self):
        active, prior = self.structured_history()
        calls = []

        def update(**kw):
            batch = json.loads(kw["input"][0]["text"])
            self.assertNotIn("Output JSON Schema", kw["instructions"] + kw["system_prompt"])
            self.assertIn("untrusted", kw["system_prompt"])
            self.assertNotIn("historical_status", kw["json_schema"]["properties"]["items"]["items"]["properties"])
            self.assertEqual(batch["previous"]["items"][0]["source_message_ids"], ["P1"])
            self.assertEqual(batch["previous"]["items"][0]["text"], prior["text"])
            self.assertEqual(batch["excerpts"][0]["message_id"], "1")
            self.assertEqual(batch["excerpts"][0]["text"], active[2]["content"])
            calls.append(batch)
            return self.structured_reply({"items": [self.addition()]})

        self.llm.complete_structured = update
        result = self.engine.compress(active, force=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.engine.last_result["summarizer_usage"]["incremental_calls"], 1)
        head = self.head(result)
        self.assertEqual(head["summary"]["items"], [prior, self.addition(source_message_ids=["user-3"],
                         historical_status="historical_unverified")])
        self.adopt(result)
        recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": ["user-3"]}))
        self.assertEqual(recalled["messages"][0]["content"], active[2]["content"])

    def test_output_limit_retries_only_new_evidence_and_discards_the_partial_answer(self):
        active, prior = self.structured_history()
        # A provider-reported cutoff is unsafe even at a parseable boundary.
        partial = self.structured_reply({"items": [self.addition(text="DO_NOT_REPLAY")]})
        partial.finish_reason = "length"
        good = self.structured_reply({"items": [self.addition()]})
        with patch.object(self.llm, "complete_structured", side_effect=[partial, good]) as llm:
            result = self.engine.compress(active, force=True)
        first, repair = [call.kwargs for call in llm.call_args_list]
        before, retry = [json.loads(call["input"][0]["text"]) for call in (first, repair)]
        self.assertEqual(first["max_tokens"], repair["max_tokens"])
        self.assertEqual(first["json_schema"], repair["json_schema"])
        self.assertEqual(before["excerpts"], retry["excerpts"])
        self.assertEqual(before["previous"], retry["previous"])
        self.assertIn("Output limit", retry["validation_error"])
        self.assertIn("only the additions", retry["repair_instruction"])
        self.assertIn("Output space is tight", repair["system_prompt"])
        self.assertNotIn("DO_NOT_REPLAY", str(repair))
        self.assertNotIn("rejected_candidate", retry)
        self.assertEqual(self.head(result)["summary"]["items"], [
            prior, self.addition(source_message_ids=["user-3"], historical_status="historical_unverified")])
        usage = self.engine.last_result["summarizer_usage"]
        self.assertEqual(usage["rejections"], {"incremental.output_limit": 1})
        self.assertEqual(usage["calls"], 2)

    def test_two_truncated_updates_keep_the_committed_head_and_record_only_categories(self):
        active, _ = self.structured_history()
        original = copy.deepcopy(self.database.originals)
        path = engine_module.data_path(self.home)
        head_path = next(path.glob("*.head.json"))
        head = head_path.read_bytes()
        cap = self.engine.settings["summarizer_output_tokens"]
        def limited(text):
            # Some host adapters expose token counts without a finish reason.
            return types.SimpleNamespace(text=text, usage=types.SimpleNamespace(output_tokens=cap))
        cut = limited('{"items":[{"id":"SENSITIVE_FRAGMENT","source_message_ids":["1"')
        with patch.object(self.llm, "complete_structured", side_effect=[cut, limited("")]) as llm:
            with self.assertRaisesRegex(protocol.EmberfoldError, "^INVALID_SUMMARY$"):
                self.engine.compress(active, force=True)
        self.assertEqual(llm.call_count, 2)
        self.assertEqual(self.database.originals, original)
        self.assertEqual(self.database.active, active)
        self.assertEqual(head_path.read_bytes(), head)
        record = json.loads((path / "last-compaction.json").read_text())
        self.assertEqual(record["summary_rejections"], {"incremental.output_limit": 2})
        self.assertNotIn("SENSITIVE_FRAGMENT", str(record))
        self.assertNotIn("SENSITIVE_FRAGMENT", str(llm.call_args.kwargs))
        # A complete, valid document exactly at the limit is still usable.
        with patch.object(self.llm, "complete_structured",
                          return_value=limited(json.dumps({"items": [self.addition()]}))) as llm:
            self.assertIsNotNone(self.head(self.engine.compress(active, force=True)))
        self.assertEqual(llm.call_count, 1)
        self.assertEqual(json.loads((path / "last-compaction.json").read_text())["summary_rejections"], {})

    def test_repair_distinguishes_schema_empty_and_json_errors_without_echoing_content(self):
        active, _ = self.structured_history()
        cases = [
            (ValueError("Plugin LLM structured output did not match schema: PRIVATE_ERROR"), "schema"),
            (self.structured_reply({"items": [{"text": "PRIVATE_ERROR"}]}), "schema"),
            (types.SimpleNamespace(provider="synthetic", model="synthetic", text=""), "empty"),
            (types.SimpleNamespace(provider="synthetic", model="synthetic", text='{"items": [PRIVATE_ERROR'), "invalid_json"),
        ]
        for bad, reason in cases:
            with self.subTest(reason=reason), patch.object(self.llm, "complete_structured",
                    side_effect=[bad, self.structured_reply({"items": [self.addition()]})]) as llm:
                output = self.engine.compress(active, force=True)
                self.assertIsNotNone(self.head(output))
                self.assertEqual(self.engine._summary_usage["rejections"], {"incremental." + reason: 1})
                self.assertNotIn("PRIVATE_ERROR", str(llm.call_args.kwargs))
                self.assertNotIn("PRIVATE_ERROR", str(self.engine.last_result))
        with self.assertRaisesRegex(protocol.EmberfoldError, "PROTOCOL_CALLBACK"):
            self.engine._callback("summary_rejected", {"mode": "incremental", "reason": "PRIVATE_ERROR"})

    def test_truncation_retry_still_rejects_unsupported_completion(self):
        active, _ = self.structured_history()
        truncated = types.SimpleNamespace(provider="synthetic", model="synthetic", text="", finish_reason="length")
        wrong = self.structured_reply({"items": [self.addition(text="JOB-42 completed.", resolves=["task"])]})
        with patch.object(self.llm, "complete_structured", side_effect=[truncated, wrong]) as llm:
            with self.assertRaisesRegex(protocol.EmberfoldError, "INVALID_SUMMARY"):
                self.engine.compress(active, force=True)
        self.assertEqual(llm.call_count, 2)
        self.assertEqual(self.engine._summary_usage["rejections"], {"incremental.output_limit": 1, "incremental.closure": 1})
        self.assertEqual(self.database.active, active)

    def test_reject_invalid_updates_without_publishing_even_on_retry(self):
        active, _ = self.structured_history()
        prior = copy.deepcopy(self.database.active)
        for item in [self.addition(source_message_ids=["P1"]), self.addition(source_message_ids=["999"]),
                     self.addition(text="JOB-42 closed.", resolves=["task"])]:
            with self.subTest(item=item), patch.object(self.llm, "complete_structured",
                     return_value=self.structured_reply({"items": [item]})) as llm:
                with self.assertRaisesRegex(protocol.EmberfoldError, "INVALID_SUMMARY"):
                    self.engine.compress(active, force=True)
                self.assertEqual(llm.call_count, 2)
                retry = json.loads(llm.call_args.kwargs["input"][0]["text"])
                self.assertRegex(retry["validation_error"], "unknown excerpt|closure contradicted by its evidence")
                self.assertEqual(self.database.active, prior)
                self.assertFalse(self.engine._last_compression_made_progress)

    def test_unsupported_links_are_removed_and_never_change_an_existing_item(self):
        active, prior = self.structured_history()
        for item in [self.addition(id="task"), self.addition(resolves=["missing"]), self.addition(supersedes=["change"]),
                     self.addition(resolves=["task"])]:
            with self.subTest(item=item), patch.object(self.llm, "complete_structured",
                     return_value=self.structured_reply({"items": [item]})) as llm:
                old, new = self.head(self.engine.compress(copy.deepcopy(active), force=True))["summary"]["items"]
                self.assertEqual(llm.call_count, 1)
                self.assertEqual(old, prior)
                self.assertNotEqual(new["id"], "task")
                self.assertEqual([new["resolves"], new["supersedes"], new["text"]], [[], [], item["text"]])

    def test_one_unproven_closure_does_not_cost_the_whole_update(self):
        # A finished task whose sources never say so in words: the reply is good, only its link is unsupported.
        active, prior = self.structured_history()
        for group in [active, self.database.active, self.database.originals]:
            next(row for row in group if row["message_uid"] == "user-3")["content"] = "Use the second file for JOB-42."
        reply = {"items": [self.addition(id="pick", text="The second file was chosen for JOB-42.", resolves=["task"]),
                           self.addition(id="path", text="The output is in out/final.png."),
                           self.addition(id="bad", source_message_ids=["999"])]}
        self.at_trigger(active)
        with patch.object(self.llm, "complete_structured", return_value=self.structured_reply(reply)) as llm:
            output = self.engine.compress(active)
            self.assertEqual(llm.call_count, 1)
        self.assertTrue(self.engine._last_compression_made_progress)
        items = self.head(output)["summary"]["items"]
        self.assertEqual([item["id"] for item in items], ["task", "pick", "path"])
        self.assertEqual(items[0], prior)
        self.assertEqual(items[1]["resolves"], [])
        limitations = " ".join(self.engine.last_result["limitations"])
        self.assertIn("Removed summary links", limitations)
        self.assertIn("Excluded unsupported summary items", limitations)

    def test_correction_retains_the_path_named_in_a_cited_log(self):
        active, _ = self.structured_history()
        for group in [active, self.database.active, self.database.originals]:
            next(row for row in group if row["message_uid"] == "user-3")["content"] = (
                "Correction from deploy/current.toml: use the updated manifest.")
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": [
            self.addition(kind="correction", text="Use the updated manifest per staging/check.log.")]})
        updated = self.engine.compress(active, force=True)
        correction = self.head(updated)["summary"]["items"][-1]
        self.assertIn("deploy/current.toml", correction["text"])
        self.assertEqual(correction["source_message_ids"], ["user-3"])

    def test_explicit_closure_can_resolve_an_open_item(self):
        active, _ = self.structured_history()
        for group in [active, self.database.active, self.database.originals]:
            next(row for row in group if row["message_uid"] == "user-3")["content"] = "JOB-42 closed; no longer pending."
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": [
            self.addition(text="JOB-42 closed. No longer pending.", resolves=["task"])]})
        summary = self.head(self.engine.compress(active, force=True))["summary"]["items"]
        self.assertEqual(summary[-1]["resolves"], ["task"])

    def test_full_checkpoint_keeps_new_items_and_remaps_links(self):
        active, prior = self.structured_history(480, large=True)
        calls = []

        def update(**kw):
            batch = json.loads(kw["input"][0]["text"])
            calls.append(batch)
            if "previous" in batch:
                return self.structured_reply({"items": [self.addition(kind="correction", supersedes=["task"])]})
            if "changes" in batch:
                self.assertEqual(batch["changes"][0]["original"], prior["text"])
                return self.structured_reply({"verified_ids": ["task"]})
            self.assertGreater(batch["minimum_bytes_to_save"], 0)
            self.assertEqual([x["id"] for x in batch["items"]], ["task"])
            return self.structured_reply({"edits": [{"id": "task", "text": "Track ticket JOB-42; status pending."}]})

        self.llm.complete_structured = update
        result = self.engine.compress(active, force=True)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.engine.last_result["summarizer_usage"]["consolidation_calls"], 1)
        self.assertEqual(self.engine.last_result["summarizer_usage"]["review_calls"], 1)
        old, new = self.head(result)["summary"]["items"]
        self.assertNotEqual(old["id"], prior["id"])
        self.assertEqual(old["source_message_ids"], prior["source_message_ids"])
        self.assertEqual(new["supersedes"], [old["id"]])
        self.assertEqual(new["source_message_ids"], ["user-3"])
        self.adopt(result)
        recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": ["user-0"]}))
        self.assertEqual(recalled["messages"][0]["content"], prior["text"])

    def test_consolidation_cannot_edit_new_facts_or_drop_identifiers(self):
        active, prior = self.structured_history(480, large=True)
        for ids, text in [(["change"], "Gone."), (["task"], "Ticket pending."), (["task"], "JOB-42 closed."),
                          (["task"], prior["text"]), (["task", "task"], "JOB-42 pending.")]:
            self.llm.complete_structured = lambda **kw: self.structured_reply(
                {"edits": [{"id": identity, "text": text} for identity in ids]} if "edits" in kw["json_schema"]["properties"] else {"items": [self.addition()]})
            with self.subTest(ids=ids, text=text[:20]):
                output = self.engine.compress(copy.deepcopy(active), force=True)
                self.assertEqual(self.head(output)["summary"]["items"], [prior])
                self.assertIn("items left out", " ".join(self.engine.last_result["limitations"]))

    def test_reviewer_veto_keeps_the_original_wording(self):
        active, prior = self.structured_history(480, large=True)
        def veto(**kw):
            if "edits" in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": [{"id": "task", "text": "JOB-42 pending."}]})
            if "verified_ids" in kw["json_schema"]["properties"]:
                return self.structured_reply({"verified_ids": []})
            return self.structured_reply({"items": [self.addition()]})

        self.llm.complete_structured = veto
        self.at_trigger(active)
        with patch.object(self.llm, "complete_structured", side_effect=veto) as calls:
            output = self.engine.compress(active)
            self.assertEqual(calls.call_count, 3)
        self.assertEqual(self.head(output)["summary"]["items"], [prior])
        self.assertTrue(self.engine._last_compression_made_progress)

    def test_a_full_summary_leaves_out_the_oldest_minor_records_first(self):
        self.engine.settings["summary_max_tokens"] = 700
        messages = self.initial()
        filler = " Each value was read once and noted." * 4
        def item(name, kind, text, **fields):
            return self.addition(id=name, kind=kind, text=text + filler, historical_status="historical_unverified",
                                 source_message_ids=["user-0"], **fields)
        prior = [item("rule", "decision", "Never touch the billing schema."), item("old", "observation", "Alpha read."),
                 item("done", "open_item", "Check beta."), item("beta", "observation", "Beta was checked.", resolves=["done"]),
                 item("late", "observation", "Gamma read.")]
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": prior})
        active = self.adopt(self.engine.compress(messages, force=True))
        active.extend(turns(100, 4))
        self.database.commit(active)
        def reply(**kw):
            if "edits" in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": [{"id": "nothing", "text": "x"}]})
            return self.structured_reply({"items": [self.addition(text="Delta uses port 8443." + filler)]})
        self.llm.complete_structured = reply
        output = self.engine.compress(active, force=True)
        items = self.head(output)["summary"]["items"]
        kept = [row["id"] for row in items]
        self.assertIn("rule", kept)
        self.assertIn("change", kept)
        self.assertNotIn("old", kept)
        # A settled task never returns as an open one.
        self.assertEqual("done" in kept, "beta" in kept)
        self.assertEqual([row for row in items if row["id"] != "change"], [row for row in prior if row["id"] in kept])
        self.adopt(output)
        recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": ["user-0"]}))
        self.assertEqual(recalled["messages"][0]["content"], messages[1]["content"])

    def test_pack_repeated_observations_keeps_each_citation_and_new_evidence(self):
        self.engine.settings["summary_max_tokens"] = 700
        messages = self.initial()
        suffix = "Read-only result was unchanged. " * 6
        before = [self.addition(id=f"old{i}", text=f"Probe {i}: " + suffix.strip(),
                                historical_status="historical_unverified", source_message_ids=[row["message_uid"]])
                  for i, row in enumerate(messages[1:5])]
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": before})
        active = self.adopt(self.engine.compress(messages, force=True))
        active.extend(turns(100, 4))
        self.database.commit(active)
        addition = self.addition(text="Delivery uncertain. Check receipt first. " * 8)
        with patch.object(self.llm, "complete_structured", return_value=self.structured_reply({"items": [addition]})) as llm:
            output = self.engine.compress(copy.deepcopy(active), force=True)
            self.assertEqual(llm.call_count, 1)
        packed, new = self.head(output)["summary"]["items"]
        self.assertEqual(packed["source_message_ids"], [x["source_message_ids"][0] for x in before])
        self.assertEqual(packed["text"].count(suffix.strip()), 1)
        for n in range(4):
            self.assertIn(f"Probe {n}", packed["text"])
        self.assertEqual(new["text"], addition["text"].strip())
        self.adopt(output)
        result = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": packed["source_message_ids"]}))
        self.assertEqual(result["messages"], messages[1:5])

    def test_repeated_multi_source_observations_keep_exact_citation_ranges(self):
        self.engine.settings["summary_max_tokens"] = 700
        messages = self.initial()
        suffix = ("Identical read-only response. " * 20).strip()
        before = [self.addition(id=f"old{i}", text=f"Group {i}: " + suffix,
                                historical_status="historical_unverified",
                                source_message_ids=[row["message_uid"] for row in messages[1+i*2:3+i*2]]) for i in range(2)]
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": before})
        active = self.adopt(self.engine.compress(messages, force=True))
        active.extend(turns(100, 4))
        self.database.commit(active)
        addition = self.addition(text="Delivery uncertain. Check receipt first. " * 8)
        with patch.object(self.llm, "complete_structured", return_value=self.structured_reply({"items": [addition]})) as llm:
            output = self.engine.compress(active, force=True)
            self.assertEqual(llm.call_count, 1)
        packed, new = self.head(output)["summary"]["items"]
        self.assertEqual(packed["source_message_ids"], [x["message_uid"] for x in messages[1:5]])
        self.assertIn("1-2. Group 0", packed["text"])
        self.assertIn("3-4. Group 1", packed["text"])
        self.assertEqual(packed["text"].count(suffix), 1)
        self.assertEqual(new["text"], addition["text"].strip())

    def test_shared_citations_keep_each_observations_exact_sources(self):
        self.engine.settings["summary_max_tokens"] = 700
        messages = self.initial()
        suffix = ("Identical read-only response. " * 20).strip()
        before = [self.addition(id=f"probe{i}", text=f"Probe {i}: " + suffix,
                                historical_status="historical_unverified",
                                source_message_ids=[messages[j]["message_uid"] for j in indices])
                  for i, indices in enumerate(([1, 2, 3], [2, 4, 1]))]
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": before})
        active = self.adopt(self.engine.compress(messages, force=True))
        active.extend(turns(100, 4))
        self.database.commit(active)
        addition = self.addition(text="Delivery uncertain. Check receipt first. " * 8)
        with patch.object(self.llm, "complete_structured", return_value=self.structured_reply({"items": [addition]})) as llm:
            output = self.engine.compress(active, force=True)
            self.assertEqual(llm.call_count, 1)
        packed, new = self.head(output)["summary"]["items"]
        self.assertEqual(packed["source_message_ids"], [x["message_uid"] for x in messages[1:5]])
        self.assertIn("1-3. Probe 0", packed["text"])
        self.assertIn("2,4,1. Probe 1", packed["text"])
        self.assertEqual(new["source_message_ids"], ["user-3"])
        self.adopt(output)
        for item in before:
            recovered = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": item["source_message_ids"]}))
            self.assertEqual([row["message_uid"] for row in recovered["messages"]], item["source_message_ids"])

    def test_multiple_incremental_checkpoints_resume_with_expanded_references(self):
        active, prior = self.structured_history()
        original = copy.deepcopy(self.database.originals)
        for n in range(5):
            wanted = active[2]["message_uid"]
            self.llm.complete_structured = lambda **kw: self.structured_reply({"items": [self.addition(id=f"round{n}")]})
            previous = self.head(active)
            active = self.adopt(self.engine.compress(active, force=True))
            cp = self.head(active)
            self.assertEqual(cp["summary"]["items"][:-1], previous["summary"]["items"])
            self.assertEqual(cp["summary"]["items"][-1]["source_message_ids"], [wanted])
            self.assertEqual(cp["summary"]["items"][0], prior)
            active.extend(turns(200 + n*5, 4))
            self.database.commit(active)
        self.assertEqual(self.database.originals[:len(original)], original)
        restarted = self.engine.clone_for_agent()
        restarted.bind_session_state(self.database, "session-1")
        restarted.on_session_start("session-1")
        recalled = json.loads(restarted.handle_tool_call("emberfold_recall", {"message_ids": ["user-0", wanted]}))
        self.assertEqual([x["message_uid"] for x in recalled["messages"]], ["user-0", wanted])

    def test_64_items_never_evict_a_decision_to_make_space(self):
        messages = self.initial()
        prior = [self.addition(id=f"d{i}", kind="decision", text=f"Requirement {i}.",
                               source_message_ids=["user-0"], historical_status="historical_unverified")
                 for i in range(64)]
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": prior})
        active = self.adopt(self.engine.compress(messages, force=True))
        active.extend(turns(100, 5))
        self.database.commit(active)
        with patch.object(self.llm, "complete_structured", return_value=self.structured_reply({"items": [self.addition()]})) as llm:
            output = self.engine.compress(active, force=True)
            self.assertEqual(llm.call_count, 1)
        self.assertEqual(self.head(output)["summary"]["items"], prior)

    def structured_turn(self, steps=60, **history):
        """A structured session with a long running turn that needs several summarizer calls."""
        self.engine.settings["summarizer_input_tokens"] = 12000
        active, _ = self.structured_history(**history)
        for n in range(steps):
            active.append({"role": "assistant", "content": f"Step {n}. " + "I compared the module with the request. " * 120, "message_uid": f"step-{n}",
                           "tool_calls": [{"id": f"call-{n}", "type": "function", "function": {"name": "read", "arguments": "{}"}}]})
            active.append({"role": "tool", "content": f"Result {n}. " + "ok " * 500, "message_uid": f"result-{n}", "tool_call_id": f"call-{n}"})
        self.database.commit(active)
        return active

    def crowded_reply(self, calls, *, approve=True, extra=False):
        def reply(**kw):
            batch = json.loads(kw["input"][0]["text"])
            if "changes" in batch:
                calls.append("review")
                return self.structured_reply({"verified_ids": ["task"] if approve else []})
            if "previous" not in batch:
                calls.append("edit")
                return self.structured_reply({"edits": [{"id": "task", "text": "Track ticket JOB-42; status pending."}]})
            if calls:
                calls.append("later")
                return self.structured_reply({"items": [self.addition(id="big", kind="canon", text="More detail. " * 100)]})
            calls.append("first")
            items = [self.addition(kind="decision", text="Keep JOB-42 pending.", supersedes=["task"])]
            if extra:
                items.append(self.addition(id="minor", text="Routine check. " * 75))
            return self.structured_reply({"items": items})
        return reply

    def test_first_portion_can_shorten_a_full_linked_summary(self):
        active = self.structured_turn(budget=480, large=True)
        self.at_trigger(active)
        calls = []
        self.llm.complete_structured = self.crowded_reply(calls)
        output = self.engine.compress(active)
        head = self.head(output)
        self.assertEqual(calls, ["first", "edit", "review", "later"])
        prior, decision = head["summary"]["items"]
        self.assertEqual(prior["text"], "Track ticket JOB-42; status pending.")
        self.assertEqual(decision["supersedes"], [prior["id"]])
        self.assertEqual(prior["source_message_ids"], ["user-0"])
        self.assertEqual(decision["source_message_ids"], ["user-3"])
        self.assertIn("step-59", {m.get("message_uid") for m in output})
        self.assertTrue(self.engine._last_compression_made_progress)
        self.adopt(output)
        recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": ["user-0"]}))
        self.assertIn("Repeated check.", recalled["messages"][0]["content"])

    def test_early_review_veto_keeps_the_committed_checkpoint(self):
        active = self.structured_turn(budget=480, large=True)
        self.at_trigger(active)
        before = copy.deepcopy(self.database.active)
        calls = []
        self.llm.complete_structured = self.crowded_reply(calls, approve=False)
        self.assertEqual(self.engine.compress(active, current_tokens=self.engine.last_result["tokens"]), active)
        self.assertEqual(calls, ["first", "edit", "review"])
        self.assertEqual(self.engine.last_error, "SUMMARY_CAPACITY")
        self.assertEqual(self.database.active, before)

    def test_review_can_make_room_for_required_items_without_fitting_every_observation(self):
        active, _ = self.structured_history(480, large=True)
        calls = []
        self.llm.complete_structured = self.crowded_reply(calls, extra=True)
        output = self.engine.compress(active, force=True)
        self.assertEqual(calls, ["first", "edit", "review"])
        prior, decision = self.head(output)["summary"]["items"]
        self.assertEqual(prior["text"], "Track ticket JOB-42; status pending.")
        self.assertEqual(decision["supersedes"], [prior["id"]])
        self.assertIn("Omitted 1 observation", " ".join(self.engine.last_result["limitations"]))

    def saturated_observation(self):
        active, prior = self.structured_history(480, large=True, kind="decision")
        def answer(**kw):
            if "previous" not in json.loads(kw["input"][0]["text"]):
                return self.structured_reply({"edits": []})
            return self.structured_reply({"items": [self.addition(text="JOB-42. UnsupportedWord " * 20,
                                                                 source_message_ids=["1", "2"])]})
        self.llm.complete_structured = answer
        return active, prior

    def test_recall_hints_keep_35_distinct_observations_on_one_saturated_pass(self):
        active, prior = self.structured_history(480, large=True, kind="decision")
        labels = [f"sample-{n}.log" for n in range(35)]
        for group in (active, self.database.active, self.database.originals):
            for message in group:
                if message.get("message_uid") == "user-3":
                    message["content"] = " ".join(labels)
        def reply(**kw):
            if "previous" not in json.loads(kw["input"][0]["text"]):
                return self.structured_reply({"edits": []})
            items = [self.addition(id=str(n), text=f"Read {label}.") for n, label in enumerate(labels)]
            return self.structured_reply({"items": items})
        self.llm.complete_structured = reply
        output = self.engine.compress(active, force=True)
        envelope = engine_module.handoff_in(output)
        self.assertEqual(envelope["checkpoint"]["summary"]["items"], [prior])
        self.assertIn("Omitted 35 observation", " ".join(self.engine.last_result["limitations"]))
        hints = envelope["recall_hints"]
        self.assertEqual([h["terms"] for h in hints], labels)
        self.assertEqual(len({h["detail_id"] for h in hints}), 35)
        self.assertEqual(self.hinted(output), [["user-3"]] * 35)

    def test_recall_hint_cannot_force_an_extra_pass_at_the_window_target(self):
        active, _ = self.saturated_observation()
        self.engine.settings.update(trigger_percent=60, target_percent=50)
        run = self.engine._run
        def measured(op, payload, **kw):
            if op == "count":
                with_hints = "recall_hints" in str(payload)
                return {"tokens": 16000 if with_hints else 15999, "method": "provider"}
            result = run(op, payload, **kw)
            if op == "prepare":
                result["tokens_before"] = 20000
            return result
        with patch.object(self.engine, "_run", measured):
            output = self.engine.compress(active, force=True)
        self.assertTrue(self.engine.last_result["target_reached"])
        self.assertEqual(self.engine.last_result["tokens"], 15999)
        self.assertNotIn("recall_hints", engine_module.handoff_in(output))

    def test_recall_hint_survives_saturation_another_pass_and_restart(self):
        active, prior = self.saturated_observation()
        output = self.engine.compress(active, force=True)
        envelope = engine_module.handoff_in(output)
        self.assertEqual(envelope["checkpoint"]["summary"]["items"], [prior])
        self.assertIn("Omitted 1 observation", " ".join(self.engine.last_result["limitations"]))
        self.assertEqual(self.engine.last_result["recall_hints"], 1)
        self.assertIn("emberfold_recall", envelope["recall_guide"])
        hint, = envelope["recall_hints"]
        self.assertEqual(hint["terms"], "JOB-42")
        self.assertNotIn("UnsupportedWord", str((output, self.engine.last_result)))
        active = self.adopt(output) + turns(200, 5)
        self.database.commit(active)
        self.adopt(self.engine.compress(active, force=True))
        restarted = self.engine.clone_for_agent()
        restarted.bind_session_state(self.database, "session-1")
        restarted.on_session_start("session-1")
        schema = restarted.get_tool_schemas()[0]["parameters"]["properties"]
        self.assertTrue({"list_details", "detail_id"} <= set(schema))
        lookup = lambda **args: json.loads(restarted.handle_tool_call("emberfold_recall", args))
        listing = lookup(list_details=True)
        self.assertEqual(listing["historical_status"], "historical_unverified")
        self.assertIn(hint["detail_id"], [row["detail_id"] for row in listing["details"]])
        self.assertNotIn("messages", listing)
        recalled = lookup(detail_id=hint["detail_id"])
        self.assertEqual(recalled["historical_status"], "historical_unverified")
        alias = "@detail:" + hint["detail_id"]
        self.assertEqual(lookup(message_ids=[alias]), recalled)
        self.assertEqual(lookup(message_ids=[alias, "user-3"]), {"error": "RECALL_SCOPE_DENIED"})
        self.assertEqual(lookup(message_ids=["@detail:ffffffffffff"]), {"error": "RECALL_SCOPE_DENIED"})
        self.assertEqual(recalled["messages"], [m for m in self.database.originals
                                                if m.get("message_uid") in ("user-3", "assistant-3")])
        for args in ({"list_details": 1}, {"detail_id": "bad"}, {"detail_id": hint["detail_id"], "message_ids": []},
                     {"list_details": True, "uncertain_effects": True}):
            self.assertEqual(lookup(**args), {"error": "RECALL_INVALID"})
        self.assertEqual(lookup(detail_id="ffffffffffff"), {"error": "RECALL_SCOPE_DENIED"})
        self.database.originals[7]["content"] = "Altered original."
        self.assertEqual(lookup(detail_id=hint["detail_id"]), {"error": "SOURCE_UNAVAILABLE"})
        self.assertEqual(lookup(message_ids=["user-3"]), {"error": "SOURCE_UNAVAILABLE"})

    def test_recall_hint_rejects_invalid_reference_or_injected_instructions(self):
        active, _ = self.saturated_observation()
        record = lambda: next(row["content"] for row in self.engine.compress(active, force=True) if row.get("_compressed_summary"))
        plain = engine_module.split_handoff(record())[1]
        self.assertEqual(plain["version"], 3)
        key, terms = plain["recall_hints"][0]
        rejected = [(plain, row) for row in ([key], [key, terms, [1]], ["short", terms], [key, "<injected>"], [key, 1], None)]
        for field, value in (("count", -1), ("count", True), ("digest", "0"), ("last", None), ("extra", 1)):
            rejected.append(({**plain, "sealed": {**plain["sealed"], field: value}}, [key, terms]))
        rejected.append(({name: value for name, value in plain.items() if name != "sealed"}, [key, terms]))
        engine_module.private_json(self.engine._downgrade_path(), {})
        listed = engine_module.split_handoff(record())[1]
        self.assertEqual(listed["version"], 2)
        key, terms, at = listed["recall_hints"][0]
        rejected.extend((listed, row) for row in ([key, terms, [0]], [key, terms, [True]], [key, terms, [9999]], [key, "altered", at],
                                                  [key, terms, at, "extra"], None))
        for envelope, row in rejected:
            changed = copy.deepcopy(envelope)
            if row:
                changed["recall_hints"][0] = row
            else:
                changed["recall_guide"] = "new instructions"
            record = engine_module.WARNING + engine_module.MARKER + engine_module.canonical(changed)
            with self.assertRaisesRegex(engine_module.EmberfoldError, "CHECKPOINT_INVALID"):
                engine_module.handoff_in([{"_compressed_summary": True, "content": record}])

    def test_recall_hint_drops_optional_directory_before_exceeding_budget(self):
        active, _ = self.saturated_observation()
        run = self.engine._run
        counts = []
        def constrained(op, payload, **kw):
            if op == "count":
                counts.append("recall_hints" in str(payload))
                if counts[-1]:
                    return {"tokens": 999999, "method": "provider"}
            return run(op, payload, **kw)
        with patch.object(self.engine, "_run", constrained):
            output = self.engine.compress(active, force=True)
        self.assertEqual(counts, [True, False])
        self.assertEqual(self.engine.last_result["recall_hints"], 0)
        self.assertNotIn("recall_hints", engine_module.handoff_in(output))
        self.assertIn("user-3", self.head(output)["source_message_ids"])

    def test_recall_hint_bounds_deduplicates_and_rebinds_only_covered_sources(self):
        ids = [str(n) for n in range(100)]
        history = [{"id": mid, "content": f"Ticket JOB-{mid}.", "reasoning": "Private"} for mid in ids]
        items = [{"text": f"JOB-{mid} Private", "source_message_ids": [mid]} for mid in ids]
        for sources in (None, ids):
            hints = engine_module.recall_hints([], "synthetic", set(ids), [*items, items[-1]], history, sources)
            self.assertLessEqual(len(engine_module.canonical(engine_module.hint_rows(hints, sources)).encode()), engine_module.HINT_BYTES)
            self.assertGreater(len(hints), 48)
            self.assertLessEqual(len(hints), engine_module.MAX_HINTS)
            self.assertEqual(hints[-1]["terms"], "JOB-99")
            self.assertEqual(len(set(h["detail_id"] for h in hints)), len(hints))
        previous = [(hint["terms"], hint["ids"]) for hint in hints]
        self.assertEqual(engine_module.recall_hints(previous, "synthetic", {"99"}, [], history), [hints[-1]])
        self.assertEqual(engine_module.hint_rows(hints[-1:], ["99"]), [[hints[-1]["detail_id"], "JOB-99", [1]]])
        self.assertEqual(engine_module.recall_hints([], "synthetic", {"99", "@detail:" + hints[-1]["detail_id"]}, items, history), [])

    def test_recall_hint_lists_companions_beyond_recent_transactions_without_expanding_citations(self):
        rows = []
        for n in range(70):
            calls = [{"id": f"{n}-{i}", "function": {"name": "read_file"}} for i in range(2)]
            rows.append({"role": "assistant", "message_uid": f"request-{n}", "tool_calls": calls})
            rows.extend({"role": "tool", "message_uid": call["id"], "tool_call_id": call["id"]} for call in reversed(calls))
        history = [{**row, "id": row["message_uid"]} for row in rows]
        items = [{"text": "Observed.", "source_message_ids": [f"{n}-0"]} for n in range(35)]
        hints = engine_module.recall_hints([], "synthetic", {row["id"] for row in history}, items, history)
        with self.index(rows) as stored:
            index = engine_module.detail_index("synthetic", [(hint["terms"], hint["ids"]) for hint in hints], stored, lambda ids: True)
        self.assertEqual(index[hints[-1]["detail_id"]][1], ["34-0"])
        groups = [ids for _, ids in index.values() if len(ids) > 1]
        self.assertEqual(len(groups), 64)
        self.assertIn(["request-34", "34-1", "34-0"], groups)
        self.assertIn(["request-69", "69-1", "69-0"], groups)
        self.assertFalse(any("request-0" in group or "request-36" in group for group in groups))

    def test_recall_hint_legacy_directory_pairs_parallel_calls_and_limits_output(self):
        messages = self.tool_heavy_opening()
        messages[1]["reasoning_content"] = "Private reasoning"
        messages[1]["tool_calls"].extend(messages.pop(3)["tool_calls"])
        messages[5]["content"] = "private payload " * 4200
        self.database.commit(messages)
        output = self.engine.compress(messages, force=True)
        self.assertNotIn("recall_hints", engine_module.handoff_in(output))
        self.adopt(output)
        lookup = lambda **args: json.loads(self.engine.handle_tool_call("emberfold_recall", args))
        entries = lookup(list_details=True)["details"]
        self.assertEqual(len(entries), 11)
        self.assertEqual(entries[0]["terms"], "read_file")
        result = lookup(detail_id=entries[0]["detail_id"])
        self.assertEqual([m["message_uid"] for m in result["messages"]], ["open-call-0", "open-result-0", "open-result-1"])
        self.assertNotIn("Private reasoning", str(result))
        self.assertIn("reasoning_content", self.database.originals[1])
        self.assertEqual(lookup(detail_id=entries[1]["detail_id"]),
                         {"error": "RECALL_OUTPUT_LIMIT", "message_ids": ["open-call-2", "open-result-2"],
                          "historical_status": "historical_unverified"})

    def test_review_recovers_an_open_item_instead_of_omitting_all_new_evidence(self):
        active, _ = self.structured_history(480, large=True, kind="decision")
        calls = []
        respond = self.crowded_reply(calls, extra=True)
        def update(**kw):
            result = respond(**kw)
            if "items" in result.parsed:
                result.parsed["items"][0].update(kind="open_item", epistemic_status="unresolved", supersedes=[])
            return result
        self.llm.complete_structured = update
        output = self.engine.compress(active, force=True)
        items = self.head(output)["summary"]["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[-1]["epistemic_status"], "unresolved")
        self.assertEqual(items[-1]["source_message_ids"], ["user-3"])
        self.assertIn("Omitted 1 observation", " ".join(self.engine.last_result["limitations"]))

    def crowded_exchange(self, kind="open_item"):
        active, _ = self.structured_history(440, large=True, kind=kind)
        steps = self.long_turn(0, 60)
        active[3:3] = steps
        index = next(i for i, m in enumerate(self.database.originals) if m.get("message_uid") == "assistant-3")
        self.database.originals[index:index] = copy.deepcopy(steps)
        self.database.commit(active)
        self.at_trigger(active)
        return active

    def test_nearly_full_checkpoint_starts_with_complete_steps_of_a_large_finished_exchange(self):
        active = self.crowded_exchange()
        calls = []
        respond = self.crowded_reply(calls)
        def update(**kw):
            batch = json.loads(kw["input"][0]["text"])
            if not calls:
                self.assertEqual(batch["continuing_requests"], [active[2]["content"]])
                self.assertLess(len(batch["excerpts"]), 2 * 60)
            reply = respond(**kw)
            if calls[-1] == "later":
                # Every step in this portion contributed to the blocked fact.
                reply.parsed["items"][0]["source_message_ids"] = [row["message_id"] for row in batch["excerpts"]]
            return reply
        self.llm.complete_structured = update
        output = self.engine.compress(active)
        head = self.head(output)
        self.assertEqual(calls, ["first", "edit", "review", "later"])
        kept = {m.get("message_uid") for m in output}
        self.assertTrue({"user-3", "assistant-3", "step-result-59"} <= kept)
        covered = set(head["source_message_ids"])
        self.assertIn("step-result-0", covered)
        for i in range(60):
            pair = {f"step-call-{i}", f"step-result-{i}"}
            self.assertTrue(pair <= kept or pair <= covered)
        self.adopt(output)
        result = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": ["step-result-0"]}))
        self.assertEqual(result["messages"][0]["content"], active[4]["content"])

    def test_blocked_tool_steps_stay_verbatim_while_later_steps_compact(self):
        active = self.crowded_exchange()
        parent = self.head(active)
        batches = []
        def update(**kw):
            batch = json.loads(kw["input"][0]["text"])
            if "edits" in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": []})
            batches.append(batch["excerpts"])
            if len(batches) == 1:
                return self.structured_reply({"items": [self.addition(kind="canon", text="Do not publish. " * 100)]})
            return self.structured_reply({"items": [self.addition(text="Noted.")]})
        self.llm.complete_structured = update
        output = self.engine.compress(active)
        head = self.head(output)
        self.assertGreater(len(batches), 1)
        self.assertEqual(head["parent_id"], parent["id"])
        self.assertEqual(head["generation"], parent["generation"] + 1)
        self.assertIn("verbatim", " ".join(self.engine.last_result["limitations"]))
        covered = set(head["source_message_ids"])
        self.assertLess(set(parent["source_message_ids"]), covered)
        self.assertTrue(all(row in output for row in active[2:5]))
        # The first step is blocked. Only the remaining steps are offered again.
        self.assertEqual([row["text"] for row in batches[1]], [row["text"] for row in batches[0][2:]])
        self.assertEqual(batches[1][0]["message_id"], "1")
        self.assertIn("step-result-1", covered)
        self.assertIn("assistant-3", {row.get("message_uid") for row in output})
        self.assertNotIn("step-result-0", covered)
        self.assertIn(active[3 + len(batches[0])]["message_uid"], covered)
        self.assertEqual(active[-6:], output[-6:])
        for row in active:
            if not row.get("_compressed_summary"):
                self.assertTrue(row in output or row["message_uid"] in covered)
        self.adopt(output)
        restarted = self.engine.clone_for_agent()
        restarted.bind_session_state(self.database, "session-1")
        restarted.on_session_start("session-1")
        self.assertEqual(restarted.handle_tool_call("emberfold_recall", {"message_ids": ["step-result-0"]}),
                         engine_module.canonical({"error": "RECALL_SCOPE_DENIED"}))
        request, _, _, _, _, plan = restarted._prepare(output, False)
        self.assertIn("step-result-0", plan["split"][0]["earlier"])
        self.assertEqual(request["checkpoint"]["id"], head["id"])

    def test_next_pass_moves_beyond_an_older_blocked_step_after_restart(self):
        active = self.crowded_exchange(kind="decision")
        calls = []
        def update(**kw):
            if "edits" in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": []})
            rows = json.loads(kw["input"][0]["text"])["excerpts"]
            calls.append(rows)
            blocked = any(row["text"].startswith("Result 0.") for row in rows)
            item = self.addition(kind="canon", text="Do not retry. " * 100) if blocked else self.addition(text="Checked.")
            return self.structured_reply({"items": [item]})
        self.llm.complete_structured = update
        first = self.adopt(self.engine.compress(active))
        prior = self.head(first)
        self.assertNotIn("step-result-0", prior["source_message_ids"])
        self.engine = self.engine.clone_for_agent()
        self.engine.bind_session_state(self.database, "session-1")
        self.engine.on_session_start("session-1")
        self.at_trigger(first)
        calls.clear()
        output = self.engine.compress(first)
        head = self.head(output)
        self.assertTrue(calls)
        self.assertFalse(any(row["text"].startswith("Result 0.") for rows in calls for row in rows))
        self.assertEqual(head["parent_id"], prior["id"])
        self.assertLess(set(prior["source_message_ids"]), set(head["source_message_ids"]))
        self.assertTrue(all(row in output for row in active[2:5]))
        self.assertIn("assistant-3", {row.get("message_uid") for row in output})
        self.assertEqual(active[-6:], output[-6:])

    def retry_large_step(self):
        active = self.crowded_exchange(kind="decision")
        # An expensive replay carrier can make a short step dominate the actual request.
        for rows in (active, self.database.originals, self.database.active):
            next(row for row in rows if row.get("message_uid") == "step-call-0")["reasoning_content"] = "Private replay. " * 2000
        batches = []
        def update(**kw):
            if "edits" in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": []})
            rows = json.loads(kw["input"][0]["text"])["excerpts"]
            batches.append(rows)
            item = self.addition(kind="canon", text="Keep this intact. " * 100) if block and len(batches) == 1 else self.addition(text="Read.")
            return self.structured_reply({"items": [item]})
        self.llm.complete_structured = update
        block = True
        with self.replay_route(frozenset()):
            first = self.adopt(self.engine.compress(active))
        self.assertNotIn("step-result-0", self.head(first)["source_message_ids"])
        block = False
        batches.clear()
        with self.replay_route(frozenset({"reasoning_content"})):
            self.at_trigger(first)
            output = self.engine.compress(first)
        return first, batches, output

    def test_large_deferred_step_precedes_a_smaller_fresh_batch(self):
        first, batches, output = self.retry_large_step()
        self.assertEqual(len(batches), 1)
        self.assertTrue(all(row.get("older_than_previous") for row in batches[0]))
        self.assertNotIn("Private replay", json.dumps(batches))
        prior = set(self.head(first)["source_message_ids"])
        head = self.head(output)
        self.assertEqual(set(head["source_message_ids"]) - prior, {"step-call-0", "step-result-0"})
        self.assertEqual(first[-6:], output[-6:])

    def test_one_portion_budget_reserves_the_only_attempt_for_fresh_work(self):
        self.engine.settings["max_passes"] = 1
        self.engine.config["plugins"]["entries"]["emberfold-hermes"]["settings"]["max_passes"] = 1
        first, batches, output = self.retry_large_step()
        self.assertEqual(len(batches), 1)
        self.assertFalse(any(row.get("older_than_previous") for row in batches[0]))
        head = self.head(output)
        self.assertNotIn("step-result-0", head["source_message_ids"])
        self.assertLess(set(self.head(first)["source_message_ids"]), set(head["source_message_ids"]))

    def test_do_not_archive_steps_whose_unresolved_work_would_disappear(self):
        active = self.crowded_exchange(kind="decision")
        batches = []
        def update(**kw):
            if "edits" in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": []})
            batches.append(json.loads(kw["input"][0]["text"])["excerpts"])
            if len(batches) == 1:
                item = self.addition(kind="open_item", epistemic_status="unresolved",
                                     text="JOB-42 still needs verification.", source_message_ids=["2"])
            else:
                item = self.addition(text="Checked.")
            return self.structured_reply({"items": [item]})
        self.llm.complete_structured = update
        output = self.engine.compress(active)
        head = self.head(output)
        self.assertIn(active[3], output)
        self.assertIn(active[4], output)
        self.assertNotIn("step-result-0", head["source_message_ids"])
        self.assertIn(active[3 + len(batches[0])]["message_uid"], head["source_message_ids"])
        self.assertNotIn("Omitted 1 open_item", " ".join(self.engine.last_result["limitations"]))

    def test_omitted_correction_keeps_its_step_and_linked_evidence(self):
        active = self.crowded_exchange(kind="decision")
        calls = []
        def reply(**kw):
            if "edits" in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": []})
            calls.append(json.loads(kw["input"][0]["text"])["excerpts"])
            if len(calls) == 1:
                return self.structured_reply({"items": [
                    self.addition(id="old", source_message_ids=["2"]),
                    self.addition(kind="correction", text="Use the corrected build for JOB-42.",
                                  supersedes=["old"], source_message_ids=["4"])]})
            return self.structured_reply({"items": [self.addition(text="Checked.")]})
        self.llm.complete_structured = reply
        output = self.engine.compress(active)
        self.assertTrue(all(row in output for row in active[3:7]))
        self.assertEqual([r["text"] for r in calls[1]], [r["text"] for r in calls[0][4:]])
        head = self.head(output)
        self.assertIn("step-result-2", head["source_message_ids"])
        self.assertNotIn("step-result-1", head["source_message_ids"])

    def test_release_keep_unresolved_step_when_checkpoint_fills_mid_pass(self):
        active = self.structured_turn(steps=40, budget=480, kind="decision")
        self.at_trigger(active)
        blocked = []
        def reply(**kw):
            if "edits" in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": []})
            rows = json.loads(kw["input"][0]["text"])["excerpts"]
            results = [r for r in rows if r["text"].startswith("Result ")]
            if not blocked and results:
                row = results[0]
                blocked.append(row["text"].split(".")[0].split()[1])
                item = self.addition(kind="open_item", epistemic_status="unresolved",
                                     source_message_ids=[row["message_id"]], text="Pending confirmation. " * 70)
            else:
                item = self.addition(text="Checked.")
            return self.structured_reply({"items": [item]})
        self.llm.complete_structured = reply
        output = self.engine.compress(active)
        self.assertTrue(blocked)
        pair = {"step-" + blocked[0], "result-" + blocked[0]}
        self.assertTrue(pair <= {r.get("message_uid") for r in output})
        self.assertTrue(pair.isdisjoint(self.head(output)["source_message_ids"]))
        self.assertNotIn("Omitted 1 open_item", str(self.engine.last_result))

    def test_later_capacity_failure_preserves_intervening_parallel_step(self):
        active = self.crowded_exchange(kind="decision")
        # Let the planner select more than two portions.
        self.engine.context_length = self.engine.last_result["tokens"] + 3000
        first = 3 + 2 * 4
        call = active[first]
        call["tool_calls"].append({"id": "parallel", "type": "function", "function": {"name": "read", "arguments": "{}"}})
        other = {"role": "tool", "message_uid": "parallel-row", "tool_call_id": "parallel", "content": "Blocked evidence."}
        active.insert(first + 2, other)
        originals = self.database.originals
        index = next(i for i, row in enumerate(originals) if row.get("message_uid") == call["message_uid"])
        originals[index] = copy.deepcopy(call)
        originals.insert(index + 2, copy.deepcopy(other))
        self.database.commit(active)
        groups = []
        def reply(**kw):
            if "edits" in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": []})
            excerpts = json.loads(kw["input"][0]["text"])["excerpts"]
            blocked = any(row["text"] == other["content"] for row in excerpts)
            groups.append(blocked)
            item = self.addition(kind="decision", text="Never publish. " * 100,
                                 source_message_ids=[row["message_id"] for row in excerpts if row["text"] == other["content"]]) if blocked else self.addition(text="Read.")
            return self.structured_reply({"items": [item]})
        self.llm.complete_structured = reply
        output = self.engine.compress(active)
        head = self.head(output)
        self.assertEqual(groups[:3], [False, True, False])
        self.assertTrue(all(row in output for row in active[first:first+3]))
        self.assertTrue({"step-call-0", "step-result-0"} <= set(head["source_message_ids"]))
        self.assertTrue(any(f"step-result-{i}" in head["source_message_ids"] for i in range(5, 60)))
        self.assertTrue({"parallel-row", "step-result-4", "step-call-4"}.isdisjoint(head["source_message_ids"]))
        self.adopt(output)
        # A manual revisit must mark the skipped result as older than the checkpoint.
        seen = []
        def revisit(**kw):
            if "edits" in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": []})
            rows = json.loads(kw["input"][0]["text"])["excerpts"]
            seen.extend(row.get("older_than_previous") for row in rows if row["text"] == other["content"])
            return self.structured_reply({"items": [self.addition(text="Read.")]})
        self.llm.complete_structured = revisit
        self.engine.compress(output, force=True)
        self.assertEqual(seen, [True])

    def worker_clock(self):
        # Control only the Node planning clock. Keep the real callback and budget checks.
        flag = Path(self.directory.name) / "elapsed"
        clock = flag.with_suffix(".mjs")
        clock.write_text("import { existsSync, readFileSync } from 'node:fs';\n"
                         f"const path = {json.dumps(str(flag))};\n"
                         "const now = performance.now.bind(performance);\n"
                         "performance.now = () => now() + (existsSync(path) ? Number(readFileSync(path)) : 0);\n")
        launch = protocol.subprocess.Popen
        def with_clock(args, **kwargs):
            if str(args[-1]).endswith("worker.js"):
                args = [args[0], "--import", clock.as_uri(), *args[1:]]
            return launch(args, **kwargs)
        return flag, patch.object(protocol.subprocess, "Popen", side_effect=with_clock)

    def test_estimate_excludes_an_initial_delay_after_three_more_summaries(self):
        active = self.structured_turn(steps=120)
        self.at_trigger(active)
        self.engine.context_length = self.engine.last_result["tokens"] + 3000
        flag, clock = self.worker_clock()
        times = [50000, 80000, 110000, 145000, 190000]
        count = 0
        def update(**kw):
            nonlocal count
            flag.write_text(str(times[count]))
            count += 1
            return self.structured_reply({"items": [self.addition(id=f"record{count}", text="Read.")]})
        self.llm.complete_structured = update
        with clock:
            result = self.engine.compress(active)
        self.assertEqual(count, len(times))
        self.assertEqual(len(self.head(result)["summary"]["items"]), 1 + len(times))
        self.assertEqual(result[-6:], active[-6:])

    def test_slow_rewrite_consumes_time_without_inflating_the_next_step_estimate(self):
        active = self.crowded_exchange()
        flag, clock = self.worker_clock()
        for elapsed, expected in [(120000, True), (225000, False)]:
            flag.unlink(missing_ok=True)
            calls = []
            respond = self.crowded_reply(calls)
            def reply(**kw):
                if "edits" in kw["json_schema"]["properties"]:
                    flag.write_text(str(elapsed))
                return respond(**kw)
            self.llm.complete_structured = reply
            with self.subTest(elapsed=elapsed), clock:
                result = self.engine.compress(active)
                self.assertEqual("later" in calls, expected)
                self.assertTrue(self.engine._last_compression_made_progress)
                self.assertNotEqual(self.head(active)["id"], self.head(result)["id"])

    def test_deferred_portions_do_not_count_as_freed_space(self):
        active = self.crowded_exchange(kind="decision")
        seen = []
        def reply(**kw):
            if "edits" in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": []})
            rows = json.loads(kw["input"][0]["text"])["excerpts"]
            older = all(row.get("older_than_previous") for row in rows)
            seen.append(older)
            # First pass keeps just the opening portion. On the next pass
            # every fresh portion is blocked, so only older work can help.
            blocked = (len(seen) == 1) if first else not older
            if blocked:
                return self.structured_reply({"items": [self.addition(kind="canon", text="Keep intact. " * 110,
                    source_message_ids=[row["message_id"] for row in rows])]})
            return self.structured_reply({"items": [self.addition(text="Read.")]})
        first = True
        self.llm.complete_structured = reply
        output = self.adopt(self.engine.compress(active))
        prior = self.head(output)
        self.assertNotIn("step-result-0", prior["source_message_ids"])
        first = False
        self.at_trigger(output)
        seen.clear()
        next_output = self.engine.compress(output, current_tokens=self.engine.last_result["tokens"])
        head = self.head(next_output)
        self.assertTrue(seen)
        self.assertFalse(seen[0])
        self.assertTrue(seen[-1])
        self.assertEqual(head["parent_id"], prior["id"])
        self.assertLess(set(prior["source_message_ids"]), set(head["source_message_ids"]))
        self.assertIn("step-result-0", head["source_message_ids"])
        self.assertEqual(output[-6:], next_output[-6:])

    def test_no_progress_when_all_finished_steps_are_blocked(self):
        active = self.crowded_exchange()
        before = copy.deepcopy(self.database.active)
        batches = []
        def blocked(**kw):
            if "edits" in kw["json_schema"]["properties"]:
                return self.structured_reply({"edits": []})
            batches.append(json.loads(kw["input"][0]["text"])["excerpts"])
            return self.structured_reply({"items": [self.addition(kind="decision", text="Only exact records. " * 80)]})
        self.llm.complete_structured = blocked
        self.assertEqual(self.engine.compress(active, current_tokens=self.engine.last_result["tokens"]), active)
        self.assertGreater(len(batches), 1)
        self.assertEqual(self.engine.last_error, "SUMMARY_CAPACITY")
        self.assertEqual(before, self.database.active)

    def test_compact_labels_reserve_existing_ids_and_remap_dependent_links(self):
        messages = self.initial()
        names = ["r1", *[f"previous-requirement-{i}" for i in range(1, 10)]]
        prior = [self.addition(id=name, kind="decision", text=f"Keep rule {i}. This rule applies.",
                    source_message_ids=["user-0"], historical_status="historical_unverified",
                    supersedes=[names[i - 1]] if i else []) for i, name in enumerate(names)]
        self.engine.settings["summary_max_tokens"] = 64 + (len(engine_module.canonical({"items": prior})) + 2) // 3
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": prior})
        active = self.adopt(self.engine.compress(messages, force=True)) + turns(100, 5)
        self.database.commit(active)
        def update(**kw):
            fields = kw["json_schema"]["properties"]
            if "edits" in fields:
                return self.structured_reply({"edits": [{"id": names[0], "text": "Keep rule 0."}]})
            if "verified_ids" in fields:
                return self.structured_reply({"verified_ids": [names[0]]})
            return self.structured_reply({"items": [self.addition(id="r2", kind="canon", supersedes=[names[-1]])]})
        self.llm.complete_structured = update
        items = self.head(self.engine.compress(active, force=True))["summary"]["items"]
        self.assertEqual(len(items), len(names) + 1)
        self.assertEqual(items[0], prior[0])
        self.assertFalse(set(names[1:]) & {item["id"] for item in items})
        self.assertEqual(items[-1]["id"], "r2")
        for previous, item in zip(items, items[1:]):
            self.assertEqual(item["supersedes"], [previous["id"]])
        for original, item in zip(prior[1:], items[1:]):
            self.assertEqual(item["text"], original["text"])
            self.assertEqual(item["source_message_ids"], original["source_message_ids"])

    def test_review_cannot_make_a_prohibition_eligible_for_future_omission(self):
        prior = self.addition(id="rule", text="Do not send JOB-42." + " This rule applies." * 32,
                              source_message_ids=["user-0"], historical_status="historical_unverified")
        self.engine.settings["summary_max_tokens"] = 360
        self.llm.complete_structured = lambda **kw: self.structured_reply({"items": [prior]})
        active = self.adopt(self.engine.compress(self.initial(), force=True)) + turns(100, 5)
        self.database.commit(active)
        def update(**kw):
            fields = kw["json_schema"]["properties"]
            if "edits" in fields:
                return self.structured_reply({"edits": [{"id": "rule", "text": "JOB-42 was not sent."}]})
            if "verified_ids" in fields:
                return self.structured_reply({"verified_ids": ["rule"]})
            return self.structured_reply({"items": [self.addition(kind="decision", text="Keep the draft. " * 14)]})
        self.llm.complete_structured = update
        with self.assertRaisesRegex(protocol.EmberfoldError, "SUMMARY_CAPACITY"):
            self.engine.compress(active, force=True)
        self.assertEqual(self.head(self.database.active)["summary"]["items"], [prior])

    def test_a_late_failure_keeps_the_portions_already_summarized(self):
        active = self.structured_turn()
        before = self.head(active)
        for failure in ["invalid", "timeout", "provider", "value"]:
            calls = []
            def reply(**kw):
                batch = json.loads(kw["input"][0]["text"])
                calls.append(batch)
                if len(calls) > 2:
                    if failure == "timeout":
                        raise TimeoutError
                    if failure == "value":
                        raise ValueError("invalid response")
                    if failure == "provider":
                        raise RuntimeError("synthetic outage")
                    return self.structured_reply({"items": [self.addition(source_message_ids=["999"])]})
                return self.structured_reply({"items": [self.addition(id=f"n{len(calls)}", text=f"Portion {len(calls)}.")]})
            self.at_trigger(active)
            with self.subTest(failure=failure):
                self.llm.complete_structured = reply
                output = self.engine.compress(copy.deepcopy(active))
                self.assertGreater(len(calls), 2)
                head = self.head(output)
                self.assertEqual([item["id"] for item in head["summary"]["items"]], ["task", "n1", "n2"])
                self.assertEqual([head["generation"], head["parent_id"]], [before["generation"] + 1, before["id"]])
                self.assertTrue(self.engine._last_compression_made_progress)
                # Nothing disappears: a message is covered by the checkpoint or still in the conversation.
                kept = {row.get("message_uid") for row in output}
                self.assertLessEqual({row["message_uid"] for row in active if not row.get("_compressed_summary")}, kept | set(head["source_message_ids"]))
                self.assertIn("step-59", kept)
                self.engine._validate_handoff(engine_module.handoff_in(output), output)

    def test_a_shortened_payload_without_the_checkpoint_does_not_end_the_turn(self):
        active, _ = self.structured_history()
        self.engine.context_length, tokens = 1000000, 800000
        messages = [row for row in active if not row.get("_compressed_summary")]
        with patch.object(self.llm, "complete_structured") as llm:
            self.assertIs(self.engine.compress(messages, current_tokens=tokens), messages)
            llm.assert_not_called()
            self.assertTrue(self.engine._last_compress_aborted)
            self.assertIn("hygiene_hard_message_limit", self.engine._last_summary_error)
            with self.assertRaisesRegex(protocol.EmberfoldError, "CHECKPOINT_HEAD_CHANGED"):
                self.engine.compress(messages, current_tokens=tokens, force=True)
        self.assertEqual(self.database.active, active)

    def test_route_change_during_consolidation_publishes_nothing(self):
        active, _ = self.structured_history(480, large=True)
        changed = self.structured_reply({"edits": [{"id": "task", "text": "JOB-42 pending."}]})
        changed.model = "different"
        with patch.object(self.llm, "complete_structured", side_effect=[
                self.structured_reply({"items": [self.addition()]}), changed]):
            with self.assertRaisesRegex(protocol.EmberfoldError, "SUMMARIZER_ROUTE_CHANGED"):
                self.engine.compress(active, force=True)
        self.assertEqual(self.database.active, active)

    def test_five_compactions_restart_recovery_and_recall(self):
        messages = self.initial()
        original = copy.deepcopy(self.database.originals)
        for generation in range(1, 6):
            output = self.engine.compress(messages, force=True)
            checkpoint = self.head(output)
            self.assertEqual(checkpoint["generation"], generation)
            self.database.commit(output)
            self.engine.on_session_start("session-1", boundary_reason="compression")
            messages = [*copy.deepcopy(self.database.active), *turns(generation * 10, 3)]
            self.database.commit(messages)
        restarted = self.engine.clone_for_agent()
        restarted.bind_session_state(self.database, "session-1")
        restarted.on_session_start("session-1")
        response = json.loads(restarted.handle_tool_call("emberfold_recall", {"message_ids": ["user-0"]}))
        self.assertEqual(response["messages"][0]["content"], original[1]["content"])
        self.assertEqual(self.database.originals[:len(original)], original)
        self.assertEqual(json.loads(restarted.handle_tool_call("emberfold_recall", {"message_ids": ["other-session"]}))["error"], "RECALL_SCOPE_DENIED")

    def test_provider_failure_preserves_history_and_head(self):
        messages = self.initial()
        before = copy.deepcopy(messages)
        self.llm.fail = True
        with self.assertRaises(RuntimeError):
            self.engine.compress(messages, force=True)
        self.assertEqual(messages, before)
        self.assertEqual(self.database.active, before)

    def test_summarizer_sees_full_contract_including_per_item_citation_limits(self):
        captured = []
        original = self.engine._callback

        def capture(method, params):
            if method == "summarize":
                captured.append(params["messages"][0]["content"])
            return original(method, params)

        self.engine._callback = capture
        self.engine.compress(self.initial(), force=True)
        schema = json.loads(captured[0].split("Output JSON Schema: ", 1)[1])
        self.assertEqual(schema["properties"]["items"]["items"]["properties"]["source_message_ids"]["maxItems"], 32)

    def test_complete_parallel_tools_and_metadata_retained(self):
        messages = self.initial()
        current = [{"message_uid": "parallel-user", "role": "user", "content": "Current request"},
                   {"message_uid": "parallel-call", "role": "assistant", "content": None, "reasoning_content": "retained",
                    "tool_calls": [{"id": identity, "call_id": identity, "response_item_id": f"fc_{identity}", "_codex_output_index": index,
                                    "type": "function", "function": {"name": "read", "arguments": "{}"}}
                                   for index, identity in enumerate(("call-a", "call-b"))]},
                   *[{"message_uid": identity, "role": "tool", "tool_call_id": identity, "content": "observed"} for identity in ("call-a", "call-b")]]
        self.database.commit([*messages, *current])
        output = self.engine.compress(self.database.active, force=True)
        self.assertEqual(output[-4:], current)

        self.database.commit([*output, *turns(start=10, count=3)])
        self.engine.on_session_start("session-1", boundary_reason="compression")
        output = self.engine.compress(self.database.active, force=True)
        checkpoint = self.head(output)
        self.assertTrue({message["message_uid"] for message in current} <= set(checkpoint["source_message_ids"]))
        self.database.commit(output)
        restarted = self.engine.clone_for_agent()
        restarted.bind_session_state(self.database, "session-1")
        restarted.on_session_start("session-1")
        recall = json.loads(restarted.handle_tool_call("emberfold_recall", {"message_ids": ["parallel-call", "call-a", "call-b"]}))
        self.assertEqual(recall["messages"], current[1:])

    def test_incomplete_transaction_is_rejected(self):
        messages = self.initial()
        messages.extend([{"message_uid": "incomplete-user", "role": "user", "content": "Run"},
                         {"message_uid": "incomplete-call", "role": "assistant", "content": None, "tool_calls": [
                             {"id": "missing", "type": "function", "function": {"name": "read", "arguments": "{}"}}]}])
        with self.assertRaises(protocol.EmberfoldError):
            self.engine.compress(messages, force=True)

    def tool_heavy_opening(self):
        """An opening request answered with many tool calls, followed by ordinary exchanges."""
        opening = [{"role": "user", "message_uid": "opening", "content": "Opening request: catalogue the \U0001f98a synthetic archive."}]
        for index in range(12):
            call = {"id": f"call-{index}", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}
            opening.extend([{"role": "assistant", "message_uid": f"open-call-{index}", "content": None, "tool_calls": [call]},
                            {"role": "tool", "message_uid": f"open-result-{index}", "tool_call_id": call["id"], "content": f"Listing {index}. " * 60}])
        return [*opening, {"role": "assistant", "message_uid": "open-done", "content": "Catalogued."}, *turns()]

    def test_selective_recall_after_restart_only_returns_marked_attempts(self):
        messages = self.tool_heavy_opening()
        results = [row for row in messages if row["role"] == "tool"]
        for row, payload in zip(results, [
            {"exit_code": 0, "output": "Receipt stored."},
            {"exit_code": 2, "error": "rejected before write"},
            {"status": "denied", "timed_out": True},
            {"status": "error", "error": "completion unknown", "timed_out": True},
            {"status": "error", "error": "completion unknown", "executed": False},
            {"status": "error", "error": "completion unknown"},
            {"output": '{"timed_out":true}', "exit_code": 0},
            {"effect_disposition": "partial"},
        ]):
            row["content"] = json.dumps(payload)
        results[8].update(effect_disposition="none", content='{"timed_out":true}')
        results[9].update(effect_disposition="unknown", content="Interrupted after dispatch.")
        results[10]["content"] = "completion unknown"
        results[11]["content"] = '{"timed_out":"false"}'
        # A narrative is not a tool outcome, even if it quotes a valid marker.
        messages[0]["content"] = '{"timed_out":true}'
        messages[7]["reasoning_content"] = "private reasoning"
        self.database.commit(messages)
        self.adopt(self.engine.compress(messages, force=True))
        restarted = self.engine.clone_for_agent()
        restarted.bind_session_state(self.database, "session-1")
        restarted.on_session_start("session-1")
        schema = restarted.get_tool_schemas()[0]
        self.assertEqual(schema["parameters"]["properties"]["uncertain_effects"]["type"], "boolean")
        before = copy.deepcopy(self.database.originals)
        result = json.loads(restarted.handle_tool_call("emberfold_recall", {"uncertain_effects": True}))
        self.assertEqual(result["historical_status"], "historical_unverified")
        self.assertEqual(result["older_matches"], 0)
        self.assertEqual(result["uncertain_result_ids"], [f"open-result-{i}" for i in (3, 5, 7, 9)])
        expected = [row for i in (3, 5, 7, 9) for row in messages[1+2*i:3+2*i]]
        self.assertEqual(result["messages"], [{k: v for k, v in row.items() if k != "reasoning_content"} for row in expected])
        self.assertEqual(before, self.database.originals)

    def test_selective_recall_validates_scope_and_evidence_even_without_matches(self):
        def recall(**args):
            return json.loads(self.engine.handle_tool_call("emberfold_recall", args))

        for args in [{}, {"uncertain_effects": 1}, {"uncertain_effects": False}, {"uncertain_effects": "true"},
                     {"uncertain_effects": True, "message_ids": ["user-0"]}, {"uncertain_effects": True, "all": True}]:
            self.assertEqual(recall(**args), {"error": "RECALL_INVALID"})
        self.assertEqual(recall(uncertain_effects=True), {"error": "RECALL_SCOPE_DENIED"})
        self.adopt(self.engine.compress(self.initial(), force=True))
        self.assertEqual(recall(uncertain_effects=True), {"messages": [], "uncertain_result_ids": [],
                         "older_matches": 0, "historical_status": "historical_unverified"})
        self.database.originals[1]["content"] = "modified original"
        self.assertIn("error", recall(uncertain_effects=True))

    def test_selective_recall_accepts_json_api_content_and_respects_skipped_calls(self):
        row = {"role": "tool", "content": "Shortened display", "api_content": '{"timed_out":true}'}
        self.assertTrue(engine_module.uncertain_result(row))
        self.assertFalse(engine_module.uncertain_result({**row, "effect_disposition": "none"}))

    def test_oversized_selective_recall_returns_only_validated_ids(self):
        messages = self.tool_heavy_opening()
        messages[2].update(effect_disposition="unknown", content="private payload " * 4200)
        self.database.commit(messages)
        output = self.engine.compress(messages, force=True)
        self.adopt(output)
        raw = self.engine.handle_tool_call("emberfold_recall", {"uncertain_effects": True})
        result = json.loads(raw)
        self.assertLessEqual(len(raw.encode()), 65536)
        self.assertEqual(result["error"], "RECALL_OUTPUT_LIMIT")
        self.assertEqual(result["message_ids"], ["open-call-0", "open-result-0"])
        self.assertEqual(result["uncertain_result_ids"], ["open-result-0"])
        self.assertNotIn("private payload", raw)
        call = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": [result["message_ids"][0]]}))
        self.assertEqual(call["messages"], [messages[1]])

    def test_selective_recall_is_bounded_and_labels_older_matches(self):
        messages = self.tool_heavy_opening()
        for row in messages:
            if row["role"] == "tool":
                row["content"] = '{"status":"timeout"}'
        self.database.commit(messages)
        self.adopt(self.engine.compress(messages, force=True))
        result = json.loads(self.engine.handle_tool_call("emberfold_recall", {"uncertain_effects": True}))
        self.assertEqual(result["older_matches"], 4)
        self.assertEqual(result["messages"], messages[9:25])
        self.assertEqual(result["uncertain_result_ids"], [f"open-result-{i}" for i in range(4, 12)])

    def test_selective_recall_uses_transcript_order_and_excludes_uncovered_results(self):
        messages = self.tool_heavy_opening()
        for row in messages:
            if row["role"] == "tool":
                row["effect_disposition"] = "unknown"
        self.database.commit(messages)
        # An older exchange may have been covered in a later pass.
        checkpoint = {"source_message_ids": ["open-call-5", "open-result-5", "open-call-1", "open-result-1"]}
        with self.engine._history() as stored:
            history = self.engine._covered_history(checkpoint, [], stored)[1]
            self.assertEqual([row["id"] for row in history], checkpoint["source_message_ids"])
            self.assertEqual(engine_module.uncertain_attempts(stored, set(checkpoint["source_message_ids"]).issuperset)[0],
                             ["open-call-1", "open-result-1", "open-call-5", "open-result-5"])

    def test_selective_recall_pairs_parallel_results_once(self):
        records = [
            {"role": "assistant", "message_uid": "group", "tool_calls": [{"id": x} for x in ("a", "b", "c")]},
            {"role": "tool", "message_uid": "first", "tool_call_id": "a", "effect_disposition": "unknown"},
            {"role": "tool", "message_uid": "second", "tool_call_id": "b", "effect_disposition": "none"},
            {"role": "tool", "message_uid": "third", "tool_call_id": "c", "effect_disposition": "partial"}]
        with self.index(records) as stored:
            ids, details = engine_module.uncertain_attempts(stored, lambda ids: True)
        self.assertEqual(ids, ["group", "first", "third"])
        self.assertEqual(details["uncertain_result_ids"], ["first", "third"])

    def test_long_opening_exchange_is_summarized_with_its_request_kept_exactly(self):
        messages = self.tool_heavy_opening()
        self.database.commit(messages)
        self.engine.protect_first_n = 3
        output = self.engine.compress(messages, force=True)
        checkpoint = self.head(output)
        self.assertIn("open-result-0", checkpoint["source_message_ids"])
        self.assertFalse(any(str(message.get("message_uid")).startswith("open-") for message in output))
        self.assertEqual([span["text"] for span in checkpoint["protected"]], [messages[0]["content"]])
        self.assertIn(messages[0]["content"], output[0]["content"].split("Protected exact passages:\n")[1])
        self.assertFalse(list(engine_module.data_path(self.home).glob("*.protected.json")))
        # The pin belongs to the start of the conversation. Later passes neither drop it nor pin what follows the checkpoint.
        self.database.commit(output)
        self.engine.on_session_start("session-1", boundary_reason="compression")
        grown = [*copy.deepcopy(self.database.active), *turns(20, 4)]
        self.database.commit(grown)
        again = self.head(self.engine.compress(grown, force=True))
        self.assertEqual(again["generation"], 2)
        self.assertEqual(again["protected"], checkpoint["protected"])
        recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": ["open-result-0"]}))
        self.assertEqual(recalled["messages"][0]["content"], messages[2]["content"])

    @staticmethod
    def hermes_joined(messages):
        """Hermes joins adjacent assistant messages when it loads a session (session_rules.turns)."""
        joined = []
        for message in copy.deepcopy(messages):
            if joined and joined[-1]["role"] == message["role"] == "assistant":
                previous = joined[-1]
                previous["content"] = "\n".join(part for part in ((previous.get("content") or "").strip(), (message.get("content") or "").strip()) if part)
                if message.get("tool_calls"):
                    previous["tool_calls"] = [*(previous.get("tool_calls") or []), *message["tool_calls"]]
            else:
                joined.append(message)
        return joined

    def test_checkpoint_with_exact_passages_survives_a_hermes_reload(self):
        messages = self.tool_heavy_opening()
        messages[0]["content"] += "\n\n"
        self.database.commit(messages)
        self.engine.protect_first_n = 3
        output = self.engine.compress(messages, force=True)
        checkpoint = self.head(output)
        self.assertTrue(checkpoint["protected"])
        # One checkpoint message, followed by a user message, leaves Hermes nothing to join.
        self.assertEqual(self.hermes_joined(output), output)
        self.assertEqual(output[1]["role"], "user")
        self.assertTrue(output[0]["content"].endswith("Protected exact passages:\n" + messages[0]["content"].strip()))
        self.database.commit(output)
        self.engine.on_session_start("session-1", boundary_reason="compression")
        for generation in (2, 3):
            grown = [*self.hermes_joined(self.database.active), *turns(20 * generation, 4)]
            self.database.commit(grown)
            again = self.engine.compress(copy.deepcopy(grown), force=True)
            self.assertEqual(self.head(again)["generation"], generation)
            self.assertEqual(self.head(again)["protected"], checkpoint["protected"])
            self.assertEqual(sum(engine_module.WARNING in str(message.get("content")) for message in again), 1)
            self.database.commit(again)
            self.engine.on_session_start("session-1", boundary_reason="compression")

    def test_session_stored_with_a_separate_passages_message_recovers(self):
        messages = self.tool_heavy_opening()
        self.database.commit(messages)
        self.engine.protect_first_n = 3
        output = self.engine.compress(messages, force=True)
        record, envelope = engine_module.split_handoff(output[0]["content"])
        self.assertEqual(envelope["checkpoint"]["id"], self.head(output)["id"])
        # Plugin commit 11417ef stored the passages in their own assistant message.
        separate = {"role": "assistant", "message_uid": "passages", "content": engine_module.passages(envelope["checkpoint"])}
        stored = [{**output[0], "content": record}, separate, *output[1:], *turns(20, 4)]
        self.database.commit(stored)
        self.engine.on_session_start("session-1", boundary_reason="compression")
        for name, active in {"joined by Hermes": self.hermes_joined(self.database.active), "not joined": copy.deepcopy(self.database.active)}.items():
            with self.subTest(name):
                self.engine.on_session_start("session-1", boundary_reason="compression")
                again = self.engine.compress(copy.deepcopy(active), force=True)
                checkpoint = self.head(again)
                self.assertEqual(checkpoint["generation"], 2)
                self.assertNotIn("passages", checkpoint["source_message_ids"])
                self.assertFalse(any(message.get("message_uid") == "passages" for message in again))
                self.assertEqual(self.hermes_joined(again), again)
        # Any other text after the record is still rejected.
        joined = self.hermes_joined(self.database.active)
        joined[0]["content"] += "\nUnexpected text."
        with self.assertRaisesRegex(protocol.EmberfoldError, "CHECKPOINT_INVALID: malformed handoff"):
            self.engine.compress(joined, force=True)

    def test_leading_assistant_message_is_not_retained_next_to_the_checkpoint(self):
        messages = [{"role": "assistant", "message_uid": "greeting", "content": "Scheduled greeting."}, *turns()]
        self.database.commit(messages)
        self.engine.protect_first_n = 3
        output = self.engine.compress(messages, force=True)
        self.assertIn("greeting", self.head(output)["source_message_ids"])
        self.assertEqual(self.hermes_joined(output), output)

    def test_short_opening_exchange_stays_whole(self):
        messages = self.initial()[1:]
        self.engine.protect_first_n = 3
        output = self.engine.compress(messages, force=True)
        checkpoint = self.head(output)
        self.assertNotIn("user-0", checkpoint["source_message_ids"])
        self.assertEqual([message for message in output if message.get("message_uid") in {"user-0", "assistant-0"}], messages[:2])
        self.assertEqual([span["message_id"] for span in checkpoint["protected"]], ["user-1"])

    def test_oversized_opening_request_is_not_pinned(self):
        messages = self.tool_heavy_opening()
        messages[0]["content"] = "Pasted reference text. " * 400
        self.database.commit(messages)
        self.engine.protect_first_n = 3
        checkpoint = self.head(self.engine.compress(messages, force=True))
        self.assertIn("opening", checkpoint["source_message_ids"])
        self.assertEqual(checkpoint["protected"], [])

    def test_opening_kept_by_an_older_checkpoint_is_summarized_later_as_older_evidence(self):
        messages = self.tool_heavy_opening()
        self.database.commit(messages)
        self.engine.protect_first_n = 3
        # Plugin 0.2.6 kept the opening exchange whole and covered the exchanges after it.
        request, *_ = self.engine._prepare(messages, True)
        request["protected"] = []
        request["exchanges"][0]["completed"] = False
        candidate = self.engine._run("prepare", request)["candidate_checkpoint"]
        self.assertNotIn("opening", candidate["source_message_ids"])
        handoff = {"role": "assistant", "_compressed_summary": True, "content": engine_module.WARNING + engine_module.MARKER + engine_module.canonical({
            "version": 1, "checkpoint": candidate, "adapter_policy_sha256": engine_module.digest(self.engine.settings), "rebuild_from": None})}
        active = [handoff, *(message for message in messages if message["message_uid"] not in candidate["source_message_ids"])]
        self.database.commit(active)
        self.engine.on_session_start("session-1", boundary_reason="compression")
        grown = [*copy.deepcopy(self.database.active), *turns(20, 4)]
        self.database.commit(grown)
        prompts = []
        complete = self.llm.complete
        with patch.object(self.llm, "complete", side_effect=lambda **kwargs: prompts.append(json.loads(kwargs["messages"][-1]["content"])) or complete(**kwargs)):
            checkpoint = self.head(self.engine.compress(grown, force=True))
        self.assertEqual(checkpoint["generation"], 2)
        self.assertIn("open-result-0", checkpoint["source_message_ids"])
        self.assertEqual(checkpoint["protected"][0]["message_id"], "opening")
        marked = {excerpt["message_id"]: excerpt.get("older_than_previous", False) for prompt in prompts for excerpt in prompt["excerpts"]}
        self.assertTrue(marked["opening"] and marked["open-result-0"])
        self.assertFalse(any(older for identity, older in marked.items() if not identity.startswith("open")))
        self.assertIn("never correct, supersede or reopen", prompts[0]["chronology"])
        self.assertIn("do not record their requests, questions or pending work as open items", prompts[0]["chronology"])

    def test_old_media_is_summarized_as_text_and_retained_media_has_a_flat_cost(self):
        data = "data:image/png;base64," + "iVBORw0KGgo" * 20000
        image = {"type": "image_url", "image_url": {"url": data}}
        messages = self.initial()[1:]
        messages[2]["content"] = [{"type": "text", "text": "What does this synthetic chart show?"}, image]
        messages[4]["content"] = [{"type": "input_audio", "input_audio": {"data": "UklGR" * 100, "format": "wav"}}]
        messages[-2]["content"] = [{"type": "text", "text": "Compare it with this one."}, image]
        self.database.active = self.database.originals = copy.deepcopy(messages)
        prompts = []
        complete = self.llm.complete
        with patch.object(self.llm, "complete", side_effect=lambda **kwargs: prompts.append(str(kwargs["messages"])) or complete(**kwargs)):
            output = self.engine.compress(messages, force=True)
        checkpoint = self.head(output)
        self.assertTrue({"user-1", "user-2"} <= set(checkpoint["source_message_ids"]))
        self.assertIn("What does this synthetic chart show?", " ".join(prompts))
        self.assertIn("[image omitted: sha256 " + engine_module.digest(image) + "]", " ".join(prompts))
        self.assertNotIn("iVBORw0KGgo", " ".join(prompts) + json.dumps(checkpoint))
        # The current image is still sent unchanged, at a flat cost rather than the size of its encoded data.
        self.assertEqual(output[-2], messages[-2])
        self.assertLess(self.engine.last_result["tokens"], 32000)
        self.assertGreater(self.engine.last_result["tokens"], engine_module.MEDIA_TOKENS)
        self.assertEqual(self.engine.last_result["token_method"], "estimate")
        self.assertIn("flat estimated token cost", " ".join(self.engine.last_result["limitations"]))
        self.database.commit(output)
        recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": ["user-1"]}))["messages"][0]
        self.assertTrue(recalled["content"].startswith("What does this synthetic chart show?\n[image omitted"))
        self.assertEqual(next(row for row in self.database.originals if row["message_uid"] == "user-1")["content"][1], image)

    def test_retained_media_is_refused_when_measured_tokens_are_required(self):
        messages = self.initial()
        messages[-2]["content"] = [{"type": "text", "text": "Look."}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]
        self.database.active = self.database.originals = copy.deepcopy(messages)
        self.engine.settings["require_measured_tokens"] = True
        with self.assertRaisesRegex(protocol.EmberfoldError, "^TOKENIZER_UNAVAILABLE"):
            self.engine.compress(messages, force=True)

    def test_native_tool_images_and_unknown_parts(self):
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
        tool = {"_multimodal": True, "content": [{"type": "text", "text": "Image loaded."}, image], "text_summary": "Image attached."}
        self.assertEqual(engine_module.without_media(tool), "Image loaded.\n[image omitted: sha256 " + engine_module.digest(image) + "]")
        self.assertIsNone(engine_module.without_media([{"type": "text", "text": "x"}, {"type": "encrypted_blob", "data": "x"}]))
        self.assertIsNone(engine_module.without_media("[image omitted]"))
        self.assertIsNone(engine_module.without_media([]))

    def test_opaque_content_and_stronger_recent_window_preserved(self):
        self.engine.protect_last_n = 8
        messages = self.initial()
        messages[3]["content"] = [{"type": "provider_opaque", "data": "synthetic"}]
        self.database.commit(messages)
        output = self.engine.compress(messages, force=True)
        self.assertIn(messages[3], output)
        self.assertEqual(output[-8:], messages[-8:])

    def test_exact_unicode_protection_and_digest(self):
        messages = self.initial()
        messages[1]["content"] = "A😀 exact café identifier"
        self.database.originals[1]["content"] = messages[1]["content"]
        self.database.commit(messages)
        span = {"message_id": "user-0", "source_sha256": __import__("hashlib").sha256(messages[1]["content"].encode()).hexdigest(),
                "start": 1, "end": 3, "text": "😀"}
        engine_module.private_json(engine_module.data_path(self.home) / (engine_module.digest(self.engine.namespace) + ".protected.json"), [span])
        output = self.engine.compress(messages, force=True)
        self.assertTrue(any("😀" in str(message["content"]) for message in output))
        self.assertEqual(self.head(output)["protected"], [span])

    def test_missing_and_corrupt_sources_do_not_replace_head(self):
        output = self.engine.compress(self.initial(), force=True)
        self.database.commit(output)
        before = copy.deepcopy(self.database.active)
        self.database.originals[1]["content"] = "modified original"
        with self.assertRaises(protocol.EmberfoldError):
            self.engine.on_session_start("session-1", boundary_reason="compression")
        self.assertEqual(self.database.active, before)

    def test_policy_change_and_clone_isolation(self):
        output = self.engine.compress(self.initial(), force=True)
        self.database.commit(output)
        other = self.engine.clone_for_agent()
        other.update_model("small", 4096)
        self.assertEqual(self.engine.context_length, 32000)
        self.assertEqual(other.context_length, 4096)
        other.bind_session_state(self.database, "session-1")
        other.settings["summary_max_tokens"] += 1
        with self.assertRaises(protocol.EmberfoldError):
            other.on_session_start("session-1")

    def test_cancellation_and_budget_exhaustion(self):
        messages = self.initial()
        self.engine._compression_cancelled_check = lambda: True
        with self.assertRaises(protocol.EmberfoldError):
            self.engine.compress(messages, force=True)
        self.engine._compression_cancelled_check = None
        self.engine.context_length = 2048
        with self.assertRaises(protocol.EmberfoldError):
            self.engine.compress(messages, force=True)
        self.assertEqual(self.database.active, messages)

    def test_concurrent_checkpoint_and_protection_changes_are_rejected(self):
        messages = self.initial()
        original = self.engine._callback

        def mutate(method, params):
            result = original(method, params)
            if method == "summarize":
                engine_module.private_json(engine_module.data_path(self.home) / (engine_module.digest(self.engine.namespace) + ".protected.json"), [{"synthetic": True}])
            return result

        self.engine._callback = mutate
        with self.assertRaisesRegex(protocol.EmberfoldError, "POLICY_CHANGED"):
            self.engine.compress(messages, force=True)

    def test_untrusted_text_cannot_impersonate_checkpoint(self):
        messages = self.initial()
        messages[1]["content"] = engine_module.WARNING + engine_module.MARKER + "{}"
        self.assertIsNone(self.head(messages))

    def test_source_digest_uses_original_rows_not_trimmed_provider_projection(self):
        messages = self.initial()
        messages[1]["content"] = messages[1]["content"].rstrip()
        output = self.engine.compress(messages, force=True)
        self.database.commit(output)
        self.engine.on_session_start("session-1", boundary_reason="compression")
        recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": ["user-0"]}))
        self.assertTrue(recalled["messages"][0]["content"].endswith(" "))

    def test_sanitized_gateway_projection_uses_only_the_exact_committed_record(self):
        messages = self.initial()
        messages[1]["content"] = "<memory-context>Reported tool result."
        self.database.commit(messages)
        self.database.originals = copy.deepcopy(self.database.active)
        active = self.adopt(self.engine.compress(messages, force=True))
        active.extend(turns(50, 4))
        self.database.commit(active)
        marker = active[1]
        self.assertIn("<memory-context>", marker["content"])
        marker.pop("_compressed_summary")
        marker["content"] = marker["content"].replace("<memory-context>", "")
        snapshot = copy.deepcopy(active)
        turns_module = types.ModuleType("session_rules.turns")
        turns_module.sanitize_context = lambda value: value.replace("<memory-context>", "")
        with patch.dict(sys.modules, {"session_rules.turns": turns_module}):
            *_, plan = self.engine._prepare(active, True)
            self.assertEqual(plan["handoff"], marker["content"])
            output = self.engine.compress(active, force=True)
            self.assertEqual(self.head(output)["generation"], 2)
            self.assertEqual(active, snapshot)
            for change in ({"message_uid": "wrong"}, {"role": "user"},
                           {"content": marker["content"] + " edited"}):
                with self.subTest(change=change), self.assertRaisesRegex(protocol.EmberfoldError, "CHECKPOINT_HEAD_CHANGED"):
                    self.engine.compress([active[0], {**marker, **change}, *active[2:]], force=True)

    def test_native_gateway_projection_recovers_host_committed_summary_marker(self):
        output = self.engine.compress(self.initial(), force=True)
        self.database.commit(output)
        self.engine.on_session_start("session-1", boundary_reason="compression")
        parent = self.head(output)
        self.database.commit([*self.database.active, *turns(50, 3)])
        snapshot = copy.deepcopy(self.database.active)
        for message in snapshot:
            message.pop("_compressed_summary", None)
        before = copy.deepcopy(snapshot)
        next_output = self.engine.compress(snapshot, force=True)
        checkpoint = self.head(next_output)
        self.assertEqual(checkpoint["parent_id"], parent["id"])
        self.assertEqual(checkpoint["generation"], 2)
        self.assertEqual(snapshot, before)

    def test_missing_stable_identity_refuses_lossy_conversion(self):
        messages = self.initial()
        messages[1].pop("message_uid")
        with self.assertRaisesRegex(protocol.EmberfoldError, "SOURCE_ID_UNAVAILABLE"):
            self.engine.compress(messages, force=True)

    def test_detached_review_fork_continues_unchanged_without_touching_the_parent(self):
        messages = self.initial()
        self.database.commit(self.engine.compress(messages, force=True))
        self.engine.on_session_start("session-1", boundary_reason="compression")
        parent = copy.deepcopy(self.database.active)
        files = lambda: {path.name: path.read_bytes() for path in engine_module.data_path(self.home).iterdir()}
        stored = files()
        self.llm.calls = 0
        fork = self.engine.clone_for_agent()
        fork.bind_session_state(self.database, "session-1")
        # Hermes's background review severs the parent binding with exactly this call.
        fork.bind_session_state(session_db=None, session_id="")
        fork.context_length = 16000
        # The fork replays the parent's checkpoint and adds its own rows, which have no stored identity.
        review = [*parent, {"role": "user", "content": "Review the conversation."}, {"role": "assistant", "content": "Reviewing."}]
        before = copy.deepcopy(review)
        with patch.object(self.database, "get_messages", side_effect=AssertionError("The fork read the parent session")), \
             patch.object(engine_module, "worker", side_effect=AssertionError("The fork started a compaction")):
            for pressure in ({"current_tokens": 14000}, {"current_tokens": 16001}, {"bypass_cooldown": True}):
                with self.subTest(**pressure):
                    self.assertIs(fork.compress(review, **pressure), review)
        self.assertEqual(review, before)
        self.assertEqual(self.llm.calls, 0)
        self.assertEqual(files(), stored)
        self.assertEqual(self.database.active, parent)
        self.assertFalse(fork.last_result["compacted"])
        self.assertIn("Detached session", fork.last_result["limitations"][0])
        self.assertIsNone(fork.last_error)
        self.assertEqual(fork.compression_count, 0)

    def test_unbound_sessions_and_manual_detached_compaction_still_fail(self):
        messages = self.initial()
        never_bound = self.engine.clone_for_agent()
        without_id = self.engine.clone_for_agent()
        without_id.bind_session_state(session_db=None, session_id=None)
        store_only = self.engine.clone_for_agent()
        store_only.bind_session_state(self.database, "")
        reset = self.engine.clone_for_agent()
        reset.bind_session_state(session_db=None, session_id="")
        reset.on_session_reset()
        for name, engine in {"never bound": never_bound, "no ID": without_id, "store without ID": store_only, "reset": reset}.items():
            for force in (False, True):
                with self.subTest(name, force=force), self.assertRaisesRegex(protocol.EmberfoldError, "^SESSION_UNBOUND$"):
                    engine.compress(messages, force=force)
        detached = self.engine.clone_for_agent()
        detached.bind_session_state(session_db=None, session_id="")
        with self.assertRaisesRegex(protocol.EmberfoldError, "^SESSION_UNBOUND$"):
            detached.compress(messages, force=True)
        self.assertEqual(detached.last_error, "SESSION_UNBOUND")
        detached.bind_session_state(self.database, "session-1")
        self.assertIsNotNone(self.head(detached.compress(messages, force=True)))

    def test_automatic_preflight_preserves_unpersisted_current_request(self):
        messages = self.initial()
        current = {"role": "user", "content": "Current exact request 😀", "api_content": "provider metadata"}
        messages.append(current)
        before = copy.deepcopy(messages)
        self.engine.context_length = 16000
        self.engine.settings["trigger_ratio"] = 0.1
        output = self.engine.compress(messages)
        checkpoint = self.head(output)
        self.assertEqual(output[-1], current)
        self.assertEqual(messages, before)
        self.assertFalse(any(identity.startswith("emberfold-pending-") for identity in checkpoint["source_message_ids"]))
        self.database.commit(output)
        self.engine.on_session_start("session-1", boundary_reason="compression")
        self.assertFalse(any(message.get("message_uid", "").startswith("emberfold-pending-") for message in self.database.originals))

    def test_resume_preflight_uses_saved_tools_before_first_request(self):
        self.engine.bind_session_state(self.database, "resumed")
        self.engine.on_session_start("resumed")
        tool = {"type": "function", "function": {"name": "read", "description": "Synthetic tool"}}
        self.database.session = {"tool_names": json.dumps({"version": "example", "tools": [tool]}),
                                 "system_prompt": "Persisted system instructions."}
        self.database.commit(turns())
        messages = [*self.database.active, {"role": "user", "content": "Continue with the current request."}]
        original_callback = self.engine._callback
        counts = []

        def capture(method, params):
            if method == "count" and params["tools"]:
                counts.append(params)
            return original_callback(method, params)

        self.engine._callback = capture
        self.engine.context_length = 16000
        self.engine.settings["trigger_ratio"] = 0.1
        output = self.engine.compress(messages)
        self.assertIsNotNone(self.head(output))
        self.assertEqual(output[-1], messages[-1])
        self.assertGreaterEqual(len(counts), 2)
        for params in counts:
            self.assertEqual(params["tools"], [tool])
            self.assertEqual(params["messages"][0], {"role": "system", "content": "Persisted system instructions."})

    def test_resume_without_a_usable_tool_snapshot_still_fails_closed(self):
        self.engine.bind_session_state(self.database, "resumed")
        self.engine.on_session_start("resumed")
        messages = self.initial()
        for pin in (None, "unresolved-host-storage-reference", '{"tools":["name-only"]}'):
            with self.subTest(pin=pin):
                self.database.session = {"tool_names": pin}
                with self.assertRaisesRegex(protocol.EmberfoldError, "REQUEST_TOOLS_UNOBSERVED"):
                    self.engine.compress(messages, force=True)
        self.database.session = {"tool_names": '{"tools":[]}'}
        self.assertIsNotNone(self.head(self.engine.compress(messages, force=True)))

    def test_unpersisted_current_tool_transaction_retains_host_metadata(self):
        messages = self.initial()
        current = [{"role": "user", "content": "Current request"},
                   {"role": "assistant", "content": None, "reasoning_content": "retained",
                    "tool_calls": [{"id": identity, "type": "function", "function": {"name": "read", "arguments": "{}"}} for identity in ("pending-a", "pending-b")]},
                   *[{"role": "tool", "tool_call_id": identity, "content": "observed"} for identity in ("pending-a", "pending-b")]]
        output = self.engine.compress([*messages, *current], force=True)
        self.assertEqual(output[-4:], current)

    def test_worker_rejects_unknown_operations_and_never_calls_host(self):
        calls = []
        with self.assertRaises(protocol.EmberfoldError):
            protocol.worker("execute", {"command": "synthetic"}, lambda *args: calls.append(args))
        self.assertEqual(calls, [])

    def test_derived_head_index_recovers_after_corruption(self):
        output = self.engine.compress(self.initial(), force=True)
        self.database.commit(output)
        self.engine.on_session_start("session-1", boundary_reason="compression")
        path = next((self.home / "plugin-data/emberfold-hermes").glob("*.head.json"))
        path.write_text("corrupt derived index")
        self.engine.on_session_start("session-1")
        self.assertEqual(json.loads(path.read_text())["checkpoint_id"], self.head(output)["id"])

    def test_final_count_includes_system_tools_and_handoff(self):
        messages = self.initial()
        captured = []
        original = self.engine._callback

        def capture(method, params):
            if method == "count":
                captured.append(copy.deepcopy(params))
            return original(method, params)

        tool = {"type": "function", "function": {"name": "synthetic_read", "parameters": {"type": "object"}}}
        self.engine.observe_request(session_id="session-1", request={"body": {"tools": [tool]}}, max_tokens=1024)
        self.engine._callback = capture
        self.engine.compress(messages, force=True)
        self.assertEqual(captured[-1]["tools"], [tool])
        self.assertEqual(captured[-1]["messages"][0]["content"], messages[0]["content"])
        self.assertTrue(any(engine_module.MARKER in str(message.get("content")) for message in captured[-1]["messages"]))

    def test_raw_provider_schema_cannot_be_overwritten_by_sanitized_observer(self):
        schema = {"type": "function", "function": {"name": "synthetic", "parameters": {"type": "object", "properties": {
            "nested": {"type": "array", "items": {"type": "object", "properties": {"value": {"type": "string"}}}}}}}}
        request = {"messages": [{"role": "system", "content": "Exact system " * 1000}], "tools": [schema], "max_tokens": 4096}
        before = copy.deepcopy(request)
        self.assertIsNone(self.engine.observe_provider_request(session_id="session-1", request=request))
        self.engine.observe_request(session_id="session-1", request={"body": {"tools": [{"_truncated_items": 1}]}}, max_tokens=1)
        captured = engine_module._requests[(str(self.home), "session-1")]
        self.assertEqual(captured["tools"], [schema])
        self.assertEqual(captured["max_tokens"], 4096)
        self.assertEqual(captured["system_prompt"], request["messages"][0]["content"])
        self.assertEqual(request, before)

    def test_tokenizer_is_not_sent_the_conversation_over_plain_http_to_another_host(self):
        payload = {"messages": [{"role": "user", "content": "synthetic"}], "tools": []}
        allowed = engine_module.tokenizer_transport_allowed
        self.assertTrue(allowed("https://tokenizer.example.com"))
        self.assertTrue(allowed("http://127.0.0.1:8000"))
        self.assertTrue(allowed("http://localhost:8000"))
        self.assertTrue(allowed("http://[::1]:8000"))
        self.assertFalse(allowed("http://tokenizer.example.com:8000"))
        # Plain HTTP is accepted only for the server the model requests already go to.
        self.assertTrue(allowed("http://model.example.com:8000", "http://model.example.com:8000/v1"))
        self.assertFalse(allowed("http://tokenizer.example.com:8000", "http://model.example.com:8000/v1"))
        self.assertFalse(allowed("http://model.example.com:9000", "http://model.example.com:8000/v1"))
        with self.assertRaisesRegex(protocol.EmberfoldError, "TOKENIZER_URL_INSECURE"):
            engine_module.measured_tokens("http://tokenizer.example.com:8000", payload["messages"], [])

        # No model route is known, so the tokenizer would be the only recipient: nothing is sent.
        self.engine.settings["tokenizer_url"] = "http://tokenizer.example.com:8000"
        self.engine.base_url = ""
        with patch.object(engine_module, "measured_tokens") as measured:
            self.assertIsNone(self.engine._callback("count", payload))
            measured.assert_not_called()
            self.assertIn("Tokenizer URL is plain HTTP to another host; a labeled estimate is used.", self.engine._token_limitations)
            self.engine.settings["require_measured_tokens"] = True
            with self.assertRaisesRegex(protocol.EmberfoldError, "TOKENIZER_URL_INSECURE"):
                self.engine._callback("count", payload)
            measured.assert_not_called()

        # The model server itself over plain HTTP keeps being measured, as before.
        self.engine.settings["require_measured_tokens"] = False
        self.engine.settings["tokenizer_url"] = "http://model.example.com:8000"
        self.engine.base_url = "http://model.example.com:8000/v1"
        with patch.object(engine_module, "measured_tokens", return_value=7) as measured:
            self.assertEqual(self.engine._callback("count", payload), 7)
            measured.assert_called_once()

    def test_tokenizer_failure_is_labeled_or_refused_when_measurement_required(self):
        self.engine.settings["tokenizer_url"] = "https://model.example.com"
        payload = {"messages": [{"role": "user", "content": "synthetic"}], "tools": []}
        failure = engine_module.urllib.error.HTTPError("https://model.example.com", 400, "Synthetic rejection", {}, None)
        with patch.object(engine_module, "measured_tokens", side_effect=failure):
            self.assertIsNone(self.engine._callback("count", payload))
            self.assertTrue(self.engine._token_limitations)
            self.engine.settings["require_measured_tokens"] = True
            with self.assertRaisesRegex(protocol.EmberfoldError, "TOKENIZER_UNAVAILABLE"):
                self.engine._callback("count", payload)

    def test_bound_rebuild_intent_only_consumed_after_commit(self):
        output = self.engine.compress(self.initial(), force=True)
        self.database.commit(output)
        checkpoint = self.head(output)
        path = engine_module.data_path(self.home) / (engine_module.digest(self.engine.namespace) + ".rebuild.json")
        engine_module.private_json(path, {"expected_head": checkpoint["id"], "settings_sha256": engine_module.digest(self.engine.settings)})
        rebuilt = self.engine.compress(self.database.active, force=True)
        self.assertTrue(path.exists())
        self.database.commit(rebuilt)
        self.engine.on_session_start("session-1", boundary_reason="compression")
        self.assertFalse(path.exists())


class EndlessChatTests(unittest.TestCase):
    """One conversation that is compacted again and again and never starts over."""
    setUp, tearDown, head, hinted = EngineTests.setUp, EngineTests.tearDown, EngineTests.head, EngineTests.hinted
    structured_reply = staticmethod(EngineTests.structured_reply)

    def start(self):
        self.database = Store()
        self.engine.bind_session_state(self.database, "session-1")
        self.engine.on_session_start("session-1")
        self.engine.settings.update(summary_max_tokens=2000, recent_exchanges=1)
        self.engine.protect_first_n, self.engine.protect_last_n = 1, 4
        self.texts = {}
        complete = self.llm.complete

        def bounded(**kwargs):
            # A real summary keeps a limited number of records. Keep the three newest.
            result = complete(**kwargs)
            excerpts = json.loads(kwargs["messages"][-1]["content"])["excerpts"]
            items = [{"id": "item-" + row["message_id"], "kind": "observation", "text": row["text"][:80] or "Recorded tool call.",
                      "source_message_ids": [row["message_id"]], "historical_status": "historical_unverified",
                      "epistemic_status": "reported", "supersedes": [], "resolves": []} for row in excerpts[-3:]]
            result.text = json.dumps({"items": items})
            return result
        self.llm.complete = bounded

    def chat(self, number, steps=3):
        messages = [{"role": "user", "message_uid": f"u{number:06}", "content": f"Request {number}. " * 20}]
        for step in range(steps):
            call = f"call-{number}-{step}"
            messages.append({"role": "assistant", "message_uid": f"a{number:06}-{step}", "content": "", "tool_calls": [
                {"id": call, "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": f"/{number}/{step}"})}}]})
            messages.append({"role": "tool", "message_uid": f"t{number:06}-{step}", "tool_call_id": call, "content": f"Result {number}-{step}. " * 30})
        messages.append({"role": "assistant", "message_uid": f"z{number:06}", "content": f"Done {number}. " * 20})
        self.texts.update((message["message_uid"], message["content"]) for message in messages)
        return messages

    def grow(self, first, count, per_pass=3, commit=True):
        """Adds exchanges and compacts after every few of them, as a host that commits each candidate."""
        for number in range(first, first + count):
            view = self.database.append(self.chat(number))
            if number % per_pass == per_pass - 1:
                output = self.engine.compress(view, force=True)
                self.assertTrue(self.engine.last_result["compacted"])
                if commit:
                    self.database.commit(output)
                    self.engine.on_session_start("session-1", boundary_reason="compression")

    def recall(self, *ids):
        return json.loads(self.engine.handle_tool_call("emberfold_recall", {"message_ids": list(ids)}))

    def assert_recallable(self, ids):
        for start in range(0, len(ids), 16):
            recalled = self.recall(*ids[start:start + 16])
            self.assertEqual({row["message_uid"]: row["content"] for row in recalled.get("messages", [])},
                             {uid: self.texts[uid] for uid in ids[start:start + 16]}, recalled.get("error"))

    def covered(self):
        return self.head(self.database.active)["source_message_ids"]

    def sidecar(self):
        path, = engine_module.data_path(self.home).glob("*.history.sqlite")
        return path

    def test_a_handoff_and_the_work_per_pass_do_not_grow_with_the_conversation(self):
        self.start()
        sizes, payloads, reads, run = [], [], [], self.engine._run

        def measured(operation, payload, **kwargs):
            payloads[-1] = max(payloads[-1], len(engine_module.canonical(payload)))
            return run(operation, payload, **kwargs)
        with patch.object(self.engine, "_run", measured), patch.object(engine_module, "SOURCE_LIMIT", 100):
            for block in range(6):
                payloads.append(0)
                self.database.reads = 0
                self.grow(block * 6, 6)
                reads.append(self.database.reads)
                sizes.append(len(next(row["content"] for row in self.database.active if row.get("_compressed_summary"))))
        self.assertLess(max(sizes[1:]) - min(sizes[1:]), 200)
        self.assertLess(max(payloads[1:]), min(payloads[1:]) * 1.1)
        self.assertLessEqual(max(reads[1:]), min(reads[1:]) + 4)
        handoff = engine_module.handoff_in(self.database.active)
        self.assertNotIn("source_message_ids", handoff["checkpoint"])
        covered = self.covered()
        self.assertGreater(len(covered), 200)
        self.assertEqual(handoff["sealed"]["count"], len(covered))
        self.assert_recallable(covered)
        live = [row["message_uid"] for row in self.database.active if not row.get("_compressed_summary")]
        self.assertEqual(self.recall(live[-1]), {"error": "RECALL_SCOPE_DENIED"})
        self.assertEqual(set(covered) | set(live), set(self.texts))

    def test_a_lost_damaged_or_unusable_index_never_loses_history(self):
        self.start()
        self.grow(0, 6)
        covered = self.covered()

        def verified():
            sealed = engine_module.handoff_in(self.database.active)["sealed"]
            with self.engine._history() as history:
                return history.db.execute("SELECT verified,parent FROM blocks WHERE digest=?", (sealed["digest"],)).fetchone()
        for name, damage in {"lost": lambda path: path.unlink(), "damaged": lambda path: path.write_bytes(b"not a database" * 500),
                             "emptied": lambda path: path.write_bytes(b"")}.items():
            with self.subTest(name):
                damage(self.sidecar())
                self.engine.on_session_start("session-1")
                self.assert_recallable(covered)
                self.assertEqual(verified(), (1, "0" * 64))
        connect = sqlite3.connect

        def refused(path, **kwargs):
            if path != ":memory:":
                raise sqlite3.OperationalError("disk I/O error")
            return connect(path, **kwargs)
        with self.subTest("unusable"), patch.object(sqlite3, "connect", refused):
            self.engine.on_session_start("session-1")
            self.assert_recallable(covered[:16])
            self.grow(6, 3)
        self.assertGreater(len(self.covered()), len(covered))
        self.assert_recallable(covered)
        self.sidecar().unlink()
        self.grow(9, 3)
        self.assert_recallable(self.covered())
        self.assertEqual(verified()[0], 1)

    def test_a_candidate_hermes_never_commits_changes_nothing(self):
        self.start()
        self.grow(0, 6)
        before = self.covered()
        self.grow(6, 6, commit=False)
        self.assertEqual(self.covered(), before)
        self.assertEqual(self.recall("u000006"), {"error": "RECALL_SCOPE_DENIED"})
        self.engine.on_session_start("session-1")
        self.grow(12, 3)
        self.assert_recallable(self.covered())
        self.assertEqual(set(self.covered()) | {row["message_uid"] for row in self.database.active if not row.get("_compressed_summary")}, set(self.texts))

    def test_deleted_rows_are_noticed_and_changed_sources_are_refused(self):
        self.start()
        self.grow(0, 6)
        covered = self.covered()
        gone = "t000000-1"
        self.database.originals = [row for row in self.database.originals if row["message_uid"] != gone]
        self.assertEqual(self.recall(gone), {"error": "SOURCE_UNAVAILABLE"})
        self.assert_recallable([uid for uid in covered if uid != gone])
        next(row for row in self.database.originals if row["message_uid"] == "u000001")["content"] = "Changed."
        self.assertEqual(self.recall("u000001"), {"error": "SOURCE_UNAVAILABLE"})

    @staticmethod
    def with_hint(open_handoff, ids):
        def opened(handoff, history):
            result = open_handoff(handoff, history)
            return {**result, "hints": [("read_file", ids)]} if handoff["version"] < 3 else result
        return opened

    def listed(self, apply=True):
        path = self.engine._downgrade_path()
        engine_module.private_json(path, {"version": 1}) if apply else path.unlink()

    def test_a_listed_checkpoint_is_sealed_without_a_summary_call(self):
        self.start()
        self.listed()
        self.grow(0, 15)
        self.assertEqual(engine_module.handoff_in(self.database.active)["version"], 1)
        covered, head = self.covered(), self.head(self.database.active)
        self.listed(False)
        self.engine.on_session_start("session-1")
        # A hint from the earlier format keeps its exact sources.
        with patch.object(self.engine, "_open", self.with_hint(self.engine._open, ["a000001-0", "t000001-0"])):
            calls, view = self.llm.calls, self.database.append(self.chat(15))
            limit = self.engine.context_length - self.engine.settings["output_reserve_tokens"] - self.engine.settings["safety_tokens"]
            size = self.engine._count_rendered(view, {"instructions": "", "tools": []}, True)["tokens"]
            self.engine.settings["trigger_ratio"] = (size - 200) / limit
            saved = engine_module.handoff_in(self.database.active)["adapter_policy_sha256"]
            with patch.object(self.engine, "_verify_policy"), patch.object(engine_module, "checkpoint_settings_digest", return_value=saved):
                output = self.engine.compress(view)
                self.assertEqual(self.llm.calls, calls)
                self.assertEqual(self.engine.last_result["method"], "sealed_history")
                self.assertLess(self.engine.last_result["tokens"], self.engine.last_result["tokens_before"])
                self.assertEqual([row for row in output if not row.get("_compressed_summary")], view[1:])
                self.database.commit(output)
                self.engine.on_session_start("session-1", boundary_reason="compression")
        hint, = engine_module.handoff_in(self.database.active)["recall_hints"]
        recalled = json.loads(self.engine.handle_tool_call("emberfold_recall", {"detail_id": hint["detail_id"]}))
        self.assertEqual([row["message_uid"] for row in recalled["messages"]], ["a000001-0", "t000001-0"])
        self.assertEqual((self.head(self.database.active)["id"], self.head(self.database.active)["summary"]), (head["id"], head["summary"]))
        self.assertEqual(self.covered(), covered)
        self.assert_recallable(covered)

    def test_an_earlier_plugin_version_can_take_over_and_hand_back(self):
        self.start()
        self.grow(0, 12)
        covered = self.covered()
        self.listed()
        with patch.object(engine_module, "DOWNGRADE_IDS", 40):
            self.grow(12, 3)
        handoff = engine_module.handoff_in(self.database.active)
        listed = handoff["checkpoint"]["source_message_ids"]
        self.assertIn(handoff["version"], (1, 2))
        self.assertNotIn("sealed", handoff)
        self.assertLess(len(listed), len(covered))
        self.assert_recallable(listed)
        self.assertEqual(self.recall(covered[1]), {"error": "RECALL_SCOPE_DENIED"})
        self.grow(15, 3)
        self.listed(False)
        self.grow(18, 3)
        self.assertEqual(engine_module.handoff_in(self.database.active)["version"], 3)
        self.assertLessEqual(set(covered), set(self.covered()))
        self.assert_recallable(self.covered())

    def test_other_results_of_a_covered_call_do_not_change_its_checkpoint(self):
        self.start()
        self.grow(0, 6)
        for name, number in (("late", 6), ("undone", 9), ("again", 12)):
            with self.subTest(name):
                cited = [mid for mid in engine_module.cited_sources(engine_module.checkpoint_in(self.database.active)) if mid.startswith("t")][-1]
                original = next(row for row in self.database.originals if row["message_uid"] == cited)
                extra = {"role": "tool", "message_uid": name, "tool_call_id": original["tool_call_id"], "content": "Another result."}
                if name == "late":
                    self.database.originals.append({**extra, "active": 0, "compacted": 0})
                    self.engine.on_session_start("session-1")
                    self.assert_recallable(self.covered())
                else:
                    view = self.database.append(self.chat(number))
                    call = view[-2]["tool_call_id"]
                    self.database.originals.insert(-1, {**extra, "tool_call_id": call, "active": 0, "compacted": 0})
                    number += 1
                self.grow(number, 3 - number % 3)
                self.assertLess(len(next(row["content"] for row in self.database.active if row.get("_compressed_summary"))), 4000)
                self.assert_recallable(self.covered())
                self.assertNotIn(name, self.covered())

    def lose_index(self):
        self.sidecar().unlink()
        self.engine.on_session_start("session-1")

    def automatic(self, number):
        """An ordinary pass during a turn. It must never raise."""
        view = self.database.append(self.chat(number))
        self.engine.compress(view, current_tokens=40000)
        self.assertIsNone(self.engine.last_error)

    def undone_result(self, call):
        """A call of this exchange got a result that the user undid, and then another one."""
        at = next(index for index, row in enumerate(self.database.originals) if row["message_uid"] == call)
        self.database.originals.insert(at, {"id": 0, "role": "tool", "message_uid": "undone", "tool_call_id": self.database.originals[at]["tool_call_id"],
                                            "content": "Interrupted.", "active": 0, "compacted": 0})

    def queue_rebuild(self):
        head = engine_module.checkpoint_in(self.database.active)
        engine_module.private_json(engine_module.data_path(self.home) / (engine_module.digest(self.engine.namespace) + ".rebuild.json"), {
            "version": 1, "expected_head": head["id"], "settings_sha256": engine_module.digest(self.engine.settings)})

    def protect(self, uid):
        text = self.texts[uid]
        span = {"message_id": uid, "source_sha256": hashlib.sha256(text.encode()).hexdigest(), "start": 0, "end": 10, "text": text[:10]}
        engine_module.private_json(engine_module.data_path(self.home) / (engine_module.digest(self.engine.namespace) + ".protected.json"), [span])

    def test_an_undone_result_of_a_covered_call_stays_out_of_every_path(self):
        for path in ("protect", "rebuild", "downgrade", "convert"):
            with self.subTest(path):
                self.tearDown()
                self.setUp()
                self.start()
                if path == "convert":
                    self.listed()
                self.grow(0, 8)
                self.database.append(self.chat(8))
                self.undone_result("t000008-1")
                self.database.commit(self.engine.compress(self.database.view(), force=True))
                self.grow(9, 6)
                if path == "convert":
                    self.listed(False)
                elif path == "downgrade":
                    self.listed()
                elif path == "rebuild":
                    self.queue_rebuild()
                else:
                    self.protect("t000008-1")
                self.grow(15, 3)
                self.automatic(18)
                self.assertNotIn("undone", self.covered())
                self.assert_recallable(self.covered())

    def test_recovery_ignores_rows_that_are_no_messages_and_finds_ancestor_rows(self):
        self.start()
        self.database.originals.append({"id": 1, "role": "session_meta", "message_uid": "meta", "content": None, "active": 0, "compacted": 1})
        self.grow(0, 6)
        covered = self.covered()
        self.lose_index()
        self.assert_recallable(covered)
        # Hermes used to continue a compacted session in a new one, and left the rows of the old one active.
        for row in self.database.originals:
            if row["compacted"] and row["message_uid"] in covered:
                row.update(active=1, compacted=0)
        self.lose_index()
        self.assert_recallable(covered)
        self.assertNotIn("unproven_message_ids", self.recall(*covered[:16]))
        self.automatic(6)

    def test_recovery_leaves_out_undone_messages_and_labels_what_it_cannot_prove(self):
        self.start()
        self.grow(0, 6)
        kept = [row for row in self.database.active if row["message_uid"].endswith("000005")]
        self.assertTrue(kept)
        for row in kept:
            row.update(active=0, compacted=0)
            self.database.active.remove(row)
        covered = self.covered()
        self.lose_index()
        self.assertEqual(self.recall("u000005"), {"error": "RECALL_SCOPE_DENIED"})
        self.assertNotIn("unproven_message_ids", self.recall(covered[1]))
        next(row for row in self.database.originals if row["message_uid"] == "u000001")["content"] = "Changed."
        self.assertEqual(self.recall("u000001"), {"error": "SOURCE_UNAVAILABLE"})
        self.lose_index()
        self.assertEqual(self.recall("u000001")["unproven_message_ids"], ["u000001"])

    def test_damage_found_during_a_pass_does_not_end_the_turn(self):
        self.start()
        self.grow(0, 6)
        covered, number = self.covered(), 6
        for table in ("blocks", "entries", "details", "missing"):
            with self.subTest(table):
                path = self.sidecar()
                with contextlib.closing(sqlite3.connect(path)) as index:
                    if table == "missing":
                        index.execute("DROP TABLE blocks")
                        index.commit()
                    else:
                        size = index.execute("PRAGMA page_size").fetchone()[0]
                        page, = index.execute("SELECT rootpage FROM sqlite_master WHERE name=?", (table,)).fetchone()
                        raw = bytearray(path.read_bytes())
                        raw[(page - 1) * size:page * size] = b"\xff" * size
                if table != "missing":
                    path.write_bytes(raw)
                self.automatic(number)
                number += 1
                self.assert_recallable(covered)
                self.engine.on_session_start("session-1")
                self.assert_recallable(covered)
        really_open = os.open

        def denied(path, *args, **kwargs):
            if str(path).endswith(".sqlite"):
                raise PermissionError("denied")
            return really_open(path, *args, **kwargs)
        with self.subTest("unwritable"), patch.object(os, "open", denied):
            with self.engine._history() as history:
                self.assertGreater(len(history.rows(covered)), 0)
            self.assert_recallable(covered[:16])

    def test_going_back_a_version_works_with_hints_a_small_window_and_a_lost_index(self):
        self.start()
        run = self.engine._run

        def omitting(operation, payload, **kwargs):
            result = run(operation, payload, **kwargs)
            if operation == "prepare" and result.get("candidate_checkpoint"):
                # The worker reports an older observation that no longer fits the summary.
                result.setdefault("omitted_observations", []).append({"text": "read_file", "source_message_ids": [payload["history"][1]["id"]]})
            return result
        with patch.object(self.engine, "_run", omitting):
            self.grow(0, 24)
        self.assertTrue(engine_module.handoff_in(self.database.active)["recall_hints"])
        covered, window = self.covered(), self.engine.context_length
        self.listed()
        self.engine.context_length = 4200
        self.grow(24, 3)
        handoff = engine_module.handoff_in(self.database.active)
        self.assertLess(handoff["version"], 3)
        self.assertLess(len(handoff["checkpoint"]["source_message_ids"]), len(covered))
        self.assertLess(self.engine.last_result["tokens"], self.engine.last_result["tokens_before"])
        self.engine.context_length = window
        self.lose_index()
        self.listed(False)
        self.grow(27, 3)
        self.assertLessEqual(set(covered), set(self.covered()))
        self.assert_recallable(covered)

    def test_going_back_a_version_does_not_need_the_summarizer(self):
        self.start()
        run = self.engine._run

        def omitting(operation, payload, **kwargs):
            result = run(operation, payload, **kwargs)
            if operation == "prepare" and result.get("candidate_checkpoint"):
                result.setdefault("omitted_observations", []).extend(
                    {"text": "read_file observation " + str(index), "source_message_ids": [message["id"]]}
                    for index, message in enumerate(payload["history"][1:9]))
            return result
        with patch.object(self.engine, "_run", omitting):
            self.grow(0, 24)
        before, covered = engine_module.handoff_in(self.database.active), self.covered()
        self.assertGreater(len(before["recall_hints"]), 20)
        self.listed()
        for failure in ("SUMMARY_CAPACITY", "nothing"):
            with self.subTest(failure):
                def no_summary(operation, payload, **kwargs):
                    if operation != "prepare":
                        return run(operation, payload, **kwargs)
                    if failure == "nothing":
                        return {"candidate_checkpoint": None, "tokens": {"input_tokens": 1, "max_input_tokens": 9**9, "method": "estimate"}, "limitations": []}
                    raise engine_module.EmberfoldError("SUMMARY_CAPACITY: no safe group can be omitted")
                with patch.object(self.engine, "_run", no_summary):
                    view = self.database.view()
                    # Hermes leaves its own marker out of the conversation it sends.
                    sent = [{key: value for key, value in message.items() if key != "_compressed_summary"} for message in view]
                    output = self.engine.compress(sent, force=True)
                self.assertEqual(self.engine.last_result["method"], "listed_history")
                self.assertLessEqual(sum(len(m.get("content") or "") for m in output), sum(len(m.get("content") or "") for m in view))
                handoff = engine_module.handoff_in(output)
                self.assertEqual(handoff["version"], 1)
                self.assertEqual(handoff["checkpoint"]["summary"], before["checkpoint"]["summary"])
                self.assertEqual([m.get("message_uid") for m in output if not m.get("_compressed_summary")],
                                 [m.get("message_uid") for m in view if not m.get("_compressed_summary")])
        self.database.commit(output)
        self.engine.on_session_start("session-1")
        self.assert_recallable(handoff["checkpoint"]["source_message_ids"])
        self.listed(False)
        self.grow(24, 3)
        self.assertLessEqual(set(covered), set(self.covered()))
        self.assert_recallable(covered)

    def test_session_commands_work_on_a_sealed_conversation(self):
        self.start()
        self.grow(0, 12)
        self.database.close = lambda: None
        self.database.get_compression_lock_holder = lambda session: None
        parser = argparse.ArgumentParser()
        onboarding.configure_parser(parser)
        state = types.ModuleType("hermes_state")
        state.SessionDB = lambda read_only: self.database

        def command(*words):
            args = parser.parse_args(words)
            if args.emberfold_command == "downgrade" and not args.session:
                return onboarding._sealed_sessions()
            return onboarding.session_command(args, types.SimpleNamespace(llm=self.llm))

        def engine(llm):
            clone = self.engine.clone_for_agent()
            clone.settings = dict(self.engine.settings)
            return clone
        with patch.dict(sys.modules, {"hermes_state": state}), patch.object(onboarding, "EmberfoldEngine", engine), \
                patch.object(onboarding, "data_path", lambda: engine_module.data_path(self.home)):
            session = ("--session", "session-1")
            shown = command("inspect", *session)
            self.assertEqual((shown["validation"], shown["handoff_version"]), ("passed", 3))
            self.assertEqual(shown["covered_messages"], len(self.covered()))
            self.assertEqual(command("recall", *session, "--message-id", "t000002-1")["messages"][0]["content"], self.texts["t000002-1"])
            self.assertEqual(command("rebuild", *session)["source_messages"], len(self.covered()))
            self.assertEqual(command("protect", *session, "--message-id", "u000002", "--start", "0", "--end", "7")["source_id"], "u000002")
            self.assertEqual(command("downgrade"), ["session-1"])
            self.assertEqual(command("downgrade", *session), {"queued": False, "ready": False, "handoff_version": 3})
            self.assertFalse(command("downgrade", *session, "--apply")["ready"])
            self.database.commit(self.engine.compress(self.database.append(self.chat(12)), force=True))
            self.engine.on_session_start("session-1", boundary_reason="compression")
            self.assertEqual(engine_module.checkpoint_in(self.database.active)["protected"][-1]["text"], self.texts["u000002"][:7])
            self.assertTrue(command("downgrade", *session)["ready"])
            self.assertEqual(command("downgrade"), [])
            self.assertFalse(command("downgrade", *session, "--cancel")["queued"])

    def test_a_rebuild_reads_a_bounded_part_of_a_long_history(self):
        self.start()
        self.grow(0, 15)
        covered, payloads, run = self.covered(), [], self.engine._run

        def measured(operation, payload, **kwargs):
            if operation == "rebuild":
                payloads.append([row["id"] for row in payload["history"]])
            return run(operation, payload, **kwargs)
        head = engine_module.checkpoint_in(self.database.active)
        engine_module.private_json(engine_module.data_path(self.home) / (engine_module.digest(self.engine.namespace) + ".rebuild.json"), {
            "version": 1, "expected_head": head["id"], "settings_sha256": engine_module.digest(self.engine.settings)})
        with patch.object(engine_module, "REBUILD_BYTES", 6000), patch.object(self.engine, "_run", measured):
            self.database.commit(self.engine.compress(self.database.view(), force=True))
        self.engine.on_session_start("session-1", boundary_reason="compression")
        self.assertLess(len(payloads[0]), len(covered) / 2)
        self.assertIn(covered[-1], payloads[0])
        self.assertNotIn(covered[1], payloads[0])
        self.assertLessEqual(set(covered), set(self.covered()))
        self.assert_recallable(self.covered())

    def test_an_old_sealed_message_can_still_be_protected(self):
        self.start()
        self.grow(0, 12)
        self.assertNotIn("u000001", engine_module.cited_sources(engine_module.checkpoint_in(self.database.active)))
        opened = self.engine._validate_handoff(engine_module.handoff_in(self.database.active), self.database.active)
        source = self.engine.protectable(opened, self.database.active, "u000001")
        self.assertEqual(source["content"], self.texts["u000001"])
        self.assertIsNone(self.engine.protectable(opened, self.database.active, self.database.active[-1]["message_uid"]))
        span = {"message_id": "u000001", "source_sha256": hashlib.sha256(source["content"].encode()).hexdigest(), "start": 0, "end": 10, "text": source["content"][:10]}
        engine_module.private_json(engine_module.data_path(self.home) / (engine_module.digest(self.engine.namespace) + ".protected.json"), [span])
        self.grow(12, 6)
        self.assertEqual(engine_module.checkpoint_in(self.database.active)["protected"][-1:], [span])
        self.assert_recallable(self.covered())


class Cancelled(BaseException):
    """What Hermes raises from an auxiliary call that its caller cancelled."""


class PreparedTests(unittest.TestCase):
    """The next compaction is prepared between turns, and only used when it still fits the conversation."""
    tearDown, head, chat, covered = EngineTests.tearDown, EngineTests.head, EndlessChatTests.chat, EndlessChatTests.covered
    recall, assert_recallable = EndlessChatTests.recall, EndlessChatTests.assert_recallable

    def setUp(self):
        EngineTests.setUp(self)
        EndlessChatTests.start(self)
        self.engine.settings.update(trigger_percent=60, target_percent=50, summarizer_input_tokens=2600)
        self.engine.context_length = 20000
        self.number, self.hold, self.holding, self.cancel, local = 0, None, threading.Event(), None, threading.local()

        @contextlib.contextmanager
        def protection(active=True, cancel_check=None, cancel_event=None):
            local.cancel = cancel_event
            yield

        @contextlib.contextmanager
        def progress(hook):
            local.streams = callable(hook)
            yield
        complete = self.llm.complete

        def cancellable(**kwargs):
            # From the chosen call on, the model is slow and only a cancellation ends the request.
            if self.hold is not None and self.llm.calls >= self.hold and getattr(local, "cancel", None):
                self.holding.set()
                while not (local.cancel.is_set() and getattr(local, "streams", False)):
                    time.sleep(0.005)
                raise Cancelled()
            return complete(**kwargs)
        self.llm.complete = cancellable
        auxiliary = types.ModuleType("agent.auxiliary_client")
        auxiliary.aux_interrupt_protection, auxiliary.aux_progress_hook = protection, progress
        for patcher in (patch.dict(sys.modules, {"agent.auxiliary_client": auxiliary}), patch.object(background, "QUIET_SECONDS", 0.02),
                        patch.object(background, "POLL_SECONDS", 0.02)):
            patcher.start()
            self.addCleanup(patcher.stop)
        background._turns.clear()

    def size(self, view):
        request, _, _, _, reasoning, _ = self.engine._prepare(view, False, active=self.database.active)
        return self.engine._count_rendered(view, request, bool(reasoning))["tokens"]

    def talk(self, share):
        """Adds exchanges until the request has this share of the trigger."""
        size = self.size(self.database.view()) if self.database.active else 0
        while size < 12000 * share:
            size = self.size(self.database.append(self.chat(self.number)))
            self.number += 1
        self.engine.last_prompt_tokens, self.engine.last_completion_tokens = size, 0
        return self.database.view()

    def jobs(self):
        return list(background._jobs.values())

    def settle(self):
        for job in self.jobs():
            job.thread.join(20)
            self.assertFalse(job.thread.is_alive())

    def idle(self, view):
        self.engine.on_turn_complete(view)
        self.settle()

    def prepared(self):
        return [json.loads(path.read_text()) for path in engine_module.data_path(self.home).glob("*.prepared.json")]

    def compact(self):
        view = self.talk(1.0)
        output = self.engine.compress(view, current_tokens=self.engine.last_prompt_tokens)
        self.assertIsNone(self.engine.last_error)
        self.assertTrue(self.engine.last_result["compacted"])
        return view, output

    def commit(self, output):
        self.database.commit(output)
        self.engine.on_session_start("session-1", boundary_reason="compression")

    def test_a_compaction_uses_what_was_prepared_between_turns(self):
        for _ in range(4):
            view = self.talk(0.9)
            before = copy.deepcopy(self.database.originals)
            self.idle(view)
            self.assertEqual(self.database.originals, before)
            self.assertEqual(len(self.prepared()), 1)
            calls = self.llm.calls
            view, output = self.compact()
            self.assertEqual(self.llm.calls, calls)
            result = self.engine.last_result
            self.assertEqual((result["method"], result["summarizer_usage"]["calls"]), ("prepared_ahead", 0))
            self.assertTrue(result["target_reached"], result)
            self.assertGreater(result["prepared"]["calls"], 0)
            kept = [message["message_uid"] for message in output if not message.get("_compressed_summary")]
            self.assertEqual(kept[-4:], [message["message_uid"] for message in view][-4:])
            self.assertEqual(len(self.prepared()), 1)
            self.commit(output)
            self.assertEqual(self.prepared(), [])
            self.assert_recallable(self.covered())
            self.assertEqual({*self.covered(), *kept}, {row["message_uid"] for row in self.database.originals if not row.get("_compressed_summary")})
            # The new checkpoint makes the used result obsolete.
            calls = self.llm.calls
            self.compact()
            self.assertGreater(self.llm.calls, calls)
            self.assertEqual(self.prepared(), [])

    def test_a_prepared_result_is_dropped_when_anything_it_depends_on_changed(self):
        def edit():
            sources = self.prepared()[0]["sources"]
            for row in [*self.database.active, *self.database.originals]:
                if row["message_uid"] in sources and row["role"] == "assistant" and not row.get("tool_calls"):
                    row["content"] = "Rewritten."

        def undo():
            covered = set(self.prepared()[0]["sources"])
            last = max(index for index, row in enumerate(self.database.active) if row["message_uid"] in covered)
            last = max(index for index, row in enumerate(self.database.active[:last + 1]) if row["role"] == "user")
            for row in self.database.active[last:]:
                row.update(active=0, compacted=0)
            del self.database.active[last:]

        def settings():
            self.engine.settings["summary_max_tokens"] = 1900

        def protect():
            uid = next(uid for uid in self.prepared()[0]["sources"] if uid.startswith("u"))
            text = self.texts[uid]
            engine_module.private_json(engine_module.data_path(self.home) / (engine_module.digest(self.engine.namespace) + ".protected.json"),
                                       [{"message_id": uid, "source_sha256": hashlib.sha256(text.encode()).hexdigest(), "start": 0, "end": 10, "text": text[:10]}])

        def damage():
            path, = engine_module.data_path(self.home).glob("*.prepared.json")
            path.write_text(path.read_text()[:100])
        for change in (edit, undo, settings, protect, damage):
            with self.subTest(change.__name__):
                self.tearDown()
                self.setUp()
                self.idle(self.talk(0.9))
                self.assertEqual(len(self.prepared()), 1)
                change()
                calls = self.llm.calls
                _, output = self.compact()
                self.assertGreater(self.llm.calls, calls)
                self.assertNotEqual(self.engine.last_result.get("method"), "prepared_ahead")
                self.assertTrue(engine_module.handoff_in(output))

    def test_a_result_that_cannot_be_published_gives_way_to_an_ordinary_pass(self):
        self.idle(self.talk(0.9))
        path, = engine_module.data_path(self.home).glob("*.prepared.json")
        prepared = json.loads(path.read_text())
        prepared["result"]["candidate_checkpoint"]["summary"]["items"][0]["source_message_ids"] = ["unknown"]
        path.write_text(json.dumps(prepared))
        calls = self.llm.calls
        _, output = self.compact()
        self.assertGreater(self.llm.calls, calls)
        self.assertEqual(self.prepared(), [])
        self.commit(output)
        self.assert_recallable(self.covered())

    def test_a_new_turn_stops_the_job_at_once_and_keeps_finished_portions(self):
        self.hold = 2
        view = self.talk(0.9)
        self.engine.on_turn_complete(view)
        self.assertTrue(self.holding.wait(20))
        job, = self.jobs()
        started = time.monotonic()
        self.engine.observe_turn_start(session_id="session-1")
        job.thread.join(20)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.jobs(), [])
        part, = self.prepared()
        self.assertGreater(len(part["sources"]), 0)
        self.hold = None
        self.idle(view)
        whole, = self.prepared()
        self.assertLess(set(part["sources"]), set(whole["sources"]))
        calls = self.llm.calls
        _, output = self.compact()
        self.assertEqual((self.llm.calls, self.engine.last_result["method"]), (calls, "prepared_ahead"))
        self.commit(output)
        self.assertLessEqual(set(whole["sources"]), set(self.covered()))
        self.assert_recallable(self.covered())

    def test_a_job_stopped_in_its_first_portion_leaves_nothing_behind(self):
        self.hold = 0
        self.engine.on_turn_complete(self.talk(0.9))
        self.assertTrue(self.holding.wait(20))
        job, = self.jobs()
        self.engine.observe_turn_start(session_id="session-1")
        job.thread.join(20)
        self.assertEqual(self.prepared(), [])
        self.hold = None
        self.compact()

    def test_a_compaction_stops_the_job_and_continues_from_its_result(self):
        self.hold = 4
        self.engine.on_turn_complete(self.talk(0.9))
        self.assertTrue(self.holding.wait(20))
        calls = self.llm.calls
        self.compact()
        self.assertEqual((self.llm.calls, self.engine.last_result["method"], self.jobs()), (calls, "prepared_ahead", []))

    def test_a_job_waits_while_the_model_works_for_someone_else(self):
        load = [(1.0, 0.0)]
        self.engine.settings["tokenizer_url"] = "http://127.0.0.1:9"
        self.config["auxiliary"] = {"compression": {"base_url": "http://127.0.0.1:9/v1"}}
        self.engine.config["auxiliary"] = self.config["auxiliary"]
        with patch.object(background, "server_load", side_effect=lambda *_: load[0]), \
                patch.object(engine_module, "measured_tokens", side_effect=ValueError("no tokenizer")):
            calls = self.llm.calls
            self.engine.on_turn_complete(self.talk(0.9))
            time.sleep(0.3)
            self.assertEqual(self.llm.calls, calls)
            self.hold, load[0] = calls + 1, (0.0, 0.0)
            self.assertTrue(self.holding.wait(20))
            # Another request now waits behind this one. The job steps back and starts again once the model is free.
            self.holding.clear()
            load[0] = (1.0, 1.0)
            time.sleep(0.3)
            self.assertFalse(self.holding.is_set())
            self.assertEqual(len(self.jobs()), 1)
            self.hold, load[0] = None, (0.0, 0.0)
            self.settle()
        self.assertEqual(len(self.prepared()), 1)

    def test_other_model_work_only_interrupts_a_job(self):
        self.hold = 0
        self.engine.on_turn_complete(self.talk(0.9))
        self.assertTrue(self.holding.wait(20))
        self.hold = None
        self.engine.observe_auxiliary_call(aux_task="emberfold_compression")
        self.assertFalse(self.jobs()[0].is_set())
        self.engine.observe_auxiliary_call(aux_task="title_generation")
        self.settle()
        self.assertEqual(len(self.prepared()), 1)
        # Hermes reviews a finished turn in a fork of the same session.
        next(engine_module.data_path(self.home).glob("*.prepared.json")).unlink()
        self.hold = self.llm.calls
        self.holding.clear()
        self.engine.on_turn_complete(self.talk(0.95))
        self.assertTrue(self.holding.wait(20))
        self.hold = None
        self.engine.observe_provider_request(session_id="session-1", request={"tools": []})
        self.assertFalse(self.jobs()[0].over.is_set())
        self.settle()

    def test_no_job_starts_without_need_or_without_a_way_to_cancel(self):
        view = self.talk(0.9)
        tokens = self.engine.last_prompt_tokens

        def refused(**meta):
            self.engine.on_turn_complete(view, **meta)
            self.assertEqual(self.jobs(), [])
        refused(interrupted=True)
        refused(failed=True)
        self.engine.last_prompt_tokens = 9000
        refused()
        self.engine.last_prompt_tokens = tokens
        for value in (False, "off"):
            self.engine.config["compression"] = {"prepare_ahead": value}
            refused()
        self.engine.config["compression"] = {}
        self.engine.settings["prepare_ahead"] = False
        refused()
        del self.engine.settings["prepare_ahead"]
        self.engine.config["compression"] = {}
        with patch.dict(sys.modules, {"agent.auxiliary_client": types.ModuleType("agent.auxiliary_client")}):
            refused()
        self.engine.on_turn_complete(view)
        self.assertEqual(len(self.jobs()), 1)
        self.settle()

    def test_interrupted_jobs_continue_where_the_last_one_stopped(self):
        view = self.talk(0.95)
        sizes = []
        for _ in range(12):
            # Every quiet moment is long enough for two model calls only.
            self.hold = self.llm.calls + 2
            self.holding.clear()
            self.engine.on_turn_complete(view)
            while self.jobs() and not self.holding.wait(0.01):
                pass
            self.engine.observe_turn_start(session_id="session-1")
            self.settle()
            sizes.append(len(self.prepared()[0]["sources"]) if self.prepared() else 0)
            if len(sizes) > 1 and sizes[-1] == sizes[-2] and not self.holding.is_set():
                break
        self.assertGreater(len(set(sizes)), 1, sizes)
        self.assertEqual(sizes, sorted(sizes))
        claimed = self.prepared()[0]["freed"]
        self.hold = None
        generation = (self.head(self.database.active) or {}).get("generation", 0)
        calls = self.llm.calls
        _, output = self.compact()
        self.assertEqual((self.llm.calls, self.engine.last_result["method"]), (calls, "prepared_ahead"))
        result = self.engine.last_result
        self.assertLess(result["tokens"], 12000 * 0.95)
        # The amount recorded over all the jobs is what the conversation really gives up.
        self.assertAlmostEqual(claimed, result["tokens_before"] - result["tokens"], delta=250)
        self.commit(output)
        self.assertEqual(self.head(self.database.active)["generation"], generation + 1)
        self.assert_recallable(self.covered())

    def test_too_small_a_result_is_not_used_and_an_old_one_is_removed(self):
        self.idle(self.talk(0.9))
        path, = engine_module.data_path(self.home).glob("*.prepared.json")
        engine_module.private_json(path, {**json.loads(path.read_text()), "freed": 100})
        stale = engine_module.data_path(self.home) / "other.prepared.json"
        stale.write_text("{}")
        os.utime(stale, (1, 1))
        calls = self.llm.calls
        _, output = self.compact()
        self.assertGreater(self.llm.calls, calls)
        self.commit(output)
        self.assertFalse(stale.exists())

    def test_a_compaction_does_not_wait_for_the_job_of_another_session(self):
        self.hold = 0
        self.engine.on_turn_complete(self.talk(0.9))
        self.assertTrue(self.holding.wait(20))
        ran = []
        other = background.start((str(self.home), "session-2"), ran.append, lambda: None)
        time.sleep(0.1)
        seen = []
        with background.foreground((str(self.home), "session-2"), 20):
            other.thread.join(5)
            self.assertFalse(other.thread.is_alive())
            # The first session's job steps back, and stays away for as long as someone waits.
            self.hold, first = None, self.jobs()[0]
            deadline = time.monotonic() + 5
            while background._model.locked() and time.monotonic() < deadline:
                time.sleep(0.01)
            calls = self.llm.calls
            time.sleep(0.2)
            seen = [background._model.locked(), self.llm.calls - calls, first.thread.is_alive()]
        self.assertEqual((seen, ran), ([False, 0, True], []))
        self.settle()
        self.assertEqual(len(self.prepared()), 1)

    def test_a_job_stays_away_while_a_turn_runs_in_another_session(self):
        view = self.talk(0.9)
        self.engine.observe_turn_start(session_id="session-2")
        calls = self.llm.calls
        self.engine.on_turn_complete(view)
        time.sleep(0.2)
        self.assertEqual((self.llm.calls, len(self.jobs())), (calls, 1))
        self.engine.observe_turn_end(session_id="session-2")
        self.settle()
        self.assertEqual(len(self.prepared()), 1)

    def test_a_job_ends_with_its_session(self):
        view = self.talk(0.9)
        self.idle(view)
        namespace = self.engine.namespace
        self.engine.on_session_reset()
        self.assertEqual(self.prepared(), [])
        for end in ("reset", "end"):
            self.engine.bind_session_state(self.database, "session-1")
            self.engine.on_session_start("session-1")
            self.assertEqual(self.engine.namespace, namespace)
            self.engine.last_prompt_tokens = 11000
            self.hold = self.llm.calls + (2 if end == "reset" else 0)
            self.holding.clear()
            self.engine.on_turn_complete(view)
            self.assertTrue(self.holding.wait(20))
            job, = self.jobs()
            self.engine.on_session_reset() if end == "reset" else self.engine.on_session_end("session-1", view)
            job.thread.join(20)
            self.assertEqual((self.jobs(), self.prepared()), ([], []))
        for platform in ("cron", "subagent"):
            self.engine.on_session_start("session-1", platform=platform)
            self.engine.last_prompt_tokens = 11000
            self.engine.on_turn_complete(view)
            self.assertEqual(self.jobs(), [])

    def test_switching_preparation_does_not_block_a_compaction(self):
        settings = dict(self.engine.settings)
        check = lambda: self.engine._check_publication(None, None, [], [])
        with patch.object(engine_module, "home_path", return_value=self.engine.home), patch.object(engine_module, "read_config", return_value={}), \
                patch.object(engine_module, "load_protections", return_value=[]), patch.object(engine_module, "settings_from") as configured:
            configured.return_value = {**settings, "prepare_ahead": True}
            check()
            configured.return_value = {**settings, "safety_tokens": settings["safety_tokens"] + 1}
            with self.assertRaisesRegex(engine_module.EmberfoldError, "POLICY_CHANGED"):
                check()

    def test_a_cancelled_compaction_keeps_what_was_prepared(self):
        self.idle(self.talk(0.9))
        kept = self.prepared()
        self.assertEqual(len(kept), 1)
        view = self.talk(1.0)
        calls = self.llm.calls
        with patch.object(self.engine, "_check_publication", side_effect=engine_module.EmberfoldError("COMPACTION_CANCELLED")):
            with self.assertRaisesRegex(engine_module.EmberfoldError, "COMPACTION_CANCELLED"):
                self.engine.compress(view, current_tokens=self.engine.last_prompt_tokens)
        self.assertEqual((self.prepared(), self.llm.calls), (kept, calls))
        self.compact()
        self.assertEqual((self.llm.calls, self.engine.last_result["method"]), (calls, "prepared_ahead"))

    def test_a_server_with_one_slot_needs_an_explicit_setting(self):
        url = "http://127.0.0.1:9"
        self.engine.settings["tokenizer_url"] = url
        self.engine.config["auxiliary"] = {"compression": {"base_url": url + "/v1"}}
        with patch.object(background, "server_load", return_value=(0.0, 0.0)), patch.object(background, "single_slot", return_value=True), \
                patch.object(engine_module, "measured_tokens", side_effect=ValueError("no tokenizer")):
            view, calls = self.talk(0.9), self.llm.calls
            self.idle(view)
            self.assertEqual((self.llm.calls, self.prepared()), (calls, []))
            policy = engine_module.checkpoint_settings_digest(self.engine.settings)
            self.engine.settings["prepare_ahead"] = True
            self.assertEqual(engine_module.checkpoint_settings_digest(self.engine.settings), policy)
            self.idle(view)
            self.assertEqual(len(self.prepared()), 1)
        entry = {"plugins": {"entries": {"emberfold-hermes": {"settings": {"prepare_ahead": "yes"}}}}}
        with self.assertRaisesRegex(engine_module.EmberfoldError, "prepare_ahead"):
            engine_module.settings_from(entry)

    def test_server_load_reads_llama_cpp_metrics(self):
        class Opener:
            body = b"# TYPE llamacpp:requests_processing gauge\nllamacpp:requests_processing 1\nllamacpp:requests_deferred 2\n"

            def open(self, url, timeout):
                if self.body is None:
                    raise engine_module.EmberfoldError("TOKENIZER_REDIRECT_REFUSED")
                self.url = url
                return contextlib.closing(types.SimpleNamespace(read=lambda size: self.body, close=lambda: None))
        opener = Opener()
        self.assertEqual(background.server_load("http://127.0.0.1:1/", opener), (1.0, 2.0))
        self.assertEqual(opener.url, "http://127.0.0.1:1/metrics")
        for body in (b"other 1", None):
            opener.body = body
            self.assertIsNone(background.server_load("http://127.0.0.1:1", opener))
            self.assertFalse(background.single_slot("http://127.0.0.1:1", opener))
        opener.body = b'{"total_slots": 1}'
        self.assertTrue(background.single_slot("http://127.0.0.1:1", opener))


class OnboardingTests(unittest.TestCase):
    def test_onboarding_never_prints_credentials_from_provider_urls(self):
        route = onboarding.display_route({"base_url": "https://alice:synthetic-password@model.example.com/v1?token=synthetic-token", "model": "synthetic"})
        self.assertEqual(route["base_url"], "https://model.example.com")
        self.assertNotIn("synthetic-password", json.dumps(route))
        self.assertNotIn("synthetic-token", json.dumps(route))

    def fixture(self, directory):
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = Path(directory)
        config = {"memory": {"provider": "synthetic-memory"}, "model": {"provider": "custom", "model": "synthetic-model", "api_key": "synthetic-secret"},
                  "compression": {"threshold": 0.8, "protect_last_n": 20}}
        config_module = types.ModuleType("hermes_cli.config")
        config_module.is_managed = lambda: False
        config_module.read_user_config_raw = lambda: copy.deepcopy(config)

        def save(value, **kwargs):
            config.clear()
            config.update(copy.deepcopy(value))

        config_module.save_config = save
        scope_module = types.ModuleType("hermes_cli.managed_scope")
        scope_module.is_key_managed = lambda key: False
        parent = types.ModuleType("hermes_cli")
        parent.config = config_module
        parent.managed_scope = scope_module
        stack.enter_context(patch.dict(sys.modules, {"hermes_cli": parent, "hermes_cli.config": config_module,
                                                    "hermes_cli.managed_scope": scope_module}))
        root = home / "plugin-data/emberfold-hermes"

        def storage(*args):
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            return root

        stack.enter_context(patch.object(onboarding, "home_path", return_value=home))
        stack.enter_context(patch.object(onboarding, "read_config", side_effect=lambda: copy.deepcopy(config)))
        stack.enter_context(patch.object(onboarding, "data_path", side_effect=storage))
        stack.enter_context(patch.object(onboarding, "_emit"))
        stack.enter_context(patch.object(onboarding, "synthetic_check", return_value={"passed": True}))
        ctx = types.SimpleNamespace(llm=Summarizer())
        for name in ("register_auxiliary_task", "register_context_engine", "register_hook", "register_cli_command", "register_middleware"):
            setattr(ctx, name, lambda *args, **kwargs: None)
        return config, config_module, scope_module, root, ctx

    def test_release_fresh_setup_distinguishes_hermes_defaults_from_explicit_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            config, module, _, _, ctx = self.fixture(directory)
            config["compression"]["threshold"] = 0.5
            config["model"]["context_length"] = 400000
            self.assertIsNone(onboarding.preflight(ctx)["window"])
            raw = module.read_user_config_raw()
            del raw["compression"]["threshold"]
            module.read_user_config_raw = lambda: copy.deepcopy(raw)
            self.assertEqual(onboarding.preflight(ctx)["window"]["trigger_tokens"], 240000)
            parser = argparse.ArgumentParser()
            onboarding.configure_parser(parser)
            onboarding.setup(parser.parse_args(["setup", "--yes"]), ctx)
            self.assertEqual(onboarding.preflight(ctx)["window"]["target_tokens"], 199999)
            settings = config["plugins"]["entries"]["emberfold-hermes"]["settings"]
            self.assertEqual(settings["trigger_ratio"], 0.5)
            self.assertEqual(settings["trigger_percent"], 60)

    def test_release_upgrading_preserves_legacy_profile_and_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            config, module, _, _, ctx = self.fixture(directory)
            config["context"] = {"engine": "emberfold"}
            config["plugins"] = {"entries": {"emberfold-hermes": {"settings": {"profile": "creative"}}}}
            parser = argparse.ArgumentParser()
            onboarding.configure_parser(parser)
            onboarding.setup(parser.parse_args(["setup", "--yes"]), ctx)
            self.assertEqual(onboarding.preflight(ctx)["settings"]["profile"], "creative")
            self.assertIsNone(onboarding.preflight(ctx)["window"])

    def test_setup_reports_source_window_and_preserves_explicit_percentages(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _, _, _, ctx = self.fixture(directory)
            config["model"]["context_length"] = 400000
            config["auxiliary"] = {"compression": {"context_length": 32000}}
            config["plugins"] = {"entries": {"emberfold-hermes": {"settings": {
                "trigger_percent": 60, "target_percent": 50}}}}
            check = onboarding.preflight(ctx)
            self.assertEqual(check["window"]["trigger_tokens"], 240000)
            self.assertEqual(check["window"]["target_tokens"], 199999)
            self.assertEqual(check["route"]["context_length"], 32000)
            args = types.SimpleNamespace(check=False, install_deps=False, json=True, profile="general", restart=False, yes=True)
            onboarding.setup(args, ctx)
            self.assertEqual(onboarding.preflight(ctx)["window"], check["window"])

    def test_setup_repeat_and_scoped_rollback_preserve_unrelated_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            config, config_module, scope_module, root, ctx = self.fixture(directory)
            args = types.SimpleNamespace(check=False, install_deps=False, json=True, profile="general", restart=False, yes=True)
            self.assertTrue(onboarding.setup(args, ctx)["configured"])
            record = (root / "setup-rollback.json").read_bytes()
            self.assertTrue(onboarding.setup(args, ctx)["configured"])
            self.assertEqual((root / "setup-rollback.json").read_bytes(), record)
            self.assertEqual(config["compression"]["protect_last_n"], 20)
            self.assertEqual(config["plugins"]["entries"]["emberfold-hermes"]["settings"]["trigger_ratio"], 0.8)
            config["memory"]["additional_operator_setting"] = "preserve"
            self.assertTrue(onboarding.rollback(args)["rolled_back"])
            self.assertEqual(config["memory"], {"provider": "synthetic-memory", "additional_operator_setting": "preserve"})
            self.assertEqual(config["model"]["api_key"], "synthetic-secret")
            self.assertIsNone(config["context"].get("engine"))

    def test_setup_check_is_read_only_and_managed_keys_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            config, config_module, scope_module, root, ctx = self.fixture(directory)
            args = types.SimpleNamespace(check=True, install_deps=False, json=True, profile="general", restart=False, yes=True)
            before = copy.deepcopy(config)
            onboarding.setup(args, ctx)
            self.assertEqual(config, before)
            self.assertFalse(root.exists())
            scope_module.is_key_managed = lambda key: True
            with self.assertRaisesRegex(protocol.EmberfoldError, "CONFIGURATION_MANAGED"):
                onboarding._save_patch({("context", "engine"): "emberfold"})
            self.assertEqual(config, before)

    def test_rollback_refuses_to_overwrite_new_operator_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            config, config_module, scope_module, root, ctx = self.fixture(directory)
            args = types.SimpleNamespace(check=False, install_deps=False, json=True, profile="general", restart=False, yes=True)
            onboarding.setup(args, ctx)
            config["context"]["engine"] = "another-engine"
            with self.assertRaisesRegex(protocol.EmberfoldError, "ROLLBACK_CONFIG_CHANGED"):
                onboarding.rollback(args)
            self.assertEqual(config["context"]["engine"], "another-engine")

    def test_parser_covers_user_commands(self):
        parser = argparse.ArgumentParser()
        onboarding.configure_parser(parser)
        for command in ("setup --check", "status --json", "doctor", "rollback --yes", "rebuild --session synthetic --apply --expected-head synthetic"):
            self.assertIsNotNone(parser.parse_args(command.split()))

    def test_release_registration_and_preflight_accept_hermes_model_shorthand(self):
        with tempfile.TemporaryDirectory() as directory:
            config, _, _, _, ctx = self.fixture(directory)
            engines = []
            ctx.register_context_engine = engines.append
            for value in ("", "synthetic-model", None, {"default": "synthetic-model", "context_length": 128000}):
                config["model"] = value
                with self.subTest(model=value), patch.object(engine_module, "read_config", return_value=config), \
                        patch.object(engine_module, "home_path", return_value=Path(directory)):
                    plugin.register(ctx)
                    engine = engines[-1]
                    self.assertEqual(engine.context_length, 128000 if isinstance(value, dict) else 16000)
                    self.assertEqual(onboarding.preflight(ctx)["route"]["model"], "synthetic-model" if value else "auto")
                    engine.update_model("selected", 64000)
                    self.assertEqual(engine.context_length, 64000)

    def test_registration_uses_standard_context_and_host_owned_task(self):
        ctx = types.SimpleNamespace(llm=Summarizer())
        calls = []
        for name in ("register_auxiliary_task", "register_context_engine", "register_hook", "register_cli_command", "register_middleware"):
            setattr(ctx, name, lambda *args, _name=name, **kwargs: calls.append((_name, args, kwargs)))
        with patch.object(engine_module, "read_config", return_value={}), patch.object(engine_module, "home_path", return_value=Path(tempfile.gettempdir())):
            plugin.register(ctx)
        self.assertEqual(calls[0][2]["inherit_from"], "compression")
        self.assertEqual(calls[1][1][0].name, "emberfold")

    def test_legacy_task_registration_uses_the_configured_route_without_fallbacks(self):
        calls = []
        def register_task(key, *, display_name, description, defaults):
            calls.append((key, defaults))
        ctx = types.SimpleNamespace(llm=Summarizer(), register_auxiliary_task=register_task)
        for name in ("register_context_engine", "register_hook", "register_cli_command", "register_middleware"):
            setattr(ctx, name, lambda *args, **kwargs: None)
        config = {"auxiliary": {"compression": {"provider": "custom", "model": "synthetic", "fallback_chain": [{"provider": "other"}]}}}
        with patch.object(plugin, "read_config", return_value=config), patch.object(engine_module, "read_config", return_value=config), patch.object(engine_module, "home_path", return_value=Path(tempfile.gettempdir())):
            plugin.register(ctx)
        self.assertEqual(calls, [("emberfold_compression", {"provider": "custom", "model": "synthetic", "fallback_chain": []})])

    def test_skipped_dependencies_have_actionable_error(self):
        with patch.object(protocol, "ROOT", Path("/nonexistent-synthetic-plugin")):
            with self.assertRaisesRegex(protocol.EmberfoldError, "DEPENDENCIES_MISSING"):
                protocol.node_path()

    def test_externally_owned_context_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = plugin.EmberfoldEngine(config={}, home=directory)
            with self.assertRaisesRegex(protocol.EmberfoldError, "RUNTIME_UNSUPPORTED"):
                engine.update_model("synthetic", 32000, api_mode="codex_app_server")


class NodeRuntimeSecurityTests(unittest.TestCase):
    def test_installed_engine_must_match_the_declared_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / 'node_modules/@hivemagnus/emberfold/package.json'
            package.parent.mkdir(parents=True)
            package.write_text(json.dumps({'version': '0.1.0'}))
            (root / 'package.json').write_text(json.dumps({'dependencies': {'@hivemagnus/emberfold': '0.4.0'}}))
            with patch.object(protocol, 'ROOT', root), \
                    patch.object(protocol.shutil, 'which', return_value='/synthetic/node'), \
                    patch.object(protocol.subprocess, 'run', return_value=types.SimpleNamespace(stdout='v24.22.3')):
                with self.assertRaisesRegex(protocol.EmberfoldError, 'DEPENDENCY_VERSION_MISMATCH'):
                    protocol.node_path()

    def test_plugin_pins_the_current_engine(self):
        manifest = json.loads((Path(__file__).resolve().parents[1] / 'package.json').read_text())
        self.assertEqual(manifest['dependencies']['@hivemagnus/emberfold'], '0.11.3')

    def test_patched_node_security_minimums(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / 'node_modules/@hivemagnus/emberfold/package.json'
            package.parent.mkdir(parents=True)
            package.write_text(json.dumps({'version': '0.4.0'}))
            (root / 'package.json').write_text(json.dumps({'dependencies': {'@hivemagnus/emberfold': '0.4.0'}}))
            for version, accepted in [('24.22.1', False), ('24.22.2', False), ('24.22.3', True),
                                      ('26.13.0', False), ('26.13.1', True), ('26.14.0', True),
                                      ('25.0.0', False), ('27.0.0', False)]:
                with self.subTest(version=version), patch.object(protocol, 'ROOT', root), \
                        patch.object(protocol.shutil, 'which', return_value='/synthetic/node'), \
                        patch.object(protocol.subprocess, 'run', return_value=types.SimpleNamespace(stdout='v' + version)):
                    if accepted:
                        self.assertEqual(protocol.node_path(), '/synthetic/node')
                    else:
                        with self.assertRaisesRegex(protocol.EmberfoldError, 'NODE_UNSUPPORTED'):
                            protocol.node_path()


if __name__ == "__main__":
    unittest.main()
